"""End-to-end scenarios through the real handlers (fake Telegram, no token)."""
from datetime import timedelta

import pytest

from repass.bot.alerts import announce_lowered
from repass.bot.callbacks import BoostCb
from repass.bot.context import Ctx
from repass.i18n import I18n
from repass.repo import LS, today_local

from .harness import Harness, alerts, buttons_of, texts

SELLER, BUYER, STRANGER, ADMIN = 1, 2, 3, 900
END = (today_local() + timedelta(days=200)).strftime("%d.%m.%Y")
RU_WITHDRAWN = I18n().texts["ru"]["status.withdrawn"]
START = (today_local() - timedelta(days=165)).strftime("%d.%m.%Y")  # 365 days in all: 5 of 12 months used


@pytest.fixture
async def h(tmp_path):
    harness = await Harness(tmp_path / "bot.db").start()
    yield harness
    await harness.stop()


async def choose_lang(h, uid, lang):
    first = await h.send(uid, "/start")
    assert "Выберите язык" in texts(first) and "Тилни танланг" in texts(first)
    return await h.click(uid, f"lang:{lang}")


async def create_listing(h, uid=SELLER, price="2 000 000"):
    """Seller (in Uzbek) walks the whole wizard. Returns the calls of the final «send»."""
    await h.send(uid, "➕ Абонемент сотиш")
    await h.click(uid, "sl:kind:membership")
    await h.click(uid, "sl:club:1fit")
    await h.click(uid, "sl:city:tashkent")
    await h.send(uid, END)
    await h.send(uid, START)
    await h.click(uid, "sl:freeze:no")
    await h.click(uid, "sl:bonus:0")
    calc = await h.send(uid, price)
    # the seller names what they want to get: buyers see it with the commission (10% in the tests) on top
    assert "Сиз оласиз: <b>2\xa0000\xa0000 сўм" in texts(calc) and "Харидорлар кўради: <b>2\xa0200\xa0000 сўм" in texts(calc)
    await h.send(uid, "Қолган 7 ой, зал яқин")
    await h.send(uid, photo=True)
    await h.click(uid, "sl:shotsdone:")
    await h.send(uid, "Алишер")
    preview = await h.send(uid, contact="+998901112233")
    pt = texts(preview)
    # a new listing: the offer and the commission of a safe deal are ticked before it is sent
    assert "Repass комиссияси <b>10%</b> нархингиз устига қўшилган" in pt and "уни харидор тўлайди" in pt
    # what the platform takes in a safe deal and what is left for the seller, at the end of the form
    assert "Repass комиссияси 10%: 200\xa0000 сўм" in pt and "сиз оласиз: <b>2\xa0000\xa0000 сўм</b>" in pt
    assert h.button(uid, "☐ Оферта ва 10% комиссияга розиман") == "sl:accept:"
    assert alerts(await h.click(uid, "sl:send:")) == ["Аввал оферта ва комиссияга розилигингизни белгиланг — «Юбориш» устидаги тугма."]
    await h.click(uid, "sl:accept:")
    assert h.button(uid, "☑ Оферта ва 10% комиссияга розиман") == "sl:accept:"
    # the contacts are public now: the seller sees them as every buyer will
    assert "Сотувчи: <b>Алишер</b>" in pt and "+998901112233" in pt and "@user1" in pt
    assert "барча харидорлар кўради" in pt
    assert "келишилади" not in pt
    assert "Ишлатилди" not in pt and "▰" not in pt  # no «used … of 12 months» bar
    end = today_local() + timedelta(days=200)
    month = "январь феврал март апрел май июн июл август сентябр октябр ноябр декабр".split()[end.month - 1]
    assert f"Амал қилиш муддати: {end.day} {month} {end.year} гача" in pt  # words, not 07.05.2027
    assert not any("келишилади" in b.text for m in h.to(uid) for b in buttons_of(m))  # a new listing: no «negotiable» switch
    return await h.click(uid, "sl:send:")


