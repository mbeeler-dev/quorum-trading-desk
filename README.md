# Quorum: a 12-agent paper-trading committee

Paper money only. There is no wallet, key or order code in it.

## Run it on a Mac

Double-click `Start Quorum.command`. It opens three browser tabs, one per paper account:

- Strict: http://127.0.0.1:8787/strict
- Medium: http://127.0.0.1:8787/medium
- Dip: http://127.0.0.1:8787/dip

Close the Terminal window or press Ctrl-C to stop. Opening it again carries on where it left off.
If it says Quorum is already running, close the other Quorum window first.

## The accounts

Each starts with $100. Every bet is 5% of the account, however many agents agree.

- **Strict** needs 10 of 12 votes and holds up to 4 trades.
- **Medium** needs 8 of 12 votes and holds up to 8 trades.
- **Dip** is an experiment and ignores the vote count. It buys a coin within 4% of its lowest price of the last 30 minutes if at least $3,000 traded in the last 15. It sells everything at +25%, at -25%, or after one hour, and holds up to 4 trades. It needs 30 minutes of prices after every restart. To switch it off, add `"max_open": 0` to it in `ACCOUNTS`.

In all three, the rug filter, size calc and risk gate can each veto alone. An account buys a coin at most once.

## How a trade happens

1. Every 30 seconds it reads five DexScreener lists of promoted, boosted and recently updated Solana coins. Once a minute it also samples one raw launch from RugCheck.
2. Twelve agents vote on each coin, then vote again every 10 minutes for 6 hours. Raw launches with almost no trading are dropped.
3. Approved coins are bought on paper, with fees, slippage and price impact taken off.
4. Open trades are re-priced every 10 seconds. If the price jumps past the stop, it fills at the worse price.

## How the accounts sell

Strict and Medium use fixed rules, restored on Dec 7, 2026:

- **Stop:** sells at -25%, or if half the pool disappears. A fast crash can fill well below that.
- **Profit:** sells half at +50%, then the rest once it falls 25% from its high.
- **Time limit:** sells whatever is left after one hour.

To go back to chart reading, set `"account_exit": "chart"` in `CONFIG` and restart. `CHANGES.md` has the evidence behind the switch.

## Chart exit, still tested in the lab

Nobody can know the top in advance. This reads the chart and reacts to it:

- **Stop:** sells at -25%, or if half the pool disappears.
- **Warning signs:** trend turned down, broke its 5 minute low, more sellers than buyers, volume dried up, sliding from its high. After the first 5 minutes it sells when 3 of the 5 last for 15 seconds.
- **Profit guard:** once a trade has been up 15%, it sells if the price falls too far from its high. The gap is 8% to 25%, wider for jumpier coins.
- **Stall:** sells if there is no new high for 45 minutes. Otherwise a healthy trade can run for up to 4 hours.

The chart is built from Quorum's own price readings, so it needs 3 minutes of prices after a restart.

If an account loses 15% within 24 hours it stops buying until that passes.

## Risk lab

Both accounts share it. Eight rule sets each buy a coin once, the first time a check passes their rule, with a pretend $5.
Coin flip is the control: random entries into the same kinds of coins. A rule set that cannot beat it is not adding anything.

- Scores are taken one hour after buying, win or lose.
- Every trade is also run through five exits: chart reading, fixed rules (sell half at +50% and trail, 1 hour limit), tighter stop, quick profit and longer hold. Rule sets are scored on the fixed rules. Those are compared four hours after buying.
- A coin with 5 or more buys and no sells in the past hour pays back nothing, as a trap would. A coin whose price feed disappears is a loss.
- A trade is not scored if prices were unavailable for over five minutes in its first hour, for example because the Mac slept.
- Coins on launch curves other than pump.fun's cannot be priced and are left out, which may flatter the results.
- Wait for 200 trades and a range fully above zero before believing a rule set. Then check it on new coins.
- Rule sets often buy the same coins, so their results are related, and one wild hour in the market affects them all.

## Files

- `journal.csv`: every account trade, with best point, worst point, time held, cost and reason sold
- `lab-trades.csv`: every lab trade with all its exits
- `errors.log`: network trouble
- `state.json`: the saved run. `state-before-v6.json` is a backup from before the two accounts
- `trades.csv` and `lab.csv`: results from earlier versions, no longer updated

## Options

`python3 quorum.py --reset` archives the run and starts over. `--bankroll 500` sets the starting amount for a new run.
All other settings are in `CONFIG`, `ACCOUNTS` and `EXITS` in `quorum.py`. `python3 test_quorum.py` runs the offline checks.

## Limits

- Real coins can collapse in seconds, and the price feed may lag.
- Fees and slippage are assumptions. Real fills on new coins are often worse.
- It does not read X or Telegram, and it does not track famous wallets.
- The thresholds are starting guesses and have not been shown to make money.
