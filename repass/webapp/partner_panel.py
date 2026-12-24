"""The API of the partner kitchens' panel (partner.repass.uz; its pages are another project, repass-partner): a kitchen signs in with a login and a password the admins gave and
sees its own orders — who, where, what, from which day, paid or not — and tomorrow's deliveries.

A session is a signed cookie, ``id.version.expires.signature``: nothing is stored, a new password (the version goes up)
or a removed account ends it. The cookie is HttpOnly and SameSite=Strict, and every change must be JSON, so another
site cannot act for the kitchen. Wrong passwords are counted by login and by address (``TRIES`` in ``TRY_WINDOW``).
Everything is read by the session's partner: an order of another kitchen is «not found».
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
import secrets
import time
from datetime import date, timedelta
from typing import Any

from aiohttp import web

from .. import nutrition as nutr
from .. import partners
from ..bot import partner_orders as msgs
from ..bot.context import Ctx
from ..bot.notify import Notifier
from ..config import Config
from ..payme import partner_desk
from ..repo import Repo, today_local

log = logging.getLogger(__name__)

COOKIE = "rp_partner"
SESSION_DAYS = 14
TRIES, TRY_WINDOW = 8, 15 * 60  # seconds
LOGIN_RE = re.compile(r"[a-z0-9_.-]{3,30}")
PASSWORD_MIN, PASSWORD_MAX = 8, 100
ALPHABET = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # without the look-alikes: it is typed by hand
NOTE_MAX = 500
PAGE_SIZE = 50


# ------------------------------------------------------------------ passwords
def new_password() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(12))


def _scrypt(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1).hex()


def _hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"{salt.hex()}${_scrypt(password, salt)}"


def _check(password: str, stored: str) -> bool:
    salt, _, digest = stored.partition("$")
    return hmac.compare_digest(_scrypt(password, bytes.fromhex(salt)), digest)


async def hash_password(password: str) -> str:  # slow on purpose: not in the event loop
    return await asyncio.to_thread(_hash, password)


async def check_password(password: str, stored: str) -> bool:
    return await asyncio.to_thread(_check, password, stored)


NOBODY = _hash("nobody")  # an unknown login takes as long as a wrong password


def fail(status: int, code: str, message: str) -> web.Response:
    return web.json_response({"error": code, "message": message}, status=status)


class PartnerPanel:
    def __init__(self, repo: Repo, cfg: Config, notifier: Notifier, system: Ctx):
        self.repo, self.cfg, self.notifier, self.system = repo, cfg, notifier, system
        self.tries: dict[str, list[float]] = {}

    def routes(self, r: web.UrlDispatcher) -> None:
        r.add_post("/partner/api/login", self.login)
        r.add_post("/partner/api/logout", self.logout)
        r.add_get("/partner/api/me", self.me)
        r.add_get("/partner/api/orders", self.orders)
        r.add_get("/partner/api/day", self.day)
        r.add_post(r"/partner/api/orders/{id:\d+}/{action:accept|paid|cancel|refund|cashback|note}", self.action)
        r.add_post("/partner/api/password", self.password)

    # ------------------------------------------------------------------ session
    def _sig(self, payload: str) -> str:
        key = hashlib.sha256(b"partner-session:" + self.cfg.bot_token.encode()).digest()
        return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()

    def _token(self, account: dict[str, Any]) -> str:
        payload = f"{account['id']}.{account['version']}.{int(time.time()) + SESSION_DAYS * 86400}"
        return f"{payload}.{self._sig(payload)}"

    async def _who(self, request: web.Request) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """The account and its partner, or None: not signed in, or not any more."""
        payload, _, sig = request.cookies.get(COOKIE, "").rpartition(".")
        if not payload or not hmac.compare_digest(sig.encode(), self._sig(payload).encode()):
            return None
        account_id, version, expires = (int(x) for x in payload.split("."))
        account = await self.repo.partner_account(account_id)
        if expires < time.time() or not account or account["version"] != version:
            return None
        partner = await self._partner(account["partner_id"])
        return (account, partner) if partner else None

    async def _partner(self, partner_id: int) -> dict[str, Any] | None:
        return next((p for p in await self.repo.get_setting(partners.KEY) or [] if p["id"] == partner_id), None)

    def _signed_in(self, request: web.Request, account: dict[str, Any], body: dict[str, Any]) -> web.Response:
        res = web.json_response(body, headers={"Cache-Control": "no-store"})
        secure = request.secure or request.headers.get("X-Forwarded-Proto") == "https"
        res.set_cookie(COOKIE, self._token(account), max_age=SESSION_DAYS * 86400, httponly=True, secure=secure,
                       samesite="Strict", path="/partner")
        return res

    @staticmethod
    async def _body(request: web.Request) -> dict[str, Any] | None:
        if request.content_type != "application/json":  # a form of another site cannot send it
            return None
        try:
            body = await request.json()
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    def _blocked(self, keys: list[str]) -> bool:
        since = time.monotonic() - TRY_WINDOW
        self.tries = {k: fresh for k, v in self.tries.items() if (fresh := [t for t in v if t > since])}
        return any(len(self.tries.get(k, ())) >= TRIES for k in keys)

    async def login(self, request: web.Request) -> web.Response:
        body = await self._body(request)
        login, password = (body or {}).get("login"), (body or {}).get("password")
        if not isinstance(login, str) or not isinstance(password, str) or len(password) > PASSWORD_MAX:
            return fail(400, "bad_request", "Введите логин и пароль.")
        login = login.strip().lower()
        keys = [f"login:{login[:40]}", f"ip:{request.headers.get('X-Real-IP') or request.remote}"]
        if self._blocked(keys):
            return fail(429, "too_many", "Слишком много попыток. Подождите 15 минут.")
        for k in keys:  # counted before the slow check: tries sent at once are counted too
            self.tries.setdefault(k, []).append(time.monotonic())
        account = await self.repo.partner_account_by_login(login)
        ok = await check_password(password, account["password"] if account else NOBODY)
        if not ok or not account or not await self._partner(account["partner_id"]):
            return fail(401, "wrong", "Неверный логин или пароль.")
        for k in keys:
            self.tries.pop(k, None)
        await self.repo.partner_signed_in(account["id"])
        return self._signed_in(request, account, {"ok": True})

    async def logout(self, request: web.Request) -> web.Response:
        res = web.json_response({"ok": True})
        res.del_cookie(COOKIE, path="/partner")
        return res

    async def password(self, request: web.Request) -> web.Response:
        who, body = await self._who(request), await self._body(request)
        if not who:
            return self._out()
        old, new = (body or {}).get("old"), (body or {}).get("new")
        if not isinstance(old, str) or not isinstance(new, str) or not PASSWORD_MIN <= len(new) <= PASSWORD_MAX:
            return fail(400, "bad_password", f"Новый пароль — от {PASSWORD_MIN} символов.")
        key = [f"password:{who[0]['id']}"]
        if self._blocked(key):
            return fail(429, "too_many", "Слишком много попыток. Подождите 15 минут.")
        self.tries.setdefault(key[0], []).append(time.monotonic())
        if not await check_password(old, who[0]["password"]):
            return fail(400, "wrong", "Текущий пароль неверный.")
        account = await self.repo.set_partner_password(who[0]["id"], await hash_password(new))
        return self._signed_in(request, account, {"ok": True})  # the other devices are signed out

    @staticmethod
    def _out() -> web.Response:
        return fail(401, "unauthorized", "Войдите ещё раз.")

    # ------------------------------------------------------------------ what the kitchen sees
    def _view(self, o: dict[str, Any]) -> dict[str, Any]:
        view = {k: o[k] for k in ("id", "program", "kcal", "price_per_day", "days", "gift_days", "percent", "total",
                                  "cashback", "name", "phone", "address", "comment", "paid_at", "accepted_at",
                                  "cashback_at", "note", "created_at")}
        view.update(status=partners.order_status(o, today_local()), start=o["start_date"],
                    end=partners.last_day(o).isoformat(), district=self.system.t(f"nutr.district.{o['district']}"),
                    map=nutr.map_url(o["lat"], o["lng"]) if o["lat"] is not None else None,
                    manual=o["paid_ref"] == "manual", held_from=o["held_from"], resold=partners.resold(o),
                    freezes=[[f["from"], (date.fromisoformat(f["from"]) + timedelta(days=f["days"] - 1)).isoformat()]
                             for f in partners.freezes(o)],
                    # who had it before, the first of them paid the kitchen: the cashback is theirs
                    before=[{k: m[k] for k in ("until", "how", "name", "phone")} for m in partners.moves(o)])
        return view

    async def me(self, request: web.Request) -> web.Response:
        who = await self._who(request)
        if not who:
            return self._out()
        account, partner = who
        rows = await self.repo.partner_orders_all(partner["id"])
        today = today_local()
        paid = [o for o in rows if o["status"] == partners.ACTIVE]
        month = nutr.local_now().strftime("%Y-%m")

        def month_of(o: dict[str, Any]) -> str:  # Tashkent's month
            from datetime import datetime
            return nutr.local_now(datetime.fromisoformat(o["paid_at"])).strftime("%Y-%m")

        def eats(d: date) -> int:
            return sum(partners.delivers(o, d) for o in paid)
        return web.json_response({
            "login": account["login"], "partner": partner["name"], "logo": partners.media(partner)["logo"],
            "shown": bool(partner["active"]), "payme": partner_desk(self.cfg, partner.get("code")) is not None,
            "today": today.isoformat(),
            "stats": {"new": sum(o["status"] == partners.ACTIVE and not o["accepted_at"] for o in rows),
                      "unpaid": sum(o["status"] == partners.UNPAID for o in rows),
                      "today": eats(today), "tomorrow": eats(today + timedelta(days=1)),
                      "month": sum(o["total"] for o in paid if month_of(o) == month), "all": sum(o["total"] for o in paid),
                      "orders": len(paid), "cashback": sum(bool(o["cashback"]) and not o["cashback_at"] for o in paid)},
        }, headers={"Cache-Control": "no-store"})

    async def orders(self, request: web.Request) -> web.Response:
        who = await self._who(request)
        if not who:
            return self._out()
        want, q = request.query.get("status", ""), request.query.get("q", "").strip().lower()
        try:
            offset = max(0, int(request.query.get("offset", "0")))
        except ValueError:
            offset = 0
        items = [self._view(o) for o in await self.repo.partner_orders_all(who[1]["id"])]
        if want == "new":
            items = [o for o in items if o["status"] == partners.ACTIVE and not o["accepted_at"]]
        elif want == "cashback":
            items = [o for o in items if o["cashback"] and not o["cashback_at"]
                     and o["status"] in (partners.ACTIVE, partners.FINISHED)]
        elif want == "closed":
            items = [o for o in items if o["status"] in (partners.FINISHED, partners.CANCELLED, partners.REFUNDED)]
        elif want:
            items = [o for o in items if o["status"] == want]
        if q:
            digits = re.sub(r"\D", "", q)
            items = [o for o in items if q in o["name"].lower() or q.lstrip("№#") == str(o["id"])
                     or (len(digits) >= 3 and digits in o["phone"])]
        return web.json_response({"items": items[offset:offset + PAGE_SIZE], "total": len(items)},
                                 headers={"Cache-Control": "no-store"})

    async def day(self, request: web.Request) -> web.Response:
        """Who gets food that day, by district, and how many of each program to cook."""
        who = await self._who(request)
        if not who:
            return self._out()
        try:
            d = date.fromisoformat(request.query.get("date", ""))
        except ValueError:
            return fail(400, "bad_date", "Выберите день.")
        rows = [partners.person_on(o, d) for o in await self.repo.partner_orders_all(who[1]["id"])
                if o["status"] == partners.ACTIVE and partners.delivers(o, d)]
        cook: dict[str, int] = {}
        for o in rows:
            cook[o["program"]] = cook.get(o["program"], 0) + 1
        items = [{**self._view(o), "nth": partners.dates(o).index(d) + 1} for o in rows]
        return web.json_response({"date": d.isoformat(), "items": sorted(items, key=lambda o: (o["district"], o["id"])),
                                  "cook": sorted(cook.items())}, headers={"Cache-Control": "no-store"})

    async def action(self, request: web.Request) -> web.Response:
        """accept: seen; paid: the kitchen took the money itself; cancel: an order not paid; refund: the money taken by
        hand is given back (a Payme payment is returned in the Payme cabinet, Payme tells us); cashback: given; note."""
        who, body = await self._who(request), await self._body(request)
        if not who:
            return self._out()
        if body is None:
            return fail(400, "bad_request", "Не получилось. Обновите страницу.")
        order = await self.repo.partner_order(int(request.match_info["id"]))
        if not order or order["partner_id"] != who[1]["id"]:
            return fail(404, "not_found", "Заказ не найден.")
        action, oid = request.match_info["action"], order["id"]
        late = fail(409, "not_now", "Заказ уже изменился. Обновите страницу.")
        if action == "note":
            note = str(body.get("note") or "").strip()
            if len(note) > NOTE_MAX:
                return fail(400, "too_long", f"Не больше {NOTE_MAX} символов.")
            await self.repo.partner_note(oid, note)
        elif action == "paid":
            done = await self.repo.partner_pay(oid, "manual", nutr.earliest_day())
            if not done:
                return late
            await self.repo.partner_mark(oid, "accepted_at")
            await msgs.announce_paid(self.notifier, self.system, done)
        elif action == "cancel":
            done = await self.repo.partner_cancel(oid)
            if not done:
                return late
            await msgs.tell_person(self.notifier, self.system, done, "po.n.cancelled")
        elif action == "refund":
            if order["paid_ref"] != "manual":
                return fail(409, "payme", "Оплату через Payme верните в кабинете Payme: статус изменится сам.")
            if partners.resold(order):
                return fail(409, "resold", "Заказ перепродан другому клиенту. Напишите в Repass, чтобы вернуть деньги.")
            done = await self.repo.partner_refund(oid)
            if not done:
                return late
            await msgs.announce_refunded(self.notifier, self.system, done)
        elif order["status"] != partners.ACTIVE or (action == "cashback" and not order["cashback"]):
            return late
        else:
            await self.repo.partner_mark(oid, "accepted_at" if action == "accept" else "cashback_at")
        log.info("partner account %s: %s order %s", who[0]["id"], action, oid)
        return web.json_response({"order": self._view(await self.repo.partner_order(oid))})
