"""Drives the real dispatcher with a fake Telegram session — no token, no network."""
from __future__ import annotations

import itertools
from datetime import datetime, timezone
from typing import Any

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.methods import EditMessageReplyMarkup, EditMessageText, GetMe, SendMessage, SendPhoto, TelegramMethod
from aiogram.types import Chat, Message, PhotoSize, Update, User

from repass.app import create_dispatcher
from repass.config import Config
from repass.i18n import I18n
from repass.repo import Repo

_ids = itertools.count(1000)


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls: list[TelegramMethod] = []
        self.blocked: set[int] = set()  # users who blocked the bot: a message to them fails
        self.never_started: set[int] = set()  # signed in on the website, never opened the chat: the bot may not write

    async def make_request(self, bot: Bot, method: TelegramMethod, timeout: int | None = None) -> Any:
        if getattr(method, "chat_id", None) in self.blocked:
            from aiogram.exceptions import TelegramForbiddenError
            raise TelegramForbiddenError(method, "Forbidden: bot was blocked by the user")
        if getattr(method, "chat_id", None) in self.never_started:
            from aiogram.exceptions import TelegramForbiddenError
            raise TelegramForbiddenError(method, "Forbidden: bot can't initiate conversation with a user")
        if isinstance(method, GetMe):
            return User(id=42, is_bot=True, first_name="Repass", username="repass_test_bot")
        self.calls.append(method)
        if isinstance(method, (SendMessage, SendPhoto)):
            photo = [PhotoSize(file_id=f"ph{next(_ids)}", file_unique_id="u", width=640, height=360)] \
                if isinstance(method, SendPhoto) else None
            return Message(
                message_id=next(_ids), date=datetime.now(timezone.utc),
                chat=Chat(id=method.chat_id, type="private"),
                text=getattr(method, "text", None), caption=getattr(method, "caption", None), photo=photo,
            )
        return True

    async def stream_content(self, *a, **kw):  # pragma: no cover
        if False:
            yield b""

    async def close(self) -> None:
        pass


def text_of(m: TelegramMethod) -> str:
    return getattr(m, "text", None) or getattr(m, "caption", None) or ""


def buttons_of(m: TelegramMethod) -> list:
    markup = getattr(m, "reply_markup", None)
    if markup is None:
        return []
    if hasattr(markup, "inline_keyboard"):
        return [b for row in markup.inline_keyboard for b in row]
    if hasattr(markup, "keyboard"):
        return [b for row in markup.keyboard for b in row]
    return []


