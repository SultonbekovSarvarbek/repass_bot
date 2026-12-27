"""«Safe deal through Repass»: the buyer's choice next to writing to the seller. The seller agrees, the
buyer pays the operator by hand, the admin confirms the money and closes the deal; the bot keeps the steps."""
from datetime import datetime, timedelta, timezone

import pytest
from aiohttp.test_utils import TestClient, TestServer

from repass.bot.context import Ctx
from repass.bot.safe import announce_swept
from repass.i18n import I18n
from repass.repo import DS, LS, Repo, RepoError
from repass.webapp.server import create_webapp

from .harness import Harness, alerts, buttons_of, texts
from .test_webapp import Api, repo_draft

SELLER, BUYER, OTHER, ADMIN = 1, 2, 3, 900
PRICE = 2_000_000


@pytest.fixture
async def h(tmp_path):
    harness = await Harness(tmp_path / "safe.db").start()  # the harness commission is 10%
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


async def agree(h, lid, buyer=BUYER, price=PRICE) -> None:
    """The buyer offers a price (the asking one by default) and the seller agrees: now a safe deal may be asked for."""
    offer = await h.repo.make_offer(lid, buyer, price)
    await h.repo.accept_offer(offer["id"], SELLER)


def has(calls, text) -> bool:
    return any(text in b.text for c in calls for b in buttons_of(c))


# ------------------------------------------------------------------ the rules
async def test_request_accept_pay_done(h):
    repo = h.repo
    lid = await listing(h)
    with pytest.raises(RepoError) as e:  # no price the seller agreed to: nothing to ask for
        await repo.request_deal(lid, BUYER)
    assert e.value.code == "no_price"
    offer = await repo.make_offer(lid, BUYER, PRICE)  # the asking price is an offer too
    with pytest.raises(RepoError):  # ... and the seller has not said yes to it yet
        await repo.request_deal(lid, BUYER)
    await repo.accept_offer(offer["id"], SELLER)
    await agree(h, lid, OTHER)
    deal = await repo.request_deal(lid, BUYER)
    assert (deal["status"], deal["price"]) == (DS.REQUESTED, PRICE)
    assert (deal["commission_percent"], deal["commission_amount"], deal["seller_amount"]) == (10, 200_000, 1_800_000)
    assert await repo.deals_waiting(SELLER) == 1 and repo.is_available(await repo.get_listing(lid))  # still on sale
    other = await repo.request_deal(lid, OTHER)  # another buyer asks too

    for bad in (lambda: repo.request_deal(lid, BUYER),        # one live deal per buyer per listing
                lambda: repo.request_deal(lid, SELLER),       # not on one's own listing
                lambda: repo.accept_deal(deal["id"], BUYER),  # only the seller says yes or no
                lambda: repo.decline_deal(deal["id"], OTHER),
                lambda: repo.deal_paid(deal["id"], ADMIN),    # no money before the seller agreed
                lambda: repo.deal_done(deal["id"], ADMIN)):
        with pytest.raises(RepoError):
            await bad()

    deal, others = await repo.accept_deal(deal["id"], SELLER)
    assert deal["status"] == DS.ACCEPTED and [o["id"] for o in others] == [other["id"]]
    assert (await repo.get_deal(other["id"]))["status"] == DS.CANCELLED  # the other request is called off
    held = await repo.get_listing(lid)
    assert held["status"] == LS.RESERVED and not repo.is_available(held) and (await repo.catalog(None, 10, 0))[1] == 0
    with pytest.raises(RepoError):  # nobody else can ask for it now
        await repo.request_deal(lid, OTHER)

    deal = await repo.deal_paid(deal["id"], ADMIN)
    assert deal["status"] == DS.PAID and deal["paid_at"]
    with pytest.raises(RepoError):  # the money is with the operator: only an admin calls it off
        await repo.quit_deal(deal["id"], BUYER)
    deal = await repo.deal_done(deal["id"], ADMIN)
    sold = await repo.get_listing(lid)
    assert deal["status"] == DS.DONE and sold["status"] == LS.SOLD and sold["final_price"] == PRICE
    stats = await repo.deal_stats()
    assert (stats["d_all"], stats["d_done"], stats["d_turnover"], stats["d_commission"]) == (2, 1, PRICE, 200_000)