async def test_full_happy_path(h):
    # --- languages
    sel = await choose_lang(h, SELLER, "uz")
    assert "Тил: ўзбекча" in texts(sel) and "Асосий" not in texts(sel)
    assert "Барча абонементлар" in [b.text.split(" ", 1)[1] for c in sel for b in
                                     (getattr(getattr(c, "reply_markup", None), "keyboard", None) or [[]])[0]]
    await choose_lang(h, BUYER, "ru")
    await choose_lang(h, ADMIN, "ru")
    await choose_lang(h, STRANGER, "ru")

    # --- empty catalog
    empty = await h.send(BUYER, "🏋️ Все абонементы")
    assert "Пока нет доступных абонементов" in texts(empty)
    assert "https://t.me/s_sarvar" in h.url_buttons(BUYER)

    # --- sell
    sent = await create_listing(h)
    assert "№1 эълон текширувга юборилди" in texts(sent)
    # a new listing: the seller is asked to follow Repass on Instagram
    assert "Instagram саҳифамизга обуна бўлинг" in texts(sent)
    assert "https://www.instagram.com/2fit_uz/" in h.url_buttons(SELLER)
    assert "Новое объявление №1" in h.texts_to(ADMIN)
    assert (await h.repo.get_listing(1))["status"] == LS.PENDING
    # not in catalog until approved
    assert "Пока нет доступных" in texts(await h.send(BUYER, "🏋️ Все абонементы"))

    # --- closed admin
    assert "Админка" not in texts(await h.send(STRANGER, "/admin"))
    assert alerts(await h.click(STRANGER, "ad:open:1:0:")) == ["Эта кнопка устарела. Откройте раздел заново."]
    assert "+998901112233" not in h.texts_to(STRANGER)
    home = await h.send(ADMIN, "/admin")
    assert "Админка Repass" in texts(home)
    card = await h.click(ADMIN, "ad:open:1:0:")
    assert "+998901112233" in texts(card) and "Алишер" in texts(card) and "@user1" in texts(card)
    shot = await h.click(ADMIN, "ad:shot:1:0:")
    assert any(type(c).__name__ == "SendPhoto" and c.photo == "shot-1" for c in shot)
    await h.click(ADMIN, "ad:appr:1:0:")
    assert "№1 эълон маъқулланди" in h.texts_to(SELLER)

    # --- catalog & card (buyer, Russian)
    cat = await h.send(BUYER, "🏋️ Все абонементы")
    assert "Найдено: 1" in texts(cat)
    card = await h.click(BUYER, h.button(BUYER, "№1"))
    ct = texts(card)
    assert "Объявление №1" in ct and "Ташкент" in ct and "Қолган 7 ой" in ct
    assert "⏳ Осталось: <b>7 мес.</b>" in ct and "Тариф" not in ct  # months left, not a misleading tariff name
    # --- the seller's contacts, straight on the card: a regular marketplace
    assert "Продавец: <b>Алишер</b>" in ct and "+998901112233" in ct and "@user1" in ct
    assert "https://t.me/user1" in h.url_buttons(BUYER)
    assert "Не переводите деньги" in ct and "buy:" not in str([getattr(c, "reply_markup", None) for c in card])

    # --- city filter
    await h.click(BUYER, "cty:")
    assert "Найдено: 1" in texts(await h.click(BUYER, "cat:0:tashkent"))
    assert "В городе Бухара пока нет" in texts(await h.click(BUYER, "cat:0:bukhara"))

    # --- the seller sold it: the admin hears, buyers see «Sold» for a month without the contacts
    assert "30 кун" in texts(await h.click(SELLER, "my:sold:1:0"))
    sold = await h.click(SELLER, "my:sold!:1:0")
    assert "сотилди деб белгиланди" in texts(sold)
    assert "отметил объявление №1 как проданное" in h.texts_to(ADMIN) and "Открыли контакты: 1" in h.texts_to(ADMIN)
    assert (await h.repo.get_listing(1))["status"] == LS.SOLD
    listed = await h.send(BUYER, "🏋️ Все абонементы")
    assert any(b.text.endswith("сум · ✅ ПРОДАНО") for c in listed for b in buttons_of(c))
    card = texts(await h.click(BUYER, "card:1:0:"))
    assert "Продано" in card and "+998" not in card and "tg://" not in card
    await h.repo.db.execute("UPDATE listings SET sale_reported_at='2020-01-01T00:00:00+00:00' WHERE id=1")
    assert "Пока нет" in texts(await h.send(BUYER, "🏋️ Все абонементы"))  # a month later it is gone
    assert any("недоступно" in a for a in alerts(await h.click(BUYER, "card:1:0:")))
    stats = texts(await h.click(ADMIN, "ad:stats:0:0:"))
    assert "Продано: 1" in stats and "Оплат размещения: 0" in stats


async def test_listing_fee_is_paid_before_moderation(tmp_path):
    h = await Harness(tmp_path / "fee.db", fee=30_000, payment_token="CLICK:TEST").start()
    try:
        await choose_lang(h, SELLER, "uz")
        await choose_lang(h, ADMIN, "ru")
        assert "Эълон жойлаш — 30\xa0000 сўм, бир марта" in texts(await h.send(SELLER, "/start"))
        assert "30\xa0000 сўм" in texts(await h.send(SELLER, "➕ Абонемент сотиш"))
        await h.send(SELLER, "/start")
        sent = await create_listing(h)
        invoices = [c for c in sent if type(c).__name__ == "SendInvoice"]
        assert len(invoices) == 1
        inv = invoices[0]
        assert (inv.currency, inv.prices[0].amount, inv.payload, inv.provider_token) == \
            ("UZS", 3_000_000, "fee:1", "CLICK:TEST")
        assert "тўлаш қолди" in texts(sent) and "Instagram" in texts(sent)
        assert type(sent[-1]).__name__ == "SendInvoice"  # the invoice stays at the bottom of the chat
        assert (await h.repo.get_listing(1))["status"] == LS.UNPAID
        assert "Новое объявление" not in h.texts_to(ADMIN)  # not before the payment

        # Telegram asks first: a wrong sum, someone else's listing, a strange payload are refused
        def answer(calls):
            return next(c for c in calls if type(c).__name__ == "AnswerPreCheckoutQuery")
        assert answer(await h.pre_checkout(SELLER, "fee:1", 1_000_000)).ok is False
        assert answer(await h.pre_checkout(STRANGER, "fee:1", 3_000_000)).ok is False
        assert answer(await h.pre_checkout(SELLER, "nonsense", 3_000_000)).ok is False
        assert answer(await h.pre_checkout(SELLER, "fee:1", 3_000_000)).ok is True

        paid = await h.pay(SELLER, "fee:1", 3_000_000)
        assert "30\xa0000 сўм тўлов қабул қилинди" in texts(paid)
        listing = await h.repo.get_listing(1)
        assert listing["status"] == LS.PENDING and listing["fee_paid_at"]
        assert "Новое объявление №1" in h.texts_to(ADMIN)
        assert "Оплачено размещение: 30\xa0000" in h.texts_to(ADMIN)
        assert "Размещение оплачено: 30\xa0000" in texts(await h.click(ADMIN, "ad:open:1:0:"))
        # the same payment reported twice changes nothing
        assert texts(await h.pay(SELLER, "fee:1", 3_000_000)) == ""
        assert answer(await h.pre_checkout(SELLER, "fee:1", 3_000_000)).ok is False  # already paid
        stats = texts(await h.click(ADMIN, "ad:stats:0:0:"))
        assert "Оплат размещения: 1" in stats and "Получено: 30\xa0000" in stats

        # editing after the payment is free: straight back to moderation
        await h.click(ADMIN, "ad:appr:1:0:")
        await h.click(SELLER, "my:edit:1:0")
        await h.click(SELLER, "sl:edit:")
        await h.click(SELLER, "sl:field:desc")
        again = await h.send(SELLER, "Янги тавсиф")
        assert "тўлаб юбориш" not in str([c.reply_markup for c in again])
        resent = await h.click(SELLER, "sl:send:")
        assert not [c for c in resent if type(c).__name__ == "SendInvoice"]
        assert "Instagram" not in texts(resent)  # asked once, not on every edit
        assert (await h.repo.get_listing(1))["status"] == LS.PENDING
    finally:
        await h.stop()


