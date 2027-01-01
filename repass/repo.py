"""SQLite storage and all business rules of the marketplace.

Every state change goes through this module, so the rules (who may do what,
one payment per listing fee) live in one place and are covered by tests.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from . import boost
from . import nutrition as nutr
from . import partners
from .clubs import CLUBS, FIT, is_fit
from .money import INSTALLMENT_FEE, Commission, fee_inside, split_price
from .pricing import DISCOUNT_PERCENT, advise, normalize_prices
from .usage import installment_plan, with_bonus

# Uzbekistan has no DST: UTC+5 all year round.
TZ = timezone(timedelta(hours=5))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def today_local() -> date:
    return datetime.now(TZ).date()


class LS:  # listing statuses
    UNPAID = "unpaid"        # filled in, the listing fee is not paid yet: nobody but the seller sees it
    PENDING = "pending"      # waiting for moderation
    APPROVED = "approved"    # published in the catalog
    REJECTED = "rejected"    # rejected by admin with a reason
    WITHDRAWN = "withdrawn"  # taken down by the seller
    REMOVED = "removed"      # taken down by an admin
    RESERVED = "reserved"    # in a safe deal the seller agreed to: out of the catalog until the deal ends
    SOLD = "sold"            # the seller marked it sold

    ALL = (UNPAID, PENDING, APPROVED, REJECTED, WITHDRAWN, REMOVED, RESERVED, SOLD)
    SELLER_EDITABLE = (UNPAID, PENDING, APPROVED, REJECTED, WITHDRAWN, REMOVED)
    SELLER_WITHDRAWABLE = (UNPAID, PENDING, APPROVED, REJECTED)
    SELLER_DELETABLE = (REJECTED, WITHDRAWN, REMOVED, SOLD)  # no longer on sale: the seller may hide it for good
    SELLER_SELLABLE = (APPROVED,)  # «Sold»: the seller takes it out of the catalog for good
    ADMIN_REMOVABLE = (PENDING, APPROVED, REJECTED)
    ADMIN_RELISTABLE = (REJECTED, WITHDRAWN, REMOVED, SOLD)  # off sale: an admin may put it back in the catalog
    ADMIN_SELLABLE = (PENDING, APPROVED, WITHDRAWN, REMOVED)  # an admin learnt it is sold; a reserved one is its deal's
    LIVE = (UNPAID, PENDING, APPROVED, RESERVED)  # on sale or on its way there: what the one-listing limit counts


class OS:  # offer statuses: a buyer's price for a listing and the seller's answer
    OPEN = "open"          # bargaining: ``turn`` says who answers
    AGREED = "agreed"      # one side took the other's price: they finish the deal themselves, by the seller's contacts
    DECLINED = "declined"  # one side said no
    CLOSED = "closed"      # nobody answered in time, or the listing is no longer on sale


class DS:  # safe deal statuses: the buyer pays the operator, who pays the seller once the membership is re-registered
    REQUESTED = "requested"  # the buyer asked for it: the seller says yes or no
    ACCEPTED = "accepted"    # the seller agreed: the listing is held, the operator takes the buyer's money
    PAID = "paid"            # the operator has the money: the seller re-registers the membership
    DONE = "done"            # re-registered, the seller is paid out, the listing is sold
    DECLINED = "declined"    # the seller said no
    CANCELLED = "cancelled"  # called off: a side (before the money), an admin, nobody answered, another buyer's deal went on

    LIVE = (REQUESTED, ACCEPTED, PAID)


SELLER, BUYER = "seller", "buyer"  # the two sides of an offer or a deal

# People who signed in to the iPhone app with Apple have no Telegram: their ids start here. Telegram's ids stay below
# 2^52, and JavaScript still counts exactly up to 2^53, so the two never meet.
APPLE_ID_BASE = 5_000_000_000_000_000


def no_telegram(user_id: int) -> bool:
    """An account made with Apple: the bot cannot write to it, there is no chat to open."""
    return user_id >= APPLE_ID_BASE


class LK:  # what a listing sells
    MEMBERSHIP = "membership"  # a 1Fit membership, re-registered to the buyer
    PROMO = "promo"            # a 1Fit promo code, handed to the buyer by the operator
    ALL = (MEMBERSHIP, PROMO)


class RepoError(Exception):
    """Business rule violation. ``code`` is mapped to a user/admin message."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY,           -- Telegram user id
    lang          TEXT,
    username      TEXT,
    tg_name       TEXT,
    contact_name  TEXT,
    contact_phone TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    mailed_at     TEXT,                          -- the three-day mailing (bot/mailing.py) last went to them
    mailing_off   INTEGER NOT NULL DEFAULT 0,    -- 1: they pressed «Don't send»
    device        TEXT                           -- ios | android | desktop: where the Mini App or the site was last opened
);

