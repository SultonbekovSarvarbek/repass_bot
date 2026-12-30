"""Closed admin panel. Every handler here is behind IsAdmin: other users never reach it
(their /admin falls through to «unknown command», their stray admin buttons to «stale button»)."""
from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Message

from ...money import fmt_money
from ... import ocr
from ...clubs import is_fit
from ...repo import DS, LS, Repo, RepoError
from ...usage import card_end
from ...validators import clean_text
from ..boosts import state_lines
from .. import moderation
from ..callbacks import AdmCb, BoostCb, FitPriceCb
from ..context import Ctx
from ..offers import listing_line
from ..safe import announce as announce_safe, money as deal_money
from ..middlewares import IsAdmin
from ..notify import Notifier
from ..nutrition import (announce_change_decided, announce_order_paid, announce_renew_off, change_note, fmt_day,
                         leads_csv, order_confirm_kb, order_note, order_state, render_nutrition, render_orders,
                         render_people, render_tomorrow, renew_off)
from ... import nutrition as nutr
from ... import partners
from ..partner_orders import announce_sale, render_sale, sale_vars, sales_todo
from ..ui import (
    btn, esc, fmt_date, fmt_dt, kb, listing_public, pager, pages_count, status_label, tg_ref,
)

log = logging.getLogger(__name__)

router = Router(name="admin")
router.message.filter(IsAdmin())
router.callback_query.filter(IsAdmin())


class AdminForm(StatesGroup):
    reason = State()
    find = State()


def A(action: str, id: int = 0, page: int = 0, extra: str = "") -> AdmCb:  # noqa: N802
    return AdmCb(action=action, id=id, page=page, extra=extra)


# ------------------------------------------------------------------ rendering
CONTACT_ICONS = (("calls", "📞"), ("telegram", "✈️"), ("copies", "📋"), ("offer_taps", "💬"), ("safe_taps", "🛡"))


def buyer_link(row: dict) -> str:
    """The buyer's name as a link that opens their Telegram chat (by id, so it works without a username)."""
    name = esc(row["contact_name"] or row["tg_name"] or str(row["user_id"]))
    ref = f' @{esc(row["username"])}' if row["username"] else ""
    return f'<a href="tg://user?id={row["user_id"]}">{name}</a>{ref}'


async def render_contacts(ctx: Ctx, listing: dict, back: str = "") -> tuple[str, InlineKeyboardMarkup]:
    """Who reached the seller of this listing: ask them whether they bought it."""
    rows = await ctx.repo.contact_buyers(listing["id"])
    lines = [ctx.t("admin.contacts.title", id=listing["id"], n=len(rows))]
    for r in rows:
        how = " ".join(f"{icon}{r[key] if r[key] > 1 else ''}" for key, icon in CONTACT_ICONS if r[key])
        line = f"• {buyer_link(r)} — {how or ctx.t('admin.contacts.viewed')} · {fmt_dt(r['last_at'])}"
        if r["contact_phone"]:
            line += f" · {esc(r['contact_phone'])}"
        lines.append(line)
    lines.append(ctx.t("admin.contacts.legend"))
    lid = listing["id"]
    return "\n".join(lines), kb([btn(ctx.t("admin.back"), A("open", id=lid, extra=back))])


async def render_offers(ctx: Ctx, listing: dict, back: str = "") -> tuple[str, InlineKeyboardMarkup]:
    """Every price offered for this listing: who, how much, how it ended."""
    rows = await ctx.repo.listing_offers(listing["id"])
    counts = await ctx.repo.listing_offer_counts(listing["id"])
    lines = [ctx.t("admin.offers.title", id=listing["id"], price=fmt_money(listing["price"]), **counts)]
    for r in rows:
        status = ctx.t(f"offer.status.{r['status']}")
        line = f"• {buyer_link(r)} — <b>{fmt_money(r['price'])}</b> · {status} · {fmt_dt(r['updated_at'])}"
        if r["contact_phone"]:
            line += f" · {esc(r['contact_phone'])}"
        lines.append(line)
    lines.append(ctx.t("admin.offers.legend"))
    return "\n".join(lines), kb([btn(ctx.t("admin.back"), A("open", id=listing["id"], extra=back))])


async def render_home(ctx: Ctx) -> tuple[str, InlineKeyboardMarkup]:
    pending = await ctx.repo.count_status(LS.PENDING)
    _, deals = await ctx.repo.deals_by_status(DEALS_LIVE, 1, 0)
    return ctx.t("admin.title"), kb(
        [btn(ctx.t("admin.btn.moderation", n=pending), A("lst", extra=LS.PENDING))],
        [btn(ctx.t("admin.btn.safe", n=deals), A("sdl"))],
        *([[btn(ctx.t("ps.btn.home", n=len(sales)), A("psl"))]] if (sales := await sales_todo(ctx)) else []),
        [btn(ctx.t("admin.btn.listings"), A("st"))],
        [btn(ctx.t("admin.btn.stats"), A("stats")), btn(ctx.t("admin.btn.find"), A("find"))],
        [btn(ctx.t("admin.btn.prices"), FitPriceCb(action="show"))],
        [btn(ctx.t("admin.btn.nutrition"), A("nut"))],
    )


# ------------------------------------------------------------------ safe deals
DEALS_LIVE = (DS.ACCEPTED, DS.PAID, DS.REQUESTED)  # the operator has something to do or to watch
DEALS_OLD = (DS.DONE, DS.CANCELLED, DS.DECLINED)


