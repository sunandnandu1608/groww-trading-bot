from __future__ import annotations

import asyncio
import os
from typing import Any, Callable, Coroutine, Dict, Optional, Tuple

import httpx

from backend.config import TELEGRAM_USER_ID, redact_error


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

    def __init__(self, db: Any = None) -> None:
        self._db = db
        self._update_offset: int = int(db.get_setting("telegram_offset", 0) or 0) if db else 0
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
            "last_error": redact_error(self._last_error) if self._last_error else None,
            "user_id_set": bool(TELEGRAM_USER_ID),
        }

    async def send_approval_request(self, approval: Dict[str, Any]) -> Tuple[bool, str]:
        if not self.configured:
            return False, "Telegram not configured in .env"

        mode = approval.get("mode", "PAPER")
        text = (
            f"[{mode}] Approval Required\n"
            f"Action: {approval['action_type']} ({approval['side']})\n"
            f"Stock: {approval['symbol']}\n"
            f"Qty / Price: {approval['quantity']} sh @ Rs {float(approval['price']):.2f}\n"
            f"Limit: Rs {float(approval['limit_price']):.2f}\n"
            f"Net Value: Rs {float(approval['net_value']):,.2f} (charges Rs {float(approval['charges']):.2f})\n"
            f"Expires: {approval.get('expires_at', 'soon')}\n\n"
            f"{approval['reason']}"
        )
        reply_markup = {
            "inline_keyboard": [
                [
                    {"text": "Approve & Execute",
                     "callback_data": f"approve:{approval['id']}:{approval.get('nonce', '')}"},
                    {"text": "Reject",
                     "callback_data": f"reject:{approval['id']}:{approval.get('nonce', '')}"},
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
                        "reply_markup": reply_markup,
                    },
                )
                resp.raise_for_status()
            self._sent_count += 1
            self._last_error = None
            return True, "Telegram approval alert sent."
        except Exception as exc:
            self._last_error = redact_error(exc)
            return False, f"Telegram send failed: {redact_error(exc)}"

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
            self._last_error = redact_error(exc)
            return False, f"Telegram test failed: {redact_error(exc)}"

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
                    if self._db:
                        self._db.set_setting("telegram_offset", self._update_offset)
                    cb = upd.get("callback_query")
                    if not cb:
                        continue
                    chat = cb.get("message", {}).get("chat", {})
                    if str(chat.get("id", "")) != self._chat_id or chat.get("type") != "private":
                        continue
                    if TELEGRAM_USER_ID and str(cb.get("from", {}).get("id", "")) != str(TELEGRAM_USER_ID):
                        continue
                    parts = str(cb.get("data", "")).split(":")
                    if len(parts) != 3:
                        continue
                    action, raw_id, nonce = parts
                    if action not in ("approve", "reject") or not raw_id.isdigit():
                        continue
                    ok, msg = await on_decision(action, int(raw_id), nonce)
                    async with httpx.AsyncClient(timeout=10.0) as client:
                        await client.post(
                            self._api_url("answerCallbackQuery"),
                            json={"callback_query_id": cb["id"], "text": msg[:180], "show_alert": not ok},
                        )
                        orig_text = cb.get("message", {}).get("text", "")
                        await client.post(
                            self._api_url("editMessageText"),
                            json={
                                "chat_id": self._chat_id,
                                "message_id": cb["message"]["message_id"],
                                "text": orig_text + f"\n\nResult: {msg}",
                            },
                        )
                self._last_error = None
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._last_error = redact_error(exc)
                await asyncio.sleep(3.0)
