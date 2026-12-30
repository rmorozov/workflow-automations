# Backlog as code, synced with ADO: design proposal

Status: design proposal. The contracts the `BS-*` tasks build against are in
[backlog-sync.md](backlog-sync.md); this document keeps the reasoning and the
alternatives.

## Assumptions

The design is for an organization of this shape. It is an example, not a description of a
particular one; check each point against your own before you use the tools.

- **Part of the content is confidential.** It must never reach a cloud LLM, while the rest should, because models need that context to write code and fix bugs well.
- **An example product.** Names such as `os-a` and terms such as kernel come from an invented operating-system family, chosen because its variants and release lines are familiar from Linux.
- **Large scale.** Tens of thousands of software requirements (SRS) and related items, for a platform and the products built on it.
- **Non-technical users read, rank and comment.** They do not author requirement text.
- **ADO can be tuned** with custom fields and similar process changes.
- **Releases run in parallel**: a new version and maintenance versions at once.
- **ADO structure.** Epics only group items. Features group by component or service. User Stories describe scenarios that touch one or more of them. Requirement items are the SRS, each with exactly one parent, a Feature or a User Story. Test plans depend on them. Saved queries define the BRQ scope (Features) and the SRS scope (Requirements). Affects, Predecessor and Blocks links are many-to-many.
- **Semantic versioning.** A major release may break contracts; a minor release does not.
- **Contracts.** Any item can be a contract, fixed by an SRS. Interfaces are defined in an interface definition language (IDL), in files next to the services that implement them.
- **Architecture as code** in LikeC4, with links from each service to the IDLs it implements. Features may not map one-to-one to its elements at first.
- **Products override parts of the platform** through BuildStream junctions.
- **Commit footer.** Commit messages name their work items in the form `TFS: #0000000`.
- **Release attribution.** SRS belong to a release by their iteration. Tasks and Bugs are children of an SRS, or sit in a release iteration themselves. Sprint iterations are a separate hierarchy.

## Summary

A Gerrit-reviewed repo of markdown items becomes the place where requirements are written, and ADO keeps everything that executes them (states, assignments, sprints, test runs, pipelines, releases). LLMs read only the repo, never ADO. Seven choices make it work at the scale of a product family.

