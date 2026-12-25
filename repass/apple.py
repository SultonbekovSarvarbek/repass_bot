"""Apple's side of the iPhone app: «Sign in with Apple» (the identity token is checked here) and push notifications.

The key (.p8) is made once at developer.apple.com → Keys, with «Apple Push Notifications service» and «Sign in with
Apple» turned on; .env says where it lies. Without it there are no pushes, everything else works. The two libraries are
imported only here and may be missing: then the bot runs as before, the app signs in through Telegram only.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from .config import Config

try:
    import httpx
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
except ImportError:  # pragma: no cover — requirements.txt not installed yet
    httpx = None

log = logging.getLogger(__name__)

ISSUER = "https://appleid.apple.com"
PUSH_HOSTS = {False: "https://api.push.apple.com", True: "https://api.sandbox.push.apple.com"}
TIMEOUT = 6.0  # seconds: a push never holds an answer for long
KEYS_TTL, KEYS_RETRY = 24 * 3600, 60
JWT_TTL = 50 * 60  # Apple takes a push token for an hour and asks not to make a new one for every message


@dataclass(frozen=True)
class Push:
    title: str
    body: str
    link: str = ""  # what the app opens: offer:12 | deal:3 | listing:7 | my


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Apple:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.available = httpx is not None
        self._client: Any = None
        self._keys: dict[str, Any] = {}
        self._keys_at = 0.0
        self._jwt: tuple[float, str] | None = None
        self._key: Any = None
        if self.available and cfg.apple_key_file and cfg.apple_key_id and cfg.apple_team_id:
            try:
                with open(cfg.apple_key_file, "rb") as f:
                    self._key = serialization.load_pem_private_key(f.read(), None)
            except (OSError, ValueError, TypeError) as e:
                log.error("APPLE_KEY_FILE cannot be read, pushes are off: %s", type(e).__name__)

    @property
    def push_on(self) -> bool:
        return self._key is not None

    def _http(self) -> Any:
        if self._client is None:
            self._client = httpx.AsyncClient(http2=True, timeout=TIMEOUT)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------------ sign in
    async def _fetch_keys(self) -> list[dict[str, str]]:
        res = await self._http().get(f"{ISSUER}/auth/keys")
        res.raise_for_status()
        return res.json()["keys"]

    async def _public_key(self, kid: str) -> Any:
        age = time.time() - self._keys_at
        if age > KEYS_TTL or (kid not in self._keys and age > KEYS_RETRY):
            self._keys = {k["kid"]: rsa.RSAPublicNumbers(int.from_bytes(_unb64(k["e"]), "big"),
                                                         int.from_bytes(_unb64(k["n"]), "big")).public_key()
                          for k in await self._fetch_keys() if k.get("kty") == "RSA"}
            self._keys_at = time.time()
        return self._keys.get(kid)

    async def identity(self, token: str, nonce: str) -> str | None:
        """The person's stable id at Apple, or None: the token must be signed by Apple, for this app, not expired,
        and made for this very sign-in (``nonce``: the app sent Apple its SHA-256)."""
        try:
            head, payload, sig = token.split(".")
            header, claims = json.loads(_unb64(head)), json.loads(_unb64(payload))
            if header["alg"] != "RS256":
                return None
            key = await self._public_key(str(header["kid"]))
            if key is None:
                return None
            key.verify(_unb64(sig), f"{head}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256())
            ok = (claims["iss"] == ISSUER and claims["aud"] == self.cfg.apple_bundle_id and claims["exp"] > time.time()
                  and nonce and claims.get("nonce") == hashlib.sha256(nonce.encode()).hexdigest())
            return str(claims["sub"]) if ok and claims["sub"] else None
        except (InvalidSignature, ValueError, KeyError, TypeError, AttributeError):
            return None

    def _es256(self, claims: dict[str, Any]) -> str:
        head = _b64(json.dumps({"alg": "ES256", "kid": self.cfg.apple_key_id}).encode())
        body = f"{head}.{_b64(json.dumps(claims).encode())}"
        r, s = decode_dss_signature(self._key.sign(body.encode(), ec.ECDSA(hashes.SHA256())))
        return f"{body}.{_b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"

    def _client_secret(self) -> str:
        now = int(time.time())
        return self._es256({"iss": self.cfg.apple_team_id, "iat": now, "exp": now + 600, "aud": ISSUER,
                            "sub": self.cfg.apple_bundle_id})

    async def _auth_call(self, path: str, **data: str) -> dict[str, Any] | None:
        if not self._key:
            return None
        try:
            res = await self._http().post(f"{ISSUER}/auth/{path}", data={
                "client_id": self.cfg.apple_bundle_id, "client_secret": self._client_secret(), **data})
            if res.status_code != 200:
                log.warning("Apple /auth/%s answered %s", path, res.status_code)
                return None
            return res.json() if res.content else {}
        except (httpx.HTTPError, ValueError) as e:
            log.warning("Apple /auth/%s failed: %s", path, type(e).__name__)
            return None

    async def refresh_token(self, code: str) -> str | None:
        """Kept only to tell Apple when the account is deleted, which the App Store asks for."""
        answer = await self._auth_call("token", code=code, grant_type="authorization_code")
        return (answer or {}).get("refresh_token")

    async def revoke(self, refresh_token: str) -> None:
        await self._auth_call("revoke", token=refresh_token, token_type_hint="refresh_token")

    # ------------------------------------------------------------------ pushes
    async def push(self, device: str, sandbox: bool, push: Push, badge: int = 0) -> str:
        """ok | gone (the app was deleted: forget the device) | failed."""
        if not self._key:
            return "failed"
        now = time.time()
        if self._jwt is None or now - self._jwt[0] > JWT_TTL:
            self._jwt = (now, self._es256({"iss": self.cfg.apple_team_id, "iat": int(now)}))
        try:
            res = await self._http().post(
                f"{PUSH_HOSTS[sandbox]}/3/device/{device}",
                headers={"authorization": f"bearer {self._jwt[1]}", "apns-topic": self.cfg.apple_bundle_id,
                         "apns-push-type": "alert", "apns-priority": "10"},
                json={"aps": {"alert": {"title": push.title, "body": push.body}, "sound": "default", "badge": badge},
                      "link": push.link})
        except httpx.HTTPError as e:
            log.warning("push failed: %s", type(e).__name__)
            return "failed"
        if res.status_code == 200:
            return "ok"
        try:
            reason = res.json().get("reason", "")
        except ValueError:
            reason = ""
        log.warning("push refused: %s %s", res.status_code, reason)
        return "gone" if res.status_code == 410 or reason in ("BadDeviceToken", "Unregistered") else "failed"
