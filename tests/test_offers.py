"""«Offer my price»: a buyer names a price, the seller agrees, says no or names another one; every answer
reaches the other side in the chat (with the buttons) and in the Mini App. Everything else is as it was:
the seller's contacts are on the listing and the two finish the deal themselves."""
import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from aiohttp.test_utils import TestClient, TestServer

from repass.bot.context import Ctx
from repass.bot.offers import announce_reminders, announce_swept
from repass.i18n import I18n
from repass.repo import LS, OS, TZ, Repo, RepoError, today_local
from repass.webapp.server import create_webapp

from .harness import Harness, alerts, buttons_of, texts
from .test_webapp import Api, repo_draft

SELLER, BUYER, OTHER, ADMIN = 1, 2, 3, 900
PRICE = 2_000_000


@pytest.fixture
async def h(tmp_path):
    harness = await Harness(tmp_path / "offers.db").start()
    for uid in (SELLER, BUYER, OTHER, ADMIN):
        await harness.repo.touch_user(uid, f"user{uid}", f"Name{uid}")
        await harness.repo.set_lang(uid, "ru")
    yield harness
    await harness.stop()


@pytest.fixture
async def api(h):
    app = create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"])
    async with TestClient(TestServer(app)) as client:
        yield Api(client, h.cfg.bot_token)


async def listing(h, price=PRICE) -> int:
    lid = await h.repo.create_listing(SELLER, "ru", {**repo_draft(), "city": "tashkent", "price": price,
                                                     "seller_name": "Алишер"})
    await h.repo.approve(lid, ADMIN)
    return lid


def has(calls, text) -> bool:
    return any(text in b.text for c in calls for b in buttons_of(c))


# ------------------------------------------------------------------ the rules
async def test_offer_counter_accept(h):
    repo = h.repo
    lid = await listing(h)
    offer = await repo.make_offer(lid, BUYER, 1_500_000)
    assert (offer["status"], offer["turn"], offer["price"]) == (OS.OPEN, "seller", 1_500_000)
    assert await repo.offers_waiting(SELLER) == 1 and await repo.offers_waiting(BUYER) == 0

    for bad in (lambda: repo.make_offer(lid, BUYER, 1_600_000),        # one open offer per buyer per listing
                lambda: repo.make_offer(lid, SELLER, 1_500_000),       # not on one's own listing
                lambda: repo.make_offer(lid, OTHER, PRICE + 1),        # never above the asking price
                lambda: repo.accept_offer(offer["id"], BUYER),         # the seller answers now
                lambda: repo.counter_offer(offer["id"], BUYER, 1_600_000),
                lambda: repo.counter_offer(offer["id"], SELLER, PRICE + 1),  # never above the asking price
                lambda: repo.accept_offer(offer["id"], OTHER)):        # other people's offers do not exist
        with pytest.raises(RepoError):
            await bad()

    offer = await repo.counter_offer(offer["id"], SELLER, 1_800_000)
    assert (offer["status"], offer["turn"], offer["price"]) == (OS.OPEN, "buyer", 1_800_000)
    assert await repo.offers_waiting(BUYER) == 1 and await repo.offers_waiting(SELLER) == 0
    offer = await repo.accept_offer(offer["id"], BUYER)
    assert offer["status"] == OS.AGREED and offer["price"] == 1_800_000 and await repo.offers_waiting(BUYER) == 0
    # nothing else changes: the listing stays on sale at its price, the two finish the deal themselves
    after = await repo.get_listing(lid)
    assert after["status"] == LS.APPROVED and after["price"] == PRICE and repo.is_available(after)
    with pytest.raises(RepoError):  # answered: the old buttons do nothing
        await repo.decline_offer(offer["id"], SELLER)
    assert (await repo.make_offer(lid, BUYER, 1_700_000))["status"] == OS.OPEN  # a new one may follow


async def test_decline_withdraw_and_same_price(h):
    repo = h.repo
    lid = await listing(h)
    offer = await repo.make_offer(lid, BUYER, 1_500_000)
    declined = await repo.decline_offer(offer["id"], SELLER)
    assert declined["status"] == OS.DECLINED and declined["closed_by"] == SELLER
    offer = await repo.make_offer(lid, BUYER, 1_600_000)
    assert (await repo.decline_offer(offer["id"], BUYER))["status"] == OS.DECLINED  # the buyer takes it back
    offer = await repo.make_offer(lid, BUYER, 1_700_000)
    assert (await repo.counter_offer(offer["id"], SELLER, 1_700_000))["status"] == OS.AGREED  # the same price: agreed