1. **Split "spec" from "backlog".** A requirement describes what the system does and lives as long as the feature does. A PBI or Bug describes a change and ends when the change lands. Think of a legal code and the bills that amend it: the code is rewritten in place, the bills are archived. This repository's own `docs/backlog/` already works this way, with `touches:` pointing at spec sections and done tasks deleted.
2. **Organize the spec by architecture and put it next to the LikeC4 model.** Each SRS is allocated to a LikeC4 element, so the chain code → component → requirements → open work is a lookup. That chain is how a cloud model gets the right few hundred requirements instead of all tens of thousands.
3. **One trunk spec for the whole family, versioned like the kernel.** Each SRS states which products and versions it applies to. Trunk is the next major and each major has a release line whose minors are tags. Contract SRS are marked, so CI can reject a contract break on a release line and derive the required version bump. Changes land on trunk first, as Linux stable fixes go upstream first.
4. **Own each field in exactly one place.** Requirement text and structure belong to the repo. State, assignee, iteration, rank and comments belong to ADO. Once an SRS has moved, its text flows one way, from Gerrit to ADO, and is locked in ADO where the ADO process allows it. An SRS moves when somebody next has to change it ([below](#moving-an-srs-to-gerrit)).
5. **Keep a uid plus a separate mapping, and stamp the uid into an ADO custom field.** The mapping then becomes a rebuildable cache, not a second source of truth.
6. **Two tiers instead of item-by-item triage.** An open tier that cloud models may read, and a restricted tier for confidential content, decided by product variant and area path. Restricted items appear in the open tier as content-free stubs, so the structure stays whole.
7. **ADO stays the home of non-technical users.** They read, rank and comment there, plus a generated read-only site of spec and architecture. backlog-view drops out of the core design: it targets hundreds of items, not tens of thousands.

The invariant that keeps this safe: **ADO always holds a complete, current copy.** Releases, pipelines and test plans never notice the move, and until the first item is locked, stopping the bot ends every phase. After that there is a [way back](#moving-an-srs-to-gerrit). Stopping undoes nothing by itself: fields that the bot already wrote are restored from its journal ([rules](backlog-sync.md)).

## Contradictions and how the design resolves them

The principal contradiction is **openness to LLMs versus confidentiality**: the backlog is valuable to a model only because it holds real product knowledge, and the same knowledge is what must not leak. Everything else is secondary to it, and the gate (below) is the design's centre. The other contradictions shape the mechanics.

| Contradiction | Pole A | Pole B | Resolution in this design |
| --- | --- | --- | --- |
| Openness vs confidentiality (principal) | Cloud models need rich context to code and fix bugs well | Confidential content must not reach them | Two tiers decided by product variant and area path, a scanner for the rest, stubs for what is held back. Cloud models read only the open tier. |
| Completeness vs digestibility | Tens of thousands of SRS are the full truth | No person or model context can hold them | Traceability as the index: code path → LikeC4 element → its SRS → open work. Context is selected along links, not by size. |
| Stability vs evolution of contracts | Apps and services need interfaces that do not break | The platform must keep adding and changing functionality | Semver made checkable: IDL syntax checked by tool, SRS meaning by review; breaks only on trunk; versions derived. |
| Two structural trees | ADO Features group by component and service | LikeC4 models the same components and services | LikeC4 becomes the single source of structure. Features record their elements explicitly now, a CI report drives the mapping to one-to-one, and then Features become its projection. |
| One requirement vs many releases | A requirement has one identity | Each product ships a new and several maintenance versions | Identity is the uid; content is versioned by git; applicability and baselines say which release has which text. |
| One source of truth vs two live systems | Spec-as-code needs the repo to be authoritative | ADO runs boards, sprints, test plans and releases | Ownership per field, not per system. Requirement text that has moved can be changed only in Gerrit. |
| Ease for non-technical users vs review discipline | Read, rank and comment where they already work | Requirement text changes are reviewed in Gerrit | Their activities are all ADO-owned, so they never meet Gerrit. They propose text in an ADO comment, and the SRS's team turns it into a change. |
| Cheap writing vs slow reading | An LLM drafts ten pages in a minute | A person still reads at human speed | Two review levels, a length limit, and an LLM that reads first ([below](#two-levels-of-review)). |
| Stable identity vs readable names | Titles change, components get renamed | People and models need names | A uid for identity, a readable SRS number and the ADO ID as handles. |
| Synchronising vs echoing | Both sides change | A write on one side looks like a change on the other | Three-way comparison against the last synced value; a value that came from the bot is never sent back. |
| Big-bang vs gradual move | One cut-over is clean | Teams cannot stop working | ADO stays complete; an SRS moves to repo ownership when it next has to change. |

The analogy for the whole design: an architect's drawings and a building site. The drawings (the repo) are versioned, reviewed and say what to build. The site log (ADO) records who is working on what today. A foreman's note on the site that the wall should be 10 cm wider is not built from directly; it goes back to the architect as a drawing revision.

## Product family and parallel releases

The spec is one trunk for the whole family, and releases are views of it, the way one kernel source tree builds many configurations and several stable series.

**Variants are attributes, not copies.** Each SRS carries `applies_to`, an expression over products and versions, such as `[os-a >= 5, os-b]`. A shared kernel requirement is written once and applies to every product; a product-specific requirement names its product. Copying requirements per product would turn one fix into N edits that drift apart. If there already is a Kconfig-style feature model, `applies_to` should use its names.

**Semantic versioning, made checkable.** The rule (a major adds functionality and may break contracts; a minor fixes bugs and adds small features without breaking them) becomes something CI can enforce on the spec, not only a promise in release notes.

- **Contracts have two halves: syntax in IDL, meaning in SRS.** The IDL file fixes what a call or message looks like; the SRS fixes what it promises (ordering, limits, error behaviour, timing). Like a building's plumbing: the pipe diameter is checkable by a gauge, the promised water pressure needs a written spec. Any item can be a contract, so the marker is on the SRS, `contract: true`, and an SRS that fixes an interface names its IDL declarations, `idl: [ipc/ports.idl#Port.Send]`.
- **The syntax half is checked by machine.** A compatibility checker compares the IDL at the last tag with the candidate and classifies each change as additive or breaking, as `buf breaking` does for protobuf. The checker is the authority for syntax; no reviewer needs to judge it.
- **The meaning half is checked by review.** A change to a contract SRS needs a contract owner's vote in Gerrit and a `Compat: additive` or `Compat: breaking` footer. CI rejects `breaking` on a release line.
- **Trunk is the next major; each major has a release line.** Trunk holds the spec of, say, os-a 6.0. The branch `os-a/5.x` holds the 5 line, and each minor is a tag on it, `os-a-5.3`. The branches mirror the code's maintenance branches by name.
- **Versions are derived, not declared.** From the two checks, each interface gets its required bump (major if anything breaking, minor if anything additive). The product version is then derived too: a major if any interface or contract SRS broke, otherwise a minor. That works with one product version and keeps working when each interface gets its own.
- **Per-interface versions later.** When interfaces get their own versions, each IDL declaration records the interface version that added it (and removed it, if ever), and `applies_to` on an SRS can name interface versions as well as product versions. Fuchsia's FIDL works this way, annotating declarations with the API level they appeared in; it is a useful reference for a platform with an IDL.
- **`applies_to` uses version ranges.** A small feature shipped in 5.3 and kept in 6 is `os-a >= 5.3`; a requirement dropped in 6 is `os-a >= 5.0, < 6`.

**Upstream first.** A fix or small feature for 5.x lands on trunk first and is then cherry-picked to `os-a/5.x` in Gerrit, exactly as code fixes are, so 6.0 never loses something 5.3 had. The exception is a fix for behaviour trunk no longer has; it lands on the line directly and says so in the commit message.

```mermaid
gitGraph
  commit id: "spec 5.2"
  branch "os-a/5.x"
  commit id: "tag os-a-5.2" type: HIGHLIGHT
  checkout main
  commit id: "fix (compatible)"
  checkout "os-a/5.x"
  cherry-pick id: "fix (compatible)"
  commit id: "tag os-a-5.3" type: HIGHLIGHT
  checkout main
  commit id: "breaking contract change"
  commit id: "trunk = os-a 6.0"
```

Every change starts on trunk; only changes CI and a reviewer accept as compatible travel down to the release line, and each minor is a tag on it.

**ADO keeps one Requirement item per SRS.** Test plans for 5.3 and 6.0 keep linking to the same item. The item shows trunk text, and a custom field lists the baselines (tags) it is in. When a line's text differs from trunk, the item links to the text at that tag, so a tester on 5.3 reads the 5.3 requirement.

**Bugs belong to releases, requirements do not.** "Found in" and "fixed in" stay ADO fields on the Bug, one per release. A bug that shows a requirement was wrong produces a spec change under the upstream-first rule.

**Product specs compose like the build.** Products are assumed to take the platform through a BuildStream junction and override some of its elements; a junction override replaces the whole element, so that product stops receiving upstream changes for it ([BuildStream docs, junction](https://apache.github.io/buildstream/elements/junction.html)). The spec mirrors that composition instead of inventing its own:

- **The platform spec is the base.** Shared SRS live once, with `applies_to` naming the platform versions.
- **A product spec junctions the platform spec at a baseline.** `products/<product>/spec.yaml` names the platform baseline it builds on, the way its BuildStream project pins the platform junction.
- **An override is explicit.** A product SRS that changes platform behaviour carries `overrides: [[SRS-IPC-0412]]`; one that adds behaviour carries `extends:`. CI checks that every overridden SRS corresponds to an element the product's junction actually overrides, so the spec cannot claim a customization the build does not do, or miss one it does.
- **The effective spec is computed.** For each product and version, a tool resolves platform baseline plus overrides into the requirement set that product really ships, like a resolved build graph. Test plans for that product and cloud-model context use the effective set.
- **Overrides inherit the junction's problem.** An overridden SRS no longer follows platform changes, so the nightly check lists platform SRS that changed under a product override, the spec version of "you stopped receiving upstream updates".
- **Product overrides are where client detail lives.** Customer-specific products and their overrides default to the restricted tier; the platform spec they junction stays open.

**At this scale, nothing is processed whole.** The pull is incremental in batches of 200 (the ADO limit `ado_common.query` already handles). `System.Rev` counts revisions of one item only, so it cannot be a global cursor: changed items are discovered through the server's reporting revisions feed and its continuation token, or WIQL on `System.ChangedDate` with time precision and an overlap window, deduplicated by ID and revision, with the checkpoint moved only after durable staging; items leaving scope are found by diffing scope query IDs, and `System.Rev` stays the per-item comparison. Gerrit CI validates the candidate tree, both staging tips together, before submit; a full-graph check (cycles, orphans, dangling allocations) runs nightly as a backstop. A full reconcile with ADO runs weekly to catch anything incremental runs missed.

## Placement next to the LikeC4 architecture

Put the spec in the same Gerrit repo as the LikeC4 model, as one "system model" repo separate from the code repos. Architecture and requirements change together: splitting a component means moving its requirements, and that should be one reviewed change, not two changes in two repos that are briefly inconsistent.

- **Allocation.** Each SRS has `allocated_to: [kernel.ipc.ports]`, a LikeC4 fully qualified name. CI reads `likec4 export json` and rejects an allocation to an element that does not exist, so a rename in the model must move its requirements in the same change.
- **Layout follows the Features, indexes follow the model.** `spec/features/FEAT-IPC-PORTS/` holds a Feature and its SRS; generated `spec/elements/kernel.ipc.ports.md` lists what is allocated to that element, so browsing the architecture stays one walk without making the mapping the file path.
- **Shared link syntax.** LikeC4 descriptions already link elements as `[[kernel.ipc]]` ([LikeC4 docs, links in markdown](https://github.com/likec4/likec4/blob/main/apps/docs/src/content/docs/dsl/markdown-links.mdx)), the same double brackets the spec files use for items. Element `metadata` can carry the area path or owning team ([LikeC4 docs, model](https://github.com/likec4/likec4/blob/main/apps/docs/src/content/docs/dsl/model.mdx)).
- **Context for models.** A cloud model fixing a bug in IPC code is given the IPC element from LikeC4, its SRS, and the open PBIs and Bugs that touch them: the relevant slice chosen by structure instead of tens of thousands of items.
- **Ownership by path.** An OWNERS file per directory lets architects own `arch/` and the team of a subsystem own its `spec/` subtree, so review load is spread rather than funnelled. File names tell the two [review levels](#two-levels-of-review) apart.

The cost is a large repo, tens of thousands of small files. Git handles that well (the Linux kernel has more), but editors and the generated site should work on one subsystem at a time.

### One structure, not two

Features group by component and service, and so does the LikeC4 model. Two trees that describe the same structure will drift, like a building's floor plan and the fire-escape map kept by different people: sooner or later a room exists on one and not the other. The design makes LikeC4 the single source of structure and the Feature tree a projection of it.

- **A Feature points at LikeC4 elements, and converges to exactly one.** Each Feature has one path that depends only on its number, `spec/features/FEAT-IPC-PORTS/feature.md`, and carries `likec4: kernel.ipc`; the element indexes (`spec/elements/kernel.ipc.md`, listing the Features mapped to it) are generated. An earlier draft put the Feature at the element's path, but two Features on one element, two unmapped Features in one area, or one Feature on two elements had no single home. The mapping may not be deterministic at first, so the first step is to make it explicit rather than enforce it: each Feature records zero, one or several elements, chosen once by a person and reviewed in Gerrit. CI then reports, without blocking, Features with no element or several, and elements with no Feature or several. That report is a worklist that shrinks subsystem by subsystem. Once a subsystem reaches one-to-one, CI enforces it there, and the bot creates or renames the ADO Feature to match the model. `allocated_to` on an SRS is derived from its parent Feature in those subsystems; elsewhere it is typed and checked.
- **A User Story is a scenario, and LikeC4 has a matching concept.** LikeC4 dynamic views describe one scenario as a sequence of interactions between elements ([LikeC4 docs, dynamic views](https://github.com/likec4/likec4/blob/main/apps/docs/src/content/docs/dsl/Views/dynamic.mdx)). A User Story carries `view: <dynamic view id>`, and its SRS are allocated to the elements that view touches, so cross-component requirements have a picture and a checked list of participants.
- **Planned structure changes.** LikeC4 can describe a planned model change as a named diff that is applied later ([LikeC4 docs, model diffs](https://github.com/likec4/likec4/blob/main/apps/docs/src/content/docs/dsl/diff.mdx)). That fits work on the next major: the restructuring is reviewed as a diff before it becomes the model, and the Features and SRS it moves are part of the same change.

### IDL across repositories

IDL files live next to their services, in the service repos, while the spec lives in the system model repo. The contract therefore spans two repos, and the design keeps both halves moving together.

- **References carry the repo.** `idl: [svc-ipc:ipc/ports.idl#Port.Send]`. Trunk spec resolves them against each service repo's main branch, and a release line against that repo's matching release branch.
- **Cross-check through LikeC4.** Where the model links each service to the IDLs it implements, CI can check that an SRS's IDL references belong to the element it is allocated to.
- **Spec first now, one Gerrit topic later.** Cross-repo submission may not be atomic, so the spec leads, the way a building permit comes before the construction. A change to a contract SRS is submitted first; the IDL change then names it in a \`Spec-Change:\` footer, and CI in the service repo rejects an IDL change to a referenced declaration without one. A nightly check reports IDL declarations whose SRS text and IDL disagree, which covers the window between the two submits. Once submission can be atomic, the two become one Gerrit topic submitted together. Gerrit can submit a whole topic across repositories at once (`change.submitWholeTopic`), so neither half lands alone.
- **Version annotations live with the IDL.** The "added in interface version N" annotation goes into the IDL or its coupled file, where the compatibility checker and the binding generator both read it. The spec repo stores only the link to the SRS, on the SRS side; a reverse index is generated for the service repos' CI.
- **Until the compatibility checker exists,** the `Compat:` footer and a contract owner's vote carry the whole check. When the checker arrives it takes over the syntax half without changing the process.

## Who owns each field

Every field has exactly one owner per item, and ownership moves from ADO to the repo when an item is adopted ([below](#moving-an-srs-to-gerrit)). Until then the repo holds at most a read-only copy. Only the owner's side may change a value; the other side can propose.

| Field or relation | Owner after adoption | Where it appears in the other system | How the other side proposes a change |
| --- | --- | --- | --- |
| Title, Description, Acceptance criteria | Repo | ADO fields, rendered from markdown to HTML and locked | An ADO comment; the SRS's team makes the change |
| Type | Repo | ADO work item type | A type change in ADO is flagged; type changes are rare and manual |
| Parent (hierarchy) | Repo | ADO Hierarchy link | A re-parent in ADO is reported and put right by a person, in Gerrit or in ADO |
| Dependencies (Predecessor/Successor) | Repo | ADO dependency links | Same as parent |
| `allocated_to` (LikeC4 element), `applies_to` (products, versions) | Repo | ADO custom fields, read-only | None: changed only with the model |
| Baselines (releases containing the SRS) | Repo, from tags | ADO custom field | None |
| Test case steps | Repo | ADO test case steps, once test cases move (phase 3) | Decided before phase 3 |
| Rank | ADO | Not in item files; an ordered list per backlog can be generated | None needed: non-technical users rank in ADO |
| Comments (Discussion) | ADO | Not exported | Decisions are written into the spec text by its authors |
| State, Reason | ADO | Generated internal execution view keyed by uid, not item files | A repo edit is forwarded to ADO after review, if ADO has not moved since |
| Assigned to, Iteration, Remaining work, Effort, Found in, Fixed in | ADO | Same execution view | Same as State |
| Commit, Gerrit, build and test-result links | ADO | Read-only summary written by the bot | None: these are facts, not plans |
| History, attachments | ADO | Not exported | None |
| Test plans, suites, runs, results | ADO | Read-only summary at most | None |

State stays in ADO because developers move items through boards and the cycle-time semantics (Proposed, Active, Resolved, Closed) are measured there. Rank and comments stay in ADO because that is where non-technical users work. Comments are also where commercial detail usually hides, and they are conversation, not specification: like meeting minutes and the law they lead to, only the law is published.

## Moving an SRS to Gerrit

In ADO anyone with edit rights can change the text of a requirement, and the history shows it only afterwards, like a camera that films who changed the lock. In Gerrit nothing changes without a review. So the text moves, but not all of it at once.

- **On first change.** An SRS moves when somebody has to change its text. The first Gerrit change contains the ADO text converted to markdown, with the same meaning: only conversion damage is repaired, and the commit message lists it. The second change has the new text, so the reviewer sees what really changes. Nobody rewrites old SRS in bulk: an uneven SRS that no work touches costs nothing.
- **From a read-only copy.** Before a subsystem is opened, its SRS are imported once as read-only copies, with their required ancestors, and refreshed from ADO. No one reviews or improves them. They let CI check links, and let the first LLM reading compare an SRS with its neighbours. A linked item outside the subsystem is a reference stub. A front matter key says who owns the text. CI accepts a text change to a copy only when the same change switches that key to the repo, as the first change of a move does. From that submit on, the refresh compares the text and no longer overwrites it.
- **All text fields together.** An item counts as moved when its title, description and criteria are all adopted. A half-moved item could be locked in ADO and read-only in the repo at once, so nobody could edit it.
- **One way afterwards.** On submit the bot writes the text to ADO. It compares the ADO text with what it wrote, but never takes text back. This needs no merge of two edited texts, which was the most fragile part of the sync.
- **Features and User Stories** move the same way. They have no detail level: an owner of the subsystem approves them.
- **Links follow the item that stores them.** Each link is stored on one end. When that end has moved, the repo owns the link; otherwise ADO does, and CI rejects a change to it in the repo. A link to a reference stub can't be pushed safely. The dry run lists it as *not pushed*, and a person sets it in ADO.
- **Locked in ADO.** An ADO process rule can make a field read-only for everybody outside a group ([ADO docs, rule reference](https://learn.microsoft.com/en-us/azure/devops/organizations/settings/work/rule-reference?view=azure-devops)). The rule should apply only to items marked as moved, for everybody but the bot's group. **Not verified:** that your ADO version and process type accept such a rule, with both conditions, on the title, the description and the criteria field. Phase 0 tries each field on one item.
- **The lock is not the only guard.** People with the permission to bypass rules can still edit. Before each write the bot compares ADO with what it wrote last, or for the first write with the ADO text that was converted (so a repair is not mistaken for somebody's edit); if they differ, it writes nothing to that item and reports it. A person takes the edit over in a Gerrit change or drops it. If the lock can't be had, this check alone protects the text, and edits are found late.
- **Two homes for a while.** Until every SRS has moved, people have to know where a text lives. The bot puts a line with a link to the file in Gerrit on top of each moved item (part of what it wrote, so not a difference), and a query over the mark lists all of them.
- **The way back.** Stopping the bot is not enough once items are locked: nobody could edit them in ADO, and Gerrit text would no longer arrive. To go back, push what is submitted or restore the old text from the journal, then switch the ownership key back and clear the mark, which unlocks the item and gives its text back to ADO.

An SRS whose text doesn't convert cleanly (merged table cells, pasted Word markup) is repaired by the author in the first change, so the review of the conversion happens where somebody already needs the text.

## Two levels of review

Reviewing every SRS with the same care fails in both directions: contracts get too little attention, and nuances too much. Moving a load-bearing wall needs the engineer; painting a room needs only the people who live there.

| | Contract | Detail |
| --- | --- | --- |
| What it is | Another team, an app or a product relies on it (`contract: true`) | It settles a nuance inside one subsystem |
| File name | `SRS-IPC-0412-port-capacity.contract.md` | `SRS-IPC-0413-queue-order.md` |
| Approval | A contract owner and an owner of the subsystem | One member of the subsystem's team, not the author |
| The reviewer asks | Is the meaning right, is it compatible, who is affected? | Is it right, and is it needed at all? |
| Template | `srs-ready` with compatibility and the affected IDL | A shorter one: behaviour, criteria, verification |

- **The level is in the file name,** because Gerrit's [owners plugin](https://gerrit.openbmc.org/plugins/owners/Documentation/config.md) picks owners by directory and file name, and its guide names no way to use the content. The part between number and ending is required (`check` rejects `SRS-IPC-0412.contract.md`). CI checks that the name agrees with `contract:`.
- **Two approvals need two rules.** An OWNERS file is likely to be satisfied by any one owner of a file, so the contract owner's approval is a second submit requirement for `*.contract.md`. Phase 0 tries that both are really required, that the rule for `.md` doesn't also match contracts, that an author can't approve alone, and what the plugin does with the old name of a renamed file. The bot's refresh of read-only copies, and changes that CI proves to touch only low-risk keys, are exempt.
- **The light path must not attract contracts.** CI rejects a detail that names an IDL, or that an item of another subsystem depends on or links to with Affects. Stubs don't say which subsystem they belong to, so this check runs inside the network with the private registry and coverage; what it can't tell goes to a contract owner. For read-only copies it only reports, so that the contract field can be set in ADO. Lowering a contract to a detail needs a contract owner too.
- **Old contracts arrive as contracts.** The conversion reads the ADO field that marks contracts and names the file accordingly. The export doesn't do this yet.
- **Bloat hides in details.** If nobody outside the team would notice the difference, it belongs in a test or a code comment and not in an SRS. CI warns when a text is longer than a limit for its level. It only warns: a hard limit makes people split one behaviour into three files.
- **A limit on open drafts.** Each author has only a few LLM-drafted SRS in review at a time. Otherwise the queue only moves from writing to reviewing.

**An LLM reads first, and never approves.** It posts one short comment that answers fixed questions:

1. Which other SRS does this contradict or repeat?
2. Which criterion can't be tested?
3. Which statement has no source (a goal, a decision, observed behaviour)?
4. Should this be a contract?
5. Which sentences could go without changing what is built or tested?

It starts without the author's conversation, because a model that helped to write a text tends to defend it. It runs on a model inside the network, since cloud models may not read staging. For a change in the open repo it gets the open repo only, else its comment could quote restricted text; conflicts with restricted SRS are reported in the restricted repo. Its comment is advice: writer and reader may share blind spots, so a clean comment is no reason for a person to skip the text. For contracts the person should read the text before the comment.

CI also posts a link to the rendered page of the change, because reading requirements as a diff of markdown is tiring.

## Identity, mapping and file layout

The uid lives in the frontmatter, with three details: use a time-ordered UUIDv7, stamp the uid into ADO as well, and let only the sync bot write the mapping.

**Three names, three jobs.** Like a passport number, a person's name and their seat number on a flight:

| Name | Example | Job | Who sets it |
| --- | --- | --- | --- |
| `uid` (UUIDv7) | `0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b11` | Identity: never changes across renames, moves and releases; used by sync and machine links | Minted on any branch without a coordinator |
| SRS number | `SRS-IPC-0412` | What engineers, reviewers and certification documents cite | Kept from the source system on migration; for new items, given by the bot at merge, so parallel branches never pick the same number |
| File name | `SRS-IPC-0412-port-capacity.contract.md` | What people browse; links use the number part | Whoever creates the item; for sync a rename is harmless because it keys on `uid`, but the ending `.contract.md` sets the [review level](#two-levels-of-review) |
| ADO ID | `48213` | The handle used in ADO, Gerrit commits and test plans | ADO, at creation; recorded only in the mapping |

Readable numbers matter more than at small scale: with tens of thousands of requirements, people cite `SRS-IPC-0412`, never a uid. Today's `docs/backlog` lets the coordinator allocate IDs; a bot that numbers at merge does the same job without a person.

**Identity starts before any ADO write.** Stamping the uid into ADO comes only with the push in phase 2, so from the very first export the tool keeps a protected identity registry, `(collection, ADO ID) → uid, number`, as an input and an output of every run. Replaying captures, reordering queries, moving an item's area or changing its tier keeps the same uid and number; conflicting bindings or two items claiming one number stop the run. The stamp in ADO later becomes a cross-check, not the source. **Why the mapping stays separate.** Item files stay independent of the tracker, the bot can update the mapping without touching files people are editing, and the mapping can be left out of LLM context. Stamping the uid into ADO (a custom field such as `Custom.SpecUid`, or a tag `uid:0193a5f2` if the process cannot change) means the mapping can be rebuilt with one WIQL query if it is ever lost or corrupted.

**Sync state is not in main.** Sync state (the discovery checkpoint, per-item last seen `System.Rev`, hash of the last pushed content) change on every sync. They live on a separate ref, `refs/meta/backlog-sync`, so main's history shows only meaningful changes and the state is still versioned.

```text
system-model/                 one Gerrit repo, open tier
  arch/                       LikeC4 model (.c4)
  spec/features/FEAT-IPC-PORTS/   one directory per Feature, path from its number
    feature.md
    SRS-IPC-0412-port-capacity.contract.md
  spec/scenarios/US-0042/     User Story and its SRS
  spec/elements/              generated LikeC4 element indexes
  spec/epics/                 Epics as grouping items
  test-cases/                 test case steps, linked to SRS
  products.yaml               products, versions, baselines, feature names
system-model-restricted/      second Gerrit repo, same layout, confidential content
backlog-sync-private/         internal only, never published
  identity.tsv                (collection, ADO ID) → uid, number; written only by the tool
  policy.yaml                 tier rules, exported fields, scanner rules
  coverage.tsv, queue/        coverage dispositions, review queue decisions
  execution/                  generated view: state, assignee, iterations, Task/Bug links
```

A requirement file:

```markdown
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b11
number: SRS-IPC-0412
type: Requirement
parent: "[[FEAT-IPC-PORTS]]"          # exactly one Feature or User Story
allocated_to: [kernel.ipc.ports]     # derived from the parent Feature
applies_to: [os-a >= 5, os-b]
contract: true
idl: [ipc/ports.idl#Port.Send]
depends_on: ["[[SRS-MEM-0107]]"]
tier: open
template: srs-ready@1
title: Port capacity
---

<!-- field: Description -->
## Scope
Kernel IPC ports, all products that include `kernel.ipc.ports`.

## Behaviour
A port queue holds at most `PORT_MAX_MSGS` messages.

<!-- field: AcceptanceCriteria -->
- AC-1: A send to a full port fails with `E_PORT_FULL` without blocking the sender.
- AC-2: A send to a port with free capacity succeeds and enqueues one message.

## Verification
Test cases: [[TC-IPC-0981]]
```

State, assignee and iterations are not in the file at all: they live in a generated internal view keyed by uid, so board activity never touches files people author. Each text field is its own marked section, and criteria carry stable IDs that tests and work packets cite. `touches:` on PBIs is the same idea as today's `docs/backlog` files: it names the spec sections this change amends.

## The classification gate

You do not need to triage every work item. The gate turns one huge decision into a few container decisions plus a short review queue, the way airport security works: trusted lanes for known groups, one scanner for everyone, and secondary inspection only for the bags that set it off.

The repo is a clean room. Nothing enters it except through the gate, and LLMs read only the repo. No ADO MCP or credentials are ever given to a model, which removes the risk at its root rather than managing it.

1. **Scope allowlist (decided once per container).** `sync/policy.yaml` lists approved projects, area paths, products and work item types. Items outside it are not exported at all. You decide dozens of area paths, not thousands of items.
2. **Field allowlist.** Only listed fields leave ADO: title, description, acceptance criteria, type, hierarchy, dependencies, tags and the execution fields from the ownership table. Comments, history, attachments, embedded images and unknown custom fields never leave.
3. **Scanner.** Deterministic rules run on every exported text: dictionaries of customer and partner names, internal codenames and confidential technology-stack components (vendors, products, versions), host names, IP addresses, e-mail addresses, URLs to internal systems, and a secret scanner. A hit holds the item back. Rules live in the policy file and are reviewed in Gerrit like everything else.
4. **Review queue.** Held-back items go to a spreadsheet (the same style as ado-triage's output) with the rule that fired and the matched text. A person marks each one `export`, `redact` (with a replacement) or `keep-out`. The decision is bound to the reviewed content: the uid, a digest of the gated fields, a digest of the classification inputs (Disclosure, area path, type, alias tables) and the policy version. When any of them changes, the item is gated and queued again, because approving revision 7 says nothing about revision 8 that adds a lab URL. Hard exclusions (infrastructure, secrets) cannot be approved at all.
5. **Stubs.** Anything held back or out of scope that the hierarchy still points at becomes a stub: uid, number, type, a parent only when that parent is itself exported or stubbed, no title or text, and a kind: `stub: mirror` for an item the restricted tree holds (the combined check requires that file), `stub: reference` for one neither tree holds (filtered, out of scope, or held back in both tiers; the check requires a recorded disposition instead); stubs are the only items exempt from parent rules, so `check` can validate the open tree alone and the two trees combined. The tree and dependency graph stay whole, and a model can say "this depends on a restricted item" without knowing what it is.
6. **The same gate on the way in.** Gerrit CI runs the scanner on every change, so text typed directly into the repo is checked exactly like exported text. Every item carries `tier:`; CI rejects a missing value.

### Two tiers: open and restricted

Because the aim is that a large part reaches cloud models, held-back content should not just disappear; it should live in a second, internal repo with the same layout and tools. Think of a building with a public lobby and secured floors: the lobby directory lists every floor, but only badge holders go upstairs.

- **`system-model` (open tier).** Everyone in engineering may read it. Cloud models and agents read the published copy of its approved revisions, never this repository, because unreviewed changes live here.
- **`system-model-restricted`.** Same layout, its own Gerrit access list, readable only by people and by tools that run inside your network. Customer-specific variants, contracts, commercial dates and anything the scanner holds back live here.
- **Information flows one way.** A restricted item may link to open items freely. An open item may point at a restricted one only through a stub (uid, number, type, parent, no text). CI in the open repo rejects any text copied from restricted files. This is the old "no write down" rule of multi-level security.
- **Tier follows the product variant first.** In a product family the confidential content usually clusters in customer-specific products and versions, so `applies_to` and `products.yaml` decide most of it: a requirement that applies only to a customer-specific product is restricted by default.
- **Comments never cross.** ADO comments are not exported to either tier; decisions reach the spec only when an author writes them into the requirement text, where review and the scanner see them.
- **Three kinds of secret, three treatments.** Client details go to the restricted tier whole, with the product variant deciding. Infrastructure details (host names, addresses, CI and lab setup, internal URLs) have no place in requirements at all, so the scanner rejects them in both tiers and they stay in ADO or infrastructure repos. Confidential technology-stack components are the subtle case: a cloud model fixing a bug needs to know that a component exists and what it does, not whose product it is.
- **Pseudonyms for the technology stack.** A confidential component appears in the open tier under a stable alias, for example `crypto-provider-a`, with the alias table kept in the restricted tier. The model sees consistent names and can reason about them, much as a protected witness keeps one name throughout a trial; people inside resolve the alias in one lookup. The same alias table serves the LikeC4 model's `technology` fields, which carry the same risk.
- **One boundary for model and spec.** If cloud models may read part of the LikeC4 model, a boundary exists there and the spec tier rules reuse it: an SRS allocated to an element hidden from cloud models is restricted, and CI checks that no open SRS links to a hidden element except through a stub.

People's names in execution fields are a smaller judgement call: the cycle-time spec pseudonymizes people, and team names instead of personal names are a safe default for the open tier.

### Marking rules for teams

Confidential detail can sit in any item, so the gate needs a habit as well as a scanner. The rules borrow from court filings: the judgement is public, and anything confidential goes into a sealed annex that the public version refers to without quoting.

1. **Every item carries a Disclosure field.** A new ADO picklist, `Open` or `Restricted`, on Features, User Stories, Requirements, Bugs and Tasks. Its default comes from the area path: platform paths default to `Open`; product ADO projects default to `Restricted`, and their stewards open whole area paths as they review them, since a product may have open parts; platform parts kept in a separate repo default to `Restricted`. Starting closed costs some review work; starting open risks a leak that cannot be taken back.
2. **Never in an Open item.** Client or customer names (use the client alias), confidential technology-stack components (use the component alias), and infrastructure details of any kind: host names, addresses, lab and CI setup, internal URLs, credentials.
3. **Infrastructure details never go into requirement text at all,** in either tier. They belong in infrastructure repos or ADO attachments, which are never exported.
4. **Split instead of hiding.** When an Open item needs confidential specifics, keep the general requirement in the Open item and put the specifics in a Restricted child or Related item: the public judgement and its sealed annex. Cloud models see the requirement and a stub pointing at the annex.
5. **Stricter is allowed below, looser is not needed.** An Open item may sit under a Restricted parent; the parent then appears to cloud models as a stub.
6. **Advice first.** The scanner comments on Gerrit changes and a weekly report lists Open ADO items with scanner hits, sent to the area owner. Nothing blocks authoring until you decide the rules have settled, the same path as the release-attribution check. Publication is different: cloud readers never see staging. A separate publisher copies only submitted, scanned revisions with no unresolved finding, from area paths the stewards have cleared, into a cloud-readable repository whose history holds only those publications, with paths, metadata and commit text scanned too.

**Disclosure stewards own the alias tables.** Each product, and the platform, has its own named group of responsible managers. The groups are separate by design, though one person may sit in several. Each group is the Gerrit code owner of its own alias tables and scanner dictionaries in the restricted repo, so one product's stewards never approve another product's aliases. Anyone may propose an alias; a steward approves it. Stewards also decide when a product area path opens up.

**Closed platform parts are drop-in implementations of open contracts.** Where some platform parts live in a separate repo, they replace open parts described in the main LikeC4 repo and obey the contracts defined there, like appliances from different makers built to one published socket standard. The spec follows the same shape: the contract SRS and IDL stay open, and a closed implementation's SRS lives in the restricted tier with `implements: [[SRS-...]]` pointing at the open contract. Cloud models see the contract and a stub saying an alternative implementation exists. CI runs the IDL compatibility check across both repos, so a closed part cannot drift from the open contract unnoticed. Cross-project links from the platform to product projects follow the same stub rule.

Existing items are not triaged one by one, but they are not published on their default either: stewards clear legacy area paths for publication, and until then those items stay in internal staging. Within a cleared path, they take the area-path default, the scanner flags the suspicious ones, and only those reach the review queue.

## Sync: directions and conflicts

Sync is one reconciler with two halves, run on a schedule and after every Gerrit submit. Each half writes only what its side owns, and everything it cannot decide is reported to a person.

- **Pull (ADO → repo).** Fetch items changed since the last checkpoint, pass them through the gate, and write the ADO-owned keys into the files. This also refreshes the text of items whose ownership key still says ADO; once the key says repo, the text is only compared, never taken over. The bot submits these changes itself, because CI can prove they touch only bot-owned keys.
- **Push (repo → ADO).** After a submit to main, compute what changed in repo-owned fields and write it to ADO: create new items, update fields and links, stamp the uid. It follows the rules TR-002 already set for writing to ADO: a dry run that lists every change, an opt-in switch, and idempotent writes.

Differences are found by comparing three values: the repo's, ADO's, and the last value the bot synced (the base, kept on the sync ref). This is how git merges, applied per field.

| Repo vs base | ADO vs base | Field owner | Action |
| --- | --- | --- | --- |
| changed | same | repo | Push to ADO |
| same | changed | ADO | Pull into the repo (bot change) |
| same | changed | repo | Somebody edited locked text or a repo-owned link: write nothing to the item and report it; a person decides |
| changed (reviewed) | same | ADO | Repo proposal for an ADO field: write it to ADO only if `System.Rev` is still the base's; otherwise revert in the repo and say why |
| changed | changed | repo | As above: nothing is written until a person has decided |
| changed | changed | ADO | ADO's value stays; the repo's proposal is dropped, with a comment that says so |
| same | same | either | Nothing |

**No echo.** A value the bot just wrote becomes the new base, so the next run sees it on both sides and does nothing. Without the base, every push would look like an ADO edit on the next pull, and the two systems would bounce changes forever.

**Rich text is the hard part.** ADO stores Description and Acceptance criteria as HTML; the repo stores markdown. Conversion is lossy (tables with merged cells, coloured text, pasted Word markup). Comparison is done on normalized markdown, so a harmless HTML difference never becomes a conflict. Text that can't be converted cleanly is put right by a person in the change that moves the item, before anyone relies on the repo text. Each text field is its own marked section in the file, so moving a paragraph from Description to Acceptance criteria is a change to both, and an absent field differs from an empty one. Source and published values are tracked separately; a lossy or redacted field stays ADO-owned until a person resolves it, because a blind push of an aliased copy would overwrite the original.

The flow below shows both halves and where people come in.

```mermaid
flowchart LR
  people[People: authors, reviewers] --> gerrit[Gerrit review]
  gerrit --> open[Open-tier repo]
  gerrit --> restricted[Restricted repo]
  open --> publisher[Publisher: allowlisted files, scanned, cleared paths]
  publisher --> published[Published surface]
  published --> llm[Cloud LLMs and agents read only this]
  open -- push repo-owned fields --> bot[Sync bot]
  restricted -- push repo-owned fields --> bot
  bot <--> ado[ADO: state, assignee, iterations, rank, comments, tests]
  ado -- pull changed items --> gate[Classification gate]
  gate -- allowed fields --> bot
  gate -- unclear items --> queue[Review queue, decisions bound to content and policy]
  bot -- report of edits to locked text --> people
```

Every path into the repo goes through Gerrit, and every path from ADO goes through the gate first; models sit on the far side of both.

## Hierarchy, links, bugs, tasks and tests

Each ADO concept gets the representation that matches how long it lives and who changes it.

| ADO concept | In the repo | Notes |
| --- | --- | --- |
| Epic (grouping only) | `spec/epics/`, a grouping item with a title and no requirement text | Parent of Features; kept as ADO items for boards |
| Feature = structural group (component, service) | `spec/features/<number>/feature.md`, with `likec4:` naming the element(s) | Mapping recorded explicitly now; one-to-one per subsystem later, then enforced by CI and kept in step by the bot |
| User Story = scenario across components | `spec/scenarios/US-*.md`, with `view:` naming a LikeC4 dynamic view | Its SRS are allocated to the elements the view touches |
| Requirement = SRS | In its Feature's or User Story's directory; keys `parent`, `applies_to`, `contract`, `idl` | Exactly one parent, checked by CI. One ADO Requirement item per SRS stays, because test plans depend on it |
| IDL files | Stay in the service repos; SRS point at declarations by repo, path and name | CI resolves every `idl:` reference; contract changes span both repos in one Gerrit topic |
| Predecessor/Successor, Blocks/Blocked by | `depends_on:` and `blocked_by:` lists on the waiting item | Many-to-many; pushed as ADO links; `ado_common.relations.LINK_TYPES` already normalizes their direction |
| Affects/Affected by | `affects:` list on the affecting item | ado-graph already treats these as the impact family |
| Related, Duplicate, Tested By | `related:` (symmetric, on the endpoint with the smaller uid), `duplicate_of:` on the duplicate, `tests:` on the test case | Pushed and pulled like the others |
| Task, Bug | Stay in ADO, not item files. One planning parent plus explicit links to the SRS criteria implemented or verified; a Bug names product and build, expected criterion at that baseline, affected requirements, fixes per release | A generated internal execution view keyed by uid; unlinked items are `unmapped` with a triage owner |
| Commits, Gerrit changes, builds | Bot-written summary, read-only | Facts about execution |
| Test Case | `test-cases/*.md`: steps, expected results, `tests: [[SRS-...]]` | Pushed to ADO test case steps and a Tests/Tested By link, so requirement-based suites keep working |
| Test Plan, Test Suite, runs, results | Stay in ADO, one plan per release | A per-SRS pass/fail summary per baseline can be pulled read-only |
| Saved queries (BRQ scope, SRS scope) | Not needed in the repo: scope is the directory tree plus `applies_to` | The same queries seed phase 1 |

**Each link is stored once, on one end.** ADO reports every link from both ends; the repo keeps it only in the file of the waiting or affected item (for `affects`, the affecting one). Otherwise one link would live in two files, and two people could edit its two halves differently, like a contract signed in two copies that are later amended separately. Each link becomes one canonical typed edge, `(kind, from uid, to uid)`, so its ADO type can always be reconstructed; `ado_common.relations` gains Related, Duplicate and Tested By. An edge between an open and a restricted item is stored on the open end, pointing at the stub, so open readers keep the reverse dependency, under an inverse key such as `required_by` when the canonical end is the restricted one, so moving an edge never flips its direction; policy may withhold such edges, and withheld edges are counted in the coverage report. The reverse view ("what does this block?") is computed, for people on the generated site and for models in the context bundle. Links use the double-bracket syntax LikeC4 also uses, by SRS or item number. CI rejects a link that does not resolve, which catches a renumbering or a deleted item.

Check on your server: test plans and suites became work item types in recent ADO versions, but their steps and suite membership still use the test APIs. The push for test cases needs a spike against your ADO Server version before phase 3.

## Gerrit review and backlog-view

Backlog changes go through Gerrit like code, with review effort in proportion to risk, the way a bank lets small transfers through and asks for a second signature on large ones.

**A person's change.**

1. Engineers edit in any editor (VS Code has a LikeC4 extension for the model next door). A proposal made in an ADO comment is turned into a change by the SRS's team.
2. Commit and push to `refs/for/main`. CI runs `backlog check`: schema, uid uniqueness, links and LikeC4 allocations resolve, no cycles in hierarchy or dependencies, `tier:` present, scanner clean, the file name agrees with the [review level](#two-levels-of-review), and no edits to bot-owned keys except as proposals. An LLM posts its first reading.
3. CI posts a sync dry run as a review comment: "will update ADO 48213 Title and Description; will create a PBI under 48190". Reviewers see the effect on ADO before it happens.
4. A bot gives Code-Review +2 when the change touches only low-risk keys (tags, test case links). Any change to text, hierarchy, `contract`, `idl`, dependency or Affects links, allocation, applicability, type or `tier` needs a person, chosen by OWNERS and the review level.
5. On submit, the push half of the sync runs and writes to ADO.

**The bot's own changes** (pulled ADO fields) are submitted by the bot after CI proves they touch only bot-owned keys.

**Code changes keep the ADO link.** Every commit message carries a footer `TFS: #0000000` naming its ADO work item. No new footer is needed: the mapping turns that ADO ID into the uid, so the chain code change → work item → SRS → LikeC4 element is a lookup, for the cycle-time tool and for building a cloud model's context. A spec change in the system model repo carries the same footer for the Feature, User Story or Requirement it changes, so spec and code changes for one work item are found with one query.

Because the footer is part of the commit, it travels with a cherry-pick to `os-a/5.x` on its own, and the release-line check can read it without asking Gerrit.

### Commit footer grammar (draft)

The footer needs a rule before CI can check it, and one commit may name several work items. The draft reuses ADO's own vocabulary for referencing work items, so people learn one set of words. ADO distinguishes a plain mention, `#123` or `AB#123`, which only links, from a resolution mention, `Fixes #123`, which links and moves the item to its Resolved state; a keyword applies only to the ID right after it, so `Fixes #123, #124` resolves 123 alone ([ADO docs, resolution mentions](https://learn.microsoft.com/en-us/azure/devops/repos/git/resolution-mentions), [ADO docs, AB# links](https://learn.microsoft.com/en-us/azure/devops/boards/github/link-to-from-github)). ADO applies these only to commits in Azure Repos or GitHub, so with Gerrit the bot creates the links itself, and only the plain mention is used; the footers stay git trailers, the mechanism behind Gerrit's `Change-Id:`, which `git interpret-trailers --parse` already reads.

```text
tfs-trailer    = "TFS:" SP wi-ref *("," SP wi-ref) LF  ; link only; a list is allowed
wi-ref         = "#" 1*DIGIT                          ; the ADO work item ID
spec-trailer   = "Spec-Change:" SP change-ref LF       ; the spec change an IDL change follows
compat-trailer = "Compat:" SP ("additive" / "breaking") LF
```

Trailer order is free. An example naming two work items:

```text
ipc: fail fast when a port queue is full

TFS: #48213
TFS: #48390
Compat: additive
Change-Id: I8f3c2a9d0b6e4f1a7c5d3e2b1a0f9e8d7c6b5a43
```

| Footer | Meaning | What the bot does |
| --- | --- | --- |
| `TFS: #48213` (plain form) | ADO's plain mention: link only | Adds a link from the work item to the Gerrit change and, after submit, to the commit on its branch; never changes state |
| Several `TFS:` trailers | One commit contributes to several items | Each item gets its link; cherry-picks to release lines add their own links, so an item shows every branch its fix reached |
| `TFS: #1, #2` | A list | Accepted, as in ADO, where a list of plain mentions links every item; ADO's trap applies only to keywords before a list, and keywords are not used here |
| `Fixes #123` and similar keywords | ADO's resolution mention | Not used: state stays a human decision |

State is deliberately left to people. Commit-driven transitions are fragile while changes are cherry-picked across release lines, and they would collide with teams where manual QA receives a Bug in Resolved, verifies it, and closes it on success. Links alone already give the cycle-time tool and the context builder what they need.

Rules a check enforces:

1. At least one `TFS:` trailer, each work item named once, every ID existing in ADO and not Removed.
2. **Release attribution, as advice.** An item's release is its own iteration when that iteration is in the release hierarchy, otherwise the release iteration of its nearest ancestor, walking parent links up to the SRS. Sprint iterations are ignored. When the change's branch does not belong to that release's line, CI leaves a review comment and blocks nothing.
3. A change to an IDL declaration that a contract SRS references carries `Spec-Change:` (until submission is atomic) and `Compat:`; `breaking` is rejected on a release line.

Roll-out follows the gate pattern used elsewhere in this design: a local commit-msg hook and a CI check that only comments for a few weeks, then a Verified −1 for rule 1, and rule 3 when the contract work starts. The cycle-time tool and the context builder read the same trailers, so one parser serves all three.

### Non-technical users, and where backlog-view fits

Reading, ranking and commenting are all ADO-owned activities in this design, so non-technical users never need git, Gerrit or a new tool. Each role works where its activity is owned:

| Who | Activity | Where |
| --- | --- | --- |
| Product managers, sales engineers, managers | Read requirements and plans | ADO items (text pushed from the repo) and a generated read-only site with spec and LikeC4 diagrams side by side |
| Product owners | Rank, comment, plan releases | ADO boards and backlogs |
| Product owners | Propose a change to requirement text | A comment on the ADO item; the SRS's team turns it into a change that names them |
| Engineers, architects | Write and review requirements and architecture | Gerrit, any editor |
| Cloud models and agents | Read context, draft changes for review | The published surface only, through bounded work packets; their patches go through an internal reviewer before a person submits |

backlog-view (README and product notes of version 0.14.0) drops out of the core design. It is an Obsidian desktop plugin with one maintainer, tuned for "several hundred items" per view; its value is editing a tree and its rank, which here is ADO's job; and its `pbl-id` integers collide across branches. It can still serve an engineer who wants a tree view of one subsystem's backlog slice, as an optional local tool.

## Migration phases and what we reuse

The move happens one SRS at a time, inside the areas that are open for it, and nothing writes to ADO until phase 2. Each phase ends at a gate you approve. Until the first push, stopping the bot rolls a phase back because ADO stays complete; after it, stopping restores nothing on its own, so every write goes through a journal that can resume an interrupted run and write the replaced values back.

1. **Phase 0, decisions and spikes (offline).** Check the assumptions above and name the disclosure stewards. Run `ado-graph export --save-snapshot` on the SRS-scope and BRQ-scope saved queries of the pilot scope and test HTML → markdown fidelity on that snapshot. Check `likec4 export json` as the allocation source. Add the ADO custom fields (uid, applicability, baselines, contract) on a test collection, and tag the contract SRS of the pilot once. Draft `products.yaml`, the tier rules and the marking rules. Try the read-only rule for moved items, and the OWNERS rules for the two review levels, on one item each. Check whether an existing IDL diff tool fits your IDL or a small compatibility checker has to be written. *Gate: the policy and marking rules are reviewed, and the Disclosure field exists in ADO.*
2. **Phase 1, read-only mirror, one subsystem first.** First an offline rehearsal on synthetic captures (BS-010), then export the first subsystem of the pilot, later the others, through the gate into internal staging, both tiers, one way, with allocations to LikeC4 elements. Cloud-model work starts only when the publisher and bound approvals are in place and stewards clear area paths. Measure how much lands in the restricted tier and how much fails the round trip. *Gate: you accept the open tier's share and the text fidelity.*
3. **Phase 2, the repo owns the pilot's requirement text.** Open one platform subsystem at a time, dry run first. Inside it an SRS moves when it next has to change ([above](#moving-an-srs-to-gerrit)), and its text is locked in ADO from then on, where the process allows it. Tag the first baselines, create the first release line, and turn on the release-line compatibility check. *Gate: two sprints without a lost edit or a sync loop, and one maintenance cherry-pick done the upstream-first way.*
4. **Phase 3, requirements are born in the repo.** New SRS and Features are written in the repo with a uid and a provisional number `NEW-<full uid>` (a shortened UUIDv7 prefix collides for items minted together), real numbers given at merge (links rewritten in the same change), and a `Spec-Item: <uid>` trailer next to the `TFS:` of the planning item so the bot can link the ADO item it creates, and cloud models can draft them as Gerrit changes. The generated read-only site goes to non-technical readers. Test cases as code start here. *Gate: subsystem leads prefer the repo for writing.*
5. **Phase 4, widen.** Add subsystems one at a time, shared core first, then product-specific parts. SRS that nobody has touched may stay in ADO for good, or be moved together when having two homes costs more than the move.

### Migration gates

The phases above are cut into gates with separate evidence, so passing tests in one task never implies the next step is safe, like a building inspected for foundations, frame and wiring separately before anyone moves in.

| Gate | Opens | Evidence |
| --- | --- | --- |
| G1 Offline rehearsal | Nothing outside a private directory | Two overlapping synthetic query captures, exported twice in opposite orders, give the same trees and identity registry; every root and relation is accounted for; both trees validate; a changed confidential item cannot reuse an old approval; an ADO edit between capture and adoption is detected (BS-010) |
| G2 Internal import | The read-only import into internal Gerrit staging, one subsystem at a time | G1 on a real capture inside the network; coverage with no unexplained gap; registry compare-and-swap under two concurrent exporters; submit validation bound to both staging tips and the coverage and registry generation, rejecting a cycle that spans both repositories in either order; an open -> restricted -> open reclassification with a stable uid committed as one paired candidate under the active manifest, surviving a crash between the writes (BS-013) |
| G3 Cloud access | The published surface | Publisher and bound approvals enforced (BS-011, BS-003), legacy area paths cleared |
| G4 Field fidelity | Adoption of a field | Per-field fidelity accepted; lossy and redacted fields stay ADO-owned |
| G5 Ownership cutover | Push for adopted items in an opened subsystem (BS-008) | Adoption records against a reviewed commit and a verified ADO revision, changes since capture reconciled, conditional writes, concurrent-edit and interrupted-push tests (BS-012) |

**The gates apply per subsystem.** Moving on first change doesn't skip a gate, but it makes each step smaller: one subsystem is imported read-only and opened, and only the SRS that work touches pass G4 and G5. The rest of the platform can wait.

**Capture set.** The pilot has two seed queries, and their snapshots also contain filtered neighbours, so the export reads a manifest of raw captures kept in trusted storage: their union of roots, an explicit traversal (required ancestors and one hop of typed links), deduplication by `(collection, ADO ID)` with the highest revision winning, and a coverage report that puts every root and required edge into exported, stub, excluded or unresolved. A baseline is not published while anything is unresolved.

### Spec-first work after the re-review

The second review turned the design from a migration toward a way of working. Four rules follow from it, each resolving a contradiction between spec text that should be stable and execution that changes daily.

- **Execution stays in ADO.** Tasks and Bugs remain ADO items with one planning parent and explicit links to the SRS criteria they implement or verify. A release iteration alone cannot identify a requirement, so a Bug records the product and build it was seen on, the criterion it expected at that baseline and the requirements it affects, and fixes are tracked per release. An item with no link is `unmapped` with a triage owner, visible rather than lost.
- **Templates by type and maturity.** Versioned templates (`intake`, `ready`) name the headings inside the field sections. A ready SRS has scope, trigger or preconditions, observable behaviour, failure cases, criteria with stable IDs and a verification method; a contract SRS adds compatibility and affected IDL. Imported items get a gap report and are never rewritten to fit. Tasks get outcome and evidence, Bugs environment, reproduction, expected and actual, and regression evidence, as ADO templates.
- **Agents work from bounded packets.** A work packet is pinned to the published revision, the product baseline, the criterion IDs and the intended edits, and says when context was withheld. The agent returns a proposed patch and criterion-to-test evidence; the repository's planner, reviewer and merge-steward roles check it against the current staging baseline and restricted impacts before a person submits. Agent output never feeds the publisher or the ADO write path.
- **Authoring is separated from board churn.** Assignee, state and sprint live in a generated view keyed by uid. Overlapping work is tracked by uid and criterion: warn early, revalidate at submit, and ask for renewed review when an assumption changed, because a code patch built against an old criterion is stale even with zero Git conflicts.

### Reuse from workflow-automations

| Existing piece | Role in the new tool |
| --- | --- |
| `ado_common.session` (Kerberos, CA bundle) | The connection for pull and push |
| `ado_common.query` (batch chunking, saved-query IDs) | Fetching items for the pull |
| `ado_common.snapshot` | The landing format: each pull first saves a raw snapshot, so a run can be replayed offline and the gate tested on fixtures |
| `ado_common.relations` and `dependency` | Link direction and the dependency subgraph for CI's cycle check |
| `ado_common.options` (ConfigArgParse) | Options files for the CLI, as for ado-graph and ado-triage |
| `ado-graph export --save-snapshot` / `replay` | Phase 1 can start from an existing snapshot before the new tool has its own fetch |
| `ado-graph analyze` | Compare the repo's graph with ADO's: orphans, cycles, items that lost a parent |
| `ado-triage` heuristics and spreadsheet output | Quality findings on exported items, and the layout of the review queue |
| `scripts/backlog.py check` and `touches:` anchors | The pattern for `backlog check` in Gerrit CI |
| TR-002's rules for writing to ADO | Dry run, opt-in, idempotent: the push half |
| cycle-time's pseudonymization | People in exported fields |

## Risks and the next contradictions

Resolving these contradictions creates the next ones. These are visible now and worth watching from phase 2 on.

- **Review becomes the bottleneck.** Once LLMs can draft backlog changes, writing stops being scarce and review becomes scarce. The [two review levels](#two-levels-of-review) and the limit on open drafts answer the first wave. The next question is whether light reviews let mistakes through: count the details that later had to become contracts or were changed because of a Bug.
- **Authority shifts away from ADO users.** People who only see ADO will find descriptions they cannot edit. Each one links to its file in Gerrit, and the change needs to be explained, not just switched on. If proposals in comments wait for weeks, people will go around the process.
- **The spec drifts from the code.** A separate spec repo can say one thing while the code does another. The `TFS commit footer on code changes` is the first link; the later resolution is a CI check, or moving spec next to code.
- **The gate's rules age.** New customers and codenames keep appearing. The scanner dictionary needs an owner and a review cadence, or the gate silently weakens.
- **Renaming in the architecture model.** Renaming or splitting a LikeC4 element orphans the requirements allocated to it. CI catches it, but large refactorings of the model will produce large spec changes; a mapping of old to new names in the same change keeps them reviewable.
- **Rich text loss.** Tables and images in descriptions may not survive the round trip. Phase 1 measures it before anyone depends on it.
