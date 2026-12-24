"""What people hear about an order at a partner kitchen: the partner's chat (in Russian), the admins, the person."""
from __future__ import annotations

import html
import json
import logging
from datetime import date, timedelta
from typing import Any

from aiogram.exceptions import TelegramAPIError

from .. import partners
from ..money import fmt_money
from ..nutrition import map_url
from .callbacks import AdmCb
from .context import Ctx
from .notify import Notifier
from .ui import app_btn, btn, kb

log = logging.getLogger(__name__)


def day(d: date | str) -> str:
    return (date.fromisoformat(d) if isinstance(d, str) else d).strftime("%d.%m")


def receipt_title(order: dict[str, Any]) -> str:
    return f"{order['partner_name']}: {order['program']}, {order['days']} дн., заказ №{order['id']}"


def order_text(t: Ctx, order: dict[str, Any], head: str) -> str:
    """The whole order, for the kitchen and the admins."""
    e = html.escape
    where = t.t(f"nutr.district.{order['district']}") + (", " + e(order["address"]) if order["address"] else "")
    if order["lat"] is not None:
        where += f'\n<a href="{html.escape(map_url(order["lat"], order["lng"]))}">{t.t("po.map")}</a>'
    offer = ""
    if order["gift_days"]:
        offer += "\n🎁 " + t.t("po.gift", days=order["gift_days"])
    if order["cashback"]:
        offer += "\n💰 " + t.t("po.cashback", sum=fmt_money(order["cashback"]))
    if order["percent"]:
        offer += "\n🏷 " + t.t("po.percent", percent=order["percent"])
    if order.get("held_from"):
        offer += "\n⏸ " + t.t("po.held", date=day(order["held_from"]))
    if off := partners.freezes(order):
        offer += "\n❄️ " + t.t("po.frozen", list=", ".join(
            f"{day(f['from'])} – {day(date.fromisoformat(f['from']) + timedelta(days=f['days'] - 1))}" for f in off))
    if was := partners.moves(order):  # until when the food still goes to the one before
        offer += "\n🔁 " + t.t("po.moved", date=day(was[-1]["until"]), name=e(was[-1]["name"]), phone=was[-1]["phone"])
    return t.t(head, id=order["id"], partner=e(order["partner_name"])) + "\n\n" + t.t(
        "po.body", program=e(order["program"]), kcal=order["kcal"] or "—", days=order["days"],
        total=fmt_money(order["total"]), start=day(order["start_date"]), end=day(partners.last_day(order)),
        name=e(order["name"]), phone=order["phone"], address=where, comment=e(order["comment"]) or "—") + offer


async def tell_kitchen(notifier: Notifier, ctx: Ctx, order: dict[str, Any], head: str, admins: bool = True) -> None:
    """The partner's chat, if the admins gave one, and the admins."""
    items = await ctx.repo.get_setting(partners.KEY) or []
    chat = next((p["chat_id"] for p in items if p["id"] == order["partner_id"]), None)
    if chat:
        try:
            await notifier.bot.send_message(chat, order_text(ctx.for_lang("ru", chat), order, head))
        except TelegramAPIError as e:
            log.warning("partner %s chat %s: order %s not sent: %s", order["partner_id"], chat, order["id"], e)
    if admins:
        await notifier.admins(ctx, lambda a: (order_text(a, order, head), None))


async def tell_person(notifier: Notifier, ctx: Ctx, order: dict[str, Any], key: str) -> None:
    def build(u: Ctx):
        text = u.t(key, id=order["id"], partner=html.escape(order["partner_name"]), program=html.escape(order["program"]),
                   start=day(order["start_date"]), end=day(partners.last_day(order)), total=fmt_money(order["total"]))
        return text, kb([app_btn(u, u.t("nutr.open_order"), f"porder={order['id']}")]) if u.cfg.webapp_url else None
    await notifier.user(ctx, order["user_id"], build)


async def announce_paid(notifier: Notifier, ctx: Ctx, order: dict[str, Any]) -> None:
    await tell_person(notifier, ctx, order, "po.n.paid")
    await tell_kitchen(notifier, ctx, order, "po.h.paid")


async def announce_refunded(notifier: Notifier, ctx: Ctx, order: dict[str, Any]) -> None:
    await tell_person(notifier, ctx, order, "po.n.refunded")
    await tell_kitchen(notifier, ctx, order, "po.h.refunded")
    for sale in await ctx.repo.partner_sales((partners.ENDED,)):  # it was being sold: the buyer must not pay for it
        if sale["order_id"] == order["id"] and sale["buyer_id"] and sale["updated_at"] >= order["closed_at"]:
            await tell_side(notifier, ctx, sale, order, "buyer", "cancelled")


# ------------------------------------------------------------------ the sale of an order's days
def sale_vars(sale: dict[str, Any], order: dict[str, Any]) -> dict[str, Any]:
    days = sale["days"] or len(partners.left(order))
    return {"id": sale["id"], "order": order["id"], "partner": html.escape(order["partner_name"]),
            "program": html.escape(order["program"]), "days": days, "price": fmt_money(sale["price_per_day"]),
            "total": fmt_money(sale["total"] or days * sale["price_per_day"])}


