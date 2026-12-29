"""
utils/telegram.py — Phase 4b
Telegram Bot integration for trade signal alerts.

Set these in your environment (or .env file) before using:
    TELEGRAM_BOT_TOKEN   =  your bot token from @BotFather
    TELEGRAM_CHAT_ID     =  your chat / channel ID

Optional second bot ("Model report": scorecards and job health, so they do not clutter
the "Market & calls" chat): TELEGRAM_MODEL_BOT_TOKEN. TELEGRAM_MODEL_CHAT_ID is only needed when
it should write somewhere else than TELEGRAM_CHAT_ID (a private chat has one id for every bot).

Obtain your chat ID by messaging your bot and calling:
    https://api.telegram.org/bot<TOKEN>/getUpdates

Usage:
    from utils.telegram import TelegramAlerter
    alert = TelegramAlerter()
    alert.send_signal("RELIANCE.NS", "BUY", 2850.0, sl=2790.0, tp=2970.0)
"""

import os
import requests
from typing import Optional


def bots(model: bool = False) -> list:
    """(token, chat_id) pairs to try, in order. model=True is for the "Model report" bot
    (scorecards, job health): TELEGRAM_MODEL_* first, then the main bot, so a missing or
    wrong second bot never silences a message."""
    out = []
    for prefix in (("TELEGRAM_MODEL",) if model else ()) + ("TELEGRAM",):
        pair = (os.getenv(f"{prefix}_BOT_TOKEN", "").strip(),
                os.getenv(f"{prefix}_CHAT_ID", "").strip() or os.getenv("TELEGRAM_CHAT_ID", "").strip())
        if all(pair):
            out.append(pair)
    return out


