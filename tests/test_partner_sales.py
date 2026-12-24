"""A paid order at a partner kitchen is held like a membership: frozen, given to another person, its days sold on."""
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from repass import nutrition as nutr
from repass import partners
from repass.repo import Repo, RepoError

from .harness import buttons_of
from .test_partner_orders import ADMIN, KITCHEN, OTHER, USER, account, api, body, h, order, panel, pay, sign_in, texts_to  # noqa: F401

THIRD = 3
NOON = datetime(2026, 12, 24, 7, 0, tzinfo=timezone.utc)  # 12:00 in Tashkent: tomorrow may still change
NIGHT = NOON + timedelta(hours=9)                          # 21:00: tomorrow is being cooked
D = date(2026, 12, 25)


def plain(**over):
    return {"status": "active", "start_date": "2026-12-25", "days": 10, "gift_days": 0, "percent": 0, "freezes": "[]",
            "held_from": None, "moves": "[]", **over}


def day(n):
    return D + timedelta(days=n)


# ------------------------------------------------------------------ the days
def test_frozen_days_move_to_the_end():
    o = plain(freezes=json.dumps([{"from": day(2).isoformat(), "days": 3, "kind": "freeze"}]))
    assert partners.last_day(o, NOON) == day(12) and len(partners.dates(o, NOON)) == 10
    assert partners.delivers(o, day(1), NOON) and not partners.delivers(o, day(3), NOON) and partners.delivers(o, day(5), NOON)
    assert partners.freeze_left(o) == 27


def test_what_may_be_frozen():
    assert partners.freeze_problem(plain(), day(0), 30, NOON) is None
    assert partners.freeze_problem(plain(), day(0), 1, NIGHT) == "from"  # after 20:00 tomorrow is cooked
    assert partners.freeze_problem(plain(), day(0), 31, NOON) == "days" and partners.freeze_problem(plain(), day(0), 0, NOON) == "days"
    assert partners.freeze_problem(plain(percent=10), day(0), 1, NOON) == "not_now"
    assert partners.freeze_problem(plain(held_from=day(0).isoformat()), day(1), 1, NOON) == "not_now"
    used = plain(freezes=json.dumps([{"from": day(0).isoformat(), "days": 30, "kind": "freeze"}]))
    assert partners.freeze_problem(used, day(30), 1, NOON) == "not_now"


def test_unfreezing_keeps_the_days_already_missed():
    o = plain(freezes=json.dumps([{"from": day(0).isoformat(), "days": 10, "kind": "freeze"}]))
    assert partners.unfrozen(o, NOON) == []
    assert partners.unfrozen(o, NOON + timedelta(days=4))[0]["days"] == 4
    assert partners.unfrozen(plain(), NOON) is None


def test_a_hold_costs_no_days():
    o = plain(held_from=day(3).isoformat())
    later = NOON + timedelta(days=8)  # the first day that may change: day(8), five days into the hold
    assert len(partners.left(o, later)) == 7 and partners.last_day(o, later) == day(14)
    assert partners.delivers(o, day(2), later) and not partners.delivers(o, day(8), later)


# ------------------------------------------------------------------ in the Mini App
async def act(api, o, action, uid=USER, **data):
    return await api.call("POST", f"/api/sportpit/orders/{o['id']}/{action}", uid, data)


async def sale_act(api, sid, action, uid, **data):
    return await api.call("POST", f"/api/sportpit/sales/{sid}/{action}", uid, data)


NEW = {"name": "Бобур", "phone": "+998 90 222 33 44", "district": "mirabad", "address": "дом 9, кв. 1", "comment": "без рыбы"}


async def paid(api, uid=USER, tx="t1", **over):
    o = await order(api, uid, **over)
    await pay(api, o, tx)
    return (await api.call("GET", f"/api/sportpit/orders/{o['id']}", uid))[1]["order"]


