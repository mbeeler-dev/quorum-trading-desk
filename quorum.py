#!/usr/bin/env python3
"""Quorum: a 12-agent paper-trading committee for new Solana coins.

Run:   python3 quorum.py            then open http://127.0.0.1:8787
Data:  DexScreener (prices, volume) and RugCheck (holder and contract risk). Both free, no key.

PAPER MONEY ONLY. There is no wallet, private key or order code anywhere in this file.
Needs Python 3.9+ and nothing else.
"""
import argparse
import csv
import hashlib
import http.client
import json
import os
import random
import ssl
import statistics
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent

CONFIG = {
    "bankroll": 100.0,        # starting paper dollars
    "votes_needed": 10,       # out of 12 (the Medium account overrides this, see ACCOUNTS)
    "risk_per_trade": 0.05,   # share of equity per position
    "bet_by_votes": {},       # flat bets. {11: 1.5, 12: 2.0} bets 7.5% at 11 votes and 10% at 12
    "account_exit": "current",  # how the accounts sell, a key from EXITS: "current" = fixed rules, "chart" = chart reading
    "max_open": 4,
    "daily_loss_stop": 0.15,  # no new entries after losing this share in 24 h
    "stop_loss": -0.25,
    "take_half_at": 0.50,
    "trail_from_peak": 0.25,  # active once half is sold
    "max_hold_min": 60,
    # Chart exit. Runs in the lab, and in the accounts if account_exit is "chart". No one can know the top in advance: this reacts to the chart.
    "chart_warmup": 180,      # seconds of prices needed before the chart is trusted
    "chart_min_hold": 5,      # minutes before warning signs can sell, so a wobble does not waste the costs just paid
    "chart_signals": 3,       # sell when this many of the 5 warning signs agree
    "chart_confirm": 15,      # and they last this many seconds
    "chart_protect": 0.15,    # once a trade has been up this much, guard the profit
    "chart_stall_min": 45,    # sell if there is no new high for this long
    "chart_max_min": 240,     # never hold longer than this
    # Cost assumptions. Raise them if you want to be stricter.
    "fee_pct": 0.01,          # pool fee per side
    "slippage_pct": 0.01,     # price moving before the fill, per side
    "network_fee": 0.03,      # dollars per swap
    # Dip account: buys near a 30 minute low instead of by votes. See CHANGES.md for the chart study behind it.
    "dip_minutes": 30,        # how much chart it needs
    "dip_above_low": 0.04,    # buy within this share of the lowest price in that time
    "dip_volume": 3000,       # and only if at least this many dollars traded in the last 15 minutes
    "scan_seconds": 30,       # look for new coins
    "watch_seconds": 10,      # re-price open trades and apply the exits
    "gone_after": 300,        # seconds without a price before a coin is written to zero
    "reports_per_scan": 10,
    "recheck_min": 10,        # vote again on a coin this often
    "recheck_hours": 6,       # and stop after this long
    # Risk lab: every coin gets its own pretend trade, good or bad
    "lab_stake": 5.0,
    "raw_every": 2,           # sample one unpromoted launch every this many scans
    "raw_min_age": 5,         # minutes old before a raw launch is judged
}


# ---------- market data ----------
def _ssl_context():
    ctx = ssl.create_default_context()
    # python.org builds on macOS can ship without root certificates
    if not ctx.cert_store_stats().get("x509_ca") and os.path.exists("/etc/ssl/cert.pem"):
        ctx.load_verify_locations("/etc/ssl/cert.pem")
    return ctx


SSL = _ssl_context()


