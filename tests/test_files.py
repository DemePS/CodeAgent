"""File tools: approvals, diffs, refusals, self-protection, workspace confinement."""

import pytest

from seedagent import state
from seedagent.common import ToolError
from seedagent.config import PACKAGE_DIR
from seedagent.tools import files


def test_edit_shows_diff_and_applies_on_yes(workspace, ui):
    (workspace / "app.py").write_text("a = 1\nb = 2\n")
    ui.answers = ["yes"]
    result = files.tool_edit_file("app.py", "b = 2", "b = 3")
    assert "Modified app.py" in result
    assert (workspace / "app.py").read_text() == "a = 1\nb = 3\n"
    diff = ui.of("diff")[0]
    assert diff[1:4] == ("Modify", "app.py", 2)
    assert "-b = 2" in diff[4] and "+b = 3" in diff[4]
    assert ui.of("confirm")[0][1] == "Apply this change to app.py?"
    assert ("success", "Modified app.py") in ui.events


def test_edit_refused_passes_feedback_and_leaves_file(workspace, ui):
    (workspace / "app.py").write_text("x = 1\n")
    ui.answers = ["no", "use pathlib"]
    with pytest.raises(ToolError, match="use pathlib"):
        files.tool_edit_file("app.py", "x = 1", "x = 2")
    assert (workspace / "app.py").read_text() == "x = 1\n"
    assert ("failure", "app.py was not modified") in ui.events


def test_edit_detects_change_on_disk_while_waiting(workspace, ui):
    f = workspace / "app.py"
    f.write_text("a = 1\n")
    ui.answers = ["yes"]
    ui.on_confirm = lambda: f.write_text("a = 1\nmine = True\n")  # saved in the editor meanwhile
    with pytest.raises(ToolError, match="changed on disk"):
        files.tool_edit_file("app.py", "a = 1", "a = 2")
    assert f.read_text() == "a = 1\nmine = True\n"


def test_auto_mode_applies_without_asking(workspace, ui, monkeypatch):
    monkeypatch.setattr(state, "auto_mode", True)
    files.tool_write_file("new.py", "print(1)\n")
    assert (workspace / "new.py").exists()
    assert not ui.of("confirm")


def test_delete_always_asks_even_in_auto_mode(workspace, ui, monkeypatch):
    monkeypatch.setattr(state, "auto_mode", True)
    (workspace / "tmp.txt").write_text("x")
    ui.answers = ["no", ""]
    with pytest.raises(ToolError, match="NOT deleted"):
        files.tool_delete_file("tmp.txt")
    assert (workspace / "tmp.txt").exists()
    assert ui.of("confirm")[0][1] == "Delete tmp.txt?"


def test_paths_outside_workspace_are_refused(workspace):
    with pytest.raises(ToolError, match="outside the workspace"):
        files.tool_read_file("../secret.txt")
    with pytest.raises(ToolError, match="outside the workspace"):
        files.tool_write_file("../evil.py", "x")


def test_agent_never_modifies_its_own_package(workspace, monkeypatch):
    monkeypatch.setattr(state, "workspace", PACKAGE_DIR.parent)
    monkeypatch.setattr(state, "cwd", PACKAGE_DIR.parent)
    with pytest.raises(ToolError, match="own source code"):
        files.tool_write_file("seedagent/loop.py", "boom")


def test_delete_folder_refusals(workspace, ui):
    (workspace / "nested" / ".git").mkdir(parents=True)
    with pytest.raises(ToolError, match="git repository"):
        files.tool_delete_folder("nested")
    with pytest.raises(ToolError, match="root cannot be deleted"):
        files.tool_delete_folder(".")


def test_delete_folder_asks_and_moves_cwd_back(workspace, ui, monkeypatch):
    (workspace / "build" / "sub").mkdir(parents=True)
    (workspace / "build" / "a.txt").write_text("a")
    monkeypatch.setattr(state, "cwd", workspace / "build" / "sub")
    ui.answers = ["yes"]
    result = files.tool_delete_folder("..")
    assert not (workspace / "build").exists()
    assert state.cwd == workspace and "now the repository root" in result
    assert ui.of("panel")[0][3] == "danger"


