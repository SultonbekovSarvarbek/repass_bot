"""«Tell me when one appears»: buyers who set a club, a city and a top price hear about a listing the moment
it is published, or when its price comes down to their limit. Set up in the chat (``handlers/alerts.py``)
or in the Mini App."""
from __future__ import annotations

import asyncio
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from ..apple import Push
from ..clubs import CLUBS
from ..i18n import CITIES, LEGACY_CITIES
from ..money import fmt_money
from .callbacks import AlertCb, CardCb
from .context import Ctx
from .notify import Notifier, plain
from .offers import listing_line
from .ui import app_btn, btn, kb, listing_public

PRICE_PRESETS = (1_000_000, 2_000_000, 3_000_000, 5_000_000)  # сум: the buttons on the price step
ALERT_CITIES = CITIES + LEGACY_CITIES  # a listing may still be in a city that is no longer offered to sellers
SEND_PAUSE = 0.05  # seconds between messages: Telegram allows about 30 a second


def alert_label(ctx: Ctx, alert: dict[str, Any]) -> str:
    """«1Fit · Ташкент · до 3 000 000 сум»; any club is not named."""
    club = CLUBS[alert["club"]] + " · " if alert.get("club") in CLUBS else ""
    city = ctx.i18n.city(ctx.lang, alert["city"]) if alert["city"] else ctx.t("alert.any_city")
    price = ctx.t("alert.up_to", price=fmt_money(alert["max_price"])) if alert["max_price"] else ctx.t("alert.any_price")
    return f"{club}{city} · {price}"


def _open_btn(ctx: Ctx, listing_id: int) -> InlineKeyboardButton:
    if ctx.cfg.webapp_enabled:  # the Mini App opens straight on the listing
        return app_btn(ctx, ctx.t("alert.open_btn"), f"listing={listing_id}")
    return btn(ctx.t("alert.open_btn"), CardCb(id=listing_id))


def _manage_btn(ctx: Ctx) -> InlineKeyboardButton:
    if ctx.cfg.webapp_enabled:  # ... and on its alerts screen
        return app_btn(ctx, ctx.t("alert.manage_btn"), "alerts=1")
    return btn(ctx.t("alert.manage_btn"), AlertCb(action="menu"))


async def announce_listing(notifier: Notifier, ctx: Ctx, listing: dict[str, Any], lowered: bool = False) -> int:
    """A listing was published (or ``lowered``: got cheaper): everyone whose alert it fits and who has not
    heard about it yet gets it, in their language. Returns how many."""
    lid = listing["id"]
    title = "alert.hit_lowered" if lowered else "alert.hit"

    def build(u: Ctx) -> tuple[str, InlineKeyboardMarkup]:
        return (u.t(title) + "\n\n" + listing_public(u, listing, lid),
                kb([_open_btn(u, lid)], [_manage_btn(u)]))

    def push(u: Ctx) -> Push:
        return Push(plain(u.t(title)), plain(listing_line(u, listing)) + "\n" + u.t("offer.asking", price=fmt_money(listing["price"])),
                    f"listing:{lid}")

    sent = 0
    for user_id in await ctx.repo.claim_alerts(lid):
        sent += await notifier.user(ctx, user_id, build, push)
        await asyncio.sleep(SEND_PAUSE)
    return sent


async def announce_lowered(notifier: Notifier, ctx: Ctx) -> int:
    """After prices were recalculated: listings that got cheaper go to the buyers whose limit they now fit."""
    sent = 0
    for listing_id in ctx.repo.take_lowered():
        listing = await ctx.repo.get_listing(listing_id)
        if listing:
            sent += await announce_listing(notifier, ctx, listing, lowered=True)
    return sent
