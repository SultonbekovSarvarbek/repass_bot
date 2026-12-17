"""«Питание»: programs and prices, the order, the funnel the admins read, CSV. Payment, freezes: test_nutrition_orders."""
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
            "address": "ул. Амира Темура, 15, кв. 4", "start_date": nutr.start_choices()[0].isoformat(),
            "delivery_time": "morning", "allergies": "орехи", "payment_pref": "payme"}
    body.update(over)
    return body


def admin_texts(h):
    return [text_of(m) for m in h.session.calls if getattr(m, "chat_id", None) == ADMIN]


# ------------------------------------------------------------------ prices
def test_price_with_the_discount_for_the_days():
    sport = nutr.PROGRAMS["sport"]
    assert nutr.price(sport, 3) == {"per_day": 200_000, "full": 600_000, "discount": 0, "total": 600_000, "saved": 0,
                                    "day_total": 200_000}
    assert nutr.price(sport, 7) == {"per_day": 200_000, "full": 1_400_000, "discount": 5, "total": 1_330_000,
                                    "saved": 70_000, "day_total": 190_000}
    assert nutr.price(sport, 14)["total"] == 2_520_000     # 2 800 000 − 10%
    b = nutr.price(sport, 7, "b")                           # the price test: 10% lower a day
    assert b["per_day"] == 180_000 and b["total"] == 1_197_000
    # exact sums, nothing rounded: «Офис» for 7 days is 875 000 − 5% = 831 250
    office = nutr.price(nutr.PROGRAMS["ofis"], 7)
    assert office["total"] == 831_250 and office["day_total"] == 118_750 and office["saved"] == 43_750
    assert [p.meals for p in nutr.PROGRAMS.values()] == [3, 4, 5, 5, 5, 5, 6]


# ------------------------------------------------------------------ the page
async def test_section_shows_programs_and_counts_the_visit(h, api):
    status, data = await api.call("GET", "/api/nutrition", USER)
    assert status == 200
    assert [p["code"] for p in data["programs"]] == ["ofis", "balans", "fitness", "sport", "muscle", "massa", "mass_pro"]
    assert [p["code"] for p in data["programs"] if not p["active"]] == ["muscle", "mass_pro"]  # shown, not sold
    assert data["programs"][0]["prices"]["14"]["total"] == 1_575_000  # 125 000 × 14 − 10%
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
    assert status == 201 and data["total"] == 1_330_000  # the page's numbers are ignored
    row, = await h.repo.nutrition_leads()
    assert (row["phone"], row["district"], row["price_per_day"], row["total"], row["source"], row["lang"]) == \
        ("+998901112233", "yunusabad", 200_000, 1_330_000, "app", "ru")
    note, = admin_texts(h)
    assert "Подписка на питание №1" in note and "+998901112233" in note and "Спорт" in note and "орехи" in note
    assert "Юнусабадский" in note and "Сразу — Payme" in note and "1\u00a0330\u00a0000" in note
    assert "Амира Темура" in note and "Ждёт оплаты" in note and row["status"] == nutr.UNPAID
    f = await h.repo.nutrition_funnel()
    assert f["steps"] == {nutr.E_LEAD: 1} and f["leads"] == 1 and f["leads_by_program"] == {"sport": 1}


async def test_request_fields_are_checked(h, api):
    for over, field in (({"program": "x"}, "program"), ({"days": 5}, "days"), ({"days": True}, "days"),
                        ({"name": "A"}, "name"), ({"phone": "12"}, "phone"), ({"district": "moscow"}, "district"),
                        ({"delivery_time": "night"}, "delivery_time"), ({"payment_pref": "weekly"}, "payment_pref"),
                        ({"address": "a"}, "location"), ({"address": "x" * (nutr.ADDRESS_MAX + 1)}, "address"),
                        ({"location": {"lat": 55.75, "lng": 37.61}}, "location"), ({"location": {"lat": "x"}}, "location"),
                        ({"start_date": "2020-01-01"}, "start_date"), ({"start_date": None}, "start_date"),
                        ({"allergies": "x" * (nutr.ALLERGIES_MAX + 1)}, "allergies")):
        status, data = await api.call("POST", "/api/nutrition/leads", USER, lead(**over))
        assert status == 400 and data["field"] == field, (over, data)
    assert await h.repo.nutrition_leads() == [] and admin_texts(h) == []


