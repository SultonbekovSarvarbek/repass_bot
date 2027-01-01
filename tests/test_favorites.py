"""The heart on a membership: kept per person, only for what buyers see, gone with the account."""
from .test_webapp import BUYER, SELLER, STRANGER, api, h, publish  # noqa: F401


async def ids(api, uid):  # noqa: F811
    _, data = await api.call("GET", "/api/favorites", uid)
    _, boot = await api.call("GET", "/api/bootstrap", uid)
    assert boot["favorites"] == [x["id"] for x in data["items"]]
    return boot["favorites"], data["gone"]


async def heart(api, uid, lid, on=True):  # noqa: F811
    return (await api.call("POST", f"/api/listings/{lid}/favorite", uid, {"on": on}))[0]


async def test_heart_on_and_off_is_the_persons_own(h, api):  # noqa: F811
    a, b = await publish(h, api), await publish(h, api)
    for lid in (b, a, a):  # twice is once
        assert await heart(api, BUYER, lid) == 200
    assert await ids(api, BUYER) == ([a, b], 0)  # the latest first
    assert await ids(api, STRANGER) == ([], 0)
    _, data = await api.call("GET", "/api/favorites", BUYER)
    assert not {"seller", "seller_phone", "seller_name", "screenshots"} & set(data["items"][0])
    assert await heart(api, BUYER, a, False) == 200
    assert await ids(api, BUYER) == ([b], 0)


async def test_a_listing_off_sale_is_counted_not_shown(h, api):  # noqa: F811
    lid = await publish(h, api)
    await heart(api, BUYER, lid)
    status, _ = await api.call("POST", f"/api/listings/{lid}/withdraw", SELLER)
    assert status == 200
    assert await ids(api, BUYER) == ([], 1)
    assert await heart(api, STRANGER, lid) == 404
    assert await heart(api, BUYER, lid, False) == 200  # taking it off still works
    assert await ids(api, BUYER) == ([], 0)


async def test_bad_requests(h, api):  # noqa: F811
    lid = await publish(h, api)
    assert await heart(api, BUYER, 999) == 404
    assert await heart(api, BUYER, lid, "yes") == 400
    assert await ids(api, BUYER) == ([], 0)


async def test_erased_with_the_account(h, api):  # noqa: F811
    lid = await publish(h, api)
    await heart(api, BUYER, lid)
    await h.repo.erase_account(BUYER)
    assert await h.repo.favorites(BUYER) == ([], 0)
