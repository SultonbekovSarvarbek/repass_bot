"""«Download in the App Store»: the last button under every message, once, and not where it does not belong."""
import pytest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardRemove

from .harness import Harness, buttons_of

UID, GROUP = 100, -100500


@pytest.fixture
async def h(tmp_path):
    harness = await Harness(tmp_path / "bot.db").start()
    yield harness
    await harness.stop()


def stores(h, call):
    return [i for i, b in enumerate(buttons_of(call)) if getattr(b, "url", None) == h.cfg.app_store_url]


async def test_under_every_message(h):
    first = await h.send(UID, "/start")
    assert not stores(h, first[-1])  # the language is not chosen yet
    await h.click(UID, "lang:uz")

    await h.bot.send_message(UID, "x")
    assert stores(h, h.to(UID)[-1]) == [0] and "App Store" in buttons_of(h.to(UID)[-1])[0].text
    own = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="A", callback_data="a")]])
    await h.bot.send_photo(UID, "file", reply_markup=own)
    assert stores(h, h.to(UID)[-1]) == [1] and len(own.inline_keyboard) == 1  # last; the given keyboard is not changed
    await h.bot.edit_message_reply_markup(chat_id=UID, message_id=1, reply_markup=None)
    assert stores(h, h.to(UID)[-1]) == [0]  # the other buttons go, this one stays
    await h.bot.edit_message_reply_markup(chat_id=UID, message_id=1, reply_markup=h.to(UID)[-1].reply_markup)
    assert stores(h, h.to(UID)[-1]) == [0]  # never twice

    await h.bot.send_message(UID, "x", reply_markup=ReplyKeyboardRemove())
    assert isinstance(h.to(UID)[-1].reply_markup, ReplyKeyboardRemove)
    await h.bot.send_message(GROUP, "x")
    assert h.to(GROUP)[-1].reply_markup is None
    login = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Back", url="https://a.uz/app/login#123")]])
    await h.bot.send_message(UID, "code", reply_markup=login)
    assert not stores(h, h.to(UID)[-1])  # signing in to the app: it is there already

    await h.repo.app_session_new(UID, "uz")
    await h.bot.send_message(UID, "x")
    assert h.to(UID)[-1].reply_markup is None  # uses the app


async def test_no_link_no_button_and_a_failure_does_not_stop_the_message(h, monkeypatch):
    await h.send(UID, "/start")
    await h.click(UID, "lang:ru")

    async def broken(_):
        raise RuntimeError
    monkeypatch.setattr(h.repo, "has_app", broken)
    await h.bot.send_message(UID, "still sent")
    assert h.to(UID)[-1].text == "still sent"
    monkeypatch.undo()
    object.__setattr__(h.cfg, "app_store_url", "")
    await h.bot.send_message(UID, "x")
    assert h.to(UID)[-1].reply_markup is None
