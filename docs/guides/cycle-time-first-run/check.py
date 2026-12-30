"""Pick about 50 work items and reviews to compare by hand with ADO and Gerrit.

    python work/check.py           writes work/check.tsv
    python work/check.py --score   counts your answers

The guide is ../cycle-time-first-run.md, step 7. Awkward cases come first: links go wrong there.
"""

import argparse
import csv
import json
import random
import sys
from collections import Counter
from pathlib import Path

INPUT = Path("work/input.json")
TABLE = Path("work/check.tsv")
ITEMS, REVIEWS, EACH = 35, 15, 4  # work items, reviews, and at most this many per awkward case
COLUMNS = ["kind", "number", "case", "the tool says", "right (y/n)", "what is wrong"]


def last(change):
    """How the review ended: merged, abandoned or open, and when."""
    ends = {"merged": "merged", "abandoned": "abandoned", "restored": "open"}
    found = ("open", "")
    for event in change["events"]:
        if event["kind"] in ends:
            found = (ends[event["kind"]], event["at"][:16])
    return found


def item_case(item, topics):
    """The first awkward case that fits a closed work item, else ``plain``."""
    states = [s["state"] for s in item["states"]]
    changes = [c for t in topics for c in t["changes"]]
    ends = [last(c)[0] for c in changes]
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


def describe(change, short=False):
    state, at = last(change)
    return f"{change['number']} {state}" + ("" if short else f" {at}")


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


def sample(data):
    chance = random.Random(1)  # the same input gives the same sample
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
            f"closed {item['states'][-1]['at'][:16]}; reviews: "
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


def score():
    """Counts only, without a number or a word that you typed."""
    with TABLE.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file, delimiter="\t"))
    counts = {}
    for row in rows:
        answer = (row["right (y/n)"] or "").strip().lower()[:1]
        key = (row["kind"], row["case"])
        counts.setdefault(key, Counter())[answer if answer in ("y", "n") else "open"] += 1
    total = sum(counts.values(), Counter())
    print("right  wrong  not checked")
    for (kind, case), found in [*counts.items(), (("all", ""), total)]:
        print(f"{found['y']:5}  {found['n']:5}  {found['open']:11}  {kind}: {case}".rstrip(": "))
    return 1 if total["n"] or total["open"] else 0


def main():
    parser = argparse.ArgumentParser(
        description="Pick items to check by hand."
    )
    parser.add_argument("--score", action="store_true", help="count the answers in work/check.tsv")
    if parser.parse_args().score:
        return score()
    if TABLE.exists():
        print(f"{TABLE} exists; move it away to start again", file=sys.stderr)
        return 1
    rows = sample(json.loads(INPUT.read_text(encoding="utf-8")))
    with TABLE.open("w", encoding="utf-8", newline="") as file:
        out = csv.writer(file, delimiter="\t", lineterminator="\n")
        out.writerows([COLUMNS, *([*row, "", ""] for row in rows)])
    print(f"wrote {len(rows)} rows to {TABLE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
