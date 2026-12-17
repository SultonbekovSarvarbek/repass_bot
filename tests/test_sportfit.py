"""SportFit: the programs and their 14-day menu from the kitchen's file, «Подобрать питание для меня» (Mifflin–St Jeor,
the training counted once), the programs not on sale, the extras not sold yet, and the admins' prices and menu file."""
import copy
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from repass import nutrition as nutr
from repass import sportfit
from repass.i18n import I18n
from repass.sportfit_fit import Answers, FitError, bmr, need, recommend, training_kcal
from repass.webapp.server import create_webapp

from .harness import Harness
from .test_nutrition import lead
from .test_webapp import Api, init_data

USER, ADMIN = 1, 900


@pytest.fixture(autouse=True)
def fresh_catalogue():
    """Every test starts from the bundled menu and the default prices."""
    sportfit.apply({}, sportfit._read(sportfit.MENU_FILE))
    yield
    sportfit.apply({}, sportfit._read(sportfit.MENU_FILE))


@pytest.fixture
async def h(tmp_path):
    harness = Harness(tmp_path / "bot.db")
    await harness.start()
    yield harness
    await harness.stop()


@pytest.fixture
async def api(h):
    app = create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"])
    async with TestClient(TestServer(app)) as client:
        yield Api(client, h.cfg.bot_token)


def answers(**over):
    base = dict(sex="male", age=30, height=180, weight=80, goal="form", sport="gym", sessions="3-4", duration="60-90",
                daily="sedentary", restrictions=[], format="day")
    base.update(over)
    return base


# ------------------------------------------------------------------ the programs and the menu
def test_programs_come_from_the_menu_file():
    p = sportfit.PROGRAMS
    assert list(p) == ["ofis", "balans", "fitness", "sport", "muscle", "massa", "mass_pro"]
    assert (p["ofis"].kcal, p["ofis"].protein, p["ofis"].fat, p["ofis"].carbs, p["ofis"].fruit_g) == (1200, 70, 40, 147, 174)
    assert (p["balans"].kcal, p["balans"].protein, p["balans"].fruit_g) == (1800, 105, 184)
    assert (p["sport"].kcal, p["sport"].protein, p["sport"].fat, p["sport"].carbs, p["sport"].fruit_g) == (2500, 144, 80, 313, 261)
    assert (p["massa"].kcal, p["massa"].protein, p["massa"].fruit_g, p["massa"].meals) == (3200, 168, 309, 5)
    # «Фитнес»: «Баланс» with the second snack of «Спорт» — about 2 150 kcal
    assert (p["fitness"].kcal, p["fitness"].protein, p["fitness"].fat, p["fitness"].carbs, p["fitness"].meals) == (2150, 126, 66, 274, 5)
    assert not p["muscle"].active and not p["mass_pro"].active and p["muscle"].menu is None
    assert p["ofis"].workday and not any(x.workday for c, x in p.items() if c != "ofis")
    assert len(sportfit.MENU.data["recipes"]) == 70


def test_a_day_of_the_menu():
    m = sportfit.menu_view("sport", "ru")
    assert len(m["days"]) == 14 and not m["halal_verified"] and not m["allergens_verified"]
    d1 = m["days"][0]
    assert [d["slot"] for d in d1["dishes"]] == ["breakfast", "snack1", "lunch", "snack2", "dinner"]
    assert d1["meals"] == 5 and 2400 <= d1["kcal"] <= 2600 and d1["fiber"] > 0 and d1["fruit_g"] > 0
    lunch = next(d for d in d1["dishes"] if d["slot"] == "lunch")
    assert lunch["name"].startswith("Плов с курицей") and lunch["weight"] > 0 and lunch["kcal"] > 0
    assert any(i["name"] == "Куриная грудка" for i in lunch["ingredients"])
    uz = sportfit.menu_view("sport", "uz")["days"][0]["dishes"]
    assert next(d for d in uz if d["slot"] == "lunch")["name"].startswith("Товуқ ва нўхатли палов")
    assert sportfit.menu_view("muscle", "ru") is None  # no approved menu
    # «Фитнес»: «Баланс»'s four meals and the extra snack
    fit = sportfit.menu_view("fitness", "ru")["days"][0]
    assert fit["meals"] == 5 and 2100 <= fit["kcal"] <= 2200


