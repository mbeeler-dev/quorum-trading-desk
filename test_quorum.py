"""Offline checks: python3 test_quorum.py"""
import tempfile, time, unittest, urllib.error
from pathlib import Path
import quorum as q

NOW = 1_800_000_000.0

def pair(a="A", price=0.001, liq=50000, **kw):
    p = {"chainId": "solana", "dexId": "pumpswap", "url": "u", "baseToken": {"address": a, "symbol": a}, "priceUsd": str(price), "marketCap": 1e6,
         "liquidity": {"usd": liq}, "pairCreatedAt": (NOW - 7200) * 1000, "txns": {"m5": {"buys": 60, "sells": 40}, "h1": {"buys": 600, "sells": 400}},
         "volume": {"m5": 5000, "h1": 60000}, "priceChange": {"m5": 2, "h1": 20}, "info": {"websites": [{}], "socials": [{}]}}
    p.update(kw); return p

def report(**kw):
    r = {"creatorBalance": 0, "token": {"supply": 1e9, "mintAuthority": None, "freezeAuthority": None}, "mintAuthority": None, "freezeAuthority": None,
         "topHolders": [{"owner": "POOL", "address": "x", "pct": 70}, {"owner": "h", "address": "y", "pct": 3}], "knownAccounts": {"POOL": {"type": "AMM"}},
         "score_normalised": 1, "rugged": False, "totalHolders": 2000, "graphInsidersDetected": 0, "creatorTokens": None, "markets": [{"lp": {"lpLockedPct": 100}}]}
    r.update(kw); return r

REAL_PAIRS, REAL_LATEST = q.fetch_pairs, q.latest_coins

class Net(unittest.TestCase):
    def setUp(self):
        self.calls, self.notes = [], []; self.keep = q.open_url, q.note_problem, q.time.sleep
        q.note_problem = self.notes.append; q.time.sleep = lambda s: None
    def tearDown(self): q.open_url, q.note_problem, q.time.sleep = self.keep
    def use(self, f):
        def g(url): self.calls.append(url); return f(url, len(self.calls))
        q.open_url = g
    def test_retry_recovers(self):
        def f(u, n):
            if n < 3: raise TimeoutError("slow")
            return [1]
        self.use(f); self.assertEqual(q.get_json("https://h/a/b"), [1]); self.assertIn("recovered", self.notes[-1])
    def test_404_not_retried(self):
        def f(u, n): raise urllib.error.HTTPError(u, 404, "no", {}, None)
        self.use(f); self.assertRaises(OSError, q.get_json, "https://h/a/b"); self.assertEqual(len(self.calls), 1)
    def test_one_list_down(self):
        def f(u, n):
            if "boosts" in u: raise TimeoutError()
            return [{"chainId": "solana", "tokenAddress": u[-30:]}]
        self.use(f); got = REAL_LATEST(); self.assertEqual(len(got), 3); self.assertEqual(sorted(got.values()), ["active", "promoted", "promoted"])
    def test_one_batch_down(self):
        xs = [f"c{i}" for i in range(70)]
        def f(u, n):
            if "c30," in u: raise ValueError("bad json")
            return [pair(a) for a in u.split("/")[-1].split(",")]
        self.use(f); best, failed = REAL_PAIRS(xs); self.assertEqual((len(best), len(failed)), (40, 30))
    def test_all_down_stops_early(self):
        def f(u, n): raise TimeoutError()
        self.use(f); self.assertRaises(OSError, REAL_PAIRS, [f"c{i}" for i in range(300)]); self.assertEqual(len(self.calls), 6)