async def test_stale_offers_are_closed_and_both_hear(h):
    repo = h.repo
    gone_listing = await listing(h)
    gone = await repo.make_offer(gone_listing, BUYER, 1_500_000)
    old = await repo.make_offer(await listing(h), BUYER, 1_500_000)
    await repo.withdraw_by_seller(gone_listing, SELLER)
    ctx = Ctx(repo, I18n(), h.cfg, {"id": 0, "lang": "ru"})
    assert await announce_swept(h.dp["notifier"], ctx) == 1  # the listing is no longer on sale
    assert (await repo.get_offer(gone["id"]))["status"] == OS.CLOSED
    assert "Предложение цены закрыто" in h.to(BUYER)[-1].text and "Предложение цены закрыто" in h.to(SELLER)[-1].text
    later = datetime.now(timezone.utc) + timedelta(hours=Repo.OFFER_ANSWER_HOURS + 1)
    assert [o["id"] for o in await repo.sweep_offers(later)] == [old["id"]]  # nobody answered in time


def at(day, hour, minute=0):
    return datetime(2026, 3, day, hour, minute, tzinfo=TZ)


async def since(h, offer_id, moment):
    await h.repo.db.execute("UPDATE offers SET updated_at=? WHERE id=?",
                            (moment.astimezone(timezone.utc).isoformat(timespec="seconds"), offer_id))


@pytest.mark.parametrize("made,first,last", [
    (at(2, 14), at(2, 17), at(3, 10)),    # by day: after 3 hours and 4 hours before the end
    (at(2, 23), at(3, 9), at(3, 19)),     # made at night: the first one in the morning
    (at(2, 8), at(2, 11), at(2, 21)),     # it ends at 8 in the morning: the last one the evening before
    (at(2, 2), at(2, 9), at(2, 21)),
])
async def test_the_one_who_answers_is_reminded_twice_and_not_at_night(h, made, first, last):
    offer = await h.repo.make_offer(await listing(h), BUYER, 1_500_000)
    await since(h, offer["id"], made)
    sent, moment = [], made
    while moment < made + timedelta(hours=24):
        sent += [moment for _ in await h.repo.offers_to_remind(moment)]
        moment += timedelta(minutes=15)
    assert sent == [first, last]


async def test_a_reminder_has_the_buttons_and_is_one_a_person(h):
    lid, now = await listing(h), datetime.now(timezone.utc)
    low = await h.repo.make_offer(lid, BUYER, 1_500_000)
    top = await h.repo.make_offer(lid, OTHER, 1_700_000)
    for o in (low, top):
        await since(h, o["id"], now - timedelta(hours=4))
    ctx = Ctx(h.repo, I18n(), h.cfg, {"id": 0, "lang": "ru"})
    h.repo.QUIET_FROM, h.repo.QUIET_TO = 24, 0  # whatever the hour the tests run at
    before = len(h.to(SELLER)), len(h.to(ADMIN))
    assert await announce_reminders(h.dp["notifier"], ctx) == 1
    last = h.to(SELLER)[-1]
    assert "Покупатель ждёт вашего ответа" in last.text and "1 700 000" in last.text.replace("\xa0", " ")
    assert "Ещё ждут вашего ответа: 1" in last.text and has([last], "Согласиться на") and has([last], "Отказать")
    assert (len(h.to(SELLER)), len(h.to(ADMIN))) == (before[0] + 1, before[1])
    assert await announce_reminders(h.dp["notifier"], ctx) == 0

    # an answer starts the other side's clock anew
    await h.repo.counter_offer(top["id"], SELLER, 1_900_000)
    assert (await h.repo.get_offer(top["id"]))["reminders"] == 0
    await since(h, top["id"], now - timedelta(hours=4))
    await announce_reminders(h.dp["notifier"], ctx)
    assert "Продавец ждёт вашего ответа" in h.to(OTHER)[-1].text


async def test_offers_wait_while_the_listing_is_checked_again(h):
    repo, lid, now = h.repo, await listing(h), datetime.now(timezone.utc)
    offer = await repo.make_offer(lid, BUYER, 1_500_000)
    await repo.db.execute("UPDATE listings SET status=? WHERE id=?", (LS.PENDING, lid))
    assert await repo.sweep_offers(now + timedelta(hours=1)) == []
    assert await repo.sweep_offers(now + timedelta(hours=40)) == []  # over a day in moderation
    with pytest.raises(RepoError, match="reviewing"):
        await repo.accept_offer(offer["id"], SELLER)
    await repo.approve(lid, ADMIN)
    assert await repo.sweep_offers(now + timedelta(hours=41)) == []  # 1 hour of the 24 is used
    assert await repo.sweep_offers(now + timedelta(hours=63)) == []
    assert [o["close_reason"] for o in await repo.sweep_offers(now + timedelta(hours=65))] == ["timeout"]

    # the price went below the offered one meanwhile: nobody pays above the listing
    other = await repo.make_offer(lid, BUYER, 1_500_000)
    await repo.db.execute("UPDATE listings SET price=1200000 WHERE id=?", (lid,))
    with pytest.raises(RepoError, match="bad_price"):
        await repo.accept_offer(other["id"], SELLER)
    assert [o["close_reason"] for o in await repo.sweep_offers()] == ["gone"]


