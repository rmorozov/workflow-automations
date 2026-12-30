# Do a Task with an agent

[`DO-A-TASK.md`](task-with-agent/DO-A-TASK.md) tells a coding agent how to work on one Task:
first a plan and how the result will be proved, which a developer approves, then the change. It is
like agreeing with a builder on the drawing and on what will be inspected: moving a wall costs
nothing while it is a line on paper.

## Set up once per repository

As for [Bugs](bug-with-agent.md#set-up-once-per-repository), with `DO-A-TASK.md`: replace
`CONTEXT-DIR`, and add the line "To do a Task, follow `PATH/DO-A-TASK.md`." to the file your agent
always reads.

## For each Task

| Step | Who | What |
| --- | --- | --- |
| 1 | Developer | Has the bundle written and approved, then says "Do Task 48377" |
| 2 | Agent | Shows the points that make the Task done, the proof of each, and the plan |
| 3 | Developer | Checks two things: are these the right points, and does the plan fit the design? |
| 4 | Agent | Makes the change and shows each point with its proof |
| 5 | Developer | Uploads the change for review with that list, and closes the Task when nothing is left |

A Task with a definition of done needs only a short look in step 3. Without one, the agent proposes
the points, and step 3 is where you decide what you wanted. It is the cheapest moment to do so. Copy
the approved points into the Task under a line "DoD:", for the reviewer and the next agent. When a
behaviour had to be decided, record it in a linked requirement. After either, write and approve the
bundle again (`--overwrite`).

A small Task skips the stop in step 3: its points are settled, nobody outside sees a change, existing
tests show that, and one revert undoes it. The agent file lists the conditions. You then read the plan
together with the change. Everything else stops, above all public interfaces, security and undecided behaviour.

A Task often needs several changes. The agent says what is left after each one, and never
that the Task is finished.

## What to watch in the first Tasks

Note five times for each Task: bundle asked for, bundle ready, review of the bundle opened, approved, and
work started. If most of the wait is before the approval, the bundle costs more than the copy and paste it
replaces, and the approval has to get lighter before more Tasks go this way.

Note for each Task whether it had a definition of done, how much you changed in the proposed points,
and what the agent had to ask. If you change most of what it proposes, the description is too thin: two
sentences more in the Task help more than a longer instruction.
