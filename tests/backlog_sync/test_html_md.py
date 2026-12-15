"""HTML fields to markdown field sections with a verified fidelity status (BS-002)."""

from __future__ import annotations

import pytest

from workflow_automations.backlog_sync.html_md import (
    convert_html,
    convert_steps,
    html_to_tree,
    parse_markdown,
    sha256,
)
from workflow_automations.backlog_sync.model import parse_fields


@pytest.mark.parametrize(
    ("html", "markdown"),
    [
        ("<div>Hello <b>world</b></div>", "Hello **world**"),
        ("<p>a<br>b</p>", "a\\\nb"),
        ("<p><i>x*y</i> [z]</p>", "*x\\*y* \\[z\\]"),
        ("<ul><li>one</li><li>two<ol><li>a</li></ol></li></ul>", "- one\n- two\n  1. a"),
        ("<h2>Head</h2><pre>int f();\n  x</pre>", "## Head\n\n```\nint f();\n  x\n```"),
        ('<p><a href="https://x/y">link</a> <code>a`b</code></p>', "[link](https://x/y) ``a`b``"),
        ("1. not a list", "1\\. not a list"),
        ("<div># hash</div><div>- dash</div>", "\\# hash\n\n\\- dash"),
        ("<p><b> spaced </b>word</p>", "**spaced** word"),
        ("<ul><li>x</li></ul><ul><li>y</li></ul>", "- x\n\n<!-- -->\n\n- y"),
        ("&lt;!-- field: Description --&gt;", "\\<!-- field: Description --\\>"),
        ("", ""),
    ],
)
def test_supported_html_is_exact_and_round_trips(html: str, markdown: str) -> None:
    result = convert_html(html)
    assert result.markdown == markdown
    assert result.fidelity == "exact", result.reasons
    assert parse_markdown(markdown) == html_to_tree(html)[0]
    assert (result.source_sha256, result.published_sha256) == (sha256(html), sha256(markdown))


@pytest.mark.parametrize(
    ("html", "reason"),
    [
        ("<table><tr><td>a</td><td>b</td></tr></table>", "table"),
        ("<table><tr><td colspan=2>a</td></tr></table>", "merged table cells"),
        ('<p style="color:red">red</p>', "<p> attributes"),
        ('<span style="color:red">red</span>', "<span> attributes"),
        ("<p><u>under</u></p>", "<u>"),
        ('<p><img src="x.png"></p>', "<img>"),
        ('<a href="javascript:x(1)">x</a>', "link target"),
    ],
)
def test_constructs_outside_the_subset_are_lossy(html: str, reason: str) -> None:
    result = convert_html(html)
    assert result.fidelity == "lossy" and reason in result.reasons


def test_a_marker_like_line_never_opens_a_field() -> None:
    text = convert_html("<p>&lt;!-- field: Steps --&gt;</p>").markdown
    body = f"<!-- field: Description -->\n{text}\n"
    fields, errors = parse_fields(body)
    assert errors == [] and list(fields) == ["Description"]


def test_test_steps_become_a_lossy_numbered_list() -> None:
    xml = (
        '<steps id="0" last="3"><step id="2" type="ActionStep">'
        '<parameterizedString isformatted="true">&lt;P&gt;Fill the port&lt;/P&gt;'
        "</parameterizedString>"
        '<parameterizedString isformatted="true">&lt;P&gt;Send is rejected&lt;/P&gt;'
        "</parameterizedString><description/></step>"
        '<step id="3" type="ActionStep"><parameterizedString isformatted="true">Drain'
        '</parameterizedString><parameterizedString isformatted="true"/></step></steps>'
    )
    result = convert_steps(xml)
    assert result.markdown == "1. Fill the port\n   Expected: Send is rejected\n2. Drain"
    assert result.fidelity == "lossy"


@pytest.mark.parametrize(
    ("html", "markdown", "reason"),
    [
        (
            '<pre>Before<img src="diagram.png" alt="state machine">After</pre>',
            "```\nBefore[image: state machine]After\n```",
            "image in preformatted text",
        ),
        (
            '<pre>see <a href="https://example.test/s">spec</a></pre>',
            "```\nsee spec <https://example.test/s>\n```",
            "link in preformatted text",
        ),
        ("<pre>a<b>b</b></pre>", "```\nab\n```", "<b> in preformatted text"),
        (
            '<pre><code class="x">c</code></pre>',
            "```\nc\n```",
            "<code> attributes in preformatted text",
        ),
    ],
)
def test_markup_inside_pre_is_recorded_as_loss(html: str, markdown: str, reason: str) -> None:
    result = convert_html(html)
    assert result.markdown == markdown
    assert result.fidelity == "lossy"
    assert reason in result.reasons


def test_bare_code_inside_pre_stays_exact() -> None:
    result = convert_html("<pre><code>int f();</code></pre>")
    assert (result.fidelity, result.reasons) == ("exact", [])