class T(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(); self.path = Path(self.dir.name) / "state.json"
        self.pairs, self.reports, self.new, self.raw, self.down, self.asked_reports = {"A": pair()}, {"A": report()}, {"A": "promoted"}, [], set(), []
        q.latest_coins = lambda: dict(self.new); q.raw_launches = lambda: list(self.raw)
        q.fetch_pairs = lambda xs, tries=3: ({a: self.pairs[a] for a in xs if a in self.pairs and a not in self.down}, self.down & set(xs))
        def rep(a):
            self.asked_reports.append(a); r = self.reports.get(a)
            if isinstance(r, Exception): raise r
            return r
        q.fetch_report = rep
        self.cfg = {**q.CONFIG, "report_pause": 0, "raw_every": 1, "account_exit": "chart", "bet_by_votes": {11: 1.5, 12: 2.0}}
        self.e = q.Engine(self.cfg, self.path); self.e.s["round_start"] = NOW
    def tearDown(self): self.dir.cleanup()
    def acc(self, k="strict"): return self.e.s["accounts"][k]
    def run_to(self, start, end, step=30):
        for t in range(start, end + 1, step): self.e.scan(NOW + t)
    def rows(self): return self.e.s["rows"]

    # ----- voting and accounts -----
    def test_pool_not_counted_as_holder(self): self.assertEqual(q.report_fields(report())["top10"], 3)
    def test_good_coin_enters_both_accounts(self):
        self.e.scan(NOW)
        for k in ("strict", "medium"): self.assertIn("A", self.acc(k)["positions"]); self.assertTrue(99 < self.e.equity(k) < 100)
    def test_nine_votes_is_medium_only(self):
        self.reports["A"] = report(totalHolders=100, graphInsidersDetected=50, creatorTokens=[1] * 9); self.e.scan(NOW)
        self.assertEqual(self.e.s["coins"]["A"]["yes"], 9); self.assertFalse(self.acc()["positions"]); self.assertIn("A", self.acc("medium")["positions"])
    def test_veto_beats_eleven_yes(self):
        self.reports["A"] = report(mintAuthority="x"); self.e.scan(NOW); self.assertEqual(self.e.s["coins"]["A"]["yes"], 11)
        self.assertFalse(self.acc()["positions"] or self.acc("medium")["positions"])
    def test_bets_grow_with_agreement(self):
        cases = {"A": report(), "B": report(totalHolders=100), "C": report(totalHolders=100, graphInsidersDetected=50), "D": report(totalHolders=100, graphInsidersDetected=50, creatorTokens=[1] * 9)}
        self.new = {a: "promoted" for a in cases}; self.reports = cases
        for a in cases: self.pairs[a] = pair(a)
        self.e.scan(NOW); P = self.acc("medium")["positions"]; self.assertEqual([P[a]["yes"] for a in "ABCD"], [12, 11, 10, 9])
        for a, share in zip("ABCD", (0.10, 0.075, 0.05, 0.05)): self.assertAlmostEqual(P[a]["paid"], 100 * share, delta=0.12)
        self.pairs["A"] = pair("A", price=0.0005); self.e.watch(NOW + 10); c = self.acc("medium")["closed"][0]; self.assertAlmostEqual(c["flat_pnl"], c["pnl"] / 2, places=2)
        v = self.e.view("medium")["bets"]; self.assertEqual(v["n"], 1); self.assertLess(v["extra"], -2)
    def test_never_bets_more_than_cash(self):
        self.acc()["cash"] = 6.0; self.acc()["positions"]["Z"] = {**q.new_trade({"symbol": "Z", "url": "", "price": 1.0, "depth": 1e7}, 94, NOW, self.cfg)}; self.pairs["Z"] = pair("Z", price=1.0, liq=1e7)
        self.e.scan(NOW); self.assertGreaterEqual(self.acc()["cash"], 0); self.assertLessEqual(self.acc()["positions"]["A"]["paid"], 6.0)
    def test_slots(self):
        self.new = {a: "promoted" for a in "ABCDEFGHIJ"}
        for a in self.new: self.pairs[a], self.reports[a] = pair(a), report()
        self.e.scan(NOW); self.assertEqual((len(self.acc()["positions"]), len(self.acc("medium")["positions"])), (4, 8))
        again = q.Engine(self.cfg, self.path)
        for k in q.ACCOUNTS: self.assertAlmostEqual(again.equity(k), self.e.equity(k))
    def test_accounts_are_separate(self):
        self.acc()["cash"] = self.acc()["start_cash"] = 1.0; self.e.scan(NOW); self.assertFalse(self.acc()["positions"]); self.assertIn("A", self.acc("medium")["positions"])
    def test_daily_loss_stop(self):
        self.acc()["curve"] = [[NOW - 100, 130.0]]; self.e.scan(NOW); self.assertFalse(self.acc()["positions"]); self.assertTrue(self.acc("medium")["positions"])
    # ----- re-checks -----
    def test_coin_gets_bought_on_a_later_look(self):
        self.pairs["A"] = pair(pairCreatedAt=(NOW - 60) * 1000, liquidity={"usd": 15000}, priceChange={"m5": 40, "h1": 40}); self.e.scan(NOW); self.assertFalse(self.acc()["positions"])
        self.pairs["A"] = pair(); self.e.scan(NOW + 300); self.assertFalse(self.acc()["positions"])
        self.e.scan(NOW + 600); p = self.acc()["positions"]["A"]; self.assertEqual(p["chk"], 1)
        T = list(self.e.s["trades"].values()); self.assertEqual(len(T), 2); self.assertIn("Strict", T[1]["plans"]); self.assertNotIn("Everything", T[1]["plans"])
    def test_one_buy_per_coin(self):
        self.run_to(0, 7200); n = [p for t in self.rows() for p in t["plans"]]; self.assertEqual(len(n), len(set(n)))
        for k in q.ACCOUNTS: self.assertEqual(len(self.acc(k)["closed"]) + len(self.acc(k)["positions"]), 1)
    def test_rechecks_stop_after_six_hours(self):
        self.run_to(0, 7 * 3600, 300); self.assertFalse(any(c["next"] for c in self.e.s["coins"].values())); self.run_to(8 * 3600, 8 * 3600); self.assertNotIn("A", self.e.s["coins"]); self.assertIn("A", self.e.s["seen"])
    def test_weak_coin_reuses_its_report(self):
        self.pairs["A"] = pair(liq=3000, txns={"m5": {"buys": 1, "sells": 2}, "h1": {"buys": 9, "sells": 5}}, volume={"m5": 1, "h1": 900}, dexId="pumpfun")
        self.run_to(0, 3600); self.assertEqual(len(self.asked_reports), 1); self.assertGreater(self.e.s["coins"]["A"]["chk"], 4)
    def test_good_coin_gets_a_new_report(self): self.run_to(0, 1800); self.assertGreaterEqual(len(self.asked_reports), 3)
    def test_report_trouble(self):
        self.reports["A"] = urllib.error.HTTPError("u", 429, "slow", {}, None); self.e.scan(NOW); self.assertNotIn("A", self.e.s["coins"])
        self.reports["A"] = OSError("down"); self.e.scan(NOW + 30); self.e.scan(NOW + 60); self.assertNotIn("A", self.e.s["coins"])
        self.e.scan(NOW + 90); self.assertFalse(self.e.s["coins"]["A"]["votes"]["rug"][0]); self.assertFalse(self.acc()["positions"])
    def test_raw_waits_and_dead_raw_is_dropped(self):
        self.new = {}; self.raw = ["A"]; self.e.scan(NOW); self.assertFalse(self.e.s["coins"]); self.raw = []
        self.pairs["A"] = pair(volume={"m5": 0, "h1": 100}); self.e.scan(NOW + 301); c = self.e.s["coins"]["A"]; self.assertEqual((c["src"], c["next"]), ("raw", None))
        self.e.scan(NOW + 4000); self.assertNotIn("A", self.e.s["seen"]); self.new = {"A": "promoted"}; self.e.scan(NOW + 4030); self.assertEqual(self.e.s["coins"]["A"]["src"], "promoted")
    # ----- exits, journal, scoring -----
    def test_gap_fills_below_stop(self):
        self.e.scan(NOW); self.pairs["A"] = pair(price=0.0004); self.e.watch(NOW + 10); c = self.acc()["closed"][0]; self.assertLess(c["pnl"], -0.55 * c["paid"]); self.assertAlmostEqual(c["lo"], -0.6)
    def ride(self, path, flow=lambda t: (60, 40, 5000), every=10, end=3600):
        """Walk the price along path(seconds) and return when and why the Strict account sold."""
        self.e.scan(NOW)
        for t in range(every, end + 1, every):
            b, s, v = flow(t); self.pairs["A"] = pair(price=0.001 * path(t), txns={"m5": {"buys": b, "sells": s}, "h1": {"buys": 600, "sells": 400}}, volume={"m5": v, "h1": 60000})
            self.e.watch(NOW + t)
            if self.acc()["closed"]: return t, self.acc()["closed"][0]
        return None, None
    def test_journal_adds_up(self):
        t, c = self.ride(lambda t: 1 + t / 1000 if t <= 600 else 1.6 - (t - 600) / 300)
        self.assertIn("profit guard", c["why"]); self.assertAlmostEqual(c["hi"], 0.6, places=2); self.assertAlmostEqual(self.acc()["cash"], 100 + c["pnl"]); self.assertGreater(c["pnl"], 0); self.assertTrue(0.03 < c["cost"] < 0.1)
        gross = c["line"][-1][1] / c["entry"] - 1; self.assertAlmostEqual(gross - c["cost"], c["pnl"] / c["paid"]); self.assertNotIn("line", (self.path.parent / "journal.csv").read_text())
    # ----- the live settings: fixed rules, flat bets -----
    def fixed(self):
        self.cfg = {**q.CONFIG, "report_pause": 0, "raw_every": 1}; self.e = q.Engine(self.cfg, self.path); self.e.s["round_start"] = NOW
    def test_live_settings_bet_flat(self):
        self.fixed(); self.e.scan(NOW); p = self.acc()["positions"]["A"]; self.assertEqual(p["yes"], 12); self.assertAlmostEqual(p["paid"], 5.0)
    def test_live_settings_sell_half_then_trail(self):
        self.fixed(); t, c = self.ride(lambda t: 1 + t / 1000 if t <= 800 else 1.8 - (t - 800) / 500)
        self.assertIn("trailing stop", c["why"]); self.assertGreater(c["pnl"], 0); self.assertAlmostEqual(self.acc()["cash"], 100 + c["pnl"])
        leg = next(iter(self.e.s["trades"].values()))["legs"]; self.assertEqual(leg["current"]["why"], c["why"]); self.assertIn("chart", leg)
    def test_live_settings_ignore_chart_signs(self):
        self.fixed(); t, c = self.ride(lambda t: max(0.8, 1 - t / 6000), flow=lambda t: (30, 60, max(500, 5000 - 8 * t))); self.assertEqual(t, 3600); self.assertIn("time limit", c["why"])
    def test_live_settings_stop(self):
        self.fixed(); t, c = self.ride(lambda t: 0.7); self.assertEqual(t, 10); self.assertIn("stop loss", c["why"]); self.assertEqual(self.e.view()["exit"], "current")
    def test_open_chart_trade_survives_the_switch(self):
        self.ride(lambda t: 1.1, end=600); held = self.acc()["cash"]; self.e.save(); self.cfg = {**self.cfg, "account_exit": "current"}; self.e = q.Engine(self.cfg, self.path)
        self.assertEqual(self.acc()["cash"], held); self.e.watch(NOW + 620); self.assertIn("A", self.acc()["positions"]); self.e.watch(NOW + 3601); self.assertIn("time limit", self.acc()["closed"][0]["why"])
    # ----- dip account -----
    def walk(self, path, end, start=0):
        for t in range(start, end + 1, 30): self.pairs["A"] = pair(price=0.001 * path(t)); self.e.scan(NOW + t)
    def test_dip_waits_for_half_an_hour_then_buys_flat(self):
        self.walk(lambda t: 1.0, 1770); self.assertFalse(self.acc("dip")["positions"]); self.walk(lambda t: 1.0, 1860, 1800)
        p = self.acc("dip")["positions"]["A"]; self.assertAlmostEqual(p["paid"], 5.0); self.assertAlmostEqual(self.acc("dip")["cash"], 95.0)
    def test_dip_does_not_chase(self): self.walk(lambda t: 1 + t / 6000, 3600); self.assertFalse(self.acc("dip")["positions"] or self.acc("dip")["closed"])
    def test_dip_needs_trading(self):
        for t in range(0, 2400, 30): self.pairs["A"] = pair(volume={"m5": 500, "h1": 60000}); self.e.scan(NOW + t)
        self.assertFalse(self.acc("dip")["positions"])
    def test_dip_obeys_the_rug_filter_and_slots(self):
        self.reports["A"] = report(mintAuthority="x"); self.walk(lambda t: 1.0, 2400); self.assertFalse(self.acc("dip")["positions"])
        self.reports["A"] = report(); self.e.reports.clear(); self.e.acfg["dip"]["max_open"] = 0; self.walk(lambda t: 1.0, 2700, 2430); self.assertFalse(self.acc("dip")["positions"])
    def test_dip_sells_everything_at_25(self):
        self.walk(lambda t: 1.0, 1860); self.pairs["A"] = pair(price=0.00126); self.e.watch(NOW + 1870); c = self.acc("dip")["closed"][0]
        self.assertIn("profit target", c["why"]); self.assertGreater(c["pnl"], 0.7); self.walk(lambda t: 1.0, 4000, 1890); self.assertEqual(len(self.acc("dip")["closed"]), 1); self.assertFalse(self.acc("dip")["positions"])
        self.assertEqual(self.e.view("dip")["exit"], "quick")
    def test_dip_hole_in_the_chart_blocks_it(self):
        self.walk(lambda t: 1.0, 900); self.walk(lambda t: 1.0, 2400, 1500); self.assertFalse(self.acc("dip")["positions"])
    def test_dip_is_added_to_a_saved_run(self):
        import json
        self.e.scan(NOW); self.e.save(); d = json.loads(self.path.read_text()); del d["accounts"]["dip"]; self.path.write_text(json.dumps(d)); e = q.Engine(self.cfg, self.path)
        self.assertEqual(e.s["accounts"]["dip"]["cash"], 100.0); self.assertEqual(e.s["accounts"]["strict"]["cash"], self.acc()["cash"]); json.dumps(e.view("dip"))
    # ----- chart exit -----
    def test_rides_a_healthy_trend_past_one_hour(self):
        t, c = self.ride(lambda t: 1 + t / 3600, end=7200); self.assertIsNone(t); self.assertGreater(self.acc()["positions"]["A"]["move"], 1.9)
    def test_profit_guard_beats_waiting_for_the_stop(self):
        t, c = self.ride(lambda t: 1 + t / 1500 if t <= 600 else max(0.5, 1.4 - (t - 600) / 400)); self.assertGreater(c["pnl"], 0); self.assertLess(t, 720)
    def test_one_blip_does_not_sell(self):
        t, c = self.ride(lambda t: 0.93 if t == 600 else 1.0 + 0.002 * (t // 60 % 2), flow=lambda t: (40, 80, 5000) if t == 600 else (60, 40, 5000), end=1800); self.assertIsNone(t)
    def test_slow_fade_sells_before_the_stop(self):
        t, c = self.ride(lambda t: 1 - t / 6000, flow=lambda t: (30, 60, max(500, 5000 - 8 * t))); self.assertIn("more sellers", c["why"]); self.assertGreater(c["lo"], -0.2)
    def test_early_wobble_is_held(self):
        # prices are already known when it buys, and the chart looks bad in the first minutes, then recovers
        self.reports["A"] = report(rugged=True); self.e.scan(NOW - 601); self.reports["A"] = report(); self.e.reports.clear()
        for t in range(-590, 0, 10): self.e.watch(NOW + t)
        t, c = self.ride(lambda t: 1 - t / 3000 if t < 240 else 0.92 + (t - 240) / 5000, flow=lambda t: (30, 60, 5000) if t < 240 else (60, 30, 5000), end=1200); self.assertIsNone(t); self.assertIn("A", self.acc()["positions"])
    def test_pause_is_shown(self):
        self.acc()["curve"] = [[NOW - 100, 130.0]]; self.e.scan(NOW); self.assertTrue(self.e.view()["paused"]); self.assertFalse(self.e.view("medium")["paused"])
    def test_flat_coin_is_let_go(self):
        t, c = self.ride(lambda t: 1.0); self.assertIn("no new high in 45", c["why"]); self.assertEqual(t, 2700)
    def test_stop_works_before_the_chart_is_ready(self):
        t, c = self.ride(lambda t: 0.6); self.assertEqual(t, 10); self.assertIn("stop loss", c["why"])
    def test_four_hour_cap(self):
        t, c = self.ride(lambda t: 1 + t / 20000, end=15000); self.assertIn("4 hour", c["why"]); self.assertEqual(t, 14400)
    def test_restart_needs_fresh_prices_again(self):
        self.ride(lambda t: 1.0, end=600); e = q.Engine(self.cfg, self.path); p = e.s["accounts"]["strict"]["positions"]["A"]; e.watch(NOW + 620); self.assertFalse(p["look"]["ready"])
    def test_both_accounts_and_the_lab_use_it(self):
        self.ride(lambda t: 1 - t / 6000, flow=lambda t: (30, 60, max(500, 5000 - 8 * t))); m = self.acc("medium")["closed"][0]; leg = next(iter(self.e.s["trades"].values()))["legs"]
        self.assertEqual(m["why"], self.acc()["closed"][0]["why"]); self.assertEqual(leg["chart"]["why"], m["why"]); self.assertNotIn("ret", leg["current"])
    def test_trades_from_before_the_chart_exit(self):
        self.e.scan(NOW); del self.e.s["trades"]["1"]["legs"]["chart"]
        for p in (self.acc()["positions"]["A"],): [p.pop(k, None) for k in ("peak_t", "v_peak", "look", "line")]
        self.e.s["version"] = 6; self.e.save(); self.e = q.Engine(self.cfg, self.path); self.assertEqual(self.e.s["version"], 7)
        self.run_to(30, 14430); self.assertNotIn("chart", self.rows()[0]["exits"]); self.assertEqual(self.e.view()["lab"]["exits"][0]["groups"][0]["n"], 0); self.assertEqual(len(self.acc()["closed"]), 1)
    def test_four_exits_differ_as_designed(self):
        path = [(60, 0.0008), (600, 0.0013), (1200, 0.001), (3600, 0.001), (7200, 0.0014), (14400, 0.0014)]; self.e.scan(NOW); t = 30
        for end, x in path:
            while t <= end: self.pairs["A"] = pair(price=x if t == end or t > 14000 else float(self.pairs["A"]["priceUsd"])); self.e.scan(NOW + t); t += 30
        x = self.rows()[0]["exits"]; self.assertLess(x["tight"], -0.2); self.assertTrue(0.2 < x["quick"] < 0.3); self.assertTrue(-0.1 < x["current"] < 0); self.assertGreater(x["long"], 0.3)
        self.assertNotIn("1", self.e.s["trades"]); self.assertTrue((self.path.parent / "lab-trades.csv").exists())
    def test_scores_wait_for_the_hour(self):
        self.e.scan(NOW); self.pairs["A"] = pair(price=0.0005); self.run_to(30, 3570); self.assertFalse(self.rows()); self.run_to(3600, 3600); self.assertEqual(len(self.rows()), 1); self.assertIsNone(self.rows()[0]["exits"])
    def test_sleep_gap_is_not_graded(self):
        self.e.scan(NOW); self.e.scan(NOW + 9000); self.assertTrue(self.rows()[0]["late"]); self.assertEqual(self.e.view()["lab"]["done"], 1 - 1)
    def test_gap_after_first_hour_keeps_the_score(self):
        self.run_to(0, 3600); self.e.scan(NOW + 15000); r = self.rows()[0]; self.assertFalse(r["late"]); self.assertIsNone(r["exits"])
    def test_outage_is_not_a_loss(self):
        self.e.scan(NOW); self.down = {"A"}; self.run_to(30, 1200); self.assertIn("A", self.acc()["positions"]); self.down = set(); self.e.scan(NOW + 1230); self.assertIn("A", self.acc()["positions"])
    def test_vanished_coin_is_a_loss(self):
        self.e.scan(NOW); self.pairs.clear(); self.run_to(30, 240); self.assertIn("A", self.acc()["positions"]); self.run_to(270, 3600); self.assertEqual(self.acc()["closed"][0]["got"], 0); self.assertEqual(self.rows()[0]["ret"], -1)
    def test_trap_and_quiet(self):
        n = lambda b: {"m5": {"buys": 0, "sells": 0}, "h1": {"buys": b, "sells": 0}}
        self.e.scan(NOW); self.pairs["A"] = pair(txns=n(0)); self.run_to(30, 3600); self.assertGreater(self.rows()[0]["ret"], -0.1)
        self.pairs["B"], self.reports["B"], self.new = pair("B"), report(), {"B": "active"}; self.e.scan(NOW + 3630); self.pairs["B"] = pair("B", price=0.01, txns=n(600)); self.run_to(3660, 7260, 30)
        self.assertEqual([r["ret"] for r in self.rows() if r["a"] == "B"][0], -1)
    def test_pool_pulled(self): self.e.scan(NOW); self.pairs["A"] = pair(liq=10); self.e.watch(NOW + 10); self.assertIn("pool", self.acc()["closed"][0]["why"])
    def test_curve_depth(self):
        p = pair(dexId="pumpfun", liquidity=None, priceNative="0.00000005644", priceUsd="0.000003361", quoteToken={"symbol": "SOL"})
        self.assertAlmostEqual(q.depth(p), 2 * 42.62 * 59.55, delta=15); self.assertEqual(q.depth(pair(dexId="other", liquidity=None)), 0)
    def test_watch_saves_sales(self):
        import json
        self.e.scan(NOW); self.pairs["A"] = pair(price=0.0007); self.e.watch(NOW + 10); self.assertEqual(len(json.loads(self.path.read_text())["accounts"]["strict"]["closed"]), 1)
    def test_upgrade_from_v5(self):
        import json
        pos = {"symbol": "P", "url": "", "opened": NOW, "paid": 5.0, "got": 0.0, "tokens": 4700.0, "entry": 0.001, "price": 0.001, "peak": 0.0012, "liq": 50000, "liq0": 50000, "half": False, "move": 0.0}
        row = {"a": "r", "s": "r", "t": NOW, "src": "raw", "yes": 3, "no": ["rug"], "up": 0, "ok": False, "ret": -0.1, "why": "", "final": 0, "late": False}
        j = {"t": time.time() - 600, "src": "promoted", "symbol": "A", "url": "", "price": 0.001}
        old = {"version": 5, "started": NOW, "cash": 98.9, "start_cash": 100.0, "positions": {"P": pos}, "closed": [{"address": "Z", "pnl": 3.9, "opened": 1, "closed": 2, "symbol": "Z", "why": "x", "paid": 5, "got": 8.9}], "curve": [[NOW, 103.9]], "log": [],
               "waiting": {}, "rows": [row], "judged": {"A": j, "R": {**j, "src": "raw"}}}
        self.path.write_text(json.dumps(old)); e = q.Engine(self.cfg, self.path); s = e.s["accounts"]
        self.assertEqual((s["strict"]["cash"], len(s["strict"]["closed"]), s["medium"]["cash"]), (98.9, 1, 100.0)); self.assertEqual(list(e.s["coins"]), ["A"]); self.assertIn("A", e.s["seen"])
        self.assertTrue(e.s["previous"]); self.assertTrue((self.path.parent / "state-before-v6.json").exists()); self.pairs["P"] = pair("P", price=0.0005); e.watch(time.time()); self.assertEqual(len(s["strict"]["closed"]), 2)
        for k in q.ACCOUNTS: json.dumps(e.view(k))
        self.assertEqual(len(q.Engine(self.cfg, self.path).s["accounts"]["strict"]["closed"]), 2)
    def test_big_orders_move_thin_pools(self): self.assertLess(q.sell(20000 / 0.001, 0.001, 23500, q.CONFIG), 8000)

if __name__ == "__main__": unittest.main()
