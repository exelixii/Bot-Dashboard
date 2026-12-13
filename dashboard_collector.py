#!/usr/bin/env python3
"""
dashboard_collector.py - builds data.json for the phone dashboard and pushes it to GitHub Pages.

READ-ONLY. It never places, cancels or changes an order. It only
  * reads the BTC bot's ledger (live_orders.sqlite3) and safety state,
  * reads the Kalshi mirror's state file, and asks Kalshi for your fills / balance / market results,
  * asks Novig for your balance / positions / fills,
then writes data.json (encrypted if you set a passphrase) and runs git add/commit/push on it.

  python dashboard_collector.py            build, then push
  python dashboard_collector.py --dry      build and print a summary, push nothing
  python dashboard_collector.py --no-push  build data.json, do not push
  python dashboard_collector.py --reset all        restart tracking from now (btc | mirror | novig | all)
  python dashboard_collector.py --selftest         run the built-in checks (no network, no files touched)

Settings live in dashboard_config.json next to this file (all optional, see SETUP.txt).
"""
import argparse
import base64
import importlib.util
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    PT = ZoneInfo("America/Los_Angeles")
    ET = ZoneInfo("America/New_York")
except Exception:                      # Windows without tzdata: pip install tzdata
    PT = timezone(timedelta(hours=-8))
    ET = timezone(timedelta(hours=-5))

HERE = Path(__file__).resolve().parent
DESKTOP = Path(r"C:\Users\l3van\OneDrive\Desktop")
DEFAULTS = {
    "btc_dir": str(DESKTOP / "Kalshi BTCbot"),
    "mirror_dir": str(DESKTOP / "Kalshi Mirror"),
    "novig_dir": str(DESKTOP / "Novig"),
    "repo_dir": str(HERE),
    "passphrase": "",          # empty = data.json is readable by anyone with the URL
    "push": True,
    "data_branch": "data",     # push data.json to this branch (no Pages rebuild); "" = old behaviour (commit to main)
}
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]


def load_config():
    cfg = dict(DEFAULTS)
    p = HERE / "dashboard_config.json"
    if p.exists():
        cfg.update(json.loads(p.read_text(encoding="utf-8")))
    return cfg


# ---------- time helpers --------------------------------------------------------------------

def cycle_start(now):
    """Start (epoch) of the current 3 AM Pacific day, the same cycle the BTC bot uses."""
    dt = datetime.fromtimestamp(now, PT)
    s = dt.replace(hour=3, minute=0, second=0, microsecond=0)
    if dt < s:
        s -= timedelta(days=1)
    return s.timestamp(), s.date().isoformat()


def year_start(now):
    y = datetime.fromtimestamp(now, PT).year
    return datetime(y, 1, 1, tzinfo=PT).timestamp()


def iso_ts(s):
    return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()


def ticker_close(t):
    """KXBTC15M-26DEC041445-45 -> epoch of 2026-12-04 14:45 US Eastern (the market's close)."""
    m = re.search(r"-(\d{2})([A-Z]{3})(\d{2})(\d{2})(\d{2})", t or "")
    if not m or m.group(2) not in MONTHS:
        return None
    yy, mon, dd, hh, mm = int(m.group(1)), MONTHS.index(m.group(2)) + 1, int(m.group(3)), int(m.group(4)), int(m.group(5))
    try:
        return datetime(2000 + yy, mon, dd, hh, mm, tzinfo=ET).timestamp()
    except ValueError:
        return None


def clock(ts):
    return datetime.fromtimestamp(ts, PT).strftime("%I:%M").lstrip("0")


def clock_ampm(ts):
    return datetime.fromtimestamp(ts, PT).strftime("%I:%M %p").lstrip("0")


def window_text(close_ts):
    if not close_ts:
        return ""
    return f"{clock(close_ts - 900)}\u2013{clock_ampm(close_ts)} Pacific"


def money(x):
    return f"-${abs(x):,.2f}" if x < 0 else f"${x:,.2f}"


# ---------- baseline (the "reset") ----------------------------------------------------------

