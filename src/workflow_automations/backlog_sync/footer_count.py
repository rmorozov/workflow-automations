"""Count the changes in a git revision range that no `TFS:` footer links to a work item.

Rules in docs/specs/backlog-sync.md#commit-footers. The repository is only read, and the
report names commits by hash, never by subject: a subject may be restricted text.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from workflow_automations.ado_common.trailers import TFS, parse_trailers

LINKED = "linked"
MISSING = "missing"
MALFORMED = "malformed"

# Set by git and by Gerrit for hooks; they would override --repo.
_GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY")


class CountError(ValueError):
    """The range cannot be read."""


@dataclass
class FooterCount:
    revisions: str
    linked: int = 0
    unlinked: list[tuple[str, str]] = field(default_factory=list)  # (commit, status)
    shallow: bool = False

    def count(self, status: str) -> int:
        return sum(1 for _, found in self.unlinked if found == status)

    @property
    def changes(self) -> int:
        return self.linked + len(self.unlinked)


def footer_status(message: str) -> str:
    """`linked` with at least one usable ID, else `malformed` if a footer was tried."""
    try:
        trailers = parse_trailers(message)
    except ValueError:  # an ID with more digits than Python converts
        return MALFORMED
    if trailers.tfs:
        return LINKED
    if any(problem.footer == TFS for problem in trailers.problems):
        return MALFORMED
    return MISSING


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_DROP}
    try:
        done = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, check=True, env=env
        )
    except FileNotFoundError as exc:
        raise CountError("git is not installed") from exc
    except subprocess.CalledProcessError as exc:
        err = exc.stderr.decode("utf-8", "replace").strip()
        raise CountError(f"git {args[0]} in {repo}: {err}") from exc
    return done.stdout.decode("utf-8", "replace")


def count_footers(repo: Path, revisions: str) -> FooterCount:
    """Classify every non-merge commit of `revisions` (`A..B`, or a revision and its history)."""
    if not revisions or revisions.startswith("-"):
        raise CountError(f"{revisions!r} is not a revision range")
    log = _git(
        repo,
        "log",
        "-z",
        "--no-merges",
        "--no-show-signature",
        "--encoding=UTF-8",
        "--format=%H%n%B",
        revisions,
        "--",
    )
    result = FooterCount(revisions)
    for record in log.split("\0"):
        if not record:
            continue
        commit, _, message = record.partition("\n")
        status = footer_status(message)
        if status == LINKED:
            result.linked += 1
        else:
            result.unlinked.append((commit, status))
    result.shallow = _git(repo, "rev-parse", "--is-shallow-repository").strip() == "true"
    return result


def render_count(result: FooterCount, fmt: str, listed: bool = False) -> str:
    missing, malformed = result.count(MISSING), result.count(MALFORMED)
    if fmt == "json":
        data = {
            "range": result.revisions,
            "changes": result.changes,
            "linked": result.linked,
            "missing": missing,
            "malformed": malformed,
            "shallow": result.shallow,
            "unlinked": [{"commit": c, "status": s} for c, s in result.unlinked],
        }
        return json.dumps(data, indent=2) + "\n"
    lines = [f"{commit}\t{status}" for commit, status in result.unlinked] if listed else []
    share = f" ({100 * len(result.unlinked) / result.changes:.1f}%)" if result.changes else ""
    lines.append(
        f"{result.revisions}: {len(result.unlinked)} of {result.changes} changes not linked to a "
        f"work item{share}: {missing} without a TFS footer, {malformed} with a malformed one"
    )
    return "\n".join(lines) + "\n"
