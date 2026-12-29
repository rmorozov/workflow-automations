"""``cycle-time item ID``: refresh one work item, draw its timeline, list its missing links.

It puts ``land``, ``normalize`` and ``trace`` together for one Task or Bug and reads the
options files of the first two, so it has no source settings of its own. The refresh asks
only for what concerns the item and lands it in the same store, as runs that only a later
``item`` for the same ID reads (``LandingStore.open(item=)``): a partial landing must not
make the rest of the store look fresh to ``normalize``.

This module needs the ``cycle-time-ingest`` extra, like the two commands it builds on.
See docs/specs/cycle-time.md#item-command.
"""

from __future__ import annotations

import argparse
import dataclasses
import secrets
import sqlite3
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..ado_common import options
from . import execution_view, landing, model, normalizing, perfetto
from .cli import _prefix, _write
from .ingest import ado, gerrit, logs, pipelines
from .landing import SettingsError, listed
from .normalize import LinkedTopic, NormalizeError, linked_topics
from .spans import Result, compute
from .store import LandingError, LandingStore

HOUR = 3600 * model.SECOND
# Used when the item's own creation date can't be read: before any review of interest.
_LONG_AGO = datetime(2000, 1, 1, tzinfo=UTC)


# ------------------------------------------------------------------------ settings


def _item_id(text: str) -> int:
    digits = text.removeprefix("#")
    if not (digits.isascii() and digits.isdecimal()) or int(digits) < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is not a work item ID")
    return int(digits)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cycle-time item",
        description="Refresh one Task's or Bug's data, write its timeline for the Perfetto UI"
        " and list the links that are missing for it. Exit code 1: a source could not be"
        " refreshed, and the timeline shows what the store already had.",
        allow_abbrev=False,
    )
    parser.add_argument("id", type=_item_id, metavar="ID", help="work item ID")
    parser.add_argument(
        "--normalize-options",
        type=Path,
        metavar="FILE",
        required=True,
        help="options file of cycle-time normalize; its output, salt and as-of are not used",
    )
    parser.add_argument(
        "--land-options",
        type=Path,
        metavar="FILE",
        help="options file of cycle-time land; its sources are asked for this work item only."
        " Without it nothing is fetched and the store is only read",
    )
    parser.add_argument(
        "--view",
        type=Path,
        metavar="DIR",
        help="backlog-sync execution view: gives the title's tier and the SRS link",
    )
    parser.add_argument(
        "--decomposition-prefix",
        type=_prefix,
        default=model.DECOMPOSITION_PREFIX,
        metavar="TEXT",
        help="title prefix of Tasks that produce Tasks, any case (default: %(default)s)",
    )
    parser.add_argument(
        "-o", "--output", type=Path, metavar="FILE", help="trace file (default: wi-ID.trace.json)"
    )
    parser.add_argument("--overwrite", action="store_true", help="replace an existing trace file")
    return parser


def _read_options(command: Any, name: str, path: Path) -> argparse.Namespace:
    """The options file of another command, read by that command's own parser."""
    parser = command._parser()
    root = parser[0] if isinstance(parser, tuple) else parser
    args, _ = options.parse(root, [name, "--options", str(path)])
    return args


def _land_settings(path: Path, now: datetime) -> tuple[argparse.Namespace, landing.Settings]:
    args = _read_options(landing, "land", path)
    if args.store is None:
        raise SettingsError(f"--land-options {path} has no store")
    # The item decides the window. This one only satisfies the check.
    args.since, args.until = "1d", None
    return args, landing.settings_from(args, now)


def _check_output(output: Path, overwrite: bool, inputs: Iterable[argparse.Namespace]) -> None:
    for args in inputs:
        for name, value in vars(args).items():
            if not isinstance(value, Path) or name == "output":
                continue
            taken = [value] + [Path(f"{value}{end}") for end in ("-wal", "-shm")]
            if output.resolve() in [path.resolve() for path in taken]:
                raise SettingsError(f"--output would replace the --{name.replace('_', '-')} file")
        view = getattr(args, "view", None)
        if view is not None and view.resolve() in output.resolve().parents:
            raise SettingsError("--output is inside the --view directory")
    if output.is_dir() or not output.parent.is_dir():
        raise SettingsError(f"{output} is not a file in an existing directory")
    if output.exists() and not overwrite:
        raise SettingsError(f"{output} exists; pass --overwrite to replace it")