async def tell_side(notifier: Notifier, ctx: Ctx, sale: dict[str, Any], order: dict[str, Any], side: str, event: str) -> None:
    """``side``: buyer | seller. The text is ``ps.n.<side>.<event>``; the button opens the sale in the Mini App."""
    def build(u: Ctx):
        rows = []
        if side == "buyer" and event == "agreed":  # the operator takes the money
            rows.append([btn(u.t("common.operator_btn"), url=u.cfg.support_url)])
        if u.cfg.webapp_url:
            to = f"porder={order['id']}" if side == "buyer" and event == "sold" else f"psale={sale['id']}"
            rows.append([app_btn(u, u.t("offer.btn.app"), to)])
        return u.t(f"ps.n.{side}.{event}", **sale_vars(sale, order)), kb(*rows) if rows else None
    await notifier.user(ctx, sale[f"{side}_id"], build)


async def render_sale(ctx: Ctx, sale: dict[str, Any]) -> tuple[str, Any]:
    """The operator's card: both sides, the money, what to do next."""
    order = await ctx.repo.partner_order(sale["order_id"])

    async def who(user_id: int | None, name: str = "", phone: str = "") -> str:
        if not user_id:
            return "—"
        u = await ctx.repo.get_user(user_id) or {}
        ref = f" @{html.escape(u['username'])}" if u.get("username") else ""
        shown = html.escape(name or u.get("contact_name") or u.get("tg_name") or str(user_id))
        return f'<a href="tg://user?id={user_id}">{shown}</a>{ref}, {html.escape(phone or u.get("contact_phone") or "—")}'
    to = json.loads(sale["person"]) if sale["person"] else {}
    # until it is sold the order still names the seller's side
    was = next((m for m in reversed(partners.moves(order)) if m["how"] == "sale"), order) if sale["status"] == partners.SOLD else order
    st = "paid_out" if sale["payout_at"] else sale["status"]
    text = ctx.t("ps.card", **sale_vars(sale, order), status=ctx.t(f"ps.status.{st}"),
                 seller=await who(sale["seller_id"], was["name"], was["phone"]),
                 buyer=await who(sale["buyer_id"], to.get("name", ""), to.get("phone", "")))
    rows = []
    if sale["status"] == partners.AGREED:
        text += "\n\n" + ctx.t("ps.todo.agreed", **sale_vars(sale, order))
        rows.append([btn(ctx.t("ps.btn.sold"), AdmCb(action="psok", id=sale["id"]))])
    if sale["status"] in (partners.ASKED, partners.AGREED):
        rows.append([btn(ctx.t("ps.btn.cancel"), AdmCb(action="pscan", id=sale["id"]))])
    if sale["status"] == partners.SOLD and not sale["payout_at"]:
        text += "\n\n" + ctx.t("ps.todo.sold", **sale_vars(sale, order))
        rows.append([btn(ctx.t("ps.btn.payout"), AdmCb(action="pspay", id=sale["id"]))])
    rows.append([btn(ctx.t("ps.btn.list"), AdmCb(action="psl")), btn(ctx.t("admin.btn.home"), AdmCb(action="home"))])
    return text, kb(*rows)


TODO = (partners.AGREED, partners.SOLD, partners.ASKED)


async def sales_todo(ctx: Ctx) -> list[dict[str, Any]]:
    """What waits for the operator: the buyer's money, the seller's; and the requests the sellers have not answered."""
    rows = [s for s in await ctx.repo.partner_sales(TODO) if not s["payout_at"]]
    return sorted(rows, key=lambda s: TODO.index(s["status"]))


async def announce_sale(notifier: Notifier, ctx: Ctx, was: dict[str, Any], event: str) -> None:
    """``event``: asked | agreed | declined | quit | withdrawn | expired | cancelled | sold | payout. ``was``: the sale
    with its buyer, as it stood before an event that put it on sale again."""
    order = await ctx.repo.partner_order(was["order_id"])
    sides = {"asked": ("seller",), "agreed": ("buyer",), "declined": ("buyer",), "quit": ("seller",), "withdrawn": ("buyer",),
             "payout": ("seller",)}.get(event, ("buyer", "seller"))
    for side in sides:
        if was[f"{side}_id"]:
            await tell_side(notifier, ctx, was, order, side, event)
    if event == "agreed":
        cards = {}
        for lang in ("ru", "uz"):
            cards[lang] = await render_sale(ctx.for_lang(lang, 0), was)
        await notifier.admins(ctx, lambda a: cards.get(a.lang, cards["ru"]))
        await tell_kitchen(notifier, ctx, order, "po.h.held", admins=False)
    elif event == "sold":
        await tell_kitchen(notifier, ctx, order, "po.h.sold", admins=False)
    elif was["status"] == partners.AGREED and event in ("quit", "expired", "cancelled") and order["status"] == partners.ACTIVE:
        await tell_kitchen(notifier, ctx, order, "po.h.resumed", admins=event != "cancelled")


async def announce_swept(notifier: Notifier, ctx: Ctx) -> int:
    late = await ctx.repo.sweep_partner_sales()
    for sale in late:
        await announce_sale(notifier, ctx, sale, "expired")
    return len(late)