async def render_deals(ctx: Ctx, old: bool, page: int) -> tuple[str, InlineKeyboardMarkup]:
    size = 8
    rows, total = await ctx.repo.deals_by_status(DEALS_OLD if old else DEALS_LIVE, size, page * size)
    items = []
    for r in rows:
        status = ctx.t(f"safe.status.{r['status']}")
        items.append([btn(ctx.t("admin.safe.item", id=r["id"], lid=r["listing_id"], price=fmt_money(r["price"]), status=status),
                          A("sd", id=r["id"]))])
    text = ctx.t("admin.safe.list_old" if old else "admin.safe.list", count=total)
    if not total:
        text += "\n\n" + ctx.t("admin.empty")
    return text, kb(
        *items,
        pager(ctx, page, pages_count(total, size), lambda p: A("sdl", page=p, extra="old" if old else "")),
        [btn(ctx.t("admin.safe.show_live" if old else "admin.safe.show_old"), A("sdl", extra="" if old else "old"))],
        [btn(ctx.t("admin.btn.home"), A("home"))],
    )


async def render_deal(ctx: Ctx, deal: dict) -> tuple[str, InlineKeyboardMarkup]:
    """Both sides with their contacts, the money, and what the operator does next."""
    repo = ctx.repo
    listing = await repo.get_listing(deal["listing_id"])
    seller, buyer = await repo.get_user(deal["seller_id"]) or {}, await repo.get_user(deal["buyer_id"]) or {}
    who = lambda uid, user, name=None: buyer_link({  # noqa: E731
        "user_id": uid, "contact_name": name or user.get("contact_name"), "tg_name": user.get("tg_name"),
        "username": user.get("username")})
    status = ctx.t(f"safe.status.{deal['status']}")
    text = ctx.t(
        "admin.safe.card", status=status, listing=listing_line(ctx, listing),
        seller=who(deal["seller_id"], seller, listing["seller_name"]), seller_phone=esc(listing["seller_phone"] or "—"),
        buyer=who(deal["buyer_id"], buyer), buyer_phone=esc(buyer.get("contact_phone") or "—"),
        created=fmt_dt(deal["created_at"]), paid=fmt_dt(deal["paid_at"]), **deal_money(deal),
        fee_line="\n" + ctx.t("admin.safe.fee_line", **deal_money(deal)) if deal["buyer_fee"] else "")
    if deal["status"] in (DS.ACCEPTED, DS.PAID):
        text += "\n\n" + ctx.t(f"admin.safe.todo_{deal['status']}", **deal_money(deal))
    did = deal["id"]
    rows = []
    if deal["status"] == DS.ACCEPTED:
        rows.append([btn(ctx.t("admin.safe.paid_btn", **deal_money(deal)), A("sdpaid", id=did))])
    if deal["status"] == DS.PAID:
        rows.append([btn(ctx.t("admin.safe.done_btn"), A("sddone", id=did))])
    if deal["status"] in DS.LIVE:
        rows.append([btn(ctx.t("admin.safe.cancel_btn"), A("sdcan", id=did))])
    rows.append([btn(ctx.t("admin.open_btn", id=listing["id"]), A("open", id=listing["id"]))])
    rows.append([btn(ctx.t("admin.back"), A("sdl")), btn(ctx.t("admin.btn.home"), A("home"))])
    return text, kb(*rows)


async def _deal_action(call: CallbackQuery, ctx: Ctx, notifier: Notifier, a: str, did: int) -> None:
    repo = ctx.repo
    deal = await repo.get_deal(did)
    if not deal:
        raise RepoError("not_found")
    if a == "sd":
        await call.answer()
        await _show(call, *await render_deal(ctx, deal))
    elif a in ("sdpaid", "sddone", "sdcan"):
        ok = {"sdpaid": deal["status"] == DS.ACCEPTED, "sddone": deal["status"] == DS.PAID,
              "sdcan": deal["status"] in DS.LIVE}[a]
        if not ok:
            raise RepoError("bad_status")
        key = "admin.safe.confirm_refund" if a == "sdcan" and deal["paid_at"] else f"admin.safe.confirm_{a}"
        await call.answer()
        await _show(call, ctx.t(key, **deal_money(deal)), confirm_kb(ctx, A(a + "!", id=did), A("sd", id=did)))
    else:
        step, event = {"sdpaid!": (repo.deal_paid, "paid"), "sddone!": (repo.deal_done, "done"),
                       "sdcan!": (repo.deal_cancel, "cancelled")}[a]
        deal = await step(did, ctx.user_id)
        await call.answer(ctx.t("admin.safe.ok"))
        await _show(call, *await render_deal(ctx, deal))
        await announce_safe(notifier, ctx, deal, event, admins=False)  # both sides hear; the admin sees the card


