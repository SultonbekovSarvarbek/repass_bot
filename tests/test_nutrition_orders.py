"""«Питание»: an order paid through its own Payme cash desk or arranged as Uzum Nasiya instalments by an admin,
cancelled before the payment, frozen and given to another person (an admin confirms), tomorrow's deliveries."""
import base64
import dataclasses
from datetime import date, datetime, timedelta, timezone

import pytest
from aiohttp.test_utils import TestClient, TestServer

from repass import nutrition as nutr
from repass import payme
from repass.bot.callbacks import AdmCb
from repass.i18n import I18n
from repass.webapp.server import create_webapp

from .harness import Harness, buttons_of, text_of
from .test_nutrition import lead
from .test_webapp import Api

USER, OTHER, ADMIN = 1, 2, 900
KEY, MAIN_KEY = "food-key", "main-key"
TOTAL = 1_264_000  # «Спорт», 7 days


@pytest.fixture
async def h(tmp_path):
    harness = Harness(tmp_path / "bot.db")
    harness.cfg = dataclasses.replace(
        harness.cfg, nutrition_payme_merchant_id="food-m", nutrition_payme_key=KEY, nutrition_payme_ikpu="10202001001000000",
        nutrition_payme_package_code="1500", nutrition_payme_vat_percent=12, payme_merchant_id="main-m", payme_key=MAIN_KEY)
    await harness.start()
    await harness.repo.touch_user(ADMIN, "admin", "Admin")
    await harness.repo.set_lang(ADMIN, "ru")
    yield harness
    await harness.stop()


@pytest.fixture
async def api(h):
    app = create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"])
    async with TestClient(TestServer(app)) as client:
        yield Api(client, h.cfg.bot_token)


async def rpc(api, method, path="/payme/nutrition", key=KEY, **params):
    auth = "Basic " + base64.b64encode(f"Paycom:{key}".encode()).decode()
    res = await api.client.post(path, json={"id": 1, "method": method, "params": params}, headers={"Authorization": auth})
    assert res.status == 200
    return await res.json()


def texts_to(h, chat_id):
    return [text_of(m) for m in h.session.calls if getattr(m, "chat_id", None) == chat_id]


async def order(api, uid=USER, **over):
    status, data = await api.call("POST", "/api/nutrition/leads", uid, lead(**over))
    assert status == 201, data
    return data


async def pay_with_payme(api, order_id, tx="tx-1"):
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    account = {"order_id": str(order_id)}
    created = await rpc(api, "CreateTransaction", id=tx, time=now, amount=TOTAL * 100, account=account)
    assert "result" in created, created
    done = await rpc(api, "PerformTransaction", id=tx)
    assert done["result"]["state"] == payme.PERFORMED, done


# ------------------------------------------------------------------ days
def test_schedule_skips_the_frozen_days_and_moves_them_to_the_end():
    start = date(2026, 12, 20)
    assert nutr.schedule(start, 3) == [date(2026, 12, 20), date(2026, 12, 21), date(2026, 12, 22)]
    days = nutr.schedule(start, 3, [(date(2026, 12, 21), 2)])
    assert days == [date(2026, 12, 20), date(2026, 12, 23), date(2026, 12, 24)]


def test_the_earliest_day_moves_at_20_00_tashkent_time():
    before = datetime(2026, 12, 14, 14, 59, tzinfo=timezone.utc)  # 19:59 in Tashkent
    after = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)    # 20:00
    assert nutr.earliest_day(before) == date(2026, 12, 15)
    assert nutr.earliest_day(after) == date(2026, 12, 16)
    assert len(nutr.start_choices(before)) == nutr.START_CHOICES