async def test_everyone_hears_who_did_not_answer(h):
    lid = await listing(h)
    ctx = Ctx(h.repo, I18n(), h.cfg, {"id": 0, "lang": "ru"})
    ago = datetime.now(timezone.utc) - timedelta(hours=25)
    silent = await h.repo.make_offer(lid, BUYER, 1_500_000)
    await since(h, silent["id"], ago)
    await announce_swept(h.dp["notifier"], ctx)
    assert "Продавец не ответил" in h.to(BUYER)[-1].text and "998901112233" in re.sub(r"\D", "", h.to(BUYER)[-1].text)
    assert has([h.to(BUYER)[-1]], "Предложить другую цену") and "Вы не ответили" in h.to(SELLER)[-1].text
    assert "Продавец не ответил" in h.to(ADMIN)[-1].text

    offer = await h.repo.make_offer(lid, OTHER, 1_500_000)
    await h.repo.counter_offer(offer["id"], SELLER, 1_800_000)
    await since(h, offer["id"], ago)
    await announce_swept(h.dp["notifier"], ctx)
    assert "Вы не ответили на цену продавца" in h.to(OTHER)[-1].text and "Телефон" not in h.to(OTHER)[-1].text
    assert "Покупатель не ответил" in h.to(SELLER)[-1].text and "Покупатель не ответил" in h.to(ADMIN)[-1].text

    await h.repo.make_offer(lid, BUYER, 1_500_000)
    await h.repo.withdraw_by_seller(lid, SELLER)
    await announce_swept(h.dp["notifier"], ctx)
    assert "больше не продаётся" in h.to(BUYER)[-1].text and "Объявление снято" in h.to(ADMIN)[-1].text


