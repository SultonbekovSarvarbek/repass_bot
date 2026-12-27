"""«Offer my price» in the chat: the buyer's offer and both sides' answers.

Every message the bot sends about an offer carries the buttons to answer it, so a seller agrees, names
their own price or says no without opening the Mini App.
"""
from __future__ import annotations

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from ...money import fmt_money
from ...repo import BUYER, OS, Repo, RepoError
from ...validators import ValidationError, parse_price
from ..callbacks import OfferCb
from ..context import Ctx
from ..middlewares import Btn
from ..notify import Notifier
from ..offers import announce, error_text, render
from ..ui import btn, kb, with_store

router = Router(name="offers")


class OfferForm(StatesGroup):
    price = State()  # data: listing_id (a new offer) or offer_id (another price in answer)


def O(a: str, id: int = 0) -> OfferCb:  # noqa: N802
    return OfferCb(a=a, id=id)


async def _edit(call: CallbackQuery, text: str, markup: InlineKeyboardMarkup | None) -> None:
    try:
        await call.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            await call.message.answer(text, reply_markup=markup)


async def _card(ctx: Ctx, offer: dict) -> tuple[str, InlineKeyboardMarkup | None]:
    listing = await ctx.repo.get_listing(offer["listing_id"])
    text, markup = render(ctx, offer, listing, ctx.repo.side_of(offer, ctx.user_id),
                          await ctx.repo.get_user(offer["seller_id"]), await ctx.repo.get_user(offer["buyer_id"]))
    return text, await with_store(ctx, markup)


async def render_list(ctx: Ctx) -> tuple[str, InlineKeyboardMarkup | None]:
    offers = await ctx.repo.user_offers(ctx.user_id, limit=20)
    if not offers:
        return ctx.t("offer.list_title") + "\n\n" + ctx.t("offer.list_empty"), None
    rows = []
    for o in offers:
        side = ctx.repo.side_of(o, ctx.user_id)
        mark = "❗ " if Repo.waits_for(o, side) else ""
        rows.append([btn(mark + ctx.t("offer.item", lid=o["listing_id"], price=fmt_money(o["price"]),
                                      status=ctx.t(f"offer.status.{o['status']}"), role=ctx.t(f"offer.role.{side}")),
                         O("open", o["id"]))])
    return ctx.t("offer.list_title") + "\n" + ctx.t("offer.list_hint"), kb(*rows)


@router.message(Btn("menu.offers"))
@router.message(Command("offers"))
async def menu_offers(message: Message, state: FSMContext, ctx: Ctx) -> None:
    await state.clear()
    text, markup = await render_list(ctx)
    await message.answer(text, reply_markup=markup)


@router.callback_query(OfferCb.filter())
async def on_offer(call: CallbackQuery, callback_data: OfferCb, state: FSMContext, ctx: Ctx, notifier: Notifier) -> None:
    a, oid = callback_data.a, callback_data.id
    repo = ctx.repo
    cancel = kb([btn(ctx.t("common.cancel"), O("x"))])
    try:
        if a == "list":
            await call.answer()
            await _edit(call, *await render_list(ctx))
        elif a == "x":  # «Cancel» under «type your price»
            await state.clear()
            await call.answer(ctx.t("common.cancelled"))
            await call.message.edit_reply_markup(reply_markup=None)
        elif a == "bid":
            listing = await repo.get_listing(oid)
            if not repo.is_available(listing):
                raise RepoError("not_available")
            if listing["seller_id"] == ctx.user_id:
                raise RepoError("own")
            if await repo.open_offer(oid, ctx.user_id):
                raise RepoError("exists")
            await call.answer()
            await repo.log_contact(oid, ctx.user_id, "offer")  # pressed the button: counted even if no price follows
            await state.set_state(OfferForm.price)
            await state.set_data({"listing_id": oid})
            await call.message.answer(ctx.t("offer.ask_price", id=oid, price=fmt_money(listing["price"])), reply_markup=cancel)
        elif a == "open":
            offer, _ = await repo.party_offer(oid, ctx.user_id)
            await call.answer()
            await _edit(call, *await _card(ctx, offer))
        elif a == "acc":
            offer = await repo.accept_offer(oid, ctx.user_id)
            await call.answer()
            await _edit(call, *await _card(ctx, offer))
            await announce(notifier, ctx, offer, "agreed", ctx.user_id)
        elif a == "cnt":
            offer, side = await repo.party_offer(oid, ctx.user_id)
            if offer["status"] != OS.OPEN:
                raise RepoError("bad_status")
            if offer["turn"] != side:
                raise RepoError("not_your_turn")
            listing = await repo.get_listing(offer["listing_id"])
            await call.answer()
            await state.set_state(OfferForm.price)
            await state.set_data({"offer_id": oid})
            await call.message.answer(
                ctx.t("offer.ask_counter", offered=fmt_money(offer["price"]), price=fmt_money(listing["price"])),
                reply_markup=cancel)
        elif a == "dec":
            offer = await repo.decline_offer(oid, ctx.user_id)
            await call.answer()
            await _edit(call, *await _card(ctx, offer))
            await announce(notifier, ctx, offer, "declined", ctx.user_id)
        else:
            await call.answer(ctx.t("common.stale"), show_alert=True)
    except RepoError as e:
        await call.answer(error_text(ctx, e.code), show_alert=True)


@router.message(OfferForm.price)
async def on_price(message: Message, state: FSMContext, ctx: Ctx, notifier: Notifier) -> None:
    data = await state.get_data()
    cancel = kb([btn(ctx.t("common.cancel"), O("x"))])
    try:
        price = parse_price(message.text)
    except ValidationError:
        await message.answer(ctx.t("err.bad_price"), reply_markup=cancel)
        return
    try:
        if data.get("offer_id"):
            offer = await ctx.repo.counter_offer(data["offer_id"], ctx.user_id, price)
            event = "agreed" if offer["status"] == OS.AGREED else "countered"
        else:
            offer = await ctx.repo.make_offer(data["listing_id"], ctx.user_id, price)
            event = "offered"
    except RepoError as e:
        if e.code == "bad_price":  # typed again
            await message.answer(error_text(ctx, e.code), reply_markup=cancel)
            return
        await state.clear()  # nothing to retype: the offer or the listing is gone
        await message.answer(error_text(ctx, e.code))
        return
    await state.clear()
    text, markup = await _card(ctx, offer)
    sent = "" if event == "agreed" else ctx.t("offer.sent_buyer" if ctx.repo.side_of(offer, ctx.user_id) == BUYER
                                              else "offer.sent_seller") + "\n\n"
    await message.answer(sent + text, reply_markup=markup)
    await announce(notifier, ctx, offer, event, ctx.user_id)
