"""«Sell a membership» wizard. Also used to edit an existing listing (re-moderation)."""
from __future__ import annotations

import asyncio
from datetime import date

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from ...clubs import CLUBS, FIT, club_name, is_fit
from ...i18n import CITIES
from ... import ocr
from ...money import add_fee, advised_own, fee_inside, fmt_money
from ...ocr import MAX_SCREENSHOTS
from ...price_watch import PriceWatcher
from ...repo import LK, LS, Repo, RepoError, today_local
from ...usage import card_end, installment_months, with_bonus
from ...validators import (
    DESC_MAX,
    TARIFF_PLANS,
    ValidationError,
    check_plan_end,
    check_plan_span,
    normalize_phone,
    parse_description,
    parse_end_date,
    parse_bonus_days,
    parse_freeze_days,
    parse_name,
    parse_price,
    parse_promo_code,
    parse_start_date,
    parse_tariff,
)
from ..callbacks import AdmCb, MyCb, SellCb
from ..context import Ctx
from ..middlewares import Btn
from ..notify import Notifier
from ..payments import announce_awaiting, send_fee_invoice
from ..ui import (
    advice_text,
    btn,
    contacts_block,
    esc,
    fmt_day,
    kb,
    left_text,
    legal_links,
    listing_public,
    main_menu,
    phone_kb,
    price_advice,
    status_label,
)

router = Router(name="sell")


class SellForm(StatesGroup):
    kind = State()
    club = State()
    city = State()
    tariff = State()
    date = State()
    start = State()
    freeze = State()
    freeze_days = State()
    bonus = State()
    code = State()
    price = State()
    desc = State()
    photo = State()
    name = State()
    phone = State()
    preview = State()
    choose = State()


STEPS = ["kind", "club", "city", "tariff", "date", "start", "freeze", "freeze_days", "bonus", "code", "price", "desc", "photo",
         "name", "phone"]
MEMBERSHIP_ONLY = ("club", "start", "freeze", "freeze_days", "bonus")
FIT_ONLY = ("bonus",)  # 1Fit's bonus days
PROMO_ONLY = ("tariff", "code")  # a membership has no tariff: «12 months» misled buyers
STATE_OF = {s: getattr(SellForm, s) for s in STEPS}
# Steps shown as «Step n/total»; the phone belongs to the step before it.
NUMBERED = {
    LK.MEMBERSHIP: ["club", "city", "date", "freeze", "price", "desc", "photo", "name"],
    LK.PROMO: ["city", "tariff", "date", "code", "price", "desc", "photo", "name"],
}
FIELDS = {  # field in «Change» menu -> first step to ask
    "club": "club", "city": "city", "tariff": "tariff", "date": "date", "start": "start", "freeze": "freeze", "bonus": "bonus", "code": "code",
    "price": "price", "desc": "desc", "photo": "photo", "contacts": "name",
}
# A promo code is described in its own words: what it gives, until when to activate it, what it costs.
PROMO_TEXTS = {"tariff": "sell.ask_tariff_promo", "date": "sell.ask_date_promo", "price": "sell.ask_price_promo"}


def _kind(data: dict) -> str:
    return (data.get("draft") or {}).get("kind") or LK.MEMBERSHIP


def _skipped(data: dict, step: str) -> bool:
    if step == "start":  # no longer asked: «used N of 12» comes from the end date minus the tariff
        return True
    if _kind(data) == LK.PROMO:
        return step in MEMBERSHIP_ONLY
    if step in FIT_ONLY and not is_fit(data.get("draft") or {}):  # another club: no 1Fit questions
        return True
    if step == "price" and data.get("auto_price") and is_fit(data.get("draft") or {}):  # worked out from the end date
        return True
    if step == "freeze_days":  # asked only after «yes, there are freeze days»
        return not (data.get("draft") or {}).get("has_freeze")
    return step in PROMO_ONLY


def _neighbour(data: dict, step: str, delta: int) -> str:
    """Next (+1) or previous (-1) step, skipping what does not apply to this promo code or membership."""
    i = STEPS.index(step) + delta
    while _skipped(data, STEPS[i]):
        i += delta
    return STEPS[i]


def _fields(data: dict) -> list[str]:
    """What the «Change» menu offers for this promo code or membership."""
    return [f for f, step in FIELDS.items() if not _skipped(data, step)]


# ------------------------------------------------------------------ prompts
def _nav(ctx: Ctx, step: str, extra: list | None = None, single: bool = False,
         first: bool = False) -> InlineKeyboardMarkup:
    """``first``: the first question, so there is nothing to go back to."""
    rows = list(extra or [])
    bottom = []
    if (step != "kind" and not first) or single:
        bottom.append(btn(ctx.t("common.back"), SellCb(action="back")))
    bottom.append(btn(ctx.t("common.cancel"), SellCb(action="cancel")))
    rows.append(bottom)
    return kb(*rows)


def step_title(ctx: Ctx, data: dict, step: str) -> str:
    numbered = [s for s in NUMBERED[_kind(data)] if not _skipped(data, s)]
    if step not in numbered:
        return ""
    return ctx.t("sell.step", n=numbered.index(step) + 1, total=len(numbered))


def prompt(ctx: Ctx, data: dict, step: str) -> str:
    key = PROMO_TEXTS.get(step) if _kind(data) == LK.PROMO else None
    if step == "price" and _kind(data) == LK.MEMBERSHIP and not is_fit(data.get("draft") or {}):
        key = "sell.ask_price_club"  # no price worked out for other clubs: the seller names it
    if step == "price" and _on_top(data):  # the seller names what they want to get: the commission goes on top
        return step_title(ctx, data, step) + ctx.t((key or "sell.ask_price") + "_top", percent=_percent(ctx, data))
    return step_title(ctx, data, step) + ctx.t(key or f"sell.ask_{step}", max=DESC_MAX)  # «до 500 символов»


