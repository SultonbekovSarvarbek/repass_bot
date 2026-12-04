"""The commission on top of the seller's price (the buyer pays it) and memberships sold month by month."""
from datetime import date, timedelta

from repass.money import add_fee, calc_commission, fee_inside, split_price
from repass.repo import DS, Repo, today_local
from repass.usage import installment_plan

from .harness import texts
from .test_safe import ADMIN, BUYER, OTHER, SELLER, agree, api, h  # noqa: F401 — fixtures shared with the safe deals
from .test_webapp import draft, repo_draft

END = (today_local() + timedelta(days=200)).isoformat()  # 7 months left


def test_commission_on_top_is_the_reverse_of_adding_it():
    assert add_fee(2_000_000, 15) == 2_300_000
    part = fee_inside(2_300_000, 15)
    assert (part.commission, part.net) == (300_000, 2_000_000)
    for own in (10_000, 123_457, 999_999, 2_000_001, 66_666_667):  # to the sum, whatever the price
        for percent in (10, 15, 30):
            assert fee_inside(add_fee(own, percent), percent).net == own
    assert split_price(2_300_000, 15, on_top=True).net == 2_000_000
    assert split_price(2_000_000, 15, on_top=False) == calc_commission(2_000_000, 15)  # listed before: out of the price