def test_every_dish_has_its_own_picture():
    assert sportfit.photos() == set(sportfit.MENU.data["recipes"])  # by recipe id: never another dish's
    d1 = sportfit.menu_view("sport", "ru")["days"][0]
    assert all(d["photo"] for d in d1["dishes"])
    breakfast = d1["dishes"][0]
    assert breakfast["id"] == "D01_breakfast" and breakfast["protein1"] == 24.6
    # the same recipe in another program: the same picture, its own portion's figures
    office = sportfit.menu_view("ofis", "ru")["days"][0]["dishes"][0]
    assert office["id"] == "D01_breakfast" and office["kcal"] < breakfast["kcal"]
    # the day's totals are the kitchen's, not the sum of the rounded dishes
    raw = next(p for p in sportfit.MENU.data["plans"] if p["id"] == "sport")["days"][0]["estimated"]
    assert (d1["kcal"], d1["protein"]) == (round(raw["kcal"]), round(raw["protein_g"])) == (2498, 144)


async def test_dish_pictures_are_served(api):
    res = await api.client.get("/food/sportfit/D01_lunch.webp")
    assert res.status == 200 and res.content_type == "image/webp" and len(await res.read()) < 120_000


def test_allergen_days():
    assert sportfit.days_with("sport", "fish") > 0
    assert 0 < sportfit.days_with("ofis", "nuts") <= 14
    assert sportfit.days_with("muscle", "fish") == 0


def test_extras_are_not_sold_until_approved():
    sport = sportfit.PROGRAMS["sport"]
    assert sportfit.extras_on_sale() == []
    day = sportfit.with_extras(sport, ["chicken", "fruit_box"], 7)
    assert day["kcal"] == sport.kcal and day["extras_total"] == 0
    approved = {**sportfit.EXTRAS[0], "kcal": 165, "protein": 31, "fat": 4, "carbs": 0, "price": 15_000, "active": True}
    old = sportfit.EXTRAS
    sportfit.EXTRAS = (approved, *old[1:])
    try:
        day = sportfit.with_extras(sport, ["chicken"], 7)
        assert day["kcal"] == sport.kcal + 165 and day["protein"] == sport.protein + 31 and day["extras_total"] == 105_000
    finally:
        sportfit.EXTRAS = old


# ------------------------------------------------------------------ the questionnaire
def test_need_is_mifflin_st_jeor_and_the_training_counted_once():
    a = Answers.parse(answers())
    assert bmr(a) == 10 * 80 + 6.25 * 180 - 5 * 30 + 5
    assert training_kcal(a) == pytest.approx((5.0 - 1) * 80 * 1.25 * 3.5 / 7)
    n = need(a)
    assert n["kcal"] == 2340 and n["protein"] == 128  # 1.6 g a kg, training
    # no sport: the sessions and their length do not count, whatever they say
    still = Answers.parse(answers(sport="none", sessions="5-6", duration="gt90"))
    assert training_kcal(still) == 0 and need(still)["tdee"] == round(bmr(still) * 1.2)
    # the job's activity alone changes the base, not the training
    assert need(Answers.parse(answers(daily="heavy")))["kcal"] > n["kcal"]


def test_recommendation():
    r = recommend(Answers.parse(answers()))
    assert r["status"] == "ok" and r["program"]["code"] == "sport" and r["kcal_match"] == 93 and r["protein_match"] == 112
    # «Офис» is never a whole day's food…
    small = recommend(Answers.parse(answers(sex="female", age=28, height=165, weight=60, goal="lose", sport="none", daily="sedentary")))
    assert small["status"] == "none" and small["program"] is None
    # …only when the person asks for the working day
    work = recommend(Answers.parse(answers(format="workday")))
    assert work["status"] == "ok" and work["program"]["code"] == "ofis" and work["day_share"] == 51 and work["kcal_match"] is None
    big = recommend(Answers.parse(answers(weight=95, height=185, age=25, goal="gain", sport="bodybuilding", sessions="5-6", daily="moderate")))
    assert big["program"]["code"] == "massa"
    # nothing near on sale, but a program being made is: said so
    mid = recommend(Answers.parse(answers(weight=88, height=183, goal="gain", sessions="5-6", daily="moderate")))
    assert mid["status"] in ("ok", "none")
    if mid["status"] == "none":
        assert "muscle" in mid["soon"]


def test_no_automatic_choice_for_a_minor_a_medical_case_or_restrictions():
    assert recommend(Answers.parse(answers(age=16)))["status"] == "minor"
    assert recommend(Answers.parse(answers(restrictions=["medical"])))["status"] == "medical"
    r = recommend(Answers.parse(answers(restrictions=["fish", "nuts"])))
    assert r["status"] == "restrictions" and r["program"]["code"] == "sport" and set(r["restrictions"]) == {"fish", "nuts"}
    with pytest.raises(FitError) as e:
        Answers.parse(answers(height=300))
    assert e.value.field == "height"


