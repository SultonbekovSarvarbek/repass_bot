"""«Питание» in the bot: each order and what to do with it (the admins), what the person hears (paid, a freeze or a
change of hands confirmed), the funnel, who came, the orders and tomorrow's deliveries, the orders as CSV."""
from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta
from typing import Any

from aiogram.types import InlineKeyboardMarkup

from aiogram.types import InlineKeyboardButton

from .notify import Notifier

from .. import nutrition as nutr
from .. import payme_subscribe
from ..money import fmt_money
from ..payme import checkout_url, nutrition_desk
from ..payme_subscribe import SubscribeError
from ..repo import TZ, today_local
from .callbacks import AdmCb, NutrCb
from .context import Ctx
from .payments import bot_link
from .ui import app_btn, btn, esc, fmt_dt, kb, pager, pages_count

PERIODS = ("1", "7", "30", "all")  # today, 7 days, 30 days, everything
LANG_FILTERS = ("", "ru", "uz")
MIN_VIEWS = 100  # fewer people opened the section: the numbers are not worth a conclusion yet
LAST_LEADS = 5


def parse_filter(extra: str) -> tuple[str, str]:
    """``extra`` of the admin's button: «<period>.<lang>» (no «:», the callback's separator);
    anything else means 7 days, both languages."""
    period, _, lang = (extra or "").partition(".")
    return (period if period in PERIODS else "7"), (lang if lang in LANG_FILTERS else "")


def since_of(period: str) -> str | None:
    return None if period == "all" else (today_local() - timedelta(days=int(period) - 1)).isoformat()


def program_name(ctx: Ctx, code: str) -> str:
    return ctx.t(f"nutr.p.{code}.name") if code in nutr.PROGRAMS else code


def who_link(user: dict[str, Any] | None, user_id: int) -> str:
    user = user or {}
    who = f'<a href="tg://user?id={int(user_id)}">{esc(user.get("tg_name") or str(user_id))}</a>'
    return who + (f' @{esc(user["username"])}' if user.get("username") else "")


def fmt_day(d: date | str | None) -> str:
    if not d:
        return "—"
    return (date.fromisoformat(d) if isinstance(d, str) else d).strftime("%d.%m")


def order_title(i18n_t, order: dict[str, Any]) -> str:
    """The fiscal receipt's line (in Russian): «Подписка на питание «Спорт», 7 дн., №12»."""
    key = "nutr.receipt_trial" if nutr.is_trial(order) else "nutr.receipt"
    return i18n_t("ru", key, program=i18n_t("ru", f"nutr.p.{order['program']}.name"), days=order["days"],
                  id=order["id"])


async def order_state(ctx: Ctx, order: dict[str, Any]) -> dict[str, Any]:
    return nutr.order_state(order, await ctx.repo.nutrition_changes(order["id"]))


def _order_lines(a: Ctx, order: dict[str, Any], state: dict[str, Any] | None) -> dict[str, Any]:
    status = state["status"] if state else order["status"]
    dates = ""
    if state and state["start"]:
        dates = a.t("nutr.dates", start=fmt_day(state["start"]), end=fmt_day(state["end"]))
    elif order.get("start_date"):
        dates = a.t("nutr.from", start=fmt_day(order["start_date"]))
    return dict(id=order["id"], status=a.t(f"nutr.status.{status}"), name=esc(order["name"]), phone=esc(order["phone"]),
                program=program_name(a, order["program"]), days=order["days"], total=fmt_money(order["total"]),
                per_day=fmt_money(order["price_per_day"]), district=a.t(f"nutr.district.{order['district']}"),
                address=esc(order.get("address") or "—"), time=a.t(f"nutr.time.{order['delivery_time']}"),
                dates=dates or "—", pay=a.t(f"nutr.pay.{order['payment_pref']}"),
                allergies=esc(order["allergies"]) or "—", source=a.t(f"admin.nutr.source.{order['source']}"))


