"""The admins' panel on the website: who gets in (a code from the bot, one use), and that it does what /admin does."""
import re

import pytest
from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer

from repass import nutrition as nutr
from repass.i18n import I18n
from repass.repo import DS, LS
from repass.webapp import admin_panel
from repass.webapp.server import create_webapp

from .harness import Harness, text_of
from .test_nutrition import lead
from .test_safe import ADMIN, BUYER, SELLER, agree, listing as on_sale
from .test_webapp import Api, publish


@pytest.fixture
async def h(tmp_path):
    harness = await Harness(tmp_path / "bot.db", admin_ids={ADMIN}).start()
    for uid in (ADMIN, BUYER, SELLER):
        await harness.repo.touch_user(uid, f"user{uid}", f"Name{uid}")
        await harness.repo.set_lang(uid, "ru")
    yield harness
    await harness.stop()


@pytest.fixture
async def api(h):
    app = create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"])
    async with TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True)) as client:
        yield Api(client, h.cfg.bot_token)


async def call(api, method, path, body=None):
    res = await api.client.request(method, "/admin/api/" + path, **({"json": body or {}} if method == "POST" else {}))
    return res.status, await res.json()


async def code_of(h, uid=ADMIN):
    await h.send(uid, "/panel")
    found = re.findall(r"<code>([A-Z0-9]{10})</code>", h.texts_to(uid))
    return found[-1] if found else None


async def sign_in(h, api):
    assert (await call(api, "POST", "login", {"code": await code_of(h)}))[0] == 200


def heard(h, uid):
    return [text_of(m) for m in h.session.calls if getattr(m, "chat_id", None) == uid]


async def test_only_an_admin_gets_in_and_a_code_is_for_one_use(h, api):
    for path in ("me", "stats", "listings", "deals", "food/orders", "partners", "sportfit", "prices", "partner-orders"):
        assert (await call(api, "GET", path))[0] == 401, path
    assert (await call(api, "POST", "partners", {"partners": []}))[0] == 401
    assert await code_of(h, SELLER) is None
    old, code = await code_of(h), await code_of(h)
    assert any(f"/#code={code}" in u for u in h.url_buttons(ADMIN))
    assert (await call(api, "POST", "login", {"code": old}))[0] == 401  # a new code puts out the one before
    assert (await call(api, "POST", "login", {"code": f" {code[:5].lower()}-{code[5:]}"}))[0] == 200
    cookie = next(c for c in api.client.session.cookie_jar if c.key == admin_panel.COOKIE)
    assert cookie["httponly"] and cookie["samesite"] == "Strict"
    assert (await call(api, "GET", "me"))[1]["id"] == ADMIN
    assert (await call(api, "POST", "login", {"code": code}))[0] == 401
    # a form of another site: not JSON
    assert (await api.client.post("/admin/api/logout", data="{}")).status == 400
    kept = cookie.value
    assert (await call(api, "POST", "logout"))[0] == 200
    res = await api.client.get("/admin/api/me", headers={"Cookie": f"{admin_panel.COOKIE}={kept}"})
    assert res.status == 401  # signed out on every device


async def test_an_id_taken_out_of_the_admins_is_out_at_once(h, api):
    await sign_in(h, api)
    object.__setattr__(h.cfg, "admin_ids", frozenset())
    assert (await call(api, "GET", "me"))[0] == 401


async def test_a_code_expires_and_guessing_is_stopped(h, api, monkeypatch):
    code = await code_of(h)
    now = admin_panel.time.monotonic()
    monkeypatch.setattr(admin_panel.time, "monotonic", lambda: now + admin_panel.CODE_TTL + 1)
    assert (await call(api, "POST", "login", {"code": code}))[0] == 401
    good = await code_of(h)
    for bad in ("", None, 5, "x" * 100, "WRONG", *["NOPE"] * (admin_panel.TRIES - 6)):
        assert (await call(api, "POST", "login", {"code": bad}))[0] == 401
    assert (await call(api, "POST", "login", {"code": good}))[0] == 429


async def test_a_forged_session(h, api):
    for bad in (f"{ADMIN}.0.9999999999.0", "x", "....", f"{ADMIN}.0.9999999999.ы"):
        res = await api.client.get("/admin/api/me", headers={"Cookie": f"{admin_panel.COOKIE}={bad}"})
        assert res.status == 401


async def pending(h, api):
    lid = await publish(h, api)
    await h.repo.db.execute("UPDATE listings SET status=?, published_at=NULL WHERE id=?", (LS.PENDING, lid))
    return lid


