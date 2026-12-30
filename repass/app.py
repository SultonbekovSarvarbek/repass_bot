"""Builds the dispatcher. Kept separate from __main__ so tests can drive it without a real token."""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    MenuButtonDefault,
    MenuButtonWebApp,
    WebAppInfo,
)

from . import ocr
from .apple import Apple
from .config import Config, load_config
from .i18n import I18n
from .price_watch import PriceWatcher, next_run
from .repo import TZ, Repo
from .storage import SQLiteStorage
from .bot.alerts import announce_lowered
from .bot.context import Ctx
from .bot.offers import announce_reminders, announce_swept
from .bot.partner_orders import announce_swept as announce_swept_sales
from .bot.safe import announce_swept as announce_swept_deals
from .bot.mailing import announce_mailing
from .bot.views import announce_views
from .bot.nutrition import announce_renew_reminders, announce_trial_followups, run_renewals
from . import nutrition as nutr
from . import partners, sportfit
from .bot.handlers import build_router
from .bot.middlewares import ContextMiddleware
from .bot.notify import Notifier
from .bot.store_button import StoreButton
from .webapp.server import start_webapp

log = logging.getLogger(__name__)


def create_dispatcher(repo: Repo, i18n: I18n, cfg: Config, bot: Bot) -> Dispatcher:
    bot.session.middleware(StoreButton(repo, i18n, cfg))
    dp = Dispatcher(storage=SQLiteStorage(repo))
    mw = ContextMiddleware(repo, i18n, cfg)
    dp.message.outer_middleware(mw)
    dp.callback_query.outer_middleware(mw)
    dp.pre_checkout_query.outer_middleware(mw)
    dp.my_chat_member.outer_middleware(mw)
    dp["notifier"] = Notifier(bot, Apple(cfg))
    dp["price_watcher"] = PriceWatcher(repo, i18n, cfg, dp["notifier"])
    dp.include_router(build_router())
    return dp


async def setup_bot_profile(bot: Bot, i18n: I18n, cfg: Config) -> None:
    """Commands and descriptions in both languages. Failures here never stop the bot."""
    try:
        for lang_code, lang in (("ru", "ru"), ("uz", "uz"), (None, "ru")):
            commands = [
                BotCommand(command="start", description=i18n.t(lang, "menu.hint").replace(" 👇", "")),
                BotCommand(command="support", description=i18n.t(lang, "menu.support")[2:].strip()),
            ]
            commands.insert(1, BotCommand(command="offers", description=i18n.t(lang, "offer.cmd")))
            if not cfg.webapp_enabled:  # with the Mini App on, alerts are set up there
                commands.insert(1, BotCommand(command="alerts", description=i18n.t(lang, "alert.cmd")))
            if cfg.webapp_enabled:
                commands.insert(1, BotCommand(command="app", description=i18n.t(lang, "app.cmd")))
            await bot.set_my_commands(commands, scope=BotCommandScopeDefault(), language_code=lang_code)
        for admin_id in cfg.admin_ids:
            await bot.set_my_commands(
                [BotCommand(command="admin", description="Admin"),
                 BotCommand(command="panel", description="Admin panel: sign in"),
                 BotCommand(command="prices", description="1Fit prices"),
                 BotCommand(command="askprice", description="Ask sellers to update prices"),
                 BotCommand(command="promote", description="Ask sellers to promote their listings"),
                 BotCommand(command="start", description="Menu")],
                scope=BotCommandScopeChat(chat_id=admin_id),
            )
        # The button next to the message field opens the Mini App (or goes back to the default one).
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="Repass", web_app=WebAppInfo(url=cfg.webapp_url))
            if cfg.webapp_enabled else MenuButtonDefault()
        )
    except Exception as e:  # noqa: BLE001
        log.warning("could not set bot commands: %s", e)


REPRICE_AT = [(0, 10)]  # every day just after midnight in Tashkent


