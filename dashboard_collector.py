#!/usr/bin/env python3
"""
dashboard_collector.py - builds data.json for the phone dashboard and pushes it to GitHub Pages.

READ-ONLY. It never places, cancels or changes an order. It only
  * reads the BTC bot's ledger (live_orders.sqlite3) and safety state,
  * reads the Kalshi mirror's state file, and asks Kalshi for your fills / balance / market results,
  * asks Novig and Polymarket US for your balance / positions / fills,
  * reads the Underdog entries you typed in with underdog.py,
then writes data.json (encrypted if you set a passphrase) and runs git add/commit/push on it.

  python dashboard_collector.py            build, then push
  python dashboard_collector.py --dry      build and print a summary, push nothing
  python dashboard_collector.py --no-push  build data.json, do not push
  python dashboard_collector.py --reset all        restart tracking from now (btc | mirror | novig | poly | all)
  python dashboard_collector.py --selftest         run the built-in checks (no network, no files touched)

Settings live in dashboard_config.json next to this file (all optional, see SETUP.txt).
"""
import argparse
import base64
import importlib.util
import json
import urllib.parse
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import underdog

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
    "btc_dir": str(DESKTOP / "BitBot"),
    "mirror_dir": str(DESKTOP / "Kalshi Mirror"),
    "mirror_enabled": False,   # Set true in dashboard_config.json to restore Kalshi Mirror.
    "novig_dir": str(DESKTOP / "NoviBot"),
    "poly_dir": "C:/PolyBot",
    "repo_dir": str(HERE),
    "passphrase": "",          # empty = data.json is readable by anyone with the URL
    "push": True,
}
RECENT = 20                            # rows in each tab's Recent list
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


def month_start(now):
    """Midnight Pacific on the 1st of the current month."""
    dt = datetime.fromtimestamp(now, PT)
    return datetime(dt.year, dt.month, 1, tzinfo=PT).timestamp()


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
    for k in ("btc", "mirror", "novig", "poly"):
        if k not in b:
            b[k] = {"at": now}
    return b


# ---------- manual historical adjustments (profit from before tracking began) -------------------

def apply_adjust(out, amount, base_at, now):
    """Add a one-off historical amount to a bot's Lifetime profit (never to Today or Month). It also counts
    toward Year, but only during the year tracking began: the amount predates tracking."""
    if not amount or not out.get("stats"):
        return out
    for k in ("ytd", "life") if base_at >= year_start(now) else ("life",):
        out["stats"][k]["pnl"] = round(out["stats"][k]["pnl"] + amount, 2)
    out["_life_pnl"] = out["stats"]["life"]["pnl"]
    out["adjustment"] = round(amount, 2)
    return out


def apply_lifetime_entries(out, entries, now):
    """Include off-platform results once per fresh snapshot, separate from wallet equity."""
    by_source = {}
    for entry in entries:
        if entry["at"] <= now:
            source = entry["source"]
            by_source[source] = by_source.get(source, 0) + entry["amount"]
    if not by_source:
        return
    life = out["stats"]["life"]
    life["pnl"] = out["_life_pnl"] = round(life["pnl"] + sum(by_source.values()), 2)
    detail = ", ".join(f"{money(amount)} from {source}" for source, amount in by_source.items())
    out["pnl_note"] = f"Lifetime profit includes {detail}. " + out.get("pnl_note", "")


# ---------- period math ---------------------------------------------------------------------

def periods(now, base_at):
    cs, label = cycle_start(now)
    return {"today": max(cs, base_at), "month": max(month_start(now), base_at), "ytd": max(year_start(now), base_at), "life": base_at}, label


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
            if len(recent) >= RECENT:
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


def parse_kalshi_balance(data):
    """(cash, portfolio_value) in dollars from /portfolio/balance, or (None, None). Accepts cents ints
    (balance, portfolio_value) and dollar strings (balance_dollars, portfolio_value_dollars)."""
    if not isinstance(data, dict):
        return None, None

    def pick(cent_keys, dollar_keys):
        for k in cent_keys:
            if data.get(k) is not None:
                try:
                    return round(float(data[k]) / 100.0, 2)
                except (TypeError, ValueError):
                    pass
        for k in dollar_keys:
            if data.get(k) is not None:
                try:
                    return round(float(data[k]), 2)
                except (TypeError, ValueError):
                    pass
        return None
    cash = pick(("balance", "available_balance"), ("balance_dollars", "available_balance_dollars"))
    pv = pick(("portfolio_value",), ("portfolio_value_dollars",))
    return cash, pv


def mirror_section(cfg, base_at, now, bot_ids, settled=None):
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
            if settled is not None and tk in settled:
                return settled[tk]
            if tk not in cache:
                s, data = km.api(mine, base, "GET", f"/markets/{tk}")
                cache[tk] = data.get("market") if s == 200 and isinstance(data, dict) else None
                if settled is not None and (cache[tk] or {}).get("result") in ("yes", "no"):
                    settled[tk] = cache[tk]
            return cache[tk]

        try:
            state = json.loads((d / "state_kalshi_prod_live.json").read_text())
        except Exception:
            state = {}
        closed, opened = mirror_compute(fills, bot_ids, market_of, state.get("rest", {}), base_at, now,
                                        lambda f: km.parse_fill(f, "buy"), km.fee_estimate)
        cash, pvalue, bnote = None, None, None
        try:
            s, data = km.api(mine, base, "GET", "/portfolio/balance")
            cash, pvalue = parse_kalshi_balance(data) if s == 200 else (None, None)
            if cash is None:
                keys = sorted(data)[:8] if isinstance(data, dict) else type(data).__name__
                bnote = f"Kalshi balance unreadable: HTTP {s}, fields {keys}" if s == 200 else f"Kalshi balance unreadable: HTTP {s} {str(data)[:120]}"
        except Exception as e:
            bnote = f"Kalshi balance request failed: {type(e).__name__}: {str(e)[:120]}"
    finally:
        os.chdir(cwd)
    starts, _ = periods(now, base_at)
    stats = tally([(t, p) for t, p, _, _ in closed], starts)
    recent = [{"t": t, "label": f"{'Bitcoin ' + ('UP' if s == 'yes' else 'DOWN') if tk.startswith('KXBTC15M') else tk}",
               "pnl": round(p, 2), "how": ""} for t, p, tk, s in sorted(closed, reverse=True)[:RECENT]]
    return {"stats": stats, "open": opened, "recent": recent, "account_cash": cash, "account_positions": pvalue,
            "balance_note": bnote,
            "_life_pnl": stats["life"]["pnl"], "_today_pnl": stats["today"]["pnl"],
            "armed": not (d / "STOP").exists(),
            "status_text": "Paused (STOP file)" if (d / "STOP").exists() else "Watching"}


