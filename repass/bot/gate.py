"""The chat opens after the Mini App: there we learn the phone (iPhone or Android) and the person leaves their number.

- not opened yet, or no number left: every message and button is answered with «Open Repass»;
- an iPhone: the same, with the iPhone app offered first;
- Android or a computer: the chat works as it always did.

What is never closed: the language, /start and its links (the code to sign in to the iPhone app), support, a bill and
its payment, turning the mailing or a renewal off, a form already being filled in, the admins. Without the Mini App
there is no gate at all.
"""
from __future__ import annotations

from typing import Any

from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from .callbacks import AlertCb, BoostCb, CardCb, LangCb, MailCb, MyCb, NutrCb, OfferCb, SafeCb
from .context import Ctx
from .ui import app_btn, kb, store_rows

IOS, ANDROID, DESKTOP = "ios", "android", "desktop"

OPEN_COMMANDS = ("start", "menu", "cancel", "app", "support", "id")
OPEN_BUTTONS = tuple(c.__prefix__ for c in (LangCb, BoostCb, NutrCb, MailCb))  # bills and «don't send»


def passed(ctx: Ctx) -> bool:
    return (not ctx.cfg.webapp_enabled or ctx.is_admin
            or ctx.user.get("device") in (ANDROID, DESKTOP) and bool(ctx.user.get("contact_phone")))


def screen(ctx: Ctx, query: str = "") -> tuple[str, InlineKeyboardMarkup]:
    """What a person who has not passed reads; ``query`` opens the Mini App on what they pressed."""
    open_row = [app_btn(ctx, ctx.t("app.open_btn"), query)]
    if ctx.user.get("device") == IOS:
        return ctx.t("gate.ios"), kb(*store_rows(ctx), open_row)
    return ctx.t("gate.open"), kb(open_row)


def _query(data: str) -> str:
    """The Mini App's screen for a button pressed in the chat; empty: its first page."""
    prefix, _, rest = data.partition(":")
    action, _, rest_id = rest.partition(":")
    number = rest_id.partition(":")[0]
    if prefix == CardCb.__prefix__:
        return f"listing={action}"
    if prefix == AlertCb.__prefix__:
        return "alerts=1"
    if prefix in (OfferCb.__prefix__, SafeCb.__prefix__) and number not in ("", "0"):
        if action in ("bid", "new", "new!"):  # these carry a listing
            return f"listing={number}"
        return f"{'offer' if prefix == OfferCb.__prefix__ else 'deal'}={number}"
    return ""


def _exempt(ctx: Ctx, event: Message | CallbackQuery, data: dict[str, Any]) -> bool:
    if data.get("raw_state"):  # in the middle of a form: let them finish
        return True
    if isinstance(event, CallbackQuery):
        prefix, _, rest = (event.data or "").partition(":")
        return prefix in OPEN_BUTTONS or prefix == MyCb.__prefix__ and rest.startswith("pay:")
    if event.successful_payment or event.contact:
        return True
    text = event.text or ""
    if text.startswith("/"):
        return text[1:].split(maxsplit=1)[0].partition("@")[0] in OPEN_COMMANDS if len(text) > 1 else False
    return text in ctx.i18n.variants("menu.support")


async def stopped(ctx: Ctx, event: Message | CallbackQuery, data: dict[str, Any]) -> bool:
    """True: the person was asked to open the app instead, and the handler must not run."""
    if passed(ctx) or _exempt(ctx, event, data):
        return False
    if isinstance(event, CallbackQuery):
        await event.answer()
    text, markup = screen(ctx, _query(event.data or "") if isinstance(event, CallbackQuery) else "")
    await data["bot"].send_message(ctx.user_id, text, reply_markup=markup)
    return True