def load_baseline():
    p = HERE / "dashboard_baseline.json"
    if p.exists():
        try:
            return json.loads(p.read_text())
        except ValueError:
            pass
    return {}


def save_baseline(b):
    (HERE / "dashboard_baseline.json").write_text(json.dumps(b, indent=1))


def ensure_baseline(b, now):
    for k in ("btc", "mirror", "novig"):
        if k not in b:
            b[k] = {"at": now}
    return b


# ---------- manual historical adjustments (profit from before tracking began) -------------------

def apply_adjust(out, amount):
    """Add a one-off historical amount to a bot's Year and Lifetime profit (never to Today)."""
    if not amount or not out.get("stats"):
        return out
    for k in ("ytd", "life"):
        out["stats"][k]["pnl"] = round(out["stats"][k]["pnl"] + amount, 2)
    out["_life_pnl"] = out["stats"]["life"]["pnl"]
    out["adjustment"] = round(amount, 2)
    return out


# ---------- period math ---------------------------------------------------------------------

def periods(now, base_at):
    cs, label = cycle_start(now)
    return {"today": max(cs, base_at), "ytd": max(year_start(now), base_at), "life": base_at}, label


def tally(rows, starts):
    """rows: [(closed_ts, pnl)] -> per-period pnl / wins / losses / pct."""
    out = {}
    for name, start in starts.items():
        sel = [p for t, p in rows if t >= start]
        w = sum(1 for p in sel if p > 0)
        l = sum(1 for p in sel if p < 0)
        out[name] = {"pnl": round(sum(sel), 2), "wins": w, "losses": l,
                     "pct": round(100.0 * w / (w + l), 1) if (w + l) else None}
    return out


# ---------- BTC bot -------------------------------------------------------------------------

def open_ro(path):
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        c.execute("select count(*) from sqlite_master").fetchone()
        return c, None
    except sqlite3.Error:
        tmp = Path(tempfile.mkdtemp())
        for suf in ("", "-wal", "-shm"):
            if Path(str(path) + suf).exists():
                shutil.copy2(str(path) + suf, tmp / (Path(path).name + suf))
        return sqlite3.connect(str(tmp / Path(path).name)), tmp


def position_view(side_word, cost, contracts, ticker, close_ts, auto_sell=None, title=None):
    avg = cost / contracts if contracts else 0
    payout = float(contracts)
    d = {
        "headline": f"Bought {money(cost)} at {round(avg * 100)}%",
        "bet": (f"Bitcoin {side_word} \u00b7 {window_text(close_ts)}" if ticker.startswith("KXBTC15M")
                else f"{title or ticker}: {side_word}"),
        "payout": f"Pays {money(payout)} if right ({'+' if payout - cost >= 0 else ''}{money(payout - cost)})",
        "cost": round(cost, 2), "contracts": contracts, "to_win": round(payout - cost, 2),
        "closes": close_ts, "auto_sell": auto_sell,
    }
    return d


