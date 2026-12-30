"""policy.yaml and alias tables (BS-003): literal YAML fixtures for every parser case."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from workflow_automations.backlog_sync.policy import PolicyError, load_policy

FULL = r"""
version: 7
scope:
  projects: [Platform]
  areas: ['Platform\IPC', 'Platform\Closed']
  types: [Feature, Requirement]
fields: [System.Title, System.Description]
disclosure:
  field: Custom.Disclosure
  defaults:
    - {area: 'Platform', tier: open}
    - {area: 'Platform\Closed', tier: restricted}
  fallback: restricted
edges:
  withhold_kinds: [affects]
  withhold_areas: ['Platform\Sec']
scanner:
  hard:
    - {id: internal-host, pattern: '\b[a-z0-9-]+\.corp\.example\b'}
  review:
    - {id: codename, pattern: '\bbluebird\b', ignore_case: true}
aliases: [aliases/clients.yaml]
"""

CLIENTS = """
table: platform-clients
version: 3
entries:
  - {name: Acme Corp, alias: client-a}
  - {name: Acme, alias: client-a-short}
"""


def write(tmp: Path, text: str, tables: dict[str, str] | None = None) -> Path:
    for rel, body in (tables or {}).items():
        (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp / rel).write_text(body, encoding="utf-8")
    path = tmp / "policy.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_full_policy_loads(tmp_path: Path) -> None:
    policy = load_policy(write(tmp_path, FULL, {"aliases/clients.yaml": CLIENTS}))
    assert policy.version == "7"
    assert (
        policy.in_scope(
            {
                "System.WorkItemType": "Requirement",
                "System.TeamProject": "Platform",
                "System.AreaPath": "Platform\\IPC\\Ports",
            }
        )
        is None
    )
    assert "area path" in policy.in_scope(
        {
            "System.WorkItemType": "Requirement",
            "System.TeamProject": "Platform",
            "System.AreaPath": "Platform\\IPCX",
        }
    )
    assert "type" in policy.in_scope({"System.WorkItemType": "Epic"})
    assert policy.default_tier("Platform\\Closed\\Drv") == "restricted"  # longest prefix
    assert policy.default_tier("Platform\\IPC") == "open"
    assert policy.default_tier("Other") == "restricted"
    assert policy.alias_versions() == ["platform-clients@3"]
    assert [r.id for r in policy.rules] == [
        "private-key",
        "credential",
        "ipv4",
        "internal-host",
        "codename",
    ]


def test_disclosure_tags_are_matched_in_any_case(tmp_path: Path) -> None:
    policy = load_policy(
        write(
            tmp_path,
            "version: 1\ndisclosure:\n  tags: {open: Disclosure:Open, restricted: x:Closed}\n",
        )
    )
    assert policy.tag_tiers("team-a; DISCLOSURE:OPEN") == ["open"]
    assert policy.tag_tiers(" x:closed ;disclosure:open") == ["open", "restricted"]
    assert policy.tag_tiers("disclosure:opener; x") == []
    assert policy.tag_tiers(None) == []
    untagged = load_policy(write(tmp_path, "version: 1\n"))
    assert untagged.disclosure_tags is None
    assert untagged.tag_tiers("disclosure:open") == []


def test_aliases_match_whole_words_longest_first_any_case(tmp_path: Path) -> None:
    policy = load_policy(write(tmp_path, FULL, {"aliases/clients.yaml": CLIENTS}))
    text, used = policy.substitute("ACME CORP and Acme, not Acmeville or acme_x")
    assert text == "client-a and client-a-short, not Acmeville or acme_x"
    assert used == ["client-a", "client-a-short"]


@pytest.mark.parametrize(
    "text",
    [
        '{"password": "abc12345"}',
        "{'pwd': 'abc12345'}",
        r"log: {\"password\": \"abc12345\"}",
        '"userPassword":"abc12345"',
        "DB_PASSWORD=abc12345",
        '"access_token" : "abc12345"',
        "client_secret=abc12345",
        "token=0123456789abcdef0123",
        '"token": "0123456789abcdef0123"',
        "Authorization: Bearer abcdef0123456789abcdef",
        "Authorization: Basic YnVpbGRlcjpodW50ZXI=",
        "curl -H 'Bearer: x' bearer abcdef0123456789abcdef",
        "git clone https://builder:hunter@git.example.com/x",
        "redis://:s3cret9@db.example.com",
        "CI_TOKEN=0123456789abcdef0123",
        "password=${DB_PASS:-hunter2secret}",
        'password="${PW:=Tr0ub4dor}"',
        "api_key: ${KEY:-abc123def456}",
        "password: ***Hunter2secret***",
        "password=${X}hunter2",
        "password=${X}.hunter2",
        "DB_SECRET=0123456789abcdef0123",
        "It used token=0123456789abcdef0123.",
        "AWS_SECRET_ACCESS_KEY=abc12345abc12345",
        "sessionToken: abc12345",
        "tool --password abc12345",
        "ghp_" + "a1" * 18,
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2ln",
    ],
)
def test_the_credential_rule_knows_the_common_shapes(tmp_path: Path, text: str) -> None:
    rules = {r.id: r for r in load_policy(write(tmp_path, "version: 1\n")).rules}
    assert rules["credential"].matches(text)


@pytest.mark.parametrize(
    "text",
    [
        '"password": "secret"',  # no digit: usually a placeholder or a word
        '"password": ""',
        "token = 0x1f",
        "tokens: 0123456789abcdef0123",
        "the secret: see chapter 12 of the guide",
        "the bearer of this ticket",
        "https://git.example.com:8080/a@b",
        "ssh://git@git.example.com:29418/x",
        "https://user:${PASSWORD}@git.example.com",
        "https://user:***@host.example.com",
        "https://user:password@host.example.com",
        "https://git.example.com:8080?owner=a@b.example",
        "http://localhost:8080,mail:dev@b.example",
        "cwd=/home/build01",
        '"pwd": "/home/build01"',
        "PWD=/home/build01",
        "binder: token=0xffff888012345678",
        "Token: 7a3f0c12-1111-2222-3333-444455556666",
        "page_token=0123456789abcdef",
        "token = CancellationToken::source_1",
        "password=${DB_PASS1}",
        "`password=${DB_PASS1}`",
        "Use password=${DB_PASS1}.",
        r"password=${DB\_PASS1}",
        r"{\"password\": \"${DB_PASS1}\"}",
        "password: ********1.",
        "password: ********1",
        "Authorization: Bearer authentication",
        "token = lexer.next_token(line2)",
        "secret: /run/secrets/tls-key-v2",
        "secret: my-app-tls-secret-v1",
        "EPS bearer establishment-procedure-24.301",
    ],
)
def test_near_misses_of_the_credential_rule(tmp_path: Path, text: str) -> None:
    rules = {r.id: r for r in load_policy(write(tmp_path, "version: 1\n")).rules}
    assert not rules["credential"].matches(text)


def test_the_credential_rule_stays_fast_on_long_words(tmp_path: Path) -> None:
    rules = {r.id: r for r in load_policy(write(tmp_path, "version: 1\n")).rules}
    start = time.perf_counter()
    for text in (
        "password=",
        "token=",
        "x?a=b&token=",
        "a://",
        "eyJ",
        '"pwd"',
        "token=1",
        "token=1/",
        "password=${",
        "password=*",
    ):
        assert not rules["credential"].matches(text * 10_000 + "(")
    assert not rules["credential"].matches("eyJaaaaaaaaaa-" * 10_000)
    assert time.perf_counter() - start < 5


def test_builtin_hard_rules_and_their_near_misses(tmp_path: Path) -> None:
    policy = load_policy(write(tmp_path, "version: 1\n"))
    hard = {r.id: r for r in policy.rules}
    assert hard["ipv4"].matches("reach 10.20.30.40 now")
    assert not hard["ipv4"].matches("version 1.2.3 or 1.2.3.4.5 or 300.1.1.1")
    assert hard["credential"].matches("password: hunter22")
    assert not hard["credential"].matches("access token: the kernel issues one")
    assert hard["private-key"].matches("-----BEGIN RSA PRIVATE KEY-----")


@pytest.mark.parametrize(
    ("text", "tables", "message"),
    [
        ("scope: {}\n", {}, "missing key(s) version"),
        ("version: 1\nversion: 2\n", {}, "appears twice"),
        ("version: 1\nextra: 1\n", {}, "unknown key(s) extra"),
        ("version: true\n", {}, "version must be"),
        ("version: 1\nscope: {areas: []}\n", {}, "empty list"),
        ("version: 1\nscope: {types: [Task]}\n", {}, "not a spec type"),
        ("version: 1\ndisclosure: {fallback: secret}\n", {}, "open or restricted"),
        (
            "version: 1\ndisclosure: {tags: {open: o, restricted: r, secret: s}}\n",
            {},
            "unknown key(s) secret",
        ),
        ("version: 1\ndisclosure: {tags: {open: o}}\n", {}, "missing key(s) restricted"),
        ("version: 1\ndisclosure: {tags: {open: '', restricted: r}}\n", {}, "non-empty tag"),
        ("version: 1\ndisclosure: {tags: {open: ' ', restricted: r}}\n", {}, "non-empty tag"),
        ("version: 1\ndisclosure: {tags: {open: 3, restricted: r}}\n", {}, "non-empty tag"),
        ("version: 1\ndisclosure: {tags: {open: 'a;b', restricted: r}}\n", {}, "contain ';'"),
        ("version: 1\ndisclosure: {tags: {open: X, restricted: x}}\n", {}, "the same tag"),
        ("version: 1\ndisclosure: {tags: [open]}\n", {}, "expected a mapping"),
        (
            "version: 1\ndisclosure:\n  defaults:\n    - {area: A, tier: open}\n"
            "    - {area: A, tier: restricted}\n",
            {},
            "listed twice",
        ),
        ("version: 1\nedges: {withhold_kinds: [likes]}\n", {}, "unknown kind"),
        ("version: 1\nscanner: {hard: [{id: x, pattern: '('}]}\n", {}, "bad pattern"),
        ("version: 1\nscanner: {review: [{id: x, pattern: 'a*'}]}\n", {}, "empty string"),
        ("version: 1\nscanner: {review: [{id: ipv4, pattern: 'x'}]}\n", {}, "used twice"),
        ("version: 1\nscanner: {review: [{id: Bad, pattern: 'x'}]}\n", {}, "lowercase"),
        ("version: 1\naliases: [missing.yaml]\n", {}, "cannot read"),
        (
            "version: 1\naliases: [a.yaml, b.yaml]\n",
            {
                "a.yaml": "table: t1\nversion: 1\nentries: [{name: Acme, alias: client-a}]\n",
                "b.yaml": "table: t2\nversion: 1\nentries: [{name: ACME, alias: client-b}]\n",
            },
            "is in t1 and t2",
        ),
        (
            "version: 1\naliases: [a.yaml]\n",
            {"a.yaml": "table: t1\nversion: 1\nentries: [{name: client-b, alias: client-b}]\n"},
            "itself an alias-table name",
        ),
        (
            "version: 1\naliases: [a.yaml]\n",
            {
                "a.yaml": "table: t1\nversion: 1\nentries:\n"
                "  - {name: Acme, alias: client-a}\n  - {name: Bolt, alias: client-a}\n"
            },
            "stands for two names",
        ),
        (
            "version: 1\naliases: [a.yaml]\n",
            {"a.yaml": "table: t1\nentries: []\n"},
            "missing key(s) version",
        ),
    ],
)
def test_bad_policies_are_refused(
    tmp_path: Path, text: str, tables: dict[str, str], message: str
) -> None:
    with pytest.raises(PolicyError, match=message.replace("(", r"\(").replace(")", r"\)")):
        load_policy(write(tmp_path, text, tables))
