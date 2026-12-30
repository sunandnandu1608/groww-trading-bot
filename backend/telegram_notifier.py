from __future__ import annotations

import asyncio
import os
from typing import Any, Callable, Coroutine, Dict, Optional, Tuple

import httpx


class TelegramApprovalNotifier:
    """
    Mobile approval alerts via Telegram Bot API with inline Approve / Reject buttons.
    Configured exclusively via environment variables (.env):
      - TELEGRAM_APPROVALS_ENABLED=true
      - TELEGRAM_BOT_TOKEN=<token from @BotFather>
      - TELEGRAM_CHAT_ID=<your numeric chat id>

    Security:
      - Never logs or returns TELEGRAM_BOT_TOKEN.
      - Callback actions (approve/reject) are accepted ONLY from the configured TELEGRAM_CHAT_ID.
    """

    def __init__(self) -> None:
        self._update_offset: int = 0
        self._running: bool = False
        self._poll_task: Optional[asyncio.Task] = None
        self._last_error: Optional[str] = None
        self._sent_count: int = 0

    @property
    def enabled(self) -> bool:
        return os.getenv("TELEGRAM_APPROVALS_ENABLED", "true").lower() == "true"

    @property
    def _token(self) -> str:
        return os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

    @property
    def _chat_id(self) -> str:
        return os.getenv("TELEGRAM_CHAT_ID", "").strip()

    @property
    def configured(self) -> bool:
        return self.enabled and bool(self._token) and bool(self._chat_id)

    def _api_url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self._token}/{method}"

    def status(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "bot_token_set": bool(self._token),
            "chat_id_set": bool(self._chat_id),
            "configured": self.configured,
            "polling": self._running and self.configured,
            "sent_count": self._sent_count,
            "last_error": self._last_error,
        }

    async def send_approval_request(self, approval: Dict[str, Any]) -> Tuple[bool, str]:
        if not self.configured:
            return False, "Telegram not configured in .env"

        side_emoji = "🟢" if approval["side"] == "BUY" else "🔴"
        text = (
            f"{side_emoji} *GrowwPulse Approval Required*\n"
            f"*Action:* `{approval['action_type']}` ({approval['side']})\n"
            f"*Stock:* `{approval['symbol']}`\n"
            f"*Qty / Price:* `{approval['quantity']} sh @ ₹{float(approval['price']):.2f}`\n"
            f"*Limit (MPP):* `₹{float(approval['limit_price']):.2f}`\n"
            f"*Net Value:* `₹{float(approval['net_value']):,.2f}` (Chg ₹{float(approval['charges']):.2f})\n\n"
            f"_{approval['reason']}_"
        )
        reply_markup = {
            "inline_keyboard": [
                [
                    {"text": "✅ Approve & Execute", "callback_data": f"approve:{approval['id']}"},
                    {"text": "❌ Reject", "callback_data": f"reject:{approval['id']}"},
                ]
            ]
        }
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(
                    self._api_url("sendMessage"),
                    json={
                        "chat_id": self._chat_id,
                        "text": text,
                        "parse_mode": "Markdown",
                        "reply_markup": reply_markup,
                    },
                )
                resp.raise_for_status()
            self._sent_count += 1
            self._last_error = None
            return True, "Telegram approval alert sent."
        except Exception as exc:
            self._last_error = str(exc)
            return False, f"Telegram send failed: {exc}"

    async def send_test_message(self) -> Tuple[bool, str]:
        if not self.configured:
            return False, "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env first."
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(
                    self._api_url("sendMessage"),
                    json={
                        "chat_id": self._chat_id,
                        "text": "✅ GrowwPulse Telegram approval alerts are connected and ready!",
                    },
                )
                resp.raise_for_status()
            self._sent_count += 1
            self._last_error = None
            return True, "Test alert sent to your Telegram chat!"
        except Exception as exc:
            self._last_error = str(exc)
            return False, f"Telegram test failed: {exc}"

    def start_polling(
        self,
        on_decision: Callable[[str, int], Coroutine[Any, Any, Tuple[bool, str]]],
    ) -> None:
        if self._running or not self.configured:
            return
        self._running = True
        self._poll_task = asyncio.create_task(self._poll_loop(on_decision))

    async def stop_polling(self) -> None:
        self._running = False
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None

    async def _poll_loop(
        self,
        on_decision: Callable[[str, int], Coroutine[Any, Any, Tuple[bool, str]]],
    ) -> None:
        while self._running:
            if not self.configured:
                await asyncio.sleep(5.0)
                continue
            try:
                async with httpx.AsyncClient(timeout=20.0) as client:
                    resp = await client.get(
                        self._api_url("getUpdates"),
                        params={"offset": self._update_offset, "timeout": 10},
                    )
                    resp.raise_for_status()
                    payload = resp.json()

                for upd in payload.get("result", []):
                    self._update_offset = max(self._update_offset, int(upd["update_id"]) + 1)
                    cb = upd.get("callback_query")
                    if not cb:
                        continue
                    # Strict chat-ID authorization check
                    from_chat_id = str(cb.get("message", {}).get("chat", {}).get("id", ""))
                    if from_chat_id != self._chat_id:
                        continue
                    data = str(cb.get("data", ""))
                    if ":" not in data:
                        continue
                    action, raw_id = data.split(":", 1)
                    if action not in ("approve", "reject") or not raw_id.isdigit():
                        continue
                    ok, msg = await on_decision(action, int(raw_id))
                    async with httpx.AsyncClient(timeout=10.0) as client:
                        await client.post(
                            self._api_url("answerCallbackQuery"),
                            json={"callback_query_id": cb["id"], "text": msg[:180], "show_alert": not ok},
                        )
                        orig_text = cb.get("message", {}).get("text", "")
                        status_line = f"\n\n{'✅' if ok and action == 'approve' else 'ℹ️'} *Result:* {msg}"
                        await client.post(
                            self._api_url("editMessageText"),
                            json={
                                "chat_id": self._chat_id,
                                "message_id": cb["message"]["message_id"],
                                "text": orig_text + status_line,
                                "parse_mode": "Markdown",
                            },
                        )
                self._last_error = None
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._last_error = str(exc)
                await asyncio.sleep(3.0)