def order_note(a: Ctx, order: dict[str, Any], user: dict[str, Any] | None,
               state: dict[str, Any] | None = None) -> tuple[str, InlineKeyboardMarkup]:
    """An order as an admin reads it (the moment it comes, and from the list): who, where, from which day, the money,
    and what to do: take the money or arrange the instalments, or cancel it."""
    text = a.t("admin.n.nutr_order", who=who_link(user, order["user_id"]), **_order_lines(a, order, state))
    if nutr.is_trial(order):
        text += "\n" + a.t("admin.nutr.trial")
    status = state["status"] if state else order["status"]
    if state and state["freezes"]:
        text += "\n" + a.t("admin.nutr.freezes", list=", ".join(
            f"{fmt_day(f)}–{fmt_day(t)}" for f, t, _ in state["freezes"]))
    if order.get("lat") is not None:
        text += "\n" + a.t("admin.nutr.map", url=nutr.map_url(order["lat"], order["lng"]))
    if order.get("transferred"):
        text += "\n" + a.t("admin.nutr.transferred")
    text += renew_lines(a, order, state)
    rows = []
    if status == nutr.UNPAID:
        text += "\n\n" + a.t("admin.nutr.hint.unpaid" if a.cfg.nutrition_payme_enabled else "admin.nutr.hint.manual")
        rows.append([btn(a.t("admin.nutr.btn.paid"), AdmCb(action="nopay", id=order["id"]))])
    elif status == nutr.NASIYA:
        text += "\n\n" + a.t("admin.nutr.hint.nasiya")
        rows.append([btn(a.t("admin.nutr.btn.nasiya"), AdmCb(action="nopay", id=order["id"]))])
    if status in nutr.OPEN:
        rows.append([btn(a.t("admin.nutr.btn.cancel"), AdmCb(action="nocan", id=order["id"]))])
    if order.get("renew") and not order.get("renewed_to") and status in (nutr.ACTIVE, nutr.UNPAID):
        rows.append([btn(a.t("admin.nutr.btn.renew_off"), AdmCb(action="nren", id=order["id"]))])
    rows.append([btn(a.t("admin.nutr.orders_btn"), AdmCb(action="nords", extra="open"))])
    return text, kb(*rows)


# a lead of the demand test and an order are one row: the admins hear of it the same way
def nutrition_lead_note(a: Ctx, lead: dict[str, Any], user: dict[str, Any] | None) -> tuple[str, InlineKeyboardMarkup]:
    return order_note(a, lead, user)


def order_confirm_kb(a: Ctx, action: str, order_id: int) -> InlineKeyboardMarkup:
    return kb([btn(a.t("admin.nutr.btn.yes"), AdmCb(action=action + "!", id=order_id)),
               btn(a.t("admin.back"), AdmCb(action="no", id=order_id))])


def _open_order_kb(a: Ctx, order_id: int) -> InlineKeyboardMarkup | None:
    return kb([app_btn(a, a.t("nutr.open_order"), f"norder={order_id}")]) if a.cfg.webapp_url else None


async def announce_order_paid(notifier: Notifier, ctx: Ctx, order: dict[str, Any]) -> None:
    """Paid (Payme), or the operator took the money or arranged the instalments: the person reads the days,
    the admins hear."""
    state = await order_state(ctx, order)
    v = dict(id=order["id"], program=program_name(ctx, order["program"]), days=order["days"],
             start=fmt_day(state["start"]), end=fmt_day(state["end"]), total=fmt_money(order["total"]))
    key = "nutr.n.renewed" if order.get("renew_of") else "nutr.n.paid_trial" if nutr.is_trial(order) else "nutr.n.paid"

    def paid_text(u: Ctx) -> str:
        text = u.t(key, **{**v, "program": program_name(u, order["program"]), "time": u.t(f"nutr.time.{order['delivery_time']}")})
        if order.get("renew"):  # what comes next, and that it may be turned off
            nxt = renewal_price(order)
            text += "\n\n" + u.t("nutr.n.renew_next", end=fmt_day(state["end"]), days=nutr.RENEW_DAYS,
                                  total=fmt_money(nxt["total"]))
        return text
    await notifier.user(ctx, order["user_id"], lambda u: (paid_text(u), _open_order_kb(u, order["id"])))
    await notifier.admins(ctx, lambda a: (a.t("admin.n.nutr_paid", **{**v, "program": program_name(a, order["program"]),
                                                                       "total": fmt_money(order["total"]),
                                                                       "pay": a.t(f"nutr.pay.{order['payment_pref']}")}),
                                          kb([btn(a.t("admin.nutr.btn.open"), AdmCb(action="no", id=order["id"]))])))