async def ask(message: Message, state: FSMContext, ctx: Ctx, step: str) -> None:
    await state.set_state(STATE_OF[step])
    data = await state.get_data()
    if step == "kind":
        options = [[btn(ctx.t("sell.kind_membership"), SellCb(action="kind", value=LK.MEMBERSHIP))],
                   [btn(ctx.t("sell.kind_promo"), SellCb(action="kind", value=LK.PROMO))]]
        await message.answer(ctx.t("sell.ask_kind"), reply_markup=_nav(ctx, step, options))
    elif step == "club":
        names = [btn(name, SellCb(action="club", value=key)) for key, name in CLUBS.items()]
        rows = [names[i:i + 2] for i in range(0, len(names), 2)]
        await message.answer(prompt(ctx, data, step),
                             reply_markup=_nav(ctx, step, rows, first=not ctx.cfg.promo_enabled and data.get("mode") == "new"))
    elif step == "city":
        names = [btn(ctx.i18n.city(ctx.lang, c), SellCb(action="city", value=c)) for c in CITIES]
        rows = [names[i:i + 2] for i in range(0, len(names), 2)]
        await message.answer(prompt(ctx, data, step), reply_markup=_nav(ctx, step, rows))
    elif step in ("tariff", "date", "code"):
        await message.answer(prompt(ctx, data, step), reply_markup=_nav(ctx, step))
    elif step == "start":
        skip = [[btn(ctx.t("common.skip"), SellCb(action="skip"))]]
        await message.answer(prompt(ctx, data, step), reply_markup=_nav(ctx, step, skip))
    elif step == "freeze":
        options = [[btn(ctx.t("sell.freeze_no"), SellCb(action="freeze", value="no")),
                    btn(ctx.t("sell.freeze_yes"), SellCb(action="freeze", value="yes"))]]
        await message.answer(prompt(ctx, data, step), reply_markup=_nav(ctx, step, options))
    elif step == "freeze_days":
        await message.answer(ctx.t("sell.ask_freeze_days"), reply_markup=_nav(ctx, step))
    elif step == "bonus":
        none = [[btn(ctx.t("sell.bonus_no"), SellCb(action="bonus", value="0"))]]
        await message.answer(ctx.t("sell.ask_bonus"), reply_markup=_nav(ctx, step, none))
    elif step == "price":
        text = prompt(ctx, data, step)
        # The price worked out from 1Fit's prices today, one tap to take it; or the seller types their own.
        await message.answer(text + _advice_part(ctx, data), reply_markup=_nav(ctx, step, _advice_rows(ctx, data)))
    elif step == "desc":
        skip = [[btn(ctx.t("common.skip"), SellCb(action="skip"))]]
        await message.answer(prompt(ctx, data, step), reply_markup=_nav(ctx, step, skip))
    elif step == "photo":
        await draft_update(state, screenshot_file_ids=[], screenshot_file_id=None)  # sent again from scratch
        if ctx.cfg.screenshot_required:  # the admin checks the listing against it: no «Skip»
            await message.answer(step_title(ctx, data, step) + ctx.t("sell.ask_photo_required"), reply_markup=_nav(ctx, step))
        else:
            skip = [[btn(ctx.t("common.skip"), SellCb(action="skip"))]]
            await message.answer(prompt(ctx, data, step), reply_markup=_nav(ctx, step, skip))
    elif step == "name":
        extra = []
        u = ctx.user
        if u.get("contact_name") and u.get("contact_phone"):
            extra = [[btn(ctx.t("sell.use_saved", name=u["contact_name"], phone=u["contact_phone"]),
                          SellCb(action="saved"))]]
        await message.answer(prompt(ctx, data, step), reply_markup=_nav(ctx, step, extra))
    elif step == "phone":
        await message.answer(ctx.t("sell.ask_phone"), reply_markup=phone_kb(ctx))


def _advice(ctx: Ctx, data: dict):
    if _kind(data) != LK.MEMBERSHIP:
        return None
    return price_advice(ctx, data.get("draft") or {})


def _advice_part(ctx: Ctx, data: dict) -> str:
    a = _advice(ctx, data)
    if not a:
        return ""
    # the commission on top: the advice is the sum to type, what the seller gets
    return "\n\n" + advice_text(ctx, a, _percent(ctx, data) if _on_top(data) else None)


def _advice_rows(ctx: Ctx, data: dict) -> list:
    """One tap to take the recommended price."""
    a = _advice(ctx, data)
    if not a:
        return []
    own = advised_own(a.recommended, _percent(ctx, data)) if _on_top(data) else a.recommended
    return [[btn(ctx.t("advice.use_btn", price=fmt_money(own)), SellCb(action="advice", value=str(a.recommended)))]]


async def advance(message: Message, state: FSMContext, ctx: Ctx, step: str) -> None:
    """Go to the step after ``step`` — or back to the preview when editing a single field."""
    data = await state.get_data()
    has_freeze = bool((data.get("draft") or {}).get("has_freeze"))
    if step == "name" or (step == "freeze" and has_freeze):
        # Steps that belong together: name -> phone, freeze -> freeze days.
        await ask(message, state, ctx, _neighbour(data, step, 1))
        return
    if data.get("single") or step == "phone":
        await show_preview(message, state, ctx)
        return
    await ask(message, state, ctx, _neighbour(data, step, 1))


async def draft_update(state: FSMContext, **values) -> dict:
    data = await state.get_data()
    draft = dict(data.get("draft") or {})
    draft.update(values)
    await state.update_data(draft=draft)
    return draft


# ------------------------------------------------------------------ preview
async def fee_due(ctx: Ctx, data: dict) -> int:
    """What the seller pays on «Send»: the fee for a new listing, or the one an earlier listing still owes."""
    if data.get("mode") == "edit":
        listing = await ctx.repo.get_listing(data.get("listing_id") or 0)
        return listing["fee_amount"] if listing and Repo.fee_due(listing) else 0
    return ctx.cfg.listing_fee if ctx.cfg.fee_enabled else 0


