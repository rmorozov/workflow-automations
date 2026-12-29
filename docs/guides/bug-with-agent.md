# Fix a Bug with an agent

[`FIX-A-BUG.md`](bug-with-agent/FIX-A-BUG.md) tells a coding agent how to work on one Bug:
first a failing test that a developer approves, then the fix. It is like a mechanic who
lets you hear the noise before taking the engine apart: if it is the wrong noise, you have lost
a minute and not a repair.

## Set up once per repository

1. Copy `FIX-A-BUG.md` to a place the agent can read, and replace `CONTEXT-DIR` with the
   directory of the approved bundles ([ado-context](../specs/ado-context.md)): a checkout of the
   approved branch, not the directory that `ado-context` writes to.
2. In the file your agent always reads (`AGENTS.md`, `CLAUDE.md` or similar), add one line:
   "To fix a Bug, follow `PATH/FIX-A-BUG.md`."
3. In the same file, name the commands that build and run a single test and the tests of one
   component. Without them the agent guesses, and its proof is worth little.

## For each Bug

| Step | Who | What |
| --- | --- | --- |
| 1 | Developer | Has the bundle written and approved, then says "Fix Bug 48213" |
| 2 | Agent | Shows the failing test, the cause and the plan, or asks what the behaviour should be |
| 3 | Developer | Checks one thing: does this test show the right behaviour? |
| 4 | Agent | Fixes it and shows what it ran |
| 5 | Developer | Uploads the change for review, with the failing and the passing run |

When the agent asks about the behaviour, record the answer in a requirement that is linked to
the Bug, then write and approve the bundle again (`--overwrite` if a file's text changed). The next
agent doesn't see an answer that is only in a chat or a comment.

## What to watch in the first Bugs

Note for each Bug whether the agent stopped where it should, what it had to ask, and what was missing
in the bundle. Correct the bundle first and the instructions second: a longer instruction rarely
makes up for missing facts.
