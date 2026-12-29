"""Offline tests for encrypted publication and the independent live collection loop."""
import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from hashlib import pbkdf2_hmac

import dashboard_collector as dc
import firebase_publisher as fb
import underdog
from live_collector import refresh_local


def unlock(box):
    key = pbkdf2_hmac("sha256", b"test", base64.b64decode(box["salt"]), box["iter"])
    return json.loads(AESGCM(key).decrypt(base64.b64decode(box["iv"]), base64.b64decode(box["ct"]), None))


def sample():
    return {"generated": 100, "accountsChecked": 100, "history": [[100, 1, 2, 3]],
            "bots": {"btc": {"armed": True}}, "errors": {}, "baseline": {"btc": 1}}


class TestFeed(unittest.TestCase):
    def setUp(self):
        self.p = fb.Publisher()
        self.p.connection = MagicMock()
        self.p.connection.getresponse.return_value.status = 204
        auth = patch.object(fb, "authenticate", return_value={"idToken": "test", "expiresIn": "3600"})
        self.auth = auth.start()
        self.addCleanup(auth.stop)

    def send(self, payload):
        self.p.publish(payload, "test")
        method, url, body, _ = self.p.connection.request.call_args.args
        self.assertEqual(method, "PATCH")
        self.assertTrue(url.startswith("/dashboard.json?"))
        self.assertIn("print=silent", url)
        return json.loads(body)

    def test_incremental(self):
        payload = sample()
        first = self.send(payload)
        self.assertEqual(unlock(first["history"]), payload["history"])
        self.assertEqual(unlock(first["state"])["bots"], payload["bots"])
        tick = self.send(dict(payload, generated=115))
        self.assertEqual(tick, {"generated": 115, "accountsChecked": 100})
        changed = self.send(dict(payload, bots={"btc": {"armed": False}}))
        self.assertNotIn("history", changed)
        self.assertFalse(unlock(changed["state"])["bots"]["btc"]["armed"])
        self.auth.assert_called_once()

    def test_retry(self):
        self.send(sample())
        response = self.p.connection.getresponse.return_value
        response.status = 401
        with self.assertRaises(RuntimeError):
            self.send(dict(sample(), history=[]))
        response.status = 204
        self.assertIn("history", self.send(sample()))
        self.assertEqual(self.auth.call_count, 2)

    def test_requires_encryption(self):
        with self.assertRaises(ValueError):
            self.p.publish(sample(), "")
        self.auth.assert_not_called()

    def test_local_refresh(self):
        prior = sample()
        with patch.object(dc, "load_baseline", return_value={"btc": {"at": 1}}), \
             patch.object(dc, "btc_section", return_value={"stats": {"today": {"pnl": 2}}, "_secret": 42}):
            new = refresh_local({}, prior, 115)
        self.assertEqual(new["total"]["today"], 2)
        self.assertEqual(new["accountsChecked"], 100)
        self.assertNotIn("_secret", new["bots"]["btc"])
        self.assertEqual(prior, sample())

    def test_off_platform_profit_is_lifetime_only(self):
        entries = [{"source": "Other app", "amount": 25, "at": 100}]
        for timestamp in (99, 100, 115):
            fresh = {"stats": {key: {"pnl": 10, "wins": 1} for key in ("today", "ytd", "life")},
                     "account_cash": 30, "_equity": 40}
            dc.apply_adjust(fresh, 2, 1, timestamp)
            dc.apply_lifetime_entries(fresh, entries, timestamp)
            expected = 12 if timestamp < 100 else 37
            self.assertEqual(fresh["_life_pnl"], expected)
            self.assertEqual(fresh["stats"]["life"], {"pnl": expected, "wins": 1})
            self.assertEqual(fresh["stats"]["ytd"]["pnl"], 12)
            self.assertEqual(dc.aggregate_totals({"novig": fresh}), {"today": 10, "month": 0, "ytd": 12, "life": expected})
            self.assertEqual((fresh["account_cash"], fresh["_equity"]), (30, 40))
            if timestamp >= 100:
                self.assertIn("$25.00 from Other app", fresh["pnl_note"])

    def test_novig_parlays_are_rebuilt_from_the_ledger(self):
        won, lost, single = (f"00000000-0000-{v}000-8000-00000000000{i}" for i, v in enumerate((5, 5, 7)))
        row = lambda ref, amount, ts: {"ref": ref, "amount": str(amount), "ts": ts * 1000}
        fills = [row(won, -6, 100), row(won, -4, 101), row(lost, -9, 200), row(single, -5, 100)]
        pays = [row(won, 15, 300), row(single, 8, 300)]
        self.assertEqual(dc.novig_parlays(fills, pays, 400), [{"pnl": 5.0, "settledTs": 300000}])   # other still open
        late = 200 + dc.PARLAY_LOSS_AFTER
        self.assertEqual(dc.novig_parlays(fills, pays, late)[1], {"pnl": -9.0, "settledTs": 200000})
        pays.append(row(lost, 20, late))                                                          # paid late: a win
        self.assertEqual(dc.novig_parlays(fills, pays, late)[1]["pnl"], 11.0)

    def test_month_resets_at_midnight_pacific_on_the_first(self):
        ts = lambda *a: dc.datetime(*a, tzinfo=dc.PT).timestamp()
        started, first = ts(2026, 12, 4), ts(2027, 1, 1)
        rows = [(first - 1, 5.0), (first, 2.0)]
        self.assertEqual(dc.tally(rows, dc.periods(first - 1, started)[0])["month"]["pnl"], 7)
        self.assertEqual(dc.tally(rows, dc.periods(first + 60, started)[0])["month"]["pnl"], 2)
        items = [{"pnl": 1, "settledTs": (first - 1) * 1000}, {"pnl": -1, "settledTs": first * 1000}]
        self.assertEqual(dc.novig_wl(items, first + 60, started)["month"], [0, 1])

        def since(period, equity, base, hist, now, flows):
            return dc.novig_since(period, getattr(dc, period + "_start")(now), equity, base, hist, now, flows)

        base = {"at": started, "equity": 100}
        hist = [{"t": first - 60, "nov_eq": 130}, {"t": first + 60, "nov_eq": 135}]
        flows = [(started + 5, 20), (first + 90, 10)]
        for period in ("month", "year"):
            self.assertEqual(since(period, 130, base, [], first - 60, flows[:1]), (10, True))
            self.assertEqual(since(period, 145, base, hist, first + 120, flows), (5, True))
            self.assertEqual(since(period, 145, base, [], first + 180, flows), (5, False))   # chart cleared
            self.assertEqual(since(period, 145, {"at": started, "equity": 100}, [], first + 180, flows), (0, True))
        feb = dc.datetime(2027, 2, 2, tzinfo=dc.PT).timestamp()
        self.assertEqual(since("year", 150, base, [], feb, flows), (10, False))              # year outlives January

    def test_past_profit_leaves_year_after_the_year_tracking_began(self):
        ts = lambda *a: dc.datetime(*a, tzinfo=dc.PT).timestamp()
        for now, year in ((ts(2026, 12, 31, 23, 59), 12), (ts(2027, 1, 1), 10)):
            out = {"stats": {"ytd": {"pnl": 10}, "life": {"pnl": 10}}}
            dc.apply_adjust(out, 2, ts(2026, 12, 4), now)
            self.assertEqual((out["stats"]["ytd"]["pnl"], out["_life_pnl"]), (year, 12))

    def test_live_build_does_not_write(self):
        base = {k: {"at": 1} for k in ("btc", "mirror", "novig", "poly")}
        bot = {"stats": {}, "_life_pnl": 0, "account_cash": 0}
        with patch.object(dc, "load_baseline", return_value=base), \
             patch.object(Path, "exists", return_value=False), \
             patch.object(Path, "write_text", side_effect=AssertionError("unexpected write")), \
             patch.object(dc, "novig_main", return_value={"configured": False}) as main, \
             patch.object(dc, "novig_flows", return_value=[]), \
             patch.object(dc, "bot_order_ids", return_value=set()), \
             patch.object(dc, "btc_section", return_value=dict(bot)), \
             patch.object(dc, "mirror_section", return_value=dict(bot)), \
             patch.object(dc, "novig_section", return_value=(dict(bot, _equity=0), True)) as nv, \
             patch.object(dc, "poly_section", return_value=dict(bot)):
            payload = dc.build({"mirror_enabled": True}, live_cache={})
        self.assertFalse(main.call_args.kwargs["history"])
        self.assertFalse(nv.call_args.kwargs["history"])
        self.assertEqual(payload["errors"], {})
        self.assertEqual(payload["history"], [])

    def test_mirror_toggle_preserves_history_and_shared_account(self):
        def bot(pnl):
            return {"stats": {"today": {"pnl": pnl}, "life": {"pnl": 2*pnl}},
                    "_life_pnl": 2*pnl, "account_cash": 10}

        base = {k: {"at": 1} for k in ("btc", "mirror", "novig", "poly")}
        with tempfile.TemporaryDirectory() as folder, patch.object(dc, "HERE", Path(folder)), \
             patch.object(dc, "novig_main", return_value={"configured": False}), \
             patch.object(dc, "novig_flows", return_value=[]), \
             patch.object(dc, "bot_order_ids", return_value=set()) as ids, \
             patch.object(dc, "btc_section", return_value=bot(3)), \
             patch.object(dc, "mirror_section", return_value=bot(-10)) as mirror, \
             patch.object(dc, "kalshi_balance_section", return_value={"account_cash": 40, "account_positions": 2}) as wallet, \
             patch.object(dc, "novig_section", return_value=(dict(bot(4), _equity=10), False)), \
             patch.object(dc, "poly_section", return_value=bot(5)):
            dc.save_baseline(base)
            hist = Path(folder) / "dashboard_history.json"
            hist.write_text('[{"t":2,"btc":6,"mirror":-20,"novig":8}]')
            last = Path(folder) / "dashboard_lastgood.json"
            last.write_text(json.dumps({"mirror": bot(-10)}))
            for payload in [dc.build({}, 10), dc.build({}, 12, live_cache={})]:
                self.assertEqual(set(payload["bots"]), {"btc", "novig", "poly", "underdog"})
                self.assertNotIn("mirror", payload["baseline"])
                self.assertEqual(payload["total"], {"today": 12, "month": 0, "ytd": 0, "life": 24})
                self.assertEqual(payload["balances"][0]["total"], 42)
                self.assertEqual(payload["history"][0], [2, 6, None, 8, None])
                self.assertEqual(refresh_local({}, payload, 13)["total"], payload["total"])
            ids.assert_not_called()
            mirror.assert_not_called()
            self.assertEqual(wallet.call_count, 2)
            self.assertIn("mirror", json.loads(last.read_text()))
            self.assertEqual(dc.load_baseline(), base)
            restored = dc.build({"mirror_enabled": True}, 15, live_cache={})
            self.assertEqual(restored["total"], {"today": 2, "month": 0, "ytd": 0, "life": 4})
            self.assertEqual(restored["history"][0][2], -20)
            self.assertIsNone(restored["history"][1][2])
            self.assertIn("mirror", restored["bots"])

    def test_polymarket_profit_is_cash_in_minus_cash_out(self):
        def trade(t, dq, px, fee, sell=False, slug="m"):
            return {"kind": "trade", "t": t, "slug": slug, "dq": dq, "px": px, "fee": fee, "sell": sell, "label": slug}

        def settle(t, payout, slug="m"):
            return {"kind": "settle", "t": t, "slug": slug, "payout": payout, "label": slug}

        def closed(*events):
            return [(t, round(p, 2), how) for t, p, _, how in dc.poly_compute(events, 100)[0]]

        self.assertEqual(closed(trade(101, 10, .6, .1), settle(102, 10)), [(102, 3.9, "held to close")])
        self.assertEqual(closed(trade(101, -10, .6, .1), settle(102, 0)), [(102, -4.1, "held to close")])     # NO at 40c
        self.assertEqual(closed(trade(101, -10, .6, .1), trade(102, 10, .5, .1, True)), [(102, .8, "sold early")])
        self.assertEqual(closed(trade(101, -10, .6, 0), trade(102, 15, .5, 0), settle(103, 5)),               # flips to YES
                         [(103, 3.5, "held to close")])
        self.assertEqual(closed(trade(101, 10, .6, 0), trade(102, -4, .7, 0, True)), [])                      # still open
        self.assertEqual(closed(trade(99, 10, .6, 0), trade(101, -10, .7, 0, True), settle(102, 5)), [])      # from before
        self.assertEqual(dc.poly_compute([{"kind": "credit", "t": 101, "amount": 10}], 100), ([], [(101, 10)]))

    def test_polymarket_pending_withdrawal_leaves_the_balance_but_is_not_a_loss(self):
        raw = {"type": "ACTIVITY_TYPE_ACCOUNT_WITHDRAWAL", "accountBalanceChange": {
            "status": "ACCOUNT_BALANCE_CHANGE_STATUS_PENDING", "amount": {"value": "40.00"}, "createTime": "2026-12-26T18:46:11Z"}}
        event = dc.poly_event(raw)
        self.assertEqual((event["kind"], event["amount"]), ("withdrawing", 40.0))
        self.assertEqual(dc.poly_compute([event], 0), ([], []))
        raw["accountBalanceChange"]["status"] = "ACCOUNT_BALANCE_CHANGE_STATUS_COMPLETED"
        self.assertIsNone(dc.poly_event(raw))
        self.assertEqual(dc.poly_cash({"currentBalance": 150.5019, "buyingPower": 110.5019}, 0, 40.0), 110.5)
        self.assertEqual(dc.poly_cash({"currentBalance": 110.5019, "buyingPower": 110.5019}, 0, 40.0), 110.5)  # status lags
        self.assertEqual(dc.poly_cash({"currentBalance": 100, "buyingPower": 80}, 0, 0), 100)                # resting order
        self.assertEqual(dc.poly_cash({"currentBalance": 110, "buyingPower": 100}, 10, 0), 100)              # open NO bet

    def test_polymarket_resting_sell_uses_the_price_of_the_side_held(self):
        order = {"marketSlug": "m", "intent": "ORDER_INTENT_SELL_SHORT", "price": {"value": "0.05"}, "leavesQuantity": 10}
        self.assertEqual(dc.poly_auto_sell([order], "m", -10, 7), {"text": "Auto-sell 10 at 95%", "profit": 2.5})
        self.assertIsNone(dc.poly_auto_sell([order], "m", 10, 7))

    def test_polymarket_live_cache_reads_only_new_pages(self):
        def page(ids, more):
            return 200, {"activities": [{"type": "ACTIVITY_TYPE_REFERRAL_BONUS", "accountBalanceChange": {
                "transactionId": str(i), "createTime": f"2026-12-20T00:00:{i:02}Z", "amount": {"value": "1"},
                "status": "ACCOUNT_BALANCE_CHANGE_STATUS_COMPLETED"}} for i in ids], "nextCursor": more, "eof": not more}

        me, cache = MagicMock(), {}
        me.get.side_effect = [page([4, 3], "a"), page([2, 1], "")]
        self.assertEqual(len(dc.poly_events(me, 0, cache)), 4)
        me.get.side_effect = [page([5, 4], "a")]
        self.assertEqual(len(dc.poly_events(me, 0, cache)), 5)
        me.get.side_effect = [(500, "")]
        with self.assertRaises(RuntimeError):
            dc.poly_events(me, 0)

    def test_underdog_typed_entries(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(dc, "HERE", Path(folder)), patch("builtins.print"):
            now = dc.time.time()
            self.assertIsNone(dc.underdog_section(now)["account_cash"])
            underdog.save(folder, {"balance": None, "entries": [], "past": [{"amount": 500.0, "at": now - 9 * 86400}]})

            def run(at, *args):
                with patch.object(underdog.time, "time", return_value=at):
                    underdog.main(list(args), folder)
            run(now - 50, "add", "Before the balance", "--stake", "5", "--pays", "15")
            run(now - 40, "balance", "$100")
            run(now - 30, "add", "Winner", "--stake", "10", "--pays", "60")
            run(now - 30, "add", "Refund", "--stake", "20", "--pays", "40")
            run(now - 20, "settle", "2", "60")
            run(now - 20, "settle", "3", "20")
            run(now - 10, "settle", "1", "0")
            run(now - 10, "add", "Open", "--stake", "7", "--pays", "21")
            out = dc.underdog_section(now)
            self.assertEqual(out["account_cash"], 143)               # 100 - 10 - 20 + 60 + 20 - 7
            self.assertEqual(out["stats"]["life"], {"pnl": 545.0, "wins": 1, "losses": 1, "pct": 50.0})
            self.assertEqual([p["bet"] for p in out["open"]], ["Open"])
            with self.assertRaises(SystemExit):                      # already part of the earlier profit
                run(now, "add", "Old", "--stake", "1", "--pays", "2", "--at", "2020-01-01T12:00")
                run(now, "settle", "5", "2", "--at", "2020-01-02T12:00")


if __name__ == "__main__":
    unittest.main()