async def test_no_instalments_and_the_daily_limit(h, api):
    status, data = await api.call("POST", "/api/nutrition/leads", USER, lead(payment_pref="nasiya"))
    assert status == 400 and data["field"] == "payment_pref"  # Payme only: the instalments were taken away
    _, section = await api.call("GET", "/api/nutrition", USER)
    assert section["payments"] == ["payme"]
    for _ in range(nutr.LEADS_PER_DAY):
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
            seen[uid] = next(p for p in data["programs"] if p["code"] == "sport")["prices"]["7"]["per_day"]
        assert set(seen.values()) == {200_000, 180_000}  # 40 people: both groups are there
        _, again = await ab.call("GET", "/api/nutrition", 1)
        assert next(p for p in again["programs"] if p["code"] == "sport")["prices"]["7"]["per_day"] == seen[1]  # the same group every time
        cheap = next(uid for uid, v in seen.items() if v == 180_000)
        _, made = await ab.call("POST", "/api/nutrition/leads", cheap, lead())
        assert made["total"] == 1_197_000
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
    assert "Открыли раздел: <b>4</b> чел. · всего 4" in text and "Смотрели программу: <b>2</b> чел. (50,0%) · всего 2" in text
    assert "Нажали «Купить подписку»: <b>1</b> чел. (50,0%) · всего 1" in text and "Оформили подписку: <b>1</b> чел. (100,0%)" in text
    assert "Подписок от открывших: 25,0%" in text and "меньше 100 человек" in text and "Оплатили: <b>0</b>" in text
    assert "• Баланс: 2 · 1 · 1" in text and "Сразу — Payme — 1" in text and "3 дн. — 1" in text
    assert "A/B" not in text  # the price test is off

    uz = text_of((await h.click(ADMIN, AdmCb(action="nut", extra="all.uz").pack()))[-1])
    assert "Открыли раздел: <b>1</b> чел." in uz and "Подписок пока нет" in uz

    await h.click(ADMIN, AdmCb(action="nutcsv", extra="7.").pack())
    doc = next(m for m in h.session.calls if isinstance(m, SendDocument))
    data = doc.document.data
    assert data.startswith("﻿".encode())  # Excel reads it as UTF-8
    lines = data.decode("utf-8-sig").splitlines()
    assert lines[0].startswith("id;created_at;status;name;phone") and len(lines) == 2
    assert ";unpaid;'=HYPERLINK(1);+998901112233;balans;3;" in lines[1]  # a typed formula stays text


async def test_admin_home_has_the_section(h):
    out = await h.send(ADMIN, "/admin")
    buttons = [b.text for m in out for b in buttons_of(m)]
    assert "🥗 Питание: подписки" in buttons


