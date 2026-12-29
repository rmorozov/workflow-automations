# Agentic workflow

How Claude and Codex sessions and subagents work on this repository: who does what, which
model and effort each role uses, and how several branches run at once without
merge conflicts. Subagent definitions live in [`.claude/agents/`](../.claude/agents/);
the backlog format is in [docs/backlog](backlog/README.md).

## Roles

| Role | Where it runs | Does | Does not |
| --- | --- | --- | --- |
| Owner (human) | Project chat, GitHub | Sets priorities, decides forks that change goals, reviews PRs and approves each merge batch, owns repository settings | Write task files by hand (optional) |
| Coordinator | Project chat session | Triages asks, allocates backlog IDs, keeps the ledger of which thread works on which task, starts threads for the next wave | Edit code |
| Thread lead | One thread session per task (or per lane bundle) | Owns one branch and its PR; plans, implements and checks, then gets a `reviewer` pass; deletes the task file when done; drives CI to green | Touch files outside its task's `touches:` |
| `task-planner` | Subagent | Reads task + code, returns plan and the exact `touches:` | Edit files |
| `implementer` | Subagent, for parallel worktrees | Tests, code and spec section for one part the lead assigns | Edit files outside `touches:` |
| `checker` | Subagent, optional | Digests a long failing check log | Fix or diagnose |
| `reviewer` | Subagent | Adversarial review against acceptance evidence and scope | Edit files |
| `backlog-curator` | Subagent | Files follow-ups with coordinator-issued IDs; proposes waves | Edit code |
| `merge-steward` | Subagent of the integration owner | Orders ready PRs into batches and trains, validates each batch tree, bisects a failing batch | Merge, push, comment or edit |

## Claude models and effort