def test_copy_folder_skips_git_and_never_overwrites(workspace, ui):
    (workspace / "tpl" / ".git").mkdir(parents=True)
    (workspace / "tpl" / "a.txt").write_text("a")
    ui.answers = ["yes"]
    files.tool_copy_path("tpl", "copy")
    assert (workspace / "copy" / "a.txt").exists() and not (workspace / "copy" / ".git").exists()
    with pytest.raises(ToolError, match="onto or into itself"):
        files.tool_copy_path("tpl", "tpl/inner")


def test_open_file_asks_first_and_launches_xdg_open(workspace, ui, monkeypatch):
    (workspace / "report.pdf").write_text("x")
    calls = []
    monkeypatch.setattr(files.sys, "platform", "linux")
    monkeypatch.setattr(files.shutil, "which", lambda name: "/usr/bin/xdg-open")
    monkeypatch.setattr(files.subprocess, "Popen", lambda cmd, **kw: calls.append((cmd, kw)))
    ui.answers = ["yes"]
    assert "Opened" in files.tool_open_file("report.pdf")
    assert ui.events[0][:2] == ("confirm", "Open report.pdf in its default application?")
    cmd, kw = calls[0]
    assert cmd == ["/usr/bin/xdg-open", str(workspace / "report.pdf")] and kw["start_new_session"]
    assert kw["stdin"] == kw["stdout"] == kw["stderr"] == files.subprocess.DEVNULL


def test_open_file_refused_raises_tool_error(workspace, ui, monkeypatch):
    (workspace / "a.txt").write_text("x")
    monkeypatch.setattr(files.subprocess, "Popen", lambda cmd, **kw: pytest.fail("should not open"))
    ui.answers = ["no"]
    with pytest.raises(ToolError, match="rejected"):
        files.tool_open_file("a.txt")


def test_open_file_uses_open_on_macos(workspace, ui, monkeypatch):
    (workspace / "a.txt").write_text("x")
    calls = []
    monkeypatch.setattr(files.sys, "platform", "darwin")
    monkeypatch.setattr(files.subprocess, "Popen", lambda cmd, **kw: calls.append((cmd, kw)))
    ui.answers = ["yes"]
    files.tool_open_file("a.txt")
    assert calls[0][0] == ["open", str(workspace / "a.txt")]


def test_open_file_uses_startfile_on_windows(workspace, ui, monkeypatch):
    (workspace / "a.txt").write_text("x")
    calls = []
    monkeypatch.setattr(files.sys, "platform", "win32")
    monkeypatch.setattr(files.os, "startfile", lambda p: calls.append(p), raising=False)
    ui.answers = ["yes"]
    files.tool_open_file("a.txt")
    assert calls == [workspace / "a.txt"]


def test_open_file_missing_or_folder_raises_tool_error(workspace, ui):
    (workspace / "sub").mkdir()
    with pytest.raises(ToolError, match="Not found"):
        files.tool_open_file("missing.txt")
    with pytest.raises(ToolError, match="a folder, not a file"):
        files.tool_open_file("sub")


def test_open_file_with_no_default_app_raises_tool_error(workspace, ui, monkeypatch):
    (workspace / "a.txt").write_text("x")
    monkeypatch.setattr(files.sys, "platform", "linux")
    monkeypatch.setattr(files.shutil, "which", lambda name: None)
    ui.answers = ["yes"]
    with pytest.raises(ToolError, match="Could not open"):
        files.tool_open_file("a.txt")


def test_grep_and_list(workspace):
    (workspace / "src").mkdir()
    (workspace / "src" / "m.py").write_text("def hello():\n    return 1\n")
    assert "src/m.py:1: def hello():" in files.tool_grep("def hello")
    assert "src/" in files.tool_list_directory(".")


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
def test_edits_keep_the_files_line_endings(workspace, ui, ending):
    # On Windows, writing in text mode would turn "\n" into "\r\n" (every line changed in git), and
    # "\r\n" read raw would become "\r\r\n". The file keeps its own line ending, on every platform.
    (workspace / "a.txt").write_bytes(ending.join([b"one", b"two", b"three", b""]))
    ui.answers = ["yes"]
    files.tool_edit_file("a.txt", "two", "TWO")
    assert (workspace / "a.txt").read_bytes() == ending.join([b"one", b"TWO", b"three", b""])


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
def test_a_copied_text_file_is_identical(workspace, ui, ending):
    (workspace / "src.txt").write_bytes(ending.join([b"total 642.00 EUR", b""]))
    ui.answers = ["yes"]
    files.tool_copy_path("src.txt", "copy.txt")
    assert (workspace / "copy.txt").read_bytes() == (workspace / "src.txt").read_bytes()


