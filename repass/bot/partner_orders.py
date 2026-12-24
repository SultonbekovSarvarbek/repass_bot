"""What people hear about an order at a partner kitchen: the partner's chat (in Russian), the admins, the person."""
from __future__ import annotations

import html
import logging
from datetime import date
from typing import Any

from aiogram.exceptions import TelegramAPIError

from .. import partners
from ..money import fmt_money
from ..nutrition import map_url
from .context import Ctx
from .notify import Notifier
from .ui import app_btn, kb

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
    return t.t(head, id=order["id"], partner=e(order["partner_name"])) + "\n\n" + t.t(
        "po.body", program=e(order["program"]), kcal=order["kcal"] or "—", days=order["days"],
        total=fmt_money(order["total"]), start=day(order["start_date"]), end=day(partners.last_day(order)),
        name=e(order["name"]), phone=order["phone"], address=where, comment=e(order["comment"]) or "—") + offer


async def tell_kitchen(notifier: Notifier, ctx: Ctx, order: dict[str, Any], head: str) -> None:
    """The partner's chat, if the admins gave one, and the admins."""
    items = await ctx.repo.get_setting(partners.KEY) or []
    chat = next((p["chat_id"] for p in items if p["id"] == order["partner_id"]), None)
    if chat:
        try:
            await notifier.bot.send_message(chat, order_text(ctx.for_lang("ru", chat), order, head))
        except TelegramAPIError as e:
            log.warning("partner %s chat %s: order %s not sent: %s", order["partner_id"], chat, order["id"], e)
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
