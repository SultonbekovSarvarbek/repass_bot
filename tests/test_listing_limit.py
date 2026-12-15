"""One listing at a time (LISTINGS_MAX=1): a seller with a listing on sale or on its way there places no other."""
from datetime import timedelta

import pytest

from repass.repo import LS, RepoError, today_local

from .harness import Harness, buttons_of
from .test_core import draft as core_draft
from .test_webapp import ADMIN, SELLER, Api, draft
from repass.i18n import I18n
from repass.webapp.server import create_webapp
from aiohttp.test_utils import TestClient, TestServer


@pytest.fixture
async def h(tmp_path):
    harness = await Harness(tmp_path / "limit.db").start()
    harness.repo.listings_max = 1
    for uid in (SELLER, ADMIN):
        await harness.repo.touch_user(uid, f"user{uid}", f"Name{uid}")
        await harness.repo.set_lang(uid, "ru")
    yield harness
    await harness.stop()


@pytest.fixture
async def api(h):
    app = create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"])
    async with TestClient(TestServer(app)) as client:
        yield Api(client, h.cfg.bot_token)


async def test_repo_allows_one_live_listing(h):
    repo = h.repo
    first = await repo.create_listing(SELLER, "ru", core_draft())
    with pytest.raises(RepoError) as e:  # in moderation
        await repo.create_listing(SELLER, "ru", core_draft())
    assert e.value.code == "limit"
    await repo.approve(first, ADMIN)
    with pytest.raises(RepoError):  # published
        await repo.create_listing(SELLER, "ru", core_draft())
    assert await repo.create_listing(2, "ru", core_draft())  # another seller is not held back
    await repo.withdraw_by_seller(first, SELLER)
    second = await repo.create_listing(SELLER, "ru", core_draft())  # taken off sale: room for a new one
    # the withdrawn one cannot go back on sale beside it
    with pytest.raises(RepoError) as e:
        await repo.update_listing_by_seller(first, SELLER, "ru", core_draft())
    assert e.value.code == "limit"
    await repo.update_listing_by_seller(second, SELLER, "ru", core_draft(price=1_900_000))  # the live one is edited freely
    await repo.approve(second, ADMIN)
    await repo.mark_sold(second, SELLER)
    await repo.update_listing_by_seller(first, SELLER, "ru", core_draft())  # sold: the old one may come back
    assert (await repo.get_listing(first))["status"] == LS.PENDING


async def test_unpaid_counts_and_a_run_out_membership_does_not(h):
    repo = h.repo
    lid = await repo.create_listing(SELLER, "ru", core_draft(), fee=30_000)
    assert (await repo.listing_limit_hit(SELLER))["id"] == lid  # waiting for its fee
    yesterday = (today_local() - timedelta(days=1)).isoformat()
    await repo.db.execute("UPDATE listings SET end_date=? WHERE id=?", (yesterday, lid))
    await repo.db.commit()
    assert await repo.listing_limit_hit(SELLER) is None  # its membership is over: nobody can buy it
    assert await repo.create_listing(SELLER, "ru", core_draft())


async def test_no_limit_when_off(h):
    h.repo.listings_max = 0
    for _ in range(3):
        await h.repo.create_listing(SELLER, "ru", core_draft())


async def test_bot_says_so_before_the_form(h):
    lid = await h.repo.create_listing(SELLER, "ru", core_draft())
    calls = await h.send(SELLER, "➕ Продать абонемент")
    text = h.texts_to(SELLER)
    assert "только одно объявление" in text and f"№{lid}" in text and "На модерации" in text
    button = buttons_of(calls[-1])[0]
    assert button.text == f"📂 Открыть объявление №{lid}" and button.callback_data == f"my:open:{lid}:0"
    assert "Выберите" not in text  # the form does not start
    await h.repo.withdraw_by_seller(lid, SELLER)
    calls = await h.send(SELLER, "➕ Продать абонемент")
    assert "только одно объявление" not in "\n".join(getattr(c, "text", "") or "" for c in calls)


async def test_mini_app_refuses_a_second_listing(h, api):
    status, data = await api.call("POST", "/api/listings", SELLER, draft())
    assert status == 201
    first = data["id"]
    status, my = await api.call("GET", "/api/my", SELLER)
    assert my["items"][0]["live"] is True
    status, boot = await api.call("GET", "/api/bootstrap", SELLER)
    assert boot["vars"]["listings_max"] == 1
    status, err = await api.call("POST", "/api/listings", SELLER, draft())
    assert status == 409 and err["error"] == "limit" if "error" in err else err["code"] == "limit"
    assert f"№{first}" in err["message"] and "только одно объявление" in err["message"]
    status, _ = await api.call("POST", f"/api/listings/{first}/withdraw", SELLER)
    assert status == 200
    status, my = await api.call("GET", "/api/my", SELLER)
    assert my["items"][0]["live"] is False
    status, data = await api.call("POST", "/api/listings", SELLER, draft())
    assert status == 201
    status, err = await api.call("PUT", f"/api/listings/{first}", SELLER, draft())  # the old one back beside it
    assert status == 409 and f"№{data['id']}" in err["message"]
