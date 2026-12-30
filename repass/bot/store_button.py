"""«Download in the App Store» as the last button under every message of the bot.

It is added where messages leave for Telegram, so a new message has it without asking. Left as they are:
- a person with an Android, or already signed in to the iPhone app, or signing in to it right now;
- the first message, while the language is not chosen; group chats;
- a message with a keyboard in place of the phone's one (or removing it): Telegram takes one or the other;
- an invoice: only the button to pay.
"""
from __future__ import annotations

import logging
from typing import Any

from aiogram import Bot
from aiogram.client.session.middlewares.base import BaseRequestMiddleware, NextRequestMiddlewareType
from aiogram.methods import (
    EditMessageCaption,
    EditMessageReplyMarkup,
    EditMessageText,
    SendDocument,
    SendMessage,
    SendPhoto,
    TelegramMethod,
)
from aiogram.types import InlineKeyboardMarkup

from ..config import Config
from ..i18n import I18n
from ..repo import Repo
from .context import Ctx
from .ui import APP_LOGIN_PATH, kb, store_rows

log = logging.getLogger(__name__)

WITH_BUTTONS = (SendMessage, SendPhoto, SendDocument, EditMessageText, EditMessageCaption, EditMessageReplyMarkup)


class StoreButton(BaseRequestMiddleware):
    def __init__(self, repo: Repo, i18n: I18n, cfg: Config):
        self.repo, self.i18n, self.cfg = repo, i18n, cfg

    async def __call__(self, make_request: NextRequestMiddlewareType, bot: Bot, method: TelegramMethod) -> Any:
        if self.cfg.app_store_url and isinstance(method, WITH_BUTTONS):
            try:
                method = await self._with_store(method)
            except Exception:  # noqa: BLE001 — the message matters more than the button
                log.exception("no App Store button")
        return await make_request(bot, method)

    async def _with_store(self, method: TelegramMethod) -> TelegramMethod:
        chat, markup = method.chat_id, method.reply_markup
        if not isinstance(chat, int) or chat <= 0 or not isinstance(markup, InlineKeyboardMarkup | None):
            return method
        rows = markup.inline_keyboard if markup else []
        urls = [b.url for row in rows for b in row if b.url]
        if self.cfg.app_store_url in urls or any(APP_LOGIN_PATH in u for u in urls):
            return method
        user = await self.repo.get_user(chat)
        if not user or not user["lang"] or await self.repo.has_app(chat):
            return method
        store = store_rows(Ctx(self.repo, self.i18n, self.cfg, user))
        return method.model_copy(update={"reply_markup": kb(*rows, *store)}) if store else method
