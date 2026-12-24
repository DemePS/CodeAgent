"""The streamed answer is rendered as Markdown, and `path:line` links stay clickable inside a rich renderable."""

import contextlib
import io
import re

import pytest
from rich.console import Console

from seedagent import state, ui


def no_ansi(out: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", out)


class Tty(io.StringIO):
    isatty = staticmethod(lambda: True)


@pytest.fixture
def terminal(monkeypatch, tmp_path):
    """A TerminalUI whose rich console writes to a captured buffer, with ANSI output forced on."""
    (tmp_path / "app.py").write_text("one\ntwo\nthree\n")
    monkeypatch.setattr(state, "workspace", tmp_path)
    monkeypatch.setattr(state, "cwd", tmp_path)
    monkeypatch.setattr(ui, "LINKS_ENABLED", True)
    buf = Tty()
    # legacy_windows=False: force the modern-terminal rendering path (OSC 8 hyperlinks) regardless of
    # the OS running the test -- rich otherwise falls back to a styled-text link on an actual Windows
    # console, which these tests are not about.
    monkeypatch.setattr(ui, "console", Console(markup=False, highlight=False, file=buf, force_terminal=True, legacy_windows=False, width=80))
    return ui.TerminalUI(), buf


def test_markdown_and_a_path_link_are_rendered_by_rich(terminal):
    terminal_ui, buf = terminal
    with contextlib.redirect_stdout(buf):
        terminal_ui.assistant_start()
        terminal_ui.assistant_text("Look at **this** and app.py:2 here.")
        terminal_ui.assistant_end()
    raw = buf.getvalue()
    assert "\x1b[1m" in raw  # bold from rich's Markdown
    assert "\x1b]8;" in raw and "vscode://file/" in raw and "app.py:2" in raw
    assert "**" not in no_ansi(raw)


def test_linkify_markdown_writes_a_markdown_link_not_an_escape(terminal, tmp_path):
    out = ui.linkify_markdown("see app.py:2 now")
    posix = tmp_path.as_posix()
    slash = "" if posix.startswith("/") else "/"  # a Windows path (C:/...) needs the leading slash a POSIX one already has
    assert out == f"see [app.py:2](vscode://file{slash}{posix}/app.py:2) now"
    assert "\x1b" not in out
    assert ui.linkify("see app.py:2 now").startswith("see \x1b]8;;")
    assert ui.linkify_markdown("no file here") == "no file here"  # not a workspace file