async def test_freeze_and_unfreeze(h, api):
    o = await paid(api)
    assert o["can_freeze"] and o["can_transfer"] and o["can_sell"] and len(o["left"]) == 10 and not o["can_unfreeze"]
    status, data = await act(api, o, "freeze", **{"from": o["left"][1], "days": 5})
    assert status == 200 and len(data["order"]["left"]) == 10 and data["order"]["freeze_left"] == 25
    assert date.fromisoformat(data["order"]["end"]) == date.fromisoformat(o["end"]) + timedelta(days=5)
    assert "заморожен" in texts_to(h, KITCHEN)[-1] and "Без доставки" in texts_to(h, KITCHEN)[-1]
    for bad, field in (({"from": "x", "days": 1}, "from"), ({"from": o["left"][1], "days": 1}, "from"),
                       ({"from": o["left"][0], "days": 26}, "days"), ({"from": o["left"][0], "days": True}, "days")):
        status, err = await act(api, o, "freeze", **bad)
        assert status == 400 and err["field"] == field, bad
    assert (await act(api, o, "freeze", OTHER, **{"from": o["left"][0], "days": 1}))[0] == 404
    a = await account(api)
    await sign_in(api, "fresh", a["password"])
    assert (await panel(api, "GET", "day", params={"date": o["left"][1]}))[1]["items"] == []
    assert (await panel(api, "GET", "orders", params={"status": "new"}))[1]["items"][0]["freezes"][0][0] == o["left"][1]
    status, data = await act(api, o, "unfreeze")
    assert status == 200 and data["order"]["end"] == o["end"] and data["order"]["freezes"] == []
    assert (await act(api, o, "unfreeze"))[0] == 409


async def test_transfer_to_another_person(h, api):
    o = await paid(api)
    status, err = await act(api, o, "transfer", **{**NEW, "phone": "1"})
    assert status == 400 and err["field"] == "phone"
    status, data = await act(api, o, "transfer", **NEW)
    assert status == 200 and data["order"]["name"] == "Бобур" and data["order"]["comment"] == "без рыбы"
    assert "новый получатель" in texts_to(h, KITCHEN)[-1] and "+998901112233" in texts_to(h, KITCHEN)[-1]
    stored = await h.repo.partner_order(o["id"])
    until = date.fromisoformat(partners.moves(stored)[0]["until"])
    assert partners.person_on(stored, until - timedelta(days=1))["name"] == "Алишер"
    assert partners.person_on(stored, until)["name"] == "Бобур"


async def test_the_trial_is_not_frozen_or_sold(api):
    o = await paid(api, days=2, total=207_000)
    assert not o["can_freeze"] and not o["can_sell"]
    assert (await act(api, o, "freeze", **{"from": o["left"][0], "days": 1}))[0] == 409
    assert (await act(api, o, "sell", price=50_000))[0] == 409


async def selling(api, price=90_000):
    o = await paid(api)
    status, data = await act(api, o, "sell", price=price)
    assert status == 200
    return o, data["order"]["sale"]["id"]