async def _sale_action(call: CallbackQuery, ctx: Ctx, notifier: Notifier, a: str, sid: int) -> None:
    """The remaining days of a kitchen's order, sold by one person to another: the operator passes the money on."""
    repo = ctx.repo
    if a == "psl":
        rows = [[btn(ctx.t("ps.item", id=s["id"], status=ctx.t(f"ps.status.{s['status']}")), A("ps", id=s["id"]))]
                for s in (await sales_todo(ctx))[:40]]
        await call.answer()
        await _show(call, ctx.t("ps.list") + ("" if rows else "\n\n" + ctx.t("admin.empty")), kb(*rows, [btn(ctx.t("admin.btn.home"), A("home"))]))
        return
    sale = await repo.partner_sale(sid)
    if not sale:
        raise RepoError("not_found")
    if a in ("psok", "pscan", "pspay"):
        ok = {"psok": sale["status"] == partners.AGREED, "pscan": sale["status"] in (partners.ASKED, partners.AGREED),
              "pspay": sale["status"] == partners.SOLD and not sale["payout_at"]}[a]
        if not ok:
            raise RepoError("bad_status")
        text = ctx.t(f"ps.confirm.{a}", **sale_vars(sale, await repo.partner_order(sale["order_id"])))
        await call.answer()
        await _show(call, text, confirm_kb(ctx, A(a + "!", id=sid), A("ps", id=sid)))
        return
    if a != "ps":
        step, event = {"psok!": (repo.partner_sale_done, "sold"), "pscan!": (repo.partner_sale_cancel, "cancelled"),
                       "pspay!": (repo.partner_sale_payout, "payout")}[a]
        now = await step(sid)
        await announce_sale(notifier, ctx, sale if event == "cancelled" else now, event)
        sale = now
    await call.answer(ctx.t("admin.safe.ok") if a != "ps" else None)
    await _show(call, *await render_sale(ctx, sale))


def render_status_menu(ctx: Ctx) -> tuple[str, InlineKeyboardMarkup]:
    rows = [[btn(ctx.t(f"status.{s}"), A("lst", extra=s))] for s in LS.ALL]
    rows.append([btn(ctx.t("admin.btn.all"), A("lst", extra="all"))])
    rows.append([btn(ctx.t("admin.btn.home"), A("home"))])
    return ctx.t("admin.choose_status"), kb(*rows)


NOPAY = "nopay"  # the «list» of those who did not pay: a card opened from it comes back to it


async def render_nopay(ctx: Ctx, page: int) -> tuple[str, InlineKeyboardMarkup]:
    """Who made a listing and did not pay to place it: a name to write to, the phone, the fee, when."""
    size = 10
    rows, totals = await ctx.repo.fee_debtors(size, page * size)
    lines = [ctx.t("admin.nopay.title", **{**totals, "fees": fmt_money(totals["fees"])})]
    for r in rows:
        line = ctx.t("admin.nopay.line", id=r["id"], who=buyer_link(r), phone=esc(r["contact_phone"] or "—"),
                     fee=fmt_money(r["fee_amount"]), created=fmt_dt(r["created_at"]))
        if r["status"] != LS.UNPAID:  # withdrawn without paying
            line += " · " + ctx.t(f"status.{r['status']}")
        if r["payme"]:
            line += ctx.t("admin.nopay.payme", n=r["payme"])
        lines.append(line)
    lines.append(ctx.t("admin.nopay.legend") if rows else "\n" + ctx.t("admin.empty"))
    opens = [btn(f"№{r['id']}", A("open", id=r["id"], extra=NOPAY)) for r in rows]
    return "\n".join(lines), kb(
        *[opens[i:i + 5] for i in range(0, len(opens), 5)],
        pager(ctx, page, pages_count(totals["listings"], size), lambda p: A("lst", page=p, extra=NOPAY)),
        [btn(ctx.t("admin.back"), A("stats")), btn(ctx.t("admin.btn.home"), A("home"))],
    )


async def render_list(ctx: Ctx, status: str, page: int) -> tuple[str, InlineKeyboardMarkup]:
    if status == NOPAY:
        return await render_nopay(ctx, page)
    size = 8
    rows, total = await ctx.repo.listings_by_status(None if status == "all" else status, size, page * size)
    title = ctx.t("admin.btn.all") if status == "all" else ctx.t(f"status.{status}")
    items = [
        [btn(ctx.t("admin.list_item", id=r["id"], status=status_label(ctx, r), price=fmt_money(r["price"])),
             A("open", id=r["id"], extra=status))]
        for r in rows
    ]
    text = ctx.t("admin.list_title", status=title, count=total)
    if not total:
        text += "\n\n" + ctx.t("admin.empty")
    return text, kb(
        *items,
        pager(ctx, page, pages_count(total, size), lambda p: A("lst", page=p, extra=status)),
        [btn(ctx.t("admin.back"), A("st")), btn(ctx.t("admin.btn.home"), A("home"))],
    )


def screen_check(ctx: Ctx, listing: dict) -> list[str]:
    """For moderation: what the screenshots say and where it differs from the listing."""
    if not Repo.screenshot_ids(listing) or listing["kind"] == "promo" or not is_fit(listing):
        return []  # the reader knows only 1Fit's card: other clubs are checked by eye
    read = Repo.ocr_of(listing)
    if not read:
        return [ctx.t("admin.card.ocr_none")] if ocr.available() else []
    parts = []
    if read.get("end_date"):
        parts.append(ctx.t("app.until", date=fmt_date(read["end_date"])))
    if read.get("tariff_days"):
        parts.append(ctx.t("sell.screen.tariff_days") + " " + ctx.t(f"app.plan.short.{read['tariff_days']}"))
    if read.get("freeze_days"):
        parts.append(ctx.t("sell.screen.freeze_days") + " " + ctx.t("app.freeze_row", days=read["freeze_days"]))
    if read.get("bonus_days"):
        parts.append(ctx.t("sell.screen.bonus_days") + " " + ctx.t("app.bonus_row", days=read["bonus_days"]))
    if read.get("start_date"):
        parts.append(ctx.t("app.f.start").lower() + " " + fmt_date(read["start_date"]))
    if read.get("installment"):
        parts.append(ctx.t("admin.card.ocr_contract",
                           total=fmt_money(read["contract_total"]) if read.get("contract_total") else "—",
                           date=fmt_date(read["contract_date"]) if read.get("contract_date") else "—"))
    if read.get("payments_left"):
        parts.append(ctx.t("admin.card.ocr_payments", monthly=fmt_money(read.get("monthly_payment") or 0),
                           left=read["payments_left"]))
    lines = [ctx.t("admin.card.ocr", read=" · ".join(parts))]
    diff = ocr.mismatches(read, {**listing, "freeze_days": listing["freeze_days"] or 0, "end_date": card_end(listing)})
    if diff:
        lines.append(ctx.t("admin.card.ocr_diff", fields=", ".join(ctx.t(f"sell.screen.{k}") for k in diff)))
    return lines


