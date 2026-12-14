# Backlog sync specification, draft

Status: design, nothing implemented. Tasks are `BS-*` in [the backlog](../backlog/).
The full design, with its reasoning and open questions, is
[backlog-sync-design.md](backlog-sync-design.md) (2026-12-08 to 2026-12-14). This file keeps the
contracts the tasks build against; it changes in the same PR as the code. The owner's
review of 2026-12-14 added the capture set, the identity registry, typed edges, field
encoding, bound approvals, the publication boundary, adoption and the migration gates.

## Goal

Move requirement text (Features, User Stories, SRS, test case steps) for the OS family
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
| G1 Offline rehearsal | Nothing outside a private working directory | BS-010 passes on synthetic captures: stable identity, collision-free placement, full source coverage, valid typed graph, stale approvals rejected |
| G2 Internal import | The whole-platform import into internal Gerrit staging | G1 on a real capture inside the network; coverage report has no unexplained gap |
| G3 Cloud access | Publishing to the cloud-readable surface | BS-011 enforces the publication boundary; approvals bind to content and policy; legacy area paths cleared by stewards |
| G4 Field fidelity | Adoption of a field | Per-field fidelity report accepted; lossy or redacted fields stay ADO-owned |
| G5 Ownership cutover | BS-008 writes for an adopted subsystem | BS-012 adoption records, concurrent-edit and interrupted-push tests, owner's approval of the write design |

## Capture set

An export reads a capture set, never a single loose snapshot.

- **Raw captures.** One `ado_common.snapshot` file per saved query (for the pilot, the
  BRQ-scope and SRS-scope queries), kept in trusted internal storage outside both
  repositories, read-only after capture, with its SHA-256 recorded.
- **Manifest** `capture.yaml`: collection URL, project, and for each capture its query
  ID, file, digest and `captured_at`; the traversal policy; the identity registry
  version.
- **Roots** are the union of the captures' `roots` (the saved-query results). Snapshot
  `items` also hold filtered neighbours; they never become full items by being present.
- **Allowed traversal** from roots: parents upward until a type with no required parent
  (Epic, or a Feature without one), and typed links one hop. A reached item that is not a
  root, and not a required ancestor, becomes a stub or an explicit exclusion, never a
  full item.
- **Deduplication** by source identity, `(collection, work item ID)`. When captures hold
  different `System.Rev` values of one item, the highest wins and the item is listed;
  equal revisions with different content are an error.
- **Coverage.** Every root and every required edge (parent and typed links of exported
  items) ends in exactly one class: exported, stub, excluded (with the policy rule), or
  unresolved (omitted, deleted or inaccessible; an error). `coverage.tsv` lists each one.
  A baseline is not published while any entry is unresolved or unexplained.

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

## Item files

One markdown file per item: YAML front matter plus field sections.