# ---------- Kalshi account balance (shared by BitBot; read-only) -----------------------------

def kalshi_balance_section(cfg):
    """Cash + open-position value of the user's Kalshi account. Reuses the retired mirror's signing code
    and .env (same account BitBot trades on). Only GETs /portfolio/balance."""
    d = Path(cfg["mirror_dir"])
    cwd = os.getcwd()
    os.chdir(d)
    try:
        km = load_module(d / "kalshi_mirror_manual.py", "km_for_dash")
        km.load_env(str(d / ".env"))
        env = os.environ.get("KALSHI_ENV", "prod").strip().lower()
        mine = km.Signer(os.environ["MY_KALSHI_KEY_ID"], os.environ["MY_KALSHI_KEY_PEM"])
        s, data = km.api(mine, km.HOSTS[env], "GET", "/portfolio/balance")
    finally:
        os.chdir(cwd)
    cash, pvalue = parse_kalshi_balance(data) if s == 200 else (None, None)
    if cash is None:
        keys = sorted(data)[:8] if isinstance(data, dict) else type(data).__name__
        raise RuntimeError(f"Kalshi balance unreadable: HTTP {s} {str(data)[:120] if s != 200 else 'fields ' + str(keys)}")
    return {"account_cash": cash, "account_positions": pvalue}


# ---------- Novig ---------------------------------------------------------------------------

