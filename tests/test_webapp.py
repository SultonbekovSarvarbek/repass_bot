"""Mini App API through a real aiohttp server: signed initData, same rules as in the bot."""
import hashlib
import hmac
import json
import time
from datetime import date, timedelta
from urllib.parse import urlencode

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from repass.i18n import I18n
from repass.repo import LS, today_local
from repass.usage import add_months
from repass.webapp.server import WebApp, create_webapp

from .harness import Harness, buttons_of, text_of, texts

SELLER, BUYER, STRANGER, ADMIN = 1, 2, 3, 900
END = (today_local() + timedelta(days=200)).isoformat()


def init_data(token: str, uid: int, *, age: int = 0, lang: str = "ru") -> str:
    """What Telegram hands to the page: fields signed with a key derived from the bot token."""
    fields = {
        "auth_date": str(int(time.time()) - age),
        "query_id": "AAF",
        "user": json.dumps({"id": uid, "first_name": f"Name{uid}", "username": f"user{uid}", "language_code": lang}),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class Api:
    def __init__(self, client: TestClient, token: str):
        self.client, self.token = client, token

    async def call(self, method, path, uid, body=None, **kw):
        headers = {"Authorization": "tma " + init_data(self.token, uid, **kw)}
        res = await self.client.request(method, path, json=body, headers=headers)
        return res.status, await res.json()


@pytest.fixture
async def h(tmp_path):
    harness = await Harness(tmp_path / "bot.db").start()
    yield harness
    await harness.stop()


@pytest.fixture
async def api(h):
    app = create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"])
    async with TestClient(TestServer(app)) as client:
        yield Api(client, h.cfg.bot_token)


def draft(**over):
    body = {"city": "tashkent", "tariff": "Безлимит 12 месяцев", "end_date": END, "price": "2 000 000",
            "description": "Осталось 7 месяцев", "name": "Алишер", "phone": "+998 90 111 22 33",
            "accepted_price": 2_000_000, "screenshot": None, "paid_in_full": True,
            "kind": "membership", "tariff_days": 365, "accept": True}
    body.update(over)
    return body


async def publish(h, api, uid=SELLER, **over) -> int:
    status, data = await api.call("POST", "/api/listings", uid, draft(**over))
    assert status == 201, data
    await h.repo.approve(data["id"], ADMIN)
    return data["id"]


# ------------------------------------------------------------------ access
async def test_page_is_served_without_auth(api):
    res = await api.client.get("/")
    assert res.status == 200 and "telegram-web-app.js" in await res.text()


async def test_api_needs_valid_telegram_signature(api):
    for headers in ({}, {"Authorization": "tma user=%7B%22id%22%3A1%7D&hash=00"},
                    {"Authorization": "tma " + init_data("42:OTHER", SELLER)},
                    {"Authorization": "Bearer " + init_data(api.token, SELLER)}):
        res = await api.client.get("/api/bootstrap", headers=headers)
        assert res.status == 401
    status, _ = await api.call("GET", "/api/bootstrap", SELLER, age=2 * 24 * 3600)
    assert status == 401  # an old initData string cannot be replayed forever
    status, _ = await api.call("GET", "/api/bootstrap", SELLER)
    assert status == 200


def login_data(token: str, uid: int, *, age: int = 0, **extra) -> dict:
    """What the Login Widget hands to the website: fields signed with SHA256(bot token)."""
    fields = {"id": uid, "first_name": f"Name{uid}", "username": f"user{uid}", "auth_date": int(time.time()) - age, **extra}
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    fields["hash"] = hmac.new(hashlib.sha256(token.encode()).digest(), check.encode(), hashlib.sha256).hexdigest()
    return fields


async def web_login(api, uid: int, **kw) -> tuple[int, dict]:
    res = await api.client.post("/auth/telegram", json=login_data(api.token, uid, **kw))
    return res.status, await res.json()


async def test_website_signs_in_with_telegram(h, api):
    """The website: the Login Widget's answer gives a session; the same account as in the bot and the Mini App."""
    res = await api.client.get("/auth/bot")
    assert res.status == 200 and (await res.json())["bot"]
    lid = await publish(h, api)  # listed from the Mini App
    status, data = await web_login(api, SELLER, last_name="Last")
    assert status == 200 and data["token"]
    assert (await h.repo.get_user(SELLER))["tg_name"] == "Name1 Last"
    auth = {"Authorization": "session " + data["token"]}
    res = await api.client.get("/api/my", headers=auth)
    assert res.status == 200 and [x["id"] for x in (await res.json())["items"]] == [lid]
    res = await api.client.post("/api/listings", json=draft(price="2 500 000", accepted_price=2_500_000), headers=auth)
    assert res.status == 201  # listed from the website: the bot's rules and moderation
    created = (await res.json())["id"]
    assert (await h.repo.get_listing(created))["seller_id"] == SELLER
    v = await h.repo.visit_stats()
    assert v["today_web"] == 1


async def test_website_rejects_forged_and_old_logins(h, api):
    for body in ({**login_data(api.token, SELLER), "id": STRANGER},          # someone else's id
                 login_data("42:OTHER", SELLER),                              # another bot's signature
                 login_data(api.token, SELLER, age=2 * 24 * 3600),            # replayed days later
                 {**login_data(api.token, SELLER), "extra": "x"},             # not what the widget sends
                 {"id": SELLER}):
        res = await api.client.post("/auth/telegram", json=body)
        assert res.status == 401
    assert await h.repo.get_user(SELLER) is None


async def test_website_session_is_checked(h, api):
    _, data = await web_login(api, SELLER)
    uid, expires, sig = data["token"].split(".")
    for token in (f"{BUYER}.{expires}.{sig}", f"{uid}.{int(expires) + 1}.{sig}", "garbage", ""):
        res = await api.client.get("/api/my", headers={"Authorization": "session " + token})
        assert res.status == 401
    old = WebApp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"]).session_token(SELLER, now=time.time() - 31 * 24 * 3600)
    res = await api.client.get("/api/my", headers={"Authorization": "session " + old})
    assert res.status == 401  # a month on: sign in again


async def test_tampered_user_is_rejected(api):
    forged = init_data(api.token, SELLER).replace("Name1", "Name9")
    res = await api.client.get("/api/my", headers={"Authorization": "tma " + forged})
    assert res.status == 401


async def test_bootstrap_language_and_switch(h, api):
    status, data = await api.call("GET", "/api/bootstrap", SELLER, lang="uz")
    assert status == 200 and data["lang"] == "uz" and data["texts"]["app.tab.sell"] == "Сотиш"
    assert (await h.repo.get_user(SELLER))["lang"] is None  # a guess is not saved: the bot still asks
    # Only page texts leave the server — no admin texts
    assert not [k for k in data["texts"] if k.startswith(("admin.", "notify."))]
    status, data = await api.call("POST", "/api/lang", SELLER, {"lang": "ru"}, lang="uz")
    assert data["lang"] == "ru" and (await h.repo.get_user(SELLER))["lang"] == "ru"
    status, _ = await api.call("POST", "/api/lang", SELLER, {"lang": "en"})
    assert status == 400


# ------------------------------------------------------------------ selling
async def test_catalog_is_sorted_newest_first(h, api):
    mid = await publish(h, api, price="2 000 000", accepted_price=2_000_000)
    high = await publish(h, api, price="3 500 000", accepted_price=3_500_000)
    low = await publish(h, api, price="1 500 000", accepted_price=1_500_000)
    _, cat = await api.call("GET", "/api/catalog", BUYER)
    assert [x["id"] for x in cat["items"]] == [low, high, mid]  # whatever the price: a paid raise puts one first


async def test_only_old_listings_are_negotiable_or_fixed(h, api):
    """A new listing says how to pay instead: whatever the app sends, «negotiable» is not saved. One made
    before the commission went on top keeps it — shown to buyers, switched on and off when it is edited."""
    new = await publish(h, api, price_negotiable=True)
    old = await publish(h, api)
    await h.repo.db.execute("UPDATE listings SET fee_on_top=0, price_negotiable=1 WHERE id=?", (old,))
    await h.repo.db.commit()
    assert (await h.repo.get_listing(new))["price_negotiable"] == 0
    _, cat = await api.call("GET", "/api/catalog", BUYER)
    assert {x["id"]: (x["price_negotiable"], x["fee_on_top"]) for x in cat["items"]} == {new: (False, True), old: (True, False)}
    status, _ = await api.call("PUT", f"/api/listings/{old}", SELLER, draft(price_negotiable=True))
    assert status == 200 and (await h.repo.get_listing(old))["price_negotiable"] == 1
    # Only a real JSON true counts; the flag can be switched off on edit
    status, _ = await api.call("PUT", f"/api/listings/{old}", SELLER, draft(price_negotiable="yes"))
    assert status == 200 and (await h.repo.get_listing(old))["price_negotiable"] == 0


async def test_create_listing_goes_to_moderation_and_notifies_admin(h, api):
    await h.repo.touch_user(ADMIN, "boss", "Boss")
    # a new listing is not sent until the offer and the commission of a safe deal are ticked
    for unticked in (draft(accept=False), {k: v for k, v in draft().items() if k != "accept"}):
        status, err = await api.call("POST", "/api/listings", SELLER, unticked)
        assert (status, err["field"], err["message"]) == (400, "accept", "Отметьте согласие с офертой и комиссией.")
    assert (await h.repo.seller_listings(SELLER, 10, 0))[1] == 0
    status, data = await api.call("POST", "/api/listings", SELLER, draft())
    assert status == 201
    listing = await h.repo.get_listing(data["id"])
    assert listing["terms_accepted_at"]  # when it was ticked: kept with the listing, shown to the admins
    await h.repo.set_lang(ADMIN, "ru")
    assert "Оферта принята:" in texts(await h.click(ADMIN, f"ad:open:{data['id']}:0:"))
    # the form sends the seller's own price: buyers see it with the commission (10% in the tests) on top
    assert listing["status"] == LS.PENDING and (listing["price"], listing["fee_on_top"]) == (2_200_000, 1)
    assert listing["seller_phone"] == "+998901112233" and listing["fee_amount"] is None  # payments are off
    assert f"№{data['id']}" in h.texts_to(ADMIN)
    assert h.button(ADMIN, "Открыть").startswith(f"ad:open:{data['id']}:")
    # Not in the catalog until approved
    _, cat = await api.call("GET", "/api/catalog", BUYER)
    assert cat["total"] == 0
    # Contacts are remembered for the next form
    _, boot = await api.call("GET", "/api/bootstrap", SELLER)
    assert boot["user"] == {"name": "Алишер", "phone": "+998901112233", "username": f"user{SELLER}"}


@pytest.mark.parametrize("over, code, field", [
    ({"city": "moscow"}, "bad_city", "city"),
    ({"end_date": "2020-01-01"}, "bad_date_past", "end_date"),
    ({"end_date": "31.05.2027"}, "bad_date_format", "end_date"),
    ({"start_date": "2999-01-01"}, "bad_start_future", "start_date"),
    ({"start_date": "01.01.2026"}, "bad_date_format", "start_date"),
    ({"price": "100", "accepted_price": 100}, "bad_price", "price"),
    ({"price": 2000000.5}, "bad_price", "price"),
    ({"description": "пишите @alisher_fit"}, "bad_contacts", "description"),
    ({"description": "x" * 501}, "bad_desc_long", "description"),
    ({"name": ""}, "bad_name", "name"),
    ({"phone": "12"}, "bad_phone", "phone"),
    ({"phone": None}, "bad_phone", "phone"),  # buyers call the seller: the phone is required
    ({"screenshot": {"file_id": "someone-elses", "sig": "0" * 32}}, "bad_photo", "screenshot"),
])
async def test_create_listing_validation(h, api, over, code, field):
    status, data = await api.call("POST", "/api/listings", SELLER, draft(**over))
    assert (status, data["error"], data["field"]) == (400, code, field)
    assert data["message"] and "{" not in data["message"]
    assert (await h.repo.seller_listings(SELLER, 10, 0))[1] == 0


async def test_screenshot_upload_and_use(h, api):
    form = FormData()
    form.add_field("file", b"\x89PNG fake", filename="shot.png", content_type="image/png")
    headers = {"Authorization": "tma " + init_data(api.token, SELLER)}
    res = await api.client.post("/api/screenshot", data=form, headers=headers)
    assert res.status == 200
    shot = await res.json()
    assert "только администратор" in h.texts_to(SELLER)  # the picture went to the seller's own chat
    # The reference is bound to the uploader
    status, data = await api.call("POST", "/api/listings", STRANGER, draft(screenshot=shot))
    assert (status, data["error"]) == (400, "bad_photo")
    status, data = await api.call("POST", "/api/listings", SELLER, draft(screenshot=shot))
    assert status == 201
    assert (await h.repo.get_listing(data["id"]))["screenshot_file_id"] == shot["file_id"]

    form = FormData()
    form.add_field("file", b"not a picture", filename="a.txt", content_type="text/plain")
    res = await api.client.post("/api/screenshot", data=form, headers=headers)
    assert res.status == 400


# ------------------------------------------------------------------ catalog and contacts
async def test_catalog_shows_only_public_fields(h, api):
    lid = await publish(h, api)
    await publish(h, api, uid=STRANGER, city="samarkand", price="1500000", accepted_price=1_500_000)
    status, cat = await api.call("GET", "/api/catalog", BUYER)
    assert status == 200 and cat["total"] == 2
    assert {c["code"]: c["count"] for c in cat["cities"]} == {"tashkent": 1, "samarkand": 1}
    for item in cat["items"]:
        assert set(item) == {"id", "city", "tariff", "end_date", "start_date", "usage", "price", "price_negotiable",
                             "description", "kind", "left",
                             "month_cost", "tariff_days", "freeze_days", "bonus_days", "card_end_date", "sold", "club", "verified",
                             "fee_on_top", "installment", "top", "vip"}
        # The 1Fit tariff is not asked any more: whatever an old app sends is not stored.
        assert item["start_date"] is None and item["tariff_days"] is None
    _, only = await api.call("GET", "/api/catalog?city=samarkand", BUYER)
    assert [i["city"] for i in only["items"]] == ["samarkand"]

    # The card itself carries the seller's contacts — a regular marketplace — but never the screenshot.
    status, card = await api.call("GET", f"/api/listings/{lid}", BUYER)
    assert status == 200 and card["own"] is False
    assert card["listing"]["seller"] == {"name": "Алишер", "phone": "+998901112233", "username": f"user{SELLER}",
                                         "user_id": SELLER}
    assert "screenshot" not in json.dumps(card)


# ------------------------------------------------------------------ my listings
async def test_my_listings_are_private_to_the_seller(h, api):
    status, data = await api.call("POST", "/api/listings", SELLER, draft())
    lid = data["id"]
    _, mine = await api.call("GET", "/api/my", SELLER)
    assert [(x["id"], x["status"], x["fee_due"]) for x in mine["items"]] == [(lid, "pending", False)]
    assert mine["items"][0]["seller_phone"] == "+998901112233"
    _, other = await api.call("GET", "/api/my", STRANGER)
    assert other["items"] == []
    # A pending listing is visible to its seller only
    status, card = await api.call("GET", f"/api/listings/{lid}", SELLER)
    assert status == 200 and card["own"] is True and card["listing"]["can_edit"]
    status, _ = await api.call("GET", f"/api/listings/{lid}", STRANGER)
    assert status == 404
    for method, path in (("PUT", f"/api/listings/{lid}"), ("POST", f"/api/listings/{lid}/withdraw"),
                         ("POST", f"/api/listings/{lid}/sold"), ("POST", f"/api/listings/{lid}/invoice")):
        status, data = await api.call(method, path, STRANGER, draft())
        assert (status, data["error"]) == (404, "not_found")
    assert (await h.repo.get_listing(lid))["status"] == LS.PENDING


async def test_edit_sends_back_to_moderation(h, api):
    lid = await publish(h, api)
    await h.repo.touch_user(ADMIN, "boss", "Boss")
    status, data = await api.call("PUT", f"/api/listings/{lid}", SELLER, draft(price="1 500 000"))
    assert status == 200
    listing = await h.repo.get_listing(lid)
    assert (listing["status"], listing["price"], listing["published_at"]) == (LS.PENDING, 1_650_000, None)
    assert "повторной модерации" in h.texts_to(ADMIN)
    _, cat = await api.call("GET", "/api/catalog", BUYER)
    assert cat["total"] == 0


async def test_short_edit_of_the_time_left_the_freeze_and_the_text(h, api):
    lid = await publish(h, api, bonus_days=30)
    await h.repo.touch_user(ADMIN, "boss", "Boss")
    before = await h.repo.get_listing(lid)
    _, mine = await api.call("GET", "/api/my", SELLER)
    left, path = mine["items"][0]["left"], f"/api/listings/{lid}/terms"
    same = {"left": left, "freeze_days": 0, "description": before["description"]}
    status, data = await api.call("POST", path, SELLER, same)
    assert (status, data["error"]) == (400, "same")
    for bad in (None, {"n": 0, "unit": "m"}, {"n": 37, "unit": "m"}, {"n": True, "unit": "m"}, {"n": 3, "unit": "y"}):
        status, data = await api.call("POST", path, SELLER, {**same, "left": bad})
        assert (status, data["field"]) == (400, "left")
    status, data = await api.call("POST", path, SELLER, {**same, "freeze_days": 400})
    assert (status, data["field"]) == (400, "freeze_days")
    status, _ = await api.call("POST", path, STRANGER, same)
    assert status == 404
    assert (await h.repo.get_listing(lid))["status"] == LS.APPROVED  # nothing of that touched it

    # the text and the freeze only: the exact last day stays
    status, _ = await api.call("POST", path, SELLER, {"left": left, "freeze_days": 20, "description": "Новый текст"})
    assert status == 200
    now = await h.repo.get_listing(lid)
    assert (now["status"], now["freeze_days"], now["description"]) == (LS.PENDING, 20, "Новый текст")
    assert "повторной модерации" in h.texts_to(ADMIN)
    kept = ("end_date", "bonus_days", "price", "city", "club", "seller_name", "seller_phone", "installment", "fee_on_top")
    assert [now[k] for k in kept] == [before[k] for k in kept]

    # another number of months is counted from today, the bonus days in it
    status, _ = await api.call("POST", path, SELLER, {"left": {"n": 5, "unit": "m"}, "freeze_days": 0, "description": ""})
    assert status == 200
    now = await h.repo.get_listing(lid)
    assert now["end_date"] == add_months(today_local(), 5).isoformat() and now["bonus_days"] == 30
    assert (now["freeze_days"], now["description"], now["price"]) == (0, "", before["price"])
    _, mine = await api.call("GET", "/api/my", SELLER)
    assert mine["items"][0]["left"] == {"n": 5, "unit": "m"}

    # fewer days than the bonus: some of them are used already
    status, _ = await api.call("POST", path, SELLER, {"left": {"n": 10, "unit": "d"}, "freeze_days": 0, "description": ""})
    now = await h.repo.get_listing(lid)
    assert status == 200 and now["bonus_days"] == 9
    assert now["end_date"] == (today_local() + timedelta(days=10)).isoformat()


async def test_short_edit_is_not_for_a_sold_one(h, api):
    lid = await publish(h, api)
    await api.call("POST", f"/api/listings/{lid}/sold", SELLER)
    status, data = await api.call("POST", f"/api/listings/{lid}/terms", SELLER,
                                  {"left": {"n": 5, "unit": "m"}, "freeze_days": 0, "description": ""})
    assert (status, data["error"]) == (409, "bad_status")


def test_add_months_keeps_to_the_month():
    assert add_months(date(2026, 8, 31), 6) == date(2027, 2, 28)
    assert add_months(date(2026, 12, 26), 12) == date(2027, 12, 26)


async def test_withdraw_and_sold(h, api):
    await h.repo.touch_user(ADMIN, "boss", "Boss")
    lid = await publish(h, api)
    status, data = await api.call("POST", f"/api/listings/{lid}/withdraw", SELLER)
    assert status == 200 and data["listing"]["status"] == "withdrawn" and not data["listing"]["can_withdraw"]
    assert "снял объявление" in h.texts_to(ADMIN)
    status, data = await api.call("POST", f"/api/listings/{lid}/withdraw", SELLER)
    assert (status, data["error"]) == (409, "bad_status")
    _, cat = await api.call("GET", "/api/catalog", BUYER)
    assert cat["total"] == 0

    sold = await publish(h, api)
    _, mine = await api.call("GET", "/api/my", SELLER)
    assert next(x for x in mine["items"] if x["id"] == sold)["can_sold"] is True
    status, data = await api.call("POST", f"/api/listings/{sold}/sold", SELLER)
    assert status == 200 and data["listing"]["status"] == "sold" and not data["listing"]["can_sold"]
    assert not data["listing"]["can_edit"]
    status, data = await api.call("POST", f"/api/listings/{sold}/sold", SELLER)
    assert (status, data["error"]) == (409, "bad_status")
    assert "отметил объявление" in h.texts_to(ADMIN)
    status, data = await api.call("GET", f"/api/listings/{sold}", BUYER)
    assert status == 200 and data["listing"]["sold"] is True and "seller" not in data["listing"]
    status, _ = await api.call("POST", f"/api/listings/{sold}/contact", BUYER, {"action": "call"})
    assert status == 404
    _, cat = await api.call("GET", "/api/catalog", BUYER)
    assert [(x["id"], x["sold"]) for x in cat["items"]] == [(sold, True)]


async def test_seller_deletes_and_admin_restores(h, api):
    await h.repo.touch_user(ADMIN, "boss", "Boss")
    lid = await publish(h, api)
    status, data = await api.call("POST", f"/api/listings/{lid}/delete", SELLER)
    assert (status, data["error"]) == (409, "bad_status")  # still on sale: withdraw it first
    status, data = await api.call("POST", f"/api/listings/{lid}/withdraw", SELLER)
    assert data["listing"]["can_delete"] is True
    status, _ = await api.call("POST", f"/api/listings/{lid}/delete", BUYER)
    assert status == 404  # not theirs
    status, data = await api.call("POST", f"/api/listings/{lid}/delete", SELLER)
    assert (status, data) == (200, {"deleted": lid})
    assert "удалил объявление" in h.texts_to(ADMIN)

    # gone for the seller: the list, the card and every action
    _, mine = await api.call("GET", "/api/my", SELLER)
    assert mine == {"items": [], "total": 0}
    for method, path in (("GET", f"/api/listings/{lid}"), ("PUT", f"/api/listings/{lid}"),
                         ("POST", f"/api/listings/{lid}/delete"), ("POST", f"/api/listings/{lid}/invoice")):
        status, _ = await api.call(method, path, SELLER, draft() if method == "PUT" else None)
        assert status == 404, path
    # the row is kept, as it was, and the admin gives it back
    kept = await h.repo.get_listing(lid)
    assert kept["status"] == LS.WITHDRAWN and kept["deleted_at"]
    restored = await h.repo.restore(lid, ADMIN)
    assert restored["deleted_at"] is None
    _, mine = await api.call("GET", "/api/my", SELLER)
    assert [x["id"] for x in mine["items"]] == [lid]

    # a sold one leaves the catalog too once its seller deletes it
    sold = await publish(h, api)
    await api.call("POST", f"/api/listings/{sold}/sold", SELLER)
    await api.call("POST", f"/api/listings/{sold}/delete", SELLER)
    _, cat = await api.call("GET", "/api/catalog", BUYER)
    assert cat["total"] == 0
    status, _ = await api.call("GET", f"/api/listings/{sold}", BUYER)
    assert status == 404


async def test_listing_fee_in_the_mini_app(tmp_path):
    h = await Harness(tmp_path / "fee.db", fee=30_000, payment_token="CLICK:TEST").start()
    links = []

    async def fake_link(bot, ctx, listing):
        links.append(listing["id"])
        return f"https://t.me/$invoice-{listing['id']}"
    import repass.webapp.server as server
    real, server.fee_invoice_link = server.fee_invoice_link, fake_link
    try:
        await h.repo.touch_user(ADMIN, "boss", "Boss")
        app = create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"])
        async with TestClient(TestServer(app)) as client:
            api = Api(client, h.cfg.bot_token)
            _, boot = await api.call("GET", "/api/bootstrap", SELLER)
            assert boot["vars"]["fee"] == 30_000 and "30" in boot["vars"]["fee_text"]
            status, made = await api.call("POST", "/api/listings", SELLER, draft())
            lid = made["id"]
            assert status == 201 and made["invoice_url"] == f"https://t.me/$invoice-{lid}"
            assert (await h.repo.get_listing(lid))["status"] == LS.UNPAID
            assert h.texts_to(ADMIN) == ""  # the admins hear of it once it is paid
            _, mine = await api.call("GET", "/api/my", SELLER)
            own = mine["items"][0]
            assert (own["status"], own["fee"], own["fee_due"], own["can_pay"]) == ("unpaid", 30_000, True, True)
            status, inv = await api.call("POST", f"/api/listings/{lid}/invoice", SELLER)
            assert status == 200 and inv["invoice_url"]
            status, err = await api.call("POST", f"/api/listings/{lid}/invoice", STRANGER)
            assert status == 404
            # editing an unpaid listing keeps it unpaid and offers the payment again
            status, edited = await api.call("PUT", f"/api/listings/{lid}", SELLER, draft(price="1 900 000"))
            assert status == 200 and edited["invoice_url"]
            assert (await h.repo.get_listing(lid))["status"] == LS.UNPAID
            # paid (the bot gets Telegram's payment message): no more invoices
            await h.repo.pay_fee(lid, SELLER, 30_000, "UZS", "charge-1")
            status, err = await api.call("POST", f"/api/listings/{lid}/invoice", SELLER)
            assert (status, err["error"]) == (409, "already")
            status, edited = await api.call("PUT", f"/api/listings/{lid}", SELLER, draft())
            assert status == 200 and "invoice_url" not in edited
            assert "повторной модерации" in h.texts_to(ADMIN)
    finally:
        server.fee_invoice_link = real
        await h.stop()


# ------------------------------------------------------------------ bot side
def _markups(calls):
    return [c.reply_markup for c in calls if getattr(c, "reply_markup", None) is not None]


async def known(h, uid):
    """Has opened the Mini App (on a computer) and left the number: the chat is open (tests/test_gate.py)."""
    await h.repo.save_device(uid, "desktop")
    await h.repo.save_phone(uid, "+998901112233")


async def test_app_command_only_when_configured(h):
    await h.send(SELLER, "/start")
    await h.click(SELLER, "lang:ru")
    calls = await h.send(SELLER, "/app")
    assert not [m for m in _markups(calls) if hasattr(m, "inline_keyboard")]
    object.__setattr__(h.cfg, "webapp_url", "https://app.example.com/")
    await known(h, SELLER)
    calls = await h.send(SELLER, "/app")
    button = calls[-1].reply_markup.inline_keyboard[0][0]
    assert button.web_app.url == "https://app.example.com/"
    food = calls[-1].reply_markup.inline_keyboard[1][0]  # under it: the app straight on «Питание»
    assert "Питание" in food.text and food.web_app.url == "https://app.example.com/?nutrition=1"
    notify = calls[-1].reply_markup.inline_keyboard[2][0]  # then: the app straight on the alerts screen
    assert "Включить уведомления" in notify.text and notify.web_app.url == "https://app.example.com/?alerts=1"


async def test_chat_keeps_only_the_open_app_button(h):
    object.__setattr__(h.cfg, "webapp_url", "https://app.example.com/")
    await h.send(SELLER, "/start")
    await known(h, SELLER)
    calls = await h.click(SELLER, "lang:ru")
    calls += await h.send(SELLER, "/start")
    calls += await h.send(SELLER, "что-то непонятное")
    calls += await h.send(SELLER, "/menu")
    markups = _markups(calls)
    # The old reply keyboard is removed and never sent again
    assert any(type(m).__name__ == "ReplyKeyboardRemove" for m in markups)
    assert not [m for m in markups if hasattr(m, "keyboard")]
    buttons = [b for m in markups if hasattr(m, "inline_keyboard") for row in m.inline_keyboard for b in row]
    # each time: «Open the app», «Питание», «Turn on notifications» (the app on its alerts screen) and the App Store
    assert [b.web_app.url for b in buttons if b.web_app] == ["https://app.example.com/", "https://app.example.com/?nutrition=1",
                                                             "https://app.example.com/?alerts=1"] * 4
    assert [b.url for b in buttons if b.url] == [h.cfg.app_store_url] * 5  # and under «language changed»
    assert "Выберите действие в меню" not in h.texts_to(SELLER)
    assert "подписка на питание" in h.texts_to(SELLER)  # the welcome offers «Питание»


async def test_start_date_shows_usage(h, api):
    from datetime import date, timedelta

    from repass.repo import today_local
    start = (today_local() - timedelta(days=165)).isoformat()
    end = (today_local() + timedelta(days=200)).isoformat()
    lid = await publish(h, api, start_date=start, end_date=end)
    status, card = await api.call("GET", f"/api/listings/{lid}", BUYER)
    assert status == 200
    assert card["listing"]["start_date"] == start
    assert card["listing"]["usage"] == {"used": 5, "total": 12, "unit": "m", "pct": 45}
    _, boot = await api.call("GET", "/api/bootstrap", SELLER)
    assert boot["limits"]["start_max"] == today_local().isoformat()
    assert {"app.usage", "app.usage_left", "app.unit.m", "app.unit.d", "app.f.start"} <= set(boot["texts"])


async def test_installments_are_not_asked_or_shown(h, api):
    """An installment is the seller's debt to the bank: the form does not ask, the listing does not show it."""
    # an old app version still sends the answers: they are ignored, the price is the one typed
    inst = await publish(h, api, paid_in_full=False, monthly_payment=500_000, payments_left="9")
    stored = await h.repo.get_listing(inst)
    assert (stored["paid_in_full"], stored["monthly_payment"], stored["payments_left"]) == (1, None, None)
    assert stored["price"] == 2_200_000 and not stored["installment"]
    plain = await publish(h, api, paid_in_full=None)  # and nothing sent is fine too
    assert (await h.repo.get_listing(plain))["paid_in_full"] == 1
    hidden = {"paid_in_full", "monthly_payment", "payments_left", "price_total"}
    _, card = await api.call("GET", f"/api/listings/{inst}", BUYER)
    assert card["listing"]["price"] == 2_200_000 and not hidden & set(card["listing"])
    _, mine = await api.call("GET", f"/api/listings/{inst}", SELLER)
    assert not hidden & set(mine["listing"])
    _, boot = await api.call("GET", "/api/bootstrap", SELLER)
    # «Питание» asks how one would like to pay for meals: not about a membership
    assert not [k for k in boot["texts"] if ("installment" in k or k.startswith("app.pay.full")) and not k.startswith("nutr.")]
    assert "payments_left_max" not in boot["limits"]


async def test_promo_code_listing(h, api):
    status, data = await api.call("POST", "/api/listings", SELLER, draft(kind="gift"))
    assert status == 400 and data["field"] == "kind"
    promo = dict(kind="promo", promo_code="FIT-2026", tariff="Безлимит на 1 месяц", price="100 000",
                 accepted_price=100_000, paid_in_full=None)
    status, data = await api.call("POST", "/api/listings", SELLER, draft(**{**promo, "promo_code": "no spaces"}))
    assert status == 400 and data["field"] == "promo_code"
    lid = await publish(h, api, **promo)
    stored = await h.repo.get_listing(lid)
    assert (stored["kind"], stored["promo_code"], stored["paid_in_full"]) == ("promo", "FIT-2026", None)

    # Buyers see that it is a promo code, never the code itself.
    _, cat = await api.call("GET", "/api/catalog", BUYER)
    assert cat["items"][0]["kind"] == "promo" and "FIT-2026" not in str(cat)
    _, card = await api.call("GET", f"/api/listings/{lid}", BUYER)
    assert "FIT-2026" not in str(card)
    # The seller sees the code.
    _, mine = await api.call("GET", "/api/my", SELLER)
    assert mine["items"][0]["promo_code"] == "FIT-2026"
    # What is sold cannot be changed by editing.
    status, _ = await api.call("PUT", f"/api/listings/{lid}", SELLER, draft(**{**promo, "kind": "membership"}))
    assert status == 200 and (await h.repo.get_listing(lid))["kind"] == "promo"
    _, boot = await api.call("GET", "/api/bootstrap", SELLER)
    assert "app.kind.promo" in boot["texts"]
    for key in ("any", "membership", "promo"):  # the sell page title and intro follow the choice
        assert f"app.sell.title_{key}" in boot["texts"] and f"app.sell.intro_{key}" in boot["texts"]


async def test_membership_shows_months_left_not_a_tariff(h, api):
    lid = await publish(h, api, tariff="Безлимит 12 месяцев")
    _, card = await api.call("GET", f"/api/listings/{lid}", BUYER)
    assert card["listing"]["tariff"] == "" and card["listing"]["left"]["unit"] == "m"
    status, data = await api.call("POST", "/api/listings", SELLER,
                                  draft(kind="promo", promo_code="FIT-1", tariff="x", paid_in_full=None))
    assert status == 400 and data["field"] == "tariff"
    _, boot = await api.call("GET", "/api/bootstrap", SELLER)
    assert {"app.left", "app.left_title", "app.f.time_left"} <= set(boot["texts"])


async def test_only_1fit_cities_are_offered(h, api):
    _, boot = await api.call("GET", "/api/bootstrap", SELLER)
    assert boot["cities"] == ["tashkent", "samarkand", "bukhara", "andijan", "namangan", "fergana", "navoi"]
    status, data = await api.call("POST", "/api/listings", SELLER, draft(city="nukus"))
    assert status == 400 and data["field"] == "city"
    # A listing made in Nukus before the change still shows and filters.
    lid = await h.repo.create_listing(SELLER, "ru", {**repo_draft(), "city": "nukus"})
    await h.repo.approve(lid, ADMIN)
    status, cat = await api.call("GET", "/api/catalog?city=nukus", BUYER)
    assert status == 200 and [i["id"] for i in cat["items"]] == [lid]


def repo_draft():
    return {"tariff": "", "end_date": END, "price": 2_000_000, "commission_accepted_price": 2_000_000,
            "seller_name": "A", "seller_phone": "+998901112233", "paid_in_full": True, "kind": "membership", "tariff_days": 365}


async def test_promo_codes_hidden_by_default(tmp_path):
    """PROMO_ENABLED is off by default: no promo code to sell, none in the catalog, no «30%» in the texts."""
    from repass.config import Config
    assert Config.__dataclass_fields__["promo_enabled"].default is False

    h = await Harness(tmp_path / "hidden.db", promo=False).start()
    try:
        app = create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"])
        async with TestClient(TestServer(app)) as client:
            api = Api(client, h.cfg.bot_token)
            _, boot = await api.call("GET", "/api/bootstrap", SELLER)
            assert boot["vars"]["promo_enabled"] is False
            assert "промокод" not in T(boot, "app.how.6")
            promo = dict(kind="promo", promo_code="FIT-1", tariff="Безлимит на 1 месяц", price="100 000",
                         accepted_price=100_000, paid_in_full=None, tariff_days=None)
            status, err = await api.call("POST", "/api/listings", SELLER, draft(**promo))
            assert (status, err["field"]) == (400, "kind")
            # A promo code listed while selling them was on: hidden from the catalog and not for sale.
            old = await h.repo.create_listing(SELLER, "ru", {**repo_draft(), **promo, "city": "tashkent", "tariff": "1 месяц",
                                                             "price": 100_000, "commission_accepted_price": 100_000})
            await h.repo.approve(old, ADMIN)
            member = await publish(h, api)
            _, cat = await api.call("GET", "/api/catalog", BUYER)
            assert [i["id"] for i in cat["items"]] == [member]
            status, _ = await api.call("GET", f"/api/listings/{old}", BUYER)
            assert status == 404

        # The bot goes straight to the city: no «membership or promo code?» question.
        await h.send(SELLER, "/start")
        await h.click(SELLER, "lang:ru")
        first = texts(await h.send(SELLER, "➕ Продать абонемент"))
        assert "Шаг 1/8" in first and "Абонемент какого клуба" in first and "Что вы продаёте" not in first and "промокод" not in first
        assert "промокод" not in texts(await h.send(SELLER, "ℹ️ Как это работает"))
    finally:
        await h.stop()


def T(boot, key):
    import re
    return re.sub(r"\{(\w+)\}", lambda m: str(boot["vars"].get(m.group(1), "")), boot["texts"][key])


async def test_freeze_days_are_saved_and_shown(h, api):
    status, err = await api.call("POST", "/api/listings", SELLER, draft(freeze_days=400))
    assert (status, err["field"]) == (400, "freeze_days")
    lid = await publish(h, api, freeze_days=20)
    none = await publish(h, api)  # no freeze days: stored as 0
    _, card = await api.call("GET", f"/api/listings/{lid}", BUYER)
    assert card["listing"]["freeze_days"] == 20
    assert (await h.repo.get_listing(none))["freeze_days"] == 0


async def test_screenshot_is_required_and_seen_only_by_the_admin(tmp_path):
    h = await Harness(tmp_path / "shot.db", screenshot_required=True).start()
    try:
        app = create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"])
        async with TestClient(TestServer(app)) as client:
            api = Api(client, h.cfg.bot_token)
            _, boot = await api.call("GET", "/api/bootstrap", SELLER)
            assert boot["vars"]["shot_required"] is True
            assert "только администратор" in boot["texts"]["app.sell.shot_hint_required"]
            status, err = await api.call("POST", "/api/listings", SELLER, draft())
            assert (status, err["error"], err["field"]) == (400, "screenshot_required", "screenshot")
            form = FormData()
            form.add_field("file", b"\x89PNG fake", filename="shot.png", content_type="image/png")
            res = await client.post("/api/screenshot", data=form,
                                    headers={"Authorization": "tma " + init_data(h.cfg.bot_token, SELLER)})
            shot = await res.json()
            status, made = await api.call("POST", "/api/listings", SELLER, draft(screenshot=shot))
            assert status == 201
            await h.repo.approve(made["id"], ADMIN)
            _, card = await api.call("GET", f"/api/listings/{made['id']}", BUYER)
            assert "screenshot" not in str(card) and shot["file_id"] not in str(card)  # never shown to buyers
            # Editing keeps the attached screenshot.
            status, _ = await api.call("PUT", f"/api/listings/{made['id']}", SELLER, draft(screenshot="keep"))
            assert status == 200
    finally:
        await h.stop()


async def test_bot_requires_the_screenshot(tmp_path):
    from datetime import timedelta as td
    from repass.repo import today_local as tl
    h = await Harness(tmp_path / "shot-bot.db", screenshot_required=True).start()
    try:
        await h.send(SELLER, "/start")
        await h.click(SELLER, "lang:ru")
        await h.send(SELLER, "➕ Продать абонемент")
        await h.click(SELLER, "sl:kind:membership")
        await h.click(SELLER, "sl:club:1fit")
        await h.click(SELLER, "sl:city:tashkent")
        await h.send(SELLER, (tl() + td(days=200)).strftime("%d.%m.%Y"))
        await h.click(SELLER, "sl:freeze:no")
        await h.click(SELLER, "sl:bonus:0")
        await h.send(SELLER, "2 000 000")
        calls = await h.click(SELLER, "sl:skip:")  # no description: on to the screenshot
        ask = texts(calls)
        assert "обязательно" in ask and "только администратор" in ask
        assert not [b for c in calls for b in buttons_of(c) if "Пропустить" in b.text]  # no «Skip» here
        assert "без него объявление не отправить" in texts(await h.send(SELLER, "нет скрина"))
        assert "Скриншот добавлен (1/3)" in texts(await h.send(SELLER, photo=True))
        assert "Как вас зовут" in texts(await h.click(SELLER, "sl:shotsdone:"))
    finally:
        await h.stop()


async def test_buyers_reaching_the_seller_are_recorded_for_the_admin(h, api):
    from repass.bot.handlers.admin import render_card, render_contacts
    from repass.bot.context import Ctx
    lid = await publish(h, api)
    # the buyer opens the card and taps «Call» and Telegram; the seller's own taps do not count
    assert (await api.call("GET", f"/api/listings/{lid}", BUYER))[0] == 200
    await h.repo.save_contact(BUYER, "Покупатель", "+998 90 555 44 33")  # a name they gave when selling
    for action in ("call", "telegram", "call"):  # the second «Call» within 10 minutes is the same contact
        assert (await api.call("POST", f"/api/listings/{lid}/contact", BUYER, {"action": action}))[0] == 200
    await api.call("GET", f"/api/listings/{lid}", STRANGER)  # only looked
    await api.call("POST", f"/api/listings/{lid}/contact", SELLER, {"action": "call"})
    status, err = await api.call("POST", f"/api/listings/{lid}/contact", BUYER, {"action": "hack"})
    assert status == 400
    status, _ = await api.call("POST", "/api/listings/9999/contact", BUYER, {"action": "call"})
    assert status == 404

    assert await h.repo.contact_counts(lid) == {"buyers": 2, "reached": 1}
    rows = {r["user_id"]: r for r in await h.repo.contact_buyers(lid)}
    assert set(rows) == {STRANGER, BUYER}
    buyer = rows[BUYER]
    assert (buyer["views"], buyer["calls"], buyer["telegram"], buyer["copies"]) == (1, 1, 1, 0)

    ctx = Ctx(h.repo, I18n(), h.cfg, {"id": ADMIN, "lang": "ru"})
    card, markup = await render_card(ctx, await h.repo.get_listing(lid))
    assert "Открыли контакты продавца: 2" in card and "«Позвонить»: 1" in card
    assert any("Кто связывался (2)" in b.text for row in markup.inline_keyboard for b in row)
    text, _ = await render_contacts(ctx, await h.repo.get_listing(lid))
    assert f'<a href="tg://user?id={BUYER}">Покупатель</a> @user{BUYER} — 📞 ✈️' in text
    assert "+998 90 555 44 33" in text and "👀 открыл" in text


async def test_bot_card_view_is_recorded(h):
    await h.repo.touch_user(SELLER, "seller", "Seller")
    lid = await h.repo.create_listing(SELLER, "ru", {**repo_draft(), "city": "tashkent"})
    await h.repo.approve(lid, ADMIN)
    await h.repo.touch_user(BUYER, "buyer", "Buyer")
    await h.repo.set_lang(BUYER, "ru")
    from repass.bot.callbacks import CardCb
    await h.click(BUYER, CardCb(id=lid).pack())
    assert await h.repo.contact_counts(lid) == {"buyers": 1, "reached": 0}


# ------------------------------------------------------------------ clubs and documents
async def test_other_club_listing_and_club_filter(h, api):
    """A UFC Gym membership: no 1Fit tariff or installments, no suggested price; buyers filter by club."""
    status, data = await api.call("POST", "/api/listings", SELLER, draft(
        club="ufc", tariff_days=None, paid_in_full=None, bonus_days=30, price="3 000 000"))
    assert status == 201, data
    listing = await h.repo.get_listing(data["id"])
    assert (listing["club"], listing["tariff_days"], listing["paid_in_full"], listing["bonus_days"]) == ("ufc", None, 1, 0)
    await h.repo.approve(data["id"], ADMIN)
    await publish(h, api)  # a 1Fit one
    status, err = await api.call("POST", "/api/listings", SELLER, draft(club="gold"))
    assert (status, err["error"]) == (400, "bad_club")
    status, res = await api.call("POST", "/api/advice", SELLER, {"end_date": END, "club": "ufc", "tariff_days": 365})
    assert res["advice"] is None  # 1Fit's prices say nothing about UFC Gym

    status, cat = await api.call("GET", "/api/catalog", BUYER)
    assert cat["total"] == 2 and {c["code"]: c["count"] for c in cat["clubs"]} == {"1fit": 1, "ufc": 1}
    status, cat = await api.call("GET", "/api/catalog?club=ufc", BUYER)
    assert cat["total"] == 1 and cat["club"] == "ufc" and cat["items"][0]["club"] == "ufc"
    assert cat["items"][0]["month_cost"] is None  # no «cheaper than 1Fit» for another club
    status, boot = await api.call("GET", "/api/bootstrap", BUYER)
    assert [c["code"] for c in boot["vars"]["clubs"]] == ["1fit", "ozone", "embassy", "ufc"]
    assert boot["vars"]["commission"] == h.cfg.commission_percent  # the percent next to the tick


async def test_documents_and_logos_are_public(h, api):
    res = await api.client.get("/offer?lang=ru")
    text = await res.text()
    assert res.status == 200 and "Публичная оферта" in text and "@s_sarvar" in text and "{{" not in text
    assert "ИНН:" not in text and "МФО:" not in text  # requisites not given: their lines are left out
    assert 'href="terms?lang=ru"' in text
    # no commission: the seller pays none in a safe deal (the buyer pays its fee) or on a direct sale
    assert "Заказчик комиссию не платит" in text and "напрямую, без Безопасной сделки, комиссия также не взимается" in text
    assert "%" not in text.split("4.9.")[1].split("4.12.")[0]
    res = await api.client.get("/terms?lang=uz")
    text = await res.text()
    assert res.status == 200 and "{{" not in text and "сотувчи комиссия тўламайди" in text
    for lang, title in (("ru", "Политика конфиденциальности"), ("uz", "махфийлик сиёсати")):
        res = await api.client.get(f"/privacy?lang={lang}")
        text = await res.text()
        assert res.status == 200 and title in text and "{{" not in text and f'href="terms?lang={lang}"' in text
    res = await api.client.get("/clubs/ufc.png")
    assert res.status == 200 and res.content_type == "image/png"
    for lang in ("ru", "en"):  # Apple's App Store badge
        res = await api.client.get(f"/brand/appstore-{lang}.svg")
        assert res.status == 200 and res.content_type == "image/svg+xml"
    res = await api.client.get("/clubs/1fit.svg")
    assert res.status == 200 and res.content_type == "image/svg+xml"


async def test_free_listing_paid_later_gets_the_badge(h, api):
    """A listing placed for free is already in the catalog; the seller pays the operator, an admin presses
    «Payment received»: it stays published and gets «✓ Checked» (its place is what the paid TOP sells)."""
    from tests.harness import texts

    cheap = await publish(h, api, price="1 500 000", accepted_price=1_500_000)
    dear = await publish(h, api, price="3 500 000", accepted_price=3_500_000)
    _, cat = await api.call("GET", "/api/catalog", BUYER)
    assert [(i["id"], i["verified"]) for i in cat["items"]] == [(dear, False), (cheap, False)]

    object.__setattr__(h.cfg, "listing_fee", 30_000)  # the fee was switched on after they were placed
    await h.repo.touch_user(ADMIN, "admin", "Admin")
    await h.repo.set_lang(ADMIN, "ru")
    await h.repo.set_lang(SELLER, "ru")
    await h.click(ADMIN, f"ad:open:{dear}:0:")
    assert h.button(ADMIN, "Оплата 30\xa0000 сум получена") == f"ad:fee:{dear}:0:"
    assert "поднимется выше бесплатных" in texts(await h.click(ADMIN, f"ad:fee:{dear}:0:"))
    await h.click(ADMIN, f"ad:fee!:{dear}:0:")

    listing = await h.repo.get_listing(dear)
    assert listing["status"] == LS.APPROVED and listing["fee_paid_at"] and listing["fee_amount"] == 30_000
    assert "получило отметку «Проверено»" in h.texts_to(SELLER)
    _, cat = await api.call("GET", "/api/catalog", BUYER)
    assert [(i["id"], i["verified"]) for i in cat["items"]] == [(dear, True), (cheap, False)]
    # once paid, the button is gone
    await h.click(ADMIN, f"ad:open:{dear}:0:")
    assert not [b for b in buttons_of_last(h, ADMIN) if "получена" in b.text]


def buttons_of_last(h, uid):
    from tests.harness import buttons_of
    return buttons_of(h.to(uid)[-1])


# ------------------------------------------------------------------ alerts
async def test_alerts_api(h, api):
    assert (await api.call("GET", "/api/alerts", BUYER))[1] == {"items": [], "max": 5}
    status, data = await api.call("POST", "/api/alerts", BUYER, {"club": "1fit", "city": "tashkent", "max_price": "3 000 000"})
    assert status == 200 and data["items"] == [{"id": 1, "club": "1fit", "city": "tashkent", "max_price": 3_000_000}]
    _, data = await api.call("POST", "/api/alerts", BUYER, {"club": "1fit", "city": "tashkent", "max_price": None})
    assert data["items"] == [{"id": 1, "club": "1fit", "city": "tashkent", "max_price": None}]  # the same one: only the price
    status, data = await api.call("POST", "/api/alerts", BUYER, {"club": "gold"})
    assert status == 400 and data["field"] == "club"
    status, data = await api.call("POST", "/api/alerts", BUYER, {"city": "moscow"})
    assert status == 400 and data["field"] == "city"
    status, data = await api.call("POST", "/api/alerts", BUYER, {"city": "", "max_price": "5"})
    assert status == 400 and data["field"] == "max_price"

    await api.call("POST", "/api/alerts", SELLER, {"city": ""})  # the seller's own listing is not news to them
    await api.call("POST", "/api/alerts", STRANGER, {"club": "ozone", "city": "tashkent"})  # another club
    lid = await publish(h, api)
    assert await h.repo.claim_alerts(lid) == [BUYER]

    await api.call("DELETE", "/api/alerts/1", STRANGER)  # someone else's alert stays
    assert len((await api.call("GET", "/api/alerts", BUYER))[1]["items"]) == 1
    assert (await api.call("DELETE", "/api/alerts/1", BUYER))[1]["items"] == []
