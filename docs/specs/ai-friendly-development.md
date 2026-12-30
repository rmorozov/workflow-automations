# Moving a development process to AI agents

Status: partly built. It describes an approach, not any particular organization.

## Problem

Coding agents write code quickly. In a large product with an issue tracker, code review, a wiki
and a slow test gate, that alone changes little: the time moves to finding out what is
wanted, to review, to testing and to waiting. An agent also can't see most of what people
know, because it sits in systems that it may not read.

The aim is not "more code by agents". It is to deliver what was promised sooner, without
more defects after the merge.

## What AI-friendly means

A process is AI-friendly when an agent can do three things for a bounded piece of work:

1. **Know what is wanted**, including what is not decided yet.
2. **Find what it needs** without a person copying it from system to system.
3. **Prove the result** with a check that somebody else can repeat.

People profit from the same three things. Where one of them is missing, a faster agent only
produces more to check.

## Contradictions that shape the design

| Contradiction | How it is resolved |
| --- | --- |
| Agents need context, but part of it is confidential | A person approves a small bundle per piece of work; agents read only what is approved |
| Writing gets cheap, checking stays expensive | Move checks before review: the agent delivers proof, and people judge intent and risk |
| Specifications never cover the whole system | Agents stop at an undecided behaviour; the decision becomes a requirement, so coverage grows with the work |
| The tracker is the record, but working in it interrupts developers | Tools read the tracker and write files; the developer stays in the code |
| Everybody wants to know whether it works, but controlled trials take too long | Compare the history of all teams, month by month, and never individual people |

Resolving one moves the bottleneck. When agents code faster, review becomes the queue; when
review is supported, the test gate does. So measuring comes first and never stops.

## The steps

### 1. Measure

Trace each work item from request to release with data that already exists: tracker history,
reviews, builds and logs. Show where it waited, not only how long it took.

- Main question: how much of what was promised for a release shipped in it? Promised means the
  must-must items fixed at the release's planning date. Optional items ship if there is time, so
  they are shown beside the number and not in it.
- Guards: time from start to merge, and defects reported per merged task, month by month. A
  gain that makes either worse is not an improvement. Nothing links a defect to the change that
  caused it, so the second one shows a direction and not a culprit.
- Compare teams with their own past. Results stay at team level.

Tools: [cycle-time](cycle-time.md), [value stream](value-stream.md).

### 2. Feed

Turn a work item and the requirements behind it into a few Markdown files. A person reviews
them before an agent that runs in a cloud may read them.

- One file per source at a fixed path. A requirement approved once needs no second approval.
- Text is moved, never summarized. Gaps are named, because an agent fills a silent gap with
  a guess.
- Tools hide what policy says is restricted and point at what looks doubtful. The person
  remains the gate.
- Wiki pages move one at a time, when a piece of work needs them. Each page has one source.

Tools: [ado-context](ado-context.md), [backlog-sync](backlog-sync.md),
[moving a wiki page](../guides/confluence-to-gerrit.md). Bundles exist for Bugs and Tasks.
Publishing requirements to the tracker is not built yet.

### 3. Change the daily work

| Work | Before the code | With the code | A person decides |
| --- | --- | --- | --- |
| Bug | A test that fails for the reported reason | The fix, the test passing, what else was run | Whether the test shows the right behaviour |
| Task | A short plan and how the result will be proved (no stop for a small Task) | The change and that proof | Whether the plan fits the design |
| Undecided behaviour | The question and the options | Nothing yet | The behaviour, recorded where the next agent finds it |

The plan for requirements, not built yet, is the same. A requirement moves to code review when somebody
next has to change it. From then on nothing changes unseen, and the tracker shows a copy, locked where
the tracker allows it. A contract that others rely on needs its owner and the subsystem's owner; a
detail inside one subsystem needs one colleague. An LLM reads every draft first and
points at contradictions, untestable criteria and padding, but a person approves
([design](backlog-sync-design.md#two-levels-of-review)).

Instructions for the first two rows: [Fix a Bug with an agent](../guides/bug-with-agent.md) and
[Do a Task with an agent](../guides/task-with-agent.md). A task without a definition of done gets
one here: the agent proposes it, and the developer approves it before the code.

Every change names its work item in the commit message. The line only links: one task often
needs several changes, so a merge doesn't prove that the task is finished. A report lists
tasks that look finished ([`cycle-time finished`](cycle-time.md#finished-command)), and their
owners close them.

### 4. Remove the next queue

Look at the measurements again and work on whatever queue has grown. Likely candidates:

- fast checks on each version of a change, and the full gate once before the merge;
- a review that starts with the proof instead of the diff;
- builds and tests that the agent can run itself before it asks for a review.

## What this approach avoids

- Automatic changes in the tracker that somebody has to undo.
- Metrics about individual people.
- A second place to maintain the same text.
- Moving the whole knowledge base before anybody needs it.

## Open questions

- Which small set of checks before review saves the most time in the gate?
- How is a decision recorded so that both people and agents find it?
- When is a kind of work safe enough for a lighter review?