# ------------------------------------------------------------------ Payme («Питание»'s own cash desk)
async def test_order_is_paid_on_its_own_cash_desk(h, api):
    made = await order(api)
    o = made["order"]
    assert o["status"] == "unpaid" and o["can_cancel"] and o["start"] == lead()["start_date"]
    token = o["pay_url"].rsplit("/", 1)[1]
    assert base64.b64decode(token).decode().startswith(f"m=food-m;ac.order_id={made['id']};a={TOTAL * 100};l=ru")

    check = await rpc(api, "CheckPerformTransaction", amount=TOTAL * 100, account={"order_id": str(made["id"])})
    item, = check["result"]["detail"]["items"]
    assert item["code"] == "10202001001000000" and item["vat_percent"] == 12
    assert item["title"] == f"Подписка на питание «Спорт», 7 дн., №{made['id']}"
    wrong = await rpc(api, "CheckPerformTransaction", amount=100, account={"order_id": str(made["id"])})
    assert wrong["error"]["code"] == payme.E_AMOUNT
    # the other desk does not know the order, nor this desk's key
    assert (await rpc(api, "CheckTransaction", path="/payme", key=MAIN_KEY, id="tx-1"))["error"]["code"] == payme.E_NO_TX
    assert (await rpc(api, "CheckTransaction", key=MAIN_KEY, id="tx-1"))["error"]["code"] == payme.E_AUTH

    await pay_with_payme(api, made["id"])
    row = await h.repo.nutrition_order(made["id"])
    assert row["status"] == "active" and row["paid_ref"] == "payme:tx-1"
    assert any("Подписка №1 оплачена" in t for t in texts_to(h, USER))
    assert any("Подписка на питание №1 оплачена" in t for t in texts_to(h, ADMIN))
    assert (await h.repo.nutrition_funnel())["steps"][nutr.E_PAID] == 1
    again = await rpc(api, "CheckPerformTransaction", amount=TOTAL * 100, account={"order_id": str(made["id"])})
    assert again["error"]["code"] == payme.E_NOT_PAYABLE and again["error"]["message"]["ru"] == "Заказ уже оплачен или отменён"
    _, view = await api.call("GET", f"/api/nutrition/orders/{made['id']}", USER)
    assert view["order"]["status"] == "active" and view["order"]["pay_url"] is None and view["order"]["can_freeze"]

    statement = await rpc(api, "GetStatement", **{"from": 0, "to": 10**14})
    assert [t["account"] for t in statement["result"]["transactions"]] == [{"order_id": str(made["id"])}]
    main = await rpc(api, "GetStatement", path="/payme", key=MAIN_KEY, **{"from": 0, "to": 10**14})
    assert main["result"]["transactions"] == []

    refund = await rpc(api, "CancelTransaction", id="tx-1", reason=5)
    assert refund["result"]["state"] == payme.CANCELLED_AFTER_PERFORM
    assert (await h.repo.nutrition_order(made["id"]))["status"] == "refunded"
    assert any("Payme вернул" in t for t in texts_to(h, ADMIN))


async def test_without_the_cash_desk_the_operator_takes_the_money(h, api):
    h.cfg = dataclasses.replace(h.cfg, nutrition_payme_merchant_id="", nutrition_payme_key="")
    app = create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"])
    async with TestClient(TestServer(app)) as client:
        off = Api(client, h.cfg.bot_token)
        made = await order(off)
        assert made["order"]["pay_url"] is None and made["order"]["payme"] is False
        assert (await off.call("POST", f"/api/nutrition/orders/{made['id']}/pay", USER))[0] == 409
        assert (await client.post("/payme/nutrition", json={})).status in (404, 405)
    note = texts_to(h, ADMIN)[-1]
    assert "Касса Payme для питания не подключена" in note


# ------------------------------------------------------------------ Uzum Nasiya, by hand (orders made before it was taken away)
async def test_admin_arranges_the_instalments_and_the_order_is_on(h, api):
    made = await order(api, start_date=nutr.start_choices()[3].isoformat())
    async with h.repo.tx():  # an order placed while instalments were still offered
        await h.repo.db.execute("UPDATE nutrition_leads SET status='nasiya', payment_pref='nasiya' WHERE id=?", (made["id"],))
    note = (await h.click(ADMIN, AdmCb(action="no", id=made["id"]).pack()))[-1]
    assert "Uzum Nasiya" in text_of(note)
    labels = [b.text for b in buttons_of(note)]
    assert "✅ Рассрочка оформлена" in labels and "✖ Отменить подписку" in labels

    ask = await h.click(ADMIN, AdmCb(action="nopay", id=made["id"]).pack())
    assert "Отменить это нельзя" in text_of(ask[-1])
    assert (await h.repo.nutrition_order(made["id"]))["status"] == "nasiya"  # only asked
    await h.click(ADMIN, AdmCb(action="nopay!", id=made["id"]).pack())
    row = await h.repo.nutrition_order(made["id"])
    assert row["status"] == "active" and row["paid_ref"] == f"admin:{ADMIN}"
    assert row["start_date"] == nutr.start_choices()[3].isoformat()  # the start chosen is kept: still ahead
    assert any("Подписка №1 оплачена" in t for t in texts_to(h, USER))
    out = await h.click(ADMIN, AdmCb(action="nopay!", id=made["id"]).pack())  # twice: nothing more happens
    assert sum("Подписка №1 оплачена" in t for t in texts_to(h, USER)) == 1


