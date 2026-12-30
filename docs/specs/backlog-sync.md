# Backlog sync specification, draft

Status: draft. The offline commands below are implemented; everything else is design.
Each section says which task built or will build it, and implemented parts are marked
"Implemented in BS-…". Tasks are `BS-*` in [the backlog](../backlog/); the README has a
usage guide.

| State | Commands and tasks |
| --- | --- |
| Implemented (offline, synthetic fixtures) | `check` (BS-001), `resolve` (BS-009), `export` (BS-002) with `--policy` gate (BS-003, Disclosure from tags BS-021), `likec4` (BS-004), `footer` (BS-005, `--warn-only` and `footer-count` BS-026), `compose` (BS-007), `check --candidate`, `land`, `manifest` (BS-013), `readiness` (BS-014), `execution` (BS-016, spec items and tiers BS-022), `events` (BS-023), `intake` (BS-024), `readiness` no-test-case advice (BS-025) |
| Not built yet | context bundles (BS-006), push sync (BS-008), offline rehearsal for G1 (BS-010), publisher (BS-011), adoption (BS-012), work packets (BS-015), creates (BS-017), incremental refresh (BS-018), staging scanner in CI (BS-019), release-line contract check (BS-020) |

The full design, with its reasoning and alternatives, is
[backlog-sync-design.md](backlog-sync-design.md). This file keeps the
contracts the tasks build against; it changes in the same PR as the code. A design
review added the capture set, the identity registry, typed edges, field
encoding, bound approvals, the publication boundary, adoption and the migration gates.
A second review added stub kinds, direction-preserving edges on disk,
contradictory link ends, registry contention, submit-queue validation, the publishable
file set, write results, execution items staying in ADO, templates and agent work packets.
The third review added one stub table, withheld mandatory parents, paired staging tips,
a discovery cursor, execution seeds, coarse completeness, criterion fingerprints, full-uid
provisional numbers and server-visible write evidence. The fourth review added edge and
item partitions, payload-first edge placement, paired transitions under one active
manifest, a per-uid clearance manifest, internal fingerprint evidence, link diffs within
adopted scope, and create recovery as a separate phase 3 task. The fifth review added
one mirror disposition per uid, neutral stub paths, fenced publication, no blind create
retries and visibility transitions as reconciliation.

## Goal

