"""«Питание», stage 1 (a demand test) as the admins see it: each request, the funnel, the requests as CSV."""
from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta
from typing import Any

from aiogram.types import InlineKeyboardMarkup

from .. import nutrition as nutr
from ..money import fmt_money
from ..repo import TZ, today_local
from .callbacks import AdmCb
from .context import Ctx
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


def nutrition_lead_note(a: Ctx, lead: dict[str, Any], user: dict[str, Any] | None) -> tuple[str, InlineKeyboardMarkup]:
    """What an admin reads the moment a request comes, in the admin's language."""
    text = a.t("admin.n.nutr_lead", id=lead["id"], who=who_link(user, lead["user_id"]), name=esc(lead["name"]),
               phone=esc(lead["phone"]), program=program_name(a, lead["program"]), days=lead["days"],
               total=fmt_money(lead["total"]), per_day=fmt_money(lead["price_per_day"]),
               district=a.t(f"nutr.district.{lead['district']}"), time=a.t(f"nutr.time.{lead['delivery_time']}"),
               pay=a.t(f"nutr.pay.{lead['payment_pref']}"), allergies=esc(lead["allergies"]) or "—",
               source=a.t(f"admin.nutr.source.{lead['source']}"))
    return text, kb([btn(a.t("admin.btn.nutrition"), AdmCb(action="nut"))])


def _pct(part: int, whole: int) -> str:
    return f"{part * 100 / whole:.1f}%".replace(".", ",") if whole else "—"


async def render_nutrition(ctx: Ctx, extra: str) -> tuple[str, InlineKeyboardMarkup]:
    period, lang = parse_filter(extra)
    exclude = ctx.cfg.admin_ids  # the admins' own clicks are not demand
    f = await ctx.repo.nutrition_funnel(since_of(period), lang or None, exclude)
    leads = await ctx.repo.nutrition_leads(since_of(period), lang or None, exclude)
    steps, times = f["steps"], f["times"]
    opened, viewed, clicked, sent = (steps.get(e, 0) for e in nutr.FUNNEL)
    lines = [ctx.t("admin.nutr.title"), filter_line(ctx, period, lang), "",
             ctx.t("admin.nutr.funnel", opened=opened, viewed=viewed, viewed_pct=_pct(viewed, opened),
                   clicked=clicked, clicked_pct=_pct(clicked, viewed), sent=sent, sent_pct=_pct(sent, clicked),
                   leads=f["leads"], conversion=_pct(sent, opened), opened_times=times.get(nutr.E_OPENED, 0),
                   viewed_times=times.get(nutr.E_VIEWED, 0), clicked_times=times.get(nutr.E_CLICKED, 0))]
    if opened < MIN_VIEWS:
        lines.append(ctx.t("admin.nutr.few", n=MIN_VIEWS))
    lines += ["", ctx.t("admin.nutr.by_program")]
    for code in nutr.PROGRAMS:
        p = f["by_program"].get(code, {})
        lines.append(ctx.t("admin.nutr.program_row", name=program_name(ctx, code), viewed=p.get(nutr.E_VIEWED, 0),
                           clicked=p.get(nutr.E_CLICKED, 0), leads=f["leads_by_program"].get(code, 0)))
    if leads:
        pays = {k: sum(1 for x in leads if x["payment_pref"] == k) for k in nutr.PAYMENTS}
        days = {d: sum(1 for x in leads if x["days"] == d) for d in nutr.DAYS}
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
                           district=ctx.t(f"nutr.district.{x['district']}"), pay=ctx.t(f"nutr.pay.{x['payment_pref']}")))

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


CSV_COLUMNS = ("id", "created_at", "name", "phone", "program", "days", "price_per_day", "total", "district",
               "delivery_time", "payment_pref", "allergies", "variant", "lang", "source", "user_id")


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
        w.writerow([local if c == "created_at" else _cell(x[c]) if c in ("name", "allergies") else x[c]
                    for c in CSV_COLUMNS])
    name = f"nutrition-leads-{today_local().isoformat()}-{period}{('-' + lang) if lang else ''}.csv"
    return out.getvalue().encode("utf-8-sig"), name
