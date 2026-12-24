"""Payme Merchant API: the listing fee paid on Payme's own checkout page.

How a payment goes:
1. The seller opens ``checkout_url`` (Payme's page) — the bot gives it as a button, the Mini App opens it.
2. Payme calls our endpoint (``POST /payme``, JSON-RPC, Basic auth ``Paycom:<key>``):
   CheckPerformTransaction (may this listing be paid? also returns the fiscal receipt items),
   CreateTransaction (Payme holds the money), PerformTransaction (paid: the listing goes to moderation),
   CancelTransaction (before or after perform), CheckTransaction and GetStatement (reconciliation).
3. Amounts are in tiyin, times in Unix milliseconds. The account names the listing: ``ac.<account>=<id>``.

Docs: https://developer.help.paycom.uz/metody-merchant-api/
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass
from datetime import date
from typing import Any, Awaitable, Callable

from .config import Config
from .repo import LS, Repo

log = logging.getLogger(__name__)

SUBUNITS = 100            # 1 сум = 100 tiyin
TIMEOUT_MS = 12 * 3600 * 1000  # a created transaction not performed within 12 hours is cancelled
CHECKOUT = "https://checkout.paycom.uz"
CHECKOUT_TEST = "https://checkout.test.paycom.uz"
# One account field names what is paid: a listing (its fee) by its id, a promotion order by its id + this.
BOOST_BASE = 1_000_000_000
KEY_SETTING = "payme_key"  # a key Payme set with ChangePassword overrides the one in .env…

# Transaction states and cancel reasons (as Payme numbers them)
CREATED, PERFORMED, CANCELLED, CANCELLED_AFTER_PERFORM = 1, 2, -1, -2
REASON_FAILED, REASON_TIMEOUT = 3, 4

# Error codes
E_PARSE, E_RPC, E_METHOD, E_POST, E_AUTH, E_SYSTEM = -32700, -32600, -32601, -32300, -32504, -32400
E_AMOUNT, E_NO_TX, E_CANT_CANCEL, E_CANT_PERFORM = -31001, -31003, -31007, -31008
# Account errors (-31050…-31099, «data» names the account field): the sandbox expects them for an order
# that does not exist, or is already paid or withdrawn («Заблокирован»).
E_NO_ORDER, E_NOT_PAYABLE = -31050, -31051

MESSAGES = {
    E_PARSE: ("Ошибка разбора JSON", "JSON таҳлилида хато", "Parse error"),
    E_RPC: ("Неверный запрос", "Нотўғри сўров", "Invalid request"),
    E_METHOD: ("Метод не найден", "Метод топилмади", "Method not found"),
    E_POST: ("Требуется POST", "POST талаб қилинади", "POST required"),
    E_AUTH: ("Недостаточно привилегий", "Ҳуқуқ етарли эмас", "Insufficient privileges"),
    E_SYSTEM: ("Системная ошибка", "Тизим хатоси", "System error"),
    E_AMOUNT: ("Неверная сумма", "Нотўғри сумма", "Wrong amount"),
    E_NO_TX: ("Транзакция не найдена", "Транзакция топилмади", "Transaction not found"),
    E_CANT_CANCEL: ("Нельзя отменить транзакцию", "Транзакцияни бекор қилиб бўлмайди", "Cannot cancel"),
    E_CANT_PERFORM: ("Невозможно выполнить операцию", "Амални бажариб бўлмайди", "Cannot perform"),
    E_NO_ORDER: ("Объявление не найдено", "Эълон топилмади", "Listing not found"),
    E_NOT_PAYABLE: ("Объявление уже оплачено или снято", "Эълон аллақачон тўланган ёки олинган",
                    "Listing is already paid or withdrawn"),
}


@dataclass(frozen=True)
class Desk:
    """One Payme cash desk: Repass's own (the listings' fees and promotion) or «Питание»'s."""
    name: str          # main | nutrition | partner:<code>: which transactions are this desk's
    merchant_id: str
    key: str
    test: bool
    account: str       # the account field, as named in the desk's settings
    ikpu: str
    package_code: str
    vat_percent: int


