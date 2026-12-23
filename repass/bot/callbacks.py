"""Inline-button payloads (Telegram limits callback data to 64 bytes)."""
from aiogram.filters.callback_data import CallbackData

NOOP = "noop"


class LangCb(CallbackData, prefix="lang"):
    code: str


class CatCb(CallbackData, prefix="cat"):
    page: int = 0
    city: str = ""


class CityMenuCb(CallbackData, prefix="cty"):
    city: str = ""


class CardCb(CallbackData, prefix="card"):
    id: int
    page: int = 0
    city: str = ""


class SellCb(CallbackData, prefix="sl"):
    action: str
    value: str = ""


class MyCb(CallbackData, prefix="my"):
    action: str
    id: int = 0
    page: int = 0


class AdmCb(CallbackData, prefix="ad"):
    action: str
    id: int = 0
    page: int = 0
    extra: str = ""


class FitPriceCb(CallbackData, prefix="fp"):
    action: str  # show | check | apply | ignore
    tok: str = ""


class AlertCb(CallbackData, prefix="al"):
    action: str  # menu | new | club | city | price | del
    value: str = ""


class OfferCb(CallbackData, prefix="of"):
    # bid: ``id`` is a listing; open | acc | cnt | dec: an offer; list | x: none
    a: str
    id: int = 0


class BoostCb(CallbackData, prefix="bs"):
    # menu: ``id`` is a listing; buy: a listing and ``item`` (a pack or a service of boost.ITEMS);
    # paid | paid!: a promotion order (an admin confirms the money)
    a: str
    id: int = 0
    item: str = ""


class SafeCb(CallbackData, prefix="sd"):
    # new | new!: ``id`` is a listing; open | acc | dec | quit | quit!: a safe deal
    a: str
    id: int = 0


class MailCb(CallbackData, prefix="ml"):
    a: str  # off | on: the three-day mailing; sell: start selling (without the Mini App)


class NutrCb(CallbackData, prefix="nu"):
    a: str        # off: turn «Питание»'s auto-renewal off
    id: int = 0   # the order