async def test_agreed_offer_price_is_the_deal_price(h):
    lid = await listing(h)
    await agree(h, lid, price=1_800_000)
    await agree(h, lid, price=1_500_000)  # they agreed again, lower: the latest agreed price counts
    assert await h.repo.deal_price(await h.repo.get_listing(lid), BUYER) == 1_500_000
    deal = await h.repo.request_deal(lid, BUYER)
    assert (deal["price"], deal["seller_amount"]) == (1_500_000, 1_350_000)
    with pytest.raises(RepoError):  # another buyer agreed on nothing
        await h.repo.request_deal(lid, OTHER)


async def test_calling_off_puts_the_listing_back(h):
    repo = h.repo
    lid = await listing(h)
    await agree(h, lid)
    deal = await repo.request_deal(lid, BUYER)
    assert (await repo.decline_deal(deal["id"], SELLER))["status"] == DS.DECLINED
    deal = await repo.request_deal(lid, BUYER)  # declined: the buyer may ask again
    await repo.accept_deal(deal["id"], SELLER)
    assert (await repo.quit_deal(deal["id"], SELLER))["status"] == DS.CANCELLED
    assert repo.is_available(await repo.get_listing(lid))
    deal = await repo.request_deal(lid, BUYER)
    await repo.accept_deal(deal["id"], SELLER)
    await repo.deal_paid(deal["id"], ADMIN)
    cancelled = await repo.deal_cancel(deal["id"], ADMIN)  # a paid one: only the admin, who returns the money
    assert cancelled["status"] == DS.CANCELLED and cancelled["paid_at"] and repo.is_available(await repo.get_listing(lid))


async def test_unanswered_request_is_called_off(h):
    repo = h.repo
    first, second = await listing(h), await listing(h)
    await agree(h, first)
    await agree(h, second)
    deal = await repo.request_deal(first, BUYER)
    accepted = await repo.request_deal(second, BUYER)
    await repo.accept_deal(accepted["id"], SELLER)
    assert await repo.sweep_deals() == []
    await repo.db.execute("UPDATE safe_deals SET updated_at='2020-01-01T00:00:00+00:00'")
    ctx = Ctx(repo, I18n(), h.cfg, {"id": 0, "lang": "ru"})
    assert await announce_swept(h.dp["notifier"], ctx) == 1  # the accepted one is the operator's to finish
    assert (await repo.get_deal(deal["id"]))["status"] == DS.CANCELLED
    assert (await repo.get_deal(accepted["id"]))["status"] == DS.ACCEPTED
    assert "Безопасная сделка №1 отменена" in h.to(BUYER)[-1].text and "Безопасная сделка №1 отменена" in h.to(SELLER)[-1].text
    later = datetime.now(timezone.utc) + timedelta(hours=Repo.DEAL_ANSWER_HOURS + 1)
    assert await repo.sweep_deals(later) == []


