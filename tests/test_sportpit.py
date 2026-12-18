"""«Спортпит»: partner kitchens kept by the admins, a person's request sent to the partner's chat and the admins, our own
SportFit hidden until the admins show it."""
import pytest
from aiohttp.test_utils import TestClient, TestServer
from aiogram.methods import SendMessage

from repass import partners
from repass.i18n import I18n
from repass.webapp.server import create_webapp

from .harness import Harness, text_of
from .test_webapp import Api

USER, ADMIN, KITCHEN = 1, 900, 777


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


def kitchen(**over):
    base = {"name": "  Fit   Kitchen ", "about": "Готовим каждый день", "contact": "+998 90 000 00 00",
            "chat_id": str(KITCHEN), "active": True,
            "programs": [{"name": "Сушка", "kcal": 1500, "price": 150_000, "about": ""},
                         {"name": "Масса", "kcal": 3000, "price": 0, "about": "Цена по звонку"}]}
    base.update(over)
    return base


def sent_to(h, chat_id):
    return [text_of(m) for m in h.session.calls if isinstance(m, SendMessage) and m.chat_id == chat_id]


def test_clean_checks_and_numbers_the_partners():
    items = partners.clean([kitchen(), kitchen(name="Second", chat_id="-100123", programs=[])])
    assert [p["id"] for p in items] == [1, 2]
    assert items[0]["name"] == "Fit Kitchen" and items[0]["chat_id"] == KITCHEN and items[1]["chat_id"] == -100123
    assert partners.on_show(items) == [items[0]]  # no programs: not shown
    assert "chat_id" not in partners.public(items[0]) and "contact" not in partners.public(items[0])
    for bad, code in ((kitchen(name="x"), "bad_name"), (kitchen(chat_id="@kitchen"), "bad_chat"),
                      (kitchen(programs=[{"name": "Ok", "price": -1}]), "bad_price"),
                      (kitchen(programs=[{"name": "Ok", "kcal": True}]), "bad_kcal")):
        with pytest.raises(partners.PartnerError) as e:
            partners.clean([bad])
        assert e.value.code == code


async def test_sportfit_hidden_by_default_and_partners_empty(api):
    _, boot = await api.call("GET", "/api/bootstrap", USER)
    assert boot["sportfit"] is False
    status, data = await api.call("GET", "/api/sportpit", USER)
    assert status == 200 and data["partners"] == [] and data["sportfit"] is False


async def test_only_admins_keep_the_partners(api):
    assert (await api.call("GET", "/api/admin/sportpit", USER))[0] == 403
    assert (await api.call("POST", "/api/admin/sportpit", USER, {"partners": [kitchen()]}))[0] == 403
    status, data = await api.call("POST", "/api/admin/sportpit", ADMIN, {"partners": [kitchen(chat_id="abc")]})
    assert status == 400 and data["error"] == "bad_chat" and "1" in data["message"]
    status, data = await api.call("POST", "/api/admin/sportpit", ADMIN, {"partners": [kitchen()], "sportfit": True})
    assert status == 200 and data["sportfit"] is True and data["partners"][0]["leads"] == {"total": 0, "month": 0}
    _, boot = await api.call("GET", "/api/bootstrap", USER)
    assert boot["sportfit"] is True


async def test_a_request_goes_to_the_kitchen_and_the_admins(h, api):
    await api.call("POST", "/api/admin/sportpit", ADMIN, {"partners": [kitchen()]})
    _, data = await api.call("GET", "/api/sportpit", USER)
    p = data["partners"][0]
    assert p["name"] == "Fit Kitchen" and "chat_id" not in p and len(p["programs"]) == 2
    body = {"partner": p["id"], "program": 0, "name": "Алишер", "phone": "+998 90 111 22 33",
            "address": "Чиланзар 5", "comment": "без <орехов>"}
    status, made = await api.call("POST", "/api/sportpit/leads", USER, body)
    assert status == 201, made
    to_kitchen = sent_to(h, KITCHEN)
    assert len(to_kitchen) == 1 and "Сушка" in to_kitchen[0] and "+998901112233" in to_kitchen[0]
    assert "@user1" in to_kitchen[0] and "&lt;орехов&gt;" in to_kitchen[0]
    assert any("Отправлено в чат кухни" in t for t in sent_to(h, ADMIN))
    _, state = await api.call("GET", "/api/admin/sportpit", ADMIN)
    assert state["partners"][0]["leads"] == {"total": 1, "month": 1}
    # a wrong program, a wrong phone, a partner turned off
    assert (await api.call("POST", "/api/sportpit/leads", USER, {**body, "program": 5}))[0] == 400
    status, err = await api.call("POST", "/api/sportpit/leads", USER, {**body, "phone": "12"})
    assert status == 400 and err["field"] == "phone"
    await api.call("POST", "/api/admin/sportpit", ADMIN, {"partners": [kitchen(id=p["id"], active=False)]})
    assert (await api.call("POST", "/api/sportpit/leads", USER, body))[0] == 404


async def test_without_a_chat_the_admins_pass_it_on(h, api):
    await api.call("POST", "/api/admin/sportpit", ADMIN, {"partners": [kitchen(chat_id="")]})
    body = {"partner": 1, "program": 1, "name": "Алишер", "phone": "+998 90 111 22 33"}
    assert (await api.call("POST", "/api/sportpit/leads", USER, body))[0] == 201
    assert any("не отправлено" in t for t in sent_to(h, ADMIN))
    for _ in range(partners.LEADS_PER_DAY - 1):
        assert (await api.call("POST", "/api/sportpit/leads", USER, body))[0] == 201
    assert (await api.call("POST", "/api/sportpit/leads", USER, body))[0] == 429
