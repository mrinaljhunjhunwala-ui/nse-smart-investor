# Should weak breadth block the "trend_up" label? (G5, 2026-12-04)

Script: `research/regime_breadth_label.py`. Educational research only; nothing here is investment advice.

## Question

The daily calibration kept flagging days when the app says the market is trending up while fewer than half of NSE stocks sit above their 50-day average. Would changing the label fix that, and would BUY calls improve?

Production passes `breadth=None` live, and `score.py` only reacts to `trend_down` / `risk_off`, so `trend_up` versus `range` does not change any score today.

## Rules (fixed before looking at results)

- **cur**: `classify_history(nifty, vix, None)`, what production does.
- **A**: `classify_history` with breadth = % of study stocks above their 50-day average (the existing breadth rule, `trend_up` needs 60%).
- **B**: cur, but `trend_up` becomes `range` when that breadth is under 50%.
- Test: BUY / STRONG BUY observations on days where cur = `trend_up`, split by breadth (A: under 60 vs not; B: under 50 vs not). Per-week means, Newey-West t, in both alternating-quarter folds.
- Adoption rule (#235): t > 2 in both folds.

## Data

484 study stocks (all with prices), breadth from 2021-03-05 to 2026-12-03, observations from `regime_observations.csv`, label comparison from 2022-07-13. Prices from yfinance (cached pickle).

## Results

Label days since Jul 2022:

| label | cur | A | B |
|---|---|---|---|
| trend_up | 618 | 378 | 480 |
| range | 282 | 601 | 420 |
| trend_down | 162 | 83 | 162 |
| risk_off | 21 | 21 | 21 |

BUY calls on cur = `trend_up` days, 20-session gain over Nifty (`nx20`), weak breadth vs healthy:

| | weak | healthy | diff | t, all | t, fold even / odd |
|---|---|---|---|---|---|
| A (under 60%) | 0.95 | 2.77 | -1.81 | -1.99 | -1.78 / -1.30 |
| B (under 50%) | 0.77 | 2.69 | -1.92 | -1.67 | -0.95 / -1.85 |

BUY calls did look weaker when few stocks were taking part, but no variant reaches t > 2 in both folds on any of the four metrics (5d and 20d return, 20d over Nifty, 20d over the same-day average). A few single cells pass |t| 2 (A ux20 even -2.05, B fwd_20d odd -2.17, B ux20 even -2.44), never both folds of the same metric.

Scoring impact: A would release the bear scoring on 79 days and switch it on for none; B changes it on 0 days. On the 62 A-released dates with observations, 20-day momentum IC was -0.047 and 5-day reversal IC +0.017. That is consistent with strong stocks lagging on those days, so releasing the caution would have been wrong; it is small, and no significance test was done.

Universe effect: on 2026-12-02, 57.2% of the 484 study stocks were above their 50DMA against 45.8% of all NSE EQ names. B would still read `trend_up` today, so it would not fix the mismatch the calibration flagged.

## Decision

No change. Leave the label and scoring as they are; B changes no scores, A fails the rule and releases caution that looks needed.

## Limits

- Today's stock list, so survivorship bias.
- 20-session windows overlap, so the t-stats are optimistic.
- Observations come from an older score version.
- A and B differ from the October study ([REGIME_BREADTH_2026-10-07](REGIME_BREADTH_2026-10-07.md)), whose prospective re-test stays scheduled for April 2027.
