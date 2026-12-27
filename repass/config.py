"""Settings from environment variables (.env is loaded automatically)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from .partners import BRANDS

BASE_DIR = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_ids: frozenset[int]
    support_username: str
    db_path: Path
    # Repass takes no commission: load_config() sets all three below to 0 whatever .env says. The code that
    # counts and shows a commission stays for the day it is charged again (the tests run it at 10%).
    commission_percent: int  # for a membership
    page_size: int
    welcome_image: Path
    logo: Path
    # The iPhone app (repass/apple.py): pushes and Sign in with Apple. The key is a .p8 file, never in the repository
    apple_team_id: str = ""
    apple_key_id: str = ""
    apple_key_file: str = ""
    apple_bundle_id: str = "uz.repass.app"
    webapp_url: str = ""  # public https:// address of the Mini App; empty = Mini App is off
    admin_panel_url: str = "https://admin.repass.uz"  # the admins' panel: /panel in the bot gives a code to sign in
    webapp_host: str = "127.0.0.1"
    webapp_port: int = 8080
    promo_commission_percent: int = 30  # for a promo code
    installment_fee: int = 200_000  # сум: the commission of a membership paid month by month, instead of the percent
    listings_max: int = 0  # live listings (unpaid, in moderation, published, in a deal) a seller may have; 0: any
    safe_fee: int = 0  # сум: the fee of a «Safe deal through Repass», the buyer pays it on top of the agreed price
    promo_enabled: bool = False  # selling 1Fit promo codes: hidden until it is clear which codes are worth selling
    nutrition_ab: bool = False  # «Питание»: half the people see the prices 10% lower (repass/nutrition.py)
    auto_price: bool = False  # a membership's price is the recommended one, not typed by the seller
    screenshot_required: bool = False  # the seller must attach a screenshot of the membership (on in production)
    # 1Fit price watcher: reads 1Fit's Tashkent prices and tells the admins when they change.
    fit_watch: bool = True
    fit_api_url: str = "https://api-uz.1fit.app/api/landing/v2/subscriptions/?city_id=1"
    fit_watch_times: str = "08:00,11:00,14:00,17:00,20:00"  # Tashkent time
    # The seller pays once to place a listing (Telegram Payments: Click or Payme). Off without a provider token.
    instagram_url: str = "https://www.instagram.com/2fit_uz/"  # sellers are asked to follow it; empty: not asked
    group_username: str = "repass_group"  # the official Telegram group, shown next to support; empty: not shown
    app_store_url: str = "https://apps.apple.com/uz/app/repass-zal-abonementlari/id6851972256"  # the iPhone app; empty: not shown
    listing_fee: int = 30000  # сум
    payment_token: str = ""   # provider token from @BotFather → Payments
    # Payme directly (Merchant API): Payme calls POST /payme on our server; fiscal receipts need the IKPU.
    # Takes over from the Telegram invoice when the merchant id and the key are set.
    payme_merchant_id: str = ""
    payme_key: str = ""            # the cash desk key (test key in the sandbox); Payme may change it (ChangePassword)
    payme_test: bool = False       # checkout.test.paycom.uz instead of checkout.paycom.uz
    payme_account: str = "order_id"  # the account field set up in the Payme Business cash desk
    payme_ikpu: str = ""           # МХИК / ИКПУ code of the service, for the fiscal receipt
    payme_package_code: str = ""   # the package code tied to that IKPU (tasnif.soliq.uz)
    payme_vat_percent: int = 0     # НДС %, 0 when the merchant does not pay VAT
    # «Питание»'s own Payme cash desk (the food is sold under another IKPU, maybe by another company).
    # Payme calls POST /payme/nutrition. Without it the order waits, the operator takes the money by hand.
    nutrition_payme_merchant_id: str = ""
    nutrition_payme_key: str = ""
    nutrition_payme_test: bool = False
    nutrition_payme_account: str = "order_id"
    nutrition_payme_ikpu: str = ""
    nutrition_payme_package_code: str = ""
    nutrition_payme_vat_percent: int = 0
    # The partner kitchens' own Payme cash desks, by the partner's code (``partners.BRANDS``): FRESHBOX_PAYME_MERCHANT_ID,
    # FRESHBOX_PAYME_KEY, … The money goes straight to the partner. Payme calls POST /payme/partner/<code>.
    partner_payme: dict[str, dict] = field(default_factory=dict)
    nutrition_subscribe: bool = False  # Payme's Subscribe API is on for «Питание»'s desk: cards are saved and charged
    # Until Payme works: the seller pays the operator by hand, an admin presses «Payment received».
    # Takes over from Payme and Telegram Payments while it is on.
    fee_manual: bool = False
    # The public offer and the user agreement (repass/legal) name who provides the service: the requisites.
    legal_name: str = ""
    legal_inn: str = ""
    legal_address: str = ""
    legal_bank: str = ""
    legal_account: str = ""
    legal_mfo: str = ""
    legal_phone: str = ""
    legal_email: str = ""
    legal_date: str = ""  # when the current version took effect, e.g. 01.12.2026

    @property
    def payme_enabled(self) -> bool:
        return bool(self.payme_merchant_id and self.payme_key)

    @property
    def nutrition_payme_enabled(self) -> bool:
        return bool(self.nutrition_payme_merchant_id and self.nutrition_payme_key)

    @property
    def nutrition_cards_enabled(self) -> bool:
        """Auto-renewal charges a saved card; without it the person gets a payment link instead."""
        return self.nutrition_subscribe and self.nutrition_payme_enabled

    @property
    def payments_on(self) -> bool:
        """Some way to take the fee is set up: Payme directly or a Telegram Payments provider."""
        return self.payme_enabled or bool(self.payment_token)

    @property
    def fee_enabled(self) -> bool:
        return self.listing_fee > 0 and (self.payments_on or self.fee_manual)

    @property
    def can_take_fee(self) -> bool:
        """A seller can pay an unpaid listing now: by hand through the operator, Payme or Telegram."""
        return self.fee_manual or self.payments_on

    @property
    def pay_mode(self) -> str:
        """How a seller pays for promotion: ``payme`` (its checkout page), ``telegram`` (an invoice), or
        ``manual`` — to the operator, an admin confirms the money; also when nothing else is set up."""
        if self.fee_manual or not self.payments_on:
            return "manual"
        return "payme" if self.payme_enabled else "telegram"

    @property
    def webapp_enabled(self) -> bool:
        return self.webapp_url.startswith("https://")

    @property
    def support_url(self) -> str:
        return f"https://t.me/{self.support_username}"

    @property
    def group_url(self) -> str:
        return f"https://t.me/{self.group_username}" if self.group_username else ""

    @property
    def group(self) -> str:
        return f"@{self.group_username}" if self.group_username else ""

    @property
    def operator(self) -> str:
        return f"@{self.support_username}"


def _parse_ids(raw: str) -> frozenset[int]:
    ids = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part:
            ids.add(int(part))
    return frozenset(ids)


def _partner_payme() -> dict[str, dict]:
    """The desks that are set up: both the merchant id and the key are given."""
    desks = {}
    for code in BRANDS:
        def env(name: str) -> str:
            return os.getenv(f"{code.upper()}_PAYME_{name}", "").strip()
        if env("MERCHANT_ID") and env("KEY"):
            desks[code] = {"merchant_id": env("MERCHANT_ID"), "key": env("KEY"),
                           "test": env("TEST").lower() in ("1", "true", "yes", "on"),
                           "account": env("ACCOUNT") or "order_id", "ikpu": env("IKPU"),
                           "package_code": env("PACKAGE_CODE"), "vat_percent": int(env("VAT_PERCENT") or 0)}
    return desks


def load_config() -> Config:
    load_dotenv(BASE_DIR / ".env")
    db_path = Path(os.getenv("DB_PATH", "data/repass.db"))
    if not db_path.is_absolute():
        db_path = BASE_DIR / db_path
    return Config(
        bot_token=os.getenv("BOT_TOKEN", "").strip(),
        admin_ids=_parse_ids(os.getenv("ADMIN_IDS", "")),
        support_username=os.getenv("SUPPORT_USERNAME", "s_sarvar").strip().lstrip("@"),
        db_path=db_path,
        commission_percent=0,  # no commission: COMMISSION_PERCENT is not read
        page_size=int(os.getenv("PAGE_SIZE", "5")),
        welcome_image=BASE_DIR / "assets" / "repass-description-640x360.png",
        logo=BASE_DIR / "assets" / "repass-logo.png",
        apple_team_id=os.getenv("APPLE_TEAM_ID", "").strip(),
        apple_key_id=os.getenv("APPLE_KEY_ID", "").strip(),
        apple_key_file=os.getenv("APPLE_KEY_FILE", "").strip(),
        apple_bundle_id=os.getenv("APPLE_BUNDLE_ID", "").strip() or Config.apple_bundle_id,
        webapp_url=os.getenv("WEBAPP_URL", "").strip(),
        admin_panel_url=(os.getenv("ADMIN_PANEL_URL", "").strip() or Config.admin_panel_url).rstrip("/"),
        webapp_host=os.getenv("WEBAPP_HOST", "127.0.0.1").strip() or "127.0.0.1",
        webapp_port=int(os.getenv("WEBAPP_PORT", "8080")),
        promo_commission_percent=0,  # nor PROMO_COMMISSION_PERCENT
        installment_fee=0,           # nor INSTALLMENT_FEE
        listings_max=max(0, int(os.getenv("LISTINGS_MAX", "1") or 0)),  # one listing at a time; 0: no limit
        safe_fee=int(os.getenv("SAFE_DEAL_FEE", "100000") or 0),  # the buyer pays it on top of the price; 0: free
        promo_enabled=os.getenv("PROMO_ENABLED", "").strip().lower() in ("1", "true", "yes", "on"),
        nutrition_ab=os.getenv("NUTRITION_AB", "").strip().lower() in ("1", "true", "yes", "on"),
        auto_price=os.getenv("AUTO_PRICE", "0").strip().lower() in ("1", "true", "yes", "on"),
        screenshot_required=os.getenv("SCREENSHOT_REQUIRED", "1").strip().lower() not in ("0", "false", "no", "off"),
        fit_watch=os.getenv("FIT_WATCH", "1").strip().lower() not in ("0", "false", "no", "off", ""),
        fit_api_url=os.getenv("FIT_API_URL", "").strip() or Config.fit_api_url,
        fit_watch_times=os.getenv("FIT_WATCH_TIMES", "").strip() or Config.fit_watch_times,
        instagram_url=os.getenv("INSTAGRAM_URL", Config.instagram_url).strip(),
        group_username=os.getenv("GROUP_USERNAME", Config.group_username).strip().lstrip("@"),
        app_store_url=os.getenv("APP_STORE_URL", Config.app_store_url).strip(),
        listing_fee=int(os.getenv("LISTING_FEE", "30000") or 0),  # сум, once per listing; 0: free. Promotion is paid apart (boost.py)
        payment_token=os.getenv("PAYMENT_PROVIDER_TOKEN", "").strip(),
        payme_merchant_id=os.getenv("PAYME_MERCHANT_ID", "").strip(),
        payme_key=os.getenv("PAYME_KEY", "").strip(),
        payme_test=os.getenv("PAYME_TEST", "").strip().lower() in ("1", "true", "yes", "on"),
        payme_account=os.getenv("PAYME_ACCOUNT", "").strip() or Config.payme_account,
        payme_ikpu=os.getenv("PAYME_IKPU", "").strip(),
        payme_package_code=os.getenv("PAYME_PACKAGE_CODE", "").strip(),
        payme_vat_percent=int(os.getenv("PAYME_VAT_PERCENT", "0") or 0),
        nutrition_payme_merchant_id=os.getenv("NUTRITION_PAYME_MERCHANT_ID", "").strip(),
        nutrition_payme_key=os.getenv("NUTRITION_PAYME_KEY", "").strip(),
        nutrition_payme_test=os.getenv("NUTRITION_PAYME_TEST", "").strip().lower() in ("1", "true", "yes", "on"),
        nutrition_payme_account=os.getenv("NUTRITION_PAYME_ACCOUNT", "").strip() or Config.nutrition_payme_account,
        nutrition_payme_ikpu=os.getenv("NUTRITION_PAYME_IKPU", "").strip(),
        nutrition_payme_package_code=os.getenv("NUTRITION_PAYME_PACKAGE_CODE", "").strip(),
        nutrition_payme_vat_percent=int(os.getenv("NUTRITION_PAYME_VAT_PERCENT", "0") or 0),
        partner_payme=_partner_payme(),
        nutrition_subscribe=os.getenv("NUTRITION_SUBSCRIBE", "").strip().lower() in ("1", "true", "yes", "on"),
        fee_manual=os.getenv("FEE_MANUAL", "").strip().lower() in ("1", "true", "yes", "on"),
        **{f"legal_{k}": os.getenv(f"LEGAL_{k.upper()}", "").strip()
           for k in ("name", "inn", "address", "bank", "account", "mfo", "phone", "email", "date")},
    )
