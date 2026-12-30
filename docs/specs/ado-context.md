# ADO context bundles

Status: first version, for Bugs and Tasks. Tested on invented data; the templates are still
to be corrected on real items. Run as `ado-context`, `python scripts/ado_context.py` or
`python -m workflow_automations.ado_context`.

## Purpose and boundaries

An agent that fixes a Bug or does a Task works in an environment without ADO.
`ado-context ID... --out DIR` writes what it needs as Markdown files. Somebody else (a chat bot, for example) uploads
them as a review to a context repository, and a person approves them before a cloud LLM may read
them. **That review is the gate.** This tool only prepares it: it hides what the policy says is
restricted, stops secrets, and tells the reviewer where to look.

It only reads ADO, and writes only below `DIR` and to the files named by options. It
uploads nothing. Text is moved into sections, never summarized or rewritten.

## The walk

The requested Bugs and Tasks, everything they link to, then the parents of linked Requirements,
User Stories and Features (`System.LinkTypes.Hierarchy-Reverse`) up to the top, and no further. An
Epic only groups, so it gets no file. IDs are read in batches with their relations.

`--snapshot FILE` reads a saved [ADO snapshot](ado-snapshot.md) instead, without contacting ADO;
`--save-snapshot FILE` keeps what a run read. A snapshot is raw and private.

## Files

One file per source at a fixed path, so a requirement approved once is unchanged in the
next bundle that needs it, and the reviewer sees only what is new.

| Item | File |
| --- | --- |
| Bug, Task | `tasks/ID.md` |
| Requirement | `spec/requirements/ID.md` |
| User Story | `spec/stories/ID.md` |
| Feature | `spec/features/ID.md` |

Each file starts with `id`, `type`, `title`, `template` (such as `bug@1` or `task@1`),
`source_revision` and `completeness`, and ends with a `Missing` section.

- **Unchanged text leaves a file alone**, its `source_revision` included: ADO raises the
  revision for a state or link change too. Files carry no date, and `Missing` has no
  counts of comments or attachments.
- A file whose text changed needs `--overwrite`; without it the run exits 2 and writes
  nothing. A file at one of these paths that this tool did not write is never replaced.
- All files are complete on disk before the first one gets its name. A link in place of a
  bundle directory or file is refused, so nothing lands outside `DIR`.
- `DIR` can hold other files. Files of earlier runs are not deleted, also when an item has
  become restricted since.

## The Bug template

| Section | Default source |
| --- | --- |
| Report | `Microsoft.VSTS.TCM.ReproSteps`, then `System.Description` |
| Observed, Expected, How to reproduce, Evidence, Fix needed on | Labels in the report |
| Environment | `Microsoft.VSTS.TCM.SystemInfo`, or a label |
| Found in | `Microsoft.VSTS.Build.FoundIn` |
| Required behaviour | Linked Requirements |
| Background | Linked User Stories and Features |

Reporters usually type their labels into one field. The report is cut at a line that starts
with a known label and a colon, or that is only a label ("Steps to reproduce",
"Actual result:", "Expected"), in any case. Text before the first label stays in Report. Nothing
is guessed: without labels the whole text stays in Report, and Observed, Expected and How
to reproduce say so. The known labels are `LABELS` in `ado_context/sections.py`.
A label inside a list item or a table cell is not cut. A label that is a link stays in the
text, because its target is content.

- `--section-label SECTION=TEXT` adds a label, in any language.
- `--bug-field SECTION=FIELD` fills a section from another ADO field and replaces that
  section's default fields. Both options repeat. Sections: `report`, `observed`, `expected`,
  `reproduce`, `environment`, `found-in`, `evidence`, `fix-on` (labels: not `report` or
  `found-in`).

Without a linked Requirement, Required behaviour says "Not settled": a person decides the
behaviour before the fix. Other linked items (Bugs, Tasks, Test Cases) are only counted by
type in Missing.

## The Task template

| Section | Default source |
| --- | --- |
| Description | `System.Description` |
| Done when | A label in the description, then `Microsoft.VSTS.Common.AcceptanceCriteria` |
| Required behaviour, Background | As for a Bug |

The description is cut at labels by the same rules as a Bug's report. "DoD", "Definition of done",
"Done when", "Done criteria" and "Acceptance criteria" open Done when; the known labels are
`TASK_LABELS`. All text after a label belongs to its section until the next known label. For text
that follows the definition of done, "Description" is such a label, and
`--section-label description=Details` adds one. `--task-field SECTION=FIELD` and `--section-label SECTION=TEXT`
work as above, with the sections `description` and `done`.

- **Without a definition of done** the file says "Not settled" under Done when: a person approves
  how the result will be proved before the code. An image alone counts as none. The file points at
  a linked Requirement when there is one, but doesn't copy its criteria, because they describe the
  whole behaviour and not this Task's share.
