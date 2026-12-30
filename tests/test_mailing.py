"""The three-day mailing: the TOP to sellers, an invitation to sell to the others, «Don't send»."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from repass import boost, partners
from repass.bot.callbacks import BoostCb
from repass.bot.context import Ctx
from repass.bot.mailing import announce_mailing, plural
from repass.bot.views import announce_views
from repass.i18n import I18n
from repass.money import fmt_money

from .harness import Harness, alerts, buttons_of, texts
from .test_webapp import repo_draft

SELLER, BUYER, ADMIN = 1, 2, 900
KITCHEN = [{"id": 1, "name": "Кухня", "active": True, "programs": [{"name": "Баланс"}]}]


@pytest.fixture
async def h(tmp_path):
    harness = await Harness(tmp_path / "mail.db").start()
    for uid in (SELLER, BUYER, ADMIN):
        await harness.repo.touch_user(uid, f"user{uid}", f"Name{uid}")
        await harness.repo.set_lang(uid, "ru")
    await days_pass(harness, 3)
    yield harness
    await harness.stop()


async def days_pass(h, days):
    """As if everyone came, or was last written to, so many days ago."""
    at = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    await h.repo.db.execute("UPDATE users SET created_at=?, mailed_at=CASE WHEN mailed_at IS NULL THEN NULL ELSE ? END", (at, at))


async def listing(h) -> int:
    lid = await h.repo.create_listing(SELLER, "ru", {**repo_draft(), "city": "tashkent", "seller_name": "Алишер"})
    await h.repo.approve(lid, ADMIN)
    return lid


def system(h, app=False) -> Ctx:
    return Ctx(h.repo, I18n(), replace(h.cfg, webapp_url="https://app.test/") if app else h.cfg, {"id": 0, "lang": "ru"})


async def mail(h, app=False):
    return await announce_mailing(h.dp["notifier"], system(h, app))


async def test_a_seller_is_offered_the_top_and_pays_from_the_message(h):
    lid = await listing(h)
    await h.repo.log_contact(lid, BUYER, "view")
    assert await mail(h) == (3, {SELLER, BUYER, ADMIN})
    said = h.to(SELLER)[-1]
    fast, start = (fmt_money(boost.ITEMS[c].price) for c in ("fast", "start"))
    assert "Хотите быстрее продать абонемент?" in said.text and "посмотрели <b>1 раз</b>. Чтобы его" in said.text
    assert f"<b>3 дня в ТОП: {start} сум</b>\n<b>7 дней в ТОП + 3 поднятия: {fast} сум</b> 🔥" in said.text
    assert "питание" not in said.text and f"№{lid}" not in said.text
    assert [(b.text, b.callback_data) for b in buttons_of(said)[:-1]] == [
        (f"🔥 7 дней ТОП · {fast} сум", BoostCb(a="buy", id=lid, item="fast").pack()),
        (f"🚀 3 дня ТОП · {start} сум", BoostCb(a="buy", id=lid, item="start").pack()),
        ("🔕 Не присылать", "ml:off")]
    assert fast in texts(await h.click(SELLER, h.button(SELLER, "7 дней")))
    order = await h.repo.boost_order(1)
    assert order["listing_id"] == lid and order["items"] == ["fast"]


async def test_the_others_are_invited_to_sell(h):
    await mail(h)
    said = h.to(BUYER)[-1]
    assert "Продайте его в Repass" in said.text and "ТОП" not in said.text
    assert [b.callback_data for b in buttons_of(said)[:-1]] == ["ml:sell", "ml:off"]
    assert texts(await h.click(BUYER, "ml:sell"))  # the chat's own form starts


async def test_food_only_with_a_kitchen_on_show_and_the_app(h):
    lid = await listing(h)
    await h.repo.set_setting(partners.KEY, KITCHEN)
    await mail(h, app=True)
    assert "заявку на питание" in h.to(SELLER)[-1].text and "выберите кухню" in h.to(BUYER)[-1].text
    assert [b.web_app.url for b in buttons_of(h.to(BUYER)[-1]) if b.web_app] == [
        "https://app.test/?sell=1", "https://app.test/?nutrition=1"]
    # in the TOP: the food only, no offer of what is already paid for
    order = await h.repo.create_boost(lid, SELLER, ["top7"])
    await h.repo.pay_boost(order["id"], "charge-1")
    await days_pass(h, 3)
    await mail(h, app=True)
    said = h.to(SELLER)[-1]
    assert "выберите кухню" in said.text and "ТОП" not in said.text and "Продайте" not in said.text
    # ... and with no kitchen there is nothing to write: the views notice is theirs again
    await h.repo.set_setting(partners.KEY, [])
    await days_pass(h, 3)
    before = len(h.to(SELLER))
    assert SELLER not in (await mail(h, app=True))[1] and len(h.to(SELLER)) == before


async def test_every_three_days_and_not_to_a_newcomer(h):
    assert (await mail(h))[0] == 3
    assert (await mail(h))[0] == 0
    await days_pass(h, 2)
    assert (await mail(h))[0] == 0
    await h.repo.touch_user(5, "new", "New")
    await days_pass(h, 3)
    await h.repo.touch_user(6, "newer", "Newer")
    assert (await mail(h))[0] == 4 and not h.to(6)


async def test_two_listings_the_plain_one_is_offered_by_its_number(h):
    top, plain = await listing(h), await listing(h)
    order = await h.repo.create_boost(top, SELLER, ["vip7"])
    await h.repo.pay_boost(order["id"], "charge-1")
    await mail(h)
    said = h.to(SELLER)[-1]
    assert f"№{plain}" in said.text and f"№{top}" not in said.text and "👀" not in said.text  # nobody looked: not said
    assert buttons_of(said)[0].callback_data == BoostCb(a="buy", id=plain, item="fast").pack()


async def test_dont_send_and_back(h, monkeypatch):
    lid = await listing(h)
    await h.repo.log_contact(lid, BUYER, "view")
    real = h.repo.views_due
    monkeypatch.setattr(h.repo, "views_due", lambda: real(datetime.now(timezone.utc) + timedelta(days=3, seconds=-2)))
    _, covered = await mail(h)
    assert await announce_views(h.dp["notifier"], system(h), skip=covered) == 0  # one message, not two
    assert "Больше не будем" in alerts(await h.click(SELLER, "ml:off"))[0]
    await days_pass(h, 3)
    before = len(h.to(SELLER))
    _, covered = await mail(h)
    assert len(h.to(SELLER)) == before and SELLER not in covered
    await h.repo.db.execute("UPDATE listings SET views_notified_at=NULL")
    assert await announce_views(h.dp["notifier"], system(h), skip=covered) == 1  # the plain notice is theirs again
    await h.click(SELLER, "ml:on")
    assert SELLER in (await mail(h))[1]


async def test_uzbek_and_plurals(h):
    await h.repo.set_lang(SELLER, "uz")
    await listing(h)
    await mail(h)
    assert "7 кун ТОПда + 3 марта кўтариш" in h.to(SELLER)[-1].text
    assert [plural(system(h), "mail.days", n) for n in (1, 3, 7, 11, 21, 30)] == [
        "1 день", "3 дня", "7 дней", "11 дней", "21 день", "30 дней"]


async def test_an_old_database_gets_the_columns(h):
    for column in ("mailed_at", "mailing_off"):
        await h.repo.db.execute(f"ALTER TABLE users DROP COLUMN {column}")
    await h.repo._migrate()
    assert len(await h.repo.mailing_users()) == 3
