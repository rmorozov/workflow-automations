# Cycle time specification, v0

Status: first slice, built on synthetic fixtures. Entry points: `cycle-time`,
`python scripts/cycle_time.py`, or `python -m workflow_automations.cycle_time`.
It needs no extras: the package is stdlib-only and offline.

## Goal

Reconstruct each ADO Task's and Bug's path from first Active to Closed, split it into
spans that say what the work item was waiting on, and show the result as a Perfetto
trace (one work item as a flame chart, or a team aligned at zero) and as p50/p95 per
team and span kind. The tool only reads. It never writes to ADO, Gerrit or CI.

This version reads hand-written normalized input files. Ingest from ADO, Gerrit,
ADO Pipelines and the build-log share comes later (see
[Planned layers](#planned-layers)).

## Lifecycle

ADO states mean:

| State | Meaning |
| --- | --- |
| Proposed | Waiting; may be assigned or unassigned |
| Active | In development |
| Resolved | On review and under the CI quality gate |
| Closed | Merged into the branch |

ADO is the master clock for the **cycle bounds only**:

- The cycle starts at the first Active entry.
- It ends at the final Closed entry: the last state, when that state is Closed. While
  the work item is not Closed, the cycle ends at the input's `as_of` and is flagged
  `open`.
- `queue` runs from the first recorded state (creation or Proposed) to the first
  Active entry. It is reported, but it is outside the cycle.

Inside the cycle, Gerrit and CI events decide the spans. ADO states are compared with
them (`ado_mismatch_s`), not used to clamp them. Review and CI happen while the work
item is Resolved, so clamping into Active windows would erase them.

## Input file

One UTF-8 JSON object, hand-written or built by the normalizer (see
[From the landing store](#from-the-landing-store)):

| Key | Content |
| --- | --- |
| `schema` | Always `workflow-automations/cycle-time-input` |
| `version` | `1` |
| `as_of` | End of the data, for open cycles |
| `work_items` | `id`, `type`, `team`, `title`, optional `tier` (`open` or `restricted`), optional `srs_linked` (`false` when absent or `null`), `states`: `{rev, state, at}`, optional `history` (see below) |
| `spec_items` | Optional SRS, BRQ and goals: `id` (ADO ID), `type`, optional `uid`, `history`, `origin_at`, `origin_kind`. A `title`, `description`, `text` or `name` key is refused: cycle time stores no requirement text |
| `topics` | `id` (stable synthetic ID), `name` (the topic string), `wi_ids`, `changes`, `builds`, optional `role` (`code`, the default, or `spec`) and, on a `spec` topic only, `srs`: `{id}` (ADO ID) or `{uid}` (from `Spec-Item:`) |
| `labels` | Optional CI label rules (see [CI labels](#ci-labels)): `mandatory` label names, `extra`: `{repo, branch, labels}` with an fnmatch branch pattern |
| `nightlies` | Optional nightly builds: `id`, `finished_at`, `result` (as for builds), `changes` (numbers it contains), `unknown` (numbers whose containment is unknown) |
| `changes[]` | `number`, `repo`, `branch`, `events`: `{at, kind, ...}`, optional `reverts` (the change whose merged commit this one reverts) |
| `builds[]` | `id`, `queued_at`, `started_at`, `finished_at`, `result` (`pass`, `fail`, `infra`, `canceled`), optional `tested`: change number → patchset number |

Change event kinds: `patchset` (`patchset`, `wip`, optional `keeps_votes`), `ready`
(Ready-for-review), `wip` (set back to WIP), `vote` (`value` −2..2, optional
`reviewer`, optional `label`, default `Code-Review`, and optional `patchset` it was cast
on), `merged` (optional `commit`: the merged commit as lowercase hex, 7 to 64 digits),
`abandoned`, `restored` (after an abandon). A vote with a `reviewer` (a pseudonymous
key, never a name) sets that reviewer's vote, and `0` withdraws it. A vote without one
is the change's effective label and replaces all votes. Any record of the wrong JSON
type is refused with its path (for example `work_items[0].states[0]`).

Times are ISO 8601 with an explicit zone; a time without a zone is refused. They are
kept as integer microseconds, so sub-second order between sources survives. States are
ordered by `rev`, never by timestamp, so two changes in one second stay in order.
Other keys (`description`, `expected`) are ignored, so scenario files are valid input.
Several files can be passed at once; work item and topic IDs must not repeat across
them. Each work item keeps its own file's `as_of` as its observation cutoff, so adding
a later snapshot never extends an open item's last span or changes its rank.

The input holds **no person names or accounts**. The normalizer pseudonymizes people
before this layer, and spans, traces and reports are team-level only.

A title can hold restricted text. Outputs show it only when the item's `tier` is `open`; an
item without a `tier` (or with `null`) counts as `restricted`, and any other value is refused.

A `history` (CT-022) has an optional `created_at` and `changes` in ADO revision order, each
`{rev, at, field}`: `iteration` with `value` (the new path), `rank` with `value` (a number or
`null`), `tags` with `added` and `removed` lists, or `link` with `action` (`added` or `removed`),
`rel` (the ADO link type) and `target` (the other work item's ID). Within a revision the order is
iteration, tags, rank, links. Every addition in this paragraph and in the table is optional,
so older files load unchanged; the span engine reads only `role` (see
[Span rules](#span-rules)).

A change in neither list of a nightly is known to be missing from it. Leaving `nightlies` out (or
`null`) means there is no nightly data; an empty list means that none ran. A nightly still running
has neither `finished_at` nor `result`; a `pass` one must have `changes`, even if empty, so an
unread manifest can't pass for one that contains nothing. A `fail` one without `changes` built
nothing: it failed before it had anything to verify a Bug on.

### From the landing store

`cycle_time/normalize.py` (CT-005) builds this object from the landing store; it has no
command yet. `normalize(store, as_of=, work_items=, pseudonyms=, definitions=, rules=)`
reads Gerrit changes, pipeline runs (with log-refined times, see the adapters below) and ADO
work item histories inside one `store.snapshot()`, each at its last observation up to `as_of`.
The caller may still pass work items as `WorkItemInput` records; `states_from_history` turns
`ado_common.updates.fetch_history` output into their states and reports states outside the
four above. It returns the object and a list of problems; `dumps`
writes it as sorted JSON, so the same store, work items, salt and `as_of` give the same bytes.

- **Topic identity.** A topic is a topic string plus time contiguity. Changes are taken
  in creation order; a change that starts more than `reuse_gap` (default 7 days) after
  every earlier change with that string has merged or been abandoned starts a new topic,
  so a reused string gives two topics. A change that carried another topic (Gerrit's
  `Topic set to x`, `Topic changed from x to y`, `Topic x removed` messages, in date
  order; a name the first message replaces was held since the change started) joins the
  topic that used the old string while the change held it (no `reuse_gap` on either side),
  so a rename does not split a topic. One rule outranks that: a join never puts two uses of
  one string into one topic. If a change held a string while two uses of it were live, it
  joins the first and the skipped join is reported. A change with neither a creation time
  nor events is reported and left out. The
  topic's `name` is the current topic of its newest change; the other strings are listed
  in `aliases`. A change without a topic is a topic of its own with no `name`. The `id` is
  `topic-<lowest change number>`.
- **Work item links.** A `TFS: #id` footer in a change's latest commit message, read with
  the shared trailer grammar (`ado_common.trailers`), links with `link_source` `footer` and
  `confidence` `high`. A topic string or alias `wi-<id>` (alone or followed by a separator,
  any case) links with `topic_name`, `medium`; both together are `footer+topic_name`,
  `high`. Each topic lists them in `links` (`wi_id`, `link_source`, `confidence`) besides
  `wi_ids`. An ID only in an earlier patchset's footer is not linked and is reported, as is
  a malformed `TFS` footer. When the newest patchset has no commit message, the newest one
  that has is read, and that is reported; a change with no commit message at all is
  reported too.
- **Builds.** Only gate (`review`) runs are kept. A run goes to a topic that carried its
  topic parameter at the queue time (a current string at any time, an alias only while a
  change held it) and whose lifetime holds the queue time, else the latest such topic
  started before it; a run with no queue time, no topic or no matching
  topic is reported and left out. `ts_source` (`log`, `ado_pipeline`, `mixed`) is kept.
- **Comment ↔ build join.** A CI comment is a change message with a bot tag
  (`autogenerated:` but not `autogenerated:gerrit:`) or by one of `ci_accounts`. A
  `build-run-id: <id>` line names a gate build of the change's topic (`link_source`
  `footer`, `high`; a build of another topic is reported, not joined); without one,
  the latest gate build of the topic that finished up to `join_window` (default 15 min)
  before the comment is taken (`time`, `low`), and several candidates are reported. The
  comment's patchset fills the build's `tested`; `tested_links` says how each entry was
  joined, and a footer join wins over a time join. `tested` is written only when it covers
  every change of the topic open at the queue time (one merged at that very instant
  counts as open, as in the span engine, and one abandoned before it and restored only later
  counts as closed), because the span engine reads a build
  whose `tested` misses a pending change as stale; otherwise it is left out (the engine
  then orders by time), `tested_links` stays, and the gap is reported.
- **People.** Gerrit accounts become `p-` plus 16 hex digits of HMAC-SHA-256 under a
  caller's salt of at least 16 bytes (`Pseudonyms`). The salt stays with the landing store
  and is never written out. Account IDs, names, emails, commit messages and authors are
  not copied; topic strings are, so a topic that names a person passes through. The
  problem list can quote landed text, such as a Gerrit message the adapter could not read,
  so it is for the operator's terminal and is not stored with the output.

- **ADO landing (CT-022).** `cycle_time/ingest/ado.py` `land(store, client, ids=, queries=,
  spec_items=, fields=AdoFields(...))` fetches with CT-001 the history of the IDs from an ID
  file (`read_id_file`: one per line, `#123` allowed, `# ` comments), from ADO saved queries
  (`query_by_id`) and from the `ado_id` column of backlog-sync's `spec_items.tsv`
  (`read_spec_items`, which also gives each SRS's uid), each once. Everything is fetched
  before the run opens. One payload per work item (source `ado`, kind `work_item_history`)
  holds CT-001's field and link changes for the requested fields: state, type, title,
  creation date, iteration, tags, the team field (default `System.AreaPath`), the rank field
  (default `Microsoft.VSTS.Common.BusinessValue`, where 1 is the top), the origin date and
  kind fields (custom, no default) and any `extra`. CT-001 refuses identity fields and values
  and never reads who made a revision, and landing refuses an identity nested in a value,
  so no identity value is stored. A requested field shaped like an identity (even such a
  title) stops the whole fetch, and nothing lands. Link comments are dropped, and a link to
  anything but a work item keeps its URL and name only as an ADO artifact (`vstfs:`) link: a
  hyperlink's URL and an attachment's file name are free text and can name a person. Titles and tags are landed (Tasks need titles for their activity); long text
  fields are not requested. A field added later needs a new fetch. Landing the same history
  again adds an observation, not a payload. A work item the server reports missing is listed
  in the run's `params.missing`; nothing yet records that an item vanished (open question).
- **Work items and spec items.** A landed item of `work_item_types` (default Task, Bug)
  becomes a work item with its states, `team`, `title`, `history` and, from `tiers`, its
  tier (none reads as restricted). One the caller passed keeps the caller's fields and gains
  the landed `history`. An item of `spec_types` (default Requirement, User Story, Feature) or
  `goal_types` becomes a `spec_items` entry with the uid from `spec_uids` and the origin date
  and kind; its title is never copied. Any other type is reported and left out. In
  `history`, links to anything but a work item (commits, hyperlinks) are left out, a tags
  change lists what it added and removed (ADO tags ignore case), and a revision without a
  date is reported and skipped. The creation date is `System.CreatedDate`, else the first
  revision's date.
- **Commits and reverts.** A merged change's `merged` event carries Gerrit's merged
  revision as `commit`. A change whose latest commit message has git's `This reverts commit
  <hash>` line names, in `reverts`, the landed change that merged that commit; an unknown or
  ambiguous hash is reported.
- **Spec topics.** With `spec_repos`, a topic whose changes are all in those repos has `role`
  `spec`. Its linked IDs that are spec items (landed, or in `spec_uids`) move from `wi_ids` to
  `srs` as `{id}`, and `Spec-Item:` uids of its changes' latest commit messages are added as
  `{uid}`; other linked IDs (the planning Task) stay in `wi_ids`. A topic with changes in both
  kinds of repo stays `code` and is reported.

The keys `aliases`, `links`, `tested_links`, `ts_source`, `history`, `spec_items`, `commit`,
`reverts` and `srs` are for later stages and for reading the links back; the span engine
ignores them.

## Span rules

The cycle is cut at every ADO state change, Gerrit event and build queue, start and
finish time. Each piece gets one label from the state after all events up to its
start, and equal neighbours merge. Spans therefore **partition** the cycle: they are
contiguous and add up to the cycle time exactly. `validate` checks this for every
work item, like a ledger in which every hour is booked to some account.

Only `code` topics take part: a `spec` topic is never part of a Task's or Bug's cycle,
critical topic or activity, even when it lists the item in `wi_ids`.

Labels, first match wins:

1. ADO is Closed (before the final close): `closed_interim`. ADO is Proposed:
   `parked`.
2. Every live change is merged: `close_lag`. Only a reopen (ADO Active again after a
   Closed) that came after the topic became complete makes it author time; a merge
   after the reopen answers it, so the time from then to the close is `close_lag`
   again. An item that stays Active through the merge is still `close_lag`.
3. No change yet, a pending change in WIP, a pending change with an outstanding
   negative vote, or a CI failure that new code answered (with build verdicts, every
   failed build of the current revision): `coding` in round 1, `rework` afterwards.
4. A build of the current revision is running: `ci_run`. One is queued: `ci_queue`.
5. With CI labels, a failure a re-run answered without new code: `ci_retry`; one
   nothing has answered yet: `ci_failed`.
6. A change lacks +2: `review_wait`.
7. Approved, and CI passed (the last build since the latest patchset, or every
   required label): `submit_wait`.
8. Otherwise (approved, no build queued yet): `unattributed`. This is where the
   time between +2 and the CI trigger shows up.

Details:

- A build counts only for the revision and composition it tested, checked again at
  every step rather than remembered. With `tested`, every tested change must still be
  live (pending or merged) at the tested patchset, every pending change must be
  tested, and a change merged at or after the build's queue time must have been
  tested too (a merge at the queue instant may not be in the base); so an upload, an
  abandon (until a restore), a change first seen through any event (a vote, WIP flag or merge proves
  the change exists, as an upload does), a merge of a later patchset, or a merge of
  an untested sibling all retire it. A build that is already retired when it
  finishes is dropped, and a later build of the same tested set replaces an earlier
  one, so repeated or stale builds cost nothing later; a build of an abandoned change is kept in
  case of a restore. Without `tested`, the build must have been queued
  strictly after the last upload, new change, abandon or restore: the same instant is
  ambiguous and counts as stale. A stale build's running time and verdict are both
  ignored; the verdict is the latest finished pass or fail that is still current.
- `restored` makes an abandoned change live again with its votes, its WIP flag and its current
  patchset. Gerrit can't merge an abandoned change, so a merge implies a restore the data
  lacks. A build with `tested` at that patchset counts again after the restore, also when it
  finished while the change was abandoned. The time in between is author time when no other
  change is live.
- A change is approved while some vote is +2 and none is −2. A negative vote stays
  with its change until that change gets a new patchset or a Ready-for-review, or
  the reviewer changes it; uploads to other changes don't clear it.
- A new patchset drops the change's +2 unless the event says `keeps_votes`.
- A Code-Review −2 is the exception: Gerrit keeps it across patchsets (CI labels always
  reset). Once the author answers it with a new patchset or a Ready-for-review, it no
  longer makes the time author time, but it still blocks approval, so the change is in
  `review_wait` until that reviewer withdraws or changes it.
- A vote that names a `patchset` other than the current one, a withdrawal included,
  is ignored: a late +2 for patchset 1 doesn't approve patchset 2. A vote without a
  `patchset` applies to the current one.
- An `infra` or `canceled` build asks nothing of the author; a `fail` does.
- Without `labels`, the CI verdict comes from build results as above. With `labels`, it
  comes from the labels instead (next section), and builds only explain `ci_queue` and
  `ci_run` time.
- A running build outranks a missing +2 (rule 4 before 6): when CI starts at
  Ready-for-review, the overlap counts as CI time.
- A round ends when an author span follows a gate span (`review_wait`, `ci_*`,
  `submit_wait`, `unattributed`), `close_lag` or `closed_interim`.
- A gate that a non-WIP upload started, rather than Ready-for-review, flags the
  author span before it `inferred_patchset`: its end is the upload, not a declared
  boundary.
- Several topics per work item: the **critical topic** sets the spans. A topic is
  complete when every live change is merged by the cycle end; the complete topic
  that became complete last wins (by the event that completed it, which may be an
  abandon), else the topic with the latest activity. Only events up to
  the cycle end count, so a build that finishes after the close, or one merged member
  of an unfinished topic, can't displace a completed topic. The others are shown on
  their own lanes. The work item is flagged `multi_topic`; a topic linked to several work
  items flags them `shared_topic`.
- A work item with no topic is split by ADO alone: Active is `coding` / `rework`,
  Resolved is `gate`, and it is flagged `ado_only`.
- A Bug with `srs_linked` is verified by a test engineer on a nightly, so its `close_lag` is
  split in two: `nightly_wait` until the first usable nightly that contains every change of the
  critical topic merged by the end of that span, and `verify_wait` from then on. A `pass`
  nightly is usable, and so is a `fail` one that has `changes`, because test engineers also
  verify on nightlies with some failures; `infra` and `canceled` ones are not. A nightly that finished before the span began leaves only `verify_wait`.
  - When no usable nightly contains the changes by the end of the span, all of it is
    `nightly_wait`, flagged `closed_before_nightly` if the Bug was then Closed.
  - The span stays `close_lag` when the split can't be known: flagged `no_nightly_data` without
    `nightlies`, or `nightly_unknown` when a usable nightly that finished after the last merge
    might contain the changes and would move the split.
  - Tasks and other Bugs keep `close_lag`. Each work item uses the nightlies of its own file.
- Every Task has an **activity**, which changes no span: `decomposition` when its title
  starts with the prefix `[Decomposition]` (any case, leading spaces allowed),
  `implementation` when a topic links it, else `unclassified`. The prefix wins: a prefixed
  Task with a topic stays `decomposition` and is flagged `decomposition_with_topic`. Other
  types have no activity.

### CI labels

CI validation is a set of Gerrit labels on each change (build, test, linters and so
on), set by many pipelines, each setting one or more labels. Every repo needs the
`mandatory` labels, and an `extra` rule adds labels for a repo and branch pattern. Ingest
will read the set Gerrit reports for each change; the rules file is for fixtures and
history.

- A CI label vote counts only on the patchset it was cast on (`patchset`, or the
  current one when absent), and every new patchset resets the change's CI labels.
- A change passes when every required label is positive on its current patchset; the
  topic passes when every pending change passes its own set; any negative required
  label is a failure. Labels a change doesn't require are ignored.
- A −1 can't tell a broken change from an infrastructure failure, because infra
  failures hide inside the ordinary labels. What answers it decides: a new patchset of
  that change is author time (rule 3); a later build of the topic, or a new vote on the
  same label and patchset, without new code is `ci_retry`; nothing yet is `ci_failed`.
  A tie goes to the patchset, since an upload triggers its own build. Only events up to
  the work item's cycle end count, so activity on a shared topic after one item closed
  can't rewrite that item. So the label of a span can depend on a later event within
  the cycle, and an open cycle's last −1 stays `ci_failed` until a later snapshot.
- Each work item uses the label rules of its own input file, so files with and without
  rules can be combined.

Work-item flags: `open`, `reopened`, `not_started`, `ado_only`, `multi_topic`,
`shared_topic`, `activity_before_active`, `decomposition_with_topic`. Metrics: `rounds`, `ado_mismatch_s`
(seconds where ADO said Active during a gate span, or Resolved during an author span),
`activity_before_active_s` (earliest Gerrit event or build queue, start or finish
before the first Active entry).

### Specify stage

L2 of the [value stream](value-stream.md#stages) is split into what the SRS was waiting on
(CT-017, `cycle_time/specify.py`). The engine can't run on the SRS itself, because it takes a
cycle's bounds from the item's own ADO states and an SRS stays Proposed while its spec is
written. So the bounds are those of L2 ([SRS lead time](#srs-lead-time)), and inside them:

- **Review.** Each `spec` topic that names the SRS, by ADO ID or by `Spec-Item:` uid, runs
  through the rules above as if the SRS were Active for all of L2, with an empty CI label set:
  spec changes are decoupled from the code validation pipelines, so an approved change is
  `submit_wait`, not `unattributed`. Its review-side labels (`review_wait`, `ci_failed`,
  `ci_retry`, `ci_queue`, `ci_run`, `unattributed`, `submit_wait`) are kept; with no
  required label only `ci_queue` and `ci_run` (from builds of the spec topic) can occur
  among the CI ones today. When two spec
  topics of one SRS wait on different things, the first in that order wins: the step furthest
  from submit holds the spec longest. Only events before L2 ends count, so a spec change
  made after readiness adds nothing, and a change open at readiness counts up to it.
- **Gate.** `gate_hold` runs from a `gate_queued` stage event to the next `gate_decided` or
  `gate_cleared` of the same uid; another `gate_queued` inside a hold continues it, a decision
  or clear with no hold ends nothing, one at the very end of L2 still ends its hold, and a
  hold still running when L2 ends stops there. Two holds that meet stay two spans. A
  hold wins where it overlaps review, so that time is counted once. A bound taken from an
  `observed` event is flagged `approximate` (a bound clipped to L2 is exact), and a hold that
  `gate_cleared` ends is flagged `cleared`.
- **Drafting.** Everything else is `drafting`: before the first upload, author time between
  review rounds, and the time from a merge to readiness.

The spans partition L2 exactly and `specify.validate` checks it. `round` starts at 1 and
grows when drafting that follows review or a hold is author time on a spec change (`coding`
or `rework` in the engine); waiting for readiness after a merge is not a new round. Split
flags: `open` while L2 is open, `approximate_end` when the `readiness_passed` that ends L2 is
`observed`, and L2's own `merged:L1` when a missing L1 merged into it (the split then covers
prioritization time too, as drafting). An SRS whose L2 is `missing` has no split.

## Outputs

- `cycle-time spans INPUT... [-o FILE]`: CSV, one row per span plus the `queue` row
  (round 0): `wi_id, team, type, kind, round, start_utc, end_utc, duration_s, flags`.
  Times carry a fraction only when they have one.
- `cycle-time trace INPUT... -o FILE [--mode calendar|aligned]`: a Chrome JSON trace
  that [ui.perfetto.dev](https://ui.perfetto.dev) opens directly (the UI runs in the
  browser and does not upload the file). Each team is a process. Each work item has a
  span lane (cycle, round and span nested at depths 0, 1, 2; the cycle slice carries the
  title of an `open` item, otherwise only the ID), an ADO lane, a Gerrit
  lane of instants and CI lanes per linked topic. Builds whose lifetimes overlap go
  on separate CI lanes (`#2`, `#3`), so slices never cross. A build still queued or
  running at the cutoff is drawn up to the cutoff with `ongoing: true`. In `aligned`
  mode each queue and run phase is clipped at the cycle start (`clipped: true`). Every span
  keeps its UTC times and flags in args. `aligned` shifts each work item to start at 0, sorts the longest
  first and drops `queue` and anything before the cycle.
- `cycle-time report INPUT... [-o FILE] [--csv]`: p50 and p95 hours per team, activity and
  kind, plus `cycle`. A decomposition Task produces Tasks, not code, so it never shares a
  row with implementation; an item that isn't a Task is grouped under its type (`Bug`).
  The report then prints each team's share of closed Tasks (those with a cycle) that are `unclassified`, because the
  prefix isn't enforced, and the IDs flagged `decomposition_with_topic`; with `--csv` both go to
  stderr. Percentiles interpolate linearly between ranks (the pandas
  default) over per-work-item totals, and each kind counts only the work items that
  have it. Open cycles are left out.

`trace` and `report` take `--decomposition-prefix TEXT` for another title prefix. The activity is
read from restricted titles too: `report` then shows the activity and `trace` only the flag, never
the restricted title.

`spans`, `trace` and `report` take `--view DIR`, the private directory `backlog-sync execution`
writes (see [the coupling contract](value-stream.md#coupling-contract)). cycle-time reads
`view.tsv`, `by_srs.tsv`, `spec_items.tsv` and `manifest.json`, written last, and refuses a
directory without the manifest or with any other column set in a file. It keeps, per Task or
Bug, the uid, the linked SRS uids with their acceptance criteria, the planning parent and the
tier; per SRS (and per Feature and User Story), the ADO ID, the parent, the BRQ (the Feature
above it) and the tier. It drops `assignee` while reading and never keeps a spec number or a
title. Error messages name the file, line and column, never a cell's value; an unknown column is
counted, not named, because a lost header would make its first data row the header.

With `--view` the view replaces two fields of every work item in the input:

- `tier`: the view's tier; an empty tier, or an item missing from the view, is `restricted`.
  So a title is shown only when backlog-sync says `open`.
- `srs_linked`: true exactly when the view links the item to an SRS. A linked Bug gets
  `nightly_wait` and `verify_wait` instead of `close_lag`; an unlinked one keeps `close_lag`.

An item missing from the view, or with no SRS, is unlinked and still computed, never dropped.
Rows of `by_srs.tsv` with destination `unresolved` are counted, not attached. `report` appends,
per team, how many work items are unlinked and how many of those are Bugs, then the unresolved
count (to stderr with `--csv`); `spans` and `trace` print the same lines to stderr and leave
their files unchanged. Work items are matched by ADO ID; the input file names no collection,
so a view from another collection is not detected.

`cycle-time contain INPUT --store FILE --config FILE -o FILE [--table FILE]` (CT-016,
`cycle_time/containment.py`) finds what each nightly and each release contains, as the
[value stream](value-stream.md#containment) defines it. It reads the landing store read-only, at
the input's `as_of`, and local clones; git is only asked (`cat-file`, `merge-base`, `rev-list`,
`for-each-ref`), never fetched, checked out or written, and `GIT_DIR` and similar variables
are dropped so each clone answers for itself. The input file is left unchanged: the input,
`-o` and `--table` must be three different files.

- **Config** (JSON, schema `workflow-automations/cycle-time-containment`, version 1):
  `definitions` (the pipeline `DefinitionMap`; at least one `nightly`), `manifest_format`
  (`json`, the default: `{"repos": {name: hash}}` or `{"repos": [{"name", "revision"}]}`; or
  `repo-xml`: a pinned manifest of the `repo` tool), `clones` (folder of clones, relative to the
  config file; a repo's clone is `clones/<repo>` unless `repos` maps it elsewhere), `trunk` (the
  trunk branch) and `lines`: the majors in release order, each `name`, `branch` and `tags`
  (fnmatch patterns over tag names).
- **Nightlies.** Every run of a `nightly` definition becomes one `nightlies` entry of the
  output, which is the input with that block replaced. A completed run gets `finished_at`
  (the pipeline's) and `result`; any other run is written as still running. A merged change
  (its last merge or abandon is a merge) is in `changes` when its merged commit is an ancestor
  of the hash the run's manifest pins for its repo, and in `unknown` when the change has no
  merged commit, the run has no manifest, the manifest doesn't pin that repo (or pins a branch
  name, or two hashes), or the clone or one of the commits is missing. A change in neither is
  known to be missing. The manifests are those the newest walk of the run's directory listed,
  matched by hash, so a manifest the share expired still counts. The result maps
  as for every run, so `partiallySucceeded` is `fail`. A `failed` run
  whose directory never held a manifest built nothing: it gets no `changes` and is reported.
  That needs a walk that began after the run ended and looked for manifests, and no walk that
  skipped one or could not follow a link or read a directory where one may be (walks landed
  before the tool recorded this are not counted). Otherwise, when a manifest can't be read, or when
  the run partially succeeded, its containment is unknown. A manifest that the share expired
  before the first walk can't be told from one never written.
- **Containment table** (`--table`, TSV, one row per merged change): `change, repo, branch,
  commit, line, status, tag, tag_at, reason`. A trunk change gets the first line, in release
  order, with a tag that contains its commit, so a later major never counts it again. A change
  on a line's branch is checked against that line's tags only, so a cherry-pick is matched on
  its own line and the trunk commit it came from on trunk. `tag` is the earliest such tag by
  creation time, `tag_at` in UTC: the tagger date, or the commit date of a lightweight tag or
  of an imported tag without a tagger (a lightweight tag's date can be well before the
  release). A tag created after the input's `as_of` is ignored, like store data after it, so
  a change can be `untagged` at `as_of` and tagged later.
  `status` is `tagged`; `untagged` when no tag contains it yet (a trunk change then has no
  `line`: the next major ships it); `unknown` with `reason` `no_commit`, `no_clone`,
  `missing_commit` or `git_error` (git failed to answer); or `untracked` for any other branch.

Each nightly costs one `rev-list` walk per repo and distinct pinned hash, bounded by a common
ancestor of the merged commits; each change one `for-each-ref --contains`. Problems (no
manifest, no clone, a commit not in its clone) go to stderr.

An existing output file is refused unless `--overwrite` is given. Bad input exits 2.

### SRS lead time

`cycle-time srs INPUT... --view DIR --events FILE --config FILE [--containment FILE] [-o FILE]
[--summary FILE] [--specify FILE] [--min-cell N] [--decomposition-prefix TEXT]` (CT-015,
`cycle_time/srs.py`) computes stages L0 to L5 of the [value stream](value-stream.md#stages)
for every SRS in the view's `spec_items.tsv`, and with `--containment` also L6 and L7 once
per release line (CT-023, `cycle_time/release_tail.py`). Inputs:

- **Input files**: Task states and activity (CT-012), and the `spec_items` history of CT-022:
  BRQ and SRS creation dates, the BRQ's `origin_at` and its iteration moves.
- **`--view`** (required): which Tasks are linked to each SRS, and the BRQ (`feature_uid`)
  above it.
- **`--events`**: backlog-sync's stage events file (`cycle_time/events.py`). The header must
  name schema `workflow-automations/value-stream-events` and version 1; another schema or
  version is refused (exit 2). Events of a kind this version doesn't know are skipped and
  counted, since adding a kind is compatible. `readiness_passed` and `readiness_lost` cut
  L2; the gate kinds split it (`--specify`).
- **`--config`**: a JSON file `{"schema": "workflow-automations/cycle-time-srs-config",
  "version": 1, "release_iteration_roots": ["Platform\\Releases"]}`. An iteration path is a
  release iteration when it is a root or lies under one, ignoring case; `/` and `\` are the
  same separator.
- **`--containment`**: the table `cycle-time contain --table` writes (see [Outputs](#outputs)),
  best made from the same input at the same `as_of`. Its columns must be exactly those, in that
  order. A bad status, number or `tag_at`, a `tag` or `tag_at` on a row that is not `tagged`, a
  `reason` other than those `contain` writes on an `unknown` row (or any on another row), or a
  repeated change exits 2 and names the line and column, never a cell, since the reason is
  written to the output as a flag. Without it no L6 or L7 is written, as before.

Milestones: L0 ends at the BRQ's creation; L1 at its first move into a release iteration; L2 at
the SRS's first `readiness_passed`; L3 at the first close of a decomposition Task linked to
the SRS, else the creation of its first implementation Task; L4 at the first Active of an
implementation Task; L5 at the final Closed of the last implementation Task, once every one
is Closed. An implementation Task is any linked Task that isn't a decomposition Task, so an
`unclassified` one counts. A milestone after `as_of` hasn't happened.

The stage rules are those of the value stream: time starts at the BRQ's origin date, else
its creation (L0 `unavailable`); an SRS without a BRQ, or whose BRQ has no history in the
input, starts at its own creation with L0 and L1 `unavailable` (flags `no_brq`,
`brq_not_in_view`, `brq_history_missing`). An SRS with no creation date at all, or one that starts after `as_of`, is left out and
named on stderr. A milestone earlier than the one before it gives a zero-length stage flagged
`out_of_order`; a milestone with no data while a later one happened is `missing`, and the next
stage starts where it would have and is flagged `merged:L2` (for example). The first stage after the last
milestone that happened is `open` and ends at `as_of`; later stages are not written. A
`readiness_lost` after the first pass flags L2 and moves nothing. So the written durations
always add up to the time from the start to the last milestone, or to `as_of`.

L6 and L7 follow L5 once it is done, one pair per release line, each continuing the same L0
to L5, so every line's stages add up on their own:

- **The SRS's changes** are the merged changes (last ending a merge, as `contain` counts them)
  of the code topics of the Tasks linked to it. A Bug's fix is not one of them, so a Bug still
  open at the tag never pushes L7 past it; that rule (`RELEASE_CODE_TYPES`) is not yet
  confirmed with the owner.
- **Lines** come from the table: a change goes to its `line`; a trunk change not tagged yet
  goes to the next major, written as the empty line. A change of an `untracked` branch is left
  out and flags every line's L7 `untracked_changes` (L6 while no L7 is written). When all of
  the SRS's changes are untracked, the empty line's L6 and L7 carry `unknown:untracked`. Lines are written tagged first by tag time,
  then by name, the empty line last.
- **L7** ends at the first tag of the line that contains all of the SRS's changes for it: the
  latest of their first tags, since tags on one line are taken to contain each other in time
  order. A change of the line still `untagged` keeps L7 `open` until `as_of`. Else a change
  that is `unknown`, or merged but missing from the table (`not_in_table`, counted on stderr),
  makes L7 `unknown`: it starts at the end of L6, has no end and no duration, and carries
  `unknown:<reason>`. An `unknown` trunk change has no line and may belong to any of them, so
  it makes every line that is not open unknown; when every line is open, or there is none, the
  empty line (the next major) is unknown. A tag after the input's `as_of` did not exist yet:
  its change counts as untagged on that tag's line, since the table doesn't say which changes
  are trunk changes; such rows are counted on stderr.
- **L6** ends at the last close of the Bugs the view links to the SRS that were opened before
  the line's tag (before `as_of` while it has none), never before the end of L5 and never after
  the tag. A Bug not Closed at the tag flags L6 `open_at_release` and ends it at the tag, so L7
  is zero-length. A Bug closed, reopened and closed again counts its last close. With no such
  Bug L6 is zero-length and unflagged. Before a tag, a Bug still open keeps L6 `open` until
  `as_of`, and no L7 is written yet. On an unknown line L6 carries the `unknown:` reasons too,
  because it counts Bugs opened up to `as_of` while the real tag may be earlier.
  Every linked Bug counts on every line, since the view doesn't say which line it was found on
  (not yet confirmed with the owner). Linked Bugs missing from the input are counted on stderr.
- **No code.** When the Tasks merged no change, the SRS has one L6 on the empty line, flagged
  `no_code`, and no L7.
- A tag earlier than the end of L5 gives zero-length L6 and L7 at the end of L5, flagged
  `out_of_order`; L6 also carries `open_at_release` when a Bug was open at that tag.

The critical Task is the implementation Task that closes last (an open one counts as closing
at `as_of`; ties go to the lower ID), else the decomposition Task chosen the same way. Its
team is the SRS's team; an SRS with no Task goes to `no team`, as does a Task with no team.

Outputs, never with a title, a spec number or a person:

- `-o` (stdout by default): one row per stage written, `srs_id, srs_uid, brq_id, team,
  critical_task, line, stage, name, status, start_utc, end_utc, duration_s, flags`. `line` is
  empty for L0 to L5 and names the release line of L6 (`verify`) and L7 (`release_tail`). Status is
  `done`, `open`, `missing`, `unavailable` or `unknown`; the middle two have no times, and
  `unknown` (L7 only) has a start but no end. L0 and L1 rows of an
  SRS with a BRQ carry `brq_shared`, because every SRS of the BRQ repeats them.
- `--summary FILE`: `team, stage, name, count, p50_h, p95_h, withheld, unlinked, work_items,
  unlinked_share` over `done` stages, plus a `lead` row (start to the end of L5, for SRS whose L5
  is done). L6 and L7 count once per SRS and release line; an unknown line's L6 is left out. L0 and L1 are counted once per BRQ,
  under the team of its last SRS (the one that ends latest, on any line). Percentiles are those of `report`. A cell with fewer than `--min-cell` values
  (default 5) is withheld: `count`, `p50_h` and `p95_h` are empty and `withheld` is `yes`.
  Every row carries its team's unlinked work items out of all Tasks and Bugs of that team in
  the input (missing from the view or without an SRS).
- `--specify FILE`: L2 split into [specify spans](#specify-stage), one row per span of every
  SRS whose L2 has times: `srs_id, srs_uid, team, kind, round, start_utc, end_utc,
  duration_s, flags`. The rows of one SRS add up to its L2 row; split flags are repeated on
  each row.

Linked Tasks missing from the input, SRS left out, skipped event kinds and unresolved view links
are printed to stderr. L2 is one stage in `-o`; `--specify` splits it. The test design lane is
not computed yet. Existing outputs are refused before anything is written unless
`--overwrite` is given, and two outputs may not name the same file.

### Release view

`cycle-time release INPUT... --view DIR --events FILE --containment FILE --config FILE
[-o FILE] [--brqs FILE] [--srs FILE] [--decomposition-prefix TEXT]` (CT-019,
`cycle_time/release.py`) reports the [release metrics](value-stream.md#release-metrics) of one
release. It reads the same inputs as `srs --containment`, best made at the same `as_of`.

- **`--config`**: JSON with `"schema": "workflow-automations/cycle-time-release-config"`,
  `"version": 1` and:

  | Key | Content |
  | --- | --- |
  | `release_iteration` | The release iteration; a path under it counts too (case and `/` or `\` as for `srs`) |
  | `line` | The release line's name in the containment table |
  | `lines` | The majors in release order, as in the containment config; must hold `line` |
  | `trunk` | The trunk branch, as in the containment config |
  | `planning_date`, `cutoff`, `release_date` | ISO 8601 times with a zone, in that order |
  | `must_must_tag` | Optional: the tag on must-must BRQs |
  | `goal_link_type` | Optional: the ADO link type from a BRQ to its goal, any case |
  | `critical_fix_tag` | Optional: the tag on a critical-fix work item |
  | `previous_line` | Optional: the previous major's line, for the minor-release load; must come before `line` in `lines` |
  | `rank_order` | `lowest_first` (default: 1 is the top) or `highest_first` |
  | `release_iteration_roots` | Optional: roots for the stage at the cut-off, as in `srs`; default the release iteration |

  An unknown key is refused. The tags and the link type have no default: a metric whose
  input is missing is printed as unavailable. The rank is the input's `rank` history, which
  the ADO landing reads from `AdoFields.rank` (default `Microsoft.VSTS.Common.BusinessValue`),
  so the rank field is chosen there. A critical-fix field instead of a tag needs that field's
  history in the input, so `critical_fix_field` is refused for now.
- **Sets.** A BRQ is a spec item of type `Feature` in the input with a history. It is
  *planned* when its iteration at `planning_date` is in the release; planned BRQs are the
  denominator of every share. One that moved in later, by the release date (or `as_of` when
  earlier), is a *late addition*: listed with when it entered and its state, never counted,
  and flagged `moved_out` if it left again. A planned BRQ out of the release iteration at the
  release date (or `as_of`) is *spill-over*: still counted, and listed with its stage at the
  cut-off. Must-must, goals and rank are read at `planning_date` (a late addition: when it
  entered). A planned BRQ whose must-must tag was first added after planning, and a late
  addition carrying the tag (when it entered or added later), are listed under *marked after
  planning* instead, since neither was a must-must of the planned set. Goal links that change after planning
  are counted in the notes. ADO tags and link types ignore case.
- **SRS in scope** are those the view puts under the BRQ (`feature_uid`), created by the
  cut-off. An SRS with no creation date in the input stays in scope.
- **In the release.** An SRS's changes are the merged changes of its Tasks' code topics, as
  for L7 (only Task changes count, not yet confirmed with the owner). The line's *release
  tag* is its first tag by the release date (or `as_of`). A change on the release line is in
  when its first tag is by then. A trunk change tagged on a major earlier in `lines` is in
  once the line has a release tag, since the line inherits it (`contain` gives a trunk change
  the first major in release order whose tag holds it); one on a later major is not, whatever
  the tag times, and one on a major `lines` doesn't list is unknown
  (`unknown:line_not_in_config`). Before the line has a tag nothing is in. One untagged or first tagged later is not (flag `shipped_later` when a later tag of the line has it); one
  `unknown` or missing from the table is unknown (`unknown:<reason>`). A cherry-pick to
  another line (`other_line`) and an `untracked` change are left out. A Task with a change on
  the release line's own branch is taken as brought there whole, so its trunk changes that
  missed the line are left out (`picked`): the table doesn't pair a cherry-pick with its trunk
  change, so they are paired by Task (not yet confirmed with the owner). Any change not in
  makes the SRS `not_in`; else any unknown makes it `unknown`; else it is `in`. With only
  untracked changes it is `unknown:untracked`. An SRS whose Tasks merged nothing (`no_code`)
  is in when it has a Task and every Task is Closed at the cut-off (`no_tasks` when it has
  none).
- **BRQ state**: `shipped` when every SRS in scope is in, `partial` when some are in and some
  not, `missed` when none is, and `unknown` when an unknown SRS would decide between those
  (one in and one not in is `partial` whatever the rest). A BRQ with no SRS in scope is
  `missed`, flagged `no_srs`; one in the input but not in the view is `unknown`, flagged
  `not_in_view`.
- **Rank share** counts the planned BRQs in the top 10, 25 and 50. A BRQ's position is 1 plus
  the number of planned BRQs ranked strictly above it (competition ranking), so BRQs tied at a
  boundary are all in and a group can hold more than N. Zero and no value are unranked and
  form their own group. No metric adds or averages rank values.
- **Author-time share**: `coding` and `rework` spans of every work item, clipped to
  `planning_date` to `cutoff` and summed per item, so elapsed time, not effort. A span counts
  in the first category that applies: `must_must` (its SRS's BRQ is planned or late and
  must-must, at planning or after), `goal_aligned` (that BRQ has a goal), `critical_fix` (the
  item carries the tag at the release date or `as_of`), `other`. An unconfigured category is
  printed as unavailable and its time falls to the next.
- **Cut-off margin** per SRS: the cut-off minus the later of its last counted merge (for
  `no_code`, its last Task close) and the last close of its linked Bugs opened before the
  release date (or `as_of`). A Bug still open then leaves the margin empty and flags
  `open_at_release`. A `no_code` SRS that is not in has no margin either. Negative means
  after the cut-off.
- **Minor-release load**: work items carrying `critical_fix_tag` whose change on the previous
  line's own branch was first tagged between `planning_date` and the release date (or
  `as_of`), with their change and tag counts.
- **Stage at the cut-off**: `srs`'s stages computed on the input as it was at the cut-off
  (with the containment table, so a tag after the cut-off doesn't exist yet). Each SRS is at
  its first `open` or `unknown` stage, else `done`, reading the tails of the release line and
  of later majors and of lines `lines` doesn't list, the next major included (an earlier
  line's tail, a backport or an inherited trunk change, does not set it unless it is
  `unknown`); a BRQ is at its least advanced SRS, since
  it follows its last SRS.

Outputs, by ADO ID and uid, never with a title, a spec number or a person:

- `-o` (stdout by default): a Markdown report with the settings, delivery of all planned
  BRQs, must-must delivery (each not shipped listed by number with its state, and those marked
  after planning apart), goal coverage (per goal, no goal, total), rank share, author-time
  share, spill-over, a cut-off margin summary, late additions, minor-release load and notes.
  Every share counts shipped BRQs only and prints the partial, missed and unknown counts
  beside it.
- `--brqs FILE`: one row per planned BRQ and late addition: `brq_id, brq_uid, set, state,
  srs_in_scope, srs_in, srs_not_in, srs_unknown, must_must, goals, rank, position, spill_over,
  stage_at_cutoff, entered_utc, flags`.
- `--srs FILE`: one row per SRS in scope: `srs_id, srs_uid, brq_id, set, state,
  last_merge_utc, last_verified_utc, margin_s, flags`. `last_merge_utc` is empty for a
  `no_code` SRS, whose margin counts from its last Task close.

An `as_of` before `planning_date` is refused, since the sets are not known yet. The line's
release tag is found through the changes first tagged on it; when there is none by the
release date (or `as_of`), the line is taken as untagged, nothing has shipped, and the notes
say so. Lines the table names that `lines` doesn't list are noted too; they
also say when no row of the table is on the `trunk` branch, which is most often a typo in the
config. Existing outputs are refused unless `--overwrite` is given, as are two outputs naming
one file and an output naming an input or a file in the view directory. Bad input exits 2.

## Planned layers

The target pipeline has three stored layers, each derived from the one before:

1. **Landing**: verbatim API payloads (ADO work item updates, Gerrit changes with
   messages, pipeline runs) and log excerpts with file hashes. Append-only, so a
   parser fix never needs a re-fetch, and logs survive share retention. Built: see
   [Landing store](#landing-store).
2. **Normalized**: the input file above (later SQLite tables), with links parsed
   from commit footers and topic names, comment ↔ build joins, and pseudonymized
   people.
3. **Facts**: spans, instants and links. Traces and reports are projections of
   facts. Perfetto track layout lives only in the exporter, because calendar and
   aligned modes need different layouts.

The follow-ups are backlog tasks CT-001..CT-010. SRS lead time, release metrics and the link
to backlog sync are designed in the [value stream](value-stream.md) specification
(CT-011..CT-023).

### Landing store

`cycle_time/store.py` is a library for the ingest adapters (CT-003, CT-004, and the ADO
updates that CT-001 fetches) and the normalizer (CT-005); it has no command yet. It keeps one SQLite file, schema
`workflow-automations/cycle-time-landing`, version 1, and follows the `ado_common.snapshot`
conventions: the schema and version are checked on open, and a file of any other kind is
refused, never repaired.

- `LandingStore.create(path)` refuses an existing file. It writes the empty schema to a
  sibling temp file and hard-links it into place, so the path is either missing or a
  complete store (the folder must support hard links, as local disks do). The file is
  readable by its owner only, and uses SQLite's write-ahead log.
- `LandingStore.open(path, readonly=False, timeout=30)` refuses a missing file instead of
  creating one. The normalizer opens the store read-only; a run on a read-only store is
  refused. The connection belongs to the thread that opened it.
- An ingest run is one transaction: `with store.run(source, params, meta) as run:`. Leaving
  the block commits every payload of the run together; an exception rolls all of it back.
  A `run` handle refuses to land anything once its block has ended. `meta` holds run facts
  such as the Gerrit version, whose message wording differs between versions.
- One writer at a time: a run holds the write lock until it ends, and another writer waits
  up to `timeout` seconds, then gets a `LandingError`. Adapters fetch first and land after,
  so runs stay short.
  Readers are never blocked.
- `run.put(kind, object_id, body, content_type, meta, fetched_at)` lands bytes exactly as
  received, a Gerrit response with its `)]}'` line included. Only the media type of
  `content_type` is kept (`application/json; charset=utf-8` is `application/json`), because
  header parameters change while the bytes don't. `run.put_json` lands data an SDK already
  parsed, as canonical JSON (sorted keys, no spaces), so the same data is the same payload
  whatever key order the client used. Per-fetch facts, such as a log file's path and hash,
  go in the observation's `meta`. Land raw REST bytes or plain dicts; SDK model objects and
  `datetime` values are not JSON data and are refused.
- `latest` keeps one payload per `(source, kind, object_id)`, so a paged response either
  lands each page under its own `object_id` or is merged before landing. Incremental
  fetches are read back with `history`.

The data tables are below; `store_meta` holds the schema and version. All four are
append-only: triggers refuse every UPDATE and DELETE, and an INSERT that would replace an
existing row.

| Table | One row per |
| --- | --- |
| `run` | Ingest run: `source`, `started_at`, `params`, `meta` |
| `payload` | Distinct payload of an object: `source`, `kind`, `object_id`, SHA-256, `content_type`, `body`, `first_run` |
| `observation` | Fetch: run, payload, `fetched_at`, `meta` |

Landing the same bytes with the same media type for the same `(source, kind, object_id)`
again adds an observation but no payload row; changed bytes or a changed media type add a
payload row. A payload that reverts to an earlier
version is the latest again, because order comes from observations. The observation still
matters when nothing changed: it says the object was seen unchanged at that time, and an
open cycle's cutoff depends on it.

Times are stored as fixed-width UTC text with microseconds
(`2026-12-01T09:00:00.000000Z`), so text order is time order. A time without a zone is
refused, as in the input file. Reads are deterministic, so the normalizer's output for a
store is the same bytes on every run:

- `latest(source, kind, as_of=None)`: each object's last observation at or before `as_of`,
  ordered by `object_id` as text (`10`, `100`, `9`). Its `fetched_at` is when the object
  was last seen.
- `history(source, kind, object_id)`: every observation of one object, oldest first.
- `runs(source=None)`: the runs with their parameters and facts, in order.
- `with store.snapshot():` makes every read inside it see the same committed state, so a
  run that lands between the normalizer's ADO and Gerrit reads can't split its view.
- `Record.json()` decodes a body and skips Gerrit's `)]}'` line.
- `dump(out)`: the whole store as JSON Lines in a fixed order, for diffs and tests (UTF-8
  bodies as `text`, others as `hex`).

Payloads can name people (Gerrit owners and reviewers), so the store stays on the
machine that runs ingest and is never committed or shared. CT-005 pseudonymizes before
anything reaches the normalized layer.

Open:

- How long landing keeps payloads that name people. Append-only rules out pruning today,
  and logs and manifests are landed precisely so that they outlive the share's retention.
- How an adapter records that an object is gone (a Gerrit 404, a deleted work item).
  Until a convention exists, `latest` keeps returning the last payload.

### Gerrit adapter

`cycle_time/ingest/gerrit.py` (CT-003) is a library with no command yet; the CLI and its
options file come with CT-009. It only sends GET requests.

- `ingest(store, transport, after, before=None, query="")` reads `/config/server/version`
  and every change whose last update falls in `[after, before]` (both inclusive, as Gerrit's
  `after:`/`before:` are; `before` defaults to now), with `ALL_REVISIONS`, `ALL_COMMITS`,
  `MESSAGES` and `DETAILED_LABELS`. Commits are landed because their messages carry the
  `TFS: #id` footers CT-005 links by, and footers can change between patchsets.
  `DETAILED_ACCOUNTS` is left out, so accounts are bare `_account_id`s; commit authors and
  committers do name people, which the local store allows, and nothing parsed carries them.
  Window ends need a zone and go to Gerrit in UTC. A query with its own time or limit term
  (`after:`, `before:`, `since:`, `until:`, `age:`, `limit:`, in any case, outside quotes) is
  refused, because the window and the paging set those. The next run's window starts at
  this run's end; a change seen twice adds an observation, not a payload.
- Paging is by update time, not by row offset: each next page moves `before:` to the last
  change's `updated` (to the millisecond, inclusive) and repeats are dropped by number. A
  change updated while the run pages leaves the window instead of pushing an unseen change
  onto a page already read, and the next run catches it. If a whole page shares one update
  time, the run stops and asks for a larger page size.
- Everything is fetched before the run opens, so a failed request lands nothing. The run's
  `meta` holds `gerrit_version`. The version response is landed byte for byte (`)]}'`
  included) as kind `server_version`; each change is landed on its own as kind `change`,
  object ID its number, with `put_json` (Gerrit's `_more_changes` paging key dropped), so
  `latest` gives one payload per change.
- The transport is a function from path to response. `urllib_transport` uses an HTTP
  password; `session_transport` wraps a requests session, such as one with Kerberos auth.
  Authenticated calls go under `/a/`.

`parse_change(data, gerrit_version)` and `changes_from_store(store, as_of)` turn landed
changes into patchsets and change events. Gerrit times are UTC without a zone; they become
`...Z` with microseconds. Message tags (Gerrit 2.15 and later) decide the kind, and older
servers fall back to the message text:

| Message | Event |
| --- | --- |
| `newPatchSet` / `newWipPatchSet` upload | `patchset` at the revision's `created`, `wip` from the tag; untagged uploads (also an untagged UI rebase, commit message edit or published edit) carry the WIP state the toggles left; votes given on push (`Uploaded patch set 2: Code-Review+1.`) follow the upload |
| `setWorkInProgress`, `setReadyForReview` | `wip`, `ready` |
| `Patch Set N: Code-Review+2 Verified-1` | one `vote` per label, on the message's patchset, by its author; `-Label` is 0; a CI bot's tag and the message ID are kept for the comment ↔ build join |
| `deleteVote` `Removed Label±v by <GERRIT_ACCOUNT_n>`, or `deleteReviewer` with `* Label±v by <GERRIT_ACCOUNT_n>` lines | `vote` 0 for account `n`; a removal naming a person without an account ID is skipped with a warning |
| `merged`, `abandon`, `restore` | `merged`, `abandoned`, `restored` |

A vote line with other wording (old label descriptions) is skipped with a warning. Each
change keeps its repo, branch, topic, the version of the run that last saw it, and for a
merged change the merged revision: the current revision, which after a submit by rebase or
cherry-pick is the patchset Gerrit made at submit. That patchset is marked `by_submit` only
when the merge message names its hash or says rebased or cherry-picked, and then gives no
`patchset` event, because nobody uploaded new code; a merge message naming another hash is
reported. Each patchset keeps its commit message for the footer parser.
`GerritChange.input_change(person)` gives a `changes[]` entry of the input file, with
`person` mapping account IDs to pseudonyms (CT-005 owns them). An upload message's change-kind suffix (`Patch Set 1
was rebased`, `Commit message was updated`, `New patch set was added ...`) is not a vote.

Open, to settle with real payloads: which Gerrit version the target server runs and its
exact message wording, whether trivial rebases keep votes (`keeps_votes` is never set yet),
the required label set per change (CT-010), and changes the ingest account can't see
(private changes, restricted refs), which are silently absent.

### Pipeline and log adapters

`cycle_time/ingest/pipelines.py` and `cycle_time/ingest/logs.py` are libraries; they have no
command yet. Each step can run again on its own, and only landing touches ADO or the share:

1. `land_runs(store, build_client, project, min_time=, max_time=, definitions=)` reads the
   build runs queued in the window through an azure-devops `BuildClient`, following
   continuation tokens, and lands each run as the SDK serializes it (the REST shape, fields
   the SDK model knows) as source `ado-pipelines`, kind `build`, object ID the run ID. A
   client that returns a plain list without a continuation token is refused, because it
   would cut the result at the server's page size; so is an empty `definitions` list, which
   ADO reads as all definitions. Running runs are included; a later fetch lands the
   finished payload as a new version, and `latest` returns it.
2. `read_runs(store, definitions)` classifies each run by its pipeline definition through a
   `DefinitionMap` (definition ID or name to `nightly`, `review`, `review-devel` or `guard`; an
   ID wins over a name). Version digits are never read: review and review-devel runs both
   have 999 in the patch field. Only `review` runs are the CI gate (`gate`). A run whose
   definition is not in the map keeps no kind, is flagged `unmapped_definition`, and is
   counted per definition in `unmapped`. The topic is the first non-empty configured key
   (default `topic`) in `templateParameters`, then the queue-time `parameters`, then
   `triggerInfo`; a run without one is flagged `no_topic`, and a run whose `parameters` are not
   JSON is flagged `bad_payload` while the other runs are read. ADO results map to `pass`
   (`succeeded`), `fail` (`failed`, `partiallySucceeded`) and `canceled`; a pipeline never
   says `infra`.
3. `land_logs(store, share_root, rules, runs)` walks each run's directory, named by
   `dir_template` (`{id}`, `{build_number}`, `{definition}`; a name that leaves the share root
   is refused; a directory or file that links out of the share or its directory is skipped
   and reported; a run whose template field, such as the build number, is empty is not
   walked), and lands as source `build-share`, with one `fetched_at` for the whole walk:
   - `log_dir` (run ID): `found`, the path, the tools' globs, and the logs and manifests the walk saw with their
     hashes. A missing directory lands `found: false`. The observation's meta has
     `walk_started` (before the directory was read) and `manifests_skipped` (for a nightly
     without a landed manifest: matches that could not be landed, plus links and directories
     that could hide one; null when none were looked for).
   - `log_excerpt` (`<run>/<path>`): for each file matching a tool's glob, its first `head`
     and last `tail` lines plus every line matching the tool's start or finish pattern, each
     with its line number. Path, tool, size, line count and SHA-256 go in the observation's
     meta. Bytes that are not UTF-8 become U+FFFD. A file matching two tools is kept for
     the first; a file whose name is not UTF-8 or has outer spaces is skipped and reported.
   - `manifest` (`<run>/<path>`): a nightly run's files matching `manifest_glob`, byte for
     byte. A nightly without one is reported in the walk summary.
4. `read_builds(store, definitions, rules)` joins runs with their walks, oldest first; a
   newer walk's version of a file replaces an older one's. A log that a later walk no
   longer sees, because the share expired the file or the whole directory, is still read
   from its landed excerpt and the build is flagged `logs_expired`: the store outlives the
   share. Each listing records the tools' globs; a file is carried forward only from a walk of
   the same directory with the same glob for its tool, so a corrected `dir_template` or a
   narrowed glob makes the latest walk authoritative instead of keeping stale files. Per tool, the first start line and the last finish line give its times; a time
   with a zone is `explicit`, one without is read in the rules' IANA `zone` and is
   `inferred`. Every time is returned in UTC, so durations across a DST change are right; a
   local time that happens twice (the earlier is used) or falls in the spring gap is
   reported. A build
   starts at its earliest tool start and finishes at its latest tool finish
   (`started_source`/`finished_source` = `log`); without log times, the pipeline's times
   stay (`ado_pipeline`) with no zone source, flagged `log_dir_missing`, `logs_not_walked`
   or `no_log_times`. `ts_source` is `log`, `ado_pipeline` or `mixed`. The queue time comes
   from the pipeline only. A log start more than five minutes before the queue time, or a
   log finish more than five minutes after the pipeline's finish, is flagged
   `log_outside_pipeline_window` (usually a wrong `zone`). Call the readers inside
   `store.snapshot()`.

Log rules are data (`LogRules.from_mapping`): per tool a name, a glob, `start` and `finish`
regular expressions with a `ts` group, and an optional `strptime` `time_format` (ISO 8601
otherwise). Patterns are applied at walk time to pick lines and at read time to read them,
so a time-format fix needs no re-walk, but a start or finish pattern that missed lines does.

Open, to settle on real data: the share layout (`dir_template`), the manifest file names,
the build parameter that names the topic, each tool's log line formats and the build
machines' zone, and the definition map.

## Scenarios

`tests/cycle_time/scenarios/*.json` are input files with an `expected` block: spans,
flags, queue and metrics derived by hand. They are the executable form of the span
rules:

| File | Shows |
| --- | --- |
| `01_happy_path` | WIP, Ready, +2, then CI; `unattributed` +2 → queue gap |
| `02_ci_on_ready` | CI during review; `close_lag` |
| `03_review_rejected_forgot_wip` | −1, rework ended by a non-WIP upload, ADO late |
| `04_ci_fail_after_infra_retry` | infra retry, real failure, WIP-on rework |
| `05_multi_change_topic` | two changes: last Ready, all +2, all merged |
| `06_two_topics` | critical topic |
| `07_bug_without_code` | `ado_only` |
| `08_reopened` | `closed_interim`, rework after reopen |
| `09_open_cycle` | `open`, left out of percentiles |
| `10_resolved_early` | `ado_mismatch_s`, activity before Active |
| `11_stale_build_verdict` | a pass of the previous patchset doesn't approve the new one |
| `12_rejection_on_other_change` | −1 on A is not cleared by an upload on B |
| `13_active_through_merge` | no reopen, so post-merge time is `close_lag` |
| `14_ado_only_reopen` | Active → Closed → Active starts round 2 |
| `15_overlapping_and_running_builds` | overlapping and unfinished builds in the trace |
| `16_abandoned_tested_change` | abandoning a tested change before or after the pass |
| `17_withdrawn_approval` | a withdrawn sole +2 reopens review; a second +2 holds |
| `18_change_first_seen_by_ready` | a change first seen through Ready retires the earlier pass |
| `19_stale_build_after_merge` | a later patchset merged while CI ran keeps that build stale |
| `20_subsecond_build_order` | 0.8 s before an upload, or the same instant, is not current |
| `21_sibling_merged_after_build` | a sibling merged after the queue time must have been tested |
| `22_merge_is_the_only_event` | a change seen only through its merge still counts as new |
| `23_change_first_seen_by_vote_or_wip` | a first event of any kind makes a change a member |
| `24_sibling_merge_tied_with_queue` | a sibling merged at the queue instant is not in the base |
| `25_ci_labels` | label verdict: per-branch extra label, −1 answered by an upload, a re-run, or nothing |
| `26_reopen_answered_by_merge` | a merge after a reopen ends the reopen's rework |
| `27_sticky_code_review_minus_two` | a −2 survives the upload and blocks a second +2 |
| `28_bug_verified_on_nightly` | `nightly_wait` and `verify_wait`; closed before any nightly; a Task and an unlinked Bug keep `close_lag` |
| `29_unusable_and_partial_nightlies` | a nightly that built nothing, a canceled one, and one with failures that still counts; two changes that reach different nightlies |
| `30_nightly_containment_unknown` | unknown containment keeps `close_lag`, unless it can't matter |
| `31_reopened_bug_nightlies` | each round of a reopened Bug waits for its own nightly |
| `32_restored_change` | a restore, or a merge that implies one, brings back the change, its votes and its build verdict |

`cycle-time trace tests/cycle_time/scenarios/*.json -o demo.json` builds a trace of
all of them.

## Verification and open questions

`tests/cycle_time/` checks every scenario and the partition, input refusals,
strict nesting per trace lane in both modes, percentiles and the CLI.

Open, to settle with real data:

- The CI trigger point (+2, Ready-for-review or every patchset). The rules handle
  all three, and the answer shows how much time lands in `unattributed`.
- Whether a running build should outrank `review_wait` (rule 4 before 6).
- A re-run is any later build of the topic, so a build triggered by another change's
  upload also counts as one. Linking builds to the labels they set (CT-010) would
  narrow this.
- Whether Closed is set automatically on merge (expected `close_lag` ≈ 0).
- Wall time only for now; business time will reuse the team-capacity calendar
  (CT-006).