async def test_fee_paid_by_hand_through_the_operator(tmp_path):
    """Until Payme works: the seller writes to the operator, an admin presses «Payment received»."""
    h = await Harness(tmp_path / "manual.db", fee=30_000, fee_manual=True).start()
    try:
        await choose_lang(h, SELLER, "uz")
        await choose_lang(h, ADMIN, "ru")
        assert "Тўлов — эълонни юборгандан кейин оператор орқали" in texts(await h.send(SELLER, "➕ Абонемент сотиш"))
        await h.send(SELLER, "/start")
        sent = await create_listing(h)
        assert not [c for c in sent if type(c).__name__ == "SendInvoice"]
        assert "Операторга (@s_sarvar) ёзинг" in texts(sent) and "№1" in texts(sent)
        assert "t.me/s_sarvar" in str([getattr(c, "reply_markup", None) for c in sent])
        assert (await h.repo.get_listing(1))["status"] == LS.UNPAID
        assert "Объявление №1 ждёт оплаты 30\xa0000 сум" in h.texts_to(ADMIN)

        assert "t.me/s_sarvar" in str([getattr(c, "reply_markup", None) for c in await h.click(SELLER, "my:pay:1:0")])
        assert "Подтвердить, что за объявление №1 получено" in texts(await h.click(ADMIN, "ad:fee:1:0:"))
        await h.click(ADMIN, "ad:fee!:1:0:")
        listing = await h.repo.get_listing(1)
        assert listing["status"] == LS.PENDING and listing["fee_paid_at"]
        assert "30\xa0000 сўм тўлов қабул қилинди" in h.texts_to(SELLER)
        assert "Новое объявление №1" in h.texts_to(ADMIN)
        assert any("уже" in a.lower() or "оплач" in a.lower() for a in alerts(await h.click(ADMIN, "ad:fee!:1:0:")))
        assert "Оплат размещения: 1" in texts(await h.click(ADMIN, "ad:stats:0:0:"))
        # paid and published: buyers see it as checked
        await h.click(ADMIN, "ad:appr:1:0:")
        await choose_lang(h, BUYER, "ru")
        lst = await h.send(BUYER, "🏋️ Все абонементы")
        assert "№1 · 1Fit · 2\xa0200\xa0000 сум · ✔️" in [b.text for c in lst for b in buttons_of(c)]
        assert "✔️ <b>Проверено</b>" in texts(await h.click(BUYER, "card:1:0:"))
    finally:
        await h.stop()


async def test_unpaid_listing_can_be_paid_later(tmp_path):
    h = await Harness(tmp_path / "later.db", fee=30_000, payment_token="CLICK:TEST").start()
    try:
        await choose_lang(h, SELLER, "uz")
        await create_listing(h)
        card = texts(await h.click(SELLER, "my:open:1:0"))
        assert "Эълон жойлаш тўланмаган: 30\xa0000 сўм" in card
        again = await h.click(SELLER, "my:pay:1:0")
        assert [c for c in again if type(c).__name__ == "SendInvoice"]
        await choose_lang(h, STRANGER, "ru")
        assert alerts(await h.click(STRANGER, "my:pay:1:0")) == ["Объявление не найдено."]
        # withdrawn while unpaid: it never reached the admins and still owes the fee
        await h.click(SELLER, "my:wd!:1:0")
        assert (await h.repo.get_listing(1))["status"] == LS.WITHDRAWN
        assert alerts(await h.click(SELLER, "my:pay:1:0"))
    finally:
        await h.stop()



async def test_admin_sees_who_made_a_listing_and_did_not_pay(tmp_path):
    h = await Harness(tmp_path / "nopay.db", fee=30_000, payment_token="CLICK:TEST").start()
    try:
        await choose_lang(h, SELLER, "uz")
        for _ in range(3):
            await create_listing(h)
        await h.pay(SELLER, "fee:2", 3_000_000)  # №2 is paid: not in the list
        await h.click(SELLER, "my:wd!:3:0")  # №3 is withdrawn without paying: in the list, marked
        await h.repo.payme_insert("payme-1", 1, 3_000_000, 1, 1)  # a payment for №1 was started and not finished
        await choose_lang(h, ADMIN, "ru")
        rows, totals = await h.repo.fee_debtors(10, 0)
        assert [r["id"] for r in rows] == [3, 1]
        assert totals == {"listings": 2, "people": 1, "waiting": 1, "fees": 30_000, "paid": 1, "total": 3, "gone": 1}
        await h.click(ADMIN, "ad:stats:0:0:")
        assert h.button(ADMIN, "Не оплатили (2)") == "ad:lst:0:0:nopay"
        text = texts(await h.click(ADMIN, "ad:lst:0:0:nopay"))
        assert "• ждут оплаты: 1 (на 30\xa0000 сум)\n• сняли, не оплатив: 1" in text
        assert "• всего платных объявлений: 3\n• из них оплачено: 1" in text
        gone, one = (block for block in text.split("\n• ") if block.startswith("№"))  # newest first: №3, №1
        assert 'tg://user?id=1">Алишер</a> @user1' in one and "+998901112233" in one
        assert "начал платить в Payme: 1" in one and RU_WITHDRAWN not in one
        assert "Payme" not in gone and RU_WITHDRAWN in gone
        assert gone.startswith("№3 ") and one.startswith("№1 ") and "№2" not in text
        # the card opened from the list comes back to it
        assert h.button(ADMIN, "№1") == "ad:open:1:0:nopay"
        await h.click(ADMIN, "ad:open:1:0:nopay")
        assert h.button(ADMIN, "Назад") == "ad:lst:0:0:nopay"
    finally:
        await h.stop()