-- The iPhone app. A sign-in through the bot: the app starts it (id in the link, secret kept in the phone), the bot
-- gives the person a code, the app sends all three back. Lives ten minutes.
CREATE TABLE IF NOT EXISTS app_logins (
    id         TEXT PRIMARY KEY,
    secret     TEXT NOT NULL,              -- SHA-256
    code       TEXT,                       -- NULL until the person opened the bot
    user_id    INTEGER,
    tries      INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
-- A signed-in iPhone, and where its pushes go.
CREATE TABLE IF NOT EXISTS app_sessions (
    token      TEXT PRIMARY KEY,           -- SHA-256 of what the phone keeps
    user_id    INTEGER NOT NULL,
    lang       TEXT NOT NULL DEFAULT 'ru', -- the app's language: pushes are in it
    device     TEXT,                       -- the push token; NULL: not allowed
    sandbox    INTEGER NOT NULL DEFAULT 0, -- 1: a build started from Xcode
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_app_sessions_user ON app_sessions(user_id);
CREATE TABLE IF NOT EXISTS apple_accounts (
    sub           TEXT PRIMARY KEY,        -- the person's id at Apple
    user_id       INTEGER NOT NULL UNIQUE,
    refresh_token TEXT                     -- only to tell Apple when the account is deleted
);

-- Who came on which day (Tashkent time), through the bot, the Mini App or the website: one row per person, day and way.
CREATE TABLE IF NOT EXISTS visits (
    day      TEXT NOT NULL,      -- YYYY-MM-DD
    user_id  INTEGER NOT NULL,
    source   TEXT NOT NULL,      -- bot | app | web (the website, signed in with Telegram) | ios (the iPhone app)
    PRIMARY KEY (day, user_id, source)
);

CREATE TABLE IF NOT EXISTS listings (
    id                        INTEGER PRIMARY KEY AUTOINCREMENT,
    seller_id                 INTEGER NOT NULL REFERENCES users(id),
    lang                      TEXT NOT NULL,
    kind                      TEXT NOT NULL DEFAULT 'membership',  -- membership | promo
    club                      TEXT NOT NULL DEFAULT '1fit',  -- whose membership: clubs.CLUBS (1fit, ozone, ...)
    promo_code                TEXT,               -- promo: the code itself, only the admin and the seller see it
    city                      TEXT NOT NULL,
    tariff                    TEXT NOT NULL,
    end_date                  TEXT NOT NULL,      -- YYYY-MM-DD
    start_date                TEXT,               -- YYYY-MM-DD, optional: when the membership was activated
    price                     INTEGER NOT NULL CHECK (price > 0),
    price_negotiable          INTEGER NOT NULL DEFAULT 0,  -- 1: price is open to negotiation
    paid_in_full              INTEGER,            -- not used any more: always 1 for a membership (installments are not asked)
    monthly_payment           INTEGER,            -- not used any more: always NULL
    payments_left             INTEGER,            -- not used any more: always NULL
    tariff_days               INTEGER,            -- membership: the 1Fit tariff, 180 / 365 / 730 days; NULL on old listings
    freeze_days               INTEGER,            -- membership: unused freeze days (0 = none); NULL on old listings
    bonus_days                INTEGER NOT NULL DEFAULT 0,  -- membership: 1Fit bonus days, already added to end_date
    price_auto                INTEGER NOT NULL DEFAULT 0,  -- 1: the recommended price, lowered every day as days pass
    long_discount             INTEGER NOT NULL DEFAULT 0,  -- 1: priced with the discount that grows from 6 to 12 months;
                                                           -- 0: listed before it — its automatic price stays at 20% off
    payments_as_of            TEXT,               -- not used any more: always NULL
    views_notified_at         TEXT,               -- when the seller was last told how many people looked at it
    screenshots               TEXT,               -- JSON list of up to 3 Telegram file ids (the first is screenshot_file_id)
    ocr                       TEXT,               -- JSON: what was read from the screenshots (end_date, tariff_days, …)
    description               TEXT NOT NULL DEFAULT '',
    screenshot_file_id        TEXT,
    seller_name               TEXT NOT NULL,
    seller_phone              TEXT NOT NULL,
    commission_accepted_price INTEGER NOT NULL,   -- price the seller explicitly accepted the commission for
    commission_percent        INTEGER,            -- the rate the seller accepted; a later change of rate does not touch it
    status                    TEXT NOT NULL,
    reject_reason             TEXT,
    reserved_request_id       INTEGER,
    final_price               INTEGER,
    final_price_confirmed     INTEGER NOT NULL DEFAULT 0,
    sale_reported_at          TEXT,
    created_at                TEXT NOT NULL,
    updated_at                TEXT NOT NULL,
    published_at              TEXT,
    fee_amount                INTEGER,            -- the listing fee to pay, сум; NULL or 0: placed for free
    fee_paid_at               TEXT,               -- when the seller paid it
    fee_charge_id             TEXT,               -- Telegram's payment charge id: one payment, one listing
    deleted_at                TEXT,               -- the seller deleted it: hidden from them and the buyers, kept for the admins
    terms_accepted_at         TEXT,               -- when the seller ticked «I accept the offer and the commission»; NULL: listed before the tick
    fee_on_top                INTEGER NOT NULL DEFAULT 0,  -- 1: ``price`` is the seller's own price + the commission, which the
                                                           -- buyer pays; 0 (listed before that): the commission comes out of the price
    installment               INTEGER NOT NULL DEFAULT 0,  -- 1: the seller lets the buyer pay month by month; 0: all at once
    -- paid promotion (boost.py); the times are UTC, like created_at
    top_until                 TEXT,               -- above the ordinary listings, with the «TOP» badge, until then
    vip_until                 TEXT,               -- in the VIP block above the catalog until then
    bumps_left                INTEGER NOT NULL DEFAULT 0,  -- raises still to come, one a day
    bump_at                   TEXT,               -- when the next one is due
    sort_at                   TEXT                -- the last raise: the listing is ordered as if published then
);
CREATE INDEX IF NOT EXISTS ix_listings_catalog ON listings(status, end_date, city, published_at);
CREATE INDEX IF NOT EXISTS ix_listings_seller ON listings(seller_id);

CREATE TABLE IF NOT EXISTS fee_payments (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id          INTEGER NOT NULL REFERENCES listings(id),
    user_id             INTEGER NOT NULL,
    amount              INTEGER NOT NULL,          -- сум
    currency            TEXT NOT NULL,
    charge_id           TEXT NOT NULL UNIQUE,      -- telegram_payment_charge_id: never counted twice
    provider_charge_id  TEXT,
    paid_at             TEXT NOT NULL,
    refunded_at         TEXT                       -- Payme cancelled a performed payment (money returned)
);

-- Promotion a seller ordered for a listing: a pack or separate services (boost.py). Paid: its effect is on.
CREATE TABLE IF NOT EXISTS boost_orders (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id  INTEGER NOT NULL REFERENCES listings(id),
    user_id     INTEGER NOT NULL,
    items       TEXT NOT NULL,                     -- JSON list of boost.ITEMS codes
    amount      INTEGER NOT NULL,                  -- сум
    status      TEXT NOT NULL,                     -- pending | paid | refunded
    charge_id   TEXT UNIQUE,                       -- the payment that paid it: never counted twice
    created_at  TEXT NOT NULL,
    paid_at     TEXT
);
CREATE INDEX IF NOT EXISTS ix_boost_listing ON boost_orders(listing_id, status);

-- Buyers reaching a seller: opening the listing's contacts, tapping the phone, Telegram or «Call».
-- Lets the admin ask the buyers themselves whether a deal happened (sellers may not report a sale).
CREATE TABLE IF NOT EXISTS contact_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id  INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    action      TEXT NOT NULL,                     -- view | call | telegram | copy | offer (pressed «Offer my price»)
                                                   -- | safe (pressed «Safe deal through Repass»)
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_contact_listing ON contact_events(listing_id, user_id);

-- Payme Merchant API: one row per Payme transaction. Times are Unix milliseconds, as Payme sends them.
CREATE TABLE IF NOT EXISTS payme_transactions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,  -- ours: «transaction» in the answers to Payme
    payme_id      TEXT NOT NULL UNIQUE,
    listing_id    INTEGER NOT NULL,
    amount        INTEGER NOT NULL,                   -- tiyin
    payme_time    INTEGER NOT NULL,                   -- when Payme made it (GetStatement filters by it)
    create_time   INTEGER NOT NULL,
    perform_time  INTEGER NOT NULL DEFAULT 0,
    cancel_time   INTEGER NOT NULL DEFAULT 0,
    state         INTEGER NOT NULL,                   -- 1 created, 2 performed, -1 cancelled, -2 cancelled after perform
    reason        INTEGER
);
CREATE INDEX IF NOT EXISTS ix_payme_listing ON payme_transactions(listing_id, state);
CREATE INDEX IF NOT EXISTS ix_payme_time ON payme_transactions(payme_time);

CREATE TABLE IF NOT EXISTS purchase_requests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id  INTEGER NOT NULL REFERENCES listings(id),
    buyer_id    INTEGER NOT NULL REFERENCES users(id),
    buyer_name  TEXT NOT NULL,
    buyer_phone TEXT NOT NULL,
    status      TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
-- one active request per buyer per listing
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_request
    ON purchase_requests(listing_id, buyer_id) WHERE status IN ('new', 'selected');

CREATE TABLE IF NOT EXISTS deals (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id           INTEGER NOT NULL UNIQUE REFERENCES listings(id),  -- no double sale
    request_id           INTEGER REFERENCES purchase_requests(id),
    seller_id            INTEGER NOT NULL,
    seller_name          TEXT NOT NULL,
    seller_phone         TEXT NOT NULL,
    buyer_id             INTEGER,
    buyer_name           TEXT,
    buyer_phone          TEXT,
    sale_price           INTEGER NOT NULL,
    commission_percent   INTEGER NOT NULL,
    commission_amount    INTEGER NOT NULL,
    seller_amount        INTEGER NOT NULL,
    closed_at            TEXT NOT NULL,
    closed_by            INTEGER NOT NULL,
    commission_status    TEXT NOT NULL DEFAULT 'pending',
    commission_paid_at   TEXT,
    commission_marked_by INTEGER
);

-- «Offer my price»: a buyer names a price for a listing, the seller agrees, says no or names another one,
-- and so on by turns. Repass only passes the answers on: the deal itself is between the two of them.
CREATE TABLE IF NOT EXISTS offers (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id   INTEGER NOT NULL REFERENCES listings(id),
    buyer_id     INTEGER NOT NULL,
    seller_id    INTEGER NOT NULL,
    price        INTEGER NOT NULL CHECK (price > 0),  -- on the table now; once agreed, the price they agreed on
    turn         TEXT NOT NULL,                       -- seller | buyer: who answers while it is open
    status       TEXT NOT NULL,
    closed_by    INTEGER,                             -- who declined it; NULL: the time ran out or the listing went
    waits_since  TEXT,                                -- the answer's clock when it was stopped for a while; NULL: updated_at
    paused_at    TEXT,                                -- the listing is being checked again: the clock stands since then
    reminders    INTEGER NOT NULL DEFAULT 0,          -- how many times the one who answers was reminded
    close_reason TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
-- one open offer per buyer per listing
CREATE UNIQUE INDEX IF NOT EXISTS uq_open_offer ON offers(listing_id, buyer_id) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS ix_offers_buyer ON offers(buyer_id);
CREATE INDEX IF NOT EXISTS ix_offers_seller ON offers(seller_id);

-- «Safe deal through Repass», the buyer's choice: the buyer pays the operator by hand, the operator sees the
-- membership re-registered and pays the seller the price minus the commission. The bot keeps the steps.
CREATE TABLE IF NOT EXISTS safe_deals (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id         INTEGER NOT NULL REFERENCES listings(id),
    buyer_id           INTEGER NOT NULL,
    seller_id          INTEGER NOT NULL,
    price              INTEGER NOT NULL CHECK (price > 0),  -- what the buyer pays: the asking price, or the one agreed in an offer
    commission_percent INTEGER NOT NULL,           -- the seller's: kept out of the price
    commission_amount  INTEGER NOT NULL,
    seller_amount      INTEGER NOT NULL,           -- what the seller gets
    buyer_fee          INTEGER NOT NULL DEFAULT 0, -- Repass's fee the buyer pays on top of the price (the buyer pays price + this)
    status             TEXT NOT NULL,
    accepted_at        TEXT,
    paid_at            TEXT,
    done_at            TEXT,
    closed_by          INTEGER,                    -- who declined, cancelled or completed it; NULL: the bot
    close_reason       TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);
-- one live deal per buyer per listing
CREATE UNIQUE INDEX IF NOT EXISTS uq_live_deal
    ON safe_deals(listing_id, buyer_id) WHERE status IN ('requested', 'accepted', 'paid');
CREATE INDEX IF NOT EXISTS ix_deals_buyer ON safe_deals(buyer_id);
CREATE INDEX IF NOT EXISTS ix_deals_seller ON safe_deals(seller_id);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id INTEGER,
    actor_id   INTEGER,
    action     TEXT NOT NULL,
    details    TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fsm (
    key   TEXT PRIMARY KEY,
    state TEXT,
    data  TEXT
);

-- What was read from a screenshot uploaded through the Mini App, until the listing that uses it is sent.
CREATE TABLE IF NOT EXISTS screenshot_reads (
    file_id    TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    data       TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- «Спортпит»: a request for a partner kitchen's program; the bot sends it to the partner's chat (``sent``).
CREATE TABLE IF NOT EXISTS partner_leads (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    partner_id   INTEGER NOT NULL,
    partner_name TEXT NOT NULL,
    program      TEXT NOT NULL,
    user_id      INTEGER NOT NULL,
    name         TEXT NOT NULL,
    phone        TEXT NOT NULL,
    address      TEXT NOT NULL DEFAULT '',
    comment      TEXT NOT NULL DEFAULT '',
    lang         TEXT NOT NULL,
    sent         INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS partner_leads_user ON partner_leads(user_id, created_at);
-- Orders of a partner kitchen's programs, paid to the partner (repass/partners.py). ``price_per_day``, ``percent``,
-- ``cashback`` and ``gift_days`` are the offer as it was when ordered.
CREATE TABLE IF NOT EXISTS partner_orders (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    partner_id    INTEGER NOT NULL,
    partner_name  TEXT NOT NULL,
    code          TEXT NOT NULL,     -- partners.BRANDS: whose cash desk
    user_id       INTEGER NOT NULL,
    program       TEXT NOT NULL,
    kcal          TEXT NOT NULL DEFAULT '',
    price_per_day INTEGER NOT NULL,  -- сум
    days          INTEGER NOT NULL,  -- paid for
    gift_days     INTEGER NOT NULL DEFAULT 0,
    percent       INTEGER NOT NULL DEFAULT 0,
    total         INTEGER NOT NULL,  -- сум to pay
    cashback      INTEGER NOT NULL DEFAULT 0,  -- сум the partner gives back itself
    name          TEXT NOT NULL,
    phone         TEXT NOT NULL,
    district      TEXT NOT NULL,
    address       TEXT NOT NULL DEFAULT '',
    lat           REAL,
    lng           REAL,
    comment       TEXT NOT NULL DEFAULT '',
    start_date    TEXT NOT NULL,
    lang          TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'unpaid',  -- unpaid | active | cancelled | refunded
    paid_at       TEXT,
    paid_ref      TEXT,              -- payme:<id> | manual
    accepted_at   TEXT,              -- the partner has seen it
    cashback_at   TEXT,              -- the partner has given the cashback
    note          TEXT NOT NULL DEFAULT '',  -- the partner's own words, never shown to the person
    closed_at     TEXT,
    created_at    TEXT NOT NULL,
    freezes       TEXT NOT NULL DEFAULT '[]',  -- JSON: partners.freezes
    held_from     TEXT,              -- no deliveries from this day while its sale waits for the money
    moves         TEXT NOT NULL DEFAULT '[]'   -- JSON: partners.moves, who had it before
);
-- The remaining days of a paid order, on sale (partners.SALE_LIVE). ``user`` columns are the buyer's, empty while open.
CREATE TABLE IF NOT EXISTS partner_sales (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id      INTEGER NOT NULL,
    seller_id     INTEGER NOT NULL,
    price_per_day INTEGER NOT NULL,  -- сум, the seller's
    status        TEXT NOT NULL DEFAULT 'open',  -- open | asked | agreed | sold | ended
    buyer_id      INTEGER,
    person        TEXT,              -- JSON: whom and where to deliver to (partners.PERSON)
    days          INTEGER,           -- fixed when the seller agrees
    total         INTEGER,           -- сум: what the buyer pays the operator, all of it the seller's
    until         TEXT,              -- asked, agreed: called off after this
    sold_at       TEXT,
    payout_at     TEXT,              -- the seller has the money
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS partner_sales_live ON partner_sales(order_id) WHERE status IN ('open', 'asked', 'agreed');
CREATE INDEX IF NOT EXISTS partner_orders_partner ON partner_orders(partner_id, status);
CREATE INDEX IF NOT EXISTS partner_orders_user ON partner_orders(user_id, created_at);
-- Who signs in to the partners' panel. ``version`` goes up with every new password: older sessions end.
CREATE TABLE IF NOT EXISTS partner_accounts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    partner_id INTEGER NOT NULL,
    login      TEXT NOT NULL UNIQUE,
    password   TEXT NOT NULL,        -- scrypt: salt$hash
    version    INTEGER NOT NULL DEFAULT 1,
    last_login TEXT,
    created_at TEXT NOT NULL
);

-- «Tell me when one appears»: a buyer's club and city (or any) and top price (or any); one per buyer, club and city.
CREATE TABLE IF NOT EXISTS alerts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    club       TEXT NOT NULL DEFAULT '',   -- '' = any club, else clubs.CLUBS
    city       TEXT NOT NULL DEFAULT '',   -- '' = any city
    max_price  INTEGER,                    -- сум, the price buyers see; NULL = any price
    created_at TEXT NOT NULL,
    UNIQUE (user_id, club, city)
);
-- A buyer hears about a listing once: when it is published, or later, when its price comes down to their limit.
CREATE TABLE IF NOT EXISTS alert_hits (
    user_id    INTEGER NOT NULL,
    listing_id INTEGER NOT NULL,
    sent_at    TEXT NOT NULL,
    PRIMARY KEY (user_id, listing_id)
);

-- The heart on a membership in the Mini App: what a person keeps to come back to.
CREATE TABLE IF NOT EXISTS favorites (
    user_id    INTEGER NOT NULL,
    listing_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, listing_id)
);

-- «Питание», stage 1 (a demand test, repass/nutrition.py): what people did in the section, step by step.
CREATE TABLE IF NOT EXISTS nutrition_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    event      TEXT NOT NULL,      -- nutrition.FUNNEL and the rest of nutrition.E_*
    program    TEXT,               -- nutrition.PROGRAMS
    days       INTEGER,
    payload    TEXT,               -- JSON: anything else worth keeping (the payment preference, ...)
    variant    TEXT NOT NULL DEFAULT 'a',  -- the price group the person was in
    lang       TEXT NOT NULL,
    source     TEXT NOT NULL,      -- app | web
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS nutrition_events_day ON nutrition_events(created_at);
-- The requests: no money, a promise to tell them first when it starts. Allergies are seen by the admins only.
CREATE TABLE IF NOT EXISTS nutrition_leads (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL,
    program       TEXT NOT NULL,
    days          INTEGER NOT NULL,
    price_per_day INTEGER NOT NULL,  -- сум, as shown to them (their price group)
    total         INTEGER NOT NULL,  -- сум, for the days, with the discount for the days
    name          TEXT NOT NULL,
    phone         TEXT NOT NULL,
    district      TEXT NOT NULL,     -- nutrition.DISTRICTS (Tashkent)
    delivery_time TEXT NOT NULL,     -- morning | evening
    allergies     TEXT NOT NULL DEFAULT '',
    payment_pref  TEXT NOT NULL,     -- now | weekly | installment
    variant       TEXT NOT NULL DEFAULT 'a',
    lang          TEXT NOT NULL,
    source        TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'new',
    created_at    TEXT NOT NULL
);
-- A paid order's freezes and its change of hands, asked by the person, confirmed or refused by an admin.
CREATE TABLE IF NOT EXISTS nutrition_changes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    kind       TEXT NOT NULL,      -- freeze | transfer
    payload    TEXT NOT NULL,      -- JSON: freeze {from, days}; transfer {name, phone, district, address}
    status     TEXT NOT NULL DEFAULT 'pending',  -- pending | approved | rejected
    created_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by INTEGER
);
CREATE INDEX IF NOT EXISTS nutrition_changes_order ON nutrition_changes(order_id, status);
-- The price test: which group each person is in, for good (only while NUTRITION_AB is on).
CREATE TABLE IF NOT EXISTS nutrition_ab (
    user_id    INTEGER PRIMARY KEY,
    variant    TEXT NOT NULL,      -- a | b
    created_at TEXT NOT NULL
);
-- «Питание»'s auto-renewal: the person's card, saved at Payme (its Subscribe API). Only Payme's token and the
-- masked number are kept here, never the card's data. One a person; removed when the person turns renewal off.
CREATE TABLE IF NOT EXISTS nutrition_cards (
    user_id    INTEGER PRIMARY KEY,
    token      TEXT NOT NULL,
    number     TEXT NOT NULL,      -- masked: 860006******6311
    expire     TEXT NOT NULL,      -- 03/99
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fit_price_checks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    checked_at TEXT NOT NULL,
    status     TEXT NOT NULL,          -- ok | changed | error
    prices     TEXT,                   -- {"365": 7890000, ...} as read from 1Fit
    full       TEXT,                   -- prices without 1Fit's discount
    error      TEXT
);
"""


def _row(row: aiosqlite.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class Repo:
    def __init__(self, db_path: str | Path, commission_percent: int = 15, promo_commission_percent: int = 30,
                 promo_enabled: bool = True, installment_fee: int = INSTALLMENT_FEE, free_placement: bool = False,
                 safe_fee: int = 0, listings_max: int = 0):
        self.db_path = str(db_path)
        self.listings_max = listings_max  # live listings a seller may have at once (LS.LIVE); 0: any number
        self.safe_fee = safe_fee  # сум: what the buyer pays Repass for a safe deal, on top of the agreed price
        self.free_placement = free_placement  # placing a listing costs nothing: nothing waits for a fee
        self.installment_fee = installment_fee  # сум: the commission of a membership paid month by month
        self.commission_percent = commission_percent
        self.promo_commission_percent = promo_commission_percent
        self.promo_enabled = promo_enabled  # off: promo code listings are hidden from the catalog and not for sale
        self._db: aiosqlite.Connection | None = None
        # 1Fit prices used for the price advice; read from the database on connect, updated by the price watcher.
        self.fit_prices: dict[int, int] = normalize_prices(None)
        # One connection shared by all handlers: the lock keeps transactions from interleaving.
        self._lock = asyncio.Lock()
        # Published listings that ``reprice`` made cheaper: buyers whose limit they now fit are told (take_lowered).
        self.lowered: list[int] = []

    # ------------------------------------------------------------------ setup
    async def connect(self) -> None:
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.db_path, isolation_level=None)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode = WAL")
        await self._db.executescript(SCHEMA)
        await self._migrate()
        self.fit_prices = normalize_prices(await self.get_setting("fit_prices"))

    async def _migrate(self) -> None:
        """Columns added after the first release: CREATE TABLE IF NOT EXISTS does not add them."""
        async with self.db.execute("PRAGMA table_info(listings)") as cur:
            columns = {r[1] for r in await cur.fetchall()}
        async with self.db.execute("PRAGMA table_info(users)") as cur:
            user_columns = {r[1] for r in await cur.fetchall()}
        for column, kind in (("mailed_at", "TEXT"), ("mailing_off", "INTEGER NOT NULL DEFAULT 0")):
            if column not in user_columns:
                await self.db.execute(f"ALTER TABLE users ADD COLUMN {column} {kind}")
        if "device" not in user_columns:
            await self.db.execute("ALTER TABLE users ADD COLUMN device TEXT")
            await self.db.execute("UPDATE users SET device='ios' WHERE id IN (SELECT user_id FROM app_sessions)")
        if "price_negotiable" not in columns:
            await self.db.execute("ALTER TABLE listings ADD COLUMN price_negotiable INTEGER NOT NULL DEFAULT 0")
        for column, kind in (("top_until", "TEXT"), ("vip_until", "TEXT"), ("bumps_left", "INTEGER NOT NULL DEFAULT 0"),
                             ("bump_at", "TEXT"), ("sort_at", "TEXT")):  # paid promotion
            if column not in columns:
                await self.db.execute(f"ALTER TABLE listings ADD COLUMN {column} {kind}")
        if "start_date" not in columns:
            await self.db.execute("ALTER TABLE listings ADD COLUMN start_date TEXT")
        for column in ("paid_in_full", "monthly_payment", "payments_left"):
            if column not in columns:
                await self.db.execute(f"ALTER TABLE listings ADD COLUMN {column} INTEGER")
        if "kind" not in columns:
            await self.db.execute("ALTER TABLE listings ADD COLUMN kind TEXT NOT NULL DEFAULT 'membership'")
        if "promo_code" not in columns:
            await self.db.execute("ALTER TABLE listings ADD COLUMN promo_code TEXT")
        for column in ("tariff_days", "freeze_days"):
            if column not in columns:
                await self.db.execute(f"ALTER TABLE listings ADD COLUMN {column} INTEGER")
        if "bonus_days" not in columns:
            await self.db.execute("ALTER TABLE listings ADD COLUMN bonus_days INTEGER NOT NULL DEFAULT 0")
        if "price_auto" not in columns:
            await self.db.execute("ALTER TABLE listings ADD COLUMN price_auto INTEGER NOT NULL DEFAULT 0")
        if "long_discount" not in columns:  # listings made before the growing discount keep the price they had
            await self.db.execute("ALTER TABLE listings ADD COLUMN long_discount INTEGER NOT NULL DEFAULT 0")
        if "payments_as_of" not in columns:
            await self.db.execute("ALTER TABLE listings ADD COLUMN payments_as_of TEXT")
        if "views_notified_at" not in columns:
            await self.db.execute("ALTER TABLE listings ADD COLUMN views_notified_at TEXT")
        for column in ("screenshots", "ocr"):
            if column not in columns:
                await self.db.execute(f"ALTER TABLE listings ADD COLUMN {column} TEXT")
        if "commission_percent" not in columns:
            # Listings made before the rate was stored were accepted at 10% (membership) and 30% (promo code).
            await self.db.execute("ALTER TABLE listings ADD COLUMN commission_percent INTEGER")
            await self.db.execute(
                "UPDATE listings SET commission_percent = CASE kind WHEN 'promo' THEN 30 ELSE 10 END")
        if "terms_accepted_at" not in columns:  # listings made before the tick was asked
            await self.db.execute("ALTER TABLE listings ADD COLUMN terms_accepted_at TEXT")
        if "club" not in columns:  # every listing before other clubs came was a 1Fit one
            await self.db.execute("ALTER TABLE listings ADD COLUMN club TEXT NOT NULL DEFAULT '1fit'")
        if "fee_amount" not in columns:  # listings placed before the fee were free
            await self.db.execute("ALTER TABLE listings ADD COLUMN fee_amount INTEGER")
        async with self.db.execute("PRAGMA table_info(offers)") as cur:
            offer_columns = {r["name"] for r in await cur.fetchall()}
        for column, kind in (("waits_since", "TEXT"), ("paused_at", "TEXT"), ("reminders", "INTEGER NOT NULL DEFAULT 0")):
            if column not in offer_columns:
                await self.db.execute(f"ALTER TABLE offers ADD COLUMN {column} {kind}")
        async with self.db.execute("PRAGMA table_info(safe_deals)") as cur:
            if "buyer_fee" not in {r[1] for r in await cur.fetchall()}:  # deals made before the fee were free
                await self.db.execute("ALTER TABLE safe_deals ADD COLUMN buyer_fee INTEGER NOT NULL DEFAULT 0")
        async with self.db.execute("PRAGMA table_info(payme_transactions)") as cur:
            if "desk" not in {r[1] for r in await cur.fetchall()}:  # one cash desk before «Питание» had its own
                await self.db.execute("ALTER TABLE payme_transactions ADD COLUMN desk TEXT NOT NULL DEFAULT 'main'")
        async with self.db.execute("PRAGMA table_info(nutrition_leads)") as cur:
            nutr_columns = {r[1] for r in await cur.fetchall()}
        for column, kind in (("address", "TEXT NOT NULL DEFAULT ''"), ("start_date", "TEXT"), ("paid_at", "TEXT"),
                             ("paid_ref", "TEXT"), ("closed_at", "TEXT"), ("transferred", "INTEGER NOT NULL DEFAULT 0"),
                             ("lat", "REAL"), ("lng", "REAL"),  # the point on the map
                             ("followup_at", "TEXT"),  # a trial: when the person was asked how it was
                             ("trial", "INTEGER NOT NULL DEFAULT 0"),  # the trial set (once one day, now three)
                             ("renew", "INTEGER NOT NULL DEFAULT 0"),  # auto-renewal on
                             ("renew_of", "INTEGER"),     # the order this one renews
                             ("renewed_to", "INTEGER"),   # the order that renews this one
                             ("renew_off_at", "TEXT"), ("renew_off_by", "INTEGER"),  # turned off: when, by whom
                             ("reminded_at", "TEXT")):    # told that it renews tonight
            if column not in nutr_columns:  # the demand test's requests became orders
                await self.db.execute(f"ALTER TABLE nutrition_leads ADD COLUMN {column} {kind}")
        if "trial" not in nutr_columns:  # the one-day trials, told apart by their days until then
            await self.db.execute("UPDATE nutrition_leads SET trial=1 WHERE days=1 AND status!='new'")
        async with self.db.execute("PRAGMA table_info(partner_orders)") as cur:
            partner_columns = {r[1] for r in await cur.fetchall()}
        for column, kind in (("freezes", "TEXT NOT NULL DEFAULT '[]'"), ("held_from", "TEXT"), ("moves", "TEXT NOT NULL DEFAULT '[]'")):
            if column not in partner_columns:
                await self.db.execute(f"ALTER TABLE partner_orders ADD COLUMN {column} {kind}")
        async with self.db.execute("PRAGMA table_info(fee_payments)") as cur:
            fee_columns = {r[1] for r in await cur.fetchall()}
        if "refunded_at" not in fee_columns:
            await self.db.execute("ALTER TABLE fee_payments ADD COLUMN refunded_at TEXT")
        for column in ("fee_paid_at", "fee_charge_id"):
            if column not in columns:
                await self.db.execute(f"ALTER TABLE listings ADD COLUMN {column} TEXT")
        if "deleted_at" not in columns:
            await self.db.execute("ALTER TABLE listings ADD COLUMN deleted_at TEXT")
        for column in ("fee_on_top", "installment"):  # listings made before them: commission out of the price, paid at once
            if column not in columns:
                await self.db.execute(f"ALTER TABLE listings ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
        # Installment memberships cost monthly × payments left. Listings made before that rule get it once,
        # so the price, the catalog order and the nightly countdown agree (sold ones keep their history).
        if not await self._scalar("SELECT 1 FROM settings WHERE key='installment_price_v1'"):
            await self.db.execute(
                "UPDATE listings SET price = monthly_payment * payments_left WHERE kind='membership' AND paid_in_full=0"
                " AND monthly_payment > 0 AND payments_left > 0 AND status NOT IN ('sold', 'reserved')")
            await self.db.execute("INSERT INTO settings(key, value, updated_at) VALUES ('installment_price_v1', 'true', ?)",
                                  (now_iso(),))
        # No commission any more (the percent is 0): a listing whose price had it on top goes back to the
        # seller's own price, once, and is a plain listing from then on. They were listed at 15% (a promo
        # code at 30%); the sums are the reverse of money.add_fee. Sold ones keep their history.
        if not self.commission_percent and not await self._scalar("SELECT 1 FROM settings WHERE key='commission_off_v1'"):
            await self.db.execute(
                "UPDATE listings SET price = CASE WHEN kind='promo' THEN (price * 100 + 65) / 130"
                " ELSE (price * 100 + 57) / 115 END, fee_on_top=0 WHERE fee_on_top=1 AND status != 'sold'")
            await self.db.execute("INSERT INTO settings(key, value, updated_at) VALUES ('commission_off_v1', 'true', ?)",
                                  (now_iso(),))
        # Placing a listing is free now: the ones that waited for the seller to pay the fee go to moderation,
        # once, and owe nothing. (A fee already paid stays on the listing: its «Checked» badge.)
        if self.free_placement and not await self._scalar("SELECT 1 FROM settings WHERE key='free_placement_v1'"):
            await self.db.execute("UPDATE listings SET status=?, fee_amount=NULL, updated_at=? WHERE status=?",
                                  (LS.PENDING, now_iso(), LS.UNPAID))
            await self.db.execute("UPDATE listings SET fee_amount=NULL WHERE fee_paid_at IS NULL AND fee_amount IS NOT NULL")
            await self.db.execute("INSERT INTO settings(key, value, updated_at) VALUES ('free_placement_v1', 'true', ?)",
                                  (now_iso(),))
        # Installments are no longer asked or shown: the bank has paid 1Fit in full and the payments stay the
        # seller's. Old installment listings keep their price and become plain memberships.
        await self.db.execute(
            "UPDATE listings SET paid_in_full=1, monthly_payment=NULL, payments_left=NULL, payments_as_of=NULL"
            " WHERE kind='membership' AND (paid_in_full IS NOT 1 OR monthly_payment IS NOT NULL"
            " OR payments_left IS NOT NULL OR payments_as_of IS NOT NULL)")

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    @property
    def db(self) -> aiosqlite.Connection:
        assert self._db is not None, "Repo.connect() was not called"
        return self._db

    async def _one(self, sql: str, params: tuple | dict = ()) -> dict[str, Any] | None:
        async with self.db.execute(sql, params) as cur:
            return _row(await cur.fetchone())

    async def _all(self, sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
        async with self.db.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def _scalar(self, sql: str, params: tuple | dict = ()) -> Any:
        async with self.db.execute(sql, params) as cur:
            row = await cur.fetchone()
            return row[0] if row else None

    async def _log(self, listing_id: int | None, actor_id: int | None, action: str, **details: Any) -> None:
        await self.db.execute(
            "INSERT INTO events(listing_id, actor_id, action, details, created_at) VALUES (?,?,?,?,?)",
            (listing_id, actor_id, action, json.dumps(details, ensure_ascii=False) if details else None, now_iso()),
        )

    class _Tx:
        def __init__(self, repo: "Repo"):
            self.repo = repo

        async def __aenter__(self):
            await self.repo._lock.acquire()
            await self.repo.db.execute("BEGIN IMMEDIATE")
            return self.repo

        async def __aexit__(self, exc_type, exc, tb):
            try:
                await self.repo.db.execute("ROLLBACK" if exc_type else "COMMIT")
            finally:
                self.repo._lock.release()
            return False

    def tx(self) -> "Repo._Tx":
        return Repo._Tx(self)

    # ------------------------------------------------------------------ users
    async def touch_user(self, user_id: int, username: str | None, tg_name: str | None,
                         source: str = "bot") -> dict[str, Any]:
        """Every message, button or Mini App request: the user's profile, and today's visit (counted once a day)."""
        async with self.tx():
            ts = now_iso()
            await self.db.execute("INSERT OR IGNORE INTO visits(day, user_id, source) VALUES (?,?,?)",
                                  (today_local().isoformat(), user_id, source))
            await self.db.execute(
                """INSERT INTO users(id, username, tg_name, created_at, updated_at) VALUES (?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET username=excluded.username, tg_name=excluded.tg_name,
                   updated_at=excluded.updated_at""",
                (user_id, username, tg_name, ts, ts),
            )
            return await self._one("SELECT * FROM users WHERE id=?", (user_id,))

    async def visit(self, user_id: int, source: str) -> None:
        """Today's visit of a known user (counted once a day): the website, where nothing else touches the profile."""
        async with self.tx():
            await self.db.execute("INSERT OR IGNORE INTO visits(day, user_id, source) VALUES (?,?,?)",
                                  (today_local().isoformat(), user_id, source))

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM users WHERE id=?", (user_id,))

    async def set_lang(self, user_id: int, lang: str) -> None:
        async with self.tx():
            await self.db.execute("UPDATE users SET lang=?, updated_at=? WHERE id=?", (lang, now_iso(), user_id))

    async def save_contact(self, user_id: int, name: str, phone: str) -> None:
        async with self.tx():
            await self.db.execute(
                "UPDATE users SET contact_name=?, contact_phone=?, updated_at=? WHERE id=?",
                (name, phone, now_iso(), user_id),
            )

    async def save_phone(self, user_id: int, phone: str) -> None:
        async with self.tx():
            await self.db.execute("UPDATE users SET contact_phone=?, updated_at=? WHERE id=?", (phone, now_iso(), user_id))

    DEVICES = ("ios", "android", "desktop")

    async def save_device(self, user_id: int, device: str) -> None:
        """The last phone wins; a computer is kept only while no phone is known."""
        only = " AND device IS NULL" if device == "desktop" else ""
        async with self.tx():
            await self.db.execute(f"UPDATE users SET device=? WHERE id=?{only}", (device, user_id))

    async def device_stats(self, exclude: frozenset[int] = frozenset()) -> dict[str, int]:
        """How many people have what, and how many left a number. ``exclude``: the admins."""
        skip = f" WHERE id NOT IN ({','.join('?' * len(exclude))})" if exclude else ""
        row = await self._one(
            "SELECT " + ", ".join(f"COALESCE(SUM(device='{d}'), 0) AS {d}" for d in self.DEVICES)
            + ", COALESCE(SUM(device IS NULL), 0) AS unknown, COALESCE(SUM(contact_phone IS NOT NULL), 0) AS phones"
            + f" FROM users{skip}", tuple(exclude))
        return dict(row)

    # --------------------------------------------------------- the iPhone app
    LOGIN_MINUTES, LOGIN_TRIES, LOGINS_MAX = 10, 5, 5000

    @staticmethod
    def _sha(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    def _login_limit(self) -> str:
        return (datetime.now(timezone.utc) - timedelta(minutes=self.LOGIN_MINUTES)).isoformat(timespec="seconds")

    async def app_login_start(self) -> tuple[str, str]:
        """(id for the bot's link, secret for the phone)."""
        login, secret = secrets.token_hex(12), secrets.token_urlsafe(32)
        async with self.tx():
            await self.db.execute("DELETE FROM app_logins WHERE created_at<?", (self._login_limit(),))
            if await self._scalar("SELECT COUNT(*) FROM app_logins") >= self.LOGINS_MAX:
                raise RepoError("busy")
            await self.db.execute("INSERT INTO app_logins(id, secret, created_at) VALUES (?,?,?)",
                                  (login, self._sha(secret), now_iso()))
        return login, secret

    async def app_login_code(self, login: str, user_id: int) -> str | None:
        """The person opened the bot by the app's link: the code to type in the app. None: an old link, or one
        somebody else has already opened."""
        async with self.tx():
            row = await self._one("SELECT * FROM app_logins WHERE id=? AND created_at>=?", (login, self._login_limit()))
            if row is None or row["user_id"] not in (None, user_id):
                return None
            code = row["code"] or f"{secrets.randbelow(1_000_000):06d}"
            await self.db.execute("UPDATE app_logins SET code=?, user_id=? WHERE id=?", (code, user_id, login))
            return code

    async def app_login_finish(self, login: str, secret: str, code: str) -> int | None:
        """The user's id when everything fits; the sign-in is used up. Five wrong codes end it."""
        async with self.tx():
            row = await self._one("SELECT * FROM app_logins WHERE id=? AND created_at>=?", (login, self._login_limit()))
            if row is None or row["code"] is None or not hmac.compare_digest(row["secret"], self._sha(secret)):
                return None
            if hmac.compare_digest(row["code"].encode(), code.encode()):
                await self.db.execute("DELETE FROM app_logins WHERE id=?", (login,))
                return row["user_id"]
            if row["tries"] + 1 >= self.LOGIN_TRIES:
                await self.db.execute("DELETE FROM app_logins WHERE id=?", (login,))
            else:
                await self.db.execute("UPDATE app_logins SET tries=tries+1 WHERE id=?", (login,))
            return None

    async def apple_user(self, sub: str, name: str | None, lang: str) -> int:
        """The account of a person at Apple, made on their first sign-in."""
        async with self.tx():
            uid = await self._scalar("SELECT user_id FROM apple_accounts WHERE sub=?", (sub,))
            if uid is None:
                uid = max(await self._scalar("SELECT MAX(id) FROM users") or 0, APPLE_ID_BASE) + 1
                ts = now_iso()
                await self.db.execute("INSERT INTO users(id, lang, tg_name, created_at, updated_at, mailing_off)"
                                      " VALUES (?,?,?,?,?,1)", (uid, lang, name, ts, ts))
                await self.db.execute("INSERT INTO apple_accounts(sub, user_id) VALUES (?,?)", (sub, uid))
            return uid

    async def set_apple_refresh(self, user_id: int, token: str) -> None:
        async with self.tx():
            await self.db.execute("UPDATE apple_accounts SET refresh_token=? WHERE user_id=?", (token, user_id))

    async def apple_refresh(self, user_id: int) -> str | None:
        return await self._scalar("SELECT refresh_token FROM apple_accounts WHERE user_id=?", (user_id,))

    async def app_session_new(self, user_id: int, lang: str) -> str:
        token = secrets.token_urlsafe(32)
        async with self.tx():
            await self.db.execute("INSERT INTO app_sessions(token, user_id, lang, created_at) VALUES (?,?,?,?)",
                                  (self._sha(token), user_id, lang, now_iso()))
        return token

    async def app_session(self, token: str) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM app_sessions WHERE token=?", (self._sha(token),))

    async def has_app(self, user_id: int) -> bool:
        """Signed in to the iPhone app on some phone: no need to offer it."""
        return bool(await self._scalar("SELECT EXISTS(SELECT 1 FROM app_sessions WHERE user_id=?)", (user_id,)))

    async def app_session_end(self, token: str) -> None:
        async with self.tx():
            await self.db.execute("DELETE FROM app_sessions WHERE token=?", (self._sha(token),))

    async def set_app_device(self, token: str, device: str | None, sandbox: bool, lang: str) -> None:
        """Where this phone's pushes go. A phone has one owner: whoever signed in on it last."""
        async with self.tx():
            if device:
                await self.db.execute("UPDATE app_sessions SET device=NULL WHERE device=? AND token!=?",
                                      (device, self._sha(token)))
            await self.db.execute("UPDATE app_sessions SET device=?, sandbox=?, lang=? WHERE token=?",
                                  (device, int(sandbox), lang, self._sha(token)))

    async def app_devices(self, user_id: int) -> list[dict[str, Any]]:
        return await self._all("SELECT DISTINCT device, sandbox, lang FROM app_sessions"
                               " WHERE user_id=? AND device IS NOT NULL", (user_id,))

    async def drop_app_device(self, device: str) -> None:
        async with self.tx():
            await self.db.execute("UPDATE app_sessions SET device=NULL WHERE device=?", (device,))

    async def account_busy(self, user_id: int) -> bool:
        """A safe deal under way: somebody's money or membership hangs on this account."""
        return bool(await self._scalar("SELECT COUNT(*) FROM safe_deals WHERE (buyer_id=:u OR seller_id=:u)"
                                       " AND status IN ('accepted','paid')", {"u": user_id}))

    async def erase_account(self, user_id: int) -> list[int]:
        """The person asked to delete the account: the profile, contacts, alerts and sign-ins go, the listings leave
        the catalog without name, phone, text or screenshots. What stays has no name on it: numbers of offers and
        deals, and the records of payments and orders. Returns the listings that were on sale."""
        async with self.tx():
            ts, marks = now_iso(), ",".join("?" * len(LS.LIVE))
            live = [r["id"] for r in await self._all(
                f"SELECT id FROM listings WHERE seller_id=? AND deleted_at IS NULL AND status IN ({marks})",
                (user_id, *LS.LIVE))]
            await self.db.execute(f"UPDATE listings SET status=? WHERE seller_id=? AND status IN ({marks})",
                                  (LS.WITHDRAWN, user_id, *LS.LIVE))
            await self.db.execute("""UPDATE listings SET deleted_at=COALESCE(deleted_at, ?), updated_at=?, seller_name='—',
                seller_phone='', description='', promo_code=NULL, screenshot_file_id=NULL, screenshots=NULL, ocr=NULL
                WHERE seller_id=?""", (ts, ts, user_id))
            await self.db.execute("""UPDATE users SET username=NULL, tg_name=NULL, contact_name=NULL, contact_phone=NULL,
                device=NULL, mailing_off=1, updated_at=? WHERE id=?""", (ts, user_id))
            for table in ("alerts", "alert_hits", "favorites", "app_sessions", "apple_accounts", "app_logins", "screenshot_reads"):
                await self.db.execute(f"DELETE FROM {table} WHERE user_id=?", (user_id,))
            for lid in live:
                await self._log(lid, user_id, "account_deleted")
            return live

    # --------------------------------------------------------------- listings
    async def get_listing(self, listing_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM listings WHERE id=?", (listing_id,))

    @staticmethod
    def is_expired(listing: dict[str, Any], today: date | None = None) -> bool:
        return listing["end_date"] < (today or today_local()).isoformat()

    def is_available(self, listing: dict[str, Any] | None, today: date | None = None) -> bool:
        """Visible in the catalog and open for purchase requests."""
        return (bool(listing) and listing["status"] == LS.APPROVED and not self.is_expired(listing, today)
                and (self.promo_enabled or listing["kind"] != LK.PROMO))

    def percent_for(self, kind: str | None) -> int:
        """The commission of a safe deal: 15% for a membership, 30% for a promo code (the settings)."""
        return self.promo_commission_percent if kind == LK.PROMO else self.commission_percent

    def split(self, listing: dict[str, Any], price: int | None = None) -> Commission:
        """What Repass and the seller get out of a price in a safe deal (the listing's own price by default):
        the commission is inside a price that was listed with it on top, and taken out of an older one."""
        return split_price(price or listing["price"], self.percent_for(listing.get("kind")), bool(listing.get("fee_on_top")))

    def installment(self, listing: dict[str, Any], today: date | None = None,
                    price: int | None = None) -> dict[str, int] | None:
        """How a membership is paid month by month, when its seller lets it: ``{months, monthly, total, fee}``.
        Paid at once the commission is the percent, already in the price. Paid month by month it is a fixed
        sum instead: the buyer pays Repass the ``fee`` at once, before anything else, and then the seller
        their own price — one ``monthly`` payment for every month left. The ``total`` is both together, so
        it is not the listing's price. A listing made before the commission went on top keeps its price
        as it is, spread over the months (``fee`` 0). ``price``: another price than the listing's — the one
        a buyer and the seller agreed on. None: not offered, a promo code, under two months left."""
        if not listing.get("installment") or listing.get("kind") == LK.PROMO or not listing.get("end_date"):
            return None
        spread, fee = price or listing.get("price") or 0, 0
        if listing.get("fee_on_top") and spread > 0:
            fee = self.installment_fee
            spread = fee_inside(spread, self.percent_for(listing.get("kind"))).net  # the seller's own price
        plan = installment_plan(spread, listing["end_date"], today or today_local())
        return {**plan, "total": spread + fee, "fee": fee} if plan else None

    def deal_fees(self, listing: dict[str, Any], price: int, side: str) -> dict[str, Any]:
        """The commission of a price two people agreed on, in sums, as ``side`` may read it: ``safe`` — a safe
        deal, paid at once: the percent (``{price, percent, commission, net, on_top}``); ``inst`` — month by
        month, when the listing offers it: the fixed sum at once (see ``installment``). The commission of a
        listing made before it went on top is the seller's: the buyer of one does not read it. No percent but
        a fixed fee (``safe_fee``): ``safe`` is ``{price, fee, total, net}`` — the buyer pays it on top, both read it."""
        if not self.percent_for(listing.get("kind")):
            safe = {"price": price, "fee": self.safe_fee, "total": price + self.safe_fee, "net": price} if self.safe_fee else None
            return {"safe": safe, "inst": self.installment(listing, price=price)}
        part = self.split(listing, price)
        on_top = bool(listing.get("fee_on_top"))
        safe = {"price": part.price, "percent": part.percent, "commission": part.commission, "net": part.net,
                "on_top": on_top} if part.commission and (on_top or side == SELLER) else None  # none: nothing to say
        return {"safe": safe, "inst": self.installment(listing, price=price)}

    @staticmethod
    def _pay_fields(draft: dict[str, Any]) -> tuple[int, int]:
        """fee_on_top, installment. Only a membership is paid month by month."""
        return (int(bool(draft.get("fee_on_top"))),
                int(bool(draft.get("installment")) and draft.get("kind") != LK.PROMO))

    @staticmethod
    def _check_draft(draft: dict[str, Any]) -> None:
        # The name and the phone are shown to every buyer: without them nobody can reach the seller.
        required = ("city", "end_date", "price", "seller_name", "seller_phone")
        if any(draft.get(k) in (None, "") for k in required):
            raise RepoError("incomplete")
        kind = draft.get("kind") or LK.MEMBERSHIP
        if kind not in LK.ALL:
            raise RepoError("incomplete")
        if kind == LK.PROMO:
            if not draft.get("promo_code") or not draft.get("tariff"):  # tariff: what the promo code gives
                raise RepoError("incomplete")
            return  # a promo code has no start date and no installments: they are not stored
        if draft.get("start_date") and draft["start_date"] >= draft["end_date"]:
            raise RepoError("bad_start")
        if draft.get("club", FIT) not in CLUBS:
            raise RepoError("incomplete")

    @staticmethod
    def _bonus(draft: dict[str, Any]) -> int:
        return int(draft.get("bonus_days") or 0) if draft.get("kind") != LK.PROMO and is_fit(draft) else 0

    @staticmethod
    def _club(draft: dict[str, Any]) -> str:
        return FIT if draft.get("kind") == LK.PROMO else (draft.get("club") or FIT)

    @staticmethod
    def _end(draft: dict[str, Any]) -> str:
        """A draft has the end date from the 1Fit card; the listing keeps the real one, the bonus days after it."""
        return with_bonus(draft["end_date"], Repo._bonus(draft))

    @staticmethod
    def _tariff(draft: dict[str, Any]) -> str:
        """Only a promo code says what it gives; a membership shows the months left instead of a tariff name."""
        return draft.get("tariff") or "" if draft.get("kind") == LK.PROMO else ""

    @staticmethod
    def _kind_fields(draft: dict[str, Any]) -> tuple[Any, ...]:
        """kind, promo_code, tariff_days, freeze_days, start_date, paid_in_full, monthly_payment, payments_left."""
        if draft.get("kind") == LK.PROMO:
            return LK.PROMO, draft["promo_code"], None, None, None, None, None, None
        if not is_fit(draft):  # another club: paid for, no 1Fit tariff
            return LK.MEMBERSHIP, None, None, draft.get("freeze_days"), draft.get("start_date"), 1, None, None
        return (LK.MEMBERSHIP, None, draft.get("tariff_days"), draft.get("freeze_days"), draft.get("start_date"),
                1, None, None)

    @staticmethod
    def _shots(draft: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
        """screenshot_file_id, screenshots (JSON list, at most 3), ocr (JSON) from a draft."""
        ids = [i for i in (draft.get("screenshot_file_ids") or []) if i][:3]
        if not ids and draft.get("screenshot_file_id"):
            ids = [draft["screenshot_file_id"]]
        read = draft.get("ocr") or None
        return (ids[0] if ids else None, json.dumps(ids) if ids else None,
                json.dumps(read, ensure_ascii=False) if read else None)

    @staticmethod
    def screenshot_ids(listing: dict[str, Any]) -> list[str]:
        """All screenshots of a listing; old ones have only screenshot_file_id."""
        if listing.get("screenshots"):
            try:
                return [i for i in json.loads(listing["screenshots"]) if i][:3]
            except (TypeError, ValueError):
                pass
        return [listing["screenshot_file_id"]] if listing.get("screenshot_file_id") else []

    @staticmethod
    def ocr_of(listing: dict[str, Any]) -> dict[str, Any]:
        try:
            return json.loads(listing.get("ocr") or "{}") or {}
        except (TypeError, ValueError):
            return {}

    async def save_screenshot_read(self, file_id: str, user_id: int, data: dict[str, Any]) -> None:
        async with self.tx():
            await self.db.execute(
                "INSERT OR REPLACE INTO screenshot_reads(file_id, user_id, data, created_at) VALUES (?,?,?,?)",
                (file_id, user_id, json.dumps(data, ensure_ascii=False), now_iso()),
            )

    async def screenshot_reads(self, file_ids: list[str], user_id: int) -> list[dict[str, Any]]:
        """What was read from these screenshots, in their order; only the uploader's own."""
        out = []
        for file_id in file_ids:
            row = await self._one("SELECT data FROM screenshot_reads WHERE file_id=? AND user_id=?", (file_id, user_id))
            out.append(json.loads(row["data"]) if row else {})
        return out

    @staticmethod
    def _auto_fields(draft: dict[str, Any]) -> tuple[int, None]:
        """price_auto, payments_as_of: whether the price follows the days; the second is a column no longer used."""
        membership = draft.get("kind") != LK.PROMO
        return int(bool(draft.get("price_auto")) and membership and is_fit(draft)), None  # the advice is 1Fit's only

    async def create_listing(self, seller_id: int, lang: str, draft: dict[str, Any], fee: int = 0,
                             accepted: bool = False) -> int:
        """``fee``: what the seller pays to place it; until then it waits as unpaid, unseen by the admins.
        ``accepted``: the seller ticked «I accept the offer and the commission of a safe deal».
        ``draft["fee_on_top"]``: the price already has the commission on top of the seller's own (the forms
        do it for every new listing); ``draft["installment"]``: the buyer may pay month by month."""
        self._check_draft(draft)
        async with self.tx():
            await self._check_limit(seller_id)
            ts = now_iso()
            cur = await self.db.execute(
                """INSERT INTO listings(seller_id, lang, city, tariff, end_date, kind, promo_code, tariff_days, freeze_days,
                       start_date,
                       paid_in_full, monthly_payment, payments_left, price, price_negotiable,
                       description, screenshot_file_id, seller_name, seller_phone, commission_accepted_price,
                       commission_percent, price_auto, payments_as_of, screenshots, ocr, status, created_at, updated_at,
                       fee_amount, bonus_days, club, fee_on_top, installment, long_discount)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)""",
                (
                    seller_id, lang, draft["city"], self._tariff(draft), self._end(draft), *self._kind_fields(draft),
                    draft["price"], int(bool(draft.get("price_negotiable"))),
                    draft.get("description") or "", self._shots(draft)[0],
                    draft["seller_name"], draft.get("seller_phone") or "", draft["price"],
                    self.percent_for(draft.get("kind")), *self._auto_fields(draft), *self._shots(draft)[1:],
                    LS.UNPAID if fee > 0 else LS.PENDING, ts, ts, fee if fee > 0 else None, self._bonus(draft),
                    self._club(draft), *self._pay_fields(draft),
                ),
            )
            listing_id = cur.lastrowid
            if accepted:
                await self.db.execute("UPDATE listings SET terms_accepted_at=? WHERE id=?", (ts, listing_id))
            await self._log(listing_id, seller_id, "created", price=draft["price"])
            return listing_id

    async def update_listing_by_seller(self, listing_id: int, seller_id: int, lang: str, draft: dict[str, Any]) -> None:
        self._check_draft(draft)
        async with self.tx():
            listing = await self.seller_listing(listing_id, seller_id)
            if not listing:
                raise RepoError("not_found")
            if listing["status"] not in LS.SELLER_EDITABLE:
                raise RepoError("bad_status")
            if not self.is_live(listing):  # a withdrawn, removed, rejected or run-out one goes back on sale
                await self._check_limit(seller_id, listing_id)
            # Paid once, edited for free: only a listing still waiting for its fee stays unpaid.
            status = LS.UNPAID if self.fee_due(listing) else LS.PENDING
            await self.db.execute(
                """UPDATE listings SET lang=?, city=?, tariff=?, end_date=?, kind=?, promo_code=?, tariff_days=?, freeze_days=?, start_date=?,
                       paid_in_full=?, monthly_payment=?, payments_left=?, price=?, price_negotiable=?, description=?,
                       screenshot_file_id=?, seller_name=?, seller_phone=?, commission_accepted_price=?, commission_percent=?,
                       price_auto=?, payments_as_of=?, screenshots=?, ocr=?, status=?, reject_reason=NULL, published_at=NULL, sale_reported_at=NULL, updated_at=?,
                       bonus_days=?, club=?, installment=?, long_discount=1
                   WHERE id=?""",
                (
                    lang, draft["city"], self._tariff(draft), self._end(draft), *self._kind_fields(draft), draft["price"],
                    int(bool(draft.get("price_negotiable"))),
                    draft.get("description") or "", self._shots(draft)[0],
                    draft["seller_name"], draft.get("seller_phone") or "", draft["price"],
                    self.percent_for(draft.get("kind")), *self._auto_fields(draft), *self._shots(draft)[1:],
                    status, now_iso(), self._bonus(draft), self._club(draft), self._pay_fields(draft)[1], listing_id,
                ),
            )
            await self._log(listing_id, seller_id, "edited", price=draft["price"])

    @classmethod
    def is_live(cls, listing: dict[str, Any], today: date | None = None) -> bool:
        """On sale or on its way there (LS.LIVE), and not over yet: what the one-listing limit counts."""
        return listing["status"] in LS.LIVE and not cls.is_expired(listing, today) and not listing["deleted_at"]

    async def listing_limit_hit(self, seller_id: int, exclude: int = 0) -> dict[str, Any] | None:
        """The seller's newest live listing (``is_live``) other than ``exclude`` when they have ``listings_max``
        of them already, so may not place another; None when they may (or there is no limit)."""
        if not self.listings_max:
            return None
        marks = ",".join("?" * len(LS.LIVE))
        rows = await self._all(
            f"SELECT * FROM listings WHERE seller_id=? AND id!=? AND deleted_at IS NULL AND status IN ({marks})"
            " AND end_date>=? ORDER BY id DESC", (seller_id, exclude, *LS.LIVE, today_local().isoformat()))
        return rows[0] if len(rows) >= self.listings_max else None

    async def _check_limit(self, seller_id: int, exclude: int = 0) -> None:
        """Inside ``tx()``: RepoError("limit") when the seller has as many live listings as allowed."""
        if await self.listing_limit_hit(seller_id, exclude):
            raise RepoError("limit")

    async def seller_listings(self, seller_id: int, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
        total = await self._scalar("SELECT COUNT(*) FROM listings WHERE seller_id=? AND deleted_at IS NULL", (seller_id,))
        rows = await self._all(
            "SELECT * FROM listings WHERE seller_id=? AND deleted_at IS NULL ORDER BY id DESC LIMIT ? OFFSET ?",
            (seller_id, limit, offset)
        )
        return rows, total

    async def seller_listing(self, listing_id: int, seller_id: int) -> dict[str, Any] | None:
        """The seller's own listing; None for somebody else's and for one they deleted."""
        listing = await self.get_listing(listing_id)
        return listing if listing and listing["seller_id"] == seller_id and not listing["deleted_at"] else None

    async def delete_by_seller(self, listing_id: int, seller_id: int) -> None:
        """«Delete»: the seller no longer sees it and neither do the buyers. The row stays: an admin can restore it."""
        async with self.tx():
            listing = await self.seller_listing(listing_id, seller_id)
            if not listing:
                raise RepoError("not_found")
            if listing["status"] not in LS.SELLER_DELETABLE:
                raise RepoError("bad_status")
            await self.db.execute("UPDATE listings SET deleted_at=?, updated_at=? WHERE id=?", (now_iso(), now_iso(), listing_id))
            await self._log(listing_id, seller_id, "deleted")

    async def restore(self, listing_id: int, admin_id: int) -> dict[str, Any]:
        """An admin gives a deleted listing back to its seller, in the status it had."""
        async with self.tx():
            listing = await self.get_listing(listing_id)
            if not listing:
                raise RepoError("not_found")
            if not listing["deleted_at"]:
                raise RepoError("already")
            await self.db.execute("UPDATE listings SET deleted_at=NULL, updated_at=? WHERE id=?", (now_iso(), listing_id))
            await self._log(listing_id, admin_id, "restored")
            return await self.get_listing(listing_id)

    @classmethod
    def can_relist(cls, listing: dict[str, Any]) -> bool:
        """An admin may put it back on sale: it is off sale and has time left. Not after a finished safe deal:
        the membership is the buyer's by then."""
        return (listing["status"] in LS.ADMIN_RELISTABLE and not cls.is_expired(listing)
                and not (listing["status"] == LS.SOLD and listing["final_price_confirmed"]))

    @staticmethod
    def can_admin_sell(listing: dict[str, Any]) -> bool:
        return listing["status"] in LS.ADMIN_SELLABLE and not listing["deleted_at"]

    async def relist(self, listing_id: int, admin_id: int) -> dict[str, Any]:
        """An admin puts a sold, withdrawn, rejected or taken down listing back in the catalog, also one its seller
        deleted. One whose fee was never paid waits for the fee again. It keeps its place by date: the buyers'
        alerts are not sent twice."""
        async with self.tx():
            listing = await self.get_listing(listing_id)
            if not listing:
                raise RepoError("not_found")
            if not self.can_relist(listing):
                raise RepoError("bad_status")
            ts, status = now_iso(), LS.UNPAID if self.fee_due(listing) else LS.APPROVED
            await self.db.execute(
                """UPDATE listings SET status=?, deleted_at=NULL, sale_reported_at=NULL, reject_reason=NULL,
                       published_at=CASE WHEN ?=? THEN COALESCE(published_at, ?) END, updated_at=? WHERE id=?""",
                (status, status, LS.APPROVED, ts, ts, listing_id))
            await self._log(listing_id, admin_id, "relisted", was=listing["status"])
            return await self.get_listing(listing_id)

    async def sold_by_admin(self, listing_id: int, admin_id: int) -> dict[str, Any]:
        """An admin marks it sold for the seller: a month in the catalog as «Sold», without the contacts."""
        async with self.tx():
            listing = await self.get_listing(listing_id)
            if not listing:
                raise RepoError("not_found")
            if not self.can_admin_sell(listing):
                raise RepoError("bad_status")
            ts = now_iso()
            await self.db.execute("UPDATE listings SET status=?, sale_reported_at=?, updated_at=? WHERE id=?",
                                  (LS.SOLD, ts, ts, listing_id))
            await self._log(listing_id, admin_id, "sold", by="admin", was=listing["status"])
            return await self.get_listing(listing_id)

    async def take_down_blocked(self, seller_id: int) -> list[int]:
        """The seller blocked the bot: buyers could not reach them through it, nor the operator ask them anything.
        Their listings in the catalog or in moderation are taken down (as by an admin). Returns their ids."""
        async with self.tx():
            rows = await self._all(
                "SELECT id FROM listings WHERE seller_id=? AND status IN (?,?) AND deleted_at IS NULL ORDER BY id",
                (seller_id, LS.PENDING, LS.APPROVED))
            ids = [r["id"] for r in rows]
            ts = now_iso()
            for lid in ids:
                await self.db.execute("UPDATE listings SET status=?, updated_at=? WHERE id=?", (LS.REMOVED, ts, lid))
                await self._log(lid, seller_id, "removed_blocked")
            return ids

    async def withdraw_by_seller(self, listing_id: int, seller_id: int) -> None:
        async with self.tx():
            listing = await self.seller_listing(listing_id, seller_id)
            if not listing:
                raise RepoError("not_found")
            if listing["status"] not in LS.SELLER_WITHDRAWABLE:
                raise RepoError("bad_status")
            await self.db.execute(
                "UPDATE listings SET status=?, updated_at=? WHERE id=?", (LS.WITHDRAWN, now_iso(), listing_id)
            )
            await self._log(listing_id, seller_id, "withdrawn")

    async def mark_sold(self, listing_id: int, seller_id: int) -> None:
        """The seller sold it to a buyer who called: it leaves the catalog for good."""
        async with self.tx():
            listing = await self.seller_listing(listing_id, seller_id)
            if not listing:
                raise RepoError("not_found")
            if listing["status"] not in LS.SELLER_SELLABLE:
                raise RepoError("bad_status")
            ts = now_iso()
            await self.db.execute(
                "UPDATE listings SET status=?, sale_reported_at=?, updated_at=? WHERE id=?",
                (LS.SOLD, ts, ts, listing_id),
            )
            await self._log(listing_id, seller_id, "sold")

    # ------------------------------------------------------------- listing fee
    @staticmethod
    def fee_due(listing: dict[str, Any]) -> bool:
        """A fee was set when it was created and has not been paid (withdrawing it does not waive it)."""
        return bool(listing.get("fee_amount")) and not listing.get("fee_paid_at")

    async def fee_problem(self, listing_id: int, user_id: int, amount: int | None = None) -> str | None:
        """Why this listing cannot be paid for now (None: it can). Checked before Telegram takes the money."""
        listing = await self.seller_listing(listing_id, user_id)
        if not listing:
            return "not_found"
        if listing["status"] != LS.UNPAID or not self.fee_due(listing):
            return "already"
        if amount is not None and amount != listing["fee_amount"]:
            return "stale"  # the fee changed since the invoice was sent
        return None

    async def pay_fee(self, listing_id: int, user_id: int, amount: int, currency: str, charge_id: str,
                      provider_charge_id: str | None = None) -> tuple[dict[str, Any], bool]:
        """Telegram took the money: the listing goes to moderation. Returns (listing, first time).
        The same charge reported twice is recorded once; a payment is never lost, even for a listing
        that was withdrawn meanwhile (the admin sees it and can refund or publish)."""
        async with self.tx():
            if await self._one("SELECT id FROM fee_payments WHERE charge_id=?", (charge_id,)):
                return await self.get_listing(listing_id), False
            return await self._record_fee(listing_id, user_id, amount, currency, charge_id, provider_charge_id)

    @staticmethod
    def can_mark_paid(listing: dict[str, Any]) -> bool:
        """An admin may confirm a payment made by hand: for a listing that waits for its fee, and for one
        placed for free that is in moderation or in the catalog (the seller paid later, for the badge)."""
        if listing.get("fee_paid_at"):
            return False
        if listing["status"] == LS.UNPAID:
            return bool(listing.get("fee_amount"))
        return listing["status"] in (LS.PENDING, LS.APPROVED)

    async def pay_fee_manually(self, listing_id: int, admin_id: int, fee: int = 0) -> tuple[dict[str, Any], int]:
        """An admin confirms the seller paid the operator by hand. An unpaid listing goes to moderation;
        one already in moderation or in the catalog stays there, now paid: the badge, and above the free ones.
        ``fee``: today's fee, for a listing that was placed for free. Returns (listing, amount)."""
        async with self.tx():
            listing = await self.get_listing(listing_id)
            if not listing:
                raise RepoError("not_found")
            if not self.can_mark_paid(listing):
                raise RepoError("already")
            amount = listing["fee_amount"] or fee
            if not listing["fee_amount"]:
                await self.db.execute("UPDATE listings SET fee_amount=? WHERE id=?", (amount, listing_id))
            listing, _ = await self._record_fee(listing_id, listing["seller_id"], amount, "UZS",
                                                f"manual:{listing_id}:{admin_id}:{now_iso()}", None)
            await self._log(listing_id, admin_id, "fee_manual", amount=amount)
        return listing, amount

    async def _record_fee(self, listing_id: int, user_id: int, amount: int, currency: str, charge_id: str,
                          provider_charge_id: str | None) -> tuple[dict[str, Any], bool]:
        """Inside a transaction: the payment row, and the listing moves from unpaid to moderation."""
        listing = await self.get_listing(listing_id)
        if not listing:
            raise RepoError("not_found")
        ts = now_iso()
        await self.db.execute(
            """INSERT INTO fee_payments(listing_id, user_id, amount, currency, charge_id, provider_charge_id,
                   paid_at) VALUES (?,?,?,?,?,?,?)""",
            (listing_id, user_id, amount, currency, charge_id, provider_charge_id, ts),
        )
        first = not listing["fee_paid_at"]
        if first:
            await self.db.execute(
                "UPDATE listings SET fee_paid_at=?, fee_charge_id=?, updated_at=? WHERE id=?",
                (ts, charge_id, ts, listing_id),
            )
            await self.db.execute(
                "UPDATE listings SET status=? WHERE id=? AND status=?", (LS.PENDING, listing_id, LS.UNPAID)
            )
        await self._log(listing_id, user_id, "fee_paid", amount=amount, charge_id=charge_id, first=first)
        return await self.get_listing(listing_id), first

    async def _refund_fee(self, listing_id: int, charge_id: str) -> dict[str, Any] | None:
        """Inside a transaction: the payment was returned. If it was the one that paid the listing,
        the listing owes the fee again and leaves moderation and the catalog until it is paid."""
        ts = now_iso()
        await self.db.execute("UPDATE fee_payments SET refunded_at=? WHERE charge_id=? AND refunded_at IS NULL",
                              (ts, charge_id))
        listing = await self.get_listing(listing_id)
        if listing and listing["fee_charge_id"] == charge_id:
            await self.db.execute("UPDATE listings SET fee_paid_at=NULL, fee_charge_id=NULL, updated_at=? WHERE id=?",
                                  (ts, listing_id))
            await self.db.execute("UPDATE listings SET status=?, published_at=NULL WHERE id=? AND status IN (?,?)",
                                  (LS.UNPAID, listing_id, LS.PENDING, LS.APPROVED))
        await self._log(listing_id, None, "fee_refunded", charge_id=charge_id)
        return await self.get_listing(listing_id)

    # ------------------------------------------------------------ paid promotion
    BOOST_PENDING, BOOST_PAID, BOOST_REFUNDED = "pending", "paid", "refunded"

    def can_boost(self, listing: dict[str, Any] | None) -> bool:
        """Promotion is for a listing buyers see: in the catalog and not ended."""
        return bool(listing) and listing["status"] == LS.APPROVED and not self.is_expired(listing)

    @staticmethod
    def boost_state(listing: dict[str, Any], now: str | None = None) -> dict[str, Any]:
        """What is on now: ``top_until`` / ``vip_until`` (None once over) and the raises still to come."""
        now = now or now_iso()
        live = lambda value: value if value and value > now else None  # noqa: E731
        return {"top_until": live(listing.get("top_until")), "vip_until": live(listing.get("vip_until")),
                "bumps_left": listing.get("bumps_left") or 0}

    @staticmethod
    def _boost_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
        return {**row, "items": json.loads(row["items"])} if row else None

    async def boost_order(self, order_id: int) -> dict[str, Any] | None:
        return self._boost_row(await self._one("SELECT * FROM boost_orders WHERE id=?", (order_id,)))

    async def create_boost(self, listing_id: int, user_id: int, items: list[str]) -> dict[str, Any]:
        """The seller picked a pack or services for their listing: an order that waits for the money."""
        codes = boost.parse(items)
        async with self.tx():
            listing = await self.seller_listing(listing_id, user_id)
            if not listing:
                raise RepoError("not_found")
            if not self.can_boost(listing):
                raise RepoError("not_available")
            cur = await self.db.execute(
                "INSERT INTO boost_orders(listing_id, user_id, items, amount, status, created_at) VALUES (?,?,?,?,?,?)",
                (listing_id, user_id, json.dumps(codes), boost.total(codes), self.BOOST_PENDING, now_iso()))
            await self._log(listing_id, user_id, "boost_ordered", order=cur.lastrowid, items=codes)
            return await self.boost_order(cur.lastrowid)

    async def boost_problem(self, order_id: int, user_id: int | None = None, amount: int | None = None) -> str | None:
        """Why this order cannot be paid now (None: it can). Checked before the money is taken."""
        order = await self.boost_order(order_id)
        if not order or (user_id is not None and order["user_id"] != user_id):
            return "not_found"
        if order["status"] != self.BOOST_PENDING:
            return "already"
        if amount is not None and amount != order["amount"]:
            return "stale"
        if not self.can_boost(await self.get_listing(order["listing_id"])):
            return "not_available"
        return None

    async def pay_boost(self, order_id: int, charge_id: str, actor_id: int | None = None,
                        ) -> tuple[dict[str, Any], dict[str, Any], bool]:
        """The money came in: the order is paid and its effect goes on. Returns (order, listing, first time);
        the same payment reported twice changes nothing."""
        async with self.tx():
            return await self._pay_boost(order_id, charge_id, actor_id)

    async def _pay_boost(self, order_id: int, charge_id: str, actor_id: int | None = None,
                         ) -> tuple[dict[str, Any], dict[str, Any], bool]:
        """Inside a transaction (Payme's handlers hold one of their own)."""
        order = await self.boost_order(order_id)
        if not order:
            raise RepoError("not_found")
        if order["status"] != self.BOOST_PENDING:
            return order, await self.get_listing(order["listing_id"]), False
        await self.db.execute("UPDATE boost_orders SET status=?, charge_id=?, paid_at=? WHERE id=?",
                              (self.BOOST_PAID, charge_id, now_iso(), order_id))
        await self._apply_boost(order["listing_id"], order["items"])
        await self._log(order["listing_id"], actor_id or order["user_id"], "boost_paid", order=order_id,
                        amount=order["amount"], charge_id=charge_id)
        return await self.boost_order(order_id), await self.get_listing(order["listing_id"]), True

    async def refund_boost(self, charge_id: str) -> dict[str, Any] | None:
        """Inside a transaction: the payment was returned. The order is marked; what it already gave is the
        admins' to take back (they hear about it)."""
        order = self._boost_row(await self._one("SELECT * FROM boost_orders WHERE charge_id=?", (charge_id,)))
        if order and order["status"] == self.BOOST_PAID:
            await self.db.execute("UPDATE boost_orders SET status=? WHERE id=?", (self.BOOST_REFUNDED, order["id"]))
            await self._log(order["listing_id"], None, "boost_refunded", order=order["id"], charge_id=charge_id)
            return await self.boost_order(order["id"])
        return None

    async def _apply_boost(self, listing_id: int, codes: list[str]) -> None:
        """Inside a transaction. Days are added to what is still running; the first raise happens now
        unless one is already scheduled."""
        listing = await self.get_listing(listing_id)
        now = datetime.now(timezone.utc)
        stamp = lambda moment: moment.isoformat(timespec="seconds")  # noqa: E731
        eff = boost.effects(codes)

        def extend(current: str | None, days: int) -> str | None:
            if not days:
                return current
            start = max(now, datetime.fromisoformat(current)) if current else now
            return stamp(start + timedelta(days=days))

        bumps, bump_at, sort_at = (listing["bumps_left"] or 0) + eff["bumps"], listing["bump_at"], listing["sort_at"]
        if eff["bumps"] and (not bump_at or bump_at <= stamp(now)):
            bumps, sort_at = bumps - 1, stamp(now)
            bump_at = stamp(now + timedelta(hours=boost.BUMP_EVERY_HOURS)) if bumps else None
        await self.db.execute(
            "UPDATE listings SET top_until=?, vip_until=?, bumps_left=?, bump_at=?, sort_at=? WHERE id=?",
            (extend(listing["top_until"], eff["top_days"]), extend(listing["vip_until"], eff["vip_days"]),
             bumps, bump_at, sort_at, listing_id))

    async def bump_due(self, now: datetime | None = None) -> int:
        """The raises that are due: each listing goes to the first place among the ordinary ones, as if it
        were published now. One that is out of the catalog keeps its raises for when it is back."""
        now = now or datetime.now(timezone.utc)
        ts = now.isoformat(timespec="seconds")
        nxt = (now + timedelta(hours=boost.BUMP_EVERY_HOURS)).isoformat(timespec="seconds")
        async with self.tx():
            cur = await self.db.execute(
                """UPDATE listings SET sort_at=?, bumps_left=bumps_left-1,
                       bump_at=CASE WHEN bumps_left > 1 THEN ? ELSE NULL END
                   WHERE bumps_left > 0 AND bump_at IS NOT NULL AND bump_at <= ? AND status=?""",
                (ts, nxt, ts, LS.APPROVED))
            return cur.rowcount

    async def catalog_vip(self, today: date | None = None, limit: int = boost.VIP_SHOWN) -> list[dict[str, Any]]:
        """The VIP block above the catalog: on sale, paid for, whatever the filter; the latest paid first."""
        return await self._all(
            "SELECT * FROM listings WHERE status=? AND end_date>=? AND vip_until>?" + self._kind_filter()
            + " ORDER BY vip_until DESC, id DESC LIMIT ?",
            (LS.APPROVED, (today or today_local()).isoformat(), now_iso(), limit))

    # ---------------------------------------------------------- buyers reaching sellers
    # offer: pressed «Offer my price»; safe: pressed «Safe deal through Repass»
    CONTACT_ACTIONS = ("view", "call", "telegram", "copy", "offer", "safe")
    CONTACT_REPEAT_SECONDS = 600  # the same tap again within 10 minutes is not a new contact

    async def log_contact(self, listing_id: int, user_id: int, action: str) -> bool:
        """A buyer saw or used the seller's contacts. The seller's own taps are not counted."""
        if action not in self.CONTACT_ACTIONS:
            return False
        listing = await self.get_listing(listing_id)
        if not listing or listing["seller_id"] == user_id:
            return False
        since = (datetime.now(timezone.utc) - timedelta(seconds=self.CONTACT_REPEAT_SECONDS)).isoformat(timespec="seconds")
        async with self.tx():
            if await self._scalar("SELECT 1 FROM contact_events WHERE listing_id=? AND user_id=? AND action=?"
                                  " AND created_at>=?", (listing_id, user_id, action, since)):
                return False
            await self.db.execute("INSERT INTO contact_events(listing_id, user_id, action, created_at) VALUES (?,?,?,?)",
                                  (listing_id, user_id, action, now_iso()))
        return True

    async def contact_buyers(self, listing_id: int, limit: int = 50) -> list[dict[str, Any]]:
        """Who reached this seller, most recent first: one row per buyer with how and when."""
        return await self._all(
            """SELECT e.user_id, u.username, u.tg_name, u.contact_name, u.contact_phone,
                      SUM(e.action='view') AS views, SUM(e.action='call') AS calls,
                      SUM(e.action='telegram') AS telegram, SUM(e.action='copy') AS copies,
                      SUM(e.action='offer') AS offer_taps, SUM(e.action='safe') AS safe_taps,
                      MIN(e.created_at) AS first_at, MAX(e.created_at) AS last_at
               FROM contact_events e LEFT JOIN users u ON u.id = e.user_id
               WHERE e.listing_id=? GROUP BY e.user_id ORDER BY last_at DESC LIMIT ?""", (listing_id, limit))

    async def contact_counts(self, listing_id: int) -> dict[str, int]:
        """buyers: everyone who opened the contacts; reached: those who tapped the phone, Telegram or «Call»."""
        row = await self._one(
            """SELECT COUNT(DISTINCT user_id) AS buyers,
                      COUNT(DISTINCT CASE WHEN action NOT IN ('view', 'offer', 'safe') THEN user_id END) AS reached
               FROM contact_events WHERE listing_id=?""", (listing_id,))
        return {"buyers": row["buyers"] or 0, "reached": row["reached"] or 0}

    VIEWS_EVERY_DAYS = 3  # how often a seller hears how many times the listing was looked at

    async def views_due(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Run once a day: the listings on sale whose sellers have not heard about their views for three days
        (since it was published, for a new one), with ``views`` — how many times buyers opened it in those
        days. Every one of them is marked as told; those nobody opened are not returned — there is nothing
        to say. The run comes at the same hour every day, hence the hours of slack."""
        now = now or datetime.now(timezone.utc)
        since = (now - timedelta(days=self.VIEWS_EVERY_DAYS)).isoformat(timespec="seconds")
        due = (now - timedelta(days=self.VIEWS_EVERY_DAYS) + timedelta(hours=6)).isoformat(timespec="seconds")
        out = []
        async with self.tx():
            rows = await self._all(
                """SELECT * FROM listings WHERE status=? AND deleted_at IS NULL
                   AND COALESCE(views_notified_at, published_at, created_at) <= ? ORDER BY id""", (LS.APPROVED, due))
            for listing in rows:
                if not self.is_available(listing):
                    continue
                told = listing["views_notified_at"] or ""  # never counted twice, whenever the last run was
                views = await self._scalar(
                    "SELECT COUNT(*) FROM contact_events WHERE listing_id=? AND action='view' AND created_at>?",
                    (listing["id"], max(since, told)))
                await self.db.execute("UPDATE listings SET views_notified_at=? WHERE id=?",
                                      (now.isoformat(timespec="seconds"), listing["id"]))
                if views:
                    out.append({**listing, "views": views})
        return out

    # ------------------------------------------------------------ the three-day mailing (bot/mailing.py)
    MAILING_EVERY_DAYS = 3

    async def mailing_users(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Everyone who did not turn the mailing off: ``id`` and ``due`` — three days since the last one (since they
        came, for a new person). The run comes at the same hour every day, hence the hours of slack."""
        now = now or datetime.now(timezone.utc)
        due = (now - timedelta(days=self.MAILING_EVERY_DAYS) + timedelta(hours=6)).isoformat(timespec="seconds")
        return await self._all("SELECT id, COALESCE(mailed_at, created_at) <= ? AS due FROM users"
                               " WHERE mailing_off=0 AND id<? ORDER BY id", (due, APPLE_ID_BASE))

    async def mark_mailed(self, user_id: int) -> None:
        async with self.tx():
            await self.db.execute("UPDATE users SET mailed_at=? WHERE id=?", (now_iso(), user_id))

    async def set_mailing_off(self, user_id: int, off: bool) -> None:
        async with self.tx():
            await self.db.execute("UPDATE users SET mailing_off=? WHERE id=?", (int(off), user_id))

    async def listings_with_views(self) -> dict[int, list[dict[str, Any]]]:
        """Seller id -> their listings in the catalog, each with ``views``: how many times buyers opened it in the
        last three days."""
        since = (datetime.now(timezone.utc) - timedelta(days=self.VIEWS_EVERY_DAYS)).isoformat(timespec="seconds")
        views = {r["listing_id"]: r["n"] for r in await self._all(
            "SELECT listing_id, COUNT(*) AS n FROM contact_events WHERE action='view' AND created_at>?"
            " GROUP BY listing_id", (since,))}
        out: dict[int, list[dict[str, Any]]] = {}
        for row in await self._all("SELECT * FROM listings WHERE status=? AND deleted_at IS NULL ORDER BY id", (LS.APPROVED,)):
            if self.is_available(row):
                out.setdefault(row["seller_id"], []).append({**row, "views": views.get(row["id"], 0)})
        return out

    # ---------------------------------------------------------- Payme transactions
    # Callers hold ``tx()``: Payme's calls for one listing must not interleave.
    # ``desk``: which Payme cash desk (payme.Desk.name) — Repass's own (main) or «Питание»'s.
    async def payme_get(self, payme_id: str, desk: str = "main") -> dict[str, Any] | None:
        return await self._one("SELECT * FROM payme_transactions WHERE payme_id=? AND desk=?", (payme_id, desk))

    async def payme_active(self, listing_id: int, desk: str = "main") -> list[dict[str, Any]]:
        return await self._all("SELECT * FROM payme_transactions WHERE listing_id=? AND state=1 AND desk=?",
                               (listing_id, desk))

    async def payme_insert(self, payme_id: str, listing_id: int, amount: int, payme_time: int,
                           create_time: int, desk: str = "main") -> dict[str, Any]:
        await self.db.execute(
            """INSERT INTO payme_transactions(payme_id, listing_id, amount, payme_time, create_time, state, desk)
               VALUES (?,?,?,?,?,1,?)""", (payme_id, listing_id, amount, payme_time, create_time, desk))
        return await self.payme_get(payme_id, desk)

    async def payme_update(self, payme_id: str, **fields: Any) -> dict[str, Any]:
        sets = ", ".join(f"{k}=?" for k in fields)
        await self.db.execute(f"UPDATE payme_transactions SET {sets} WHERE payme_id=?", (*fields.values(), payme_id))
        return await self._one("SELECT * FROM payme_transactions WHERE payme_id=?", (payme_id,))

    async def payme_statement(self, start: int, end: int, desk: str = "main") -> list[dict[str, Any]]:
        return await self._all(
            "SELECT * FROM payme_transactions WHERE payme_time BETWEEN ? AND ? AND desk=? ORDER BY payme_time",
            (start, end, desk))

    # ------------------------------------------------------------------ offers
    OFFER_ANSWER_HOURS = 24  # an offer nobody answered for this long is closed

    async def get_offer(self, offer_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM offers WHERE id=?", (offer_id,))

    @staticmethod
    def side_of(offer: dict[str, Any], user_id: int) -> str | None:
        return SELLER if user_id == offer["seller_id"] else BUYER if user_id == offer["buyer_id"] else None

    async def party_offer(self, offer_id: int, user_id: int) -> tuple[dict[str, Any], str]:
        """The offer and the user's side in it; other people's offers do not exist."""
        offer = await self.get_offer(offer_id)
        side = self.side_of(offer, user_id) if offer else None
        if not side:
            raise RepoError("not_found")
        return offer, side

    @staticmethod
    def waits_for(offer: dict[str, Any], side: str) -> bool:
        """This side has a price to answer."""
        return offer["status"] == OS.OPEN and offer["turn"] == side

    async def open_offer(self, listing_id: int, buyer_id: int) -> dict[str, Any] | None:
        """The buyer's offer on this listing that is still being bargained (at most one)."""
        return await self._one("SELECT * FROM offers WHERE listing_id=? AND buyer_id=? AND status=?",
                               (listing_id, buyer_id, OS.OPEN))

    async def user_offers(self, user_id: int, limit: int = 50) -> list[dict[str, Any]]:
        """The user's offers as a buyer and as a seller: the open ones first, then the latest."""
        return await self._all(
            """SELECT * FROM offers WHERE buyer_id=:u OR seller_id=:u
               ORDER BY CASE WHEN status='open' THEN 0 ELSE 1 END, updated_at DESC, id DESC LIMIT :lim""",
            {"u": user_id, "lim": limit})

    async def offers_waiting(self, user_id: int) -> int:
        """How many offers wait for this user's answer (the badge in the Mini App)."""
        return await self._scalar(
            """SELECT COUNT(*) FROM offers WHERE status='open'
               AND ((turn='seller' AND seller_id=:u) OR (turn='buyer' AND buyer_id=:u))""", {"u": user_id})

    async def listing_offers_count(self, listing_id: int) -> int:
        return await self._scalar("SELECT COUNT(*) FROM offers WHERE listing_id=? AND status=?", (listing_id, OS.OPEN))

    async def listing_offers(self, listing_id: int, limit: int = 50) -> list[dict[str, Any]]:
        """Every price offered for this listing, the latest first, with who offered it (for the admins)."""
        return await self._all(
            """SELECT o.*, o.buyer_id AS user_id, u.username, u.tg_name, u.contact_name, u.contact_phone
               FROM offers o LEFT JOIN users u ON u.id = o.buyer_id
               WHERE o.listing_id=? ORDER BY o.id DESC LIMIT ?""", (listing_id, limit))

    async def buyers_offers(self, listing_id: int, limit: int = 50) -> list[dict[str, Any]]:
        """The latest offer of each buyer for this listing, for its seller: the agreed ones, those that wait for the
        seller, those that wait for the buyer, the ended ones; the highest price first in each."""
        return await self._all(
            """SELECT * FROM offers WHERE id IN (SELECT MAX(id) FROM offers WHERE listing_id=? GROUP BY buyer_id)
               ORDER BY CASE WHEN status='agreed' THEN 0 WHEN status!='open' THEN 3 WHEN turn='seller' THEN 1 ELSE 2 END,
                        price DESC, id DESC LIMIT ?""", (listing_id, limit))

    async def offered_by_others(self, listing_id: int, user_id: int) -> int:
        """How many other people named a price for this listing: all that a buyer may know of the rest."""
        return await self._scalar("SELECT COUNT(DISTINCT buyer_id) FROM offers WHERE listing_id=? AND buyer_id!=?",
                                  (listing_id, user_id))

    async def listing_offer_counts(self, listing_id: int) -> dict[str, int]:
        """offers: prices offered for this listing; agreed: how many ended in an agreed price; taps: how many
        people pressed «Offer my price»."""
        row = await self._one("SELECT COUNT(*) AS offers, COALESCE(SUM(status='agreed'), 0) AS agreed FROM offers"
                              " WHERE listing_id=?", (listing_id,))
        taps = await self._scalar("SELECT COUNT(DISTINCT user_id) FROM contact_events WHERE listing_id=? AND action='offer'",
                                  (listing_id,))
        return {"offers": row["offers"], "agreed": row["agreed"], "taps": taps or 0}

    async def offer_stats(self, exclude: frozenset[int] = frozenset(), today: date | None = None) -> dict[str, int]:
        """Price offers for the admins' statistics: how many were made (today, 7 and 30 days, in all), how
        they ended, and the presses of «Offer my price» — with how many people pressed and sent no price.
        ``exclude``: the admins, who try the button themselves."""
        today = today or today_local()
        day = lambda n: (today - timedelta(days=n)).isoformat()  # noqa: E731
        local = "date(created_at, '+5 hours')"  # created_at is UTC, the days are Tashkent's
        ex = tuple(exclude)
        skip = lambda col: f" AND {col} NOT IN ({','.join('?' * len(ex))})" if ex else ""  # noqa: E731

        async def made(since: str | None = None) -> int:
            where = f"{local}>=?" if since else "1=1"
            return await self._scalar(f"SELECT COUNT(*) FROM offers WHERE {where}{skip('buyer_id')}",
                                      ((since,) if since else ()) + ex)

        async def taps(since: str | None = None, people: bool = False) -> int:
            where = "action='offer'" + (f" AND {local}>=?" if since else "")
            what = "COUNT(DISTINCT user_id)" if people else "COUNT(*)"
            return await self._scalar(f"SELECT {what} FROM contact_events WHERE {where}{skip('user_id')}",
                                      ((since,) if since else ()) + ex)

        ended = await self._one(
            f"""SELECT COALESCE(SUM(status='agreed'),0) AS agreed, COALESCE(SUM(status='declined'),0) AS declined,
                       COALESCE(SUM(status='closed'),0) AS closed, COALESCE(SUM(status='open'),0) AS open
                FROM offers WHERE 1=1{skip('buyer_id')}""", ex)
        no_price = await self._scalar(
            f"""SELECT COUNT(*) FROM (SELECT DISTINCT e.listing_id, e.user_id FROM contact_events e
                    WHERE e.action='offer'{skip('e.user_id')} AND NOT EXISTS
                        (SELECT 1 FROM offers o WHERE o.listing_id=e.listing_id AND o.buyer_id=e.user_id))""", ex)
        return {"o_today": await made(day(0)), "o_7": await made(day(6)), "o_30": await made(day(29)), "o_all": await made(),
                **dict(ended),
                "t_today": await taps(day(0)), "t_7": await taps(day(6)), "t_30": await taps(day(29)),
                "t_people": await taps(people=True), "t_no_price": no_price}

    async def _on_sale(self, listing_id: int) -> dict[str, Any]:
        listing = await self.get_listing(listing_id)
        if not self.is_available(listing):
            raise RepoError("not_available")
        return listing

    async def _bargained(self, listing_id: int) -> dict[str, Any]:
        """The listing of an offer to answer. One that is only being checked again has not gone: they wait."""
        listing = await self.get_listing(listing_id)
        if self._reviewed_again(listing):
            raise RepoError("reviewing")
        return await self._on_sale(listing_id)

    @classmethod
    def _reviewed_again(cls, listing: dict[str, Any] | None) -> bool:
        return (bool(listing) and listing["status"] == LS.PENDING and not listing["deleted_at"]
                and not cls.is_expired(listing))

    async def _set_offer(self, offer: dict[str, Any], actor_id: int | None, action: str, **fields: Any) -> dict[str, Any]:
        sets = ", ".join(f"{k}=?" for k in fields)
        await self.db.execute(  # a new turn, a new clock
            f"UPDATE offers SET {sets}, updated_at=?, waits_since=NULL, paused_at=NULL, reminders=0 WHERE id=?",
            (*fields.values(), now_iso(), offer["id"]))
        await self._log(offer["listing_id"], actor_id, action, offer=offer["id"], price=fields.get("price", offer["price"]))
        return await self.get_offer(offer["id"])

    async def make_offer(self, listing_id: int, buyer_id: int, price: int) -> dict[str, Any]:
        """A buyer names a price, the asking one or lower; the seller answers next. The asking price itself
        is an offer too: the seller's yes to it is what lets the buyer ask for a safe deal."""
        async with self.tx():
            listing = await self._on_sale(listing_id)
            if listing["seller_id"] == buyer_id:
                raise RepoError("own")
            if await self.open_offer(listing_id, buyer_id):
                raise RepoError("exists")
            if price <= 0 or price > listing["price"]:
                raise RepoError("bad_price")
            ts = now_iso()
            cur = await self.db.execute(
                """INSERT INTO offers(listing_id, buyer_id, seller_id, price, turn, status, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (listing_id, buyer_id, listing["seller_id"], price, SELLER, OS.OPEN, ts, ts))
            await self._log(listing_id, buyer_id, "offer_made", offer=cur.lastrowid, price=price)
            return await self.get_offer(cur.lastrowid)

    async def _turn(self, offer_id: int, user_id: int) -> tuple[dict[str, Any], str]:
        """Inside a transaction: the open offer, if it is this user's turn to answer."""
        offer, side = await self.party_offer(offer_id, user_id)
        if offer["status"] != OS.OPEN:
            raise RepoError("bad_status")
        if offer["turn"] != side:
            raise RepoError("not_your_turn")
        return offer, side

    async def accept_offer(self, offer_id: int, user_id: int) -> dict[str, Any]:
        """The side whose turn it is takes the price on the table. The listing stays on sale: the two
        finish the deal themselves, and the seller marks it sold."""
        async with self.tx():
            offer, _ = await self._turn(offer_id, user_id)
            if offer["price"] > (await self._bargained(offer["listing_id"]))["price"]:
                raise RepoError("bad_price")  # the seller has lowered the listing's price since
            return await self._set_offer(offer, user_id, "offer_agreed", status=OS.AGREED)

    async def counter_offer(self, offer_id: int, user_id: int, price: int) -> dict[str, Any]:
        """The side whose turn it is names another price; the other side answers next. The price already
        on the table again means «agreed»; nobody bargains above the asking price."""
        async with self.tx():
            offer, side = await self._turn(offer_id, user_id)
            listing = await self._bargained(offer["listing_id"])
            if price <= 0 or price > listing["price"]:
                raise RepoError("bad_price")
            if price == offer["price"]:
                return await self._set_offer(offer, user_id, "offer_agreed", status=OS.AGREED)
            return await self._set_offer(offer, user_id, "offer_countered", price=price,
                                         turn=BUYER if side == SELLER else SELLER)

    async def decline_offer(self, offer_id: int, user_id: int) -> dict[str, Any]:
        """Either side says no (the buyer may also take their own offer back) while it is open."""
        async with self.tx():
            offer, side = await self.party_offer(offer_id, user_id)
            if offer["status"] != OS.OPEN:
                raise RepoError("bad_status")
            return await self._set_offer(offer, user_id, "offer_declined", status=OS.DECLINED, closed_by=user_id,
                                         close_reason=side)

    async def sweep_offers(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Run now and then: open offers nobody answered in time, and those on listings no longer on sale,
        are closed. Returns them, for the messages to both sides. While a listing is checked again after an edit
        the offers on it stay, and the time to answer stands still."""
        now = now or datetime.now(timezone.utc)
        closed = []
        async with self.tx():
            for offer in await self._all("SELECT * FROM offers WHERE status=?", (OS.OPEN,)):
                listing = await self.get_listing(offer["listing_id"])
                if self._reviewed_again(listing):
                    if not offer["paused_at"]:
                        await self.db.execute("UPDATE offers SET paused_at=? WHERE id=?",
                                              (now.isoformat(timespec="seconds"), offer["id"]))
                    continue
                since = self._waits_since(offer)
                if offer["paused_at"]:
                    since += now - datetime.fromisoformat(offer["paused_at"])
                    await self.db.execute("UPDATE offers SET waits_since=?, paused_at=NULL WHERE id=?",
                                          (since.isoformat(timespec="seconds"), offer["id"]))
                gone = not self.is_available(listing) or offer["price"] > listing["price"]
                if gone or since < now - timedelta(hours=self.OFFER_ANSWER_HOURS):
                    closed.append(await self._set_offer(offer, None, "offer_closed", status=OS.CLOSED,
                                                        close_reason="gone" if gone else "timeout"))
        return closed

    @staticmethod
    def _waits_since(offer: dict[str, Any]) -> datetime:
        return datetime.fromisoformat(offer["waits_since"] or offer["updated_at"])

    REMIND_AFTER_HOURS = 3       # the first reminder to answer an offer
    REMIND_LAST_HOURS = 20       # the last one, while there is still time
    QUIET_FROM, QUIET_TO = 22, 9  # Tashkent: nobody is reminded at night

    @classmethod
    def _last_reminder_at(cls, since: datetime) -> datetime:
        """An hour before the quiet hours when it would fall into them: in the morning it may be too late."""
        at = (since + timedelta(hours=cls.REMIND_LAST_HOURS)).astimezone(TZ)
        if cls.QUIET_TO <= at.hour < cls.QUIET_FROM:
            return at
        day = at if at.hour >= cls.QUIET_FROM else at - timedelta(days=1)
        return day.replace(hour=cls.QUIET_FROM - 1, minute=0, second=0, microsecond=0)

    async def offers_to_remind(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Open offers whose turn is long, marked as reminded: one for each person who has to answer, the highest
        price, with ``more`` — how many others wait for them — and ``hours`` left to answer it."""
        now = now or datetime.now(timezone.utc)
        if not self.QUIET_TO <= now.astimezone(TZ).hour < self.QUIET_FROM:
            return []
        due: dict[int, list[dict[str, Any]]] = {}
        async with self.tx():
            for offer in await self._all("SELECT * FROM offers WHERE status=? AND paused_at IS NULL AND reminders<2", (OS.OPEN,)):
                since = self._waits_since(offer)
                end = since + timedelta(hours=self.OFFER_ANSWER_HOURS)
                step = (2 if now >= self._last_reminder_at(since)
                        else 1 if now >= since + timedelta(hours=self.REMIND_AFTER_HOURS) else 0)
                if step <= offer["reminders"] or now >= end or not self.is_available(await self.get_listing(offer["listing_id"])):
                    continue
                await self.db.execute("UPDATE offers SET reminders=? WHERE id=?", (step, offer["id"]))
                hours = max(1, round((end - now).total_seconds() / 3600))
                due.setdefault(offer[f"{offer['turn']}_id"], []).append({**offer, "reminders": step, "hours": hours})
        return [{**max(offers, key=lambda o: o["price"]), "more": await self.offers_waiting(uid) - 1}
                for uid, offers in due.items()]

    # ------------------------------------------------------------- safe deals
    DEAL_ANSWER_HOURS = 72  # a request the seller did not answer for this long is called off

    async def get_deal(self, deal_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM safe_deals WHERE id=?", (deal_id,))

    async def party_deal(self, deal_id: int, user_id: int) -> tuple[dict[str, Any], str]:
        """The deal and the user's side in it; other people's deals do not exist."""
        deal = await self.get_deal(deal_id)
        side = self.side_of(deal, user_id) if deal else None
        if not side:
            raise RepoError("not_found")
        return deal, side

    async def live_deal(self, listing_id: int, buyer_id: int) -> dict[str, Any] | None:
        """The buyer's deal on this listing that is still going (at most one)."""
        return await self._one("SELECT * FROM safe_deals WHERE listing_id=? AND buyer_id=? AND status IN (?,?,?)",
                               (listing_id, buyer_id, *DS.LIVE))

    async def user_deals(self, user_id: int, limit: int = 30) -> list[dict[str, Any]]:
        """The user's safe deals as a buyer and as a seller: the ones still going first, then the latest."""
        return await self._all(
            """SELECT * FROM safe_deals WHERE buyer_id=:u OR seller_id=:u
               ORDER BY CASE WHEN status IN ('requested','accepted','paid') THEN 0 ELSE 1 END, updated_at DESC, id DESC
               LIMIT :lim""", {"u": user_id, "lim": limit})

    async def deals_waiting(self, user_id: int) -> int:
        """Requests that wait for this seller's yes or no."""
        return await self._scalar("SELECT COUNT(*) FROM safe_deals WHERE seller_id=? AND status=?", (user_id, DS.REQUESTED))

    async def deals_by_status(self, statuses: tuple[str, ...], limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
        marks = ",".join("?" * len(statuses))
        total = await self._scalar(f"SELECT COUNT(*) FROM safe_deals WHERE status IN ({marks})", statuses)
        rows = await self._all(
            f"SELECT * FROM safe_deals WHERE status IN ({marks}) ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
            (*statuses, limit, offset))
        return rows, total

    async def _set_deal(self, deal: dict[str, Any], actor_id: int | None, status: str, **fields: Any) -> dict[str, Any]:
        """Inside a transaction: the deal moves on. Called off while it held the listing: the listing is on sale again."""
        fields = {"status": status, **fields}
        if status in (DS.DECLINED, DS.CANCELLED, DS.DONE):
            fields["closed_by"] = actor_id
        sets = ", ".join(f"{k}=?" for k in fields)
        ts = now_iso()
        await self.db.execute(f"UPDATE safe_deals SET {sets}, updated_at=? WHERE id=?", (*fields.values(), ts, deal["id"]))
        if status == DS.CANCELLED:
            await self.db.execute(
                "UPDATE listings SET status=?, reserved_request_id=NULL, updated_at=? WHERE id=? AND status=?"
                " AND reserved_request_id=?", (LS.APPROVED, ts, deal["listing_id"], LS.RESERVED, deal["id"]))
        await self._log(deal["listing_id"], actor_id, f"deal_{status}", deal=deal["id"], price=deal["price"])
        return await self.get_deal(deal["id"])

    async def deal_price(self, listing: dict[str, Any], buyer_id: int) -> int | None:
        """What this buyer pays in a safe deal: the price the seller agreed to in their latest offer. None
        until there is one: a safe deal starts only from a price both have agreed on."""
        return await self._scalar(
            "SELECT price FROM offers WHERE listing_id=? AND buyer_id=? AND status=? ORDER BY id DESC LIMIT 1",
            (listing["id"], buyer_id, OS.AGREED))

    async def request_deal(self, listing_id: int, buyer_id: int) -> dict[str, Any]:
        """A buyer asks for a safe deal at the price the seller has agreed to («Offer my price»): without an
        agreed price there is nothing to ask for. The commission is fixed at today's rate and shown to the
        seller, who still says yes or no to the deal itself; so is the buyer's fee on top of the price."""
        async with self.tx():
            listing = await self._on_sale(listing_id)
            if listing["seller_id"] == buyer_id:
                raise RepoError("own")
            if await self.live_deal(listing_id, buyer_id):
                raise RepoError("exists")
            price = await self.deal_price(listing, buyer_id)
            if not price:
                raise RepoError("no_price")
            part = self.split(listing, price)  # on top of the seller's price, or out of it: as it was listed
            percent, commission = part.percent, part.commission
            ts = now_iso()
            cur = await self.db.execute(
                """INSERT INTO safe_deals(listing_id, buyer_id, seller_id, price, commission_percent, commission_amount,
                       seller_amount, buyer_fee, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (listing_id, buyer_id, listing["seller_id"], price, percent, commission, price - commission,
                 self.safe_fee, DS.REQUESTED, ts, ts))
            await self._log(listing_id, buyer_id, "deal_requested", deal=cur.lastrowid, price=price)
            return await self.get_deal(cur.lastrowid)

    async def accept_deal(self, deal_id: int, seller_id: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """The seller agrees: the listing leaves the catalog for this deal, and the other buyers' requests
        for it are called off. Returns (deal, those other requests)."""
        async with self.tx():
            deal, side = await self.party_deal(deal_id, seller_id)
            if side != SELLER or deal["status"] != DS.REQUESTED:
                raise RepoError("bad_status")
            await self._on_sale(deal["listing_id"])
            ts = now_iso()
            await self.db.execute("UPDATE listings SET status=?, reserved_request_id=?, updated_at=? WHERE id=?",
                                  (LS.RESERVED, deal_id, ts, deal["listing_id"]))
            others = await self._all("SELECT * FROM safe_deals WHERE listing_id=? AND status=? AND id!=?",
                                     (deal["listing_id"], DS.REQUESTED, deal_id))
            for other in others:
                await self._set_deal(other, None, DS.CANCELLED, close_reason="other")
            return await self._set_deal(deal, seller_id, DS.ACCEPTED, accepted_at=ts), others

    async def decline_deal(self, deal_id: int, seller_id: int) -> dict[str, Any]:
        async with self.tx():
            deal, side = await self.party_deal(deal_id, seller_id)
            if side != SELLER or deal["status"] != DS.REQUESTED:
                raise RepoError("bad_status")
            return await self._set_deal(deal, seller_id, DS.DECLINED, close_reason=SELLER)

    async def quit_deal(self, deal_id: int, user_id: int) -> dict[str, Any]:
        """Either side calls it off until the operator has the money; after that only an admin does."""
        async with self.tx():
            deal, side = await self.party_deal(deal_id, user_id)
            if deal["status"] not in (DS.REQUESTED, DS.ACCEPTED):
                raise RepoError("bad_status")
            return await self._set_deal(deal, user_id, DS.CANCELLED, close_reason=side)

    async def deal_paid(self, deal_id: int, admin_id: int) -> dict[str, Any]:
        """An admin confirms the buyer's money has come to the operator."""
        async with self.tx():
            deal = await self.get_deal(deal_id)
            if not deal:
                raise RepoError("not_found")
            if deal["status"] != DS.ACCEPTED:
                raise RepoError("bad_status")
            return await self._set_deal(deal, admin_id, DS.PAID, paid_at=now_iso())

    async def deal_done(self, deal_id: int, admin_id: int) -> dict[str, Any]:
        """An admin closes a paid deal: the membership is re-registered, the seller is paid out, the listing is sold."""
        async with self.tx():
            deal = await self.get_deal(deal_id)
            if not deal:
                raise RepoError("not_found")
            if deal["status"] != DS.PAID:
                raise RepoError("bad_status")
            ts = now_iso()
            await self.db.execute(
                """UPDATE listings SET status=?, sale_reported_at=?, final_price=?, final_price_confirmed=1,
                       reserved_request_id=NULL, updated_at=? WHERE id=?""",
                (LS.SOLD, ts, deal["price"], ts, deal["listing_id"]))
            return await self._set_deal(deal, admin_id, DS.DONE, done_at=ts)

    async def deal_cancel(self, deal_id: int, admin_id: int) -> dict[str, Any]:
        """An admin calls a deal off at any step before it is done; money already taken is returned by the operator."""
        async with self.tx():
            deal = await self.get_deal(deal_id)
            if not deal:
                raise RepoError("not_found")
            if deal["status"] not in DS.LIVE:
                raise RepoError("bad_status")
            return await self._set_deal(deal, admin_id, DS.CANCELLED, close_reason="admin")

    async def sweep_deals(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Run now and then: requests the seller did not answer in time, or for listings no longer on sale,
        are called off. Deals the seller agreed to are the operator's to finish or cancel."""
        limit = ((now or datetime.now(timezone.utc)) - timedelta(hours=self.DEAL_ANSWER_HOURS)).isoformat(timespec="seconds")
        closed = []
        async with self.tx():
            for deal in await self._all("SELECT * FROM safe_deals WHERE status=?", (DS.REQUESTED,)):
                gone = not self.is_available(await self.get_listing(deal["listing_id"]))
                if gone or deal["updated_at"] < limit:
                    closed.append(await self._set_deal(deal, None, DS.CANCELLED, close_reason="gone" if gone else "timeout"))
        return closed

    async def deal_stats(self, exclude: frozenset[int] = frozenset(), today: date | None = None) -> dict[str, int]:
        """Safe deals for the admins' statistics, with the presses of «Safe deal through Repass»: how many
        (today, 7 and 30 days), how many people, and how many of them never sent a request.
        ``exclude``: the admins, who try the button themselves."""
        row = await self._one(
            """SELECT COUNT(*) AS d_all, COALESCE(SUM(status='requested'),0) AS d_requested,
                      COALESCE(SUM(status='accepted'),0) AS d_accepted, COALESCE(SUM(status='paid'),0) AS d_paid,
                      COALESCE(SUM(status='done'),0) AS d_done,
                      COALESCE(SUM(CASE WHEN status='done' THEN price END),0) AS d_turnover,
                      COALESCE(SUM(CASE WHEN status='done' THEN commission_amount + buyer_fee END),0) AS d_commission
               FROM safe_deals""")
        today = today or today_local()
        day = lambda n: (today - timedelta(days=n)).isoformat()  # noqa: E731
        ex = tuple(exclude)
        skip = f" AND user_id NOT IN ({','.join('?' * len(ex))})" if ex else ""

        async def taps(since: str | None = None, what: str = "COUNT(*)") -> int:
            where = "action='safe'" + (" AND date(created_at, '+5 hours')>=?" if since else "")  # Tashkent's days
            return await self._scalar(f"SELECT {what} FROM contact_events WHERE {where}{skip}",
                                      ((since,) if since else ()) + ex) or 0

        no_deal = await self._scalar(
            f"""SELECT COUNT(*) FROM (SELECT user_id FROM contact_events WHERE action='safe'{skip} GROUP BY user_id
                    HAVING NOT EXISTS (SELECT 1 FROM safe_deals d WHERE d.buyer_id=contact_events.user_id))""", ex)
        return {**dict(row), "s_today": await taps(day(0)), "s_7": await taps(day(6)), "s_30": await taps(day(29)),
                "s_all": await taps(), "s_people": await taps(what="COUNT(DISTINCT user_id)"), "s_no_deal": no_deal or 0}

    async def safe_tappers(self, exclude: frozenset[int] = frozenset(), limit: int = 30) -> list[dict[str, Any]]:
        """Who pressed «Safe deal through Repass», the latest first: one row per person with how many times,
        on which listings, when, and how many requests they sent in the end."""
        ex = tuple(exclude)
        skip = f" AND e.user_id NOT IN ({','.join('?' * len(ex))})" if ex else ""
        return await self._all(
            f"""SELECT e.user_id, u.username, u.tg_name, u.contact_name, u.contact_phone, COUNT(*) AS taps,
                       GROUP_CONCAT(DISTINCT e.listing_id) AS listings, MAX(e.created_at) AS last_at,
                       (SELECT COUNT(*) FROM safe_deals d WHERE d.buyer_id=e.user_id) AS deals
                FROM contact_events e LEFT JOIN users u ON u.id = e.user_id
                WHERE e.action='safe'{skip} GROUP BY e.user_id ORDER BY last_at DESC LIMIT ?""", (*ex, limit))

    # ---------------------------------------------------------------- catalog
    SOLD_SHOWN_DAYS = 30  # a sold listing stays in the catalog this long, marked «Sold», without contacts

    @classmethod
    def _sold_since(cls) -> str:
        return (datetime.now(timezone.utc) - timedelta(days=cls.SOLD_SHOWN_DAYS)).isoformat(timespec="seconds")

    def is_sold_shown(self, listing: dict[str, Any] | None) -> bool:
        """Sold lately: buyers still see it in the catalog with the «Sold» badge (Repass works), but cannot reach the seller."""
        return (bool(listing) and listing["status"] == LS.SOLD and not listing["deleted_at"]
                and (listing["sale_reported_at"] or "") >= self._sold_since()
                and (self.promo_enabled or listing["kind"] != LK.PROMO))

    PAY_FILTERS = ("inst", "full")  # the catalog's «how to pay» filter: month by month, or all at once only

    async def catalog(self, city: str | None, limit: int, offset: int, today: date | None = None,
                      club: str | None = None, pay: str | None = None) -> tuple[list[dict[str, Any]], int]:
        params: dict[str, Any] = {"st": LS.APPROVED, "today": (today or today_local()).isoformat(),
                                  "sold": LS.SOLD, "since": self._sold_since()}
        where = ("((status=:st AND end_date>=:today) OR (status=:sold AND sale_reported_at>=:since AND deleted_at IS NULL))"
                 + self._kind_filter())
        if city:
            where += " AND city=:city"
            params["city"] = city
        if club:
            where += " AND club=:club"
            params["club"] = club
        if pay in self.PAY_FILTERS:
            where += f" AND installment={1 if pay == 'inst' else 0}"
        total = await self._scalar(
            f"SELECT COUNT(*) FROM listings WHERE {where}", params)
        rows = await self._all(
            # The ones in the paid TOP first, then the checked ones (placement paid), then the ones sold lately
            # (buyers see deals happen here: at the very end nobody reached them), then the ordinary ones.
            # A free one whose raises are paid for stands with the checked ones until a day after its last raise:
            # among the free ones, below all the sold, nobody would see it raised.
            # On sale: the latest first — a paid raise counts as publishing it again; sold: the latest sale first.
            f"SELECT * FROM listings WHERE {where}"
            " ORDER BY CASE WHEN status=:sold THEN 2 WHEN top_until > :now THEN 0"
            " WHEN fee_paid_at IS NOT NULL OR bumps_left > 0 OR sort_at > :raised THEN 1 ELSE 3 END,"
            " CASE WHEN status=:sold THEN sale_reported_at END DESC,"
            " MAX(COALESCE(sort_at, ''), COALESCE(published_at, '')) DESC, id DESC"
            " LIMIT :lim OFFSET :off",
            {**params, "lim": limit, "off": offset, "now": now_iso(),
             "raised": (datetime.now(timezone.utc) - timedelta(hours=boost.BUMP_EVERY_HOURS)).isoformat(timespec="seconds")},
        )
        return rows, total

    def _kind_filter(self) -> str:
        return "" if self.promo_enabled else f" AND kind != '{LK.PROMO}'"

    async def catalog_clubs(self, today: date | None = None) -> list[tuple[str, int]]:
        """Clubs with memberships on sale now and how many, in the order of ``CLUBS``."""
        rows = await self._all(
            "SELECT club, COUNT(*) AS n FROM listings WHERE status=? AND end_date>=?" + self._kind_filter()
            + " GROUP BY club", (LS.APPROVED, (today or today_local()).isoformat()))
        counts = {r["club"]: r["n"] for r in rows}
        return [(c, counts[c]) for c in CLUBS if counts.get(c)]

    async def catalog_cities(self, today: date | None = None) -> list[tuple[str, int]]:
        rows = await self._all(
'SELECT city, COUNT(*) AS n FROM listings WHERE status=? AND end_date>=?' + self._kind_filter()
            + " GROUP BY city ORDER BY n DESC, city",
            (LS.APPROVED, (today or today_local()).isoformat()),
        )
        return [(r["city"], r["n"]) for r in rows]

    # ----------------------------------------------------------------- favorites
    async def favorites(self, user_id: int) -> tuple[list[dict[str, Any]], int]:
        """The listings a person put a heart on, the latest first, and how many more of them buyers no longer see
        (taken off sale, expired): those come back by themselves if they are on sale again."""
        rows = await self._all("SELECT l.* FROM favorites f JOIN listings l ON l.id=f.listing_id"
                               " WHERE f.user_id=? ORDER BY f.rowid DESC", (user_id,))
        shown = [r for r in rows if self.is_available(r) or self.is_sold_shown(r)]
        return shown, len(rows) - len(shown)

    async def set_favorite(self, user_id: int, listing_id: int, on: bool) -> None:
        async with self.tx():
            if on:
                await self.db.execute("INSERT OR IGNORE INTO favorites(user_id, listing_id, created_at) VALUES (?,?,?)",
                                      (user_id, listing_id, now_iso()))
            else:
                await self.db.execute("DELETE FROM favorites WHERE user_id=? AND listing_id=?", (user_id, listing_id))

    # ----------------------------------------------------------------- alerts
    ALERTS_MAX = 5  # per buyer

    async def user_alerts(self, user_id: int) -> list[dict[str, Any]]:
        return await self._all("SELECT * FROM alerts WHERE user_id=? ORDER BY id", (user_id,))

    async def save_alert(self, user_id: int, city: str, max_price: int | None, club: str = "") -> int:
        """``city``, ``club``: '' for any; ``max_price``: None for any. The same club and city again only
        change the price."""
        async with self.tx():
            row = await self._one("SELECT id FROM alerts WHERE user_id=? AND club=? AND city=?", (user_id, club, city))
            if row:
                await self.db.execute("UPDATE alerts SET max_price=? WHERE id=?", (max_price, row["id"]))
                return row["id"]
            if await self._scalar("SELECT COUNT(*) FROM alerts WHERE user_id=?", (user_id,)) >= self.ALERTS_MAX:
                raise RepoError("limit")
            cur = await self.db.execute(
                "INSERT INTO alerts(user_id, club, city, max_price, created_at) VALUES (?,?,?,?,?)",
                (user_id, club, city, max_price, now_iso()))
            return cur.lastrowid

    # ------------------------------------------------------------------ nutrition (stage 1: a demand test)
    async def nutrition_variant(self, user_id: int, ab: bool) -> tuple[str, bool]:
        """The person's price group and whether it was given just now. Without the test everyone is «a»;
        a group once given stays, even if the test is turned off and on again."""
        row = await self._one("SELECT variant FROM nutrition_ab WHERE user_id=?", (user_id,))
        if row or not ab:
            return (row["variant"] if row and ab else "a"), False
        variant = "b" if secrets.randbelow(2) else "a"
        async with self.tx():
            cur = await self.db.execute("INSERT OR IGNORE INTO nutrition_ab(user_id, variant, created_at) VALUES (?,?,?)",
                                        (user_id, variant, now_iso()))
        if not cur.rowcount:  # two requests at once: the first one's group
            return (await self._one("SELECT variant FROM nutrition_ab WHERE user_id=?", (user_id,)))["variant"], False
        return variant, True

    async def nutrition_event(self, user_id: int, event: str, *, lang: str, source: str, variant: str = "a",
                              program: str | None = None, days: int | None = None,
                              payload: dict[str, Any] | None = None) -> None:
        async with self.tx():
            await self.db.execute(
                """INSERT INTO nutrition_events(user_id, event, program, days, payload, variant, lang, source, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (user_id, event, program, days, json.dumps(payload, ensure_ascii=False) if payload else None,
                 variant, lang, source, now_iso()))

    async def nutrition_leads_today(self, user_id: int) -> int:
        """Requests from this person in the last 24 hours."""
        since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
        return await self._scalar("SELECT COUNT(*) FROM nutrition_leads WHERE user_id=? AND created_at>=?", (user_id, since))

    async def add_nutrition_lead(self, user_id: int, lead: dict[str, Any]) -> dict[str, Any]:
        cols = ("program", "days", "price_per_day", "total", "name", "phone", "district", "delivery_time",
                "allergies", "payment_pref", "variant", "lang", "source", "address", "start_date", "status", "lat", "lng",
                "trial", "renew", "renew_of")
        lead = {"address": "", "start_date": None, "status": "new", "lat": None, "lng": None, "trial": 0, "renew": 0,
                "renew_of": None, **lead}
        async with self.tx():
            cur = await self.db.execute(
                f"INSERT INTO nutrition_leads(user_id, {', '.join(cols)}, created_at) VALUES ({', '.join('?' * (len(cols) + 2))})",
                (user_id, *(lead[c] for c in cols), now_iso()))
            return await self._one("SELECT * FROM nutrition_leads WHERE id=?", (cur.lastrowid,))

    # ------------------------------------------------------------------ nutrition orders
    async def nutrition_order(self, order_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM nutrition_leads WHERE id=?", (int(order_id),))

    async def nutrition_trials_to_follow(self) -> list[dict[str, Any]]:
        """Paid trial sets nobody has asked about yet, not renewing (whether their days are over is the caller's
        to see)."""
        return await self._all("SELECT * FROM nutrition_leads WHERE trial=1 AND status='active' AND followup_at IS NULL "
                               "AND renew=0 AND renewed_to IS NULL")

    # ------------------------------------------------------------------ nutrition: auto-renewal
    async def nutrition_renewing(self) -> list[dict[str, Any]]:
        """Paid orders with auto-renewal on and no next order yet (whether their last day has come is the
        caller's to see)."""
        return await self._all("SELECT * FROM nutrition_leads WHERE renew=1 AND status='active' AND renewed_to IS NULL")

    async def nutrition_set_renew(self, order_id: int, on: bool, by: int | None = None) -> dict[str, Any] | None:
        """Auto-renewal on or off (off: from whom, the person or an admin). None: the order is renewed already."""
        async with self.tx():
            cur = await self.db.execute(
                "UPDATE nutrition_leads SET renew=?, renew_off_at=?, renew_off_by=? WHERE id=? AND renewed_to IS NULL",
                (int(on), None if on else now_iso(), None if on else by, order_id))
            return await self.nutrition_order(order_id) if cur.rowcount else None

    async def nutrition_reminded(self, order_id: int) -> None:
        await self.db.execute("UPDATE nutrition_leads SET reminded_at=? WHERE id=?", (now_iso(), order_id))
        await self.db.commit()

    async def nutrition_renewal(self, order: dict[str, Any], days: int, per_day: int, total: int,
                                start: date) -> dict[str, Any] | None:
        """The order that renews ``order``: the same program, person, address and time, ``days`` from ``start``,
        waiting for its money, renewing in turn. None: ``order`` is renewed already, or renewal was turned off."""
        cols = ("program", "days", "price_per_day", "total", "name", "phone", "district", "delivery_time", "allergies",
                "payment_pref", "variant", "lang", "source", "address", "start_date", "status", "lat", "lng",
                "trial", "renew", "renew_of")
        values = {**{c: order[c] for c in cols if c in order}, "days": days, "price_per_day": per_day, "total": total,
                  "payment_pref": "payme", "start_date": start.isoformat(), "status": nutr.UNPAID, "trial": 0,
                  "renew": 1, "renew_of": order["id"]}
        async with self.tx():
            fresh = await self.nutrition_order(order["id"])
            if not fresh or not fresh["renew"] or fresh["renewed_to"]:
                return None
            cur = await self.db.execute(
                f"INSERT INTO nutrition_leads(user_id, {', '.join(cols)}, created_at) VALUES ({', '.join('?' * (len(cols) + 2))})",
                (order["user_id"], *(values[c] for c in cols), now_iso()))
            await self.db.execute("UPDATE nutrition_leads SET renewed_to=? WHERE id=?", (cur.lastrowid, order["id"]))
            return await self._one("SELECT * FROM nutrition_leads WHERE id=?", (cur.lastrowid,))

    async def nutrition_card(self, user_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM nutrition_cards WHERE user_id=?", (user_id,))

    async def save_nutrition_card(self, user_id: int, token: str, number: str, expire: str) -> None:
        await self.db.execute(
            """INSERT INTO nutrition_cards(user_id, token, number, expire, created_at) VALUES (?,?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET token=excluded.token, number=excluded.number,
               expire=excluded.expire, created_at=excluded.created_at""",
            (user_id, token, number, expire, now_iso()))
        await self.db.commit()

    async def drop_nutrition_card(self, user_id: int) -> dict[str, Any] | None:
        """The card forgotten; returns it (its token is to be removed at Payme too)."""
        card = await self.nutrition_card(user_id)
        if card:
            await self.db.execute("DELETE FROM nutrition_cards WHERE user_id=?", (user_id,))
            await self.db.commit()
        return card

    async def nutrition_renews_any(self, user_id: int) -> bool:
        """Has the person an order that will still renew (paid or waiting for its money)?"""
        return bool(await self._scalar(
            "SELECT 1 FROM nutrition_leads WHERE user_id=? AND renew=1 AND renewed_to IS NULL "
            "AND status IN ('unpaid', 'active')", (user_id,)))

    async def nutrition_followed(self, order_id: int) -> None:
        await self.db.execute("UPDATE nutrition_leads SET followup_at=? WHERE id=?",
                              (datetime.now(timezone.utc).isoformat(timespec="seconds"), order_id))
        await self.db.commit()

    async def nutrition_orders_of(self, user_id: int) -> list[dict[str, Any]]:
        """The person's orders, newest first (the demand test's requests are not orders)."""
        return await self._all("SELECT * FROM nutrition_leads WHERE user_id=? AND status!='new' ORDER BY id DESC", (user_id,))

    async def nutrition_orders(self, statuses: tuple[str, ...], limit: int = 10, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
        """For the admins: orders in these statuses, newest first, and how many there are."""
        marks = ",".join("?" * len(statuses))
        total = await self._scalar(f"SELECT COUNT(*) FROM nutrition_leads WHERE status IN ({marks})", statuses)
        rows = await self._all(f"SELECT * FROM nutrition_leads WHERE status IN ({marks}) ORDER BY id DESC LIMIT ? OFFSET ?",
                               (*statuses, int(limit), int(offset)))
        return rows, total

    async def _nutrition_pay(self, order_id: int, ref: str, earliest: date) -> dict[str, Any] | None:
        """Inside ``tx()``: an order waiting for its money is on. A start that is already too close moves to
        ``earliest``. None: not waiting (paid by another attempt, cancelled)."""
        order = await self.nutrition_order(order_id)
        if not order or order["status"] not in ("unpaid", "nasiya"):
            return None
        start = order["start_date"]
        if order["renew_of"] and ref.startswith("subscribe:") and start and date.fromisoformat(start) > nutr.local_now().date():
            pass  # a renewal charged from the card at the cut-off of the day before its start: no gap in the delivery
        elif not start or date.fromisoformat(start) < earliest:
            start = earliest.isoformat()
        await self.db.execute("UPDATE nutrition_leads SET status='active', paid_at=?, paid_ref=?, start_date=? WHERE id=?",
                              (now_iso(), ref, start, order_id))
        await self.db.execute(
            """INSERT INTO nutrition_events(user_id, event, program, days, payload, variant, lang, source, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (order["user_id"], "nutrition_order_paid", order["program"], order["days"],
             json.dumps({"order": order_id, "ref": ref.split(":")[0]}), order["variant"], order["lang"], order["source"], now_iso()))
        return await self.nutrition_order(order_id)

    async def nutrition_pay(self, order_id: int, ref: str, earliest: date) -> dict[str, Any] | None:
        async with self.tx():
            return await self._nutrition_pay(order_id, ref, earliest)

    async def _nutrition_refund(self, order_id: int) -> dict[str, Any] | None:
        """Inside ``tx()``: Payme returned the money of a paid order."""
        await self.db.execute("UPDATE nutrition_leads SET status='refunded', closed_at=? WHERE id=? AND status='active'",
                              (now_iso(), order_id))
        return await self.nutrition_order(order_id)

    async def nutrition_cancel(self, order_id: int) -> dict[str, Any] | None:
        """An order not paid yet is cancelled. None: it was not open any more."""
        async with self.tx():
            cur = await self.db.execute(
                "UPDATE nutrition_leads SET status='cancelled', closed_at=? WHERE id=? AND status IN ('unpaid', 'nasiya')",
                (now_iso(), order_id))
            return await self.nutrition_order(order_id) if cur.rowcount else None

    async def nutrition_changes(self, order_id: int) -> list[dict[str, Any]]:
        rows = await self._all("SELECT * FROM nutrition_changes WHERE order_id=? ORDER BY id", (order_id,))
        for r in rows:
            r["payload"] = json.loads(r["payload"])
        return rows

    async def nutrition_changes_pending(self) -> list[dict[str, Any]]:
        """Freezes and changes of hands that wait for an admin, the oldest first."""
        return await self._all("SELECT id, order_id FROM nutrition_changes WHERE status='pending' ORDER BY id")

    async def nutrition_change(self, change_id: int) -> dict[str, Any] | None:
        row = await self._one("SELECT * FROM nutrition_changes WHERE id=?", (int(change_id),))
        if row:
            row["payload"] = json.loads(row["payload"])
        return row

    async def add_nutrition_change(self, order_id: int, user_id: int, kind: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        """A freeze or a change of hands asked for. None: another one waits for an admin already."""
        async with self.tx():
            if await self._scalar("SELECT 1 FROM nutrition_changes WHERE order_id=? AND status='pending'", (order_id,)):
                return None
            cur = await self.db.execute(
                "INSERT INTO nutrition_changes(order_id, user_id, kind, payload, created_at) VALUES (?,?,?,?,?)",
                (order_id, user_id, kind, json.dumps(payload, ensure_ascii=False), now_iso()))
            change_id = cur.lastrowid
        return await self.nutrition_change(change_id)

    async def decide_nutrition_change(self, change_id: int, approve: bool, admin_id: int) -> dict[str, Any] | None:
        """An admin's answer; a change of hands confirmed puts the new person on the order. None: answered before."""
        async with self.tx():
            cur = await self.db.execute(
                "UPDATE nutrition_changes SET status=?, decided_at=?, decided_by=? WHERE id=? AND status='pending'",
                ("approved" if approve else "rejected", now_iso(), admin_id, change_id))
            if not cur.rowcount:
                return None
            change = await self._one("SELECT * FROM nutrition_changes WHERE id=?", (change_id,))
            p = json.loads(change["payload"])
            if approve and change["kind"] == "transfer":
                await self.db.execute(
                    "UPDATE nutrition_leads SET name=?, phone=?, district=?, address=?, lat=?, lng=?, transferred=1 WHERE id=?",
                    (p["name"], p["phone"], p["district"], p["address"], p.get("lat"), p.get("lng"), change["order_id"]))
        return await self.nutrition_change(change_id)

    @staticmethod
    def _nutrition_where(since: str | None, lang: str | None, exclude: frozenset[int]) -> tuple[str, tuple]:
        """``since``: a day (YYYY-MM-DD, Tashkent time) or None for all; ``lang``: ru | uz or None for both."""
        where, args = ["1=1"], []
        if since:
            where.append("date(created_at, '+5 hours')>=?")
            args.append(since)
        if lang:
            where.append("lang=?")
            args.append(lang)
        if exclude:
            where.append(f"user_id NOT IN ({','.join('?' * len(exclude))})")
            args.extend(sorted(exclude))
        return " AND ".join(where), tuple(args)

    async def nutrition_funnel(self, since: str | None = None, lang: str | None = None,
                               exclude: frozenset[int] = frozenset()) -> dict[str, Any]:
        """Unique people at each step; by program; by price group. Leads count requests, not people."""
        where, args = self._nutrition_where(since, lang, exclude)
        rows = await self._all(
            f"SELECT event, COUNT(DISTINCT user_id) AS n, COUNT(*) AS times FROM nutrition_events WHERE {where} GROUP BY event",
            args)
        steps = {r["event"]: r["n"] for r in rows}
        times = {r["event"]: r["times"] for r in rows}  # every open and every tap, not people
        by_program = {}
        for r in await self._all(
                f"""SELECT program, event, COUNT(DISTINCT user_id) AS n FROM nutrition_events
                    WHERE {where} AND program IS NOT NULL GROUP BY program, event""", args):
            by_program.setdefault(r["program"], {})[r["event"]] = r["n"]
        leads_by_program = {r["program"]: r["n"] for r in await self._all(
            f"SELECT program, COUNT(*) AS n FROM nutrition_leads WHERE {where} GROUP BY program", args)}
        by_variant = {}
        for r in await self._all(
                f"""SELECT variant, event, COUNT(DISTINCT user_id) AS n FROM nutrition_events
                    WHERE {where} AND event IN (?, ?) GROUP BY variant, event""",
                args + ("nutrition_section_opened", "nutrition_lead_submitted")):
            by_variant.setdefault(r["variant"], {})[r["event"]] = r["n"]
        return {
            "steps": steps,
            "times": times,
            "leads": await self._scalar(f"SELECT COUNT(*) FROM nutrition_leads WHERE {where}", args),
            "by_program": by_program,
            "leads_by_program": leads_by_program,
            "by_variant": by_variant,
        }

    async def nutrition_people(self, since: str | None = None, lang: str | None = None,
                               exclude: frozenset[int] = frozenset(), limit: int = 10,
                               offset: int = 0) -> tuple[list[dict[str, Any]], int]:
        """Who came to the section and what each did: how many times they opened it, looked at programs (which),
        pressed «Order», left requests; when they were last there. The latest first."""
        where, args = self._nutrition_where(since, lang, exclude)
        total = await self._scalar(f"SELECT COUNT(DISTINCT user_id) FROM nutrition_events WHERE {where}", args)
        rows = await self._all(
            f"""SELECT e.user_id, u.tg_name, u.username,
                       SUM(e.event='nutrition_section_opened') AS opened,
                       SUM(e.event='nutrition_program_viewed') AS viewed,
                       SUM(e.event='nutrition_order_clicked') AS clicked,
                       SUM(e.event='nutrition_lead_submitted') AS leads,
                       GROUP_CONCAT(DISTINCT CASE WHEN e.event='nutrition_program_viewed' THEN e.program END) AS programs,
                       MAX(e.created_at) AS last_at, MIN(e.created_at) AS first_at
                  FROM (SELECT * FROM nutrition_events WHERE {where}) e LEFT JOIN users u ON u.id=e.user_id
                 GROUP BY e.user_id ORDER BY MAX(e.id) DESC LIMIT ? OFFSET ?""",
            args + (int(limit), int(offset)))
        return rows, total

    async def nutrition_leads(self, since: str | None = None, lang: str | None = None,
                              exclude: frozenset[int] = frozenset(), limit: int | None = None) -> list[dict[str, Any]]:
        """Newest first."""
        where, args = self._nutrition_where(since, lang, exclude)
        sql = f"SELECT * FROM nutrition_leads WHERE {where} ORDER BY id DESC"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return await self._all(sql, args)

    def take_lowered(self) -> list[int]:
        """Listings in the catalog whose price came down since the last call (``reprice``): each is handed out once."""
        ids, self.lowered = self.lowered, []
        return ids

    async def delete_alert(self, alert_id: int, user_id: int) -> None:
        async with self.tx():
            await self.db.execute("DELETE FROM alerts WHERE id=? AND user_id=?", (alert_id, user_id))

    async def claim_alerts(self, listing_id: int) -> list[int]:
        """The listing is in the catalog: who asked to hear about one like it (the club, the city, and the price
        within their limit). Each buyer is returned once per listing, and never the seller."""
        async with self.tx():
            if not self.is_available(await self.get_listing(listing_id)):
                return []
            rows = await self._all(
                """SELECT DISTINCT a.user_id FROM alerts a JOIN listings l ON l.id=?
                    WHERE a.user_id != l.seller_id AND a.city IN ('', l.city) AND a.club IN ('', l.club)
                      AND (a.max_price IS NULL OR a.max_price >= l.price)
                      AND NOT EXISTS (SELECT 1 FROM alert_hits h WHERE h.user_id=a.user_id AND h.listing_id=l.id)
                    ORDER BY a.user_id""", (listing_id,))
            ts = now_iso()
            await self.db.executemany("INSERT INTO alert_hits(user_id, listing_id, sent_at) VALUES (?,?,?)",
                                      [(r["user_id"], listing_id, ts) for r in rows])
            return [r["user_id"] for r in rows]

    # ------------------------------------------------------------------ admin
    async def listings_by_status(self, status: str | None, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
        if status:
            total = await self._scalar("SELECT COUNT(*) FROM listings WHERE status=?", (status,))
            rows = await self._all(
                "SELECT * FROM listings WHERE status=? ORDER BY id DESC LIMIT ? OFFSET ?", (status, limit, offset)
            )
        else:
            total = await self._scalar("SELECT COUNT(*) FROM listings")
            rows = await self._all("SELECT * FROM listings ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset))
        return rows, total

    async def admin_listings(self, status: str | None, q: str, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
        """For the admins' panel: in this status (None: any), found by number, seller's name, phone or @username."""
        where, args = ["1=1"], []
        if status:
            where.append("l.status=?")
            args.append(status)
        if q:
            esc = lambda t: "%" + re.sub(r"([\\%_])", r"\\\1", t) + "%"  # noqa: E731
            digits, number = re.sub(r"\D", "", q), q.lstrip("№#")
            ways = ["l.seller_name LIKE ? ESCAPE '\\'", "u.username LIKE ? ESCAPE '\\'", "u.tg_name LIKE ? ESCAPE '\\'"]
            args += [esc(q), esc(q.lstrip("@")), esc(q)]
            if number.isdigit() and len(number) < 16:
                ways.append("l.id=?")
                args.append(int(number))
            if len(digits) >= 4:
                ways.append("l.seller_phone LIKE ?")
                args.append(f"%{digits}%")
            where.append("(" + " OR ".join(ways) + ")")
        sql = "FROM listings l LEFT JOIN users u ON u.id=l.seller_id WHERE " + " AND ".join(where)
        total = await self._scalar(f"SELECT COUNT(*) {sql}", tuple(args))
        return await self._all(f"SELECT l.* {sql} ORDER BY l.id DESC LIMIT ? OFFSET ?", (*args, limit, offset)), total

    async def live_listings_by_seller(self, today: date | None = None) -> dict[int, list[int]]:
        """Seller id -> ids of their memberships that buyers see or will see soon (published or in moderation)."""
        rows = await self._all(
            "SELECT id, seller_id FROM listings WHERE status IN (?,?) AND kind=? AND end_date>=? ORDER BY seller_id, id",
            (LS.APPROVED, LS.PENDING, LK.MEMBERSHIP, (today or today_local()).isoformat()),
        )
        out: dict[int, list[int]] = {}
        for r in rows:
            out.setdefault(r["seller_id"], []).append(r["id"])
        return out

    async def unboosted_listings_by_seller(self, today: date | None = None) -> dict[int, list[int]]:
        """Seller id -> ids of their listings in the catalog with no promotion on now (no TOP, VIP or raises):
        the ones to ask to promote."""
        now = now_iso()
        rows = await self._all(
            "SELECT id, seller_id FROM listings WHERE status=? AND end_date>=?"
            " AND (top_until IS NULL OR top_until<=?) AND (vip_until IS NULL OR vip_until<=?) AND bumps_left=0"
            + self._kind_filter() + " ORDER BY seller_id, id",
            (LS.APPROVED, (today or today_local()).isoformat(), now, now),
        )
        out: dict[int, list[int]] = {}
        for r in rows:
            out.setdefault(r["seller_id"], []).append(r["id"])
        return out

    async def count_status(self, status: str) -> int:
        return await self._scalar("SELECT COUNT(*) FROM listings WHERE status=?", (status,))

    async def approve(self, listing_id: int, admin_id: int, clear_description: bool = False) -> dict[str, Any]:
        async with self.tx():
            listing = await self.get_listing(listing_id)
            if not listing:
                raise RepoError("not_found")
            if listing["status"] != LS.PENDING:
                raise RepoError("bad_status")
            ts = now_iso()
            await self.db.execute(
                f"""UPDATE listings SET status=?, reject_reason=NULL, published_at=?, updated_at=?
                    {", description=''" if clear_description else ""} WHERE id=?""",
                (LS.APPROVED, ts, ts, listing_id),
            )
            await self._log(listing_id, admin_id, "approved", cleared_description=clear_description)
            return await self.get_listing(listing_id)

    async def reject(self, listing_id: int, admin_id: int, reason: str) -> dict[str, Any]:
        async with self.tx():
            listing = await self.get_listing(listing_id)
            if not listing:
                raise RepoError("not_found")
            if listing["status"] != LS.PENDING:
                raise RepoError("bad_status")
            await self.db.execute(
                "UPDATE listings SET status=?, reject_reason=?, updated_at=? WHERE id=?",
                (LS.REJECTED, reason, now_iso(), listing_id),
            )
            await self._log(listing_id, admin_id, "rejected", reason=reason)
            return await self.get_listing(listing_id)

    async def remove(self, listing_id: int, admin_id: int) -> tuple[dict[str, Any], list[int]]:
        async with self.tx():
            listing = await self.get_listing(listing_id)
            if not listing:
                raise RepoError("not_found")
            if listing["status"] not in LS.ADMIN_REMOVABLE:
                raise RepoError("bad_status")
            await self.db.execute(
                "UPDATE listings SET status=?, updated_at=? WHERE id=?", (LS.REMOVED, now_iso(), listing_id)
            )
            await self._log(listing_id, admin_id, "removed")
            return await self.get_listing(listing_id), []

    async def fee_debtors(self, limit: int, offset: int) -> tuple[list[dict[str, Any]], dict[str, int]]:
        """Who made a listing and did not pay to place it: the listings whose fee was set and never paid,
        newest first, with the seller's Telegram name and how many times a payment was started in Payme.
        Those the seller withdrew without paying are here too. Returns (rows, totals)."""
        due = "fee_amount > 0 AND fee_paid_at IS NULL"
        totals = await self._one(
            f"""SELECT COALESCE(SUM({due}),0) AS listings,
                       COUNT(DISTINCT CASE WHEN {due} THEN seller_id END) AS people,
                       COALESCE(SUM({due} AND status=:st),0) AS waiting,
                       COALESCE(SUM(CASE WHEN {due} AND status=:st THEN fee_amount END),0) AS fees,
                       COALESCE(SUM(fee_paid_at IS NOT NULL),0) AS paid, COUNT(*) AS total
                FROM listings WHERE fee_amount > 0""", {"st": LS.UNPAID})
        totals["gone"] = totals["listings"] - totals["waiting"]
        rows = await self._all(
            f"""SELECT l.id, l.status, l.fee_amount, l.price, l.created_at, l.seller_id AS user_id,
                       l.seller_name AS contact_name, l.seller_phone AS contact_phone, u.username, u.tg_name,
                       (SELECT COUNT(*) FROM payme_transactions p WHERE p.listing_id = l.id AND p.desk='main') AS payme
                FROM listings l LEFT JOIN users u ON u.id = l.seller_id
                WHERE {due} ORDER BY l.id DESC LIMIT ? OFFSET ?""", (limit, offset)) if limit else []
        return rows, totals

    async def stats(self, today: date | None = None) -> dict[str, int]:
        t = (today or today_local()).isoformat()
        fees = await self._one("SELECT COUNT(*) AS n, COALESCE(SUM(amount),0) AS total FROM fee_payments WHERE refunded_at IS NULL")
        return {
            "active": await self._scalar(
                "SELECT COUNT(*) FROM listings WHERE status=? AND end_date>=?", (LS.APPROVED, t)
            ),
            "pending": await self.count_status(LS.PENDING),
            "unpaid": await self.count_status(LS.UNPAID),
            "sold": await self.count_status(LS.SOLD),
            "payments": fees["n"],
            "fees": fees["total"],
        }

    VISIT_DAYS = 7  # the day-by-day lines in the statistics

    async def visit_stats(self, exclude: frozenset[int] = frozenset(), today: date | None = None) -> dict[str, Any]:
        """How many people came: unique per period, through the bot and the Mini App, and how many are new.
        ``exclude``: the admins, who come every day and are not the audience."""
        today = today or today_local()
        day = lambda n: (today - timedelta(days=n)).isoformat()  # noqa: E731
        skip = f" AND user_id NOT IN ({','.join('?' * len(exclude))})" if exclude else ""
        skip_users = skip.replace("user_id", "id")
        ex = tuple(exclude)

        async def came(since: str, until: str | None = None, source: str | None = None) -> int:
            where = "day>=?" + (" AND day<=?" if until else "") + (" AND source=?" if source else "")
            args = (since,) + ((until,) if until else ()) + ((source,) if source else ())
            return await self._scalar(f"SELECT COUNT(DISTINCT user_id) FROM visits WHERE {where}{skip}", args + ex)

        # a new user: their first day in Tashkent time (created_at is UTC)
        first_day = "date(created_at, '+5 hours')"

        async def new(since: str, until: str | None = None) -> int:
            where = f"{first_day}>=?" + (f" AND {first_day}<=?" if until else "")
            args = (since,) + ((until,) if until else ())
            return await self._scalar(f"SELECT COUNT(*) FROM users WHERE {where}{skip_users}", args + ex)

        days = []
        for n in range(self.VISIT_DAYS):
            d = day(n)
            days.append({"day": d, "came": await came(d, d), "new": await new(d, d)})
        since_row = await self._one("SELECT MIN(day) AS d FROM visits")
        return {
            "users": await self._scalar(f"SELECT COUNT(*) FROM users WHERE 1=1{skip_users}", ex),
            "new_today": await new(day(0)), "new_7": await new(day(6)), "new_30": await new(day(29)),
            "today": await came(day(0)), "today_bot": await came(day(0), source="bot"),
            "today_app": await came(day(0), source="app"), "today_web": await came(day(0), source="web"),
            "yesterday": await came(day(1), day(1)),
            "d7": await came(day(6)), "d7_app": await came(day(6), source="app"),
            "d7_web": await came(day(6), source="web"),
            "d30": await came(day(29)),
            "days": days,
            "since": since_row["d"] if since_row else None,  # counting started that day
        }

    async def admins_langs(self, admin_ids: frozenset[int]) -> dict[int, str]:
        if not admin_ids:
            return {}
        marks = ",".join("?" * len(admin_ids))
        rows = await self._all(f"SELECT id, lang FROM users WHERE id IN ({marks})", tuple(admin_ids))
        found = {r["id"]: r["lang"] or "ru" for r in rows}
        return {a: found.get(a, "ru") for a in admin_ids}

    # -------------------------------------------------------------------- fsm
    async def fsm_get(self, key: str) -> tuple[str | None, dict[str, Any]]:
        row = await self._one("SELECT state, data FROM fsm WHERE key=?", (key,))
        if not row:
            return None, {}
        return row["state"], json.loads(row["data"] or "{}")

    async def fsm_set_state(self, key: str, state: str | None) -> None:
        async with self.tx():
            await self.db.execute(
                "INSERT INTO fsm(key, state, data) VALUES (?,?,'{}') ON CONFLICT(key) DO UPDATE SET state=excluded.state",
                (key, state),
            )

    async def fsm_set_data(self, key: str, data: dict[str, Any]) -> None:
        async with self.tx():
            await self.db.execute(
                "INSERT INTO fsm(key, state, data) VALUES (?,NULL,?) ON CONFLICT(key) DO UPDATE SET data=excluded.data",
                (key, json.dumps(data, ensure_ascii=False)),
            )

    # -------------------------------------------------------------------- settings
    async def get_setting(self, key: str) -> Any:
        row = await self._one("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(row["value"]) if row else None

    async def set_setting(self, key: str, value: Any) -> None:
        async with self.tx():
            await self.db.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, json.dumps(value, ensure_ascii=False), now_iso()),
            )

    # -------------------------------------------------------------------- «Спортпит»: partners' requests
    async def partner_leads_today(self, user_id: int) -> int:
        """Requests to partners from this person in the last 24 hours."""
        since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
        return await self._scalar("SELECT COUNT(*) FROM partner_leads WHERE user_id=? AND created_at>=?", (user_id, since))

    async def add_partner_lead(self, user_id: int, lead: dict[str, Any]) -> dict[str, Any]:
        cols = ("partner_id", "partner_name", "program", "name", "phone", "address", "comment", "lang")
        async with self.tx():
            cur = await self.db.execute(
                f"INSERT INTO partner_leads(user_id, {', '.join(cols)}, created_at) VALUES (?,{','.join('?' * len(cols))},?)",
                (user_id, *(lead[c] for c in cols), now_iso()))
            lead_id = cur.lastrowid
        return await self._one("SELECT * FROM partner_leads WHERE id=?", (lead_id,))

    async def mark_partner_lead_sent(self, lead_id: int) -> None:
        async with self.tx():
            await self.db.execute("UPDATE partner_leads SET sent=1 WHERE id=?", (lead_id,))

    async def partner_lead_counts(self) -> dict[int, dict[str, int]]:
        """Each partner's requests: all of them and the last 30 days'."""
        since = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="seconds")
        rows = await self._all(
            "SELECT partner_id, COUNT(*) AS total, SUM(created_at>=?) AS month FROM partner_leads GROUP BY partner_id",
            (since,))
        return {r["partner_id"]: {"total": r["total"], "month": r["month"] or 0} for r in rows}

    # -------------------------------------------------------------------- partners' orders, paid to the partner
    async def partner_last_id(self) -> int:
        """The highest partner id ever used by a request, an order or an account."""
        return await self._scalar(
            "SELECT MAX(COALESCE((SELECT MAX(partner_id) FROM partner_leads), 0), "
            "COALESCE((SELECT MAX(partner_id) FROM partner_orders), 0), "
            "COALESCE((SELECT MAX(partner_id) FROM partner_accounts), 0))")

    async def partner_order(self, order_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM partner_orders WHERE id=?", (int(order_id),))

    async def partner_orders_today(self, user_id: int) -> int:
        since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
        return await self._scalar("SELECT COUNT(*) FROM partner_orders WHERE user_id=? AND created_at>=?", (user_id, since))

    async def partner_trial_used(self, partner_id: int, user_id: int) -> bool:
        """Has the person taken the once-only discount here (an order paid, or still waiting for the money)?"""
        return bool(await self._scalar(
            "SELECT 1 FROM partner_orders WHERE partner_id=? AND user_id=? AND percent>0 "
            "AND status IN ('unpaid', 'active') LIMIT 1", (partner_id, user_id)))

    async def add_partner_order(self, user_id: int, order: dict[str, Any]) -> dict[str, Any] | None:
        """None: the once-only discount was taken meanwhile by another order."""
        cols = ("partner_id", "partner_name", "code", "program", "kcal", "price_per_day", "days", "gift_days", "percent",
                "total", "cashback", "name", "phone", "district", "address", "lat", "lng", "comment", "start_date", "lang")
        async with self.tx():
            if order["percent"] and await self.partner_trial_used(order["partner_id"], user_id):
                return None
            cur = await self.db.execute(
                f"INSERT INTO partner_orders(user_id, {', '.join(cols)}, created_at) VALUES ({', '.join('?' * (len(cols) + 2))})",
                (user_id, *(order[c] for c in cols), now_iso()))
            return await self.partner_order(cur.lastrowid)

    async def partner_orders_of(self, user_id: int) -> list[dict[str, Any]]:
        return await self._all("SELECT * FROM partner_orders WHERE user_id=? ORDER BY id DESC", (user_id,))

    async def partner_orders_all(self, partner_id: int) -> list[dict[str, Any]]:
        """Every order of the partner, newest first."""
        return await self._all("SELECT * FROM partner_orders WHERE partner_id=? ORDER BY id DESC", (partner_id,))

    async def partner_orders_every(self) -> list[dict[str, Any]]:
        """Every kitchen's orders, for the admins."""
        return await self._all("SELECT * FROM partner_orders ORDER BY id DESC")

    async def _partner_pay(self, order_id: int, ref: str, earliest: date) -> dict[str, Any] | None:
        """Inside ``tx()``: the money is in. A start that is already too close moves to ``earliest``. None: not
        waiting for money any more."""
        order = await self.partner_order(order_id)
        if not order or order["status"] != "unpaid":
            return None
        start = max(order["start_date"], earliest.isoformat())
        await self.db.execute("UPDATE partner_orders SET status='active', paid_at=?, paid_ref=?, start_date=? WHERE id=?",
                              (now_iso(), ref, start, order_id))
        return await self.partner_order(order_id)

    async def partner_pay(self, order_id: int, ref: str, earliest: date) -> dict[str, Any] | None:
        async with self.tx():
            return await self._partner_pay(order_id, ref, earliest)

    async def _partner_refund(self, order_id: int) -> dict[str, Any] | None:
        """Inside ``tx()``: the money of a paid order went back. Its days are not for sale any more."""
        cur = await self.db.execute(
            "UPDATE partner_orders SET status='refunded', closed_at=?, held_from=NULL WHERE id=? AND status='active'", (now_iso(), order_id))
        if cur.rowcount:
            await self.db.execute("UPDATE partner_sales SET status='ended', updated_at=? WHERE order_id=? AND status IN ('open', 'asked', 'agreed')",
                                  (now_iso(), order_id))
        return await self.partner_order(order_id) if cur.rowcount else None

    async def partner_refund(self, order_id: int) -> dict[str, Any] | None:
        async with self.tx():
            return await self._partner_refund(order_id)

    async def partner_cancel(self, order_id: int) -> dict[str, Any] | None:
        """An order not paid yet is cancelled. None: it was not waiting any more."""
        async with self.tx():
            cur = await self.db.execute("UPDATE partner_orders SET status='cancelled', closed_at=? WHERE id=? AND status='unpaid'",
                                        (now_iso(), order_id))
            return await self.partner_order(order_id) if cur.rowcount else None

    async def partner_mark(self, order_id: int, column: str) -> None:
        """The partner's own ticks: the order seen, the cashback given (the first time stays)."""
        assert column in ("accepted_at", "cashback_at")
        async with self.tx():
            await self.db.execute(f"UPDATE partner_orders SET {column}=COALESCE({column}, ?) WHERE id=?", (now_iso(), order_id))

    async def partner_note(self, order_id: int, note: str) -> None:
        async with self.tx():
            await self.db.execute("UPDATE partner_orders SET note=? WHERE id=?", (note, order_id))

    # -------------------------------------------------------------------- a paid order's days: frozen, given away, sold
    async def _held_order(self, order_id: int, user_id: int) -> dict[str, Any]:
        order = await self.partner_order(order_id)
        if not order or order["user_id"] != user_id:
            raise RepoError("not_found")
        return order

    async def _set_order(self, order_id: int, **fields: Any) -> dict[str, Any]:
        """Inside ``tx()``. The kitchen has to look at the order again: it is among its new ones until accepted."""
        fields["accepted_at"] = None
        await self.db.execute(f"UPDATE partner_orders SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?", (*fields.values(), order_id))
        return await self.partner_order(order_id)

    async def partner_freeze(self, order_id: int, user_id: int, start: date, days: int, now: datetime | None = None) -> dict[str, Any]:
        async with self.tx():
            order = await self._held_order(order_id, user_id)
            if problem := partners.freeze_problem(order, start, days, now):
                raise RepoError(problem)
            return await self._set_order(order_id, freezes=json.dumps(
                [*partners.freezes(order), {"from": start.isoformat(), "days": days, "kind": "freeze"}]))

    async def partner_unfreeze(self, order_id: int, user_id: int, now: datetime | None = None) -> dict[str, Any]:
        """The frozen days still ahead are delivered after all."""
        async with self.tx():
            order = await self._held_order(order_id, user_id)
            rest = partners.unfrozen(order, now)
            if order["status"] != partners.ACTIVE or order["held_from"] or rest is None:
                raise RepoError("not_now")
            return await self._set_order(order_id, freezes=json.dumps(rest))

    async def _move(self, order: dict[str, Any], person: dict[str, Any], how: str, now: datetime | None, **fields: Any) -> dict[str, Any]:
        """Inside ``tx()``: another person gets the food from the first day that may still change."""
        was = {"until": nutr.earliest_day(now).isoformat(), "how": how, **{k: order[k] for k in partners.PERSON}}
        return await self._set_order(order["id"], moves=json.dumps([*partners.moves(order), was], ensure_ascii=False),
                                     **{k: person[k] for k in partners.PERSON}, **fields)

    async def partner_transfer(self, order_id: int, user_id: int, person: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
        """The food goes to another person; the order stays with the one who runs it here."""
        async with self.tx():
            order = await self._held_order(order_id, user_id)
            if not partners.left(order, now) or await self.partner_sale_of(order_id):
                raise RepoError("not_now")
            return await self._move(order, person, "transfer", now)

    async def partner_sale(self, sale_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM partner_sales WHERE id=?", (int(sale_id),))

    async def partner_sale_of(self, order_id: int) -> dict[str, Any] | None:
        """The order's sale that is still going."""
        return await self._one("SELECT * FROM partner_sales WHERE order_id=? AND status IN ('open', 'asked', 'agreed')", (order_id,))

    async def partner_sales(self, statuses: tuple[str, ...]) -> list[dict[str, Any]]:
        return await self._all(f"SELECT * FROM partner_sales WHERE status IN ({','.join('?' * len(statuses))}) ORDER BY id DESC", statuses)

    async def _set_sale(self, sale_id: int, status: str, **fields: Any) -> dict[str, Any]:
        fields = {"status": status, "updated_at": now_iso(), **fields}
        await self.db.execute(f"UPDATE partner_sales SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?", (*fields.values(), sale_id))
        return await self.partner_sale(sale_id)

    async def _sale_in(self, sale_id: int, *statuses: str, **who: int) -> tuple[dict[str, Any], dict[str, Any]]:
        """Inside ``tx()``: the sale and its order; ``who``: whose it must be. Not theirs does not exist."""
        sale = await self.partner_sale(sale_id)
        if not sale or any(sale[k] != v for k, v in who.items()):
            raise RepoError("not_found")
        if sale["status"] not in statuses:
            raise RepoError("not_now")
        return sale, await self.partner_order(sale["order_id"])

    async def _unhold(self, order: dict[str, Any], now: datetime | None) -> dict[str, Any]:
        """Inside ``tx()``: the deliveries go on; the days they stood still move to the end."""
        if not order["held_from"]:
            return order
        n, off = partners.hold_days(order, now), partners.freezes(order)
        if n:
            off.append({"from": order["held_from"], "days": n, "kind": "hold"})
        return await self._set_order(order["id"], held_from=None, freezes=json.dumps(off))

    async def _reopen(self, sale: dict[str, Any], order: dict[str, Any], now: datetime | None) -> dict[str, Any]:
        await self._unhold(order, now)
        return await self._set_sale(sale["id"], partners.OPEN, buyer_id=None, person=None, days=None, total=None, until=None)

    @staticmethod
    def _until(hours: int, now: datetime | None) -> str:
        return ((now or datetime.now(timezone.utc)) + timedelta(hours=hours)).isoformat(timespec="seconds")

    async def partner_sell(self, order_id: int, user_id: int, price: int, now: datetime | None = None) -> dict[str, Any]:
        async with self.tx():
            order = await self._held_order(order_id, user_id)
            if order["percent"] or not partners.left(order, now) or await self.partner_sale_of(order_id):
                raise RepoError("not_now")
            if not partners.SALE_PRICE_MIN <= price <= order["price_per_day"]:
                raise RepoError("price")
            cur = await self.db.execute(
                "INSERT INTO partner_sales(order_id, seller_id, price_per_day, created_at, updated_at) VALUES (?,?,?,?,?)",
                (order_id, user_id, price, now_iso(), now_iso()))
            return await self.partner_sale(cur.lastrowid)

    async def partner_sale_withdraw(self, sale_id: int, user_id: int) -> dict[str, Any]:
        """By the seller, until they have agreed to a buyer."""
        async with self.tx():
            await self._sale_in(sale_id, partners.OPEN, partners.ASKED, seller_id=user_id)
            return await self._set_sale(sale_id, partners.ENDED, until=None)

    async def partner_sale_ask(self, sale_id: int, user_id: int, person: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
        """A buyer wants the days; one request at a time from a person."""
        async with self.tx():
            sale, order = await self._sale_in(sale_id, partners.OPEN)
            if sale["seller_id"] == user_id:
                raise RepoError("own")
            if not partners.left(order, now):
                raise RepoError("not_now")
            if await self._scalar("SELECT 1 FROM partner_sales WHERE buyer_id=? AND status IN ('asked', 'agreed') LIMIT 1", (user_id,)):
                raise RepoError("one")
            return await self._set_sale(sale_id, partners.ASKED, buyer_id=user_id, until=self._until(partners.ANSWER_HOURS, now),
                                        person=json.dumps({k: person[k] for k in partners.PERSON}, ensure_ascii=False))

    async def partner_sale_accept(self, sale_id: int, user_id: int, now: datetime | None = None) -> dict[str, Any]:
        """The seller agrees: the days left are counted, the deliveries stand still until the money is in."""
        async with self.tx():
            sale, order = await self._sale_in(sale_id, partners.ASKED, seller_id=user_id)
            days = len(partners.left(order, now))
            if not days:
                raise RepoError("not_now")
            await self._set_order(order["id"], held_from=nutr.earliest_day(now).isoformat())
            return await self._set_sale(sale_id, partners.AGREED, days=days, total=days * sale["price_per_day"],
                                        until=self._until(partners.PAY_HOURS, now))

    async def partner_sale_decline(self, sale_id: int, user_id: int) -> dict[str, Any]:
        async with self.tx():
            sale, order = await self._sale_in(sale_id, partners.ASKED, seller_id=user_id)
            return await self._reopen(sale, order, None)

    async def partner_sale_quit(self, sale_id: int, user_id: int, now: datetime | None = None) -> dict[str, Any]:
        """The buyer changes their mind before paying."""
        async with self.tx():
            sale, order = await self._sale_in(sale_id, partners.ASKED, partners.AGREED, buyer_id=user_id)
            return await self._reopen(sale, order, now)

    async def partner_sale_cancel(self, sale_id: int, now: datetime | None = None) -> dict[str, Any]:
        """By an admin: the buyer does not pay; the days are on sale again."""
        async with self.tx():
            sale, order = await self._sale_in(sale_id, partners.ASKED, partners.AGREED)
            return await self._reopen(sale, order, now)

    async def partner_sale_done(self, sale_id: int, now: datetime | None = None) -> dict[str, Any]:
        """By an admin: the buyer's money is in. The order is the buyer's at once."""
        async with self.tx():
            sale, order = await self._sale_in(sale_id, partners.AGREED)
            order = await self._unhold(order, now)
            buyer = await self.get_user(sale["buyer_id"])
            await self._move(order, json.loads(sale["person"]), "sale", now, user_id=sale["buyer_id"],
                             lang=buyer["lang"] if buyer and buyer["lang"] else order["lang"])
            return await self._set_sale(sale_id, partners.SOLD, until=None, sold_at=now_iso())

    async def partner_sale_payout(self, sale_id: int) -> dict[str, Any]:
        """By an admin: the seller has been paid."""
        async with self.tx():
            sale, _ = await self._sale_in(sale_id, partners.SOLD)
            if sale["payout_at"]:
                raise RepoError("not_now")
            return await self._set_sale(sale_id, partners.SOLD, payout_at=now_iso())

    async def sweep_partner_sales(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Requests nobody answered and sales nobody paid for in time: on sale again. The rows as they were."""
        late = self._until(0, now)
        async with self.tx():
            rows = await self._all("SELECT * FROM partner_sales WHERE status IN ('asked', 'agreed') AND until<=?", (late,))
            for sale in rows:
                await self._reopen(sale, await self.partner_order(sale["order_id"]), now)
            for sale in await self.partner_sales((partners.OPEN,)):  # the last day is over: nothing left to sell
                if not partners.left(await self.partner_order(sale["order_id"]), now):
                    await self._set_sale(sale["id"], partners.ENDED)
        return rows

    # -------------------------------------------------------------------- the partners' panel: accounts
    async def partner_accounts(self) -> list[dict[str, Any]]:
        return await self._all("SELECT * FROM partner_accounts ORDER BY id")

    async def partner_account(self, account_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM partner_accounts WHERE id=?", (account_id,))

    async def partner_account_by_login(self, login: str) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM partner_accounts WHERE login=?", (login,))

    async def add_partner_account(self, partner_id: int, login: str, password: str) -> dict[str, Any] | None:
        """None: the login is taken."""
        async with self.tx():
            cur = await self.db.execute(
                "INSERT OR IGNORE INTO partner_accounts(partner_id, login, password, created_at) VALUES (?,?,?,?)",
                (partner_id, login, password, now_iso()))
            return await self.partner_account(cur.lastrowid) if cur.rowcount else None

    async def set_partner_password(self, account_id: int, password: str) -> dict[str, Any] | None:
        async with self.tx():
            await self.db.execute("UPDATE partner_accounts SET password=?, version=version+1 WHERE id=?", (password, account_id))
            return await self.partner_account(account_id)

    async def partner_signed_in(self, account_id: int) -> None:
        async with self.tx():
            await self.db.execute("UPDATE partner_accounts SET last_login=? WHERE id=?", (now_iso(), account_id))

    async def delete_partner_account(self, account_id: int) -> None:
        async with self.tx():
            await self.db.execute("DELETE FROM partner_accounts WHERE id=?", (account_id,))

    async def drop_partner_accounts(self, keep: list[int]) -> None:
        """The accounts of partners no longer on the list."""
        async with self.tx():
            await self.db.execute(f"DELETE FROM partner_accounts WHERE partner_id NOT IN ({','.join('?' * len(keep))})", keep)

    async def reprice(self, today: date | None = None) -> int:
        """Every day: the automatic price lowered to what the days still left are worth. Listings in a deal
        (reserved) keep their price. Listings made or edited since the discount grows with the months left
        follow it; older ones keep 20%. Published ones that got cheaper are remembered for ``take_lowered``.
        Returns how many prices changed."""
        today = today or today_local()
        rows = await self._all(
            "SELECT * FROM listings WHERE status IN (?,?) AND kind=? AND end_date>=?",
            (LS.PENDING, LS.APPROVED, LK.MEMBERSHIP, today.isoformat()),
        )
        changed = 0
        for listing in rows:
            async with self.tx():
                listing = await self.get_listing(listing["id"])  # fresh: a deal may have started meanwhile
                if listing["status"] not in (LS.PENDING, LS.APPROVED):
                    continue
                if not listing["price_auto"]:
                    continue
                a = advise(listing["end_date"], today, self.fit_prices, plan_days=listing["tariff_days"],
                           # a listing made before the discount grew with the months left keeps its 20%
                           discount=None if listing["long_discount"] else DISCOUNT_PERCENT)
                if a and a.recommended != listing["price"]:
                    await self.db.execute(
                        "UPDATE listings SET price=?, commission_accepted_price=? WHERE id=?",
                        (a.recommended, a.recommended, listing["id"]))
                    await self._log(listing["id"], None, "repriced", old=listing["price"], new=a.recommended)
                    changed += 1
                    if listing["status"] == LS.APPROVED and a.recommended < listing["price"]:
                        self.lowered.append(listing["id"])
        return changed

    async def set_fit_prices(self, prices: dict[int, int], admin_id: int | None = None) -> None:
        clean = normalize_prices(prices)
        async with self.tx():
            await self.db.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES ('fit_prices',?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (json.dumps({str(k): v for k, v in clean.items()}), now_iso()),
            )
            await self._log(None, admin_id, "fit_prices", prices={str(k): v for k, v in clean.items()})
        self.fit_prices = clean
        await self.reprice()  # automatic prices follow 1Fit's

    async def log_price_check(self, status: str, prices: dict[int, int] | None = None,
                              full: dict[int, int] | None = None, error: str | None = None) -> None:
        dump = lambda d: json.dumps({str(k): v for k, v in d.items()}) if d else None  # noqa: E731
        async with self.tx():
            await self.db.execute(
                "INSERT INTO fit_price_checks(checked_at, status, prices, full, error) VALUES (?,?,?,?,?)",
                (now_iso(), status, dump(prices), dump(full), error),
            )

    async def last_price_checks(self, limit: int = 5) -> list[dict[str, Any]]:
        rows = await self._all("SELECT * FROM fit_price_checks ORDER BY id DESC LIMIT ?", (limit,))
        for r in rows:
            for k in ("prices", "full"):
                r[k] = {int(d): v for d, v in json.loads(r[k]).items()} if r[k] else None
        return rows
