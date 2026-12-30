from __future__ import annotations

import json
import sys
from pathlib import Path
from random import Random
from types import SimpleNamespace

import context_data as d
import pytest

from workflow_automations.ado_context import main
from workflow_automations.ado_context.fetch import fetch, walk
from workflow_automations.ado_context.html import to_tree
from workflow_automations.ado_context.sections import LABELS, label_index, render, split_labels

POLICY = """
version: 1
disclosure:
  defaults: [{area: 'P', tier: open}]
scanner:
  hard: [{id: lab-host, pattern: 'lab-[0-9]+'}]
  review: [{id: codename, pattern: 'bluebird'}]
aliases: [aliases.yaml]
"""
ALIASES = "table: clients\nversion: 1\nentries: [{name: Acme Corp, alias: client-a}]\n"


@pytest.fixture
def run(tmp_path):
    def go(items, *extra, ids=("10",), omitted=()):
        d.snapshot(tmp_path / "in.json", items, omitted)
        args = [*ids, "--out", str(tmp_path / "out"), "--snapshot", str(tmp_path / "in.json")]
        return main([*args, *map(str, extra)])

    go.out = tmp_path / "out"
    go.path = tmp_path
    return go


@pytest.fixture
def policy(tmp_path) -> Path:
    (tmp_path / "aliases.yaml").write_text(ALIASES)
    (tmp_path / "policy.yaml").write_text(POLICY)
    return tmp_path / "policy.yaml"


def section(text: str, heading: str) -> str:
    return text.split(f"## {heading}\n\n", 1)[1].split("\n\n## ", 1)[0].strip()


def files(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}


# -- the Bug template ---------------------------------------------------------------------


def test_bug_and_its_requirements_become_one_file_each(run):
    assert run(d.family()) == 0
    assert files(run.out) == {
        "tasks/10.md",
        "spec/requirements/20.md",
        "spec/stories/30.md",
        "spec/features/40.md",
    }
    bug = (run.out / "tasks/10.md").read_text()
    assert bug.startswith(
        '---\nid: 10\ntype: Bug\ntitle: "Full IPC queue looks broken"\ntemplate: bug@1\n'
        "source_revision: 14\ncompleteness: complete\n---\n"
    )
    assert section(bug, "Observed") == "the sender gets a *general* failure."
    assert section(bug, "Expected") == 'the "queue full" error, see #900.'
    assert "2\\. Send one more." in section(bug, "How to reproduce")
    assert "ipc: send -1\n  retry" in section(bug, "Evidence")
    assert "](../spec/requirements/20.md)" in section(bug, "Required behaviour")
    assert "- 1 linked Bug, not copied." in bug
    requirement = (run.out / "spec/requirements/20.md").read_text()
    assert section(requirement, "Acceptance criteria") == "- AC-1: a distinct error"
    assert "](../../spec/stories/30.md)" in requirement


def test_people_and_titles_of_other_items_are_left_out(run):
    run(d.family())
    everything = "".join(p.read_text() for p in run.out.rglob("*.md"))
    assert "Seen by (person) twice." in everything
    for hidden in ("Jane", "secret title", "Other bug", "ado.example.test", "x.png"):
        assert hidden not in everything


def test_unlabelled_report_is_kept_whole_and_the_gaps_are_named(run):
    run([d.bug(Microsoft__VSTS__TCM__ReproSteps="It hangs.\nThen it dies.")])
    bug = (run.out / "tasks/10.md").read_text()
    assert section(bug, "Report") == "It hangs.\\\nThen it dies."
    assert section(bug, "Expected") == "Not marked in ADO. Look in Report."
    assert "- Expected: not marked in the report." in bug
    assert "Not settled: no requirement is linked." in bug


def test_empty_bug_says_so(run):
    run([d.item(10, "Bug", "Nothing")])
    assert "- Observed: not in ADO." in (run.out / "tasks/10.md").read_text()


def test_custom_fields_and_labels_fill_sections(run):
    items = [
        d.bug(
            Microsoft__VSTS__TCM__ReproSteps="<p>Ожидалось: ответ</p>",
            Custom__Branches="master, 5.x",
        )
    ]
    run(
        items, "--bug-field", "fix-on=Custom.Branches", "--section-label", "expected=ожидалось"
    )  # any case
    bug = (run.out / "tasks/10.md").read_text()
    assert section(bug, "Fix needed on") == "master, 5.x"
    assert section(bug, "Expected") == "ответ"


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<p><b>Expected</b>: a</p>", {"expected": "a"}),
        ("<p>x<br><b>EXPECTED RESULT:</b><br>a</p>", {"": "x", "expected": "a"}),
        ("<p>We expected: nothing</p>", {"": "We expected: nothing"}),
        ("<p>Steps</p><ol><li>go</li></ol>", {"reproduce": "go"}),
        ("<p>Expected: a</p><p>Steps: b</p><p>Expected: c</p>", {"expected": "ac"}),
    ],
)
def test_labels(html, expected):
    parts = split_labels(to_tree(html).tree, label_index(LABELS))

    def text(node) -> str:
        if isinstance(node, str):
            return node
        body = node[1:] if isinstance(node, tuple) else node
        return "".join(text(x) for x in body if not isinstance(x, bool))

    got = {name: text(blocks) for name, blocks in parts.items()}
    assert {k: got[k] for k in expected} == expected


WI = f"{d.URL}/P/_workitems/edit/900"


