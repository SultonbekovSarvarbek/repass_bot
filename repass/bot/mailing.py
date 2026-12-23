"""Every three days everyone hears from Repass: a seller is offered the TOP (the packs with their prices, a tap away
from paying), everybody else is invited to sell a membership, and both read about the partner kitchens («Питание»).

One message a person, at noon, until they press «Don't send». A seller's message says how many times the listing was
looked at, so it goes in place of the views notice (``bot/views.py``). A listing in the TOP or VIP is not offered it.
"""
from __future__ import annotations

import asyncio
from typing import Any

from aiogram.types import InlineKeyboardMarkup

from .. import boost, partners
from ..money import fmt_money
from ..repo import LK
from .callbacks import BoostCb, MailCb
from .context import Ctx
from .notify import Notifier
from .offers import listing_line
from .ui import app_btn, btn, kb
from .views import SEND_PAUSE, times

OFFERED = (("fast", "🔥"), ("start", "🚀"))  # the packs with a button of their own, the one we want sold first


def plural(ctx: Ctx, key: str, n: int) -> str:
    """«1 день», «3 дня», «7 дней»: the text holds the three forms."""
    one, few, many = ctx.t(key).split("|")
    if n % 10 == 1 and n % 100 != 11:
        form = one
    else:
        form = few if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else many
    return f"{n} {form}"


def _pack(ctx: Ctx, code: str) -> str:
    item = boost.ITEMS[code]
    gives = ctx.t("mail.pack_top", days=plural(ctx, "mail.days", item.top_days))
    if item.bumps:
        gives += " + " + plural(ctx, "mail.bumps", item.bumps)
    return ctx.t("mail.pack", gives=gives, price=fmt_money(item.price))


def off_btn(ctx: Ctx, off: bool = False):
    return btn(ctx.t("mail.on_btn" if off else "mail.off_btn"), MailCb(a="on" if off else "off"))


def render(ctx: Ctx, listings: list[dict[str, Any]], food: bool) -> tuple[str, InlineKeyboardMarkup] | None:
    """``listings``: the person's own in the catalog, each with ``views``. None: there is nothing to offer."""
    state = ctx.repo.boost_state
    plain = [l for l in listings if not state(l)["top_until"] and not state(l)["vip_until"]]
    if listings and not plain and not food:
        return None
    parts, rows = [ctx.t("mail.hello")], []
    if plain:
        listing = max(plain, key=lambda l: (l["views"], l["id"]))  # one is offered: the one buyers look at most
        parts.append(ctx.t("mail.ask_promo" if listing["kind"] == LK.PROMO else "mail.ask"))
        if len(listings) > 1:  # which of them the buttons are about
            parts.append(listing_line(ctx, listing))
        seen = ctx.t("mail.seen", times=times(ctx, listing["views"]), days=ctx.repo.VIEWS_EVERY_DAYS) + " " \
            if listing["views"] else ""
        parts += [seen + ctx.t("mail.top"), ctx.t("mail.why"),
                  "\n".join(_pack(ctx, code) + (" 🔥" if boost.ITEMS[code].popular else "")
                            for code, _ in reversed(OFFERED))]
        rows = [[btn(ctx.t("mail.pack_btn", icon=icon, days=plural(ctx, "mail.days", boost.ITEMS[code].top_days),
                           price=fmt_money(boost.ITEMS[code].price)),
                     BoostCb(a="buy", id=listing["id"], item=code))] for code, icon in OFFERED]
    elif listings:  # all of them promoted already: only how it goes
        views = sum(l["views"] for l in listings)
        if views:
            parts.append(ctx.t("mail.seen_all" if len(listings) > 1 else "mail.seen", times=times(ctx, views),
                               days=ctx.repo.VIEWS_EVERY_DAYS))
    else:
        parts.append(ctx.t("mail.sell"))
        sell = ctx.t("mail.sell_btn")
        rows = [[app_btn(ctx, sell, "sell=1") if ctx.cfg.webapp_enabled else btn(sell, MailCb(a="sell"))]]
    if food:
        parts.append(ctx.t("mail.food_short" if plain else "mail.food"))
        rows.append([app_btn(ctx, ctx.t("mail.food_btn"), "nutrition=1")])
    return "\n\n".join(parts), kb(*rows, [off_btn(ctx)])


async def announce_mailing(notifier: Notifier, ctx: Ctx) -> tuple[int, set[int]]:
    """Writes to everyone whose three days are up. Returns how many messages arrived, and whom the mailing covers —
    due today or not: the views notice does not go to them."""
    repo = ctx.repo
    # Requests to kitchens are left in the Mini App; no kitchen on show, nothing to say of food.
    food = ctx.cfg.webapp_enabled and bool(partners.on_show(await repo.get_setting(partners.KEY)))
    own = await repo.listings_with_views()
    sent, covered = 0, set()
    for user in await repo.mailing_users():
        uid = user["id"]
        listings = own.get(uid, [])
        if render(ctx, listings, food) is None:
            continue
        covered.add(uid)
        if not user["due"]:
            continue
        await repo.mark_mailed(uid)  # before sending: a failure half way never writes to the same people twice
        sent += await notifier.user(ctx, uid, lambda c, listings=listings: render(c, listings, food))
        await asyncio.sleep(SEND_PAUSE)
    return sent, covered
