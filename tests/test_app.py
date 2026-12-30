"""The iPhone app: signing in through the bot or with Apple, bargaining, pushes, deleting the account."""
import base64
import dataclasses
import hashlib
import json
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from repass.apple import Apple, Push, _b64, _unb64
from repass.bot.alerts import announce_listing
from repass.bot.context import Ctx
from repass.bot.notify import plain
from repass.i18n import I18n
from repass.repo import APPLE_ID_BASE, LS, OS
from repass.webapp.server import create_webapp

from .harness import Harness, buttons_of, text_of, texts
from .test_webapp import Api, repo_draft

SELLER, BUYER, OTHER, ADMIN = 1, 2, 3, 900
PRICE = 2_000_000
PHONE = "a" * 64


class FakeApple(Apple):
    """Apple with a key of our own: the token check is the real one, pushes are kept instead of sent."""

    def __init__(self, cfg):
        super().__init__(cfg)
        self.rsa = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.sent: list[tuple[str, bool, Push, int]] = []
        self.answer, self.revoked = "ok", []

    push_on = True

    async def _fetch_keys(self):
        n = self.rsa.public_key().public_numbers()
        return [{"kty": "RSA", "kid": "K1", "e": _b64(n.e.to_bytes(3, "big")), "n": _b64(n.n.to_bytes(256, "big"))}]

    def token(self, sub="apple-1", nonce="n", key=None, head=None, **over):
        claims = {"iss": "https://appleid.apple.com", "aud": "uz.repass.app", "exp": time.time() + 600, "sub": sub,
                  "nonce": hashlib.sha256(nonce.encode()).hexdigest(), **over}
        text = _b64(json.dumps(head or {"alg": "RS256", "kid": "K1"}).encode()) + "." + _b64(json.dumps(claims).encode())
        return text + "." + _b64((key or self.rsa).sign(text.encode(), padding.PKCS1v15(), hashes.SHA256()))

    async def refresh_token(self, code):
        return "refresh-" + code

    async def revoke(self, refresh_token):
        self.revoked.append(refresh_token)

    async def push(self, device, sandbox, push, badge=0):
        self.sent.append((device, sandbox, push, badge))
        return self.answer


@pytest.fixture
async def h(tmp_path):
    harness = await Harness(tmp_path / "app.db").start()
    harness.apple = harness.dp["notifier"].apple = FakeApple(harness.cfg)
    for uid in (SELLER, BUYER, OTHER, ADMIN):
        await harness.repo.touch_user(uid, f"user{uid}", f"Name{uid}")
        await harness.repo.set_lang(uid, "ru")
    yield harness
    await harness.stop()


class App(Api):
    async def post(self, path, body=None, lang="ru"):
        res = await self.client.post(path, json=body or {}, headers={"Accept-Language": lang})
        return res.status, await res.json()

    async def app(self, method, path, token, body=None, lang="ru"):
        res = await self.client.request(method, path, json=body, headers={"Authorization": f"app {token}", "Accept-Language": lang})
        return res.status, await res.json()


