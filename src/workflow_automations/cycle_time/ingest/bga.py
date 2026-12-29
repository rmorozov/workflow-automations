"""Read what ``bga`` captured of one BuildStream build, for the build part of a timeline.

``bga`` (rmorozov/buildstream-graph-analysis) writes a run directory with ``run-context.json``
(``run-context/v9``) and ``trace.json`` (``trace/v9``), or packs it into a
``*.bga-bundle.tar.gz``. ``excerpt`` keeps the members used here, so a landed capture is small
and names no host; ``parse`` turns a landed excerpt into a ``Capture``. The analysis of a
build stays with bga: this module only says when BuildStream ran and what it was busy with.
"""

from __future__ import annotations

import hashlib
import json
import tarfile
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CONTEXT, TRACE = "run-context.json", "trace.json"
BUNDLE_SUFFIX = ".tar.gz"
_BUNDLE_MANIFEST = "bundle.json"
_BUNDLE_RUN = "capture/run/"
_MAX_BYTES = 256 << 20
_CONTEXT_KEYS = (
    "wall_clock",
    "queue_seam",
    "queue_summary",
    "build_class",
)
_PART_KEYS = {"build_outcome": ("failed_count", "interrupted"), "jobserver": ("mode", "ceiling")}
# bga's own rule: any other source, or none, is not a moment the build really started.
_START_SOURCES = ("log_timestamp", "operator_declared")
# Highest first: what BuildStream was busy with while tasks of several kinds ran.
_PHASE_OF = {"BUILD": "build", "FETCH": "fetch", "PULL": "fetch", "TRACK": "fetch", "PUSH": "push"}
_PHASES = ("build", "fetch", "push")
OTHER = "other"
# The scheduler's pauses between tasks; a shorter one stays with the phase before it.
_SHORT_GAP_US = 1_000_000
_LONGEST = 5
_LATEST_US = 1 << 52  # in 2112


class CaptureError(ValueError):
    """A capture that can't be read or placed on a timeline."""


@dataclass(frozen=True)
class Capture:
    """One BuildStream invocation. Times are microseconds since the epoch, UTC.

    ``phases`` (kind, start, end) partition start to end. A count is None when bga did
    not record it.
    """

    path: str
    start: int
    end: int
    phases: tuple[tuple[str, int, int], ...]
    longest: tuple[tuple[str, int], ...]
    built: int | None = None
    cached: int | None = None
    failed: int | None = None
    interrupted: bool | None = None
    queue_wait: int | None = None
    build_class: str | None = None
    jobserver: str | None = None


# ------------------------------------------------------------------------ walk time


def excerpt(path: Path, base: Path) -> tuple[dict[str, Any], str]:
    """The members of a capture used here, and the SHA-256 of its two files.

    ``path`` is a ``run-context.json`` with ``trace.json`` beside it, or a bundle. Nothing
    outside ``base`` is read.
    """
    if path.name.endswith(BUNDLE_SUFFIX):
        context_bytes, trace_bytes = _from_bundle(path)
    elif path.name == CONTEXT:
        trace = path.with_name(TRACE)
        if not trace.is_file():
            raise CaptureError(f"no {TRACE} beside it")
        if not trace.resolve().is_relative_to(base):
            raise CaptureError(f"{TRACE} links outside the run's directory")
        context_bytes, trace_bytes = _bounded(path), _bounded(trace)
    else:
        raise CaptureError(f"neither {CONTEXT} nor a *{BUNDLE_SUFFIX} bundle")
    context, trace_data = _object(context_bytes, CONTEXT), _object(trace_bytes, TRACE)
    kept: dict[str, Any] = {key: context[key] for key in _CONTEXT_KEYS if key in context}
    for name, keys in _PART_KEYS.items():
        part = context.get(name)
        if isinstance(part, dict):
            kept[name] = {key: part[key] for key in keys if key in part}
    spans = trace_data.get("spans")
    if not isinstance(spans, list) or not all(isinstance(span, dict) for span in spans):
        raise CaptureError(f"{TRACE} has no list of spans")
    rows = [[span.get(key) for key in ("task_key", "ts_us", "dur_us", "status")] for span in spans]
    result = {"context": kept, "spans": rows}
    try:
        # What the store would refuse: NaN, or half a character from a bad CI variable. There
        # it would stop the whole walk.
        json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError) as exc:
        raise CaptureError(f"it holds a value that can't be stored ({type(exc).__name__})") from exc
    return result, hashlib.sha256(context_bytes + b"\0" + trace_bytes).hexdigest()


def _bounded(path: Path) -> bytes:
    if path.stat().st_size > _MAX_BYTES:
        raise CaptureError(f"{path.name} is over {_MAX_BYTES >> 20} MiB")
    return path.read_bytes()