def _fee_of(ctx: Ctx, listing: dict) -> int:
    """What the seller pays for this listing: the fee set when it was created, today's fee for a free one."""
    return listing["fee_amount"] or ctx.cfg.listing_fee


async def render_card(ctx: Ctx, listing: dict, back: str = "") -> tuple[str, InlineKeyboardMarkup]:
    seller = await ctx.repo.get_user(listing["seller_id"])
    text = ctx.t(
        "admin.card",
        status=status_label(ctx, listing),
        public=listing_public(ctx, listing, listing["id"]),
        name=esc(listing["seller_name"]),
        phone=esc(listing["seller_phone"] or "—"),  # Mini App sellers are reached through Telegram
        tg=tg_ref(seller, listing["seller_id"]),
        lang=listing["lang"],
        created=fmt_dt(listing["created_at"]),
    )
    if listing["fee_paid_at"]:
        extra = [ctx.t("admin.card.fee_paid", fee=fmt_money(listing["fee_amount"] or 0),
                       date=fmt_dt(listing["fee_paid_at"]))]
    elif listing["fee_amount"]:
        extra = [ctx.t("admin.card.fee_unpaid", fee=fmt_money(listing["fee_amount"]))]
    else:
        extra = [ctx.t("admin.card.fee_free")]
    extra += state_lines(ctx, listing)  # paid promotion that is on now
    if listing["terms_accepted_at"]:
        extra.append(ctx.t("admin.card.terms", date=fmt_dt(listing["terms_accepted_at"])))
    if listing["promo_code"]:
        extra.insert(0, ctx.t("admin.card.promo_code", code=esc(listing["promo_code"])))
    extra[0:0] = screen_check(ctx, listing)
    if listing["status"] == LS.APPROVED and ctx.repo.is_expired(listing):
        extra.append(ctx.t("admin.card.expired"))
    if listing["reject_reason"] and listing["status"] == LS.REJECTED:
        extra.append(ctx.t("admin.card.reason", reason=esc(listing["reject_reason"])))
    if listing["status"] == LS.SOLD and listing["sale_reported_at"]:
        extra.append(ctx.t("admin.card.sold", date=fmt_dt(listing["sale_reported_at"])))
    if listing["deleted_at"]:
        extra.append(ctx.t("admin.card.deleted", date=fmt_dt(listing["deleted_at"])))
    counts = await ctx.repo.contact_counts(listing["id"])
    extra.append(ctx.t("admin.card.contacts", **counts) if counts["buyers"] else ctx.t("admin.card.no_contacts"))
    offers = await ctx.repo.listing_offer_counts(listing["id"])
    if offers["offers"] or offers["taps"]:
        extra.append(ctx.t("admin.card.offers", **offers))
    text += "\n\n" + "\n".join(extra)

    lid, st = listing["id"], listing["status"]
    rows = []
    if Repo.can_mark_paid(listing) and _fee_of(ctx, listing):  # paid by hand through the operator
        rows.append([btn(ctx.t("admin.fee_received", fee=fmt_money(_fee_of(ctx, listing))), A("fee", id=lid))])
    if st == LS.PENDING:
        rows.append([btn(ctx.t("admin.approve"), A("appr", id=lid))])
        if listing["description"]:
            rows.append([btn(ctx.t("admin.approve_nodesc"), A("apprnd", id=lid))])
        rows.append([btn(ctx.t("admin.reject"), A("rej", id=lid))])
    if listing["screenshot_file_id"]:
        rows.append([btn(ctx.t("admin.screenshot_btn"), A("shot", id=lid))])
    if counts["buyers"]:
        rows.append([btn(ctx.t("admin.contacts_btn", n=counts["buyers"]), A("cont", id=lid, extra=back))])
    if offers["offers"]:
        rows.append([btn(ctx.t("admin.offers_btn", n=offers["offers"]), A("offs", id=lid, extra=back))])
    if st in LS.ADMIN_REMOVABLE:
        rows.append([btn(ctx.t("admin.remove"), A("rm", id=lid))])
    if st == LS.RESERVED and listing["reserved_request_id"]:  # held by a safe deal
        rows.append([btn(ctx.t("admin.safe.open_btn", id=listing["reserved_request_id"]),
                         A("sd", id=listing["reserved_request_id"]))])
    if Repo.can_admin_sell(listing):
        rows.append([btn(ctx.t("admin.sold_btn"), A("sold", id=lid))])
    if Repo.can_relist(listing):
        rows.append([btn(ctx.t("admin.relist"), A("relist", id=lid))])
    if listing["deleted_at"]:
        rows.append([btn(ctx.t("admin.restore"), A("undel", id=lid))])
    rows.append([btn(ctx.t("admin.back"), A("lst", extra=back or st)), btn(ctx.t("admin.btn.home"), A("home"))])
    return text, kb(*rows)


