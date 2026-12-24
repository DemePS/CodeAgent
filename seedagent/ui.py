"""How the agent talks to the person: the UI interface, and its terminal implementation.

The core (loop, tools, safety rules) never prints or reads input itself; it calls `state.ui`.
TerminalUI renders to a terminal through `rich` (the streamed answer as live-updated Markdown, panels,
diffs, cell-change tables), with clickable `path:line` links and paste-safe prompts; the desktop app
provides another implementation that sends the same calls to its window.
"""

from __future__ import annotations

import os
import re
import select
import sys
import time
from pathlib import Path

from rich.box import ROUNDED
from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.segment import Segment
from rich.style import Style
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from . import state
from .config import EDITOR, FILE_REF, LINKS_ENABLED, provider_label

# markup=False, highlight=False: titles, diff targets and cell values are arbitrary text (file names,
# spreadsheet content), never markup we write ourselves -- a stray "[0.00]" or "[my-branch]" must print
# literally, not be parsed as a style tag (and silently dropped if the tag is not a real style).
console = Console(markup=False, highlight=False)



class UI:
    """Everything the core shows or asks. Subclasses render it; questions block until answered."""

    # --- one-line notices
    def status(self, text: str) -> None:
        """Progress of a tool or of the agent itself, e.g. "[git] status"."""

    def success(self, text: str) -> None:
        """A change was applied, e.g. "Modified app.py"."""

    def failure(self, text: str) -> None:
        """A change was not applied, e.g. "app.py was not modified"."""

    def warning(self, text: str) -> None:
        """Something the person must notice before approving."""

    def message(self, text: str) -> None:
        """Plain information for the person (setup, resume summary, stop reasons)."""

    def error(self, text: str) -> None:
        """Something failed and the instruction could not complete (e.g. Claude is unreachable)."""
        self.message(f"[error] {text}")

    # --- what a tool is about to do
    def panel(self, title: str, lines: list[str] | tuple = (), tone: str = "change") -> None:
        """A titled block: tone is change, danger (deletions), network, run or question."""

    def diff(self, action: str, name: str, path: Path, first_line: int, diff_lines: list[str]) -> None:
        """A unified diff of a text file about to be created ("Create") or modified ("Modify")."""

    def cell_changes(self, title: str, rows: list[tuple[str, str, str, str | None]], more: int) -> None:
        """Workbook cells about to change: (cell, old, new, number format), plus how many are not shown."""

    # --- questions (block until the person answers)
    def confirm(self, question: str, choices: tuple[str, ...] = ("yes", "no")) -> str:
        """Ask to choose one of choices; returns the chosen one."""
        raise NotImplementedError

    def ask_text(self, prompt: str, multiline: bool = False) -> str:
        """Ask for free text (feedback after a refusal, an answer to Claude's question)."""
        raise NotImplementedError

    # --- the model's streamed reply
    def assistant_start(self) -> None:
        """Claude starts writing text."""

    def assistant_text(self, text: str) -> None:
        """A chunk of Claude's text."""

    def thinking(self) -> None:
        """Claude is thinking (the content is not shown)."""

    def tool_start(self, name: str) -> None:
        """Claude calls a tool (arguments follow in tool_detail)."""

    def tool_detail(self, text: str) -> None:
        """A short summary of a tool call's arguments or of a server tool's result."""

    def assistant_end(self) -> None:
        """The response is complete."""

    def response_end(self, stop_reason: str | None) -> None:
        """Why the model stopped, known once the response is complete: "end_turn" (it is done: this response is the answer),
        "tool_use" (it wants a tool, so this response was only a step), "max_tokens" (cut short), "refusal", ... Called after assistant_end."""

    def tool_result(self, name: str, arguments: str, ok: bool, summary: str) -> None:
        """A tool call finished: its name, short arguments, success, and a summary (the error if it failed)."""


# ------------------------------------------------------------------------------------ terminal

def file_url(p: Path, line: int) -> str:
    """The URL a terminal hyperlink or a markdown link points at: p opened at the given line."""
    posix = p.as_posix()
    if EDITOR in ("vscode", "cursor"):
        return f"{EDITOR}://file{'' if posix.startswith('/') else '/'}{posix}:{line}"
    return p.as_uri()  # plain file:// links cannot carry a line number


