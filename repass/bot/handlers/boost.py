"""«Promote» in the chat: the seller picks a pack or a service; an admin confirms money paid by hand."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery

from ...boost import ITEMS, BoostError
from ...money import fmt_money
from ...repo import RepoError
from ..boosts import announce_ordered, announce_paid, menu, names, send_payment
from ..callbacks import BoostCb
from ..context import Ctx
from ..notify import Notifier
from ..ui import btn, kb

router = Router(name="boost")


async def _edit(call: CallbackQuery, text: str, markup) -> None:
    try:
        await call.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            await call.message.answer(text, reply_markup=markup)


def _error(ctx: Ctx, code: str) -> str:
    return ctx.t(f"boost.err.{code if code in ('not_found', 'not_available', 'already', 'stale') else 'not_available'}")


@router.callback_query(BoostCb.filter(F.a.in_({"paid", "paid!"})))
async def on_paid_by_hand(call: CallbackQuery, callback_data: BoostCb, ctx: Ctx, notifier: Notifier) -> None:
    """An admin: the seller paid the operator for this order."""
    if not ctx.is_admin:
        await call.answer(ctx.t("common.stale"), show_alert=True)
        return
    order = await ctx.repo.boost_order(callback_data.id)
    problem = "not_found" if not order else await ctx.repo.boost_problem(order["id"])
    if problem:
        await call.answer(_error(ctx, problem), show_alert=True)
        return
    v = {"order": order["id"], "id": order["listing_id"], "what": names(ctx, order["items"]),
         "amount": fmt_money(order["amount"])}
    if callback_data.a == "paid":
        await call.answer()
        await _edit(call, ctx.t("admin.boost_confirm", **v), kb(
            [btn(ctx.t("common.yes"), BoostCb(a="paid!", id=order["id"]))]))
        return
    order, listing, first = await ctx.repo.pay_boost(order["id"], f"manual:boost:{order['id']}:{ctx.user_id}", ctx.user_id)
    await call.answer(ctx.t("admin.boost_ok", **v))
    await _edit(call, ctx.t("admin.boost_ok", **v), None)
    if first:
        await announce_paid(notifier, ctx, order, listing)


@router.callback_query(BoostCb.filter())
async def on_boost(call: CallbackQuery, callback_data: BoostCb, ctx: Ctx, notifier: Notifier) -> None:
    listing = await ctx.repo.seller_listing(callback_data.id, ctx.user_id)
    if not listing:  # never somebody else's listing, nor one the seller deleted
        await call.answer(ctx.t("common.stale"), show_alert=True)
        return
    if not ctx.repo.can_boost(listing):
        await call.answer(_error(ctx, "not_available"), show_alert=True)
        return
    if callback_data.a == "menu":
        await call.answer()
        await _edit(call, *menu(ctx, listing))
    elif callback_data.a == "buy" and callback_data.item in ITEMS:
        try:
            order = await ctx.repo.create_boost(listing["id"], ctx.user_id, [callback_data.item])
        except (RepoError, BoostError) as e:
            await call.answer(_error(ctx, getattr(e, "code", "")), show_alert=True)
            return
        await call.answer()
        await send_payment(call.bot, ctx, ctx.user_id, order)
        await announce_ordered(notifier, ctx, order)
    else:
        await call.answer(ctx.t("common.stale"), show_alert=True)