@pytest.fixture
async def api(h):
    async with TestClient(TestServer(create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"]))) as client:
        yield App(client, h.cfg.bot_token)


async def apple_in(h, api, sub="apple-1", **body) -> str:
    status, data = await api.post("/auth/app/apple", {"token": h.apple.token(sub), "nonce": "n", **body})
    assert status == 200, data
    return data["token"]


async def listing(h) -> int:
    lid = await h.repo.create_listing(SELLER, "ru", {**repo_draft(), "city": "tashkent", "price": PRICE, "seller_name": "Алишер"})
    await h.repo.approve(lid, ADMIN)
    return lid


# ------------------------------------------------------------------ signing in
async def test_sign_in_through_the_bot(h, api):
    _, start = await api.post("/auth/app/start")
    assert start["url"].endswith("?start=login_" + start["id"]) and len(start["url"].split("=")[1]) <= 64
    keys = {"id": start["id"], "secret": start["secret"]}
    assert (await api.post("/auth/app/finish", {**keys, "code": ""}))[0] == 401  # the bot is not opened yet

    said = text_of((await h.send(BUYER, "/start login_" + start["id"]))[-1])
    code = next(w for w in said.replace("<code>", " ").replace("</code>", " ").split() if w.isdigit() and len(w) == 6)
    assert await h.repo.app_login_code(start["id"], OTHER) is None  # the link is already somebody's

    assert (await api.post("/auth/app/finish", {"id": start["id"], "secret": "x", "code": code}))[0] == 401  # another phone
    status, data = await api.post("/auth/app/finish", {**keys, "code": f"{code[:3]} {code[3:]}"})
    assert status == 200
    assert (await api.post("/auth/app/finish", {**keys, "code": code}))[0] == 401  # once only
    _, me = await api.app("GET", "/api/app/me", data["token"])
    assert (me["id"], me["username"], me["apple"]) == (BUYER, "user2", False)

    assert (await api.app("POST", "/api/app/logout", data["token"]))[0] == 200
    assert (await api.app("GET", "/api/app/me", data["token"]))[0] == 401


async def test_wrong_codes_and_old_links_end_a_sign_in(h, api):
    login, secret = await h.repo.app_login_start()
    code = await h.repo.app_login_code(login, BUYER)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        assert await h.repo.app_login_finish(login, secret, wrong) is None
    assert await h.repo.app_login_finish(login, secret, code) is None

    login, secret = await h.repo.app_login_start()
    code = await h.repo.app_login_code(login, BUYER)
    await h.repo.db.execute("UPDATE app_logins SET created_at='2020-01-01T00:00:00+00:00'")
    assert await h.repo.app_login_finish(login, secret, code) is None
    assert "устарела" in text_of((await h.send(BUYER, "/start login_" + login))[-1])


async def test_the_bots_button_leads_back_with_the_code_out_of_the_logs(h, api):
    object.__setattr__(h.cfg, "webapp_url", "https://app.example.uz/")
    login, _ = await h.repo.app_login_start()
    url = buttons_of((await h.send(BUYER, "/start login_" + login))[-1])[0].url
    base, code = url.split("#")
    assert base == "https://app.example.uz/app/login" and len(code) == 6
    page = await (await api.client.get("/app/login")).text()
    assert "repass://login?code=" in page and "/^#\\d{6}$/" in page


async def test_the_mini_app_opens_the_app_through_a_page(h, api):
    page = await (await api.client.get("/app/open?lang=uz")).text()
    assert 'location.href = "repass://open"' in page and "Иловани очиш" in page and h.cfg.app_store_url in page and "{" + "store}" not in page
    assert "Открыть приложение" in await (await api.client.get("/app/open?lang=x")).text()


async def test_apple_sign_in_takes_only_apples_own_tokens(h, api):
    a, other = h.apple, rsa.generate_private_key(public_exponent=65537, key_size=2048)
    good = a.token()
    bad = [a.token(key=other), a.token(aud="com.other.app"), a.token(iss="https://evil.example"), a.token(exp=time.time() - 1),
           a.token(nonce="other"), a.token(head={"alg": "none", "kid": "K1"}), a.token(head={"alg": "RS256", "kid": "K9"}),
           good[:-6] + "AAAAAA", "x", ""]
    for token in bad:
        assert (await api.post("/auth/app/apple", {"token": token, "nonce": "n"}))[0] == 401
    first, again = await apple_in(h, api, name="Мадина", code="c1"), await apple_in(h, api)
    _, me = await api.app("GET", "/api/app/me", first)
    assert me["apple"] and me["id"] > APPLE_ID_BASE and me["name"] == "Мадина"
    assert (await api.app("GET", "/api/app/me", again))[1]["id"] == me["id"]  # the same person, the same account
    other_me = (await api.app("GET", "/api/app/me", await apple_in(h, api, "apple-2")))[1]
    assert other_me["id"] != me["id"] and other_me["id"] < 2 ** 53
    assert me["id"] not in [u["id"] for u in await h.repo.mailing_users()]


async def test_the_apps_doors_need_the_apps_session(h, api):
    for auth in ("app nothing", "session nothing", ""):
        res = await api.client.get("/api/app/me", headers={"Authorization": auth})
        assert res.status == 401
    assert (await api.call("POST", "/api/app/delete", BUYER))[0] == 401  # Telegram's signature does not open them


# ------------------------------------------------------------------ bargaining and pushes
async def test_bargaining_from_an_apple_account(h, api):
    lid, token = await listing(h), await apple_in(h, api)
    status, err = await api.app("POST", f"/api/listings/{lid}/offer", token, {"price": 1_500_000})
    assert (status, err["error"]) == (400, "need_phone")
    status, me = await api.app("POST", "/api/app/profile", token, {"name": "Мадина", "phone": "90 111 22 33"})
    assert status == 200 and me["phone"] == "+998901112233"
    assert (await api.app("POST", "/api/app/profile", token, {"name": "Мадина", "phone": "12"}))[0] == 400
    assert (await api.app("POST", "/api/app/device", token, {"device": PHONE, "sandbox": True}))[0] == 200

    h.session.calls.clear()
    status, data = await api.app("POST", f"/api/listings/{lid}/offer", token, {"price": 1_500_000})
    assert status == 200 and data["offer"]["state"] == "wait_buyer"
    said = texts(h.session.calls)
    assert "Мадина (iPhone)" in said and "+998901112233" in said and f"tg://user?id={me['id']}" not in said
    assert not h.apple.sent  # the seller has no app

    oid = data["offer"]["id"]
    _, seen = await api.call("GET", f"/api/offers/{oid}", SELLER)
    assert seen["offer"]["buyer"] == {"name": "Мадина", "username": None, "phone": "+998901112233"}
    h.session.calls.clear()
    await api.call("POST", f"/api/offers/{oid}/counter", SELLER, {"price": 1_800_000})
    assert me["id"] not in [getattr(c, "chat_id", None) for c in h.session.calls]  # nothing to Telegram
    device, sandbox, push, badge = h.apple.sent.pop()
    assert (device, sandbox, badge, push.link) == (PHONE, True, 1, f"offer:{oid}")
    assert push.title == "Продавец предложил свою цену" and "1 800 000" in push.body.replace("\xa0", " ") and "<" not in push.body

    _, data = await api.app("POST", f"/api/offers/{oid}/accept", token)
    assert data["offer"]["status"] == OS.AGREED and data["offer"]["seller"]["phone"]
    _, data = await api.app("POST", f"/api/listings/{lid}/deal", token)
    await api.call("POST", f"/api/deals/{data['deal']['id']}/accept", SELLER)
    assert h.apple.sent.pop()[2].link == f"deal:{data['deal']['id']}"


async def test_pushes_follow_the_phone(h, api):
    notifier, ctx = h.dp["notifier"], Ctx(h.repo, I18n(), h.cfg, {"id": 0, "lang": "ru"})
    first, second = await h.repo.app_session_new(BUYER, "ru"), await h.repo.app_session_new(OTHER, "ru")
    await api.app("POST", "/api/app/device", first, {"device": PHONE}, lang="uz")
    await h.repo.save_alert(BUYER, "", None)
    await announce_listing(notifier, ctx, await h.repo.get_listing(await listing(h)))
    sent = h.apple.sent.pop()
    assert sent[2].title == plain(I18n().t("uz", "alert.hit"))  # in the app's language, not the bot's
    assert sent[2].link.startswith("listing:")
    assert BUYER in [c.chat_id for c in h.session.calls]  # and in the chat, as before

    await api.app("POST", "/api/app/device", second, {"device": PHONE})  # another person signed in on the same phone
    assert await h.repo.app_devices(BUYER) == [] and len(await h.repo.app_devices(OTHER)) == 1
    h.apple.answer = "gone"
    await notifier.phones(ctx, OTHER, lambda c: Push("a", "b"))
    assert await h.repo.app_devices(OTHER) == []
    assert (await api.app("POST", "/api/app/device", second, {"device": "../../x"}))[0] == 400


async def test_push_token_is_signed_for_apple(h, tmp_path):
    key = ec.generate_private_key(ec.SECP256R1())
    path = tmp_path / "key.p8"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    cfg = h.cfg
    assert not Apple(cfg).push_on and await Apple(cfg).push(PHONE, False, Push("a", "b")) == "failed"
    apple = Apple(dataclasses.replace(cfg, apple_team_id="T", apple_key_id="K", apple_key_file=str(path)))
    assert apple.push_on
    asked = []

    class Http:
        async def post(self, url, headers, json):
            asked.append((url, headers, json))
            return type("R", (), {"status_code": 410, "json": lambda self: {"reason": "Unregistered"}})()
    apple._client = Http()
    assert await apple.push(PHONE, True, Push("Заголовок", "Текст", "offer:1"), 2) == "gone"
    url, headers, body = asked[0]
    assert url == f"https://api.sandbox.push.apple.com/3/device/{PHONE}" and headers["apns-topic"] == "uz.repass.app"
    assert body["aps"]["badge"] == 2 and body["link"] == "offer:1"
    head, claims, sig = headers["authorization"].removeprefix("bearer ").split(".")
    raw = _unb64(sig)
    key.public_key().verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                            f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))
    assert json.loads(_unb64(claims))["iss"] == "T"