# ------------------------------------------------------------------ the bot and the admin
async def test_safe_deal_in_the_chat(h):
    lid = await listing(h)
    card = await h.click(BUYER, f"card:{lid}:0:")
    # the usual way stays: the contacts are on the card; the safe deal is one more button
    assert "Продавец: <b>Алишер</b>" in texts(card)
    assert [b.text for b in buttons_of(card[-1])][:3] == [
        "💬 Предложить свою цену", "✈️ Написать продавцу в Telegram", "🛡 Безопасная сделка через Repass"]
    assert not has(await h.click(SELLER, f"card:{lid}:0:"), "Безопасная сделка")
    assert alerts(await h.click(SELLER, f"sd:new:{lid}")) == ["Это ваше объявление."]

    # without a price the seller agreed to there is no request: the buyer is sent to «Offer my price»
    need = await h.click(BUYER, f"sd:new:{lid}")
    assert "Сначала договоритесь с продавцом о цене" in texts(need) and has(need, "Предложить свою цену")
    assert alerts(await h.click(BUYER, f"sd:new!:{lid}")) == ["Сначала договоритесь с продавцом о цене: предложите цену и дождитесь его согласия."]
    await h.click(BUYER, f"of:bid:{lid}")
    await h.send(BUYER, "2 000 000")  # the asking price suits the buyer: the seller confirms it
    assert has(await h.click(BUYER, f"sd:new:{lid}"), "Моё предложение цены")  # still waiting for the seller
    await h.click(SELLER, "of:acc:1")
    assert has([h.to(BUYER)[-1]], "Безопасная сделка через Repass")  # agreed: the buyer's message offers it

    confirm = await h.click(BUYER, f"sd:new:{lid}")
    ct = texts(confirm)
    assert "согласованная цена <b>2\xa0000\xa0000 сум</b>" in ct and "оператору Repass @s_sarvar — не продавцу" in ct
    assert "комиссию 10% платит продавец" in ct and has(confirm, "Да, отправить заявку")
    assert await h.repo.get_deal(1) is None  # nothing is sent before the «yes»
    sent = await h.click(BUYER, f"sd:new!:{lid}")
    mine = texts([c for c in sent if getattr(c, "chat_id", None) == BUYER])  # the buyer's own screen
    assert "Заявка отправлена продавцу" in mine and "Комиссия" not in mine  # the commission is the seller's
    to_seller = h.to(SELLER)[-1]
    assert "Покупатель предлагает безопасную сделку" in to_seller.text
    assert "Комиссия Repass 10%: 200\xa0000 сум · вы получите <b>1\xa0800\xa0000 сум</b>" in to_seller.text
    assert [b.text for b in buttons_of(to_seller)] == ["✅ Согласен на безопасную сделку", "❌ Отказать", "👥 Официальная группа Repass",
                                                     "🍏 Скачать в App Store"]
    assert "Заявка на безопасную сделку №1 по объявлению №1" in h.texts_to(ADMIN)
    assert alerts(await h.click(BUYER, "sd:acc:1")) == ["Это действие уже недоступно — откройте сделку заново."]
    assert alerts(await h.click(OTHER, "sd:acc:1")) == ["Сделка не найдена."]

    # the seller agrees: the buyer is told to pay the operator, the admins get it to work on
    ok = await h.click(SELLER, "sd:acc:1")
    assert "Ждём, пока покупатель оплатит оператору" in texts(ok)
    to_buyer = h.to(BUYER)[-1]
    assert "Продавец согласился на безопасную сделку" in to_buyer.text and "Переводите деньги только оператору" in to_buyer.text
    assert "https://t.me/s_sarvar" in [b.url for b in buttons_of(to_buyer) if b.url]
    assert "https://t.me/repass_group" in [b.url for b in buttons_of(to_buyer) if b.url]  # deal messages end with the group
    assert "Продавец согласился на сделку №1" in h.texts_to(ADMIN)
    assert "Пока нет доступных" in texts(await h.send(OTHER, "🏋️ Все абонементы"))  # held for the deal
    assert "🔒 В безопасной сделке" in texts(await h.click(SELLER, "my:open:1:0"))

    home = await h.send(ADMIN, "/admin")
    assert has(home, "Безопасные сделки (1)")
    assert has(await h.click(ADMIN, "ad:sdl:0:0:"), "№1 · объявл. №1")
    card = await h.click(ADMIN, "ad:sd:1:0:")
    at = texts(card)
    assert "Алишер" in at and "+998901112233" in at and f"tg://user?id={BUYER}" in at
    assert "Продавцу к выплате: <b>1\xa0800\xa0000 сум</b>" in at and "примите 2\xa0000\xa0000 сум" in at
    assert has(card, "Деньги от покупателя получены") and not has(card, "Сделка завершена")
    assert alerts(await h.click(ADMIN, "ad:sddone!:1:0:")) and (await h.repo.get_deal(1))["status"] == DS.ACCEPTED  # not before the money
    assert alerts(await h.click(OTHER, "ad:sdpaid!:1:0:")) == ["Эта кнопка устарела. Откройте раздел заново."]  # admins only

    await h.click(ADMIN, "ad:sdpaid:1:0:")
    paid = await h.click(ADMIN, "ad:sdpaid!:1:0:")
    assert has(paid, "Сделка завершена") and "Выплатите продавцу 1\xa0800\xa0000 сум" in texts(paid)
    assert "Оплата по сделке №1 получена оператором" in h.to(BUYER)[-1].text
    assert "получите 1\xa0800\xa0000 сум" in h.to(SELLER)[-1].text
    assert alerts(await h.click(BUYER, "sd:quit:1")) == ["Это действие уже недоступно — откройте сделку заново."]
    await h.click(ADMIN, "ad:sddone:1:0:")
    await h.click(ADMIN, "ad:sddone!:1:0:")
    assert "Сделка №1 завершена" in h.to(BUYER)[-1].text and "1\xa0800\xa0000 сум выплачено вам" in h.to(SELLER)[-1].text
    assert (await h.repo.get_listing(lid))["status"] == LS.SOLD
    stats = texts(await h.click(ADMIN, "ad:stats:0:0:"))
    assert "• завершено: 1\n\n• оборот: 2\xa0000\xa0000 сум\n• комиссия и сборы Repass: 200\xa0000 сум" in stats


