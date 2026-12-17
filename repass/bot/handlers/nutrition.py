"""«Питание» in the chat: the person turns auto-renewal off from the reminder (or from a refused charge)."""
from __future__ import annotations

from aiogram import Router
from aiogram.types import CallbackQuery

from ..callbacks import NutrCb
from ..context import Ctx
from ..notify import Notifier
from ..nutrition import announce_renew_off, latest, renew_off

router = Router(name="nutrition")


@router.callback_query(NutrCb.filter())
async def on_nutrition(call: CallbackQuery, callback_data: NutrCb, ctx: Ctx, notifier: Notifier) -> None:
    order = await ctx.repo.nutrition_order(callback_data.id)
    if not order or order["user_id"] != ctx.user_id:
        await call.answer(ctx.t("app.nutr.err.no_order"), show_alert=True)
        return
    if callback_data.a == "off":
        order = await latest(ctx, order)
        done = await renew_off(notifier, ctx, order, ctx.user_id)
        if done is None:
            await call.answer(ctx.t("nutr.n.renew_off_already"), show_alert=True)
            return
        await call.answer(ctx.t("nutr.n.renew_off_ok"))
        try:
            await call.message.edit_reply_markup(reply_markup=None)
        except Exception:  # noqa: BLE001 — an old message may not be editable
            pass
        await announce_renew_off(notifier, ctx, done, by_admin=False)
        return
    await call.answer()
