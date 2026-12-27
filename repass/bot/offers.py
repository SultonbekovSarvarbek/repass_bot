"""«Offer my price»: what each side sees, and the message every answer sends.

A buyer names a price for a listing; the seller agrees, says no or names another price; the buyer answers
that the same way. Whoever answers — in the chat or in the Mini App — the other side gets a message from the
bot with the buttons to answer right there. While they bargain and once a price is agreed each side sees
how to reach the other: the buyer the seller's contacts from the listing, the seller the buyer's Telegram.
"""
from __future__ import annotations

from typing import Any

from aiogram.types import InlineKeyboardMarkup

from ..clubs import club_name
from ..money import fmt_money
from ..apple import Push
from ..repo import BUYER, OS, SELLER, no_telegram
from .callbacks import AdmCb, BoostCb, OfferCb, SafeCb
from .context import Ctx
from .notify import Notifier, plain
from .ui import app_btn, btn, contacts_block, esc, group_rows, kb, left_text, person, tg_url

ERRORS = ("not_available", "own", "exists", "bad_price", "bad_status", "not_your_turn", "not_found", "reviewing")


def error_text(ctx: Ctx, code: str) -> str:
    return ctx.t(f"offer.err.{code if code in ERRORS else 'bad_status'}")


def state_key(offer: dict[str, Any], side: str) -> str:
    """Which «what happens now» line this side reads (``offer.state.*``); the Mini App shows the same ones."""
    if offer["status"] == OS.OPEN:
        return f"{'answer' if offer['turn'] == side else 'wait'}_{side}"
    if offer["status"] == OS.AGREED:
        return f"agreed_{side}"
    return offer["status"]  # declined | closed


def closed_why(offer: dict[str, Any]) -> str:
    """Why nobody agreed or said no: ``gone`` — the listing is no longer on sale; else who left it unanswered."""
    return offer["turn"] if offer["close_reason"] == "timeout" else "gone"


def promote(ctx: Ctx, offer: dict[str, Any], listing: dict[str, Any], side: str) -> bool:
    """A buyer is bargaining: the seller is told the listing can be shown to more of them, in TOP — while it is
    in the catalog and neither in TOP nor in VIP already. The Mini App shows the same plate."""
    if side != SELLER or offer["status"] != OS.OPEN or not ctx.repo.can_boost(listing):
        return False
    state = ctx.repo.boost_state(listing)
    return not (state["top_until"] or state["vip_until"])


def listing_line(ctx: Ctx, listing: dict[str, Any]) -> str:
    """«Объявление №12 · 1Fit · Ташкент · осталось 5 мес.»"""
    if listing["kind"] == "promo":
        return ctx.t("offer.listing_promo", id=listing["id"], tariff=esc(listing["tariff"]))
    return ctx.t("offer.listing", id=listing["id"], club=esc(club_name(listing["club"])),
                 city=esc(ctx.i18n.city(ctx.lang, listing["city"])), left=left_text(ctx, listing["end_date"]))


def buyer_line(ctx: Ctx, offer: dict[str, Any], buyer: dict[str, Any] | None) -> str:
    """«🛒 Покупатель: Алишер @name»: the name opens the chat, also without a username (unless the buyer's
    privacy settings hide it). Their Telegram only: a buyer gives no phone to offer
    a price — except from the iPhone app with an Apple account, where there is no Telegram."""
    username = (buyer or {}).get("username")
    name = esc((buyer or {}).get("tg_name") or (buyer or {}).get("contact_name") or ctx.t("offer.buyer_noname"))
    link = person(offer["buyer_id"], name) + (f" @{esc(username)}" if username else "")
    if no_telegram(offer["buyer_id"]) and (buyer or {}).get("contact_phone"):  # no chat to write to: they gave a phone
        link += f" · {esc(buyer['contact_phone'])}"
    return ctx.t("offer.buyer", tg=link)


def fee_lines(ctx: Ctx, listing: dict[str, Any], price: int, side: str) -> list[str]:
    """What Repass takes out of an agreed price, in sums, for both sides to read: the percent in a safe deal;
    the fixed sum at once when the listing may be paid month by month."""
    fees = ctx.repo.deal_fees(listing, price, side)
    safe, inst = fees["safe"], fees["inst"]
    lines = []
    if safe and "fee" in safe:  # no percent: a fixed fee the buyer pays on top, the seller gets the price whole
        lines.append(ctx.t(f"offer.fee.safe_fee_{side}", price=fmt_money(safe["price"]), fee=fmt_money(safe["fee"]),
                           total=fmt_money(safe["total"])))
    elif safe:
        lines.append(ctx.t("offer.fee.safe_top" if safe["on_top"] else "offer.fee.safe_old", price=fmt_money(safe["price"]),
                           percent=safe["percent"], commission=fmt_money(safe["commission"]), net=fmt_money(safe["net"])))
    if inst:
        lines.append(ctx.t("offer.fee.inst" if inst["fee"] else "offer.fee.inst_old", fee=fmt_money(inst["fee"]),
                           monthly=fmt_money(inst["monthly"]), months=inst["months"], total=fmt_money(inst["total"])))
    return [""] + lines if lines else []