# ------------------------------------------------------------------------- refresh


class _Refresh:
    """Fetches what concerns one work item. Each source builds on the ones before it, and
    on what the store already had when one of them fails."""

    def __init__(
        self,
        wi_id: int,
        store: LandingStore,
        land: landing.Settings,
        args: argparse.Namespace,
        settings: normalizing.Settings,
    ):
        self.id = wi_id
        self.store = store
        self.land = land
        self.args = args  # of normalize
        self.settings = settings

    def run(self, note: Callable[[str], None]) -> list[landing.Outcome]:
        steps = (
            (landing.WORK_ITEMS, self.land.work_items, self._work_items),
            (landing.GERRIT, self.land.gerrit, self._gerrit),
            (landing.PIPELINES, self.land.pipelines, self._pipelines),
            (landing.LOGS, self.land.logs, self._logs),
        )
        return landing.run_steps([(n, step) for n, source, step in steps if source], note)

    def _topics(self) -> list[LinkedTopic]:
        return linked_topics(self.store, self.id, normalizing.reuse_gap(self.args))

    def _topic_keys(self) -> tuple[str, ...]:
        return normalizing.topic_keys(self.args)

    def _landed_item(self) -> ado.LandedItem | None:
        with self.store.snapshot():
            found = self.store.history(ado.SOURCE, ado.KIND, self.id)
        return ado.parse_payload(found[-1].json(), str(self.id)) if found else None

    def _created(self) -> datetime:
        """No commit can name the item before it exists, so searches start here."""
        item = self._landed_item()
        dates = [item.current(ado.FIELD_CREATED)] if item else []
        dates += [change.changed_date for change in item.fields] if item else []
        for date in dates:
            try:
                return pipelines.parse_time(str(date), "creation date")
            except pipelines.IngestError:
                continue
        return _LONG_AGO

    def _work_items(self) -> tuple[str, list[str]]:
        source = self.land.work_items
        problems = []
        with landing.ado_clients(source.url, self.land.cert_dir) as clients:
            client = clients.get_work_item_tracking_client()

            def land(ids: list[int]) -> ado.LandResult:
                return ado.land(
                    self.store, client, ids=ids, fields=source.fields, project=source.project
                )

            if land([self.id]).missing:
                raise LookupError(f"work item {self.id} is missing or unreadable")
            # What it links to tells whether it traces to a requirement.
            linked = sorted(_link_targets(self._landed_item()))
            count = 0
            if linked:
                try:
                    result = land(linked)
                except Exception as exc:  # one neighbour's title must not cost the item
                    problems.append(f"linked work items not read: {landing.reason(exc)}")
                else:
                    count = len(result.landed)
                    if result.missing:
                        problems.append(f"missing or unreadable: {listed(result.missing)}")
        return f"work item {self.id} and {count} linked", problems

    def _gerrit(self) -> tuple[str, list[str]]:
        """Search by the item's ID, then by the names of the topics found, until no new
        name turns up: a renamed topic leads to another one. ``topic:`` sees only the
        current topic; a former one is in Gerrit's own message about the rename."""
        source = self.land.gerrit
        since = self._created()
        known = [f"change:{n}" for topic in self._topics() for n in topic.changes]
        wi = f"wi-{self.id}"
        terms = [f'message:"{self.id}"', f'topic:"{wi}"', f'intopic:"{wi}"']
        terms += [f'comment:"Topic changed from {wi}"', f'comment:"Topic {wi}"', *known]
        asked: set[str] = set()
        with landing.gerrit_transport(source, self.land.cert_dir) as transport:
            while terms:
                gerrit.ingest(
                    self.store,
                    transport,
                    since,
                    self.land.until,
                    f"({' OR '.join(terms)})",
                    page_size=source.page_size,
                    base_url=source.url,
                )
                topics = self._topics()
                names = {name for topic in topics for name in topic.names} - asked
                asked |= names
                terms = []
                for name in sorted(names):
                    terms.append(f"topic:{_quoted(name)}")
                    terms.append(f"comment:{_quoted(f'Topic changed from {name} to')}")
                    terms.append(f"comment:{_quoted(f'Topic {name} removed')}")
        changes = sum(len(topic.changes) for topic in topics)
        return f"{changes} changes in {len(topics)} topics link the work item", []

    def _pipelines(self) -> tuple[str, list[str]]:
        source = self.land.pipelines
        topics = self._topics()
        with landing.ado_clients(source.url, self.land.cert_dir) as clients:
            count = pipelines.land_topic_runs(
                self.store,
                clients.get_build_client(),
                source.project,
                {name for topic in topics for name in topic.names},
                min_time=min([topic.start for topic in topics], default=self.land.until),
                max_time=self.land.until,
                definitions=self.settings.definitions,
                topic_keys=self._topic_keys(),
            )
        return f"{count} new or unfinished review runs", []

    def _logs(self) -> tuple[str, list[str]]:
        source = self.land.logs
        landing.check_share(source.root)
        names = {name for topic in self._topics() for name in topic.names}
        with self.store.snapshot():
            landed, _ = pipelines.read_runs(
                self.store, self.settings.definitions, topic_keys=self._topic_keys()
            )
        runs = [run for run in landed if run.gate and run.topic in names]
        walk = logs.land_logs(self.store, source.root, source.rules, runs)
        problems = list(walk.problems)
        if walk.missing_dirs:
            problems.append(f"runs without a directory: {listed(walk.missing_dirs)}")
        return f"{walk.runs} runs walked, {walk.excerpts} log excerpts", problems


