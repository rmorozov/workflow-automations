# Backlog sync specification, draft

Status: design, nothing implemented. Tasks are `BS-*` in [the backlog](../backlog/).
The full design, with its reasoning and open questions, is the owner's design document
"Backlog as code, synced with ADO" (2026-12-08 to 2026-12-14). This file keeps the
contracts the tasks build against; it changes in the same PR as the code.

## Goal

Move requirement text (Features, User Stories, SRS, test case steps) for the OS family
from ADO work items into a Gerrit-reviewed "system model" repository next to the LikeC4
architecture model, so cloud LLMs can read a large, safe part of it as context. ADO stays
complete and keeps everything that executes the requirements: states, assignment,
iterations, rank, comments, test plans and runs, pipelines and releases. LLMs read only
the open tier of the repository and never get ADO access.

Package `src/workflow_automations/backlog_sync/`, CLI `backlog-sync`. Reads ADO through
`ado_common` (Kerberos session, batching, snapshots). Nothing writes to ADO before BS-008,
and BS-008 needs the owner's approval of its write design first.

## Item files

One markdown file per item, YAML front matter plus body.

| Key | Meaning |
| --- | --- |
| `uid` | UUIDv7, never changes; identity for sync and links in machine data |
| `number` | Readable handle such as `SRS-IPC-0412`; kept from migration or given at merge |
| `type` | `Feature`, `UserStory`, `Requirement`, `Bug`, `TestCase` |
| `parent` | Exactly one `[[number]]` link; every Requirement has a Feature or User Story parent |
| `likec4` | On a Feature: the LikeC4 element(s) it maps to; explicit, may be zero or several today |
| `view` | On a User Story: the LikeC4 dynamic view of its scenario |
| `allocated_to` | On an SRS: LikeC4 element FQNs; derived from the parent Feature once it maps one-to-one |
| `applies_to` | Products and version ranges, for example `[os-a >= 5.3, os-b]` |
| `contract`, `idl` | Contract marker and IDL references `repo:path#Declaration` |
| `depends_on`, `blocked_by`, `affects`, `related` | Links, stored once: on the waiting or affected item (`affects` on the affecting one) |
| `overrides`, `extends`, `implements` | Product and closed-part composition (see [Product composition](#product-composition)) |
| `tier` | `open` or `restricted` |
| `ado_*` | Written only by the bot: state, assignee, iteration, baselines and similar |

Layout follows LikeC4: `spec/<element path>/index.md` is the Feature,
`spec/<element path>/SRS-*.md` its requirements, `spec/scenarios/US-*.md` the User
Stories, `test-cases/`, `backlog/bugs/`. `sync/ado-map.tsv` maps uid to ADO project and
ID and is written only by the bot.

`backlog-sync check` validates a tree offline: schema, unique uids and numbers, one
parent, links resolve, no cycles in hierarchy or dependencies, `tier` present.

## Export

`backlog-sync export` turns an ADO snapshot (`ado_common.snapshot`, for example from
`ado-graph export --save-snapshot` on the BRQ-scope and SRS-scope saved queries) into the
item tree, one way. HTML fields become markdown; items whose HTML does not round-trip
cleanly are listed in a fidelity report. Comments, history and attachments are never
exported. The pilot scope is the whole platform OS.

## Classification gate

Every exported item passes the gate before it is written, and Gerrit CI runs the same
scanner on every change.

1. Scope allowlist in `sync/policy.yaml`: ADO projects, area paths, types.
2. Field allowlist; nothing outside it leaves ADO.
3. The ADO `Disclosure` field (`Open`/`Restricted`), defaulting by area path: platform
   paths `Open`, product projects and the closed platform parts `Restricted`.
4. Scanner: client names, confidential technology-stack components, infrastructure
   details (host names, addresses, internal URLs, lab and CI setup), secrets.
   Infrastructure hits are rejected in both tiers; client and stack names are replaced
   by aliases from tables owned by each product's disclosure stewards.
5. Held-back items go to a review queue spreadsheet; decisions are stored by uid.
6. Restricted items and anything out of scope that the open tree points at become stubs:
   uid, number, type, parent, `restricted: true`, no text.

Output is two trees with the same layout: open and restricted. Enforcement starts as
advice (comments and reports), not blocking.

## LikeC4 checks

Reads `likec4 export json`. Reports, without blocking, Features mapped to zero or several
elements and elements with zero or several Features. Resolves `allocated_to`, `view` and
`idl` references, and checks that an SRS's IDL declarations belong to an element it is
allocated to, using LikeC4's service-to-IDL links.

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
IDs, the LikeC4 elements involved, their open-tier SRS and contracts, and the open work
items linked to them. Restricted neighbours appear as stubs.

## Product composition

Products (desktop, mobile, server OS) build on the platform through BuildStream
junctions. A product SRS states `overrides:` or `extends:` a platform SRS; a closed
platform part's SRS states `implements:` the open contract it replaces. The effective
spec of a product and version is computed from the platform baseline plus its overrides.
A nightly report lists platform SRS that changed under a product override.

## Push sync

Phase 2, not before the owner approves the write design: per-field ownership (repo owns
text, hierarchy, links, allocation, applicability; ADO owns state, assignment,
iterations, rank, comments), three-way comparison against the last synced value, dry run
first, opt-in, idempotent writes, uid stamped into an ADO custom field. An ADO edit to a
repo-owned field becomes a Gerrit change for review instead of being overwritten.