async def test_wizard_navigation_and_validation(h):
    await choose_lang(h, SELLER, "ru")
    await h.send(SELLER, "➕ Продать абонемент")
    await h.click(SELLER, "sl:kind:membership")
    await h.click(SELLER, "sl:club:1fit")
    await h.click(SELLER, "sl:city:samarkand")
    assert "Шаг 2/8" in texts(await h.click(SELLER, "sl:back:"))  # back to city
    await h.click(SELLER, "sl:city:samarkand")
    assert "прошла" in texts(await h.send(SELLER, "01.01.2020"))
    assert "Шаг 4/8" in texts(await h.send(SELLER, END))  # no start date or payment question: the freeze days
    await h.click(SELLER, "sl:freeze:no")
    await h.click(SELLER, "sl:bonus:0")
    assert "цифрами" in texts(await h.send(SELLER, "дорого"))
    await h.send(SELLER, "3000000")
    assert "контакты" in texts(await h.send(SELLER, "пишите @alisher_fit"))
    await h.click(SELLER, "sl:skip:")
    await h.click(SELLER, "sl:skip:")
    await h.send(SELLER, "Алишер")
    assert "Не удалось распознать номер" in texts(await h.send(SELLER, "12"))
    await h.send(SELLER, "+998901112233")
    # change the price from the preview, then send: nothing to accept, no fee while payments are off
    await h.click(SELLER, "sl:edit:")
    await h.click(SELLER, "sl:field:price")
    changed = await h.send(SELLER, "2 500 000")
    assert "Вы получите: <b>2\xa0500\xa0000 сум" in texts(changed) and "Покупатели увидят: <b>2\xa0750\xa0000 сум" in texts(changed)
    assert "📤 Отправить" in str([c.reply_markup for c in changed])
    await h.click(SELLER, "sl:accept:")
    await h.click(SELLER, "sl:send:")
    listing = await h.repo.get_listing(1)
    assert listing["price"] == 2_750_000 and listing["fee_on_top"] and listing["status"] == LS.PENDING
    assert listing["description"] == "" and listing["screenshot_file_id"] is None
    # main-menu buttons work from anywhere and cancel the wizard
    await h.send(SELLER, "➕ Продать абонемент")
    how = await h.send(SELLER, "ℹ️ Как это работает")
    assert "не партнёр 1Fit" in texts(how)
    assert "Выберите действие" in texts(await h.send(SELLER, "Годовой"))  # wizard was cancelled


async def test_my_listings_edit_withdraw(h):
    await choose_lang(h, SELLER, "uz")
    await choose_lang(h, ADMIN, "ru")
    await create_listing(h)
    await h.click(ADMIN, "ad:rej:1:0:")
    await h.send(ADMIN, "Уберите контакты из описания")
    assert "рад этилди" in h.texts_to(SELLER) and "Уберите контакты" in h.texts_to(SELLER)

    my = await h.send(SELLER, "📂 Менинг эълонларим")
    assert "Рад этилган" in str([c.reply_markup for c in my])
    await h.click(SELLER, "my:open:1:0")
    await h.click(SELLER, "my:edit:1:0")
    await h.click(SELLER, "sl:edit:")
    await h.click(SELLER, "sl:field:desc")
    await h.send(SELLER, "Тоза тавсиф")
    await h.click(SELLER, "sl:send:")
    assert "қайта текширувга" in h.texts_to(SELLER)
    assert (await h.repo.get_listing(1))["status"] == LS.PENDING
    assert "изменено и ждёт повторной модерации" in h.texts_to(ADMIN)

    await h.click(ADMIN, "ad:appr:1:0:")

    # someone else cannot touch my listing
    await choose_lang(h, STRANGER, "ru")
    assert alerts(await h.click(STRANGER, "my:wd!:1:0")) == ["Эта кнопка устарела. Откройте раздел заново."]

    await h.click(SELLER, "my:wd:1:0")
    await h.click(SELLER, "my:wd!:1:0")
    assert (await h.repo.get_listing(1))["status"] == LS.WITHDRAWN
    assert "Продавец снял объявление №1" in h.texts_to(ADMIN)

    # deleted: the seller no longer has it, the admin still does and gives it back
    await h.click(SELLER, "my:del:1:0")
    await h.click(SELLER, "my:del!:1:0")
    assert (await h.repo.get_listing(1))["deleted_at"]
    assert "Продавец удалил объявление №1" in h.texts_to(ADMIN)
    assert await h.repo.seller_listings(SELLER, 10, 0) == ([], 0)
    assert len(alerts(await h.click(SELLER, "my:open:1:0"))) == 1
    card = await h.click(ADMIN, "ad:open:1:0:")
    assert "ad:undel:1" in str([getattr(c, "reply_markup", None) for c in card]) and "Удалено продавцом" in texts(card)
    await h.click(ADMIN, "ad:undel:1:0:")
    assert (await h.repo.get_listing(1))["deleted_at"] is None
    assert "тикланди" in h.texts_to(SELLER)
    assert (await h.repo.seller_listings(SELLER, 10, 0))[1] == 1

    # the admin puts it back in the catalog, then marks it sold; each asks first
    await h.click(ADMIN, "ad:relist:1:0:")
    assert (await h.repo.get_listing(1))["status"] == LS.WITHDRAWN
    await h.click(ADMIN, "ad:relist!:1:0:")
    assert (await h.repo.get_listing(1))["status"] == LS.APPROVED and "каталогга қайтарди" in h.texts_to(SELLER)
    await h.click(ADMIN, "ad:sold:1:0:")
    await h.click(ADMIN, "ad:sold!:1:0:")
    assert (await h.repo.get_listing(1))["status"] == LS.SOLD and "сотилган деб белгилади" in h.texts_to(SELLER)


