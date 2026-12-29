"""Explain one lab call in five plain answers. Pure: works from what each pick / book trade stores.

  1. Why now                     the 2-3 strongest score parts in words, plus the company numbers
  2. What would prove it wrong   the book's exit conditions with ₹ levels
  3. How much to risk            shares and the ₹ lost at the stop (after charges), on ₹1 lakh and ₹10 lakh
  4. How sure the model is       the 10-year replay odds for the score band and market (data/score_band_odds.json);
                                 study and face-off books quote their own rule's replay result
                                 (data/big_winner_rules.json, Book.replay);
                                 plus the lab's own record once 20+ such trades have closed
  5. When to sell                the book's exit plan, and a reminder that this is model output
The same wording is described for agents in .claude/skills/lab-explain-review/SKILL.md.
"""
from __future__ import annotations

import json
import os
import re
from functools import lru_cache

from analysis.lab import books as B
from analysis.lab import costs
from analysis.lab import fundamentals as fund
from analysis.lab import hints

_DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
ODDS_FILE = os.path.join(_DATA, "score_band_odds.json")
RULES_FILE = os.path.join(_DATA, "big_winner_rules.json")   # copy of the offline big-winner study's rules
CHOSEN = {"cupid_type_v1": "set in advance from your own description, not picked from past data",
          "momentum_growth_v1": "the best of 6,592 rules tried on 2017-22 and then checked on 2023-26, "
                                "so expect less live",
          "lab_top_rising_v1": "the lab's own rule plus 'no new buys while the market is falling'"}
SMALL_CAPITAL = 100_000.0
LIVE_MIN = 20
HORIZONS = (5, 10, 20, 60)
QUESTIONS = (("why_now", "Why now"), ("wrong_if", "What would prove it wrong"), ("risk", "How much to risk"),
             ("sure", "How sure the model is"), ("sell", "When to sell"))
NOT_A_GUARANTEE = "This is a model's output, not a guarantee: the price can do anything."


def band(total) -> str | None:
    """Score band as used in the replay odds file."""
    if total is None:
        return None
    t = float(total)
    return ("90+" if t >= 90 else "85-89" if t >= 85 else "80-84" if t >= 80 else "70-79" if t >= 70
            else "40-69" if t >= 40 else "below 40")


def parse_why(reason) -> dict | None:
    """The reason record a book trade stores ("Auto: {json}"), or None."""
    reason = str(reason or "")
    if not reason.startswith("Auto: {"):
        return None
    try:
        return json.loads(reason[len("Auto: "):])
    except ValueError:
        return None


def market_of(why: dict | None) -> bool | None:
    """True = falling market (Nifty under its 200-day average) when the call was made; None = unknown."""
    text = str((why or {}).get("market") or "")
    return True if "falling" in text else False if "rising" in text else None


@lru_cache(maxsize=1)
def _odds() -> dict:
    with open(ODDS_FILE, encoding="utf-8") as f:
        return {(o["band"], o["market"]): o for o in json.load(f)["bands"]}


def odds(total, falling: bool) -> dict | None:
    return _odds().get((band(total), "falling" if falling else "rising"))


@lru_cache(maxsize=1)
def study() -> dict:
    """The big-winner study file: {"rules": {id: rule}, "avg_stock": yardstick}."""
    with open(RULES_FILE, encoding="utf-8") as f:
        d = json.load(f)
    return {"rules": {r["id"]: r for r in d["rules"]},
            "avg_stock": d["yardsticks_same_period"]["average_nifty500_stock"]}


def study_result(rule_id: str) -> str | None:
    """One plain line with the rule's own 10-year replay result, or None for an unknown rule."""
    rule = study()["rules"].get(rule_id)
    if not rule:
        return None
    key = next(k for k in rule if k.startswith("replay_book_"))
    r, avg = rule[key], study()["avg_stock"]
    how = (f"a {rule['N']}-stock book picked again each month" if key.endswith("monthly")
           else f"a {rule['N']}-stock book held till the trend fades")
    return (f"In the 10-year replay (2018-2026, after charges, before tax) this exact rule, run as {how}, "
            f"made about {r['yearly_before_tax_pct']:+.1f}% a year ({r['fit_2018_22']:+.1f}% in 2018-22, "
            f"{r['test_2023_26']:+.1f}% in 2023-26) against {avg['yearly_pct']:+.1f}% for the average Nifty 500 "
            f"stock. Its average month was {r['avg_month_pct']:+.1f}% (half the months did better than "
            f"{r['median_month_pct']:+.1f}%); "
            f"its worst month {r['worst_month_pct']:.1f}%, and it fell up to {-r['max_fall_from_peak_pct']:.0f}% "
            f"from a peak. The rule was {CHOSEN.get(rule_id, rule.get('chosen_how', ''))}. "
            "Past results, not a promise.")


def _find(reasons, needle):
    return next((r for r in reasons if needle in str(r)), "")