async def test_fit_endpoint_stores_nothing(h, api):
    status, data = await api.call("POST", "/api/nutrition/fit", USER, answers())
    assert status == 200 and data["program"]["code"] == "sport" and data["need"]["kcal"] == 2340
    status, data = await api.call("POST", "/api/nutrition/fit", USER, answers(goal="fly"))
    assert status == 400 and data["field"] == "goal"
    tables = [r["name"] for r in await h.repo.db.execute_fetchall("SELECT name FROM sqlite_master WHERE type='table'")]
    for t in tables:
        rows = await h.repo.db.execute_fetchall(f"SELECT * FROM {t}")  # noqa: S608
        assert not any("bodybuilding" in str(tuple(r)) or "2340" in str(tuple(r)) for r in rows), t


# ------------------------------------------------------------------ the page
async def test_menu_endpoint_and_programs_not_on_sale(h, api):
    status, data = await api.call("GET", "/api/nutrition/menu/fitness", USER)
    assert status == 200 and len(data["days"]) == 14 and data["groups"]["nuts"] == ["грецкий орех", "миндаль"]
    assert (await api.call("GET", "/api/nutrition/menu/muscle", USER))[0] == 404
    status, data = await api.call("POST", "/api/nutrition/leads", USER, lead(program="muscle"))
    assert status == 409 and data["error"] == "not_on_sale"
    status, made = await api.call("POST", "/api/nutrition/leads", USER, lead(program="fitness", days=7))
    assert status == 201 and made["total"] == 1_163_750  # 175 000 × 7 − 5%, exact


# ------------------------------------------------------------------ the admins
async def test_admin_sets_a_price_and_on_sale(h, api):
    assert ADMIN in h.cfg.admin_ids
    assert (await api.call("GET", "/api/admin/sportfit", USER))[0] == 403
    assert (await api.call("POST", "/api/admin/sportfit", USER, {"prices": {"sport": 1}}))[0] == 403
    status, data = await api.call("POST", "/api/admin/sportfit", ADMIN, {"prices": {"sport": 210_050}})
    assert status == 400 and data["field"] == "sport"  # not a multiple of 100
    status, data = await api.call("POST", "/api/admin/sportfit", ADMIN, {"active": {"muscle": True}})
    assert status == 409 and data["error"] == "no_menu"
    status, data = await api.call("POST", "/api/admin/sportfit", ADMIN, {"prices": {"sport": 210_000}, "active": {"fitness": False}})
    assert status == 200 and next(p for p in data["programs"] if p["code"] == "sport")["price"] == 210_000
    assert nutr.PROGRAMS["sport"].price_per_day == 210_000 and not nutr.PROGRAMS["fitness"].active
    _, made = await api.call("POST", "/api/nutrition/leads", USER, lead(days=7))
    assert made["total"] == 1_396_500  # the new price, at once
    # kept: the next start lays it over the defaults again
    sportfit.apply({}, sportfit._read(sportfit.MENU_FILE))
    await sportfit.load(h.repo)
    assert nutr.PROGRAMS["sport"].price_per_day == 210_000 and not nutr.PROGRAMS["fitness"].active


async def test_admin_uploads_a_menu(h, api):
    menu = copy.deepcopy(sportfit.MENU.data)
    menu["recipes"]["D01_lunch"]["name"] = "Плов по-новому"
    raw = json.dumps(menu, ensure_ascii=False).encode()
    assert len(raw) > 64 * 1024  # bigger than the page's other requests may be
    auth = {"Authorization": "tma " + init_data(api.token, ADMIN), "Content-Type": "application/json"}
    res = await api.client.post("/api/admin/sportfit/menu", data=raw, headers=auth)
    assert res.status == 200, await res.text()
    assert sportfit.menu_view("sport", "ru")["days"][0]["dishes"][2]["name"] == "Плов по-новому"
    broken = copy.deepcopy(menu)
    del broken["ingredients"]["hen"]
    res = await api.client.post("/api/admin/sportfit/menu", data=json.dumps(broken).encode(), headers=auth)
    assert res.status == 400 and "hen" in (await res.json())["message"]
    res = await api.client.post("/api/admin/sportfit/menu", data=raw, headers={**auth, "Authorization": "tma " + init_data(api.token, USER)})
    assert res.status == 403
    res = await api.client.delete("/api/admin/sportfit/menu", headers=auth)
    assert res.status == 200 and sportfit.menu_view("sport", "ru")["days"][0]["dishes"][2]["name"].startswith("Плов с курицей")
