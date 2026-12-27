"""Paid promotion: placing a listing is free, a seller pays for the TOP, raises and VIP."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from aiohttp.test_utils import TestClient, TestServer

from repass import boost, payme
from repass.config import load_config
from repass.i18n import I18n
from repass.repo import LS, Repo, RepoError
from repass.webapp.server import create_webapp

from .harness import Harness, alerts, texts
from .test_payme import KEY, Rpc
from .test_webapp import ADMIN, BUYER, SELLER, STRANGER, Api, publish


@pytest.fixture
async def h(tmp_path):
    harness = await Harness(tmp_path / "boost.db").start()
    await harness.repo.touch_user(ADMIN, "admin", "Admin")
    for uid in (ADMIN, SELLER):
        await harness.repo.set_lang(uid, "ru")
    yield harness
    await harness.stop()


@pytest.fixture
async def api(h):
    app = create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"])
    async with TestClient(TestServer(app)) as client:
        yield Api(client, h.cfg.bot_token)


async def catalog_ids(api, query=""):
    _, cat = await api.call("GET", "/api/catalog" + query, BUYER)
    return [i["id"] for i in cat["items"]], cat


# ------------------------------------------------------------------ the price list
def test_prices_are_the_ones_on_the_price_list():
    assert {c: i.price for c, i in boost.ITEMS.items()} == {
        "start": 48_600, "fast": 96_700, "turbo": 290_700,
        "top7": 86_000, "top30": 248_500, "bump7": 29_300, "vip7": 191_100}
    assert boost.effects(["turbo"]) == {"top_days": 30, "bumps": 9, "vip_days": 7}
    assert boost.effects(["fast"]) == {"top_days": 7, "bumps": 3, "vip_days": 0}
    assert boost.total(["top7", "bump7", "vip7"]) == 86_000 + 29_300 + 191_100


@pytest.mark.parametrize("items", [[], None, "fast", ["nope"], ["fast", "top7"], ["start", "fast"], ["top7", "top30"], [1]])
def test_an_order_is_one_pack_or_separate_services(items):
    with pytest.raises(boost.BoostError):
        boost.parse(items)


def test_placing_is_paid_by_default_and_free_with_a_zero(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "42:TEST")
    monkeypatch.delenv("LISTING_FEE", raising=False)
    monkeypatch.setenv("FEE_MANUAL", "1")
    cfg = load_config()
    assert cfg.listing_fee == 30_000 and cfg.fee_enabled  # 30 000 сум once, taken by the operator here
    monkeypatch.setenv("LISTING_FEE", "0")
    cfg = load_config()
    assert cfg.listing_fee == 0 and not cfg.fee_enabled


async def test_listings_that_waited_for_the_fee_go_to_moderation_once(tmp_path):
    from .test_core import draft
    repo = Repo(tmp_path / "old.db", 0)
    await repo.connect()
    await repo.touch_user(1, "seller", "Seller")
    await repo.touch_user(99, "admin", "Admin")
    unpaid = await repo.create_listing(1, "ru", draft(), fee=30_000)
    paid = await repo.create_listing(1, "ru", draft(), fee=30_000)
    await repo.pay_fee_manually(paid, 99, 30_000)
    assert (await repo.get_listing(unpaid))["status"] == LS.UNPAID
    await repo.close()

    repo = Repo(tmp_path / "old.db", 0, free_placement=True)
    await repo.connect()
    try:
        listing = await repo.get_listing(unpaid)
        assert listing["status"] == LS.PENDING and not Repo.fee_due(listing)
        assert (await repo.get_listing(paid))["fee_paid_at"]  # the «Checked» badge stays
    finally:
        await repo.close()


# ------------------------------------------------------------------ what a paid order does
async def test_top_goes_above_the_ordinary_ones_and_ends(h, api):
    first = await publish(h, api)
    second = await publish(h, api)
    assert (await catalog_ids(api))[0] == [second, first]

    order = await h.repo.create_boost(first, SELLER, ["start"])
    assert order["amount"] == 48_600 and order["status"] == "pending"
    assert (await catalog_ids(api))[0] == [second, first]  # not paid: nothing changes
    order, listing, fresh = await h.repo.pay_boost(order["id"], "c-1")
    assert fresh and order["status"] == "paid"
    ids, cat = await catalog_ids(api)
    assert ids == [first, second] and [i["top"] for i in cat["items"]] == [True, False]
    until = datetime.fromisoformat(listing["top_until"])
    assert timedelta(days=2, hours=23) < until - datetime.now(timezone.utc) <= timedelta(days=3)
    # the same payment reported again changes nothing
    _, again, fresh = await h.repo.pay_boost(order["id"], "c-1")
    assert not fresh and again["top_until"] == listing["top_until"]
    # a second order adds its days to what is still running
    more = await h.repo.create_boost(first, SELLER, ["top7"])
    _, listing, _ = await h.repo.pay_boost(more["id"], "c-2")
    assert datetime.fromisoformat(listing["top_until"]) == until + timedelta(days=7)

    await h.repo.db.execute("UPDATE listings SET top_until=? WHERE id=?", ("2020-01-01T00:00:00+00:00", first))
    ids, cat = await catalog_ids(api)
    assert ids == [second, first] and not any(i["top"] for i in cat["items"])  # over: an ordinary one again


async def test_a_raise_a_day_puts_the_listing_first_among_the_ordinary(h, api):
    old = await publish(h, api)
    new = await publish(h, api)
    top = await publish(h, api)
    _, _, _ = await h.repo.pay_boost((await h.repo.create_boost(top, SELLER, ["top7"]))["id"], "c-top")
    await h.repo.db.execute("UPDATE listings SET published_at='2026-01-01T00:00:00+00:00' WHERE id=?", (old,))
    await h.repo.db.execute("UPDATE listings SET published_at='2026-06-01T00:00:00+00:00' WHERE id=?", (new,))
    await h.repo.db.execute("UPDATE listings SET fee_paid_at=published_at")  # all placed for the fee: by date alone
    assert (await catalog_ids(api))[0] == [top, new, old]

    order = await h.repo.create_boost(old, SELLER, ["bump7"])
    _, listing, _ = await h.repo.pay_boost(order["id"], "c-bump")
    assert listing["bumps_left"] == 6 and listing["bump_at"]  # the first raise is at once
    assert (await catalog_ids(api))[0] == [top, old, new]     # first of the ordinary, under the TOP

    now = datetime.now(timezone.utc)
    assert await h.repo.bump_due(now) == 0  # the next one is a day away
    await h.repo.db.execute("UPDATE listings SET sort_at='2026-01-02T00:00:00+00:00' WHERE id=?", (old,))
    assert (await catalog_ids(api))[0] == [top, new, old]  # others were published since
    assert await h.repo.bump_due(now + timedelta(hours=25)) == 1
    listing = await h.repo.get_listing(old)
    assert listing["bumps_left"] == 5 and (await catalog_ids(api))[0] == [top, old, new]  # raised again
    for day in range(2, 12):
        await h.repo.bump_due(now + timedelta(days=day, hours=1))
    listing = await h.repo.get_listing(old)
    assert listing["bumps_left"] == 0 and listing["bump_at"] is None  # seven and no more


async def test_a_raise_lifts_a_free_listing_above_the_checked_and_the_sold(h, api):
    """Placed for free, then «Raise 7 times»: it stood below every sold one, where nobody saw the raise."""
    free, other, checked, sold = [await publish(h, api) for _ in range(4)]
    await h.repo.db.execute("UPDATE listings SET fee_amount=30000, fee_paid_at=published_at WHERE id=?", (checked,))
    await h.repo.mark_sold(sold, SELLER)
    assert (await catalog_ids(api))[0] == [checked, sold, other, free]

    order = await h.repo.create_boost(free, SELLER, ["bump7"])
    await h.repo.db.execute("UPDATE listings SET published_at='2026-01-01T00:00:00+00:00'")
    await h.repo.pay_boost(order["id"], "c-free")
    ids, cat = await catalog_ids(api)
    assert ids == [free, checked, sold, other]
    assert not next(i for i in cat["items"] if i["id"] == free)["verified"]  # the badge is still for the paid placing

    ago = lambda hours: (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    await h.repo.db.execute("UPDATE listings SET bumps_left=0, bump_at=NULL, sort_at=? WHERE id=?", (ago(23), free))
    assert (await catalog_ids(api))[0][0] == free  # the last raise holds for its day
    await h.repo.db.execute("UPDATE listings SET sort_at=? WHERE id=?", (ago(25), free))
    assert (await catalog_ids(api))[0] == [checked, sold, free, other]


async def test_vip_block_is_shown_whatever_the_filter(h, api):
    plain = await publish(h, api)
    vip = await publish(h, api, uid=STRANGER, city="samarkand")
    await h.repo.pay_boost((await h.repo.create_boost(vip, STRANGER, ["turbo"]))["id"], "c-vip")
    ids, cat = await catalog_ids(api, "?city=tashkent")
    assert ids == [plain] and [i["id"] for i in cat["vip"]] == [vip] and cat["vip"][0]["vip"]
    listing = await h.repo.get_listing(vip)
    assert listing["top_until"] and listing["vip_until"] and listing["bumps_left"] == 8
    _, cat = await api.call("GET", "/api/catalog?offset=1", BUYER)
    assert cat["vip"] == []  # with the first page only
    await h.repo.mark_sold(vip, STRANGER)
    assert (await catalog_ids(api))[1]["vip"] == []  # sold: out of the block


async def test_only_the_seller_promotes_and_only_a_listing_in_the_catalog(h, api):
    status, data = await api.call("POST", "/api/listings", SELLER, __import__("tests.test_webapp", fromlist=["draft"]).draft())
    waiting = data["id"]
    assert (await h.repo.get_listing(waiting))["status"] == LS.PENDING  # free: straight to moderation
    status, body = await api.call("POST", f"/api/listings/{waiting}/boost", SELLER, {"items": ["fast"]})
    assert status == 409
    live = await publish(h, api)
    assert (await api.call("POST", f"/api/listings/{live}/boost", STRANGER, {"items": ["fast"]}))[0] == 404
    assert (await api.call("POST", f"/api/listings/{live}/boost", SELLER, {"items": ["fast", "top7"]}))[0] == 400
    assert (await api.call("POST", f"/api/listings/{live}/boost", SELLER, {})) [0] == 400
    with pytest.raises(RepoError):
        await h.repo.create_boost(live, STRANGER, ["fast"])


# ------------------------------------------------------------------ paying: the operator, Telegram, Payme
async def test_mini_app_order_paid_to_the_operator_is_confirmed_by_an_admin(h, api):
    lid = await publish(h, api)
    await h.repo.set_lang(SELLER, "ru")
    _, boot = await api.call("GET", "/api/bootstrap", SELLER)
    assert boot["vars"]["fee"] == 0 and boot["vars"]["pay_mode"] == "manual"
    assert [p["code"] for p in boot["vars"]["boost"]["packs"]] == ["start", "fast", "turbo"]
    _, mine = await api.call("GET", f"/api/listings/{lid}", SELLER)
    assert mine["listing"]["can_boost"] and mine["listing"]["boost"] == {"top_until": None, "vip_until": None, "bumps_left": 0}

    status, res = await api.call("POST", f"/api/listings/{lid}/boost", SELLER, {"items": ["top30", "bump7"]})
    assert status == 200 and res["mode"] == "manual" and res["url"] is None and res["amount"] == 277_800
    assert "277\xa0800 сум" in h.texts_to(ADMIN) and "ТОП на 30 дней, Поднять 7 раз" in h.texts_to(ADMIN)
    confirm = h.button(ADMIN, "Оплата 277\xa0800 сум получена")
    assert alerts(await h.click(SELLER, confirm))  # not an admin: nothing happens
    assert (await h.repo.boost_order(res["order"]))["status"] == "pending"
    assert "Подтвердить оплату" in texts(await h.click(ADMIN, confirm))
    await h.click(ADMIN, confirm.replace("bs:paid:", "bs:paid!:"))

    listing = await h.repo.get_listing(lid)
    assert listing["top_until"] and listing["bumps_left"] == 6
    said = h.texts_to(SELLER)
    assert "Продвижение объявления №%d включено" % lid in said and "ТОП до" in said and "Осталось поднятий: 6" in said
    assert alerts(await h.click(ADMIN, confirm.replace("bs:paid:", "bs:paid!:")))  # pressed twice: already paid
    _, mine = await api.call("GET", f"/api/listings/{lid}", SELLER)
    assert mine["listing"]["boost"]["top_until"] and mine["listing"]["top"]


async def test_bot_menu_and_a_telegram_invoice(tmp_path):
    h = await Harness(tmp_path / "tg.db", payment_token="CLICK:TEST").start()
    try:
        from .test_core import draft
        await h.repo.touch_user(SELLER, "user1", "Name1")
        await h.repo.set_lang(SELLER, "ru")
        lid = await h.repo.create_listing(SELLER, "ru", draft())
        await h.click(SELLER, f"my:open:{lid}:0")
        with pytest.raises(AssertionError):
            h.button(SELLER, "Продвинуть")  # not in the catalog yet
        await h.repo.approve(lid, ADMIN)
        await h.click(SELLER, f"my:open:{lid}:0")
        menu = texts(await h.click(SELLER, h.button(SELLER, "Продвинуть")))
        assert "Платные услуги помогают продать быстрее" in menu and "Быстрая продажа" in menu and "96\xa0700 сум" in menu

        out = await h.click(SELLER, h.button(SELLER, "Турбо продажа"))
        invoice = next(c for c in out if type(c).__name__ == "SendInvoice")
        assert invoice.payload == "boost:1" and invoice.prices[0].amount == 290_700 * 100
        # Telegram asks before it takes the money: the wrong sum or somebody else is refused
        assert (await h.pre_checkout(SELLER, "boost:1", 290_700 * 100))[0].ok
        assert not (await h.pre_checkout(SELLER, "boost:1", 100))[0].ok
        assert not (await h.pre_checkout(STRANGER, "boost:1", 290_700 * 100))[0].ok
        await h.pay(SELLER, "boost:1", 290_700 * 100, charge="tg-9")
        listing = await h.repo.get_listing(lid)
        assert listing["top_until"] and listing["vip_until"] and listing["bumps_left"] == 8
        assert "VIP до" in h.texts_to(SELLER)
        assert not (await h.pre_checkout(SELLER, "boost:1", 290_700 * 100))[0].ok  # paid already
        card = texts(await h.click(SELLER, f"my:open:{lid}:0"))
        assert "ТОП до" in card and "Осталось поднятий: 8" in card
        # in the bot's catalog: the VIP block and the TOP mark
        await h.send(STRANGER, "/start")
        await h.repo.set_lang(STRANGER, "ru")
        out = await h.click(STRANGER, "cat:0:")
        labels = [b.text for c in out for b in __import__("tests.harness", fromlist=["buttons_of"]).buttons_of(c)]
        assert any(t.startswith("⭐ VIP · ") for t in labels) and any(t.startswith("🔝 ") for t in labels)
    finally:
        await h.stop()


async def test_payme_takes_a_promotion_order(tmp_path):
    h = Harness(tmp_path / "payme.db")
    h.cfg = replace(h.cfg, payme_merchant_id="m-123", payme_key=KEY)
    await h.start()
    try:
        app = create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"])
        async with TestClient(TestServer(app)) as client:
            api, rpc = Api(client, h.cfg.bot_token), Rpc(client)
            lid = await publish(h, api)
            status, res = await api.call("POST", f"/api/listings/{lid}/boost", SELLER, {"items": ["fast"]})
            assert status == 200 and res["mode"] == "payme" and res["url"].startswith("https://")
            account = {h.cfg.payme_account: str(payme.boost_account(res["order"]))}
            tiyin = 96_700 * 100
            assert await rpc.err("CheckPerformTransaction", amount=tiyin + 1, account=account) == payme.E_AMOUNT
            assert await rpc.err("CheckPerformTransaction", amount=tiyin,
                                 account={h.cfg.payme_account: str(payme.BOOST_BASE + 999)}) == payme.E_NO_ORDER
            assert (await rpc.ok("CheckPerformTransaction", amount=tiyin, account=account))["allow"] is True
            await rpc.ok("CreateTransaction", id="p-1", time=payme.now_ms(), amount=tiyin, account=account)
            assert (await h.repo.get_listing(lid))["top_until"] is None  # created is not paid
            done = await rpc.ok("PerformTransaction", id="p-1")
            assert done["state"] == payme.PERFORMED
            listing = await h.repo.get_listing(lid)
            assert listing["top_until"] and listing["bumps_left"] == 2
            assert (await h.repo.boost_order(res["order"]))["charge_id"] == "payme:p-1"
            assert "Продвижение объявления №%d включено" % lid in h.texts_to(SELLER)
            assert (await rpc.ok("PerformTransaction", id="p-1"))["perform_time"] == done["perform_time"]  # twice: once
            assert await rpc.err("CheckPerformTransaction", amount=tiyin, account=account) == payme.E_NOT_PAYABLE
            # the money goes back: the order is marked, the admins hear
            await rpc.ok("CancelTransaction", id="p-1", reason=5)
            assert (await h.repo.boost_order(res["order"]))["status"] == "refunded"
            assert "возвращена" in h.texts_to(ADMIN)
    finally:
        await h.stop()
