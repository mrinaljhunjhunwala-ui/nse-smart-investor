"""Ghost-trading books: paper-trading experiments that scripts/lab_daily.py runs side by side.

Each book is one idea with its own rules and ₹10,00,000 of virtual money in its own lab account,
so the Experiments page can show which idea makes money after charges and tax. A book is plain
data (the Book fields); entry_rule / size / levels / exit_on_bar apply it. Pure: no Streamlit,
no storage (the job reads and writes).
"""
from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass

from analysis.lab import fundamentals as fund

CAPITAL = 1_000_000.0
SCORE_WORDS = {"total": "lab score", "score3": "steady-rise score", "blend": "main + 52-week score",
               "climb": "long-climb score"}
SCORE_MAX = {"blend": 110}   # main 0-90 + the lab's 52-week part 0-20; the others are out of 100
BUYS = ("STRONG BUY", "BUY")
HUNTER_MOMENTUM = 16.0   # momentum part (out of 20) that counts as "strong momentum"


@dataclass(frozen=True)
class Book:
    key: str
    name: str
    about: str                    # plain words for the Experiments page
    account: str                  # storage keys: never change them once trades exist
    strategy: str
    orders_key: str
    # entry
    min_score: float = 0.0
    actions: tuple = BUYS         # lab actions allowed in; () = any action
    stage2: bool = True
    hunter: bool = False          # needs a breakout today or strong momentum
    bucket: str | None = None     # needs this Tomorrow's Watchlist bucket today (e.g. "dip")
    # Picked live before the close by scripts/lab_close_pick.py (never by the evening run), filled at that
    # day's official close, sold at the next session's open.
    at_close: bool = False
    falling_strong_only: bool = False   # Nifty under its 200-day average: STRONG BUY only
    # Study books (big-winner study, data/big_winner_rules.json): Nifty 500 members only, new buys
    # only after the close of a month's first trading day, slot = book value / max_open, the
    # fade exit (and leaving the Nifty 500) checked on the week's last trading day.
    study: str | None = None      # the rule id in the study file
    needs: tuple = ()             # ((feature, minimum), ...): company numbers or row["study"] features
    non_financial: bool = False   # banks / NBFCs / insurers cannot pass (sales / margins do not apply)
    rank_by: str = "score"        # "score" (lab score) or "rs_pct" (strength rank among the Nifty 500)
    rising_only: bool = False     # no buys while Nifty is under its 200-day average
    # Face-off books (score face-off, 13 Dec 2026): like the study books (Nifty 500 members only,
    # slot = book value / max_open, fade and Nifty 500 membership checked on the week's last trading
    # day) but new buys after the close of every week's last trading day.
    weekly: bool = False
    score_key: str = "total"      # the score entry, ranking and fade use (keys of SCORE_WORDS)
    retired: bool = False         # places no new orders; open trades and pending orders run out
    replay: str = ""              # the book's own replay result, quoted by the Explain card
    repick: bool = False          # monthly: what is no longer in the top max_open sells at the next open
    # sizing: risk_pct of CAPITAL on the stop distance, at most one slot (CAPITAL / max_open)
    risk_pct: float = 0.01
    max_open: int = 20
    # exits (None / empty = not used)
    stop_atr: float | None = None
    target_atr: float | None = None
    stop_pct: float | None = None
    target_pct: float | None = None
    trail_pct: float | None = None
    trail_after_pct: float | None = None   # the trailing stop only starts once a close is this far up
    max_sessions: int | None = None
    fade_below: float | None = None
    exit_stage4: bool = False
    exit_actions: tuple = ()

    @property
    def pit(self) -> bool:
        """Study or face-off book: Nifty 500 members, slot = book value / N, weekly fade check."""
        return bool(self.study or self.weekly)


def _book(key: str, name: str, about: str, **kw) -> Book:
    return Book(key, name, about, account=f"Lab: {name}", strategy=f"Lab book: {key}",
                orders_key=f"lab_book_orders:{key}", **kw)


