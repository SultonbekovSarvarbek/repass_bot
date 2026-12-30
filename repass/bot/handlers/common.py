"""Start, language, main menu buttons, support, «how it works» and fallbacks."""
from __future__ import annotations

import re
from datetime import datetime
from urllib.parse import urlsplit

from aiogram import F, Router
from aiogram.filters import KICKED, ChatMemberUpdatedFilter, Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ChatMemberUpdated, FSInputFile, Message

from ... import nutrition as nutr
from ...pricing import DISCOUNT_PERCENT, LONG_DISCOUNT_PERCENT
from ...repo import TZ
from ...validators import ValidationError, normalize_phone
from .. import gate
from ..blocked import take_down
from ..callbacks import NOOP, CardCb, LangCb
from ..context import Ctx
from ..middlewares import PENDING_START, Btn
from ..notify import Notifier
from ..ui import APP_LOGIN_PATH, app_btn, btn, kb, lang_kb, legal_links, listing_public, main_menu, open_app_kb, support_kb

menu_router = Router(name="menu")
fallback_router = Router(name="fallback")

_welcome_file_id: str | None = None  # cached after the first upload


NY_DAY = datetime(2027, 1, 1, tzinfo=TZ)
NY_END = datetime(2027, 1, 2, tzinfo=TZ)


def new_year(ctx: Ctx) -> str | None:
    """The New Year's greeting over the welcome until the end of 1 January 2027 in Tashkent, then nothing."""
    now = datetime.now(TZ)
    if now >= NY_END:
        return None
    return "🎄 " + ctx.t("app.ny.came" if now >= NY_DAY else "app.ny.soon")


async def send_welcome(message: Message, ctx: Ctx) -> None:
    global _welcome_file_id
    image = ctx.cfg.welcome_image
    app = ctx.cfg.webapp_enabled
    text = ctx.t("app.welcome" if app else "welcome")
    if (greeting := new_year(ctx)):
        text = greeting + "\n\n" + text
    if app:  # «Питание» is ordered in the Mini App: offered only where it can be opened
        text += "\n\n" + ctx.t("welcome.nutr")
    if ctx.cfg.group:  # the official Telegram group, a line of its own under the welcome
        text += "\n\n" + ctx.t("welcome.group", group=ctx.cfg.group)
    if _welcome_file_id or image.exists():
        photo = _welcome_file_id or FSInputFile(image)
        sent = await message.answer_photo(photo, caption=text, reply_markup=main_menu(ctx))
        if sent.photo:
            _welcome_file_id = sent.photo[-1].file_id
    else:
        await message.answer(text, reply_markup=main_menu(ctx))
    if app:
        # The welcome removes the old reply keyboard, so the button needs a message of its own.
        await send_open_app(message, ctx)


async def send_open_app(message: Message, ctx: Ctx) -> None:
    text, markup = (ctx.t("app.open_text"), open_app_kb(ctx)) if gate.passed(ctx) else gate.screen(ctx)
    await message.answer(text, reply_markup=markup)


async def send_menu(message: Message, ctx: Ctx, key: str = "menu.hint") -> None:
    if ctx.cfg.webapp_enabled:
        await send_open_app(message, ctx)
        return
    await message.answer(ctx.t(key), reply_markup=main_menu(ctx))


async def open_link(message: Message, ctx: Ctx, payload: str) -> bool:
    """A link from the site (repass.uz shows the catalog and «Питание» read only): ``l12`` — listing №12,
    ``food`` / ``food_sport`` — the meal programs or one of them; ``login_…`` — from the iPhone app. False when the payload is none of these."""
    if m := re.fullmatch(r"l(\d{1,9})", payload):
        listing = await ctx.repo.get_listing(int(m[1]))
        sold = ctx.repo.is_sold_shown(listing)
        if not sold and not ctx.repo.is_available(listing):
            await message.answer(ctx.t("common.not_available"))
            await send_menu(message, ctx)
            return True
        head = ctx.t("catalog.sold_card" if sold else "site.listing")
        if sold:
            markup = None
        elif ctx.cfg.webapp_enabled:  # the Mini App opens on the listing: contacts, a price offer, a safe deal
            markup = kb([app_btn(ctx, ctx.t("alert.open_btn"), f"listing={listing['id']}")])
        else:  # the chat's own card
            markup = kb([btn(ctx.t("alert.open_btn"), CardCb(id=listing["id"]))])
        await message.answer(head + "\n\n" + listing_public(ctx, listing, listing["id"]), reply_markup=markup)
        return True
    if m := re.fullmatch(r"login_([0-9a-f]{24})", payload):  # the iPhone app: a code to sign in with
        code = await ctx.repo.app_login_code(m[1], ctx.user_id)
        if code is None:
            await message.answer(ctx.t("ios.login_old"))
            return True
        rows = []
        if ctx.cfg.webapp_enabled:  # a page of ours that opens the app; the code stays after «#», out of the logs
            u = urlsplit(ctx.cfg.webapp_url)
            rows = [[btn(ctx.t("ios.login_btn"), url=f"{u.scheme}://{u.netloc}{APP_LOGIN_PATH}{code}")]]
        await message.answer(ctx.t("ios.login", code=code), reply_markup=kb(*rows) if rows else None)
        return True
    if payload == "food" or payload.startswith("food_"):
        if not ctx.cfg.webapp_enabled:  # «Питание» is ordered in the Mini App only
            await send_welcome(message, ctx)
            return True
        code = payload[len("food_"):]
        query = f"nprog={code}" if code in nutr.PROGRAMS else "nutrition=1"
        await message.answer(ctx.t("site.food"), reply_markup=kb([app_btn(ctx, ctx.t("site.food_btn"), query)]))
        return True
    return False