async def announce_order_refunded(notifier: Notifier, ctx: Ctx, order: dict[str, Any]) -> None:
    await notifier.admins(ctx, lambda a: (a.t("admin.n.nutr_refunded", id=order["id"], total=fmt_money(order["total"])),
                                          kb([btn(a.t("admin.nutr.btn.open"), AdmCb(action="no", id=order["id"]))])))
    await notifier.user(ctx, order["user_id"], lambda u: (u.t("nutr.n.refunded", id=order["id"]), None))


def change_text(a: Ctx, change: dict[str, Any]) -> str:
    p = change["payload"]
    if change["kind"] == "freeze":
        start = date.fromisoformat(p["from"])
        return a.t("nutr.change.freeze", start=fmt_day(start), end=fmt_day(start + timedelta(days=p["days"] - 1)),
                   days=p["days"])
    text = a.t("nutr.change.transfer", name=esc(p["name"]), phone=esc(p["phone"]),
               district=a.t(f"nutr.district.{p['district']}"), address=esc(p["address"] or "—"))
    if p.get("lat") is not None:
        text += " · " + a.t("admin.nutr.map", url=nutr.map_url(p["lat"], p["lng"]))
    return text


def change_note(a: Ctx, change: dict[str, Any], order: dict[str, Any],
                user: dict[str, Any] | None) -> tuple[str, InlineKeyboardMarkup]:
    """A freeze or a change of hands asked for: an admin confirms it or refuses it."""
    text = a.t("admin.n.nutr_change", id=order["id"], who=who_link(user, order["user_id"]),
               program=program_name(a, order["program"]), name=esc(order["name"]), phone=esc(order["phone"]),
               change=change_text(a, change))
    return text, kb([btn(a.t("admin.nutr.btn.approve"), AdmCb(action="nch", id=change["id"], extra="ok")),
                     btn(a.t("admin.nutr.btn.reject"), AdmCb(action="nch", id=change["id"], extra="no"))],
                    [btn(a.t("admin.nutr.btn.open"), AdmCb(action="no", id=order["id"]))])


async def announce_change_decided(notifier: Notifier, ctx: Ctx, change: dict[str, Any], order: dict[str, Any]) -> None:
    ok = change["status"] == "approved"
    state = await order_state(ctx, order)
    await notifier.user(ctx, change["user_id"], lambda u: (
        u.t("nutr.n.change_ok" if ok else "nutr.n.change_no", id=order["id"], change=change_text(u, change),
            end=fmt_day(state["end"])), _open_order_kb(u, order["id"])))


ORDERS_PAGE = 10
ORDER_LISTS = {"open": (nutr.UNPAID, nutr.NASIYA), "active": (nutr.ACTIVE,),
               "closed": (nutr.CANCELLED, nutr.REFUNDED)}


async def render_orders(ctx: Ctx, which: str, page: int) -> tuple[str, InlineKeyboardMarkup]:
    """The orders for the admins: waiting for the money, on (paid), closed. Each opens as its card."""
    which = which if which in ORDER_LISTS else "open"
    rows, total = await ctx.repo.nutrition_orders(ORDER_LISTS[which], ORDERS_PAGE, page * ORDERS_PAGE)
    lines = [ctx.t("admin.nutr.orders_title", which=ctx.t(f"admin.nutr.orders.{which}"), n=total), ""]
    buttons = []
    for o in rows:
        state = await order_state(ctx, o)
        lines.append(ctx.t("admin.nutr.order_row", id=o["id"], status=ctx.t(f"nutr.status.{state['status']}"),
                           name=esc(o["name"]), phone=esc(o["phone"]), program=program_name(ctx, o["program"]),
                           days=o["days"], total=fmt_money(o["total"]),
                           dates=ctx.t("nutr.dates", start=fmt_day(state["start"]), end=fmt_day(state["end"]))
                           if state["start"] else "—"))
        buttons.append(btn(f"№{o['id']}", AdmCb(action="no", id=o["id"])))
    if not rows:
        lines.append(ctx.t("admin.empty"))

    def mark(label: str, on: bool) -> str:
        return ("• " + label + " •") if on else label
    return "\n".join(lines), kb(
        *[buttons[i:i + 5] for i in range(0, len(buttons), 5)],
        pager(ctx, page, pages_count(total, ORDERS_PAGE), lambda p: AdmCb(action="nords", page=p, extra=which)),
        [btn(mark(ctx.t(f"admin.nutr.orders.{w}"), w == which), AdmCb(action="nords", extra=w)) for w in ORDER_LISTS],
        [btn(ctx.t("admin.nutr.tomorrow_btn"), AdmCb(action="ntmr"))],
        [btn(ctx.t("admin.back"), AdmCb(action="nut")), btn(ctx.t("admin.btn.home"), AdmCb(action="home"))],
    )