@pytest.mark.parametrize(
    "html",
    [
        f'<a href="{d.URL}/P/_workitems?id=900&amp;_a=edit">Bug 900: SECRET</a>',
        f'<a href="{d.URL}/P/_boards/board/t/x/Bugs/?workitem=900">SECRET</a>',
        f'<a href="{d.URL}/_apis/wit/workItems/900">SECRET</a>',
        f'<a href="{d.URL}/web/wi.aspx?id=900">SECRET</a>',
        f'<a href="{d.URL}/My Project/_workitems/edit/900">SECRET</a>',
        f'<a href="{d.URL}/My%20Project/_WorkItems/Edit/900/">SECRET</a>',
        '<a href="vstfs:///WorkItemTracking/WorkItem/900">SECRET</a>',
        f'<p><a name="_Hlk1"/>see <a href="{WI}">SECRET</a></p>',
        f'<a name="top">x <a href="{WI}">SECRET</a>',
        f'<a title="a > b" href="{WI}">SECRET</a>',
        f'<p><a href="{WI}">SECRET</p>',
        f"<pre><A HREF='{WI}'>SECRET</A></pre>",
        f'<p><a href="{WI}">Bug 900: <div>SECRET</div></a></p>',
        f'<p><a href="{WI}">Bug 900: <ul><li>SECRET</ul></a></p>',
        f'<p><a href="{WI}">Bug 900:</p> SECRET</a>',
        f'<b><a href="{WI}">Bug 900: SEC</b>RET</a>',
        f'<a href="{WI}">Bug 900: <a name="_x"></a>SECRET</a>',
        f'<a href="{WI}"/>SECRET</a>',
        f'<p>Bug: <title> is wrong</p><p>see <a href="{WI}">SECRET</a></p>',
        f'<p><a href="{WI}">SECRET<p>SECRET</p> <a href="https://x.test">ok</a>',
        f'<a href="{d.URL}/x?planId=1&amp;workItemId=900">SECRET</a>',
        '<a href="https://safe.test/?url=https%3A%2F%2Fa%2F_workitems%2Fedit%2F900">SECRET</a>',
        f'<table><tr><td>a</td><td><a href="{WI}"><b>SEC</b>RET</a></td></tr></table>',
    ],
)
def test_a_work_item_link_keeps_only_its_number(html):
    text = render(to_tree(html).tree)
    assert "#900" in text and "SEC" not in text and "RET" not in text


@pytest.mark.parametrize(
    "html",
    [
        '<a name="top">x <a href="#" data-vss-mention="version:2.0,1">@Jane Doe</a>',
        '<span data-vss-mention="version:2.0,1">@Jane <b>Doe</b></span>',
        '<a href="mailto:jd@example.test">Jane Doe</a>',
        '<p><a href="#" data-vss-mention="version:2.0,1">@Jane Doe</p>',
        '<p><a href="#" data-vss-mention="version:2.0,1">@Jane <div>Doe</div></a></p>',
    ],
)
def test_a_mention_names_nobody(html):
    text = render(to_tree(html).tree)
    assert "(person)" in text and "Jane" not in text and "Doe" not in text


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<b><h2>Crash</h2></b><p>one</p><p>two</p>", "#### **Crash**\n\none\n\ntwo"),
        ("<h3><div>Kernel panic</div></h3>", "##### Kernel panic"),
        ("<h3>Steps<br>go</h3>", "##### Steps\n\ngo"),
        ("<b><div>a</div><div>b</div></b>", "**a**\n\n**b**"),
        ("<pre><div>line1</div><div> line2</div></pre>", "```\nline1\n line2\n```"),
        (
            "<table><caption>Cap</caption><tr><td><div>S 1</div><div>S 2</div></td>"
            "<td>a|b</td></tr></table>",
            "Cap\n\n| S 1 S 2 | a\\|b |\n|---|---|",
        ),
        (
            "<table><tr><td>OUTER<table><tr><td>in</td></tr></table>TAIL</td><td>x</td></tr>"
            "</table>",
            "| OUTER in TAIL | x |\n|---|---|",
        ),
        ("<table><tr><td><p>one</p><p>two</p></td></tr></table>", "one\n\ntwo"),
        (
            "<table><tr><td colspan=2>a</td></tr><tr><td>b<td>c</table>",
            "| a |  |\n|---|---|\n| b | c |",
        ),
        ("<ul><li>a</li><ul><li>a1</li></ul><li>b</li></ul>", "- a\n  - a1\n- b"),
        ("<ul><li>a<li>b</ul>", "- a\n- b"),
        ("<p>2<sup>32</sup> <s>must</s> x<sub>i+1</sub></p>", "2^32 ~~must~~ x\\_(i+1)"),
        ("vector<int> fails\nsecond", "vector\\<int\\> fails\\\nsecond"),
        ("<p>vector<int> fails</p>", "vector\\<int\\> fails"),
        ('<p><a href="https://w/a (b)">x</a></p>', "[x](https://w/a%20%28b%29)"),
        ("<p>a<style>p{}</style>b<!-- c --></p>", "ab"),
        ("<p>run <code>a<br>b</code></p>", "run `a`\\\n`b`"),
        ("<p>one<p>two", "one\n\ntwo"),
        (
            "<p>a</p><details><summary>Logs</summary>x</details><section>one</section>",
            "a\n\nLogs\n\nx\n\none",
        ),
        ("<p>vector<std::string> x</p>", "vector\\<std::string\\> x"),
        ("<p>a <https://ci.test/1> b<o:p></o:p></p>", "a \\<https://ci.test/1\\> b"),
        ("to List<Object> x\nExpected: y", "to List\\<Object\\> x\\\nExpected: y"),
        ("tool <input> <source>\nb", "tool \\<input\\> \\<source\\>\\\nb"),
        ('<p>a</p><video src="x">fallback<p>b</p>', "a\n\n(image not copied)fallback\n\nb"),
        ('<p>log <?xml version="1.0"?> x</p>', 'log \\<?xml version="1.0"?\\> x'),
        (
            '<a href="https://a/_apis/wit/attachments/0a?fileName=t.log">t.log</a>',
            "[t.log](https://a/_apis/wit/attachments/0a?fileName=t.log)",
        ),
        ('<a href="https://w/workitem-guide">Guide</a>', "[Guide](https://w/workitem-guide)"),
        ("<p>a <b>b <i>c</p><p>d", "a **b *c***\n\nd"),
    ],
)
def test_odd_markup_keeps_its_text(html, expected):
    converted = to_tree(html)
    assert render(converted.tree) == expected
    assert not converted.notes or "table cell" in converted.notes[0]