async def render_stats(ctx: Ctx) -> tuple[str, InlineKeyboardMarkup]:
    s = await ctx.repo.stats()
    v = await ctx.repo.visit_stats(exclude=ctx.cfg.admin_ids)  # the admins are not counted
    days = "\n".join(ctx.t("admin.stats.day", day=fmt_date(d["day"])[:5], came=d["came"], new=d["new"]) for d in v["days"])
    visits = ctx.t("admin.stats.visits", **{k: x for k, x in v.items() if k not in ("days", "since")}, days=days,
                   since=fmt_date(v["since"]) if v["since"] else "—")
    visits += "\n\n" + ctx.t("admin.stats.devices", **await ctx.repo.device_stats(exclude=ctx.cfg.admin_ids))
    offers = ctx.t("admin.stats.offers", **await ctx.repo.offer_stats(exclude=ctx.cfg.admin_ids))
    d = await ctx.repo.deal_stats(exclude=ctx.cfg.admin_ids)
    offers += "\n\n" + ctx.t("admin.stats.safe", **{**d, "d_turnover": fmt_money(d["d_turnover"]),
                                                    "d_commission": fmt_money(d["d_commission"])})
    _, nopay = await ctx.repo.fee_debtors(0, 0)
    return ctx.t("admin.stats", **{**s, "fees": fmt_money(s["fees"])}) + "\n\n" + offers + "\n\n" + visits, kb(
        [btn(ctx.t("admin.nopay.btn", n=nopay["listings"]), A("lst", extra=NOPAY))],
        [btn(ctx.t("admin.safe_taps.btn", n=d["s_people"]), A("sdtaps"))],
        [btn(ctx.t("admin.stats.refresh"), A("stats"))],
        [btn(ctx.t("admin.btn.home"), A("home"))],
    )


async def render_safe_taps(ctx: Ctx) -> tuple[str, InlineKeyboardMarkup]:
    """Who pressed «Safe deal through Repass»: the people to write to, the latest first."""
    rows = await ctx.repo.safe_tappers(exclude=ctx.cfg.admin_ids)
    lines = [ctx.t("admin.safe_taps.title", n=len(rows))]
    for r in rows:
        listings = ", ".join(f"№{x}" for x in sorted(map(int, r["listings"].split(","))))
        line = f"• {buyer_link(r)} — 🛡{r['taps'] if r['taps'] > 1 else ''} · {listings} · {fmt_dt(r['last_at'])}"
        if r["contact_phone"]:
            line += f" · {esc(r['contact_phone'])}"
        lines.append(line + " · " + ctx.t("admin.safe_taps.sent" if r["deals"] else "admin.safe_taps.not_sent"))
    lines.append(ctx.t("admin.safe_taps.legend" if rows else "admin.safe_taps.empty"))
    return "\n".join(lines), kb([btn(ctx.t("admin.back"), A("stats")), btn(ctx.t("admin.btn.home"), A("home"))])


def confirm_kb(ctx: Ctx, yes: AdmCb, no: AdmCb) -> InlineKeyboardMarkup:
    return kb([btn(ctx.t("admin.confirm_yes"), yes)], [btn(ctx.t("admin.back"), no)])