async def tomorrow_deliveries(ctx: Ctx, day: date) -> list[dict[str, Any]]:
    """The paid orders that get their food on ``day``."""
    out, offset = [], 0
    while True:
        rows, total = await ctx.repo.nutrition_orders((nutr.ACTIVE,), 200, offset)
        for o in rows:
            if not o["start_date"]:
                continue
            dates = nutr.schedule(date.fromisoformat(o["start_date"]), o["days"],
                                  nutr.freezes_of(await ctx.repo.nutrition_changes(o["id"])))
            if day in dates:
                out.append({**o, "day_no": dates.index(day) + 1})
        offset += len(rows)
        if not rows or offset >= total:
            return out


async def render_tomorrow(ctx: Ctx) -> tuple[str, InlineKeyboardMarkup]:
    """Who gets food tomorrow: for the kitchen and the couriers, by delivery time."""
    day = nutr.local_now().date() + timedelta(days=1)
    rows = await tomorrow_deliveries(ctx, day)
    lines = [ctx.t("admin.nutr.tomorrow_title", day=fmt_day(day), n=len(rows)), ""]
    for time in nutr.DELIVERY:
        part = [o for o in rows if o["delivery_time"] == time]
        if not part:
            continue
        lines.append(f"<b>{ctx.t(f'nutr.time.{time}')}</b>")
        for o in part:
            lines.append(ctx.t("admin.nutr.delivery_row", id=o["id"], program=program_name(ctx, o["program"]),
                               day_no=o["day_no"], days=o["days"], name=esc(o["name"]), phone=esc(o["phone"]),
                               district=ctx.t(f"nutr.district.{o['district']}"), address=esc(o["address"] or "—"),
                               allergies=(" ⚠️ " + esc(o["allergies"])) if o["allergies"] else ""))
            if o.get("lat") is not None:
                lines.append("   " + ctx.t("admin.nutr.map", url=nutr.map_url(o["lat"], o["lng"])))
        lines.append("")
    if not rows:
        lines.append(ctx.t("admin.empty"))
    return "\n".join(lines).rstrip(), kb([btn(ctx.t("admin.back"), AdmCb(action="nords", extra="active"))])


def _pct(part: int, whole: int) -> str:
    return f"{part * 100 / whole:.1f}%".replace(".", ",") if whole else "—"


