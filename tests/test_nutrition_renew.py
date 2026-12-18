"""«Питание»'s auto-renewal: the reminder on the last day, the charge of the saved card at the cut-off (Payme's
Subscribe API, faked here), a refused card, the link without a card, turning it off (the person, in the app or
the chat, or an admin) — the days paid for go on, the next ones are not charged."""
import dataclasses
from datetime import datetime, timedelta

import pytest
from aiohttp.test_utils import TestClient, TestServer

from repass import nutrition as nutr
from repass import payme_subscribe
from repass.bot.callbacks import AdmCb, NutrCb
from repass.bot.context import Ctx
from repass.bot.nutrition import announce_renew_reminders, run_renewals
from repass.i18n import I18n
from repass.payme_subscribe import Card, SubscribeError
from repass.webapp.server import create_webapp

from .harness import Harness
from .test_nutrition import lead
from .test_nutrition_orders import ADMIN, KEY, USER, texts_to
from .test_webapp import Api

WEEK = 1_562_750  # «Спорт», 7 days less 5%
THREE = 705_000  # «Спорт», 3 days
TODAY = nutr.local_now().date()


class FakePayme:
    """Payme's Subscribe API as the server sees it: cards checked, charges paid or refused."""

    def __init__(self):
        self.charges, self.removed, self.refuse, self.recurrent = [], [], None, True

    async def check_card(self, token):
        return Card(token=token, number="860006******6311", expire="03/99", recurrent=self.recurrent, verify=True)

    async def remove_card(self, token):
        self.removed.append(token)

    async def charge(self, order_id, amount, title, token):
        if self.refuse:
            raise SubscribeError(self.refuse)
        self.charges.append((order_id, amount, title, token))
        return f"rcpt-{order_id}"


@pytest.fixture
def fake(monkeypatch):
    f = FakePayme()
    monkeypatch.setattr(payme_subscribe, "client", lambda cfg, lang="ru": f)
    return f


@pytest.fixture
async def h(tmp_path):
    harness = Harness(tmp_path / "bot.db")
    harness.cfg = dataclasses.replace(harness.cfg, nutrition_payme_merchant_id="food-m", nutrition_payme_key=KEY,
                                      nutrition_subscribe=True)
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


def at(monkeypatch, hour, minute=0, day=TODAY):
    """Tashkent's clock at ``hour:minute`` of ``day``."""
    monkeypatch.setattr(nutr, "local_now", lambda now=None: datetime(day.year, day.month, day.day, hour, minute))


def system(h):
    return Ctx(h.repo, I18n(), h.cfg, {"id": 0, "lang": "ru"})


async def order_ending_today(h, api, fake, card=True):
    """Three paid days with auto-renewal whose last day is today (it started two days ago)."""
    status, made = await api.call("POST", "/api/nutrition/leads", USER, lead(days=3, renew=True))
    assert status == 201, made
    await h.repo.set_lang(USER, "ru")  # the person has met the bot: a button in the chat works
    if card:
        assert made["order"]["card_needed"] and made["order"]["pay_url"] is None  # paid with the card, to save it
        status, data = await api.call("POST", f"/api/nutrition/orders/{made['id']}/card", USER, {"token": "tok-1"})
        assert status == 200, data
        assert data["order"]["status"] == "active" and data["order"]["card"] == "860006******6311"
        assert fake.charges[-1][:2] == (made["id"], THREE)
    else:
        await h.repo.nutrition_pay(made["id"], "test", nutr.earliest_day())
    start = (TODAY - timedelta(days=2)).isoformat()
    await h.repo.db.execute("UPDATE nutrition_leads SET start_date=? WHERE id=?", (start, made["id"]))
    await h.repo.db.commit()
    return made["id"]


async def test_the_card_is_reminded_of_then_charged_at_the_cut_off(h, api, fake, monkeypatch):
    oid = await order_ending_today(h, api, fake)
    assert any("Автопродление включено" in t for t in texts_to(h, USER))  # told at the payment already
    at(monkeypatch, 11, 0)
    assert await announce_renew_reminders(h.dp["notifier"], system(h)) == 0  # not yet
    at(monkeypatch, 12, 0)
    assert await announce_renew_reminders(h.dp["notifier"], system(h)) == 1
    soon = texts_to(h, USER)[-1]
    assert "Сегодня в 20:00 подписка продлится" in soon and "1 562 750" in soon.replace("\xa0", " ") and "6311" in soon
    assert await announce_renew_reminders(h.dp["notifier"], system(h)) == 0  # once
    at(monkeypatch, 19, 59)
    assert await run_renewals(h.dp["notifier"], system(h)) == 0  # it may still be turned off
    at(monkeypatch, 20, 0)
    assert await run_renewals(h.dp["notifier"], system(h)) == 1
    assert await run_renewals(h.dp["notifier"], system(h)) == 0  # once
    old, new = await h.repo.nutrition_order(oid), await h.repo.nutrition_order(oid + 1)
    assert old["renewed_to"] == new["id"] and new["renew_of"] == oid
    assert new["status"] == "active" and new["days"] == 7 and new["total"] == WEEK and new["renew"] == 1
    assert new["start_date"] == (TODAY + timedelta(days=1)).isoformat()  # no gap, though it is past 20:00
    assert new["trial"] == 0 and new["paid_ref"] == f"subscribe:rcpt-{new['id']}"
    assert fake.charges[-1][:2] == (new["id"], WEEK) and fake.charges[-1][3] == "tok-1"
    assert any("Подписка продлена — №2" in t for t in texts_to(h, USER))