async def test_sold_to_another_person(h, api):
    await h.repo.touch_user(OTHER, "bobur", "Bobur")
    o = await paid(api)
    for bad in (999, 115_001, "90000", True, None):
        status, err = await act(api, o, "sell", price=bad)
        assert status == 400 and err["field"] == "price"
    sid = (await act(api, o, "sell", price=90_000))[1]["order"]["sale"]["id"]
    assert (await act(api, o, "sell", price=90_000))[0] == 409 and (await act(api, o, "transfer", **NEW))[0] == 409
    # anyone sees it, without who sells it
    for path in ("/api/catalog", "/api/sportpit"):
        data = (await api.call("GET", path, OTHER))[1]
        s = (data.get("food") or data.get("sales"))[0]
        assert s["days"] == 10 and s["total"] == 900_000 and s["off"] == 21 and s["side"] is None
        assert "Алишер" not in json.dumps(s, ensure_ascii=False) and "99890" not in json.dumps(s)
    assert (await sale_act(api, sid, "ask", USER, **NEW))[1]["error"] == "own"
    status, data = await sale_act(api, sid, "ask", OTHER, **NEW)
    assert status == 200 and data["sale"]["side"] == "buyer"
    assert "Есть покупатель" in texts_to(h, USER)[-1]
    assert (await api.call("GET", f"/api/sportpit/sales/{sid}", THIRD))[0] == 404  # taken
    assert (await sale_act(api, sid, "accept", OTHER))[0] == 404
    status, data = await sale_act(api, sid, "accept", USER)
    assert status == 200 and data["sale"]["status"] == "agreed" and data["sale"]["total"] == 900_000
    assert "900\xa0000" in texts_to(h, OTHER)[-1] and "на паузе" in texts_to(h, KITCHEN)[-1]
    a = await account(api)
    await sign_in(api, "fresh", a["password"])
    assert (await panel(api, "GET", "day", params={"date": o["left"][3]}))[1]["items"] == []
    assert (await sale_act(api, sid, "withdraw", USER))[0] == 409  # the buyer may have paid
    # the operator, in the bot
    assert any(b.callback_data and "psok" in b.callback_data for m in h.session.calls if getattr(m, "chat_id", None) == ADMIN
               for b in buttons_of(m))
    sale = await h.repo.partner_sale_done(sid)
    assert sale["status"] == "sold"
    assert (await api.call("GET", f"/api/sportpit/orders/{o['id']}", USER))[0] == 404
    got = (await api.call("GET", f"/api/sportpit/orders/{o['id']}", OTHER))[1]["order"]
    assert got["name"] == "Бобур" and len(got["left"]) == got["days"] == 10 and got["total"] == 900_000 and got["cashback"] == 0
    _, plan = await panel(api, "GET", "day", params={"date": got["left"][0]})
    assert plan["items"][0]["address"] == NEW["address"] and plan["items"][0]["before"][0]["name"] == "Алишер"
    assert (await h.repo.partner_sale_payout(sid))["payout_at"]
    with pytest.raises(RepoError):
        await h.repo.partner_sale_payout(sid)
    assert (await api.call("GET", f"/api/sportpit/sales/{sid}", USER))[1]["sale"]["paid_out"]


async def test_the_operators_buttons(h, api):
    o, sid = await selling(api)
    await sale_act(api, sid, "ask", OTHER, **NEW)
    await sale_act(api, sid, "accept", USER)
    code = (await api.client.post("/admin/api/login", json={"code": __import__("repass.webapp.admin_panel", fromlist=["CODES"]).CODES.new(ADMIN)})).status
    assert code == 200

    async def adm(method, path, **kw):
        res = await api.client.request(method, "/admin/api/" + path, **kw)
        return res.status, await res.json()
    _, page = await adm("GET", "food-sales")
    assert page["items"][0]["can"] == ["sold", "cancel"] and page["items"][0]["seller"]["name"] == "Алишер"
    assert (await adm("GET", "me"))[1]["waiting"]["deals"] == 1
    assert (await adm("POST", f"food-sales/{sid}/sold", json={"status": "asked"}))[0] == 409
    status, data = await adm("POST", f"food-sales/{sid}/sold", json={"status": "agreed"})
    assert status == 200 and data["sale"]["can"] == ["payout"] and data["sale"]["buyer"]["name"] == "Бобур"
    assert "питание ваше" in texts_to(h, OTHER)[-1] and "продан" in texts_to(h, USER)[-1] and "новому клиенту" in texts_to(h, KITCHEN)[-1]
    assert (await adm("POST", f"food-sales/{sid}/payout", json={"status": "sold"}))[1]["sale"]["can"] == []
    assert "отправил" in texts_to(h, USER)[-1]