def _from_bundle(path: Path) -> tuple[bytes, bytes]:
    """The two files, read in a stream: they come before the large members of a bundle."""
    wanted = {_BUNDLE_MANIFEST, _BUNDLE_RUN + CONTEXT, _BUNDLE_RUN + TRACE}
    found: dict[str, bytes] = {}
    try:
        with tarfile.open(path, mode="r|gz") as archive:
            for member in archive:
                if member.name in wanted and member.isfile():
                    if member.size > _MAX_BYTES:
                        raise CaptureError(f"{member.name} is over {_MAX_BYTES >> 20} MiB")
                    found[member.name] = archive.extractfile(member).read()
                    if len(found) == len(wanted):
                        break
    except CaptureError:
        raise
    except Exception as exc:  # tarfile also raises plain ValueError and TypeError on damage
        raise CaptureError(f"not a readable bundle: {exc}") from exc
    if len(found) < len(wanted):
        raise CaptureError(f"the bundle has no {', '.join(sorted(wanted - set(found)))}")
    if "key_fingerprint" in _object(found[_BUNDLE_MANIFEST], _BUNDLE_MANIFEST):
        raise CaptureError("an anonymized bundle; its times are shifted")
    return found[_BUNDLE_RUN + CONTEXT], found[_BUNDLE_RUN + TRACE]


def _object(body: bytes, name: str) -> dict[str, Any]:
    try:
        data = json.loads(body)
    except (ValueError, RecursionError) as exc:  # also a number with too many digits
        raise CaptureError(f"{name} is not JSON") from exc
    if not isinstance(data, dict):
        raise CaptureError(f"{name} is not a JSON object")
    return data


# ------------------------------------------------------------------------ read time


def parse(path: str, landed: Mapping[str, Any]) -> Capture:
    """A landed excerpt as a ``Capture``; refuses one without measured bounds."""
    context = landed["context"]
    clock = _dict(context.get("wall_clock"))
    start, end = clock.get("start_us"), clock.get("end_us")
    if not (_count(start) and _count(end)):
        raise CaptureError("it has no wall clock")
    source = clock.get("start_us_source")
    if source not in _START_SOURCES:
        raise CaptureError(f"its start is not a measured time (source {source!r})")
    if end <= start:
        raise CaptureError("it ends before it starts")
    tasks = []
    for key, at, duration, _ in landed["spans"]:
        parts = key.split("|") if isinstance(key, str) else []
        if len(parts) < 3 or not (_count(at) and _count(duration)):
            raise CaptureError(f"{TRACE} has a span without a task key or with an unusable time")
        tasks.append((parts[0], parts[1], at, at + duration))
    totals: dict[str, int] = defaultdict(int)
    for element, kind, since, until in tasks:
        if kind == "BUILD":
            totals[element] += until - since
    took_time = [pair for pair in totals.items() if pair[1]]
    longest = sorted(took_time, key=lambda pair: (-pair[1], pair[0]))[:_LONGEST]
    outcome = _dict(context.get("build_outcome"))
    queue = _dict(_dict(context.get("queue_summary")).get("build"))
    interrupted = outcome.get("interrupted")
    return Capture(
        path=path,
        start=start,
        end=end,
        phases=tuple(_phases(((k, a, b) for _, k, a, b in tasks), start, end)),
        longest=tuple(longest),
        built=_known(queue.get("processed")),
        cached=_known(queue.get("skipped")),
        failed=_known(outcome.get("failed_count")),
        interrupted=interrupted if isinstance(interrupted, bool) else None,
        queue_wait=_known(_dict(context.get("queue_seam")).get("queue_wait_us")),
        build_class=_class_text(_dict(context.get("build_class"))),
        jobserver=_jobserver_text(_dict(context.get("jobserver"))),
    )


def _phases(
    tasks: Iterable[tuple[str, int, int]], start: int, end: int
) -> list[tuple[str, int, int]]:
    """Cut start to end where a task starts or ends; each piece is the first of
    ``_PHASES`` with a running task, else ``other``. Equal neighbours merge."""
    steps: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for kind, since, until in tasks:
        phase = _PHASE_OF.get(kind)
        since, until = max(since, start), min(until, end)
        if phase is not None and since < until:
            steps[since][phase] += 1
            steps[until][phase] -= 1
    running: dict[str, int] = defaultdict(int)
    pieces: list[tuple[str, int, int]] = []
    cuts = sorted({start, end, *steps})
    for at, until in zip(cuts, cuts[1:], strict=False):
        for phase, change in steps.get(at, {}).items():
            running[phase] += change
        kind = next((p for p in _PHASES if running[p]), OTHER)
        short = kind == OTHER and until - at < _SHORT_GAP_US and until < end
        if pieces and (short or pieces[-1][0] == kind):
            pieces[-1] = (pieces[-1][0], pieces[-1][1], until)
        else:
            pieces.append((kind, at, until))
    return pieces


def _count(value: Any) -> bool:
    """A count or a time a clock can show: a damaged one is no datetime."""
    return type(value) is int and 0 <= value < _LATEST_US


def _known(value: Any) -> int | None:
    return value if _count(value) else None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _class_text(declared: Mapping[str, Any]) -> str | None:
    """``review arch=aarch64``: the type, then the variant in name order."""
    parts = [str(declared["type"])] if declared.get("type") else []
    parts += [f"{name}={value}" for name, value in sorted(_dict(declared.get("variant")).items())]
    return " ".join(parts) or None


def _jobserver_text(record: Mapping[str, Any]) -> str | None:
    """``off``, ``auto`` or the pinned number of tokens, as bga labels it."""
    mode = record.get("mode")
    if mode == "n":
        return str(record.get("ceiling") or "n")
    return mode if isinstance(mode, str) and mode else None
