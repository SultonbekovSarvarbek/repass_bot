"""Every three days a seller hears how many times buyers opened the listing in those days."""
from datetime import datetime, timedelta, timezone

import pytest

from repass.bot.context import Ctx
from repass.bot.views import announce_views, times
from repass.i18n import I18n

from .harness import Harness, buttons_of
from .test_webapp import repo_draft

SELLER, BUYER, OTHER, ADMIN = 1, 2, 3, 900


@pytest.fixture
async def h(tmp_path):
    harness = await Harness(tmp_path / "views.db").start()
    for uid in (SELLER, BUYER, OTHER, ADMIN):
        await harness.repo.touch_user(uid, f"user{uid}", f"Name{uid}")
        await harness.repo.set_lang(uid, "ru")
    yield harness
    await harness.stop()


async def listing(h) -> int:
    lid = await h.repo.create_listing(SELLER, "ru", {**repo_draft(), "city": "tashkent", "seller_name": "Алишер"})
    await h.repo.approve(lid, ADMIN)
    return lid


def system(h) -> Ctx:
    return Ctx(h.repo, I18n(), h.cfg, {"id": 0, "lang": "ru"})


async def test_russian_times(h):
    ctx = system(h)
    assert [times(ctx, n) for n in (1, 2, 4, 5, 11, 12, 21, 22, 104)] == [
        "1 раз", "2 раза", "4 раза", "5 раз", "11 раз", "12 раз", "21 раз", "22 раза", "104 раза"]


async def test_seller_hears_every_three_days(h):
    repo = h.repo
    lid = await listing(h)
    now = datetime.now(timezone.utc) - timedelta(seconds=2)
    assert await repo.log_contact(lid, BUYER, "view") and await repo.log_contact(lid, OTHER, "view")
    await repo.log_contact(lid, BUYER, "view")       # the same buyer again within minutes: not a new view
    await repo.log_contact(lid, SELLER, "view")      # the seller's own look is not counted
    await repo.log_contact(lid, BUYER, "call")       # not a view

    assert await repo.views_due(now + timedelta(days=2)) == []          # published two days ago: too early
    due = await repo.views_due(now + timedelta(days=3))
    assert [(d["id"], d["views"]) for d in due] == [(lid, 2)]
    assert await repo.views_due(now + timedelta(days=4)) == []          # told a day ago
    # three more days with nobody looking: nothing to say, and the next count starts from here
    assert await repo.views_due(now + timedelta(days=6)) == []
    assert await repo.views_due(now + timedelta(days=6, hours=1)) == []

    await repo.mark_sold(lid, SELLER)                                   # sold: no more notices
    await repo.db.execute("UPDATE contact_events SET created_at=?",
                          ((now + timedelta(days=8)).isoformat(timespec="seconds"),))
    assert await repo.views_due(now + timedelta(days=9)) == []


async def test_the_message(h, monkeypatch):
    lid = await listing(h)
    for uid in (BUYER, OTHER):
        await h.repo.log_contact(lid, uid, "view")
    real = h.repo.views_due
    monkeypatch.setattr(h.repo, "views_due", lambda: real(datetime.now(timezone.utc) + timedelta(days=3, seconds=-2)))
    assert await announce_views(h.dp["notifier"], system(h)) == 1
    said = h.to(SELLER)[-1]
    assert "Ваш абонемент посмотрели <b>2 раза</b> за последние 3 дня" in said.text and f"№{lid}" in said.text
    assert [(b.text, b.callback_data) for b in buttons_of(said)[:-1]] == [("📂 Открыть объявление", f"my:open:{lid}:0")]
    assert not h.to(BUYER) and not h.to(OTHER)
    assert await announce_views(h.dp["notifier"], system(h)) == 0       # not twice
