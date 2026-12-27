"""Notifications to users and admins, each in the recipient's own language."""
from __future__ import annotations

import html
import logging
import re
from typing import Callable

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.types import InlineKeyboardMarkup

from ..apple import Apple, Push
from ..repo import no_telegram
from .context import Ctx
from .ui import with_store

log = logging.getLogger(__name__)

Builder = Callable[[Ctx], tuple[str, InlineKeyboardMarkup | None]]
PushBuilder = Callable[[Ctx], Push]


def plain(text: str) -> str:
    """A bot text for a push: no tags, no emoji in front."""
    text = html.unescape(re.sub(r"<[^>]+>", "", text)).strip()
    return re.sub(r"^[^\w«№]+", "", text)


class Notifier:
    def __init__(self, bot: Bot, apple: Apple | None = None):
        self.bot, self.apple = bot, apple

    async def phones(self, ctx: Ctx, user_id: int, push: PushBuilder) -> bool:
        """The same news on the person's iPhones, in the app's language. True when at least one got it."""
        if self.apple is None or not self.apple.push_on:
            return False
        sent = False
        try:
            badge = await ctx.repo.offers_waiting(user_id) + await ctx.repo.deals_waiting(user_id)
            for d in await ctx.repo.app_devices(user_id):
                result = await self.apple.push(d["device"], bool(d["sandbox"]), push(ctx.for_lang(d["lang"], user_id)), badge)
                sent = sent or result == "ok"
                if result == "gone":
                    await ctx.repo.drop_app_device(d["device"])
        except Exception:  # noqa: BLE001 — a push never breaks what it tells about
            log.exception("push to user %s failed", user_id)
        return sent

    async def user(self, ctx: Ctx, user_id: int, build: Builder, push: PushBuilder | None = None) -> bool:
        """``push``: also sent to the person's iPhones, when they use the app. Those are the news the app shows too
        (prices, deals, alerts), so in the chat they offer it to whoever does not have it."""
        pushed = await self.phones(ctx, user_id, push) if push else False
        if no_telegram(user_id):
            return pushed
        row = await ctx.repo.get_user(user_id)
        target = ctx.for_lang(row["lang"] if row else None, user_id)
        text, markup = build(target)
        if push:
            markup = await with_store(target, markup)
        try:
            await self.bot.send_message(user_id, text, reply_markup=markup)
            return True
        except TelegramForbiddenError as e:  # blocked the bot: their listings go out of the catalog
            log.warning("notify user %s failed: %s", user_id, e)
            # Only a block or a deleted account. Someone who signed in on the website and never opened the chat
            # gets «bot can't initiate conversation»: they did not block anything, their listings stay.
            if "blocked" in e.message or "deactivated" in e.message:
                from .blocked import take_down
                await take_down(self, ctx, user_id)
            return pushed
        except TelegramAPIError as e:  # user blocked the bot, etc. — never break the flow
            log.warning("notify user %s failed: %s", user_id, e)
            return pushed

    async def users(self, ctx: Ctx, user_ids: list[int], build: Builder) -> None:
        for uid in dict.fromkeys(user_ids):
            await self.user(ctx, uid, build)

    async def admins(self, ctx: Ctx, build: Builder, skip: frozenset[int] = frozenset()) -> None:
        """``skip``: the admins who hear of it anyway, as a side of the thing."""
        langs = await ctx.repo.admins_langs(ctx.cfg.admin_ids)
        for admin_id, lang in langs.items():
            if admin_id in skip:
                continue
            text, markup = build(ctx.for_lang(lang, admin_id))
            try:
                await self.bot.send_message(admin_id, text, reply_markup=markup)
            except TelegramAPIError as e:
                log.warning("notify admin %s failed: %s", admin_id, e)