async def test_moderation(h, api):
    lid = await pending(h, api)
    await sign_in(h, api)
    _, page = await call(api, "GET", "listings?status=pending")
    assert page["total"] == 1 and page["items"][0]["id"] == lid
    _, data = await call(api, "GET", f"listings/{lid}")
    x = data["listing"]
    assert {"approve", "reject", "remove"} <= set(x["can"]) and "<" not in "".join(x["check"] + x["boost"])
    assert (await call(api, "POST", f"listings/{lid}/approve", {"seen": "before"}))[0] == 409  # edited meanwhile
    assert (await call(api, "POST", f"listings/{lid}/reject", {"reason": " "}))[0] == 400
    before = len(heard(h, x["seller"]["id"]))
    status, data = await call(api, "POST", f"listings/{lid}/approve", {"seen": x["seen"]})
    assert status == 200 and data["listing"]["status"] == "approved" and "approve" not in data["listing"]["can"]
    assert len(heard(h, x["seller"]["id"])) == before + 1
    assert (await call(api, "POST", f"listings/{lid}/reject", {"reason": "поздно"}))[0] == 409
    assert (await call(api, "POST", f"listings/{lid}/remove"))[1]["listing"]["status"] == "removed"
    assert (await call(api, "GET", "listings/99999"))[0] == 404


async def test_sold_and_back_in_the_catalog(h, api):
    await sign_in(h, api)
    lid = await pending(h, api)
    await h.repo.approve(lid, ADMIN)
    first = (await h.repo.get_listing(lid))["published_at"]
    seller = (await h.repo.get_listing(lid))["seller_id"]
    can = lambda x: {"sold", "relist"} & set(x["can"])
    assert can((await call(api, "GET", f"listings/{lid}"))[1]["listing"]) == {"sold"}
    assert (await call(api, "POST", f"listings/{lid}/relist"))[0] == 409  # it is on sale

    x = (await call(api, "POST", f"listings/{lid}/sold"))[1]["listing"]
    assert x["status"] == "sold" and x["sale_reported_at"] and can(x) == {"relist"}
    assert f"№{lid} как проданное" in "".join(heard(h, seller)) and (await call(api, "POST", f"listings/{lid}/sold"))[0] == 409

    x = (await call(api, "POST", f"listings/{lid}/relist"))[1]["listing"]
    assert (x["status"], x["sale_reported_at"], x["published_at"]) == ("approved", None, first)

    # deleted by its seller after withdrawing: back in the catalog in one step
    await h.repo.withdraw_by_seller(lid, seller)
    await h.repo.delete_by_seller(lid, seller)
    x = (await call(api, "GET", f"listings/{lid}"))[1]["listing"]
    assert can(x) == {"relist"} and "restore" in x["can"]
    x = (await call(api, "POST", f"listings/{lid}/relist"))[1]["listing"]
    assert (x["status"], x["deleted_at"]) == ("approved", None)

    # never paid for: waits for the fee, not in the catalog
    await h.repo.remove(lid, ADMIN)
    await h.repo.db.execute("UPDATE listings SET fee_amount=50000, fee_paid_at=NULL WHERE id=?", (lid,))
    assert (await call(api, "POST", f"listings/{lid}/relist"))[1]["listing"]["status"] == "unpaid"

    # run out, or sold through a finished safe deal: it cannot come back
    await h.repo.db.execute("UPDATE listings SET status='removed', fee_amount=0, end_date='2020-01-01' WHERE id=?", (lid,))
    assert (await call(api, "POST", f"listings/{lid}/relist"))[0] == 409
    await h.repo.db.execute("UPDATE listings SET status='sold', final_price_confirmed=1, end_date='2099-01-01' WHERE id=?", (lid,))
    assert (await call(api, "POST", f"listings/{lid}/relist"))[0] == 409


async def test_a_reason_reaches_the_seller_as_text(h, api):
    lid = await pending(h, api)
    await sign_in(h, api)
    _, data = await call(api, "POST", f"listings/{lid}/reject", {"reason": "Нет <b>фото</b>"})
    assert data["listing"]["reject_reason"] == "Нет <b>фото</b>"
    assert "&lt;b&gt;" in heard(h, data["listing"]["seller"]["id"])[-1]


async def test_search(h, api):
    lid = await publish(h, api)
    await sign_in(h, api)
    name = (await h.repo.get_listing(lid))["seller_name"]
    for q, n in ((f"№{lid}", 1), (name, 1), ("%", 0), ("_", 0), ("' OR 1=1 --", 0), ("99999", 0)):
        res = await api.client.get("/admin/api/listings", params={"q": q})
        assert (await res.json())["total"] == n, q