def file_link(p: Path, line: int, label: str) -> str:
    """Wrap label in a terminal hyperlink that opens p at the given line."""
    if not LINKS_ENABLED:
        return label
    return f"\033]8;;{file_url(p, line)}\033\\{label}\033]8;;\033\\"


def _file_refs(text: str, link: str) -> str:
    """Replace every `path:line` naming an existing workspace file by link(p, line, matched_text)."""
    def replace(m: re.Match) -> str:
        for base in (state.workspace, state.cwd):  # usually root-relative, but accept either
            try:
                p = (base / m.group(1)).resolve()
            except (OSError, ValueError):
                continue
            if (p == state.workspace or state.workspace in p.parents) and p.is_file():
                return link(p, int(m.group(2)), m.group(0))
        return m.group(0)

    return FILE_REF.sub(replace, text)


def linkify(text: str) -> str:
    """Turn every `path:line` that names an existing workspace file into a clickable hyperlink."""
    if not LINKS_ENABLED:
        return text
    return _file_refs(text, lambda p, line, label: file_link(p, line, label))


def linkify_markdown(text: str) -> str:
    """The same `path:line` references, written as markdown links: [path:line](url).

    rich's Markdown renders those as hyperlinks itself, keeping the correct zero-width accounting --
    raw OSC 8 escapes fed through a rich renderable get garbled instead."""
    if not LINKS_ENABLED:
        return text
    return _file_refs(text, lambda p, line, label: f"[{label}]({file_url(p, line)})")


class _NoPad:
    """Renderable wrapper stripping the trailing spaces `rich.markdown.Markdown` pads every line with.

    `Markdown` renders its blocks through `Text(justify="left")`, and `Lines.justify` calls
    `text.truncate(width, pad=True)`: every line comes out filled to the column width. In a terminal
    that is invisible, but over `Live` each redraw rewrites the whole line, so the spaces make the
    answer look padded on the right.
    """

    def __init__(self, renderable) -> None:
        self.renderable = renderable

    def __rich_console__(self, console, options):
        for line in console.render_lines(self.renderable, options, pad=False):
            # Strip the trailing spaces while keeping every segment's style: drop whole trailing
            # segments that are only spaces, then rstrip the last remaining one.
            while line and not line[-1].text.strip():
                line = line[:-1]
            out = list(line)
            if out:
                out[-1] = Segment(out[-1].text.rstrip(), out[-1].style)
            yield from out
            yield Segment("\n")


class _Labeled:
    """`_NoPad` plus the provider label: first line prefixed by it, the following ones falling back to
    column 0 (no indent under the label).

    A `Table.grid` was what padded the answer: it fills every cell to the column's width
    (`Segment.set_shape`), so the trailing spaces came back even after the Markdown was rstripped.
    Prefixing by hand keeps the label on the answer's first line without ever stretching a line, and
    lets the wrapped lines drop back to the left edge instead of lining up under the answer text.
    """

    def __init__(self, label: str, renderable) -> None:
        self.label = label
        self.renderable = renderable

    def __rich_console__(self, console, options):
        inner = options.update(width=max(1, options.max_width - len(self.label)))
        first = True
        for line in console.render_lines(self.renderable, inner, pad=False):
            while line and not line[-1].text.strip():
                line = line[:-1]
            out = list(line)
            if out:
                out[-1] = Segment(out[-1].text.rstrip(), out[-1].style)
            if first:
                yield Segment(self.label, Style(bold=True, color="blue"))
                first = False
            yield from out
            yield Segment("\n")