def preview_text(ctx: Ctx, data: dict, fee: int = 0) -> str:
    d = data["draft"]
    shown = draft_shown(d)
    private = ctx.t("sell.photo_line", photo=ctx.t("sell.photo_yes" if d.get("screenshot_file_id") else "sell.photo_no"))
    if d.get("promo_code"):
        private += ctx.t("sell.private_code", code=esc(d["promo_code"]))
    parts = [
        ctx.t("sell.preview_title"),
        listing_public(ctx, shown, data.get("listing_id") or "—"),
        contacts_block(ctx, d["seller_name"], d["seller_phone"], ctx.user.get("username"), ctx.user_id),
        ctx.t("sell.contacts_public"),
        "—",
        ctx.t("sell.fee_note_manual" if ctx.cfg.fee_manual else "sell.fee_note", fee=fmt_money(fee)) if fee else "",
        private,
    ]
    parts = [p for p in parts if p]
    if data.get("auto_price") and _kind(data) == LK.MEMBERSHIP and is_fit(d):
        parts.insert(3, ctx.t("sell.price_auto"))  # right under the card: where the price comes from
    if _kind(data) == LK.MEMBERSHIP and d.get("end_date"):
        # «You give the buyer 52 days — until 13 January 2027»: what the price is for, in plain words
        parts.insert(2, ctx.t("sell.giving", left=left_text(ctx, shown["end_date"]), date=fmt_day(ctx, shown["end_date"])))
    if _on_top(data) and d.get("price"):
        # what the platform takes in a safe deal, and what is left for the seller
        part = fee_inside(d["price"], _percent(ctx, data))
        parts.append(ctx.t("sell.fee_block", price=fmt_money(part.price), percent=part.percent,
                           commission=fmt_money(part.commission), own=fmt_money(part.net)))
        plan = ctx.repo.installment(shown)
        if plan:  # paid month by month: a fixed commission instead of the percent, so another total
            parts.append(ctx.t("sell.fee_block_inst", fee=fmt_money(plan["fee"]), percent=part.percent,
                               total=fmt_money(plan["total"]), monthly=fmt_money(plan["monthly"]),
                               months=plan["months"], own=fmt_money(part.net)))
    if data.get("mode") != "edit":  # a new listing: what the tick under the preview is about, with the documents
        note = "sell.accept_note_free" if not _percent(ctx, data) else \
            "sell.accept_note_top" if _on_top(data) else "sell.accept_note"  # no commission: only the offer
        parts.append(ctx.t(note, percent=_percent(ctx, data)) + legal_links(ctx))
    return "\n\n".join(parts)


def draft_shown(d: dict) -> dict:
    """A draft keeps the end date of the 1Fit card; buyers see the real one, the bonus days after it."""
    if d.get("end_date") and d.get("kind", LK.MEMBERSHIP) == LK.MEMBERSHIP and d.get("bonus_days"):
        return {**d, "end_date": with_bonus(d["end_date"], d["bonus_days"])}
    return d


def _percent(ctx: Ctx, data: dict) -> int:
    """The commission of a safe deal for what this draft sells."""
    return ctx.repo.percent_for((data.get("draft") or {}).get("kind"))


def _on_top(data: dict) -> bool:
    """The commission goes on top of the seller's own price and the buyer pays it: every new listing.
    One listed before that keeps the commission inside its price, also when it is edited."""
    return bool((data.get("draft") or {}).get("fee_on_top"))


def _can_split(data: dict) -> bool:
    """Month by month is offered for a membership with at least two months left."""
    d = draft_shown(data.get("draft") or {})
    return _kind(data) == LK.MEMBERSHIP and bool(d.get("end_date")) and installment_months(d["end_date"], today_local()) > 0


def preview_kb(ctx: Ctx, data: dict, fee: int = 0) -> InlineKeyboardMarkup:
    send = ctx.t("sell.send")  # always «to moderation»: the fee is paid on the next screen
    accept = None
    if data.get("mode") != "edit":  # a new listing: the seller ticks the offer and the commission first
        free = "" if _percent(ctx, data) else "_free"  # no commission: the tick is about the offer only
        accept = [btn(ctx.t(("sell.accept_on" if data.get("terms_ok") else "sell.accept_off") + free,
                            percent=_percent(ctx, data)), SellCb(action="accept"))]
    pay = None
    if _can_split(data):  # how the buyer may pay: all at once only, or month by month
        split = bool((data.get("draft") or {}).get("installment"))
        pay = [btn(ctx.t("sell.pay_inst" if split else "sell.pay_full"), SellCb(action="pay"))]
    negotiable = None
    if not _on_top(data):  # a listing made before the commission went on top keeps «negotiable / fixed»
        on = bool((data.get("draft") or {}).get("price_negotiable"))
        negotiable = [btn(ctx.t("sell.negotiable_on" if on else "sell.negotiable_off"), SellCb(action="negotiable"))]
    return kb(
        negotiable,
        pay,
        accept,
        [btn(send, SellCb(action="send"))],
        [btn(ctx.t("sell.edit"), SellCb(action="edit")), btn(ctx.t("sell.cancel"), SellCb(action="cancel"))],
    )


async def apply_auto_price(state: FSMContext, ctx: Ctx) -> None:
    """With AUTO_PRICE a membership costs the recommended price, recounted when the answers change."""
    data = await state.get_data()
    if not data.get("auto_price") or _kind(data) != LK.MEMBERSHIP:
        return
    draft = data.get("draft") or {}
    a = price_advice(ctx, draft)
    if a and draft.get("price") != a.recommended:
        await draft_update(state, price=a.recommended)