async def test_a_refused_card_gets_a_link_and_the_admins_hear(h, api, fake, monkeypatch):
    await order_ending_today(h, api, fake)
    fake.refuse = "Недостаточно средств"
    at(monkeypatch, 20, 0)
    assert await run_renewals(h.dp["notifier"], system(h)) == 1
    new = await h.repo.nutrition_order(2)
    assert new["status"] == "unpaid" and new["renew_of"] == 1
    assert any("Не получилось продлить подписку" in t and "Недостаточно средств" in t for t in texts_to(h, USER))
    assert any("Не удалось списать" in t for t in texts_to(h, ADMIN))


async def test_without_a_card_the_link_comes_with_the_reminder(h, api, fake, monkeypatch):
    oid = await order_ending_today(h, api, fake, card=False)
    at(monkeypatch, 12, 0)
    assert await announce_renew_reminders(h.dp["notifier"], system(h)) == 1
    new = await h.repo.nutrition_order(oid + 1)
    assert new["status"] == "unpaid" and new["start_date"] == (TODAY + timedelta(days=1)).isoformat()
    assert "Продление подписки — №2" in texts_to(h, USER)[-1]
    assert h.button(USER, "Отключить автопродление")
    at(monkeypatch, 20, 0)
    assert await run_renewals(h.dp["notifier"], system(h)) == 0 and not fake.charges  # the link is out already
    # «Отключить» in the chat: the unpaid next period is cancelled
    await h.click(USER, NutrCb(a="off", id=oid).pack())
    assert (await h.repo.nutrition_order(oid + 1))["status"] == "cancelled"
    assert any("Автопродление подписки №" in t and "отключено" in t for t in texts_to(h, USER))


async def test_turned_off_in_the_app_nothing_is_charged_and_the_card_is_forgotten(h, api, fake, monkeypatch):
    oid = await order_ending_today(h, api, fake)
    at(monkeypatch, 15, 0)
    status, data = await api.call("POST", f"/api/nutrition/orders/{oid}/renew", USER, {"on": False})
    assert status == 200 and data["order"]["renew"] is False and data["order"]["status"] == "active"  # its days go on
    assert data["order"]["can_renew"] is True  # may be turned on again until 20:00
    assert fake.removed == ["tok-1"] and await h.repo.nutrition_card(USER) is None
    assert any("Клиент отключил автопродление" in t for t in texts_to(h, ADMIN))
    at(monkeypatch, 20, 0)
    assert await run_renewals(h.dp["notifier"], system(h)) == 0
    status, data = await api.call("POST", f"/api/nutrition/orders/{oid}/renew", USER, {"on": True})
    assert status == 409  # past the cut-off: the next period is decided


async def test_an_admin_turns_it_off_on_the_persons_request(h, api, fake, monkeypatch):
    oid = await order_ending_today(h, api, fake)
    note = (await h.click(ADMIN, AdmCb(action="no", id=oid).pack()))[-1]
    assert "Автопродление:" in str(note)
    await h.click(ADMIN, AdmCb(action="nren", id=oid).pack())
    await h.click(ADMIN, AdmCb(action="nren!", id=oid).pack())
    order = await h.repo.nutrition_order(oid)
    assert order["renew"] == 0 and order["renew_off_by"] == ADMIN and order["status"] == "active"
    assert any("По вашей просьбе автопродление" in t for t in texts_to(h, USER))
    at(monkeypatch, 20, 0)
    assert await run_renewals(h.dp["notifier"], system(h)) == 0


async def test_a_card_payme_will_not_charge_again_is_refused(h, api, fake):
    fake.recurrent = False
    status, made = await api.call("POST", "/api/nutrition/leads", USER, lead(days=3, renew=True))
    status, data = await api.call("POST", f"/api/nutrition/orders/{made['id']}/card", USER, {"token": "tok-x"})
    assert status == 400 and data["error"] == "bad_card" and not fake.charges
    assert (await h.repo.nutrition_order(made["id"]))["status"] == "unpaid"