def test_what_markdown_cannot_show_is_noted(run):
    html = f'<ol start="3"><li>go</li></ol><p><a href="{WI}">SECRET rest of the line</p>'
    run([d.bug(Microsoft__VSTS__TCM__ReproSteps=html)])
    bug = (run.out / "tasks/10.md").read_text()
    assert "starts at 1 here" in section(bug, "Missing")
    assert "link without an end" in section(bug, "Missing")


@pytest.mark.parametrize("html", ["<p>a</p><!-- rest <p>b</p>", '<p>a <a href="https://x/y'])
def test_a_cut_off_end_is_noted(html):
    assert "read the end in ADO" in to_tree(html).notes[0]


@pytest.mark.parametrize("tag", ["div", "span", "b", "ul", "table"])
def test_deep_markup_and_broken_characters(run, tag):
    html = f"<{tag}>" * 3000 + "deep \ud83d end" + f"</{tag}>" * 3000 + "<p>tail</p>"
    assert run([d.bug(Microsoft__VSTS__TCM__ReproSteps=html, System__Title="x \ud83d y")]) == 0
    text = (run.out / "tasks/10.md").read_text()
    assert "deep \ufffd end" in text and "tail" in text


def test_random_links_never_leak():
    tags = "p div b h2 ul li table tr td pre code span blockquote".split()
    random = Random(11)
    for _ in range(3000):
        inner = "".join(
            random.choice(("<{}>", "</{}>")).format(random.choice(tags)) + "SECRET"
            for _ in range(random.randint(0, 5))
        )
        before = "".join(f"<{random.choice(tags)}>" for _ in range(random.randint(0, 3)))
        text = render(to_tree(f'{before}a<a href="{WI}">SECRET{inner}</a>tail').tree)
        assert "SECRET" not in text and "#900" in text and "tail" in text, inner


def test_random_markup_never_loses_text():
    tags = "p div b i a h2 ul ol li table tr td th pre code span sup s blockquote caption".split()
    random = Random(7)
    for _ in range(3000):
        html, words = "<p></p>", 0
        for _ in range(random.randint(1, 14)):
            tag, kind = random.choice(tags), random.random()
            if kind < 0.4:
                html += f"<{tag}>"
            elif kind < 0.7:
                html += f"</{tag}>"
            else:
                words += 1
                html += f"w{words}w "
        converted = to_tree(html)
        text = render(converted.tree)
        assert all(text.count(f"w{n}w") == 1 for n in range(1, words + 1)), html
        assert not any("could not be carried" in n for n in converted.notes), html


def test_a_link_that_is_the_label_keeps_its_target():
    html = (
        '<p><a href="https://ci.test/1/log">Log</a></p>'
        '<p><a href="https://ci.test/2">Logs</a>: x</p>'
    )
    parts = split_labels(to_tree(html).tree, label_index(LABELS))
    text = render(parts["evidence"])
    assert "https://ci.test/1/log" in text and "https://ci.test/2" in text


def test_equal_values_fill_every_section(run):
    same = {"Microsoft__VSTS__TCM__SystemInfo": "5.2.1.118", "Custom__E": "No error"}
    fields = ("--bug-field", "expected=Custom.E", "--bug-field", "observed=Custom.E")
    run([d.bug(Microsoft__VSTS__TCM__ReproSteps="Text", **same)], *fields)
    bug = (run.out / "tasks/10.md").read_text()
    assert section(bug, "Found in") == section(bug, "Environment") == "5\\.2.1.118"
    assert section(bug, "Expected") == section(bug, "Observed") == "No error"


# -- the Task template ---------------------------------------------------------------------


def task_text(run, *extra, relations=(), others=(), **fields) -> str:
    assert run([d.task(relations, **fields), *others], *extra, ids=("12",)) == 0
    return (run.out / "tasks/12.md").read_text()


def test_task_has_a_description_and_a_definition_of_done(run):
    links = [d.link(d.PARENT, 20)]
    text = task_text(run, relations=links, others=d.family()[2:])
    assert text.startswith(
        '---\nid: 12\ntype: Task\ntitle: "Count refused messages"\ntemplate: task@1\n'
    )
    assert section(text, "Description").endswith("refused, asked by (person).")
    assert section(text, "Done when") == "- the counter is 1 after one refused send"
    assert "](../spec/requirements/20.md)" in section(text, "Required behaviour")
    assert section(text, "Missing") == "Nothing is known to be missing."
    assert "spec/features/40.md" in files(run.out)


def test_estimates_are_left_out_and_do_not_change_the_file(run, capsys):
    text = task_text(run)
    assert "16" not in text and "stimate" not in text and "emaining" not in text
    task_text(run, Microsoft__VSTS__Scheduling__RemainingWork=2)
    assert "unchanged: tasks/12.md" in capsys.readouterr().out


