"""Async client for Chengdu Gas's mobile web API."""

import asyncio
import json
import logging
import secrets
import string
from base64 import b64decode, b64encode
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from math import isfinite
from zoneinfo import ZoneInfo

from aiohttp import ClientError, ClientSession, ClientTimeout
from cryptography.hazmat.primitives import padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as rsa_padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

ORIGIN = "https://m.cdgas.com"
WEB_ENTRY_URL = f"{ORIGIN}/page/index.html?state=1"
# The mobile portal rejects desktop and default HTTP clients for some regions.
MOBILE_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.5 Mobile/15E148 Safari/604.1"
)
TIMEOUT = ClientTimeout(total=25)
BILL_PAGE_SIZE = 10
HISTORY_PAGE_SIZE = 50
TIER_NAMES = {"一阶梯": 1, "二阶梯": 2, "三阶梯": 3}
_LOGGER = logging.getLogger(__name__)
_CHENGDU_TIME_ZONE = ZoneInfo("Asia/Shanghai")


class CdgasError(Exception):
    """The API returned an error or an unexpected response."""


class InvalidAuth(CdgasError):
    """Chengdu Gas rejected the supplied login credentials."""


class SessionExpired(CdgasError):
    """The session needs a new handshake and login."""


class NoCard(CdgasError):
    """The login has no default gas card."""


class CardChanged(CdgasError):
    """The current default card is different from the configured card."""


@dataclass(frozen=True)
class Bill:
    """One statement row with only meter and billing information."""

    month: str
    usage_m3: float | None
    charge_cny: float | None
    arrears_cny: float | None
    settlement: str | None


@dataclass(frozen=True)
class BillPage:
    """One page of bill history."""

    page: int
    total_pages: int
    total_rows: int
    bills: tuple[Bill, ...]


@dataclass(frozen=True)
class Tier:
    """One tier of the current tariff."""

    remaining_m3: float | None
    price_cny_per_m3: float | None
    total_m3: float | None = None
    used_m3: float | None = None


@dataclass(frozen=True)
class MeterReading:
    """One cumulative reading from the remote meter."""

    volume_m3: float
    read_at: str


@dataclass(frozen=True)
class Snapshot:
    """Data needed by the integration's entities."""

    card_key: str
    card_suffix: str
    arrears_cny: float | None
    heating: bool | None
    tiers: dict[int, Tier]
    bills: tuple[Bill, ...]
    stale: bool = False
    meter_reading: MeterReading | None = None


def _number(value: object) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise TypeError("Invalid amount")
    result = float(value)
    if not isfinite(result):
        raise ValueError("Invalid amount")
    return result


def _bill(row: dict) -> Bill:
    raw_month = row["ym"]
    if not isinstance(raw_month, str) or len(raw_month) != 6:
        raise ValueError("Invalid bill month")
    month = date(int(raw_month[:4]), int(raw_month[4:]), 1).isoformat()[:7]
    settlement = {"0": "unsettled", "1": "settled", "2": "partial"}.get(
        str(row.get("settleFlag"))
    )
    return Bill(
        month,
        _number(row.get("gasAmount")),
        _number(row.get("payableGasFee")),
        _number(row.get("arreasAll")),
        settlement,
    )


def _encode(value: bytes) -> str:
    return b64encode(value).decode("ascii")


def _generate_key() -> rsa.RSAPrivateKey:
    # The web API expects a fresh 1024-bit client RSA key for each handshake.
    return rsa.generate_private_key(public_exponent=65537, key_size=1024)