async def test_a_sale_that_falls_through(h, api):
    o, sid = await selling(api)
    now = datetime.now(timezone.utc)
    for undo in ("decline", "quit", "cancel", "late"):
        assert (await sale_act(api, sid, "ask", OTHER, **NEW))[0] == 200
        if undo == "decline":
            assert (await sale_act(api, sid, "decline", USER))[0] == 200
        else:
            await sale_act(api, sid, "accept", USER)
            if undo == "quit":
                assert (await sale_act(api, sid, "quit", OTHER))[0] == 200
            elif undo == "cancel":
                await h.repo.partner_sale_cancel(sid)
            else:
                assert await h.repo.sweep_partner_sales(now + timedelta(hours=1)) == []
                # three days without deliveries: none of the ten is lost
                assert len(await h.repo.sweep_partner_sales(now + timedelta(days=3))) == 1
        s, stored = await h.repo.partner_sale(sid), await h.repo.partner_order(o["id"])
        assert s["status"] == "open" and s["buyer_id"] is None and stored["held_from"] is None, undo
    assert len(partners.dates(stored)) == 10 and partners.last_day(stored) == date.fromisoformat(o["end"]) + timedelta(days=3)
    assert partners.freeze_left(stored) == 30  # the hold is not the person's freeze
    assert (await sale_act(api, sid, "withdraw", USER))[0] == 200
    assert (await api.call("GET", "/api/sportpit", OTHER))[1]["sales"] == []


async def test_one_purchase_at_a_time(h, api):
    _, first = await selling(api)
    o = await paid(api, THIRD, "t2")
    second = (await act(api, o, "sell", THIRD, price=50_000))[1]["order"]["sale"]["id"]
    assert (await sale_act(api, first, "ask", OTHER, **NEW))[0] == 200
    assert (await sale_act(api, second, "ask", OTHER, **NEW))[1]["error"] == "one"


async def test_refunded_while_on_sale(h, api):
    from .test_partner_orders import rpc
    o, sid = await selling(api)
    await sale_act(api, sid, "ask", OTHER, **NEW)
    await sale_act(api, sid, "accept", USER)
    await rpc(api, "CancelTransaction", id="t1", reason=5)
    assert (await h.repo.partner_sale(sid))["status"] == "ended"
    assert any("Покупка отменена" in t for t in texts_to(h, OTHER))
    with pytest.raises(RepoError):
        await h.repo.partner_sale_done(sid)


async def test_an_older_database_gets_the_columns(tmp_path):
    repo = Repo(tmp_path / "x.db")
    await repo.connect()
    for c in ("freezes", "held_from", "moves"):
        await repo.db.execute(f"ALTER TABLE partner_orders DROP COLUMN {c}")
    await repo.close()
    repo = Repo(tmp_path / "x.db")
    await repo.connect()
    assert await repo.partner_orders_every() == []
    await repo.db.execute("SELECT freezes, held_from, moves FROM partner_orders")
    await repo.close()


async def test_the_operators_buttons_in_the_bot(h, api):
    o, sid = await selling(api)
    await sale_act(api, sid, "ask", OTHER, **NEW)
    await sale_act(api, sid, "accept", USER)

    async def click(action):
        calls = await h.click(ADMIN, f"ad:{action}:{sid}:0:")
        shown = next(m for m in calls if type(m).__name__ == "EditMessageText")
        return shown.text, [b.callback_data for b in buttons_of(shown)]
    await h.repo.touch_user(ADMIN, "boss", "Boss")
    await h.repo.set_lang(ADMIN, "ru")
    home = await h.send(ADMIN, "/admin")
    assert any(b.callback_data.startswith("ad:psl") for m in home for b in buttons_of(m))
    assert f"ad:ps:{sid}:0:" in (await click("psl"))[1]
    text, keys = await click("ps")
    assert "Алишер" in text and "Бобур" in text and f"ad:psok:{sid}:0:" in keys
    assert f"ad:psok!:{sid}:0:" in (await click("psok"))[1] and (await h.repo.partner_sale(sid))["status"] == "agreed"
    text, keys = await click("psok!")
    assert (await h.repo.partner_order(o["id"]))["user_id"] == OTHER and f"ad:pspay:{sid}:0:" in keys
    await h.click(ADMIN, f"ad:psok!:{sid}:0:")  # pressed twice: nothing happens again
    assert len(partners.moves(await h.repo.partner_order(o["id"]))) == 1
    assert "завершена" in (await click("pspay!"))[0]
    await h.click(USER, f"ad:pscan!:{sid}:0:")
    assert (await h.repo.partner_sale(sid))["status"] == "sold"