def btc_section(cfg, base_at, now):
    d = Path(cfg["btc_dir"])
    db, tmp = open_ro(d / "live_orders.sqlite3")
    try:
        db.row_factory = sqlite3.Row
        starts, label = periods(now, base_at)
        trades = db.execute("select trade_id,ticker,side,pnl,exit_type,closed_at from live_completed_trades").fetchall()
        rows = [(iso_ts(t["closed_at"]), t["pnl"]) for t in trades]
        stats = tally(rows, starts)
        done = {t["trade_id"] for t in trades}

        recent = []
        for t in sorted(trades, key=lambda r: r["closed_at"], reverse=True):
            ts = iso_ts(t["closed_at"])
            if ts < base_at:
                break
            recent.append({"t": ts, "label": f"Bitcoin {t['side']}", "pnl": round(t["pnl"], 2),
                           "how": "sold early" if t["exit_type"] == "SOLD_EARLY" else "held to close"})
            if len(recent) >= 10:
                break

        # open positions: a filled entry buy with no completed trade, market not long closed
        buys = db.execute("select intent_id,ticker,outcome,filled_contracts from live_order_intents "
                          "where action='buy' and filled_contracts>0").fetchall()
        entries = {}
        for b in buys:
            m = re.match(r"^(.*):entry:(\d+):open", b["intent_id"])
            if not m:
                continue
            key = (m.group(1), int(m.group(2)))
            e = entries.setdefault(key, {"ticker": b["ticker"], "side": b["outcome"], "n": 0.0, "pre": f"order:{m.group(1)}:entry:{m.group(2)}:open"})
            e["n"] += b["filled_contracts"]
        open_pos = []
        for (tk, n), e in entries.items():
            if f"{tk}:entry:{n}" in done:
                continue
            close_ts = ticker_close(tk)
            if close_ts and close_ts < now - 1200:
                continue
            cost = -sum(r[0] for r in db.execute(
                "select cash_delta from live_bankroll_events where event_id like ? and event_type='BUY'", (e["pre"] + "%",)))
            sells = db.execute("select coalesce(sum(filled_contracts),0) from live_order_intents "
                               "where ticker=? and action='sell'", (tk,)).fetchone()[0]
            contracts = e["n"] - sells
            if contracts <= 0.5 or cost <= 0:
                continue
            cost *= contracts / e["n"]
            open_pos.append(position_view(e["side"], cost, int(round(contracts)), tk, close_ts))

        bank = db.execute("select starting_capital from live_bankroll").fetchone()
        events = db.execute("select coalesce(sum(cash_delta),0) from live_bankroll_events where allocation_cycle=?", (label,)).fetchone()[0]
        allowance = (bank[0] + events) if bank else None
    finally:
        db.close()
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)

    safety = {}
    try:
        safety = json.loads((d / "live_safety_state.json").read_text())
    except Exception:
        pass
    armed = bool(safety.get("armed")) and not safety.get("halted")
    return {
        "armed": armed, "halted": bool(safety.get("halted")),
        "status_text": "Armed" if armed else ("HALTED" if safety.get("halted") else "Not armed"),
        "status_reason": (safety.get("reason") or "")[:160],
        "stats": stats, "open": open_pos, "recent": recent,
        "allowance_left": round(allowance, 2) if allowance is not None else None,
        "_life_pnl": stats["life"]["pnl"], "_today_pnl": stats["today"]["pnl"],
    }