def main_desk(cfg: Config) -> Desk:
    return Desk("main", cfg.payme_merchant_id, cfg.payme_key, cfg.payme_test, cfg.payme_account, cfg.payme_ikpu,
                cfg.payme_package_code, cfg.payme_vat_percent)


def nutrition_desk(cfg: Config) -> Desk:
    return Desk("nutrition", cfg.nutrition_payme_merchant_id, cfg.nutrition_payme_key, cfg.nutrition_payme_test,
                cfg.nutrition_payme_account, cfg.nutrition_payme_ikpu, cfg.nutrition_payme_package_code,
                cfg.nutrition_payme_vat_percent)


def partner_desk(cfg: Config, code: str) -> Desk | None:
    """A partner kitchen's own desk; None until its keys are in .env."""
    d = cfg.partner_payme.get(code or "")
    return Desk(f"partner:{code}", **d) if d else None


class PaymeError(Exception):
    def __init__(self, code: int, data: str | None = None):
        super().__init__(code)
        self.code, self.data = code, data

    def body(self, messages: dict[int, tuple[str, str, str]] = MESSAGES) -> dict[str, Any]:
        ru, uz, en = messages[self.code]
        error: dict[str, Any] = {"code": self.code, "message": {"ru": ru, "uz": uz, "en": en}}
        if self.data:
            error["data"] = self.data
        return error


def now_ms() -> int:
    return int(time.time() * 1000)


def checkout_url(cfg: Config, listing_id: int, amount: int, lang: str = "ru", return_url: str | None = None,
                 desk: Desk | None = None) -> str:
    """Payme's checkout page for this listing's fee (``amount`` in сум), or for whatever the desk's account names."""
    desk = desk or main_desk(cfg)
    params = [f"m={desk.merchant_id}", f"ac.{desk.account}={listing_id}", f"a={amount * SUBUNITS}",
              f"l={lang if lang in ('ru', 'uz', 'en') else 'ru'}"]
    if return_url:
        params.append(f"c={return_url}")
    token = base64.b64encode(";".join(params).encode()).decode()
    return f"{CHECKOUT_TEST if desk.test else CHECKOUT}/{token}"


Paid = Callable[[dict[str, Any], bool, int], Awaitable[None]]      # listing, first time, amount in сум
Refunded = Callable[[dict[str, Any], int], Awaitable[None]]         # listing, amount in сум
BoostDone = Callable[[dict[str, Any], dict[str, Any]], Awaitable[None]]  # order, listing


def boost_account(order_id: int) -> int:
    """The account number of a promotion order on Payme's checkout page."""
    return BOOST_BASE + order_id