def _seller_silent(ctx: Ctx, offer: dict[str, Any], listing: dict[str, Any]) -> bool:
    return offer["status"] == OS.CLOSED and closed_why(offer) == SELLER and ctx.repo.is_available(listing)


def _closed_text(ctx: Ctx, offer: dict[str, Any], listing: dict[str, Any], side: str) -> str:
    why = closed_why(offer)
    if why == "gone" or (why == SELLER and not ctx.repo.is_available(listing)):
        return ctx.t("offer.closed.gone")
    return ctx.t(f"offer.closed.{why}_{side}", hours=ctx.repo.OFFER_ANSWER_HOURS)


def render(ctx: Ctx, offer: dict[str, Any], listing: dict[str, Any], side: str,
           seller: dict[str, Any] | None = None, buyer: dict[str, Any] | None = None,
           ) -> tuple[str, InlineKeyboardMarkup | None]:
    """The offer as one side reads it, with the buttons that side has now. ``seller``, ``buyer``: their
    user rows — from the first price on, and once it is agreed, the buyer reads the contacts from the
    listing and the seller the buyer's Telegram, so either may write first. Not after a no."""
    oid, key = offer["id"], state_key(offer, side)
    price = fmt_money(offer["price"])
    lines = [ctx.t("offer.title", id=oid), listing_line(ctx, listing), "",
             ctx.t("offer.asking", price=fmt_money(listing["price"])),
             ctx.t("offer.agreed_price" if offer["status"] == OS.AGREED else "offer.offered", price=price),
             "", _closed_text(ctx, offer, listing, side) if offer["status"] == OS.CLOSED
             else ctx.t(f"offer.state.{key}", price=price, operator=ctx.cfg.operator)]
    if offer["status"] == OS.AGREED:  # the commission of the agreed price, in sums: paid at once or month by month
        lines += fee_lines(ctx, listing, offer["price"], side)
    rows = []
    if key.startswith("answer"):
        rows = [[btn(ctx.t("offer.btn.accept", price=price), OfferCb(a="acc", id=oid))],
                [btn(ctx.t("offer.btn.counter"), OfferCb(a="cnt", id=oid))],
                [btn(ctx.t("offer.btn.decline"), OfferCb(a="dec", id=oid))]]
    elif key.startswith("wait") and side == BUYER:
        rows = [[btn(ctx.t("offer.btn.withdraw"), OfferCb(a="dec", id=oid))]]
    elif side == BUYER and offer["status"] in (OS.DECLINED, OS.CLOSED) and ctx.repo.is_available(listing):
        rows = [[btn(ctx.t("offer.btn.again"), OfferCb(a="bid", id=listing["id"]))]]  # a no is not the end
    # the seller let it run out: the buyer may still call, by the contacts every buyer sees on the listing
    call = side == BUYER and _seller_silent(ctx, offer, listing)
    if offer["status"] in (OS.OPEN, OS.AGREED) or call:  # how to reach the other side, under the answer buttons
        if side == BUYER:  # the same contacts every buyer sees on the listing
            username = (seller or {}).get("username")
            lines += ["", contacts_block(ctx, listing["seller_name"], listing["seller_phone"], username, listing["seller_id"])]
            write = "card.tg_btn"
        else:
            username = (buyer or {}).get("username")
            lines += ["", buyer_line(ctx, offer, buyer)]
            write = "offer.btn.write_buyer"
        if tg_url(username):
            rows.append([btn(ctx.t(write), url=tg_url(username))])
    if promote(ctx, offer, listing, side):  # «Want more buyers? Raise it to TOP»
        lines += ["", f"<b>{ctx.t('offer.promote_ttl')}</b>", ctx.t("offer.promote")]
        rows.append([btn(ctx.t("offer.btn.promote"), BoostCb(a="menu", id=listing["id"]))])
    if key == "agreed_buyer":
        rows.append([btn(ctx.t("safe.btn.new"), SafeCb(a="new", id=listing["id"]))])  # at the agreed price
    if offer["status"] == OS.AGREED:  # the safe deal goes through the operator: a button to write to them
        rows.append([btn(ctx.t("common.operator_btn"), url=ctx.cfg.support_url)])
    if ctx.cfg.webapp_enabled and offer["status"] == OS.OPEN:
        rows.append([app_btn(ctx, ctx.t("offer.btn.app"), f"offer={oid}")])
    if offer["status"] == OS.AGREED:  # a deal is on: the official group, for both sides
        rows += group_rows(ctx)
    if side == BUYER and ctx.cfg.webapp_enabled and offer["status"] in (OS.OPEN, OS.AGREED):
        # the buyer is about to start training: the meal programs, a line and a button, last
        lines += ["", ctx.t("offer.nutr")]
        rows.append([app_btn(ctx, ctx.t("app.nutr.open_btn"), "nutrition=1")])
    return "\n".join(lines), kb(*rows) if rows else None