# ------------------------------------------------------------------ deleting the account
async def test_deleting_the_account(h, api):
    lid = await listing(h)
    apple = await apple_in(h, api, code="c1")
    await api.app("POST", "/api/app/profile", apple, {"name": "Мадина", "phone": "901112233"})
    uid = (await api.app("GET", "/api/app/me", apple))[1]["id"]
    oid = (await api.app("POST", f"/api/listings/{lid}/offer", apple, {"price": 1_500_000}))[1]["offer"]["id"]
    assert (await api.app("POST", "/api/app/delete", apple))[0] == 200
    assert h.apple.revoked == ["refresh-c1"] and (await h.repo.get_offer(oid))["status"] == OS.DECLINED
    user = await h.repo.get_user(uid)
    assert not (user["tg_name"] or user["contact_name"] or user["contact_phone"])
    assert (await api.app("GET", "/api/app/me", apple))[0] == 401
    assert (await api.app("GET", "/api/app/me", await apple_in(h, api)))[1]["id"] != uid  # back again: a new account

    seller = await h.repo.app_session_new(SELLER, "ru")
    await h.repo.make_offer(lid, BUYER, 1_500_000)
    assert (await api.app("POST", "/api/app/delete", seller))[0] == 200
    row = await h.repo.get_listing(lid)
    assert row["status"] == LS.WITHDRAWN and row["deleted_at"] and not row["seller_phone"] and row["seller_name"] == "—"