async def test_decline_quit_and_admin_refund_in_the_chat(h):
    lid = await listing(h)
    await agree(h, lid)
    await h.click(BUYER, f"sd:new!:{lid}")
    assert "Продавец отказался" in texts(await h.click(SELLER, "sd:dec:1"))
    assert "Продавец отказался от безопасной сделки №1" in h.to(BUYER)[-1].text
    await h.click(BUYER, f"sd:new!:{lid}")
    await h.click(SELLER, "sd:acc:2")
    await h.click(BUYER, "sd:quit:2")
    await h.click(BUYER, "sd:quit!:2")
    assert "Безопасная сделка №2 отменена" in h.to(SELLER)[-1].text
    assert h.repo.is_available(await h.repo.get_listing(lid))
    # after an agreed price the buyer's message offers the safe deal at that price
    offer = await h.repo.make_offer(lid, BUYER, 1_500_000)
    await h.click(SELLER, f"of:acc:{offer['id']}")
    assert has([h.to(BUYER)[-1]], "Безопасная сделка через Repass")
    assert "согласованная цена <b>1\xa0500\xa0000 сум</b>" in texts(await h.click(BUYER, f"sd:new:{lid}"))
    await h.click(BUYER, f"sd:new!:{lid}")
    await h.click(SELLER, "sd:acc:3")
    await h.click(ADMIN, "ad:sdpaid!:3:0:")
    assert "Отменить ОПЛАЧЕННУЮ сделку №3" in texts(await h.click(ADMIN, "ad:sdcan:3:0:"))
    await h.click(ADMIN, "ad:sdcan!:3:0:")
    assert "Безопасная сделка №3 отменена" in h.to(BUYER)[-1].text and "оператор вернёт деньги покупателю" in h.to(BUYER)[-1].text
    assert h.repo.is_available(await h.repo.get_listing(lid))


# ------------------------------------------------------------------ the Mini App
async def test_safe_deal_in_the_mini_app(h, api):
    lid = await listing(h)
    _, card = await api.call("GET", f"/api/listings/{lid}", BUYER)
    assert card["deal"] is None and card["deal_price"] is None and card["listing"]["seller"]["name"] == "Алишер"
    status, err = await api.call("POST", f"/api/listings/{lid}/deal", BUYER)  # no agreed price yet
    assert (status, err["error"]) == (409, "no_price") and "Сначала договоритесь" in err["message"]
    _, made = await api.call("POST", f"/api/listings/{lid}/offer", BUYER, {"price": PRICE})  # the asking price
    await api.call("POST", f"/api/offers/{made['offer']['id']}/accept", SELLER)
    assert (await api.call("GET", f"/api/listings/{lid}", BUYER))[1]["deal_price"] == PRICE
    status, made = await api.call("POST", f"/api/listings/{lid}/deal", BUYER)
    assert status == 200, made
    d = made["deal"]
    assert (d["side"], d["status"], d["state"], d["price"]) == ("buyer", "requested", "requested_buyer", PRICE)
    assert d["can"] == {"answer": False, "quit": True} and "net" not in d and "commission" not in d
    assert "Покупатель предлагает безопасную сделку" in h.to(SELLER)[-1].text
    _, boot = await api.call("GET", "/api/bootstrap", SELLER)
    assert boot["offers_waiting"] == 1 and "safe.state.requested_seller" in boot["texts"]
    _, mine = await api.call("GET", "/api/offers", SELLER)
    s = mine["deals"][0]
    assert mine["waiting"] == 1 and s["can"] == {"answer": True, "quit": False} and (s["net"], s["commission"]) == (1_800_000, 200_000)

    for uid, method, path, code in (
            (BUYER, "POST", f"/api/listings/{lid}/deal", 409),     # one live deal per buyer
            (SELLER, "POST", f"/api/listings/{lid}/deal", 409),    # one's own listing
            (BUYER, "POST", "/api/deals/1/accept", 409),           # only the seller answers
            (OTHER, "POST", "/api/deals/1/accept", 404),
            (OTHER, "GET", "/api/deals/1", 404)):
        assert (await api.call(method, path, uid))[0] == code, (path, uid)

    status, ok = await api.call("POST", "/api/deals/1/accept", SELLER)
    assert ok["deal"]["state"] == "accepted_seller" and ok["waiting"] == 0 and ok["deal"]["can"] == {"answer": False, "quit": True}
    assert "Продавец согласился на безопасную сделку" in h.to(BUYER)[-1].text
    assert (await api.call("GET", "/api/catalog", OTHER))[1]["total"] == 0
    _, own = await api.call("GET", f"/api/listings/{lid}", SELLER)
    assert own["listing"]["status"] == "reserved" and not own["listing"]["can_edit"] and not own["listing"]["can_sold"]
    status, off = await api.call("POST", "/api/deals/1/quit", BUYER)
    assert off["deal"]["status"] == "cancelled" and "Безопасная сделка №1 отменена" in h.to(SELLER)[-1].text
    assert (await api.call("GET", "/api/catalog", OTHER))[1]["total"] == 1
    _, again = await api.call("POST", f"/api/listings/{lid}/deal", BUYER)
    _, no = await api.call("POST", f"/api/deals/{again['deal']['id']}/decline", SELLER)
    assert no["deal"]["status"] == "declined"