class Payme:
    def __init__(self, repo: Repo, cfg: Config, receipt_title: Callable[[int], str],
                 on_paid: Paid | None = None, on_refunded: Refunded | None = None,
                 boost_title: Callable[[int], str] | None = None,
                 on_boost_paid: BoostDone | None = None, on_boost_refunded: BoostDone | None = None,
                 desk: Desk | None = None):
        self.repo, self.cfg, self.receipt_title = repo, cfg, receipt_title
        self.desk = desk or main_desk(cfg)
        self.on_paid, self.on_refunded = on_paid, on_refunded
        self.boost_title = boost_title or receipt_title
        self.on_boost_paid, self.on_boost_refunded = on_boost_paid, on_boost_refunded

    # ------------------------------------------------------------------ entry
    async def handle(self, raw: bytes, authorization: str | None) -> dict[str, Any]:
        """One JSON-RPC call; always an answer for Payme (HTTP 200), errors included."""
        request_id = None
        try:
            try:
                body = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                raise PaymeError(E_PARSE) from None
            if not isinstance(body, dict):
                raise PaymeError(E_RPC)
            request_id = body.get("id")
            if not await self._authorized(authorization):
                raise PaymeError(E_AUTH)
            method, params = body.get("method"), body.get("params")
            if not isinstance(method, str) or not isinstance(params, dict):
                raise PaymeError(E_RPC)
            handler = self.METHODS.get(method)
            if handler is None:
                raise PaymeError(E_METHOD, method)
            result, after = await handler(self, params)
            if after is not None:  # notifications run after the database transaction is committed
                try:
                    await after()
                except Exception:  # noqa: BLE001 — the payment is recorded; a failed message must not undo it
                    log.exception("payme: notification failed")
            return {"id": request_id, "result": result}
        except PaymeError as e:
            if e.code != E_AUTH:  # why a payment did not go through, for the log (never the key)
                log.info("payme: %s refused: %s %s", body.get("method") if isinstance(body, dict) else "?",
                         e.code, MESSAGES.get(e.code, ("",))[0])
            return {"id": request_id, "error": e.body(self.messages)}
        except Exception:  # noqa: BLE001
            log.exception("payme: request failed")
            return {"id": request_id, "error": PaymeError(E_SYSTEM).body()}

    def _key_setting(self) -> str:
        """…but only that .env key: a new PAYME_KEY (the live key after the sandbox) starts clean."""
        name = KEY_SETTING if self.desk.name == "main" else f"{KEY_SETTING}.{self.desk.name}"
        return f"{name}:{hashlib.sha256(self.desk.key.encode()).hexdigest()[:16]}"

    async def _key(self) -> str:
        return (await self.repo.get_setting(self._key_setting())) or self.desk.key

    async def _authorized(self, header: str | None) -> bool:
        scheme, _, value = (header or "").partition(" ")
        if scheme.lower() != "basic" or not value:
            return False
        try:
            login, _, password = base64.b64decode(value.strip(), validate=True).decode().partition(":")
        except (binascii.Error, UnicodeDecodeError):
            return False
        key = await self._key()
        return bool(key) and login == "Paycom" and hmac.compare_digest(password.encode(), key.encode())

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _int(params: dict[str, Any], name: str) -> int:
        value = params.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value):
            raise PaymeError(E_RPC, name)
        return int(value)

    @staticmethod
    def _str(params: dict[str, Any], name: str) -> str:
        value = params.get(name)
        if not isinstance(value, str) or not value:
            raise PaymeError(E_RPC, name)
        return value

    async def _payable(self, params: dict[str, Any]) -> dict[str, Any]:
        """What the account names, if it may be paid with this amount: ``{account, amount (сум), title}``
        of a listing's fee or of a promotion order."""
        amount = self._int(params, "amount")
        account = params.get("account")
        field = self.desk.account
        raw = account.get(field) if isinstance(account, dict) else None
        try:
            listing_id = int(str(raw).strip())
        except ValueError:
            raise PaymeError(E_NO_ORDER, field) from None
        if listing_id >= BOOST_BASE:
            order = await self.repo.boost_order(listing_id - BOOST_BASE)
            if not order:
                raise PaymeError(E_NO_ORDER, field)
            if amount != order["amount"] * SUBUNITS:
                raise PaymeError(E_AMOUNT, "amount")
            if await self.repo.boost_problem(order["id"]):
                raise PaymeError(E_NOT_PAYABLE, field)  # already paid, or the listing is no longer on sale
            return {"account": listing_id, "amount": order["amount"], "title": self.boost_title(order["listing_id"])}
        listing = await self.repo.get_listing(listing_id)
        if not listing or not listing["fee_amount"]:
            raise PaymeError(E_NO_ORDER, field)
        if amount != listing["fee_amount"] * SUBUNITS:
            raise PaymeError(E_AMOUNT, "amount")
        if listing["status"] != LS.UNPAID or not Repo.fee_due(listing):
            raise PaymeError(E_NOT_PAYABLE, field)  # already paid or withdrawn («Заблокирован»)
        return {"account": listing_id, "amount": listing["fee_amount"], "title": self.receipt_title(listing_id)}

    async def _sweep(self, target: dict[str, Any]) -> None:
        """Open payments of this listing past the 12 hours are cancelled on the way (caller holds tx()).
        The fresh ones stay and do not block a new attempt: a seller who left the checkout page (no SMS
        code, the wrong card, the button pressed twice) pays at the next try. Whichever is performed
        first pays the listing; ``perform`` refuses the others, so it is never paid twice."""
        for other in await self.repo.payme_active(target["account"], self.desk.name):
            if self._expired(other):
                await self._timeout(other)

    def _detail(self, target: dict[str, Any]) -> dict[str, Any] | None:
        """The fiscal receipt: one item — the listing fee or the promotion. Without an IKPU there is no
        receipt to send."""
        if not self.desk.ikpu:
            return None
        return {"receipt_type": 0, "items": [{
            "title": target["title"],
            "price": target["amount"] * SUBUNITS,
            "count": 1,
            "code": self.desk.ikpu,
            "package_code": self.desk.package_code,
            "vat_percent": self.desk.vat_percent,
        }]}

    @staticmethod
    def _expired(tx: dict[str, Any]) -> bool:
        return now_ms() - tx["create_time"] > TIMEOUT_MS

    async def _timeout(self, tx: dict[str, Any]) -> None:
        await self.repo.payme_update(tx["payme_id"], state=CANCELLED, cancel_time=now_ms(), reason=REASON_TIMEOUT)

    @staticmethod
    def _state(tx: dict[str, Any]) -> dict[str, Any]:
        return {"transaction": str(tx["id"]), "state": tx["state"]}

    # ------------------------------------------------------------------ methods
    async def check_perform(self, params: dict[str, Any]):
        async with self.repo.tx():
            listing = await self._payable(params)
            await self._sweep(listing)
        result: dict[str, Any] = {"allow": True}
        detail = self._detail(listing)
        if detail:
            result["detail"] = detail
        return result, None

    async def create(self, params: dict[str, Any]):
        payme_id, payme_time = self._str(params, "id"), self._int(params, "time")
        async with self.repo.tx():
            tx = await self.repo.payme_get(payme_id, self.desk.name)
            if tx is None:
                listing = await self._payable(params)
                await self._sweep(listing)
                if now_ms() - payme_time > TIMEOUT_MS:
                    raise PaymeError(E_CANT_PERFORM)
                tx = await self.repo.payme_insert(payme_id, listing["account"], listing["amount"] * SUBUNITS,
                                                  payme_time, now_ms(), self.desk.name)
            elif tx["state"] != CREATED:
                raise PaymeError(E_CANT_PERFORM)
            elif self._expired(tx):
                await self._timeout(tx)
                tx = None  # the cancel is kept: the error goes out after the commit
        if tx is None:
            raise PaymeError(E_CANT_PERFORM)
        return {"create_time": tx["create_time"], **self._state(tx)}, None

    async def perform(self, params: dict[str, Any]):
        payme_id = self._str(params, "id")
        after = None
        async with self.repo.tx():
            tx = await self.repo.payme_get(payme_id, self.desk.name)
            if tx is None:
                raise PaymeError(E_NO_TX)
            if tx["state"] == CREATED and self._expired(tx):
                await self._timeout(tx)
                tx = None  # the cancel is kept: the error goes out after the commit
            elif tx["state"] == CREATED:
                tx, after = await self._fulfil(tx)
            elif tx["state"] != PERFORMED:
                raise PaymeError(E_CANT_PERFORM)
        if tx is None:
            raise PaymeError(E_CANT_PERFORM)
        return {"perform_time": tx["perform_time"], **self._state(tx)}, after

    async def _fail(self, tx: dict[str, Any]) -> None:
        """Paid by another attempt meanwhile, or no longer payable: Payme gets the error and returns this money."""
        await self.repo.payme_update(tx["payme_id"], state=CANCELLED, cancel_time=now_ms(), reason=REASON_FAILED)

    async def _fulfil(self, tx: dict[str, Any]):
        """The money is in (inside ``tx()``): what it paid for comes true. Returns the transaction (None: refused,
        Payme returns the money) and what to tell people after the commit."""
        payme_id, after = tx["payme_id"], None
        if tx["listing_id"] >= BOOST_BASE:  # a promotion order
            order_id = tx["listing_id"] - BOOST_BASE
            if await self.repo.boost_problem(order_id):  # paid by another attempt meanwhile, or no longer on sale
                await self._fail(tx)
                return None, None
            order, listing, _ = await self.repo._pay_boost(order_id, f"payme:{payme_id}")
            tx = await self.repo.payme_update(payme_id, state=PERFORMED, perform_time=now_ms())
            if self.on_boost_paid:
                after = lambda: self.on_boost_paid(order, listing)  # noqa: E731
            return tx, after
        if not Repo.fee_due(await self.repo.get_listing(tx["listing_id"]) or {}):  # another attempt has paid it
            await self._fail(tx)
            return None, None
        listing = await self.repo.get_listing(tx["listing_id"])
        amount = tx["amount"] // SUBUNITS
        listing, first = await self.repo._record_fee(
            tx["listing_id"], listing["seller_id"], amount, "UZS", f"payme:{payme_id}", payme_id)
        tx = await self.repo.payme_update(payme_id, state=PERFORMED, perform_time=now_ms())
        if self.on_paid:
            after = lambda: self.on_paid(listing, first, amount)  # noqa: E731
        return tx, after

    async def _refund(self, tx: dict[str, Any]):
        """A performed payment is cancelled (inside ``tx()``): the money goes back. Returns what to tell people."""
        payme_id = tx["payme_id"]
        if tx["listing_id"] >= BOOST_BASE:
            # The money for a promotion goes back: the admins hear and take the promotion off by hand.
            order = await self.repo.refund_boost(f"payme:{payme_id}")
            if self.on_boost_refunded and order:
                listing = await self.repo.get_listing(order["listing_id"])
                return lambda: self.on_boost_refunded(order, listing)
            return None
        # The listing owes the fee again.
        listing = await self.repo._refund_fee(tx["listing_id"], f"payme:{payme_id}")
        if self.on_refunded and listing:
            amount = tx["amount"] // SUBUNITS
            return lambda: self.on_refunded(listing, amount)
        return None

    async def cancel(self, params: dict[str, Any]):
        payme_id, reason = self._str(params, "id"), self._int(params, "reason")
        after = None
        async with self.repo.tx():
            tx = await self.repo.payme_get(payme_id, self.desk.name)
            if tx is None:
                raise PaymeError(E_NO_TX)
            if tx["state"] == CREATED:
                tx = await self.repo.payme_update(payme_id, state=CANCELLED, cancel_time=now_ms(), reason=reason)
            elif tx["state"] == PERFORMED:
                after = await self._refund(tx)
                tx = await self.repo.payme_update(payme_id, state=CANCELLED_AFTER_PERFORM, cancel_time=now_ms(),
                                                  reason=reason)
        return {"cancel_time": tx["cancel_time"], **self._state(tx)}, after

    async def check(self, params: dict[str, Any]):
        tx = await self.repo.payme_get(self._str(params, "id"), self.desk.name)
        if tx is None:
            raise PaymeError(E_NO_TX)
        return {"create_time": tx["create_time"], "perform_time": tx["perform_time"],
                "cancel_time": tx["cancel_time"], **self._state(tx), "reason": tx["reason"]}, None

    async def statement(self, params: dict[str, Any]):
        rows = await self.repo.payme_statement(self._int(params, "from"), self._int(params, "to"), self.desk.name)
        return {"transactions": [{
            "id": tx["payme_id"], "time": tx["payme_time"], "amount": tx["amount"],
            "account": {self.desk.account: str(tx["listing_id"])},
            "create_time": tx["create_time"], "perform_time": tx["perform_time"], "cancel_time": tx["cancel_time"],
            **self._state(tx), "reason": tx["reason"],
        } for tx in rows]}, None

    async def change_password(self, params: dict[str, Any]):
        await self.repo.set_setting(self._key_setting(), self._str(params, "password"))
        log.warning("payme: the cash desk key was changed by Payme (ChangePassword)")
        return {"success": True}, None

    messages = MESSAGES  # what the payer reads when Payme refuses

    METHODS = {
        "CheckPerformTransaction": check_perform,
        "CreateTransaction": create,
        "PerformTransaction": perform,
        "CancelTransaction": cancel,
        "CheckTransaction": check,
        "GetStatement": statement,
        "ChangePassword": change_password,
    }


