"""How the agent talks to the person: the UI interface, and its terminal implementation.

The core (loop, tools, safety rules) never prints or reads input itself; it calls `state.ui`.
TerminalUI renders to a terminal (clickable `path:line` links, paste-safe prompts, streamed text all
in plain print()+ANSI; panels, diffs and cell-change tables through `rich`); the desktop app provides
another implementation that sends the same calls to its window.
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
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from . import state
from .config import EDITOR, FILE_REF, LINKS_ENABLED, provider_label

# markup=False, highlight=False: titles, diff targets and cell values are arbitrary text (file names,
# spreadsheet content), never markup we write ourselves -- a stray "[0.00]" or "[my-branch]" must print
# literally, not be parsed as a style tag (and silently dropped if the tag is not a real style).
console = Console(markup=False, highlight=False)

# The marks that make rendering the streamed answer as Markdown worth it: a link, a fence, a heading, a
# list, a table, a blockquote, bold/italic. A plain sentence is printed as it was before (cheaper, and a
# rich render of every token would re-parse the whole answer on each chunk).
MARKDOWN_HINT = re.compile(r"```|`[^`\n]+`|^\s{0,3}#{1,6}\s|^\s*[-*+]\s|^\s*\d+[.)]\s|^\s*>\s|\[[^\]]+\]\([^)]+\)|\*\*[^*\n]+\*\*", re.M)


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


class LinkedPrinter:
    """Prints streamed text word by word, so a `path:line` split across chunks still gets linked."""

    def __init__(self) -> None:
        self.pending = ""

    def write(self, text: str) -> None:
        self.pending += text
        cut = max(self.pending.rfind(c) for c in " \n\t")
        if cut >= 0:
            print(linkify(self.pending[:cut + 1]), end="", flush=True)
            self.pending = self.pending[cut + 1:]

    def flush(self) -> None:
        if self.pending:
            print(linkify(self.pending), end="", flush=True)
            self.pending = ""


def _is_markdown(text: str) -> bool:
    """True when the text carries markdown worth rendering (a link, a fence, a heading, a list, a table...)."""
    return bool(MARKDOWN_HINT.search(text))


class MarkdownPrinter:
    """Re-renders the streamed answer through `rich.markdown.Markdown`, redrawn as it arrives.

    While the answer is streaming, the accumulated text is handed to a `Live` display as Markdown, so the
    person sees formatted text (not raw `**`, `#`, backticks). `path:line` references become markdown
    links (`linkify_markdown`) before parsing: rich then builds the OSC 8 sequence itself, with the
    zero-width accounting right -- raw escapes in plain text are what get garbled by a rich renderable.
    Text without any markdown (a plain sentence) is left as it was, printed as it arrives.
    """

    def __init__(self) -> None:
        self.pending = ""   # text of the current word not yet shown
        self.shown = ""     # everything shown so far in this answer
        self._shown_to = 0  # how much of `shown` was already printed in plain mode
        self._live: Live | None = None

    def write(self, text: str) -> None:
        self.pending += text
        cut = max(self.pending.rfind(c) for c in " \n\t")
        if cut >= 0:
            self.shown += self.pending[:cut + 1]
            self.pending = self.pending[cut + 1:]
            self._show()

    def flush(self) -> None:
        if self.pending:
            self.shown += self.pending
            self.pending = ""
        self._show()
        self._stop()

    def _show(self) -> None:
        """Show the text accumulated so far: plain print() first, then through a Live Markdown display."""
        if not self.shown:
            return
        if self._live is not None:
            self._live.update(Markdown(linkify_markdown(self.shown), justify="left"), refresh=True)
            return
        if not _is_markdown(self.shown):
            print(linkify(self.shown[self._shown_to:]), end="", flush=True)
            self._shown_to = len(self.shown)
            return
        # Markdown appeared: the whole block is rendered by rich from here on. Whatever was already
        # printed in plain mode is erased first (the cursor moves back over it), so the Live display
        # owns the block and redraws it in place -- no plain text left above the formatted answer.
        already = self.shown[:self._shown_to]
        if already:
            sys.stdout.write(f"\033[{already.count(chr(10)) + 1}A\033[J")
            sys.stdout.flush()
        self._shown_to = 0
        self._live = Live(console=console, auto_refresh=True, transient=False, redirect_stdout=False)
        self._live.start()
        self._live.update(Markdown(linkify_markdown(self.shown), justify="left"), refresh=True)

    def _stop(self) -> None:
        if self._live is not None:
            self._live.stop()
            self._live = None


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
    """Read one message, which may be several lines: a paste, or a block between \"\"\" lines."""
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
        self._out = MarkdownPrinter()
        self._labelled = True
        print(f"\n\033[1;34m{provider_label()}:\033[0m ", end="", flush=True)

    def _label_turn(self) -> None:
        """A model turn that opens with thinking or a tool call (no words first) still starts under the label."""
        if not getattr(self, "_labelled", False):
            self._labelled = True
            print(f"\n\033[1;34m{provider_label()}:\033[0m", end="", flush=True)

    def assistant_text(self, text: str) -> None:
        if self._out is None:
            self._out = MarkdownPrinter()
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