async def show_preview(message: Message, state: FSMContext, ctx: Ctx) -> None:
    data = await state.get_data()
    d = data.get("draft") or {}
    if not d.get("price") and not _skipped(data, "price"):
        await state.update_data(single=True)
        await ask(message, state, ctx, "price")
        return
    await state.set_state(SellForm.preview)
    await state.update_data(single=False)
    await apply_auto_price(state, ctx)
    data = await state.get_data()
    fee = await fee_due(ctx, data)
    await message.answer(preview_text(ctx, data, fee), reply_markup=preview_kb(ctx, data, fee))


# ------------------------------------------------------------------ entry points
def _fee_intro(ctx: Ctx) -> str:
    key = "sell.intro_fee_manual" if ctx.cfg.fee_manual else "sell.intro_fee"
    text = ctx.t(key, fee=fmt_money(ctx.cfg.listing_fee)) if ctx.cfg.fee_enabled else ctx.t("sell.intro_free")
    return text + legal_links(ctx)  # sending a listing accepts the offer


async def limit_note(message: Message, ctx: Ctx, exclude: int = 0) -> bool:
    """One listing at a time (LISTINGS_MAX): when the seller has it already, say so with a button to it.
    True: they may not place another."""
    live = await ctx.repo.listing_limit_hit(ctx.user_id, exclude)
    if not live:
        return False
    await message.answer(ctx.t("sell.limit", id=live["id"], status=status_label(ctx, live)),
                         reply_markup=kb([btn(ctx.t("sell.limit_btn", id=live["id"]), MyCb(action="open", id=live["id"]))]))
    return True


@router.message(Btn("menu.sell"))
async def menu_sell(message: Message, state: FSMContext, ctx: Ctx, price_watcher: PriceWatcher) -> None:
    await state.clear()
    if await limit_note(message, ctx):  # before the form, not after the seller has filled it in
        return
    price_watcher.refresh_soon()  # today's 1Fit prices are ready by the time the price is worked out
    if not ctx.cfg.promo_enabled:  # promo codes are hidden: only a membership can be sold
        await state.set_data({"mode": "new", "draft": {"kind": LK.MEMBERSHIP, "fee_on_top": ctx.cfg.commission_percent > 0},
                              "auto_price": ctx.cfg.auto_price})
        await message.answer(ctx.t("sell.intro_membership") + _fee_intro(ctx), reply_markup=main_menu(ctx))
        await ask(message, state, ctx, "club")
        return
    await state.set_data({"mode": "new", "draft": {"fee_on_top": ctx.cfg.commission_percent > 0}, "auto_price": ctx.cfg.auto_price})
    await message.answer(ctx.t("sell.intro") + _fee_intro(ctx), reply_markup=main_menu(ctx))
    await ask(message, state, ctx, "kind")


async def start_edit(message: Message, state: FSMContext, ctx: Ctx, listing: dict) -> None:
    """Called from «My listings»: open the preview of an existing listing for editing."""
    draft = {k: listing[k] for k in (
        "city", "tariff", "end_date", "start_date", "price", "price_negotiable", "description", "screenshot_file_id",
        "seller_name", "seller_phone", "kind", "promo_code", "tariff_days", "freeze_days",
        "club", "fee_on_top", "installment",
    )}
    draft["tariff_days"] = None  # the 1Fit tariff is not asked any more: it cannot be changed, so it does not hold the dates
    draft["has_freeze"] = bool(listing["freeze_days"])
    draft["bonus_days"] = listing["bonus_days"] or 0
    draft["end_date"] = card_end(listing)  # the form asks the date shown on the 1Fit card
    draft["screenshot_file_ids"] = Repo.screenshot_ids(listing)
    draft["ocr"] = Repo.ocr_of(listing)
    await state.clear()
    await state.set_data({
        "mode": "edit",
        "listing_id": listing["id"],
        "draft": draft,
        "auto_price": ctx.cfg.auto_price,
    })
    await message.answer(ctx.t("sell.edit_intro", id=listing["id"]))
    await show_preview(message, state, ctx)  # asks first what an old 1Fit listing never answered


# ------------------------------------------------------------------ navigation
_WIZARD = (SellForm.kind, SellForm.club, SellForm.code, SellForm.city, SellForm.freeze, SellForm.freeze_days, SellForm.tariff, SellForm.date, SellForm.start,
           SellForm.price, SellForm.desc, SellForm.photo, SellForm.name, SellForm.phone,
           SellForm.preview, SellForm.choose)