async def render_nutrition(ctx: Ctx, extra: str) -> tuple[str, InlineKeyboardMarkup]:
    period, lang = parse_filter(extra)
    exclude = ctx.cfg.admin_ids  # the admins' own clicks are not demand
    f = await ctx.repo.nutrition_funnel(since_of(period), lang or None, exclude)
    leads = await ctx.repo.nutrition_leads(since_of(period), lang or None, exclude)
    steps, times = f["steps"], f["times"]
    opened, viewed, clicked, sent, paid = (steps.get(e, 0) for e in nutr.FUNNEL)
    lines = [ctx.t("admin.nutr.title"), filter_line(ctx, period, lang), "",
             ctx.t("admin.nutr.funnel", opened=opened, viewed=viewed, viewed_pct=_pct(viewed, opened),
                   clicked=clicked, clicked_pct=_pct(clicked, viewed), sent=sent, sent_pct=_pct(sent, clicked),
                   leads=f["leads"], conversion=_pct(sent, opened), opened_times=times.get(nutr.E_OPENED, 0),
                   viewed_times=times.get(nutr.E_VIEWED, 0), clicked_times=times.get(nutr.E_CLICKED, 0),
                   paid=paid, paid_pct=_pct(paid, sent))]
    if opened < MIN_VIEWS:
        lines.append(ctx.t("admin.nutr.few", n=MIN_VIEWS))
    lines += ["", ctx.t("admin.nutr.by_program")]
    for code in nutr.PROGRAMS:
        p = f["by_program"].get(code, {})
        lines.append(ctx.t("admin.nutr.program_row", name=program_name(ctx, code), viewed=p.get(nutr.E_VIEWED, 0),
                           clicked=p.get(nutr.E_CLICKED, 0), leads=f["leads_by_program"].get(code, 0)))
    if leads:
        pays = {k: sum(1 for x in leads if x["payment_pref"] == k) for k in nutr.PAYMENTS}
        days = {d: sum(1 for x in leads if x["days"] == d) for d in sorted({*nutr.DAYS, *(x["days"] for x in leads)})}
        lines += ["", ctx.t("admin.nutr.prefs",
                            pays=", ".join(f"{ctx.t(f'nutr.pay.{k}')} — {n}" for k, n in pays.items()),
                            days=", ".join(ctx.t("admin.nutr.days_n", days=d, n=n) for d, n in days.items()))]
    if ctx.cfg.nutrition_ab or "b" in f["by_variant"]:
        lines += ["", ctx.t("admin.nutr.ab_title", pct=nutr.AB_DISCOUNT)]
        for v in nutr.VARIANTS:
            row = f["by_variant"].get(v, {})
            o, s = row.get(nutr.E_OPENED, 0), row.get(nutr.E_LEAD, 0)
            lines.append(ctx.t(f"admin.nutr.ab_{v}", opened=o, sent=s, conversion=_pct(s, o)))
    lines += ["", ctx.t("admin.nutr.last", n=LAST_LEADS) if leads else ctx.t("admin.nutr.no_leads")]
    for x in leads[:LAST_LEADS]:
        lines.append(ctx.t("admin.nutr.lead_row", id=x["id"], when=fmt_dt(x["created_at"]), name=esc(x["name"]),
                           phone=esc(x["phone"]), program=program_name(ctx, x["program"]), days=x["days"],
                           district=ctx.t(f"nutr.district.{x['district']}"), pay=ctx.t(f"nutr.pay.{x['payment_pref']}"),
                           status=ctx.t(f"nutr.status.{x['status']}")))

    def mark(label: str, on: bool) -> str:
        return ("• " + label + " •") if on else label
    rows = [
        [btn(mark(ctx.t(f"admin.nutr.period.{p}"), p == period), AdmCb(action="nut", extra=f"{p}.{lang}")) for p in PERIODS],
        [btn(mark(ctx.t(f"admin.nutr.lang.{lg or 'all'}"), lg == lang), AdmCb(action="nut", extra=f"{period}.{lg}"))
         for lg in LANG_FILTERS],
    ]
    _, people = await ctx.repo.nutrition_people(since_of(period), lang or None, exclude, limit=1)
    if people:
        rows.append([btn(ctx.t("admin.nutr.people_btn", n=people), AdmCb(action="nutppl", extra=f"{period}.{lang}"))])
    rows.append([btn(ctx.t("admin.nutr.orders_btn"), AdmCb(action="nords", extra="open")),
                 btn(ctx.t("admin.nutr.tomorrow_btn"), AdmCb(action="ntmr"))])
    if leads:
        rows.append([btn(ctx.t("admin.nutr.csv", n=len(leads)), AdmCb(action="nutcsv", extra=f"{period}.{lang}"))])
    if ctx.cfg.webapp_url:  # the same numbers as blocks: tiles, the funnel's bars, tables
        rows.append([app_btn(ctx, ctx.t("admin.nutr.open_app"), "nstats=1")])
    rows.append([btn(ctx.t("admin.btn.home"), AdmCb(action="home"))])
    return "\n".join(lines), kb(*rows)


def filter_line(ctx: Ctx, period: str, lang: str) -> str:
    return ctx.t("admin.nutr.filter", period=ctx.t(f"admin.nutr.period.{period}"), lang=ctx.t(f"admin.nutr.lang.{lang or 'all'}"))


PEOPLE_PAGE = 10