async def _show(call: CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
    try:
        await call.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            await call.message.answer(text, reply_markup=markup)


async def _send_screenshots(message: Message, ctx: Ctx, lid: int, ids: list[str]) -> None:
    """The listing's screenshots, as an album. A file id Telegram refuses (it belongs to another bot, or
    the file is gone) must not take the rest with it: they go one by one, and the admin hears what is lost."""
    caption = ctx.t("admin.screenshot_caption", id=lid)
    if not ids:
        await message.answer(ctx.t("admin.no_screenshot"))
        return
    if len(ids) > 1:
        try:
            await message.answer_media_group([
                InputMediaPhoto(media=i, caption=caption if n == 0 else None) for n, i in enumerate(ids)])
            return
        except TelegramBadRequest as e:
            log.warning("screenshots of listing %s: the album was refused (%s), sending one by one", lid, e)
    lost = 0
    for file_id in ids:
        try:
            await message.answer_photo(file_id, caption=caption)
        except TelegramBadRequest as e:
            lost += 1
            log.warning("screenshot of listing %s cannot be sent: %s", lid, e)
    if lost:
        await message.answer(ctx.t("admin.screenshot_lost", id=lid, n=lost, total=len(ids)))


async def _send(message: Message, view: tuple[str, InlineKeyboardMarkup]) -> None:
    await message.answer(view[0], reply_markup=view[1])


# ------------------------------------------------------------------ «Питание»: orders
async def _nutrition_action(call: CallbackQuery, ctx: Ctx, notifier: Notifier, a: str, oid: int, page: int,
                            extra: str) -> None:
    repo = ctx.repo
    if a == "nords":
        await call.answer()
        await _show(call, *await render_orders(ctx, extra, max(0, page)))
        return
    if a == "ntmr":
        await call.answer()
        await _show(call, *await render_tomorrow(ctx))
        return
    if a == "nch":  # a freeze or a change of hands: confirmed or refused
        change = await repo.decide_nutrition_change(oid, extra == "ok", ctx.user_id)
        if change is None:
            await call.answer(ctx.t("admin.nutr.answered"), show_alert=True)
            return
        order = await repo.nutrition_order(change["order_id"])
        await call.answer(ctx.t("admin.nutr.approved" if change["status"] == "approved" else "admin.nutr.rejected"))
        await announce_change_decided(notifier, ctx, change, order)
        text, markup = change_note(ctx, change, order, await repo.get_user(order["user_id"]))
        await _show(call, text + "\n\n" + ctx.t("admin.nutr.decided.approved" if change["status"] == "approved" else "admin.nutr.decided.rejected"),
                    kb([btn(ctx.t("admin.nutr.btn.open"), AdmCb(action="no", id=order["id"]))]))
        return
    order = await repo.nutrition_order(oid)
    if not order or order["status"] == "new":
        await call.answer(ctx.t("admin.nutr.not_found"), show_alert=True)
        return
    user = await repo.get_user(order["user_id"])
    if a == "no":
        await call.answer()
        await _show(call, *order_note(ctx, order, user, await order_state(ctx, order)))
    elif a == "nren":  # the person asked the operator: auto-renewal off (asked once more)
        await call.answer()
        text, _ = order_note(ctx, order, user, await order_state(ctx, order))
        await _show(call, text + "\n\n" + ctx.t("admin.nutr.ask_renew_off"), order_confirm_kb(ctx, a, order["id"]))
    elif a == "nren!":
        done = await renew_off(notifier, ctx, order, ctx.user_id)
        if done is None:
            await call.answer(ctx.t("admin.nutr.answered"), show_alert=True)
        else:
            await call.answer(ctx.t("admin.nutr.done"))
            await announce_renew_off(notifier, ctx, done, by_admin=True)
            order = done
        await _show(call, *order_note(ctx, order, user, await order_state(ctx, order)))
    elif a in ("nopay", "nocan"):  # asked once more: money and cancelling are not undone
        await call.answer()
        text, _ = order_note(ctx, order, user, await order_state(ctx, order))
        ask = "admin.nutr.ask_paid" if a == "nopay" else "admin.nutr.ask_cancel"
        start = max(order["start_date"] or "", nutr.earliest_day().isoformat())  # a passed start moves on
        await _show(call, text + "\n\n" + ctx.t(ask, start=fmt_day(start)), order_confirm_kb(ctx, a, order["id"]))
    elif a == "nopay!":
        paid = await repo.nutrition_pay(order["id"], f"admin:{ctx.user_id}", nutr.earliest_day())
        if paid is None:
            await call.answer(ctx.t("admin.nutr.answered"), show_alert=True)
        else:
            await call.answer(ctx.t("admin.nutr.done"))
            await announce_order_paid(notifier, ctx, paid)
            order = paid
        await _show(call, *order_note(ctx, order, user, await order_state(ctx, order)))
    elif a == "nocan!":
        cancelled = await repo.nutrition_cancel(order["id"])
        if cancelled is None:
            await call.answer(ctx.t("admin.nutr.answered"), show_alert=True)
        else:
            await call.answer(ctx.t("admin.nutr.done"))
            await notifier.user(ctx, order["user_id"], lambda u: (u.t("nutr.n.cancelled", id=order["id"]), None))
            order = cancelled
        await _show(call, *order_note(ctx, order, user, await order_state(ctx, order)))


# ------------------------------------------------------------------ entry
@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext, ctx: Ctx) -> None:
    await state.clear()
    await _send(message, await render_home(ctx))


@router.message(Command("panel"), F.chat.type == "private")
async def cmd_panel(message: Message, ctx: Ctx) -> None:
    """A code for one use to sign in to the admins' panel on the website: the button opens it with the code in it."""
    from ...webapp.admin_panel import CODES
    code = CODES.new(ctx.user_id)
    await message.answer(ctx.t("admin.panel", code=code, url=ctx.cfg.admin_panel_url), protect_content=True,
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                             text=ctx.t("admin.panel_btn"), url=f"{ctx.cfg.admin_panel_url}/#code={code}")]]))