_FADE = dict(min_score=85, max_sessions=120, fade_below=40, exit_stage4=True)
# The app's original quick-trade rule (the 10-year face-off: ₹1 lakh became about ₹9,700 with it)
_QUICK = dict(falling_strong_only=True, stop_atr=2.0, target_atr=3.0, max_sessions=20, exit_actions=("AVOID", "SELL"))
# The face-off winner, exactly (MARKET_BRAKE_2026-12 / SCORE_FACEOFF_2026-12): 10 slots of book value / 10,
# weekly buys among Nifty 500 members. risk_pct 1.5% on a 15% stop = one slot, so the slot always decides.
_WINNER = dict(_FADE, weekly=True, max_open=10, stop_pct=0.15, risk_pct=0.015)
BOOKS = (
    Book("main", "Main account: hold till fade + 15% stop",
         "The lab's main paper account since 14 Dec 2026, run on the rule that won the 13 Dec score face-off. "
         "Once a week (after the week's last close) it ranks Nifty 500 stocks with a lab score of 85+ in an "
         "uptrend (stage 2), best first, and fills its empty slots at the next open: 10 slots, each a tenth of "
         "the book's value. It sells if the price falls 15% below the buy price, or on the weekly check when "
         "the score is below 40, the trend turns down (stage 4) or the stock leaves the Nifty 500, and after "
         "120 sessions at the latest. No market filter: the brake study found none that helped. Replay: "
         "₹1 lakh became about ₹3.4 lakh after charges and tax in 2017-2026 (16.7% a year before tax, average "
         "stock 11.8%).",
         account="Lab", strategy="Lab main: fade15", orders_key="lab_main_orders",
         replay="In the face-off replay this exact book grew 16.7% a year after charges in Dec 2017 - Dec 2026 "
                "(₹1 lakh became about ₹3.4 lakh after tax) against 11.8% for the average Nifty 500 stock, and "
                "23.1% a year in 2005-2016 against 10.3%. It fell up to 35% from a peak (52% in 2008), and lost "
                "money in about one year in three. Ahead in all 8 start weeks tried, but not by enough to call "
                "the lead over the average stock proven. Past results, not a promise.",
         **_WINNER),
    _book("steady", "Steady-rise score + 15% stop",
          "The face-off's 'third score': how steadily a stock climbed over the last 6 months (a straight line "
          "through 126 days of prices; 1 = a perfectly even climb), ranked against the other Nifty 500 stocks "
          "that day as 0-100. Same rules as the main account: 85+ and an uptrend (stage 2), 10 slots, weekly "
          "buys, sell at 15% below the buy price, when this score falls below 40, on a downtrend or after 120 "
          "sessions. Replay: as good as the lab score (19.9% a year in 2017-2026, 20.1% in 2005-2016), so it "
          "runs here as the backup candidate.",
          score_key="score3", actions=(),
          replay="In the face-off replay this book grew 19.9% a year after charges in Dec 2017 - Dec 2026 "
                 "(average Nifty 500 stock 11.8%) and 20.1% a year in 2005-2016 (average stock 10.3%). It fell up "
                 "to 36% from a peak in 2017-2026 and 74% in 2005-2016. Its lead over the lab score was not "
                 "reliable in both halves of the data. Past results, not a promise.",
          **_WINNER),
    # Owner decision 29 Dec 2026, from the 28 Dec picking test (12 ways of picking, same selling rule).
    _book("climb", "New method: long climb, small swings",
          "The best of 12 picking methods in the 28 Dec 2026 test: how far a stock climbed over the last 6 and 12 "
          "months (leaving out the latest month), divided by how much its price swings from day to day, ranked "
          "against the other Nifty 500 stocks that day as 0-100. Same rules as the main account: 85+ and an "
          "uptrend (stage 2), 10 slots, weekly buys, sell at 15% below the buy price, when this score falls below "
          "40, on a downtrend or after 120 sessions. Replay: about 23% a year in Dec 2017 - Dec 2026 against 11% "
          "for the average stock. Not proven, so it practises here first.",
          score_key="climb", actions=(),
          replay="In the 28 Dec 2026 replay this book grew about 23% a year after charges, before tax, in Dec "
                 "2017 - Dec 2026 (average Nifty 500 stock 11%) and about 17% a year since 2022 (average stock "
                 "12%). It fell up to 39% from a peak, lost money in 2025, and beat the average stock in only 5 of "
                 "2026's 12 months. It was the best of 12 methods tried, so part of its lead may be luck, and some "
                 "delisted stocks have no prices in the test. Past results, not a promise.",
          **_WINNER),
    _book("blend", "Blend: main + 52-week + high bar",
          "The main app's 0-90 score plus the lab's 'near its 52-week high, price swings tightening' part "
          "(0-20), so 0-110. Buys only at 90+ and in an uptrend (stage 2); otherwise the same rules as the main "
          "account: 10 slots, weekly buys, sell at 15% below the buy price, when this score falls below 50, on a "
          "downtrend or after 120 sessions. The main score comes from the main app's last scan of the day; on a "
          "day it is missing, this book neither buys nor fades.",
          score_key="blend", actions=(),
          replay="In the Dec 2026 replay (HIGH_BAR_2026-12) this book grew 14.5% a year after charges in "
                 "2017-2026 (the main app's 75+ high bar 13.6%, the lab score 16.5%, the average stock 11.7%) "
                 "and 16.4% in 2005-2016 (main high bar 14.1%, lab score 25.4%, average stock 10.3%). It fell "
                 "up to 29% from a peak in 2017-2026 and 50% in 2008. Its lead over the main high bar is small "
                 "and not proven month by month, and the lab score did better in both periods. Past results, "
                 "not a promise.",
          **dict(_WINNER, min_score=90, fade_below=50)),
    _book("quick", "Control (old quick-trade rule)",
          "The app's original quick-trade rule, kept as a yardstick with its own ₹10 lakh: buys STRONG BUY and BUY "
          "(only STRONG BUY when Nifty is below its 200-day average), stop 2×ATR below, target 3×ATR above, out "
          "after 20 sessions or when the lab action turns AVOID / SELL. The 10-year face-off says this rule loses "
          "money: ₹1 lakh became about ₹41,000 with the lab score.", **_QUICK),
    # the main "Lab" account's trades from before 14 Dec 2026: same storage keys, old exits, no new buys
    Book("control", "Old quick-trade trades (main account, winding down)",
         "The main Lab account's trades placed before 14 Dec 2026, under the old quick-trade rule. They keep "
         "the exits they were bought with (stop 2×ATR, target 3×ATR, out after 20 sessions or when the lab action "
         "turns AVOID / SELL) until they close; nothing new is bought here. The same rule carries on with fresh "
         "money in 'Control (old quick-trade rule)'.",
         account="Lab", strategy="Lab app auto", orders_key="lab_auto_orders", retired=True, **_QUICK),
    _book("fade15", "Hold till fade + 15% stop",
          "Buys a lab score of 85+ (BUY, uptrend) and holds while the trend lasts: out when the score "
          "drops below 40, the trend turns into a downtrend (stage 4), after 120 sessions, or 15% below "
          "the entry price. Replay: +3.2% a trade better than the average stock, ahead in 6 of 10 years. "
          "This is the daily, 20-stock version of the main account's rule, over every stock the lab scans.",
          stop_pct=0.15, **_FADE),
    _book("fade", "Hold till fade, no stop",
          "Same as the book above but with no 15% stop. Replay: +4.2% a trade better than the average "
          "stock, ahead in 8 of 10 years, but the worst trades fall much further.", **_FADE),
    # account / keys kept from the placeholder version of this book (11 Dec 2026)
    Book("quality", "Quality momentum (Cupid-type)",
         "The big-winner study's 'strong business + strong price' rule, set in advance from your "
         "description: sales and operating profit up 20%+ on last year, return on equity 15%+, operating "
         "margin not lower than last year (banks / NBFCs / insurers cannot pass), price stronger than 90% "
         "of Nifty 500 stocks and an uptrend. Holds the 5 strongest, ₹10 lakh split 5 ways; empty slots "
         "are filled once a month. Sells when the score fades below 40 or the trend turns down (checked "
         "weekly), or after 120 sessions. No stop. Replay: +28% a year before tax.",
         account="Lab: Quality momentum", strategy="Lab book: quality", orders_key="lab_book_orders:quality",
         study="cupid_type_v1", actions=(), non_financial=True, rank_by="rs_pct", max_open=5,
         needs=(("sales_yoy", 20), ("op_yoy", 20), ("roe", 15), ("op_margin_chg", 0), ("rs_pct", 90)),
         max_sessions=120, fade_below=40, exit_stage4=True),
    _book("growth", "Price doubled + profit growing",
          "The best rule from the big-winner study's search: a price at least doubled in a year, stronger "
          "than 90% of Nifty 500 stocks, and operating profit up 20%+ on last year (banks / NBFCs / "
          "insurers cannot pass). Holds the 5 strongest, filled once a month; same exits as the Cupid-type "
          "book, no stop. Replay: +27% a year before tax, but it was picked from 6,592 rules, so expect less.",
          study="momentum_growth_v1", actions=(), stage2=False, non_financial=True, rank_by="rs_pct",
          max_open=5, needs=(("rs_pct", 90), ("ret_252", 100), ("op_yoy", 20)),
          max_sessions=120, fade_below=40, exit_stage4=True),
    _book("rising", "Lab top 10, rising market only",
          "The 10 highest lab scores of 85+ among Nifty 500 stocks, picked again on the first trading day "
          "of each month: whatever has dropped out of the top 10 is sold at the next open. While Nifty is "
          "under its 200-day average it buys nothing and sells everything (cash). No stop, no target. "
          "Replay: +13% a year before tax, with a smaller worst fall than the plain lab top 10.",
          study="lab_top_rising_v1", min_score=85, actions=(), stage2=False, rising_only=True, repick=True,
          max_open=10),
    _book("hunter", "Weekly 7% hunter",
          "Tests the +30%-a-month goal head on: buys the day's breakouts and strongest-momentum names "
          "(lab score 70+, uptrend), aims for +7%, cuts at -4%, and sells after 5 sessions whatever "
          "happens.",
          min_score=70, actions=(), hunter=True, stop_pct=0.04, target_pct=0.07, max_sessions=5),
    # The owner's own 56 paper trades: 34 were up 10%+ at some point, yet the average ended +0.85%
    # (average best point +17%). These two test keeping that 10%.
    # The next-day study (NEXT_DAY_WATCHLIST_2026-12): no rule beat the average stock after charges over the
    # next 1-3 sessions; this book tests its best-evidence list live. 5 sessions: in both stretches of history
    # the dip list's lead was still growing at 5 sessions (checked as a side test, not the study's target).
    _book("dip", "Tomorrow's dip list (experimental)",
          "Tests Tomorrow's Watchlist's experimental list live: stocks with a lab score of 70+ in an uptrend "
          "that fell sharply for 2 days (2-day RSI under 10). Buys at the next open, best lab score first, and "
          "sells at the close 5 sessions later whatever happens. No stop. Replay (2017-2026, bought at the "
          "next open): about +0.2% a day ahead of the average stock before charges, roughly what charges cost, "
          "so it is not proven to make money; this book finds out with live prices.",
          min_score=70, actions=(), bucket="dip", max_sessions=5),
    # Owner decision 14 Dec 2026, from the same study's side-check: strong closers jump at the next open
    # (+0.39% vs the average stock 2017-26, +0.81% 2005-16, before charges), so this book buys them at the
    # close and sells at the open. 10 slots so each trade is about ₹1 lakh (about 0.3% charges a round trip).
    _book("close", "Strong close, sold next open (experimental)",
          "Tests the next-day study's overnight finding live. At about 15:15 it looks at live prices for Nifty "
          "500 stocks that are up on the day, trading within the top tenth of the day's range, on at least 1.5× "
          "their usual 20-day volume. It buys them at that day's official close (strongest volume first, up to "
          "10, about ₹1 lakh each) and sells them all at the next morning's 09:15 open. If the 15:15 check "
          "cannot run, it skips the day: it never picks from the final close afterwards. Replay: such stocks "
          "opened +0.39% above the average stock in 2017-2026 (+0.81% in 2005-2016), about +0.1% after "
          "charges, not proven. Review in mid-February 2027: retired if not level with the average stock.",
          actions=(), stage2=False, at_close=True, max_open=10),
    _book("tp10", "Take profit at +10%",
          "Buys a lab score of 85+ in an uptrend and sells as soon as it is 10% up. Cuts at 7% down, "
          "and sells after 60 sessions whatever happens. Tests banking the 10% that most of your own "
          "paper trades reached and then gave back.",
          min_score=85, stop_pct=0.07, target_pct=0.10, max_sessions=60),
    _book("lock10", "Lock in after +10%",
          "Same buys. Nothing sells it until it closes 10% up; from then on it sells if it falls 5% "
          "below its best close since buying. A hard stop 10% below the buy price and a 120-session "
          "limit apply all along. Tests letting winners run once they have shown a 10% gain.",
          min_score=85, stop_pct=0.10, trail_pct=0.05, trail_after_pct=0.10, max_sessions=120),
    # The owner's own buys from the Lab pages ("📝 Paper trade this"): the main account's money and exit plan,
    # but their own strategy key, so the face-off book above stays a clean test of its rule. Places no orders
    # itself (retired); the daily job fills what the pages queue and runs the exits.
    Book("mine", "Your picks: hold till fade + 15% stop",
         "Stocks you chose yourself with '📝 Paper trade this' on a Lab page. They sit in the main Lab account "
         "but are counted apart, so the main account's own rule test stays clean. The lab runs the exits for "
         "you, the same as the main account: it sells if the price falls 15% below the buy price, when the lab "
         "score falls below 40 or the trend turns down (stage 4), checked every evening, and after 120 sessions "
         "(about 6 months) at the latest. Nothing is bought here unless you ask.",
         account="Lab", strategy="Lab main: your picks", orders_key="lab_hand_orders", retired=True,
         stop_pct=0.15, **_FADE),
)
# CONTROL: the winding-down old trades; MINE: your picks
MAIN, CONTROL, MINE = BOOKS[0], next(b for b in BOOKS if b.key == "control"), BOOKS[-1]


