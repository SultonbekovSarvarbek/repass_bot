"""Payme's Subscribe API for «Питание»'s auto-renewal: a card saved at Payme, charged by the server.

The card's number never comes here: the Mini App sends it straight to Payme (``cards.create``,
``cards.get_verify_code``, ``cards.verify``, with the cash desk's id only) and gives the server Payme's token.
The server checks the token (``cards.check``), keeps it with the masked number, and charges it: a receipt for
the order (``receipts.create``, the account field as the desk's Merchant API names it, so its checks see the
same order) paid with the token (``receipts.pay``). A receipt in state 4 is paid. Docs:
https://developer.help.paycom.uz/protokol-subscribe-api and its «Методы Subscribe API».
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

import aiohttp

from .payme import SUBUNITS, Desk

log = logging.getLogger(__name__)

API = "https://checkout.paycom.uz/api"
API_TEST = "https://checkout.test.paycom.uz/api"
PAID = 4          # receipt states: 4 paid; 50 cancelled; 0–3, 5, 6, 20, 21, 30 not done (yet)
CANCELLED = 50
WAIT_STATES = (1, 2, 3, 30)  # being processed: asked again a few times before giving up
CHECKS, CHECK_EVERY = 6, 2.0  # seconds


class SubscribeError(Exception):
    """Payme refused, or could not be reached; ``message`` is what the person may read (Payme's own words
    in their language when it gave them)."""

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.message, self.code = message, code


@dataclass(frozen=True)
class Card:
    token: str
    number: str   # masked
    expire: str
    recurrent: bool
    verify: bool


class Subscribe:
    """The calls the server makes. ``post`` may be replaced in tests (it gets the method and params, returns
    the ``result`` or raises SubscribeError)."""

    def __init__(self, desk: Desk, lang: str = "ru"):
        self.desk, self.lang = desk, lang
        self.url = API_TEST if desk.test else API

    async def post(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        headers = {"X-Auth": f"{self.desk.merchant_id}:{self.desk.key}", "Content-Type": "application/json"}
        body = {"id": 1, "method": method, "params": params}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40)) as session:
                async with session.post(self.url, json=body, headers=headers) as resp:
                    data = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            log.warning("payme subscribe %s: %s", method, e)
            raise SubscribeError("Payme is not reachable") from e
        if data.get("error"):
            err = data["error"]
            text = err.get("message")
            if isinstance(text, dict):
                text = text.get(self.lang) or text.get("ru") or next(iter(text.values()), "")
            log.info("payme subscribe %s refused: %s", method, err)
            raise SubscribeError(str(text or "Payme error"), err.get("code"))
        return data.get("result") or {}

    async def check_card(self, token: str) -> Card:
        card = (await self.post("cards.check", {"token": token})).get("card") or {}
        return Card(token=card.get("token") or token, number=str(card.get("number") or ""),
                    expire=str(card.get("expire") or ""), recurrent=bool(card.get("recurrent")),
                    verify=bool(card.get("verify")))

    async def remove_card(self, token: str) -> None:
        try:
            await self.post("cards.remove", {"token": token})
        except SubscribeError:
            log.warning("payme subscribe: the card token could not be removed")

    def _detail(self, title: str, amount: int) -> dict[str, Any] | None:
        if not self.desk.ikpu:
            return None
        return {"receipt_type": 0, "items": [{"title": title, "price": amount * SUBUNITS, "count": 1,
                                              "code": self.desk.ikpu, "package_code": self.desk.package_code,
                                              "vat_percent": self.desk.vat_percent}]}

    async def charge(self, order_id: int, amount: int, title: str, token: str) -> str:
        """Charges ``amount`` сум for the order from the saved card; returns the receipt's id once it is paid.
        Raises SubscribeError when it is not (the receipt then cancelled, so nothing is taken later)."""
        params: dict[str, Any] = {"amount": amount * SUBUNITS, "account": {self.desk.account: str(order_id)},
                                  "description": title}
        detail = self._detail(title, amount)
        if detail:
            params["detail"] = detail
        receipt = (await self.post("receipts.create", params)).get("receipt") or {}
        rid = receipt.get("_id")
        if not rid:
            raise SubscribeError("Payme did not make a receipt")
        try:
            state = ((await self.post("receipts.pay", {"id": rid, "token": token})).get("receipt") or {}).get("state")
        except SubscribeError:
            await self._cancel(rid)
            raise
        for _ in range(CHECKS):
            if state not in WAIT_STATES:
                break
            await asyncio.sleep(CHECK_EVERY)
            state = (await self.post("receipts.check", {"id": rid})).get("state")
        if state == PAID:
            return rid
        await self._cancel(rid)
        raise SubscribeError(f"receipt {rid} not paid (state {state})")

    async def _cancel(self, rid: str) -> None:
        try:
            await self.post("receipts.cancel", {"id": rid})
        except SubscribeError:
            log.warning("payme subscribe: receipt %s could not be cancelled", rid)


def client(cfg, lang: str = "ru") -> Subscribe:
    """«Питание»'s desk through the Subscribe API (tests replace this)."""
    from .payme import nutrition_desk
    return Subscribe(nutrition_desk(cfg), lang)
