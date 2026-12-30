"""The API of the admins' panel (admin.repass.uz; its pages are another project, admin-repass): moderation, safe deals,
food orders, partner kitchens, prices and statistics — what /admin does in the bot, by the same rules of ``repo``.

Signing in goes through the bot, there is no password: an admin sends it /panel and gets a code for one use, five minutes.
The session is a signed cookie (HttpOnly, SameSite=Strict); ADMIN_IDS is checked again at every request, so an id taken out
of .env is out at once, and «sign out» ends the person's sessions on every device. Every request that changes something
must be JSON: a form of another site cannot send it."""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import re
import secrets
import time
from datetime import timedelta
from io import BytesIO
from typing import Any, Awaitable, Callable

from aiogram.exceptions import TelegramAPIError
from aiohttp import web

from .. import nutrition as nutr
from .. import partners
from ..clubs import club_name
from ..config import Config
from ..price_watch import PENDING_KEY, PriceWatcher, changes, plan_name
from ..repo import DS, LS, Repo, RepoError, today_local
from ..validators import clean_text
from ..bot import moderation
from ..bot import nutrition as food
from ..bot import partner_orders as partner_msgs
from ..bot import safe as safe_msgs
from ..bot.boosts import state_lines
from ..bot.context import Ctx
from ..bot.handlers.admin import DEALS_LIVE, DEALS_OLD, screen_check
from ..bot.notify import Notifier
from ..bot.ui import status_label
from .partner_panel import fail

log = logging.getLogger(__name__)

COOKIE = "repass_admin"
SESSION_DAYS = 7
CODE_TTL = 5 * 60  # seconds
CODE_LEN = 10
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # without the letters and digits that look alike
TRIES, TRY_WINDOW = 10, 15 * 60
VERSIONS_KEY = "admin_panel_versions"  # {admin id: n}: one more at every sign-out
PAGE = 30
REASON_MIN, REASON_MAX = 3, 300
Handler = Callable[[web.Request, Ctx], Awaitable[web.StreamResponse]]


class Codes:
    """The one-time codes, in memory: the bot makes them, the panel spends them, a restart forgets them. One per admin."""

    def __init__(self) -> None:
        self._live: dict[str, tuple[int, float]] = {}

    def new(self, admin_id: int) -> str:
        now = time.monotonic()
        self._live = {c: v for c, v in self._live.items() if v[1] > now and v[0] != admin_id}
        code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))
        self._live[code] = (admin_id, now + CODE_TTL)
        return code

    def spend(self, code: str) -> int | None:
        admin_id, until = self._live.pop(code, (None, 0.0))
        return admin_id if until > time.monotonic() else None


CODES = Codes()


def ok(data: dict[str, Any]) -> web.Response:
    return web.json_response(data, headers={"Cache-Control": "no-store"})


def plain(text: str) -> str:
    """A text written for Telegram's HTML, as plain text: the panel shows it as text."""
    return html.unescape(re.sub(r"</?[a-z][^>]*>", "", text))


def offset_of(request: web.Request) -> int:
    raw = request.query.get("offset", "0")
    return int(raw) if raw.isdigit() and len(raw) < 9 else 0


def person(row: dict[str, Any] | None, user_id: int, name: str = "", phone: str = "") -> dict[str, Any]:
    row = row or {}
    return {"id": user_id, "name": name or row.get("contact_name") or row.get("tg_name") or str(user_id),
            "username": row.get("username") or "", "phone": phone or row.get("contact_phone") or ""}