class Harness:
    def __init__(self, db_path, admin_ids=frozenset({900}), promo=True, auto_price=False, screenshot_required=False,
                 fee=0, payment_token="", fee_manual=False, commission=10, safe_fee=0):
        self.cfg = Config(
            bot_token="42:TEST", admin_ids=frozenset(admin_ids), support_username="s_sarvar",
            db_path=db_path, commission_percent=commission, page_size=5,
            welcome_image=db_path.parent / "missing.png", logo=db_path.parent / "missing-logo.png",
            promo_enabled=promo, auto_price=auto_price, screenshot_required=screenshot_required,
            listing_fee=fee, payment_token=payment_token, fee_manual=fee_manual, fit_watch=False,
            installment_fee=200_000 if commission else 0,  # no commission: none of an installment either
            safe_fee=safe_fee,
        )
        self.update_id = itertools.count(1)

    async def start(self):
        self.repo = Repo(self.cfg.db_path, self.cfg.commission_percent, promo_enabled=self.cfg.promo_enabled,
                         installment_fee=self.cfg.installment_fee, safe_fee=self.cfg.safe_fee)
        await self.repo.connect()
        self.session = FakeSession()
        self.bot = Bot(self.cfg.bot_token, session=self.session, default=DefaultBotProperties(parse_mode="HTML"))
        self.dp = create_dispatcher(self.repo, I18n(), self.cfg, self.bot)
        return self

    async def stop(self):
        await self.repo.close()

    # ------------------------------------------------------------ sending updates
    def _user(self, uid):
        return {"id": uid, "is_bot": False, "first_name": f"Name{uid}", "username": f"user{uid}"}

    async def _feed(self, update: dict) -> list[TelegramMethod]:
        before = len(self.session.calls)
        upd = Update.model_validate({"update_id": next(self.update_id), **update}, context={"bot": self.bot})
        await self.dp.feed_update(self.bot, upd)
        return self.session.calls[before:]

    async def send(self, uid, text=None, *, contact=None, photo=False):
        msg = {"message_id": next(_ids), "date": int(datetime.now().timestamp()),
               "chat": {"id": uid, "type": "private"}, "from": self._user(uid)}
        if text is not None:
            msg["text"] = text
            if text.startswith("/"):
                msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        if contact:
            msg["contact"] = {"phone_number": contact, "first_name": "X", "user_id": uid}
        if photo:
            msg["photo"] = [{"file_id": f"shot-{uid}", "file_unique_id": "s", "width": 100, "height": 100}]
        return await self._feed({"message": msg})

    async def click(self, uid, data: str):
        cb = {"id": str(next(_ids)), "from": self._user(uid), "chat_instance": "ci", "data": data,
              "message": {"message_id": next(_ids), "date": int(datetime.now().timestamp()),
                          "chat": {"id": uid, "type": "private"}, "text": "old"}}
        return await self._feed({"callback_query": cb})

    async def block(self, uid, blocked=True):
        """The user blocks (or unblocks) the bot: Telegram tells the bot with ``my_chat_member``."""
        self.session.blocked.add(uid) if blocked else self.session.blocked.discard(uid)
        bot_user = {"id": 42, "is_bot": True, "first_name": "Repass"}
        member = lambda status: {"status": status, "user": bot_user, **({"until_date": 0} if status == "kicked" else {})}  # noqa: E731
        upd = {"chat": {"id": uid, "type": "private"}, "from": self._user(uid), "date": int(datetime.now().timestamp()),
               "old_chat_member": member("member" if blocked else "kicked"),
               "new_chat_member": member("kicked" if blocked else "member")}
        return await self._feed({"my_chat_member": upd})

    async def pre_checkout(self, uid, payload: str, amount: int, currency="UZS"):
        """Telegram asks the bot before it takes the money; ``amount`` in tiyin."""
        q = {"id": str(next(_ids)), "from": self._user(uid), "currency": currency, "total_amount": amount,
             "invoice_payload": payload}
        return await self._feed({"pre_checkout_query": q})

    async def pay(self, uid, payload: str, amount: int, charge="tg-charge-1", currency="UZS"):
        """The payment message Telegram sends once the money is taken."""
        msg = {"message_id": next(_ids), "date": int(datetime.now().timestamp()),
               "chat": {"id": uid, "type": "private"}, "from": self._user(uid),
               "successful_payment": {"currency": currency, "total_amount": amount, "invoice_payload": payload,
                                      "telegram_payment_charge_id": charge, "provider_payment_charge_id": "click-1"}}
        return await self._feed({"message": msg})

    # ------------------------------------------------------------ inspecting replies
    def to(self, uid) -> list[TelegramMethod]:
        return [c for c in self.session.calls if getattr(c, "chat_id", None) == uid]

    def texts_to(self, uid) -> str:
        return "\n".join(text_of(c) for c in self.to(uid))

    def button(self, uid, contains: str) -> str:
        """callback_data of the most recent inline button sent to uid whose text contains ``contains``."""
        for call in reversed(self.to(uid)):
            for b in buttons_of(call):
                if contains in b.text and getattr(b, "callback_data", None):
                    return b.callback_data
        raise AssertionError(f"button {contains!r} not found for {uid}")

    def url_buttons(self, uid) -> list[str]:
        return [b.url for c in self.to(uid) for b in buttons_of(c) if getattr(b, "url", None)]


def alerts(calls) -> list[str]:
    return [c.text for c in calls if type(c).__name__ == "AnswerCallbackQuery" and c.text]


def texts(calls) -> str:
    return "\n".join(text_of(c) for c in calls if isinstance(c, (SendMessage, SendPhoto, EditMessageText)))


__all__ = ["Harness", "alerts", "texts", "EditMessageReplyMarkup"]