class MarkdownPrinter:
    """Re-renders the streamed answer through `rich.markdown.Markdown`, redrawn live as it arrives.

    The whole answer, accumulated so far, is re-parsed and redrawn on each word boundary, through one
    `Live` display held open for the answer's whole duration: Markdown needs the complete text to parse
    correctly (a code fence or a list is not known to be finished until something follows it), so there
    is no way to render only the newly arrived chunk. Keeping everything inside the same `Live` from the
    first word on (rather than switching from a plain print() into a `Live` once markdown appears, and
    trying to erase what plain print() already put on screen) avoids having to work out how many on-screen
    rows that earlier text took: counting its '\\n' characters is not that, since a terminal wraps a long
    line with none of its own accord, and erasing the wrong number of rows is exactly what used to leave
    stray, overlapping copies of the start of the answer on screen.

    `path:line` references become markdown links (`linkify_markdown`) before parsing: rich then builds
    the OSC 8 hyperlink itself, with the right zero-width accounting -- a raw OSC 8 escape fed through a
    rich renderable (as `linkify()` makes) is what gets garbled instead.
    """

    def __init__(self, label: str = "") -> None:
        self.label = label  # the provider label (provider_label()), drawn on the answer's first row inside the Live so it survives redraws
        self.pending = ""  # text of the current word not yet shown
        self.shown = ""    # everything shown so far in this answer
        self._live = Live(console=console, auto_refresh=False, transient=False)
        self._live.start()

    def write(self, text: str) -> None:
        self.pending += text
        cut = max(self.pending.rfind(c) for c in " \n\t")
        if cut >= 0:
            self.shown += self.pending[:cut + 1]
            self.pending = self.pending[cut + 1:]
            self._render()

    def flush(self) -> None:
        if self.pending:
            self.shown += self.pending
            self.pending = ""
            self._render()
        self._live.stop()

    def _render(self) -> None:
        # The label is part of the renderable, not something printed before the Live started: a Live
        # repaints from column 0 of the row the cursor is on, so a label printed with print() would be
        # overwritten by the first chunk of the answer instead of sitting next to it.
        body = _NoPad(Markdown(linkify_markdown(self.shown), justify="left"))
        if not self.label:
            self._live.update(body, refresh=True)
            return
        self._live.update(_Labeled(self.label + " ", body), refresh=True)


def pending_input() -> bool:
    """True when more typed or pasted input is already waiting (a multi-line paste arrives at once)."""
    if not sys.stdin.isatty():
        return False
    try:
        if os.name == "nt":
            import msvcrt
            time.sleep(0.05)  # let the console receive the rest of the paste
            return msvcrt.kbhit()
        return bool(select.select([sys.stdin], [], [], 0.05)[0])
    except (OSError, ValueError):
        return False


def discard_pending_input() -> None:
    """Drop anything typed or pasted ahead, so it cannot answer the prompt that follows."""
    if not sys.stdin.isatty():
        return
    try:
        if os.name == "nt":
            import msvcrt
            while msvcrt.kbhit():
                msvcrt.getwch()
        else:
            import termios
            termios.tcflush(sys.stdin, termios.TCIFLUSH)
    except (OSError, ValueError, ImportError):
        pass


def read_text(prompt: str) -> str:
    """Read one message, which may be several lines: a paste, or a block between \"\"\" lines.

    Starts by dropping whatever is already waiting on stdin (discard_pending_input): a key pressed, or
    text pasted, while the previous answer was still streaming otherwise sits there and becomes part of
    this prompt's answer the moment it is called -- cli.py's "You:" prompt calls this directly and never
    discarded on its own, so a long, output-heavy answer left this exact gap.
    """
    discard_pending_input()
    first = input(prompt)
    if first.strip() == '"""':
        lines = []
        while (line := input()).strip() != '"""':
            lines.append(line)
        return "\n".join(lines)
    lines = [first]
    while pending_input():  # the rest of a multi-line paste
        lines.append(input())
    return "\n".join(lines)


TONES = {"change": "1;33", "danger": "1;31", "network": "1;35", "run": "1;33", "question": "1;35"}
PANEL_STYLES = {"change": "bold yellow", "danger": "bold red", "network": "bold magenta", "run": "bold yellow"}


