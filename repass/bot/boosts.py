"""Paid promotion (``repass/boost.py``) in the chat: what a seller reads and how they pay.

A seller opens «Promote» on a listing of theirs that is in the catalog, picks a pack or a service, and pays
the way the server is set up for: Payme's page, a Telegram invoice, or the operator by hand (an admin then
presses «Payment received»). Once the money is in, the promotion is on and both the seller and the admins hear.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, LabeledPrice

from .. import boost, payme
from ..money import fmt_money
from ..repo import TZ, Repo
from .callbacks import AdmCb, BoostCb, MyCb
from .context import Ctx
from .notify import Notifier
from .payments import CURRENCY, bot_link, to_subunits
from .ui import btn, fmt_day, kb

PREFIX = "boost:"  # the payload of a Telegram invoice: ``boost:<order id>``


def parse_payload(value: str | None) -> int | None:
    if not value or not value.startswith(PREFIX):
        return None
    try:
        return int(value[len(PREFIX):])
    except ValueError:
        return None


def until(ctx: Ctx, iso: str) -> str:
    """«12 декабря 2026»: the day a promotion runs to, in Tashkent."""
    return fmt_day(ctx, datetime.fromisoformat(iso).astimezone(TZ).date().isoformat())


def gives(ctx: Ctx, code: str) -> str:
    """«ТОП 7 дн. · поднять 3 раза»: what a pack or a service gives."""
    item = boost.ITEMS[code]
    parts = [ctx.t("boost.eff.top", days=item.top_days) if item.top_days else "",
             ctx.t("boost.eff.bump", n=item.bumps) if item.bumps else "",
             ctx.t("boost.eff.vip", days=item.vip_days) if item.vip_days else ""]
    return " · ".join(p for p in parts if p)


def names(ctx: Ctx, codes: list[str]) -> str:
    return ", ".join(ctx.t(f"boost.name.{c}") for c in codes)


def state_lines(ctx: Ctx, listing: dict[str, Any]) -> list[str]:
    """What is on for this listing now; nothing when nothing is."""
    state = Repo.boost_state(listing)
    return [line for line in (
        ctx.t("boost.state.vip", date=until(ctx, state["vip_until"])) if state["vip_until"] else "",
        ctx.t("boost.state.top", date=until(ctx, state["top_until"])) if state["top_until"] else "",
        ctx.t("boost.state.bumps", n=state["bumps_left"]) if state["bumps_left"] else "") if line]


def menu(ctx: Ctx, listing: dict[str, Any], page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    """The price list for one listing: a button a pack and a service."""
    lid = listing["id"]
    line = lambda i: ctx.t("boost.line", name=ctx.t(f"boost.name.{i.code}"), gives=gives(ctx, i.code),  # noqa: E731
                           price=fmt_money(i.price))
    parts = [ctx.t("boost.title", id=lid), *state_lines(ctx, listing), "", ctx.t("boost.what"), "",
             ctx.t("boost.packs"), *(line(i) for i in boost.PACKS), "",
             ctx.t("boost.services"), *(line(i) for i in boost.SERVICES), "", ctx.t("boost.pick")]
    rows = [[btn(ctx.t("boost.btn", name=ctx.t(f"boost.name.{i.code}"), price=fmt_money(i.price)),
                 BoostCb(a="buy", id=lid, item=i.code))] for i in boost.PACKS + boost.SERVICES]
    rows.append([btn(ctx.t("common.back"), MyCb(action="open", id=lid, page=page))])
    return "\n".join(parts), kb(*rows)


def _invoice_args(ctx: Ctx, order: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": ctx.t("boost.inv_title", id=order["listing_id"]),
        "description": ctx.t("boost.inv_text", id=order["listing_id"], what=names(ctx, order["items"])),
        "payload": f"{PREFIX}{order['id']}",
        "provider_token": ctx.cfg.payment_token,
        "currency": CURRENCY,
        "prices": [LabeledPrice(label=ctx.t("boost.inv_label"), amount=to_subunits(order["amount"]))],
    }


async def _payme_url(bot: Bot, ctx: Ctx, order: dict[str, Any]) -> str:
    return payme.checkout_url(ctx.cfg, payme.boost_account(order["id"]), order["amount"], ctx.lang, await bot_link(bot))


async def pay_link(bot: Bot, ctx: Ctx, order: dict[str, Any]) -> dict[str, Any]:
    """For the Mini App: ``{mode, url}`` — Payme's page, a Telegram invoice link, or nothing (the operator)."""
    mode = ctx.cfg.pay_mode
    if mode == "payme":
        return {"mode": mode, "url": await _payme_url(bot, ctx, order)}
    if mode == "telegram":
        return {"mode": mode, "url": await bot.create_invoice_link(**_invoice_args(ctx, order))}
    return {"mode": "manual", "url": None}