def test_a_new_file_uses_plain_newlines(workspace, ui):
    ui.answers = ["yes"]
    files.tool_write_file("new.txt", "a\nb\n")
    assert (workspace / "new.txt").read_bytes() == b"a\nb\n"


def test_read_file_reads_a_windows_1252_export_and_says_so(workspace):
    (workspace / "export.csv").write_bytes("Désignation;PU HT\nCafé équitable;12,50\n".encode("cp1252"))
    text = files.tool_read_file("export.csv")
    assert text.startswith("(this file is not UTF-8: read as Windows-1252)\n")
    assert "Désignation;PU HT" in text and "Café équitable;12,50" in text


def test_read_file_drops_the_byte_order_mark_and_refuses_binary(workspace):
    (workspace / "bom.csv").write_bytes("﻿Facture;Date\nF1;03/09/2026\n".encode("utf-8"))
    assert files.tool_read_file("bom.csv").splitlines()[0].split("\t")[1] == "Facture;Date"
    (workspace / "data.bin").write_bytes(b"\x81\x8d\x8f\x90\x9d")      # bytes Windows-1252 does not define
    with pytest.raises(ToolError, match="not a UTF-8 or Windows-1252"):
        files.tool_read_file("data.bin")


def test_grep_does_not_return_a_whole_minified_line_nor_an_unbounded_result(workspace):
    (workspace / "bundle.js").write_text("var a=1;" + "comptable " * 100_000 + "\n")          # one line of 1 MB
    result = files.tool_grep("comptable")
    assert "bundle.js:1:" in result and "line cut" in result and "var a=1;" in result      # the long line is cut, not dropped
    assert len(result) < 1_000
    (workspace / "notes.txt").write_text("\n".join(f"comptable line {i} " + "x" * 200 for i in range(400)) + "\n")
    assert len(files.tool_grep("comptable")) < 60_000                                       # bounded, whatever the files hold


# --- secrets never reach code the model wrote -----------------------------------------------------------------------------
def test_the_environment_of_model_code_holds_no_secret(monkeypatch):
    from seedagent import config
    from seedagent.common import scrubbed_env
    config.clear()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek-secret-value-1234567890")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret-value-1234567890")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_" + "a" * 30)
    monkeypatch.setenv("MY_SERVICE_PASSWORD", "hunter2")
    monkeypatch.setenv("SOME_VARIABLE", "the value is sk-deepseek-secret-value-1234567890 inside")   # the key under a harmless name
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.setenv("KEPT_SETTING", "fine")
    env = scrubbed_env()
    for name in ("DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY", "GITHUB_TOKEN", "MY_SERVICE_PASSWORD", "SOME_VARIABLE", "AWS_SECRET_ACCESS_KEY"):
        assert name not in env, name
    assert env["KEPT_SETTING"] == "fine" and any(name.upper() == "PATH" for name in env)
    monkeypatch.setenv("GITHUB_WORKSPACE", "/home/runner/work/some/project")        # a path, not a secret: not a reason to drop others
    monkeypatch.setenv("WORKDIR_COPY", "/home/runner/work/some/project/sub")
    assert scrubbed_env()["WORKDIR_COPY"] == "/home/runner/work/some/project/sub" and "GITHUB_WORKSPACE" not in scrubbed_env()


def test_run_python_cannot_read_the_key_and_its_output_is_redacted(workspace, monkeypatch):
    from seedagent import config, state
    from seedagent.tools import python_runner
    config.clear()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek-secret-value-1234567890")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret-value-1234567890")
    monkeypatch.setattr(state, "always_allow_python", True)
    (workspace / "show.py").write_text(
        "import os\nprint('seen:', os.environ.get('DEEPSEEK_API_KEY'), os.environ.get('ANTHROPIC_API_KEY'))\n"
        "print('typed:', 'sk-deepseek-secret-value-' + '1234567890')\n")   # the model can also build the key itself
    out = python_runner.tool_run_python(args=["show.py"])
    assert "seen: None None" in out
    assert "sk-deepseek-secret-value-1234567890" not in out and "sk-ant-secret" not in out