# ------------------------------------------------------------------ the bot
async def test_bargain_in_the_chat(h):
    lid = await listing(h)
    card = await h.click(BUYER, f"card:{lid}:0:")
    # as before: the seller's contacts are on the card; new: «Offer my price»
    assert "Продавец: <b>Алишер</b>" in texts(card) and "+998901112233" in texts(card)
    assert has(card, "Предложить свою цену") and has(card, "Написать продавцу в Telegram")
    assert not has(await h.click(SELLER, f"card:{lid}:0:"), "Предложить свою цену")  # not on one's own listing
    assert alerts(await h.click(SELLER, f"of:bid:{lid}")) == ["Это ваше объявление."]

    # the buyer offers a price: the seller gets a message with the buttons to answer
    assert "Напишите цену" in texts(await h.click(BUYER, f"of:bid:{lid}"))
    assert "Укажите цену цифрами" in texts(await h.send(BUYER, "дёшево"))          # not a price: asked again
    assert "не выше цены в объявлении" in texts(await h.send(BUYER, "2 500 000"))   # above the asking price: asked again
    sent = await h.send(BUYER, "1 500 000")
    assert "Предложение отправлено продавцу" in texts(sent) and has(sent, "Отозвать предложение")
    # each side sees how to reach the other from the first price on: the buyer the listing's contacts ...
    assert "Продавец: <b>Алишер</b>" in texts(sent) and has(sent, "Написать продавцу в Telegram")
    to_seller = h.to(SELLER)[-1]
    assert "Покупатель предложил свою цену" in to_seller.text and "<b>1\xa0500\xa0000 сум</b>" in to_seller.text
    assert "Объявление №1 · 1Fit · Ташкент" in to_seller.text and "Цена в объявлении: 2\xa0000\xa0000 сум" in to_seller.text
    assert [b.text for b in buttons_of(to_seller)] == [
        "✅ Согласиться на 1\xa0500\xa0000 сум", "💬 Предложить свою цену", "❌ Отказать", "✈️ Написать покупателю в Telegram",
        "🚀 Поднять в ТОП", "🍏 Скачать в App Store"]
    # ... and the seller the buyer's Telegram: no phone, the buyer gave none
    assert f'🛒 Покупатель: <a href="tg://user?id={BUYER}">Name{BUYER}</a> @user{BUYER}' in to_seller.text
    assert buttons_of(to_seller)[-3].url == f"https://t.me/user{BUYER}"
    # a buyer is bargaining: the seller is told TOP brings more of them, with the button to the packs
    assert "Хотите больше покупателей?" in to_seller.text
    assert buttons_of(to_seller)[-2].callback_data == f"bs:menu:{lid}:"
    assert buttons_of(to_seller)[-1].url == h.cfg.app_store_url and has(sent, "App Store")  # both are offered the iPhone app
    # the admins hear of every step: who offered what, with both people to write to
    note = h.to(ADMIN)[-1]
    assert "Покупатель предложил цену" in note.text and "Предложенная цена: <b>1\xa0500\xa0000 сум</b>" in note.text
    assert "Объявление №1 · 1Fit · Ташкент" in note.text and "Цена в объявлении: 2\xa0000\xa0000 сум" in note.text
    assert f'🛒 Покупатель: <a href="tg://user?id={BUYER}">Name{BUYER}</a> @user{BUYER}' in note.text
    assert f'👤 Продавец: <a href="tg://user?id={SELLER}">Алишер</a> @user{SELLER} · +998901112233' in note.text
    assert [b.callback_data for b in buttons_of(note)[:-1]] == ["ad:open:1:0:"]
    assert alerts(await h.click(BUYER, "of:acc:1")) == ["Сейчас ждём ответа другой стороны."]
    assert alerts(await h.click(OTHER, "of:acc:1")) == ["Предложение не найдено."]
    assert has(await h.click(BUYER, f"card:{lid}:0:"), "Моё предложение цены")  # the card now leads to it
    assert has(await h.click(SELLER, "my:open:1:0"), "Предложения цены (1)")

    # the seller names another price, right in the chat: it goes back to the buyer with the same buttons
    assert "Сейчас предложено 1\xa0500\xa0000 сум" in texts(await h.click(SELLER, "of:cnt:1"))
    assert "Ваша цена отправлена покупателю" in texts(await h.send(SELLER, "1800000"))
    to_buyer = h.to(BUYER)[-1]
    assert "Продавец предложил свою цену" in to_buyer.text and "<b>1\xa0800\xa0000 сум</b>" in to_buyer.text
    assert [b.text for b in buttons_of(to_buyer)][0] == "✅ Согласиться на 1\xa0800\xa0000 сум"
    assert "Продавец назвал свою цену" in h.to(ADMIN)[-1].text and "1\xa0800\xa0000 сум" in h.to(ADMIN)[-1].text

    # the buyer agrees: the seller hears; the buyer sees the seller's contacts to finish the deal
    done = await h.click(BUYER, "of:acc:1")
    assert "Согласованная цена: <b>1\xa0800\xa0000 сум</b>" in texts(done) and "Продавец: <b>Алишер</b>" in texts(done)
    assert has(done, "Написать продавцу в Telegram") and not has(done, "Согласиться")
    # both sides are told to make a safe deal through the operator, and get a button to write to them
    assert "безопасную сделку через администратора Repass @s_sarvar" in texts(done) and has(done, "Поддержка Repass")
    to_seller = h.to(SELLER)[-1]
    assert "Покупатель согласился на вашу цену" in to_seller.text and "безопасную сделку через администратора Repass @s_sarvar" in to_seller.text
    # the seller still reads who the buyer is, so either of them may write first
    assert f'🛒 Покупатель: <a href="tg://user?id={BUYER}">Name{BUYER}</a> @user{BUYER}' in to_seller.text
    # the buyer, the operator, the official group and the iPhone app
    assert [b.url for b in buttons_of(to_seller)] == [f"https://t.me/user{BUYER}", "https://t.me/s_sarvar", "https://t.me/repass_group",
                                                     h.cfg.app_store_url]
    note = h.to(ADMIN)[-1].text
    assert "Покупатель согласился на цену продавца" in note and "Согласованная цена: <b>1\xa0800\xa0000 сум</b>" in note
    assert len(h.to(ADMIN)) == 3  # one message a step
    assert alerts(await h.click(SELLER, "of:dec:1")) == ["На это предложение уже ответили — откройте его заново."]
    mine = await h.send(BUYER, "/offers")
    assert "Мои предложения цены" in texts(mine) and has(mine, "🤝 Договорились")
    # the listing is where it was: in the catalog, at its own price
    assert "Найдено: 1" in texts(await h.send(OTHER, "🏋️ Все абонементы"))


async def test_who_has_the_iphone_app_is_not_offered_it(h):
    lid = await listing(h)
    token = await h.repo.app_session_new(SELLER, "ru")
    await h.click(BUYER, f"of:bid:{lid}")
    assert has(await h.send(BUYER, "1 000 000"), "App Store")
    assert "Покупатель предложил свою цену" in h.to(SELLER)[-1].text and not has([h.to(SELLER)[-1]], "App Store")
    assert not has(await h.click(SELLER, "of:open:1"), "App Store")
    await h.repo.app_session_end(token)  # signed out
    assert has(await h.click(SELLER, "of:open:1"), "App Store")