async def test_a_start_that_has_passed_moves_to_the_earliest_day(h, api):
    made = await order(api)
    async with h.repo.tx():
        await h.repo.db.execute("UPDATE nutrition_leads SET start_date='2020-01-01' WHERE id=?", (made["id"],))
    paid = await h.repo.nutrition_pay(made["id"], "admin:900", nutr.earliest_day())
    assert paid["start_date"] == nutr.earliest_day().isoformat()


# ------------------------------------------------------------------ cancel
async def test_person_cancels_an_order_not_paid_yet(h, api):
    made = await order(api)
    assert (await api.call("POST", f"/api/nutrition/orders/{made['id']}/cancel", OTHER))[0] == 404  # not theirs
    status, data = await api.call("POST", f"/api/nutrition/orders/{made['id']}/cancel", USER)
    assert status == 200 and data["order"]["status"] == "cancelled" and not data["order"]["can_cancel"]
    assert any("отменил подписку на питание №1" in t for t in texts_to(h, ADMIN))
    gone = await rpc(api, "CheckPerformTransaction", amount=TOTAL * 100, account={"order_id": str(made["id"])})
    assert gone["error"]["code"] == payme.E_NOT_PAYABLE

    paid = await order(api)
    await pay_with_payme(api, paid["id"], "tx-2")
    assert (await api.call("POST", f"/api/nutrition/orders/{paid['id']}/cancel", USER))[0] == 409
    _, mine = await api.call("GET", "/api/nutrition/orders", USER)
    assert [o["status"] for o in mine["items"]] == ["active", "cancelled"]
    _, section = await api.call("GET", "/api/nutrition", USER)
    assert section["orders"] == 2 and section["payme"] is True


# ------------------------------------------------------------------ freeze, change of hands
async def paid_order(api, h):
    made = await order(api)
    await pay_with_payme(api, made["id"])
    return made["id"], (await api.call("GET", f"/api/nutrition/orders/{made['id']}", USER))[1]["order"]


async def test_freeze_is_asked_for_and_confirmed_by_an_admin(h, api):
    oid, o = await paid_order(api, h)
    assert len(o["left"]) == 7 and o["end"] == o["left"][-1]
    url = f"/api/nutrition/orders/{oid}/freeze"
    assert (await api.call("POST", url, USER, {"from": "2020-01-01", "days": 1}))[1]["field"] == "from"
    assert (await api.call("POST", url, USER, {"from": o["left"][5], "days": 3}))[1]["field"] == "days"  # 2 left from there
    assert (await api.call("POST", url, USER, {"from": o["left"][1], "days": "2"}))[1]["field"] == "days"
    status, data = await api.call("POST", url, USER, {"from": o["left"][1], "days": 2})
    assert status == 200 and data["order"]["pending"] == {"kind": "freeze", "from": o["left"][1], "days": 2}
    assert not data["order"]["can_freeze"] and not data["order"]["can_transfer"]
    assert (await api.call("POST", url, USER, {"from": o["left"][1], "days": 1}))[0] == 409  # one request at a time

    ask = [m for m in h.session.calls if getattr(m, "chat_id", None) == ADMIN][-1]
    assert "заморозка" in text_of(ask) and "(2 дн.)" in text_of(ask)
    change_id = (await h.repo.nutrition_changes(oid))[0]["id"]
    await h.click(ADMIN, AdmCb(action="nch", id=change_id, extra="ok").pack())
    _, after = await api.call("GET", f"/api/nutrition/orders/{oid}", USER)
    end = date.fromisoformat(o["end"]) + timedelta(days=2)
    assert after["order"]["end"] == end.isoformat() and after["order"]["pending"] is None
    assert after["order"]["freezes"] == [{"from": o["left"][1], "to": o["left"][2], "days": 2}]
    assert any("подтверждено. Последний день доставки: " + end.strftime("%d.%m") in t for t in texts_to(h, USER))
    out = await h.click(ADMIN, AdmCb(action="nch", id=change_id, extra="no").pack())  # answered already
    assert (await h.repo.nutrition_change(change_id))["status"] == "approved"


