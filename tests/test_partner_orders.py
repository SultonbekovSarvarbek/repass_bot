"""A partner kitchen that sells here (Fresh Box): the offers by days, an order paid to the partner's own Payme desk or
taken by hand, and the partners' panel — who may sign in and what each kitchen sees."""
import base64
import dataclasses
import json
from datetime import date, datetime, timedelta, timezone

import pytest
from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer

from repass import config, partners, payme
from repass import nutrition as nutr
from repass.i18n import I18n
from repass.webapp import partner_panel
from repass.webapp.server import create_webapp

from .harness import Harness, text_of
from .test_webapp import Api

USER, OTHER, ADMIN, KITCHEN = 1, 2, 900, 777
KEY = "fresh-key"
DESK = {"merchant_id": "fresh-m", "key": KEY, "test": False, "account": "order_id", "ikpu": "1", "package_code": "2", "vat_percent": 0}
LIGHT = "Fresh Balance Light"


async def world(tmp_path, desk):
    h = Harness(tmp_path / "bot.db")
    h.cfg = dataclasses.replace(h.cfg, partner_payme={"freshbox": DESK} if desk else {}, nutrition_payme_merchant_id="n", nutrition_payme_key="food-key")
    await h.start()
    await partners.seed(h.repo)
    items = await h.repo.get_setting(partners.KEY)
    items[0].update(active=True, chat_id=KITCHEN)
    await h.repo.set_setting(partners.KEY, items)
    return h


@pytest.fixture(params=[True])
async def h(tmp_path, request):
    harness = await world(tmp_path, request.param)
    yield harness
    await harness.stop()


@pytest.fixture
async def api(h):
    app = create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"])
    async with TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True)) as client:
        yield Api(client, h.cfg.bot_token)


def body(days=10, total=1_150_000, **over):
    return {"partner": 1, "program": LIGHT, "days": days, "total": total, "name": "Алишер", "phone": "+998 90 111 22 33",
            "district": "chilanzar", "address": "дом 5, кв. 4", "start_date": nutr.start_choices()[0].isoformat(),
            "comment": "без <орехов>", **over}


async def order(api, uid=USER, **over):
    status, data = await api.call("POST", "/api/sportpit/orders", uid, body(**over))
    assert status == 201, data
    return data["order"]


async def rpc(api, method, key=KEY, path="/payme/partner/freshbox", **params):
    auth = "Basic " + base64.b64encode(f"Paycom:{key}".encode()).decode()
    res = await api.client.post(path, json={"id": 1, "method": method, "params": params}, headers={"Authorization": auth})
    return await res.json()


async def pay(api, o, tx="t1"):
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    made = await rpc(api, "CreateTransaction", id=tx, time=now, amount=o["total"] * 100, account={"order_id": str(o["id"])})
    assert "result" in made, made
    return await rpc(api, "PerformTransaction", id=tx)


def texts_to(h, chat):
    return [text_of(m) for m in h.session.calls if getattr(m, "chat_id", None) == chat]


async def account(api, login="fresh", partner=1):
    status, data = await api.call("POST", "/api/admin/sportpit/accounts", ADMIN, {"partner": partner, "login": login})
    assert status == 200, data
    return data


async def sign_in(api, login, password):
    return (await api.client.post("/partner/api/login", json={"login": login, "password": password})).status


async def panel(api, method, path, **kw):
    res = await api.client.request(method, "/partner/api/" + path, **kw)
    return res.status, await res.json()


# ------------------------------------------------------------------ the offers
def test_the_offers_by_days():
    p = {"code": "freshbox"}
    assert partners.quote(p, 115_000, 2, False)["total"] == 207_000
    assert partners.quote(p, 115_000, 2, True)["total"] == 230_000  # once a person
    ten = partners.quote(p, 115_000, 10, False)
    assert ten["total"] == 1_150_000 and ten["cashback"] == 50_000  # the kitchen gives it back, nothing is taken off
    assert partners.quote(p, 115_000, 15, False)["gift_days"] == 0
    assert partners.quote(p, 115_000, 20, False) == {"days": 20, "full": 2_300_000, "percent": 0, "total": 2_300_000,
                                                      "saved": 0, "cashback": 0, "gift_days": 1}