def _part_phrase(key: str, reasons: list) -> str:
    if key == "rel_strength":
        r = _find(reasons, "Relative strength beats")
        m, ind = re.search(r"beats (\d+)%", r), re.search(r"industry strength (\d+)/100", r)
        txt = f"stronger than {m.group(1)}% of stocks" if m else "stronger than most stocks"
        if ind and int(ind.group(1)) >= 60:
            txt += f", and its industry is strong ({ind.group(1)}/100)"
        return txt
    if key == "high_tight":
        m = re.search(r"(\d+)% below its 52-week high", _find(reasons, "52-week high"))
        if not m:
            return "price near its 1-year high"
        return "price at its 1-year high" if m.group(1) == "0" else f"price {m.group(1)}% below its 1-year high"
    if key == "trend_stage":
        stacked = " with its 50, 150 and 200-day averages stacked up" if _find(reasons, "stacked up") else ""
        return f"in an uptrend: price above its rising 200-day average{stacked}" if _find(
            reasons, "Stage 2") else "trend part of the score"
    if key == "volume":
        m = re.search(r"([\d.]+)x down-day volume", _find(reasons, "down-day volume"))
        return (f"more buying than selling: volume on up days is {m.group(1)}× that on down days" if m
                else "trading volume supports the move")
    if key == "momentum":
        return "the price has been climbing steadily, not in one jump"
    return key


def why_now(score: dict, f: dict | None = None, feats: dict | None = None) -> list[str]:
    parts = {k: float(v) for k, v in (score.get("parts") or {}).items() if v is not None}
    top = sorted(parts.items(), key=lambda kv: -kv[1])[:3]
    top = top[:2] + [kv for kv in top[2:] if kv[1] >= 12]   # a weak third part is not a reason
    out = [f"{_part_phrase(k, score.get('reasons') or [])} ({v:.0f}/20)" for k, v in top]
    if not out:
        out = ["no score parts recorded"]
    if score.get("score3") is not None:
        out.append(f"steady-rise score {float(score['score3']):.0f}/100 (how evenly it climbed over 6 months, "
                   "ranked against the other Nifty 500 stocks)")
    if score.get("climb") is not None:
        out.append(f"long-climb score {float(score['climb']):.0f}/100 (how far it climbed over 6 and 12 months for "
                   "the size of its daily swings, ranked against the other Nifty 500 stocks)")
    bits = [f"{B.NEED_WORDS[k][0]} {B.NEED_WORDS[k][1].format(v)}" for k, v in (feats or {}).items()
            if k in B.NEED_WORDS and v is not None]
    if bits:
        out.append(", ".join(bits))
    if f:
        out.append("company numbers: " + fund.describe(f))
    return out


def _pct(a, b) -> float:
    return (a / b - 1) * 100


def _trail_text(book) -> str:
    start = f"once a close is {book.trail_after_pct:.0%} up, " if book.trail_after_pct else ""
    return f"{start}a fall of {book.trail_pct:.0%} below its best close since buying"


def wrong_if(book, entry: float, sl) -> list[str]:
    out = []
    weekly = " (checked on the week's last trading day)" if book.pit else ""
    if sl:
        out.append(f"the price falls to ₹{sl:,.2f}, {-_pct(sl, entry):.0f}% below the buy price ₹{entry:,.2f}: "
                   f"the stop sells it")
    elif not book.trail_pct:
        out.append("no price stop in this book: only the rules below sell it")
    if book.trail_pct:
        out.append(_trail_text(book))
    if book.fade_below is not None:
        out.append(f"the {B.SCORE_WORDS[book.score_key]} falls below {book.fade_below:.0f}{weekly}")
    if book.exit_stage4:
        out.append("the trend turns down (stage 4" + (", checked on the week's last trading day)" if weekly else ")"))
    if book.pit and book.fade_below is not None:
        out.append(f"it leaves the Nifty 500 list{weekly}")
    if book.repick:
        out.append(f"on the next month's first trading day it is no longer among the top {book.max_open}"
                   + (", or Nifty is under its 200-day average" if book.rising_only else "")
                   + ": sold at the next open")
    if book.exit_actions:
        out.append(f"the lab action turns {' or '.join(book.exit_actions)}")
    if book.max_sessions:
        out.append(f"it is still held after {book.max_sessions} trading sessions: sold at that time limit")
    return out


def risk(book, entry: float, sl, qty=None) -> list[str]:
    out = []
    atr = (entry - sl) / book.stop_atr if book.stop_atr and sl else None
    for cap, label in ((SMALL_CAPITAL, "On ₹1 lakh"), (B.CAPITAL, "On the book's ₹10 lakh")):
        q = int(qty) if (qty and cap == B.CAPITAL) else (B.size(book, entry, atr, capital=cap) or {}).get("qty")
        if not q:
            out.append(f"{label}: one share (₹{entry:,.0f}) is more than one slot (₹{cap / book.max_open:,.0f}), "
                       f"so no trade")
            continue
        head = f"{label}: {q} shares, ₹{q * entry:,.0f}"
        if sl:
            loss = -costs.trade_result(entry, sl, q)["net"]
            out.append(f"{head}; if the stop at ₹{sl:,.2f} is hit you lose about ₹{loss:,.0f} after charges "
                       f"({loss / cap * 100:.1f}% of the ₹{cap / 1e5:g} lakh)")
        else:
            out.append(f"{head}; no stop, so all ₹{q * entry:,.0f} is at risk")
    return out