async def reprice_daily(repo: Repo, i18n: I18n, cfg: Config, notifier: Notifier) -> None:
    """Automatic prices follow the days left: a membership listed today is worth less in a month."""
    from datetime import datetime
    while True:
        try:
            changed = await repo.reprice()
            # a listing that got cheaper now fits someone's alert: they hear about it
            told = await announce_lowered(notifier, Ctx(repo, i18n, cfg, {"id": 0, "lang": "ru"}))
            log.info("repriced %d listings, %d price alerts sent", changed, told)
        except Exception:  # noqa: BLE001 — a failed run must not stop tomorrow's
            log.exception("reprice failed")
        at = next_run(datetime.now(TZ), REPRICE_AT)
        await asyncio.sleep(max(60.0, (at - datetime.now(TZ)).total_seconds()))


VIEWS_AT = [(12, 0)]  # at noon in Tashkent: not a message to wake up to


async def views_daily(repo: Repo, i18n: I18n, cfg: Config, notifier: Notifier) -> None:
    """Every three days everyone gets the mailing (``bot/mailing.py``); a seller it does not go to hears how many times
    the listing was looked at. Checked once a day, at noon — never right after a restart, which may come at night."""
    from datetime import datetime
    while True:
        at = next_run(datetime.now(TZ), VIEWS_AT)
        await asyncio.sleep(max(60.0, (at - datetime.now(TZ)).total_seconds()))
        try:
            system = Ctx(repo, i18n, cfg, {"id": 0, "lang": "ru"})
            mailed, covered = await announce_mailing(notifier, system)
            log.info("mailing: %d people written to", mailed)
            sent = await announce_views(notifier, system, skip=covered)
            log.info("views: %d sellers told", sent)
        except Exception:  # noqa: BLE001 — a failed run must not stop tomorrow's
            log.exception("mailing or views notice failed")


TRIAL_AT = [(21, 30)]  # in Tashkent: the trial set's day is over, the evening delivery eaten too


async def trial_followups_daily(repo: Repo, i18n: I18n, cfg: Config, notifier: Notifier) -> None:
    """«Как вам пробный день?»: in the evening after a trial set's day, once an order."""
    from datetime import datetime
    while True:
        at = next_run(datetime.now(TZ), TRIAL_AT)
        await asyncio.sleep(max(60.0, (at - datetime.now(TZ)).total_seconds()))
        try:
            sent = await announce_trial_followups(notifier, Ctx(repo, i18n, cfg, {"id": 0, "lang": "ru"}))
            log.info("trial sets: %d people asked how it was", sent)
        except Exception:  # noqa: BLE001 — a failed run must not stop tomorrow's
            log.exception("trial follow-up failed")


# «Питание»'s auto-renewal: the reminder on an order's last day, then the charge at the cut-off; once more a little
# later in case a run was missed. Both are done once an order, so a run too many does nothing.
RENEW_TIMES = [nutr.REMIND_AT, nutr.RENEW_AT, (20, 30), (21, 0)]


async def renewals_daily(repo: Repo, i18n: I18n, cfg: Config, notifier: Notifier) -> None:
    """Runs now (a restart in the evening still renews) and then at RENEW_TIMES in Tashkent."""
    from datetime import datetime
    while True:
        try:
            ctx = Ctx(repo, i18n, cfg, {"id": 0, "lang": "ru"})
            told = await announce_renew_reminders(notifier, ctx)
            renewed = await run_renewals(notifier, ctx)
            if told or renewed:
                log.info("nutrition renewal: %d reminded, %d renewed", told, renewed)
        except Exception:  # noqa: BLE001 — a failed run must not stop the next one
            log.exception("nutrition renewal failed")
        at = next_run(datetime.now(TZ), RENEW_TIMES)
        await asyncio.sleep(max(30.0, (at - datetime.now(TZ)).total_seconds()))


SWEEP_EVERY = 15 * 60  # seconds