def test_the_desk_is_read_from_env(monkeypatch):
    monkeypatch.setattr(config, "load_dotenv", lambda *_: None)
    monkeypatch.delenv("FRESHBOX_PAYME_KEY", raising=False)
    monkeypatch.setenv("FRESHBOX_PAYME_MERCHANT_ID", "m")
    assert config.load_config().partner_payme == {}
    monkeypatch.setenv("FRESHBOX_PAYME_KEY", "k")
    cfg = config.load_config()
    assert payme.partner_desk(cfg, "freshbox").name == "partner:freshbox" and payme.partner_desk(cfg, "") is None


async def test_added_once_and_on_show(tmp_path):
    h = await Harness(tmp_path / "bot.db").start()
    await partners.seed(h.repo)
    items = await h.repo.get_setting(partners.KEY)
    assert [p["name"] for p in items] == ["Fresh Box"] and items[0]["active"] is True and len(items[0]["programs"]) == 6
    items[0]["active"] = False
    await h.repo.set_setting(partners.KEY, items)
    await partners.seed(h.repo)
    assert (await h.repo.get_setting(partners.KEY))[0]["active"] is False  # turned off by the admins: stays off
    await h.repo.set_setting(partners.SHOWN_KEY, None)  # added turned off by the first version: shown once
    await partners.seed(h.repo)
    assert (await h.repo.get_setting(partners.KEY))[0]["active"] is True
    await h.repo.set_setting(partners.KEY, [])
    await partners.seed(h.repo)
    assert await h.repo.get_setting(partners.KEY) == []  # removed by the admins: stays removed
    await h.stop()


async def test_the_showcase_has_its_files(api):
    _, data = await api.call("GET", "/api/sportpit", USER)
    p = data["partners"][0]
    assert p["orders"] and p["payme"] and p["phone"] == "+998200300202" and p["instagram"] == "freshbox_tashkent"
    assert "chat_id" not in p and [q["days"] for q in p["programs"][0]["quotes"]] == [2, 10, 15, 20]
    for path in [p["logo"], p["cover"], *p["dishes"], *(v[k] for v in p["videos"] + p["clips"] for k in ("src", "poster"))]:
        assert (await api.client.get(path)).status == 200, path
    texts = I18n().texts["ru"]
    assert all(f"sp.video.freshbox.{v['name']}" in texts for v in p["videos"] + p["clips"])


# ------------------------------------------------------------------ an order
async def test_paid_to_the_partners_own_desk(h, api):
    o = await order(api, days=20, total=2_300_000)
    assert o["status"] == "unpaid" and o["gift_days"] == 1
    token = base64.b64decode(o["pay_url"].rsplit("/", 1)[1]).decode()
    assert "m=fresh-m" in token and "a=230000000" in token
    assert date.fromisoformat(o["end"]) - date.fromisoformat(o["start"]) == timedelta(days=20)  # 21 days
    assert not texts_to(h, KITCHEN)  # the kitchen hears once it is paid
    assert (await pay(api, o))["result"]["state"] == payme.PERFORMED
    assert (await api.call("GET", f"/api/sportpit/orders/{o['id']}", USER))[1]["order"]["status"] == "active"
    told = texts_to(h, KITCHEN)
    assert len(told) == 1 and "оплачен" in told[0] and "&lt;орехов&gt;" in told[0] and "+998901112233" in told[0]
    assert any("оплачен" in t for t in texts_to(h, USER)) and any("оплачен" in t for t in texts_to(h, ADMIN))
    # Payme returns the money
    await rpc(api, "CancelTransaction", id="t1", reason=5)
    assert (await h.repo.partner_order(o["id"]))["status"] == "refunded"


async def test_the_desks_do_not_mix(h, api):
    o = await order(api)
    args = {"amount": o["total"] * 100, "account": {"order_id": str(o["id"])}}
    assert (await rpc(api, "CheckPerformTransaction", **args))["result"]["allow"]
    assert (await rpc(api, "CheckPerformTransaction", key="food-key", **args))["error"]["code"] == payme.E_AUTH
    assert (await rpc(api, "CheckPerformTransaction", key="food-key", path="/payme/nutrition", **args))["error"]["code"] == payme.E_NO_ORDER
    assert (await rpc(api, "CheckPerformTransaction", **{**args, "amount": 100}))["error"]["code"] == payme.E_AMOUNT
    assert (await api.client.post("/payme/partner/nobody", json={})).status == 404


