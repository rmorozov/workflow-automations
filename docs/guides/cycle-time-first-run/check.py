"""Pick about 50 work items and reviews to compare by hand with ADO and Gerrit.

    python work/check.py           writes work/check.tsv
    python work/check.py --score   counts your answers
    python work/check.py --seed 2  picks others, for a second check

The guide is ../cycle-time-first-run.md, step 7. Awkward cases come first: links go wrong there.
"""

import argparse
import csv
import io
import json
import random
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

INPUT = Path("work/input.json")
TABLE = Path("work/check.tsv")
ITEMS, REVIEWS, EACH = 35, 15, 2  # work items, reviews, and at most this many per awkward case
AWKWARD = [
    "no review",
    "closed while a review was open",
    "several topics",
    "several branches",
    "a review was abandoned",
    "no CI run",
    "closed more than once",
    "never Active, or code before it",
    "no work item",
    "several work items",
]
COLUMNS = ["kind", "number", "case", "the tool says", "right (y/n)", "what is wrong"]


def local(at):
    """In this machine's time zone, as the ADO and Gerrit pages show it."""
    return datetime.fromisoformat(at).astimezone().strftime("%Y-%m-%d %H:%M")


def last(change, until="9"):
    """How the review ended, at the latest at ``until``: merged, abandoned or open, and when."""
    ends = {"merged": "merged", "abandoned": "abandoned", "restored": "open"}
    found = ("open", "")
    for event in change["events"]:
        if event["kind"] in ends and event["at"] <= until:
            found = (ends[event["kind"]], event["at"])
    return found


def item_case(item, topics):
    """The first awkward case that fits a closed work item, else ``plain``."""
    states = [s["state"] for s in item["states"]]
    changes = [c for t in topics for c in t["changes"]]
    ends = [last(c, item["states"][-1]["at"])[0] for c in changes]
    active = next((s["at"] for s in item["states"] if s["state"] == "Active"), "")
    first = min((e["at"] for c in changes for e in c["events"]), default="")
    cases = {
        "no review": not changes,
        "closed while a review was open": "open" in ends,
        "several topics": len(topics) > 1,
        "several branches": len({(c["repo"], c["branch"]) for c in changes})
        > len({c["repo"] for c in changes}),
        "a review was abandoned": "abandoned" in ends,
        "no CI run": not any(t["builds"] for t in topics),
        "closed more than once": states.count("Closed") > 1,
        "never Active, or code before it": bool(first) and (not active or first < active),
    }
    return next((name for name, fits in cases.items() if fits), "plain")


def describe(change):
    state, at = last(change)
    return f"{change['number']} {state}" + (f" {local(at)}" if at else "")


def pick(rows, total, chance):
    """At most EACH of every awkward case, then plain ones, then whatever is left."""
    chance.shuffle(rows)
    seen, chosen, rest = Counter(), [], []
    for row in rows:
        if row[2] != "plain" and seen[row[2]] < EACH:
            seen[row[2]] += 1
            chosen.append(row)
        else:
            rest.append(row)
    rest.sort(key=lambda row: row[2] != "plain")
    return sorted((chosen + rest)[:total], key=lambda row: (row[2] == "plain", row[2]))


def sample(data, seed):
    chance = random.Random(seed)  # the same input and seed give the same sample
    code = [t for t in data["topics"] if t.get("role", "code") == "code"]
    of_item = {}
    for topic in code:
        for number in topic["wi_ids"]:
            of_item.setdefault(number, []).append(topic)
    items = []
    for item in data["work_items"]:
        if item["type"] not in ("Task", "Bug") or item["states"][-1]["state"] != "Closed":
            continue
        topics = of_item.get(item["id"], [])
        changes = [c for t in topics for c in t["changes"]]
        says = (
            f"closed {local(item['states'][-1]['at'])}; reviews: "
            + (", ".join(describe(c) for c in changes) or "none")
            + f"; {sum(len(t['builds']) for t in topics)} CI runs"
        )
        items.append(["work item", item["id"], item_case(item, topics), says])
    reviews = []
    for topic in code:
        for change in topic["changes"]:
            if last(change)[0] == "merged":
                numbers = topic["wi_ids"]
                case = "no work item" if not numbers else "plain"
                case = "several work items" if len(numbers) > 1 else case
                says = "work items: " + (", ".join(map(str, numbers)) or "none")
                reviews.append(["review", change["number"], case, says])
    return pick(items, ITEMS, chance) + pick(reviews, REVIEWS, chance)


def read_table():
    """The rows, however the spreadsheet program saved them; None when it isn't our table."""
    raw = TABLE.read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", errors="replace")
    rows = list(csv.DictReader(io.StringIO(text, newline=""), delimiter="\t"))
    return rows if rows and set(COLUMNS[:5]) <= set(rows[0]) else None


def score():
    """Counts only: nothing that was typed into the table is printed."""
    rows = read_table()
    if rows is None:
        print(f"{TABLE} has no tab-separated columns {', '.join(COLUMNS[:5])}", file=sys.stderr)
        return 2
    answers = {"y": "y", "yes": "y", "n": "n", "no": "n"}
    counts = {}
    for row in rows:
        answer = answers.get((row[COLUMNS[4]] or "").strip().lower(), "open")
        known = row["kind"] in ("work item", "review") and row["case"] in (*AWKWARD, "plain")
        key = f"{row['kind']}: {row['case']}" if known else "other rows"
        counts.setdefault(key, Counter())[answer] += 1
    total = sum(counts.values(), Counter())
    print("right  wrong  not checked")
    for key, found in [*counts.items(), ("all", total)]:
        print(f"{found['y']:5}  {found['n']:5}  {found['open']:11}  {key}")
    return 1 if total["n"] or total["open"] else 0


def main():
    parser = argparse.ArgumentParser(description="Pick items to check by hand.")
    parser.add_argument("--score", action="store_true", help="count the answers in work/check.tsv")
    parser.add_argument("--seed", type=int, default=1, help="another number picks other items")
    args = parser.parse_args()
    if args.score:
        return score()
    if TABLE.exists():
        print(f"{TABLE} exists; move it away to start again", file=sys.stderr)
        return 1
    rows = sample(json.loads(INPUT.read_text(encoding="utf-8")), args.seed)
    with TABLE.open("w", encoding="utf-8", newline="") as file:
        out = csv.writer(file, delimiter="\t", lineterminator="\n")
        out.writerows([COLUMNS, *([*row, "", ""] for row in rows)])
    print(f"wrote {len(rows)} rows to {TABLE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