async def test_support_and_language_switch(h):
    await choose_lang(h, BUYER, "ru")
    sup = await h.send(BUYER, "💬 Поддержка")
    assert "@s_sarvar" in texts(sup) and "https://t.me/s_sarvar" in h.url_buttons(BUYER)
    assert "https://t.me/repass_group" in h.url_buttons(BUYER)  # the official group, under «write to support»
    assert h.cfg.app_store_url in h.url_buttons(BUYER)  # and the iPhone app
    await h.send(BUYER, "🌐 Сменить язык")
    switched = await h.click(BUYER, "lang:uz")
    assert "Тил: ўзбекча" in texts(switched)
    assert "ёрдам хизмати" in texts(await h.send(BUYER, "💬 Ёрдам"))


async def test_restart_keeps_language_data_and_wizard(tmp_path):
    db = tmp_path / "restart.db"
    h1 = await Harness(db).start()
    await choose_lang(h1, SELLER, "uz")
    await h1.send(SELLER, "➕ Абонемент сотиш")
    await h1.click(SELLER, "sl:kind:membership")
    await h1.click(SELLER, "sl:club:1fit")
    await h1.click(SELLER, "sl:city:tashkent")
    await h1.stop()

    h2 = await Harness(db).start()  # "restart"
    nxt = await h2.send(SELLER, END)  # wizard continues at the payment step, in Uzbek
    assert "4/8-қадам" in texts(nxt)
    welcome = await h2.send(SELLER, "/start")
    assert "Тилни танланг" not in texts(welcome) and "Эълон жойлаш — бепул" in texts(welcome)
    assert "расмий гуруҳи: @repass_group" in texts(welcome)  # the welcome names the official group
    await h2.stop()


async def test_bot_ignores_group_chats(h):
    upd = {"message": {"message_id": 5, "date": 0, "chat": {"id": -100, "type": "supergroup"},
                       "from": h._user(SELLER), "text": "/start"}}
    assert await h._feed(upd) == []


async def test_installments_are_not_asked(h):
    """No «fully paid or installment» question: an installment is the seller's own debt to the bank."""
    await choose_lang(h, SELLER, "ru")
    await h.send(SELLER, "➕ Продать абонемент")
    await h.click(SELLER, "sl:kind:membership")
    await h.click(SELLER, "sl:club:1fit")
    await h.click(SELLER, "sl:city:tashkent")
    ask = await h.send(SELLER, END)
    assert "Шаг 4/8" in texts(ask) and "оплачен" not in texts(ask).lower()  # straight to the freeze days
    assert not [b for c in ask for b in buttons_of(c) if (b.callback_data or "").startswith("sl:pay:")]
    assert "Сколько дней" in texts(await h.click(SELLER, "sl:freeze:yes"))
    assert "бонусные дни" in texts(await h.send(SELLER, "20"))
    assert "Шаг 5/8" in texts(await h.click(SELLER, "sl:bonus:0"))  # the price is always asked
    await h.send(SELLER, "3000000")
    await h.click(SELLER, "sl:skip:")
    await h.click(SELLER, "sl:skip:")
    await h.send(SELLER, "Алишер")
    preview = texts(await h.send(SELLER, contact="+998901112233"))
    assert "💰 Цена: <b>3\xa0300\xa0000 сум</b>" in preview and "вы получаете: <b>3\xa0000\xa0000 сум</b>" in preview
    assert "ассрочк" not in preview  # the seller's own bank installment is not asked; paying month by month is a button
    await h.click(SELLER, "sl:accept:")
    await h.click(SELLER, "sl:send:")
    listing = (await h.repo.seller_listings(SELLER, 10, 0))[0][0]
    assert (listing["paid_in_full"], listing["monthly_payment"], listing["payments_left"]) == (1, None, None)
    assert (listing["freeze_days"], listing["price"]) == (20, 3_300_000)


async def test_the_1fit_tariff_is_not_asked(h):
    """No «12 or 24 months» question: after the city comes the end date."""
    await choose_lang(h, SELLER, "ru")
    await h.send(SELLER, "➕ Продать абонемент")
    await h.click(SELLER, "sl:kind:membership")
    await h.click(SELLER, "sl:club:1fit")
    ask = await h.click(SELLER, "sl:city:tashkent")
    assert not [b for c in ask for b in buttons_of(c) if (b.callback_data or "").startswith("sl:plan:")]
    assert "Шаг 3/8" in texts(ask) and "тариф" not in texts(ask).lower()


async def test_back_through_the_membership_steps(h):
    await choose_lang(h, SELLER, "ru")
    await h.send(SELLER, "➕ Продать абонемент")
    await h.click(SELLER, "sl:kind:membership")
    await h.click(SELLER, "sl:club:1fit")
    await h.click(SELLER, "sl:city:tashkent")
    assert "Шаг 4/8" in texts(await h.send(SELLER, END))
    assert "бонусные дни" in texts(await h.click(SELLER, "sl:freeze:no"))
    ask_price = texts(await h.click(SELLER, "sl:bonus:0"))
    assert "Шаг 5/8" in ask_price and "Сколько вы хотите получить" in ask_price and "Комиссия Repass 10% добавится сверху" in ask_price
    assert "бонусные дни" in texts(await h.click(SELLER, "sl:back:"))  # back to the bonus days
    assert "Шаг 4/8" in texts(await h.click(SELLER, "sl:back:"))  # back to the freeze question
    assert "Шаг 3/8" in texts(await h.click(SELLER, "sl:back:"))  # then the end date


