"""Underdog has no API, so its numbers are typed in here. The dashboard reads them from underdog.json.

  python underdog.py balance 125.40                                        what the app shows right now
  python underdog.py add "Allen over 1.5 TDs + Cook over 70" --stake 10 --pays 60
  python underdog.py settle 3 60                                           entry 3 paid $60 in total
  python underdog.py settle 3 0                                            entry 3 lost (the stake back = refund)
  python underdog.py remove 3                                              undo a mistake
  python underdog.py list

add and settle take --at 2026-12-26T19:30 (Pacific) for something that happened earlier.
Entries placed or settled after the last typed balance move the balance by themselves.
"""
import argparse
from datetime import datetime
import json
import math
import os
from pathlib import Path
import time

FILE = "underdog.json"           # private: listed in .gitignore, this repo is public


def load(folder):
    p = Path(folder) / FILE
    if not p.exists():
        return {"balance": None, "entries": [], "past": []}
    return json.loads(p.read_text(encoding="utf-8"))


def save(folder, d):
    p = Path(folder) / FILE
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
    os.replace(tmp, p)           # the collector never sees a half-written file


def cash(d):
    """The last typed balance, less stakes placed since, plus payouts since. None until a balance is typed."""
    b = d["balance"]
    if not b:
        return None
    placed = sum(e["stake"] for e in d["entries"] if e["placed"] > b["at"])
    paid = sum(e["paid"] for e in d["entries"] if e["settled"] and e["settled"] > b["at"])
    return round(b["amount"] - placed + paid, 2)


def dollars(s):
    x = float(s.replace("$", "").replace(",", ""))
    if not math.isfinite(x) or x < 0:
        raise argparse.ArgumentTypeError("must be zero or more")
    return round(x, 2)


def find(d, n):
    for e in d["entries"]:
        if e["id"] == n:
            return e
    raise SystemExit(f"No entry {n}. Run: python underdog.py list")


def main(argv=None, folder=Path(__file__).resolve().parent):
    from dashboard_collector import PT, money

    def when(s):
        return datetime.fromisoformat(s).replace(tzinfo=PT).timestamp()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("balance")
    p.add_argument("amount", type=dollars)
    p = sub.add_parser("add")
    p.add_argument("picks")
    p.add_argument("--stake", type=dollars, required=True)
    p.add_argument("--pays", type=dollars, required=True, help="total payout if it wins, stake included")
    p.add_argument("--at", type=when)
    p = sub.add_parser("settle")
    p.add_argument("id", type=int)
    p.add_argument("paid", type=dollars, help="total paid back: 0 = lost")
    p.add_argument("--at", type=when)
    p = sub.add_parser("remove")
    p.add_argument("id", type=int)
    sub.add_parser("list")
    a = ap.parse_args(argv)

    d, now = load(folder), time.time()
    at = getattr(a, "at", None) or now
    if at > now:
        raise SystemExit("--at is in the future")
    if a.cmd == "balance":
        d["balance"] = {"amount": a.amount, "at": now}
    elif a.cmd == "add":
        d["entries"].append({"id": max((e["id"] for e in d["entries"]), default=0) + 1, "picks": a.picks,
                             "stake": a.stake, "pays": a.pays, "placed": at, "settled": None, "paid": None})
    elif a.cmd == "settle":
        e = find(d, a.id)
        if at < e["placed"]:
            raise SystemExit("It can't settle before it was placed. Check --at.")
        covered = [x for x in d["past"] if at <= x["at"]]
        if covered:
            raise SystemExit(f"That result is already inside the {money(covered[0]['amount'])} of earlier profit.")
        e.update(settled=at, paid=a.paid)
    elif a.cmd == "remove":
        d["entries"].remove(find(d, a.id))
    if a.cmd != "list":
        save(folder, d)

    c = cash(d)
    print("Balance:", "not entered yet" if c is None else money(c))
    for e in d["entries"]:
        state = f"open, pays {money(e['pays'])}" if not e["settled"] else f"paid {money(e['paid'])}"
        print(f"{e['id']:>4}  {datetime.fromtimestamp(e['placed'], PT):%b %d}  {money(e['stake'])}  {state}  {e['picks']}")


if __name__ == "__main__":
    main()