def bot_order_ids(cfg):
    p = Path(cfg["btc_dir"]) / "live_orders.sqlite3"
    db, tmp = open_ro(p)
    try:
        return {r[0] for r in db.execute("select order_id from live_order_intents where order_id is not null")}
    finally:
        db.close()
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------- external modules (signing code lives in the bots' own scripts) -----------------

def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------- Kalshi mirror -------------------------------------------------------------------

def mirror_compute(fills, bot_orders, market_of, rest, base_at, now, parse_fill, fee_estimate):
    """fills: raw Kalshi fill dicts. market_of(ticker) -> market dict or None.
    Returns (closed_rows[(ts, pnl)], open_positions, recent_closed[...])."""
    pos = {}
    for f in fills:
        e, why = parse_fill(f)
        if not e or e["order_id"] in bot_orders or e["t"] < base_at:
            continue
        fee = f.get("fee_cost")
        try:
            fee = float(fee) if fee is not None else (fee_estimate(e["price_c"], e["count"]) if e.get("taker") else 0.0)
        except (TypeError, ValueError):
            fee = 0.0
        p = pos.setdefault((e["ticker"], e["side"]), {"bq": 0, "bc": 0.0, "sq": 0, "sp": 0.0, "fee": 0.0, "last": 0})
        amt = e["price_c"] / 100.0 * e["count"]
        if e["action"] == "buy":
            p["bq"] += e["count"]
            p["bc"] += amt
        else:
            p["sq"] += e["count"]
            p["sp"] += amt
        p["fee"] += fee
        p["last"] = max(p["last"], e["t"])
    closed, opened = [], []
    for (tk, side), p in pos.items():
        net = p["bq"] - p["sq"]
        if p["bq"] == 0 or net < 0:
            continue                                  # sells of something bought before the reset
        if net == 0:
            closed.append((p["last"], p["sp"] - p["bc"] - p["fee"], tk, side))
            continue
        m = market_of(tk) or {}
        result = (m.get("result") or "").lower()
        if result in ("yes", "no"):
            payout = net if result == side else 0
            ts = iso_ts(m["close_time"]) if m.get("close_time") else (ticker_close(tk) or p["last"])
            closed.append((ts, payout + p["sp"] - p["bc"] - p["fee"], tk, side))
        else:
            avg = p["bc"] / p["bq"]
            cost = avg * net
            word = ("UP" if side == "yes" else "DOWN") if tk.startswith("KXBTC15M") else side.upper()
            auto = None
            for r in rest.values():
                if r.get("my_order_id") and r.get("ticker") == tk and r.get("key") == f"{tk}|{side}":
                    own_c = r["yes_c"] if side == "yes" else 100 - r["yes_c"]
                    q = int(r["qty"])
                    auto = {"text": f"Auto-sell {q} at {own_c}%", "profit": round(q * own_c / 100.0 - q * avg, 2)}
                    break
            opened.append(position_view(word, cost, int(net), tk, ticker_close(tk), auto, m.get("title")))
    return closed, opened


def mirror_section(cfg, base_at, now, bot_ids):
    d = Path(cfg["mirror_dir"])
    cwd = os.getcwd()
    os.chdir(d)
    try:
        km = load_module(d / "kalshi_mirror_manual.py", "km_for_dash")
        km.load_env(str(d / ".env"))
        env = os.environ.get("KALSHI_ENV", "prod").strip().lower()
        base = km.HOSTS[env]
        mine = km.Signer(os.environ["MY_KALSHI_KEY_ID"], os.environ["MY_KALSHI_KEY_PEM"])
        fills, cursor = [], None
        for _ in range(60):
            q = f"limit=200&min_ts={int(base_at)}" + (f"&cursor={cursor}" if cursor else "")
            s, data = km.api(mine, base, "GET", "/portfolio/fills", q)
            if s != 200 or not isinstance(data, dict):
                raise RuntimeError(f"Kalshi fills HTTP {s}")
            batch = data.get("fills", [])
            fills += batch
            cursor = data.get("cursor")
            if not cursor or not batch:
                break
        cache = {}

        def market_of(tk):
            if tk not in cache:
                s, data = km.api(mine, base, "GET", f"/markets/{tk}")
                cache[tk] = data.get("market") if s == 200 and isinstance(data, dict) else None
            return cache[tk]

        try:
            state = json.loads((d / "state_kalshi_prod_live.json").read_text())
        except Exception:
            state = {}
        closed, opened = mirror_compute(fills, bot_ids, market_of, state.get("rest", {}), base_at, now,
                                        lambda f: km.parse_fill(f, "buy"), km.fee_estimate)
        cash, pvalue = None, None
        s, data = km.api(mine, base, "GET", "/portfolio/balance")
        if s == 200 and isinstance(data, dict) and data.get("balance") is not None:
            cash = round(float(data["balance"]) / 100.0, 2)
            if data.get("portfolio_value") is not None:
                pvalue = round(float(data["portfolio_value"]) / 100.0, 2)
    finally:
        os.chdir(cwd)
    starts, _ = periods(now, base_at)
    stats = tally([(t, p) for t, p, _, _ in closed], starts)
    recent = [{"t": t, "label": f"{'Bitcoin ' + ('UP' if s == 'yes' else 'DOWN') if tk.startswith('KXBTC15M') else tk}",
               "pnl": round(p, 2), "how": ""} for t, p, tk, s in sorted(closed, reverse=True)[:10]]
    return {"stats": stats, "open": opened, "recent": recent, "account_cash": cash, "account_positions": pvalue,
            "_life_pnl": stats["life"]["pnl"], "_today_pnl": stats["today"]["pnl"],
            "armed": not (d / "STOP").exists(),
            "status_text": "Paused (STOP file)" if (d / "STOP").exists() else "Watching"}


# ---------- Novig ---------------------------------------------------------------------------

def novig_section(cfg, base, hist, now):
    from decimal import Decimal
    d = Path(cfg["novig_dir"])
    cwd = os.getcwd()
    os.chdir(d)
    try:
        nv = load_module(d / "novig_mirror.py", "nv_for_dash")
        nv.load_env()
        env = os.environ.get("NOVIG_ENV", "paper").strip().lower()
        host = nv.HOSTS[env]
        kid = os.environ["MY_NOVIG_KEY_ID"]
        me = nv.Signer(kid, os.environ["MY_NOVIG_KEY_PEM"])
        s, bal = nv.api(me, host, "GET", f"/v3/account/subaccounts/{kid}/balance")
        if s != 200:
            raise RuntimeError(f"Novig balance HTTP {s}")
        cash = float(Decimal(str(bal.get("balance"))))
        s, pdata = nv.api(me, host, "GET", "/v3/account/positions")
        if s != 200:
            raise RuntimeError(f"Novig positions HTTP {s}")
        positions = [p for p in pdata.get("positions", []) if p.get("qty", 0) > 0]
        s, fdata = nv.api(me, host, "GET", "/v3/portfolio/fills", "limit=10")
        fills = fdata.get("items", []) if s == 200 and isinstance(fdata, dict) else []
    finally:
        os.chdir(cwd)
    open_pos = []
    for p in positions:
        cost, qty = float(Decimal(str(p["cost"]))), int(p["qty"])
        avg = cost * 100 / qty if qty else 0           # novig: cost = qty * price * 1 cent
        payout = qty / 100.0
        open_pos.append({"headline": f"Bought {money(cost)} at {round(avg * 100)}%",
                         "bet": f"Outcome {p['outcomeId'][:8]} (Novig's API gives no team names)",
                         "payout": f"Pays {money(payout)} if right ({'+' if payout - cost >= 0 else ''}{money(payout - cost)})",
                         "cost": round(cost, 2), "contracts": qty, "to_win": round(payout - cost, 2),
                         "closes": None, "auto_sell": None})
    equity = cash + sum(p["cost"] for p in open_pos)
    base_eq = base.get("equity")
    changed = False
    if base_eq is None:
        base_eq, changed = equity, True
        base["equity"] = round(equity, 2)
    cs, _ = cycle_start(now)
    prior = [h for h in hist if h.get("t", 0) <= cs and h.get("nov_eq") is not None and h["t"] >= base["at"]]
    eq_day = prior[-1]["nov_eq"] if prior else base_eq
    recent = []
    for f in fills[:8]:
        try:
            qty, cost = int(f["qty"]), float(Decimal(str(f["cost"])))
            recent.append({"t": int(f["ts"]) / 1000.0, "label": f"Bought {qty} at {round(cost * 100 / qty * 100)}%",
                           "pnl": None, "how": f"{money(cost)}"})
        except Exception:
            pass
    zero = {"pnl": 0.0, "wins": None, "losses": None, "pct": None}
    stats = {"today": dict(zero, pnl=round(equity - eq_day, 2)), "ytd": dict(zero, pnl=round(equity - base_eq, 2)),
             "life": dict(zero, pnl=round(equity - base_eq, 2))}
    return {"stats": stats, "open": open_pos, "recent": recent, "account_cash": round(cash, 2),
            "armed": True, "status_text": "Watching", "equity": round(equity, 2), "_equity": equity,
            "pnl_note": "Novig profit = change in (cash + cost of open bets). Deposits count as profit; run --reset novig after adding money. Wins/losses are not available from Novig's API.",
            "_life_pnl": stats["life"]["pnl"], "_today_pnl": stats["today"]["pnl"]}, changed


# ---------- output --------------------------------------------------------------------------

def encrypt_payload(obj, passphrase):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    salt, iv = os.urandom(16), os.urandom(12)
    iters = 200000
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iters).derive(passphrase.encode())
    ct = AESGCM(key).encrypt(iv, json.dumps(obj, separators=(",", ":")).encode(), None)
    b = lambda x: base64.b64encode(x).decode()
    return {"v": 1, "enc": True, "iter": iters, "salt": b(salt), "iv": b(iv), "ct": b(ct)}