async def test_promo_code_wizard(h):
    await choose_lang(h, SELLER, "ru")
    await h.send(SELLER, "➕ Продать абонемент")
    await h.click(SELLER, "sl:kind:promo")
    await h.click(SELLER, "sl:club:1fit")
    await h.click(SELLER, "sl:city:tashkent")
    await h.send(SELLER, "Безлимит на 1 месяц")
    ask_code = texts(await h.send(SELLER, END))
    assert "Шаг 4/8" in ask_code and "Сам промокод" in ask_code  # no start date, no payment question
    assert "одно слово" in texts(await h.send(SELLER, "два слова"))
    ask_price = texts(await h.send(SELLER, "FIT-2026"))
    assert "получить за промокод" in ask_price and "Комиссия Repass 30%" in ask_price
    calc = texts(await h.send(SELLER, "100 000"))
    assert "Вы получите: <b>100\xa0000 сум" in calc and "Покупатели увидят: <b>130\xa0000 сум" in calc
    assert "Шаг 5/8" in texts(await h.click(SELLER, "sl:back:"))  # from the description back to the price
    await h.send(SELLER, "100 000")
    await h.click(SELLER, "sl:skip:")
    await h.click(SELLER, "sl:skip:")
    await h.send(SELLER, "Алишер")
    preview = texts(await h.send(SELLER, contact="+998901112233"))
    assert "🎁 промокод 1Fit" in preview and "Что даёт: Безлимит на 1 месяц" in preview
    assert "Промокод: <code>FIT-2026</code>" in preview  # in the private block
    await h.click(SELLER, "sl:accept:")
    await h.click(SELLER, "sl:send:")
    listing = (await h.repo.seller_listings(SELLER, 10, 0))[0][0]
    assert (listing["kind"], listing["promo_code"], listing["price"]) == ("promo", "FIT-2026", 130_000)


async def test_preview_says_what_the_seller_gives(h):
    await choose_lang(h, SELLER, "ru")
    await h.send(SELLER, "➕ Продать абонемент")
    await h.click(SELLER, "sl:kind:membership")
    await h.click(SELLER, "sl:club:1fit")
    await h.click(SELLER, "sl:city:tashkent")
    await h.send(SELLER, END)
    await h.click(SELLER, "sl:freeze:no")
    await h.click(SELLER, "sl:bonus:0")
    await h.send(SELLER, "2 000 000")
    await h.click(SELLER, "sl:skip:")
    await h.click(SELLER, "sl:skip:")
    await h.send(SELLER, "Алишер")
    preview = texts(await h.send(SELLER, contact="+998901112233"))
    assert "📦 Вы отдаёте покупателю <b>7 мес.</b> — до" in preview and "Всё верно?" in preview


def _key(h):
    from aiogram.fsm.storage.base import StorageKey
    return StorageKey(bot_id=h.bot.id, chat_id=SELLER, user_id=SELLER)


async def test_admin_asks_every_seller_to_update_the_price(h):
    await choose_lang(h, SELLER, "uz")
    await choose_lang(h, ADMIN, "ru")
    await create_listing(h)                       # №1, in moderation
    await create_listing(h)                       # №2, published
    await h.repo.approve(2, ADMIN)
    await h.repo.touch_user(STRANGER, "user3", "Name3")
    from .test_core import draft as repo_draft
    gone = await h.repo.create_listing(STRANGER, "ru", repo_draft())
    await h.repo.withdraw_by_seller(gone, STRANGER)  # withdrawn: not asked

    assert "Админка" not in texts(await h.send(STRANGER, "/askprice"))  # admins only
    ask = texts(await h.send(ADMIN, "/askprice"))
    assert "1 продавцам (2 объявлений" in ask
    before = len(h.to(SELLER))
    done = await h.click(ADMIN, "ad:askp!:0:0:")
    assert "Отправлено: 1. Не доставлено: 0" in texts(done)
    got = h.to(SELLER)[before:]
    assert len(got) == 1 and "Бу Repass оператори" in texts(got) and "Repass жамоаси" in texts(got)
    assert [b.callback_data for c in got for b in buttons_of(c)[:-1]] == ["my:open:1:0", "my:open:2:0"]
    assert not h.to(STRANGER)[-1:] or "нархини" not in texts(h.to(STRANGER)[-1:])


async def test_admin_asks_sellers_without_promotion_to_promote(h):
    await choose_lang(h, SELLER, "uz")
    await choose_lang(h, ADMIN, "ru")
    await create_listing(h)                       # №1, in moderation: not asked
    await create_listing(h)                       # №2, published, not promoted
    await create_listing(h)                       # №3, published, in the TOP: not asked
    await h.repo.approve(2, ADMIN)
    await h.repo.approve(3, ADMIN)
    order = await h.repo.create_boost(3, SELLER, ["top7"])
    await h.repo.pay_boost(order["id"], "charge-1")

    assert "Админка" not in texts(await h.send(STRANGER, "/promote"))  # admins only
    ask = texts(await h.send(ADMIN, "/promote"))
    assert "1 продавцам (1 опубликованных" in ask and "ТОП" in ask
    before = len(h.to(SELLER))
    done = await h.click(ADMIN, "ad:promo!:0:0:")
    assert "Отправлено: 1. Не доставлено: 0" in texts(done)
    got = h.to(SELLER)[before:]
    assert len(got) == 1 and "Repass жамоаси" in texts(got)
    assert [b.callback_data for c in got for b in buttons_of(c)[:-1]] == [BoostCb(a="menu", id=2).pack()]