async def test_seller_says_no_in_the_chat(h):
    lid = await listing(h)
    await h.click(BUYER, f"of:bid:{lid}")
    await h.send(BUYER, "1 000 000")
    no = await h.click(SELLER, "of:dec:1")
    assert "Предложение отклонено" in texts(no)
    said = h.to(BUYER)[-1]
    assert "Предложение цены отклонено" in said.text
    # a no is not the end: the buyer's message has «another price» for the same listing (and the iPhone app)
    assert [(x.text, x.callback_data) for x in buttons_of(said)] == [
        ("💬 Предложить другую цену", f"of:bid:{lid}"), ("🍏 Скачать в App Store", None)]
    assert not has(h.to(SELLER), "Предложить другую цену")                   # the seller is not offered it
    assert "Продавец отказал: нет" in h.to(ADMIN)[-1].text and "1\xa0000\xa0000 сум" in h.to(ADMIN)[-1].text
    await h.click(BUYER, f"of:bid:{lid}")
    await h.send(BUYER, "1 200 000")
    again = await h.repo.open_offer(lid, BUYER)
    assert again["id"] == 2 and again["price"] == 1_200_000
    assert "Покупатель предложил свою цену" in h.to(SELLER)[-1].text
    await h.repo.decline_offer(2, SELLER)
    # a menu button pressed while a price is awaited still works
    await h.click(BUYER, f"of:bid:{lid}")
    assert "Найдено: 1" in texts(await h.send(BUYER, "🏋️ Все абонементы"))


async def test_an_agreed_price_says_the_commission_in_sums(h, api):
    """Both sides read what Repass takes out of the price they agreed on: the percent in a safe deal, and —
    when the listing may be paid month by month — the fixed 200 000 at once. In the chat and in the app."""
    end = (today_local() + timedelta(days=200)).isoformat()
    lid = await h.repo.create_listing(SELLER, "ru", {**repo_draft(), "city": "tashkent", "price": 2_200_000,
                                                     "end_date": end, "fee_on_top": True, "installment": True})
    await h.repo.approve(lid, ADMIN)
    plain = await listing(h)  # made before the commission went on top, paid at once only
    offer = await h.repo.make_offer(lid, BUYER, 1_650_000)
    done = await h.click(SELLER, f"of:acc:{offer['id']}")
    safe = "покупатель платит 1\xa0650\xa0000 сум. Из них комиссия Repass 10% — <b>150\xa0000 сум</b>, продавец получает 1\xa0500\xa0000 сум"
    inst = "сразу <b>200\xa0000 сум</b> — комиссия Repass, затем продавцу 214\xa0286 сум × 7 мес. Всего 1\xa0700\xa0000 сум"
    for text in (texts(done), h.to(BUYER)[-1].text):  # the seller where they pressed, the buyer in a message
        assert safe in text and inst in text
    for uid in (BUYER, SELLER):
        _, seen = await api.call("GET", f"/api/offers/{offer['id']}", uid)
        assert seen["offer"]["fees"] == {
            "safe": {"price": 1_650_000, "percent": 10, "commission": 150_000, "net": 1_500_000, "on_top": True},
            "inst": {"months": 7, "monthly": 214_286, "total": 1_700_000, "fee": 200_000}}
    # an old listing: the commission is the seller's, so only the seller reads it; no installment
    old = await h.repo.make_offer(plain, BUYER, 1_000_000)
    done = texts(await h.click(SELLER, f"of:acc:{old['id']}"))
    assert "комиссия Repass 10% — <b>100\xa0000 сум</b>, её платит продавец. Вы получите 900\xa0000 сум" in done
    assert "Рассрочка" not in done and "комиссия Repass 10%" not in h.to(BUYER)[-1].text
    _, seen = await api.call("GET", f"/api/offers/{old['id']}", BUYER)
    assert seen["offer"]["fees"] == {"safe": None, "inst": None}
    _, open_ = await api.call("POST", f"/api/listings/{lid}/offer", OTHER, {"price": 1_500_000})
    assert "fees" not in open_["offer"]  # nothing agreed yet


