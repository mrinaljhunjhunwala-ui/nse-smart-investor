"""Net result of one delivery (buy today, sell another day) NSE trade after charges and tax. Pure.

Rates checked 11 Dec 2026:
  * STT 0.1% on the buy and on the sell. Budget 2026 raised STT on futures and options only
    (from 1 Apr 2026); delivery stayed at 0.1% each side.
  * NSE transaction charge ₹306.99 + NSE IPFT ₹0.01 = ₹307 per crore of traded value, each side,
    from 1 Mar 2026 (NSE circular NSE/FA/73061, 27 Feb 2026).
  * SEBI turnover fee ₹10 per crore, each side.
  * Stamp duty 0.015% on the buy side only (Indian Stamp Act as amended from 1 Jul 2020).
  * Brokerage ₹20 or 0.1% per order, whichever is lower, minimum ₹5 (groww.in/pricing; a
    zero-brokerage broker would make trades slightly cheaper than shown).
  * DP charge ₹20 per stock per day it is sold (CDSL ₹3.5 + Groww ₹16.5, groww.in/pricing),
    plus GST.
  * Groww's page still lists a separate NSE IPFT charge of 0.0001%; NSE cut IPFT to ₹0.01 per
    crore from 1 Mar 2026 and folded it into the ₹307 above, so it is not added again.
  * GST 18% on brokerage + exchange charge + SEBI fee + DP charge (not on STT or stamp duty).
  * Short-term capital gains (listed shares held 12 months or less): 20% for sales on or after
    23 Jul 2024 (Income Tax Department, "Sale of shares", section 111A), plus 4% health and
    education cess. Every lab book sells well inside 12 months, so long-term tax never applies.
    Surcharge (only for incomes above ₹50 lakh) is left out.
"net" is the headline P&L: after charges, BEFORE tax (owner decision, 11 Dec 2026). "tax" is only an
estimate shown apart: STCG on each winning trade's profit after charges, no refund for a loss (in real
life a loss can cut the tax on other gains in the same year, so the estimate is slightly strict).
Cross-checked against github.com/Shubhamkumartrichy/claude-trading-skills-india (skills/trading-costs
and indian-tax-for-traders, rates as of 31 Oct 2026): same rates and tax; its default broker DP
charge differs by broker, and it also adds IPFT on top of the ₹307 (a few paise per lakh).
"""
from __future__ import annotations

BROKERAGE_MAX = 20.0
BROKERAGE_PCT = 0.001
BROKERAGE_MIN = 5.0
STT = 0.001
EXCHANGE = 307 / 1e7
SEBI_FEE = 10 / 1e7
STAMP_BUY = 0.00015
DP_CHARGE = 20.0
GST = 0.18
STCG = 0.20
CESS = 0.04
TAX_RATE = STCG * (1 + CESS)   # 20.8%


def _side(value: float, buy: bool) -> dict:
    brokerage = max(BROKERAGE_MIN, min(BROKERAGE_MAX, BROKERAGE_PCT * value))
    exch, sebi = EXCHANGE * value, SEBI_FEE * value
    dp = 0.0 if buy else DP_CHARGE
    return {"brokerage": brokerage, "stt": STT * value, "exchange": exch, "sebi": sebi,
            "stamp": STAMP_BUY * value if buy else 0.0, "dp": dp,
            "gst": GST * (brokerage + exch + sebi + dp)}


def trade_result(entry: float, exit_: float, qty: int) -> dict:
    """Gross P&L, charges, net P&L after charges (before tax) and estimated tax (₹), for buying qty at
    entry and selling at exit_."""
    buy, sell = float(entry) * qty, float(exit_) * qty
    sides = [_side(buy, True), _side(sell, False)]
    charges = sum(sum(s.values()) for s in sides)
    gross = sell - buy
    net = gross - charges
    tax = TAX_RATE * max(0.0, net)
    return {"gross": round(gross, 2), "charges": round(charges, 2), "tax": round(tax, 2),
            "net": round(net, 2), "net_pct": round(net / buy * 100, 3) if buy else 0.0}