def _vars(ctx: Ctx, order: dict[str, Any]) -> dict[str, Any]:
    return {"order": order["id"], "id": order["listing_id"], "what": names(ctx, order["items"]),
            "amount": fmt_money(order["amount"])}


async def send_payment(bot: Bot, ctx: Ctx, chat_id: int, order: dict[str, Any]) -> None:
    """In the chat: how to pay this order."""
    mode, v = ctx.cfg.pay_mode, _vars(ctx, order)
    if mode == "payme":
        await bot.send_message(chat_id, ctx.t("boost.pay_payme", **v), reply_markup=kb(
            [btn(ctx.t("pay.payme_btn", fee=v["amount"]), url=await _payme_url(bot, ctx, order))]))
    elif mode == "telegram":
        await bot.send_invoice(chat_id=chat_id, **_invoice_args(ctx, order))
    else:
        await bot.send_message(chat_id, ctx.t("boost.pay_manual", **v), reply_markup=kb(
            [btn(ctx.t("pay.manual_btn"), url=ctx.cfg.support_url)]))


async def announce_ordered(notifier: Notifier, ctx: Ctx, order: dict[str, Any]) -> None:
    """Paid by hand: the admins hear an order waits for its money and confirm it once the money is in."""
    if ctx.cfg.pay_mode != "manual":
        return
    seller = await ctx.repo.get_user(order["user_id"]) or {}
    who = f'<a href="tg://user?id={int(order["user_id"])}">{seller.get("tg_name") or order["user_id"]}</a>' \
        + (f' @{seller["username"]}' if seller.get("username") else "")
    await notifier.admins(ctx, lambda a: (
        a.t("admin.n.boost_awaiting", who=who, **_vars(a, order)),
        kb([btn(a.t("admin.boost_received", amount=fmt_money(order["amount"])), BoostCb(a="paid", id=order["id"]))],
           [btn(a.t("admin.open_btn", id=order["listing_id"]), AdmCb(action="open", id=order["listing_id"]))])))


async def announce_paid(notifier: Notifier, ctx: Ctx, order: dict[str, Any], listing: dict[str, Any],
                        tell_seller: bool = True) -> None:
    """The money came in: the seller reads what is on and until when, the admins hear of the payment."""
    if tell_seller:
        await notifier.user(ctx, order["user_id"], lambda c: (
            "\n".join([c.t("boost.done", **_vars(c, order)), *state_lines(c, listing)]), None))
    await notifier.admins(ctx, lambda a: (
        a.t("admin.n.boost_paid", **_vars(a, order)),
        kb([btn(a.t("admin.open_btn", id=order["listing_id"]), AdmCb(action="open", id=order["listing_id"]))])))


async def announce_refunded(notifier: Notifier, ctx: Ctx, order: dict[str, Any], listing: dict[str, Any] | None) -> None:
    await notifier.admins(ctx, lambda a: (
        a.t("admin.n.boost_refunded", **_vars(a, order)),
        kb([btn(a.t("admin.open_btn", id=order["listing_id"]), AdmCb(action="open", id=order["listing_id"]))])))