async def sweep_offers(repo: Repo, i18n: I18n, cfg: Config, notifier: Notifier) -> None:
    """Price offers nobody answered in time, or on listings no longer on sale, are closed; both sides hear."""
    while True:
        try:
            system = Ctx(repo, i18n, cfg, {"id": 0, "lang": "ru"})
            closed = (await announce_swept(notifier, system) + await announce_swept_deals(notifier, system)
                      + await announce_swept_sales(notifier, system))
            if closed:
                log.info("closed %d stale offers and deal requests", closed)
            reminded = await announce_reminders(notifier, system)  # after the closing: only what can still be answered
            if reminded:
                log.info("reminded %d people of offers to answer", reminded)
            raised = await repo.bump_due()  # paid raises: a listing goes up once a day
            if raised:
                log.info("raised %d listings", raised)
        except Exception:  # noqa: BLE001 — a failed run must not stop the next one
            log.exception("offer sweep failed")
        await asyncio.sleep(SWEEP_EVERY)


async def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    if not cfg.bot_token:
        raise SystemExit("BOT_TOKEN is not set. Copy .env.example to .env and fill it in.")
    if not cfg.admin_ids:
        log.warning("ADMIN_IDS is empty: nobody can moderate listings. Send /id to the bot to learn your id.")
    if cfg.listing_fee > 0 and not cfg.payments_on and not cfg.fee_manual:
        log.warning("neither PAYME_MERCHANT_ID/PAYME_KEY nor PAYMENT_PROVIDER_TOKEN is set: listings are placed for free")
    if cfg.payme_enabled and not cfg.payme_ikpu:
        log.warning("PAYME_IKPU is empty: Payme receipts go without the fiscal details")
    for path in (cfg.welcome_image, cfg.logo):
        if not path.exists():
            log.warning("image not found: %s (the bot works without it)", path)

    repo = Repo(cfg.db_path, cfg.commission_percent, cfg.promo_commission_percent, promo_enabled=cfg.promo_enabled,
                installment_fee=cfg.installment_fee, safe_fee=cfg.safe_fee,
                listings_max=cfg.listings_max, free_placement=cfg.listing_fee == 0)
    await repo.connect()
    await sportfit.load(repo)  # SportFit: the prices and on-sale switches an admin set, an uploaded menu
    await partners.seed(repo)  # the partner kitchens made in the code, turned off until the admins show them
    i18n = I18n()
    bot = Bot(cfg.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    dp = create_dispatcher(repo, i18n, cfg, bot)
    await setup_bot_profile(bot, i18n, cfg)
    web_runner = None
    if cfg.webapp_enabled or cfg.payme_enabled or cfg.partner_payme:  # Payme calls POST /payme on the same server
        web_runner = await start_webapp(repo, i18n, cfg, bot, dp["notifier"], dp["price_watcher"])
    if cfg.webapp_url and not cfg.webapp_enabled:
        log.warning("WEBAPP_URL must start with https:// — the Mini App is off")
    reprice_task = asyncio.create_task(reprice_daily(repo, i18n, cfg, dp["notifier"]))  # runs once now, then every night
    sweep_task = asyncio.create_task(sweep_offers(repo, i18n, cfg, dp["notifier"]))
    views_task = asyncio.create_task(views_daily(repo, i18n, cfg, dp["notifier"]))
    trial_task = asyncio.create_task(trial_followups_daily(repo, i18n, cfg, dp["notifier"]))
    renew_task = asyncio.create_task(renewals_daily(repo, i18n, cfg, dp["notifier"]))
    watch_task = None
    if cfg.fit_watch:
        watch_task = asyncio.create_task(dp["price_watcher"].run())
    try:
        log.info("Repass bot started")
        log.info("screenshot reading (Tesseract): %s", "on" if ocr.available() else "off")
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        reprice_task.cancel()
        sweep_task.cancel()
        views_task.cancel()
        trial_task.cancel()
        renew_task.cancel()
        if watch_task is not None:
            watch_task.cancel()
        if web_runner is not None:
            await web_runner.cleanup()
        await dp["notifier"].apple.close()
        await repo.close()
        await bot.session.close()