class AdminPanel:
    def __init__(self, repo: Repo, cfg: Config, bot: Any, notifier: Notifier, prices: PriceWatcher, system: Ctx, ctx_key: Any):
        self.repo, self.cfg, self.bot, self.notifier, self.prices = repo, cfg, bot, notifier, prices
        self.system, self.ctx_key = system, ctx_key
        self.tries: dict[str, list[float]] = {}

    def routes(self, r: web.UrlDispatcher, shared: dict[str, Any]) -> None:
        """``shared``: the Mini App's own admin handlers, served here too behind this panel's sign-in."""
        at, g = "/admin/api", self.guard
        r.add_post(at + "/login", self.login)
        r.add_post(at + "/logout", g(self.logout))
        r.add_get(at + "/me", g(self.me))
        r.add_get(at + "/stats", g(self.stats))
        r.add_get(at + "/listings", g(self.listings))
        r.add_get(at + "/debtors", g(self.debtors))
        r.add_get(at + r"/listings/{id:\d{1,9}}", g(self.listing))
        r.add_get(at + r"/listings/{id:\d{1,9}}/shots/{n:\d}", g(self.shot))
        r.add_post(at + r"/listings/{id:\d{1,9}}/{action:approve|approve_nodesc|reject|fee|remove|sold|relist|restore}", g(self.listing_action))
        r.add_get(at + "/deals", g(self.deals))
        r.add_post(at + r"/deals/{id:\d{1,9}}/{action:paid|done|cancel}", g(self.deal_action))
        r.add_get(at + "/safe-taps", g(self.safe_taps))
        r.add_get(at + "/food/orders", g(self.food_orders))
        r.add_get(at + "/food/tomorrow", g(self.food_tomorrow))
        r.add_post(at + r"/food/orders/{id:\d{1,9}}/{action:paid|cancel|renew_off}", g(self.food_action))
        r.add_post(at + r"/food/changes/{id:\d{1,9}}/{action:approve|reject}", g(self.food_change))
        r.add_get(at + "/partner-orders", g(self.partner_orders))
        r.add_get(at + "/food-sales", g(self.food_sales))
        r.add_post(at + r"/food-sales/{id:\d{1,9}}/{action:sold|cancel|payout}", g(self.food_sale_action))
        r.add_get(at + "/prices", g(self.fit_prices))
        r.add_post(at + "/prices/{action:check|apply|ignore}", g(self.fit_prices_action))

        def share(handler: Any) -> Any:
            async def call(request: web.Request, ctx: Ctx) -> web.StreamResponse:
                return await handler(request)
            return g(call)
        r.add_get(at + "/food/stats", share(shared["nutrition"]))
        r.add_get(at + "/sportfit", share(shared["sportfit"]))
        r.add_post(at + "/sportfit", share(shared["sportfit_save"]))
        r.add_get(at + "/partners", share(shared["sportpit"]))
        r.add_post(at + "/partners", share(shared["sportpit_save"]))
        r.add_post(at + "/partners/accounts", share(shared["account"]))
        r.add_post(at + r"/partners/accounts/{id:\d{1,9}}/reset", share(shared["account_reset"]))
        r.add_post(at + r"/partners/accounts/{id:\d{1,9}}/delete", share(shared["account_delete"]))

    # ------------------------------------------------------------------ signing in
    def _sig(self, payload: str) -> str:
        key = hashlib.sha256(b"admin-session:" + self.cfg.bot_token.encode()).digest()
        return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()

    async def _version(self, admin_id: int) -> int:
        return (await self.repo.get_setting(VERSIONS_KEY) or {}).get(str(admin_id), 0)

    async def _who(self, request: web.Request) -> int | None:
        payload, _, sig = request.cookies.get(COOKIE, "").rpartition(".")
        if not payload or not hmac.compare_digest(sig.encode(), self._sig(payload).encode()):
            return None
        admin_id, version, expires = (int(x) for x in payload.split("."))
        if expires < time.time() or admin_id not in self.cfg.admin_ids or version != await self._version(admin_id):
            return None
        return admin_id

    def guard(self, handler: Handler) -> Any:
        async def call(request: web.Request) -> web.StreamResponse:
            admin_id = await self._who(request)
            if admin_id is None:
                return fail(401, "unauthorized", "Войдите ещё раз.")
            if request.method != "GET" and request.content_type != "application/json":
                return fail(400, "bad_request", "Не получилось. Обновите страницу.")
            user = await self.repo.get_user(admin_id) or {"id": admin_id}
            ctx = request[self.ctx_key] = Ctx(self.repo, self.system.i18n, self.cfg, {**user, "lang": "ru"})
            try:
                return await handler(request, ctx)
            except RepoError as e:
                missing = e.code == "not_found"
                return fail(404 if missing else 409, e.code,
                            "Не найдено." if missing else "Уже изменилось. Обновите страницу и проверьте.")
        return call

    @staticmethod
    async def _body(request: web.Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except ValueError:
            return {}
        return body if isinstance(body, dict) else {}

    async def login(self, request: web.Request) -> web.Response:
        if request.content_type != "application/json":
            return fail(400, "bad_request", "Введите код из бота.")
        code = (await self._body(request)).get("code")
        code = re.sub(r"[\s-]", "", code).upper() if isinstance(code, str) and len(code) < 40 else ""
        since = time.monotonic() - TRY_WINDOW
        self.tries = {k: fresh for k, v in self.tries.items() if (fresh := [t for t in v if t > since])}
        ip = request.headers.get("X-Real-IP") or request.remote or ""
        if len(self.tries.get(ip, ())) >= TRIES:
            return fail(429, "too_many", "Слишком много попыток. Подождите 15 минут.")
        admin_id = CODES.spend(code)
        if admin_id is None or admin_id not in self.cfg.admin_ids:
            self.tries.setdefault(ip, []).append(time.monotonic())
            return fail(401, "wrong", "Код неверный или устарел. Возьмите новый: /panel в боте.")
        payload = f"{admin_id}.{await self._version(admin_id)}.{int(time.time()) + SESSION_DAYS * 86400}"
        res = ok({"ok": True})
        secure = request.secure or request.headers.get("X-Forwarded-Proto") == "https"
        res.set_cookie(COOKIE, f"{payload}.{self._sig(payload)}", max_age=SESSION_DAYS * 86400, httponly=True,
                       secure=secure, samesite="Strict", path="/admin/api")
        log.info("admin %s signed in to the panel", admin_id)
        return res

    async def logout(self, request: web.Request, ctx: Ctx) -> web.Response:
        versions = await self.repo.get_setting(VERSIONS_KEY) or {}
        versions[str(ctx.user_id)] = versions.get(str(ctx.user_id), 0) + 1
        await self.repo.set_setting(VERSIONS_KEY, versions)
        res = ok({"ok": True})
        res.del_cookie(COOKIE, path="/admin/api")
        return res

    async def me(self, request: web.Request, ctx: Ctx) -> web.Response:
        """Who is signed in, and how many things wait for an admin in each section."""
        _, deals = await self.repo.deals_by_status(DEALS_LIVE, 0, 0)
        _, food_open = await self.repo.nutrition_orders(food.ORDER_LISTS["open"], 0, 0)
        return ok({"id": ctx.user_id, "name": ctx.user.get("tg_name") or str(ctx.user_id),
                   "waiting": {"listings": await self.repo.count_status(LS.PENDING),
                               "deals": deals + len(await partner_msgs.sales_todo(ctx)),
                               "food": food_open + len(await self.repo.nutrition_changes_pending()),
                               "prices": int(bool(await self.repo.get_setting(PENDING_KEY)))}})

    async def stats(self, request: web.Request, ctx: Ctx) -> web.Response:
        ex = self.cfg.admin_ids  # the admins are not the audience
        _, debts = await self.repo.fee_debtors(0, 0)
        return ok({"listings": await self.repo.stats(), "visits": await self.repo.visit_stats(exclude=ex),
                   "offers": await self.repo.offer_stats(exclude=ex), "deals": await self.repo.deal_stats(exclude=ex),
                   "devices": await self.repo.device_stats(exclude=ex), "debts": debts})

    # ------------------------------------------------------------------ listings
    def _row(self, ctx: Ctx, x: dict[str, Any]) -> dict[str, Any]:
        return {"id": x["id"], "status": "expired" if x["status"] == LS.APPROVED and Repo.is_expired(x) else x["status"],
                "label": plain(status_label(ctx, x)), "kind": x["kind"], "club": club_name(x["club"]),
                "city": ctx.i18n.city("ru", x["city"]), "tariff": x["tariff"] or (f"{x['tariff_days']} дней" if x["tariff_days"] else "тариф не указан"), "price": x["price"],
                "end_date": x["end_date"], "created_at": x["created_at"], "seller_name": x["seller_name"],
                "seller_phone": x["seller_phone"], "paid": bool(x["fee_paid_at"]), "deleted": bool(x["deleted_at"])}

    async def listings(self, request: web.Request, ctx: Ctx) -> web.Response:
        status = request.query.get("status", "")
        rows, total = await self.repo.admin_listings(status if status in LS.ALL else None, request.query.get("q", "").strip()[:60],
                                                     PAGE, offset_of(request))
        return ok({"items": [self._row(ctx, x) for x in rows], "total": total})

    async def debtors(self, request: web.Request, ctx: Ctx) -> web.Response:
        rows, totals = await self.repo.fee_debtors(PAGE, offset_of(request))
        return ok({"items": [{"id": r["id"], "label": plain(ctx.t(f"status.{r['status']}")), "fee": r["fee_amount"],
                              "price": r["price"], "created_at": r["created_at"], "payme": r["payme"],
                              "seller": person(r, r["user_id"])} for r in rows], "total": totals["listings"], "totals": totals})

    async def _card(self, ctx: Ctx, x: dict[str, Any]) -> dict[str, Any]:
        fee = x["fee_amount"] or self.cfg.listing_fee
        can = []
        if x["status"] == LS.PENDING:
            can += ["approve", *(["approve_nodesc"] if x["description"] else []), "reject"]
        if Repo.can_mark_paid(x) and fee:
            can.append("fee")
        if x["status"] in LS.ADMIN_REMOVABLE:
            can.append("remove")
        if Repo.can_admin_sell(x):
            can.append("sold")
        if Repo.can_relist(x):
            can.append("relist")
        if x["deleted_at"]:
            can.append("restore")
        how = (("calls", "звонок"), ("telegram", "Telegram"), ("copies", "скопировал номер"), ("offer_taps", "своя цена"),
               ("safe_taps", "безопасная сделка"))
        return {**self._row(ctx, x), "seen": x["updated_at"], "can": can, "fee": fee, "fee_amount": x["fee_amount"] or 0, "fee_paid_at": x["fee_paid_at"],
                "description": x["description"], "promo_code": x["promo_code"], "start_date": x["start_date"],
                "freeze_days": x["freeze_days"], "bonus_days": x["bonus_days"] or 0,
                "installment": self.repo.installment(x), "published_at": x["published_at"], "deleted_at": x["deleted_at"],
                "terms_accepted_at": x["terms_accepted_at"], "sale_reported_at": x["sale_reported_at"],
                "reject_reason": x["reject_reason"] if x["status"] == LS.REJECTED else None, "lang": x["lang"],
                "deal": x["reserved_request_id"] if x["status"] == LS.RESERVED else None,
                "seller": person(await self.repo.get_user(x["seller_id"]), x["seller_id"], x["seller_name"], x["seller_phone"]),
                "check": [plain(t) for t in screen_check(ctx, x)], "boost": [plain(t) for t in state_lines(ctx, x)],
                "shots": len(Repo.screenshot_ids(x)), "counts": await self.repo.contact_counts(x["id"]),
                "buyers": [{**person(r, r["user_id"]), "last_at": r["last_at"],
                            "how": [f"{label} ×{r[k]}" if r[k] > 1 else label for k, label in how if r[k]]}
                           for r in await self.repo.contact_buyers(x["id"])],
                "offers": [{**person(r, r["user_id"]), "price": r["price"], "at": r["updated_at"],
                            "status": plain(ctx.t(f"offer.status.{r['status']}"))} for r in await self.repo.listing_offers(x["id"])]}

    async def _listing(self, request: web.Request) -> dict[str, Any]:
        listing = await self.repo.get_listing(int(request.match_info["id"]))
        if not listing:
            raise RepoError("not_found")
        return listing

    async def listing(self, request: web.Request, ctx: Ctx) -> web.Response:
        return ok({"listing": await self._card(ctx, await self._listing(request))})

    async def shot(self, request: web.Request, ctx: Ctx) -> web.StreamResponse:
        """A screenshot of the membership, fetched from Telegram; never kept, never public."""
        ids, n = Repo.screenshot_ids(await self._listing(request)), int(request.match_info["n"])
        if n >= len(ids):
            raise RepoError("not_found")
        buf = BytesIO()
        try:
            await self.bot.download(ids[n], destination=buf)
        except TelegramAPIError as e:
            log.warning("screenshot %s of listing %s cannot be read: %s", n, request.match_info["id"], e)
            return fail(404, "lost", "Telegram не отдал скриншот.")
        data = buf.getvalue()
        kind = "image/png" if data[:4] == b"\x89PNG" else "image/webp" if data[8:12] == b"WEBP" else "image/jpeg"
        return web.Response(body=data, content_type=kind, headers={
            "Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"})

    async def listing_action(self, request: web.Request, ctx: Ctx) -> web.Response:
        action, body, x = request.match_info["action"], await self._body(request), await self._listing(request)
        lid, me = x["id"], ctx.user_id
        if action in ("approve", "approve_nodesc"):
            if body.get("seen") != x["updated_at"]:  # the seller changed it while the admin was reading: read it again
                raise RepoError("stale")
            x = await self.repo.approve(lid, me, clear_description=action == "approve_nodesc")
            await moderation.tell_approved(self.notifier, ctx, x)
        elif action == "reject":
            reason = clean_text(body.get("reason") if isinstance(body.get("reason"), str) else "")
            if not REASON_MIN <= len(reason) <= REASON_MAX:
                return fail(400, "bad_reason", f"Напишите причину, от {REASON_MIN} до {REASON_MAX} символов.")
            x = await self.repo.reject(lid, me, reason)
            await moderation.tell_rejected(self.notifier, ctx, x, reason)
        elif action == "fee":
            if not (x["fee_amount"] or self.cfg.listing_fee):
                raise RepoError("already")
            was_unpaid = x["status"] == LS.UNPAID
            x, amount = await self.repo.pay_fee_manually(lid, me, self.cfg.listing_fee)
            await moderation.tell_fee(self.notifier, ctx, x, amount, was_unpaid)
        elif action == "remove":
            x, _ = await self.repo.remove(lid, me)
            await moderation.tell_removed(self.notifier, ctx, x)
        elif action == "sold":
            x = await self.repo.sold_by_admin(lid, me)
            await moderation.tell_sold(self.notifier, ctx, x)
        elif action == "relist":
            x = await self.repo.relist(lid, me)
            await moderation.tell_relisted(self.notifier, ctx, x)
        else:
            x = await self.repo.restore(lid, me)
            await moderation.tell_restored(self.notifier, ctx, x)
        log.info("admin %s: %s listing %s (panel)", me, action, lid)
        return ok({"listing": await self._card(ctx, await self.repo.get_listing(lid))})

    # ------------------------------------------------------------------ safe deals
    async def _deal(self, ctx: Ctx, d: dict[str, Any]) -> dict[str, Any]:
        x = await self.repo.get_listing(d["listing_id"])
        can = {DS.ACCEPTED: ["paid", "cancel"], DS.PAID: ["done", "cancel"], DS.REQUESTED: ["cancel"]}.get(d["status"], [])
        return {**{k: d[k] for k in ("id", "status", "price", "commission_amount", "commission_percent", "seller_amount",
                                     "buyer_fee", "created_at", "updated_at", "paid_at")},
                "total": d["price"] + (d["buyer_fee"] or 0), "label": plain(ctx.t(f"safe.status.{d['status']}")), "can": can,
                "listing": self._row(ctx, x), "buyer": person(await self.repo.get_user(d["buyer_id"]), d["buyer_id"]),
                "seller": person(await self.repo.get_user(d["seller_id"]), d["seller_id"], x["seller_name"], x["seller_phone"])}

    async def deals(self, request: web.Request, ctx: Ctx) -> web.Response:
        old = request.query.get("old") == "1"
        rows, total = await self.repo.deals_by_status(DEALS_OLD if old else DEALS_LIVE, PAGE, offset_of(request))
        return ok({"items": [await self._deal(ctx, d) for d in rows], "total": total})

    async def deal_action(self, request: web.Request, ctx: Ctx) -> web.Response:
        """``status``: what the admin saw. A deal paid since must not be called off as an unpaid one."""
        did, action = int(request.match_info["id"]), request.match_info["action"]
        deal = await self.repo.get_deal(did)
        if not deal:
            raise RepoError("not_found")
        if (await self._body(request)).get("status") != deal["status"]:
            raise RepoError("stale")
        step, event = {"paid": (self.repo.deal_paid, "paid"), "done": (self.repo.deal_done, "done"),
                       "cancel": (self.repo.deal_cancel, "cancelled")}[action]
        deal = await step(did, ctx.user_id)
        await safe_msgs.announce(self.notifier, ctx, deal, event, admins=False)
        log.info("admin %s: %s deal %s (panel)", ctx.user_id, action, did)
        return ok({"deal": await self._deal(ctx, deal)})

    async def safe_taps(self, request: web.Request, ctx: Ctx) -> web.Response:
        rows = await self.repo.safe_tappers(exclude=self.cfg.admin_ids)
        return ok({"items": [{**person(r, r["user_id"]), "taps": r["taps"], "last_at": r["last_at"], "sent": bool(r["deals"]),
                              "listings": sorted(int(i) for i in r["listings"].split(","))} for r in rows]})

    # ------------------------------------------------------------------ «Питание»
    async def _food(self, ctx: Ctx, o: dict[str, Any]) -> dict[str, Any]:
        state = await food.order_state(ctx, o)
        status, wait = state["status"], state["pending"]
        can = (["paid", "cancel"] if status in nutr.OPEN else []) + (
            ["renew_off"] if o["renew"] and not o["renewed_to"] and status in (nutr.ACTIVE, nutr.UNPAID) else [])
        return {**{k: o[k] for k in ("id", "days", "total", "price_per_day", "name", "phone", "address", "allergies",
                                     "created_at", "paid_at")},
                "status": status, "label": plain(ctx.t(f"nutr.status.{status}")), "program": plain(food.program_name(ctx, o["program"])),
                "district": ctx.t(f"nutr.district.{o['district']}"), "time": plain(ctx.t(f"nutr.time.{o['delivery_time']}")),
                "pay": plain(ctx.t(f"nutr.pay.{o['payment_pref']}")), "renew": bool(o["renew"]),
                "start": state["start"].isoformat() if state["start"] else o["start_date"],
                "end": state["end"].isoformat() if state["end"] else None,
                "freezes": [[f.isoformat(), t.isoformat()] for f, t, _ in state["freezes"]],
                "map": nutr.map_url(o["lat"], o["lng"]) if o["lat"] is not None else None, "can": can,
                "change": {"id": wait["id"], "text": plain(food.change_text(ctx, wait))} if wait else None}

    async def food_orders(self, request: web.Request, ctx: Ctx) -> web.Response:
        which = request.query.get("which", "open")
        if which == "changes":  # paid orders with a freeze or a change of hands to confirm
            ids = [c["order_id"] for c in await self.repo.nutrition_changes_pending()]
            rows = [o for i in ids if (o := await self.repo.nutrition_order(i))]
            total = len(rows)
        else:
            rows, total = await self.repo.nutrition_orders(food.ORDER_LISTS.get(which, food.ORDER_LISTS["open"]), PAGE, offset_of(request))
        return ok({"items": [await self._food(ctx, o) for o in rows], "total": total, "payme": self.cfg.nutrition_payme_enabled})

    async def food_tomorrow(self, request: web.Request, ctx: Ctx) -> web.Response:
        day = nutr.local_now().date() + timedelta(days=1)
        rows = await food.tomorrow_deliveries(ctx, day)
        return ok({"date": day.isoformat(), "items": [{**await self._food(ctx, o), "nth": o["day_no"]} for o in rows]})

    async def food_action(self, request: web.Request, ctx: Ctx) -> web.Response:
        action, order = request.match_info["action"], await self.repo.nutrition_order(int(request.match_info["id"]))
        if not order or order["status"] == "new":
            raise RepoError("not_found")
        if action == "paid":
            done = await self.repo.nutrition_pay(order["id"], f"admin:{ctx.user_id}", nutr.earliest_day())
            if done:
                await food.announce_order_paid(self.notifier, ctx, done)
        elif action == "cancel":
            done = await self.repo.nutrition_cancel(order["id"])
            if done:
                await self.notifier.user(ctx, order["user_id"], lambda u: (u.t("nutr.n.cancelled", id=order["id"]), None))
        else:
            done = await food.renew_off(self.notifier, ctx, order, ctx.user_id)
            if done:
                await food.announce_renew_off(self.notifier, ctx, done, by_admin=True)
        if done is None:
            raise RepoError("already")
        log.info("admin %s: %s food order %s (panel)", ctx.user_id, action, order["id"])
        return ok({"order": await self._food(ctx, done)})

    async def food_change(self, request: web.Request, ctx: Ctx) -> web.Response:
        change = await self.repo.decide_nutrition_change(int(request.match_info["id"]),
                                                         request.match_info["action"] == "approve", ctx.user_id)
        if change is None:
            raise RepoError("already")
        order = await self.repo.nutrition_order(change["order_id"])
        await food.announce_change_decided(self.notifier, ctx, change, order)
        return ok({"order": await self._food(ctx, order)})

    # ------------------------------------------------------------------ the partner kitchens' orders: read only
    async def partner_orders(self, request: web.Request, ctx: Ctx) -> web.Response:
        """The kitchens run their orders themselves (partner.repass.uz); here an admin sees them."""
        want, today = request.query.get("status", ""), today_local()
        names = {p["id"]: p["name"] for p in await self.repo.get_setting(partners.KEY) or []}
        items = []
        for o in await self.repo.partner_orders_every():
            status = partners.order_status(o, today)
            if want and status != want:
                continue
            items.append({**{k: o[k] for k in ("id", "program", "days", "gift_days", "total", "cashback", "name", "phone",
                                               "created_at", "paid_at", "accepted_at", "cashback_at")},
                          "status": status, "partner": names.get(o["partner_id"], f"№{o['partner_id']}"),
                          "start": o["start_date"], "end": partners.last_day(o).isoformat(), "manual": o["paid_ref"] == "manual"})
        at = offset_of(request)
        return ok({"items": items[at:at + PAGE], "total": len(items)})

    # ------------------------------------------------------------------ the remaining days of a kitchen's order, sold on
    async def _food_sale(self, ctx: Ctx, s: dict[str, Any]) -> dict[str, Any]:
        o = await self.repo.partner_order(s["order_id"])
        sold = s["status"] == partners.SOLD
        was = next((m for m in reversed(partners.moves(o)) if m["how"] == "sale"), o) if sold else o
        to = json.loads(s["person"]) if s["person"] else {}
        days = s["days"] or len(partners.left(o))
        can = {partners.AGREED: ["sold", "cancel"], partners.ASKED: ["cancel"]}.get(s["status"], ["payout"] if sold and not s["payout_at"] else [])
        return {"id": s["id"], "status": s["status"], "label": plain(ctx.t(f"ps.status.{'paid_out' if s['payout_at'] else s['status']}")),
                "order": o["id"], "partner": o["partner_name"], "program": o["program"], "days": days, "price": s["price_per_day"],
                "total": s["total"] or days * s["price_per_day"], "until": s["until"], "created_at": s["created_at"],
                "sold_at": s["sold_at"], "payout_at": s["payout_at"], "can": can,
                "seller": person(await self.repo.get_user(s["seller_id"]), s["seller_id"], was["name"], was["phone"]),
                "buyer": person(await self.repo.get_user(s["buyer_id"]), s["buyer_id"], to.get("name", ""), to.get("phone", "")) if s["buyer_id"] else None}

    async def food_sales(self, request: web.Request, ctx: Ctx) -> web.Response:
        rows = await partner_msgs.sales_todo(ctx)
        have = {s["id"] for s in rows}  # what waits for the operator first, then the rest
        rows += [s for s in await self.repo.partner_sales((partners.OPEN, partners.SOLD, partners.ENDED)) if s["id"] not in have]
        at = offset_of(request)
        return ok({"items": [await self._food_sale(ctx, s) for s in rows[at:at + PAGE]], "total": len(rows)})

    async def food_sale_action(self, request: web.Request, ctx: Ctx) -> web.Response:
        """``status``: what the admin saw."""
        sid, action = int(request.match_info["id"]), request.match_info["action"]
        was = await self.repo.partner_sale(sid)
        if not was:
            raise RepoError("not_found")
        if (await self._body(request)).get("status") != was["status"]:
            raise RepoError("stale")
        step, event = {"sold": (self.repo.partner_sale_done, "sold"), "cancel": (self.repo.partner_sale_cancel, "cancelled"),
                       "payout": (self.repo.partner_sale_payout, "payout")}[action]
        try:
            sale = await step(sid)
        except RepoError:
            raise RepoError("stale") from None
        await partner_msgs.announce_sale(self.notifier, ctx, was if event == "cancelled" else sale, event)
        log.info("admin %s: %s food sale %s (panel)", ctx.user_id, action, sid)
        return ok({"sale": await self._food_sale(ctx, sale)})

    # ------------------------------------------------------------------ 1Fit's prices
    async def fit_prices(self, request: web.Request, ctx: Ctx, note: str = "") -> web.Response:
        checks, wait = await self.repo.last_price_checks(1), await self.repo.get_setting(PENDING_KEY)
        new = {int(k): v for k, v in wait["prices"].items()} if wait else {}
        return ok({"items": [{"name": plan_name(ctx, d), "price": p} for d, p in sorted(self.repo.fit_prices.items())],
                   "checked_at": checks[0]["checked_at"] if checks else None,
                   "check": plain(ctx.t(f"prices.status.{checks[0]['status']}")) if checks else "",
                   "pending": {"token": wait["token"], "changes": [
                       {"name": plan_name(ctx, d), "old": a, "new": b} for d, a, b in changes(self.repo.fit_prices, new)]} if wait else None,
                   "note": note})

    async def fit_prices_action(self, request: web.Request, ctx: Ctx) -> web.Response:
        action, token = request.match_info["action"], str((await self._body(request)).get("token") or "")
        note = "Сохранено"
        if action == "check":
            result = await self.prices.check(notify=False)
            note = {"ok": "Цены 1Fit не изменились", "applied": "Цены обновлены", "changed": "Цены 1Fit изменились"}.get(
                result["status"], "Не получилось прочитать цены 1Fit")
        elif action == "apply":
            if not await self.prices.apply(token, ctx.user_id):
                raise RepoError("stale")
        elif not await self.prices.ignore(token):
            raise RepoError("stale")
        return await self.fit_prices(request, ctx, note)
