"""What the seller hears when an admin acts on their listing. The act itself is in ``repo``; the bot's admin panel and the
website's (webapp/admin_panel.py) both end here, so the seller reads the same whichever the admin used."""
from __future__ import annotations

from typing import Any

from ..money import fmt_money
from .alerts import announce_listing
from .callbacks import BoostCb
from .context import Ctx
from .notify import Notifier
from .payments import announce_paid
from .ui import btn, esc, kb


async def tell_approved(notifier: Notifier, ctx: Ctx, listing: dict[str, Any]) -> None:
    lid = listing["id"]
    # published: the seller may pay to have it seen more («Promote»)
    await notifier.user(ctx, listing["seller_id"], lambda u: (
        u.t("notify.approved", id=lid), kb([btn(u.t("boost.open_btn"), BoostCb(a="menu", id=lid))])))
    await announce_listing(notifier, ctx, listing)  # buyers who asked to hear about one like it


async def tell_rejected(notifier: Notifier, ctx: Ctx, listing: dict[str, Any], reason: str) -> None:
    await notifier.user(ctx, listing["seller_id"],
                        lambda u: (u.t("notify.rejected", id=listing["id"], reason=esc(reason)), None))


async def tell_fee(notifier: Notifier, ctx: Ctx, listing: dict[str, Any], amount: int, was_unpaid: bool) -> None:
    if was_unpaid:
        await announce_paid(notifier, ctx, listing, True, amount)  # the seller hears; admins get it to moderate
    else:  # it stays where it was, now with the badge and above the free ones
        await notifier.user(ctx, listing["seller_id"],
                            lambda u: (u.t("pay.done_live", id=listing["id"], fee=fmt_money(amount)), None))


async def tell_removed(notifier: Notifier, ctx: Ctx, listing: dict[str, Any]) -> None:
    await notifier.user(ctx, listing["seller_id"], lambda u: (u.t("notify.removed", id=listing["id"]), None))


async def tell_restored(notifier: Notifier, ctx: Ctx, listing: dict[str, Any]) -> None:
    await notifier.user(ctx, listing["seller_id"], lambda u: (u.t("notify.restored", id=listing["id"]), None))
