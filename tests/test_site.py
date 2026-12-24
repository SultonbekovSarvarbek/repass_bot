"""The landing page (repass.uz): the catalog and «Питание» read only, without a login; its links open the bot."""
import dataclasses
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from repass import partners
from repass.i18n import I18n
from repass.webapp.server import create_webapp

from .harness import Harness, buttons_of, texts
from .test_webapp import repo_draft

SELLER, BUYER, NEWCOMER, ADMIN = 1, 2, 3, 900
APP = "https://app.example.uz/"


@pytest.fixture
async def h(tmp_path):
    harness = Harness(tmp_path / "bot.db")
    harness.cfg = dataclasses.replace(harness.cfg, webapp_url=APP)
    await harness.start()
    yield harness
    await harness.stop()


@pytest.fixture
async def client(h):
    async with TestClient(TestServer(create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"]))) as c:
        yield c


async def listing(h, approve=True) -> int:
    for uid in (SELLER, ADMIN):
        await h.repo.touch_user(uid, f"user{uid}", f"Name{uid}")
    lid = await h.repo.create_listing(SELLER, "ru", {**repo_draft(), "city": "tashkent", "seller_name": "Алишер",
                                                     "description": "Звоните после 18:00"})
    if approve:
        await h.repo.approve(lid, ADMIN)
    return lid


def app_urls(calls) -> list[str]:
    return [b.web_app.url for m in calls for b in buttons_of(m) if getattr(b, "web_app", None)]


# ------------------------------------------------------------------ the public data
async def test_catalog_without_a_login_and_without_contacts(h, client):
    shown, waiting = await listing(h), await listing(h, approve=False)
    res = await client.get("/public/catalog")
    assert res.status == 200 and res.headers["Access-Control-Allow-Origin"] == "*"
    data = await res.json()
    assert [i["id"] for i in data["items"]] == [shown] and data["total"] == 1 and waiting != shown
    raw = json.dumps(data, ensure_ascii=False)
    for secret in ("Алишер", "+998901112233", "Звоните", "screenshot", "promo_code"):
        assert secret not in raw, secret
    assert (await client.get("/api/catalog")).status == 401  # the app's own list still wants a login


async def test_meal_programs_without_a_login(client):
    data = await (await client.get("/public/nutrition")).json()
    sport = next(p for p in data["programs"] if p["code"] == "sport")
    assert [p["code"] for p in data["programs"]] == ["ofis", "balans", "fitness", "sport", "massa"]  # on sale only
    assert sport["name"] == "Спорт" and sport["per_day"] == 235_000 and sport["protein"] == 144
    assert sport["prices"]["7"]["total"] == 1_562_750 and "trial" not in data


async def test_partner_kitchens_without_a_login(h, client):
    await partners.seed(h.repo)
    res = await client.get("/public/partners")
    assert res.status == 200 and res.headers["Access-Control-Allow-Origin"] == "*"
    data = await res.json()
    box = next(p for p in data["partners"] if p["name"] == "Fresh Box")
    assert box["logo"] == "/partners/freshbox/logo.jpg" and "chat" not in json.dumps(data)
    quotes = {q["days"]: q for q in box["programs"][0]["quotes"]}
    assert quotes[2]["total"] == 207_000 and quotes[10]["cashback"] == 50_000 and quotes[20]["gift_days"] == 1
    assert data["sales"] == [] and isinstance(data["sportfit"], bool)


# ------------------------------------------------------------------ the site's links into the bot
async def test_link_to_a_listing_opens_it(h):
    lid = await listing(h)
    await h.send(BUYER, "/start")
    await h.click(BUYER, "lang:ru")
    calls = await h.send(BUYER, f"/start l{lid}")
    assert "Объявление с сайта repass.uz" in texts(calls) and f"№{lid}" in texts(calls)
    assert app_urls(calls) == [f"{APP}?listing={lid}"]
    gone = await h.send(BUYER, "/start l999")
    assert "уже недоступно" in texts(gone)


async def test_a_newcomer_chooses_the_language_then_gets_the_link(h):
    lid = await listing(h)
    first = await h.send(NEWCOMER, f"/start l{lid}")
    assert "Выберите язык" in texts(first) and not app_urls(first)
    after = await h.click(NEWCOMER, "lang:uz")
    assert "repass.uz сайтидаги эълон" in texts(after) and f"{APP}?listing={lid}" in app_urls(after)


async def test_link_to_the_meal_programs(h):
    await h.send(BUYER, "/start")
    await h.click(BUYER, "lang:ru")
    assert app_urls(await h.send(BUYER, "/start food_sport")) == [f"{APP}?nprog=sport"]
    assert app_urls(await h.send(BUYER, "/start food")) == [f"{APP}?nutrition=1"]
    assert app_urls(await h.send(BUYER, "/start food_nope")) == [f"{APP}?nutrition=1"]