# "Add a trade by hand" on the Lab's Paper Trades page: the evening job sells at the stop or target typed
# there, nothing else. Not in BOOKS: it is no experiment, has no rule and no result row of its own.
HAND = Book("hand", "Added by hand", "Trades you typed in yourself.", account="Lab", strategy="Lab score",
            orders_key="", retired=True)


def _breakout(row: dict):
    return next((b for b in row.get("buckets") or [] if b.get("bucket") == "breakout"), None)


NEED_WORDS = {"sales_yoy": ("sales growth", "{:+.0f}%"), "op_yoy": ("operating profit growth", "{:+.0f}%"),
              "roe": ("ROE", "{:.0f}%"), "op_margin_chg": ("operating margin change", "{:+.1f} points"),
              "rs_pct": ("strength rank among Nifty 500 stocks", "{:.0f}/100"),
              "ret_252": ("1-year price change", "{:+.0f}%")}


def entry_rule(book: Book, row: dict, f: dict | None = None, falling: bool = False,
               day: _dt.date | None = None) -> str | None:
    """The plain-words rule that lets this scan row into the book, or None.

    Study books also need row["n500"] (a Nifty 500 member today) and, for their needs,
    row["study"] = {"rs_pct", "ret_252"}; day checks the company numbers are recent (fundamentals.usable)."""
    if book.at_close:   # picked live before the close (scripts/lab_close_pick.py), never from the final close
        return None
    s = row["score"]
    total, action, stage = float(s.get(book.score_key) or 0), s.get("action"), s.get("stage")
    strong_only = falling and book.falling_strong_only
    allowed = ("STRONG BUY",) if strong_only else book.actions
    if (allowed and action not in allowed) or total < book.min_score or (book.stage2 and stage != 2):
        return None
    if (book.pit and not row.get("n500")) or (book.rising_only and falling):
        return None
    bits = [f"{SCORE_WORDS[book.score_key]} {total:.0f}"
            + (f" (needs {book.min_score:.0f}+)" if book.min_score else ""),
            f"action {action}", "stage 2 uptrend" if stage == 2 else f"stage {stage}"]
    if strong_only:
        bits.append("falling market, so STRONG BUY only")
    if book.rising_only:
        bits.append("rising market (Nifty above its 200-day average)")
    if book.non_financial and (not f or f.get("financial") or (day and not fund.usable(f, day))):
        return None
    have = {**(f or {}), **(row.get("study") or {})}
    for key, lo in book.needs:
        v = have.get(key)
        if v is None or v < lo:
            return None
        label, fmt = NEED_WORDS[key]
        bits.append(f"{label} {fmt.format(v)} (needs {fmt.format(lo)} or more)")
    if book.bucket:
        b = next((b for b in row.get("buckets") or [] if b.get("bucket") == book.bucket), None)
        if not b:
            return None
        bits.append(f"{book.bucket} today: {b.get('reason', '')}")
    if book.hunter:
        brk, mom = _breakout(row), (s.get("parts") or {}).get("momentum")
        if brk:
            bits.append(f"breakout today: {brk.get('reason', '')}")
        elif mom is not None and mom >= HUNTER_MOMENTUM:
            bits.append(f"momentum {mom:.0f}/20 (needs {HUNTER_MOMENTUM:.0f}+)")
        else:
            return None
    return "; ".join(bits)


