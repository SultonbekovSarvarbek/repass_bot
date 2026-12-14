"""«Питание», stage 1 (a demand test): programs and prices, the request, the funnel the admins read, CSV."""
import dataclasses

import pytest
from aiogram.methods import SendDocument
from aiohttp.test_utils import TestClient, TestServer

from repass import nutrition as nutr
from repass.bot.callbacks import AdmCb
from repass.i18n import I18n
from repass.webapp.server import WebApp, create_webapp

from .harness import Harness, buttons_of, text_of
from .test_webapp import Api, web_login

USER, OTHER, ADMIN = 1, 2, 900


@pytest.fixture
async def h(tmp_path):
    harness = await Harness(tmp_path / "bot.db").start()
    await harness.repo.touch_user(ADMIN, "admin", "Admin")
    await harness.repo.set_lang(ADMIN, "ru")
    yield harness
    await harness.stop()


@pytest.fixture
async def api(h):
    app = create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"])
    async with TestClient(TestServer(app)) as client:
        yield Api(client, h.cfg.bot_token)


def lead(**over):
    body = {"program": "sport", "days": 7, "name": "Алишер", "phone": "90 111 22 33", "district": "yunusabad",
            "delivery_time": "morning", "allergies": "орехи", "payment_pref": "weekly"}
    body.update(over)
    return body


def admin_texts(h):
    return [text_of(m) for m in h.session.calls if getattr(m, "chat_id", None) == ADMIN]


# ------------------------------------------------------------------ prices
def test_price_with_the_discount_for_the_days():
    sport = nutr.PROGRAMS["sport"]
    assert nutr.price(sport, 3) == {"per_day": 190_000, "full": 570_000, "discount": 0, "total": 570_000}
    assert nutr.price(sport, 7)["total"] == 1_264_000      # 1 330 000 − 5%, to the thousand
    assert nutr.price(sport, 14)["total"] == 2_394_000     # 2 660 000 − 10%
    b = nutr.price(sport, 7, "b")                           # the price test: 10% lower a day
    assert b["per_day"] == 171_000 and b["total"] == 1_137_000
    assert [p.meals for p in nutr.PROGRAMS.values()] == [3, 4, 5, 5]


# ------------------------------------------------------------------ the page
async def test_section_shows_programs_and_counts_the_visit(h, api):
    status, data = await api.call("GET", "/api/nutrition", USER)
    assert status == 200
    assert [p["code"] for p in data["programs"]] == ["ofis", "balans", "sport", "massa"]
    assert data["programs"][0]["prices"]["14"]["total"] == 1_134_000  # 90 000 × 14 − 10%
    assert [d["days"] for d in data["days"]] == [3, 7, 14] and len(data["districts"]) == 12
    _, boot = await api.call("GET", "/api/bootstrap", USER)
    assert boot["texts"]["nutr.p.sport.name"] == "Спорт" and "app.nutr.order" in boot["texts"]
    f = await h.repo.nutrition_funnel()
    assert f["steps"] == {nutr.E_OPENED: 1}


async def test_events_from_the_page_are_whitelisted(h, api):
    assert (await api.call("POST", "/api/nutrition/event", USER, {"event": "viewed", "program": "ofis"}))[0] == 200
    assert (await api.call("POST", "/api/nutrition/event", USER, {"event": "clicked", "program": "ofis", "days": 14}))[0] == 200
    for body in ({"event": "lead", "program": "ofis"},              # only the server records a request
                 {"event": "viewed", "program": "pizza"},
                 {"event": "clicked", "program": "ofis", "days": 30}):
        assert (await api.call("POST", "/api/nutrition/event", USER, body))[0] == 400
    f = await h.repo.nutrition_funnel()
    assert f["steps"] == {nutr.E_VIEWED: 1, nutr.E_CLICKED: 1}
    assert f["by_program"]["ofis"] == {nutr.E_VIEWED: 1, nutr.E_CLICKED: 1}


async def test_request_is_saved_priced_by_the_server_and_the_admins_hear(h, api):
    status, data = await api.call("POST", "/api/nutrition/leads", USER, lead(total=1, price_per_day=1))
    assert status == 201 and data["total"] == 1_264_000  # the page's numbers are ignored
    row, = await h.repo.nutrition_leads()
    assert (row["phone"], row["district"], row["price_per_day"], row["total"], row["source"], row["lang"]) == \
        ("+998901112233", "yunusabad", 190_000, 1_264_000, "app", "ru")
    note, = admin_texts(h)
    assert "Заявка на питание №1" in note and "+998901112233" in note and "Спорт" in note and "орехи" in note
    assert "Юнусабадский" in note and "По неделям" in note and "1\u00a0264\u00a0000" in note
    f = await h.repo.nutrition_funnel()
    assert f["steps"] == {nutr.E_LEAD: 1} and f["leads"] == 1 and f["leads_by_program"] == {"sport": 1}


