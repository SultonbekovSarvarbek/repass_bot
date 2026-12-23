"""«Your membership was looked at N times»: every three days a seller hears how many times buyers opened
the listing in those days. Nothing is sent about a listing nobody opened, nor to those the three-day mailing goes to:
it says the same (``bot/mailing.py``)."""
from __future__ import annotations

import asyncio
from typing import Any, Collection

from .callbacks import MyCb
from .context import Ctx
from .notify import Notifier
from .offers import listing_line
from .ui import btn, kb

SEND_PAUSE = 0.05  # seconds between messages: Telegram allows about 30 a second


def times(ctx: Ctx, n: int) -> str:
    """«1 раз», «2 раза», «5 раз», «22 раза»."""
    few = n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14)
    return ctx.t("views.times_few" if few else "views.times", n=n)


def render(ctx: Ctx, listing: dict[str, Any]):
    text = ctx.t("views.promo" if listing["kind"] == "promo" else "views.text", times=times(ctx, listing["views"]),
                 days=ctx.repo.VIEWS_EVERY_DAYS, listing=listing_line(ctx, listing))
    return text, kb([btn(ctx.t("views.open_btn"), MyCb(action="open", id=listing["id"]))])


async def announce_views(notifier: Notifier, ctx: Ctx, skip: Collection[int] = ()) -> int:
    """Tell every seller whose listing is due, but those in ``skip``; returns how many messages reached them."""
    sent = 0
    for listing in await ctx.repo.views_due():
        if listing["seller_id"] in skip:
            continue
        sent += await notifier.user(ctx, listing["seller_id"], lambda c, listing=listing: render(c, listing))
        await asyncio.sleep(SEND_PAUSE)
    return sent