async def test_seller_who_blocks_the_bot_loses_their_listings(h):
    await choose_lang(h, SELLER, "uz")
    await choose_lang(h, ADMIN, "ru")
    await create_listing(h)                       # №1, in moderation
    await create_listing(h)                       # №2, published
    await create_listing(h)                       # №3, withdrawn by the seller: stays as it is
    await h.repo.approve(2, ADMIN)
    await h.repo.approve(3, ADMIN)
    await h.repo.withdraw_by_seller(3, SELLER)

    out = await h.block(SELLER)
    assert [(await h.repo.get_listing(i))["status"] for i in (1, 2, 3)] == [LS.REMOVED, LS.REMOVED, LS.WITHDRAWN]
    note = [m for m in out if m.chat_id == ADMIN]
    assert len(note) == 1 and "заблокировал(а) бота" in texts(note) and "№1, №2" in texts(note)
    assert not [m for m in out if m.chat_id == SELLER]
    await h.block(SELLER, blocked=False)          # unblocked: nothing is put back, nothing is sent
    assert (await h.repo.get_listing(2))["status"] == LS.REMOVED


async def test_blocked_before_is_found_when_a_message_fails(h):
    """Blocked the bot before it listened for that: the first message that cannot be delivered takes them down."""
    await choose_lang(h, SELLER, "uz")
    await choose_lang(h, ADMIN, "ru")
    await create_listing(h)
    await h.repo.approve(1, ADMIN)
    h.session.blocked.add(SELLER)
    await h.send(ADMIN, "/promote")
    done = texts(await h.click(ADMIN, "ad:promo!:0:0:"))
    assert "Отправлено: 0. Не доставлено: 1" in done and "заблокировал(а) бота" in done
    assert (await h.repo.get_listing(1))["status"] == LS.REMOVED


async def test_never_started_is_not_taken_for_a_block(h):
    """Signed in on the website and never opened the chat: a message that cannot go is no block, the listings stay."""
    await choose_lang(h, SELLER, "uz")
    await choose_lang(h, ADMIN, "ru")
    await create_listing(h)
    await h.repo.approve(1, ADMIN)
    h.session.never_started.add(SELLER)
    await h.send(ADMIN, "/promote")
    done = texts(await h.click(ADMIN, "ad:promo!:0:0:"))
    assert "Не доставлено: 1" in done and "заблокировал(а) бота" not in done
    assert (await h.repo.get_listing(1))["status"] == LS.APPROVED


async def test_other_club_membership_has_no_1fit_questions(h):
    """UFC Gym, Ozone, Fitness Embassy: no 1Fit tariff, installments, bonus days or suggested price."""
    await choose_lang(h, SELLER, "ru")
    await choose_lang(h, ADMIN, "ru")
    await h.send(SELLER, "➕ Продать абонемент")
    await h.click(SELLER, "sl:kind:membership")
    await h.click(SELLER, "sl:club:ufc")
    await h.click(SELLER, "sl:city:tashkent")
    freeze = texts(await h.send(SELLER, END))  # straight from the date to the freeze days
    assert "заморозки" in freeze and "Шаг 4/8" in freeze
    price = texts(await h.click(SELLER, "sl:freeze:no"))
    assert "за весь оставшийся срок" in price and "Рекомендуемая" not in price and "1Fit" not in price
    await h.send(SELLER, "3 000 000")
    await h.click(SELLER, "sl:skip:")  # no description
    await h.send(SELLER, photo=True)
    await h.click(SELLER, "sl:shotsdone:")
    await h.send(SELLER, "Алишер")
    preview = texts(await h.send(SELLER, contact="+998901112233"))
    assert "UFC Gym" in preview and "3\xa0000\xa0000 сум" in preview
    await h.click(SELLER, "sl:accept:")
    await h.click(SELLER, "sl:send:")
    listing = await h.repo.get_listing(1)
    assert (listing["club"], listing["tariff_days"], listing["paid_in_full"], listing["price"]) == ("ufc", None, 1, 3_300_000)
    await h.click(ADMIN, "ad:appr:1:0:")

    # buyers: the club on the list, a club filter that keeps the city
    await choose_lang(h, BUYER, "ru")
    lst = await h.send(BUYER, "🏋️ Все абонементы")
    assert "UFC Gym" in str([getattr(c, "reply_markup", None) for c in lst])
    menu = await h.click(BUYER, "cty:~club")
    assert "UFC Gym (1)" in str([getattr(c, "reply_markup", None) for c in menu])
    assert "Найдено: 1" in texts(await h.click(BUYER, "cat:0:.ufc"))
    assert "Пока нет" in texts(await h.click(BUYER, "cat:0:.ozone"))
    card = texts(await h.click(BUYER, "card:1:0:.ufc"))
    assert "UFC Gym" in card and "1Fit" in card  # the safety note: «in the club or in the 1Fit app»


async def test_admin_sees_how_many_people_come(h, tmp_path):
    """Unique people per day through the bot and the Mini App; the admins are not counted."""
    await choose_lang(h, SELLER, "ru")
    await choose_lang(h, BUYER, "uz")
    await h.send(BUYER, "🏋️ Барча абонементлар")  # the same person twice a day is one visit
    await h.repo.touch_user(STRANGER, None, "Mini App", source="app")
    await h.repo.touch_user(SELLER, None, "Seller", source="app")
    # someone who came 3 days ago and not since
    old = (today_local() - timedelta(days=3)).isoformat()
    await h.repo.db.execute("INSERT INTO visits(day, user_id, source) VALUES (?,?,?)", (old, 77, "bot"))
    await choose_lang(h, ADMIN, "ru")
    v = await h.repo.visit_stats(exclude=h.cfg.admin_ids)
    assert (v["today"], v["today_bot"], v["today_app"], v["d7"], v["d7_app"]) == (3, 2, 2, 4, 2)
    assert (v["today_web"], v["d7_web"]) == (0, 0)
    assert v["new_today"] == 3 and v["days"][3]["came"] == 1
    text = texts(await h.click(ADMIN, "ad:stats:0:0:"))
    assert "• сегодня: <b>3</b>\n   бот: 2\n   Mini App: 2" in text and "• за 7 дней: 4\n" in text
    assert "Админы не считаются" in text