@router.callback_query(AdmCb.filter())
async def on_admin(call: CallbackQuery, callback_data: AdmCb, state: FSMContext, ctx: Ctx,
                   notifier: Notifier) -> None:
    a, oid, page, extra = callback_data.action, callback_data.id, callback_data.page, callback_data.extra
    repo = ctx.repo
    try:
        if a == "home":
            await state.clear()
            await call.answer()
            await _show(call, *await render_home(ctx))
        elif a == "st":
            await call.answer()
            await _show(call, *render_status_menu(ctx))
        elif a == "lst":
            await call.answer()
            await _show(call, *await render_list(ctx, extra or "all", max(0, page)))
        elif a == "askp!":
            await call.answer(ctx.t("admin.askprice.sending"))
            await call.message.edit_reply_markup(reply_markup=None)
            sent, failed = await send_askprice(ctx, notifier)
            await call.message.answer(ctx.t("admin.askprice.done", sent=sent, failed=failed))
        elif a == "promo!":
            await call.answer(ctx.t("admin.askprice.sending"))
            await call.message.edit_reply_markup(reply_markup=None)
            sent, failed = await send_promote(ctx, notifier)
            await call.message.answer(ctx.t("admin.askprice.done", sent=sent, failed=failed))
        elif a == "stats":
            await call.answer()
            await _show(call, *await render_stats(ctx))
        elif a == "nut":
            await call.answer()
            await _show(call, *await render_nutrition(ctx, extra))
        elif a == "nutppl":
            await call.answer()
            await _show(call, *await render_people(ctx, extra, max(0, page)))
        elif a == "nutcsv":
            await call.answer()
            data, name = await leads_csv(ctx, extra)
            await call.message.answer_document(BufferedInputFile(data, filename=name),
                                               caption=ctx.t("admin.nutr.csv_caption"))
        elif a in ("no", "nopay", "nopay!", "nocan", "nocan!", "nren", "nren!", "nch", "nords", "ntmr"):
            await _nutrition_action(call, ctx, notifier, a, oid, page, extra)
        elif a == "sdtaps":
            await call.answer()
            await _show(call, *await render_safe_taps(ctx))
        elif a == "sdl":
            await call.answer()
            await _show(call, *await render_deals(ctx, extra == "old", max(0, page)))
        elif a in ("sd", "sdpaid", "sdpaid!", "sddone", "sddone!", "sdcan", "sdcan!"):
            await _deal_action(call, ctx, notifier, a, oid)
        elif a in ("psl", "ps", "psok", "psok!", "pscan", "pscan!", "pspay", "pspay!"):
            await _sale_action(call, ctx, notifier, a, oid)
        elif a == "find":
            await call.answer()
            await state.set_state(AdminForm.find)
            await call.message.answer(ctx.t("admin.ask_find"), reply_markup=kb([btn(ctx.t("admin.back"), A("home"))]))
        else:
            await _listing_action(call, ctx, state, notifier, a, oid, extra)
    except RepoError as e:
        await call.answer(ctx.t(f"admin.err.{e.code}") if e.code in _ERRS else ctx.t("admin.err.bad_status"),
                          show_alert=True)


_ERRS = {"not_found", "bad_status", "already", "stale"}


async def _listing_action(call: CallbackQuery, ctx: Ctx, state: FSMContext, notifier: Notifier,
                          a: str, lid: int, extra: str) -> None:
    repo = ctx.repo
    listing = await repo.get_listing(lid)
    if not listing:
        raise RepoError("not_found")

    if a == "open":
        await state.clear()
        await call.answer()
        await _show(call, *await render_card(ctx, listing, extra))
    elif a == "cont":
        await call.answer()
        await _show(call, *await render_contacts(ctx, listing, extra))
    elif a == "offs":
        await call.answer()
        await _show(call, *await render_offers(ctx, listing, extra))
    elif a == "shot":
        await call.answer()
        await _send_screenshots(call.message, ctx, lid, Repo.screenshot_ids(listing))
    elif a in ("appr", "apprnd"):
        listing = await repo.approve(lid, ctx.user_id, clear_description=(a == "apprnd"))
        await call.answer(ctx.t("admin.approved_ok", id=lid))
        await _show(call, *await render_card(ctx, listing))
        await moderation.tell_approved(notifier, ctx, listing)
    elif a == "rej":
        if listing["status"] != LS.PENDING:
            raise RepoError("bad_status")
        await call.answer()
        await state.set_state(AdminForm.reason)
        await state.update_data(listing_id=lid)
        await call.message.answer(ctx.t("admin.ask_reason", id=lid),
                                  reply_markup=kb([btn(ctx.t("admin.back"), A("open", id=lid))]))
    elif a == "fee":
        if not Repo.can_mark_paid(listing) or not _fee_of(ctx, listing):
            raise RepoError("already")
        await call.answer()
        key = "admin.confirm_fee" if listing["status"] == LS.UNPAID else "admin.confirm_fee_live"
        await _show(call, ctx.t(key, id=lid, fee=fmt_money(_fee_of(ctx, listing))),
                    confirm_kb(ctx, A("fee!", id=lid), A("open", id=lid)))
    elif a == "fee!":
        was_unpaid = listing["status"] == LS.UNPAID
        listing, amount = await repo.pay_fee_manually(lid, ctx.user_id, ctx.cfg.listing_fee)
        await call.answer(ctx.t("admin.fee_ok", id=lid))
        await _show(call, *await render_card(ctx, listing))
        await moderation.tell_fee(notifier, ctx, listing, amount, was_unpaid)
    elif a == "rm":
        if listing["status"] not in LS.ADMIN_REMOVABLE:
            raise RepoError("bad_status")
        await call.answer()
        await _show(call, ctx.t("admin.confirm_remove", id=lid), confirm_kb(ctx, A("rm!", id=lid), A("open", id=lid)))
    elif a == "rm!":
        listing, _ = await repo.remove(lid, ctx.user_id)
        await call.answer(ctx.t("admin.removed_ok", id=lid))
        await _show(call, *await render_card(ctx, listing))
        await moderation.tell_removed(notifier, ctx, listing)
    elif a in ("sold", "relist"):
        if not (Repo.can_admin_sell(listing) if a == "sold" else Repo.can_relist(listing)):
            raise RepoError("bad_status")
        await call.answer()
        await _show(call, ctx.t(f"admin.confirm_{a}", id=lid), confirm_kb(ctx, A(a + "!", id=lid), A("open", id=lid)))
    elif a == "sold!":
        listing = await repo.sold_by_admin(lid, ctx.user_id)
        await call.answer(ctx.t("admin.sold_ok", id=lid))
        await _show(call, *await render_card(ctx, listing))
        await moderation.tell_sold(notifier, ctx, listing)
    elif a == "relist!":
        listing = await repo.relist(lid, ctx.user_id)
        await call.answer(ctx.t("admin.relisted_ok" if listing["status"] == LS.APPROVED else "admin.restored_ok", id=lid))
        await _show(call, *await render_card(ctx, listing))
        await moderation.tell_relisted(notifier, ctx, listing)
    elif a == "undel":
        listing = await repo.restore(lid, ctx.user_id)
        await call.answer(ctx.t("admin.restored_ok", id=lid))
        await _show(call, *await render_card(ctx, listing))
        await moderation.tell_restored(notifier, ctx, listing)
    else:
        await call.answer(ctx.t("common.stale"), show_alert=True)