class TelegramAlerter:
    """Sends formatted trade-signal messages to a Telegram chat/channel."""

    BASE_URL = "https://api.telegram.org/bot{token}/{method}"
    _backup = None   # (token, chat_id) to retry on; only the "Model report" bot has one

    def __init__(
        self,
        token: Optional[str] = None,
        chat_id: Optional[str] = None,
        model: bool = False,
    ):
        if model and not (token or chat_id):
            pairs = bots(model=True)
            if pairs:
                token, chat_id = pairs[0]
                self._backup = pairs[1] if len(pairs) > 1 else None
        # Strip: a secret saved with a trailing newline / space makes the URL
        # .../bot<token>%0A/sendMessage, which Telegram answers with 404 (seen in
        # the first provider-canary run, 2026-11-14). alerts/check_alerts.py strips too.
        self.token   = (token   or os.getenv("TELEGRAM_BOT_TOKEN", "")).strip()
        self.chat_id = str(chat_id or os.getenv("TELEGRAM_CHAT_ID", "")).strip()

        if not self.token or not self.chat_id:
            print(
                "  [Telegram] WARNING: BOT_TOKEN or CHAT_ID not set.\n"
                "  Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID env vars to enable alerts.\n"
                "  Alerts will be printed to console instead."
            )
            self._console_only = True
        else:
            self._console_only = False

    # ── Public API ─────────────────────────────────────────────────────────────

    # ── Internal ───────────────────────────────────────────────────────────────

    @staticmethod
    def _escape_md(text) -> str:
        """Escape Telegram legacy-Markdown special characters in dynamic
        content so an unbalanced entity (most commonly an odd number of
        underscores in a screen name or reason string) doesn't make the
        whole message fail to send. Per Telegram's Bot API, in the legacy
        Markdown parse mode '_', '*', '`', '[' can be escaped with a
        preceding backslash to be treated as literal characters."""
        text = str(text)
        for ch in ("\\", "_", "*", "`", "["):
            text = text.replace(ch, "\\" + ch)
        return text

    def send_signal(
        self,
        ticker:   str,
        action:   str,          # "BUY" | "SELL" | "HOLD"
        price:    float,
        sl:       Optional[float] = None,
        tp:       Optional[float] = None,
        strategy: str = "",
        reason:   str = "",
    ) -> bool:
        """
        Send a formatted trade signal.

        Args:
            ticker:   e.g. "RELIANCE.NS"
            action:   "BUY", "SELL", or "HOLD"
            price:    Current / entry price in INR
            sl:       Stop-loss level
            tp:       Take-profit level
            strategy: Strategy name for context
            reason:   Brief reason string

        Returns:
            True if message sent (or printed), False on API error.
        """
        # Real IST: the alert jobs run on UTC runners, where now() printed UTC
        # under an "IST" label (5.5 h early).
        from utils.snapshot_time import ist_now
        now  = ist_now().strftime("%d %b %Y  %H:%M IST")
        icon = {"BUY": "🟢", "SELL": "🔴", "HOLD": "🟡"}.get(action.upper(), "⚪")

        # FIX TG1: escape dynamic, data-derived fields — ticker/strategy/reason
        # come straight from trading/signals.py and routinely contain
        # underscores (e.g. "Pullback_SMA_20", "RSI_Bull_Div"), which would
        # otherwise unbalance Telegram's legacy Markdown entity parsing and
        # silently fail the send.
        _ticker   = self._escape_md(ticker)
        _strategy = self._escape_md(strategy) if strategy else strategy
        _reason   = self._escape_md(reason) if reason else reason

        lines = [
            f"{icon} *{action.upper()} SIGNAL — {_ticker}*",
            "━━━━━━━━━━━━━━━━━━━━━━",
            f"📅 {now}",
            f"💰 Price    : ₹{price:,.2f}",
        ]
        if sl is not None:  lines.append(f"🛡 Stop-Loss : ₹{sl:,.2f}  ({(sl/price-1)*100:+.2f}%)")
        if tp is not None:  lines.append(f"🎯 Target    : ₹{tp:,.2f}  ({(tp/price-1)*100:+.2f}%)")
        if sl is not None and tp is not None:
            rr = abs(tp - price) / abs(price - sl) if abs(price - sl) > 0 else 0
            lines.append(f"📊 R:R       : 1 : {rr:.1f}")
        if strategy: lines.append(f"⚙️ Strategy  : {_strategy}")
        if reason:   lines.append(f"📝 Reason    : {_reason}")
        lines.append("━━━━━━━━━━━━━━━━━━━━━━")
        lines.append("_⚠️ For educational purposes only. Not investment advice._")

        message = "\n".join(lines)
        return self._send(message)

    def send_portfolio_summary(self, summary: dict) -> bool:
        """
        Send a portfolio daily summary.

        Args:
            summary: dict with keys: date, portfolio_value, daily_pnl, open_trades
        """
        pnl_icon = "📈" if summary.get("daily_pnl", 0) >= 0 else "📉"
        lines = [
            "📋 *PORTFOLIO SUMMARY*",
            "━━━━━━━━━━━━━━━━━━━━━━",
            f"📅 {summary.get('date', '')}",
            f"💼 Value    : ₹{summary.get('portfolio_value', 0):,.0f}",
            f"{pnl_icon} Day P&L  : ₹{summary.get('daily_pnl', 0):+,.0f}",
            f"📂 Open     : {summary.get('open_trades', 0)} positions",
            "━━━━━━━━━━━━━━━━━━━━━━",
        ]
        return self._send("\n".join(lines))

    def send_text(self, text: str) -> bool:
        """Send raw text message."""
        return self._send(text)

    # ── Internal ───────────────────────────────────────────────────────────────

    def _send(self, text: str) -> bool:
        if self._console_only:
            print(f"\n  [Telegram CONSOLE]\n{text}\n")
            return True

        if self._post(self.token, self.chat_id, text):
            return True
        if self._backup:
            print("  [Telegram] model bot failed — sending on the main bot")
            return self._post(*self._backup, text)
        return False

    def _post(self, token: str, chat_id: str, text: str) -> bool:
        url = self.BASE_URL.format(token=token, method="sendMessage")
        payload = {
            "chat_id":    chat_id,
            "text":       text,
            "parse_mode": "Markdown",
        }
        try:
            resp = requests.post(url, json=payload, timeout=10)
            if resp.status_code == 200:
                return True
            if resp.status_code == 400:
                # Telegram could not parse the Markdown (most often one stray
                # "_", as in "price_store: ..."). Don't lose the message:
                # resend the same text with no parse mode.
                print(f"  [Telegram] Markdown rejected ({resp.text[:120]}) — resending as plain text")
                plain = requests.post(url, json={"chat_id": chat_id, "text": text}, timeout=10)
                if plain.status_code == 200:
                    return True
                resp = plain
            print(f"  [Telegram] Error {resp.status_code}: {resp.text[:200]}")
            return False
        except requests.RequestException as e:
            # The exception text quotes the URL, and the URL holds the bot token.
            print(f"  [Telegram] Network error: {str(e).replace(token, '***')}")
            return False
