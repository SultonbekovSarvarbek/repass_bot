"""The buttons under the three-day mailing: «Don't send» (and back on), «Sell a membership» without the Mini App."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup

from ...price_watch import PriceWatcher
from ..callbacks import MailCb
from ..context import Ctx
from ..mailing import off_btn
from .sell import menu_sell

router = Router(name="mailing")


@router.callback_query(MailCb.filter(F.a.in_({"off", "on"})))
async def on_switch(call: CallbackQuery, callback_data: MailCb, ctx: Ctx) -> None:
    off = callback_data.a == "off"
    await ctx.repo.set_mailing_off(ctx.user_id, off)
    await call.answer(ctx.t("mail.off_done" if off else "mail.on_done"), show_alert=True)
    markup = getattr(call.message, "reply_markup", None)
    if not markup:
        return
    old = callback_data.pack()  # only this button changes: the offers above it stay
    rows = [[off_btn(ctx, off) if b.callback_data == old else b for b in row] for row in markup.inline_keyboard]
    try:
        await call.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except TelegramBadRequest:  # an old message may not be editable
        pass


@router.callback_query(MailCb.filter(F.a == "sell"), F.message)
async def on_sell(call: CallbackQuery, state: FSMContext, ctx: Ctx, price_watcher: PriceWatcher) -> None:
    await call.answer()
    await menu_sell(call.message, state, ctx, price_watcher)