def prune_history(h, now):
    keep, last_hour = [], None
    for p in h:
        if now - p["t"] < 3 * 86400:
            keep.append(p)
        else:
            hr = int(p["t"] // 3600)
            if hr != last_hour:
                keep.append(p)
                last_hour = hr
    return keep[-6000:]


def git_push_data(repo, fname, branch):
    """Publish fname as the ONLY file on a single-commit branch (force-pushed).

    Uses git plumbing, so the working tree, index and main branch are never touched, and updating the
    data does not trigger a GitHub Pages rebuild (Pages only builds from main). Because each update
    replaces the branch with one fresh commit, the repo also stops growing by a commit every 5 minutes.
    """
    def run(*a, inp=None):
        return subprocess.run(["git", *a], cwd=repo, capture_output=True, text=True, timeout=90, input=inp)
    r = run("hash-object", "-w", fname)
    if r.returncode != 0:
        return "DATA PUSH FAILED (hash-object): " + (r.stderr or r.stdout).strip()[:300]
    blob = r.stdout.strip()
    r = run("mktree", inp="100644 blob %s\t%s\n" % (blob, fname))
    if r.returncode != 0:
        return "DATA PUSH FAILED (mktree): " + (r.stderr or r.stdout).strip()[:300]
    tree = r.stdout.strip()
    r = run("commit-tree", tree, "-m", "dashboard data " + datetime.now(PT).strftime("%Y-%m-%d %H:%M"))
    if r.returncode != 0:
        return "DATA PUSH FAILED (commit-tree): " + (r.stderr or r.stdout).strip()[:300]
    commit = r.stdout.strip()
    r = run("push", "--force", "origin", "%s:refs/heads/%s" % (commit, branch))
    if r.returncode != 0:
        r = run("push", "--force", "origin", "%s:refs/heads/%s" % (commit, branch))
    return "pushed to " + branch if r.returncode == 0 else "DATA PUSH FAILED: " + (r.stderr or r.stdout).strip()[:300]


def git_push(repo, files):
    def run(*a):
        return subprocess.run(["git", *a], cwd=repo, capture_output=True, text=True, timeout=90)
    run("add", *files)
    r = run("commit", "-m", "dashboard update " + datetime.now(PT).strftime("%Y-%m-%d %H:%M"))
    if r.returncode != 0 and "nothing to commit" in (r.stdout + r.stderr):
        return "nothing new"
    r = run("push")
    if r.returncode != 0:
        run("pull", "--rebase")
        r = run("push")
    return "pushed" if r.returncode == 0 else "PUSH FAILED: " + (r.stderr or r.stdout).strip()[:300]


def build(cfg, now=None):
    now = now or time.time()
    base = ensure_baseline(load_baseline(), now)
    hist_path = HERE / "dashboard_history.json"
    hist = json.loads(hist_path.read_text()) if hist_path.exists() else []
    cache_path = HERE / "dashboard_lastgood.json"
    last = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    bots, errors = {}, {}

    ids = set()
    try:
        ids = bot_order_ids(cfg)
    except Exception as e:
        errors["mirror"] = f"could not read the BTC ledger: {e}"

    jobs = {
        "btc": lambda: btc_section(cfg, base["btc"]["at"], now),
        "mirror": lambda: mirror_section(cfg, base["mirror"]["at"], now, ids) if "mirror" not in errors else (_ for _ in ()).throw(RuntimeError(errors["mirror"])),
        "novig": lambda: novig_section(cfg, base["novig"], hist, now),
    }
    for name, fn in jobs.items():
        try:
            out = fn()
            if name == "novig":
                out, changed = out
                if changed:
                    save_baseline(base)
            apply_adjust(out, (base.get("adjust") or {}).get(name, 0))
            out["ok"] = True
            bots[name] = out
            last[name] = out
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"[:300]
            errors[name] = msg
            if name in last:
                bots[name] = dict(last[name], ok=False, stale=True, error=msg)
            else:
                bots[name] = {"ok": False, "error": msg, "stats": None, "open": [], "recent": []}

    point = {"t": round(now), "btc": None, "mirror": None, "novig": None, "nov_eq": None}
    for k in ("btc", "mirror", "novig"):
        if bots[k].get("ok"):
            point[k] = bots[k]["_life_pnl"]
    if bots["novig"].get("ok"):
        point["nov_eq"] = bots["novig"]["_equity"]
    hist.append(point)
    hist = prune_history(hist, now)

    def tot(key):
        return round(sum((b.get("stats") or {}).get(key, {}).get("pnl", 0) for b in bots.values()), 2)

    def bal(name, label):
        b = bots[name]
        cash = b.get("account_cash")
        pos = b.get("account_positions") if name == "mirror" else round(sum(p["cost"] for p in b.get("open", [])), 2)
        if cash is None:
            return None
        return {"label": label, "cash": cash, "positions": pos,
                "total": round(cash + (pos or 0), 2), "stale": bool(b.get("stale"))}

    payload = {
        "generated": round(now),
        "balances": [x for x in (bal("mirror", "Kalshi"), bal("novig", "Novig")) if x],
        "baseline": {k: base[k]["at"] for k in ("btc", "mirror", "novig")},
        "total": {"today": tot("today"), "life": tot("life")},
        "bots": {k: {kk: vv for kk, vv in v.items() if not kk.startswith("_")} for k, v in bots.items()},
        "history": [[p["t"], p["btc"], p["mirror"], p["novig"]] for p in hist],
        "errors": errors,
    }
    hist_path.write_text(json.dumps(hist))
    cache_path.write_text(json.dumps({k: {kk: vv for kk, vv in v.items() if kk not in ("ok", "stale", "error")} for k, v in last.items()}))
    return payload


def write_output(cfg, payload):
    outer = {"generated": payload["generated"]}
    if cfg.get("passphrase"):
        outer.update(encrypt_payload(payload, cfg["passphrase"]))
    else:
        outer.update({"v": 1, "enc": False, "data": payload})
    out = Path(cfg["repo_dir"]) / "data.json"
    out.write_text(json.dumps(outer, separators=(",", ":")))
    return out


# ---------- self test -----------------------------------------------------------------------

def selftest():
    # time helpers
    assert abs(ticker_close("KXBTC15M-26DEC041445-45") - datetime(2026, 12, 4, 19, 45, tzinfo=timezone.utc).timestamp()) < 1
    now = datetime(2026, 12, 4, 11, 40, tzinfo=PT).timestamp()
    cs, lab = cycle_start(now)
    assert lab == "2026-12-04" and datetime.fromtimestamp(cs, PT).hour == 3
    cs2, lab2 = cycle_start(datetime(2026, 12, 4, 2, 0, tzinfo=PT).timestamp())
    assert lab2 == "2026-12-03"
    st = tally([(100, 1.0), (200, -0.5), (300, 0.25)], {"today": 150, "life": 0})
    assert st["today"]["pnl"] == -0.25 and st["today"]["wins"] == 1 and st["today"]["losses"] == 1
    assert st["life"]["pct"] == 66.7
    # mirror maths with fake fills
    from decimal import Decimal, ROUND_HALF_UP

    def pf(f):
        side = f["side"]
        return {"order_id": f["order_id"], "ticker": f["ticker"], "side": side, "action": f["action"],
                "price_c": f["p"], "count": f["n"], "t": f["t"], "taker": True}, None
    mk = lambda tk, side, act, p, n, oid, t: {"ticker": tk, "side": side, "action": act, "p": p, "n": n, "order_id": oid, "t": t}
    T1, T2, T3 = "KXBTC15M-26DEC041300-00", "KXBTC15M-26DEC041315-15", "KXBTC15M-26DEC041330-30"
    fills = [
        mk(T1, "yes", "buy", 30, 10, "m1", 1000), mk(T1, "yes", "sell", 50, 10, "m2", 1100),      # +2.00 closed by selling
        mk(T2, "no", "buy", 90, 10, "m3", 1200),                                                    # settles NO -> +1.00
        mk(T3, "yes", "buy", 20, 25, "m4", 1300),                                                   # still open
        mk(T3, "yes", "buy", 99, 5, "bot1", 1300),                                                  # bot order, ignored
    ]
    rest = {"h": {"ticker": T3, "key": f"{T3}|yes", "qty": 25, "yes_c": 70, "my_order_id": "x"}}
    mkts = {T2: {"result": "no", "close_time": "2026-12-04T18:15:00Z"}}
    closed, opened = mirror_compute(fills, {"bot1"}, lambda t: mkts.get(t), rest, 0, 2000,
                                    pf, lambda p, q: 0.0)
    got = sorted(round(p, 2) for _, p, _, _ in closed)
    assert got == [1.0, 2.0], got
    assert len(opened) == 1 and opened[0]["headline"] == "Bought $5.00 at 20%", opened
    assert opened[0]["auto_sell"]["profit"] == 12.5 and "25 at 70%" in opened[0]["auto_sell"]["text"]
    assert opened[0]["payout"].startswith("Pays $25.00 if right (+$20.00)")
    # sells of something bought before the reset are ignored
    c2, o2 = mirror_compute([mk(T1, "yes", "sell", 50, 10, "z", 5000)], set(), lambda t: None, {}, 0, 6000, pf, lambda p, q: 0.0)
    assert not c2 and not o2
    o = apply_adjust({"stats": {"today": {"pnl": 1.0}, "ytd": {"pnl": 2.0}, "life": {"pnl": 3.0}}}, -77.28)
    assert o["stats"]["today"]["pnl"] == 1.0 and o["stats"]["ytd"]["pnl"] == -75.28 and o["stats"]["life"]["pnl"] == -74.28 and o["_life_pnl"] == -74.28
    assert apply_adjust({"stats": {"ytd": {"pnl": 1}, "life": {"pnl": 1}}}, 0)["stats"]["life"]["pnl"] == 1
    # encryption round trip format
    try:
        e = encrypt_payload({"a": 1}, "pw")
        assert e["enc"] and len(base64.b64decode(e["iv"])) == 12
    except ImportError:
        print("(cryptography not installed here, skipped encryption check)")
    print("ALL SELFTESTS PASSED")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--reset", choices=["btc", "mirror", "novig", "all"])
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--adjust", nargs=2, metavar=("BOT", "AMOUNT"),
                    help="add past profit to Year+Lifetime, e.g. --adjust novig 83.41 (btc | mirror | novig)")
    a = ap.parse_args()
    if a.selftest:
        selftest()
        return
    cfg = load_config()
    if a.adjust:
        bot, amt = a.adjust[0].lower(), float(a.adjust[1])
        if bot not in ("btc", "mirror", "novig"):
            raise SystemExit("BOT must be btc, mirror or novig")
        b = load_baseline()
        b.setdefault("adjust", {})[bot] = amt
        save_baseline(b)
        (HERE / "dashboard_history.json").write_text("[]")     # chart restarts so it matches the new totals
        print(f"{bot}: historical adjustment set to {amt:+.2f}. Chart history cleared. Adjustments now:", b["adjust"])
        return
    if a.reset:
        b = load_baseline()
        for k in (["btc", "mirror", "novig"] if a.reset == "all" else [a.reset]):
            b[k] = {"at": time.time()}
        save_baseline(b)
        if a.reset in ("novig", "all"):
            (HERE / "dashboard_history.json").write_text("[]")
        print("Tracking restarted from now for:", a.reset)
        return
    payload = build(cfg)
    if a.dry:
        print(json.dumps({k: v for k, v in payload.items() if k != "history"}, indent=1)[:6000])
        return
    out = write_output(cfg, payload)
    msg = "written (not pushed)"
    if cfg.get("push", True) and not a.no_push:
        if cfg.get("data_branch"):
            msg = git_push_data(cfg["repo_dir"], "data.json", cfg["data_branch"])
        else:
            msg = git_push(cfg["repo_dir"], ["data.json"])
    print(time.strftime("%H:%M:%S"), "data.json", msg, "| errors:", payload["errors"] or "none")


if __name__ == "__main__":
    main()