@menu_router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext, ctx: Ctx, command: CommandObject) -> None:
    await state.clear()
    if command.args and await open_link(message, ctx, command.args.strip()):
        return
    await send_welcome(message, ctx)


@menu_router.callback_query(LangCb.filter())
async def on_lang(call: CallbackQuery, callback_data: LangCb, state: FSMContext, ctx: Ctx) -> None:
    first_time = ctx.user["lang"] is None
    await ctx.repo.set_lang(ctx.user_id, callback_data.code)
    ctx.user["lang"] = callback_data.code
    await call.answer()
    await call.message.edit_text(ctx.t("lang.changed"))
    if first_time:
        await send_welcome(call.message, ctx)
        payload = PENDING_START.pop(ctx.user_id, None)  # came by a link from the site: open it now
        if payload:
            await open_link(call.message, ctx, payload)
    else:
        await state.clear()
        await send_menu(call.message, ctx)


@menu_router.message(Btn("menu.lang"))
async def menu_lang(message: Message, state: FSMContext, ctx: Ctx) -> None:
    await state.clear()
    await message.answer(ctx.t("lang.choose"), reply_markup=lang_kb(ctx.i18n))


@menu_router.message(Btn("menu.support"))
async def menu_support(message: Message, state: FSMContext, ctx: Ctx) -> None:
    await state.clear()
    await message.answer(ctx.t("support.text"), reply_markup=support_kb(ctx))


@menu_router.message(Btn("menu.how"))
async def menu_how(message: Message, state: FSMContext, ctx: Ctx) -> None:
    await state.clear()
    await message.answer(
        ctx.t("how.text", price_note=ctx.t("how.price", discount=DISCOUNT_PERCENT, long_discount=LONG_DISCOUNT_PERCENT) if ctx.cfg.auto_price else "",
              pay_note=ctx.t("how.pay")) + legal_links(ctx),
        reply_markup=support_kb(ctx),
    )


@menu_router.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=KICKED))
async def on_blocked(event: ChatMemberUpdated, ctx: Ctx, notifier: Notifier) -> None:
    """The user blocked the bot: their listings go out of the catalog (see ``bot/blocked.py``)."""
    await take_down(notifier, ctx, event.from_user.id)


@menu_router.message(F.contact, StateFilter(None))
async def on_contact(message: Message, ctx: Ctx) -> None:
    """The number shared in the Mini App (Telegram sends it here as the person's message) or right in the chat."""
    if message.contact.user_id != ctx.user_id:
        await message.answer(ctx.t("gate.own_phone"))
        return
    try:
        phone = normalize_phone(message.contact.phone_number)
    except ValidationError as e:
        await message.answer(ctx.t(f"err.{e.code}"))
        return
    await ctx.repo.save_phone(ctx.user_id, phone)
    await message.answer(ctx.t("sell.phone_ok"), reply_markup=main_menu(ctx))


@menu_router.message(Command("menu", "cancel"))
async def cmd_menu(message: Message, state: FSMContext, ctx: Ctx) -> None:
    await state.clear()
    await send_menu(message, ctx)


@menu_router.message(Command("app"))
async def cmd_app(message: Message, state: FSMContext, ctx: Ctx) -> None:
    if not ctx.cfg.webapp_enabled:
        await cmd_menu(message, state, ctx)
        return
    await send_open_app(message, ctx)


@menu_router.message(Command("id"))
async def cmd_id(message: Message, ctx: Ctx) -> None:
    await message.answer(ctx.t("common.id", id=ctx.user_id))


@menu_router.message(Command("support"))
async def cmd_support(message: Message, state: FSMContext, ctx: Ctx) -> None:
    await menu_support(message, state, ctx)


# ---------------------------------------------------------------- fallbacks
@fallback_router.callback_query(F.data == NOOP)
async def on_noop(call: CallbackQuery) -> None:
    await call.answer()


@fallback_router.callback_query()
async def on_stale(call: CallbackQuery, ctx: Ctx) -> None:
    await call.answer(ctx.t("common.stale"), show_alert=True)


@fallback_router.message()
async def on_unknown(message: Message, ctx: Ctx) -> None:
    await send_menu(message, ctx, "common.unknown")
