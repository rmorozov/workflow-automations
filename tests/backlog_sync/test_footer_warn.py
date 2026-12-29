"""backlog-sync footer --warn-only and footer-count, on synthetic messages and repositories."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from workflow_automations.backlog_sync.cli import main

LINKED = "Fix the scheduler\n\nTFS: #48213\nChange-Id: I0a1\n"
MISSING = "Fix the scheduler\n\nChange-Id: I0a1\n"
MALFORMED = "Fix the scheduler\n\nTFS: 48213\nChange-Id: I0a1\n"


def _message(tmp_path: Path, text: str | bytes) -> str:
    path = tmp_path / "msg"
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    return str(path)


# ---------------------------------------------------------------- --warn-only


@pytest.mark.parametrize(("text", "rule"), [(MISSING, "missing"), (MALFORMED, "malformed")])
def test_warn_only_reports_and_exits_0(tmp_path, capsys, text, rule):
    msg = _message(tmp_path, text)
    assert main(["footer", msg]) == 1  # BS-005 is unchanged without the flag
    assert f"error: [{rule}]" in capsys.readouterr().out
    assert main(["footer", msg, "--warn-only"]) == 0
    captured = capsys.readouterr()
    assert f"warning: [{rule}]" in captured.out
    assert "error:" not in captured.out
    assert "not blocked" in captured.err


def test_warn_only_is_quiet_on_a_good_footer(tmp_path, capsys):
    assert main(["footer", _message(tmp_path, LINKED), "--warn-only"]) == 0
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")


def test_warn_only_json(tmp_path, capsys):
    assert main(["footer", _message(tmp_path, MISSING), "--warn-only", "--format", "json"]) == 0
    assert [c["severity"] for c in json.loads(capsys.readouterr().out)] == ["warning"]


@pytest.mark.parametrize("flag", ["--warn-only", "--warn"])
@pytest.mark.parametrize(
    "extra", [["--no-such-option"], ["--snapshot", "BAD"], ["--release-iterations", "OS"]]
)
def test_warn_only_exits_0_on_bad_options_and_snapshots(tmp_path, capsys, flag, extra):
    bad = tmp_path / "bad.json"
    bad.write_text("{}", encoding="utf-8")
    extra = [str(bad) if arg == "BAD" else arg for arg in extra]
    assert main(["footer", _message(tmp_path, LINKED), flag, *extra]) == 0
    assert "warning: the commit footer was not checked" in capsys.readouterr().err


@pytest.mark.parametrize(
    "order",
    [
        ["footer", "MSG", "--warn-only=true"],
        ["--warn-only", "footer", "MSG"],
        ["--format", "json", "footer", "MSG", "--warn-only"],
    ],
)
def test_warn_only_exits_0_when_the_flag_is_misused(tmp_path, capsys, order):
    msg = _message(tmp_path, LINKED)
    assert main([msg if arg == "MSG" else arg for arg in order]) == 0
    assert "was not checked" in capsys.readouterr().err


def test_warn_only_does_not_call_an_empty_message_a_missing_footer(tmp_path, capsys):
    assert main(["footer", _message(tmp_path, "\n"), "--warn-only"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "message is empty" in captured.err


def test_warn_only_exits_0_without_a_message(tmp_path, capsys):
    assert main(["footer", str(tmp_path / "absent"), "--warn-only"]) == 0
    assert main(["footer", "--warn-only"]) == 0
    assert capsys.readouterr().err.count("was not checked") == 2


def test_warn_only_exits_0_on_an_unexpected_failure(tmp_path, capsys, monkeypatch):
    def fail(*_args):
        raise RuntimeError("boom")

    monkeypatch.setattr("workflow_automations.backlog_sync.footer.check_message", fail)
    assert main(["footer", _message(tmp_path, LINKED), "--warn-only"]) == 0
    assert "was not checked (RuntimeError: boom)" in capsys.readouterr().err


def test_warn_only_checks_a_message_that_is_not_utf8(tmp_path, capsys):
    msg = _message(tmp_path, "Исправить\n\nChange-Id: I0a1\n".encode("cp1251"))
    assert main(["footer", msg, "--warn-only"]) == 0
    assert "warning: [missing]" in capsys.readouterr().out


def test_warn_only_process_exits_0_when_the_reader_is_gone():
    """A real process: Python exits 120 when it cannot flush stdout at the end."""
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        done = subprocess.run(
            [
                sys.executable,
                "-m",
                "workflow_automations.backlog_sync",
                "footer",
                "-",
                "--warn-only",
            ],
            input="Исправить\n\nTFS: ы\n".encode("cp1251"),
            stdout=write_end,
            stderr=subprocess.PIPE,
            check=False,
        )
    finally:
        os.close(write_end)
    assert done.returncode == 0, done.stderr


def test_warn_only_reads_stdin(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(MISSING))
    assert main(["footer", "-", "--warn-only"]) == 0
    assert "warning: [missing]" in capsys.readouterr().out


# ---------------------------------------------------------------- footer-count


def _git(repo: Path, *args: str, message: bytes | None = None) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
    identity = ["-c", "user.name=Dev", "-c", "user.email=dev@example.com"]
    return subprocess.run(
        ["git", "-C", str(repo), *identity, *args],
        input=message,
        capture_output=True,
        check=True,
        env=env,
    ).stdout.decode()


def _commit(repo: Path, message: str | bytes) -> str:
    raw = message if isinstance(message, bytes) else message.encode()
    _git(repo, "commit", "-q", "--allow-empty", "--cleanup=verbatim", "-F", "-", message=raw)
    return _git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """base, then linked, missing, malformed, linked with a bad Compat, cp1251, and a merge."""
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _commit(path, "Base without a footer\n")
    _git(path, "tag", "base")
    shas = {"linked": _commit(path, LINKED)}
    shas["missing"] = _commit(path, MISSING)
    shas["malformed"] = _commit(path, MALFORMED)
    shas["compat"] = _commit(path, "Secret subject\n\nTFS: #1, #2\nCompat: maybe\n")
    _git(path, "checkout", "-q", "-b", "side", "base")
    shas["cp1251"] = _commit(path, "Исправить\n\nTFS: #7\n".encode("cp1251"))
    _git(path, "checkout", "-q", "main")
    _git(path, "merge", "-q", "--no-ff", "-m", "Merge side", "side")
    return path, shas


def test_count_matches_the_commits_and_leaves_merges_out(repo, capsys):
    path, shas = repo
    assert main(["footer-count", "base..main", "--repo", str(path), "--format", "json"]) == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    unlinked = {entry["commit"]: entry["status"] for entry in data.pop("unlinked")}
    assert unlinked == {shas["missing"]: "missing", shas["malformed"]: "malformed"}
    assert data == {
        "range": "base..main",
        "changes": 5,
        "linked": 3,
        "missing": 1,
        "malformed": 1,
        "shallow": False,
    }
    assert captured.err == ""


def test_count_text_and_list(repo, capsys):
    path, shas = repo
    summary = (
        "base..main: 2 of 5 changes not linked to a work item (40.0%): "
        "1 without a TFS footer, 1 with a malformed one\n"
    )
    assert main(["footer-count", "base..main", "--repo", str(path)]) == 0
    assert capsys.readouterr().out == summary
    assert main(["footer-count", "base..main", "--repo", str(path), "--list"]) == 0
    out = capsys.readouterr().out
    assert out.endswith(summary)
    assert f"{shas['missing']}\tmissing\n" in out
    assert f"{shas['malformed']}\tmalformed\n" in out
    assert len(out.splitlines()) == 3


def test_count_of_an_empty_range(repo, capsys):
    path, _ = repo
    assert main(["footer-count", "main..main", "--repo", str(path)]) == 0
    assert "0 of 0 changes not linked to a work item: 0 without" in capsys.readouterr().out


def test_count_ignores_git_dir_of_a_surrounding_hook(repo, tmp_path, capsys, monkeypatch):
    path, _ = repo
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
    assert main(["footer-count", "base..main", "--repo", str(path)]) == 0
    assert "2 of 5" in capsys.readouterr().out


def test_count_reports_a_shallow_clone(repo, tmp_path, capsys):
    path, _ = repo
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", "--depth", "2", path.as_uri(), str(clone))
    assert main(["footer-count", "main", "--repo", str(clone), "--format", "json"]) == 0
    captured = capsys.readouterr()
    assert "shallow clone" in captured.err
    assert json.loads(captured.out)["shallow"] is True


def test_count_survives_an_absurdly_long_id(repo, capsys):
    path, _ = repo
    _git(path, "tag", "before")
    _commit(path, f"Fix\n\nTFS: #{'1' * 5000}\n")
    assert main(["footer-count", "before..main", "--repo", str(path)]) == 0
    assert "1 with a malformed one" in capsys.readouterr().out


@pytest.mark.parametrize("revisions", ["no-such..main", "--output=x", ""])
def test_count_bad_range_is_usage_error(repo, revisions):
    path, _ = repo
    with pytest.raises(SystemExit) as exc:
        main(["footer-count", "--repo", str(path), "--", revisions])
    assert exc.value.code == 2


# ---------------------------------------------------------------- the README's Gerrit hook


@pytest.mark.skipif(not shutil.which("timeout"), reason="needs coreutils timeout")
def test_readme_hook_warns_and_never_rejects(repo, tmp_path):
    path, shas = repo
    readme = (Path(__file__).parents[2] / "README.md").read_text(encoding="utf-8")
    hook = tmp_path / "commit-received"
    hook.write_text("#!/bin/sh" + readme.split("#!/bin/sh")[1].split("```")[0], encoding="utf-8")
    tools = tmp_path / "bin"
    tools.mkdir()

    def run(newrev: str) -> str:
        env = dict(os.environ, PATH=f"{tools}{os.pathsep}/usr/bin{os.pathsep}/bin")
        args = ["--project", "p", "--newrev", newrev, "--cmdref", "refs/for/main"]
        done = subprocess.run(
            ["sh", str(hook), *args], cwd=path, env=env, capture_output=True, check=False
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.decode()

    run(shas["missing"])  # the tool is not installed
    tool = tools / "backlog-sync"
    tool.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" -m workflow_automations.backlog_sync "$@"\n',
        encoding="utf-8",
    )
    tool.chmod(0o755)
    assert "warning: [missing]" in run(shas["missing"])
    assert "warning: [malformed]" in run(shas["malformed"])
    assert run(shas["linked"]) == ""
    assert run("main") == ""  # a merge commit
    assert "[missing]" not in run("0" * 40)
    assert "[missing]" not in run("")