def rank(book: Book, row: dict) -> tuple:
    """Best first (sort descending): hunter = breakouts, then momentum; study rank_by rs_pct =
    strength among the Nifty 500; others = lab score."""
    s = row["score"]
    if book.hunter:
        return (_breakout(row) is not None, (s.get("parts") or {}).get("momentum") or 0, s.get("total") or 0)
    if book.rank_by == "rs_pct":
        return ((row.get("study") or {}).get("rs_pct") or 0,)
    return (s.get(book.score_key) or 0,)


def size(book: Book, price: float, atr: float | None = None, capital: float = CAPITAL,
         cash: float | None = None) -> dict | None:
    """Shares to buy: risk_pct of the capital over the stop distance, at most one slot (capital / max_open).
    Study books pass capital = the book's value now and cash = what one more slot may spend."""
    if book.stop_atr:
        if not atr:
            return None
        dist = book.stop_atr * atr
    else:
        dist = book.stop_pct * price if book.stop_pct else None
    if price <= 0 or (dist and price - dist <= 0):
        return None
    risk, slot = capital * book.risk_pct, capital / book.max_open
    capped = cash is not None and cash < slot
    slot = min(slot, cash) if capped else slot
    by_risk, by_slot = (risk / dist if dist else float("inf")), slot / price
    qty = int(min(by_risk, by_slot))
    if qty < 1:
        return None
    if book.pit:
        how = (("One slot" if dist else "No stop in this book, so one slot")
               + f": book value ₹{capital:,.0f} ÷ {book.max_open}"
               + (f", but only ₹{slot:,.0f} of cash is left for it" if capped else f" = ₹{slot:,.0f}")
               + f"; ÷ ₹{price:,.2f} = {qty} shares"
               + (f"; the stop ₹{dist:,.2f} below risks about ₹{qty * dist:,.0f}" if dist else ""))
    elif dist:
        how = (f"Risk ₹{risk:,.0f} ({book.risk_pct:.0%} of ₹{capital / 1e5:g} lakh) ÷ ₹{dist:,.2f} to the stop = "
               f"{by_risk:,.0f} shares; one slot is at most ₹{slot:,.0f} = {by_slot:,.0f} shares; "
               f"bought the smaller: {qty}")
    else:
        how = f"No stop in this book, so one slot: ₹{slot:,.0f} ÷ ₹{price:,.2f} = {qty} shares"
    plan = {"qty": qty, "ref_close": round(price, 2), "risk_rs": round(risk) if dist else None,
            "slot_rs": round(slot), "stop_dist": round(dist, 2) if dist else None,
            "atr": round(atr, 2) if atr else None, "how": how}
    if book.stop_atr:   # ATR books keep the logged-close levels (as a bracket order would)
        plan["sl"] = round(price - dist, 2)
        plan["tp"] = round(price + book.target_atr * atr, 2) if book.target_atr else None
    return plan