class TerminalUI(UI):
    def __init__(self) -> None:
        self._out: MarkdownPrinter | None = None

    def status(self, text: str) -> None:
        print(f"\033[2m{text}\033[0m", flush=True)

    def success(self, text: str) -> None:
        print(f"\033[32m✔ {text}\033[0m")

    def failure(self, text: str) -> None:
        print(f"\033[33m✘ {text}\033[0m")

    def warning(self, text: str) -> None:
        print(f"\033[1;31m  WARNING: {text}\033[0m")

    def message(self, text: str) -> None:
        print(linkify(text))

    def error(self, text: str) -> None:
        print(f"\033[1;31m[error]\033[0m {text}")

    def panel(self, title: str, lines=(), tone: str = "change") -> None:
        if tone == "question":
            print(f"\n\033[{TONES[tone]}m[agent asks]\033[0m {linkify(title)}")
            return
        body = Text("\n".join(lines))
        console.print(Panel(body, title=Text(title), title_align="left", border_style=PANEL_STYLES.get(tone, "bold yellow")))

    def diff(self, action: str, name: str, path: Path, first_line: int, diff_lines: list[str]) -> None:
        # The header keeps its own print() call, unchanged: `target` can carry an OSC 8 terminal hyperlink
        # (see file_link()), and rich's renderables don't know that escape sequence -- routing it through
        # them garbles the link into visible junk instead of a clickable path:line.
        target = file_link(path, first_line, f"{name}:{first_line}") if action == "Modify" else name
        print(f"\n\033[1;33m=== {action} \033[0m{target}\033[1;33m ===\033[0m")
        body = Syntax("\n".join(diff_lines), "diff", theme="ansi_dark", background_color="default", word_wrap=True)
        console.print(Panel(body, border_style="bold yellow"))

    def cell_changes(self, title: str, rows, more: int) -> None:
        table = Table(title=Text(title), title_justify="left", header_style="bold", border_style="dim", box=ROUNDED)
        table.add_column("Cell", justify="right")
        table.add_column("Old")
        table.add_column("")
        table.add_column("New")
        table.add_column("Format", style="dim")
        for cell_ref, old, new, fmt in rows:
            old_part = Text(old, style="red") if old else Text("(empty)", style="dim")
            new_part = Text(new, style="green") if new else Text("(empty)", style="dim")
            table.add_row(Text(cell_ref), old_part, "->", new_part, Text(f"[{fmt}]") if fmt else "")
        console.print(table)
        if more:
            console.print(f"  ... and {more} more cell(s)", style="dim")

    def confirm(self, question: str, choices: tuple[str, ...] = ("yes", "no")) -> str:
        """[y]es / [n]o style prompt; anything typed or pasted before it appeared is ignored."""
        options = " / ".join(f"[{c[0]}]{c[1:]}" for c in choices)
        discard_pending_input()
        answer = input(f"{question} {options}: ").strip().lower()
        for choice in choices:
            if answer in (choice, choice[0]):
                return choice
        return "no" if "no" in choices else choices[-1]

    def ask_text(self, prompt: str, multiline: bool = False) -> str:
        discard_pending_input()
        return (read_text(prompt) if multiline else input(prompt)).strip()

    def ask_secret(self, prompt: str) -> str:
        """Ask for a secret (a token): typed without echo. An application's UI without this method is asked with ask_text."""
        import getpass
        discard_pending_input()
        return getpass.getpass(prompt).strip()

    # --- streaming
    def assistant_start(self) -> None:
        if self._out is not None:  # another text block of the same answer (web search citations split it): keep the words still buffered, no new label
            return
        self._out = MarkdownPrinter(label=f"{provider_label()}:")
        self._labelled = True
        print(flush=True)  # a blank line before the answer; the label itself is drawn by the printer

    def _label_turn(self) -> None:
        """A model turn that opens with thinking or a tool call (no words first) still starts under the label."""
        if not getattr(self, "_labelled", False):
            self._labelled = True
            print(f"\n\033[1;34m{provider_label()}:\033[0m", end="", flush=True)

    def assistant_text(self, text: str) -> None:
        if self._out is None:
            self._out = MarkdownPrinter(label=f"{provider_label()}:")
        self._out.write(text)

    def _flush(self) -> None:
        """Print what is still buffered and end the current answer: the next text block starts a new "<provider>:" line."""
        if self._out:
            self._out.flush()
        self._out = None

    def thinking(self) -> None:
        self._flush()
        self._label_turn()
        print("\n\033[2m(thinking...)\033[0m", end="", flush=True)

    def tool_start(self, name: str) -> None:
        self._flush()
        self._label_turn()
        print(f"\n\033[2m-> {name}\033[0m", end="", flush=True)

    def tool_detail(self, text: str) -> None:
        print(f"\033[2m{text}\033[0m", end="", flush=True)

    def assistant_end(self) -> None:
        self._flush()
        self._labelled = False
        print()

    def tool_result(self, name: str, arguments: str, ok: bool, summary: str) -> None:
        if not ok:  # successes are visible from the tool's own output; failures would go unseen
            print(f"\033[33m   {name} failed: {summary}\033[0m")


class HeadlessUI(UI):
    """No person attached (tests, scripts): shows nothing and refuses every approval."""

    def confirm(self, question: str, choices: tuple[str, ...] = ("yes", "no")) -> str:
        return "no" if "no" in choices else choices[-1]

    def ask_text(self, prompt: str, multiline: bool = False) -> str:
        return ""