# ------------------------------------------------------------------ statistics for the admins
async def test_admin_sees_who_pressed_safe_deal(h, api):
    from repass.bot.handlers.admin import render_contacts, render_safe_taps, render_stats
    lid = await listing(h)
    # BUYER presses the button in the chat and later sends a request; OTHER presses it in the Mini App and stops
    await h.click(BUYER, f"sd:new:{lid}")
    await h.click(BUYER, f"sd:new:{lid}")  # again within 10 minutes: the same press
    await h.click(SELLER, f"sd:new:{lid}")  # the seller's own press is refused and not counted
    assert (await api.call("POST", f"/api/listings/{lid}/contact", OTHER, {"action": "safe"}))[0] == 200
    assert (await api.call("POST", f"/api/listings/{lid}/contact", ADMIN, {"action": "safe"}))[0] == 200
    await agree(h, lid, price=1_500_000)
    await h.repo.request_deal(lid, BUYER)
    await h.click(BUYER, f"sd:new:{lid}")  # with a request sent the button only opens it: not a new press

    stats = await h.repo.deal_stats(exclude=frozenset({ADMIN}))
    assert (stats["s_today"], stats["s_7"], stats["s_30"], stats["s_all"]) == (2, 2, 2, 2)
    assert (stats["s_people"], stats["s_no_deal"], stats["d_all"]) == (2, 1, 1)
    assert (await h.repo.deal_stats())["s_people"] == 3  # the admin's own try, left out above
    assert await h.repo.contact_counts(lid) == {"buyers": 3, "reached": 0}  # a press is not «reached the seller»
    rows = {r["user_id"]: r for r in await h.repo.safe_tappers(exclude=frozenset({ADMIN}))}
    assert set(rows) == {BUYER, OTHER} and (rows[BUYER]["deals"], rows[OTHER]["deals"]) == (1, 0)
    assert rows[BUYER]["listings"] == str(lid) and rows[BUYER]["taps"] == 1

    ctx = Ctx(h.repo, I18n(), h.cfg, {"id": ADMIN, "lang": "ru"})
    text, markup = await render_stats(ctx)
    assert "Нажатия на кнопку «Безопасная сделка через Repass»" in text and "• человек: 2" in text
    assert "нажали, но заявку не отправили: 1 чел." in text and len(text) < 4096
    assert any("Кто нажимал «Безопасная сделка» (2)" in b.text for row in markup.inline_keyboard for b in row)
    who, _ = await render_safe_taps(ctx)
    assert f'<a href="tg://user?id={BUYER}">Name{BUYER}</a> @user{BUYER} — 🛡 · №{lid}' in who
    assert who.count("✅ заявку отправил") == 1 and who.count("— заявку не отправил") == 1
    assert f"user{ADMIN}" not in who
    assert "Кто нажимал «Безопасная сделка через Repass» (2)" in texts(await h.click(ADMIN, "ad:sdtaps:0:0:"))
    assert f"@user{OTHER} — 🛡 ·" in (await render_contacts(ctx, await h.repo.get_listing(lid)))[0]