# ------------------------------------------------------------------ the Mini App
async def test_offers_in_the_mini_app(h, api):
    lid = await listing(h)
    status, made = await api.call("POST", f"/api/listings/{lid}/offer", BUYER, {"price": "1 500 000"})
    assert status == 200, made
    o = made["offer"]
    assert (o["side"], o["status"], o["state"], o["price"], o["asking"]) == ("buyer", "open", "wait_buyer", 1_500_000, PRICE)
    assert o["can"] == {"answer": False, "withdraw": True, "again": False}
    # each side sees how to reach the other from the first price on
    assert o["seller"] == {"name": "Алишер", "phone": "+998901112233", "username": "user1", "user_id": SELLER} and "buyer" not in o
    # the seller hears in the chat, with the buttons, and sees it in the app
    assert "Покупатель предложил свою цену" in h.to(SELLER)[-1].text and len(buttons_of(h.to(SELLER)[-1])) == 6
    _, boot = await api.call("GET", "/api/bootstrap", SELLER)
    assert boot["offers_waiting"] == 1 and "offer.state.answer_seller" in boot["texts"]
    _, mine = await api.call("GET", "/api/offers", SELLER)
    s = mine["items"][0]
    assert mine["waiting"] == 1 and s["side"] == "seller" and s["can"] == {"answer": True, "withdraw": False, "again": False}
    assert s["buyer"] == {"name": f"Name{BUYER}", "username": f"user{BUYER}"} and "seller" not in s  # the buyer's Telegram, no more
    assert s["promote"] is True and o["promote"] is False  # «Raise it to TOP»: the seller's plate, not the buyer's
    assert "offer.promote_ttl" in boot["texts"] and "offer.btn.promote" in boot["texts"]
    assert "buyer_id" not in json.dumps(mine) and "phone" not in json.dumps(s["buyer"])

    for uid, path, body, code in (
            (BUYER, f"/api/listings/{lid}/offer", {"price": 1_600_000}, 409),   # one open offer per buyer
            (SELLER, f"/api/listings/{lid}/offer", {"price": 1_600_000}, 409),  # one's own listing
            (OTHER, f"/api/listings/{lid}/offer", {}, 400),                     # no price
            (OTHER, f"/api/listings/{lid}/offer", {"price": PRICE + 1}, 400),   # above the asking price
            (OTHER, "/api/listings/999/offer", {"price": 1_000_000}, 409),
            (BUYER, "/api/offers/1/accept", None, 409),                         # not the buyer's turn
            (OTHER, "/api/offers/1/accept", None, 404),                         # a stranger
            (OTHER, "/api/offers/1", None, 404),
            (SELLER, "/api/offers/1/counter", {"price": "abc"}, 400),
            (SELLER, "/api/offers/1/counter", {"price": PRICE + 1}, 400)):      # above the asking price
        status, _ = await api.call("POST" if path.count("/") > 3 else "GET", path, uid, body)
        assert status == code, (path, uid, status)

    status, back = await api.call("POST", "/api/offers/1/counter", SELLER, {"price": 1_800_000})
    assert status == 200 and back["offer"]["state"] == "wait_seller" and back["waiting"] == 0
    assert "Продавец предложил свою цену" in h.to(BUYER)[-1].text
    _, card = await api.call("GET", f"/api/listings/{lid}", BUYER)
    assert card["offer"]["id"] == 1 and card["offer"]["can"]["answer"]      # the listing shows the buyer's own offer
    assert card["listing"]["seller"]["name"] == "Алишер"                    # ... and the contacts, as before
    assert (await api.call("GET", f"/api/listings/{lid}", OTHER))[1]["offer"] is None

    status, ok = await api.call("POST", "/api/offers/1/accept", BUYER)
    assert ok["offer"]["status"] == "agreed" and ok["offer"]["state"] == "agreed_buyer" and ok["waiting"] == 0
    assert ok["offer"]["seller"] == {"name": "Алишер", "phone": "+998901112233", "username": "user1", "user_id": SELLER}
    assert "Покупатель согласился на вашу цену" in h.to(SELLER)[-1].text
    _, seen = await api.call("GET", "/api/offers/1", SELLER)
    assert seen["offer"]["state"] == "agreed_seller" and "seller" not in seen["offer"]
    assert seen["offer"]["buyer"] == {"name": f"Name{BUYER}", "username": f"user{BUYER}"}  # and once agreed
    assert "buyer" not in ok["offer"]
    assert (await api.call("GET", "/api/catalog", OTHER))[1]["total"] == 1  # still on sale

    # the buyer takes a new offer back; the seller declines another buyer's
    _, again = await api.call("POST", f"/api/listings/{lid}/offer", BUYER, {"price": 1_700_000})
    _, gone = await api.call("POST", f"/api/offers/{again['offer']['id']}/decline", BUYER)
    assert gone["offer"]["status"] == "declined" and "Предложение цены отклонено" in h.to(SELLER)[-1].text
    _, third = await api.call("POST", f"/api/listings/{lid}/offer", OTHER, {"price": 1_000_000})
    _, no = await api.call("POST", f"/api/offers/{third['offer']['id']}/decline", SELLER)
    assert no["offer"]["status"] == "declined" and "Предложение цены отклонено" in h.to(OTHER)[-1].text
    # a no is not the end: the buyer gets «another price» in the chat and in the app, the seller does not
    assert has([h.to(OTHER)[-1]], "Предложить другую цену") and not has([h.to(SELLER)[-1]], "Предложить другую цену")
    assert not no["offer"]["can"]["again"]                                   # the seller's view of it
    assert "buyer" not in no["offer"] and "Продавец: <b>" not in h.to(OTHER)[-1].text  # after a no: no contacts
    _, seen = await api.call("GET", f"/api/offers/{third['offer']['id']}", OTHER)
    assert seen["offer"]["can"] == {"answer": False, "withdraw": False, "again": True}
    status, fourth = await api.call("POST", f"/api/listings/{lid}/offer", OTHER, {"price": 1_200_000})
    assert status == 200 and fourth["offer"]["status"] == "open" and fourth["offer"]["id"] != third["offer"]["id"]
    await h.repo.mark_sold(lid, SELLER)                                      # sold: nothing to offer a price for
    _, seen = await api.call("GET", f"/api/offers/{third['offer']['id']}", OTHER)
    assert not seen["offer"]["can"]["again"]