async def test_no_deleting_in_the_middle_of_a_safe_deal(h, api):
    lid = await listing(h)
    offer = await h.repo.make_offer(lid, BUYER, 1_500_000)
    await h.repo.accept_offer(offer["id"], SELLER)
    deal = await h.repo.request_deal(lid, BUYER)
    await h.repo.accept_deal(deal["id"], SELLER)
    for uid in (BUYER, SELLER):
        token = await h.repo.app_session_new(uid, "ru")
        assert (await api.app("POST", "/api/app/delete", token))[0] == 409
    assert (await h.repo.get_user(BUYER))["tg_name"]


async def test_selling_in_the_app_is_billed_in_the_chat(h, api):
    """The form of the app: the same listing as from the bot; the app takes no money, the bill comes to the chat."""
    from .test_webapp import draft
    h.cfg.__dict__.update(listing_fee=30_000, payme_merchant_id="m", payme_key="k")
    token = await h.repo.app_session_new(SELLER, "ru")
    _, me = await api.app("GET", "/api/app/me", token)
    assert me["sell"]["fee"] == 30_000 and "tashkent" in me["sell"]["cities"]
    assert me["sell"]["commission"] == h.repo.commission_percent and me["sell"]["auto_price"] is False
    before = len(h.to(SELLER))
    status, data = await api.app("POST", "/api/listings", token, draft(club="ozone", freeze_days=20))
    assert status == 201 and data == {"id": data["id"], "unpaid": True, "billed": True}  # no link to pay by
    row = await h.repo.get_listing(data["id"])
    assert (row["status"], row["club"], row["freeze_days"], row["fee_amount"]) == (LS.UNPAID, "ozone", 20, 30_000)
    bill, = h.to(SELLER)[before:]
    assert "30\xa0000 сум" in bill.text and "Payme" in buttons_of(bill)[0].text and buttons_of(bill)[0].url
    # sent again when it got lost; not for somebody else's listing
    status, again = await api.app("POST", f"/api/listings/{data['id']}/invoice", token)
    assert status == 200 and again["billed"] and len(h.to(SELLER)) == before + 2
    other = await h.repo.app_session_new(OTHER, "ru")
    assert (await api.app("POST", f"/api/listings/{data['id']}/invoice", other))[0] == 404
    h.session.blocked.add(SELLER)
    assert (await api.app("POST", f"/api/listings/{data['id']}/invoice", token))[1]["billed"] is False


async def test_an_apple_account_cannot_sell(h, api):
    from .test_webapp import draft
    token = await apple_in(h, api)
    status, data = await api.app("POST", "/api/listings", token, draft())
    assert status == 409 and data["error"] == "no_telegram" and "Telegram" in data["message"]
    assert (await api.app("POST", "/api/screenshot", token))[1]["error"] == "no_telegram"