async def test_the_price_is_the_servers(api):
    status, err = await api.call("POST", "/api/sportpit/orders", USER, body(total=1000))
    assert status == 409 and err["error"] == "price_changed"
    assert (await order(api, days=2, total=207_000))["percent"] == 10
    assert (await api.call("POST", "/api/sportpit/orders", USER, body(days=2, total=207_000)))[0] == 409  # once
    assert (await order(api, days=2, total=230_000))["percent"] == 0
    for bad, field in (({"days": 3}, "days"), ({"days": True}, "days"), ({"program": "x"}, "program"),
                       ({"start_date": "2020-01-01"}, "start_date"), ({"district": "x"}, "district")):
        status, err = await api.call("POST", "/api/sportpit/orders", USER, body(**bad))
        assert status == 400 and err["field"] == field
    assert (await api.call("POST", "/api/sportpit/leads", USER, body(program=0)))[0] == 404  # orders, not requests


async def test_the_person_sees_and_cancels_only_their_own(api):
    o = await order(api, days=2, total=207_000)
    assert (await api.call("GET", f"/api/sportpit/orders/{o['id']}", OTHER))[0] == 404
    assert (await api.call("POST", f"/api/sportpit/orders/{o['id']}/cancel", OTHER))[0] == 404
    status, data = await api.call("POST", f"/api/sportpit/orders/{o['id']}/cancel", USER)
    assert status == 200 and data["order"]["status"] == "cancelled" and data["order"]["pay_url"] is None
    assert (await api.call("POST", f"/api/sportpit/orders/{o['id']}/cancel", USER))[0] == 409
    await order(api, days=2, total=207_000)  # the trial discount is free again


# ------------------------------------------------------------------ the panel
@pytest.mark.parametrize("h", [False], indirect=True)
async def test_without_a_desk_the_kitchen_takes_the_money(h, api):
    o = await order(api)
    assert o["pay_url"] is None and "Не оплачен" in texts_to(h, KITCHEN)[0]
    a = await account(api)
    assert await sign_in(api, "fresh", a["password"]) == 200
    status, data = await panel(api, "POST", f"orders/{o['id']}/paid", json={})
    assert status == 200 and data["order"]["status"] == "active" and data["order"]["manual"]
    assert any("оплачен" in t for t in texts_to(h, USER))
    assert (await panel(api, "POST", f"orders/{o['id']}/paid", json={}))[0] == 409
    _, me = await panel(api, "GET", "me")
    assert me["stats"]["all"] == me["stats"]["month"] == 1_150_000 and me["stats"]["cashback"] == 1
    assert (await panel(api, "POST", f"orders/{o['id']}/cashback", json={}))[1]["order"]["cashback_at"]
    _, d = await panel(api, "GET", "day", params={"date": o["start"]})
    assert d["cook"] == [[LIGHT, 1]] and d["items"][0]["nth"] == 1
    assert (await panel(api, "GET", "day", params={"date": "2020-01-01"}))[1]["items"] == []
    assert (await panel(api, "POST", f"orders/{o['id']}/refund", json={}))[1]["order"]["status"] == "refunded"


async def test_a_payme_payment_is_not_refunded_by_a_button(api):
    o = await order(api)
    await pay(api, o)
    a = await account(api)
    await sign_in(api, "fresh", a["password"])
    assert (await panel(api, "GET", "orders", params={"status": "new"}))[1]["total"] == 1
    assert (await panel(api, "POST", f"orders/{o['id']}/accept", json={}))[0] == 200
    assert (await panel(api, "GET", "orders", params={"status": "new"}))[1]["total"] == 0
    assert (await panel(api, "POST", f"orders/{o['id']}/refund", json={}))[0] == 409
    assert (await panel(api, "GET", "orders", params={"q": "11122"}))[1]["total"] == 1
    assert (await panel(api, "GET", "orders", params={"q": "нет"}))[1]["total"] == 0