- **When the whole description stands below such a label,** Description says "Not marked in ADO. Look
  in Done when."
- **Without a linked Requirement** Required behaviour says "Not settled" too, but only asks for a
  decision if the work changes behaviour: a refactoring or a build change needs none.
- **Estimates and remaining work are left out.** They don't tell an agent what to do, and
  remaining work changes daily, so the file would need approval again each time.

A Bug that became a Task in ADO keeps its path, so its new file needs `--overwrite`.

## Text and markup

Fields hold what people pasted from Word, mail and consoles, so markup is read with a
browser's rules for missing end tags, and all text is kept, apart from the replacements below.
Missing says when an unfinished tag, comment or link left something out. After the
conversion the letters of the parsed text and of the result are compared; a difference is
named there too.

- Tables stay tables, with each cell on one line. A table of one column is a frame, and
  becomes ordinary text. Struck text becomes `~~text~~`, `2<sup>32</sup>` becomes `2^32`.
- Colours, underline and merged cells are lost. Missing names what changes meaning: merged
  rows, lists or code inside a cell, a list that does not start at 1, a link without an end.
- A field without markup is plain text, so its line breaks stay. What only looks like a tag
  stays as text: `vector<int>`, `List<Object>`, `<https://...>`.
- Elements nested deeper than 60 lose their structure, not their text.

## What is left out

- **People.** `--bug-field` and `--task-field` refuse identity fields, and an item whose chosen
  field turns out to name a person is refused. A mention or a mail link becomes `(person)`. A name
  typed as plain text stays: that is for the reviewer.
- **Titles behind links.** A link to a work item in the text keeps only its number, because ADO
  puts the target's title into the link text. "Copy link" also writes the title *behind* the link
  ("Bug 900: title"). The rule `work-item-text` marks such text for the reviewer. In a Bug or
  Task, its own title included, the title of a linked item that is restricted, or of a spec item
  that was refused, becomes `(title not shown)`. One-word titles and titles split by formatting
  are not replaced; `hidden-title` marks the split ones. A shared spec file is only marked, so
  that it is the same for every item that needs it.
- **Images, attachments and comments.** `System.History` can't fill a section. Missing
  says that they exist. Rules can't check a screenshot or a log file.
- **Restricted and unreadable links.** The file says `completeness: incomplete` and "A linked item
  is not shown", without type, number or title. A link to another collection counts as unreadable.

## Policy and scanner

`--policy FILE` takes the [backlog-sync policy](backlog-sync.md#classification-gate):

- An item outside `scope`, or whose tier is not Open, is not shown. A requested item is then
  refused. `scope.types` names spec types only, so it does not apply to Bugs, Tasks and
  other linked items.
- `fields` applies to Requirements, User Stories and Features. The fields of a Bug or Task are
  those of its template, `--bug-field` and `--task-field`.
- Alias-table names are replaced in titles and text.
- `scanner.hard` rules stop a file; `scanner.review` rules only mark it for the reviewer.
- Review decisions and `edges` are not read.

Without a policy nothing is hidden as restricted, and the tool says so.

The built-in rules for private keys and credentials always stop a file. They are the
backlog-sync patterns ([gate](backlog-sync.md)): a name such as `password`, `api_key` or `access_token`,
also quoted as in JSON, before a value of six or more characters with a digit; `token` or `secret` before a
single word of 16 or more; an `Authorization` header, a password in a URL, and the known prefixes of
GitHub, GitLab, AWS and JWT tokens. A `password` value without a digit isn't
caught, and neither is one that is only a placeholder (`${DB_PASS1}`, `****`). The
built-in address rule only marks it, because a build number such as 5.2.1.118 looks the same.
Mail addresses and alias names that markup has split are marked too. Rules read the source
values and the finished text. The credential rule also reads a name and its value on two lines,
behind a common list mark, or in table cells next to or below the name. A time that starts the
second line is not taken for the value, but a word with a digit behind it is, so a log right
after "Password:" can stop a file for nothing. This finds common shapes, not every one: the
person who approves the review still has to look for secrets and names.

What stopped a file is named by rule, never quoted. `--report FILE` writes the run as JSON:
files with their result, gaps and the text that review rules matched, refused items and notes.
It is private and must be outside `DIR`; so must the snapshot, the policy and its alias
tables. Its directory must exist. An earlier report is replaced; another file needs `--overwrite`.

## Options file and exit codes

`--options FILE` and `--write-options FILE` work as in
[ado-graph](ado-graph.md#options-files). Reading ADO needs the `ado-context` extra (Kerberos).

| Exit | Meaning |
| --- | --- |
| 0 | Every requested item has its file |
| 1 | ADO could not be read; nothing was written |
| 2 | Wrong input, or a file that may not be replaced; no bundle file was written |
| 3 | Some requested items were refused; the others are written |

## Not covered yet

Architecture files from LikeC4; chosen Confluence pages; removing the files of items that
became restricted.