| Key | Meaning |
| --- | --- |
| `uid` | UUIDv7 from the registry; identity for sync and machine links |
| `number` | Readable handle; links use `[[number]]` |
| `type` | `Epic`, `Feature`, `UserStory`, `Requirement`, `Bug`, `TestCase` |
| `parent` | One `[[number]]`; cardinality per type below |
| `likec4` | On a Feature: the LikeC4 element(s) it maps to; explicit, zero or several today |
| `view` | On a User Story: the LikeC4 dynamic view of its scenario |
| `allocated_to` | On an SRS: LikeC4 element FQNs |
| `applies_to` | Products and version ranges, for example `[os-a >= 5.3, os-b]` |
| `contract`, `idl` | Contract marker and IDL references `repo:path#Declaration` |
| typed links | See [Typed edges](#typed-edges) |
| `overrides`, `extends`, `implements` | Product and closed-part composition |
| `tier` | `open` or `restricted` |
| `ado_*` | Written only by the bot: state, assignee, iteration, baselines and similar |

**Parent cardinality.** Epic: zero or one Epic. Feature: zero or one Epic. UserStory:
exactly one Feature. Requirement: exactly one Feature or UserStory. Bug: zero or one of
any type. TestCase: none (it uses `tests`). Epics are exported as grouping items with a
title and no requirement text.

**Field sections.** Title is the `title` key. Each other text field is its own section,
opened by a marker line `<!-- field: Description -->` or
`<!-- field: AcceptanceCriteria -->`. A missing marker means the field is absent in ADO;
a marker with nothing after it means empty. A line in field text that would read as a
marker is escaped on export and unescaped on push. Moving a paragraph between fields
changes both sections.

**Stubs.** `uid`, `number`, `type`, `tier: restricted`, `stub: true`, and `parent` only
when the parent is itself exported or stubbed; no title, text, `applies_to` or links of
its own. Stubs, and only stubs, are exempt from parent cardinality.

**Layout.** Each Feature has one path that depends only on its number:
`spec/features/<FEAT-number>/feature.md`, with its SRS beside it as `SRS-*.md`. LikeC4
element indexes `spec/elements/<fqn>.md` are generated, list the Features mapped to the
element, and are never edited. User Stories live in `spec/scenarios/<US-number>/story.md`
with their SRS; Epics in `spec/epics/`; `test-cases/`; `backlog/bugs/`.

**Check** (`backlog-sync check`) validates offline: schema per type, unique uid and
number, parent cardinality, links resolve, no cycles in hierarchy or dependencies, `tier`
present, field markers well formed.

- `check --open DIR` validates the open tree alone: every link from open items resolves
  to an open item or a stub.
- `check --combined OPEN RESTRICTED` overlays the restricted tree: each stub is replaced
  by the restricted item with the same uid (a stub without one is an error), and the
  whole graph is checked. A restricted tree is never checked alone, because its links to
  open items resolve only against the open tree.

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
| Related (symmetric) | related | endpoint with the smaller uid | `related` |

- ADO reports a link from both ends; both reports map to the same canonical edge and are
  deduplicated. `ado_common.relations.LINK_TYPES` gains Related (a symmetric end),
  Duplicate and TestedBy; the ado-graph and ado-triage schemas keep listing exactly the
  names they read today.
- **Boundary edges.** An edge with one open and one restricted endpoint is stored on the
  open endpoint, pointing at the stub, whatever the table says, so open readers keep the
  reverse dependency. Policy can withhold edges by kind or area path; a withheld edge is
  not written and is counted in `coverage.tsv` as `withheld`.
- An export's typed edge set must equal the source set minus excluded and withheld
  edges; the test compares them directly.

## Classification gate

Every exported item passes the gate before it is written, and CI runs the same scanner
on every change in staging.

1. Scope allowlist in `sync/policy.yaml`: ADO projects, area paths, types.
2. Field allowlist; nothing outside it leaves ADO.
3. The ADO `Disclosure` field (`Open`/`Restricted`), defaulting by area path: platform
   paths `Open`, product projects and the closed platform parts `Restricted`.
4. Scanner: client names, confidential technology-stack components, infrastructure
   details (host names, addresses, internal URLs, lab and CI setup), secrets. It reads
   field text, titles, file paths, front matter and commit messages.
5. **Hard exclusions** (infrastructure, secrets) hold the item in both tiers and cannot
   be overridden by any decision. Client and stack names are replaced by aliases from
   tables owned by each product's disclosure stewards.
6. **Bound decisions.** Held-back items go to a review queue. A decision (`export`,
   `redact`, `keep-out`) is stored with the uid, a digest of the gated field values, a
   digest of the classification inputs (Disclosure, area path, type, alias table
   versions) and the policy version. Any change to these makes the decision stale; the
   item is gated again and queued again. Decisions are never keyed by uid alone.
7. Restricted items and held-back neighbours become stubs in the open tree.

Output is two trees with the same layout, open and restricted, written to internal
staging. Findings on authoring are advice (comments, reports); publication is not (next
section).

## Publication boundary

There are two surfaces.

- **Internal staging**: Gerrit repositories inside the network for both tiers. Exports,
  advisory runs and unreviewed changes live only here. Cloud readers have no access.
- **Published surface**: a separate cloud-readable repository written only by the
  publisher. Each publication is a new commit holding the tree of one approved, scanned
  staging revision of the open tier, with a generated commit message and no staging
  history, authors or commit text.

The publisher publishes a revision only when it is submitted, the scanner passes on
everything in it (paths, front matter, text), no finding is unresolved, and every area
path in it is on the stewards' clearance list. Legacy area paths start uncleared, so the
`Open` default alone never publishes anything. A rejected or abandoned change therefore
never reaches the published surface, including through history.

## Export

`backlog-sync export --capture capture.yaml --registry identity.tsv --out DIR` turns a
capture set into the item tree, one way, into a private directory. HTML fields become
field sections; each field gets a fidelity status: `exact` (round-trips after
normalization), `lossy` (tables with merged cells, colours, pasted Word markup) or
`redacted` (aliases or redactions applied). The sync state stores, per field, the source
value digest and the published value digest separately. Comments, history and
attachments are never exported. The pilot scope is the whole platform OS.

## LikeC4 checks

Reads `likec4 export json`. Reports, without blocking, Features mapped to zero or several
elements and elements with zero or several Features. Generates the element indexes.
Resolves `allocated_to`, `view` and `idl` references, and checks that an SRS's IDL
declarations belong to an element it is allocated to, using LikeC4's service-to-IDL
links.

## Commit footers

Commit messages carry git trailers:

```text
tfs-trailer    = "TFS:" SP wi-ref *("," SP wi-ref) LF   ; link only
wi-ref         = "#" 1*DIGIT                            ; ADO work item ID
spec-trailer   = "Spec-Change:" SP change-ref LF
compat-trailer = "Compat:" SP ("additive" / "breaking") LF
```

At least one `TFS:` reference, each ID once, every ID existing and not Removed. Footers
only create links; nothing changes a work item's state. Release attribution (the item's
own release iteration, else its nearest ancestor's, up to the SRS; sprint iterations
ignored) is advice: a mismatch with the branch's release line is a review comment.