async def render_people(ctx: Ctx, extra: str, page: int) -> tuple[str, InlineKeyboardMarkup]:
    """Who came to the section, one by one: the opens, the programs looked at (which), «Order» taps, requests."""
    period, lang = parse_filter(extra)
    rows, total = await ctx.repo.nutrition_people(since_of(period), lang or None, ctx.cfg.admin_ids,
                                                  PEOPLE_PAGE, page * PEOPLE_PAGE)
    lines = [ctx.t("admin.nutr.people_title", n=total, filter=filter_line(ctx, period, lang)), ""]
    for i, r in enumerate(rows, start=page * PEOPLE_PAGE + 1):
        programs = [program_name(ctx, c) for c in (r["programs"] or "").split(",") if c]
        lines.append(ctx.t("admin.nutr.person", i=i, who=who_link(r, r["user_id"]), opened=r["opened"], viewed=r["viewed"],
                           programs=f" ({', '.join(programs)})" if programs else "", clicked=r["clicked"],
                           leads=r["leads"], last=fmt_dt(r["last_at"])))
        lines.append("")
    if not rows:
        lines.append(ctx.t("admin.empty"))
    f = f"{period}.{lang}"
    return "\n".join(lines).rstrip(), kb(
        pager(ctx, page, pages_count(total, PEOPLE_PAGE), lambda p: AdmCb(action="nutppl", page=p, extra=f)),
        [btn(ctx.t("admin.back"), AdmCb(action="nut", extra=f)), btn(ctx.t("admin.btn.home"), AdmCb(action="home"))],
    )


CSV_COLUMNS = ("id", "created_at", "status", "name", "phone", "program", "days", "price_per_day", "total", "district",
               "address", "lat", "lng", "delivery_time", "start_date", "payment_pref", "paid_at", "allergies", "variant", "lang",
               "source", "user_id")


def _cell(text: str) -> str:
    """Typed by the person: never a formula when the file is opened in Excel."""
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


async def leads_csv(ctx: Ctx, extra: str) -> tuple[bytes, str]:
    """The requests of the filter as a CSV file Excel opens (UTF-8 with a BOM, «;» between columns)."""
    period, lang = parse_filter(extra)
    leads = await ctx.repo.nutrition_leads(since_of(period), lang or None, ctx.cfg.admin_ids)
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(CSV_COLUMNS)
    for x in leads:
        local = datetime.fromisoformat(x["created_at"]).astimezone(TZ).strftime("%Y-%m-%d %H:%M")
        w.writerow([local if c == "created_at" else _cell(x[c]) if c in ("name", "allergies", "address") else x[c]
                    for c in CSV_COLUMNS])
    name = f"nutrition-leads-{today_local().isoformat()}-{period}{('-' + lang) if lang else ''}.csv"
    return out.getvalue().encode("utf-8-sig"), name


async def announce_trial_followups(notifier: Notifier, ctx: Ctx) -> int:
    """The evening after a trial set's day: the person is asked how it was, with a button to the programs.
    Once an order; a trial whose day is still ahead waits (a freeze is not possible on it)."""
    told, today = 0, nutr.local_now().date()
    for order in await ctx.repo.nutrition_trials_to_follow():
        state = await order_state(ctx, order)
        if state["end"] is None or state["end"] > today:
            continue
        await ctx.repo.nutrition_followed(order["id"])
        program = order["program"]
        await notifier.user(ctx, order["user_id"], lambda u: (
            u.t("nutr.n.trial_followup", program=program_name(u, program)),
            kb([app_btn(u, u.t("nutr.n.trial_followup_btn"), "nutrition=1")]) if u.cfg.webapp_url else None))
        told += 1
    return told


# ------------------------------------------------------------------ auto-renewal
def renewal_price(order: dict[str, Any]) -> dict[str, int]:
    """What the next period costs: RENEW_DAYS of the order's program, at its price group's price."""
    return nutr.price(nutr.PROGRAMS[order["program"]], nutr.RENEW_DAYS, order.get("variant") or "a")