def test_a_task_without_a_definition_of_done_says_so(run):
    text = task_text(run, System__Description="Count them.")
    assert section(text, "Description") == "Count them."
    assert section(text, "Done when").startswith("Not settled: there is no definition of done")
    assert "Start from" not in section(text, "Done when")
    assert "If this work changes behaviour, a person" in section(text, "Required behaviour")
    assert "- Done when: not marked in ADO." in text


def test_the_criteria_of_the_requirement_are_the_start_without_a_dod(run):
    links = [d.link(d.PARENT, 20)]
    others = [d.requirement()]
    text = task_text(run, relations=links, others=others, System__Description="Count them.")
    assert "Start from the criteria in the linked requirement" in section(text, "Done when")


def test_a_task_with_only_a_title(run):
    text = task_text(run, System__Description="")
    assert section(text, "Description") == "Not in ADO."
    assert "- Description: not in ADO." in text and "- Done when: not marked in ADO." in text


@pytest.mark.parametrize(
    "label",
    ["Definition of Done", "definition of done (DoD):", "Acceptance criteria:", "Done when:"],
)
def test_task_labels(run, label):
    text = task_text(run, System__Description=f"<p>Do it.</p><h2>{label}</h2><p>It works.</p>")
    assert (section(text, "Description"), section(text, "Done when")) == ("Do it.", "It works.")


def test_the_criteria_field_fills_done_after_a_label(run):
    field = {"Microsoft__VSTS__Common__AcceptanceCriteria": "<ul><li>from the field</li></ul>"}
    text = task_text(run, System__Description="Count them.", **field)
    assert section(text, "Done when") == "- from the field"
    text = task_text(run, "--overwrite", **field)
    done = section(text, "Done when")
    assert done.index("counter is 1") < done.index("from the field")


def test_a_description_that_starts_with_the_dod_is_not_called_missing(run):
    text = task_text(run, System__Description="<p>DoD:</p><p>One.</p><h2>Details</h2><p>Two.</p>")
    assert section(text, "Description") == "Not marked in ADO. Look in Done when."
    assert "- Description: not marked in ADO." in text and "Two." in section(text, "Done when")
    field = {"Microsoft__VSTS__Common__AcceptanceCriteria": "x"}
    text = task_text(run, "--overwrite", System__Description="<div></div>", **field)
    assert section(text, "Description") == "Not in ADO."


@pytest.mark.parametrize("criteria", [None, "x"])
@pytest.mark.parametrize(
    "form",
    ["<p>DoD:</p>", "<p>Description:</p><p>DoD:</p>", "<p>DoD:</p><p><img src='a.png'></p>"],
)
def test_an_empty_form_has_no_description(run, form, criteria):
    field = {"Microsoft__VSTS__Common__AcceptanceCriteria": criteria}
    text = task_text(run, System__Description=form, **field)
    assert section(text, "Description") == "Not in ADO."
    assert section(text, "Done when").startswith("Not settled") == (criteria is None)


@pytest.mark.parametrize("html", ["<ul><li>{}</li></ul>", "<ol><li>{}</li></ol>", "<p>[x] {}</p>"])
def test_a_definition_of_done_that_is_only_an_image_is_not_settled(run, html):
    name = "Microsoft__VSTS__Common__AcceptanceCriteria"
    image = html.format("<img src='x.png'>")
    text = task_text(run, System__Description="Count them.", **{name: image})
    assert section(text, "Done when").startswith("Not settled")
    assert "- Done when: only an image in ADO." in text
    more = image + "<p>As shown.</p>"
    text = task_text(run, "--overwrite", System__Description="Count them.", **{name: more})
    assert "As shown." in section(text, "Done when")
    assert "Not settled" not in section(text, "Done when")


def test_punctuation_is_not_a_definition_of_done(run):
    text = task_text(run, System__Description="<p>Count them.</p><p>DoD: -</p>")
    assert "- Done when: not marked in ADO." in text


def test_policy_and_scanner_hold_for_tasks(run, policy, capsys):
    report = run.path / "r.json"
    extra = ("--policy", policy, "--report", report)
    text = "<p>Acme Corp, bluebird, bob@example.test</p>"
    assert "client-a, bluebird" in task_text(run, *extra, System__Description=text)
    review = json.loads(report.read_text())["files"][0]["review"]
    assert review["codename"] == ["bluebird"] and review["email"] == ["bob@example.test"]
    before = (run.out / "tasks/12.md").read_text()
    criteria = "Microsoft__VSTS__Common__AcceptanceCriteria"
    for fields in (
        {"Custom__Disclosure": "Restricted"},
        {"System__AreaPath": "Q"},
        {"System__Description": "password = hunter2222"},
        {criteria: "password = hunter2222"},
        {criteria: "runs on lab-7"},
        {"System__Title": "Runs on lab-7"},
    ):
        assert run([d.task(**fields)], *extra, "--overwrite", ids=("12",)) == 3, fields
    assert (run.out / "tasks/12.md").read_text() == before
    captured = capsys.readouterr()
    assert "hunter" not in captured.err + captured.out


def test_a_task_field_whose_value_names_a_person_is_refused(run, capsys):
    for value in ({"displayName": "Jane Doe"}, "Jane Doe <T\\jane>", ["Jane"]):
        items = [d.task(Custom__Who=value)]
        assert run(items, "--task-field", "done=Custom.Who", ids=("12",)) == 3
    assert "Jane" not in capsys.readouterr().err