## Context bundles

`backlog-sync context` builds what a cloud model gets for a task: from code paths or TFS
IDs, the LikeC4 elements involved, their published SRS and contracts, and the published
work items linked to them. Restricted neighbours appear as stubs. It reads only the
published surface.

## Product composition

Products (desktop, mobile, server OS) build on the platform through BuildStream
junctions. A product SRS states `overrides:` or `extends:` a platform SRS; a closed
platform part's SRS states `implements:` the open contract it replaces. The effective
spec of a product and version is computed from the platform baseline plus its overrides.
A nightly report lists platform SRS that changed under a product override.

## Adoption

In phase 1 ADO owns every field, and the bot refreshes requirement text from ADO into
staging like any other key. Ownership moves per item and field only by adoption:

1. A person reviews the staged value; the adoption record stores the reviewed Git commit
   and the ADO `System.Rev` it came from.
2. Before activation the tool fetches the item again; changes since that revision are
   reconciled as a new staged change and reviewed, and the record moves forward.
3. The adopted value becomes the three-way base.
4. Only then are writes enabled for that field, and every write is conditional on the
   base revision (JSON Patch `test` on `/rev`).

Lossy and redacted fields are not adopted until a person resolves them; until then they
stay ADO-owned and their repo copy is read-only.

## Push sync

Not before the owner approves the write design: per-field ownership for adopted fields
(repo owns text, hierarchy, links, allocation, applicability; ADO owns state,
assignment, iterations, rank, comments), three-way comparison against the base, dry run
first, opt-in, conditional and idempotent writes, uid stamped into an ADO custom field.
An ADO edit to a repo-owned field becomes a Gerrit change for review instead of being
overwritten. Every write goes through a journal with the intended value, the value it
replaces and the base revision; an interrupted run resumes from the journal, and
`backlog-sync revert --journal` writes the replaced values back under the same
conditions. Stopping the bot alone restores nothing, which is why the journal exists.