async def test_admin_sees_who_came_and_how_many_times(h, api):
    """Each person: how many times they opened the section, looked at programs (which), pressed «Order», requests."""
    for _ in range(3):
        await api.call("GET", "/api/nutrition", 1)
    for code in ("sport", "massa", "sport"):
        await api.call("POST", "/api/nutrition/event", 1, {"event": "viewed", "program": code})
    await api.call("POST", "/api/nutrition/event", 1, {"event": "clicked", "program": "sport", "days": 7})
    await api.call("POST", "/api/nutrition/leads", 1, lead())
    await api.call("GET", "/api/nutrition", 2)
    await api.call("GET", "/api/nutrition", ADMIN)  # not counted

    funnel = await h.click(ADMIN, AdmCb(action="nut").pack())
    assert "Открыли раздел: <b>2</b> чел. · всего 4" in text_of(funnel[-1])
    assert "Смотрели программу: <b>1</b> чел. (50,0%) · всего 3" in text_of(funnel[-1])
    assert "👥 Кто заходил (2)" in [b.text for b in buttons_of(funnel[-1])]

    text = text_of((await h.click(ADMIN, AdmCb(action="nutppl", extra="7.").pack()))[-1])
    assert "— 2 чел." in text
    first, second = text.split("\n\n")[2:4]  # the latest first: user 2 came after user 1
    assert 'tg://user?id=2' in first and "🚪 1 · 👀 0 · 🛒 0 · ✅ 0" in first
    assert 'tg://user?id=1' in second and "@user1" in second
    assert "🚪 3 · 👀 3 (" in second and "Спорт" in second and "Масса" in second and "🛒 1 · ✅ 1" in second
    assert "id=900" not in text

    for uid in range(10, 22):  # more than a page
        await api.call("GET", "/api/nutrition", uid)
    page = (await h.click(ADMIN, AdmCb(action="nutppl", extra="7.").pack()))[-1]
    assert "— 14 чел." in text_of(page) and "1/2" in " ".join(b.text for b in buttons_of(page))
    page2 = text_of((await h.click(ADMIN, AdmCb(action="nutppl", page=1, extra="7.").pack()))[-1])
    assert page2.count("tg://user?id=") == 4 and "11. " in page2


async def test_statistics_page_is_for_admins_only(h, api):
    for uid in (1, 2):
        await api.call("GET", "/api/nutrition", uid)
    await api.call("POST", "/api/nutrition/event", 1, {"event": "viewed", "program": "sport"})
    await api.call("POST", "/api/nutrition/leads", 1, lead(payment_pref="payme", days=14))

    status, data = await api.call("GET", "/api/admin/nutrition", USER)
    assert status == 403
    _, boot = await api.call("GET", "/api/bootstrap", USER)
    assert boot["is_admin"] is False
    _, boot = await api.call("GET", "/api/bootstrap", ADMIN)
    assert boot["is_admin"] is True

    status, data = await api.call("GET", "/api/admin/nutrition?period=all", ADMIN)
    assert status == 200 and data["period"] == "all" and data["lang"] == ""
    assert [(s["people"], s["times"]) for s in data["steps"]] == [(2, 2), (1, 1), (0, 0), (1, 1), (0, 0)]
    assert data["leads_total"] == 1
    assert {p["code"]: (p["viewed"], p["leads"]) for p in data["programs"]}["sport"] == (1, 1)
    assert [p["n"] for p in data["payments"]] == [1] and [x["n"] for x in data["days"]] == [0, 0, 1]
    assert data["people"]["total"] == 2 and data["people"]["items"][0]["user_id"] == 1  # the latest first
    assert data["people"]["items"][0]["programs"] == ["sport"] and data["people"]["items"][0]["username"] == "user1"
    lead_row, = data["leads"]
    assert lead_row["phone"] == "+998901112233" and lead_row["allergies"] == "орехи"
    assert data["ab"] is False

    _, uz = await api.call("GET", "/api/admin/nutrition?period=bad&lang=uz", ADMIN)
    assert uz["period"] == "7" and uz["lang"] == "uz" and uz["steps"][0]["people"] == 0
    assert (await api.call("GET", "/api/admin/nutrition?offset=x", ADMIN))[0] == 400


async def test_program_photos_are_served(api):
    for code in {*(p.photo for p in nutr.PROGRAMS.values()), "cover", *(f"cards/{p.photo}" for p in nutr.PROGRAMS.values())}:
        res = await api.client.get(f"/food/{code}.jpg")  # images: no sign-in needed, like the clubs' logos
        assert res.status == 200 and res.content_type == "image/jpeg", code
        assert len(await res.read()) < 200_000  # small enough for a phone