# ------------------------------------------------------------------ statistics for the admins
async def test_the_seller_reads_who_offered_and_a_buyer_only_how_many(h, api):
    lid = await listing(h)
    await h.repo.touch_user(4, "user4", "Name4")
    assert (await api.call("GET", f"/api/listings/{lid}", BUYER))[1]["offered"] == 0
    old = await h.repo.make_offer(lid, BUYER, 1_000_000)
    await h.repo.decline_offer(old["id"], SELLER)
    await h.repo.make_offer(lid, BUYER, 1_500_000)      # the same buyer again: one line, the latest price
    await h.repo.make_offer(lid, OTHER, 1_700_000)
    countered = await h.repo.make_offer(lid, 4, 1_200_000)
    await h.repo.counter_offer(countered["id"], SELLER, 1_900_000)

    status, data = await api.call("GET", f"/api/listings/{lid}/offers", SELLER)
    assert status == 200
    assert [(o["buyer"]["name"], o["price"], o["waiting"], o["own_price"]) for o in data["items"]] == [
        ("Name3", 1_700_000, True, False), ("Name2", 1_500_000, True, False), ("Name4", 1_900_000, False, True)]

    for uid, n in ((BUYER, 2), (ADMIN, 3)):             # the others only, and nothing of who or how much
        _, page = await api.call("GET", f"/api/listings/{lid}", uid)
        assert page["offered"] == n and "Name3" not in json.dumps(page) and "1700000" not in json.dumps(page)
        assert (await api.call("GET", f"/api/listings/{lid}/offers", uid))[0] == 404

    await h.repo.decline_offer((await h.repo.open_offer(lid, OTHER))["id"], SELLER)
    _, data = await api.call("GET", f"/api/listings/{lid}/offers", SELLER)
    assert data["items"][-1]["status"] == "declined" and "buyer" not in data["items"][-1]  # after a no: no name, as before

    # a safe deal somebody asked for stands on the same page
    assert data["deals"] == []
    await h.repo.accept_offer((await h.repo.open_offer(lid, BUYER))["id"], SELLER)
    deal = await h.repo.request_deal(lid, BUYER)
    _, data = await api.call("GET", f"/api/listings/{lid}/offers", SELLER)
    assert [(d["id"], d["waiting"]) for d in data["deals"]] == [(deal["id"], True)]


async def test_admin_sees_who_offered_and_who_only_pressed(h, api):
    from repass.bot.handlers.admin import render_card, render_contacts, render_offers, render_stats
    lid = await listing(h)
    # BUYER presses the button in the chat and sends a price; OTHER presses it in the Mini App and sends nothing
    await h.click(BUYER, f"of:bid:{lid}")
    await h.click(BUYER, f"of:bid:{lid}")  # again within 10 minutes: the same press
    await h.send(BUYER, "1 500 000")
    assert (await api.call("POST", f"/api/listings/{lid}/contact", OTHER, {"action": "offer"}))[0] == 200
    await h.click(SELLER, f"of:bid:{lid}")  # the seller's own press is refused and not counted
    await h.repo.counter_offer(1, SELLER, 1_800_000)
    await h.repo.accept_offer(1, BUYER)
    await h.repo.make_offer(lid, BUYER, 1_600_000)  # a second offer, still open

    assert await h.repo.listing_offer_counts(lid) == {"offers": 2, "agreed": 1, "taps": 2}
    assert await h.repo.contact_counts(lid) == {"buyers": 2, "reached": 0}  # a press is not «reached the seller»
    stats = await h.repo.offer_stats(exclude=frozenset({ADMIN}))
    assert (stats["o_today"], stats["o_7"], stats["o_30"], stats["o_all"]) == (2, 2, 2, 2)
    assert (stats["agreed"], stats["declined"], stats["closed"], stats["open"]) == (1, 0, 0, 1)
    assert (stats["t_today"], stats["t_people"], stats["t_no_price"]) == (2, 2, 1)
    assert (await h.repo.offer_stats(exclude=frozenset({BUYER})))["o_all"] == 0  # the admins' own tries are left out

    ctx = Ctx(h.repo, I18n(), h.cfg, {"id": ADMIN, "lang": "ru"})
    card, markup = await render_card(ctx, await h.repo.get_listing(lid))
    assert "Предложений цены: 2, договорились: 1. Нажали «Предложить свою цену»: 2 чел." in card
    assert any("Предложения цены (2)" in b.text for row in markup.inline_keyboard for b in row)
    text, _ = await render_offers(ctx, await h.repo.get_listing(lid))
    assert f'<a href="tg://user?id={BUYER}">Name{BUYER}</a> @user{BUYER} — <b>1\xa0800\xa0000</b> · 🤝 Договорились' in text
    assert "<b>1\xa0600\xa0000</b> · 💬 Торг" in text and f"user{OTHER}" not in text
    who, _ = await render_contacts(ctx, await h.repo.get_listing(lid))
    assert f"@user{OTHER} — 💬" in who and "нажал «Предложить свою цену»" in who
    board, _ = await render_stats(ctx)
    assert "• сегодня: 2\n• за 7 дней: 2\n• за 30 дней: 2\n• всего: 2" in board and "• договорились: 1" in board
    assert "• нажали, но цену не отправили: 1" in board
    # through the buttons too
    assert "предложения цены (2)" in texts(await h.click(ADMIN, f"ad:offs:{lid}:0:"))


