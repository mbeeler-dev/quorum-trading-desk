# Changes

## Dec 8, 2026: Dip account added after a chart study

**Changed:** a third $100 paper account, Dip, with its own buying and selling rule (see README). Strict, Medium and the lab are unchanged.

**The study:** minute charts from GeckoTerminal for 124 of the coins Quorum had looked at (the ones big enough to trade). Rules were worked out on the first 62 coins and then checked on the other 62. Costs of about 5% a trade are included. Average result per trade when selling everything at +25%, -25% or one hour:

| Rule | First half | Second half |
|---|---|---|
| Buy at first sight once it is active (control) | -6% (40 trades) | -9% (52) |
| Near its 30 minute low (the Dip rule) | +9% (31) | -6% (36) |
| Breakout to a new 30 minute high | -1% (17) | -12% (15) |
| Breakout from a tight range | +1% (15) | -19% (12) |
| Pullback in an uptrend | -12% (21) | -5% (13) |
| Steady uptrend | -12% (24) | -4% (15) |

- **No rule made money on the coins it was checked on.** Dip is a test, not a proven strategy.
- Held up in both halves: coins near their 30 minute low lost less than coins well above it.
- Selling everything at +25% did better than the half-at-+50% rule in most of the tests.
- Limits: about 19 hours of one market, few trades per rule, and pool sizes were not known minute by minute.

**How to judge it:** after 100 Dip trades, compare its average with Coin flip in the lab. If it is not clearly above both zero and Coin flip, drop it.

**To undo:** switch Dip off as the README says. The previous version is in `backup-2026-12-08-before-dip`.

## Dec 7, 2026, about 9:35 PM ET: accounts back to the earlier selling rule

**Changed**

- Both accounts sell by the fixed rules again (stop at -25%, half at +50%, trail the rest by 25%, one hour limit) instead of chart reading.
- Every bet is 5%. The larger bets at 11 and 12 votes are off.

**Not changed:** which coins get bought, the vetoes, the 15% daily loss pause, balances and history. The lab still runs all five exits on every coin.

**Evidence, as of 9:31 PM.** For each coin the accounts bought, the lab followed the same entry under the fixed rules:

| Account | Trades | Actual, chart exit | Same trades, fixed rules |
|---|---|---|---|
| Strict | 10 | -$5.63 | about +$1.34 (2 lab trades still open, at current prices) |
| Medium | 20 | -$13.70 | about -$8.18 (1 still open) |

- Much of Strict's difference is one coin, XStrategy (-7% against +87% and still open).
- Across all 59 promoted or active lab coins at least an hour old, the two exits were about equal: fixed -8.1%, chart -6.6% on average.
- Larger bets: 5 trades, all losers, $1.28 worse than flat bets.

**Looked at and left alone:** entry rules. Nothing winners had in common held up in both the earlier round (68 coins) and this one (90). Coins with 10 or more votes averaged +19% before (4 coins) and -18% now (11 coins).

**How to judge it:** compare "Fixed rules" and "Chart reading" in the lab after 200 finished trades.

**To undo:** copy `quorum.py`, `dashboard.html`, `README.md` and `test_quorum.py` back from `backup-2026-12-07-chart-exit` and restart. Leave `state.json` where it is, or newer trades are lost.