Move requirement text (Features, User Stories, SRS, test case steps) for a product family
from ADO work items into a Gerrit-reviewed "system model" repository next to the LikeC4
architecture model, so cloud LLMs can read a large, safe part of it as context. ADO stays
complete and keeps everything that executes the requirements: states, assignment,
iterations, rank, comments, test plans and runs, pipelines and releases. LLMs read only
the published surface (see [Publication boundary](#publication-boundary)) and never get
ADO access.

Package `src/workflow_automations/backlog_sync/`, CLI `backlog-sync`. Reads ADO through
`ado_common` (Kerberos session, batching, snapshots). Nothing writes to ADO before BS-008,
and BS-008 needs the owner's approval of its write design first.

## Migration gates

Each gate needs its own evidence; passing one opens only the next.

| Gate | Opens | Evidence |
| --- | --- | --- |
| G1 Offline rehearsal | Nothing outside a private working directory | BS-010 passes on synthetic captures: stable identity on replay, collision-free placement, full source coverage, contradictory link ends resolved or unresolved, typed graph parsed back from disk equal to the source, both stub kinds, stale approvals rejected |
| G2 Internal import | The read-only import into internal Gerrit staging, one subsystem at a time | G1 on a real capture inside the network; coverage has no unexplained gap; registry contention test passes; submit validation bound to both staging tips and the coverage and registry generation (BS-013), with the cross-repository cycle rejected in both orders; an open -> restricted -> open transition with a stable uid committed as one paired candidate, surviving a crash between the two writes (BS-013) |
| G3 Cloud access | Publishing to the cloud-readable surface | BS-011 enforces the publication boundary and the publishable file set; approvals bind to content and policy; legacy area paths cleared by stewards |
| G4 Field fidelity | Adoption of a field | Per-field fidelity report accepted; lossy or redacted fields stay ADO-owned |
| G5 Ownership cutover | BS-008 writes for adopted items in an opened subsystem | BS-012 adoption records; journal with confirmed post-write results; lost-response, unrelated-update and later-edit tests; owner's approval of the write design; build runs and logs, which may expire, already being landed (CT-004) and stage events being recorded (BS-023), so the effect of the cutover can be [measured](value-stream.md#testing-the-claims) |

## Capture set

An export reads a capture set, never a single loose snapshot.

- **Raw captures.** One `ado_common.snapshot` file per saved query (for the pilot, the
  BRQ-scope and SRS-scope queries), kept in trusted internal storage outside both
  repositories, read-only after capture, with its SHA-256 recorded.
- **Manifest** `capture.yaml`: collection URL, project, and for each capture its query
  ID, file, digest and `captured_at`; the traversal policy; the identity registry
  version.
- **Roles.** Each capture has a role. `spec` captures (BRQ and SRS scope) seed item
  files. `execution` captures (for example Tasks and Bugs in release iterations and the
  platform area paths) seed only the private execution view; their items never become
  item files, and an isolated Bug with no SRS link is still found because it is a root.
- **Roots** are the union of the `spec` captures' `roots` (the saved-query results). Snapshot
  `items` also hold filtered neighbours; they never become full items by being present.
- **Allowed traversal** from roots: parents upward until a type with no required parent
  (Epic, or a Feature without one), and typed links one hop. A reached item that is not a
  root, and not a required ancestor, becomes a stub or an explicit exclusion, never a
  full item.
- **Deduplication** by source identity, `(collection, work item ID)`. When captures hold
  different `System.Rev` values of one item, the highest wins and the item is listed;
  equal revisions with different content are an error.
- **Link ends are reconciled per pair, not unioned.** An edge observation belongs to the
  revision of the item that reported it. ADO records a link change on both endpoints,
  so when both endpoints are full records their reports must agree. When they disagree
  (capture 2 has a newer A without the link, capture 1 an older B with it; or a
  reparented child seen under two parents), the pair is refetched together in one
  consistent cut when the run may read ADO; otherwise the edge is `unresolved`. When only
  one endpoint is a full record, its report is used and marked `one-sided`. The coverage
  oracle is this reconciled edge set, never the union of observations.
- **Execution edges are routed, not stubbed.** An edge whose other end is a Task or Bug
  (an SRS child Task, a Bug's link to an SRS) goes to the execution view and is
  reconciled there, separately from the spec graph. It never produces a file, a stub or a
  link on disk; coverage classes it `execution`.
- **Discovery cursor for refreshes** (BS-018, not built yet). `System.Rev` is local to one work item, so it is
  never a global cursor; it stays the per-item comparison. Changed items are discovered
  through the server's reporting work item revisions feed and its continuation token
  (`_apis/wit/reporting/workitemrevisions`), or, where that is unavailable, a WIQL query
  on `System.ChangedDate` with `timePrecision=true` and an overlap window. Results are
  deduplicated by `(ID, Rev)`. The checkpoint (token or timestamp) advances only after
  the batch is durably staged. Exits are found by re-running each scope query for IDs
  only and diffing against the registry's in-scope set; an item that left scope gets the
  disposition `left-scope`, which is never read as a deletion. The choice between the
  feed and WIQL is a phase 0 spike against the ADO Server version.
- **Coverage keeps items and edges apart.** Every item reached ends in exactly one item
  disposition: `exported` (full file), `mirror` (open stub, restricted file),
  `reference` (stub, no payload; filtered, out of scope, held back in both tiers, left
  scope), `execution` (Task or Bug, private view only), `excluded` (with the policy rule)
  or `unresolved`. Every reconciled edge ends in exactly one edge destination:
  `written` (on disk in a tree), `execution` (private view), `withheld` (policy),
  `excluded` (an endpoint excluded) or `unresolved`. `one-sided` is an attribute of an
  edge, not a destination. `coverage.tsv` lists each item and each edge once. A baseline
  is not published while anything is `unresolved` or unexplained.

**Implemented in BS-009** (`backlog-sync resolve --capture capture.yaml --registry
identity.tsv --out DIR`, offline). The manifest holds `collection`, `project`,
`number_field` (the ADO field with the readable number), `number_prefixes` (item type to
prefix, for allocation), `traversal` (`ancestors: required`, `link_hops: 1`, the only
values supported) and `captures`, each with `id`, `role`, `query_id`, `file` (relative to
the manifest), `sha256` and `captured_at`. Every digest, collection, project and query ID
is verified before anything else; captures are then read in (`captured_at`, `id`) order,
never manifest order. Item types map as Epic, Feature, User Story, Requirement and Test
Case to spec items, Task and Bug to execution items, anything else to `excluded`. Spec
roots and their required ancestors (the parent each item's own winning revision
reports) are `exported`; execution roots and every Task or Bug reached are `execution`.
An execution capture never widens spec scope: a root of a spec type there is a spec item
only when the spec policy reaches it on its own (a spec root, a required ancestor or a
neighbour), and is otherwise `excluded`; an execution root whose type is unknown (omitted
or not captured) may be an inaccessible Task or Bug and is `unresolved`, which blocks
publication until a capture can read it;
other neighbours one hop from those items are `reference`; an ancestor or neighbour that
was not captured or was omitted, and whose type is unknown, is `unresolved`. Edges are
the typed links (Hierarchy, Dependency, Blocks, Affects, TestedBy, Duplicate, Related)
with an end in that core. An edge is `agreed` when both endpoints are full records and
both report it, `one-sided` when only one endpoint is a full record, and `unresolved`
when a full endpoint does not report it or when a child is reported under two parents
(every parent edge of that child). Its destination is then `unresolved`, `execution`
(an execution endpoint), `excluded` (an excluded endpoint), `unresolved` (an unresolved
endpoint), `written` (an exported endpoint) or `withheld` (no endpoint with a full
file); with `export --policy`, the gate (BS-003) also moves edges to `withheld`. The run stages `coverage.tsv`
(by uid, in the format `check --combined` reads), `items.tsv` (uid, number, type,
disposition, ADO ID, winning revision and capture, reason) and `report.json` (counts,
revision changes, one-sided edges, publication blocks, notes) in a private sibling
directory, commits the registry, moves the staging directory to `DIR` (which must be
missing or empty) and writes `manifest.json` (registry version, capture digests,
`blocked`) last. Exit 0 when publishable, 1 when written but blocked by anything
`unresolved`, 3 when nothing was written (digest mismatch, equal revisions with
different content, number or binding conflicts, the registry moving on every attempt).

**Intake report (BS-024).** `backlog-sync intake --capture capture.yaml --config
intake.yaml` reads the capture set (digests and sources verified as for `resolve`, items
deduplicated by the revision rule; no registry, nothing written) and checks every full
record of type Feature (a BRQ) whose own `System.IterationPath` is strictly below one of
the release iteration roots, as for footers; other Features are counted as skipped. Origin
and goals are assumed to live in ADO, so they are checked on the captured
items, never on item files, and templates do not change. The config holds
`release_iteration_roots`, `origin` (`date_field`, `kind_field`, `kinds`: the allowed kinds,
any case) and `goal` (`link_type`: the ADO relation name from the BRQ to its goal,
`no_goal_tag`: the "serves no goal" tag in `System.Tags`, any case, no `;`, and optionally
`work_item_type`, any case); unknown keys are errors. Findings, one line each as `#<ADO ID>
[<number>]`, a code and a fixed message: `no-origin-date`, `bad-origin-date` (does not parse
as an ISO 8601 date or time), `future-origin-date` (after the `captured_at` of the capture
that holds the winning revision; a time without a zone is UTC), `no-origin-kind`,
`unknown-origin-kind`, `no-goal` (neither a goal link nor the tag) and
`goal-and-no-goal-tag` (both). A goal link counts when its target is outside the captures;
with `work_item_type`, a target the captures know (as a record or a linked neighbour) counts
only when it is of that type. The report never prints a title, a description, the origin
reference or any field value, so an unknown kind or a malformed date is named, not
quoted. A summary on stderr tells apart Features that link to a goal, that serve no goal
(the tag) and that have neither. It is advice: exit 0 with or without findings, 2 when the
config or the capture set cannot be read.

## Identity registry

`identity.tsv` is a protected, durable input and output of every export from the first
run, kept in the restricted tier and written only by the tool.

| Column | Meaning |
| --- | --- |
| `collection`, `ado_id` | Source identity |
| `uid` | UUIDv7, minted once on first sight |
| `number` | Readable handle, for example `SRS-IPC-0412` |
| `first_seen`, `last_seen` | Capture IDs |

- A known source identity always gets its recorded uid and number, whatever the query
  order, area path, tier or held-back state; held-back and stub items are registered too.
- Numbers come from the source when it has one; a missing number is allocated from the
  prefix's next free value in the registry; two source items claiming one number are an
  error naming both, and neither gets it until a person resolves it.
- Conflicting bindings (one source identity with two uids, one uid or number with two
  source identities) fail the run before anything is written.
- The registry can later be cross-checked against the uid stamped into ADO (BS-008), but
  never depends on it.
- **One writer wins.** The registry has a version. An export reads version N, writes all
  its outputs to a private staging directory, and commits the registry with a
  compare-and-swap from N to N+1. Only after that commit does it expose a manifest tied
  to N+1. A run whose swap fails discards its outputs, reloads and recomputes. Replay
  against a persisted registry reproduces uids exactly; two independent cold starts
  produce the same structure and source numbers, but their newly minted UUIDv7 values
  need not match, and only one of them can be committed.

**Implemented in BS-009.** The file starts with
`# backlog-sync identity registry version N`, then the tab-separated header above, one
row per source identity sorted by collection and ADO ID. A missing file is version 0.
New identities are minted in sorted identity order (so query and capture order never
matter) and every reached item is registered, execution and unresolved items included;
items of no spec type keep an empty number unless the source has one. A known identity
keeps its uid and number even when the source number changes (the run notes it);
`first_seen` stays, `last_seen` becomes this run's latest capture with the item. An
identity bound without a number (for example an unresolved parent whose type was unknown)
gets its first number, from the source or its prefix and with the same collision checks,
when a later run sees it as a spec item; its uid is kept. A registry number is
permanent, so it never uses the `NEW-` prefix reserved for provisional handles: a source
number, an allocation prefix or a loaded row with that prefix fails the run before
anything is committed. The
commit takes an exclusive `identity.tsv.lock` beside the registry, re-reads the version
and replaces the file only if it still equals the version the run read; otherwise the
run discards its staging directory, reloads and recomputes (three attempts).

## Item files

One markdown file per item: YAML front matter plus field sections.

| Key | Meaning |
| --- | --- |
| `uid` | UUIDv7 from the registry; identity for sync and machine links |
| `number` | Readable handle; links use `[[number]]` |
| `type` | `Epic`, `Feature`, `UserStory`, `Requirement`, `TestCase` |
| `parent` | One `[[number]]`; cardinality per type below |
| `likec4` | On a Feature: the LikeC4 element(s) it maps to; explicit, zero or several today |
| `view` | On a User Story: the LikeC4 dynamic view of its scenario |
| `allocated_to` | On an SRS: LikeC4 element FQNs |
| `applies_to` | Products and version ranges, for example `[os-a >= 5.3, os-b]` |
| `contract`, `idl` | Contract marker and IDL references `repo:path#Declaration` |
| typed links | See [Typed edges](#typed-edges) |
| `overrides`, `extends`, `implements` | Product and closed-part composition |
| `tier` | `open` or `restricted` |
| `template` | Template name and version the item claims, for example `srs-ready@1` |

**Parent cardinality.** Epic: zero or one Epic. Feature: zero or one Epic. UserStory:
exactly one Feature. Requirement: exactly one Feature or UserStory. TestCase: none (it
uses `tests`). Epics are exported as grouping items with a title and no requirement
text.

**Execution stays in ADO.** Tasks and Bugs are not item files. Volatile execution data
(state, assignee, iteration, sprint) is not in item files either; a generated internal
view keyed by uid holds it, so board churn never touches the files people author. A
Task has one planning parent and explicit links to the SRS criteria it implements or
verifies. A Bug records the observed product and build, the expected criterion at that
baseline and the affected requirements; fixes are tracked per release. A release
iteration alone does not identify a requirement. An execution item with no SRS link is
in an explicit `unmapped` state with a triage owner, not silently dropped. The link
type for "implements or verifies a criterion" is chosen in phase 0 against the ADO
Server process.

**Execution view** (`backlog-sync execution --capture FILE --registry FILE [--policy FILE]
[--gate-policy FILE] --out DIR`, BS-016, BS-022). It reads the same capture set as
`resolve`, with no ADO access, and uses only what `resolve` classes as execution: items
with the `execution` disposition (execution roots, so a Bug with no SRS link is found,
and Tasks and Bugs reached as neighbours) and edges routed `execution`, plus `unresolved` edges with an execution end.
It never builds a file, stub or link in a tree. The registry is read, never committed:
every reached item must already be bound by `resolve` on that capture set, otherwise
nothing is written (exit 3). `DIR` must be missing or empty and must not lie inside an
item tree (a directory holding `spec/`, `test-cases/` or `products.yaml`, at `DIR` or
above), judged on its physical path with every symlink resolved, dangling ones included,
so an alias outside a tree cannot point into one; that checked path is the one staged into
and written. It belongs next to the registry in the private directory. In every cell, tabs
and line boundaries (LF, CRLF, bare CR and the other `str.splitlines` boundaries) become
spaces, so each row keeps the header's column count. The files are staged
and moved into place together, `manifest.json` (registry version, capture digests, counts
by status, ownerless uids) last. None of the files is on the publisher's allowlist.

| File | One row per | Content |
| --- | --- | --- |
| `view.tsv` | execution item, by uid | ADO ID, type, `status`, state, reason, assignee, iteration, area, `planning_parent` (uid), `srs` (linked SRS uids), `triage_owner`, product, build, expected criterion (`<SRS uid>#AC-<n>`), fixes, revision, notes, `tier` |
| `by_srs.tsv` | (SRS, execution item, link) | the execution items under each linked SRS, with the criteria the item names for that SRS; a Task linked to two SRS is under both |
| `links.tsv` | execution link, seen from its execution end | kind, `direction` (`out`: the item is the canonical "from" end, so `parent out` names its planning parent; `in`; `both` for `related`), the other end's uid, number, type and disposition, criteria, destination and reconciliation detail |
| `unmapped.tsv` | item whose status is not `mapped` | the triage report: state, iteration, area, owner, `owner_source`, title |
| `spec_items.tsv` | Feature, User Story and Requirement with a full record, linked to a Task or not | uid, ADO ID, number, type, `parent_uid`, `feature_uid` (the Feature above it, through a User Story when there is one; empty on a Feature), area, `tier`; never a title |

**Tiers** (BS-022) come only from `--gate-policy`, the export's `policy.yaml`, through the
classification gate's own rules (Disclosure field, disclosure tags, area default,
fallback); without it every `tier` is empty and the other columns are as before.
Readers treat an empty tier as restricted. In `spec_items.tsv` the tier is the one
`export` gives the item. In `view.tsv` a Task or Bug takes the stricter of its own tier
and those of every SRS it links to; an SRS with no full record in the captures counts as
restricted. Its tier is empty, with a note, when a hard, alias-table or review rule of
the policy matches its title, or an alias-table name is inside an identifier it cites
(read with `-`, `_` and `.` as spaces, as the gate reads numbers), because no export ever
clears a Task or Bug title. The policy's `scope` is not applied to Tasks and Bugs (it
names spec types). The
cycle-time tool shows a title only for an `open` tier
([coupling contract](value-stream.md#coupling-contract)).

`status` is `mapped` when at least one reconciled link joins the item to a Requirement,
whatever its kind (an SRS child Task's parent edge counts, and so does a Bug's
`affects`); `unresolved` when its only SRS links are `unresolved`; `unmapped` otherwise.
A release iteration, a planning parent that is not an SRS, or a criterion field alone never
maps an item. The planning parent is the target of the item's agreed or one-sided
`parent` edge; when that edge is unresolved it is empty and noted. A neighbour reached
without a full record has empty fields and a note. Inaccessible execution roots stay
`unresolved` items in coverage and are not in the view.

The optional policy (`execution.yaml`) names the ADO fields, which are chosen in phase 0;
unknown keys are errors:

```yaml
fields:
  product: Custom.Product                 # observed product
  build: Microsoft.VSTS.Build.FoundIn     # observed build; the default; null disables
  expected: Custom.ExpectedCriterion      # one `<SRS number> AC-<n>` (or `#AC-<n>`)
  criteria: Custom.Criteria               # criteria implemented or verified, `;`/`,`/newline separated
  fixes: Custom.FixedInReleases           # one entry per release, `;`-separated, listed sorted
triage:
  field: Custom.TriageOwner               # wins when non-blank
  owners:                                 # longest whole-segment area prefix, case-insensitive
    - area: Platform\IPC
      owner: team-ipc
  default: platform-triage                # otherwise; no default means no owner
```

ADO snapshots keep no link comments, so criteria come from a field, not from the link. A
criterion reference whose SRS number is unknown, or names an SRS the item is not linked
to, is kept out of the criteria and noted; a malformed one is noted. Exit 0 when every
item that is not `mapped` has a triage owner, 1 when the view was written but some have
none (each listed as `no triage owner: <uid>`), 3 when nothing was written.

**Field sections.** Title is the `title` key. Each other text field is its own section,
opened by a marker line `<!-- field: Description -->` or
`<!-- field: AcceptanceCriteria -->`. A missing marker means the field is absent in ADO;
a marker with nothing after it means empty. A line in field text that would read as a
marker is escaped with a leading backslash on export and unescaped on push. Fields per
type: Epic `Description`; Feature, UserStory and Requirement `Description` and
`AcceptanceCriteria`; TestCase `Description` and `Steps`. Non-blank text before the first
marker belongs to no field and is an error. Moving a paragraph between fields
changes both sections.

**Templates.** Versioned templates per type and maturity (`intake`, `ready`) name the
headings expected inside the field sections. A ready SRS has scope, trigger or
preconditions, observable behaviour, failure cases, criteria with stable IDs
(`AC-1`, never renumbered) and a verification method; a contract SRS adds compatibility
and the affected IDL. Intake allows unknowns. Imported items get a gap report against
the template; they are never rewritten to fit it. The matching ADO templates for Tasks
(outcome, evidence) and Bugs (environment, reproduction, expected and actual, regression
evidence) live in ADO.

**Readiness** (`backlog-sync readiness TREE [--base BASE]`, BS-014) reports gaps per full
item under `spec/` and `test-cases/` as `path: rule: detail` lines; exit 0 when clean, 1
with gaps, 2 on usage errors. It only reads. An item is measured against the template its
`template` key names (`<base>@<version>`, for example `srs-ready@1`) or, without one, the
newest `ready` template of its type, so an imported item's report lists what it lacks to
be ready. Stubs have no text and are skipped; a file that does not parse is one `unparsed`
line (run `check`). Version 1 templates:

| Template | Type | Required headings (ATX `#`..`######`, case-insensitive, trailing `:` ignored) |
| --- | --- | --- |
| `srs-intake@1` | Requirement | Description: Scope; Behaviour. Sections may say TBD or Unknown |
| `srs-ready@1` | Requirement | Description: Scope; Trigger or Preconditions; Behaviour (Behavior, Observable behaviour); Failure cases (Failures, Error cases). AcceptanceCriteria: criteria with IDs; Verification (Verification method). With `contract: true`: Description: Compatibility, and a non-empty `idl` key as the affected IDL |
| `feature-ready@1`, `story-ready@1` | Feature, UserStory | Criteria with IDs |
| `tc-ready@1` | TestCase | A non-empty `Steps` field |
| `epic-ready@1` and every other `*-intake@1` | all | Nothing beyond the item schema |

Rules: `template` (unknown name or version, malformed name, template of another type);
`missing-section` (names the field where the heading was found instead, if any);
`unknown` (a ready section that is empty or whose first line starts with the word TBD, TBA
or TODO or with `?`, whatever follows, or is Unknown alone or followed by punctuation:
"TBD, pending review", "TODO!" and "Unknown, ask HW" are gaps, "Unknown errors are logged"
is text); `affected-idl`;
`criterion-id`; `criterion-renumbered`. A section runs to the next heading of the same or
a higher level, so subheadings stay inside it; headings in fenced code are text, and a code
block counts as content. Setext headings and bold lines are not headings. A criterion is a
top-level (unindented) list item of the AcceptanceCriteria field outside fenced code and
outside its Verification section, opened by `AC-<n>:` with `n` from 1 and no leading
zero; its continuation lines are part of its text. Any such list item without a valid ID
is a `criterion-id` gap at every maturity, and so is an ID used twice in one item. In a
ready template a criterion whose text (continuation lines included) is empty or a
placeholder is an `unknown` gap; intake allows it. With
`--base`, items are matched by uid (a moved file is the same item) and criteria are paired
one to one with the base criteria, so one base criterion never matches two new ones.
Pairs are taken greedily: identical text under the same ID first (unchanged criteria are
reserved), then identical text under another ID, then similar text (difflib ratio at least
0.85, so fixing a typo in the same change still matches) under the same ID, then similar
text under another ID, the higher ratio first within each tier. A pair with two IDs is
`criterion-renumbered` (`AC-2 is now AC-3`). Retiring an ID, rewording a criterion and
adding one, even one close to a kept criterion, are not reported. A base file that does not
parse is reported as `base/<path>: unparsed`, so an incomplete comparison never exits 0,
even when the candidate repairs that file. Gerrit CI passes the target branch tip as `BASE`.

**Ready SRS without a test case** (BS-025, advice). Every SRS needs at least one test case,
so `readiness TREE [--open OPEN]` also prints `path: no-test-case: ready SRS that no
TestCase tests (advice)` for each ready Requirement under `TREE` that nobody tests. Ready is
the rule `events` replays: a `ready` template (claimed, or the default) and no gaps against
it; an SRS at intake, or one with gaps, is not listed. A test case covers an SRS when its
file has `tests` naming the SRS (one test case may cover several) or when the SRS has
`tested_by` naming it. A `tested_by` target counts when it is a TestCase in the trees read,
full or stub, or is not in them at all (withheld, or a file that does not parse, which is
already a gap); a target of another type does not. A boundary link is stored on the open
end (Typed edges), so a restricted SRS tested by an open test case is named only by
`tests` in the open tree: run on the restricted tree, `--open OPEN` reads the open tree's
links and types too, and only `TREE`'s SRS are listed. These lines never change the exit
code, which only gaps decide. Stderr notes their count and, without `--open`, that the
check is complete only on the combined trees.

**Stubs.** This table is the one authoritative stub contract; `check` and every task use
it. Stubs, and only stubs, are exempt from parent cardinality.

| Kind | `stub:` | `tier:` | Required keys | Forbidden | `check --combined OPEN RESTRICTED --coverage FILE` requires |
| --- | --- | --- | --- | --- | --- |
| Mirror | `mirror` | `restricted` | `uid`, `number`, `type`, `stub`, `tier` | title, field sections, `applies_to`, outgoing links | A restricted file with the same uid and exactly one `mirror` disposition for the uid; no `reference` disposition |
| Reference | `reference` | `withheld` | `uid`, `number`, `type`, `stub`, `tier` | the same | No restricted file; exactly one `reference` disposition for the uid (filtered, out of scope, held back in both tiers, left scope) |

Stubs carry no edges at all, `parent` included; a stub's relations live on full files or
privately. Every stub lives at a neutral path, `spec/stubs/<uid>.md`, that says nothing
about ancestry. Every file has `tier`; `withheld` is valid only on a reference stub. Any
other missing counterpart, a missing, duplicated or conflicting disposition, is fatal.

**Withheld relationships leave no trace.** A withheld edge appears nowhere in a tree:
not as a key on either end, not as an inverse `children` entry, not in a file path, and
not in a generated element index. Changing only a hidden parent between two existing
Features changes nothing a reader of the open tree can see. The authoritative edge is
kept privately.

**Withheld mandatory parents.** A mandatory parent edge (UserStory to Feature,
Requirement to Feature or UserStory) is never withheld on its own. If policy would
withhold it, or the parent is held back in a way that cannot be shown even as a stub,
the child is held back from that tier instead and becomes a stub there, and the decision
propagates to its descendants in that tier. The authoritative relation is kept in the
private coverage and execution data. An edge absent from a tree because of a
disposition is never read as an ADO unlink (see link diffs in
[Push sync](#push-sync)).

**Layout.** Each Feature has one path that depends only on its number:
`spec/features/<FEAT-number>/feature.md`, with its SRS beside it as `SRS-*.md`. LikeC4
element indexes `spec/elements/<fqn>.md` are generated, list the Features mapped to the
element, and are never edited. User Stories live in `spec/scenarios/<US-number>/story.md`
with their SRS; Epics in `spec/epics/`; stubs in `spec/stubs/`; `test-cases/`.

**Review level in the file name** (not built yet). A contract SRS is named `<number>-<slug>.contract.md`,
any other `<number>-<slug>.md`, so that OWNERS rules can tell them apart
([design](backlog-sync-design.md#two-levels-of-review)). `check` accepts both names today but doesn't
compare them with `contract:`, and `export` writes `<number>.md` for every SRS.

**New items before they have a number.** An item created in the repo gets its uid when
it is written and a provisional number `NEW-<full uid>` (UUIDv7 puts the millisecond
timestamp first, so a shortened prefix collides for items minted together); its path
uses the same handle. Links to it use the provisional number until the bot assigns the real one at merge and rewrites the links in
the same change. Its ADO ID appears only after the push creates the ADO item. The
change that creates it still carries `TFS:` for the planning item it serves, plus
`Spec-Item: <uid>` per new item, so the bot can link the new ADO item afterwards.

**Check** (`backlog-sync check`) validates offline: schema per type, unique uid and
number, parent cardinality, links resolve, no cycles in hierarchy or dependencies, `tier`
present, field markers well formed, stubs per the stub table, files at their layout
paths. It prints one `path: rule: detail` line per finding and exits 0 when clean, 1 with
findings and 2 on usage errors. Implemented in BS-001: `uid` must be a lowercase
UUIDv7 in canonical lowercase; a repeated front matter key is an error with both line
numbers (YAML would otherwise keep the last value); links are `"[[N]]"` or unquoted YAML
`[[N]]`, also as block-sequence entries `- [[N]]`; an edge written on both of its ends is an
error (`edge-twice`); a `tests` edge must start at a TestCase whichever key holds it;
`overrides`, `extends`, `implements` and `[[N]]` mentions in field text must resolve (to an
item or a stub) but are references, not ADO edges, and never appear in coverage. A field
mention counts only when it names a readable number or `NEW-<full uid>`, so C++ attributes
such as `[[nodiscard]]` are text; anything inside an inline code span (which may wrap
lines within a paragraph) or a fenced code block is a quoted example, never a mention
(front matter links stay strict). A fence closes only on a line of fence characters,
at least as long as the opener, followed by nothing but whitespace (CommonMark 4.5). Date-like
YAML scalars are read as strings (`title: 2026-02-30` is a title), and a value a YAML
constructor rejects is a `front-matter` finding for that file only. In `--combined`, the
open tree must first pass every open rule on its own (links, references, parent
cardinality, layout), so a clean combined result implies a clean `--open` result for the
same files: an open file cannot lean on a restricted target without a mirror stub, and the
restricted tree cannot supply an open item's parent. An edge between two full items in
different tiers is written on the open item (through a mirror stub); written on the
restricted item it is a `boundary` finding. Generated `spec/elements/` files are not
items.

**Coverage file.** `coverage.tsv` is tab-separated with the header
`record, key, disposition, detail`. An `item` row has the uid as key and an item
disposition; an `edge` row has `kind:from-uid:to-uid` as key and an edge destination.
`check --combined` requires exactly one item row per uid in either tree, matching what
the trees hold (`exported`, `mirror` or `reference`), and that the `written` edge rows
equal the edges parsed from disk. Every row's key is validated before it is indexed: an
item key is a canonical uid; an edge key has a link kind (any lowercase name for an
`execution` edge, whose kinds come from ADO) and two distinct canonical uids; a `related`
key is put in sorted endpoint order before indexing, so one symmetric edge cannot carry two
destinations. After the whole file is read, every edge endpoint needs an item row; an
`execution` edge needs an `execution` item at one end, and a `written` or `withheld` edge
may not touch one. A coverage
file that cannot be read, decoded as UTF-8 or parsed as TSV (strict quoting) is one
`coverage` finding with the line, and no coverage comparison runs on a partial parse.

- `check --open DIR` validates the open tree alone: every link from open items resolves
  to an open item or a stub.
- `check --combined OPEN RESTRICTED --coverage FILE` overlays the restricted tree: each
  mirror stub is replaced by the restricted item with the same uid, each reference stub
  is matched to its coverage disposition (per the stub table), and the whole graph is
  checked. A restricted tree is never checked alone, because its links to
  open items resolve only against the open tree.

**Submit-time validation.** Two changes can each pass alone and break the graph
together: with B -> C and D -> A, one adds A -> B and another C -> D, and the result is
a cycle that no check of direct neighbours sees. The global checks (reachability,
cycles, unique uid and number) therefore run on the candidate tree the submit queue will
actually produce. Open and restricted are separate repositories joined by stubs and
private coverage, so a candidate is the pair (open tip, restricted tip) plus the coverage
and registry generation, with the change applied to its repository. The result records
all four and is invalid when any of them moves. Promotion is serialized across both
repositories through one queue (a serialized gate, as Zuul's gate pipeline does). Example
it must catch: an open change adds A -> restricted B while a restricted change adds
B -> C, where restricted C already depends on A (stored as `required_by` on A).

**Paired transitions.** Some changes must touch both trees at once: reclassifying a full
open item to Restricted (open file becomes a mirror stub, restricted file appears, same
uid) or back. Either order of two single-repository changes passes through an invalid
state (a mirror without its file, or two full records for one uid). So one logical
candidate may carry a change to each repository plus the new coverage generation; it is
validated as a whole. A private **active manifest** names the pair of revisions and the
generation that consumers (publisher, resolver, checks, packets) read; nothing reads a
branch tip directly. Both revisions are written first, then the manifest advances in one
compare-and-swap. A crash between the writes leaves revisions no manifest names, which
are invisible; recovery finishes or discards them. Consumers never see a half
transition. The nightly full check stays as a
backstop.

**Implemented in BS-013** (offline, on local git clones of the two staging repositories):

- **State.** A private state directory holds `manifests/NNNNNNNN.json` (serial, open
  commit, restricted commit, generation; the highest serial is active) and
  `generations/<N>/coverage.tsv` and `bindings.tsv` (a registry snapshot may later be
  added beside them; other files of a generation are carried forward unchanged). Entries are immutable: each is
  written to a temporary file, synced, then published with a hard link that fails if the
  name exists, so advancing serial N to N + 1 is a compare-and-swap that exactly one
  writer wins, and a crash leaves no partial entry. `backlog-sync manifest init` starts
  the state at a pair of revisions and a coverage file; `manifest show` prints the active
  entry.
- **Candidate.** `backlog-sync check --candidate --state DIR --open-repo DIR
  --restricted-repo DIR` with `--open-change REV`, `--restricted-change REV`,
  `--coverage FILE`, or any combination (at least one). A change is one commit with one
  parent; it is applied to the tip the way the queue cherry-picks it
  (`git merge-tree --merge-base=<parent>`, no work tree), and a conflict is a `change`
  finding. The whole `check --combined` rule set then runs on the candidate pair; findings
  in the candidate coverage are reported as `coverage.tsv (candidate)`.
  `--open-tip`, `--restricted-tip` and `--generation` default to the active manifest;
  given and different, the result carries a `manifest: stale:` finding.
- **Identity.** Each generation holds `bindings.tsv` (`number`, `uid`): every binding
  the queue has ever accepted, live or retired. `manifest init` seeds it from the initial
  pair and `land` writes a new generation when the candidate adds a binding. Independently
  of coverage (derived or explicit), the candidate must keep all of them plus those of the
  base pair: a number once bound to a uid stays bound to it, even after the item was
  deleted, so a recreated item must reuse its original uid; a uid keeps its readable
  number, and only a provisional `NEW-<uid>` may become a readable number, once. A uid
  replacement, a number swap or a recreation under a new uid is an `identity` finding;
  moving a file with its uid and number passes. A generation without `bindings.tsv`
  fails closed (usage error naming the fix); `backlog-sync manifest rebuild-bindings`
  rebuilds it from every generation's file and every pair a manifest names (all kept
  reachable), refuses a number found with two uids, and advances the manifest to a new
  generation. Unifying this file with the identity registry (`identity.tsv`, BS-009) is an
  open follow-up; until then the two are separate.
- **Candidate coverage.** `--coverage FILE` is the change's new coverage, used as is: a
  reclassification, a new stub or any other disposition change must bring it, which makes
  the paired change and its coverage one candidate. Without it, the candidate coverage is
  the base generation's file with the change's own delta: an `exported` row for a full
  item the change adds, a `written` row for an edge it adds, and the `exported` and
  `written` rows of items and edges it removes dropped.
- **Result.** `--result FILE` writes JSON (`backlog-sync-candidate/1`): `base` (manifest
  serial, open and restricted commits, generation), `changes` (commit ids, coverage file
  path and SHA-256), `candidate` (both tree ids, coverage SHA-256), `findings`, `clean`.
  A result is stale when either tip, the generation or the manifest serial moves.
- **Landing.** `backlog-sync land --state DIR --open-repo DIR --restricted-repo DIR
  --result FILE` refuses a result with findings or a stale one (exit 1, one
  `manifest: stale: <reason>` line per moved component), re-validates the candidate and
  refuses it if the trees or coverage no longer match. It then writes, in order, the new
  generation (only when the coverage changed), the open commit and the restricted commit
  (each on its tip, kept reachable under `refs/backlog-sync/revisions/<id>`, only for a
  repository the candidate changes), and last advances the manifest. A lost swap discards
  what the loser wrote and reports stale. The staging branches are not moved; consumers
  read the manifest.
- **Consumers.** A refresh builds the active pair complete in a fresh private directory
  and switches it in by atomically replacing a symlink, so a reused destination never
  keeps files a newer manifest removed. `.<dest>.refresh` serializes refreshers from
  before the manifest is read until the switch, and a switch never replaces a newer
  serial, so a slow reader of an older manifest cannot republish withdrawn content. A
  consumer reads through a pinned view: a shared lock on `.<dest>.lock` held while it
  resolves the link once and for the whole read, so open tree, restricted tree and
  coverage all come from one generation. The switch and the deletion of the replaced
  snapshot take that lock exclusively and wait for pinned readers. Reading through
  `dest` itself gives no cross-file guarantee. A destination that is a real non-empty
  directory is refused, and trees are only ever written into empty directories.
- **Recovery.** A crash before the swap leaves revisions and generations no manifest
  names. `backlog-sync manifest recover` deletes those revision refs and generation
  directories; it runs inside the serialized queue, never beside a landing.

## Typed edges

One canonical edge per ADO link: `(kind, from uid, to uid)`.

| ADO reference names | Kind | Stored on | Key |
| --- | --- | --- | --- |
| Hierarchy-Forward/Reverse | parent | child | `parent` |
| Dependency-Forward/Reverse | depends_on | successor | `depends_on` |
| Blocks-Forward/Reverse | blocked_by | blocked item | `blocked_by` |
| Affects-Forward/Reverse | affects | affecting item | `affects` |
| TestedBy-Forward/Reverse | tests | test case | `tests` |
| Duplicate-Forward/Reverse | duplicate_of | the duplicate | `duplicate_of` |
| Related (symmetric) | related | endpoint with the smaller uid, among full endpoints | `related` |

- ADO reports a link from both ends; both reports map to the same canonical edge and are
  deduplicated. `ado_common.relations.LINK_TYPES` gains Related (a symmetric end, its
  own inverse), Duplicate and TestedBy (done in BS-002); the ado-graph and ado-triage
  schemas keep listing exactly the names they read today. The reference-name-to-kind
  table and the placement rule live in `backlog_sync/edges.py`.
- **Placement never changes direction.** The canonical edge is independent of which
  file holds it. Each kind has an inverse key used only when the edge must sit on the
  other end: `required_by` for `depends_on`, `blocks` for `blocked_by`, `affected_by`
  for `affects`, `tested_by` for `tests`, `duplicated_by` for `duplicate_of`, and
  `children` for `parent`. Readers rebuild the graph by edge identity
  `(kind, from, to)`, whichever key they found it under.
- **Payload first.** An edge is stored on an endpoint that has a full file in the tree
  being written; a stub never stores an edge. Precedence: (1) the endpoints with a full
  file; (2) among those, the open one (boundary rule below); (3) then the "Stored on" end
  of the table, or the smaller uid for `related`. When the chosen file is not the
  canonical end, the inverse key is used. If neither endpoint has a full file in a tree,
  the edge has no writable endpoint there and is `withheld`. A restricted SRS R related
  to a filtered neighbour F stores `related: [[F]]` on R whatever the uid order, and an
  open A that a reference stub depends on stores `required_by` on A.
- **Boundary edges.** An edge with one open and one restricted endpoint is stored on the
  open endpoint, under the inverse key when the canonical end is the restricted one: if
  restricted B depends on open A, A carries `required_by: [[B]]`, never
  `depends_on`. A restricted child of an open parent appears on the parent as
  `children`, so the child's parent cardinality is untouched. Policy can withhold edges
  by kind or area path; a withheld edge is not written and is counted in `coverage.tsv`
  as `withheld`.
- The typed edge set parsed back from both written trees must equal exactly the
  `written` partition of the reconciled edges; every other edge must be in exactly one
  other destination. A missing or double-counted edge fails. The test parses the combined
  result from disk, with both orientations of one pair, both uid orders, hierarchy and
  tests links included.

## Classification gate

Every exported item passes the gate before it is written (BS-003, below), and CI runs
the same scanner on every change in staging (BS-019, not built yet).

1. Scope allowlist in `sync/policy.yaml`: ADO projects, area paths, types.
2. Field allowlist; nothing outside it leaves ADO.
3. The ADO `Disclosure` field (`Open`/`Restricted`), else a disclosure tag, defaulting
   by area path: platform paths `Open`, product projects and the closed platform parts
   `Restricted`.
4. Scanner: client names, confidential technology-stack components, infrastructure
   details (host names, addresses, internal URLs, lab and CI setup), secrets. It reads
   field text, titles, file paths, front matter and commit messages.
5. **Hard exclusions** (infrastructure, secrets) hold the item in both tiers and cannot
   be overridden by any decision. Client and stack names are replaced by aliases from
   tables owned by each product's disclosure stewards.
6. **Bound decisions.** Held-back items go to a review queue. A decision (`export`,
   `redact`, `keep-out`) is stored with the uid, a digest of the gated field values, a
   digest of the classification inputs (Disclosure field and tags, area path, type,
   alias table versions) and the policy version. Any change to these makes the decision
   stale; the item is gated again and queued again. Decisions are never keyed by uid
   alone.
7. Restricted items become `stub: mirror` in the open tree; held-back and out-of-scope
   neighbours become `stub: reference` with their disposition in private coverage.

Output is two trees with the same layout, open and restricted, written to internal
staging. Findings on authoring are advice (comments, reports); publication is not (next
section).

**Implemented in BS-003** (`backlog-sync export ... --policy policy.yaml [--decisions
decisions.tsv]`, offline). The policy format is in `backlog_sync/policy.py`; `--policy`
replaces `--disclosure-field`, `--default-tier`, `--withhold-kind` and `--withhold-area`
(giving both is a usage error, exit 2). The policy file, every alias table and the
decisions file are inputs like the capture: an `--out` holding any of them is refused,
also with `--overwrite`, before the registry is touched.

- **Scope** (`scope.projects`, `scope.areas` as prefixes, `scope.types`; an omitted key
  allows any value): an item outside it gets no file and is `reference` in coverage,
  "out of scope"; its same-tier children are held back with it.
- **Fields** (`fields`, default title, Description, Acceptance criteria, Steps and
  `Custom.LikeC4`): a field outside the list has no marker; without `System.Title` the
  title is the number.
- **Tier**: the Disclosure field, else the disclosure tags, else the longest
  `disclosure.defaults` area prefix, else `disclosure.fallback` (restricted). Tags are
  read only when the policy names them (`disclosure.tags: {open: disclosure:open,
  restricted: disclosure:restricted}`, both required, distinct, non-empty, no `;`): each
  is matched case-insensitively against the `;`-separated `System.Tags`. Both tags on one
  item, or a tag that disagrees with the field, gives `restricted` and a note in
  `gate.json`; so does a field value other than `Open` or `Restricted`. Other tags are
  ignored, and every other value the sync reads (uid, number, LikeC4, execution fields)
  stays field-only (BS-021).
- **What is scanned.** Every gated value three ways: the ADO source, the source with HTML
  entities decoded, and the final rendered value the export writes (after aliases,
  redactions and conversion, with markdown escapes removed and once more without
  emphasis marks). Aliases and redactions rewrite the decoded document text before it is
  rendered, so `Acme&nbsp;Corp` is replaced and `host&#46;corp&#46;example` is caught.
- **Hard rules** run on the number (paths), title, fields and LikeC4 value of every item
  in both tiers. Built in, and not removable: private keys, credentials (assignments, JSON
  keys, `Authorization` headers, passwords in a URL, known token prefixes),
  IPv4 addresses; `scanner.hard` adds the infrastructure rules. A hit holds the item in
  both tiers. An `export` or `redact` decision for it is refused (stdout `refused
  decision:`, exit 1); the queue never copies a hard-rule match.
- **Aliases** apply to Open items only: every alias-table name (whole word, any case,
  longest first) in title, fields and LikeC4 becomes its alias, and the field's fidelity
  is `redacted` with `alias <id>` reasons while `source_sha256` stays the ADO original. A
  name in the number (separators read as spaces) is the review hit
  `alias-name-in-number`; a name left in the rendered text (split by markup) is
  `alias-name-remains`. Restricted items keep names whole.
- **Identifiers are cleared on their own.** A number shows in paths, links and stubs, so
  the gate checks the number of every reached item, neighbours included. A hard hit
  hides it in both trees; an alias or review hit hides it in the open tree until a
  current `export` decision (a `keep-out` does not clear it). An edge whose writer's tree
  hides the other end's number is `withheld` ("identifier under review"); a child whose
  path would name a hidden parent is held back, and so is a restricted child that an
  open parent would name in `children` (planning uses the writer's placement); an item
  no file may name is `excluded` in coverage instead of `reference`. An item whose
  rendered title, fields or LikeC4 value names a number hidden in its tree (separators
  and case ignored) is held as `hidden-identifier`; no decision on the mentioning item
  lifts that, only clearing the number or changing the text.
- **Redacted output is new text.** After a `redact`, hard, review and alias rules read
  the final output again; a replacement that matches a hard rule is refused (exit 1) and
  the item stays out of both trees.
- **Review rules** (`scanner.review`) run on the aliased text of Open items. A hit holds
  the item (`review pending`) until a current decision: `export` writes it as is,
  `redact` replaces each match with `[redacted]` (or the row's `replacement`), `keep-out`
  holds it (`kept out by review`).
- **Binding.** `review-queue.tsv` lists `uid, number, tier, status (pending, stale,
  hard, refused), rules, where, matches, fields_sha256, inputs_sha256, policy_version`.
  A decision row copies the last four beside `uid` and `decision`. `fields_sha256` covers
  the gated source values (number, title, allowlisted fields, LikeC4); `inputs_sha256`
  covers Disclosure, area path, type, project and the alias table versions, and, when
  the policy reads tags, which disclosure tags are set (any case is the same value). Any
  mismatch makes the decision stale: the item is held and queued `stale`, with the same
  uid. `gate.json` records the policy version, alias tables, held and redacted items,
  queue counts, refusals and notes.

### Stage events

`backlog-sync events --out FILE [--open DIR] [--restricted DIR] [--queue FILE
[--decisions FILE]] [--at TIME]` (BS-023) appends to the internal stage events file what
no other source shows the cycle-time tool. The file format and the event kinds are in
[value-stream.md, Stage events](value-stream.md#stage-events): a header line, then one
JSON object per line with `uid`, `kind`, `at` (UTC), `at_source` and `evidence`.

- **Readiness** is replayed from the open and restricted trees (each a directory in a
  git work tree) over every first-parent commit that touches them, oldest first; the two
  trees are merged by committer time, each keeping its own commit order, so clock skew
  never reorders one history. So an event is dated to the commit that changed
  the state (`at_source: commit`), not to the tip, whenever the command last ran. An SRS
  is ready when its template (the claimed one, or the default `ready` template when it
  claims none) is a `ready` one and `readiness` finds no gaps against it. Every SRS
  starts not ready: `readiness_passed` is its first event, and passing an `intake`
  template gives none. An absent file, a stub, another type or a file that does not
  parse gives no event and keeps the last state, so a gate hold that turns the item into
  a stub never looks like lost readiness. Evidence: template (`unknown` for a claim that
  is not a template name), tree and commit. A run without trees leaves readiness alone;
  a run that omits a tree the file already has readiness from is refused.
- **Gate holds** come from the export's `review-queue.tsv` and the decisions file given
  to that export. An item in the queue is always `gate_queued`, whatever its status,
  even beside a current decision (a refused decision or a hidden identifier still holds
  it). An item whose latest gate event is `gate_queued` and that left the queue is
  `gate_decided` when the decisions file has a decision bound to the digests and policy
  version of the hold it ends, else `gate_cleared` with those digests (an older
  decision, or one the gate never read because the item left the export or its scope,
  did not end the hold). Without `--decisions` every ended hold is `gate_cleared`. Evidence: policy version and both digests, plus the decision for
  `gate_decided`; never the queue's rules, places or matched words. Gate files carry no
  times, so these events use the run's time (`--at`, default now) and say `observed`:
  run the command with each export.
- **Comparison.** Each candidate is compared with the latest event of its group for that
  uid: readiness by kind (the replayed changes after the latest recorded one, matched by
  kind, commit and tree, are added; when that commit is gone from a rewritten history,
  only the current state is added if it differs),
  the gate by kind, both digests, policy version and decision. A repeated run on the
  same inputs leaves the file byte-identical, and a return to an earlier state is
  recorded.
- **The file** is internal and never published. Like the execution view, `--out` is
  refused inside an item tree, judged on its physical path. A foreign or broken file is
  refused, not repaired. New events are written with the old content to a temporary
  file beside it, flushed and renamed over it, so a crash leaves the previous file whole.
  Exit 0 on success, also when there was nothing new; exit 3 on failure, with the file
  left as it was.

## Publication boundary

Not built yet: the publisher is BS-011, and nothing is published before gate G3.

There are two surfaces.

- **Internal staging**: Gerrit repositories inside the network for both tiers. Exports,
  advisory runs and unreviewed changes live only here. Cloud readers have no access.
- **Published surface**: a separate cloud-readable repository written only by the
  publisher. Each publication is a new commit holding the tree of one approved, scanned
  staging revision of the open tier, with a generated commit message and no staging
  history, authors or commit text.

**Publishable file set.** The publisher copies an allowlisted projection, never the
whole tree: `spec/**` and `test-cases/**` item files, the generated element indexes, and
`products.yaml` once stewards clear it. Operational files never leave staging: the
identity registry, any uid-to-ADO mapping, `sync/policy.yaml`, coverage, the review
queue, the execution view and sync state. An unexpected file is an error, not a
silent copy.

**Clearance manifest.** Item files do not carry area paths or Disclosure, so the
publisher cannot judge them from the open revision alone. For each uid in a publication
a private clearance manifest records the digest of the exact projected bytes, the
Disclosure value, the scope status and the policy generation, against the current
active manifest. A publication job names the active manifest generation it was built
from; it is rejected if any entry is missing or if the bytes differ.

**Fenced final step.** The final clearance check and the update of the published ref run
inside the same serialized queue that advances the active manifest, so no promotion can
happen between them. Inside that critical section the publisher rechecks that the active
manifest is still at the job's generation, or that no newer generation touched any of the
job's uids, and then moves the published ref with a compare-and-swap on its old value.
If either fails, the job is dropped and its commit is never made reachable. The published
surface also records the last generation published, so an older job can never follow a
newer one.

The publisher publishes a revision only when it is submitted, the scanner passes on
everything in it (paths, front matter, text), no finding is unresolved, every area
path in it is on the stewards' clearance list, and the clearance manifest matches. Legacy area paths start uncleared, so the
`Open` default alone never publishes anything. A rejected or abandoned change therefore
never reaches the published surface, including through history.

## Export

`backlog-sync export --capture capture.yaml --registry identity.tsv --out DIR` turns a
capture set into the item tree, one way, into a private directory. HTML fields become
field sections; each field gets a fidelity status: `exact` (round-trips after
normalization), `lossy` (tables with merged cells, colours, pasted Word markup) or
`redacted` (aliases or redactions applied). The sync state stores, per field, the source
value digest and the published value digest separately. Comments, history and
attachments are never exported.

**Implemented in BS-002** (`backlog-sync export --capture capture.yaml --registry
identity.tsv --out DIR [--overwrite]`, offline). It resolves and binds exactly as
`resolve` does, then writes into the same staging directory, before the registry commit:
`open/` and `restricted/` trees, `coverage.tsv` (the final dispositions, which
`check --combined` reads), `export.tsv` (where each item went), `fields.tsv` (uid, field,
fidelity, source and published SHA-256, reasons) and `export.json` (tier counts,
held-back items, notes); `manifest.json` comes last. A non-empty `DIR` is refused
without `--overwrite`, and `DIR` may never contain the manifest, a capture or the
registry.

- **Tiers** (without `--policy`) come from `--disclosure-field` (default `Custom.Disclosure`: `Open` or
  `Restricted`, any other value restricted with a note); an item without one gets
  `--default-tier`, restricted unless set. Edge policy: `--withhold-kind KIND` and
  `--withhold-area PATH` withhold tier-boundary edges. These four flags apply only without
  `--policy`; with it, the gate's `disclosure` and `edges` keys replace them (BS-003).
- **Held back.** A UserStory or Requirement whose mandatory parent edge is not written
  (withheld by policy, unresolved, excluded, absent, or a parent of a type it may not
  have) is held back: it gets no file, its coverage row is `reference` with the reason,
  and a held parent holds back its children of the same tier. An optional parent edge of
  a wrong type (a Feature under a Feature) is `withheld`.
- **Placement** follows the table above. A target in the other tier is reached through a
  mirror stub in the open tree; a target without a full file through a reference stub in
  the writer's tree. A reference item no file mentions still gets its reference stub, in
  the restricted tree, so that its `reference` row has its file. Coverage gives a
  restricted item with an open mirror stub `mirror`, every other full item `exported`.
- **Files.** Front matter in this order: `uid`, `number`, `type`, `tier`, `title`,
  `likec4` (Features, from `--likec4-field`, default `Custom.LikeC4`, split on `;` or
  `,`), then link keys in the order of the typed-edge table (canonical key, then its
  inverse), targets sorted. `System.Description`, `Microsoft.VSTS.Common.AcceptanceCriteria`
  and `Microsoft.VSTS.TCM.Steps` become field sections; a field missing from ADO has no
  marker, an empty one has a marker with nothing after it.
- **Fidelity.** HTML converts to a small subset: paragraphs, headings, nested lists,
  preformatted blocks, bold, italic, code, links and line breaks. A field is `exact` only
  when it used nothing else and its markdown parses back to the same document tree;
  tables, styling, images, unknown tags or attributes, and test steps (no way back to steps
  XML yet) are `lossy`. Markdown punctuation in text is backslash-escaped, which also keeps
  a line that would read as a field marker from opening one.

## LikeC4 checks

Reads `likec4 export json`. Reports, without blocking, Features mapped to zero or several
elements and elements with zero or several Features. Generates the element indexes.
Resolves `allocated_to`, `view` and `idl` references, and checks that an SRS's IDL
declarations belong to an element it is allocated to, using LikeC4's service-to-IDL
links.

Implemented in BS-004 as
`backlog-sync likec4 --model DUMP --tree DIR [--tier open|restricted] [--project ID]
[--idl-key KEY] [--element-kinds KIND,...] [--write-indexes | --check-indexes]`. It prints one
`path: rule: detail` line per finding, like `check`, and exits 0 whatever it finds; it
exits 2 only when the dump or the tree cannot be read, or when indexes cannot or may not
be written (the report is printed first).

- **Dump.** The format `likec4 export json` writes (checked against likec4 1.61.1):
  `elements` keyed by FQN and `views` keyed by id, each view with `_type` (`element`,
  `dynamic`, `deployment`). A multi-project dump is a list of such objects; it needs
  `--project` naming one `projectId`. Element names must be LikeC4 FQNs (ASCII segments
  `_*[A-Za-z][A-Za-z0-9_-]*` joined by dots), so an index file name has no path
  separators. Elements a project imports from another (`imports` in the dump) are not
  resolved; check those references against the dump of the defining project.
- **Service-to-IDL links** are read from one element `metadata` key, `idl` by default
  (`--idl-key` for another), whose value is a string or a list of strings, each
  `repo:path` (the whole IDL file) or `repo:path#Declaration` (one declaration). A
  malformed entry is an `idl-syntax` finding on `likec4/<fqn>`; a value that is not a
  string or a list of strings (which LikeC4 never writes) makes the dump unreadable.
- **Mapping report.** A Feature's `likec4` names count once each; names that are not
  elements are `unknown-element` and do not count. `feature-unmapped`: no known element;
  `feature-several`: two or more. `element-unmapped` and `element-several` are reported
  on `likec4/<fqn>`, for every element or, with `--element-kinds`, only for elements of
  those kinds (systems and actors usually have no Feature).
- **References.** An `allocated_to` name that is not an element is `unknown-element`. A
  User Story's `view` must name a dynamic view (`unknown-view` otherwise). Each SRS
  `idl` entry must be `repo:path#Declaration` (`idl-syntax`) and be linked to some
  element (`idl-unlinked`); an element linking the whole file covers every declaration
  in it, one linking a declaration covers only that one. The entry must belong to an
  element in `allocated_to` or to an element nested inside one (a service inside the
  allocated component); otherwise it is `idl-outside`, naming the elements it belongs
  to. An IDL on a parent element does not cover an SRS allocated to its child.
- **Malformed keys are reported, not dropped.** A `likec4`, `allocated_to` or `idl`
  value that is not a list of strings, or a `view` that is not a string, is `unchecked`
  on the item (its schema finding belongs to `check`). Such a Feature is also
  `feature-unmapped`; an SRS with an unreadable `allocated_to` or `idl` gets no IDL
  verdict.
- **Scope.** One tree per run, named by `--tier` (default `open`); the report covers the
  full items of that tree only, and stubs carry nothing to check. A full item whose
  `tier` is not the run's tier (or is missing) is a `tier` finding and is left out of
  the mapping, the references and the indexes, so a restricted Feature misplaced in the
  open tree contributes neither a mapping nor a title to an open index. The restricted
  tree is run with `--tier restricted`. Items that do not
  parse are missing from the report; a note on stderr gives the number of file-level
  `check` findings (parse, schema, duplicate uid or number). Graph rules such as link
  resolution are `check`'s alone.
- **Element indexes.** One `spec/elements/<fqn>.md` per element that at least one Feature
  of the tree maps to: a marker line `<!-- generated by backlog-sync likec4; do not
  edit -->`, the FQN as heading, the element title, and `## Features` with one
  `- [[number]] title` line per Feature in number order. `--write-indexes` needs complete
  input of one tier: when the tree has any file-level `check` finding (an unreadable,
  unparsed or malformed file, or one dropped as a duplicate uid or number), any full
  item of another tier, or any `input-unread` path (a symbolic link, file or directory,
  under `spec/` or `test-cases/`, or a directory that cannot be listed; item discovery
  does not follow links, so a linked `spec/features` would otherwise read as a tree with
  no Features), it prints the report, writes and removes nothing, and exits 2,
  because a Feature that failed to parse would otherwise look like an intentional
  unmapping and its index would be pruned. `--check-indexes` stays advisory and runs
  anyway. With complete input, `--write-indexes` writes the indexes
  and removes generated indexes of elements no Feature maps to any more; `--check-indexes`
  reports `index-missing`, `index-stale` and `index-extra` instead. Only regular files
  that start with the marker are ever replaced or removed: any other entry, including a
  symbolic link, is `index-foreign` and left alone. A symbolically linked `spec/` or
  `spec/elements/` makes both modes exit 2. Names are matched against the directory
  case-insensitively, because macOS and Windows file systems usually are: a foreign
  `Kernel.md` blocks the `kernel.md` index, and a generated index whose name differs only
  in case is reported `index-stale` and rewritten under the right name. Two element names
  that differ only in case would share a file; both are `index-collision` and neither is
  written. A name whose base is a Windows device name (`con`, `prn`, `aux`, `nul`,
  `com1`-`com9`, `lpt1`-`lpt9`) is `index-reserved` and not written.
- **Editors racing a write.** The directory scan proves ownership only at scan time, so
  every change is checked again at the moment it happens. A new index is written to a
  temporary file and published with a create-if-absent hard link (or `O_CREAT | O_EXCL`
  where the file system has no hard links): if someone created the name after the scan,
  their file stays and the run reports `index-collision`. An index is updated or pruned
  by first renaming it to a private `.backlog-sync-*.claimed` name, which atomically takes
  whatever is at the path at that instant, link or file; only if that is byte-identical
  to the text the scan read is it deleted (and, for an update, the new index published as
  above). Otherwise it is put back and reported `index-changed`; if the name was taken
  again meanwhile, the changed file is kept under its `.claimed` name and the finding
  names it. An index being updated is briefly absent, and a run that stops at that
  moment leaves it missing until the next run; it never leaves a truncated index. `check`
  skips `spec/elements/`.

## Commit footers

Commit messages carry git trailers:

```text
tfs-trailer    = "TFS:" SP wi-ref *("," SP wi-ref) LF   ; link only
wi-ref         = "#" 1*DIGIT                            ; ADO work item ID
spec-trailer   = "Spec-Change:" SP change-ref LF
compat-trailer = "Compat:" SP ("additive" / "breaking") LF
spec-item-trailer = "Spec-Item:" SP uid LF              ; new SRS, no ADO ID yet
uid            = UUIDv7, canonical lowercase
```

One parser, `ado_common.trailers`, reads this grammar for backlog-sync and cycle-time
(SH-009, [coupling contract](value-stream.md#coupling-contract)). It returns each
footer's values in message order and names, for each problem, the footer it concerns.
`backlog-sync footer` does not check `Spec-Item:`; cycle-time reads it. The check ignores
those trailers and their problems, except that a footer-shaped line indented under one is still `malformed`. A
continued `Spec-Item:` is not returned, because git reads the continuation into its value.

At least one `TFS:` reference, each ID once, every ID existing and not Removed. Footers
only create links; nothing changes a work item's state. Release attribution (the item's
own release iteration, else its nearest ancestor's, up to the SRS; sprint iterations
ignored) is advice: a mismatch with the branch's release line is a review comment.

### `backlog-sync footer` (BS-005)

```text
backlog-sync footer MESSAGE [--snapshot FILE]... [--release-iterations PATH]...
                    [--branch NAME] [--format text|json] [--comment-char C]
                    [--warn-only]
```

`MESSAGE` is a file (a commit-msg hook passes `$1`) or `-` for stdin (a CI step pipes
`git log -1 --format=%B`). The message file is only read. Exit 0 with no errors (advice
is printed and does not fail), 1 with errors, 2 for usage errors and unreadable
snapshots. `--format json` prints a list of `{severity, rule, message, ids}` for a CI
step to post as review comments.

**Parsing.** As `git interpret-trailers --parse` does: comment lines
(`core.commentChar`, default `#`) and everything below the `>8` scissors line are
dropped, and the message ends at git's patch divider, the first line that is `---`
followed by whitespace or nothing (`----` is not one); a footer-shaped line below the
divider is `malformed`. The trailer block is the last paragraph after the subject, and only when every
line in it is a trailer or a continuation, or when it holds a git-generated trailer
(`Signed-off-by: `, `(cherry picked from commit `) and trailers are at least a quarter
of its lines. So `TFS: #1` followed by a prose line in the same paragraph is not a
trailer, for git or for this check. Keys are case-insensitive (git and ABNF both);
otherwise the grammar above is literal: exactly one space after the colon, none before
it, `#` and digits, `", "` between list entries, one line per trailer. A footer-shaped
line that the block does not accept is `malformed`: `TFS` followed by `:`, `#` or a
digit; `Compat` or `Spec-Change` followed by `:`, or by exactly one word (a missing
colon). Prose that merely starts with the word (`TFS migration notes`, `Compat breaking
changes are listed below`) is not footer-shaped. IDs compare as numbers, so `#048213`
repeats `#48213`. A test runs every fixture message through `git interpret-trailers
--parse`: each ID the check accepts is a TFS trailer for git too, and a TFS reference
git parses that the check does not accept always comes with an error.

| Rule | Severity | When |
| --- | --- | --- |
| `malformed` | error | a footer-shaped line off the grammar, a continuation of a footer, a footer-shaped line indented under another trailer (git folds it into that trailer, e.g. `Change-Id`), or a footer-shaped line outside the trailer block (above it, in the subject, below the patch divider, or in a last paragraph git does not read as trailers) |
| `missing` | error | no well-formed `TFS:` reference |
| `duplicate` | error | an ID named more than once, across trailers or within a list; reported once per ID |
| `compat` | error | more than one `Compat:`, or `Compat: breaking` on a release-line branch |
| `unknown` | error | with `--snapshot`: the ID is not a fetched item; IDs in `omitted` (ADO did not return them), only in `linked`, or fetched without `System.State` cannot be verified either |
| `conflict` | error | with `--snapshot`: records at the ID's highest revision disagree on type, state, iteration or parent |
| `removed` | error | with `--snapshot`: `System.State` is `Removed` |
| `release` | advice | with `--snapshot`, `--release-iterations` and a release-line `--branch`: the attributed release's major differs from the line's, or no attribution was found |

**Lookup.** IDs are validated against `ado_common.snapshot` files only; a live lookup
through `ado_common` is deferred. Several snapshots must come from one ADO collection
(`source.base_url`, compared without case or a trailing slash; a snapshot without one
cannot be combined), since numeric IDs are unique per collection only; otherwise exit 2.
They merge by work item ID, the highest `System.Rev` winning in any order; records at
that revision that disagree on a field the check reads are a `conflict`, never resolved
by input order. A parent in conflict ends the release walk with advice. Without `--snapshot` only the syntax rules run, and a
note on stderr says the IDs were not checked.

**Release attribution.** An iteration is a release iteration when it lies strictly
below a `--release-iterations` root (segment-wise, case-insensitive); everything else,
the sprint hierarchy included, is ignored. The walk starts at the item and follows
`System.Parent` (or a `Hierarchy-Reverse` relation) until a release iteration is found,
stopping after the first Requirement (the SRS). A release-line branch is
`<product>/<major>.x` (optionally `refs/heads/`); the major of a release iteration is
read from its last segment (`5.x`, `5.3`, `v5`). Only the major is compared; the
product in the branch is not matched against the iteration path. Trunk and other
branches get no release advice, because fixes land on trunk first (upstream first).

**Warn-only** (BS-026). With `--warn-only` the check never blocks a change, so it can
run in a Gerrit hook or a CI job from the first day. The rules are the same; severity
`error` becomes `warning`, in text and JSON. The exit code is 0 whatever happens: with
warnings, and also when nothing could be checked (unknown option, unreadable or empty
message, unreadable snapshot, any other failure), which prints `warning: the commit
footer was not checked` and the reason on stderr. Bytes that are not UTF-8 are replaced,
not refused. A good footer prints nothing: the notes about skipped lookups are left out.
The check cannot tell a merge commit from its message, so the README's hook skips
merges, as `footer-count` does. The flag cannot cover the command being absent or
hanging, so the caller adds `timeout` and `|| true` (README).

### `backlog-sync footer-count` (BS-026)

```text
backlog-sync footer-count RANGE [--repo DIR] [--list] [--format text|json]
```

Counts the changes in a git revision range that no `TFS:` footer links to a work item, to
show how much work can be traced. `RANGE` is `A..B`, or one revision for its whole history.
One commit is one Gerrit change; merge commits are left out. Each change is one of:

| Status | When |
| --- | --- |
| `linked` | at least one well-formed `TFS:` reference, even beside a malformed one or an unusable `Compat:` |
| `malformed` | no well-formed reference, but a line that tries to be one (the `malformed` rule above, for `TFS` only) |
| `missing` | neither |

IDs are not looked up, so `linked` does not say that the work item exists. `--list` prints
the full hash and status of each change not linked; JSON always has them. Subjects and
authors are never printed. It is a report: exit 0 whatever it counts, 2 when the range or
the repository cannot be read. In a shallow clone a note says the count may be short, and
JSON has `shallow: true`. The repository is only read.

## Context bundles

Not built yet: bundles are BS-006, work packets and overlap tracking BS-015.

Two steps, split at the boundary.

1. **Internal resolver** (inside the network): from code paths or TFS IDs it uses the
   identity registry and the execution links (Task and Bug links to SRS criteria,
   planning parents) to find the published SRS handles involved. Only an approved
   response crosses to step 2: the published revision, the handles, and one coarse
   completeness value, `complete`, `incomplete` (some links led to items that are not
   published) or `unlinked` (the ID has no SRS link, including unmapped Bugs). A Task
   linked to A, and a Task linked to A and a hidden SRS, both send handles [A] but
   differ in completeness. Counts, kinds and triage details stay private.
2. **Bundle builder** (reads only the published surface at that revision): the LikeC4
   elements involved, their published SRS, criteria and contracts. It copies the
   resolver's completeness value and adds `truncated` when the size budget cut links.

**Work packets.** For an agent task the bundle becomes a bounded work packet pinned to
the published revision, the product baseline, the criteria and the intended edits, with
the completeness value. Criteria are keyed by `(SRS uid, criterion ID)`, since `AC-1`
recurs in every SRS, and each carries a fingerprint of what gives it meaning at the
selected baseline: the criterion text, the SRS behaviour and precondition sections, the
resolved product overrides (BS-007) and the contract inputs (IDL declaration digests).
The execution view is not part of it, so a board edit never makes a packet stale.

The builder sees only published files, so it does not compute fingerprints. A trusted
internal binder does: it reads the IDL declarations from the service repositories and the
product composition at the baseline, computes each criterion's fingerprint, and binds
them to the packet as opaque digests with the versions of the evidence used. Private
details stay internal; the agent sees digests. If any evidence is unavailable the packet
is marked `evidence-missing` and goes to review instead of being trusted. A changed IDL
declaration with unchanged published markdown changes the fingerprint.

The agent returns a proposed patch and
criterion-to-test evidence. The repository's existing planner, reviewer and
merge-steward roles do the rest: an internal reviewer checks the patch against the
current staging baseline and restricted impacts before a person submits it. Agent output
never enters the publisher or the ADO write path directly.

**Overlap and staleness.** Work in flight is tracked by uid and by field or criterion.
The tool warns when two packets touch the same criterion, revalidates at submit, and
asks for renewed review when a criterion fingerprint a packet was built against has
changed: if the SRS changes queue capacity from 64 to 32, a patch for "AC-1: reject a send
when full" is stale although AC-1's own text did not change, and even with zero Git
conflicts.

## Product composition

Products (`os-a`, `os-b`) build on the platform through BuildStream
junctions. A product SRS states `overrides:` or `extends:` a platform SRS; a closed
platform part's SRS states `implements:` the open contract it replaces. The effective
spec of a product and version is computed from the platform baseline plus its overrides.
A nightly report lists platform SRS that changed under a product override.

### `backlog-sync compose` (BS-007)

```
backlog-sync compose --platform DIR [--platform DIR] [--overlay DIR ...]
                     --product NAME --version V [--upstream DIR ...] [--out FILE [--force]]
```

It reads item trees from directories (no git, no ADO) and never writes to them.
`--platform` is the platform tree checked out at the baseline the product pins; repeat it
for the open and restricted platform trees, and a full file then replaces the mirror stub
of the same uid. `--overlay` is a product tree or a closed-part tree. Trees are named in
output by role and order: `platform`, `platform-2`, `overlay`, `overlay-2`, `upstream`.

**`applies_to`.** A list of entries, each a product with optional constraints:
`os-b`, `os-a >= 5.3`, `os-a >= 5 < 6`. An entry that starts with an operator continues
the previous one, so `[os-a >= 5.0, < 6]` is one range. Operators are `>=`, `>`, `<=`,
`<`, `==`, `!=`; versions are dotted numbers and trailing zeros do not count (`5` is
`5.0`). A product named in two entries is an error, because unions of ranges are not
supported. YAML reads a flow entry that starts with `>` or `!` as syntax, so such a
continuation is quoted: `[os-a, "> 5"]`. No `applies_to` key means every product and
version; an empty list is an error. An SRS whose `applies_to` does not parse is left out
and reported (`applies-to`).

**Effective set.** The Requirements (full files only) of every tree whose `applies_to`
admits the product and version, minus each platform SRS that an applicable overlay SRS
`overrides`. Overrides, extensions (`extends`, which keeps its platform SRS),
implementations and the product's own SRS all ship. `implements` keeps the contract SRS
in the set: the closed part obeys it. `--out` writes the set as TSV sorted by number,
with columns `number uid tree path overrides extends implements` (targets
comma-separated); an existing file is overwritten only with `--force`. An `--out` inside
any `--platform`, `--overlay` or `--upstream` tree, after resolving symlinks and `..`,
or an existing file hard-linked to a file of one, is refused (exit 2) even with
`--force`, so compose never changes its inputs.

**Findings** (`path: rule: detail` on stdout; exit 1 when there is any):

| Rule | When |
| --- | --- |
| `override-target`, `extends-target`, `implements-target` | The target is in no platform tree, only a stub there, in an overlay, or not a Requirement. Checked for every overlay SRS, applicable or not; the SRS itself still ships |
| `implements-non-contract` | The target has no `contract: true`, applicable or not |
| `composition` | `overrides` or `extends` on a platform SRS (`implements` is allowed there, for closed platform parts) |
| `override-inapplicable`, `extends-inapplicable`, `implements-inapplicable` | An applicable SRS points at a platform SRS that does not apply to the product and version |
| `override-conflict` | Two applicable SRS override the same platform SRS |
| `extends-overridden`, `implements-overridden` | An applicable SRS extends or implements a platform SRS that another applicable SRS overrides |
| `applies-to` | `applies_to` does not parse |
| `unique-uid`, `unique-number` | The same uid in two full files, or one number for two uids, across the trees; the platform trees, in the order given, keep the number |
| check's file rules | A file that `check` would not load (`front-matter`, `uid`...) |
| `link-syntax`, `schema` | Only those about `overrides`, `extends` or `implements`: a value that is not a `[[number]]` link (the loader drops the key) or the key on a type that cannot carry it |

Other `check` findings are not repeated; run `check` for them. A Requirement known only
as a stub in every tree is not in the set and is listed in a note on stderr.

**Upstream changes.** `--upstream` is the platform at a later revision (trunk tip, a newer
tag). For each `overrides`, `extends` and `implements` of an applicable SRS, the target is
looked up by uid: `upstream-removed` when it is gone or only a stub there,
`upstream-changed` when its content differs, naming each `field <name>` and `key <name>`
that changed. Content is every field section and every front matter key except `parent`
and `children`, with link keys compared by target, so moving an SRS to another Feature
or file, or quoting its links differently, is not a change. These lines are on stdout
after the findings and also make the exit code 1. Checking `overrides` against the
BuildStream junction configuration, and reading the baseline and versions from
`products.yaml`, wait until their formats are confirmed.

## Adoption

Not built yet (BS-012). An SRS is adopted when somebody next has to change its text, not in
bulk ([design](backlog-sync-design.md#moving-an-srs-to-gerrit)).

In phase 1 ADO owns every field, and the bot refreshes requirement text from ADO into
staging like any other key. Ownership moves per item and field only by adoption:

1. A person reviews the staged value; the adoption record stores the reviewed Git commit
   and the ADO `System.Rev` it came from.
2. Before activation the tool fetches the item again; changes since that revision are
   reconciled as a new staged change and reviewed, and the record moves forward.
3. The base keeps two values: the ADO value at the verified revision and its markdown
   conversion before any repair. ADO is compared with the first and the repo with the second, so a
   repair is an ordinary pending write and not an edit in ADO. After a write, both are what was written.
4. Only then are writes enabled for that field, and every write is conditional on the
   base revision (JSON Patch `test` on `/rev`).

The first change of an adoption holds the converted ADO text, with only conversion damage repaired;
new text comes in a later change. The subsystem's other items stay read-only copies, and linked items
outside it are reference stubs. An item is marked as moved, and locked in ADO, only when its title and
all its text fields are adopted.

A front matter key, not built yet, says whether ADO or the repo owns an item's text. CI accepts a
text change to a copy only together with the switch of that key, which the first change makes. From its
submit on, the refresh compares the text and doesn't overwrite it. To go back, submitted text is pushed or the old
text is restored from the journal, the mark is cleared and the key is switched back; the text then belongs to ADO again.

Lossy and redacted fields are not adopted until a person resolves them; until then they
stay ADO-owned and their repo copy is read-only.

## Push sync

Not before the owner approves the write design: per-field ownership for adopted fields
(repo owns text, hierarchy, links, allocation, applicability; ADO owns state,
assignment, iterations, rank, comments), three-way comparison against the base, dry run
first, opt-in, conditional and idempotent writes, uid stamped into an ADO custom field.
Text of an adopted item goes one way, from the repo to ADO. When a repo-owned field in ADO differs
from what the bot wrote last (before the first write: from the ADO value at adoption), the push writes nothing to that item and reports it for a person to
decide; it neither overwrites the edit nor turns it into a change. BS-008 updates existing items only; creating ADO items from the repo is
phase 3 (BS-017, below).

**Links of adopted items.** The repo owns an edge when the item that stores it is adopted; otherwise
ADO owns it. An edge to a reference stub that a change adds or removes is never pushed: the dry run lists it as
*not pushed*, for a person to set in ADO.

**Link diffs.** Permission to edit a relationship is separate from membership in an edge
set. Within an adopted scope, an edge is visible when both endpoints are fully observed
and its destination is `written`. The diff between base and current is taken over
visible edges only. Visibility transitions in either direction (withheld -> written,
reference -> full, and back) are reconciliation events, not edits: before computing a
delta, the base is updated with the current ADO source relationship for every edge whose
visibility changed, so an edge that ADO already had and that merely became visible is
already in the base. Then an edge visible in current and not in the reconciled base is an
addition; an edge in the base whose endpoints are both still visible in current, but
which is absent, is a removal; a reparent is one removal plus one addition. Hidden or
incomplete edges are left untouched in ADO. The dry run lists every addition and
removal exactly.

**Creates (phase 3).** A create has no ADO ID until the response arrives. The create
request itself sets `Custom.SpecUid` to the already allocated uid and `Custom.SyncOp` to
the operation ID, and the journal records both before sending. On a lost response the
tool queries WIQL for `Custom.SpecUid` = uid: exactly one match carrying the operation
ID is bound in the registry; more than one is held for review. No match is not proof of
failure, because the server may still be processing the request, and ADO offers no
server-enforced idempotency key for creates. So an empty lookup keeps the operation
pending and the lookup is repeated later; a retry happens only on definitive non-commit
evidence (a rejection response before commit) or a person's decision after a bounded
wait. A crash after the create but before the registry binding is recovered the same
way.

**Write journal.** Before a write the journal records the intent: operation ID, work
item, fields, base revision, intended and replaced values. The write itself sets a
custom field `Custom.SyncOp` to the operation ID in the same patch, so the revision it
creates carries server-visible evidence. After it, the journal records the confirmed
post-write revision, found by that marker, and the resulting field digests. Writes are serialized per work
item, because separately adopted fields share one revision.

- **Unknown outcome.** A timeout leaves the operation `unknown`. Before any retry the
  tool reads the item's revisions: a revision carrying the operation's marker means it
  landed; no such revision means it did not. Matching values alone never count as
  proof, because a person may have written the same value independently. If the
  revisions cannot settle it, the operation stays pending review.
- **Revert.** Undo only against a verified post-state: the marked revision exists, and no
  later revision changed the field, even away and back. Unrelated fields changing
  (board updates) do not block undo; the undo then tests the current revision. Any later
  change to the field, or an unproven outcome, stops the undo for review; nothing is
  undone automatically.
- Stopping the bot alone restores nothing, which is why the journal exists.