class CdgasClient:
    """Reuse an authenticated session and renew it once when it expires."""

    def __init__(self, session: ClientSession, username: str, password: str) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._lock = asyncio.Lock()
        self._private_key: rsa.RSAPrivateKey | None = None
        self._public_key: rsa.RSAPublicKey | None = None
        self._aes_key = b""
        self._secret = ""
        self._token = ""
        self._domain = ""

    async def _login(self) -> None:
        self._token = self._secret = self._domain = ""
        self._public_key = None
        # Open the public portal first, as the web client does before key exchange.
        try:
            async with self._session.get(
                WEB_ENTRY_URL,
                headers={"User-Agent": MOBILE_USER_AGENT},
                timeout=TIMEOUT,
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise CdgasError(
                        f"Chengdu Gas portal returned HTTP {response.status}"
                    )
                await response.read()
        except (ClientError, TimeoutError):
            raise CdgasError("Connection failed at the Chengdu Gas portal") from None
        self._private_key = await asyncio.to_thread(_generate_key)
        self._aes_key = "".join(
            secrets.choice(string.ascii_letters + string.digits) for _ in range(16)
        ).encode("ascii")
        client_public_key = self._private_key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        exchange = await self._request(
            "/sec/serverKey", {"key": _encode(client_public_key), "data": ""}
        )
        try:
            public_key = serialization.load_der_public_key(b64decode(exchange["data"]))
            if not isinstance(public_key, rsa.RSAPublicKey):
                raise TypeError("Expected RSA public key")
            self._public_key = public_key
            self._secret = exchange["key"]
            if not isinstance(self._secret, str) or not self._secret:
                raise ValueError("Missing session secret")
        except (KeyError, TypeError, ValueError):
            raise CdgasError("Invalid key exchange response") from None

        result = await self._request(
            "/login/doLoginByPwd",
            {"mobile": self._username, "password": self._password, "wechatProId": ""},
        )
        if not isinstance(result, dict) or not isinstance(result.get("token"), str):
            raise CdgasError("Invalid login response")
        self._domain = str(result.get("domainId") or "")
        self._token = result["token"]
        if not self._token:
            raise CdgasError("Missing login token")

    async def _request(self, path: str, data: dict | None = None):
        try:
            if data is not None and self._public_key is not None:
                padder = padding.PKCS7(128).padder()
                body = json.dumps(
                    data, ensure_ascii=False, separators=(",", ":")
                ).encode()
                encryptor = Cipher(
                    algorithms.AES(self._aes_key), modes.ECB()
                ).encryptor()
                data = {
                    "data": _encode(
                        encryptor.update(padder.update(body) + padder.finalize())
                        + encryptor.finalize()
                    ),
                    "key": _encode(
                        self._public_key.encrypt(self._aes_key, rsa_padding.PKCS1v15())
                    ),
                }
            headers = {
                "Content-Type": "application/json; charset=utf-8",
                "User-Agent": MOBILE_USER_AGENT,
                "part": "WECHAT",
                "fromDomainId": self._domain,
                "secret": self._secret,
                "token": self._token,
                "busyToken": "",
                "openId": "",
                "formUrl": "",
                "Origin": ORIGIN,
                "Referer": WEB_ENTRY_URL,
            }
            async with self._session.request(
                "GET" if data is None else "POST",
                f"{ORIGIN}/api{path}",
                headers=headers,
                json=data,
                timeout=TIMEOUT,
                allow_redirects=False,
            ) as response:
                if response.status == 401 and self._token:
                    raise SessionExpired(f"Session expired at {path}")
                if response.status != 200:
                    raise CdgasError(f"{path} returned HTTP {response.status}")
                envelope = await response.json(content_type=None)
            if (
                envelope.get("key")
                and self._private_key is not None
                and self._public_key
            ):
                key = self._private_key.decrypt(
                    b64decode(envelope["key"]), rsa_padding.PKCS1v15()
                )
                decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
                plain = (
                    decryptor.update(b64decode(envelope["data"])) + decryptor.finalize()
                )
                unpadder = padding.PKCS7(128).unpadder()
                envelope = json.loads(unpadder.update(plain) + unpadder.finalize())
            code = str(envelope.get("code", ""))
        except (ClientError, TimeoutError):
            raise CdgasError(f"Connection failed at {path}") from None
        except (AttributeError, KeyError, TypeError, ValueError):
            raise CdgasError(f"Invalid response at {path}") from None

        if envelope.get("success") is True:
            return envelope.get("obj")
        if self._token and (
            code in {"110", "120", "401"}
            or (path == "/my/getUserInfo" and code == "999")
        ):
            # The profile endpoint sometimes rejects a reused session with 999.
            raise SessionExpired(f"{path} rejected the session (code {code})")
        if path == "/login/doLoginByPwd" and any(
            reason in str(envelope.get("msg", ""))
            for reason in (
                "密码错误",
                "密码不正确",
                "密码有误",
                "账号不存在",
                "用户不存在",
                "未注册",
            )
        ):
            raise InvalidAuth("Chengdu Gas rejected the username or password")
        if not (code.isascii() and code.isdigit() and len(code) <= 6):
            code = "unknown"
        raise CdgasError(f"{path} rejected the request (code {code})")

    async def _default_card(self, expected: str | None) -> tuple[str, str]:
        profile = await self._request("/my/getUserInfo")
        if not isinstance(profile, dict):
            raise CdgasError("Invalid profile response")
        card = profile.get("defaultCasCode")
        number = card.get("consNo") if isinstance(card, dict) else None
        if not isinstance(number, str) or not number.strip():
            raise NoCard("No default gas card found")
        key = sha256(number.encode()).hexdigest()
        if expected is not None and expected != key:
            raise CardChanged("The default gas card has changed")
        return number, key

    async def _bill_response(self, number: str, page: int, page_size: int):
        return await self._request(
            "/micro/bill/feeRecord",
            {
                "consNo": number,
                "pageNo": page,
                "pageSize": page_size,
                "settleFlag": "",
                "beginTime": "",
                "endTime": "",
                "feeType": 0,
            },
        )

    async def _bill_page(self, number: str, page: int) -> BillPage:
        result = await self._bill_response(number, page, BILL_PAGE_SIZE)
        try:
            return BillPage(
                page,
                int(result["pageCount"]),
                int(result["totalCount"]),
                tuple(_bill(row) for row in result["result"]),
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            raise CdgasError("Invalid bill history response") from None

    async def _all_bills(self, number: str) -> tuple[Bill, ...]:
        """Read every page and reject an incomplete or shifting result."""
        first = await self._bill_response(number, 1, HISTORY_PAGE_SIZE)
        try:
            page_count = int(first["pageCount"])
            row_count = int(first["totalCount"])
            if row_count == 0 and not first["result"]:
                return ()
            if page_count < 1 or row_count < 1:
                raise ValueError("Invalid history size")
            indexed = {}
            for page in range(1, page_count + 1):
                result = (
                    first
                    if page == 1
                    else await self._bill_response(number, page, HISTORY_PAGE_SIZE)
                )
                if (
                    int(result["currentPage"]) != page
                    or int(result["totalCount"]) != row_count
                ):
                    raise ValueError("History changed during pagination")
                for row in result["result"]:
                    if not row["id"] or row["id"] in indexed:
                        raise ValueError("Missing or repeated bill ID")
                    indexed[row["id"]] = _bill(row)
            if len(indexed) != row_count:
                raise ValueError("Incomplete history")
            return tuple(
                sorted(indexed.values(), key=lambda bill: bill.month, reverse=True)
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            raise CdgasError("Incomplete or invalid bill history") from None

    async def _snapshot(self, number: str, key: str) -> Snapshot:
        summary = await self._request("/micro/bill/arrearage", {"consNo": number})
        steps = await self._request("/micro/bill/stepFeeInfo", {})
        bills = await self._all_bills(number)
        meter_reading = await self._meter_reading(number)
        try:
            tiers = {
                level: Tier(
                    remaining_m3=_number(step.get("stepLevRemain"))
                    if level < 3
                    else None,
                    price_cny_per_m3=_number(step.get("stepPrice")),
                    total_m3=_number(step.get("stepLev")) if level < 3 else None,
                    used_m3=_number(step.get("stepLevSum")) if level < 3 else None,
                )
                for step in steps or []
                if (level := TIER_NAMES.get(step.get("stepNum"))) is not None
            }
            heating = summary.get("heating")
            return Snapshot(
                key,
                number[-4:],
                _number(summary["amt"]),
                heating if isinstance(heating, bool) else None,
                tiers,
                bills,
                meter_reading=meter_reading,
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            raise CdgasError("Invalid gas bill summary") from None

    async def _meter_reading(self, number: str) -> MeterReading | None:
        """Read the optional remote meter without making billing depend on it."""
        try:
            result = await self._request("/readMeter/flowData", {"consNo": number})
            if not isinstance(result, dict):
                return None
            volume = _number(result.get("readNum"))
            raw_time = result.get("readTime")
            if volume is None or volume < 0 or not isinstance(raw_time, str):
                return None
            read_at = datetime.strptime(raw_time, "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=_CHENGDU_TIME_ZONE
            )
            return MeterReading(volume, read_at.isoformat())
        except (CdgasError, TypeError, ValueError) as err:
            _LOGGER.debug(
                "Remote gas meter reading unavailable (%s)", type(err).__name__
            )
            return None

    async def _authenticated(self, operation, expected: str | None):
        async with self._lock:
            if not self._token:
                await self._login()
            try:
                return await operation(*(await self._default_card(expected)))
            except SessionExpired:
                await self._login()
                return await operation(*(await self._default_card(expected)))

    async def snapshot(self, expected: str | None = None) -> Snapshot:
        """Fetch the current default card and complete available bill history."""
        return await self._authenticated(self._snapshot, expected)

    async def bill_page(self, expected: str, page: int) -> BillPage:
        """Fetch one history page for the configured default card."""

        async def fetch(number: str, _key: str) -> BillPage:
            return await self._bill_page(number, page)

        return await self._authenticated(fetch, expected)