# ------------------------------------------------------------------ text inputs
@router.message(AdminForm.reason)
async def on_reason(message: Message, state: FSMContext, ctx: Ctx, notifier: Notifier) -> None:
    reason = clean_text(message.text)[:300]
    if len(reason) < 3:
        await message.answer(ctx.t("admin.ask_reason", id=(await state.get_data()).get("listing_id")))
        return
    lid = (await state.get_data())["listing_id"]
    await state.clear()
    try:
        listing = await ctx.repo.reject(lid, ctx.user_id, reason)
    except RepoError as e:
        await message.answer(ctx.t(f"admin.err.{e.code}" if e.code in _ERRS else "admin.err.bad_status"))
        return
    await message.answer(ctx.t("admin.rejected_ok", id=lid))
    await _send(message, await render_card(ctx, listing))
    await moderation.tell_rejected(notifier, ctx, listing, reason)


@router.message(AdminForm.find)
async def on_find(message: Message, state: FSMContext, ctx: Ctx) -> None:
    raw = (message.text or "").strip().lstrip("№#")
    listing = await ctx.repo.get_listing(int(raw)) if raw.isdigit() else None
    if not listing:
        await message.answer(ctx.t("admin.err.not_found"))
        return
    await state.clear()
    await _send(message, await render_card(ctx, listing))


# ------------------------------------------------------------------ «update your price» to every seller
ASK_PRICE_PAUSE = 0.05  # Telegram allows about 30 messages a second


@router.message(Command("askprice"))
async def cmd_askprice(message: Message, ctx: Ctx) -> None:
    """Shows how many sellers get the message; nothing is sent before «Send»."""
    sellers = await ctx.repo.live_listings_by_seller()
    if not sellers:
        await message.answer(ctx.t("admin.askprice.none"))
        return
    n_listings = sum(len(ids) for ids in sellers.values())
    await message.answer(
        ctx.t("admin.askprice.confirm", sellers=len(sellers), listings=n_listings)
        + "\n\n" + ctx.t("notify.update_price"),
        reply_markup=confirm_kb(ctx, A("askp!"), A("home")))


async def send_askprice(ctx: Ctx, notifier: Notifier) -> tuple[int, int]:
    """Each seller once, in their language, with a button to each of their listings. Returns (sent, failed)."""
    import asyncio

    from ..callbacks import MyCb
    sent = failed = 0
    for seller_id, ids in (await ctx.repo.live_listings_by_seller()).items():
        ok = await notifier.user(ctx, seller_id, lambda u: (
            u.t("notify.update_price"),
            kb(*[[btn(u.t("notify.update_price_btn", id=i), MyCb(action="open", id=i))] for i in ids]),
        ))
        sent, failed = sent + ok, failed + (not ok)
        await asyncio.sleep(ASK_PRICE_PAUSE)
    return sent, failed


# ------------------------------------------------------------------ «promote your listing» to sellers who paid nothing
@router.message(Command("promote"))
async def cmd_promote(message: Message, ctx: Ctx) -> None:
    """Shows how many sellers get the message; nothing is sent before «Send»."""
    sellers = await ctx.repo.unboosted_listings_by_seller()
    if not sellers:
        await message.answer(ctx.t("admin.promote.none"))
        return
    n_listings = sum(len(ids) for ids in sellers.values())
    await message.answer(
        ctx.t("admin.promote.confirm", sellers=len(sellers), listings=n_listings)
        + "\n\n" + ctx.t("notify.promote"),
        reply_markup=confirm_kb(ctx, A("promo!"), A("home")))


async def send_promote(ctx: Ctx, notifier: Notifier) -> tuple[int, int]:
    """Each seller once, in their language, with «Promote» for each listing of theirs not promoted.
    Returns (sent, failed)."""
    import asyncio

    sent = failed = 0
    for seller_id, ids in (await ctx.repo.unboosted_listings_by_seller()).items():
        ok = await notifier.user(ctx, seller_id, lambda u: (
            u.t("notify.promote"),
            kb(*[[btn(u.t("notify.promote_btn", id=i), BoostCb(a="menu", id=i))] for i in ids]),
        ))
        sent, failed = sent + ok, failed + (not ok)
        await asyncio.sleep(ASK_PRICE_PAUSE)
    return sent, failed


@router.message(Command("l"))
async def cmd_listing(message: Message, ctx: Ctx) -> None:
    """/l 12 — open listing №12 straight away."""
    parts = (message.text or "").split()
    listing = await ctx.repo.get_listing(int(parts[1])) if len(parts) > 1 and parts[1].isdigit() else None
    if not listing:
        await message.answer(ctx.t("admin.err.not_found"))
        return
    await _send(message, await render_card(ctx, listing))


__all__ = ["router", "fmt_date"]
