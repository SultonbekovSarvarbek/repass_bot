"""The chat opens after the Mini App: the phone is known and the number is left."""
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient, TestServer

from repass.i18n import I18n
from repass.webapp.server import create_webapp

from .harness import Harness, buttons_of, text_of
from .test_webapp import Api

UID, OTHER, ADMIN = 100, 200, 900
APP = "https://app.example.com/"


@pytest.fixture
async def h(tmp_path):
    harness = await Harness(tmp_path / "bot.db").start()
    object.__setattr__(harness.cfg, "webapp_url", APP)
    for uid in (UID, ADMIN):
        await harness.send(uid, "/start")
        await harness.click(uid, "lang:ru")
    yield harness
    await harness.stop()


@pytest.fixture
async def api(h):
    async with TestClient(TestServer(create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"]))) as client:
        yield Api(client, h.cfg.bot_token)


def shared(token, uid, phone="998901112233"):
    """What tg.requestContact hands to the page."""
    f = {"auth_date": str(int(time.time())), "contact": json.dumps({"user_id": uid, "phone_number": phone, "first_name": "A"})}
    key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    f["hash"] = hmac.new(key, "\n".join(f"{k}={f[k]}" for k in sorted(f)).encode(), hashlib.sha256).hexdigest()
    return urlencode(f)


def links(call):
    return [b.web_app.url if b.web_app else b.url for b in buttons_of(call)]


async def test_an_unknown_phone_is_sent_to_the_mini_app(h):
    said = (await h.send(UID, "привет"))[-1]
    assert "поделитесь номером" in text_of(said) and links(said) == [APP, h.cfg.app_store_url]
    assert links((await h.click(UID, "of:acc:7"))[-1])[0] == APP + "?offer=7"
    assert links((await h.click(UID, "of:bid:3"))[-1])[0] == APP + "?listing=3"
    assert links((await h.click(UID, "sd:acc:4"))[-1])[0] == APP + "?deal=4"
    assert links((await h.click(UID, "card:5:0:"))[-1])[0] == APP + "?listing=5"
    assert links((await h.click(UID, "my:open:5:0"))[-1])[0] == APP
    assert links((await h.send(UID, "/offers"))[-1])[0] == APP
    assert "поделитесь номером" in text_of((await h.send(UID, "/start"))[-1])


async def test_what_is_never_closed(h):
    assert "@s_sarvar" in text_of((await h.send(UID, "/support"))[-1])
    login, _ = await h.repo.app_login_start()
    assert "Код для входа" in text_of((await h.send(UID, "/start login_" + login))[-1])
    for data in ("ml:off", "bs:menu:1:", "nu:off:1", "my:pay:1:0"):  # a bill, «don't send»
        assert not any("👋" in text_of(c) for c in await h.click(UID, data)), data
    assert "👋" not in text_of((await h.send(ADMIN, "/admin"))[-1])
    await h.repo.fsm_set_state(f"42:{UID}:{UID}:0::default", "SellForm:price")  # a form half filled in goes on
    assert "👋" not in text_of((await h.send(UID, "abc"))[-1])


async def test_android_opens_the_chat_and_has_no_app_store(h, api):
    status, b = await api.call("GET", "/api/bootstrap?device=android", UID)
    assert status == 200 and b["user"]["phone"] == "" and not b["has_app"]
    assert "👋" in text_of((await h.send(UID, "/offers"))[-1])  # the number is still to be left
    _, got = await api.call("POST", "/api/phone", UID, {"response": shared(h.cfg.bot_token, UID)})
    assert got == {"phone": "+998901112233"}
    said = (await h.send(UID, "/offers"))[-1]
    assert "👋" not in text_of(said) and h.cfg.app_store_url not in links(said)
    assert h.cfg.app_store_url not in links((await h.send(UID, "/support"))[-1])
    await api.call("GET", "/api/bootstrap?device=desktop", UID)  # a computer does not hide the phone
    assert (await h.repo.get_user(UID))["device"] == "android"
    assert await h.repo.device_stats(exclude=frozenset({ADMIN})) == {"ios": 0, "android": 1, "desktop": 0, "unknown": 0, "phones": 1}
    assert "Android: 1" in "".join(text_of(c) for c in await h.click(ADMIN, "ad:stats:0:0:"))


async def test_an_iphone_is_offered_the_app_first(h, api):
    await api.call("GET", "/api/bootstrap?device=ios", UID)
    await h.send(UID, contact="998901112233")
    said = (await h.click(UID, "of:acc:7"))[-1]
    assert "У вас iPhone" in text_of(said) and links(said) == [h.cfg.app_store_url, APP + "?offer=7"]
    await h.repo.app_session_new(UID, "ru")
    assert (await api.call("GET", "/api/bootstrap?device=ios", UID))[1]["has_app"]


async def test_only_ones_own_number(h, api):
    token = h.cfg.bot_token
    for bad in (shared(token, OTHER), shared("1:X", UID), "junk", "", shared(token, UID).replace("99890", "99891")):
        assert (await api.call("POST", "/api/phone", UID, {"response": bad}))[1] == {"phone": ""}
    status, err = await api.call("POST", "/api/phone", UID, {"phone": "12"})
    assert status == 400 and err["field"] == "phone"
    assert (await api.call("POST", "/api/phone", UID, {"phone": "90 111 22 33"}))[1] == {"phone": "+998901112233"}
    await h.send(UID, contact="998907778899")  # shared in the chat: the bot's own way to learn it
    assert (await api.call("POST", "/api/phone", UID, {}))[1] == {"phone": "+998907778899"}
    await api.call("GET", "/api/bootstrap?device=toaster", UID)
    assert (await h.repo.get_user(UID))["device"] is None


async def test_the_people_already_in_the_iphone_app_are_known_after_the_update(h):
    await h.repo.app_session_new(UID, "ru")
    await h.repo.db.execute("ALTER TABLE users DROP COLUMN device")
    await h.repo._migrate()
    assert (await h.repo.get_user(UID))["device"] == "ios" and (await h.repo.get_user(ADMIN))["device"] is None