def test_own_field_and_label_for_done(run):
    fields = {"System__Description": "<p>Do it.</p><p>Готово: тест</p>", "Custom__DoD": "x"}
    text = task_text(run, "--section-label", "done=готово", **fields)
    assert section(text, "Done when") == "тест"
    text = task_text(run, "--task-field", "done=Custom.DoD", "--overwrite", **fields)
    assert section(text, "Done when") == "x"


def test_a_bug_keeps_task_labels_in_its_report(run):
    run([d.bug(Microsoft__VSTS__TCM__ReproSteps="<p>Bad.</p><p>DoD: fixed</p>")])
    assert "DoD: fixed" in section((run.out / "tasks/10.md").read_text(), "Report")


def test_bugs_and_tasks_in_one_run(run, capsys):
    items = [*d.family(), d.task([d.link(d.PARENT, 10)])]
    assert run(items, "--task-field", "done=Custom.X", ids=("10", "12", "40")) == 3
    assert {"tasks/10.md", "tasks/12.md"} <= files(run.out)
    assert "- 1 linked Bug, not copied." in (run.out / "tasks/12.md").read_text()
    err = capsys.readouterr().err
    assert "refused: 40: it is a Feature; only Bugs and Tasks" in err
    assert "no requested Task has a value in Custom.X" in err


def test_a_bug_that_became_a_task_replaces_its_file(run):
    run([d.item(12, "Bug", "Count refused messages")], ids=("12",))
    assert run([d.task()], ids=("12",)) == 2
    assert "template: task@1" in task_text(run, "--overwrite")


def test_restricted_requirement_of_a_task_stays_hidden(run, policy):
    secret = d.requirement(System__AreaPath="Q", System__Title="Hidden thing two")
    text = task_text(
        run,
        "--policy",
        policy,
        relations=[d.link(d.PARENT, 20)],
        others=[secret],
        System__Title="Do hidden thing two now",
    )
    assert "idden thing" not in text and "completeness: incomplete" in text
    assert "no requirement can be shown" in text


def test_task_fields_that_name_people_are_refused(run, capsys):
    with pytest.raises(SystemExit):
        task_text(run, "--task-field", "done=System.AssignedTo")
    assert "--task-field: System.AssignedTo names people" in capsys.readouterr().err


# -- what may be shown --------------------------------------------------------------------


def test_restricted_item_is_hidden_without_a_trace(run, policy, capsys):
    items = d.family()
    items[2]["fields"]["Custom.Disclosure"] = "Restricted"
    assert run(items, "--policy", policy) == 0
    assert files(run.out) == {"tasks/10.md"}
    bug = (run.out / "tasks/10.md").read_text()
    assert "completeness: incomplete" in bug and "- A linked item is not shown." in bug
    assert "queue is full" not in bug and "#20" not in bug and "/20" not in bug
    assert "#20 is linked but not shown" in capsys.readouterr().err


def test_restricted_bug_is_refused_and_the_others_are_written(run, policy, capsys):
    items = [d.bug(Custom__Disclosure="Restricted"), {**d.bug(), "id": 12}, d.requirement()]
    assert run(items, "--policy", policy, ids=("10", "12", "20", "99"), omitted=[99]) == 3
    assert files(run.out) == {"tasks/12.md"}
    err = capsys.readouterr().err
    assert "refused: 10: restricted" in err and "refused: 20: it is a Requirement" in err
    assert "refused: 99: ADO did not return it" in err


def test_policy_without_a_tier_for_the_area_hides(run, tmp_path):
    (tmp_path / "p.yaml").write_text("version: 1\n")
    assert run([d.bug()], "--policy", tmp_path / "p.yaml") == 3


@pytest.mark.parametrize("where", ["Microsoft__VSTS__TCM__ReproSteps", "System__Title"])
def test_secret_stops_the_file_and_is_not_repeated(run, capsys, where):
    assert run([d.bug(**{where: "password = hunter2222"})]) == 3
    assert not run.out.exists() or not files(run.out)
    captured = capsys.readouterr()
    assert "credential" in captured.err and "hunter" not in captured.err + captured.out


def test_secret_in_a_linked_item_hides_only_that_item(run):
    items = [d.bug([d.link(d.AFFECTS, 20)]), d.requirement(System__Description="pwd=abc12345")]
    assert run(items) == 0
    assert files(run.out) == {"tasks/10.md"}
    assert "completeness: incomplete" in (run.out / "tasks/10.md").read_text()


def test_policy_rules_aliases_and_the_private_report(run, policy):
    text = "<p>At <b>Acme</b> Corp and Acme Corp, bluebird, bob@example.test</p>"
    report = run.path / "r.json"
    items = [d.bug(Microsoft__VSTS__TCM__ReproSteps=text)]
    assert run(items, "--policy", policy, "--report", report) == 0
    assert "and client-a, bluebird" in (run.out / "tasks/10.md").read_text()
    review = json.loads(report.read_text())["files"][0]["review"]
    assert review["codename"] == ["bluebird"]
    assert review["alias-name-remains"] == ["Acme Corp"]  # split by markup
    assert review["email"] == ["bob@example.test"]
    assert review["ipv4"] == ["5.2.1.118"]  # a build number: asked, not refused
    items[0]["fields"]["System.Title"] = "Fails on lab-7"
    assert run(items, "--policy", policy, "--overwrite") == 3


def test_policy_field_list_applies_to_requirements(run, tmp_path):
    (tmp_path / "p.yaml").write_text(
        "version: 1\nfields: [System.Title]\ndisclosure: {fallback: open}\n"
    )
    run(d.family(), "--policy", tmp_path / "p.yaml")
    text = (run.out / "spec/requirements/20.md").read_text()
    assert "must see" not in text and "- Description: not allowed by the policy." in text