# ------------------------------------------------------------------ alerts
async def test_alert_buyer_hears_about_a_matching_listing(h):
    cheap = 4  # wants Tashkent too, but only up to 1 000 000
    for uid, lang in ((SELLER, "uz"), (BUYER, "ru"), (STRANGER, "ru"), (cheap, "ru"), (ADMIN, "ru")):
        await choose_lang(h, uid, lang)

    # the buyer: menu -> add -> Tashkent -> up to 3 000 000
    menu = await h.send(BUYER, "🔔 Уведомления")
    assert "Выберите клуб, город и цену" in texts(menu)
    assert "какого клуба" in texts(await h.click(BUYER, h.button(BUYER, "Добавить уведомление")))
    assert "В каком городе" in texts(await h.click(BUYER, h.button(BUYER, "1Fit")))
    assert h.button(BUYER, "Ташкент") == "al:city:1fit.tashkent"
    assert "<b>1Fit · Ташкент</b>" in texts(await h.click(BUYER, "al:city:1fit.tashkent"))
    saved = await h.click(BUYER, "al:price:1fit.tashkent-3000000")
    assert "Сохранено: 1Fit · Ташкент · до 3\xa0000\xa0000 сум" in texts(saved)

    # another city, the price typed by hand
    await h.click(STRANGER, "al:city:any.samarkand")
    assert "Укажите цену цифрами" in texts(await h.send(STRANGER, "5"))
    assert "Самарканд · до 5\xa0000\xa0000 сум" in texts(await h.send(STRANGER, "5 000 000"))
    # a menu button pressed on the price step opens its section, it is not read as a price
    await h.click(STRANGER, "al:city:any.any")
    assert "Укажите цену" not in texts(await h.send(STRANGER, "📂 Мои объявления"))

    await h.click(cheap, "al:price:any.tashkent-1000000")
    await h.click(SELLER, "al:price:any.any-0")  # any club, city and price: still never their own listing
    other_club = 5  # Tashkent at any price, but only Ozone: a 1Fit membership is not for them
    await choose_lang(h, other_club, "ru")
    await h.click(other_club, "al:price:ozone.tashkent-0")

    await create_listing(h)  # Tashkent, 2 000 000 for the seller: 2 200 000 for buyers
    calls = await h.click(ADMIN, "ad:appr:1:0:")
    hits = [c for c in calls if "Новый абонемент по вашему запросу" in texts([c]) or "янги абонемент" in texts([c])]
    assert [c.chat_id for c in hits] == [BUYER]
    assert "Объявление №1" in texts(hits) and "2\xa0200\xa0000 сум" in texts(hits)
    assert h.button(BUYER, "Открыть объявление") == "card:1:0:"
    assert await h.repo.claim_alerts(1) == []  # published again after an edit: nobody hears twice

    # the price comes down to 900 000: the one who wanted it under 1 000 000 hears now, the others not again
    await h.repo.db.execute("UPDATE listings SET price=900000 WHERE id=1")
    h.repo.lowered.append(1)
    before = len(h.session.calls)
    assert await announce_lowered(h.dp["notifier"], Ctx(h.repo, I18n(), h.cfg, {"id": 0, "lang": "ru"})) == 1
    lowered = h.session.calls[before:]
    assert [c.chat_id for c in lowered] == [cheap] and "Цена снизилась" in texts(lowered)
    assert "900\xa0000 сум" in texts(lowered) and h.repo.take_lowered() == []

    # the same club and city again only change the price; deleting takes it off the list
    await h.click(BUYER, "al:price:1fit.tashkent-5000000")
    alerts_now = await h.repo.user_alerts(BUYER)
    assert [(a["club"], a["city"], a["max_price"]) for a in alerts_now] == [("1fit", "tashkent", 5_000_000)]
    assert "Выберите клуб, город и цену" in texts(await h.click(BUYER, f"al:del:{alerts_now[0]['id']}"))


async def test_alert_from_catalog_and_limit(h):
    await choose_lang(h, BUYER, "ru")
    await h.send(BUYER, "🏋️ Все абонементы")
    assert h.button(BUYER, "Сообщать о новых") == "al:new:"  # an empty catalog offers to tell when one appears
    for city in ("tashkent", "samarkand", "bukhara", "andijan", "namangan"):
        await h.click(BUYER, f"al:price:any.{city}-0")
    full = await h.click(BUYER, "al:price:any.fergana-0")
    assert "не больше 5 уведомлений" in texts(full) and len(await h.repo.user_alerts(BUYER)) == 5
    assert not [b for c in full for b in buttons_of(c) if "Добавить уведомление" in b.text]
    assert alerts(await h.click(BUYER, "al:price:any.moscow-0")) == ["Эта кнопка устарела. Откройте раздел заново."]


async def test_admin_hears_when_a_screenshot_cannot_be_opened(h, monkeypatch):
    """Telegram refuses a file id (another bot's, or a lost file): the admin is told, the good ones still come."""
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendMediaGroup, SendPhoto

    await choose_lang(h, SELLER, "uz")
    await create_listing(h)
    await h.click(SELLER, "sl:accept:")
    await h.click(SELLER, "sl:send:")
    await choose_lang(h, ADMIN, "ru")
    await h.repo.db.execute("UPDATE listings SET screenshots=? WHERE id=1", ('["good", "foreign"]',))
    await h.repo.db.commit()
    real = h.session.make_request

    async def refuse(bot, method, timeout=None):
        foreign = isinstance(method, SendMediaGroup) or (isinstance(method, SendPhoto) and method.photo == "foreign")
        if foreign:
            raise TelegramBadRequest(method=method, message="Bad Request: wrong file identifier/HTTP URL specified")
        return await real(bot, method, timeout)

    monkeypatch.setattr(h.session, "make_request", refuse)
    calls = await h.click(ADMIN, "ad:shot:1:0:")
    assert [c.photo for c in calls if isinstance(c, SendPhoto)] == ["good"]
    assert "Не удалось открыть скриншоты объявления №1: 1 из 2" in texts(calls)