async def test_a_safe_deal_step_by_step(h, api):
    lid = await on_sale(h)
    await agree(h, lid)
    deal = await h.repo.request_deal(lid, BUYER)
    await h.repo.accept_deal(deal["id"], SELLER)
    await sign_in(h, api)
    _, page = await call(api, "GET", "deals")
    d = page["items"][0]
    assert d["can"] == ["paid", "cancel"] and d["total"] == d["price"] + d["buyer_fee"]
    at = f"deals/{d['id']}/"
    assert (await call(api, "POST", at + "paid", {"status": DS.REQUESTED}))[0] == 409
    assert (await call(api, "POST", at + "paid", {"status": DS.ACCEPTED}))[1]["deal"]["status"] == DS.PAID
    # an old page must not call off a deal that is paid by now
    assert (await call(api, "POST", at + "cancel", {"status": DS.ACCEPTED}))[0] == 409
    assert heard(h, BUYER) and heard(h, SELLER)
    assert (await call(api, "POST", at + "done", {"status": DS.PAID}))[1]["deal"]["can"] == []
    assert (await h.repo.get_listing(lid))["status"] == LS.SOLD
    assert (await call(api, "GET", "deals?old=1"))[1]["total"] == 1


async def test_food_orders(h, api):
    _, made = await api.call("POST", "/api/nutrition/leads", 5, lead())
    await sign_in(h, api)
    _, page = await call(api, "GET", "food/orders?which=open")
    o = page["items"][0]
    assert {"paid", "cancel"} <= set(o["can"])
    assert (await call(api, "GET", "me"))[1]["waiting"]["food"] == 1
    assert (await call(api, "POST", f"food/orders/{o['id']}/paid"))[1]["order"]["status"] == nutr.ACTIVE
    assert (await call(api, "POST", f"food/orders/{o['id']}/paid"))[0] == 409
    change = await h.repo.add_nutrition_change(o["id"], 5, "freeze", {"from": nutr.earliest_day().isoformat(), "days": 2})
    _, page = await call(api, "GET", "food/orders?which=changes")
    assert page["items"][0]["change"]["id"] == change["id"]
    assert (await call(api, "POST", f"food/changes/{change['id']}/approve"))[1]["order"]["freezes"]
    assert (await call(api, "POST", f"food/changes/{change['id']}/reject"))[0] == 409
    assert (await call(api, "GET", "food/tomorrow"))[0] == 200


async def test_kitchens_prices_and_numbers(h, api):
    await sign_in(h, api)
    status, state = await call(api, "POST", "partners", {"partners": [{"name": "Kitchen", "programs": [{"name": "Lite", "price": 100000}]}]})
    assert status == 200
    status, acc = await call(api, "POST", "partners/accounts", {"partner": state["partners"][0]["id"], "login": "kitchen"})
    assert status == 200 and len(acc["password"]) == 12
    assert (await call(api, "POST", f"partners/accounts/{acc['accounts'][0]['id']}/delete"))[1]["accounts"] == []
    assert (await call(api, "POST", "partners", {"partners": [{"name": ""}]}))[0] == 400
    assert (await call(api, "GET", "partner-orders"))[1] == {"items": [], "total": 0}
    assert (await call(api, "GET", "prices"))[1]["items"]
    assert (await call(api, "POST", "prices/apply", {"token": "x"}))[0] == 409
    for path in ("stats", "debtors", "safe-taps", "sportfit", "food/stats?period=7"):
        assert (await call(api, "GET", path))[0] == 200, path


async def test_the_screenshots_are_for_the_admins_only(h, api, monkeypatch):
    lid = await pending(h, api)
    await h.repo.db.execute("UPDATE listings SET screenshots='[\"a\", \"b\"]' WHERE id=?", (lid,))
    at = f"/admin/api/listings/{lid}/shots/"
    assert (await api.client.get(at + "0")).status == 401

    async def download(self, file, destination=None, **kw):
        destination.write(b"\x89PNG" + file.encode())
    monkeypatch.setattr(type(h.bot), "download", download)
    await sign_in(h, api)
    assert (await call(api, "GET", f"listings/{lid}"))[1]["listing"]["shots"] == 2
    res = await api.client.get(at + "1")
    assert res.content_type == "image/png" and await res.read() == b"\x89PNGb" and "private" in res.headers["Cache-Control"]
    assert (await api.client.get(at + "2")).status == 404