def levels(book: Book, fill: float, order: dict) -> tuple:
    """(stop, target) once filled: percent books measure from the actual fill price."""
    if book.stop_atr:
        return order.get("sl"), order.get("tp")
    return (round(fill * (1 - book.stop_pct), 2) if book.stop_pct else None,
            round(fill * (1 + book.target_pct), 2) if book.target_pct else None)


def _num(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def exit_on_bar(book: Book, trade: dict, bar, today: _dt.date, score: dict | None = None,
                high_since: float | None = None, week_end: bool = True, member: bool = True):
    """(price, plain reason) to close an open trade on today's daily bar, or None to hold.

    score: today's lab score dict for the stock (None if it was not scanned).
    high_since: highest close from entry to yesterday (only the trailing stop uses it; with
    trail_after_pct it starts once that close is trail_after_pct above the entry price).
    week_end / member: study books check the fade and Nifty 500 membership only on the week's
    last trading day (member: the stock is still in the Nifty 500 list)."""
    o, h, lo, c = (float(bar[k]) for k in ("Open", "High", "Low", "Close"))
    if book.at_close:   # bought at a close: sold at the next session's open, nothing else
        entered = _dt.date.fromisoformat(str(trade["timestamp"])[:10])
        return (o, f"Sold at the next open ₹{o:,.2f}") if today > entered else None
    sl, tp = _num(trade.get("sl")), _num(trade.get("tp"))
    word = "stop"
    entry = _num(trade.get("price"))
    armed = not book.trail_after_pct or bool(entry and high_since and high_since >= entry * (1 + book.trail_after_pct))
    if book.trail_pct and high_since and armed:
        trail = round(high_since * (1 - book.trail_pct), 2)
        if sl is None or trail > sl:
            sl, word = trail, f"trailing stop ({book.trail_pct:.0%} under the best close)"
    if sl and o <= sl:
        return o, f"Gapped below the {word} ₹{sl:,.2f}: sold at the open ₹{o:,.2f}"
    if sl and lo <= sl:
        return sl, f"{word[:1].upper()}{word[1:]} hit at ₹{sl:,.2f}"
    if tp and o >= tp:
        return o, f"Gapped above the target ₹{tp:,.2f}: sold at the open ₹{o:,.2f}"
    if tp and h >= tp:
        return tp, f"Target hit at ₹{tp:,.2f}"
    if book.max_sessions:
        from analysis.verdict_ledger import horizon_target_date
        entered = _dt.date.fromisoformat(str(trade["timestamp"])[:10])
        if horizon_target_date(entered, book.max_sessions) <= today:
            return c, f"Time exit: held {book.max_sessions} sessions, sold at the close"
    if book.pit and not week_end:
        return None
    if book.pit and book.fade_below is not None and not member:
        return c, "Left the Nifty 500 list: sold at the close"
    s = score or {}
    v = s.get(book.score_key)
    if book.fade_below is not None and v is not None and float(v) < book.fade_below:
        word = "Score" if book.score_key == "total" else SCORE_WORDS[book.score_key].capitalize()
        return c, (f"{word} faded to {float(v):.0f}/{SCORE_MAX.get(book.score_key, 100)} "
                   f"(below {book.fade_below:.0f}): sold at the close")
    if book.exit_stage4 and s.get("stage") == 4:
        return c, "Trend turned into a downtrend (stage 4): sold at the close"
    if s.get("action") in book.exit_actions:
        return c, f"Lab action turned {s['action']}: sold at the close"
    return None


def entry_why(book: Book, row: dict, rule: str, plan: dict, f: dict | None, falling: bool,
              day: _dt.date) -> dict:
    """Everything behind one entry, stored with the trade so the page can explain it."""
    s = row["score"]
    out = {"book": book.name, "rule": rule, "logged": day.isoformat(),
           "score": {k: s.get(k) for k in ("total", "action", "stage", "parts", "reasons", "score3", "climb")},
           "fundamentals": f,
           "market": ("Nifty below its 200-day average (falling market)" if falling
                      else "Nifty above its 200-day average (rising market)"),
           "sizing": plan}
    if book.study:
        out["study"] = dict(row.get("study") or {}, rule=book.study)
    return out