# ------------------------------------------------------------------ the buyer's fee
@pytest.fixture
async def paid(tmp_path):
    """As in production: no commission, and the buyer pays 100 000 on top of the price for a safe deal."""
    harness = await Harness(tmp_path / "paid.db", commission=0, safe_fee=100_000).start()
    for uid in (SELLER, BUYER, ADMIN):
        await harness.repo.touch_user(uid, f"user{uid}", f"Name{uid}")
        await harness.repo.set_lang(uid, "ru")
    yield harness
    await harness.stop()


async def test_the_buyer_pays_the_fee_on_top(paid):
    h = paid
    lid = await listing(h)
    await agree(h, lid)
    confirm = texts(await h.click(BUYER, f"sd:new:{lid}"))
    assert "Сбор Repass за безопасную сделку — <b>100\xa0000 сум</b>" in confirm and "бесплатна" not in confirm
    assert "Всего к оплате: <b>2\xa0100\xa0000 сум</b>" in confirm and "Вы переводите 2\xa0100\xa0000 сум" in confirm
    assert "передаёт продавцу 2\xa0000\xa0000 сум — цену целиком" in confirm

    mine = texts([c for c in await h.click(BUYER, f"sd:new!:{lid}") if getattr(c, "chat_id", None) == BUYER])
    assert "к оплате всего: <b>2\xa0100\xa0000 сум</b>" in mine
    deal = await h.repo.get_deal(1)
    assert (deal["price"], deal["buyer_fee"], deal["commission_amount"], deal["seller_amount"]) == (PRICE, 100_000, 0, PRICE)
    assert "Сбор" not in h.to(SELLER)[-1].text  # the seller gets the whole price: nothing to say

    await h.click(SELLER, "sd:acc:1")
    assert "реквизиты для оплаты 2\xa0100\xa0000 сум" in h.to(BUYER)[-1].text
    card = await h.click(ADMIN, "ad:sd:1:0:")
    assert "Сбор с покупателя: 100\xa0000 сум · покупатель платит: <b>2\xa0100\xa0000 сум</b>" in texts(card)
    assert has(card, "Деньги от покупателя получены (2\xa0100\xa0000 сум)")
    await h.click(ADMIN, "ad:sdpaid!:1:0:")
    assert "Покупателю нужно вернуть 2\xa0100\xa0000 сум" in texts(await h.click(ADMIN, "ad:sdcan:1:0:"))
    await h.click(ADMIN, "ad:sddone!:1:0:")
    stats = await h.repo.deal_stats()
    assert (stats["d_done"], stats["d_turnover"], stats["d_commission"]) == (1, PRICE, 100_000)


async def test_the_fee_in_the_mini_app_and_the_offer(paid):
    h = paid
    app = create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"])
    async with TestClient(TestServer(app)) as client:
        api = Api(client, h.cfg.bot_token)
        _, boot = await api.call("GET", "/api/bootstrap", BUYER)
        assert boot["vars"]["safe_fee"] == 100_000 and "app.safe.confirm_fee" in boot["texts"]
        lid = await listing(h)
        await agree(h, lid)
        _, made = await api.call("POST", f"/api/listings/{lid}/deal", BUYER)
        assert (made["deal"]["price"], made["deal"]["fee"], made["deal"]["total"]) == (PRICE, 100_000, 2_100_000)
        offer = await (await client.get("/offer?lang=ru")).text()
        terms = await (await client.get("/terms?lang=uz")).text()
    assert "сбор за её проведение — 100\xa0000 сум за сделку" in offer and "комиссию не взимает" not in offer
    assert "йиғим тўлайди — 100\xa0000 сўм" in terms


async def test_deals_before_the_fee_stay_free(tmp_path):
    """A database from before the fee: its deals get a zero fee, and the buyer pays the price alone."""
    path = tmp_path / "old.db"
    r = Repo(path, 0)
    await r.connect()
    await r.db.execute("ALTER TABLE safe_deals DROP COLUMN buyer_fee")
    await r.db.commit()
    await r.close()
    r = Repo(path, 0, safe_fee=100_000)
    await r.connect()
    try:
        assert "buyer_fee" in {row["name"] for row in await r._all("PRAGMA table_info(safe_deals)")}
    finally:
        await r.close()