async def test_paid_month_by_month_the_commission_is_a_fixed_sum(tmp_path):
    """At once: the percent, already in the price. Month by month: 200 000 instead, paid to Repass at once,
    and then the seller's own price over the months left. Listings made before that keep their price."""
    repo = Repo(tmp_path / "inst.db", 15)
    today = date(2026, 12, 1)
    end = (today + timedelta(days=200)).isoformat()
    for own, total in ((1_000_000, 1_200_000), (3_000_000, 3_200_000)):
        listing = {"kind": "membership", "installment": 1, "fee_on_top": 1, "price": add_fee(own, 15), "end_date": end}
        plan = repo.installment(listing, today)
        assert plan == {"months": 7, "monthly": -(-own // 7), "total": total, "fee": 200_000}
        assert repo.split(listing).net == own  # paid at once: the percent, as before
        old = repo.installment({**listing, "fee_on_top": 0}, today)
        assert (old["total"], old["fee"], old["monthly"]) == (add_fee(own, 15), 0, -(-add_fee(own, 15) // 7))
        assert repo.installment({**listing, "installment": 0}, today) is None
        assert repo.installment({**listing, "kind": "promo"}, today) is None
    assert Repo(tmp_path / "x.db", 15, installment_fee=150_000).installment(listing, today)["total"] == 3_150_000


def test_monthly_payment_is_the_price_over_the_months_left():
    today = date(2026, 12, 1)
    # 2 000 000 for three months with 15% on top: 766 667 a month, as the buyer sees it
    plan = installment_plan(add_fee(2_000_000, 15), (today + timedelta(days=91)).isoformat(), today)
    assert plan == {"months": 3, "monthly": 766_667}
    assert plan["months"] * plan["monthly"] >= 2_300_000  # rounded up: never a sum short
    assert installment_plan(2_300_000, (today + timedelta(days=200)).isoformat(), today)["months"] == 7
    assert installment_plan(2_300_000, (today + timedelta(days=45)).isoformat(), today) is None  # under two months


async def test_safe_deal_takes_the_commission_out_of_a_price_listed_with_it(h):
    # the seller wanted 2 000 000: listed at 2 200 000 with the tests' 10% on top
    lid = await h.repo.create_listing(SELLER, "ru", {**repo_draft(), "city": "tashkent", "price": 2_200_000,
                                                     "fee_on_top": True})
    await h.repo.approve(lid, ADMIN)
    assert h.repo.split(await h.repo.get_listing(lid)).net == 2_000_000
    await agree(h, lid, price=2_200_000)
    confirm = texts(await h.click(BUYER, f"sd:new:{lid}"))
    assert "уже входит в цену" in confirm and "платит продавец" not in confirm
    deal = await h.repo.request_deal(lid, BUYER)
    assert (deal["price"], deal["commission_amount"], deal["seller_amount"]) == (2_200_000, 200_000, 2_000_000)
    # a lower price agreed on: the same share of it
    await agree(h, lid, buyer=OTHER, price=1_650_000)
    other = await h.repo.request_deal(lid, OTHER)
    assert (other["commission_amount"], other["seller_amount"], other["status"]) == (150_000, 1_500_000, DS.REQUESTED)

    old = await h.repo.create_listing(SELLER, "ru", {**repo_draft(), "city": "tashkent", "price": 2_200_000})
    await h.repo.approve(old, ADMIN)
    await agree(h, old, price=2_200_000)
    assert "платит продавец" in texts(await h.click(BUYER, f"sd:new:{old}"))  # listed before: the seller's commission
    deal = await h.repo.request_deal(old, BUYER)
    assert (deal["commission_amount"], deal["seller_amount"]) == (220_000, 1_980_000)


async def test_seller_offers_installments_in_the_chat_and_buyers_filter_by_them(h):
    await h.send(SELLER, "➕ Продать абонемент")
    await h.click(SELLER, "sl:kind:membership")
    await h.click(SELLER, "sl:club:1fit")
    await h.click(SELLER, "sl:city:tashkent")
    await h.send(SELLER, (today_local() + timedelta(days=200)).strftime("%d.%m.%Y"))
    await h.click(SELLER, "sl:freeze:no")
    await h.click(SELLER, "sl:bonus:0")
    await h.send(SELLER, "2 000 000")
    await h.click(SELLER, "sl:skip:")
    await h.click(SELLER, "sl:skip:")
    await h.send(SELLER, "Алишер")
    preview = texts(await h.send(SELLER, contact="+998901112233"))
    # the end of the form: what the platform takes in a safe deal
    assert "покупатель видит и платит: <b>2\xa0200\xa0000 сум</b>" in preview
    assert "комиссия Repass 10% при «Безопасной сделке»: 200\xa0000 сум" in preview
    assert "вы получаете: <b>2\xa0000\xa0000 сум</b>" in preview and "рассрочку" not in preview
    assert h.button(SELLER, "Оплата: только полная") == "sl:pay:"
    split = texts(await h.click(SELLER, "sl:pay:"))
    # one payment for every month left, the commission in it: 2 200 000 over 7 months
    # the commission of an installment is a fixed 200 000, paid to Repass at once; then the seller's own
    # 2 000 000 over 7 months. The seller reads it here, the buyer on the card
    inst = "сразу <b>200\xa0000 сум</b> — комиссия Repass, затем продавцу <b>285\xa0715 сум</b> в месяц, 7 мес. Всего 2\xa0200\xa0000 сум"
    assert inst in split
    assert "Если покупатель платит в рассрочку" in split and "платит Repass комиссию: <b>200\xa0000 сум</b> — вместо 10%" in split
    assert "вам платит по месяцам: 285\xa0715 сум × 7 мес." in split and "покупатель платит всего: 2\xa0200\xa0000 сум" in split
    assert h.button(SELLER, "Оплата: можно в рассрочку") == "sl:pay:"
    await h.click(SELLER, "sl:accept:")
    await h.click(SELLER, "sl:send:")
    listing = await h.repo.get_listing(1)
    assert (listing["price"], listing["fee_on_top"], listing["installment"]) == (2_200_000, 1, 1)
    await h.repo.approve(1, ADMIN)
    full = await h.repo.create_listing(SELLER, "ru", {**repo_draft(), "city": "tashkent", "price": 1_000_000})
    await h.repo.approve(full, ADMIN)

    lst = await h.send(BUYER, "🏋️ Все абонементы")
    assert "Найдено: 2" in texts(lst) and h.button(BUYER, "Оплата: любая") == "cat:0:..inst"
    only = await h.click(BUYER, "cat:0:..inst")
    assert "Найдено: 1" in texts(only) and "Оплата: в рассрочку" in texts(only)
    assert h.button(BUYER, "№1 · 1Fit") == "card:1:0:..inst" and h.button(BUYER, "Оплата: в рассрочку") == "cat:0:..full"
    assert inst in texts(await h.click(BUYER, "card:1:0:..inst"))
    rest = await h.click(BUYER, "cat:0:..full")
    assert "Найдено: 1" in texts(rest) and h.button(BUYER, f"№{full} · 1Fit") == f"card:{full}:0:..full"
    assert h.button(BUYER, "Оплата: только полная") == "cat:0:"  # and round to every listing again
    # the filter stays when a club or a city is picked
    assert "cat:0:tashkent..inst" in str([getattr(c, "reply_markup", None) for c in await h.click(BUYER, "cty:..inst")])
    assert "Найдено: 1" in texts(await h.click(BUYER, "cat:0:tashkent.1fit.inst"))


async def test_installments_and_own_price_in_the_mini_app(h, api):
    await h.repo.touch_user(ADMIN, "boss", "Boss")
    status, made = await api.call("POST", "/api/listings", SELLER, draft(end_date=END, installment=True))
    assert status == 201
    lid = made["id"]
    listing = await h.repo.get_listing(lid)
    assert (listing["price"], listing["fee_on_top"], listing["installment"]) == (2_200_000, 1, 1)
    _, mine = await api.call("GET", f"/api/listings/{lid}", SELLER)
    own = mine["listing"]
    assert (own["price"], own["own_price"], own["commission"], own["percent"]) == (2_200_000, 2_000_000, 200_000, 10)
    assert own["installment_on"] and own["installment"] == {"months": 7, "monthly": 285_715, "total": 2_200_000, "fee": 200_000}
    await h.repo.approve(lid, ADMIN)
    _, plain = await api.call("POST", "/api/listings", SELLER, draft(end_date=END, city="samarkand"))
    await h.repo.approve(plain["id"], ADMIN)
    _, promo = await api.call("POST", "/api/listings", SELLER, draft(  # a promo code is never paid month by month
        end_date=END, kind="promo", promo_code="FIT-1", tariff="Месяц", installment=True))
    assert not (await h.repo.get_listing(promo["id"]))["installment"]

    _, card = await api.call("GET", f"/api/listings/{lid}", BUYER)
    assert card["listing"]["installment"] == {"months": 7, "monthly": 285_715, "total": 2_200_000, "fee": 200_000} and card["listing"]["fee_on_top"]
    assert "own_price" not in card["listing"] and "commission" not in card["listing"]
    _, every = await api.call("GET", "/api/catalog", BUYER)
    assert every["total"] == 2 and every["pay"] == ""
    _, inst = await api.call("GET", "/api/catalog?pay=inst", BUYER)
    assert [i["id"] for i in inst["items"]] == [lid] and inst["pay"] == "inst"
    _, full = await api.call("GET", "/api/catalog?pay=full", BUYER)
    assert [i["id"] for i in full["items"]] == [plain["id"]] and full["items"][0]["installment"] is None
    assert (await api.call("GET", "/api/catalog?pay=hack", BUYER))[1]["total"] == 2

    # edited: the form sends the seller's own price again, the commission stays on top
    status, _ = await api.call("PUT", f"/api/listings/{lid}", SELLER, draft(end_date=END, price="1 000 000"))
    assert status == 200
    edited = await h.repo.get_listing(lid)
    assert (edited["price"], edited["fee_on_top"], edited["installment"]) == (1_100_000, 1, 0)
    # a listing made before the commission went on top keeps its price as typed
    old = await h.repo.create_listing(SELLER, "ru", {**repo_draft(), "city": "tashkent"})
    status, _ = await api.call("PUT", f"/api/listings/{old}", SELLER, draft(end_date=END, price="1 000 000"))
    kept = await h.repo.get_listing(old)
    assert status == 200 and (kept["price"], kept["fee_on_top"]) == (1_000_000, 0)
    boot = (await api.call("GET", "/api/bootstrap", SELLER))[1]["texts"]
    assert {"app.sell.fee_own", "app.catalog.pay_inst", "app.inst.plan", "app.safe.hint_top"} <= set(boot)