# ------------------------------------------------------------------ «Питание»
NutritionPaid = Callable[[dict[str, Any]], Awaitable[None]]  # the order


class NutritionPayme(Payme):
    """«Питание»'s own cash desk (POST /payme/nutrition): the account names an order of ``nutrition_leads``
    paid «at once». Paid: the order is on (its start moved to the earliest day if that has passed meanwhile).
    Cancelled after the payment (a refund in the Payme cabinet): the order is refunded, the admins hear."""
    messages = {**MESSAGES,
                E_NO_ORDER: ("Заказ не найден", "Буюртма топилмади", "Order not found"),
                E_NOT_PAYABLE: ("Заказ уже оплачен или отменён", "Буюртма аллақачон тўланган ёки бекор қилинган",
                                "Order is already paid or cancelled")}

    def __init__(self, repo: Repo, cfg: Config, receipt_title: Callable[[dict[str, Any]], str],
                 on_paid: NutritionPaid | None = None, on_refunded: NutritionPaid | None = None,
                 desk: Desk | None = None):
        super().__init__(repo, cfg, lambda _: "", desk=desk or nutrition_desk(cfg))
        self.order_title, self.on_order_paid, self.on_order_refunded = receipt_title, on_paid, on_refunded

    # which orders this desk is for: a partner's desk has its own
    async def _order(self, order_id: int) -> dict[str, Any] | None:
        return await self.repo.nutrition_order(order_id)

    async def _pay_order(self, order_id: int, ref: str, earliest: date) -> dict[str, Any] | None:
        return await self.repo._nutrition_pay(order_id, ref, earliest)

    async def _refund_order(self, order_id: int) -> dict[str, Any] | None:
        return await self.repo._nutrition_refund(order_id)

    async def _payable(self, params: dict[str, Any]) -> dict[str, Any]:
        from . import nutrition as nutr
        amount = self._int(params, "amount")
        account = params.get("account")
        field = self.desk.account
        raw = account.get(field) if isinstance(account, dict) else None
        try:
            order_id = int(str(raw).strip())
        except ValueError:
            raise PaymeError(E_NO_ORDER, field) from None
        order = await self._order(order_id)
        if not order or order["status"] == "new":  # the demand test's requests are not orders
            raise PaymeError(E_NO_ORDER, field)
        if amount != order["total"] * SUBUNITS:
            raise PaymeError(E_AMOUNT, "amount")
        if order["status"] != nutr.UNPAID:
            raise PaymeError(E_NOT_PAYABLE, field)
        return {"account": order_id, "amount": order["total"], "title": self.order_title(order)}

    async def _fulfil(self, tx: dict[str, Any]):
        from . import nutrition as nutr
        order = await self._pay_order(tx["listing_id"], f"payme:{tx['payme_id']}", nutr.earliest_day())
        if order is None:  # cancelled meanwhile, or paid by another attempt
            await self._fail(tx)
            return None, None
        tx = await self.repo.payme_update(tx["payme_id"], state=PERFORMED, perform_time=now_ms())
        return tx, ((lambda: self.on_order_paid(order)) if self.on_order_paid else None)

    async def _refund(self, tx: dict[str, Any]):
        order = await self._refund_order(tx["listing_id"])
        return (lambda: self.on_order_refunded(order)) if self.on_order_refunded and order else None


class PartnerPayme(NutritionPayme):
    """A partner kitchen's own cash desk (POST /payme/partner/<code>): its orders only (``partner_orders``), and the
    money is the partner's."""

    def __init__(self, repo: Repo, cfg: Config, code: str, receipt_title: Callable[[dict[str, Any]], str],
                 on_paid: NutritionPaid | None = None, on_refunded: NutritionPaid | None = None):
        super().__init__(repo, cfg, receipt_title, on_paid, on_refunded, desk=partner_desk(cfg, code))
        self.code = code

    async def _order(self, order_id: int) -> dict[str, Any] | None:
        order = await self.repo.partner_order(order_id)
        return order if order and order["code"] == self.code else None

    async def _pay_order(self, order_id: int, ref: str, earliest: date) -> dict[str, Any] | None:
        return await self.repo._partner_pay(order_id, ref, earliest)

    async def _refund_order(self, order_id: int) -> dict[str, Any] | None:
        return await self.repo._partner_refund(order_id)