@router.callback_query(SellCb.filter(F.action == "cancel"), F.message)
async def on_cancel(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    if await state.get_state() not in {s.state for s in _WIZARD}:
        await call.answer(ctx.t("common.stale"), show_alert=True)
        return
    await state.clear()
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await call.message.answer(ctx.t("sell.cancelled"), reply_markup=main_menu(ctx))


@router.callback_query(SellCb.filter(F.action == "back"))
async def on_back(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    current = await state.get_state()
    step = next((s for s in STEPS if STATE_OF[s].state == current), None)
    if step is None:
        await call.answer(ctx.t("common.stale"), show_alert=True)
        return
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    data = await state.get_data()
    if data.get("single") and step != "phone":
        await show_preview(call.message, state, ctx)
    elif step == "kind":
        await show_preview(call.message, state, ctx)
    else:
        await ask(call.message, state, ctx, _neighbour(data, step, -1))


async def _phone_text_nav(message: Message, state: FSMContext, ctx: Ctx) -> bool:
    """«Back»/«Cancel» typed via the reply keyboard on the phone step."""
    text = message.text or ""
    if text in ctx.i18n.variants("common.cancel"):
        await state.clear()
        await message.answer(ctx.t("sell.cancelled"), reply_markup=main_menu(ctx))
        return True
    if text in ctx.i18n.variants("common.back"):
        await message.answer(ctx.t("menu.hint"), reply_markup=main_menu(ctx))
        await ask(message, state, ctx, "name")
        return True
    return False


# ------------------------------------------------------------------ steps
@router.callback_query(SellForm.kind, SellCb.filter(F.action == "kind"))
async def on_kind(call: CallbackQuery, callback_data: SellCb, state: FSMContext, ctx: Ctx) -> None:
    if callback_data.value not in LK.ALL or (callback_data.value == LK.PROMO and not ctx.cfg.promo_enabled):
        await call.answer(ctx.t("common.stale"), show_alert=True)
        return
    await call.answer()
    choice = ctx.t("sell.kind_promo" if callback_data.value == LK.PROMO else "sell.kind_membership")
    await call.message.edit_text(ctx.t("sell.ask_kind") + "\n\n<b>" + esc(choice) + "</b>")
    await draft_update(state, kind=callback_data.value)
    await advance(call.message, state, ctx, "kind")


@router.message(SellForm.code)
async def on_code(message: Message, state: FSMContext, ctx: Ctx) -> None:
    await _text_step(message, state, ctx, "code", parse_promo_code, "promo_code")


@router.callback_query(SellForm.club, SellCb.filter(F.action == "club"))
async def on_club(call: CallbackQuery, callback_data: SellCb, state: FSMContext, ctx: Ctx) -> None:
    club = callback_data.value
    if club not in CLUBS:
        await call.answer(ctx.t("common.stale"), show_alert=True)
        return
    await call.answer()
    await call.message.edit_text(prompt(ctx, await state.get_data(), "club") + " <b>" + esc(club_name(club)) + "</b>")
    before = (await state.get_data()).get("draft") or {}
    update: dict = {"club": club}
    if club != FIT:  # the 1Fit answers do not apply: paid for, no tariff, no bonus days
        update.update(tariff_days=None, bonus_days=0)
    elif not is_fit(before):  # now 1Fit: its questions are asked (show_preview asks what is missing)
        update.update(tariff_days=None)
    if is_fit(before) != (club == FIT) and before.get("price"):
        update["price"] = None  # a 1Fit price is not another club's price: asked again
    await draft_update(state, **update)
    await advance(call.message, state, ctx, "club")


@router.callback_query(SellForm.city, SellCb.filter(F.action == "city"))
async def on_city(call: CallbackQuery, callback_data: SellCb, state: FSMContext, ctx: Ctx) -> None:
    if callback_data.value not in CITIES:
        await call.answer(ctx.t("common.stale"), show_alert=True)
        return
    await call.answer()
    await call.message.edit_text(
        prompt(ctx, await state.get_data(), "city") + " <b>" + esc(ctx.i18n.city(ctx.lang, callback_data.value)) + "</b>"
    )
    await draft_update(state, city=callback_data.value)
    await advance(call.message, state, ctx, "city")


async def _text_step(message: Message, state: FSMContext, ctx: Ctx, step: str, parser, field: str) -> None:
    if not message.text:
        await message.answer(ctx.t("err.text_expected"))
        return
    try:
        value = parser(message.text)
    except ValidationError as e:
        await message.answer(ctx.t(f"err.{e.code}"), reply_markup=_nav(ctx, step))
        return
    await draft_update(state, **{field: value})
    await advance(message, state, ctx, step)


@router.message(SellForm.tariff)
async def on_tariff(message: Message, state: FSMContext, ctx: Ctx) -> None:
    await _text_step(message, state, ctx, "tariff", parse_tariff, "tariff")


@router.message(SellForm.date)
async def on_date(message: Message, state: FSMContext, ctx: Ctx) -> None:
    data = await state.get_data()
    start = (data.get("draft") or {}).get("start_date")
    if start and message.text:
        # A start date that no longer fits the new end date (after it, or not the tariff's length away)
        # would show nonsense — drop it; it is optional and can be given again.
        try:
            new_end = parse_end_date(message.text, today_local())
            check_plan_span(date.fromisoformat(start), new_end, (data.get("draft") or {}).get("tariff_days"))
            if start >= new_end.isoformat():
                await draft_update(state, start_date=None)
        except ValidationError as e:
            if e.code == "bad_dates_for_plan":
                await draft_update(state, start_date=None)
    plan_days = (data.get("draft") or {}).get("tariff_days")

    def parse(text: str) -> str:
        end = parse_end_date(text, today_local())
        check_plan_end(end, today_local(), plan_days)  # 20 months left on a 12-month tariff is a mistake
        return end.isoformat()

    await _text_step(message, state, ctx, "date", parse, "end_date")


@router.message(SellForm.start)
async def on_start(message: Message, state: FSMContext, ctx: Ctx) -> None:
    draft = (await state.get_data())["draft"]
    end = date.fromisoformat(draft["end_date"])

    def parse(text: str) -> str:
        start = parse_start_date(text, today_local(), end)
        check_plan_span(start, end, draft.get("tariff_days"))  # 15 months between the dates on a 12-month tariff
        return start.isoformat()

    await _text_step(message, state, ctx, "start", parse, "start_date")


@router.callback_query(SellForm.start, SellCb.filter(F.action == "skip"))
async def on_start_skip(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await draft_update(state, start_date=None)
    await advance(call.message, state, ctx, "start")


@router.callback_query(SellForm.freeze, SellCb.filter(F.action == "freeze"))
async def on_freeze(call: CallbackQuery, callback_data: SellCb, state: FSMContext, ctx: Ctx) -> None:
    """Unused freeze days go to the buyer with the membership: worth showing."""
    if callback_data.value not in ("yes", "no"):
        await call.answer(ctx.t("common.stale"), show_alert=True)
        return
    yes = callback_data.value == "yes"
    await call.answer()
    choice = ctx.t("sell.freeze_yes" if yes else "sell.freeze_no")
    await call.message.edit_text(prompt(ctx, await state.get_data(), "freeze") + "\n\n<b>" + esc(choice) + "</b>")
    if yes:
        await draft_update(state, has_freeze=True)
    else:
        await draft_update(state, has_freeze=False, freeze_days=0)
    await advance(call.message, state, ctx, "freeze")


@router.message(SellForm.freeze_days)
async def on_freeze_days(message: Message, state: FSMContext, ctx: Ctx) -> None:
    await _text_step(message, state, ctx, "freeze_days", parse_freeze_days, "freeze_days")


@router.callback_query(SellForm.bonus, SellCb.filter(F.action == "bonus"))
async def on_no_bonus(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await draft_update(state, bonus_days=0)
    await advance(call.message, state, ctx, "bonus")


@router.message(SellForm.bonus)
async def on_bonus(message: Message, state: FSMContext, ctx: Ctx) -> None:
    """1Fit turns bonus days on after the main membership: they come on top of the end date."""
    await _text_step(message, state, ctx, "bonus", parse_bonus_days, "bonus_days")


@router.message(SellForm.price)
async def on_price(message: Message, state: FSMContext, ctx: Ctx) -> None:
    if not message.text:
        await message.answer(ctx.t("err.text_expected"))
        return
    try:
        price = parse_price(message.text)
    except ValidationError as e:
        await message.answer(ctx.t(f"err.{e.code}"), reply_markup=_nav(ctx, "price"))
        return
    await _set_price(message, state, ctx, price)


@router.callback_query(SellForm.price, SellCb.filter(F.action == "advice"))
async def on_price_advice(call: CallbackQuery, callback_data: SellCb, state: FSMContext, ctx: Ctx) -> None:
    """«✅ Set 4 030 000» under the price question: take the recommended price."""
    data = await state.get_data()
    a = _advice(ctx, data)
    if not a or callback_data.value != str(a.recommended):
        await call.answer(ctx.t("common.stale"), show_alert=True)
        return
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    # the same sum the text advises to type: tapping the button and typing it give one price
    await _set_price(call.message, state, ctx,
                     advised_own(a.recommended, _percent(ctx, data)) if _on_top(data) else a.recommended)


async def _set_price(message: Message, state: FSMContext, ctx: Ctx, price: int) -> None:
    """Whatever the seller asks: no suggested price, no limits against 1Fit. A new listing keeps the price
    buyers see: the seller's own with the commission on top."""
    data = await state.get_data()
    if not _on_top(data):
        await draft_update(state, price=price)
        await message.answer(ctx.t("sell.price_set", price=fmt_money(price)))
    else:
        percent = _percent(ctx, data)
        shown = add_fee(price, percent)
        await draft_update(state, price=shown)
        await message.answer(ctx.t("sell.price_set_top", price=fmt_money(shown), percent=percent,
                                   own=fmt_money(fee_inside(shown, percent).net)))
    await advance(message, state, ctx, "price")


@router.message(SellForm.desc)
async def on_desc(message: Message, state: FSMContext, ctx: Ctx) -> None:
    await _text_step(message, state, ctx, "desc", parse_description, "description")


@router.callback_query(SellForm.desc, SellCb.filter(F.action == "skip"))
async def on_desc_skip(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await draft_update(state, description="")
    await advance(call.message, state, ctx, "desc")


async def read_screens(bot, file_ids: list[str]) -> dict:
    """What Tesseract reads off the screenshots (end date, tariff, freeze days); {} when it is not installed."""
    if not ocr.available():
        return {}
    reads = []
    for file_id in file_ids:
        try:
            buf = await bot.download(file_id)
            reads.append(await asyncio.to_thread(ocr.read_card, buf.getvalue(), today_local()))
        except Exception:  # noqa: BLE001 — a picture that cannot be read only means no hint
            reads.append({})
    return ocr.merge(reads)


@router.message(SellForm.photo, F.photo)
async def on_photo(message: Message, state: FSMContext, ctx: Ctx) -> None:
    """Up to 3 screenshots; an album arrives as several messages and is counted the same way."""
    ids = list((await state.get_data()).get("draft", {}).get("screenshot_file_ids") or [])
    if len(ids) >= MAX_SCREENSHOTS:
        return
    ids.append(message.photo[-1].file_id)
    await draft_update(state, screenshot_file_ids=ids, screenshot_file_id=ids[0])
    if len(ids) < MAX_SCREENSHOTS:
        await message.answer(ctx.t("sell.shot_added", n=len(ids), max=MAX_SCREENSHOTS),
                             reply_markup=kb([btn(ctx.t("sell.shots_done"), SellCb(action="shotsdone"))]))
        return
    await finish_screens(message, state, ctx)


@router.callback_query(SellForm.photo, SellCb.filter(F.action == "shotsdone"))
async def on_shots_done(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    if not (await state.get_data()).get("draft", {}).get("screenshot_file_ids"):
        await call.answer(ctx.t("common.stale"), show_alert=True)
        return
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await finish_screens(call.message, state, ctx)


SCREEN_FIELDS = ("end_date", "freeze_days", "bonus_days")


async def finish_screens(message: Message, state: FSMContext, ctx: Ctx) -> None:
    """Read the screenshots; when they say something else than the seller, offer to take their values."""
    draft = (await state.get_data()).get("draft") or {}
    read = await read_screens(message.bot, draft.get("screenshot_file_ids") or [])
    await draft_update(state, ocr=read)
    if _kind(await state.get_data()) == LK.MEMBERSHIP and is_fit(draft):  # the reader knows 1Fit's card
        current = {**draft, "freeze_days": draft.get("freeze_days") or 0, "bonus_days": draft.get("bonus_days") or 0}
        diff = [k for k in ocr.mismatches(read, current) if k in SCREEN_FIELDS]
        if diff:
            await state.update_data(screen_fix={k: read[k] for k in diff})
            await message.answer(ctx.t("sell.screen_diff", lines=screen_lines(ctx, read, draft, diff)),
                                 reply_markup=kb([btn(ctx.t("sell.screen_take"), SellCb(action="screentake"))],
                                                 [btn(ctx.t("sell.screen_keep"), SellCb(action="screenkeep"))]))
            return
    await advance(message, state, ctx, "photo")


def screen_lines(ctx: Ctx, read: dict, draft: dict, keys: list[str]) -> str:
    def show(key: str, value) -> str:
        if value is None:
            return "—"
        if key == "end_date":
            return fmt_day(ctx, value)
        if key == "tariff_days":
            return ctx.t(f"app.plan.short.{value}") if value in TARIFF_PLANS else str(value)
        if key == "bonus_days":
            return ctx.t("app.bonus_row", days=value) if value else ctx.t("sell.freeze_no")
        return ctx.t("app.freeze_row", days=value) if value else ctx.t("sell.freeze_no")
    return "\n".join(ctx.t("sell.screen_line", field=ctx.t(f"sell.screen.{k}"), shot=show(k, read.get(k)),
                           yours=show(k, draft.get(k))) for k in keys)


@router.callback_query(SellForm.photo, SellCb.filter(F.action.in_({"screentake", "screenkeep"})))
async def on_screen_fix(call: CallbackQuery, callback_data: SellCb, state: FSMContext, ctx: Ctx) -> None:
    data = await state.get_data()
    fix = data.get("screen_fix") or {}
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    if callback_data.action == "screentake" and fix:
        draft = data.get("draft") or {}
        end = fix.get("end_date")
        update = {}
        try:  # take the screenshot's end date only if it is a valid one
            if end:
                parse_end_date(date.fromisoformat(end).strftime("%d.%m.%Y"), today_local())
                update["end_date"] = end
                start = draft.get("start_date")
                if start and start >= end:
                    update["start_date"] = None
        except ValidationError:
            update = {}
        if "freeze_days" in fix:
            update.update(freeze_days=fix["freeze_days"], has_freeze=bool(fix["freeze_days"]))
        if "bonus_days" in fix:
            update["bonus_days"] = fix["bonus_days"]
        if update:
            await draft_update(state, **update)
            await call.message.answer(ctx.t("sell.screen_taken"))
    await state.update_data(screen_fix=None)
    await advance(call.message, state, ctx, "photo")


@router.message(SellForm.photo)
async def on_photo_wrong(message: Message, ctx: Ctx) -> None:
    if ctx.cfg.screenshot_required:
        await message.answer(ctx.t("err.photo_required"), reply_markup=_nav(ctx, "photo"))
        return
    await message.answer(ctx.t("err.bad_photo"), reply_markup=_nav(ctx, "photo", [
        [btn(ctx.t("common.skip"), SellCb(action="skip"))]
    ]))


@router.callback_query(SellForm.photo, SellCb.filter(F.action == "skip"))
async def on_photo_skip(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    if ctx.cfg.screenshot_required:  # an old «Skip» button
        await call.answer(ctx.t("err.photo_required"), show_alert=True)
        return
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await draft_update(state, screenshot_file_id=None)
    await advance(call.message, state, ctx, "photo")


@router.message(SellForm.name)
async def on_name(message: Message, state: FSMContext, ctx: Ctx) -> None:
    await _text_step(message, state, ctx, "name", parse_name, "seller_name")


@router.callback_query(SellForm.name, SellCb.filter(F.action == "saved"))
async def on_saved_contact(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    u = ctx.user
    if not (u.get("contact_name") and u.get("contact_phone")):
        await call.answer(ctx.t("common.stale"), show_alert=True)
        return
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await draft_update(state, seller_name=u["contact_name"], seller_phone=u["contact_phone"])
    await show_preview(call.message, state, ctx)


@router.message(SellForm.phone)
async def on_phone(message: Message, state: FSMContext, ctx: Ctx) -> None:
    if not message.contact and await _phone_text_nav(message, state, ctx):
        return
    raw = message.contact.phone_number if message.contact else message.text
    try:
        phone = normalize_phone(raw)
    except ValidationError as e:
        await message.answer(ctx.t(f"err.{e.code}"), reply_markup=phone_kb(ctx))
        return
    draft = await draft_update(state, seller_phone=phone)
    await ctx.repo.save_contact(ctx.user_id, draft["seller_name"], phone)
    await message.answer(ctx.t("sell.phone_ok"), reply_markup=main_menu(ctx))
    await advance(message, state, ctx, "phone")


# ------------------------------------------------------------------ preview actions
@router.callback_query(SellForm.preview, SellCb.filter(F.action == "negotiable"))
async def on_negotiable(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    """Fixed or negotiable price, shown to buyers next to the price: only on a listing made before the
    commission went on top. New ones say how to pay instead."""
    data = await state.get_data()
    if _on_top(data):
        await call.answer(ctx.t("common.stale"), show_alert=True)
        return
    await draft_update(state, price_negotiable=not (data.get("draft") or {}).get("price_negotiable"))
    data = await state.get_data()
    fee = await fee_due(ctx, data)
    await call.answer()
    await call.message.edit_text(preview_text(ctx, data, fee), reply_markup=preview_kb(ctx, data, fee))


@router.callback_query(SellForm.preview, SellCb.filter(F.action == "pay"))
async def on_pay_mode(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    """All at once only, or month by month: buyers see it on the listing and filter the catalog by it."""
    data = await state.get_data()
    await draft_update(state, installment=_can_split(data) and not (data.get("draft") or {}).get("installment"))
    data = await state.get_data()
    fee = await fee_due(ctx, data)
    await call.answer()
    await call.message.edit_text(preview_text(ctx, data, fee), reply_markup=preview_kb(ctx, data, fee))


@router.callback_query(SellForm.preview, SellCb.filter(F.action == "accept"))
async def on_accept(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    """The tick «I accept the offer and the commission of a safe deal»: a new listing is not sent without it."""
    data = await state.get_data()
    await state.update_data(terms_ok=not data.get("terms_ok"))
    data = await state.get_data()
    fee = await fee_due(ctx, data)
    await call.answer()
    await call.message.edit_text(preview_text(ctx, data, fee), reply_markup=preview_kb(ctx, data, fee))


@router.callback_query(SellForm.preview, SellCb.filter(F.action == "edit"))
async def on_edit(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    await state.set_state(SellForm.choose)
    data = await state.get_data()
    promo = _kind(data) == LK.PROMO
    names = [btn(ctx.t(f"sell.field.{f}_promo" if promo and f in ("tariff", "date") else f"sell.field.{f}"),
                 SellCb(action="field", value=f)) for f in _fields(data)]
    rows = [names[i:i + 2] for i in range(0, len(names), 2)]
    rows.append([btn(ctx.t("sell.to_preview"), SellCb(action="preview"))])
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await call.message.answer(ctx.t("sell.choose_field"), reply_markup=kb(*rows))


@router.callback_query(SellForm.choose, SellCb.filter(F.action == "field"))
async def on_field(call: CallbackQuery, callback_data: SellCb, state: FSMContext, ctx: Ctx) -> None:
    step = FIELDS.get(callback_data.value)
    if not step or callback_data.value not in _fields(await state.get_data()):
        await call.answer(ctx.t("common.stale"), show_alert=True)
        return
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await state.update_data(single=True)
    await ask(call.message, state, ctx, step)


@router.callback_query(SellForm.choose, SellCb.filter(F.action == "preview"))
async def on_to_preview(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await show_preview(call.message, state, ctx)


@router.callback_query(SellForm.preview, SellCb.filter(F.action == "send"))
async def on_send(call: CallbackQuery, state: FSMContext, ctx: Ctx, notifier: Notifier,
                  price_watcher: PriceWatcher) -> None:
    await price_watcher.refresh()
    await apply_auto_price(state, ctx)  # 1Fit prices may have moved since the preview
    data = await state.get_data()
    draft = dict(data.get("draft") or {})
    if not draft.get("seller_phone"):
        # Buyers call the seller: a listing made before the phone was asked needs it first.
        await call.answer()
        await call.message.edit_reply_markup(reply_markup=None)
        await state.update_data(single=True)
        await ask(call.message, state, ctx, "name")
        return
    if ctx.cfg.screenshot_required and not draft.get("screenshot_file_id"):
        # Listed before the screenshot was required: ask for it first.
        await call.answer()
        await call.message.edit_reply_markup(reply_markup=None)
        await state.update_data(single=True)
        await ask(call.message, state, ctx, "photo")
        return
    if draft.get("kind") is None:
        await call.answer()
        await call.message.edit_reply_markup(reply_markup=None)
        await ask(call.message, state, ctx, "kind")
        return
    if data.get("mode") != "edit" and not data.get("terms_ok"):
        await call.answer(ctx.t("sell.accept_need" if _percent(ctx, data) else "sell.accept_need_free"), show_alert=True)
        return
    # An automatic price keeps following the days left after listing (Repo.reprice, every day).
    draft["price_auto"] = bool(data.get("auto_price")) and draft.get("kind") != LK.PROMO and is_fit(draft)
    fee = ctx.cfg.listing_fee if ctx.cfg.fee_enabled else 0
    try:
        if data.get("mode") == "edit":
            listing_id = data["listing_id"]
            await ctx.repo.update_listing_by_seller(listing_id, ctx.user_id, ctx.lang, draft)
            done_key, admin_key = "sell.resent", "admin.n.edited_listing"
        else:
            listing_id = await ctx.repo.create_listing(ctx.user_id, ctx.lang, draft, fee=fee, accepted=True)
            done_key, admin_key = "sell.sent", "admin.n.new_listing"
    except RepoError as e:
        await call.answer()
        if e.code == "limit":  # another listing went on sale meanwhile (a second chat, the Mini App)
            await call.message.edit_reply_markup(reply_markup=None)
            await limit_note(call.message, ctx, data.get("listing_id") or 0)
            await state.clear()
            return
        await state.clear()
        key = "sell.edit_blocked" if e.code in ("bad_status", "not_found") else "common.error"
        await call.message.answer(ctx.t(key), reply_markup=main_menu(ctx))
        return

    await state.clear()
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    listing = await ctx.repo.get_listing(listing_id)
    if listing["status"] == LS.UNPAID:
        # Saved, but the admins see it only once it is paid (payments handler).
        await call.message.answer(ctx.t("sell.pay_now", id=listing_id, fee=fmt_money(listing["fee_amount"])),
                                  reply_markup=main_menu(ctx))
        await ask_instagram(call.message, ctx, data)
        await send_fee_invoice(call.bot, ctx, ctx.user_id, listing)  # last, so the «Pay» button is at the bottom
        if ctx.cfg.fee_manual and data.get("mode") != "edit":  # the admins confirm the money by hand
            await announce_awaiting(notifier, ctx, listing)
        return
    await call.message.answer(ctx.t(done_key, id=listing_id), reply_markup=main_menu(ctx))
    await ask_instagram(call.message, ctx, data)
    await notifier.admins(ctx, lambda a: (
        a.t(admin_key, id=listing_id),
        kb([btn(a.t("admin.open_btn", id=listing_id), AdmCb(action="open", id=listing_id))]),
    ))


async def ask_instagram(message: Message, ctx: Ctx, data: dict) -> None:
    """A new listing: ask the seller to follow Repass on Instagram (not again on every edit)."""
    if ctx.cfg.instagram_url and data.get("mode") != "edit":
        await message.answer(ctx.t("sell.instagram"),
                             reply_markup=kb([btn(ctx.t("sell.instagram_btn"), url=ctx.cfg.instagram_url)]))


# Text typed while a button is expected (kind / city / preview / field menu).
@router.message(SellForm.kind)
@router.message(SellForm.city)
@router.message(SellForm.freeze)
@router.message(SellForm.preview)
@router.message(SellForm.choose)
async def on_text_instead_of_button(message: Message, ctx: Ctx) -> None:
    await message.answer(ctx.t("common.unknown"))


__all__ = ["router", "start_edit", "LS"]