async def test_the_buyer_hears_of_the_meal_programs_the_seller_does_not(h):
    from repass.bot.offers import render
    import dataclasses
    cfg = dataclasses.replace(h.cfg, webapp_url="https://app.example")
    offer = await h.repo.make_offer(await listing(h), BUYER, 1_500_000)
    listing_row = await h.repo.get_listing(offer["listing_id"])
    for side, shown in (("buyer", True), ("seller", False)):
        ctx = Ctx(h.repo, I18n(), cfg, {"id": BUYER if side == "buyer" else SELLER, "lang": "ru"})
        text, markup = render(ctx, offer, listing_row, side)
        assert ("Начинаете тренировки?" in text) is shown
        assert any("Питание" in b.text for row in markup.inline_keyboard for b in row) is shown
    declined = await h.repo.decline_offer(offer["id"], SELLER)  # a no: nothing to start
    text, _m = render(Ctx(h.repo, I18n(), cfg, {"id": BUYER, "lang": "ru"}), declined, listing_row, "buyer")
    assert "Начинаете тренировки?" not in text


async def test_the_seller_is_told_of_top_while_a_buyer_bargains(h):
    """«Want more buyers? Raise it to TOP» under a buyer's price: not once it is in TOP or VIP, not once agreed."""
    from repass.bot.offers import promote, render
    offer = await h.repo.make_offer(await listing(h), BUYER, 1_500_000)
    lid = offer["listing_id"]
    seller, buyer = (Ctx(h.repo, I18n(), h.cfg, {"id": uid, "lang": lang}) for uid, lang in ((SELLER, "uz"), (BUYER, "ru")))
    row = await h.repo.get_listing(lid)
    text, markup = render(seller, offer, row, "seller")
    assert "Кўпроқ харидор керакми?" in text
    assert [b.callback_data for b in markup.inline_keyboard[-1]] == [f"bs:menu:{lid}:"]
    assert not promote(buyer, offer, row, "buyer")
    later = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat(timespec="seconds")
    for column in ("top_until", "vip_until"):  # already promoted: nothing to sell
        await h.repo.db.execute(f"UPDATE listings SET {column}=? WHERE id=?", (later, lid))
        assert not promote(seller, offer, await h.repo.get_listing(lid), "seller")
        await h.repo.db.execute(f"UPDATE listings SET {column}=NULL WHERE id=?", (lid,))
    agreed = await h.repo.accept_offer(offer["id"], SELLER)
    assert not promote(seller, agreed, await h.repo.get_listing(lid), "seller")


async def test_an_agreed_price_says_the_fixed_safe_deal_fee(tmp_path):
    """No percent but a fixed fee for a safe deal: both sides read it under the agreed price — the buyer pays
    it on top, the seller gets the price whole. In the chat and in the app."""
    h = await Harness(tmp_path / "fixed.db", commission=0, safe_fee=100_000).start()
    try:
        for uid in (SELLER, BUYER, ADMIN):
            await h.repo.touch_user(uid, f"user{uid}", f"Name{uid}")
            await h.repo.set_lang(uid, "ru")
        offer = await h.repo.make_offer(await listing(h), BUYER, 1_500_000)
        done = texts(await h.click(SELLER, f"of:acc:{offer['id']}"))
        assert "сбор Repass <b>100\xa0000 сум</b> платит покупатель сверху цены. Вы получите 1\xa0500\xa0000 сум" in done
        assert "вы платите его сверху цены — всего 1\xa0600\xa0000 сум" in h.to(BUYER)[-1].text
        app = create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"])
        async with TestClient(TestServer(app)) as client:
            _, seen = await Api(client, h.cfg.bot_token).call("GET", f"/api/offers/{offer['id']}", BUYER)
        assert seen["offer"]["fees"]["safe"] == {"price": 1_500_000, "fee": 100_000, "total": 1_600_000, "net": 1_500_000}
    finally:
        await h.stop()
