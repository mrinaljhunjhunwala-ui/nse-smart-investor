---
name: lab-explain-review
description: Explain a lab call or review a closed lab book trade the same way the lab app does. Use when asked "why did the lab pick X", "explain this lab call / trade", "how did the lab's trades do", or when reviewing the ghost-trading books. Gives the five-question format and the review labels with their exact definitions.
---

# Explain a lab call, review a lab trade

The owner is not a coder or trader: plain words, numbers with ₹ and %, no jargon without a few-word explanation.
Use the code, do not re-derive it:
- `analysis/lab/explain.py`: `explain(book, score, entry, sl, tp, qty, f, falling, reviews)` → five answers; `to_markdown()`.
- `analysis/lab/review.py`: `review(trade, bars, daily)` → label + numbers; `suggest(labels)` → "what this suggests".
- Replay odds: `analysis/lab/data/score_band_odds.json` (10-year point-in-time Nifty 500 replay, before charges).
- Study books (`Book.study` set: Cupid-type `cupid_type_v1`, Price doubled `momentum_growth_v1`, Lab top 10 rising
  `lab_top_rising_v1`): exact rules and their replay results in `analysis/lab/data/big_winner_rules.json` (copy of
  the offline big-winner study). Nifty 500 only, buy after the close of a month's first trading day, slot = book
  value ÷ N, fade checked on the week's last trading day; the re-pick book sells dropouts at the next open.
- Stored data (lab storage, kv user `_system`): a book trade's `reason` is `"Auto: {json}"` (rule, score with 5 parts
  and reasons, fundamentals, market, sizing, fill); `lab_reviews` = {trade id: review}; `lab_books_daily` = daily
  equity per book + the average-stock level; `lab_fundamentals` = weekly company numbers.
- Book rules: `analysis/lab/books.py` (`BOOKS`). Charges: `analysis/lab/costs.py`.

## Explain a call: always these five answers
1. **Why now**: the 2-3 strongest of the five score parts (each /20: trend, strength vs other stocks, near the 1-year
   high, volume, momentum) in words, plus the company numbers line if there is one. Banks / NBFCs / insurers:
   ROE, P/B, P/E only, never ROCE or debt/equity.
2. **What would prove it wrong**: the book's exit conditions with ₹ levels: the stop price and how far below the buy
   price it is, "score falls below 40", "trend turns down (stage 4)", the trailing stop, the time limit.
3. **How much to risk**: shares and ₹ on ₹1 lakh and on the book's ₹10 lakh (1% risk, at most capital ÷ max open per
   stock: 20, or the study book's 5 / 10), and the ₹ lost if the stop is hit, after charges.
4. **How sure the model is**: the replay entry for the score band (90+, 85-89, 80-84, 70-79, 40-69, below 40) and
   market (falling = Nifty under its 200-day average): share of such picks that beat the average stock over 10 days
   ("about half" for 45-55%) and their average lead at 5/10/20/60 days. Once the lab has 20+ reviewed trades in that
   band and market, add their own record (after charges). Study books instead quote their own rule's replay result
   (yearly return before tax, 2018-22 / 2023-26, worst month, largest fall, how the rule was chosen) and, from 20
   reviewed trades, the book's own record.
5. **When to sell**: the book's exit plan, then: "This is a model's output, not a guarantee."

## Review labels (one per closed trade, first that applies)
| Label | Exact rule |
|---|---|
| sold too late | best close while held ≥ +10% vs the buy price, but sold under +3% |
| sold too early | sold on a stop or target, and a close in the next 10 sessions ≥ 5% above the sale price |
| pending review | sold on a stop or target, fewer than 10 sessions since, not yet 5% above |
| right | P&L after charges > 0 and above the average stock's % over the same days |
| lagged | P&L after charges > 0 but below the average stock |
| wrong market | a loss, and the average stock fell about as much or more (within 1 point) |
| wrong | a loss, and worse than the average stock |

Average stock = equal-weight Nifty 500 level from `lab_books_daily`, last level before the buy date to the sale date.
P&L is after charges, before tax (owner decision). "What this suggests" (5+ reviewed trades, a label at ≥25% and ≥2):
many "sold too late" → lock in profits sooner; "sold too early" → stops or targets too tight; "wrong market" → add a
market filter; "wrong" → the entry rule is weak.
