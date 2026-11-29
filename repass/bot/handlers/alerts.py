"""«Notifications»: a buyer picks a club, a city and a top price; the bot writes when such a listing is published."""
from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from ...clubs import CLUBS
from ...i18n import CITIES
from ...money import fmt_money
from ...repo import Repo, RepoError
from ...validators import ValidationError, parse_price
from ..alerts import ALERT_CITIES, PRICE_PRESETS, alert_label
from ..callbacks import AlertCb, CatCb
from ..context import Ctx
from ..middlewares import Btn
from ..ui import btn, esc, kb
from .catalog import _edit

router = Router(name="alerts")
ANY = "any"  # in AlertCb.value: any club or any city. A value is «club», «club.city» or «club.city-price»


class AlertForm(StatesGroup):
    price = State()  # the buyer may type the top price instead of pressing a button


async def render_menu(ctx: Ctx, note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    alerts = await ctx.repo.user_alerts(ctx.user_id)
    text = (note + "\n\n" if note else "") + ctx.t("alert.title") + "\n\n"
    if alerts:
        text += ctx.t("alert.list") + "\n" + "\n".join(ctx.t("alert.item", alert=esc(alert_label(ctx, a))) for a in alerts)
    else:
        text += ctx.t("alert.intro")
    rows = [[btn(ctx.t("alert.del_btn", alert=alert_label(ctx, a)), AlertCb(action="del", value=str(a["id"])))]
            for a in alerts]
    if len(alerts) < Repo.ALERTS_MAX:
        rows.append([btn(ctx.t("alert.add_btn"), AlertCb(action="new"))])
    rows.append([btn(ctx.t("alert.to_catalog"), CatCb(page=0, city=""))])
    return text, kb(*rows)


def render_clubs(ctx: Ctx) -> tuple[str, InlineKeyboardMarkup]:
    return ctx.t("alert.ask_club"), kb(
        [btn(ctx.t("alert.any_club"), AlertCb(action="club", value=ANY))],
        *[[btn(name, AlertCb(action="club", value=code))] for code, name in CLUBS.items()],
        [btn(ctx.t("common.back"), AlertCb(action="menu"))])


def render_cities(ctx: Ctx, club: str) -> tuple[str, InlineKeyboardMarkup]:
    # only the cities offered today; an old one is reached from the catalog filtered by it
    pack = lambda city: AlertCb(action="city", value=f"{club or ANY}.{city}")  # noqa: E731
    items = [btn(ctx.i18n.city(ctx.lang, c), pack(c)) for c in CITIES]
    rows = [items[i:i + 2] for i in range(0, len(items), 2)]
    return ctx.t("alert.ask_city"), kb([btn(ctx.t("alert.any_city"), pack(ANY))], *rows,
                                       [btn(ctx.t("common.back"), AlertCb(action="new"))])


def render_prices(ctx: Ctx, club: str, city: str) -> tuple[str, InlineKeyboardMarkup]:
    pack = lambda amount: AlertCb(action="price", value=f"{club or ANY}.{city or ANY}-{amount}")  # noqa: E731
    items = [btn(ctx.t("alert.price_btn", price=fmt_money(p)), pack(p)) for p in PRICE_PRESETS]
    what = alert_label(ctx, {"club": club, "city": city, "max_price": None}).rsplit(" · ", 1)[0]  # «1Fit · Ташкент»
    return ctx.t("alert.ask_price", what=esc(what)), kb(
        items[:2], items[2:], [btn(ctx.t("alert.any_price_btn"), pack(0))],
        [btn(ctx.t("common.back"), AlertCb(action="club", value=club or ANY))])


def _club(value: str) -> str | None:
    """'' for any club, the key of a known club, None for anything else (an old or forged button)."""
    if value == ANY:
        return ""
    return value if value in CLUBS else None


def _where(value: str) -> tuple[str, str] | None:
    """«club.city» of a button -> (club, city), '' for any; None if either is unknown."""
    club, _, city = value.partition(".")
    if _club(club) is None or not (city == ANY or city in ALERT_CITIES):
        return None
    return _club(club), "" if city == ANY else city


async def _save(ctx: Ctx, club: str, city: str, max_price: int | None) -> tuple[str, InlineKeyboardMarkup]:
    try:
        await ctx.repo.save_alert(ctx.user_id, city, max_price, club)
    except RepoError:
        return await render_menu(ctx, ctx.t("alert.limit", max=Repo.ALERTS_MAX))
    saved = {"club": club, "city": city, "max_price": max_price}
    return await render_menu(ctx, ctx.t("alert.saved", alert=esc(alert_label(ctx, saved))))


@router.message(Btn("menu.alerts"))
@router.message(Command("alerts"))
async def menu_alerts(message: Message, state: FSMContext, ctx: Ctx) -> None:
    await state.clear()
    text, markup = await render_menu(ctx)
    await message.answer(text, reply_markup=markup)


@router.callback_query(AlertCb.filter())
async def on_alert(call: CallbackQuery, callback_data: AlertCb, state: FSMContext, ctx: Ctx) -> None:
    action, value = callback_data.action, callback_data.value
    await state.clear()
    where = _where(value.partition("-")[0])
    if action == "new" and where is None:  # from the menu: the club first
        await call.answer()
        await _edit(call, *render_clubs(ctx))
    elif action == "club" and _club(value) is not None:
        await call.answer()
        await _edit(call, *render_cities(ctx, _club(value)))
    elif action in ("new", "city") and where is not None:  # «new» with a filter: from the catalog
        await state.set_state(AlertForm.price)
        await state.update_data(alert_club=where[0], alert_city=where[1])
        await call.answer()
        await _edit(call, *render_prices(ctx, *where))
    elif action == "price":
        amount = value.partition("-")[2]
        if where is None or not amount.isdigit():
            await call.answer(ctx.t("common.stale"), show_alert=True)
            return
        await call.answer()
        await _edit(call, *await _save(ctx, *where, int(amount) or None))
    elif action == "del" and value.isdigit():
        await ctx.repo.delete_alert(int(value), ctx.user_id)
        await call.answer(ctx.t("alert.deleted"))
        await _edit(call, *await render_menu(ctx))
    else:  # «menu», or a button this version no longer knows
        await call.answer()
        await _edit(call, *await render_menu(ctx))


# Only a message with digits is a price: a menu button pressed on this step still opens its section.
@router.message(AlertForm.price, lambda message: any(ch.isdigit() for ch in message.text or ""))
async def on_price_text(message: Message, state: FSMContext, ctx: Ctx) -> None:
    data = await state.get_data()
    try:
        price = parse_price(message.text)
    except ValidationError as e:
        await message.answer(ctx.t(f"err.{e.code}"))
        return
    await state.clear()
    text, markup = await _save(ctx, data.get("alert_club") or "", data.get("alert_city") or "", price)
    await message.answer(text, reply_markup=markup)