def live_record(reviews, total, falling, book=None) -> dict | None:
    """The lab's own finished trades in this score band and market (study books: in this book), once
    there are LIVE_MIN of them."""
    b, m = band(total), "falling" if falling else "rising"
    like = ((lambda r: r.get("book") == book.key) if book is not None and book.pit
            else (lambda r: r.get("band") == b and r.get("market") == m))
    done = [r for r in reviews or [] if like(r) and r.get("avg_pct") is not None
            and r.get("label") != "pending review"]
    if len(done) < LIVE_MIN:
        return None
    ex = [r["net_pct"] - r["avg_pct"] for r in done]
    return {"n": len(done), "beat_pct": sum(e > 0 for e in ex) / len(ex) * 100, "avg_excess": sum(ex) / len(ex)}


def sure(total, falling, reviews=None, book=None) -> list[str]:
    head = []
    if book is not None and book.pit:   # the book's own replay result first
        head = [book.replay or study_result(book.study) or f"no replay result for {book.study}"]
        live = live_record(reviews, total, falling, book)
        if live:
            head.append(f"The book's own {live['n']} finished trades: {live['beat_pct']:.0f}% beat the average "
                        f"stock, average lead {live['avg_excess']:+.1f}% (after charges).")
        if book.study:
            return head
    if total is None:
        return head + ["no score recorded, so no replay odds"]
    out = []
    for m in ([falling] if falling is not None else [False, True]):
        o = odds(total, m)
        if not o:
            continue
        beat = o["beat_avg_pct_10d"]
        word = "fewer than half" if beat < 45 else "about half" if beat <= 55 else "more than half"
        lead = ", ".join(f"{o[f'avg_excess_{h}d']:+.1f}% at {h} days" for h in HORIZONS)
        out.append(f"In the 10-year replay, {word} ({beat:.0f}%) of picks scoring {o['band']} in a "
                   f"{o['market']} market beat the average stock over 10 days. Their average lead over the "
                   f"average stock: {lead} (a minus means they trailed; {o['n']:,} picks, before charges).")
        live = None if head else live_record(reviews, total, m)
        if live:
            out.append(f"The lab's own {live['n']} finished trades like this: {live['beat_pct']:.0f}% beat the "
                       f"average stock, average lead {live['avg_excess']:+.1f}% (after charges).")
    return head + (out or [f"no replay odds for a score of {total}"])


def sell(book, entry: float, sl, tp) -> list[str]:
    plan = []
    if tp:
        plan.append(f"take the profit at ₹{tp:,.2f} (+{_pct(tp, entry):.0f}%)")
    if book.trail_pct:
        plan.append("lock in the gain: sell on " + _trail_text(book))
    if sl:
        plan.append(f"cut the loss at ₹{sl:,.2f}")
    if book.fade_below is not None or book.exit_stage4:
        plan.append("otherwise hold while the trend lasts: sell when the score fades or the trend turns down"
                    + (" (checked weekly)" if book.pit else ""))
    if book.repick:
        plan.append(f"picked again each month: sold at the next open once it drops out of the top {book.max_open}"
                    + (" or the market turns down" if book.rising_only else ""))
    if book.exit_actions:
        plan.append(f"sell when the lab action turns {' or '.join(book.exit_actions)}")
    if book.max_sessions:
        plan.append(f"sell after {book.max_sessions} sessions at the latest")
    return [f"{book.name} book: " + "; ".join(plan) + ".", NOT_A_GUARANTEE]


def explain(book, score: dict | None, entry: float, sl=None, tp=None, qty=None, f: dict | None = None,
            falling: bool | None = None, reviews=None, feats: dict | None = None) -> dict:
    """The five answers for one call. entry: buy price (or today's close for a pick not yet bought).
    feats: a study book's stored row["study"] (strength rank, 1-year price change)."""
    score = score or {}
    sl, tp = (float(x) if x is not None and x == x and x > 0 else None for x in (sl, tp))   # x == x: not NaN
    when = sell(book, entry, sl, tp)
    # the holding-time study never graded the long-climb score, so that book gets no hint
    hold = None if book.score_key == "climb" else hints.hold_hint(
        score.get(book.score_key), score.get("stage"), "third" if book.score_key == "score3" else "lab")
    if hold:
        when.insert(-1, "How long to hold: " + hold)
    return {"why_now": why_now(score, f, feats), "wrong_if": wrong_if(book, entry, sl),
            "risk": risk(book, entry, sl, qty), "sure": sure(score.get("total"), falling, reviews, book),
            "sell": when}


def to_markdown(ex: dict) -> str:
    return "\n\n".join(f"**{title}**\n" + "\n".join(f"- {line}" for line in ex[k]) for k, title in QUESTIONS)