async def test_request_fields_are_checked(h, api):
    for over, field in (({"program": "x"}, "program"), ({"days": 5}, "days"), ({"days": True}, "days"),
                        ({"name": "A"}, "name"), ({"phone": "12"}, "phone"), ({"district": "moscow"}, "district"),
                        ({"delivery_time": "night"}, "delivery_time"), ({"payment_pref": "credit"}, "payment_pref"),
                        ({"allergies": "x" * (nutr.ALLERGIES_MAX + 1)}, "allergies")):
        status, data = await api.call("POST", "/api/nutrition/leads", USER, lead(**over))
        assert status == 400 and data["field"] == field, (over, data)
    assert await h.repo.nutrition_leads() == [] and admin_texts(h) == []


async def test_installment_interest_and_the_daily_limit(h, api):
    await api.call("POST", "/api/nutrition/leads", USER, lead(payment_pref="installment"))
    assert (await h.repo.nutrition_funnel())["steps"][nutr.E_INSTALLMENT] == 1
    for _ in range(nutr.LEADS_PER_DAY - 1):
        assert (await api.call("POST", "/api/nutrition/leads", USER, lead()))[0] == 201
    status, _ = await api.call("POST", "/api/nutrition/leads", USER, lead())
    assert status == 429
    assert (await api.call("POST", "/api/nutrition/leads", OTHER, lead()))[0] == 201  # someone else still may


async def test_website_requests_are_marked_web(h, api):
    _, data = await web_login(api, USER)
    res = await api.client.post("/api/nutrition/leads", json=lead(), headers={"Authorization": "session " + data["token"]})
    assert res.status == 201
    assert (await h.repo.nutrition_leads())[0]["source"] == "web"
    assert "Откуда: сайт" in admin_texts(h)[0]


async def test_price_test_splits_people_for_good(h):
    cfg = dataclasses.replace(h.cfg, nutrition_ab=True)
    app = WebApp(h.repo, I18n(), cfg, h.bot, h.dp["notifier"]).build()
    async with TestClient(TestServer(app)) as client:
        ab = Api(client, cfg.bot_token)
        seen = {}
        for uid in range(1, 41):
            _, data = await ab.call("GET", "/api/nutrition", uid)
            seen[uid] = data["programs"][2]["prices"]["7"]["per_day"]
        assert set(seen.values()) == {190_000, 171_000}  # 40 people: both groups are there
        _, again = await ab.call("GET", "/api/nutrition", 1)
        assert again["programs"][2]["prices"]["7"]["per_day"] == seen[1]  # the same group every time
        cheap = next(uid for uid, v in seen.items() if v == 171_000)
        _, made = await ab.call("POST", "/api/nutrition/leads", cheap, lead())
        assert made["total"] == 1_137_000
    f = await h.repo.nutrition_funnel()
    assert f["steps"][nutr.E_VARIANT] == 40  # each group given once
    assert sum(v.get(nutr.E_OPENED, 0) for v in f["by_variant"].values()) == 40


# ------------------------------------------------------------------ the admins
async def test_admin_reads_the_funnel_by_period_and_language(h, api):
    for uid in (1, 2, 3, 4):
        await api.call("GET", "/api/nutrition", uid, lang="uz" if uid == 4 else "ru")
    for uid in (1, 2):
        await api.call("POST", "/api/nutrition/event", uid, {"event": "viewed", "program": "balans"})
    await api.call("POST", "/api/nutrition/event", 1, {"event": "clicked", "program": "balans", "days": 3})
    await api.call("POST", "/api/nutrition/leads", 1, lead(program="balans", days=3, name="=HYPERLINK(1)"))
    await api.call("GET", "/api/nutrition", ADMIN)  # the admins' own visits are not demand

    out = await h.click(ADMIN, AdmCb(action="nut").pack())
    text = text_of(out[-1])
    assert "Открыли раздел: <b>4</b>" in text and "Смотрели программу: <b>2</b> (50,0%)" in text
    assert "Нажали «Заказать»: <b>1</b> (50,0%)" in text and "Оставили заявку: <b>1</b> (100,0%)" in text
    assert "Заявок от открывших: 25,0%" in text and "меньше 100 человек" in text
    assert "• Баланс: 2 · 1 · 1" in text and "По неделям — 1" in text and "3 дн. — 1" in text
    assert "A/B" not in text  # the price test is off

    uz = text_of((await h.click(ADMIN, AdmCb(action="nut", extra="all.uz").pack()))[-1])
    assert "Открыли раздел: <b>1</b>" in uz and "Заявок пока нет" in uz

    await h.click(ADMIN, AdmCb(action="nutcsv", extra="7.").pack())
    doc = next(m for m in h.session.calls if isinstance(m, SendDocument))
    data = doc.document.data
    assert data.startswith("﻿".encode())  # Excel reads it as UTF-8
    lines = data.decode("utf-8-sig").splitlines()
    assert lines[0].startswith("id;created_at;name;phone") and len(lines) == 2
    assert ";'=HYPERLINK(1);+998901112233;balans;3;" in lines[1]  # a typed formula stays text


async def test_admin_home_has_the_section(h):
    out = await h.send(ADMIN, "/admin")
    buttons = [b.text for m in out for b in buttons_of(m)]
    assert "🥗 Питание: тест спроса" in buttons