def novig_flows(cfg, base, main=None):
    """Money moved into/out of the tracked Novig money [(epoch, amount)]; none of it is profit or loss.
    Tracked money = the trading subaccount, plus (from `main_since` on) the main account.
    Sources: (1) base["flows"]["novig"] (`--flow novig AMOUNT`, plus the one-time entry that adds the main
                 account's balance when it joined the tracking);
             (2) novig_transfers.jsonl from novig_fund.py, only BEFORE the main account joined: after that,
                 main<->subaccount transfers stay inside the tracked money and are ignored;
             (3) DEPOSIT / WITHDRAWAL rows from the main account's own ledger, after it joined."""
    since = (base.get("novig") or {}).get("main_since")
    flows = [(float(t), float(a)) for t, a in (base.get("flows") or {}).get("novig", [])]
    try:
        for line in (Path(cfg["novig_dir"]) / "novig_transfers.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                if since is None or float(r["t"]) <= since:
                    flows.append((float(r["t"]), float(r["amount"])))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if since is not None:
        # last good read of the main ledger, so a failed read never turns a deposit/withdrawal into a win/loss
        led = main.get("ledger_flows", []) if main and main.get("ok") else (base.get("novig") or {}).get("ledger", [])
        flows += [(float(t), float(a)) for t, a in led if t > since]
    return flows


def _fetch_history(nv, signer, host, wallet_id=None, max_pages=5):
    """Settled/closed positions of one wallet from /v3/history/positions (each has pnl once graded).
    Returns a list, or None if the read failed. Never raises."""
    items, after = [], None
    try:
        for _ in range(max_pages):
            q = "status=CLOSED,SETTLED&limit=1000" + (f"&keyId={wallet_id}" if wallet_id else "") + \
                (f"&after={urllib.parse.quote(str(after), safe='')}" if after else "")
            st, d = nv.api(signer, host, "GET", "/v3/history/positions", q)
            if st != 200:
                return None
            items += _wallet_items(d, wallet_id or "", "items")
            nxt = None
            if isinstance(d, dict):
                nxt = d.get("next")
                if nxt is None and wallet_id and isinstance(d.get(wallet_id), dict):
                    nxt = d[wallet_id].get("next")
            if not nxt:
                return items
            after = nxt
    except Exception:
        return None
    return items


PARLAY_LOSS_AFTER = 3 * 86400            # a parlay with no payout after this long counts as lost


def _fetch_ledger(nv, signer, host, kind, max_pages=10):
    """Every row of one kind from the main account's ledger, or None if any page failed."""
    rows, after = [], None
    for _ in range(max_pages):
        q = f"kind={kind}&limit=1000" + (f"&after={urllib.parse.quote(str(after), safe='')}" if after else "")
        st, d = nv.api(signer, host, "GET", "/v3/account/transactions", q)
        if st != 200 or not isinstance(d, dict):
            return None
        rows += d.get("items") or []
        after = d.get("next")
        if not after:
            return rows
    return None


def novig_parlays(fills, settlements, now):
    """Main-account parlays, shaped like position-history items. /v3/history/positions leaves them out, so they
    are rebuilt from the ledger, where a parlay's ref is a version-5 UUID (single bets use version 7).
    Novig writes nothing when a parlay loses, so one with no payout after PARLAY_LOSS_AFTER counts as lost,
    dated when it was placed. If it pays later, it becomes a win on the next read."""
    def parlay(r):
        try:
            return uuid.UUID(str(r.get("ref"))).version == 5
        except ValueError:
            return False
    bets, paid = {}, {}
    for r in filter(parlay, fills):
        b = bets.setdefault(r["ref"], {"cost": 0.0, "ts": 0})
        b["cost"] += abs(float(r["amount"]))
        b["ts"] = max(b["ts"], int(r["ts"]))
    for r in filter(parlay, settlements):
        p = paid.setdefault(r["ref"], {"amount": 0.0, "ts": 0})
        p["amount"] += float(r["amount"])
        p["ts"] = max(p["ts"], int(r["ts"]))
    out = []
    for ref, b in bets.items():
        if ref in paid:
            out.append({"pnl": round(paid[ref]["amount"] - b["cost"], 5), "settledTs": paid[ref]["ts"]})
        elif now - b["ts"] / 1000.0 >= PARLAY_LOSS_AFTER:
            out.append({"pnl": -b["cost"], "settledTs": b["ts"]})
    return out


def novig_wl(items, now, base_at):
    """Wins/losses from graded positions (pnl > 0 / pnl < 0), by when they settled. Zero-pnl and ungraded
    positions are not counted. Returns [w, l] for each of today, month, ytd and life."""
    cs, _ = cycle_start(now)
    ms = max(month_start(now), base_at)
    ys = max(year_start(now), base_at)
    out = {"today": [0, 0], "month": [0, 0], "ytd": [0, 0], "life": [0, 0]}
    for it in items:
        try:
            if it.get("pnl") in (None, ""):
                continue
            pnl = float(it["pnl"])
            ts = float(it["settledTs"])
        except (KeyError, TypeError, ValueError):
            continue
        ts = ts / 1000.0 if ts > 1e11 else ts
        if ts < base_at or pnl == 0:
            continue
        i = 0 if pnl > 0 else 1
        out["life"][i] += 1
        if ts >= ys:
            out["ytd"][i] += 1
        if ts >= ms:
            out["month"][i] += 1
        if ts >= cs:
            out["today"][i] += 1
    return out


def novig_backfill(cfg, base, main, now):
    """ONE-TIME: credit the main account's profit from before it joined the tracking (tracking started with its
    balance as 'money already there'). Window: dashboard start (base["novig"]["at"]) .. main_since.
    Profit = pnl of graded main-account positions that settled in the window + fees, maker credits and promo
    credits booked in the window. Returns {"life", "day", "cycle", "n_pos", "ungraded", "other"}; raises on failure."""
    from decimal import Decimal
    nb = base["novig"]
    t0, t1 = float(nb["at"]), float(nb["main_since"])
    cs, label = cycle_start(now)
    hist = main.get("history")
    if hist is None:
        raise RuntimeError("main position history unreadable")
    life = day = 0.0
    n_pos = ungraded = 0
    for it in hist:
        pnl = it.get("pnl")
        ts = it.get("settledTs")
        if pnl in (None, "") or ts in (None, ""):
            ungraded += 1 if it.get("status") == "CLOSED" else 0
            continue
        ts = float(ts)
        ts = ts / 1000.0 if ts > 1e11 else ts
        if not (t0 <= ts < t1):
            continue
        n_pos += 1
        life += float(pnl)
        if ts >= cs:
            day += float(pnl)
    d = Path(cfg["novig_dir"])
    cwd = os.getcwd()
    other = 0.0
    try:
        os.chdir(d)
        nv = load_module(d / "novig_mirror.py", "nv_for_backfill")
        nv.load_env()
        mid = (cfg.get("novig_mgmt_key_id") or os.environ.get("NOVIG_MGMT_KEY_ID") or "").strip()
        pem = cfg.get("novig_mgmt_pem") or os.environ.get("NOVIG_MGMT_PEM") or str(d / "Evan_novig_API_Key.pem")
        host = nv.HOSTS[os.environ.get("NOVIG_ENV", "paper").strip().lower()]
        me = nv.Signer(mid, pem)
        for kind in ("FEE", "MAKER_CREDIT", "CREDIT", "CREDIT_RECLAIM", "ADJUSTMENT"):
            st, td = nv.api(me, host, "GET", "/v3/account/transactions",
                            f"kind={kind}&limit=1000&startsAfter={int(t0 * 1000) - 1}")
            if st != 200:
                raise RuntimeError(f"main {kind.lower()} ledger HTTP {st}")
            for r in (td.get("items") or []) if isinstance(td, dict) else []:
                ts = int(r["ts"]) / 1000.0
                if t0 <= ts < t1:
                    a = float(Decimal(str(r["amount"])))
                    other += a
                    life += a
                    if ts >= cs:
                        day += a
    finally:
        os.chdir(cwd)
    return {"life": round(life, 2), "day": round(day, 2), "cycle": label, "n_pos": n_pos,
            "ungraded": ungraded, "other": round(other, 2), "at": round(now)}


def novig_main(cfg, since, *, history=True):
    """Read the MAIN Novig account (the primary wallet your phone app bets from) with the management key.
    Needs NOVIG_MGMT_KEY_ID in the NoviBot .env (or "novig_mgmt_key_id" in dashboard_config.json);
    the key file defaults to Evan_novig_API_Key.pem in the NoviBot folder.
    Returns {"ok": True, cash, positions, fills, ledger_flows} or {"ok": False, "configured": bool, "err": str}. Never raises."""
    from decimal import Decimal
    d = Path(cfg["novig_dir"])
    cwd = os.getcwd()
    try:
        os.chdir(d)
        nv = load_module(d / "novig_mirror.py", "nv_for_dash_main")
        nv.load_env()
        mid = (cfg.get("novig_mgmt_key_id") or os.environ.get("NOVIG_MGMT_KEY_ID") or "").strip()
        if not mid:
            return {"ok": False, "configured": False, "err": "NOVIG_MGMT_KEY_ID not set"}
        pem = cfg.get("novig_mgmt_pem") or os.environ.get("NOVIG_MGMT_PEM") or str(d / "Evan_novig_API_Key.pem")
        env = os.environ.get("NOVIG_ENV", "paper").strip().lower()
        host = nv.HOSTS[env]
        me = nv.Signer(mid, pem)
        s, b = nv.api(me, host, "GET", "/v3/account/balance")
        if s != 200 or not isinstance(b, dict) or b.get("balance") is None:
            return {"ok": False, "configured": True, "err": f"main balance HTTP {s} {str(b)[:100]}"}
        cash = float(Decimal(str(b["balance"])))
        s, pd = nv.api(me, host, "GET", "/v3/portfolio/positions", f"keyId={mid}")
        if s != 200:
            return {"ok": False, "configured": True, "err": f"main positions HTTP {s} {str(pd)[:100]}"}
        positions = [p for p in _wallet_items(pd, mid, "positions") if int(p.get("qty", 0)) > 0]
        fills = []
        s, fd = nv.api(me, host, "GET", "/v3/portfolio/fills", f"limit={RECENT}")
        if s == 200:
            fills = _wallet_items(fd, mid, "items")
        flows = []
        for kind, sign in (("DEPOSIT", 1), ("WITHDRAWAL", -1)):
            q = f"kind={kind}&limit=500" + (f"&startsAfter={int(since * 1000)}" if since else "")
            s, td = nv.api(me, host, "GET", "/v3/account/transactions", q)
            if s != 200:
                return {"ok": False, "configured": True, "err": f"main {kind.lower()} ledger HTTP {s} {str(td)[:100]}"}
            for r in (td.get("items") or []) if isinstance(td, dict) else []:
                flows.append((int(r["ts"]) / 1000.0, sign * abs(float(Decimal(str(r["amount"]))))))
        parlays = None                                          # None = unread: win/loss keeps its last good count
        if history:
            try:
                bought, paid = (_fetch_ledger(nv, me, host, k) for k in ("FILL", "SETTLEMENT"))
                if bought is not None and paid is not None:
                    parlays = novig_parlays(bought, paid, time.time())
            except Exception:
                pass
        return {"ok": True, "configured": True, "cash": cash, "positions": positions, "fills": fills,
                "ledger_flows": flows, "history": _fetch_history(nv, me, host, wallet_id=mid) if history else None,
                "parlays": parlays}
    except Exception as e:
        return {"ok": False, "configured": True, "err": f"{type(e).__name__}: {str(e)[:120]}"}
    finally:
        os.chdir(cwd)


def _wallet_items(data, wallet_id, field):
    """A management key may get a bare list, {"items"/"positions": [...]}, or {keyId: list or {items: [...]}}.
    Return only the list that belongs to wallet_id (never another wallet's)."""
    def lst(v):
        if isinstance(v, list):
            return v
        if isinstance(v, dict):
            for k in (field, "items", "positions"):
                if isinstance(v.get(k), list):
                    return v[k]
        return None
    if isinstance(data, dict) and wallet_id in data:
        return lst(data[wallet_id]) or []
    got = lst(data)
    return got if got is not None else []


def novig_pnl(equity, base_eq, eq_day, anchor_t, base_at, flows):
    """Profit with money the user moved in/out taken out, so a deposit isn't a win and a withdrawal isn't a loss."""
    flow_life = sum(a for t, a in flows if t > base_at)
    flow_day = sum(a for t, a in flows if t > anchor_t)
    return round(equity - eq_day - flow_day, 2), round(equity - base_eq - flow_life, 2)


def novig_since(period, start, equity, base, hist, now, flows):
    """Profit since `start` (or since tracking began, if later). period: "month" or "year". Returns (pnl, changed).
    The starting balance is saved in base["<period>_anchor"], so pruning or clearing the chart can't move it."""
    key = period + "_anchor"
    a, changed = base.get(key), False
    if not a or a["start"] != start:
        prior = [h for h in hist if base["at"] <= h.get("t", 0) <= start and h.get("nov_eq") is not None]
        if prior:
            t, eq = prior[-1]["t"], prior[-1]["nov_eq"]
        elif start <= base["at"]:
            t, eq = base["at"], base["equity"]
        else:                                                   # no balance on record from before the period
            t, eq = now, equity
        a = base[key] = {"start": start, "t": t, "equity": eq}
        changed = True
    pnl = equity - a["equity"] - sum(amt for t, amt in flows if t > a["t"])
    return round(pnl, 2), changed


def novig_section(cfg, base, hist, now, flows, main=None, *, history=True):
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
        s, fdata = nv.api(me, host, "GET", "/v3/portfolio/fills", f"limit={RECENT}")
        fills = fdata.get("items", []) if s == 200 and isinstance(fdata, dict) else []
        sub_hist = _fetch_history(nv, me, host) if history else None
    finally:
        os.chdir(cwd)
    open_pos = []
    recent = []
    for p in positions:
        cost, qty = float(Decimal(str(p["cost"]))), int(p["qty"])
        avg = cost * 100 / qty if qty else 0           # novig: cost = qty * price * 1 cent
        payout = qty / 100.0
        open_pos.append({"headline": f"Bought {money(cost)} at {round(avg * 100)}%",
                         "bet": f"Outcome {p['outcomeId'][:8]} (Novig's API gives no team names)",
                         "payout": f"Pays {money(payout)} if right ({'+' if payout - cost >= 0 else ''}{money(payout - cost)})",
                         "cost": round(cost, 2), "contracts": qty, "to_win": round(payout - cost, 2),
                         "closes": None, "auto_sell": None})
    changed = False
    sub_cash = cash
    main_cash, main_stale = 0.0, False
    if base.get("main_since") is not None:                    # the main account is part of the tracked money
        if main and main.get("ok"):
            main_cash = main["cash"]
            main_open = []
            for p in main["positions"]:
                cost, qty = float(Decimal(str(p["cost"]))), int(p["qty"])
                avg = cost * 100 / qty if qty else 0
                payout = qty / 100.0
                main_open.append({"headline": f"Main acct: bought {money(cost)} at {round(avg * 100)}%",
                                  "bet": f"Outcome {p['outcomeId'][:8]} (Novig's API gives no team names)",
                                  "payout": f"Pays {money(payout)} if right ({'+' if payout - cost >= 0 else ''}{money(payout - cost)})",
                                  "cost": round(cost, 2), "contracts": qty, "to_win": round(payout - cost, 2),
                                  "closes": None, "auto_sell": None})
            open_pos += main_open
            for f in main.get("fills", [])[:RECENT]:
                try:
                    q_, c_ = int(f["qty"]), float(Decimal(str(f["cost"])))
                    recent.append({"t": int(f["ts"]) / 1000.0, "label": f"Main acct: bought {q_} at {round(c_ * 100 / q_ * 100)}%",
                                   "pnl": None, "how": f"{money(c_)}"})
                except Exception:
                    pass
            main_eq = round(main_cash + sum(p["cost"] for p in main_open), 2)
            if base.get("main_last") != main_eq:
                base["main_last"], changed = main_eq, True
        else:                                                   # keep the line continuous: reuse the last good value
            main_stale = True
            main_eq = float(base.get("main_last") or 0.0)
            main_cash = main_eq
        main_equity = main_eq
    else:
        main_equity = 0.0
    equity = cash + sum(p["cost"] for p in open_pos if not str(p["headline"]).startswith("Main acct")) + main_equity
    cash = sub_cash + main_cash
    base_eq = base.get("equity")
    if base_eq is None:
        base_eq, changed = equity, True
        base["equity"] = round(equity, 2)
    cs, _ = cycle_start(now)
    prior = [h for h in hist if h.get("t", 0) <= cs and h.get("nov_eq") is not None and h["t"] >= base["at"]]
    eq_day = prior[-1]["nov_eq"] if prior else base_eq
    anchor_t = prior[-1]["t"] if prior else base["at"]
    pnl_day, pnl_life = novig_pnl(equity, base_eq, eq_day, anchor_t, base["at"], flows)
    da = base.get("day_adjust")                                 # one-time backfill of the main account's profit earlier today
    if da and da.get("cycle") == cycle_start(now)[1]:
        pnl_day = round(pnl_day + da["amount"], 2)
    pnl_month, month_changed = novig_since("month", month_start(now), equity, base, hist, now, flows)
    pnl_year, year_changed = novig_since("year", year_start(now), equity, base, hist, now, flows)
    changed = changed or month_changed or year_changed
    if base.get("backfill") and base["at"] >= month_start(now):  # main-account profit from before it was tracked;
        pnl_month = round(pnl_month + base["backfill"]["life"], 2)  # Year and Lifetime get it from apply_adjust
    for f in fills[:RECENT]:
        try:
            qty, cost = int(f["qty"]), float(Decimal(str(f["cost"])))
            recent.append({"t": int(f["ts"]) / 1000.0, "label": f"Bought {qty} at {round(cost * 100 / qty * 100)}%",
                           "pnl": None, "how": f"{money(cost)}"})
        except Exception:
            pass
    recent.sort(key=lambda r: -r["t"])
    recent = recent[:RECENT]
    # wins / losses: graded positions from both wallets (the main account only once it is being tracked)
    wl = None
    main_tracked = base.get("main_since") is not None
    if sub_hist is not None and (not main_tracked or (main and main.get("ok") and main.get("history") is not None
                                                          and main.get("parlays") is not None)):
        allh = list(sub_hist) + (list(main["history"]) + list(main["parlays"]) if main_tracked else [])
        wl = novig_wl(allh, now, base["at"])
        if base.get("wl_last") != wl:
            base["wl_last"], changed = wl, True
    elif isinstance(base.get("wl_last"), dict):
        wl = base["wl_last"]                                    # a history read failed: keep the last good counts
    def _per(k):
        d = {"pnl": {"today": pnl_day, "month": pnl_month, "ytd": pnl_year, "life": pnl_life}[k], "wins": None, "losses": None, "pct": None}
        if wl and k in wl:                                      # saved counts may predate a newly added period
            w, l = wl[k]
            d.update(wins=w, losses=l, pct=round(100.0 * w / (w + l), 1) if (w + l) else None)
        return d
    stats = {"today": _per("today"), "month": _per("month"), "ytd": _per("ytd"), "life": _per("life")}
    return {"stats": stats, "open": open_pos, "recent": recent, "account_cash": round(cash, 2),
            "armed": True, "status_text": "Watching" + (" (main account value is the last good read)" if main_stale else ""),
            "equity": round(equity, 2), "_equity": equity,
            "sub_cash": round(sub_cash, 2), "main_cash": round(main_cash, 2) if base.get("main_since") is not None else None,
            "pnl_note": "Novig profit = change in (cash + cost of open bets) across the bot subaccount AND your main account combined, excluding deposits and withdrawals (read from the main account's ledger; for anything else add --flow novig AMOUNT). Moving money between your two accounts is not a gain or loss. Wins/losses count graded positions (profit above or below zero) from both accounts, plus main-account parlays (one that hasn't paid out within 3 days counts as a loss); the profit figure comes from balances, so the two can differ slightly (fees, open bets).",
            "_life_pnl": stats["life"]["pnl"], "_today_pnl": stats["today"]["pnl"]}, changed


# ---------- Polymarket US ---------------------------------------------------------------------

POLY_CREDITS = ("ACTIVITY_TYPE_REFERRAL_BONUS", "ACTIVITY_TYPE_TAKER_FEE_REBATE", "ACTIVITY_TYPE_LIQUIDITY_PROGRAM")


def _poly_amount(x):
    return float(x["value"] if isinstance(x, dict) else x) if x is not None else 0.0


def _poly_label(slug, meta):
    title, outcome = (meta or {}).get("title") or slug, (meta or {}).get("outcome")
    return f"{title}: {outcome}" if outcome and outcome != "None" else title


def poly_event(a):
    """One raw activity -> a small dict, or None if it is not needed (deposits, transfers, finished withdrawals)."""
    kind = a.get("type")
    if kind == "ACTIVITY_TYPE_TRADE":
        t = a["trade"]
        if t.get("state") in ("TRADE_STATE_BUSTED", "TRADE_STATE_REJECTED"):
            return None
        x = t["aggressorExecution" if t["isAggressor"] else "passiveExecution"]       # the other one is the counterparty
        o = x["order"]
        action, side = re.fullmatch(r"ORDER_INTENT_(BUY|SELL)_(LONG|SHORT)", o["intent"]).groups()
        qty = float(t["qtyDecimal"])
        return {"kind": "trade", "t": iso_ts(t["createTime"]), "slug": t["marketSlug"], "sell": action == "SELL",
                "dq": qty if (action == "BUY") == (side == "LONG") else -qty,         # change in YES contracts
                "px": _poly_amount(t["price"]), "fee": _poly_amount(x.get("commissionNotionalCollected")),
                "label": _poly_label(t["marketSlug"], o.get("marketMetadata"))}
    if kind == "ACTIVITY_TYPE_POSITION_RESOLUTION":
        r = a["positionResolution"]
        b, f = r["beforePosition"], r["afterPosition"]
        # `realized` leaves fees out and `cost` includes them, so this is the cash the settlement paid
        payout = _poly_amount(f["realized"]) - _poly_amount(b["realized"]) + _poly_amount(b["cost"]) - _poly_amount(b.get("fees"))
        return {"kind": "settle", "t": iso_ts(r["updateTime"]), "slug": r["marketSlug"], "payout": payout,
                "label": _poly_label(r["marketSlug"], b.get("marketMetadata"))}
    if kind in POLY_CREDITS:
        c = a["accountBalanceChange"]
        if c.get("status") == "ACCOUNT_BALANCE_CHANGE_STATUS_COMPLETED":
            return {"kind": "credit", "t": iso_ts(c["createTime"]), "amount": _poly_amount(c["amount"])}
    if kind == "ACTIVITY_TYPE_ACCOUNT_WITHDRAWAL":
        c = a["accountBalanceChange"]
        if c.get("status") == "ACCOUNT_BALANCE_CHANGE_STATUS_PENDING":
            return {"kind": "withdrawing", "t": iso_ts(c["createTime"]), "amount": _poly_amount(c["amount"])}
    return None


def poly_cash(balance, collateral, withdrawing):
    """Cash as the Polymarket app shows it. currentBalance still holds the $1 per contract that backs open NO bets,
    and withdrawals on their way out. A withdrawal can stay "pending" after its money has left currentBalance, so
    never take off more than the gap between the balance and what can be spent."""
    cash = float(balance["currentBalance"]) - collateral
    held = max(0.0, cash - float(balance.get("buyingPower", cash)))
    return round(cash - min(withdrawing, held), 2)


def poly_compute(events, base_at):
    """Profit from the cash each bet took and paid, fees included. Returns (closed[(ts, pnl, label, how)], credits[(ts, amount)]).
    A bet counts once it is fully closed, like the Kalshi mirror. Exits of bets bought before base_at are ignored."""
    closed, credits, pos = [], [], {}
    for e in sorted((e for e in events if e["t"] >= base_at), key=lambda e: e["t"]):
        if e["kind"] == "withdrawing":                 # moves the balance, not profit
            continue
        if e["kind"] == "credit":
            credits.append((e["t"], e["amount"]))
            continue
        p = pos.get(e["slug"])
        if e["kind"] == "settle":
            if p:
                closed.append((e["t"], p["cash"] + e["payout"], e["label"], "held to close"))
                del pos[e["slug"]]
            continue
        if not p:
            if e["sell"]:
                continue
            p = pos[e["slug"]] = {"net": 0.0, "cash": 0.0, "label": e["label"]}
        net = p["net"] + e["dq"]
        # a NO contract is a short YES backed by $1, and holding both sides cashes out at $1
        p["cash"] += -e["dq"] * e["px"] - (max(0.0, -net) - max(0.0, -p["net"])) - e["fee"]
        p["net"] = net
        if abs(net) < 0.005:
            closed.append((e["t"], p["cash"], p["label"], "sold early"))
            del pos[e["slug"]]
    return closed, credits


def _poly_pages(me, path, stop=lambda page: False):
    """Every page of a list endpoint. An unreadable or endless list raises: a partial one would misstate profit."""
    cursor = None
    for _ in range(60):
        s, d = me.get(path, "limit=100" + (f"&cursor={urllib.parse.quote(cursor, safe='')}" if cursor else ""))
        if s != 200 or not isinstance(d, dict):
            raise RuntimeError(f"Polymarket {path.rsplit('/', 1)[-1]} HTTP {s}")
        yield d
        cursor = d.get("nextCursor")
        if d.get("eof") or not cursor or stop(d):
            return
    raise RuntimeError(f"Polymarket {path.rsplit('/', 1)[-1]}: too many pages")


def _poly_activity_key(a):
    r = a.get("positionResolution")
    if r:
        return f"{r['marketSlug']}|{r['updateTime']}"
    return (a.get("trade") or {}).get("id") or (a.get("accountBalanceChange") or {}).get("transactionId")


def poly_events(me, base_at, cache=None):
    """Account history since base_at. With a cache (live worker, emptied every 5 minutes) only new pages are read."""
    known = cache.get("poly_events", {}) if cache is not None else {}
    found = {}

    def done(d):
        page = d.get("activities") or []
        times = [iso_ts((a.get("trade") or a.get("accountBalanceChange") or {}).get("createTime")
                        or a["positionResolution"]["updateTime"]) for a in page]
        return any(_poly_activity_key(a) in known for a in page) or (bool(times) and max(times) < base_at)
    for d in _poly_pages(me, "/v1/portfolio/activities", done):
        for a in d.get("activities") or []:
            found[_poly_activity_key(a)] = poly_event(a)
    found = {**known, **found}
    if cache is not None:
        cache["poly_events"] = found
    return [e for e in found.values() if e]


def poly_bot_status(d):
    """(armed, text). A running live bot holds a lock on poly_live.lock, which makes the file unreadable to others."""
    if (d / "STOP").exists():
        return False, "Paused (STOP file)"
    try:
        (d / "poly_live.lock").read_bytes()
    except FileNotFoundError:
        pass
    except PermissionError:
        return True, "Watching"
    if (d / "state_poly_live.json").exists():
        return False, "Bot not running"
    return None, "Personal trades only"


def poly_auto_sell(orders, slug, net, cost):
    """The first resting sell on an open position, or None. Order prices are YES prices."""
    for o in orders:
        if o.get("marketSlug") == slug and o.get("intent") == f"ORDER_INTENT_SELL_{'LONG' if net > 0 else 'SHORT'}" and o.get("price"):
            yes, qty = _poly_amount(o["price"]), float(o["leavesQuantity"])
            px = yes if net > 0 else 1 - yes
            return {"text": f"Auto-sell {qty:g} at {round(px * 100)}%", "profit": round(qty * (px - cost / abs(net)), 2)}
    return None


def poly_section(cfg, base_at, now, cache=None):
    """The whole Polymarket US account: personal trades and anything PolyBot copies. Uses the bot's read-only class."""
    d = Path(cfg["poly_dir"])
    sys.path.insert(0, str(d))                         # poly_mirror imports its neighbour poly_alerts
    try:
        pm = load_module(d / "poly_mirror.py", "pm_for_dash")
    finally:
        sys.path.remove(str(d))
    pm.load_env(str(d / ".env"))
    me = pm.Source(os.environ["MY_POLY_KEY_ID"], os.environ["MY_POLY_SECRET_KEY"])
    s, b = me.get("/v1/account/balances")
    usd = [x for x in b.get("balances", []) if x.get("currency") == "USD"] if s == 200 and isinstance(b, dict) else []
    if not usd:
        raise RuntimeError(f"Polymarket balance HTTP {s}")
    s, o = me.get("/v1/orders/open")
    orders = o.get("orders") or [] if s == 200 and isinstance(o, dict) else []
    opened, collateral = [], 0.0
    for page in _poly_pages(me, "/v1/portfolio/positions"):
        for slug, p in (page.get("positions") or {}).items():
            net = float(p["netPositionDecimal"])
            if abs(net) < 0.005 or p.get("expired"):
                continue
            collateral += max(0.0, -net)
            meta, cost = p.get("marketMetadata") or {}, _poly_amount(p["cost"])
            opened.append(position_view(meta.get("outcome") or ("YES" if net > 0 else "NO"), cost, round(abs(net), 2),
                                        slug, None, poly_auto_sell(orders, slug, net, cost), meta.get("title")))
    events = poly_events(me, base_at, cache)
    withdrawing = sum(e["amount"] for e in events if e["kind"] == "withdrawing")
    closed, credits = poly_compute(events, base_at)
    starts, _ = periods(now, base_at)
    stats = tally([(t, p) for t, p, _, _ in closed], starts)
    for name, start in starts.items():                 # bonuses and rebates are profit, but not wins
        stats[name]["pnl"] = round(sum(p for t, p, *_ in closed if t >= start) + sum(a for t, a in credits if t >= start), 2)
    recent = [{"t": t, "label": label, "pnl": round(p, 2), "how": how} for t, p, label, how in closed]
    recent += [{"t": t, "label": "Bonus or rebate", "pnl": round(a, 2), "how": ""} for t, a in credits]
    recent.sort(key=lambda r: -r["t"])
    armed, text = poly_bot_status(d)
    return {"stats": stats, "open": opened, "recent": recent[:RECENT],
            "account_cash": poly_cash(usd[0], collateral, withdrawing),
            "armed": armed, "status_text": text,
            "_life_pnl": stats["life"]["pnl"], "_today_pnl": stats["today"]["pnl"]}


# ---------- Underdog (no API: typed in with underdog.py) ----------------------------------------

def underdog_section(now):
    d = underdog.load(HERE)
    opened, rows, recent = [], [], []
    for e in d["entries"]:
        if e["settled"]:
            pnl = round(e["paid"] - e["stake"], 2)
            rows.append((e["settled"], pnl))
            recent.append({"t": e["settled"], "label": e["picks"], "pnl": pnl,
                           "how": f"{money(e['stake'])} entry" + (f", paid {money(e['paid'])}" if e["paid"] else "")})
        else:
            win = round(e["pays"] - e["stake"], 2)
            opened.append({"headline": f"{money(e['stake'])} entry", "bet": e["picks"],
                           "payout": f"Pays {money(e['pays'])} if right ({'+' if win >= 0 else ''}{money(win)})",
                           "cost": e["stake"], "to_win": win, "closes": None, "auto_sell": None})
    stats = tally(rows, periods(now, 0)[0])
    for p in d["past"]:                                # profit from before entries were tracked: Lifetime only
        stats["life"]["pnl"] = round(stats["life"]["pnl"] + p["amount"], 2)
        recent.append({"t": p["at"], "label": "Earlier profit", "pnl": p["amount"], "how": "counts in Lifetime only"})
    recent.sort(key=lambda r: -r["t"])
    at = (d["balance"] or {}).get("at")
    return {"stats": stats, "open": opened, "recent": recent[:RECENT], "account_cash": underdog.cash(d), "armed": None,
            "status_text": f"Balance typed in {datetime.fromtimestamp(at, PT):%b %d}" if at else "No balance typed in yet",
            "_life_pnl": stats["life"]["pnl"], "_today_pnl": stats["today"]["pnl"]}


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


def git_push(repo, files):
    def run(*a):
        return subprocess.run(["git", *a], cwd=repo, capture_output=True, text=True, timeout=90)
    run("add", *files)
    r = run("commit", "-m", "dashboard update " + datetime.now(PT).strftime("%Y-%m-%d %H:%M"))
    if r.returncode != 0 and "nothing to commit" in (r.stdout + r.stderr):
        return "nothing new"
    r = run("push")
    if r.returncode != 0:
        # remote moved (e.g. a page edit pushed elsewhere). data.json is regenerated every run,
        # so drop the stuck local data commits, keep the working files, and recommit on top.
        run("fetch", "origin")
        run("reset", "--soft", "origin/main")
        run("add", *files)
        run("commit", "-m", "dashboard update " + datetime.now(PT).strftime("%Y-%m-%d %H:%M"))
        r = run("push")
    return "pushed" if r.returncode == 0 else "PUSH FAILED: " + (r.stderr or r.stdout).strip()[:300]


def aggregate_totals(bots):
    return {key: round(sum((b.get("stats") or {}).get(key, {}).get("pnl", 0)
                           for b in bots.values()), 2) for key in ("today", "month", "ytd", "life")}


def build(cfg, now=None, *, live_cache=None):
    # The five-minute job owns all persistent files. Live reads reuse its chart
    # and graded results without writing new points, backfills or baselines.
    persist = live_cache is None
    include_mirror = cfg.get("mirror_enabled", False)
    now = now or time.time()
    base = load_baseline()
    required = ("btc", "mirror", "novig", "poly") if include_mirror else ("btc", "novig", "poly")
    if not persist and not all(k in base for k in required):
        raise RuntimeError("Waiting for the scheduled dashboard baseline")
    base = ensure_baseline(base, now)
    hist_path = HERE / "dashboard_history.json"
    hist = json.loads(hist_path.read_text()) if hist_path.exists() else []
    cache_path = HERE / "dashboard_lastgood.json"
    last = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    bots, errors = {}, {}
    main = novig_main(cfg, base["novig"].get("main_since"), history=persist)
    if main.get("ok") and base["novig"].get("main_since") is None:
        # First good read of the main account: it joins the tracked money NOW. Its balance at this moment
        # is recorded as money moved in, so adding it is not a win and nothing earlier is rewritten.
        base["novig"]["main_since"] = round(now, 3)
        base["novig"]["main_last"] = round(main["cash"] + sum(float(p["cost"]) for p in main["positions"]), 2)
        base.setdefault("flows", {}).setdefault("novig", []).append([round(now, 3), base["novig"]["main_last"]])
        if persist:
            save_baseline(base)
    if main.get("ok") and base["novig"].get("main_since") is not None:
        led = [[round(t, 3), round(a, 2)] for t, a in main.get("ledger_flows", []) if t > base["novig"]["main_since"]]
        if led != base["novig"].get("ledger"):
            base["novig"]["ledger"] = led
            if persist:
                save_baseline(base)
    nb = base["novig"]
    if persist and main.get("ok") and nb.get("main_since") is not None and not nb.get("backfill"):
        try:
            bf = novig_backfill(cfg, base, main, now)
            nb["backfill"] = bf
            base.setdefault("adjust", {})["novig"] = round((base.get("adjust") or {}).get("novig", 0) + bf["life"], 2)
            nb["day_adjust"] = {"cycle": bf["cycle"], "amount": bf["day"]}
            save_baseline(base)
            print(f"novig backfill: life {bf['life']:+.2f}, today {bf['day']:+.2f} "
                  f"({bf['n_pos']} graded positions, {bf['ungraded']} closed but ungraded, other ledger {bf['other']:+.2f})")
        except Exception as e:
            errors["novig_backfill"] = f"{type(e).__name__}: {e}"[:200]
    flows_all = novig_flows(cfg, base, main)  # money moved in/out of Novig (not profit)
    if main.get("configured") is False or not main.get("ok"):
        if main.get("configured") is not False:
            errors["novig_main"] = main.get("err", "")[:200]

    # A disabled bot never enters the job loop, including its last-good fallback.
    jobs = {"btc": lambda: btc_section(cfg, base["btc"]["at"], now)}
    if include_mirror:
        jobs["mirror"] = lambda: mirror_section(cfg, base["mirror"]["at"], now, bot_order_ids(cfg), live_cache)
    jobs["novig"] = lambda: novig_section(cfg, base["novig"], hist, now, flows_all, main, history=persist)
    jobs["poly"] = lambda: poly_section(cfg, base["poly"]["at"], now, live_cache)
    jobs["underdog"] = lambda: underdog_section(now)
    for name, fn in jobs.items():
        try:
            out = fn()
            if name == "novig":
                out, changed = out
                if persist and changed:
                    save_baseline(base)
            if name in base:                           # Underdog keeps its own record, with no baseline
                apply_adjust(out, (base.get("adjust") or {}).get(name, 0), base[name]["at"], now)
                apply_lifetime_entries(out, base[name].get("lifetime_entries", []), now)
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

    # Kalshi account balance: the mirror's own read when it worked, else a direct balance read
    # (same account BitBot trades on), else the last good value marked old.
    mb = bots.get("mirror", {})
    if mb.get("ok") and mb.get("account_cash") is not None:
        kb = {"account_cash": mb["account_cash"], "account_positions": mb.get("account_positions")}
        last["kalshi_bal"] = kb
        kal = dict(kb, stale=False)
        if mb.get("balance_note"):
            errors["kalshi_balance"] = mb["balance_note"]
    else:
        try:
            kb = kalshi_balance_section(cfg)
            last["kalshi_bal"] = kb
            kal = dict(kb, stale=False)
        except Exception as e:
            errors["kalshi_balance"] = f"{type(e).__name__}: {e}"[:300]
            kal = dict(last["kalshi_bal"], stale=True) if last.get("kalshi_bal") else None

    point = {"t": round(now), "btc": None, "mirror": None, "novig": None, "poly": None, "nov_eq": None}
    # History keeps Novig profit BEFORE transfer corrections; the chart output below applies the current
    # transfer list, so a transfer logged late still fixes the whole line.
    nflows = [(t, a) for t, a in flows_all if t > base["novig"]["at"]]
    for k in bots:
        if bots[k].get("ok"):
            point[k] = bots[k]["_life_pnl"] + (sum(a for _, a in nflows) if k == "novig" else 0)
    if bots["novig"].get("ok"):
        point["nov_eq"] = bots["novig"]["_equity"]
    if persist:
        hist.append(point)
        hist = prune_history(hist, now)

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
        "balances": [x for x in (
            {"label": "Kalshi", "cash": kal["account_cash"], "positions": kal["account_positions"],
             "total": round(kal["account_cash"] + (kal["account_positions"] or 0), 2), "stale": kal["stale"]} if kal else None,
            bal("novig", "Novig"), bal("poly", "Polymarket"), bal("underdog", "Underdog")) if x],
        "baseline": {k: base[k]["at"] for k in bots if k in base},
        "total": aggregate_totals(bots),
        "bots": {k: {kk: vv for kk, vv in v.items() if not kk.startswith("_")} for k, v in bots.items()},
        "history": [[p["t"], p["btc"], p["mirror"] if include_mirror else None,
                     None if p["novig"] is None else round(p["novig"] - sum(a for t, a in nflows if t < p["t"]), 2),
                     p.get("poly")]
                    for p in hist],
        "errors": errors,
    }
    if persist:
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
    pt = lambda *a: datetime(*a, tzinfo=PT).timestamp()
    assert month_start(pt(2026, 12, 31, 23, 59)) == pt(2026, 12, 1) and month_start(pt(2027, 1, 1)) == pt(2027, 1, 1)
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
    o = apply_adjust({"stats": {"today": {"pnl": 1.0}, "ytd": {"pnl": 2.0}, "life": {"pnl": 3.0}}}, -77.28, now, now)
    assert o["stats"]["today"]["pnl"] == 1.0 and o["stats"]["ytd"]["pnl"] == -75.28 and o["stats"]["life"]["pnl"] == -74.28 and o["_life_pnl"] == -74.28
    assert apply_adjust({"stats": {"ytd": {"pnl": 1}, "life": {"pnl": 1}}}, 0, now, now)["stats"]["life"]["pnl"] == 1
    # novig: a $154.39 withdrawal must not look like a loss; a deposit must not look like a win
    fl = [(500.0, -154.39)]
    assert novig_pnl(100.0, 211.65, 254.39, 400.0, 100.0, fl) == (0.0 + round(100.0 - 254.39 + 154.39, 2), round(100.0 - 211.65 + 154.39, 2))
    assert novig_pnl(150.0, 100.0, 100.0, 400.0, 100.0, [(450.0, 50.0)]) == (0.0, 0.0)     # deposit only
    assert novig_pnl(160.0, 100.0, 100.0, 400.0, 100.0, [(450.0, 50.0)]) == (10.0, 10.0)   # deposit + real win
    assert novig_pnl(100.0, 100.0, 100.0, 400.0, 100.0, [(50.0, 99.0)]) == (0.0, 0.0)      # flow before baseline ignored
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
    ap.add_argument("--reset", choices=["btc", "mirror", "novig", "poly", "all"])
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--adjust", nargs=2, metavar=("BOT", "AMOUNT"),
                    help="add profit from before tracking began to Lifetime (and Year, during the year tracking began), e.g. --adjust novig 83.41 (btc | mirror | novig | poly)")
    ap.add_argument("--flow", nargs=2, metavar=("BOT", "AMOUNT"),
                    help="record money you moved INTO (+) or OUT of (-) the Novig account so it isn't counted as profit, "
                         "e.g. --flow novig -154.39")
    ap.add_argument("--flow-at", metavar="YYYY-MM-DD[THH:MM]", help="Pacific time the transfer happened (default: now)")
    a = ap.parse_args()
    if a.selftest:
        selftest()
        return
    cfg = load_config()
    if a.flow:
        bot, amt = a.flow[0].lower(), float(a.flow[1])
        if bot != "novig":
            raise SystemExit("--flow only applies to novig (BitBot's profit comes from its own ledger)")
        at = datetime.fromisoformat(a.flow_at).replace(tzinfo=PT).timestamp() if a.flow_at else time.time()
        b = load_baseline()
        b.setdefault("flows", {}).setdefault("novig", []).append([round(at, 3), amt])
        save_baseline(b)
        print(f"novig: recorded {amt:+.2f} at {datetime.fromtimestamp(at, PT):%Y-%m-%d %H:%M} Pacific. Not counted as profit/loss.")
        return
    if a.adjust:
        bot, amt = a.adjust[0].lower(), float(a.adjust[1])
        if bot not in ("btc", "mirror", "novig", "poly"):
            raise SystemExit("BOT must be btc, mirror, novig or poly")
        b = load_baseline()
        b.setdefault("adjust", {})[bot] = amt
        save_baseline(b)
        (HERE / "dashboard_history.json").write_text("[]")     # chart restarts so it matches the new totals
        print(f"{bot}: historical adjustment set to {amt:+.2f}. Chart history cleared. Adjustments now:", b["adjust"])
        return
    if a.reset:
        b = load_baseline()
        for k in (["btc", "mirror", "novig", "poly"] if a.reset == "all" else [a.reset]):
            b[k] = {"at": time.time()}
        if a.reset in ("novig", "all"):
            (b.get("flows") or {}).pop("novig", None)       # earlier transfers predate the new baseline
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
        msg = git_push(cfg["repo_dir"], ["data.json", "index.html"])  # index.html too, so page edits go live
    print(time.strftime("%H:%M:%S"), "data.json", msg, "| errors:", payload["errors"] or "none")


if __name__ == "__main__":
    main()