async def test_who_may_sign_in(h, api):
    for path in ("me", "orders", "day?date=2026-01-01"):
        assert (await panel(api, "GET", path))[0] == 401
    assert (await api.call("POST", "/api/admin/sportpit/accounts", USER, {"partner": 1, "login": "x-x"}))[0] == 403
    a = await account(api)
    assert (await api.call("POST", "/api/admin/sportpit/accounts", ADMIN, {"partner": 1, "login": "FRESH"}))[0] == 409
    stored = (await h.repo.partner_accounts())[0]["password"]
    assert a["password"] not in stored and "password" not in json.dumps(a["accounts"])
    assert await sign_in(api, "fresh", "wrong") == 401 and await sign_in(api, "nobody", "wrong") == 401
    assert await sign_in(api, " Fresh ", a["password"]) == 200
    cookie = next(c for c in api.client.session.cookie_jar if c.key == partner_panel.COOKIE)
    assert cookie["httponly"] and cookie["samesite"] == "Strict"
    assert (await panel(api, "GET", "me"))[1]["partner"] == "Fresh Box"
    # a form of another site: not JSON
    assert (await api.client.post("/partner/api/orders/1/paid", data="{}")).status == 400
    # a new password ends the old session
    acc_id = a["accounts"][0]["id"]
    _, again = await api.call("POST", f"/api/admin/sportpit/accounts/{acc_id}/reset", ADMIN)
    assert (await panel(api, "GET", "me"))[0] == 401 and await sign_in(api, "fresh", a["password"]) == 401
    assert await sign_in(api, "fresh", again["password"]) == 200
    assert (await panel(api, "POST", "password", json={"old": again["password"], "new": "short"}))[0] == 400
    assert (await panel(api, "POST", "password", json={"old": again["password"], "new": "longer-one"}))[0] == 200
    assert (await panel(api, "GET", "me"))[0] == 200
    await api.call("DELETE", f"/api/admin/sportpit/accounts/{acc_id}", ADMIN)
    assert (await panel(api, "GET", "me"))[0] == 401


async def test_a_forged_session(api):
    await account(api)
    for bad in ("1.1.9999999999.0", "x", "1.1.9999999999.ы", "...."):
        res = await api.client.get("/partner/api/me", headers={"Cookie": f"{partner_panel.COOKIE}={bad}"})
        assert res.status == 401, bad


async def test_guessing_is_stopped(api):
    a = await account(api)
    for _ in range(partner_panel.TRIES):
        assert await sign_in(api, "fresh", "wrong") == 401
    assert await sign_in(api, "fresh", a["password"]) == 429


async def test_a_kitchen_never_sees_anothers(h, api):
    o = await order(api)
    items = await h.repo.get_setting(partners.KEY)
    _, state = await api.call("POST", "/api/admin/sportpit", ADMIN, {"partners": [*items, {"name": "Second", "programs": []}]})
    a = await account(api, "second", state["partners"][1]["id"])
    await sign_in(api, "second", a["password"])
    assert (await panel(api, "GET", "orders"))[1]["total"] == 0
    assert (await panel(api, "POST", f"orders/{o['id']}/cancel", json={}))[0] == 404
    # a partner removed: its accounts go, its number is never given to a new one
    await api.call("POST", "/api/admin/sportpit", ADMIN, {"partners": []})
    assert (await panel(api, "GET", "me"))[0] == 401 and await h.repo.partner_accounts() == []
    _, state = await api.call("POST", "/api/admin/sportpit", ADMIN, {"partners": [{"name": "Third", "programs": []}]})
    assert state["partners"][0]["id"] > 1


async def test_the_admin_page_keeps_the_code(api):
    _, state = await api.call("GET", "/api/admin/sportpit", ADMIN)
    p = state["partners"][0]
    assert p["code"] == "freshbox" and p["payme"] is True and state["accounts"] == []
    _, state = await api.call("POST", "/api/admin/sportpit", ADMIN, {"partners": [{**p, "instagram": "https://www.instagram.com/freshbox_tashkent/?hl=ru"}]})
    assert state["partners"][0]["code"] == "freshbox" and state["partners"][0]["instagram"] == "freshbox_tashkent"
    status, err = await api.call("POST", "/api/admin/sportpit", ADMIN, {"partners": [{**p, "instagram": "a b"}]})
    assert status == 400 and err["error"] == "bad_instagram"