def test_unreadable_and_remote_links_make_it_incomplete(run):
    remote = {"rel": "System.LinkTypes.Remote.Related", "url": f"{d.URL}2/_apis/wit/workItems/20"}
    hyperlink = {"rel": "Hyperlink", "url": "https://example.test/20"}
    run([d.bug([d.link(d.AFFECTS, 77)])], omitted=[77])
    assert "no requirement can be shown" in (run.out / "tasks/10.md").read_text()
    run([d.bug([remote, hyperlink]), d.requirement()], "--overwrite")
    assert files(run.out) == {"tasks/10.md"}
    assert "completeness: incomplete" in (run.out / "tasks/10.md").read_text()


def test_fields_that_name_people_or_comments_are_refused(run, capsys):
    for name in ("System.AssignedTo", "system.history"):
        with pytest.raises(SystemExit) as stop:
            run([d.bug()], "--bug-field", f"evidence={name}")
        assert stop.value.code == 2
    other = {**d.bug(), "id": 12}
    for value in ({"displayName": "Jane Doe", "uniqueName": "x"}, "Jane Doe <T\\jane>", ["Jane"]):
        items = [d.bug(Custom__Who=value), other]
        assert run(items, "--bug-field", "evidence=Custom.Who", ids=("10", "12")) == 3
        assert files(run.out) == {"tasks/12.md"}
    report = "Crash when opening <C:\\temp\\x.log>"  # looks like "Name <DOMAIN\\user>"
    assert run([d.bug(Microsoft__VSTS__TCM__ReproSteps=report)]) == 0
    assert "Jane" not in capsys.readouterr().err


def test_title_of_a_hidden_item_typed_into_the_text(run, policy):
    text = f'<p><a href="{WI}">Bug 900</a>: Secret client\n crash. Again: secret CLIENT crash</p>'
    hidden = d.item(900, "Bug", "Secret client crash", Custom__Disclosure="Restricted")
    items = [
        d.bug(
            [d.link(d.RELATED, 900), d.link(d.AFFECTS, 20)], Microsoft__VSTS__TCM__ReproSteps=text
        ),
        d.requirement(System__Description="<p>As in Secret client crash</p>"),
        hidden,
    ]
    report = run.path / "r.json"
    assert run(items, "--policy", policy, "--report", report) == 0
    bug = (run.out / "tasks/10.md").read_text()
    assert "client" not in bug.lower() and "#900: (title not shown)" in bug
    # A shared file does not depend on what this run knows: it is only marked.
    review = {f["id"]: f["review"] for f in json.loads(report.read_text())["files"]}
    assert "Secret client crash" in (run.out / "spec/requirements/20.md").read_text()
    assert review[20]["hidden-title"] == ["Secret client crash"]
    assert "work-item-text" in review[10]


def test_titles_hidden_for_another_reason_and_in_the_bugs_title(run):
    items = [
        d.bug(
            [d.link(d.AFFECTS, 20)],
            System__Title="Regression of queue is full, syslog info",
            Microsoft__VSTS__TCM__ReproSteps="<p>queue  is\nfull again</p>",
        ),
        d.requirement(System__Title="Queue is full", System__Description="pwd=abc12345"),
    ]
    assert run(items) == 0
    bug = (run.out / "tasks/10.md").read_text()
    assert "is full" not in bug and bug.count("(title not shown)") == 3 and "syslog info" in bug


@pytest.mark.parametrize(
    "html",
    [
        "<table><tr><td>Password:</td><td></td><td>hunter2222</td></tr></table>",
        "<table><tr><th>User<th>Password<tr><td>root<td>hunter2222</table>",
        "<p>Password:</p><ul><li>hunter2222</li></ul>",
        "Password:<br>hunter2222",
        "Password:\n- hunter2222",
        "<div>Password:</div><div>\u2022 hunter2222</div>",
        "<div>Password:</div><div>&middot;&nbsp;&nbsp; hunter2222</div>",
        "<div>Password:</div><div>1) hunter2222</div>",
        "<div>Password:</div><div><b>- hunter2222</b></div>",
        "<table><tr><td>Password<td>&ndash; hunter2222</table>",
        "Password:\n2026-05-01 hunter2222",
        "Password:\n(2026-05-01 10:00): hunter2222",
        "Password:\n12:00:01 hunter2222",
        "Password:\n10:00 hunter2222",
        "Password:\n12:00:01 : hunter2222",
        "password\n12:00:01 : hunter2222",
        "<h3>Password</h3><p>2026-05-01 : hunter2222</p>",
        "<p>Password</p><ul><li>12:00:01 : hunter2222</li></ul>",
        "Password:\n12:00:01, hunter2222",
        "Password:\n2026-05-01 | hunter2222",
        "<p>Password:</p><ul><li>12:00:01 hunter2222</li></ul>",
        "Password:\n12:00:01 - hunter2222",
        "Password:\n12:00:01hunter2222",
        "Password:\n(1) hunter2222",
        "<pre>12:00:01pwd=hunter2222</pre>",
        "<pre>2026-05-01T10:00:00Zpwd=hunter2222</pre>",
        "<div>Password:</div><div>1. hunter2222</div>",
        "<pre>time;msg\n12:00:01;pwd=hunter2222</pre>",
        "<pre>x\n2026-05-01T10:00:00Z|login|password=hunter2222</pre>",
        "<ul><li>Data:<table><tr><td>Password<td>hunter2222</table></li></ul>",
        "<ol><li><table><tr><th>User<th>Password<tr><td>root<td>hunter2222</table></ol>",
        "<p>Password:</p><ul><ul><li>hunter2222</li></ul></ul>",
        "<table><tr><td>password</td><td>hunter2222</td></tr></table>",
        "<p>pass<s>word</s>: hunter2222</p>",
    ],
)
def test_split_credentials_stop_the_file(run, html):
    assert run([d.bug(Microsoft__VSTS__TCM__ReproSteps=html)]) == 3