async def announce(notifier: Notifier, ctx: Ctx, offer: dict[str, Any], event: str, actor_id: int | None = None) -> None:
    """Tell the other side (both, when nobody acted: the time ran out), each in their language, with the
    buttons to answer. ``actor_id``: who did it — they see the result where they pressed the button."""
    repo = ctx.repo
    listing = await repo.get_listing(offer["listing_id"])
    seller, buyer = await repo.get_user(offer["seller_id"]), await repo.get_user(offer["buyer_id"])
    actor = repo.side_of(offer, actor_id) if actor_id else None
    for side in (BUYER, SELLER):
        if side == actor:
            continue
        head = f"offer.n.{event}_{side}" if event in ("countered", "agreed") else f"offer.n.{event}"

        def build(c: Ctx, side: str = side, head: str = head):
            text, markup = render(c, offer, listing, side, seller, buyer)
            return c.t(head, id=offer["id"]) + "\n\n" + text, markup

        def push(c: Ctx, head: str = head) -> Push:
            price = c.t("offer.agreed_price" if offer["status"] == OS.AGREED else "offer.offered", price=fmt_money(offer["price"]))
            return Push(plain(c.t(head, id=offer["id"])), plain(listing_line(c, listing)) + "\n" + plain(price), f"offer:{offer['id']}")
        await notifier.user(ctx, offer[f"{side}_id"], build, push)
    await notifier.admins(ctx, lambda a: admin_note(a, offer, listing, seller, buyer, event, actor),
                          skip=frozenset({offer["seller_id"], offer["buyer_id"]}))


def _who(user_id: int, name: str | None, user: dict[str, Any] | None, phone: str | None) -> str:
    """«Алишер @name · +998…»: the name opens the chat (by id, so it works without a username)."""
    user = user or {}
    text = person(user_id, esc(name or user.get("tg_name") or str(user_id)))
    if user.get("username"):
        text += f" @{esc(user['username'])}"
    return text + (f" · {esc(phone)}" if phone else "")


def admin_note(ctx: Ctx, offer: dict[str, Any], listing: dict[str, Any], seller: dict[str, Any] | None,
               buyer: dict[str, Any] | None, event: str, actor: str | None) -> tuple[str, InlineKeyboardMarkup]:
    """What the admins hear of every step: who did what (the buyer offered, the seller said yes, no or
    named a price), the listing's price and the offered one, and both people to write to."""
    head = f"admin.n.offer_{event}_{actor}" if actor and event != "offered" else f"admin.n.offer_{event}"
    if event == "closed":  # who did not answer, or that there was nothing left to answer
        head += f"_{closed_why(offer)}"
    price = fmt_money(offer["price"])
    lines = [ctx.t(head, id=offer["id"]), listing_line(ctx, listing), "",
             ctx.t("offer.asking", price=fmt_money(listing["price"])),
             ctx.t("offer.agreed_price" if offer["status"] == OS.AGREED else "offer.offered", price=price), "",
             ctx.t("admin.n.offer_buyer", who=_who(offer["buyer_id"], (buyer or {}).get("contact_name"), buyer,
                                                   (buyer or {}).get("contact_phone"))),
             ctx.t("admin.n.offer_seller", who=_who(offer["seller_id"], listing["seller_name"], seller,
                                                    listing["seller_phone"]))]
    return "\n".join(lines), kb([btn(ctx.t("admin.open_btn", id=listing["id"]), AdmCb(action="open", id=listing["id"]))])


async def announce_swept(notifier: Notifier, ctx: Ctx) -> int:
    """Offers nobody answered in time, or on listings no longer on sale, are closed; both sides hear."""
    closed = await ctx.repo.sweep_offers()
    for offer in closed:
        await announce(notifier, ctx, offer, "closed")
    return len(closed)


async def announce_reminders(notifier: Notifier, ctx: Ctx) -> int:
    """The one whose turn it is has not answered for hours: the offer once more, with the buttons to answer. One
    message a person, however many offers wait for them. The admins do not hear of it."""
    repo, due = ctx.repo, await ctx.repo.offers_to_remind()
    for offer in due:
        side = offer["turn"]
        listing = await repo.get_listing(offer["listing_id"])
        seller, buyer = await repo.get_user(offer["seller_id"]), await repo.get_user(offer["buyer_id"])

        def head(c: Ctx, side: str = side) -> str:
            return c.t(f"offer.n.remind_{side}")

        def build(c: Ctx, offer: dict[str, Any] = offer, listing: dict[str, Any] = listing, side: str = side,
                  seller: Any = seller, buyer: Any = buyer):
            text, markup = render(c, offer, listing, side, seller, buyer)
            note = c.t("offer.remind_left", hours=offer["hours"])
            if offer["more"]:
                note += "\n" + c.t("offer.remind_more", n=offer["more"])
            return f"{head(c)}\n{note}\n\n{text}", markup

        def push(c: Ctx, offer: dict[str, Any] = offer) -> Push:
            return Push(plain(head(c)), plain(c.t("offer.offered", price=fmt_money(offer["price"]))) + "\n"
                        + plain(c.t("offer.remind_left", hours=offer["hours"])), f"offer:{offer['id']}")
        await notifier.user(ctx, offer[f"{side}_id"], build, push)
    return len(due)
