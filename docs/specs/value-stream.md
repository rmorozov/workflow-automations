# Value stream specification, draft

Status: partly built, see [Tasks](#tasks). It connects two tools that
stay separate: [backlog sync](backlog-sync.md) (BS), which shapes what enters development,
and [cycle time](cycle-time.md) (CT), which measures how work flows. This file holds what
both sides rely on. Each tool's own specification describes what it does today.

## Purpose

Backlog as code can shorten lead time, but it also adds queues: spec review and the
classification gate. Cycle time measures only a Task or Bug from first Active to Closed, so
it can't see most of what backlog as code changes. The two form a feedback loop: BS is the
regulator, CT the sensor.

- Disclosure is a constraint, never traded for speed. Contract stability is a second
  objective beside lead time.
- **Developer lead time** asks how fast one item flows. It is continuous and per item.
- **Release lead time** asks how much value a time-boxed release ships. Releases leave like
  trains: being a day early gains nothing, missing the cut-off costs a whole period. So
  spill-over and spread matter more than the average.

## Process assumed

An example process that the metrics are defined for. Check each point against your own.

| Topic | Assumption |
| --- | --- |
| Release | Majors at a fixed interval, with a cut-off before the release date. Minors carry critical fixes for the previous major |
| Scope | A few must-must features, plus a large backlog that ships if it is in time and fits the release goals |
| Value | One body has the last word on the rank ("steering rank" below); recorded on the BRQ in `Microsoft.VSTS.Common.BusinessValue` |
| Prioritization | Recorded in ADO by moving the BRQ (Feature) into the release iteration |
| Origin | A customer email, a stakeholder meeting or another event. Recorded as free text or a link to another product's release |
| Goals | Separate BRQs or other work items that BRQs may link to, or one release work item with BRQs mapped by iteration |
| BRQ to SRS | System analysts, project managers and test managers; an SRS carries a SMART definition of done |
| SRS to Tasks | Developers, project managers and team leads, often as a Task titled `[Decomposition] ...` (not enforced) |
| Test design | Test engineers, in parallel with decomposition; at least one test case per SRS |
| Task Closed | The code reached master after CI and autotests |
| Bug Closed | A Bug linked to a requirement is assigned to a test engineer after the merge and verified on the next nightly that has the fix, also when that nightly has some failures. An autotest Bug can close at the merge |
| Spec changes | Decoupled from the code validation pipelines |

Build definitions. Classify a build by its definition, never by version digits, which
several kinds of build may share. The kinds are:

| Definition | What it is | Role in CT |
| --- | --- | --- |
| nightly | Full validation and a potential release candidate; keeps a manifest of repos, artifacts and hashes | The clock for Bug verification; says what a release candidate contains |
| review | Reduced validation; can vote in Gerrit | The CI gate |
| review-devel | Review with extra parameters; no votes | Own lane, never part of the gate |
| guard | Like nightly, with caches and without hardware and other long tests | Own lane, never a verification point |

## Stages

The unit is one SRS. Stages L0 to L7 are cut by milestones:

| Stage | Ends at | Source |
| --- | --- | --- |
| L0 Origin | BRQ created | Origin date on the BRQ; creation date from ADO |
| L1 Prioritize | BRQ first moved into a release iteration | ADO iteration history |
| L2 Specify | SRS ready | `readiness_passed` event; spec review spans from Gerrit |
| L3 Decompose | Decomposition Task Closed, else first implementation Task created | ADO |
| L4 Wait for iteration | First implementation Task Active | ADO |
| L5 Cycle | Last implementation Task Closed | CT cycles |
| L6 Verify | Last Bug linked to the SRS, and opened before the release tag, Closed | ADO, nightly manifests |
| L7 Release tail | First release tag that contains the SRS's changes, per release line | Manifests, git tags |

An implementation Task is any Task linked to the SRS that is not a decomposition Task, with or
without code yet.

Rules:

- **Stages partition the time**, as CT's spans partition a cycle. They run from the origin
  date, or from the BRQ's creation when there is none (L0 is then `unavailable`, not zero). An SRS without a BRQ starts at its own
  creation, with L0 and L1 `unavailable`.
- **Out of order.** A milestone earlier than the one before it is moved up to it, giving a
  zero-length stage flagged `out_of_order`.
- **Open.** The current stage is the first one whose milestone, and every later milestone,
  has not happened. It ends at `as_of` and is flagged `open`; later stages don't exist yet.
- **Missing.** A milestone without data while a later one has happened is `missing`: its
  stage merges into the next, flagged. Time is never dropped.
- **Readiness** counts from the first `readiness_passed`. A later loss is flagged
  `readiness_lost` and moves nothing.
- **Verification is per release line.** L6 ends at the last linked Bug closed, but never
  after that line's tag; a Bug still open at the tag is flagged `open_at_release`. An SRS
  with no such Bug has a zero-length L6 and no flag.
- **Release lines.** A change merged on trunk belongs to the first major whose tag contains
  it, and later majors don't count again. Any other line counts only its own cherry-picks. L6
  and L7 exist once per line the SRS is merged for. Before that line has a tag containing it, the
  current one is `open`; for trunk that is the next major. An SRS whose Tasks merged no code
  has no L7 (`no_code`).
- **Test design runs beside L3 to L5** on its own lane, from ready to the first linked test
  case. A link made before ready gives a zero-length lane. When it ends after L5, the SRS is
  flagged `test_design_critical`.
- **L0 and L1 belong to the BRQ.** Its SRS share them, so they are never summed over SRS.
- **Critical path at every level.** A work item follows its critical topic, an SRS its
  last-closed Task, a BRQ its last SRS.

## Coupling contract

1. **Identity.** CT keys work items by ADO collection and ID. The uid comes only from BS's
   identity registry, through the execution view. CT stores no requirement text.
2. **Links.** One parser reads `TFS: #id[, #id]` for both tools. Spec changes carry the
   footer for the SRS they change. A new SRS has no ADO ID yet, so its change names the
   planning item in `TFS:` and the SRS itself in `Spec-Item: <uid>`; CT reads both.
3. **Hierarchy.** CT reads BS's execution view instead of deriving links itself: `view.tsv`
   for Tasks and Bugs, `by_srs.tsv` for their SRS, and `spec_items.tsv` (BS-022) for the ADO
   ID, parent, BRQ and tier of every SRS and BRQ, including those with no Task yet. Items
   without an SRS are reported as an unlinked share.
4. **Stage events.** BS emits only what ADO, Gerrit and the manifests can't show.
5. **Disclosure.** CT shows a title only when the item's tier is `open`. A missing tier counts
   as restricted. An open tier alone does not clear a title: for Tasks and Bugs BS leaves the
   tier empty when its gate rules match the title (a client name, for example). CT never shows
   the title of an SRS or BRQ. CT output leaves the network only through BS's
   [publication boundary](backlog-sync.md#publication-boundary).
6. **People.** The execution view has an `assignee` column; CT drops it on read and never
   stores it. Reports stay at team level with a minimum cell size, for every stage.
7. **No control loop in code.** CT never writes BS state and BS never gates on a CT metric.

### Stage events

An append-only internal JSON Lines file. The first line is a header with `schema`
`workflow-automations/value-stream-events` and `version` 1. Each event has `uid`, `kind`,
`at` (UTC), `at_source` and `evidence`.

| Kind | Evidence |
| --- | --- |
| `readiness_passed`, `readiness_lost` | Template name and version, spec commit |
| `gate_queued`, `gate_decided`, `gate_cleared` | Policy version and both digests (`fields_sha256`, `inputs_sha256`); the decision for `gate_decided` |

`at_source` is `commit` when it is the committer time of the spec commit, and `observed` when it is
the time of the run that first saw the fact. The gate's queue and decisions files carry no times,
so gate events are `observed` and no more exact than the interval between runs.
`gate_cleared` ends a hold that no decision ended, because the text or the policy changed.
It carries the digests of the hold it ends. Each candidate is compared with the latest event of
its group for that uid: readiness by `kind` only, the gate by kind, digests, policy version and
decision. So a repeated run adds nothing and a return to an earlier state is recorded. Adding a kind is a compatible change; renaming one is not. The file holds
no titles, text or names, and is never published.

## Release metrics

All sets are fixed at the planning date, so a percentage has a stable denominator. Ranks
are ordinal: count items in a set, never add ranks up. The rank order is
`Microsoft.VSTS.Common.BusinessValue` at the planning date, lowest number first: 1 is the top.
This is the reverse of ADO's own convention for the field. Zero counts as no value. BRQs without a value are their own group, never ranked last.

A BRQ is **shipped** in a release when every one of its SRS in scope at the cut-off is in the
release tag, **partial** when only some are, **missed** when none is, and **unknown** when
containment is unknown for one that would decide it. A BRQ with no SRS in scope at the cut-off
is missed and listed as having none. An SRS whose Tasks merged
no code counts as in the tag only when a person confirmed that it needs none. As far as the data shows it, lost or
changed evidence makes a result unknown, never better: an SRS that left its BRQ after planning still
counts for it, and a Task without code or still open leaves its SRS unknown. Shares count shipped BRQs only and
print the partial and unknown counts beside them.

| Metric | Definition |
| --- | --- |
| Must-must delivery | Each must-must BRQ by its state; everything not shipped is listed one by one. A must-must marked after planning is listed separately. This is the main number for "was the promise kept" |
| Goal coverage | Per goal, the share of its candidate BRQs that shipped. BRQs with no goal are their own group |
| Rank share | Share of the top 10, 25 and 50 BRQs by steering rank that shipped |
| Author-time share | Share of `coding` and `rework` time on must-must, goal-aligned, critical-fix and other work. This is elapsed time, not effort |
| Spill-over | BRQs moved to a later release, with the stage each was in at the cut-off |
| Cut-off margin | Per SRS, cut-off minus its last merge or verification |
| Late additions | BRQs moved into the release iteration after planning |
| Minor-release load | Critical fixes shipped in minors for the previous major, recognized by a configured tag or field |

## Containment

A change is in a build when its merged commit is an ancestor of the hash the build's
manifest records for that repo. A cherry-pick has a different hash, so a fix brought to a
release line is checked with the change that merged on that line, never with the trunk commit it was
picked from. A trunk change is checked with its own commit, which a major's line inherits when it branches. This needs
local clones, the manifest and the merged commit Gerrit reports; a missing repo or commit
gives `unknown`, not "no", and stays `unknown` in everything computed from it.

## Testing the claims

| Claim | Signal | Could fail because |
| --- | --- | --- |
| Ready SRS mean less rework | Rounds and `rework` share, ready against not ready | The template checks form, not substance |
| Spec review means fewer reopens | `closed_interim` and reopen rate per SRS | Defects come from code, not the spec |
| Context for models shortens coding | `coding` p50 and p95 per team | Models don't help on this code |
| Contract checks avoid late breaks | Fixes and reverts on release lines | Breaks are in meaning, not syntax |
| Spec review and the gate cost time | Prioritized to first implementation Task | The cost exceeds the gains |

Compare subsystems opened for adoption with those not yet opened, over the same months and with all
their SRS. Inside an opened one, moved and unmoved SRS can't be compared: an SRS moves because it is being changed. SRS imported from
ADO often never pass a readiness template, so L2 alone can't be compared; use the time from
prioritization (end of L1) to the first implementation Task for both groups. ADO and Gerrit
keep their history, and nightly manifests are kept while a release can be in support, so stages
and containment can be computed later. Build logs and pipeline runs
may expire sooner, and gate holds leave no dated trace at all. Landing the first and
recording stage events must therefore start before the first cutover ([gate G5](backlog-sync.md#migration-gates)).

## ADO setup and open points

For whoever runs the ADO project, none of it blocking work on fixtures:

- Mark must-must BRQs with a tag by the planning date. For earlier releases, list them in the release config.
- One work item per release goal, with one link type from the BRQs.
- A tag or field that marks a critical fix, and a tag for a BRQ that serves no goal.
- Origin date and kind as fields on the BRQ. The reference (which customer, which email)
  stays out of them, because it is client detail.
- Enforce the `[Decomposition]` title prefix.

Open: where the nightly manifests are stored, and how long build logs and pipeline runs are
kept.

## Tasks

SH-009, CT-011..CT-023 and BS-022..BS-025 were filed for this design, and CT-001, CT-003, CT-004
and CT-005 were extended for it. The ones still open are the files in `docs/backlog/`.