def note_problem(text):
    """Keep network trouble in errors.log so it can be looked into later."""
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + text
    print("NET   ", text, flush=True)
    try:
        with (HERE / "errors.log").open("a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def open_url(url):
    req = urllib.request.Request(url, headers={"User-Agent": "quorum-paper/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=7, context=SSL) as r:
        return json.load(r)


def get_json(url, tries=3):
    """Fetch JSON, retrying short outages. Raises OSError or ValueError if every try fails."""
    where = "/".join(url.split("/")[2:5])
    for i in range(1, tries + 1):
        try:
            data = open_url(url)
            if i > 1:
                note_problem(f"{where}: recovered on try {i}")
            return data
        except (OSError, ValueError, http.client.HTTPException) as e:
            code = getattr(e, "code", None)
            note_problem(f"{where}: try {i} of {tries} failed: {type(e).__name__} {e}"[:220])
            if i == tries or (code and code != 429 and code < 500):
                if isinstance(e, http.client.HTTPException):
                    raise OSError(str(e)) from e
                raise
            time.sleep(1.0 if i == 1 else 3.0)


def latest_coins():
    """Address -> which kind of list it came from. "promoted" wins when a coin is on both."""
    found = {}
    for path, src in (("token-profiles/latest/v1", "promoted"), ("token-boosts/latest/v1", "promoted"), ("community-takeovers/latest/v1", "promoted"),
                      ("token-boosts/top/v1", "active"), ("token-profiles/recent-updates/v1", "active")):
        try:
            items = get_json("https://api.dexscreener.com/" + path, tries=2)
        except (OSError, ValueError):
            continue             # one list being down must not cancel the scan
        for t in items or []:
            if t.get("chainId") == "solana":
                found.setdefault(t["tokenAddress"], src)
    return found


def raw_launches():
    """Coins created in the last few seconds that nobody has paid to promote."""
    return [t["mint"] for t in get_json("https://api.rugcheck.xyz/v1/stats/new_tokens", tries=1) or []]


def fetch_pairs(addresses, tries=3):
    """Deepest pool for each address, plus the addresses we failed to ask about.
    "Failed to ask" is kept apart from "asked and the coin is gone", which counts as a loss."""
    best, failed, strikes = {}, set(), 0
    for i in range(0, len(addresses), 30):
        batch = addresses[i:i + 30]
        if strikes >= 2:         # service is down, do not hang the scan on every batch
            failed.update(batch)
            continue
        try:
            found = get_json("https://api.dexscreener.com/tokens/v1/solana/" + ",".join(batch), tries=tries)
            strikes = 0
        except (OSError, ValueError):
            failed.update(batch)
            strikes += 1
            continue
        for p in found or []:
            a = p["baseToken"]["address"]
            liq = (p.get("liquidity") or {}).get("usd") or 0
            if a not in best or liq > ((best[a].get("liquidity") or {}).get("usd") or 0):
                best[a] = p
    if addresses and len(failed) == len(addresses):
        raise OSError("no prices could be read")
    return best, failed


def fetch_report(address):
    return get_json(f"https://api.rugcheck.xyz/v1/tokens/{address}/report", tries=1)


def depth(p):
    """Pool size in dollars. A pump.fun coin still on its launch curve reports none, so use the
    published curve: 30 virtual SOL x 1.073 billion virtual tokens, constant product."""
    liq = (p.get("liquidity") or {}).get("usd") or 0
    native, usd = float(p.get("priceNative") or 0), float(p.get("priceUsd") or 0)
    if not liq and p.get("dexId") == "pumpfun" and (p.get("quoteToken") or {}).get("symbol") == "SOL" and native > 0:
        liq = 2 * (30 * 1.073e9 * native) ** 0.5 * usd / native
    return liq


def pair_fields(p, now):
    tx, vol, chg = p.get("txns") or {}, p.get("volume") or {}, p.get("priceChange") or {}
    info = p.get("info") or {}
    n = lambda d, k: (d.get(k) or {"buys": 0, "sells": 0})
    return {
        "address": p["baseToken"]["address"], "symbol": p["baseToken"].get("symbol", "?")[:14],
        "url": p.get("url", ""), "dex": p.get("dexId", ""), "price": float(p.get("priceUsd") or 0),
        "liq": (p.get("liquidity") or {}).get("usd") or 0, "depth": depth(p), "mcap": p.get("marketCap") or 0,
        "age_min": (now - (p.get("pairCreatedAt") or now * 1000) / 1000) / 60,
        "b5": n(tx, "m5")["buys"], "s5": n(tx, "m5")["sells"], "b60": n(tx, "h1")["buys"], "s60": n(tx, "h1")["sells"],
        "v5": vol.get("m5") or 0, "v60": vol.get("h1") or 0, "c5": chg.get("m5") or 0, "c60": chg.get("h1") or 0,
        "sites": len(info.get("websites") or []), "socials": len(info.get("socials") or []),
    }


def report_fields(r):
    known = r.get("knownAccounts") or {}
    pools = {k for k, v in known.items() if v.get("type") in ("AMM", "LOCKER")}
    holders = [h for h in (r.get("topHolders") or []) if h.get("owner") not in pools and h.get("address") not in pools]
    token = r.get("token") or {}
    supply = token.get("supply") or 0
    return {
        "mint_auth": bool(r.get("mintAuthority") or token.get("mintAuthority")),
        "freeze_auth": bool(r.get("freezeAuthority") or token.get("freezeAuthority")),
        "top1": holders[0]["pct"] if holders else 0.0, "top10": sum(h["pct"] for h in holders[:10]),
        "insiders": r.get("graphInsidersDetected") or 0, "holders": r.get("totalHolders") or 0,
        "risk": r.get("score_normalised") or 0, "rugged": bool(r.get("rugged")),
        "dev_pct": 100 * (r.get("creatorBalance") or 0) / supply if supply else 0.0,
        "dev_coins": len(r.get("creatorTokens") or []),
        "tax": (r.get("transferFee") or {}).get("pct") or 0,
        "lp_locked": max([((m.get("lp") or {}).get("lpLockedPct") or 0) for m in (r.get("markets") or [])] or [0]),
    }


# ---------- fills: constant-product pool, so size moves the price ----------
def buy(dollars, price, liq, cfg):
    """Tokens received for `dollars`, after fees, slippage and our own price impact."""
    net = (dollars - cfg["network_fee"]) * (1 - cfg["fee_pct"]) * (1 - cfg["slippage_pct"])
    side = liq / 2
    return max(0.0, net / (price * (1 + net / side))) if side > 0 and price > 0 else 0.0


def sell(tokens, price, liq, cfg):
    """Dollars received for `tokens`."""
    gross, side = tokens * price, liq / 2
    if side <= 0:
        return 0.0
    return max(0.0, gross / (1 + gross / side) * (1 - cfg["fee_pct"]) * (1 - cfg["slippage_pct"]) - cfg["network_fee"])


# ---------- the twelve agents: each returns (vote, reason) ----------
def a_insiders(c, b, cfg):
    return c["insiders"] <= 5 and c["top10"] <= 25, f"{c['insiders']} linked wallets, top 10 hold {c['top10']:.0f}%"


def a_dev(c, b, cfg):
    return c["dev_pct"] <= 5 and c["dev_coins"] <= 3, f"creator holds {c['dev_pct']:.1f}%, {c['dev_coins']} other coins listed"


def a_rug(c, b, cfg):
    bad = [t for t, x in (("can mint more", c["mint_auth"]), ("can freeze wallets", c["freeze_auth"]), ("marked rugged", c["rugged"]),
                          (f"liquidity {c['lp_locked']:.0f}% locked", c["lp_locked"] < 90), (f"risk score {c['risk']}", c["risk"] > 40)) if x]
    return not bad, ", ".join(bad) or f"contract clean, risk score {c['risk']}"


def a_crowd(c, b, cfg):
    return c["holders"] >= 500, f"{c['holders']:,} holders"


def a_volume(c, b, cfg):
    pace = c["v5"] * 12 / c["v60"] if c["v60"] else 0
    return c["v60"] >= 20000 and pace >= 0.4, f"${c['v60']:,.0f} last hour, now at {pace:.0%} of that pace"


def a_liquidity(c, b, cfg):
    return c["liq"] >= 20000, f"${c['liq']:,.0f} in the pool" if c["liq"] else "no pool yet"


def a_links(c, b, cfg):
    return c["sites"] > 0 and c["socials"] > 0, f"{c['sites']} site, {c['socials']} social"


def a_migration(c, b, cfg):
    on_curve = c["dex"] == "pumpfun"
    return not on_curve and c["age_min"] >= 30, "still on the launch curve" if on_curve else f"pool is {c['age_min']:.0f} min old"


def a_size(c, b, cfg):
    d = b["equity"] * cfg["risk_per_trade"]
    if d <= cfg["network_fee"] or not c["liq"]:
        return False, "cannot size this"
    back = sell(buy(d, c["price"], c["liq"], cfg), c["price"], c["liq"], cfg)
    cost = 1 - back / d
    return cost <= 0.08 and d <= b["cash"], f"${d:.2f} position, {cost:.1%} lost to a round trip"


def a_entry(c, b, cfg):
    return -10 <= c["c5"] <= 15 and c["b5"] > c["s5"], f"{c['c5']:+.0f}% in 5 min, {c['b5']} buys to {c['s5']} sells"


def a_exit(c, b, cfg):
    return c["s5"] >= 10 and c["s60"] >= 0.1 * c["b60"], f"{c['s5']} sells in 5 min, {c['s60']:,} last hour"


def a_risk(c, b, cfg):
    bad = [t for t, x in ((f"{b['open']} positions open", b["open"] >= cfg["max_open"]), ("daily loss limit hit", b["day_loss"] >= cfg["daily_loss_stop"]),
                          ("already traded", b["held"]), (f"up {c['c60']:.0f}% in an hour", c["c60"] > 400)) if x]
    return not bad, ", ".join(bad) or f"{b['open']} of {cfg['max_open']} slots used"


# key, name, job, function, can it veto alone
AGENTS = [
    ("insiders", "Insider watch", "Are linked wallets or a few holders in control?", a_insiders, False),
    ("dev", "Dev check", "Is the creator a serial launcher or sitting on supply?", a_dev, False),
    ("rug", "Rug filter", "Can the contract or the pool be used to rob holders?", a_rug, True),
    ("crowd", "Crowd", "Do enough separate wallets hold it?", a_crowd, False),
    ("volume", "Volume flow", "Is trading real and still going?", a_volume, False),
    ("liquidity", "Liquidity", "Is the pool deep enough to leave?", a_liquidity, False),
    ("links", "Public links", "Is there a site and a social account?", a_links, False),
    ("migration", "Migration", "Has it left the launch curve and survived 30 minutes?", a_migration, False),
    ("size", "Size calc", "Does the position survive its own costs?", a_size, True),
    ("entry", "Entry timing", "Is this a chase or a falling knife?", a_entry, False),
    ("exit", "Exit check", "Are other people managing to sell?", a_exit, False),
    ("risk", "Risk gate", "Does the book have room for this?", a_risk, True),
]
VETO = {k for k, *_, v in AGENTS if v}


def hold_vote(coin, book, cfg):
    votes = {}
    for key, _, _, fn, _ in AGENTS:
        try:
            ok, why = fn(coin, book, cfg)
        except KeyError:
            ok, why = False, "no data, so no"   # missing evidence never counts as a yes
        votes[key] = [bool(ok), why]
    yes = sum(v[0] for v in votes.values())
    vetoed = [k for k in votes if k in VETO and not votes[k][0]]
    return {"votes": votes, "yes": yes, "veto": vetoed, "approved": yes >= cfg["votes_needed"] and not vetoed}


TRAP = "nobody has been able to sell"


def is_trap(q):
    """People are buying and not one has sold. A coin with no trades at all is only quiet."""
    h1 = (q.get("txns") or {}).get("h1") or {}
    return (h1.get("buys") or 0) >= 5 and not h1.get("sells")


# ---------- chart reading ----------
# A tape is the last 15 minutes of readings for one coin: [time, price, buys, sells, volume], the last three over 5 minutes
def add_to_tape(tape, q, now):
    tx, price = (q.get("txns") or {}).get("m5") or {}, float(q.get("priceUsd") or 0)
    if price > 0 and (not tape or now > tape[-1][0]):
        tape.append([now, price, tx.get("buys") or 0, tx.get("sells") or 0, (q.get("volume") or {}).get("m5") or 0])
        while tape[0][0] < now - 900:
            tape.pop(0)


def typical_move(tape, now):
    """Average size of a one-minute price change: how jumpy this coin normally is."""
    marks, want = [], now
    for x in reversed(tape):
        if x[0] <= want:
            marks.append(x[1])
            want = x[0] - 60
    steps = [abs(a / b - 1) for a, b in zip(marks, marks[1:])]
    return sum(steps) / len(steps) if len(steps) >= 2 else None


def read_chart(p, tape, now, c):
    """Five warning signs, plus how far this coin may fall from its peak before we call it over."""
    if not tape or now - tape[0][0] < c["chart_warmup"] or len(tape) < 5:
        return {"ready": False, "signs": [], "trail": None}
    price, buys, sells, vol = tape[-1][1:]
    avg = lambda sec: (lambda xs: sum(xs) / len(xs))([x[1] for x in tape if x[0] >= now - sec] or [price])
    floor = [x[1] for x in tape if now - 300 <= x[0] <= now - 45]
    signs = [name for name, on in (
        ("trend turned down", avg(60) < 0.995 * avg(300)),
        ("broke its 5 minute low", bool(floor) and price < min(floor)),
        ("more sellers than buyers", sells >= 10 and sells > 1.2 * buys),
        ("volume dried up", p.get("v_peak", 0) > 0 and vol < 0.4 * p["v_peak"]),
        ("sliding from its high", price <= 0.9 * p["peak"] and now - p.get("peak_t", p["opened"]) >= 300)) if on]
    jump = typical_move(tape, now)
    return {"ready": True, "signs": signs, "trail": min(0.25, max(0.08, 3 * jump)) if jump is not None else 0.15}


def chart_exit(p, tape, now, c):
    move, held = p["move"], (now - p["opened"]) / 60
    look = p["look"] = read_chart(p, tape, now, c)
    if held >= c["chart_max_min"]:
        return 1, f"4 hour limit at {move:+.0%}"
    if look["ready"]:
        if p["peak"] >= p["entry"] * (1 + c["chart_protect"]) and p["price"] <= p["peak"] * (1 - look["trail"]):
            return 1, f"chart: profit guard, {look['trail']:.0%} below its high, at {move:+.0%}"
        if len(look["signs"]) >= c["chart_signals"] and held >= c["chart_min_hold"]:
            if now - p.setdefault("warned", now) >= c["chart_confirm"]:
                return 1, f"chart: {', '.join(look['signs'])}, at {move:+.0%}"
        else:
            p.pop("warned", None)
    if now - p.get("peak_t", p["opened"]) >= c["chart_stall_min"] * 60:
        return 1, f"chart: no new high in {c['chart_stall_min']} min, at {move:+.0%}"
    return None


# A path is the last half hour of one followed coin: [time, price, dollars traded in the last 5 minutes]
def near_low(path, now, c):
    """Is the coin still trading, and within a few percent of its lowest price in the last half hour?"""
    span = c["dip_minutes"] * 60
    p = [x for x in path if x[0] >= now - span - 60]
    if len(p) < 10 or now - p[0][0] < span or max(b[0] - a[0] for a, b in zip(p, p[1:])) > 180:
        return False             # not enough chart, or a hole in it
    traded = sum(min(p, key=lambda x: abs(x[0] - (now - back)))[2] for back in (0, 300, 600))
    return traded >= c["dip_volume"] and p[-1][1] <= (1 + c["dip_above_low"]) * min(x[1] for x in p)


# ---------- one trade: opening, exit rules, selling ----------
def new_trade(coin, dollars, now, cfg):
    tax = coin.get("tax", 0)
    return {"symbol": coin["symbol"], "url": coin["url"], "opened": now, "paid": dollars, "got": 0.0, "gross": 0.0, "left": 1.0, "tax": tax,
            "tokens": buy(dollars, coin["price"], coin["depth"], cfg) * (1 - tax / 100), "entry": coin["price"], "price": coin["price"],
            "peak": coin["price"], "liq": coin["depth"], "liq0": coin["depth"], "half": False, "move": 0.0, "hi": 0.0, "lo": 0.0, "peak_t": now, "v_peak": coin.get("v5", 0)}


def decide(p, q, now, c, tape=None):
    """Exit rules, shared by the accounts and the lab. Returns (share to sell, reason) or None."""
    if not q:
        if now - p.setdefault("gone_since", now) >= c["gone_after"]:
            p["liq"] = 0
            return 1, "price feed gone, written to zero"
        return None
    p.pop("gone_since", None)
    p["price"], p["liq"] = float(q.get("priceUsd") or 0), depth(q)
    if p["price"] > p["peak"]:
        p["peak"], p["peak_t"] = p["price"], now
    p["v_peak"] = max(p.get("v_peak", 0), (q.get("volume") or {}).get("m5") or 0)
    move = p["move"] = p["price"] / p["entry"] - 1
    p["hi"], p["lo"] = max(p["hi"], move), min(p["lo"], move)
    if move <= c["stop_loss"]:
        return 1, f"stop loss at {move:+.0%}"
    if p["liq"] < 0.5 * p["liq0"]:
        return 1, "half the pool disappeared"
    if c.get("chart"):
        return chart_exit(p, tape, now, c)
    if c.get("take_all_at") and move >= c["take_all_at"]:
        return 1, f"profit target at {move:+.0%}"
    if p["half"] and p["price"] <= p["peak"] * (1 - c["trail_from_peak"]):
        return 1, f"trailing stop at {move:+.0%}"
    if now - p["opened"] >= c["max_hold_min"] * 60:
        return 1, f"time limit at {move:+.0%}"
    if not p["half"] and move >= c["take_half_at"]:
        return 0.5, f"profit target at {move:+.0%}"
    return None


def sell_share(p, share, why, q, now, cfg):
    """Sell part of a trade. Returns dollars received. `gross` is what it would fetch with no costs."""
    n = p["tokens"] * share
    trap = bool(q) and is_trap(q)
    got = 0.0 if trap else sell(n, p["price"], p["liq"], cfg) * (1 - p["tax"] / 100)
    if not trap and p["liq"] > 0:
        p["gross"] += p["left"] * share * p["price"] / p["entry"]
    p["tokens"] -= n
    p["left"] *= 1 - share
    p["got"] += got
    if share >= 1:
        close_trade(p, TRAP if trap else why, now)
    else:
        p["half"] = True
    return got


def close_trade(p, why, now):
    p["ret"], p["why"] = p["got"] / p["paid"] - 1, why
    p["cost"], p["hold"] = p["gross"] - 1 - p["ret"], (now - p["opened"]) / 60


# ---------- accounts and lab rule sets ----------
ACCOUNTS = {
    "strict": {"name": "Strict", "rule": "10 of 12 votes, vetoes on, up to 4 trades at once"},
    "medium": {"name": "Medium", "rule": "8 of 12 votes, vetoes on, up to 8 trades at once", "votes_needed": 8, "max_open": 8},
    "dip": {"name": "Dip", "rule": "Experiment: buys near a 30 minute low, no vote count, vetoes on, up to 4 trades at once", "votes_needed": 0, "signal": "dip", "account_exit": "quick"},
}

# Every lab trade is run through all five at the same time, from the same entry
EXITS = [
    ("chart", "Chart reading", "Stop at -25%, then sell on chart signals, up to 4 hours", {"chart": True}),
    ("current", "Fixed rules", "Stop at -25%, sell half at +50% and trail the rest, 1 hour limit. Strict and Medium use this.", {}),
    ("tight", "Tighter stop", "Stop at -15%, the rest unchanged", {"stop_loss": -0.15}),
    ("quick", "Quick profit", "Sell everything at +25%, stop at -25%, 1 hour limit. The Dip account uses this.", {"take_all_at": 0.25}),
    ("long", "Longer hold", "4 hour limit instead of 1", {"max_hold_min": 240}),
]
SCORE_AFTER, EXITS_AFTER = 60 * 60, 240 * 60


def coin_flip(x):
    return x["src"] != "raw" and hashlib.sha256(f"{x['a']}:{x['chk']}".encode()).digest()[0] % 4 == 0


# Each rule set buys a coin once, the first time a check passes its rule.
# yes = votes, no = agents that said no, up = % rise in the past hour, chk = number of earlier checks
PLANS = [
    ("Strict", "10 of 12 votes, vetoes on", lambda x: x["yes"] >= 10 and not VETO & set(x["no"])),
    ("Medium", "8 of 12 votes, rug filter must pass", lambda x: x["yes"] >= 8 and "rug" not in x["no"]),
    ("Loose", "6 of 12 votes, no vetoes", lambda x: x["yes"] >= 6),
    ("Selective", "Not a raw launch, 500+ holders, good entry timing, not already doubled",
     lambda x: x["src"] != "raw" and x["up"] < 100 and not {"crowd", "entry"} & set(x["no"])),
    ("Chasing", "Already doubled in the past hour, votes ignored", lambda x: x["up"] >= 100),
    ("Worst coins", "Fails the rug filter or gets under 6 votes", lambda x: x["yes"] < 6 or "rug" in x["no"]),
    ("Coin flip", "Random entries, raw launches left out", coin_flip),
    ("Everything", "Buys every coin at first look", lambda x: True),
]


def score(rets, spread=False):
    """Average result per trade after costs, with a 95% bootstrap range."""
    n = len(rets)
    if not n:
        return {"n": 0}
    rng, mean = random.Random(7), sum(rets) / n
    boots = sorted(sum(rng.choices(rets, k=n)) / n for _ in range(400)) if spread and n >= 10 else None
    return {"n": n, "mean": mean, "lo": boots[9] if boots else None, "hi": boots[389] if boots else None, "wins": sum(x > 0 for x in rets) / n,
            "half": sum(x <= -0.5 for x in rets) / n, "best": max(rets), "ex_best": (sum(rets) - max(rets)) / (n - 1) if n > 1 else None}


def averages(xs):
    """Journal averages: best point, worst point, minutes held, cost."""
    return {k: sum(x[k2] for x in xs) / len(xs) if xs else None for k, k2 in (("a_hi", "hi"), ("a_lo", "lo"), ("a_hold", "hold"), ("a_cost", "cost"))}


def lab_report(rows):
    ok = [x for x in rows if not x["late"]]
    good = [x for x in ok if x["src"] != "raw"]      # raw launches would drown out everything else
    done = [x for x in good if x["exits"] and all(x["exits"].get(k) is not None for k, *_ in EXITS)]   # same trades for every exit
    pick = lambda xs, f: score([x["ret"] for x in xs if f(x)])
    plans = []
    for name, rule, _ in PLANS:
        mine = [x for x in ok if name in x["plans"]]
        plans.append({"name": name, "rule": rule, **score([x["ret"] for x in mine], True), **averages(mine)})
    groups = [("All but raw", lambda x: True), ("Medium", lambda x: "Medium" in x["plans"]), ("Strict", lambda x: "Strict" in x["plans"])]
    cut = lambda title, parts: {"title": title, "parts": [{"name": n, **pick(good, f)} for n, f in parts]}
    reason = lambda w: (lambda x: x["why"].startswith(w))
    return {"rows": len(rows), "done": len(ok), "good": len(good), "late": len(rows) - len(ok), "plans": plans,
            "exits": [{"name": n, "rule": r, "groups": [{"name": g, **score([x["exits"][k] for x in done if f(x)], True)} for g, f in groups]} for k, n, r, _ in EXITS],
            "agents": [{"name": n, "yes": pick(good, lambda x: k not in x["no"]), "no": pick(good, lambda x: k in x["no"])} for k, n, *_ in AGENTS],
            "cuts": [
                cut("When it was bought", [("First look", lambda x: x["chk"] == 0), ("A later re-check", lambda x: x["chk"] > 0)]),
                cut("Votes", [("0 to 5", lambda x: x["yes"] < 6), ("6 to 7", lambda x: 6 <= x["yes"] < 8), ("8 to 9", lambda x: 8 <= x["yes"] < 10), ("10", lambda x: x["yes"] == 10), ("11", lambda x: x["yes"] == 11), ("All 12", lambda x: x["yes"] == 12)]),
                cut("Pool size", [("Under $20k", lambda x: x["liq"] < 2e4), ("$20k to $50k", lambda x: 2e4 <= x["liq"] < 5e4), ("Over $50k", lambda x: x["liq"] >= 5e4)]),
                cut("Pool age", [("Under 30 min", lambda x: x["age"] < 30), ("30 min to 3 h", lambda x: 30 <= x["age"] < 180), ("Over 3 h", lambda x: x["age"] >= 180)]),
                cut("Why it sold", [("Stop loss", reason("stop loss")), ("Trailing stop", reason("trailing")), ("Time limit", reason("time limit")), ("Pool or price vanished", lambda x: x["why"].startswith(("half the pool", "price feed"))), ("Trap, could not sell", reason(TRAP))]),
            ]}


# ---------- engine ----------
NEUTRAL = {"equity": 100, "cash": 100, "open": 0, "day_loss": 0, "held": False}


def thin(line, most=40):
    step = max(1, len(line) // most)
    return line[::step] + (line[-1:] if line and (len(line) - 1) % step else [])


def new_account(cfg):
    return {"cash": cfg["bankroll"], "start_cash": cfg["bankroll"], "positions": {}, "closed": [], "curve": []}


class Engine:
    def __init__(self, cfg, state_path):
        self.cfg, self.path, self.lock = cfg, Path(state_path), threading.RLock()
        self.acfg = {k: {**cfg, **a} for k, a in ACCOUNTS.items()}
        rules = {key: change for key, _, _, change in EXITS}
        self.exit_rule = {k: rules[a["account_exit"]] for k, a in self.acfg.items()}
        self.reports, self.missed, self.tapes, self.paths = {}, {}, {}, {}
        now = time.time()
        self.s = {"version": 7, "started": now, "round_start": now, "accounts": {k: new_account(cfg) for k in ACCOUNTS}, "coins": {}, "trades": {}, "rows": [],
                  "seen": {}, "waiting": {}, "log": [], "previous": [], "next_id": 1, "scans": 0, "unpriced": 0, "checks": 0, "status": "starting", "updated": 0}
        if self.path.exists():
            old = json.loads(self.path.read_text())
            if old.get("version", 0) < 6:
                self._upgrade(old, now)
            else:
                self.s.update(old, version=7)
        for k in ACCOUNTS:           # an account added since the run was saved starts fresh
            self.s["accounts"].setdefault(k, new_account(cfg))
        self.by_id = {x["id"]: x for x in self.s["rows"]}
        self.report = lab_report(self.s["rows"])

    def _upgrade(self, old, now):
        """Version 5 to 6: the first account carries on as Strict and the lab starts a new round."""
        keep = self.path.with_name("state-before-v6.json")
        if not keep.exists():
            keep.write_text(self.path.read_text())
        a = self.s["accounts"]["strict"]
        for k in a:
            a[k] = old[k]
        for p in a["positions"].values():
            for k, v in {"gross": p["got"] / p["paid"], "left": 0.5 if p["half"] else 1.0, "tax": 0, "hi": p["peak"] / p["entry"] - 1, "lo": min(0.0, p["move"])}.items():
                p.setdefault(k, v)
        self.s["started"], self.s["log"], self.s["waiting"] = old["started"], old["log"], old["waiting"]
        rows = [{**x, "chk": 0} for x in old["rows"] if x["ret"] is not None and not x["late"]]
        self.s["previous"] = [{"name": n, "n": len(r), "mean": sum(r) / len(r)} for n, _, f in PLANS if n not in ("Coin flip", "Selective")
                              for r in [[x["ret"] for x in rows if f(x)]] if r]
        self.s["seen"] = {**{x["a"]: x["t"] for x in old["rows"] if x["src"] != "raw"}, **{k: j["t"] for k, j in old["judged"].items() if j.get("src") != "raw"}}
        # recent promoted coins get the second look they never had, spread over ten minutes
        again = [(k, j) for k, j in old["judged"].items() if j.get("src") == "promoted" and now - j["t"] < self.cfg["recheck_hours"] * 3600]
        for i, (k, j) in enumerate(again):
            self.s["coins"][k] = self._coin(k, j["symbol"], j["url"], "promoted", j["price"], now, j["t"], now + 600 * i / max(1, len(again)))
        self.log("note", f"upgraded: {len(again)} recent coins will be checked again", now)
        self.save()

    @staticmethod
    def _coin(a, symbol, url, src, price, now, first, nxt):
        return {"symbol": symbol, "url": url, "src": src, "price0": price, "last": 0.0, "first": first, "t": now, "next": nxt, "chk": 0, "fails": 0, "in": [], "votes": None, "yes": 0, "veto": []}

    def log(self, kind, text, now):
        self.s["log"] = ([{"t": now, "kind": kind, "text": text}] + self.s["log"])[:200]
        print(time.strftime("%H:%M:%S", time.localtime(now)), kind.upper().ljust(6), text, flush=True)

    def _csv(self, row, name):
        f = self.path.with_name(name)
        new = not f.exists()
        with f.open("a", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(row))
            if new:
                w.writeheader()
            w.writerow(row)

    # ----- accounts -----
    def equity(self, k):
        """Cash plus what the open positions would fetch if sold right now."""
        a = self.s["accounts"][k]
        return a["cash"] + sum(sell(p["tokens"], p["price"], p["liq"], self.cfg) * (1 - p["tax"] / 100) for p in a["positions"].values())

    def book(self, k, address, now):
        a, eq = self.s["accounts"][k], self.equity(k)
        base = next((e for t, e in a["curve"] if t >= now - 86400), a["start_cash"])
        return {"equity": eq, "cash": a["cash"], "open": len(a["positions"]), "day_loss": max(0.0, 1 - eq / base) if base else 1.0,
                "held": address in a["positions"] or any(c["address"] == address for c in a["closed"])}

    def _account_sell(self, k, a, share, why, q, now):
        acc = self.s["accounts"][k]
        p = acc["positions"][a]
        got = sell_share(p, share, why, q, now, self.cfg)
        acc["cash"] += got
        who = ACCOUNTS[k]["name"]
        if share < 1:
            return self.log("trim", f"[{who}] {p['symbol']}: {why}, sold half for ${got:.2f}", now)
        row = {"address": a, "symbol": p["symbol"], "opened": p["opened"], "closed": now, "paid": p["paid"], "got": p["got"], "pnl": p["got"] - p["paid"], "why": p["why"],
               "yes": p.get("yes"), "chk": p.get("chk"), "hi": p["hi"], "lo": p["lo"], "hold": p["hold"], "cost": p["cost"],
               "flat_pnl": p["ret"] * p.get("flat", p["paid"])}      # about what the normal 5% bet would have made
        acc["closed"].append({**row, "entry": p["entry"], "line": p.get("line", [])[-240:]})
        del acc["positions"][a]
        self._csv({"account": who, **row}, "journal.csv")
        self.log("exit", f"[{who}] {p['symbol']}: {p['why']}, {row['pnl']:+.2f} dollars after costs", now)

    # ----- prices and exits -----
    def step(self, pairs, asked, now, failed=()):
        """Apply exits to every open trade we asked about. Coins we could not ask about are left alone."""
        for a, q in pairs.items():
            add_to_tape(self.tapes.setdefault(a, []), q, now)
        for a in [a for a, t in self.tapes.items() if not t or t[-1][0] < now - 900]:
            del self.tapes[a]
        for k, acc in self.s["accounts"].items():
            for a in [a for a in acc["positions"] if a in asked and a not in failed]:
                p = acc["positions"][a]
                d = decide(p, pairs.get(a), now, {**self.cfg, **self.exit_rule[k]}, self.tapes.get(a))
                line = p.setdefault("line", [])          # one point a minute, for the picture on the board
                if d or not line or now - line[-1][0] >= 60:
                    line.append([round(now), p["price"]])
                if d:
                    self._account_sell(k, a, *d, pairs.get(a), now)
        for i in list(self.s["trades"]):
            t = self.s["trades"][i]
            a = t["a"]
            if a not in asked or a in failed:
                continue
            q = pairs.get(a)
            # prices were unavailable for over five minutes (Mac asleep, outage): do not grade this one
            t["late"] = t["late"] or now - t["seen"] > 300
            t["seen"] = now
            for key, _, _, change in EXITS:
                p = t["legs"].get(key)       # trades opened before the chart exit existed do not have one
                if p and "ret" not in p:
                    d = decide(p, q, now, {**self.cfg, **change}, self.tapes.get(a))
                    if d:
                        sell_share(p, *d, q, now, self.cfg)
            age = now - t["t"]
            if age >= SCORE_AFTER and i not in self.by_id:
                self._record(i, t, now)
            if age >= EXITS_AFTER:
                for p in t["legs"].values():
                    if "ret" not in p:
                        close_trade(p, "price feed gone, written to zero", now)
                row = self.by_id[i]
                # a gap after the first hour spoils the four-hour comparison but not the one-hour score
                row["exits"] = None if t["late"] else {key: p["ret"] for key, p in t["legs"].items()}
                flat = {k: v for k, v in row.items() if k != "exits"}
                self._csv({**flat, "no": " ".join(row["no"]), "plans": ", ".join(row["plans"]), **{"exit_" + key: (row["exits"] or {}).get(key) for key, *_ in EXITS}}, "lab-trades.csv")
                del self.s["trades"][i]

    def _record(self, i, t, now):
        """Score at one hour, win or lose, so quick losers do not show up before slow winners."""
        p = t["legs"]["current"]
        if "ret" not in p:
            close_trade(p, "price feed gone, written to zero", now)
        row = {"id": i, **{k: t[k] for k in ("a", "s", "t", "src", "chk", "yes", "no", "up", "liq", "age", "plans", "late")},
               "ret": p["ret"], "why": p["why"], "hi": p["hi"], "lo": p["lo"], "hold": p["hold"], "cost": p["cost"], "exits": None}
        self.s["rows"].append(row)
        self.by_id[i] = row

    def watch(self, now=None):
        """Quick pass between scans: re-price account positions, and lab trades that still need close watching."""
        with self.lock:
            t0 = now or time.time()
            asked = self._held() + [t["a"] for t in self.s["trades"].values() if t0 - t["t"] < SCORE_AFTER + 60 or "ret" not in t["legs"].get("chart", {"ret": 0})]
            asked = list(dict.fromkeys(asked))
        if not asked:
            return
        pairs, failed = fetch_pairs(asked, tries=1)
        now = now or time.time()
        with self.lock:
            before = self._money()
            # a trade opened on the same coin while we were asking is fine: the price is seconds old
            self.step(pairs, set(asked), now, failed)
            self.s["watched"] = now
            if self._money() != before:
                self.save()

    def _held(self):
        return [a for acc in self.s["accounts"].values() for a in acc["positions"]]

    def _money(self):
        return [(acc["cash"], len(acc["closed"])) for acc in self.s["accounts"].values()]

    # ----- voting -----
    def check(self, coin, src, now):
        a = coin["address"]
        c = self.s["coins"].get(a)
        if not c:
            c = self.s["coins"][a] = self._coin(a, coin["symbol"], coin["url"], src, coin["price"], now, now, None)
        self.s["seen"].setdefault(a, now)
        v = hold_vote(coin, NEUTRAL, self.cfg)     # the board and the lab judge the coin, not how full an account is
        first = c["votes"] is None
        no = [k for k, x in v["votes"].items() if not x[0]]
        c.update(t=now, votes=v["votes"], yes=v["yes"], veto=v["veto"], last=coin["price"] / c["price0"] - 1, fails=0)
        self.s["checks"] += 1
        bought = False
        for k, acc in self.s["accounts"].items():
            if self.acfg[k].get("signal"):
                continue             # buys on its own signal, not here
            mine = hold_vote(coin, self.book(k, a, now), self.acfg[k])
            if mine["approved"] and coin["depth"] > 0:
                flat = self.equity(k) * self.cfg["risk_per_trade"]
                d = min(acc["cash"], flat * self.cfg["bet_by_votes"].get(mine["yes"], 1.0))
                acc["cash"] -= d
                acc["positions"][a] = {**new_trade(coin, d, now, self.cfg), "yes": v["yes"], "chk": c["chk"], "flat": flat}
                again = f", look {c['chk'] + 1}" if c["chk"] else ""
                self.log("enter", f"[{ACCOUNTS[k]['name']}] {coin['symbol']} {v['yes']}/12{again}: bought ${d:.2f} on paper", now)
                bought = True
        if coin["depth"] > 0:
            x = {"a": a, "src": c["src"], "chk": c["chk"], "yes": v["yes"], "no": no, "up": coin["c60"]}
            hits = [n for n, _, f in PLANS if n not in c["in"] and f(x)]
            if hits:
                c["in"] += hits
                i = str(self.s["next_id"])
                self.s["next_id"] += 1
                self.s["trades"][i] = {**x, "s": coin["symbol"], "t": now, "seen": now, "late": False, "liq": coin["depth"], "age": coin["age_min"], "plans": hits,
                                       "legs": {key: new_trade(coin, self.cfg["lab_stake"], now, self.cfg) for key, *_ in EXITS}}
        elif first:
            self.s["unpriced"] += 1
        if first and not bought:
            why = v["votes"][v["veto"][0]][1] if v["veto"] else next((x[1] for x in v["votes"].values() if not x[0]), "account rules")
            self.log("reject", f"{coin['symbol']} {v['yes']}/12: {why}", now)
        c["chk"] += 1
        dead = c["src"] == "raw" and coin["v60"] < 500
        c["next"] = None if dead or now - c["first"] >= self.cfg["recheck_hours"] * 3600 else now + self.cfg["recheck_min"] * 60

    # ----- dip account -----
    def follow(self, pairs, now):
        """Remember half an hour of prices for every promoted or active coin being re-checked."""
        for a, q in pairs.items():
            c, price = self.s["coins"].get(a), float(q.get("priceUsd") or 0)
            if c and c["next"] and c["src"] != "raw" and price > 0:
                path = self.paths.setdefault(a, [])
                if not path or now > path[-1][0]:
                    path.append([now, price, (q.get("volume") or {}).get("m5") or 0])
        old = now - self.cfg["dip_minutes"] * 60 - 120
        for a in list(self.paths):
            self.paths[a] = [x for x in self.paths[a] if x[0] >= old]
            if not self.paths[a]:
                del self.paths[a]

    def buy_dips(self, pairs, fixed):
        now = fixed or time.time()
        k, ready = "dip", {}
        with self.lock:
            hits = [a for a in self.paths if a in pairs and near_low(self.paths[a], now, self.cfg)]
            # skip the ones the account could not buy anyway, so no report is fetched for nothing
            hits = [a for a in hits if a_risk({**pair_fields(pairs[a], now)}, self.book(k, a, now), self.acfg[k])[0]][:3]
        for a in hits:
            coin = pair_fields(pairs[a], now)
            result, _ = self._fill_report(coin, now)
            if result == "limit":
                break
            if result == "ok" and "risk" in coin:
                ready[a] = coin
        latest = fetch_pairs(list(ready))[0] if ready else {}
        now = fixed or time.time()
        for a, coin in ready.items():
            if a not in latest:
                continue
            coin.update(pair_fields(latest[a], now))
            with self.lock:
                path, acc = self.paths.get(a, []) + [[now + 0.001, coin["price"], coin["v5"]]], self.s["accounts"][k]
                if coin["price"] <= 0 or coin["depth"] <= 0 or is_trap(latest[a]) or not near_low(path, now, self.cfg):
                    continue
                v = hold_vote(coin, self.book(k, a, now), self.acfg[k])
                if v["approved"]:
                    d = min(acc["cash"], self.equity(k) * self.cfg["risk_per_trade"])
                    acc["cash"] -= d
                    acc["positions"][a] = {**new_trade(coin, d, now, self.cfg), "yes": v["yes"], "chk": self.s["coins"].get(a, {}).get("chk"), "flat": d}
                    self.log("enter", f"[{ACCOUNTS[k]['name']}] {coin['symbol']} near its 30 minute low: bought ${d:.2f} on paper", now)

    def _fill_report(self, coin, now):
        """Add holder and contract data. Returns "ok", "later" or "limit", and whether a request was made."""
        a = coin["address"]
        cached = self.reports.get(a)
        if cached:
            # could it reach 8 votes if every report-based agent said yes? If not, the older report will do
            hopeful = {**coin, "insiders": 0, "top10": 0, "dev_pct": 0, "dev_coins": 0, "mint_auth": False, "freeze_auth": False, "rugged": False, "lp_locked": 100, "risk": 0, "holders": 10 ** 6}
            if now - cached[0] < 300 or hold_vote(hopeful, NEUTRAL, self.cfg)["yes"] < 8:
                coin.update(cached[1])
                return "ok", False
        try:
            fields = report_fields(fetch_report(a))
        except (OSError, ValueError) as e:
            if getattr(e, "code", None) == 429:
                return "limit", True
            c = self.s["coins"].get(a)
            fails = (c["fails"] if c else self.missed.get(a, 0)) + 1
            if c:
                c["fails"] = fails
            else:
                self.missed[a] = fails
            return ("later" if fails < 3 else "ok"), True      # after three failures, vote without it: those agents say no
        self.reports[a] = (now, fields)
        coin.update(fields)
        return "ok", True

    def scan(self, now=None):
        fixed = now
        now = now or time.time()
        feed = latest_coins()
        with self.lock:
            seen, wait = self.s["seen"], self.s["waiting"]
            fresh = [a for a in feed if a not in seen]
            take_raw = self.s["scans"] % self.cfg["raw_every"] == 0
            self.s["scans"] += 1
        if take_raw:
            try:
                for a in raw_launches()[:1]:
                    if a not in seen and a not in fresh:
                        wait.setdefault(a, now)
            except (OSError, ValueError):
                pass             # the other lists still work without this one
        with self.lock:
            ripe = [a for a, t in wait.items() if now - t >= self.cfg["raw_min_age"] * 60]
            due = sorted((a for a, c in self.s["coins"].items() if c["next"] and c["next"] <= now), key=lambda a: self.s["coins"][a]["next"])
            # account positions first, so they are the last thing to lose prices in an outage
            followed = [a for a, c in self.s["coins"].items() if c["next"] and c["src"] != "raw"]
            asked = list(dict.fromkeys(self._held() + [t["a"] for t in self.s["trades"].values()] + fresh + ripe + due + followed))
        pairs, failed = fetch_pairs(asked) if asked else ({}, set())
        now = fixed or time.time()
        with self.lock:
            self.step(pairs, set(asked), now, failed)
            self.follow(pairs, now)
            for a in [a for a, t in wait.items() if now - t > 1800 or a in feed]:
                del wait[a]      # never traded in half an hour, or it is on a list now
            for a in due:        # asked, but it has no market right now: try again at the next re-check
                if a not in pairs and a not in failed:
                    c = self.s["coins"][a]
                    c["next"] = None if now - c["first"] >= self.cfg["recheck_hours"] * 3600 else now + self.cfg["recheck_min"] * 60
        queue = [(a, "raw") for a in ripe if a in pairs and a in wait][:1] + [(a, feed[a]) for a in fresh if a in pairs] + [(a, None) for a in due if a in pairs]
        used, ready = 0, {}
        for a, src in queue:
            if used >= self.cfg["reports_per_scan"]:
                break
            coin = pair_fields(pairs[a], now)
            if coin["price"] <= 0:
                continue
            result, asked_web = self._fill_report(coin, now)
            used += asked_web
            if result == "limit":
                break            # rate limited: the rest wait for the next scan
            if result == "ok":
                ready[a] = (src, coin)
            if asked_web:
                time.sleep(self.cfg.get("report_pause", 0.6))
        # collecting reports takes several seconds, so vote and buy at a price read afterwards
        latest = fetch_pairs(list(ready))[0] if ready else {}
        now = fixed or time.time()
        for a, (src, coin) in ready.items():
            if a not in latest:
                continue
            coin.update(pair_fields(latest[a], now))
            if coin["price"] > 0:
                with self.lock:
                    self.check(coin, src, now)
                    wait.pop(a, None)
        self.buy_dips(pairs, fixed)
        if len(self.s["rows"]) != self.report["rows"] or self.s["scans"] % 20 == 0:
            self.report = lab_report(list(self.s["rows"]))
        with self.lock:
            for k, acc in self.s["accounts"].items():
                acc["curve"] = (acc["curve"] + [[now, self.equity(k)]])[-20000:]
            for a in [a for a, c in self.s["coins"].items() if not c["next"] and now - c["t"] > 3600]:
                if self.s["coins"].pop(a)["src"] == "raw":
                    self.s["seen"].pop(a, None)      # if someone promotes it later, it gets a proper look
                self.reports.pop(a, None)
            for a in [a for a, t in self.s["seen"].items() if now - t > 3 * 86400 and a not in self.s["coins"]]:
                del self.s["seen"][a]
            self.s["status"], self.s["updated"] = "live", now
            self.save()

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.s))
        os.replace(tmp, self.path)

    def view(self, k="strict"):
        with self.lock:
            s, a = self.s, self.s["accounts"][k]
            recent = sorted(((x, c) for x, c in s["coins"].items() if c["votes"]), key=lambda xc: -xc[1]["t"])[:40]
            step = max(1, len(a["curve"]) // 400)
            closed = [c for c in a["closed"] if "hi" in c]
            others = [{"key": o, "name": ACCOUNTS[o]["name"], "equity": self.equity(o), "trades": len(s["accounts"][o]["closed"])} for o in ACCOUNTS]
            return {"account": k, "name": ACCOUNTS[k]["name"], "rule": ACCOUNTS[k]["rule"], "accounts": others, "status": s["status"], "updated": s["updated"], "started": s["started"],
                    "start_cash": a["start_cash"], "equity": self.equity(k), "cash": a["cash"], "votes_needed": self.acfg[k]["votes_needed"], "curve": a["curve"][::step] + a["curve"][-1:],
                    "agents": [{"key": x, "name": n, "job": j, "veto": v} for x, n, j, _, v in AGENTS],
                    "positions": list(a["positions"].values()), "closed": [{**c, "line": thin(c.get("line") or [])} for c in a["closed"][-60:][::-1]],
                    "exit": self.acfg[k]["account_exit"], "signals": self.cfg["chart_signals"], "paused": self.book(k, "", s["updated"])["day_loss"] >= self.cfg["daily_loss_stop"], "trades": len(a["closed"]), "wins": sum(c["pnl"] > 0 for c in a["closed"]), "journal": averages(closed), "bets": {"n": sum(c["pnl"] != c["flat_pnl"] for c in closed), "extra": sum(c["pnl"] - c["flat_pnl"] for c in closed)},
                    "coins": [{"address": x, **{f: c[f] for f in ("symbol", "last", "votes", "yes", "veto", "chk", "src")}} for x, c in recent],
                    "log": s["log"][:40], "lab": self.report, "lab_open": sum(i not in self.by_id for i in s["trades"]), "round_start": s["round_start"], "previous": s["previous"],
                    "unpriced": s["unpriced"], "checks": s["checks"], "following": sum(bool(c["next"]) for c in s["coins"].values())}

    def _loop(self, job, every, retry, label):
        while True:
            t, gap = time.time(), every
            try:
                job()
            except Exception as e:  # keep running through network trouble
                note_problem(f"{label} failed, trying again in {retry} seconds: {e!r}"[:220])
                if label == "scan":
                    self.s["status"] = f"data problem, retrying: {e}"
                gap = 0
            time.sleep(max(retry, gap - (time.time() - t)))

    def run(self):
        self._loop(self.scan, self.cfg["scan_seconds"], 5, "scan")

    def run_watch(self):
        self._loop(self.watch, self.cfg["watch_seconds"], 2, "price check")


def serve(box, port):
    """box["engine"] is filled in once the port is ours."""
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            name = self.path.strip("/")
            if name.startswith("api/") and name[4:] in ACCOUNTS:
                body, kind = json.dumps(box["engine"].view(name[4:])).encode(), "application/json"
            elif name in ("", *ACCOUNTS):
                body, kind = (HERE / "dashboard.html").read_bytes(), "text/html; charset=utf-8"
            else:
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    return ThreadingHTTPServer(("127.0.0.1", port), H)


def main():
    ap = argparse.ArgumentParser(description="12-agent paper-trading committee. No real money.")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--bankroll", type=float, help="starting paper dollars for each account (new runs only)")
    ap.add_argument("--reset", action="store_true", help="archive the old run and start over")
    args = ap.parse_args()
    cfg = dict(CONFIG)
    if args.bankroll:
        cfg["bankroll"] = args.bankroll
    state = HERE / "state.json"
    try:
        # take the port before touching the saved data, so a second copy can never overwrite the first
        box = {}
        server = serve(box, args.port)
    except OSError:
        raise SystemExit("Quorum is already running in another window. Close that window first, then open this again.")
    if args.reset:
        for f in (state, HERE / "journal.csv", HERE / "lab-trades.csv"):
            if f.exists():
                f.rename(f.with_name(f"{f.stem}-{int(time.time())}{f.suffix}"))
    engine = box["engine"] = Engine(cfg, state)
    threading.Thread(target=engine.run, daemon=True).start()
    threading.Thread(target=engine.run_watch, daemon=True).start()
    print(f"Quorum is running on paper money. Strict: http://127.0.0.1:{args.port}/strict   Medium: http://127.0.0.1:{args.port}/medium   Dip: http://127.0.0.1:{args.port}/dip   (Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        with engine.lock:
            engine.save()
        print("\nSaved. Run it again to carry on.")


if __name__ == "__main__":
    main()