@pytest.mark.parametrize(
    "time",
    [
        "12:00:01.123",
        "2026-05-01 10:00",
        "2026-05-01T9:05:03Z",
        "12:00:01,",
        "12:00:01|INFO|",
        "[2026-05-01 10:00:00,123]",
    ],
)
def test_a_log_after_the_word_password_is_not_a_secret(run, time):
    html = f"<p>login shows Password:</p><p>{time} login failed</p>"
    assert run([d.bug(Microsoft__VSTS__TCM__ReproSteps=html)]) == 0


@pytest.mark.parametrize(
    ("value", "code"), [("${DB_PASS1}", 0), ("********1", 0), ("${DB_PASS:-hunter2secret}", 3)]
)
def test_a_placeholder_is_no_secret_but_its_default_is(run, value, code):
    html = f"<p>Set password={value} in the file.</p>"
    assert run([d.bug(Microsoft__VSTS__TCM__ReproSteps=html)]) == code


def test_names_split_by_a_line_break_are_marked(run, policy):
    hidden = d.item(900, "Bug", "Secret client crash", Custom__Disclosure="Restricted")
    text = "at Acme<br>Corp, see Secret <b>client</b><br>crash"
    items = [d.bug([d.link(d.RELATED, 900)], Microsoft__VSTS__TCM__ReproSteps=text), hidden]
    report = run.path / "r.json"
    assert run(items, "--policy", policy, "--report", report) == 0
    review = json.loads(report.read_text())["files"][0]["review"]
    assert review["alias-name-remains"] == ["Acme Corp"]
    assert review["hidden-title"] == ["Secret client crash"]


def test_shared_file_is_marked_when_a_rule_refused_the_other_item(run):
    items = [
        d.bug([d.link(d.AFFECTS, 20), d.link(d.AFFECTS, 21)]),
        d.requirement(System__Description="<p>As in Secret client crash</p>"),
        d.item(21, "Requirement", "Secret client crash", System__Description="pwd=abc12345"),
    ]
    report = run.path / "r.json"
    assert run(items, "--report", report) == 0
    review = {f["id"]: f["review"] for f in json.loads(report.read_text())["files"]}
    assert review[20]["hidden-title"] == ["Secret client crash"]


def test_a_log_in_a_list_after_the_word_password_is_not_a_secret(run):
    html = "<p>Password:</p><ul><li>12:00:01 login failed</li></ul>"
    assert run([d.bug(Microsoft__VSTS__TCM__ReproSteps=html)]) == 0


def test_a_policy_rule_sees_the_start_of_a_line(run, tmp_path):
    (tmp_path / "p.yaml").write_text(
        "version: 1\ndisclosure: {fallback: open}\n"
        "scanner: {hard: [{id: contract, pattern: '[0-9]{4}-[0-9]{2}-[0-9]{4}'}]}\n"
    )
    items = [d.bug(Microsoft__VSTS__TCM__ReproSteps="Contract:\n2024-10-1234 fails")]
    assert run(items, "--policy", tmp_path / "p.yaml") == 3


def test_scope_types_name_spec_types_only(run, tmp_path):
    (tmp_path / "p.yaml").write_text(
        "version: 1\nscope: {types: [Requirement]}\ndisclosure: {fallback: open}\n"
    )
    items = [d.bug([d.link(d.RELATED, 60)]), d.item(60, "Task", "T")]
    assert run(items, "--policy", tmp_path / "p.yaml") == 0
    assert "completeness: complete" in (run.out / "tasks/10.md").read_text()


def test_a_shared_file_is_the_same_for_every_bug(run):
    chain = [
        d.item(n, "Requirement", f"Level {n}", [d.link(d.PARENT, n + 1)] if n < 109 else [])
        for n in range(100, 110)
    ]
    snapshots = []
    for start in (100, 104):
        seen = {i["id"]: i for i in [d.bug([d.link(d.AFFECTS, start)]), *chain]}
        got, omitted = walk([10], lambda ids, seen=seen: [seen[i] for i in ids])
        assert run(got, "--overwrite", omitted=omitted) == 0
        snapshots.append((run.out / "spec/requirements/105.md").read_text())
    assert snapshots[0] == snapshots[1] and "not shown" not in snapshots[0]


# -- files --------------------------------------------------------------------------------


def test_same_text_leaves_the_file_alone(run, capsys):
    run(d.family())
    path = run.out / "tasks/10.md"
    before = path.read_text()
    items = d.family()
    items[0]["fields"]["System.Rev"] = 15
    items[0]["fields"]["System.State"] = "Resolved"
    assert run(items) == 0
    assert path.read_text() == before
    assert "unchanged: tasks/10.md" in capsys.readouterr().out


def test_line_breaks_of_windows_do_not_change_a_file(run):
    items = [d.bug(Microsoft__VSTS__TCM__ReproSteps="<p>x</p><pre>a\r\nb\rc&#13;\nd</pre>")]
    assert run(items) == run(items) == 0


def test_a_field_that_no_bug_has_is_named(run, capsys):
    run([d.bug()], "--bug-field", "evidence=Custom.Typo")
    assert "no requested Bug has a value in Custom.Typo" in capsys.readouterr().err


