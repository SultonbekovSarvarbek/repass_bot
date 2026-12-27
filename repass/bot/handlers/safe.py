"""«Safe deal through Repass» in the chat: the buyer's request, the seller's yes or no, calling it off."""
from __future__ import annotations

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup

from ...money import fmt_money
from ...repo import DS, RepoError
from ..callbacks import CardCb, OfferCb, SafeCb
from ..context import Ctx
from ..notify import Notifier
from ..safe import announce, error_text, render
from ..ui import btn, kb, with_store

router = Router(name="safe")


def D(a: str, id: int = 0) -> SafeCb:  # noqa: N802
    return SafeCb(a=a, id=id)


async def _edit(call: CallbackQuery, text: str, markup: InlineKeyboardMarkup | None) -> None:
    try:
        await call.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            await call.message.answer(text, reply_markup=markup)


async def _card(ctx: Ctx, deal: dict) -> tuple[str, InlineKeyboardMarkup | None]:
    text, markup = render(ctx, deal, await ctx.repo.get_listing(deal["listing_id"]), ctx.repo.side_of(deal, ctx.user_id))
    return text, await with_store(ctx, markup)


@router.callback_query(SafeCb.filter())
async def on_safe(call: CallbackQuery, callback_data: SafeCb, ctx: Ctx, notifier: Notifier) -> None:
    a, did = callback_data.a, callback_data.id
    repo = ctx.repo
    try:
        if a == "new":  # how it goes and what it costs, before anything is sent to the seller
            listing = await repo.get_listing(did)
            if not repo.is_available(listing):
                raise RepoError("not_available")
            if listing["seller_id"] == ctx.user_id:
                raise RepoError("own")
            mine = await repo.live_deal(did, ctx.user_id)
            await call.answer()
            if mine:
                await _edit(call, *await _card(ctx, mine))
                return
            await repo.log_contact(did, ctx.user_id, "safe")  # pressed the button: counted even if no request follows
            price = await repo.deal_price(listing, ctx.user_id)
            if not price:  # first a price the seller agrees to: «Offer my price», or the offer still waiting
                waiting = await repo.open_offer(did, ctx.user_id)
                step = btn(ctx.t("offer.btn.mine"), OfferCb(a="open", id=waiting["id"])) if waiting \
                    else btn(ctx.t("offer.btn.bid"), OfferCb(a="bid", id=did))
                await _edit(call, ctx.t("safe.need_price", price=fmt_money(listing["price"])),
                            kb([step], [btn(ctx.t("common.back"), CardCb(id=did))]))
                return
            # the commission: already inside a price listed with it on top, the seller's own on an older listing
            # no commission: the buyer's fee on top of the price, or free for both
            confirm = ("safe.confirm_fee" if repo.safe_fee else "safe.confirm_free") if not repo.percent_for(listing["kind"]) \
                else "safe.confirm_top" if listing["fee_on_top"] else "safe.confirm"
            await _edit(call, ctx.t(confirm, id=did, price=fmt_money(price), percent=repo.percent_for(listing["kind"]),
                                    fee=fmt_money(repo.safe_fee), total=fmt_money(price + repo.safe_fee)),
                        kb([btn(ctx.t("safe.confirm_yes"), D("new!", did))], [btn(ctx.t("common.back"), CardCb(id=did))]))
        elif a == "new!":
            deal = await repo.request_deal(did, ctx.user_id)
            await call.answer()
            await _edit(call, *await _card(ctx, deal))
            await announce(notifier, ctx, deal, "requested", ctx.user_id)
        elif a == "open":
            deal, _ = await repo.party_deal(did, ctx.user_id)
            await call.answer()
            await _edit(call, *await _card(ctx, deal))
        elif a == "acc":
            deal, others = await repo.accept_deal(did, ctx.user_id)
            await call.answer()
            await _edit(call, *await _card(ctx, deal))
            await announce(notifier, ctx, deal, "accepted", ctx.user_id)
            for other in others:  # the other buyers who asked for the same listing
                await announce(notifier, ctx, other, "cancelled", ctx.user_id, admins=False)
        elif a == "dec":
            deal = await repo.decline_deal(did, ctx.user_id)
            await call.answer()
            await _edit(call, *await _card(ctx, deal))
            await announce(notifier, ctx, deal, "declined", ctx.user_id)
        elif a == "quit":
            deal, _ = await repo.party_deal(did, ctx.user_id)
            if deal["status"] not in (DS.REQUESTED, DS.ACCEPTED):
                raise RepoError("bad_status")
            await call.answer()
            await _edit(call, ctx.t("safe.quit_confirm", id=did), kb(
                [btn(ctx.t("safe.quit_yes"), D("quit!", did))], [btn(ctx.t("common.back"), D("open", did))]))
        elif a == "quit!":
            deal = await repo.quit_deal(did, ctx.user_id)
            await call.answer()
            await _edit(call, *await _card(ctx, deal))
            await announce(notifier, ctx, deal, "cancelled", ctx.user_id)
        else:
            await call.answer(ctx.t("common.stale"), show_alert=True)
    except RepoError as e:
        await call.answer(error_text(ctx, e.code), show_alert=True)
