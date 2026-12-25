"""«Safe deal through Repass»: what each side sees, and the message every step sends.

The buyer's choice, next to writing to the seller directly. The buyer asks for it, the seller agrees (the
listing leaves the catalog), the buyer pays the operator by hand, the seller re-registers the membership,
the operator pays the seller the price minus the commission. The buyer pays Repass's fee on top of the price. The money and the checks are the admins' work;
the bot keeps the steps and tells both sides and the admins about each one.
"""
from __future__ import annotations

from typing import Any

from aiogram.types import InlineKeyboardMarkup

from ..apple import Push
from ..money import fmt_money
from ..repo import BUYER, DS, SELLER
from .callbacks import AdmCb, SafeCb
from .context import Ctx
from .notify import Notifier, plain
from .offers import listing_line
from .ui import app_btn, btn, group_rows, kb

ERRORS = ("not_available", "own", "exists", "no_price", "bad_status", "not_found")


def error_text(ctx: Ctx, code: str) -> str:
    return ctx.t(f"safe.err.{code if code in ERRORS else 'bad_status'}")


def state_key(deal: dict[str, Any], side: str) -> str:
    """Which «what happens now» line this side reads (``safe.state.*``); the Mini App shows the same ones."""
    st = deal["status"]
    return st if st in (DS.DECLINED, DS.CANCELLED) else f"{st}_{side}"


def money(deal: dict[str, Any]) -> dict[str, Any]:
    """The sums of a deal as the texts say them. ``fee``: Repass's fee the buyer pays on top of the price;
    ``total``: what the buyer pays the operator, the price and the fee (the price alone on a deal without one)."""
    fee = deal.get("buyer_fee") or 0
    return {"id": deal["id"], "price": fmt_money(deal["price"]), "percent": deal["commission_percent"],
            "commission": fmt_money(deal["commission_amount"]), "net": fmt_money(deal["seller_amount"]),
            "fee": fmt_money(fee), "total": fmt_money(deal["price"] + fee)}


def render(ctx: Ctx, deal: dict[str, Any], listing: dict[str, Any], side: str) -> tuple[str, InlineKeyboardMarkup | None]:
    did, v = deal["id"], money(deal)
    lines = [ctx.t("safe.title", id=did), listing_line(ctx, listing), "", ctx.t("safe.price", **v)]
    if side == SELLER and deal["commission_amount"]:  # the seller's commission, when there is one
        lines.append(ctx.t("safe.net", **v))
    if side == BUYER and deal.get("buyer_fee"):  # the buyer's fee on top of the price: what they pay in all
        lines.append(ctx.t("safe.fee", **v))
    lines += ["", ctx.t(f"safe.state.{state_key(deal, side)}", **v)]
    rows = []
    if deal["status"] == DS.REQUESTED and side == SELLER:
        rows = [[btn(ctx.t("safe.btn.accept"), SafeCb(a="acc", id=did))], [btn(ctx.t("safe.btn.decline"), SafeCb(a="dec", id=did))]]
    elif deal["status"] in (DS.REQUESTED, DS.ACCEPTED):
        rows = [[btn(ctx.t("safe.btn.quit"), SafeCb(a="quit", id=did))]]
    if deal["status"] in (DS.ACCEPTED, DS.PAID):
        rows.insert(0, [btn(ctx.t("common.operator_btn"), url=ctx.cfg.support_url)])
    if ctx.cfg.webapp_enabled and deal["status"] in DS.LIVE:
        rows.append([app_btn(ctx, ctx.t("offer.btn.app"), f"deal={did}")])
    rows += group_rows(ctx)  # every message about a deal ends with the official group
    return "\n".join(lines), kb(*rows) if rows else None


async def announce(notifier: Notifier, ctx: Ctx, deal: dict[str, Any], event: str, actor_id: int | None = None,
                   admins: bool = True) -> None:
    """Tell the sides (except the one who acted: they see it where they pressed) and the admins about a step.
    ``event``: requested | accepted | declined | paid | done | cancelled."""
    listing = await ctx.repo.get_listing(deal["listing_id"])
    actor = ctx.repo.side_of(deal, actor_id) if actor_id else None
    for side in (BUYER, SELLER):
        if side == actor:
            continue

        def build(c: Ctx, side: str = side):
            text, markup = render(c, deal, listing, side)
            return c.t(f"safe.n.{event}", id=deal["id"]) + "\n\n" + text, markup

        def push(c: Ctx) -> Push:
            return Push(plain(c.t(f"safe.n.{event}", id=deal["id"])),
                        plain(listing_line(c, listing)) + "\n" + plain(c.t("safe.price", **money(deal))), f"deal:{deal['id']}")
        await notifier.user(ctx, deal[f"{side}_id"], build, push)
    if admins and event != "paid" and event != "done":  # those two are the admins' own buttons
        key = "admin.n.safe_refund" if event == "cancelled" and deal["paid_at"] else f"admin.n.safe_{event}"
        await notifier.admins(ctx, lambda a: (
            a.t(key, lid=listing["id"], **money(deal)),
            kb([btn(a.t("admin.safe.open_btn", id=deal["id"]), AdmCb(action="sd", id=deal["id"]))])))


async def announce_swept(notifier: Notifier, ctx: Ctx) -> int:
    """Requests the seller did not answer in time are called off; both sides hear."""
    closed = await ctx.repo.sweep_deals()
    for deal in closed:
        await announce(notifier, ctx, deal, "cancelled", admins=False)
    return len(closed)