def _quoted(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _link_targets(item: ado.LandedItem | None) -> set[int]:
    """The work items it links to now."""
    links: set[tuple[str | None, int]] = set()
    for link in item.links if item else ():
        if link.target_id is not None:
            change = links.add if link.action == "added" else links.discard
            change((link.rel, link.target_id))
    return {target for _, target in links}


# ------------------------------------------------------------------- missing links


def missing_links(
    result: Result,
    topics: list[dict[str, Any]],
    requirements: set[int],
    targets: set[int],
    log_times: bool,
) -> list[str]:
    """What keeps the item from being traced end to end, each with what would fix it.

    ``topics`` are the normalized code topics that link the item, ``targets`` the work items
    it links to and ``requirements`` the known requirements and scope items.
    """
    item = result.item
    found = []
    if item.type == "Task" and not item.srs_linked and not targets & requirements:
        text = "no link to a requirement"
        if targets:
            text += f"; it links to {listed(sorted(targets))}, not known as requirements"
        found.append(text)
    if not topics and result.activity != "decomposition":
        found.append(
            f"no review: no commit message has a 'TFS: #{item.id}' footer and no topic is"
            f" named wi-{item.id}"
        )
    for topic in topics:
        found += _topic_gaps(result, topic, log_times)
    if item.srs_linked and item.type == "Bug":
        found.append("nightlies are not read here, so waiting for one shows as close_lag")
    return found


def _topic_gaps(result: Result, topic: dict[str, Any], log_times: bool) -> list[str]:
    wi_id = result.item.id
    found = []
    numbers = listed([c["number"] for c in topic["changes"]])
    (link,) = [link for link in topic["links"] if link["wi_id"] == wi_id]
    if link["link_source"] == "topic_name":
        found.append(
            f"change {numbers}: linked by the topic name only; add a 'TFS: #{wi_id}' footer"
        )
    if "name" not in topic:
        found.append(f"change {numbers}: has no topic, so no build can be linked to it")
    elif not topic["builds"]:
        found.append(f"topic {topic['name']}: no review build is linked to it")
    rules = result.label_rules
    for change in topic["changes"] if rules is not None else ():
        if not any(event["kind"] == "merged" for event in change["events"]):
            continue
        voted = {e.get("label") for e in change["events"] if e["kind"] == "vote"}
        silent = sorted(rules.required(change["repo"], change["branch"]) - voted)
        if silent:
            found.append(f"change {change['number']}: merged without a vote on {', '.join(silent)}")
    for build in topic["builds"]:
        if build.get("result") not in ("pass", "fail"):
            continue
        name = f"build {build['id']}"
        joins = build.get("tested_links") or []
        fix = f"CI should write 'build-run-id: {build['id']}' in its comments"
        if not joins:
            found.append(f"{name}: no CI comment names it, so what it tested is unknown; {fix}")
        elif by_time := [join["change"] for join in joins if join["link_source"] == "time"]:
            found.append(f"{name}: linked to change {listed(by_time)} by time only; {fix}")
        elif rules is not None and build["result"] == "pass" and "labels" not in build:
            found.append(
                f"{name}: the comments that name it cast no vote, so its labels are unknown"
            )
        if log_times and build["ts_source"] != "log":
            found.append(f"{name}: start or finish not found in its logs; the pipeline's is used")
    return found


# About the settings or the whole store, not about one item.
_GENERAL = ("builds with log times", "work items that reviews link", "--spec-repo ")


def _concerns(problem: str, wi_id: int, topics: list[dict[str, Any]]) -> bool:
    """Whether a normalizer problem is about this item."""
    if problem.startswith(_GENERAL):
        return False
    if problem.startswith("definition "):  # an unmapped pipeline may be the missing gate
        return any(not topic["builds"] for topic in topics)
    subject = problem.split(":", 1)[0].split()
    if not subject:
        return False
    names = {repr(name) for t in topics for name in (t.get("name"), *t.get("aliases", ())) if name}
    if subject[0] == "work" and problem.startswith("work item ") and subject[2].isdecimal():
        return int(subject[2]) == wi_id
    if subject[0] == "change":
        numbers = {str(c["number"]) for t in topics for c in t["changes"]}
        return subject[1] in numbers or f"TFS #{wi_id} " in problem
    if subject[0] == "build":
        if "no CI comment names changes" in problem:
            builds = {str(b["id"]) for t in topics for b in t["builds"] if b.get("tested_links")}
        else:
            builds = {str(b["id"]) for t in topics for b in t["builds"]}
        return subject[1] in builds or any(name in problem for name in names)
    if subject[0].startswith("topic-"):
        return subject[0] in {t["id"] for t in topics}
    return True


# -------------------------------------------------------------------------- report


def _hours(duration: int) -> str:
    return f"{duration / HOUR:.1f} h"


def report(result: Result, topics: list[dict[str, Any]], data_end: str) -> list[str]:
    item = result.item
    lines = [f"work item {item.id}: {item.type}, {item.states[-1].state}, data end {data_end}"]
    if result.cycle_start is not None:
        flags = f" ({', '.join(sorted(result.flags))})" if result.flags else ""
        lines.append(
            f"cycle: {_hours(result.cycle_time or 0)}, {model.format_time(result.cycle_start)}"
            f" to {model.format_time(result.cycle_end)}{flags}"
        )
        kinds: Counter[str] = Counter()
        for span in result.spans:
            kinds[span.kind] += span.duration
        if kinds:
            lines.append(
                "spans: " + ", ".join(f"{kind} {_hours(d)}" for kind, d in kinds.most_common())
            )
    lines.append(
        f"linked: {len(topics)} topics, {sum(len(t['changes']) for t in topics)} changes,"
        f" {sum(len(t['builds']) for t in topics)} builds"
    )
    return lines


def _draw(
    args: argparse.Namespace,
    normalize_args: argparse.Namespace,
    settings: normalizing.Settings,
    store: LandingStore,
    view: execution_view.ExecutionView | None,
) -> None:
    """Write the trace and print the report."""
    # The trace shows no reviewer, so the pseudonyms need no lasting salt.
    normalized, warnings = normalizing.run(
        normalize_args, settings, store, secrets.token_bytes(normalizing.SALT_BYTES)
    )
    data = model.load(normalized.data)
    if args.id in normalized.removed:
        print(f"work item {args.id}: Removed, data end {normalized.data['as_of']}")
        print("timeline: not written, because a Removed work item is not measured")
        return
    if args.id in data.spec_items:
        raise SettingsError(
            f"work item {args.id} is a {data.spec_items[args.id].type}; only an item with a"
            " cycle, such as a Task or a Bug, has a timeline"
        )
    if args.id not in data.work_items:
        about = [w for w in warnings if w.startswith(f"work item {args.id}:")]
        hint = "" if args.land_options else "; --land-options fetches it"
        raise SettingsError("; ".join(about) or f"work item {args.id} is not in {store.path}{hint}")
    if view is not None:
        data = execution_view.attach(data, view).data
    data = dataclasses.replace(data, work_items={args.id: data.work_items[args.id]})
    (result,) = compute(data, args.decomposition_prefix)
    topics = [
        t for t in normalized.data["topics"] if args.id in t["wi_ids"] and t.get("role") != "spec"
    ]
    landed = store.history(ado.SOURCE, ado.KIND, args.id)
    targets = _link_targets(ado.parse_payload(landed[-1].json(), str(args.id)))
    for warning in warnings:
        if _concerns(warning, args.id, topics):
            print(f"warning: {warning}", file=sys.stderr)
    drawn = result.cycle_start is not None
    if drawn:
        _write(perfetto.dumps([result]), args.output, args.overwrite)
    for line in report(result, topics, normalized.data["as_of"]):
        print(line)
    gaps = missing_links(
        result,
        topics,
        set(data.spec_items) | set(settings.spec_uids),
        targets,
        log_times=settings.rules is not None,
    )
    print(f"missing links: {len(gaps) or 'none'}")
    for gap in gaps:
        print(f"- {gap}")
    if drawn:
        print(f"timeline: {args.output} (open it in https://ui.perfetto.dev)")
    else:
        print("timeline: not written, because the work item was never Active")


def main(argv: Sequence[str], clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:
    args = _parser().parse_args(argv[1:])
    args.output = args.output or Path(f"wi-{args.id}.trace.json")
    complete = True
    try:
        normalize_args = _read_options(normalizing, "normalize", args.normalize_options)
        land_args = land = None
        if args.land_options:
            land_args, land = _land_settings(args.land_options, clock())
            if normalize_args.store and normalize_args.store.resolve() != land.store.resolve():
                raise SettingsError("the two options files name different stores")
            normalize_args.store = land.store
            if normalize_args.as_of:
                raise SettingsError("as-of in --normalize-options doesn't go with --land-options")
        if normalize_args.store is None:
            raise SettingsError(f"--normalize-options {args.normalize_options} has no store")
        settings = normalizing.settings_from(normalize_args)
        if land is not None and land.pipelines is not None:
            normalizing.check_gate(settings)
        given = [a for a in (args, normalize_args, land_args) if a is not None]
        _check_output(args.output, args.overwrite, given)
        view = execution_view.read(args.view) if args.view else None
        if land is not None and not land.store.exists():
            LandingStore.create(land.store, clock=clock).close()
            print(f"created {land.store}", file=sys.stderr)
        with LandingStore.open(
            normalize_args.store, readonly=land is None, clock=clock, item=args.id
        ) as store:
            if land is not None:
                refresh = _Refresh(args.id, store, land, normalize_args, settings)
                complete = landing.print_outcomes(
                    refresh.run(lambda text: print(text, file=sys.stderr, flush=True))
                )
            _draw(args, normalize_args, settings, store, view)
    except (
        LandingError,
        NormalizeError,
        ValueError,
        OverflowError,
        gerrit.GerritError,
        sqlite3.Error,
        OSError,
    ) as exc:
        print(f"cycle-time: {exc}", file=sys.stderr)
        return 2
    return 0 if complete else 1