def renew_lines(a: Ctx, order: dict[str, Any], state: dict[str, Any] | None) -> str:
    """For the admins: where the order stands in a subscription."""
    text = ""
    if order.get("renew_of"):
        text += "\n" + a.t("admin.nutr.renew_of", id=order["renew_of"])
    if order.get("renewed_to"):
        text += "\n" + a.t("admin.nutr.renewed_to", id=order["renewed_to"])
    elif order.get("renew") and state and state["status"] == nutr.ACTIVE and state["end"]:
        text += "\n" + a.t("admin.nutr.renew_on", date=fmt_day(state["end"]), days=nutr.RENEW_DAYS,
                           total=fmt_money(renewal_price(order)["total"]))
    elif order.get("renew_off_at"):
        who = a.t("admin.nutr.renew_by_admin") if order.get("renew_off_by") != order["user_id"] else a.t("admin.nutr.renew_by_person")
        text += "\n" + a.t("admin.nutr.renew_off", date=fmt_dt(order["renew_off_at"]), who=who)
    return text


def _renew_kb(u: Ctx, order_id: int, pay_url: str | None = None) -> InlineKeyboardMarkup:
    rows = []
    if pay_url:
        rows.append([InlineKeyboardButton(text=u.t("nutr.n.renew_pay_btn"), url=pay_url)])
    rows.append([btn(u.t("nutr.n.renew_off_btn"), NutrCb(a="off", id=order_id))])
    if u.cfg.webapp_url:
        rows.append([app_btn(u, u.t("nutr.open_order"), f"norder={order_id}")])
    return kb(*rows)


async def _pay_link(notifier: Notifier, ctx: Ctx, order: dict[str, Any], lang: str) -> str | None:
    if not ctx.cfg.nutrition_payme_enabled:
        return None
    return checkout_url(ctx.cfg, order["id"], order["total"], lang, await bot_link(notifier.bot),
                        desk=nutrition_desk(ctx.cfg))


async def _renewal(ctx: Ctx, order: dict[str, Any], state: dict[str, Any]) -> dict[str, Any] | None:
    pr = renewal_price(order)
    return await ctx.repo.nutrition_renewal(order, nutr.RENEW_DAYS, pr["per_day"], pr["total"], nutr.renewal_start(state))


async def _card(ctx: Ctx, user_id: int) -> dict[str, Any] | None:
    return await ctx.repo.nutrition_card(user_id) if ctx.cfg.nutrition_cards_enabled else None


async def _send_link(notifier: Notifier, ctx: Ctx, renewal: dict[str, Any], key: str, **extra: Any) -> None:
    """The next period waits for its money: the person gets Payme's link (and may say no)."""
    row = await ctx.repo.get_user(renewal["user_id"])
    url = await _pay_link(notifier, ctx, renewal, (row or {}).get("lang") or "ru")
    await notifier.user(ctx, renewal["user_id"], lambda u: (
        u.t(key, id=renewal["id"], program=program_name(u, renewal["program"]), days=renewal["days"],
            total=fmt_money(renewal["total"]), start=fmt_day(renewal["start_date"]), **extra),
        _renew_kb(u, renewal["id"], url)))


async def announce_renew_reminders(notifier: Notifier, ctx: Ctx) -> int:
    """On an order's last day, at REMIND_AT: «tonight it renews for N сум — turn it off?». Without a saved card
    the next order is made now and its link sent, so a payment before the cut-off keeps the delivery going."""
    now = nutr.local_now()
    told, today = 0, now.date()
    if (now.hour, now.minute) < nutr.REMIND_AT:
        return 0
    for order in await ctx.repo.nutrition_renewing():
        if order["reminded_at"]:
            continue
        state = await order_state(ctx, order)
        if state["end"] != today or not state["renew"] or nutr.renew_closed(state["end"]):
            continue
        await ctx.repo.nutrition_reminded(order["id"])
        card = await _card(ctx, order["user_id"])
        if card:
            pr = renewal_price(order)
            await notifier.user(ctx, order["user_id"], lambda u: (
                u.t("nutr.n.renew_soon", program=program_name(u, order["program"]), days=nutr.RENEW_DAYS,
                    total=fmt_money(pr["total"]), card=card["number"][-4:], start=fmt_day(nutr.renewal_start(state))),
                _renew_kb(u, order["id"])))
        else:
            renewal = await _renewal(ctx, order, state)
            if renewal is None:
                continue
            await _send_link(notifier, ctx, renewal, "nutr.n.renew_link")
        told += 1
    return told