Prices are per million input/output tokens (checked 2026-12-26 on the
[pricing page](https://platform.claude.com/docs/en/about-claude/pricing)):
Haiku 5.5 $0.10/$0.50 (5× higher once a prompt passes 100k tokens), Sonnet 5.5
and 5.6 $2/$10, Opus 5.5 and 5.6 $4/$20 (cache reads $0.20), Fable 5.2 $8/$40.
Opus 5.5/5.6, Sonnet 5.6 and Haiku 5.5 default to `medium` effort, and the
[effort guide](https://platform.claude.com/docs/en/build-with-claude/effort)
says to start there. Sonnet 5.5 defaults to `high`. The role files use aliases
(`opus`, `sonnet`, `haiku`); an alias in the parent's family follows the parent's
version, and a full model ID pins one. A role's `effort` field overrides the
session's effort, but `CLAUDE_CODE_EFFORT_LEVEL` overrides both.

| Role | Model | Effort | Why |
| --- | --- | --- | --- |
| Thread lead | Opus (project default) | medium; high for `tier: complex` (pilot) | Plans, implements and runs the checks itself (see the pipeline below). Medium is the model's default. Five of the nine complex tasks in an audit of 18 PRs took two or three review rounds (one routine task did too). The lead's effort was not recorded but was presumably the default medium, so the next complex threads start at high to test whether a stronger first draft pays for itself. Set it with the session's effort setting, not `CLAUDE_CODE_EFFORT_LEVEL`, which would also override every subagent's `effort`. |
| `reviewer` | Opus | high (medium for P3) | The only line-by-line review most PRs get before the owner's batch approval, so its cost is the cheapest defect filter. In the same audit it reported blocking issues or test gaps in about 10 of the 18. Independence comes from a fresh context that reads only the task, spec and diff and reproduces findings itself. |
| `task-planner` | Opus | high | One short, read-heavy call whose mistakes multiply: a wrong `touches:` list breaks parallel scheduling. Run it where the pipeline below requires it. |
| `implementer` | Sonnet; Opus for `tier: complex` (per-invocation override) | medium; high for `tier: complex` | Only for parallel parts of one task, each in its own worktree; the lead merges the parts into the task branch and owns the task file. A fresh implementer re-reads what the lead already read, and output is a small share of a thread's cost, so delegating a single task saves little. |
| `checker` | Haiku | low | Optional: digests a long failing check log so it stays out of the lead's context. For a passing or short run, the lead runs `scripts/check.sh` with `tail` itself. |
| `backlog-curator` | Sonnet | low | Structured writing from existing findings; low effort keeps it terse. |
| `merge-steward` | Sonnet | medium | `merge_plan.py` and the checks carry the deterministic part; a wrong plan is caught by the batch checks before anything merges, so Opus buys little. |
| Coordinator | Opus | low or medium | Short triage turns. Raise it if triage starts missing things. |
| Design arbiter, on demand | Fable 5.2 | high | 2× Opus. Settles a specific, reproduced disagreement or a hard design choice the owner asks to stress-test. Never a standing stage. |

The thread lead may run a subagent at another model or effort when the task's
actual risk requires it. Arbitration is a fixed on-demand role, not a task tier.

### Pipeline per task

1. Thread lead reads the task file and claims it with the coordinator.
2. `task-planner` when `touches:` is uncertain, or for a P1 task with
   `tier: complex`. Correct the task file's `touches:` first if the plan differs,
   then re-plan the wave. Other tasks go straight to step 3.
3. Thread lead writes the tests, code and spec section, then runs
   `scripts/check.sh` (or ruff and the touched tool's tests while iterating).
   Use `implementer` subagents only to work on parts in parallel worktrees, and
   `checker` only to digest a long failing log.
4. `reviewer`, from fresh context, on every PR, docs-only ones included. Fix its
   blocking findings (with tests, for code) and run it again on the fixed head until nothing
   blocking is left. When a finding stays unresolved because the semantics are
   hard to get right, raise the lead's effort or rerun the step on a stronger
   model; bring in the arbiter only for a reproduced disagreement about what is
   correct.
5. Thread lead opens the PR (or marks its draft ready once the reviewer has
   nothing blocking), drives CI green and sends the coordinator a "PR ready"
   nudge for the merge steward, which takes only non-draft PRs. The PR body records the reviewer's rounds and blocking findings,
   and the lead's model and effort, so the next audit can measure instead of
   infer.

As measured on 2026-12-25 and 12-26 (18 PRs, API-price equivalents from the
session records): a task thread cost $3 to $10, about $6 per PR, with complex
tasks at the top of that range. The figures include each thread's subagents,
which the records do not split out.

## Parallel work without merge conflicts

A merge conflict is two branches changing the same lines. Each rule below removes
one source of shared lines.

| Shared resource | Conflict it caused | Rule |
| --- | --- | --- |
| `docs/backlog.md` | Every PR edited the same table | One file per task; done means deleted; IDs only from the coordinator. |
| `ado_graph.py` (1,458 lines) | Nearly every AG task edits one module | AG-018 splits it into `cli`, `client`, `export`, `analyze`, `report` first, as a pure move, alone. |
| Specifications and README | Several tasks append to the same section | Tasks name the section they edit (`path#anchor`); edit only that section. |
| `pyproject.toml`, `ci.yml`, `AGENTS.md`, `CONTRIBUTING.md` | Adjacent one-line edits | Only tasks that list them may edit them; `plan` never schedules two together. |
| Task claims | Two threads on one task | The coordinator keeps the ledger until a claim is explicitly released; pass in-progress IDs to `plan --busy`. |
| Shared working directory | Two writers in one checkout | Each editing thread works in its own branch and checkout; integration and merge decisions stay with one owner. |
| Long-lived branches | Drift from `main` | One task (or one lane bundle) per branch, branched from current `main`; merge `main` in before asking for review; merge small PRs quickly. |

`python scripts/backlog.py plan --busy <IDs>` groups ready tasks into waves whose
`touches:` are disjoint. Wave 1 can start now; tasks that conflict with a busy one
are listed separately as waiting until its PR merges. Tasks in the same tool module land in successive waves:
the module, not the scheduler, is the limit.

### Recommended order

1. AG-018 alone among ADO tasks; tasks in other tools (`plan` wave 1) run beside it.
2. AG-010 and AG-004 in parallel (client/CLI boundary vs analysis semantics).
3. Lanes in parallel, each one branch at a time: report IO (AG-002 → AG-005 →
   AG-016 → SH-006), analysis (AG-007, AG-006, AG-013), client (AG-003, AG-008,
   AG-009, AG-011, AG-017).
4. Shared boundaries (SH-002, SH-005, then SH-001/003/004) one at a time, since
   they all create `ado_common/`; then AG-012 and TR-009 on the shared snapshot.

### Merging: batches and trains

Every merge moves `main`, and a moved `main` makes every other open PR's green CI
evidence about a tree that no longer exists. Merging one PR at a time and
re-running CI on each of the rest costs one CI round and one owner touch per PR.
The merge steward instead tests the combined result once and only serialises
PRs that really collide.

- A **batch** is a set of ready PRs that git merges cleanly together. The steward
  checks the batch's integration commit, which has exactly the tree `main` will
  have after the whole batch merges with the modelled method, so the batch merges
  back to back without re-running each PR's CI.
- A **train** is a chain of PRs that cannot share a batch: a later car conflicts
  with an earlier one, or is stacked on it (`--after`). Each car lands in the next
  batch after the one it waits on, once its thread lead has merged `main` into its
  branch, resolved the conflict and got CI green again.
- A PR that conflicts with `main` alone is blocked until its branch is updated.

PRs merge with merge commits by default. Each tool's change then stays a
sequence of small commits on `main` that `git bisect` and `git log -- <path>` can
pin down, instead of one large squash per task; a branch built on another PR also
merges cleanly once its base has landed. `merge_plan.py` models this by default.
When the owner chooses squash for a batch, pass `--method squash`: each PR then
lands as one single-parent commit, and a PR stacked on another conflicts or
duplicates in the plan exactly as on GitHub, becoming a train car without
`--after`. Rebase merges are not modelled.

```bash
git fetch origin
python scripts/merge_plan.py --base origin/main \
    16=origin/<branch> 20=origin/<branch> 21=origin/<branch> \
    --after 21:16       # 21 is stacked on 16
```

Who does what:

1. The integration owner (the coordinator, or the standing steward thread it
   keeps for merges) gives the `merge-steward` subagent
   the open thread PRs with their CI and review state.
2. The steward keeps those that are non-draft, green on their head and free of
   unresolved review threads, orders them (PRs that unblock waiting tasks first,
   then P1, then older) and runs `merge_plan.py`. It runs `scripts/check.sh` on
   batch 1's test commit in a disposable worktree with its own fresh virtual
   environment and an editable install of that worktree, so the tests import the
   batch's `src/` and not another checkout's. It bisects a failing batch by
   re-planning half of it at a time, and checks pairs across the halves when
   neither half fails alone. It returns the plan with the base and head SHAs; it
   never merges.
3. The owner approves the batch as one decision: its PRs, their order and the
   check result. Nothing merges without that approval.
4. The integration owner fetches and confirms that `origin/main` is still the
   planned base and each PR head is still the planned SHA; anything moved means
   re-plan. It then merges the batch in the planned order with the planned method,
   pinning each merge to its planned head SHA (GitHub refuses the merge if the
   head moved), and confirms that `git rev-parse origin/main^{tree}` equals the
   test commit's tree. A mismatch means something else merged meanwhile: stop and
   re-plan. If CI on `main` then fails on a combination the local check did not
   cover (another Python or pandas version), revert through a PR rather than
   pushing to `main`.
5. For each train car, the coordinator asks the owning thread lead to merge `main`
   into its branch and resolve the conflict; the integration owner updates a
   branch itself only when that thread has ended, with a merge commit, never a
   rebase. The steward re-plans once those cars are green.

The standing steward thread checks for ready PRs four times a day (06:09, 10:09,
14:09 and 18:09 UTC); between checks it acts on "PR ready" nudges from the
coordinator and thread leads, which are the main signal. Each check re-reads the
steward session's whole history, so the coordinator restarts the steward about
once a week, when no train is mid-flight, as a fresh session seeded from project
memory, and moves the scheduled check onto it.

Shared files that merge cleanly are listed, not serialised: the batch checks are
the evidence that they still work together, and the steward's reading of both
diffs is the warning. A GitHub merge queue would do steps 2 to 4 on the server,
but it needs branch protection, which only the owner can change (RW-001).

### What comes next

Splitting the backlog and `ado_graph.py` moves the bottleneck rather than removing
it:

- `ado_triage.py` (1,291 lines) and `xlsx_translation.py` (1,130 lines) serialize
  their own backlogs the same way. Split them when two tasks for the same tool are
  wanted at once, not before.
- `ado_common/` becomes the new shared hotspot once SH tasks start; keep it to one
  open branch at a time until its modules settle.
- With more branches in flight, owner review becomes the limit. Small PRs, the
  reviewer subagent's findings in the PR, and branch protection (RW-001) keep each
  review short.

## Codex setup

Dormant: Codex profile loading and its pilot are tracked by RW-003, which is
postponed. The tier definitions and the fresh-context review rule below still
apply to Claude threads; the ownership, push and thread-cap rules are Codex-only,
since a Claude thread lead pushes its own branch and opens its PR.

Project configuration is in `.codex/config.toml`; custom roles are standalone
`.codex/agents/<name>.toml` files. Repository routing policy lives in
`.codex/routing.toml`, consumed by our helper, not by Codex itself.
Checked against [official subagent documentation](https://learn.chatgpt.com/docs/agent-configuration/subagents)
on 2026-10-14. Profiles specify both model and effort. Custom profile values take
precedence over inherited/default spawn settings in clients that load them.
Permissions, provider, MCP connections and service tier inherit from the parent;
these files deliberately do not claim to override sandbox/approval settings.
Read-only roles have explicit no-edit instructions; that is not a security sandbox.

### Task tiers and resolved roles

Task files now contain `tier`, not a provider model or per-task effort.
Initial Haiku/Sonnet/Opus hints mapped to mechanical/routine/complex; task content
takes precedence over that initial mapping. AG-018 is mechanical because it moves
existing code without behavior changes; its P1 priority still warrants planning
and independent review.
Effort is set per role profile so a task hint cannot silently disagree with the
profile's fixed setting. Use complex for graph semantics, schema/completeness or
publication risks. Arbitration remains on demand for a reproduced disagreement,
independent of the task tier.
Small tasks need one implementation and fresh review, not every role.

This changes effort policy: it does not preserve the old per-task effort hints.
Before this setup, 13 Sonnet tasks used low and 8 Opus tasks used medium. Role
defaults replace those choices. AG-018 now uses mechanical routing; the other
12 Sonnet/low and 8 Opus/medium tasks still start at higher Claude effort by this
policy. Even mechanical maps to different effort settings
in Claude and Codex. Higher effort is not a demonstrated cost or quality gain.
Content review keeps validation, counters, report layout, CSV/config adapters and
small helper extraction routine; completeness, graph metrics, auth lifetime,
cross-bundle identity, workbook range integrity and parser equivalence remain
complex. Revisit these defaults using pilot usage and retries rather than assuming
the old model label or token price establishes the best tier.

| Role | Routine/mechanical default | Complex default |
| --- | --- | --- |
| Coordinator/integration owner | GPT-6.1 Sol / medium | Same; escalate a specific decision to arbiter |
| Planner | GPT-6.1 Sol / high | GPT-6 Astra / high |
| Implementer | Sol / medium; Luna / high for mechanical work | GPT-6 Astra / high |
| Independent reviewer | GPT-6.1 Sol / high | GPT-6 Astra / high |
| Backlog curator | GPT-6 Luna / medium | Same for established findings; owner handles ambiguity |
| Checker summary | GPT-6 Luna / low | Same; shell/CI execute checks |
| Merge steward | GPT-6.1 Sol / medium | Same; the batch checks are the safety net |
| Design arbiter (on demand) | GPT-6 Astra / xhigh | Only for a concrete unresolved disagreement |

The root default is Sol/medium, and the session cap is three spawned threads
(excluding root), with at most two editing workers by instruction. Threads for
planning/curation consume this cap too; close idle agents instead of opening more.
A P1 routine task may explicitly select a complex planner/reviewer after recording
why. Do not silently fall back if a requested model is unavailable.

```bash
python scripts/backlog.py check
python scripts/backlog.py plan --busy AG-018
python scripts/agent_profiles.py check
python scripts/agent_profiles.py route --role coordinator
python scripts/agent_profiles.py route --role steward
python scripts/agent_profiles.py route --task AG-004 --role reviewer
```

`route` resolves the task tier to the exact profile, model and effort. It does not
spawn agents and always reports `runtime_verified: false`. Fixed roles can be
resolved without `--task`; task-dependent roles require an open task ID.
Dispatch that named custom profile in a compatible client. Changing the root session or invoking a
built-in worker is not equivalent to loading the profile. The checker commands
are consolidated in `scripts/check.sh`; run it in a disposable validation worktree,
as pytest/build can generate caches or metadata. No per-task scheduler daemon,
model API calls or credentials are added.

### Work ownership and handoffs

One editing worker per isolated worktree/branch. Coordinator owns task IDs, claims,
integration, remote comments, pushes and merges under the user's authorization.
Workers return diffs and evidence, not remote messages. Reserve tests and spec
sections along with code before dispatch; re-plan when reservations change.
Review from fresh context: original task, specification, base/head SHAs and actual
diff, followed by independent reproductions. Do not feed the implementer's
explanation as the reviewer's initial conclusion.

A handoff records task ID/tier, role/profile, expected model/effort, observed
client telemetry (or unverified), base/head SHAs, worktree, allowed paths/sections,
acceptance evidence, constraints and the next decision. An agent's self-reported
model identity is not evidence of actual routing. No edits/pushes/merges by planner,
reviewer or arbiter; temporary reproductions are allowed. Curator edits only its
assigned task files; checker uses the validation worktree and returns exact logs.

### Activation and pilot checklist

Static checks cover the documented key structure, types and routing completeness,
not a duplicate snapshot of model names, effort choices or the thread cap. Those
values live in TOML. Changes to routing/caps also need matching workflow guidance.
Static policy/TOML tests pass before a PR, but they cannot prove client support,
account access or profile discovery. No Codex CLI is installed in the setup
execution environment; real profile loading and pilots remain tracked by RW-003.

1. In your actual Codex client, open a fresh trusted repository session. Check the
   installed client version and current custom-agent docs. Confirm every config and
   profile key is recognised; record unsupported/ignored settings. User/managed
   settings may override or ignore project configuration. Never overwrite personal settings.
2. Ask: “Spawn the custom task_planner agent to read this repository and return
   a path-only plan without editing files.” Observe the named profile and runtime
   model/effort in client telemetry/event logs. Repeat for each profile without
   editing/publishing; no claim based solely on a model's answer or valid TOML.
3. For no-edit roles, compare git status before/after and review the tool transcript.
   For worker/curator probes, allow only a synthetic file in a temporary worktree.
   Checker uses a disposable checkout. All retain the root permissions.
4. If the client cannot select custom profiles but exposes explicit model/effort
   spawn controls, pass the resolved instructions/model/effort with fresh context
   and record `manual adapter`; this does not verify native TOML discovery. If only
   inherited full-context forks are available, document the actual inherited model
   and do not claim cheaper role routing. In this Work session, explicit model
   overrides require a fresh-context spawn; full-context forks inherit the parent.
5. Pilot one owner-chosen small task on routine routing and one graph-semantics
   task on complex routing (after its dependencies). Record runtime settings,
   elapsed time, usage if exposed, review retries, tests and escaped defects in
   the PRs. Require human review before adopting stronger defaults or more writers.

Setup creates profiles, not active background workers. These are starting defaults,
not measured savings. Keep provider model/pricing claims out of task files.