def test_changed_text_needs_overwrite_and_nothing_else_is_written(run):
    run([d.bug()])
    before = (run.out / "tasks/10.md").read_text()
    items = d.family()
    items[0]["fields"]["System.Title"] = "New title"
    assert run(items) == 2
    assert files(run.out) == {"tasks/10.md"}
    assert (run.out / "tasks/10.md").read_text() == before
    assert run(items, "--overwrite") == 0
    assert "New title" in (run.out / "tasks/10.md").read_text()


def test_a_file_of_somebody_else_is_never_replaced(run):
    path = run.out / "tasks/10.md"
    path.parent.mkdir(parents=True)
    path.write_text("my notes\n")
    assert run([d.bug()], "--overwrite") == 2
    assert path.read_text() == "my notes\n"


def test_private_outputs_stay_out_of_the_bundle(run, capsys):
    with pytest.raises(SystemExit) as stop:
        run([d.bug()], "--report", run.out / "r.json")
    assert stop.value.code == 2 and "private" in capsys.readouterr().err


def test_private_inputs_stay_out_of_the_bundle(run, policy):
    d.snapshot(run.path / "in.json", [d.bug()])
    base = ["10", "--out", str(run.path)]
    for extra in (
        ["--snapshot", str(run.path / "in.json")],
        ["--ado-url", "x", "--policy", policy],
    ):
        with pytest.raises(SystemExit) as stop:
            main([*base, *map(str, extra)])
        assert stop.value.code == 2


def test_links_in_the_bundle_are_not_followed(run):
    elsewhere = run.path / "else"
    elsewhere.mkdir()
    run.out.mkdir()
    (run.out / "tasks").symlink_to(elsewhere)
    with pytest.raises(SystemExit):
        run([d.bug()], "--report", elsewhere / "r.json")
    (run.out / "tasks").unlink()
    (run.out / "tasks").mkdir()
    (run.out / "tasks/10.md").symlink_to(elsewhere / "10.md")
    assert run([d.bug()], "--overwrite") == 2
    assert not list(elsewhere.iterdir())


def test_nothing_is_written_when_a_part_cannot_be(run):
    with pytest.raises(SystemExit):
        run(d.family(), "--report", run.path / "work/r.json")
    assert not run.out.exists()
    run.out.mkdir()
    (run.out / "spec").write_text("mine")
    with pytest.raises(SystemExit):
        run(d.family())
    assert files(run.out) == {"spec"}


def test_an_earlier_report_is_replaced_but_no_other_file(run):
    report = run.path / "r.json"
    assert run([d.bug()], "--report", report) == run([d.bug()], "--report", report) == 0
    report.write_text("{}")
    with pytest.raises(SystemExit):
        run([d.bug()], "--report", report)


def test_notes_with_an_id_are_not_ours(run):
    path = run.out / "tasks/10.md"
    path.parent.mkdir(parents=True)
    path.write_text("---\nid: 10\ntemplate: my-notes\n---\nx\n")
    assert run([d.bug()], "--overwrite") == 2


@pytest.mark.parametrize(
    "extra", [("--bug-field", "nope=X"), ("--section-label", "expected=steps"), ("--ado-url", "x")]
)
def test_wrong_options(run, extra):
    with pytest.raises(SystemExit) as stop:
        run([d.bug()], *extra)
    assert stop.value.code == 2


# -- ADO ------------------------------------------------------------------------------------


class Client:
    def __init__(self, items):
        self.items = {i["id"]: i for i in items}
        self.calls: list[list[int]] = []

    def get_work_items_batch(self, request):
        self.calls.append(list(request.ids))
        assert request.expand == "Relations" and request.error_policy == "Omit"
        return [
            SimpleNamespace(
                id=i,
                rev=9,
                fields={k: v for k, v in self.items[i]["fields"].items() if k != "System.Rev"},
                relations=[SimpleNamespace(**r) for r in self.items[i]["relations"]] or None,
            )
            if i in self.items
            else None
            for i in request.ids
        ]


def test_fetch_walks_links_once_and_then_only_up(monkeypatch):
    pytest.importorskip("azure.devops")
    items = d.family()
    items[1]["relations"] = [d.link(d.RELATED, 60)]  # beyond the walk
    items[4]["relations"].append(d.link("System.LinkTypes.Hierarchy-Forward", 61))
    client = Client(items)
    got = fetch(client, [10], d.URL)
    assert client.calls == [[10], [20, 11], [30], [40], [50]]
    assert [i["id"] for i in got.items] == [10, 20, 11, 30, 40, 50]
    assert got.omitted == []
    # ADO gives the revision beside the fields.
    assert {i["fields"]["System.Rev"] for i in got.items} == {9}


def test_missing_extra_is_named(run, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "requests_kerberos", None)
    with pytest.raises(SystemExit) as stop:
        main(["10", "--out", str(run.out), "--ado-url", d.URL])
    assert stop.value.code == 2 and "ado-context]" in capsys.readouterr().err


def test_ado_failure_is_exit_1_and_writes_nothing(run, monkeypatch, capsys):
    from contextlib import contextmanager

    from workflow_automations.ado_context import fetch as module

    # Imports the real certifi, so it has to come before the stand-in.
    pytest.importorskip("azure.devops.v7_0.work_item_tracking.models")
    for name in ("requests_kerberos", "certifi"):
        monkeypatch.setitem(sys.modules, name, SimpleNamespace())

    @contextmanager
    def broken(url, cert_dir):
        raise ConnectionError("refused")
        yield

    monkeypatch.setattr(module, "connected", broken)
    assert main(["10", "--out", str(run.out), "--ado-url", d.URL]) == 1
    assert "cannot read ADO: ConnectionError" in capsys.readouterr().err
    assert not run.out.exists()
