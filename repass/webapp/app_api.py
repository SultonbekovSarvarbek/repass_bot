"""The iPhone app's own doors: signing in, the profile, the phone's push token, deleting the account.

Everything else the app does goes through the Mini App's API (``Authorization: app <token>`` instead of Telegram's
signature), so the rules are the same whichever the person used.

Signing in through Telegram: the app asks for a sign-in and opens the bot by its link; the bot gives the person a code
and a button back to the app; the app sends the code with the secret it kept. A link sent to somebody else is of no use:
the code comes to the one who opened it, the secret stays in the phone that started.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from aiogram.exceptions import TelegramAPIError
from aiohttp import web

from ..bot import offers as offer_msgs
from ..bot import safe as safe_msgs
from ..bot.context import Ctx
from ..i18n import CITIES, LANGS
from ..repo import DS, LK, OS, SELLER, RepoError, no_telegram
from ..validators import DESC_MAX, normalize_phone, parse_name

log = logging.getLogger(__name__)

DEVICE = re.compile(r"[0-9a-f]{32,200}")

BACK_PAGE = """<!doctype html><html lang="{lang}"><head><meta charset="utf-8"><title>Repass</title>
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light dark"><style>
body {{ margin: 0; min-height: 100vh; display: grid; place-content: center; gap: 20px; padding: 24px; text-align: center;
  font: 17px/1.5 system-ui, sans-serif; background: #F2EEE3; color: #000D1F; }}
a {{ display: block; padding: 16px 28px; border-radius: 99px; background: #000D1F; color: #4EE40C; font-weight: 600; text-decoration: none; }}
b {{ font-size: 34px; letter-spacing: 6px; }}
@media (prefers-color-scheme: dark) {{ body {{ background: #000D1F; color: #fff; }} a {{ background: #4EE40C; color: #000D1F; }} }}
</style></head><body><div>{text}</div><b id="code"></b><a id="go" href="repass://login">{button}</a><script>
const code = /^#\\d{{6}}$/.test(location.hash) ? location.hash.slice(1) : "";
document.getElementById("code").textContent = code;
document.getElementById("go").href = "repass://login?code=" + code;
if (code) location.href = "repass://login?code=" + code;
</script></body></html>"""

# The Mini App's «Open the app»: Telegram opens only web links, so the way to the app leads through here.
OPEN_PAGE = BACK_PAGE.partition("<b id=")[0] + """<a href="repass://open">{button}</a>{store}<script>
location.href = "repass://open";
</script></body></html>"""
STORE_LINK = '<a href="{url}" style="background:none;color:inherit;font-weight:400;text-decoration:underline;padding:0">{text}</a>'


class AppApi:
    def __init__(self, server: Any):
        self.s, self.repo, self.cfg, self.notifier = server, server.repo, server.cfg, server.notifier

    def routes(self, r: web.UrlDispatcher) -> None:
        r.add_get("/app/login", self.back_page)
        r.add_get("/app/open", self.open_page)
        r.add_post("/auth/app/start", self.start)
        r.add_post("/auth/app/finish", self.finish)
        r.add_post("/auth/app/apple", self.apple)
        r.add_get("/api/app/me", self.me)
        r.add_post("/api/app/profile", self.profile)
        r.add_post("/api/app/device", self.device)
        r.add_post("/api/app/logout", self.logout)
        r.add_post("/api/app/delete", self.delete)

    # ------------------------------------------------------------------ plumbing
    @staticmethod
    def lang(request: web.Request) -> str:
        """The language chosen in the app; the one in the bot is left as it is."""
        return "uz" if request.headers.get("Accept-Language", "").lower().startswith("uz") else "ru"

    @staticmethod
    def token(request: web.Request) -> str:
        return request.headers.get("Authorization", "").partition(" ")[2]

    async def ctx(self, request: web.Request, token: str) -> Ctx | None:
        session = await self.repo.app_session(token)
        user = await self.repo.get_user(session["user_id"]) if session else None
        if user is None:
            return None
        await self.repo.visit(user["id"], "ios")
        return Ctx(self.repo, self.s.i18n, self.cfg, {**user, "lang": self.lang(request)})

    def _error(self, request: web.Request, status: int, code: str, key: str, field: str | None = None):
        from .server import ApiError
        return ApiError(status, code, self.s.i18n.t(self.lang(request), key), field)

    async def _signed_in(self, request: web.Request, user_id: int) -> web.Response:
        token = await self.repo.app_session_new(user_id, self.lang(request))
        await self.repo.save_device(user_id, "ios")  # the app on Android will have to say so itself
        return web.json_response({"token": token}, headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------------------ signing in
    async def back_page(self, request: web.Request) -> web.Response:
        """The bot's button leads here (Telegram opens only web links), and here is the button to the app. The code is
        after «#»: it never reaches the server or its logs."""
        lang = self.lang(request)
        t = self.s.i18n.t
        return web.Response(text=BACK_PAGE.format(lang=lang, text=t(lang, "ios.back"), button=t(lang, "ios.login_btn")),
                            content_type="text/html", headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    async def open_page(self, request: web.Request) -> web.Response:
        """Opens the app at once; the button is for a browser that asks first, the store for who has deleted it."""
        lang = request.query.get("lang")
        lang = lang if lang in ("ru", "uz") else self.lang(request)
        t = self.s.i18n.t
        store = STORE_LINK.format(url=self.cfg.app_store_url, text=t(lang, "ios.open_store")) if self.cfg.app_store_url else ""
        return web.Response(text=OPEN_PAGE.format(lang=lang, text=t(lang, "ios.open"), button=t(lang, "app.ask.app_open"), store=store),
                            content_type="text/html", headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    async def start(self, request: web.Request) -> web.Response:
        try:
            username = (await self.s.bot.me()).username
            login, secret = await self.repo.app_login_start()
        except (TelegramAPIError, RepoError):
            raise self._error(request, 503, "unavailable", "app.err.network") from None
        return web.json_response({"id": login, "secret": secret, "url": f"https://t.me/{username}?start=login_{login}"},
                                 headers={"Cache-Control": "no-store"})

    async def finish(self, request: web.Request) -> web.Response:
        body = await self.s._json(request)
        login, secret, code = (str(body.get(k) or "") for k in ("id", "secret", "code"))
        uid = await self.repo.app_login_finish(login, secret, re.sub(r"\D", "", code))
        if uid is None:
            raise self._error(request, 401, "bad_code", "ios.err.code", "code")
        return await self._signed_in(request, uid)

    async def apple(self, request: web.Request) -> web.Response:
        body = await self.s._json(request)
        apple = self.notifier.apple
        if apple is None or not apple.available:
            raise self._error(request, 503, "unavailable", "ios.err.apple")
        try:
            sub = await apple.identity(str(body.get("token") or ""), str(body.get("nonce") or ""))
        except Exception as e:  # noqa: BLE001 — Apple's keys could not be read
            log.warning("Apple sign-in: %s", type(e).__name__)
            raise self._error(request, 503, "unavailable", "app.err.network") from None
        if sub is None:
            raise self._error(request, 401, "unauthorized", "ios.err.apple")
        name = " ".join(str(body.get("name") or "").split())[:60] or None
        uid = await self.repo.apple_user(sub, name, self.lang(request))
        if body.get("code") and (refresh := await apple.refresh_token(str(body["code"]))):
            await self.repo.set_apple_refresh(uid, refresh)
        return await self._signed_in(request, uid)

    # ------------------------------------------------------------------ the account
    async def _me(self, ctx: Ctx) -> web.Response:
        u = await self.repo.get_user(ctx.user_id) or {}
        return web.json_response({
            "id": ctx.user_id, "name": u.get("contact_name") or u.get("tg_name") or "", "phone": u.get("contact_phone") or "",
            "username": u.get("username") or "", "apple": no_telegram(ctx.user_id), "waiting": await self.s._waiting(ctx),
            # the form to sell in the app; an app from before it does not look here
            "sell": {"fee": self.cfg.listing_fee if self.cfg.fee_enabled else 0, "shot_required": self.cfg.screenshot_required,
                     "cities": list(CITIES), "max": self.repo.listings_max, "desc_max": DESC_MAX,
                     "commission": self.repo.percent_for(LK.MEMBERSHIP), "installment_fee": self.repo.installment_fee,
                     "auto_price": self.cfg.auto_price, "instagram": self.cfg.instagram_url or None},
            "safe_fee": self.cfg.safe_fee, "operator": self.cfg.operator, "support_url": self.cfg.support_url})

    async def me(self, request: web.Request) -> web.Response:
        return await self._me(request[self.s.CTX])

    async def profile(self, request: web.Request) -> web.Response:
        ctx = request[self.s.CTX]
        body = await self.s._json(request)
        name = self.s._field(ctx, "name", parse_name, body.get("name"))
        phone = self.s._field(ctx, "phone", normalize_phone, body.get("phone"))
        await self.repo.save_contact(ctx.user_id, name, phone)
        return await self._me(ctx)

    async def device(self, request: web.Request) -> web.Response:
        body = await self.s._json(request)
        device = str(body.get("device") or "").lower()
        if device and not DEVICE.fullmatch(device):
            raise self._error(request, 400, "bad_request", "app.err.network")
        await self.repo.set_app_device(self.token(request), device or None, body.get("sandbox") is True, self.lang(request))
        return web.json_response({"ok": True})

    async def logout(self, request: web.Request) -> web.Response:
        await self.repo.app_session_end(self.token(request))
        return web.json_response({"ok": True})

    async def delete(self, request: web.Request) -> web.Response:
        """Everything still open is called off first, so that nobody waits for an answer that will not come."""
        ctx = request[self.s.CTX]
        uid = ctx.user_id
        if await self.repo.account_busy(uid):
            raise self._error(request, 409, "busy", "ios.err.busy")
        for deal in await self.repo.user_deals(uid, limit=1000):
            if deal["status"] == DS.REQUESTED:
                seller = self.repo.side_of(deal, uid) == SELLER
                act = self.repo.decline_deal if seller else self.repo.quit_deal
                await safe_msgs.announce(self.notifier, ctx, await act(deal["id"], uid),
                                         "declined" if seller else "cancelled", uid)
        for offer in await self.repo.user_offers(uid, limit=1000):
            if offer["status"] == OS.OPEN:
                await offer_msgs.announce(self.notifier, ctx, await self.repo.decline_offer(offer["id"], uid), "declined", uid)
        refresh = await self.repo.apple_refresh(uid)
        for lid in await self.repo.erase_account(uid):
            await self.s._notify_admins(ctx, "admin.n.deleted", lid)
        if refresh and self.notifier.apple:
            await self.notifier.apple.revoke(refresh)
        log.info("user %s deleted the account", uid)
        return web.json_response({"ok": True})