async def test_order_goes_to_another_person_once(h, api):
    oid, _ = await paid_order(api, h)
    url = f"/api/nutrition/orders/{oid}/transfer"
    friend = {"name": "Дилноза", "phone": "93 555 44 33", "district": "chilanzar", "address": "Чиланзар, 9-квартал, 12"}
    assert (await api.call("POST", url, USER, {**friend, "address": ""}))[1]["field"] == "location"
    status, _ = await api.call("POST", url, USER, friend)
    assert status == 200
    change_id = (await h.repo.nutrition_changes(oid))[0]["id"]
    await h.click(ADMIN, AdmCb(action="nch", id=change_id, extra="ok").pack())
    row = await h.repo.nutrition_order(oid)
    assert (row["name"], row["phone"], row["district"], row["transferred"]) == ("Дилноза", "+998935554433", "chilanzar", 1)
    _, view = await api.call("GET", f"/api/nutrition/orders/{oid}", USER)
    assert view["order"]["can_transfer"] is False and view["order"]["can_freeze"] is True
    assert (await api.call("POST", url, USER, friend))[0] == 409


async def test_a_refused_request_changes_nothing(h, api):
    oid, o = await paid_order(api, h)
    await api.call("POST", f"/api/nutrition/orders/{oid}/freeze", USER, {"from": o["left"][0], "days": 7})
    change_id = (await h.repo.nutrition_changes(oid))[0]["id"]
    await h.click(ADMIN, AdmCb(action="nch", id=change_id, extra="no").pack())
    _, view = await api.call("GET", f"/api/nutrition/orders/{oid}", USER)
    assert view["order"]["end"] == o["end"] and view["order"]["can_freeze"]
    assert any("не подтверждено" in t for t in texts_to(h, USER))


# ------------------------------------------------------------------ the admins' lists
async def test_admins_see_the_orders_and_tomorrows_deliveries(h, api):
    tomorrow = nutr.local_now().date() + timedelta(days=1)
    starts = nutr.start_choices()
    oid, _ = await paid_order(api, h)
    if starts[0] != tomorrow:  # after 20:00 the earliest start is the day after tomorrow: start it tomorrow by hand
        async with h.repo.tx():
            await h.repo.db.execute("UPDATE nutrition_leads SET start_date=? WHERE id=?", (tomorrow.isoformat(), oid))
    await order(api, OTHER)

    waiting = text_of((await h.click(ADMIN, AdmCb(action="nords", extra="open").pack()))[-1])
    assert "ждут оплаты</b> — 1" in waiting and "№2" in waiting
    active = text_of((await h.click(ADMIN, AdmCb(action="nords", extra="active").pack()))[-1])
    assert "оплачены</b> — 1" in active and "№1" in active
    trip = text_of((await h.click(ADMIN, AdmCb(action="ntmr").pack()))[-1])
    assert "подписок: 1" in trip and "день 1 из 7" in trip and "Амира Темура" in trip and "⚠️ орехи" in trip
    card = (await h.click(ADMIN, AdmCb(action="no", id=oid).pack()))[-1]
    assert "Активна" in text_of(card) and "✅ Оплачено" not in [b.text for b in buttons_of(card)]


async def test_order_point_on_the_map(h, api):
    """A point on the map stands for the address; the words then are only the flat and the landmark."""
    from tests.test_nutrition import lead
    status, data = await api.call("POST", "/api/nutrition/leads", USER,
                                  lead(address="", location={"lat": 41.2995, "lng": 69.2401}))
    assert status == 201, data
    order = await h.repo.nutrition_order(data["id"])
    assert (order["lat"], order["lng"], order["address"]) == (41.2995, 69.2401, "")
    assert nutr.map_url(order["lat"], order["lng"]) == "https://yandex.uz/maps/?pt=69.240100,41.299500&z=17&l=map"


