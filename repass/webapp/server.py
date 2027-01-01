"""Telegram Mini App: one static page plus a JSON API.

The API is a thin layer over ``Repo`` — the same rules as in the bot apply (who may do what,
the listing fee before moderation, no contacts in descriptions). Every request is authenticated by Telegram:
inside Telegram with the signed ``initData`` string (``Authorization: tma …``); in an ordinary browser the user
signs in with the Telegram Login Widget (``POST /auth/telegram``, checked with the bot token) and gets a session
token of ours (``Authorization: session …``). The same Telegram id either way: one account in the bot,
the Mini App and on the website.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import hmac
import json
import mimetypes
import logging
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BufferedInputFile
from aiogram.utils.web_app import check_webapp_signature, safe_parse_webapp_init_data
from aiohttp import web, web_fileresponse

from ..clubs import CLUBS, FIT, is_fit
from ..bot.callbacks import AdmCb
from ..bot.context import Ctx
from ..bot.notify import Notifier
from .. import boost
from ..boost import BoostError
from ..bot import boosts
from ..bot import offers as offer_msgs
from ..bot import safe as safe_msgs
from ..bot.payments import announce_awaiting, announce_paid, announce_refunded, bot_link, fee_invoice_link, send_fee_invoice
from ..bot import nutrition as nutr_msgs
from ..bot import partner_orders as partner_msgs
from ..bot.nutrition import MIN_VIEWS, PEOPLE_PAGE, nutrition_lead_note, parse_filter, since_of
from ..bot.ui import btn, kb, price_advice
from ..config import Config
from .. import nutrition as nutr
from .. import partners
from .. import sportfit
from ..sportfit_fit import Answers as FitAnswers, FitError, recommend as fit_recommend
from .. import ocr
from ..payme import NutritionPayme, PartnerPayme, Payme, checkout_url, nutrition_desk, partner_desk
from .. import payme_subscribe
from ..payme_subscribe import API as SUBSCRIBE_API, API_TEST as SUBSCRIBE_API_TEST, SubscribeError
from ..price_watch import PriceWatcher
from . import partner_panel
from .admin_panel import AdminPanel
from .app_api import AppApi
from .partner_panel import PartnerPanel
from ..money import add_fee, fmt_money, round_k
from ..ocr import MAX_SCREENSHOTS
from ..i18n import CITIES, LANGS, LEGACY_CITIES, I18n
from ..repo import BUYER, DS, LK, LS, OS, SELLER, Repo, RepoError, no_telegram, today_local
from ..pricing import DISCOUNT_PERCENT, LONG_DISCOUNT_PERCENT, advise
from ..usage import add_months, card_end, remaining, usage
from ..validators import (
    DESC_MAX,
    MAX_YEARS_AHEAD,
    MAX_YEARS_BACK,
    NAME_MAX,
    PRICE_MAX,
    PRICE_MIN,
    TARIFF_MAX,
    TARIFF_PLANS,
    ValidationError,
    normalize_phone,
    parse_description,
    parse_end_date,
    parse_bonus_days,
    parse_freeze_days,
    parse_start_date,
    parse_name,
    parse_price,
    parse_promo_code,
    parse_tariff,
)

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
LEGAL_DIR = Path(__file__).resolve().parent.parent / "legal"
LEGAL_PAGE = """<!doctype html><html lang="{lang}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title} — Repass</title>
<style>
:root {{ color-scheme: light dark; --fg: #1d1d1f; --bg: #fff; --muted: #6e6e73; }}
@media (prefers-color-scheme: dark) {{ :root {{ --fg: #f2f2f2; --bg: #111; --muted: #a1a1a6; }} }}
body {{ margin: 0; background: var(--bg); color: var(--fg); font: 16px/1.55 -apple-system, system-ui, "Segoe UI", Roboto, sans-serif; }}
main {{ max-width: 760px; margin: 0 auto; padding: 24px 16px 48px; overflow-wrap: anywhere; }}
h1 {{ font-size: 24px; line-height: 1.25; }} h2 {{ font-size: 18px; margin-top: 28px; }}
a {{ color: inherit; }} .langs {{ color: var(--muted); font-size: 14px; }}
</style></head><body><main><p class="langs"><a href="?lang=ru">Русский</a> · <a href="?lang=uz">Ўзбекча</a></p>
{body}</main></body></html>"""
INIT_DATA_MAX_AGE = 24 * 3600  # seconds; Telegram re-signs initData on every launch
LOGIN_MAX_AGE = 24 * 3600  # seconds: a Login Widget answer older than this is not taken
SESSION_DAYS = 30  # a website session: then the user signs in with Telegram again
LOGIN_FIELDS = frozenset({"id", "first_name", "last_name", "username", "photo_url", "auth_date", "hash"})
SCREENSHOT_MAX_BYTES = 10 * 1024 * 1024
MY_LIMIT = 100
PUBLIC_CATALOG_MAX = 60  # the landing page shows at most this many listings
CATALOG_PAGE_MAX = 50
# Texts the page needs, by key prefix. Everything else stays on the server.
CLIENT_TEXT_PREFIXES = ("app.", "city.", "status.", "offer.state.", "offer.status.", "offer.promote", "offer.btn.promote", "safe.state.", "safe.status.", "nutr.", "sp.video.")

# Per-request context. Newer aiohttp wants typed keys; older versions only know strings.
CTX = web.RequestKey("ctx", Ctx) if hasattr(web, "RequestKey") else "ctx"
SOURCE = web.RequestKey("source", str) if hasattr(web, "RequestKey") else "source"  # app (in Telegram) | web


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, field: str | None = None):
        super().__init__(code)
        self.status, self.code, self.message, self.field = status, code, message, field


# ------------------------------------------------------------------ serializers
def month_cost(listing: dict[str, Any], fit_prices: dict[int, int] | None) -> dict[str, Any] | None:
    """What the buyer pays per month of use next to what 1Fit charges; None when it is not cheaper.
    A price far too low to be the whole term is flagged ``suspicious`` instead of shown as a discount."""
    if listing["kind"] == LK.PROMO or not is_fit(listing):  # compared with 1Fit's prices: 1Fit only
        return None
    a = advise(listing["end_date"], today_local(), fit_prices, plan_days=listing["tariff_days"])
    if a and a.suspicious(listing["price"]):
        return {"suspicious": True}
    if not a or a.saving(listing["price"]) <= 0:
        return None
    price = listing["price"]
    return {"total": round_k(price), "fit_total": round_k(a.fit_value), "saving": a.saving(price),
            "saved": round_k(a.saved(price))}


def seller_view(listing: dict[str, Any], seller: dict[str, Any] | None) -> dict[str, Any]:
    """How buyers reach the seller: the name and phone from the listing, today's Telegram username."""
    return {"name": listing["seller_name"], "phone": listing["seller_phone"],
            "username": (seller or {}).get("username"), "user_id": listing["seller_id"]}


LEFT_MAX = {"m": 36, "d": 1000}  # the short edit: how much time left a seller may type


def public_view(listing: dict[str, Any], repo: Repo) -> dict[str, Any]:
    """What a buyer sees in the list — the contacts come with the listing itself, the screenshot never."""
    fit_prices = repo.fit_prices
    view = {k: listing[k] for k in ("id", "city", "tariff", "end_date", "start_date", "price", "description")}
    # «negotiable» is said only of listings made before the commission went on top: new ones say how to pay
    view["price_negotiable"] = bool(listing["price_negotiable"]) and not listing["fee_on_top"]
    view["kind"] = listing["kind"]  # the promo code itself is never public
    view["club"] = listing["club"] or FIT  # whose membership: 1fit, ozone, embassy, ufc
    state = Repo.boost_state(listing)  # paid promotion: the «TOP» and «VIP» badges
    view["top"] = bool(state["top_until"]) and listing["status"] != LS.SOLD
    view["vip"] = bool(state["vip_until"]) and listing["status"] != LS.SOLD
    view["verified"] = bool(listing["fee_paid_at"])  # the listing fee is paid: shown as «✓ Checked»
    view["sold"] = listing["status"] == LS.SOLD  # shown a month with the «Sold» badge, never with contacts
    view["tariff_days"] = listing["tariff_days"]  # 180 / 365 / 730, None on old listings
    view["freeze_days"] = listing["freeze_days"]  # unused freeze days the buyer gets; 0 none, None not asked
    view["bonus_days"] = listing["bonus_days"] or 0  # 1Fit bonus days, already in end_date
    view["card_end_date"] = card_end(listing)       # the end date on the 1Fit card, without them
    # the tariff counts from the card's end: bonus days are not part of it
    view["usage"] = usage(listing["start_date"], view["card_end_date"], today_local(), listing["tariff_days"])
    view["left"] = remaining(listing["end_date"], today_local())
    view["month_cost"] = month_cost(listing, fit_prices)
    view["fee_on_top"] = bool(listing["fee_on_top"])  # the price has the commission of a safe deal in it
    # the seller lets the buyer pay month by month: {months, monthly, total, fee}, one payment for every month
    # left; the total has the fixed commission of an installment in it, not the percent
    view["installment"] = repo.installment(listing)
    return view


def offer_view(ctx: Ctx, offer: dict[str, Any], listing: dict[str, Any], seller: dict[str, Any] | None,
               buyer: dict[str, Any] | None = None) -> dict[str, Any]:
    """A price offer as one of its sides sees it: the listing, the prices, what happens now, what they may do.
    While they bargain and once a price is agreed each side sees how to reach the other: the buyer the
    seller's contacts (the ones on the listing), the seller the buyer's Telegram name. Not after a no."""
    side = Repo.side_of(offer, ctx.user_id)
    key = offer_msgs.state_key(offer, side)
    view = {
        "id": offer["id"], "side": side, "status": offer["status"], "state": key, "price": offer["price"],
        "asking": listing["price"], "listing": public_view(listing, ctx.repo),
        "waiting": Repo.waits_for(offer, side),
        "can": {"answer": key.startswith("answer"),                       # agree, another price, or no
                "withdraw": key == "wait_buyer",                          # the buyer takes the offer back
                "again": side == BUYER and offer["status"] in (OS.DECLINED, OS.CLOSED)
                         and ctx.repo.is_available(listing)},             # a no is not the end: another price
    }
    view["promote"] = offer_msgs.promote(ctx, offer, listing, side)  # «Want more buyers? Raise it to TOP»
    if offer["status"] == OS.AGREED:  # the commission of the agreed price, in sums: at once or month by month
        view["fees"] = ctx.repo.deal_fees(listing, offer["price"], side)
    if offer["status"] in (OS.OPEN, OS.AGREED):
        if side == BUYER:
            view["seller"] = seller_view(listing, seller)
        else:
            view["buyer"] = {"name": (buyer or {}).get("tg_name") or "", "username": (buyer or {}).get("username")}
            if no_telegram(offer["buyer_id"]):  # an Apple account has no Telegram: the phone they left for the seller
                view["buyer"] = {"name": (buyer or {}).get("contact_name") or view["buyer"]["name"], "username": None,
                                 "phone": (buyer or {}).get("contact_phone")}
    return view


def deal_view(ctx: Ctx, deal: dict[str, Any], listing: dict[str, Any]) -> dict[str, Any]:
    """A safe deal as one of its sides sees it. The commission is the seller's: only the seller sees it."""
    side = Repo.side_of(deal, ctx.user_id)
    status = deal["status"]
    view = {
        "id": deal["id"], "side": side, "status": status, "state": safe_msgs.state_key(deal, side),
        "price": deal["price"], "listing": public_view(listing, ctx.repo),
        # Repass's fee the buyer pays on top of the price, and the two together: what goes to the operator
        "fee": deal["buyer_fee"], "total": deal["price"] + deal["buyer_fee"],
        "waiting": status == DS.REQUESTED and side == SELLER,
        "can": {"answer": status == DS.REQUESTED and side == SELLER,       # yes or no
                "quit": status in (DS.REQUESTED, DS.ACCEPTED) and not (status == DS.REQUESTED and side == SELLER)},
    }
    if side == SELLER:
        view.update(percent=deal["commission_percent"], commission=deal["commission_amount"], net=deal["seller_amount"])
    return view


def own_view(ctx: Ctx, listing: dict[str, Any]) -> dict[str, Any]:
    status = listing["status"]
    expired = status == LS.APPROVED and Repo.is_expired(listing)
    unpaid = status == LS.UNPAID and Repo.fee_due(listing)
    return {
        **public_view(listing, ctx.repo),
        # the seller's own answers, to edit them: never in the public view
        "promo_code": listing["promo_code"],
        # what the seller gets in a safe deal: their own price when the commission is on top of it
        "own_price": ctx.repo.split(listing).net,
        "commission": ctx.repo.split(listing).commission,
        "percent": ctx.repo.percent_for(listing["kind"]),
        # an edit works the price out again (AUTO_PRICE is 1Fit's only); otherwise it stays as it is
        "price_auto": ctx.cfg.auto_price and listing["kind"] != LK.PROMO and is_fit(listing),
        "installment_on": bool(listing["installment"]),  # their answer, also with too little time left to offer it
        "status": "expired" if expired else status,
        "reject_reason": listing["reject_reason"] if status == LS.REJECTED else None,
        "fee": listing["fee_amount"] or 0,
        "fee_due": Repo.fee_due(listing),  # an edit sends it back unpaid until it is paid
        "can_pay": unpaid and ctx.cfg.can_take_fee,
        "can_boost": ctx.repo.can_boost(listing),  # in the catalog: the seller may pay to have it seen more
        "boost": Repo.boost_state(listing),        # what is on now: top_until, vip_until, bumps_left
        "seller_name": listing["seller_name"],
        "seller_phone": listing["seller_phone"],
        "has_screenshot": bool(listing["screenshot_file_id"]),
        "screenshot_count": len(Repo.screenshot_ids(listing)),
        "can_edit": status in LS.SELLER_EDITABLE,
        "live": Repo.is_live(listing),  # counts toward the one-listing limit (LISTINGS_MAX)
        "can_withdraw": status in LS.SELLER_WITHDRAWABLE,
        "can_sold": status in LS.SELLER_SELLABLE and not expired,
        "can_delete": status in LS.SELLER_DELETABLE,
    }


class WebApp:
    CTX = CTX

    def __init__(self, repo: Repo, i18n: I18n, cfg: Config, bot: Bot, notifier: Notifier,
                 prices: PriceWatcher | None = None):
        self.repo, self.i18n, self.cfg, self.bot, self.notifier = repo, i18n, cfg, bot, notifier
        # 1Fit's prices are read again before a seller's price is worked out
        self.prices = prices or PriceWatcher(repo, i18n, cfg, notifier)
        self.ocr_on = ocr.available()  # Tesseract installed? Without it screenshots are only looked at by the admin
        if not self.ocr_on:
            log.info("Tesseract is not installed: screenshots are not read automatically")
        system = Ctx(repo, i18n, cfg, {"id": 0, "lang": "ru"})  # notifications go out in each one's language
        self.payme = Payme(
            repo, cfg, receipt_title=lambda lid: f'{i18n.t("ru", "pay.label")} №{lid}',
            on_paid=lambda listing, first, amount: announce_paid(notifier, system, listing, first, amount),
            on_refunded=lambda listing, amount: announce_refunded(notifier, system, listing, amount),
            boost_title=lambda lid: f'{i18n.t("ru", "boost.inv_label")} №{lid}',
            on_boost_paid=lambda order, listing: boosts.announce_paid(notifier, system, order, listing),
            on_boost_refunded=lambda order, listing: boosts.announce_refunded(notifier, system, order, listing),
        )
        self.nutrition_payme = NutritionPayme(  # «Питание»'s own cash desk
            repo, cfg, receipt_title=lambda order: nutr_msgs.order_title(i18n.t, order),
            on_paid=lambda order: nutr_msgs.announce_order_paid(notifier, system, order),
            on_refunded=lambda order: nutr_msgs.announce_order_refunded(notifier, system, order),
        )
        self.partner_payme = {  # the partner kitchens' own cash desks
            code: PartnerPayme(repo, cfg, code, partner_msgs.receipt_title,
                               on_paid=lambda order: partner_msgs.announce_paid(notifier, system, order),
                               on_refunded=lambda order: partner_msgs.announce_refunded(notifier, system, order))
            for code in cfg.partner_payme}
        self.panel = PartnerPanel(repo, cfg, notifier, system)
        self.app = AppApi(self)
        self.admin = AdminPanel(repo, cfg, bot, notifier, self.prices, system, CTX)

    # ------------------------------------------------------------------ plumbing
    def build(self) -> web.Application:
        app = web.Application(middlewares=[self.errors_mw, self.auth_mw], client_max_size=64 * 1024)
        r = app.router
        r.add_get("/", self.index)
        r.add_static("/clubs", STATIC_DIR / "clubs")  # the clubs' logos
        r.add_static("/vendor", STATIC_DIR / "vendor")  # Leaflet (the map of the delivery point), served by us
        r.add_static("/brand", STATIC_DIR / "pay")  # Payme's and Uzum Nasiya's logos, Apple's App Store badge
        # the dishes' pictures: not every system knows the type (aiohttp keeps its own table since 3.10)
        getattr(web_fileresponse, "CONTENT_TYPES", mimetypes).add_type("image/webp", ".webp")
        r.add_static("/partners", STATIC_DIR / "partners")  # the partner kitchens' logos and videos
        r.add_static("/food", STATIC_DIR / "nutrition")  # «Питание»: a photo of each program's day, for illustration
        r.add_get("/offer", self.legal)  # opened in the browser: no Telegram login needed
        r.add_get("/terms", self.legal)
        r.add_get("/privacy", self.legal)  # the App Store asks for its address
        # The landing page (repass.uz) shows the catalog and the meal programs read only, every action in the bot:
        # no login, only what any buyer sees in the list (no contacts, no screenshots, no seller's text)
        r.add_get("/public/catalog", self.public_catalog)
        r.add_get("/public/nutrition", self.public_nutrition)
        r.add_get("/public/partners", self.public_partners)  # the iPhone app's «Питание»
        r.add_get("/auth/bot", self.auth_bot)  # the website's sign-in: no session yet
        r.add_post("/auth/telegram", self.auth_telegram)
        self.app.routes(r)  # the iPhone app's sign-in and account
        r.add_get("/api/bootstrap", self.bootstrap)
        r.add_post("/api/phone", self.save_phone)  # the person's number, asked once
        r.add_post("/api/lang", self.set_lang)
        r.add_get("/api/catalog", self.catalog)
        r.add_get("/api/my", self.my)
        r.add_post("/api/screenshot", self.screenshot)
        r.add_post("/api/listings", self.create)
        r.add_post("/api/advice", self.advice)
        r.add_get(r"/api/listings/{id:\d+}", self.listing)
        r.add_put(r"/api/listings/{id:\d+}", self.update)
        r.add_post(r"/api/listings/{id:\d+}/invoice", self.invoice)
        r.add_post(r"/api/listings/{id:\d+}/boost", self.boost)
        r.add_post(r"/api/listings/{id:\d+}/terms", self.terms)  # the short edit: time left, freeze days, the text
        r.add_post(r"/api/listings/{id:\d+}/withdraw", self.withdraw)
        r.add_post(r"/api/listings/{id:\d+}/sold", self.sold)
        r.add_post(r"/api/listings/{id:\d+}/delete", self.delete)
        r.add_post(r"/api/listings/{id:\d+}/contact", self.contact)
        r.add_post(r"/api/listings/{id:\d+}/favorite", self.set_favorite)
        r.add_get("/api/favorites", self.favorites)
        r.add_post(r"/api/listings/{id:\d+}/offer", self.make_offer)
        r.add_get(r"/api/listings/{id:\d+}/offers", self.listing_offers)  # the seller's: who offered how much
        r.add_post(r"/api/listings/{id:\d+}/deal", self.request_deal)
        r.add_get(r"/api/deals/{id:\d+}", self.deal)
        r.add_post(r"/api/deals/{id:\d+}/{action:accept|decline|quit}", self.deal_action)
        r.add_get("/api/offers", self.offers)
        r.add_get(r"/api/offers/{id:\d+}", self.offer)
        r.add_post(r"/api/offers/{id:\d+}/{action:accept|counter|decline}", self.offer_action)
        r.add_get("/api/alerts", self.alerts)
        r.add_post("/api/alerts", self.save_alert)
        r.add_delete(r"/api/alerts/{id:\d+}", self.delete_alert)
        r.add_get("/api/nutrition", self.nutrition)
        r.add_post("/api/nutrition/event", self.nutrition_event)
        r.add_post("/api/nutrition/leads", self.nutrition_lead)  # an order
        r.add_get("/api/nutrition/orders", self.nutrition_orders)
        r.add_get(r"/api/nutrition/orders/{id:\d+}", self.nutrition_order)
        r.add_post(r"/api/nutrition/orders/{id:\d+}/{action:pay|cancel|freeze|transfer}", self.nutrition_order_action)
        r.add_post(r"/api/nutrition/orders/{id:\d+}/card", self.nutrition_card)    # the card saved at Payme: pays
        r.add_post(r"/api/nutrition/orders/{id:\d+}/renew", self.nutrition_renew)  # auto-renewal on / off
        r.add_get(r"/api/nutrition/menu/{code:[a-z_]+}", self.nutrition_menu)  # a program's 14 days
        r.add_post("/api/nutrition/fit", self.nutrition_fit)  # «Подобрать питание для меня»: nothing is stored
        r.add_get("/api/sportpit", self.sportpit)  # «Спортпит»: the partner kitchens and their programs
        r.add_post("/api/sportpit/leads", self.sportpit_lead)  # a request, sent to the partner's chat
        r.add_post("/api/sportpit/orders", self.partner_order_new)  # an order paid to the partner
        r.add_get("/api/sportpit/orders", self.partner_orders)
        r.add_get(r"/api/sportpit/orders/{id:\d+}", self.partner_order)
        r.add_post(r"/api/sportpit/orders/{id:\d+}/cancel", self.partner_order_cancel)
        r.add_post(r"/api/sportpit/orders/{id:\d+}/{action:freeze|unfreeze|transfer|sell}", self.partner_order_action)
        r.add_get(r"/api/sportpit/sales/{id:\d+}", self.partner_sale)
        r.add_post(r"/api/sportpit/sales/{id:\d+}/{action:ask|quit|accept|decline|withdraw}", self.partner_sale_action)
        r.add_get("/api/admin/sportpit", self.admin_sportpit)
        r.add_post("/api/admin/sportpit/accounts", self.admin_partner_account)  # who signs in to the partners' panel
        r.add_post(r"/api/admin/sportpit/accounts/{id:\d+}/reset", self.admin_partner_account_reset)
        r.add_delete(r"/api/admin/sportpit/accounts/{id:\d+}", self.admin_partner_account_delete)
        r.add_post("/api/admin/sportpit", self.admin_sportpit_save)
        r.add_get("/api/admin/nutrition", self.admin_nutrition)  # the admins' statistics page
        r.add_get("/api/admin/sportfit", self.admin_sportfit)    # the programs' prices, on sale, the menu file
        r.add_post("/api/admin/sportfit", self.admin_sportfit_save)
        r.add_post("/api/admin/sportfit/menu", self.admin_sportfit_menu)
        r.add_delete("/api/admin/sportfit/menu", self.admin_sportfit_menu)
        if self.cfg.payme_enabled:
            r.add_post("/payme", self.payme_rpc)  # Payme's own Basic auth, not initData
        if self.cfg.nutrition_payme_enabled:
            r.add_post("/payme/nutrition", self.nutrition_payme_rpc)
        if self.partner_payme:
            r.add_post("/payme/partner/{code}", self.partner_payme_rpc)
        self.panel.routes(r)  # partner.repass.uz's API
        self.admin.routes(r, {  # admin.repass.uz's
            "nutrition": self.admin_nutrition, "sportfit": self.admin_sportfit, "sportfit_save": self.admin_sportfit_save,
            "sportpit": self.admin_sportpit, "sportpit_save": self.admin_sportpit_save, "account": self.admin_partner_account,
            "account_reset": self.admin_partner_account_reset, "account_delete": self.admin_partner_account_delete})
        return app

    @web.middleware
    async def errors_mw(self, request: web.Request, handler):
        try:
            return await handler(request)
        except ApiError as e:
            body = {"error": e.code, "message": e.message}
            if e.field:
                body["field"] = e.field
            return web.json_response(body, status=e.status)
        except web.HTTPException as e:
            if not request.path.startswith("/api/"):
                raise
            return web.json_response({"error": "http", "message": e.reason}, status=e.status)
        except Exception:  # noqa: BLE001
            log.exception("webapp request failed: %s %s", request.method, request.path)
            ctx = request.get(CTX)
            message = ctx.t("common.error") if ctx else self.i18n.t(None, "app.err.network")
            return web.json_response({"error": "internal", "message": message}, status=500)

    @web.middleware
    async def auth_mw(self, request: web.Request, handler):
        if not request.path.startswith("/api/"):
            return await handler(request)
        scheme, _, init_data = request.headers.get("Authorization", "").partition(" ")
        denied = ApiError(401, "unauthorized", self.i18n.t(None, "app.err.auth"))
        if scheme.lower() == "session" and init_data:
            return await self._web_request(request, handler, init_data, denied)
        if scheme.lower() == "app" and init_data:  # the iPhone app
            ctx = await self.app.ctx(request, init_data)
            if ctx is None:
                raise denied
            request[CTX], request[SOURCE] = ctx, "ios"
            return await handler(request)
        if request.path.startswith("/api/app/"):  # the app's own: nobody else has a session to end or a phone to name
            raise denied
        if scheme.lower() != "tma" or not init_data:
            raise denied
        try:
            data = safe_parse_webapp_init_data(self.cfg.bot_token, init_data)
        except ValueError:
            raise denied from None
        age = (datetime.now(timezone.utc) - data.auth_date).total_seconds()
        tg_user = data.user
        if tg_user is None or tg_user.is_bot or not -300 <= age <= INIT_DATA_MAX_AGE:
            raise denied
        full_name = " ".join(x for x in (tg_user.first_name, tg_user.last_name) if x)
        user = await self.repo.touch_user(tg_user.id, tg_user.username, full_name, source="app")
        if user["lang"] is None:
            # Opened before choosing a language in the chat: follow the Telegram client language
            # for this request only — the bot will still ask once.
            user = {**user, "lang": "uz" if tg_user.language_code == "uz" else "ru", "lang_guessed": True}
        request[CTX] = Ctx(self.repo, self.i18n, self.cfg, user)
        request[SOURCE] = "app"
        return await handler(request)

    # ------------------------------------------------------------------ website sign-in
    def _session_sig(self, payload: str) -> str:
        key = hashlib.sha256(b"web-session:" + self.cfg.bot_token.encode()).digest()
        return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()

    def session_token(self, user_id: int, now: float | None = None) -> str:
        """``id.expires.signature``: nothing stored on the server; a new bot token signs everyone out."""
        expires = int((now if now is not None else datetime.now(timezone.utc).timestamp()) + SESSION_DAYS * 86400)
        payload = f"{int(user_id)}.{expires}"
        return f"{payload}.{self._session_sig(payload)}"

    def session_user(self, token: str) -> int | None:
        uid, _, rest = token.partition(".")
        expires, _, sig = rest.partition(".")
        if not (uid.isdigit() and expires.isdigit() and sig):
            return None
        if not hmac.compare_digest(sig, self._session_sig(f"{uid}.{expires}")):
            return None
        if int(expires) < datetime.now(timezone.utc).timestamp():
            return None
        return int(uid)

    def check_login(self, data: dict[str, Any]) -> dict[str, Any] | None:
        """The Login Widget's answer, checked as Telegram says: HMAC-SHA256 of the sorted fields, keyed with
        SHA256(bot token). None when it is forged, too old or not what the widget sends."""
        if not isinstance(data.get("hash"), str) or not set(data) <= LOGIN_FIELDS:
            return None
        if any(not isinstance(v, (str, int)) or isinstance(v, bool) for v in data.values()):
            return None
        check = "\n".join(f"{k}={data[k]}" for k in sorted(data) if k != "hash")
        secret = hashlib.sha256(self.cfg.bot_token.encode()).digest()
        if not hmac.compare_digest(data["hash"], hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()):
            return None
        try:
            uid, auth_date = int(data["id"]), int(data["auth_date"])
        except (KeyError, ValueError):
            return None
        age = datetime.now(timezone.utc).timestamp() - auth_date
        if uid <= 0 or not -300 <= age <= LOGIN_MAX_AGE:
            return None
        return {**data, "id": uid}

    async def auth_bot(self, request: web.Request) -> web.Response:
        """The bot the Login Widget signs in with (its domain is set in @BotFather → /setdomain)."""
        try:
            username = (await self.bot.me()).username
        except TelegramAPIError:
            username = None
        if not username:
            raise ApiError(503, "unavailable", self.i18n.t(None, "app.err.network"))
        return web.json_response({"bot": username, "app_store": self.cfg.app_store_url}, headers={"Cache-Control": "no-store"})

    async def auth_telegram(self, request: web.Request) -> web.Response:
        tg_user = self.check_login(await self._json(request))
        if tg_user is None:
            raise ApiError(401, "unauthorized", self.i18n.t(None, "app.err.auth"))
        full_name = " ".join(str(tg_user[k]) for k in ("first_name", "last_name") if tg_user.get(k))
        await self.repo.touch_user(tg_user["id"], tg_user.get("username"), full_name, source="web")
        return web.json_response({"token": self.session_token(tg_user["id"])}, headers={"Cache-Control": "no-store"})

    async def _web_request(self, request: web.Request, handler, token: str, denied: ApiError):
        uid = self.session_user(token)
        user = await self.repo.get_user(uid) if uid else None
        if user is None:
            raise denied
        await self.repo.visit(uid, "web")
        if user["lang"] is None:  # never chose one in the chat: the browser's language, for this request only
            accept = request.headers.get("Accept-Language", "").lower()
            user = {**user, "lang": "uz" if accept.startswith("uz") else "ru", "lang_guessed": True}
        request[CTX] = Ctx(self.repo, self.i18n, self.cfg, user)
        request[SOURCE] = "web"
        return await handler(request)

    @staticmethod
    async def _json(request: web.Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            raise ApiError(400, "bad_request", "Bad request")
        return body

    def _sign(self, user_id: int, file_id: str) -> str:
        key = hashlib.sha256(b"screenshot:" + self.cfg.bot_token.encode()).digest()
        return hmac.new(key, f"{user_id}:{file_id}".encode(), hashlib.sha256).hexdigest()[:32]

    async def _notify_admins(self, ctx: Ctx, key: str, listing_id: int, action: str = "open", **fmt: Any) -> None:
        await self.notifier.admins(ctx, lambda a: (
            a.t(key, id=listing_id, **fmt),
            kb([btn(a.t("admin.open_btn", id=listing_id), AdmCb(action=action, id=listing_id))]),
        ))

    # ------------------------------------------------------------------ pages
    async def legal(self, request: web.Request) -> web.Response:
        """The public offer, the user agreement or the privacy policy, with the requisites from the settings."""
        doc = request.path.strip("/")
        lang = request.query.get("lang", "ru")
        lang = lang if lang in LANGS else "ru"
        body = (LEGAL_DIR / f"{doc}.{lang}.html").read_text(encoding="utf-8")
        missing = "[не указано]" if lang == "ru" else "[кўрсатилмаган]"
        c = self.cfg
        values = {"LEGAL_NAME": c.legal_name, "LEGAL_INN": c.legal_inn, "LEGAL_ADDRESS": c.legal_address,
                  "LEGAL_BANK": c.legal_bank, "LEGAL_ACCOUNT": c.legal_account, "LEGAL_MFO": c.legal_mfo,
                  "LEGAL_PHONE": c.legal_phone, "LEGAL_EMAIL": c.legal_email, "EFFECTIVE_DATE": c.legal_date,
                  "FEE": fmt_money(c.listing_fee), "OPERATOR": c.operator,
                  "COMMISSION": str(c.commission_percent),
                  "INSTALLMENT_FEE": fmt_money(c.installment_fee), "SAFE_FEE": fmt_money(c.safe_fee)}
        for key, value in values.items():
            if not value:  # a requisite not given: its own line goes, a mention inside a sentence is marked
                body = re.sub(r"<p>[^<]*\{\{" + key + r"\}\}[^<]*</p>\n?", "", body)
            body = body.replace("{{" + key + "}}", html.escape(value) if value else missing)
        # the documents link to each other as «offer» / «terms»: keep the language
        body = body.replace('href="offer"', f'href="offer?lang={lang}"').replace('href="terms"', f'href="terms?lang={lang}"')
        title = self.i18n.t(lang, f"legal.{doc}")
        return web.Response(text=LEGAL_PAGE.format(lang=lang, title=html.escape(title), body=body),
                            content_type="text/html", headers={"Cache-Control": "no-cache"})

    async def index(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(STATIC_DIR / "index.html", headers={
            "Cache-Control": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        })

    async def payme_rpc(self, request: web.Request) -> web.Response:
        """Payme Merchant API. Always HTTP 200 with a JSON-RPC result or error, as Payme expects."""
        answer = await self.payme.handle(await request.read(), request.headers.get("Authorization"))
        return web.json_response(answer)

    async def nutrition_payme_rpc(self, request: web.Request) -> web.Response:
        """«Питание»'s own Payme cash desk."""
        answer = await self.nutrition_payme.handle(await request.read(), request.headers.get("Authorization"))
        return web.json_response(answer)

    async def partner_payme_rpc(self, request: web.Request) -> web.Response:
        """A partner kitchen's own Payme cash desk."""
        desk = self.partner_payme.get(request.match_info["code"])
        if desk is None:
            raise web.HTTPNotFound()
        return web.json_response(await desk.handle(await request.read(), request.headers.get("Authorization")))

    # ------------------------------------------------------------------ profile
    async def _bootstrap(self, ctx: Ctx) -> dict[str, Any]:
        today = today_local()
        texts = {k: v for k, v in self.i18n.texts[ctx.lang].items() if k.startswith(CLIENT_TEXT_PREFIXES)}
        return {
            "lang": ctx.lang,
            "langs": [{"code": code, "name": self.i18n.t(code, f"lang.{code}")} for code in LANGS],
            "texts": texts,
            "vars": {"operator": self.cfg.operator, "fee": self.cfg.listing_fee if self.cfg.fee_enabled else 0,
                     "fee_text": ctx.fee_text(), "instagram": self.cfg.instagram_url,
                     "promo_enabled": self.cfg.promo_enabled, "auto_price": self.cfg.auto_price,
                     "discount": DISCOUNT_PERCENT, "long_discount": LONG_DISCOUNT_PERCENT, "shot_required": self.cfg.screenshot_required,
                     "ocr": self.ocr_on, "clubs": [{"code": k, "name": v} for k, v in CLUBS.items()],
                     "pay_manual": self.cfg.fee_manual and self.cfg.fee_enabled,
                     "commission": self.cfg.commission_percent, "promo_commission": self.cfg.promo_commission_percent,
                     "installment_fee": self.cfg.installment_fee, "safe_fee": self.cfg.safe_fee,
                     "listings_max": self.repo.listings_max,  # one listing at a time
                     "boost": boost.price_list(), "pay_mode": self.cfg.pay_mode},
            "offers_waiting": await self._waiting(ctx),  # the dot on the «My» tab
            "favorites": [r["id"] for r in (await self.repo.favorites(ctx.user_id))[0]],  # whose hearts are on
            "support_url": self.cfg.support_url,
            "group_url": self.cfg.group_url,  # the official Telegram group; empty: not shown
            "has_app": await self.repo.has_app(ctx.user_id),  # signed in to the iPhone app: also given a button to open it
            "app_store_url": self.cfg.app_store_url,  # the iPhone app; empty: not shown
            "cities": list(CITIES),
            "is_admin": ctx.user_id in self.cfg.admin_ids,  # the statistics page; the API checks it again
            "sportfit": await self._sportfit_shown(),  # our own programs; hidden: «Питание» is the partners'
            "user": {"name": ctx.user.get("contact_name") or ctx.user.get("tg_name") or "",
                     "phone": ctx.user.get("contact_phone") or "", "username": ctx.user.get("username") or ""},
            "limits": {
                "price_min": PRICE_MIN, "price_max": PRICE_MAX, "desc_max": DESC_MAX,
                "tariff_max": TARIFF_MAX, "name_max": NAME_MAX,
                "date_min": today.isoformat(), "date_max": f"{today.year + MAX_YEARS_AHEAD}-12-31",
                "start_min": f"{today.year - MAX_YEARS_BACK}-01-01", "start_max": today.isoformat(),
                "plans": list(TARIFF_PLANS),
            },
        }

    async def bootstrap(self, request: web.Request) -> web.Response:
        self.prices.refresh_soon()  # the seller may be about to list: today's 1Fit prices get ready
        ctx, device = request[CTX], request.query.get("device")
        if device in self.repo.DEVICES and request[SOURCE] != "ios":
            await self.repo.save_device(ctx.user_id, device)
        return web.json_response(await self._bootstrap(ctx))

    async def save_phone(self, request: web.Request) -> web.Response:
        """``response``: what Telegram gives the page when the number is shared, signed like initData. ``phone``: typed
        where Telegram cannot share it (the website, an old client). Neither: has the bot received the contact yet?"""
        ctx, body = request[CTX], await self._json(request)
        phone = self._shared_phone(ctx, body["response"]) if isinstance(body.get("response"), str) else None
        if phone is None and "phone" in body:
            phone = self._field(ctx, "phone", normalize_phone, body["phone"])
        if phone:
            await self.repo.save_phone(ctx.user_id, phone)
        else:
            phone = (await self.repo.get_user(ctx.user_id) or {}).get("contact_phone")
        return web.json_response({"phone": phone or ""})

    def _shared_phone(self, ctx: Ctx, response: str) -> str | None:
        """The person's own number out of Telegram's signed answer; None when it is not that."""
        if not check_webapp_signature(self.cfg.bot_token, response):
            return None
        try:
            contact = json.loads(dict(parse_qsl(response))["contact"])
            return normalize_phone(contact["phone_number"]) if contact.get("user_id") == ctx.user_id else None
        except (KeyError, ValueError, TypeError, AttributeError, ValidationError):
            return None

    async def set_lang(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        lang = (await self._json(request)).get("lang")
        if lang not in LANGS:
            raise ApiError(400, "bad_lang", "Unknown language")
        await self.repo.set_lang(ctx.user_id, lang)
        ctx.user["lang"] = lang
        return web.json_response(await self._bootstrap(ctx))

    # ------------------------------------------------------------------ catalog
    async def catalog(self, request: web.Request) -> web.Response:
        q = request.query
        city = q.get("city", "")
        if city and city not in CITIES + LEGACY_CITIES:
            city = ""
        try:
            offset = max(0, int(q.get("offset", "0")))
            limit = min(CATALOG_PAGE_MAX, max(1, int(q.get("limit", "20"))))
        except ValueError:
            raise ApiError(400, "bad_request", "Bad request") from None
        club = q.get("club", "")
        if club not in CLUBS:
            club = ""
        pay = q.get("pay", "")  # how to pay: inst (month by month) | full (all at once only)
        if pay not in Repo.PAY_FILTERS:
            pay = ""
        rows, total = await self.repo.catalog(city or None, limit, offset, club=club or None, pay=pay or None)
        cities = await self.repo.catalog_cities()
        clubs = await self.repo.catalog_clubs()
        return web.json_response({
            "items": [public_view(r, self.repo) for r in rows],
            # the VIP block above the list: whatever the filter, with the first page only
            "vip": [public_view(r, self.repo) for r in await self.repo.catalog_vip()] if offset == 0 else [],
            "food": await self._partner_sales(request[CTX]) if offset == 0 else [],  # remaining days at a kitchen, on sale
            "total": total,
            "city": city,
            "club": club,
            "pay": pay,
            "cities": [{"code": code, "count": n} for code, n in cities],
            "clubs": [{"code": code, "count": n} for code, n in clubs],
        })

    # ------------------------------------------------------------------ the landing page, read only
    @staticmethod
    def _public(data: dict[str, Any]) -> web.Response:
        """Public data for another site: anyone may read it (CORS), a minute in a cache."""
        return web.json_response(data, headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=60"})

    async def public_catalog(self, request: web.Request) -> web.Response:
        """The catalog as repass.uz shows it: the VIP ones first, then the list; a click opens the listing in the bot."""
        rows, total = await self.repo.catalog(None, PUBLIC_CATALOG_MAX, 0)
        vip = await self.repo.catalog_vip()
        seen = {r["id"] for r in vip}

        def view(r: dict[str, Any]) -> dict[str, Any]:
            v = public_view(r, self.repo)
            v.pop("description", None)  # the seller's own words stay in the bot
            return v
        return self._public({"items": [view(r) for r in vip] + [view(r) for r in rows if r["id"] not in seen],
                             "total": total})

    @staticmethod
    def _program(p: nutr.Program, variant: str = "a") -> dict[str, Any]:
        """A SportFit program for a page: what it is, its macros, on sale or not, and its prices for 3 / 7 / 14 days."""
        return {"code": p.code, "kcal": p.kcal, "meals": p.meals, "protein": p.protein, "fat": p.fat, "carbs": p.carbs,
                "fruit_g": p.fruit_g, "fiber": p.fiber, "active": p.active, "workday": p.workday,
                "preliminary": p.preliminary, "photo": p.photo, "menu": bool(p.menu and sportfit.MENU.days(p.menu)),
                "per_day": nutr.price(p, 3, variant)["per_day"],
                "prices": {str(d): nutr.price(p, d, variant) for d in nutr.DAYS}}

    async def public_nutrition(self, request: web.Request) -> web.Response:
        """The meal programs on sale with their usual prices (never the A/B test's): names and words in Russian, as the
        site is."""
        t = lambda key: self.i18n.t("ru", key)  # noqa: E731
        return self._public({
            "programs": [{**self._program(p), "name": t(f"nutr.p.{p.code}.name"), "desc": t(f"nutr.p.{p.code}.desc")}
                         for p in nutr.PROGRAMS.values() if p.active],
            "days": [{"days": d, "discount": pct} for d, pct in nutr.DAYS.items()],
            "renew": {"days": nutr.RENEW_DAYS, "discount": nutr.DAYS[nutr.RENEW_DAYS]},
        })

    async def public_partners(self, request: web.Request) -> web.Response:
        """The partner kitchens, their programs with the usual offers, and the remaining days on sale (nothing about the
        people). ``sportfit``: our own programs are on show too."""
        views = []
        for p in partners.on_show(await self._partners()):
            view = partners.public(p)
            if view["orders"]:
                view["programs"] = [{**x, "quotes": [partners.quote(p, x["price"], d, False) for d in partners.brand(p)["deals"]]
                                     if x["price"] else []} for x in view["programs"]]
            views.append(view)
        nobody = Ctx(self.repo, self.i18n, self.cfg, {"id": 0, "lang": "ru"})
        keep = ("id", "partner_name", "program", "kcal", "days", "price", "total", "full", "off", "end", "logo", "photo")
        return self._public({"partners": views, "sportfit": await self._sportfit_shown(),
                             "sales": [{k: s[k] for k in keep} for s in await self._partner_sales(nobody)]})

    # ------------------------------------------------------------------ alerts
    async def favorites(self, request: web.Request) -> web.Response:
        rows, gone = await self.repo.favorites(request[CTX].user_id)
        return web.json_response({"items": [public_view(r, self.repo) for r in rows], "gone": gone})

    async def set_favorite(self, request: web.Request) -> web.Response:
        """The heart on a listing: ``on`` true or false. Taking it off works for a listing that is no longer on sale."""
        ctx, listing_id = request[CTX], int(request.match_info["id"])
        on = (await self._json(request)).get("on")
        if not isinstance(on, bool):
            raise ApiError(400, "bad_request", "Bad request")
        if on:
            listing = await self.repo.get_listing(listing_id)
            if not (self.repo.is_available(listing) or self.repo.is_sold_shown(listing)):
                raise ApiError(404, "not_available", ctx.t("common.not_available"))
        await self.repo.set_favorite(ctx.user_id, listing_id, on)
        return web.json_response({"ok": True})

    async def _alerts(self, ctx: Ctx) -> web.Response:
        rows = await self.repo.user_alerts(ctx.user_id)
        return web.json_response({"items": [{"id": r["id"], "club": r["club"], "city": r["city"], "max_price": r["max_price"]}
                                            for r in rows],
                                  "max": Repo.ALERTS_MAX})

    async def alerts(self, request: web.Request) -> web.Response:
        """«Tell me when one appears»: the buyer's clubs, cities and top prices; the bot writes in the chat."""
        return await self._alerts(request[CTX])

    async def save_alert(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        body = await self._json(request)
        city = body.get("city") or ""
        if city and city not in CITIES + LEGACY_CITIES:
            raise ApiError(400, "bad_city", ctx.t("app.err.city"), "city")
        club = body.get("club") or ""
        if club and club not in CLUBS:
            raise ApiError(400, "bad_club", ctx.t("app.err.club"), "club")
        max_price = None
        if body.get("max_price") not in (None, ""):  # empty: any price
            try:
                max_price = parse_price(str(body["max_price"]))
            except ValidationError as e:
                raise ApiError(400, e.code, ctx.t(f"err.{e.code}"), "max_price") from None
        try:
            await self.repo.save_alert(ctx.user_id, city, max_price, club)
        except RepoError:
            raise ApiError(409, "limit", ctx.t("alert.limit", max=Repo.ALERTS_MAX)) from None
        return await self._alerts(ctx)

    async def delete_alert(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        await self.repo.delete_alert(int(request.match_info["id"]), ctx.user_id)
        return await self._alerts(ctx)

    # ------------------------------------------------------------------ nutrition («Питание»: orders)
    async def _nutr_variant(self, request: web.Request) -> str:
        """The person's price group; the moment it is given is recorded, to see how the groups were filled."""
        ctx = request[CTX]
        variant, new = await self.repo.nutrition_variant(ctx.user_id, self.cfg.nutrition_ab)
        if new:
            await self.repo.nutrition_event(ctx.user_id, nutr.E_VARIANT, lang=ctx.lang, source=request[SOURCE],
                                            variant=variant)
        return variant

    async def nutrition(self, request: web.Request) -> web.Response:
        """The programs with the prices of the person's group: opening the section is the funnel's first step."""
        ctx = request[CTX]
        variant = await self._nutr_variant(request)
        await self.repo.nutrition_event(ctx.user_id, nutr.E_OPENED, lang=ctx.lang, source=request[SOURCE], variant=variant)
        programs = [self._program(p, variant) for p in nutr.PROGRAMS.values()]
        desk = nutrition_desk(self.cfg)
        return web.json_response({
            "programs": programs,
            "halal_verified": sportfit.MENU.halal_verified,
            "extras": [{"code": x["code"], "price": x["price"]} for x in sportfit.extras_on_sale()],
            "days": [{"days": d, "discount": pct} for d, pct in nutr.DAYS.items()],
            "districts": list(nutr.DISTRICTS), "delivery": list(nutr.DELIVERY), "payments": list(nutr.PAYMENTS),
            "photos": nutr.PHOTOS,
            "allergies_max": nutr.ALLERGIES_MAX, "address_max": nutr.ADDRESS_MAX,
            "payme": self.cfg.nutrition_payme_enabled,  # «at once» opens Payme's page; without it the operator takes the money
            "starts": [d.isoformat() for d in nutr.start_choices()],
            "orders": len(await self.repo.nutrition_orders_of(ctx.user_id)),
            # auto-renewal: the next RENEW_DAYS, charged from a card saved at Payme (``cards``: the page sends the
            # card straight to Payme with the desk's id), or paid by a link when cards are off
            "renew": {"days": nutr.RENEW_DAYS, "discount": nutr.DAYS[nutr.RENEW_DAYS], "at": "%02d:%02d" % nutr.RENEW_AT},
            "cards": {"url": SUBSCRIBE_API_TEST if desk.test else SUBSCRIBE_API, "id": desk.merchant_id}
                     if self.cfg.nutrition_cards_enabled else None,
        })

    def _nutr_pick(self, ctx: Ctx, body: dict[str, Any]) -> tuple[nutr.Program, int]:
        program = nutr.PROGRAMS.get(body.get("program"))
        if program is None:
            raise ApiError(400, "bad_program", ctx.t("app.nutr.err.program"), "program")
        if not program.active:  # «в разработке»: shown, never sold
            raise ApiError(409, "not_on_sale", ctx.t("app.nutr.err.not_on_sale"), "program")
        days = body.get("days")
        if isinstance(days, bool) or days not in nutr.DAYS:
            raise ApiError(400, "bad_days", ctx.t("app.nutr.err.days"), "days")
        return program, days

    async def nutrition_event(self, request: web.Request) -> web.Response:
        """The middle of the funnel, as the page reports it: a program looked at, «Order» pressed."""
        ctx = request[CTX]
        body = await self._json(request)
        event = nutr.CLIENT_EVENTS.get(body.get("event"))
        if event is None:
            raise ApiError(400, "bad_event", "Bad request")
        program, days = self._nutr_pick(ctx, {"program": body.get("program"), "days": body.get("days") or 7})
        variant = await self._nutr_variant(request)
        await self.repo.nutrition_event(ctx.user_id, event, lang=ctx.lang, source=request[SOURCE], variant=variant,
                                        program=program.code, days=days if event == nutr.E_CLICKED else None)
        return web.json_response({"ok": True})

    def _nutr_person(self, ctx: Ctx, body: dict[str, Any]) -> dict[str, str]:
        """Who gets the food and where: checked, as it will be stored."""
        try:
            name = parse_name(body.get("name"))
        except ValidationError as e:
            raise ApiError(400, e.code, ctx.t(f"err.{e.code}"), "name") from None
        try:
            phone = normalize_phone(body.get("phone"))
        except ValidationError as e:
            raise ApiError(400, e.code, ctx.t(f"err.{e.code}"), "phone") from None
        district = body.get("district")
        if district not in nutr.DISTRICTS:
            raise ApiError(400, "bad_district", ctx.t("app.nutr.err.district"), "district")
        lat = lng = None
        loc = body.get("location")
        if loc is not None:  # the point on the map: in and around Tashkent
            try:
                lat, lng = float(loc["lat"]), float(loc["lng"])
            except (TypeError, KeyError, ValueError):
                raise ApiError(400, "bad_location", ctx.t("app.nutr.err.location"), "location") from None
            south, north, west, east = nutr.AREA
            if not (south <= lat <= north and west <= lng <= east):
                raise ApiError(400, "far_location", ctx.t("app.nutr.err.far"), "location")
            lat, lng = round(lat, 6), round(lng, 6)
        address = " ".join(str(body.get("address") or "").split())
        if lat is None and len(address) < 5:  # no point: the words must say where
            raise ApiError(400, "no_location", ctx.t("app.nutr.err.location"), "location")
        if len(address) > nutr.ADDRESS_MAX:
            raise ApiError(400, "too_long", ctx.t("app.nutr.err.too_long", max=nutr.ADDRESS_MAX), "address")
        return {"name": name, "phone": phone, "district": district, "address": address, "lat": lat, "lng": lng}

    async def nutrition_lead(self, request: web.Request) -> web.Response:
        """An order. The price is worked out here, from the person's group, never taken from the page. Paid at once:
        Payme's page (``pay_url``) when «Питание»'s cash desk is set up, else the operator takes the money;
        instalments: the operator arranges them in Uzum Nasiya. The admins hear of it either way."""
        ctx = request[CTX]
        body = await self._json(request)
        program, days = self._nutr_pick(ctx, body)
        person = self._nutr_person(ctx, body)
        delivery = body.get("delivery_time")
        if delivery not in nutr.DELIVERY:
            raise ApiError(400, "bad_delivery", ctx.t("app.nutr.err.delivery"), "delivery_time")
        starts = [d.isoformat() for d in nutr.start_choices()]
        if body.get("start_date") not in starts:
            raise ApiError(400, "bad_start", ctx.t("app.nutr.err.start"), "start_date")
        pay = body.get("payment_pref")
        if pay not in nutr.PAYMENTS:
            raise ApiError(400, "bad_payment", ctx.t("app.nutr.err.payment"), "payment_pref")
        allergies = " ".join(str(body.get("allergies") or "").split())
        if len(allergies) > nutr.ALLERGIES_MAX:
            raise ApiError(400, "too_long", ctx.t("app.nutr.err.allergies", max=nutr.ALLERGIES_MAX), "allergies")
        if await self.repo.nutrition_leads_today(ctx.user_id) >= nutr.LEADS_PER_DAY:
            raise ApiError(429, "too_many", ctx.t("app.nutr.err.too_many"))
        variant = await self._nutr_variant(request)
        p = nutr.price(program, days, variant)
        source = request[SOURCE]
        order = await self.repo.add_nutrition_lead(ctx.user_id, {
            "program": program.code, "days": days, "price_per_day": p["per_day"], "total": p["total"], **person,
            "delivery_time": delivery, "allergies": allergies, "payment_pref": pay, "variant": variant, "lang": ctx.lang,
            "source": source, "start_date": body["start_date"], "status": nutr.UNPAID,
            "renew": int(body.get("renew") is True)})
        await self.repo.nutrition_event(ctx.user_id, nutr.E_LEAD, lang=ctx.lang, source=source, variant=variant,
                                        program=program.code, days=days, payload={"payment_pref": pay, "lead": order["id"]})
        await self.notifier.admins(ctx, lambda a: nutrition_lead_note(a, order, ctx.user))
        view = await self._order_view(ctx, order)
        return web.json_response({"ok": True, "id": order["id"], "total": p["total"], "order": view}, status=201)

    async def _card_needed(self, order: dict[str, Any]) -> bool:
        """Renews from a saved card, and none is saved: the first payment is made with the card, to save it."""
        return (self.cfg.nutrition_cards_enabled and bool(order["renew"]) and not order["renewed_to"]
                and order["status"] in (nutr.UNPAID, nutr.ACTIVE)
                and not await self.repo.nutrition_card(order["user_id"]))

    async def _pay_url(self, ctx: Ctx, order: dict[str, Any]) -> str | None:
        if order["status"] != nutr.UNPAID or not self.cfg.nutrition_payme_enabled:
            return None
        if await self._card_needed(order):  # paid in the page, through the card form
            return None
        return checkout_url(self.cfg, order["id"], order["total"], ctx.lang, await bot_link(self.bot),
                            desk=nutrition_desk(self.cfg))

    async def _order_view(self, ctx: Ctx, order: dict[str, Any], with_url: bool = True) -> dict[str, Any]:
        changes = await self.repo.nutrition_changes(order["id"])
        card = await self.repo.nutrition_card(order["user_id"]) if self.cfg.nutrition_cards_enabled else None
        st = nutr.order_state(order, changes)
        iso = lambda d: d.isoformat() if d else None  # noqa: E731
        pending = st["pending"]
        return {
            **{k: order[k] for k in ("id", "program", "days", "total", "price_per_day", "name", "phone", "district",
                                     "address", "delivery_time", "allergies", "payment_pref", "created_at", "paid_at",
                                     "lat", "lng")},
            "transferred": bool(order["transferred"]), "trial": nutr.is_trial(order),
            "status": st["status"], "start": iso(st["start"]), "end": iso(st["end"]),
            "delivered": st["delivered"], "left": [d.isoformat() for d in st["left"]],
            "freezes": [{"from": f.isoformat(), "to": t.isoformat(), "days": n} for f, t, n in st["freezes"]],
            "pending": {"kind": pending["kind"], **pending["payload"]} if pending else None,
            "can_cancel": st["can_cancel"], "can_freeze": st["can_freeze"], "can_transfer": st["can_transfer"],
            "payme": self.cfg.nutrition_payme_enabled,
            "pay_url": await self._pay_url(ctx, order) if with_url else None,
            # auto-renewal: on, what the next period costs and when it is decided; the saved card
            "renew": st["renew"] or (bool(order["renew"]) and order["status"] == nutr.UNPAID),
            "can_renew": st["can_renew"], "renew_days": nutr.RENEW_DAYS,
            "renew_total": nutr_msgs.renewal_price(order)["total"], "renew_at": "%02d:%02d" % nutr.RENEW_AT,
            "renew_of": order["renew_of"], "renewed_to": order["renewed_to"],
            "card": (card or {}).get("number"), "card_needed": await self._card_needed(order),
        }

    async def _own_order(self, request: web.Request) -> dict[str, Any]:
        ctx = request[CTX]
        order = await self.repo.nutrition_order(int(request.match_info["id"]))
        if not order or order["user_id"] != ctx.user_id or order["status"] == "new":
            raise ApiError(404, "not_found", ctx.t("app.nutr.err.no_order"))
        return order

    async def nutrition_orders(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        return web.json_response({"items": [await self._order_view(ctx, o, with_url=False)
                                            for o in await self.repo.nutrition_orders_of(ctx.user_id)]})

    async def nutrition_order(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        return web.json_response({"order": await self._order_view(ctx, await self._own_order(request))})

    async def nutrition_order_action(self, request: web.Request) -> web.Response:
        """pay: Payme's page again; cancel: an order not paid yet; freeze {from, days} and transfer {name, phone,
        district, address}: asked for, an admin confirms (the rules in ``nutrition.freeze_problem``)."""
        ctx = request[CTX]
        order = await self._own_order(request)
        action = request.match_info["action"]
        state = nutr.order_state(order, await self.repo.nutrition_changes(order["id"]))
        if action == "pay":
            url = await self._pay_url(ctx, order)
            if not url:
                raise ApiError(409, "not_payable", ctx.t("app.nutr.err.not_payable"))
            return web.json_response({"url": url})
        if action == "cancel":
            if not state["can_cancel"] or not await self.repo.nutrition_cancel(order["id"]):
                raise ApiError(409, "not_now", ctx.t("app.nutr.err.not_now"))
            order = await self.repo.nutrition_order(order["id"])
            await self.notifier.admins(ctx, lambda a: (a.t("admin.n.nutr_cancelled", id=order["id"]), kb(
                [btn(a.t("admin.nutr.btn.open"), AdmCb(action="no", id=order["id"]))])))
            return web.json_response({"order": await self._order_view(ctx, order)})
        body = await self._json(request)
        if action == "freeze":
            try:
                start = date.fromisoformat(str(body.get("from")))
            except ValueError:
                raise ApiError(400, "bad_from", ctx.t("app.nutr.err.freeze_from"), "from") from None
            days = body.get("days")
            if isinstance(days, bool) or not isinstance(days, int):
                raise ApiError(400, "bad_days", ctx.t("app.nutr.err.freeze_days"), "days")
            problem = nutr.freeze_problem(state, start, days)
            if problem:
                field = {"from": "from", "days": "days"}.get(problem)
                raise ApiError(409 if field is None else 400, problem, ctx.t(f"app.nutr.err.freeze_{problem}"), field)
            payload: dict[str, Any] = {"from": start.isoformat(), "days": days}
        else:
            if not state["can_transfer"]:
                raise ApiError(409, "not_now", ctx.t("app.nutr.err.not_now"))
            payload = self._nutr_person(ctx, body)
        change = await self.repo.add_nutrition_change(order["id"], ctx.user_id, action, payload)
        if change is None:
            raise ApiError(409, "pending", ctx.t("app.nutr.err.pending"))
        await self.notifier.admins(ctx, lambda a: nutr_msgs.change_note(a, change, order, ctx.user))
        return web.json_response({"order": await self._order_view(ctx, order)})

    async def nutrition_card(self, request: web.Request) -> web.Response:
        """{token}: Payme's token of the card the page saved there (cards.create + cards.verify). Checked with Payme
        and kept; an order waiting for its money is then paid with it. A refused charge leaves the order unpaid
        (Payme's page still pays it)."""
        ctx = request[CTX]
        order = await self._own_order(request)
        if not self.cfg.nutrition_cards_enabled:
            raise ApiError(409, "no_cards", ctx.t("app.nutr.err.no_cards"))
        token = str((await self._json(request)).get("token") or "").strip()
        if not token or len(token) > 2000:
            raise ApiError(400, "bad_token", ctx.t("app.nutr.err.card"))
        api = payme_subscribe.client(self.cfg, ctx.lang)
        try:
            card = await api.check_card(token)
        except SubscribeError as e:
            raise ApiError(400, "bad_card", e.message) from None
        if not card.verify or not card.recurrent:
            raise ApiError(400, "bad_card", ctx.t("app.nutr.err.card_recurrent"))
        old = await self.repo.nutrition_card(ctx.user_id)
        await self.repo.save_nutrition_card(ctx.user_id, card.token, card.number, card.expire)
        if old and old["token"] != card.token:
            await api.remove_card(old["token"])
        if order["status"] == nutr.UNPAID:
            try:
                rid = await api.charge(order["id"], order["total"], nutr_msgs.order_title(self.i18n.t, order), card.token)
            except SubscribeError as e:
                raise ApiError(402, "charge_failed", ctx.t("app.nutr.err.charge", why=e.message)) from None
            paid = await self.repo.nutrition_pay(order["id"], f"subscribe:{rid}", nutr.earliest_day())
            if paid:
                await nutr_msgs.announce_order_paid(self.notifier, ctx, paid)
        return web.json_response({"order": await self._order_view(ctx, await self.repo.nutrition_order(order["id"]))})

    async def nutrition_renew(self, request: web.Request) -> web.Response:
        """{on}: auto-renewal of the subscription this order belongs to. Off stops the next periods only."""
        ctx = request[CTX]
        order = await nutr_msgs.latest(ctx, await self._own_order(request))
        on = (await self._json(request)).get("on") is True
        if on:
            done = await nutr_msgs.renew_on(ctx, order)
            if done is None:
                raise ApiError(409, "not_now", ctx.t("app.nutr.err.renew_closed"))
        else:
            done = await nutr_msgs.renew_off(self.notifier, ctx, order, ctx.user_id)
            if done is None:
                raise ApiError(409, "not_now", ctx.t("app.nutr.err.not_now"))
            await nutr_msgs.announce_renew_off(self.notifier, ctx, done, by_admin=False)
        return web.json_response({"order": await self._order_view(ctx, await self.repo.nutrition_order(order["id"]))})

    async def nutrition_menu(self, request: web.Request) -> web.Response:
        """A program's 14 days: each day's totals and its dishes (weight, calories, macros, what is in it, allergens)."""
        ctx = request[CTX]
        view = sportfit.menu_view(request.match_info["code"], ctx.lang)
        if view is None:
            raise ApiError(404, "no_menu", ctx.t("app.nutr.err.no_menu"))
        return web.json_response(view)

    async def nutrition_fit(self, request: web.Request) -> web.Response:
        """The questionnaire's answers → the estimated need and the nearest program. The answers are not kept."""
        ctx = request[CTX]
        try:
            answers = FitAnswers.parse(await self._json(request))
        except FitError as e:
            raise ApiError(400, "bad_answer", ctx.t("app.fit.err"), e.field) from None
        return web.json_response(fit_recommend(answers))

    def _admin(self, ctx: Ctx) -> None:
        if ctx.user_id not in self.cfg.admin_ids:
            raise ApiError(403, "forbidden", ctx.t("app.err.forbidden"))

    def _sportfit_state(self) -> dict[str, Any]:
        m = sportfit.MENU.data
        return {"programs": [{"code": p.code, "price": p.price_per_day, "default_price": d.price_per_day, "active": p.active,
                              "menu": bool(p.menu and sportfit.MENU.days(p.menu)), "preliminary": p.preliminary}
                             for d, p in ((d, sportfit.PROGRAMS[d.code]) for d in sportfit.DEFAULTS)],
                "menu": {"status": m.get("status"), "schema": m.get("schema_version"), "recipes": len(m.get("recipes", {})),
                         "halal": m.get("halal_verification_status"), "allergens_verified": bool(m.get("allergen_labels_verified"))},
                "step": sportfit.PRICE_STEP, "min": sportfit.PRICE_MIN, "max": sportfit.PRICE_MAX}

    async def admin_sportfit(self, request: web.Request) -> web.Response:
        self._admin(request[CTX])
        return web.json_response(self._sportfit_state())

    async def admin_sportfit_save(self, request: web.Request) -> web.Response:
        """The programs' day prices and on sale / off; a program without a menu never goes on sale."""
        ctx = request[CTX]
        self._admin(ctx)
        body = await self._json(request)
        prices, active = body.get("prices") or {}, body.get("active") or {}
        if not isinstance(prices, dict) or not isinstance(active, dict):
            raise ApiError(400, "bad_request", "Bad request")
        for code, v in prices.items():
            if (code not in sportfit.PROGRAMS or isinstance(v, bool) or not isinstance(v, int)
                    or not sportfit.PRICE_MIN <= v <= sportfit.PRICE_MAX or v % sportfit.PRICE_STEP):
                raise ApiError(400, "bad_price", ctx.t("app.sfa.bad_price", step=fmt_money(sportfit.PRICE_STEP)), code)
        for code, v in active.items():
            if code not in sportfit.PROGRAMS or not isinstance(v, bool):
                raise ApiError(400, "bad_request", "Bad request")
            p = sportfit.PROGRAMS[code]
            if v and not (p.menu and sportfit.MENU.days(p.menu)):
                raise ApiError(409, "no_menu", ctx.t("app.sfa.no_menu"), code)
        saved = await self.repo.get_setting(sportfit.SETTINGS_KEY) or {}
        saved = {"prices": {**(saved.get("prices") or {}), **prices}, "active": {**(saved.get("active") or {}), **active}}
        await self.repo.set_setting(sportfit.SETTINGS_KEY, saved)
        sportfit.apply(saved)
        log.info("admin %s set SportFit prices %s, on sale %s", ctx.user_id, prices, active)
        return web.json_response(self._sportfit_state())

    async def admin_sportfit_menu(self, request: web.Request) -> web.Response:
        """A new menu file (the kitchen's JSON, as sportfit_14d.json), checked, then used at once; DELETE: back to the
        bundled one. Up to 2 MB, read by hand: the page's other requests stay under 64 KB."""
        ctx = request[CTX]
        self._admin(ctx)
        if request.method == "DELETE":
            await self.repo.set_setting(sportfit.MENU_KEY, None)
            sportfit.apply(await self.repo.get_setting(sportfit.SETTINGS_KEY), sportfit._read(sportfit.MENU_FILE))
            return web.json_response(self._sportfit_state())
        buf = bytearray()
        while chunk := await request.content.read(64 * 1024):
            buf += chunk
            if len(buf) > 2 * 1024 * 1024:
                raise ApiError(413, "too_big", ctx.t("app.sfa.too_big"))
        try:
            data = json.loads(bytes(buf).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "bad_menu", ctx.t("app.sfa.bad_menu", why="JSON")) from None
        why = sportfit.check_menu(data)
        if why:
            raise ApiError(400, "bad_menu", ctx.t("app.sfa.bad_menu", why=why))
        await self.repo.set_setting(sportfit.MENU_KEY, data)
        sportfit.apply(await self.repo.get_setting(sportfit.SETTINGS_KEY), data)
        log.info("admin %s uploaded a SportFit menu (%d recipes)", ctx.user_id, len(data["recipes"]))
        return web.json_response(self._sportfit_state())

    # ------------------------------------------------------------------ «Спортпит»: partner kitchens
    async def _sportfit_shown(self) -> bool:
        return await self.repo.get_setting(partners.SPORTFIT_KEY) is True

    async def _partners(self) -> list[dict[str, Any]]:
        return await self.repo.get_setting(partners.KEY) or []

    async def sportpit(self, request: web.Request) -> web.Response:
        """The partners on show and their programs; ``sportfit``: our own programs are shown too."""
        ctx = request[CTX]
        shown = await self._sportfit_shown()
        if not shown:  # else the programs' own request counts the visit
            await self.repo.nutrition_event(ctx.user_id, nutr.E_OPENED, lang=ctx.lang, source=request[SOURCE],
                                            variant=await self._nutr_variant(request))
        return web.json_response({"partners": [await self._partner_view(ctx, p) for p in partners.on_show(await self._partners())],
                                  "sportfit": shown, "sales": await self._partner_sales(ctx),
                                  "partner_orders": len(await self.repo.partner_orders_of(ctx.user_id)),
                                  "orders": len(await self.repo.nutrition_orders_of(ctx.user_id)),
                                  "comment_max": partners.COMMENT_MAX, "address_max": partners.ADDRESS_MAX})

    async def _partner_view(self, ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
        """A partner as a person sees it; one that is ordered from here: with the offers and what the form asks."""
        view = partners.public(p)
        if view["orders"]:
            used = await self.repo.partner_trial_used(p["id"], ctx.user_id)
            for x in view["programs"]:
                x["quotes"] = [partners.quote(p, x["price"], d, used) for d in partners.brand(p)["deals"]] if x["price"] else []
            view.update(payme=partner_desk(self.cfg, p["code"]) is not None, districts=list(nutr.DISTRICTS),
                        starts=[d.isoformat() for d in nutr.start_choices()])
        return view

    async def _partner_order_view(self, ctx: Ctx, o: dict[str, Any]) -> dict[str, Any]:
        p = next((x for x in await self._partners() if x["id"] == o["partner_id"]), None) or {}
        desk = partner_desk(self.cfg, o["code"])
        url = None
        if desk and o["status"] == partners.UNPAID:
            url = checkout_url(self.cfg, o["id"], o["total"], ctx.lang, await bot_link(self.bot), desk=desk)
        view = {k: o[k] for k in ("id", "partner_name", "program", "kcal", "days", "gift_days", "percent", "total",
                                  "cashback", "name", "phone", "district", "address", "lat", "lng", "comment")}
        if partners.resold(o):  # bought from another person: their price and offers are not this one's
            bought = next((s for s in await self.repo.partner_sales((partners.SOLD,)) if s["order_id"] == o["id"]), None)
            first_day = date.fromisoformat(next(m["until"] for m in reversed(partners.moves(o)) if m["how"] == "sale"))
            mine = nutr.days_left(partners.dates(o), first_day)
            view.update(cashback=0, gift_days=0, days=len(mine), start=mine[0].isoformat(), total=bought["total"] if bought else 0)
        left, sale = partners.left(o), await self.repo.partner_sale_of(o["id"])
        first, held = nutr.earliest_day(), bool(o["held_from"])
        return {"start": o["start_date"], **view, "status": partners.order_status(o, today_local()),
                "end": partners.last_day(o).isoformat(), "pay_url": url,
                # held like a membership: frozen, given to another person, sold
                "left": [d.isoformat() for d in left], "freeze_left": partners.freeze_left(o), "held": held,
                "price_per_day": o["price_per_day"], "price_min": partners.SALE_PRICE_MIN,
                "freezes": [[f["from"], (date.fromisoformat(f["from"]) + timedelta(days=f["days"] - 1)).isoformat()]
                            for f in partners.freezes(o)],
                "sale": await self._partner_sale_view(ctx, sale, o) if sale else None,
                "can_freeze": bool(left) and partners.freeze_problem(o, left[0], 1) is None,
                "can_unfreeze": o["status"] == partners.ACTIVE and not held and partners.unfrozen(o) is not None,
                "can_transfer": bool(left) and not sale, "can_sell": bool(left) and not sale and not o["percent"],
                "changes_from": first.isoformat(), "districts": list(nutr.DISTRICTS), "address_max": nutr.ADDRESS_MAX,
                "partner_phone": p.get("phone") or "", "partner_instagram": p.get("instagram") or "",
                "logo": partners.media(p)["logo"]}

    async def partner_order_new(self, request: web.Request) -> web.Response:
        """An order at a partner that sells here. The price is worked out here; the page sends the one the person saw
        (``total``), and a difference — a new price, the once-only discount taken — is said, never charged silently."""
        ctx = request[CTX]
        body = await self._json(request)
        p = next((x for x in partners.on_show(await self._partners()) if x["id"] == body.get("partner")), None)
        if p is None or not partners.brand(p):
            raise ApiError(404, "no_partner", ctx.t("app.sp.err.partner"))
        program = next((x for x in p["programs"] if x["name"] == body.get("program") and x["price"]), None)
        if program is None:
            raise ApiError(400, "bad_program", ctx.t("app.nutr.err.program"), "program")
        days = body.get("days")
        if isinstance(days, bool) or not isinstance(days, int) or days not in partners.brand(p)["deals"]:
            raise ApiError(400, "bad_days", ctx.t("app.po.err.days"), "days")
        person = self._nutr_person(ctx, body)
        if body.get("start_date") not in [d.isoformat() for d in nutr.start_choices()]:
            raise ApiError(400, "bad_start", ctx.t("app.nutr.err.start"), "start_date")
        comment = str(body.get("comment") or "").strip()
        if len(comment) > partners.COMMENT_MAX:
            raise ApiError(400, "too_long", ctx.t("app.nutr.err.too_long", max=partners.COMMENT_MAX), "comment")
        if await self.repo.partner_orders_today(ctx.user_id) >= partners.LEADS_PER_DAY:
            raise ApiError(429, "too_many", ctx.t("app.sp.err.too_many"))
        q = partners.quote(p, program["price"], days, await self.repo.partner_trial_used(p["id"], ctx.user_id))
        changed = ApiError(409, "price_changed", ctx.t("app.po.err.price"))
        if body.get("total") != q["total"]:
            raise changed
        kcal = str(program["kcal"] or "") + (f"–{program['kcal_to']}" if program.get("kcal_to") else "")
        order = await self.repo.add_partner_order(ctx.user_id, {
            **person, "partner_id": p["id"], "partner_name": p["name"], "code": p["code"], "program": program["name"],
            "kcal": kcal, "price_per_day": program["price"], "days": days, "gift_days": q["gift_days"],
            "percent": q["percent"], "total": q["total"], "cashback": q["cashback"], "comment": comment,
            "start_date": body["start_date"], "lang": ctx.lang})
        if order is None:
            raise changed
        await self.repo.nutrition_event(ctx.user_id, nutr.E_LEAD, lang=ctx.lang, source=request[SOURCE],
                                        variant=await self._nutr_variant(request),
                                        payload={"partner": p["id"], "partner_order": order["id"]})
        view = await self._partner_order_view(ctx, order)
        if not view["pay_url"]:  # no cash desk yet: the kitchen calls and takes the money; else it hears once it is paid
            await partner_msgs.tell_kitchen(self.notifier, ctx, order, "po.h.new")
        return web.json_response({"order": view}, status=201)

    async def _own_partner_order(self, request: web.Request) -> dict[str, Any]:
        ctx = request[CTX]
        order = await self.repo.partner_order(int(request.match_info["id"]))
        if not order or order["user_id"] != ctx.user_id:
            raise ApiError(404, "not_found", ctx.t("app.po.err.no_order"))
        return order

    async def partner_orders(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        return web.json_response({"items": [await self._partner_order_view(ctx, o)
                                            for o in await self.repo.partner_orders_of(ctx.user_id)]})

    async def partner_order(self, request: web.Request) -> web.Response:
        return web.json_response({"order": await self._partner_order_view(request[CTX], await self._own_partner_order(request))})

    async def partner_order_cancel(self, request: web.Request) -> web.Response:
        """By the person, while it is not paid."""
        ctx = request[CTX]
        order = await self.repo.partner_cancel((await self._own_partner_order(request))["id"])
        if order is None:
            raise ApiError(409, "not_now", ctx.t("app.nutr.err.not_now"))
        if not partner_desk(self.cfg, order["code"]):  # the kitchen was told of it
            await partner_msgs.tell_kitchen(self.notifier, ctx, order, "po.h.cancelled")
        return web.json_response({"order": await self._partner_order_view(ctx, order)})

    def _sale_error(self, ctx: Ctx, e: RepoError) -> ApiError:
        if e.code == "not_found":
            return ApiError(404, e.code, ctx.t("app.ps.err.not_found"))
        if e.code in ("from", "days", "price"):
            return ApiError(400, f"bad_{e.code}", ctx.t(f"app.ps.err.{e.code}"), e.code)
        return ApiError(409, e.code, ctx.t(f"app.ps.err.{e.code}"))

    async def partner_order_action(self, request: web.Request) -> web.Response:
        """A paid order's days: freeze {from, days}, unfreeze, transfer {name, phone, district, address, comment}, sell
        {price}: a day's. Done at once, from the first day the kitchen may still change; the kitchen hears."""
        ctx, body = request[CTX], await self._json(request)
        order, action = await self._own_partner_order(request), request.match_info["action"]
        oid = order["id"]
        try:
            if action == "freeze":
                try:
                    start = date.fromisoformat(str(body.get("from")))
                except ValueError:
                    raise RepoError("from") from None
                days = body.get("days")
                if isinstance(days, bool) or not isinstance(days, int):
                    raise RepoError("days")
                order = await self.repo.partner_freeze(oid, ctx.user_id, start, days)
            elif action == "unfreeze":
                order = await self.repo.partner_unfreeze(oid, ctx.user_id)
            elif action == "transfer":
                order = await self.repo.partner_transfer(oid, ctx.user_id, self._food_person(ctx, body))
            else:
                price = body.get("price")
                if isinstance(price, bool) or not isinstance(price, int):
                    raise RepoError("price")
                await self.repo.partner_sell(oid, ctx.user_id, price)
        except RepoError as e:
            raise self._sale_error(ctx, e) from None
        if action != "sell":
            await partner_msgs.tell_kitchen(self.notifier, ctx, order, f"po.h.{action}")
        return web.json_response({"order": await self._partner_order_view(ctx, order)})

    def _food_person(self, ctx: Ctx, body: dict[str, Any]) -> dict[str, Any]:
        """The new person on an order, with their own word to the kitchen: the allergies are not the old one's."""
        comment = str(body.get("comment") or "").strip()
        if len(comment) > partners.COMMENT_MAX:
            raise ApiError(400, "too_long", ctx.t("app.nutr.err.too_long", max=partners.COMMENT_MAX), "comment")
        return {**self._nutr_person(ctx, body), "comment": comment}

    async def _partner_sales(self, ctx: Ctx) -> list[dict[str, Any]]:
        """The remaining days on sale, and the ones this person is buying."""
        views = []
        for s in await self.repo.partner_sales(partners.SALE_LIVE):
            if s["status"] == partners.OPEN or s["buyer_id"] == ctx.user_id:
                order = await self.repo.partner_order(s["order_id"])
                if s["status"] != partners.OPEN or partners.left(order):
                    views.append(await self._partner_sale_view(ctx, s, order))
        return views[:30]

    async def _partner_sale_view(self, ctx: Ctx, s: dict[str, Any], o: dict[str, Any]) -> dict[str, Any]:
        """No names and no address: the operator is between the two."""
        p = next((x for x in await self._partners() if x["id"] == o["partner_id"]), None) or {}
        left = partners.left(o)
        days = s["days"] or len(left)
        media, names = partners.media(p), [x["name"] for x in p.get("programs", [])]
        dishes = media["dishes"]
        return {"id": s["id"], "order": o["id"], "status": s["status"], "partner": o["partner_id"], "partner_name": o["partner_name"],
                "program": o["program"], "kcal": o["kcal"], "days": days, "price": s["price_per_day"], "full_price": o["price_per_day"],
                "total": s["total"] or days * s["price_per_day"], "full": days * o["price_per_day"],
                "off": (o["price_per_day"] - s["price_per_day"]) * 100 // o["price_per_day"],
                "first": left[0].isoformat() if left else None, "end": left[-1].isoformat() if left else None, "until": s["until"],
                "side": "seller" if s["seller_id"] == ctx.user_id else "buyer" if s["buyer_id"] == ctx.user_id else None,
                "paid_out": bool(s["payout_at"]), "logo": media["logo"],
                "photo": dishes[names.index(o["program"]) % len(dishes)] if dishes and o["program"] in names else media["cover"],
                "districts": list(nutr.DISTRICTS), "address_max": nutr.ADDRESS_MAX, "comment_max": partners.COMMENT_MAX}

    async def _sale_json(self, ctx: Ctx, sale: dict[str, Any]) -> web.Response:
        return web.json_response({"sale": await self._partner_sale_view(ctx, sale, await self.repo.partner_order(sale["order_id"]))})

    async def partner_sale(self, request: web.Request) -> web.Response:
        ctx, sale = request[CTX], await self.repo.partner_sale(int(request.match_info["id"]))
        if not sale or (sale["status"] != partners.OPEN and ctx.user_id not in (sale["seller_id"], sale["buyer_id"])):
            raise ApiError(404, "not_found", ctx.t("app.ps.err.not_found"))
        return await self._sale_json(ctx, sale)

    async def partner_sale_action(self, request: web.Request) -> web.Response:
        """The buyer: ask {the person's fields}, quit. The seller: accept, decline, withdraw."""
        ctx, sid, action = request[CTX], int(request.match_info["id"]), request.match_info["action"]
        was = await self.repo.partner_sale(sid)
        try:
            if action == "ask":
                sale = await self.repo.partner_sale_ask(sid, ctx.user_id, self._food_person(ctx, await self._json(request)))
            else:
                sale = await getattr(self.repo, f"partner_sale_{action}")(sid, ctx.user_id)
        except RepoError as e:
            raise self._sale_error(ctx, e) from None
        event = {"ask": "asked", "accept": "agreed", "decline": "declined", "quit": "quit", "withdraw": "withdrawn"}[action]
        await partner_msgs.announce_sale(self.notifier, ctx, sale if action in ("ask", "accept") else was, event)
        return await self._sale_json(ctx, sale)

    # ------------------------------------------------------------------ the partners' panel: accounts, by the admins
    async def _admin_accounts(self, **extra: Any) -> web.Response:
        return web.json_response({"accounts": await self._accounts_view(), **extra}, headers={"Cache-Control": "no-store"})

    async def _accounts_view(self) -> list[dict[str, Any]]:
        return [{k: a[k] for k in ("id", "partner_id", "login", "last_login")} for a in await self.repo.partner_accounts()]

    async def admin_partner_account(self, request: web.Request) -> web.Response:
        """{partner, login}: a new account; its password is made here and shown this once."""
        ctx = request[CTX]
        self._admin(ctx)
        body = await self._json(request)
        login = str(body.get("login") or "").strip().lower()
        if not partner_panel.LOGIN_RE.fullmatch(login):
            raise ApiError(400, "bad_login", ctx.t("app.spa.err.bad_login"))
        if not any(p["id"] == body.get("partner") for p in await self._partners()):
            raise ApiError(404, "no_partner", ctx.t("app.spa.err.save_first"))
        password = partner_panel.new_password()
        account = await self.repo.add_partner_account(body["partner"], login, await partner_panel.hash_password(password))
        if account is None:
            raise ApiError(409, "login_taken", ctx.t("app.spa.err.login_taken"))
        log.info("admin %s made partner account %s for partner %s", ctx.user_id, account["id"], body["partner"])
        return await self._admin_accounts(login=login, password=password)

    async def _admin_account(self, request: web.Request) -> dict[str, Any]:
        ctx = request[CTX]
        self._admin(ctx)
        account = await self.repo.partner_account(int(request.match_info["id"]))
        if account is None:
            raise ApiError(404, "not_found", ctx.t("app.spa.err.no_account"))
        return account

    async def admin_partner_account_reset(self, request: web.Request) -> web.Response:
        """A new password; whoever is signed in with the old one is signed out."""
        account = await self._admin_account(request)
        password = partner_panel.new_password()
        await self.repo.set_partner_password(account["id"], await partner_panel.hash_password(password))
        log.info("admin %s reset partner account %s", request[CTX].user_id, account["id"])
        return await self._admin_accounts(login=account["login"], password=password)

    async def admin_partner_account_delete(self, request: web.Request) -> web.Response:
        account = await self._admin_account(request)
        await self.repo.delete_partner_account(account["id"])
        log.info("admin %s removed partner account %s", request[CTX].user_id, account["id"])
        return await self._admin_accounts()

    async def sportpit_lead(self, request: web.Request) -> web.Response:
        """A request for a partner's program: stored, sent to the partner's chat and to the admins. No money here: the
        partner calls back, takes the payment and delivers."""
        ctx = request[CTX]
        body = await self._json(request)
        partner = next((p for p in partners.on_show(await self._partners()) if p["id"] == body.get("partner")), None)
        if partner is None or partners.brand(partner):  # those take orders, not requests
            raise ApiError(404, "no_partner", ctx.t("app.sp.err.partner"))
        index = body.get("program")
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(partner["programs"]):
            raise ApiError(400, "bad_program", ctx.t("app.nutr.err.program"), "program")
        program = partner["programs"][index]
        try:
            name = parse_name(body.get("name"))
        except ValidationError as e:
            raise ApiError(400, e.code, ctx.t(f"err.{e.code}"), "name") from None
        try:
            phone = normalize_phone(body.get("phone"))
        except ValidationError as e:
            raise ApiError(400, e.code, ctx.t(f"err.{e.code}"), "phone") from None
        address = " ".join(str(body.get("address") or "").split())
        if len(address) > partners.ADDRESS_MAX:
            raise ApiError(400, "too_long", ctx.t("app.nutr.err.too_long", max=partners.ADDRESS_MAX), "address")
        comment = str(body.get("comment") or "").strip()
        if len(comment) > partners.COMMENT_MAX:
            raise ApiError(400, "too_long", ctx.t("app.nutr.err.too_long", max=partners.COMMENT_MAX), "comment")
        if await self.repo.partner_leads_today(ctx.user_id) >= partners.LEADS_PER_DAY:
            raise ApiError(429, "too_many", ctx.t("app.sp.err.too_many"))
        lead = await self.repo.add_partner_lead(ctx.user_id, {
            "partner_id": partner["id"], "partner_name": partner["name"], "program": program["name"], "name": name,
            "phone": phone, "address": address, "comment": comment, "lang": ctx.lang})
        await self.repo.nutrition_event(ctx.user_id, nutr.E_LEAD, lang=ctx.lang, source=request[SOURCE],
                                        variant=await self._nutr_variant(request),
                                        payload={"partner": partner["id"], "partner_lead": lead["id"]})
        username = ctx.user.get("username") or ""

        def note(t: Ctx) -> str:
            e = html.escape
            return t.t("sp.n.lead", id=lead["id"], partner=e(partner["name"]), program=e(program["name"]),
                       price=fmt_money(program["price"]) if program["price"] else "—", name=e(name), phone=phone,
                       tg="@" + e(username) if username else "—", address=e(address) or "—", comment=e(comment) or "—")
        sent = False
        if partner["chat_id"]:  # the partner's chat hears in Russian
            try:
                await self.bot.send_message(partner["chat_id"], note(ctx.for_lang("ru", partner["chat_id"])))
                await self.repo.mark_partner_lead_sent(lead["id"])
                sent = True
            except TelegramAPIError as e:
                log.warning("partner %s chat %s: request %s not sent: %s", partner["id"], partner["chat_id"], lead["id"], e)
        await self.notifier.admins(ctx, lambda a: (note(a) + "\n\n" + a.t("sp.n.sent" if sent else "sp.n.not_sent"), None))
        return web.json_response({"ok": True, "id": lead["id"]}, status=201)

    def _sportpit_state(self, items: list[dict[str, Any]], counts: dict[int, dict[str, int]], shown: bool) -> dict[str, Any]:
        zero = {"total": 0, "month": 0}
        return {"partners": [{**p, "leads": counts.get(p["id"], zero)} for p in items], "sportfit": shown,
                "limits": {"partners": partners.PARTNERS_MAX, "programs": partners.PROGRAMS_MAX}}

    async def admin_sportpit(self, request: web.Request) -> web.Response:
        self._admin(request[CTX])
        state = self._sportpit_state(await self._partners(), await self.repo.partner_lead_counts(), await self._sportfit_shown())
        for p in state["partners"]:
            if partners.brand(p):
                p["payme"] = partner_desk(self.cfg, p["code"]) is not None
        return web.json_response({**state, "accounts": await self._accounts_view()})

    async def admin_sportpit_save(self, request: web.Request) -> web.Response:
        """The whole list of partners as the admins left it, and whether our own SportFit programs are shown."""
        ctx = request[CTX]
        self._admin(ctx)
        body = await self._json(request)
        if "partners" in body:
            try:
                items = partners.clean(body["partners"], await self.repo.partner_last_id())
            except partners.PartnerError as e:
                raise ApiError(400, e.code, ctx.t(f"app.spa.err.{e.code}", where=e.where or "—")) from None
            await self.repo.set_setting(partners.KEY, items)
            await self.repo.drop_partner_accounts([p["id"] for p in items])
            log.info("admin %s saved %d partners", ctx.user_id, len(items))
        if "sportfit" in body:
            if not isinstance(body["sportfit"], bool):
                raise ApiError(400, "bad_request", "Bad request")
            await self.repo.set_setting(partners.SPORTFIT_KEY, body["sportfit"])
            log.info("admin %s: SportFit shown %s", ctx.user_id, body["sportfit"])
        return await self.admin_sportpit(request)

    async def admin_nutrition(self, request: web.Request) -> web.Response:
        """«Питание»'s statistics for the admins' page: the funnel (people and every tap), by program, what people
        prefer, the price groups, who came (a page of people) and the latest requests. The admins' own taps are not counted."""
        ctx = request[CTX]
        if ctx.user_id not in self.cfg.admin_ids:
            raise ApiError(403, "forbidden", ctx.t("app.err.forbidden"))
        period, lang = parse_filter(f'{request.query.get("period", "")}.{request.query.get("lang", "")}')
        try:
            offset = max(0, int(request.query.get("offset", "0")))
        except ValueError:
            raise ApiError(400, "bad_request", "Bad request") from None
        since, lang_or_none, exclude = since_of(period), lang or None, self.cfg.admin_ids
        f = await self.repo.nutrition_funnel(since, lang_or_none, exclude)
        leads = await self.repo.nutrition_leads(since, lang_or_none, exclude)
        people, people_total = await self.repo.nutrition_people(since, lang_or_none, exclude, PEOPLE_PAGE, offset)
        return web.json_response({
            "period": period, "lang": lang, "min_views": MIN_VIEWS, "ab": self.cfg.nutrition_ab or "b" in f["by_variant"],
            "ab_discount": nutr.AB_DISCOUNT,
            "steps": [{"event": e, "people": f["steps"].get(e, 0), "times": f["times"].get(e, 0)} for e in nutr.FUNNEL],
            "leads_total": f["leads"],
            "programs": [{"code": c, "viewed": f["by_program"].get(c, {}).get(nutr.E_VIEWED, 0),
                          "clicked": f["by_program"].get(c, {}).get(nutr.E_CLICKED, 0),
                          "leads": f["leads_by_program"].get(c, 0)} for c in nutr.PROGRAMS],
            "payments": [{"code": k, "n": sum(1 for x in leads if x["payment_pref"] == k)} for k in nutr.PAYMENTS],
            "days": [{"days": d, "n": sum(1 for x in leads if x["days"] == d)} for d in sorted({*nutr.DAYS, *(x["days"] for x in leads)})],
            "variants": [{"variant": v, "opened": f["by_variant"].get(v, {}).get(nutr.E_OPENED, 0),
                          "leads": f["by_variant"].get(v, {}).get(nutr.E_LEAD, 0)} for v in nutr.VARIANTS],
            "people": {"total": people_total, "offset": offset, "size": PEOPLE_PAGE, "items": [
                {"user_id": r["user_id"], "name": r["tg_name"] or "", "username": r["username"] or "",
                 "opened": r["opened"], "viewed": r["viewed"], "clicked": r["clicked"], "leads": r["leads"],
                 "programs": [c for c in (r["programs"] or "").split(",") if c], "last_at": r["last_at"]} for r in people]},
            "leads": [{k: x[k] for k in ("id", "created_at", "name", "phone", "program", "days", "total", "district",
                                        "delivery_time", "payment_pref", "allergies", "source", "status", "address",
                                        "start_date")} for x in leads[:20]],
        })

    async def listing(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        listing_id = int(request.match_info["id"])
        listing = await self.repo.get_listing(listing_id)
        if listing and listing["seller_id"] == ctx.user_id and not listing["deleted_at"]:
            return web.json_response({"listing": own_view(ctx, listing), "own": True})
        if self.repo.is_sold_shown(listing):  # still in the list as «Sold»: the seller is no longer reachable
            return web.json_response({"listing": public_view(listing, self.repo), "own": False})
        if not self.repo.is_available(listing):
            raise ApiError(404, "not_available", ctx.t("common.not_available"))
        view = public_view(listing, self.repo)
        seller = await self.repo.get_user(listing["seller_id"])
        view["seller"] = seller_view(listing, seller)
        await self.repo.log_contact(listing_id, ctx.user_id, "view")  # the card shows the contacts
        mine = await self.repo.open_offer(listing_id, ctx.user_id)  # the buyer's own price for it, still open
        deal = await self.repo.live_deal(listing_id, ctx.user_id)   # ... and their safe deal request
        return web.json_response({"listing": view, "own": False,
                                  "offer": offer_view(ctx, mine, listing, seller) if mine else None,
                                  "deal": deal_view(ctx, deal, listing) if deal else None,
                                  "deal_price": await self.repo.deal_price(listing, ctx.user_id),
                                  "offered": await self.repo.offered_by_others(listing_id, ctx.user_id)})  # a number only

    # ------------------------------------------------------------------ safe deals
    async def _waiting(self, ctx: Ctx) -> int:
        """Offers and safe deal requests that wait for this user's answer."""
        return await self.repo.offers_waiting(ctx.user_id) + await self.repo.deals_waiting(ctx.user_id)

    def _deal_error(self, ctx: Ctx, e: RepoError) -> ApiError:
        return ApiError(404 if e.code == "not_found" else 409, e.code, safe_msgs.error_text(ctx, e.code))

    async def _deal_json(self, ctx: Ctx, deal: dict[str, Any]) -> web.Response:
        listing = await self.repo.get_listing(deal["listing_id"])
        return web.json_response({"deal": deal_view(ctx, deal, listing), "waiting": await self._waiting(ctx)})

    async def deal(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        try:
            deal, _ = await self.repo.party_deal(int(request.match_info["id"]), ctx.user_id)
        except RepoError as e:
            raise self._deal_error(ctx, e) from None
        return await self._deal_json(ctx, deal)

    async def request_deal(self, request: web.Request) -> web.Response:
        """«Safe deal through Repass»: the seller is asked in the chat (and sees it in the Mini App), the admins hear."""
        ctx = request[CTX]
        try:
            deal = await self.repo.request_deal(int(request.match_info["id"]), ctx.user_id)
        except RepoError as e:
            raise self._deal_error(ctx, e) from None
        await safe_msgs.announce(self.notifier, ctx, deal, "requested", ctx.user_id)
        return await self._deal_json(ctx, deal)

    async def deal_action(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        deal_id, action = int(request.match_info["id"]), request.match_info["action"]
        others: list[dict[str, Any]] = []
        try:
            if action == "accept":
                deal, others = await self.repo.accept_deal(deal_id, ctx.user_id)
                event = "accepted"
            elif action == "decline":
                deal, event = await self.repo.decline_deal(deal_id, ctx.user_id), "declined"
            else:
                deal, event = await self.repo.quit_deal(deal_id, ctx.user_id), "cancelled"
        except RepoError as e:
            raise self._deal_error(ctx, e) from None
        await safe_msgs.announce(self.notifier, ctx, deal, event, ctx.user_id)
        for other in others:  # the other buyers who asked for the same listing
            await safe_msgs.announce(self.notifier, ctx, other, "cancelled", ctx.user_id, admins=False)
        return await self._deal_json(ctx, deal)

    # ------------------------------------------------------------------ price offers
    def _offer_error(self, ctx: Ctx, e: RepoError) -> ApiError:
        status = 404 if e.code == "not_found" else 400 if e.code == "bad_price" else 409
        return ApiError(status, e.code, offer_msgs.error_text(ctx, e.code), "price" if e.code == "bad_price" else None)

    async def _offer_json(self, ctx: Ctx, offer: dict[str, Any]) -> web.Response:
        listing = await self.repo.get_listing(offer["listing_id"])
        seller, buyer = await self.repo.get_user(offer["seller_id"]), await self.repo.get_user(offer["buyer_id"])
        return web.json_response({"offer": offer_view(ctx, offer, listing, seller, buyer),
                                  "waiting": await self._waiting(ctx)})

    def _price(self, ctx: Ctx, body: dict[str, Any]) -> int:
        value = body.get("price")
        value = str(value) if isinstance(value, int) and not isinstance(value, bool) else value
        return self._field(ctx, "price", parse_price, value)

    async def offers(self, request: web.Request) -> web.Response:
        """The user's price offers, as a buyer and as a seller; ``waiting``: how many wait for their answer."""
        ctx = request[CTX]
        items = []
        for offer in await self.repo.user_offers(ctx.user_id):
            items.append(offer_view(ctx, offer, await self.repo.get_listing(offer["listing_id"]),
                                    await self.repo.get_user(offer["seller_id"]), await self.repo.get_user(offer["buyer_id"])))
        deals = [deal_view(ctx, d, await self.repo.get_listing(d["listing_id"])) for d in await self.repo.user_deals(ctx.user_id)]
        return web.json_response({"items": items, "deals": deals, "waiting": await self._waiting(ctx)})

    async def listing_offers(self, request: web.Request) -> web.Response:
        """Who offered how much for the seller's own listing, a line for each buyer. ``own_price``: the price on the
        table is the seller's answer, not what the buyer offered."""
        ctx = request[CTX]
        listing = await self._own(ctx, int(request.match_info["id"]))
        return web.json_response({"items": [
            {**offer_view(ctx, o, listing, None, await self.repo.get_user(o["buyer_id"])),
             "own_price": o["status"] != OS.AGREED and o["turn"] == BUYER}
            for o in await self.repo.buyers_offers(listing["id"])],
            "deals": [deal_view(ctx, d, listing) for d in await self.repo.user_deals(ctx.user_id)  # requests for a safe deal
                      if d["listing_id"] == listing["id"] and d["seller_id"] == ctx.user_id]})

    async def offer(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        try:
            offer, _ = await self.repo.party_offer(int(request.match_info["id"]), ctx.user_id)
        except RepoError as e:
            raise self._offer_error(ctx, e) from None
        return await self._offer_json(ctx, offer)

    async def make_offer(self, request: web.Request) -> web.Response:
        """«Offer my price»: the seller gets a message in the chat with the buttons to answer, and sees
        the offer in the Mini App."""
        ctx = request[CTX]
        price = self._price(ctx, await self._json(request))
        if no_telegram(ctx.user_id) and not ctx.user.get("contact_phone"):  # how else would the seller reach them
            raise ApiError(400, "need_phone", ctx.t("ios.err.phone"), "phone")
        try:
            offer = await self.repo.make_offer(int(request.match_info["id"]), ctx.user_id, price)
        except RepoError as e:
            raise self._offer_error(ctx, e) from None
        await offer_msgs.announce(self.notifier, ctx, offer, "offered", ctx.user_id)
        return await self._offer_json(ctx, offer)

    async def offer_action(self, request: web.Request) -> web.Response:
        """A side answers from the Mini App; the other side hears in the chat, the same as from the bot."""
        ctx = request[CTX]
        offer_id, action = int(request.match_info["id"]), request.match_info["action"]
        try:
            if action == "accept":
                offer, event = await self.repo.accept_offer(offer_id, ctx.user_id), "agreed"
            elif action == "counter":
                offer = await self.repo.counter_offer(offer_id, ctx.user_id, self._price(ctx, await self._json(request)))
                event = "agreed" if offer["status"] == OS.AGREED else "countered"
            else:
                offer, event = await self.repo.decline_offer(offer_id, ctx.user_id), "declined"
        except RepoError as e:
            raise self._offer_error(ctx, e) from None
        await offer_msgs.announce(self.notifier, ctx, offer, event, ctx.user_id)
        return await self._offer_json(ctx, offer)

    async def contact(self, request: web.Request) -> web.Response:
        """A buyer tapped the seller's phone, Telegram, «Call», «Offer my price» or «Safe deal through Repass»:
        the admin sees who and how often."""
        ctx = request[CTX]
        action = (await self._json(request)).get("action")
        if action not in ("call", "telegram", "copy", "offer", "safe"):
            raise ApiError(400, "bad_request", "Bad request")
        listing_id = int(request.match_info["id"])
        if not self.repo.is_available(await self.repo.get_listing(listing_id)):
            raise ApiError(404, "not_available", ctx.t("common.not_available"))
        await self.repo.log_contact(listing_id, ctx.user_id, action)
        return web.json_response({"ok": True})

    # ------------------------------------------------------------------ selling
    @staticmethod
    def _field(ctx: Ctx, field: str, parse, value: Any, *args: Any) -> Any:
        try:
            return parse(value if isinstance(value, str) else None, *args)
        except ValidationError as e:
            fmt = {"max": DESC_MAX} if e.code == "bad_desc_long" else {}
            raise ApiError(400, e.code, ctx.t(f"err.{e.code}", **fmt), field) from None

    @staticmethod
    def _iso_date(value: str | None, today: date) -> str:
        try:
            parsed = date.fromisoformat(value or "")
        except ValueError:
            raise ValidationError("bad_date_format") from None
        return parse_end_date(parsed.strftime("%d.%m.%Y"), today).isoformat()

    @staticmethod
    def _iso_start(value: str | None, today: date, end_iso: str) -> str | None:
        if not value:
            return None
        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            raise ValidationError("bad_date_format") from None
        return parse_start_date(parsed.strftime("%d.%m.%Y"), today, date.fromisoformat(end_iso)).isoformat()

    def _draft(self, ctx: Ctx, body: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
        city = body.get("city")
        if city not in CITIES:
            raise ApiError(400, "bad_city", ctx.t("app.err.city"), "city")
        def number(key: str) -> Any:  # the form may send 2000000 or "2 000 000"
            value = body.get(key)
            return str(value) if isinstance(value, int) and not isinstance(value, bool) else value

        raw_price = number("price")
        draft = {
            "city": city,
            "end_date": self._field(ctx, "end_date", self._iso_date, body.get("end_date"), today_local()),
            "price_negotiable": body.get("price_negotiable") is True,
            "description": self._field(ctx, "description", parse_description, body.get("description") or ""),
        }
        draft["seller_name"], draft["seller_phone"] = self._seller_contact(ctx, body, existing)
        # What is sold stays as it was listed; a new listing must say it.
        kind = existing["kind"] if existing else body.get("kind")
        if kind not in LK.ALL or (kind == LK.PROMO and not existing and not self.cfg.promo_enabled):
            raise ApiError(400, "bad_kind", ctx.t("app.err.kind"), "kind")
        draft["kind"] = kind
        # A new listing: the seller names their own price and the commission goes on top of it (the buyer
        # pays it). One listed before that keeps the commission inside its price, also when it is edited.
        # Without a commission (the percent is 0) there is nothing to put on top: the price is the seller's.
        draft["fee_on_top"] = bool(existing["fee_on_top"]) if existing else self.repo.percent_for(kind) > 0
        if draft["fee_on_top"]:  # «negotiable» is no longer asked: only a listing made before that keeps it
            draft["price_negotiable"] = False
        draft["installment"] = body.get("installment") is True and kind != LK.PROMO  # month by month
        if kind == LK.PROMO:
            draft["tariff"] = self._field(ctx, "tariff", parse_tariff, body.get("tariff"))  # what it gives
            draft["promo_code"] = self._field(ctx, "promo_code", parse_promo_code, body.get("promo_code"))
        else:
            # Older app versions do not ask: everything was 1Fit then. The new form makes the seller pick.
            club = body.get("club") or (existing["club"] if existing else FIT)
            if club not in CLUBS:
                raise ApiError(400, "bad_club", ctx.t("app.err.club"), "club")
            draft["club"] = club
            if club == FIT:
                self._membership_fields(ctx, body, draft)
            else:
                self._club_fields(ctx, body, draft)
        a = price_advice(ctx, draft)  # 1Fit only: other clubs name their own price
        if a and self.cfg.auto_price:
            # The price is the recommended one, worked out here: whatever the app sent is not trusted.
            # It then keeps following the days left: Repo.reprice lowers it every day.
            draft["price"] = a.recommended
            draft["price_auto"] = True
        else:
            draft["price"] = self._field(ctx, "price", parse_price, raw_price)
            if draft["fee_on_top"]:  # the form sends the seller's own price: buyers see it with the commission
                draft["price"] = add_fee(draft["price"], self.repo.percent_for(kind))
        # The seller's own price is taken as it is: no suggested price, no limits against 1Fit.

        # Up to 3 screenshots: {file_id, sig} for a new upload, "keep" for the ones already on the listing.
        shots = body.get("screenshots")
        if shots is None:  # older app versions send one
            shots = [body.get("screenshot")] if body.get("screenshot") else []
        if not isinstance(shots, list) or len(shots) > MAX_SCREENSHOTS:
            raise ApiError(400, "bad_photo", ctx.t("app.err.photo"), "screenshot")
        ids, new_ids, keep = [], [], False
        for shot in shots:
            if shot == "keep":
                keep = True
                ids += Repo.screenshot_ids(existing) if existing else []
            elif isinstance(shot, dict):
                file_id, sig = str(shot.get("file_id", "")), str(shot.get("sig", ""))
                if not file_id or not hmac.compare_digest(sig, self._sign(ctx.user_id, file_id)):
                    raise ApiError(400, "bad_photo", ctx.t("app.err.photo"), "screenshot")
                ids.append(file_id)
                new_ids.append(file_id)
            else:
                raise ApiError(400, "bad_photo", ctx.t("app.err.photo"), "screenshot")
        ids = list(dict.fromkeys(ids))[:MAX_SCREENSHOTS]
        draft["screenshot_file_ids"] = ids
        draft["screenshot_file_id"] = ids[0] if ids else None
        draft["new_screenshots"] = new_ids  # what was read from them is added in create/update
        draft["ocr"] = Repo.ocr_of(existing) if keep and existing else {}
        if self.cfg.screenshot_required and not draft["screenshot_file_id"]:
            # The admin checks the end date and the freeze days against the 1Fit card: only they see it.
            raise ApiError(400, "screenshot_required", ctx.t("app.err.shot_required"), "screenshot")
        return draft

    def _seller_contact(self, ctx: Ctx, body: dict[str, Any], existing: dict[str, Any] | None) -> tuple[str, str]:
        """The name and phone every buyer sees: both required, both checked like in the bot."""
        return (self._field(ctx, "name", parse_name, body.get("name")),
                self._field(ctx, "phone", normalize_phone, body.get("phone")))

    def _bonus(self, ctx: Ctx, body: dict[str, Any]) -> int:
        """1Fit bonus days, turned on after the main membership: they come on top of the card's end date."""
        bonus = body.get("bonus_days")
        if bonus in (None, 0, "", "0"):
            return 0
        return self._field(ctx, "bonus_days", parse_bonus_days, str(bonus) if isinstance(bonus, int) else bonus)

    def _freeze(self, ctx: Ctx, body: dict[str, Any]) -> int:
        """Freeze days: 0 = none; a number = that many unused days go to the buyer."""
        freeze = body.get("freeze_days")
        if freeze in (None, 0, "", "0"):
            return 0
        return self._field(ctx, "freeze_days", parse_freeze_days, str(freeze) if isinstance(freeze, int) else freeze)

    def _club_fields(self, ctx: Ctx, body: dict[str, Any], draft: dict[str, Any]) -> None:
        """Another club than 1Fit: the end date and the freeze days; no 1Fit tariff or bonus days."""
        draft["freeze_days"] = self._freeze(ctx, body)
        draft["start_date"] = None
        draft["bonus_days"] = 0

    def _membership_fields(self, ctx: Ctx, body: dict[str, Any], draft: dict[str, Any]) -> None:
        """1Fit: the freeze and bonus days and the start date (the 1Fit tariff is not asked)."""
        draft["tariff_days"] = None
        draft["freeze_days"] = self._freeze(ctx, body)
        draft["bonus_days"] = self._bonus(ctx, body)
        draft["start_date"] = self._field(ctx, "start_date", self._iso_start, body.get("start_date") or "",
                                          today_local(), draft["end_date"])

    async def advice(self, request: web.Request) -> web.Response:
        """Recommended price for the sell form, from the end date typed so far.
        Half-filled forms are fine: anything not valid yet simply gives no advice."""
        ctx = request[CTX]
        await self.prices.refresh()
        body = await self._json(request)
        if (body.get("club") or FIT) != FIT:  # the advice comes from 1Fit's prices
            return web.json_response({"advice": None})
        try:
            end = self._iso_date(body.get("end_date"), today_local())
        except ValidationError:
            return web.json_response({"advice": None})
        plan = body.get("tariff_days")
        draft: dict[str, Any] = {"kind": LK.MEMBERSHIP, "end_date": end,
                                 "tariff_days": plan if plan in TARIFF_PLANS else None}
        try:
            draft["bonus_days"] = self._bonus(ctx, body)
        except ApiError:
            return web.json_response({"advice": None})
        a = price_advice(ctx, draft)
        if not a:
            return web.json_response({"advice": None})
        return web.json_response({"advice": {
            "recommended": a.recommended, "max": a.max_price, "min": a.min_price,
            "total": round_k(a.recommended), "fit_total": round_k(a.fit_value),
            "saving": a.saving(a.recommended),
            "days_left": a.days_left, "base_days": a.base_days,
        }})

    async def _add_reads(self, ctx: Ctx, draft: dict[str, Any]) -> None:
        """What was read from the new screenshots joins what the kept ones gave (the admin compares it)."""
        reads = await self.repo.screenshot_reads(draft.pop("new_screenshots", []), ctx.user_id)
        draft["ocr"] = ocr.merge([draft.get("ocr") or {}, *reads])

    async def screenshot(self, request: web.Request) -> web.Response:
        """The picture goes to the seller's own chat with the bot; Telegram then stores it for the admin."""
        ctx = request[CTX]
        self._needs_telegram(ctx)
        bad = ApiError(400, "bad_photo", ctx.t("app.err.photo"), "screenshot")
        if not request.content_type.startswith("multipart/"):
            raise bad
        part = await (await request.multipart()).next()
        if part is None or part.name != "file" or not part.headers.get("Content-Type", "").startswith("image/"):
            raise bad
        buf = bytearray()
        while chunk := await part.read_chunk(64 * 1024):
            buf += chunk
            if len(buf) > SCREENSHOT_MAX_BYTES:
                raise bad
        if not buf:
            raise bad
        image = bytes(buf)
        # Read the 1Fit card (end date, freeze and bonus days): the form fills itself, the admin compares.
        # The reading starts at once and runs while the picture goes to Telegram: the seller waits for the
        # slower of the two, not for both.
        reading = asyncio.create_task(asyncio.to_thread(ocr.read_card, image, today_local())) if self.ocr_on else None
        try:
            sent = await self.bot.send_photo(
                ctx.user_id, BufferedInputFile(image, filename="screenshot.jpg"),
                caption=ctx.t("app.screenshot_caption"),
            )
        except TelegramAPIError as e:
            log.warning("screenshot upload for %s failed: %s", ctx.user_id, e)
            if reading:
                reading.add_done_callback(lambda t: t.exception())  # nobody waits for it: keep the log quiet
            raise bad from None
        if not sent.photo:
            if reading:
                reading.add_done_callback(lambda t: t.exception())
            raise bad
        file_id = sent.photo[-1].file_id
        read = await reading if reading else {}
        await self.repo.save_screenshot_read(file_id, ctx.user_id, read)
        return web.json_response({"file_id": file_id, "sig": self._sign(ctx.user_id, file_id), "read": read})

    @staticmethod
    def _needs_telegram(ctx: Ctx) -> None:
        """Selling goes through the chat with the bot (the screenshots, the bill): not for an account made with Apple."""
        if no_telegram(ctx.user_id):
            raise ApiError(409, "no_telegram", ctx.t("ios.err.sell_telegram"))

    async def _bill_in_chat(self, ctx: Ctx, listing: dict[str, Any]) -> bool:
        """The iPhone app takes no money: the bill for placing a listing goes to the seller's chat with the bot.
        False when it did not get there (the bot is blocked); the listing is saved and the bill can be sent again."""
        try:
            await send_fee_invoice(self.bot, ctx, ctx.user_id, listing)
            return True
        except TelegramAPIError as e:
            log.warning("could not send the bill for listing %s: %s", listing["id"], e)
            return False

    async def create(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        self._needs_telegram(ctx)
        await self.prices.refresh()
        body = await self._json(request)
        draft = self._draft(ctx, body)
        if body.get("accept") is not True:  # the tick «I accept the offer and the commission of a safe deal»
            raise ApiError(400, "accept", ctx.t("app.err.accept" if self.repo.percent_for(draft.get("kind")) else "app.err.accept_free"), "accept")
        await self._add_reads(ctx, draft)
        fee = self.cfg.listing_fee if self.cfg.fee_enabled else 0
        try:
            listing_id = await self.repo.create_listing(ctx.user_id, ctx.lang, draft, fee=fee, accepted=True)
        except RepoError as e:
            if e.code == "limit":
                raise await self._limit_error(ctx) from None
            raise
        await self.repo.save_contact(ctx.user_id, draft["seller_name"], draft["seller_phone"])
        listing = await self.repo.get_listing(listing_id)
        if listing["status"] == LS.UNPAID:  # the admins hear about it once it is paid
            if self.cfg.fee_manual:  # ... or now, to confirm the money when the seller pays the operator
                await announce_awaiting(self.notifier, ctx, listing)
            if request[SOURCE] == "ios":
                return web.json_response({"id": listing_id, "unpaid": True, "billed": await self._bill_in_chat(ctx, listing)},
                                         status=201)
            return web.json_response({"id": listing_id, "invoice_url": await self._invoice_url(ctx, listing)},
                                     status=201)
        await self._notify_admins(ctx, "admin.n.new_listing", listing_id)
        return web.json_response({"id": listing_id}, status=201)

    async def _invoice_url(self, ctx: Ctx, listing: dict[str, Any]) -> str | None:
        """None when Telegram does not answer: the listing is saved, the seller pays later from «My listings».
        None too when the fee is paid by hand: the Mini App sends the seller to the operator."""
        if self.cfg.fee_manual:
            return None
        try:
            return await fee_invoice_link(self.bot, ctx, listing)
        except TelegramAPIError as e:
            log.warning("could not make an invoice for listing %s: %s", listing["id"], e)
            return None

    async def invoice(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        listing_id = int(request.match_info["id"])
        listing = await self._own(ctx, listing_id)
        problem = await self.repo.fee_problem(listing_id, ctx.user_id)
        if problem or not self.cfg.can_take_fee:
            raise ApiError(409, problem or "off", ctx.t(f"pay.err.{problem or 'off'}"))
        if request[SOURCE] == "ios":
            return web.json_response({"id": listing_id, "unpaid": True, "billed": await self._bill_in_chat(ctx, listing)})
        if self.cfg.fee_manual:
            return web.json_response({"invoice_url": None, "manual": True})
        url = await self._invoice_url(ctx, listing)
        if not url:
            raise ApiError(502, "invoice", ctx.t("common.error"))
        return web.json_response({"invoice_url": url})

    async def boost(self, request: web.Request) -> web.Response:
        """The seller orders promotion for a listing of theirs: ``{items: [codes]}`` — one pack, or separate
        services. Answers how to pay: ``mode`` payme | telegram (with ``url``) | manual (the operator)."""
        ctx = request[CTX]
        listing_id = int(request.match_info["id"])
        await self._own(ctx, listing_id)
        body = await self._json(request)
        try:
            order = await self.repo.create_boost(listing_id, ctx.user_id, body.get("items"))
        except BoostError:
            raise ApiError(400, "bad_request", ctx.t("app.boost.pick")) from None
        except RepoError as e:
            raise ApiError(409, e.code, ctx.t("boost.err.not_available")) from None
        try:
            link = await boosts.pay_link(self.bot, ctx, order)
        except Exception as e:  # noqa: BLE001 — Telegram would not make an invoice
            log.warning("could not make an invoice for promotion order %s: %s", order["id"], e)
            raise ApiError(502, "invoice", ctx.t("common.error")) from None
        await boosts.announce_ordered(self.notifier, ctx, order)
        return web.json_response({"order": order["id"], "amount": order["amount"], **link})

    async def _own(self, ctx: Ctx, listing_id: int) -> dict[str, Any]:
        listing = await self.repo.seller_listing(listing_id, ctx.user_id)
        if not listing:  # other people's listings and the deleted ones do not exist here
            raise ApiError(404, "not_found", ctx.t("common.not_available"))
        return listing

    async def update(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        listing_id = int(request.match_info["id"])
        existing = await self._own(ctx, listing_id)
        await self.prices.refresh()
        return await self._save_edit(ctx, listing_id, self._draft(ctx, await self._json(request), existing))

    async def terms(self, request: web.Request) -> web.Response:
        """The short edit of a membership: ``left`` ({n, unit: "m" | "d"}, the bonus days in it), ``freeze_days``
        and ``description``. Everything else stays as listed; it is checked again like after the whole form."""
        ctx = request[CTX]
        listing_id = int(request.match_info["id"])
        existing = await self._own(ctx, listing_id)
        if existing["kind"] == LK.PROMO or existing["status"] not in LS.SELLER_EDITABLE:
            raise ApiError(409, "bad_status", ctx.t("sell.edit_blocked"))
        body = await self._json(request)
        end = self._end_from_left(ctx, body.get("left"), existing["end_date"])
        # the bonus days are the last ones: with less time left than that, some of them are used already
        bonus = max(0, min(existing["bonus_days"] or 0, (date.fromisoformat(end) - today_local()).days - 1))
        await self.prices.refresh()
        draft = self._draft(ctx, {
            "city": existing["city"], "club": existing["club"] or FIT, "installment": bool(existing["installment"]),
            "end_date": (date.fromisoformat(end) - timedelta(days=bonus)).isoformat(), "bonus_days": bonus,
            "start_date": existing["start_date"], "freeze_days": body.get("freeze_days"),
            "description": body.get("description"), "price": existing["price"],
            "price_negotiable": bool(existing["price_negotiable"]),
            "name": existing["seller_name"], "phone": existing["seller_phone"],
            "screenshots": ["keep"] if Repo.screenshot_ids(existing) else [],
        }, existing)
        if not draft.get("price_auto"):
            draft["price"] = existing["price"]  # what buyers see now: the commission is in it already
        if (end, draft["freeze_days"], draft["description"]) == (
                existing["end_date"], existing["freeze_days"] or 0, existing["description"] or ""):
            raise ApiError(400, "same", ctx.t("app.terms.same"))  # not taken out of the catalog for nothing
        return await self._save_edit(ctx, listing_id, draft)

    @staticmethod
    def _end_from_left(ctx: Ctx, left: Any, end_iso: str) -> str:
        """«7 months left» as the last day. The number already shown keeps the exact date."""
        today = today_local()
        n, unit = (left.get("n"), left.get("unit")) if isinstance(left, dict) else (None, None)
        if type(n) is not int or unit not in LEFT_MAX or not 1 <= n <= LEFT_MAX[unit]:
            raise ApiError(400, "bad_left", ctx.t("app.err.left"), "left")
        if {"n": n, "unit": unit} == remaining(end_iso, today):
            return end_iso
        return (add_months(today, n) if unit == "m" else today + timedelta(days=n)).isoformat()

    async def _save_edit(self, ctx: Ctx, listing_id: int, draft: dict[str, Any]) -> web.Response:
        await self._add_reads(ctx, draft)
        try:
            await self.repo.update_listing_by_seller(listing_id, ctx.user_id, ctx.lang, draft)
        except RepoError as e:
            if e.code == "limit":  # a withdrawn one goes back on sale while another is there
                raise await self._limit_error(ctx, listing_id) from None
            raise ApiError(409, "bad_status", ctx.t("sell.edit_blocked")) from None
        await self.repo.save_contact(ctx.user_id, draft["seller_name"], draft["seller_phone"])
        listing = await self.repo.get_listing(listing_id)
        if listing["status"] == LS.UNPAID:
            return web.json_response({"id": listing_id, "invoice_url": await self._invoice_url(ctx, listing)})
        await self._notify_admins(ctx, "admin.n.edited_listing", listing_id)
        return web.json_response({"id": listing_id})

    # ------------------------------------------------------------------ my listings
    async def my(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        rows, total = await self.repo.seller_listings(ctx.user_id, MY_LIMIT, 0)
        return web.json_response({"items": [own_view(ctx, r) for r in rows], "total": total})

    async def _limit_error(self, ctx: Ctx, exclude: int = 0) -> ApiError:
        block = await self.repo.listing_limit_hit(ctx.user_id, exclude)
        status = ctx.t(f"status.{block['status']}") if block else ""
        return ApiError(409, "limit", ctx.t("app.sell.limit", id=block["id"] if block else "", status=status))

    async def withdraw(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        listing_id = int(request.match_info["id"])
        was_unpaid = (await self._own(ctx, listing_id))["status"] == LS.UNPAID
        try:
            await self.repo.withdraw_by_seller(listing_id, ctx.user_id)
        except RepoError:
            raise ApiError(409, "bad_status", ctx.t("my.cant_withdraw")) from None
        if not was_unpaid:  # the admins never saw an unpaid one
            await self._notify_admins(ctx, "admin.n.withdrawn", listing_id)
        return web.json_response({"listing": own_view(ctx, await self.repo.get_listing(listing_id))})

    async def sold(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        listing_id = int(request.match_info["id"])
        await self._own(ctx, listing_id)
        try:
            await self.repo.mark_sold(listing_id, ctx.user_id)
        except RepoError:
            raise ApiError(409, "bad_status", ctx.t("my.cant_sold")) from None
        await self._notify_admins(ctx, "admin.n.sold", listing_id, **await self.repo.contact_counts(listing_id))
        return web.json_response({"listing": own_view(ctx, await self.repo.get_listing(listing_id))})

    async def delete(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        listing_id = int(request.match_info["id"])
        await self._own(ctx, listing_id)
        try:
            await self.repo.delete_by_seller(listing_id, ctx.user_id)
        except RepoError:
            raise ApiError(409, "bad_status", ctx.t("my.cant_delete")) from None
        await self._notify_admins(ctx, "admin.n.deleted", listing_id)
        return web.json_response({"deleted": listing_id})


def create_webapp(repo: Repo, i18n: I18n, cfg: Config, bot: Bot, notifier: Notifier,
                  prices: PriceWatcher | None = None) -> web.Application:
    return WebApp(repo, i18n, cfg, bot, notifier, prices).build()


async def start_webapp(repo: Repo, i18n: I18n, cfg: Config, bot: Bot, notifier: Notifier,
                       prices: PriceWatcher | None = None) -> web.AppRunner:
    runner = web.AppRunner(create_webapp(repo, i18n, cfg, bot, notifier, prices), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, cfg.webapp_host, cfg.webapp_port).start()
    log.info("web server on %s:%s (Mini App: %s, Payme: %s)", cfg.webapp_host, cfg.webapp_port,
             cfg.webapp_url or "off", "POST /payme" if cfg.payme_enabled else "off")
    return runner