async def run_renewals(notifier: Notifier, ctx: Ctx) -> int:
    """At RENEW_AT of an order's last day: the next one is made and the saved card charged; the delivery goes
    on the next morning. A refused card, or none: the person gets the link to pay, the admins hear."""
    done, today = 0, nutr.local_now().date()
    for order in await ctx.repo.nutrition_renewing():
        state = await order_state(ctx, order)
        if state["end"] != today or not state["renew"] or not nutr.renew_closed(state["end"]):
            continue  # not its last day, or before the cut-off: it may still be turned off
        renewal = await _renewal(ctx, order, state)
        if renewal is None:
            continue
        done += 1
        card = await _card(ctx, order["user_id"])
        if not card:
            await _send_link(notifier, ctx, renewal, "nutr.n.renew_link")
            continue
        try:
            rid = await payme_subscribe.client(ctx.cfg).charge(renewal["id"], renewal["total"],
                                                              order_title(ctx.i18n.t, renewal), card["token"])
        except SubscribeError as e:
            await _send_link(notifier, ctx, renewal, "nutr.n.renew_failed", card=card["number"][-4:], why=esc(e.message))
            await notifier.admins(ctx, lambda a: (
                a.t("admin.n.nutr_renew_failed", id=renewal["id"], of=order["id"], total=fmt_money(renewal["total"]),
                    why=esc(e.message)),
                kb([btn(a.t("admin.nutr.btn.open"), AdmCb(action="no", id=renewal["id"]))])))
            continue
        paid = await ctx.repo.nutrition_pay(renewal["id"], f"subscribe:{rid}", nutr.earliest_day())
        if paid:  # (else Payme's own call to the desk has marked it paid and announced it)
            await announce_order_paid(notifier, ctx, paid)
    return done


async def renew_off(notifier: Notifier, ctx: Ctx, order: dict[str, Any], by: int) -> dict[str, Any] | None:
    """Auto-renewal turned off, by the person or an admin: the days paid for go on to their end; a next order
    still waiting for its money is cancelled; the saved card is forgotten once nothing renews. None: nothing
    was renewing."""
    repo = ctx.repo
    changed = await repo.nutrition_set_renew(order["id"], False, by) if order["renew"] else None
    nxt = await repo.nutrition_order(order["renewed_to"]) if order.get("renewed_to") else None
    if nxt and nxt["status"] == nutr.UNPAID:  # made with a link, not paid: not wanted after all
        await repo.nutrition_cancel(nxt["id"])
        await repo.nutrition_set_renew(nxt["id"], False, by)
        changed = changed or nxt
    if changed is None:
        return None
    if not await repo.nutrition_renews_any(order["user_id"]):
        card = await repo.drop_nutrition_card(order["user_id"])
        if card and ctx.cfg.nutrition_cards_enabled:
            await payme_subscribe.client(ctx.cfg).remove_card(card["token"])
    return await repo.nutrition_order(order["id"])


async def renew_on(ctx: Ctx, order: dict[str, Any]) -> dict[str, Any] | None:
    """Auto-renewal turned on again (by the person, until the cut-off of the last day)."""
    state = await order_state(ctx, order)
    if not state["can_renew"]:
        return None
    return await ctx.repo.nutrition_set_renew(order["id"], True)


async def announce_renew_off(notifier: Notifier, ctx: Ctx, order: dict[str, Any], by_admin: bool) -> None:
    state = await order_state(ctx, order)
    end = fmt_day(state["end"]) if state["end"] else "—"
    await notifier.user(ctx, order["user_id"], lambda u: (
        u.t("nutr.n.renew_off_admin" if by_admin else "nutr.n.renew_off", id=order["id"], end=end), None))
    if not by_admin:
        await notifier.admins(ctx, lambda a: (a.t("admin.n.nutr_renew_off", id=order["id"], end=end),
                                              kb([btn(a.t("admin.nutr.btn.open"), AdmCb(action="no", id=order["id"]))])))


async def latest(ctx: Ctx, order: dict[str, Any]) -> dict[str, Any]:
    """The paid order a subscription stands at now: this one, or the one that renewed it (and so on); a next one
    still waiting for its money is not it (``renew_off`` cancels that one)."""
    seen = 0
    while order.get("renewed_to") and seen < 1000:
        nxt = await ctx.repo.nutrition_order(order["renewed_to"])
        if not nxt or nxt["status"] != nutr.ACTIVE:
            break
        order, seen = nxt, seen + 1
    return order