# ------------------------------------------------------------------ the trial set
TRIAL = 99_000  # three days of any program


def test_trial_is_three_days_for_one_price():
    assert nutr.trial_price(nutr.PROGRAMS["sport"]) == {"per_day": 33_000, "full": 570_000, "discount": 83, "total": TRIAL}
    assert nutr.trial_price(nutr.PROGRAMS["ofis"], "b")["total"] == TRIAL  # whatever the program and the price group


async def test_trial_set_once_a_person_paid_at_once_no_freeze(h, api):
    _, section = await api.call("GET", "/api/nutrition", USER)
    assert section["trial"] == {"days": 3, "price": TRIAL, "taken": False}
    assert section["renew"]["days"] == 7 and section["cards"] is None  # no Subscribe API: renewal by a link
    assert {p["code"]: p["trial"]["total"] for p in section["programs"]}["sport"] == TRIAL

    status, data = await api.call("POST", "/api/nutrition/leads", USER, lead(trial=True, payment_pref="nasiya"))
    assert status == 400 and data["field"] == "payment_pref"

    made = await order(api, trial=True)
    assert made["total"] == TRIAL and made["order"]["trial"] is True and made["order"]["days"] == 3
    assert made["order"]["pay_url"] and not made["order"]["card_needed"]
    status, data = await api.call("POST", "/api/nutrition/leads", USER, lead(trial=True))
    assert status == 409 and data["error"] == "trial_taken"
    assert (await api.call("GET", "/api/nutrition", USER))[1]["trial"]["taken"] is True
    assert any("🎁 Пробные дни" in t for t in texts_to(h, ADMIN))

    check = await rpc(api, "CheckPerformTransaction", amount=TRIAL * 100, account={"order_id": str(made["id"])})
    assert check["result"]["detail"]["items"][0]["title"] == f"Пробные дни питания «Спорт», 3 дн., №{made['id']}"
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    account = {"order_id": str(made["id"])}
    assert "result" in await rpc(api, "CreateTransaction", id="tx-t", time=now, amount=TRIAL * 100, account=account)
    assert "result" in await rpc(api, "PerformTransaction", id="tx-t")
    assert any("Пробные дни №1 оплачены" in t for t in texts_to(h, USER))
    _, view = await api.call("GET", f"/api/nutrition/orders/{made['id']}", USER)
    assert view["order"]["status"] == "active" and not view["order"]["can_freeze"] and not view["order"]["can_transfer"]
    # three ordinary days are a subscription, not a trial; another person may take a trial
    assert (await order(api, days=3))["order"]["trial"] is False
    assert (await order(api, uid=OTHER, trial=True))["order"]["trial"] is True


async def test_a_cancelled_trial_may_be_taken_again(h, api):
    made = await order(api, trial=True)
    assert (await api.call("POST", f"/api/nutrition/orders/{made['id']}/cancel", USER))[0] == 200
    assert (await order(api, trial=True))["order"]["trial"] is True


async def test_the_evening_after_the_trial_the_person_is_asked_how_it_was(h, api):
    from repass.bot.context import Ctx
    from repass.bot.nutrition import announce_trial_followups
    made = await order(api, trial=True)  # without auto-renewal: renewing ones hear of the renewal instead
    await h.repo.db.execute("UPDATE nutrition_leads SET status='active' WHERE id=?", (made["id"],))
    await h.repo.db.commit()
    system = Ctx(h.repo, I18n(), h.cfg, {"id": 0, "lang": "ru"})
    assert await announce_trial_followups(h.dp["notifier"], system) == 0  # its days are still ahead
    two_ago = (nutr.local_now().date() - timedelta(days=2)).isoformat()
    await h.repo.db.execute("UPDATE nutrition_leads SET start_date=? WHERE id=?", (two_ago, made["id"]))
    await h.repo.db.commit()
    assert await announce_trial_followups(h.dp["notifier"], system) == 1
    assert any("Как вам пробные дни «Спорт»" in t for t in texts_to(h, USER))
    assert await announce_trial_followups(h.dp["notifier"], system) == 0  # once
