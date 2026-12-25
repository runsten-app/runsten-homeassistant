"""The client of Runsten's API.

The hosted offer (my.runsten.app) serves the integration under its own prefix: the
account's offer, the vehicles, and every vehicle's state in one request. Any other
instance is read through the core's JSON API, /api/v1, the same documents vehicle by
vehicle. Both take a personal access token (rst_…) as a bearer token; the hosted offer
also takes the access token of a sign-in with Runsten (OAuth), which the client asks
for before each request, renewed when it expires.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
import re
import ssl
from typing import Any

import aiohttp
from homeassistant.util import dt as dt_util

HOSTED_PREFIX = "/api/cloud/homeassistant/"
CORE_PREFIX = "/api/v1/"

TOKEN_PREFIX = "rst_"

TIMEOUT = aiohttp.ClientTimeout(total=30)

# A source of access tokens: a sign-in's, valid when returned. It raises RunstenError
# when it cannot get one.
type TokenSource = Callable[[], Awaitable[str]]


class RunstenError(Exception):
    """Runsten did not answer as expected."""


class RunstenInvalidSessionError(RunstenError):
    """Validation failed for this report, independently of other sessions."""


class RunstenPeriodsUnsupportedError(RunstenInvalidSessionError):
    """The server explicitly rejected the optional periods field as unknown."""


class RunstenConnectionError(RunstenError):
    """Runsten could not be reached, or failed."""


class RunstenCertificateError(RunstenConnectionError):
    """The server certificate failed verification."""


def private_context(pem: str) -> ssl.SSLContext:
    """Trust one public CA certificate only for this client."""
    if not re.fullmatch(
        r"-----BEGIN CERTIFICATE-----[a-zA-Z0-9+/=\s]+-----END CERTIFICATE-----", pem
    ):
        raise ValueError("Expected one PEM certificate")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=pem)
    if not context.cert_store_stats()["x509_ca"]:
        raise ValueError("Expected a CA certificate")
    return context


class RunstenAuthError(RunstenError):
    """Runsten refused the token, or its renewal: invalid, expired or revoked."""


class RunstenNotFoundError(RunstenError):
    """No such route or vehicle."""


class RunstenRateLimitedError(RunstenError):
    """Too many requests with the token."""

    def __init__(self, retry_after: float | None) -> None:
        """Keep how long to wait, in seconds, when Runsten tells it."""
        super().__init__("rate limited")
        self.retry_after = retry_after


@dataclass(frozen=True)
class Account:
    """The hosted account's offer."""

    account_id: str | None  # tells one account from another
    plan: str  # free or plus
    plus_until: datetime | None
    read_every_s: int  # how often its values change at best
    offer_url: str

    @property
    def free(self) -> bool:
        """Whether the account is on Free."""
        return self.plan == "free"


class RunstenClient:
    """Reads one account of one instance."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        url: str,
        token: str | TokenSource,
        *,
        hosted: bool,
        context: ssl.SSLContext | None = None,
    ) -> None:
        """Read the instance at url with the token, through the hosted API or the core's."""
        self._session = session
        self._context = context
        self._url = url.rstrip("/")
        self._token = token
        self.hosted = hosted

    async def account(self) -> Account | None:
        """Return the account's offer; None on an instance other than the hosted offer."""
        if not self.hosted:
            return None
        data = await self._get(HOSTED_PREFIX + "account")
        until = data.get("plus_until")
        return Account(
            account_id=data.get("account_id"),
            plan=data["plan"],
            plus_until=dt_util.parse_datetime(until) if until else None,
            read_every_s=int(data["read_every_s"]),
            offer_url=data["offer_url"],
        )

    async def vehicles(self) -> list[dict[str, Any]]:
        """Return the account's vehicles (the core's Vehicle)."""
        data = await self._get(self._prefix + "vehicles")
        return data["items"]

    async def states(self) -> list[dict[str, Any]]:
        """Return every vehicle's current state (the core's State).

        One request on the hosted offer; on another instance, the vehicles then each
        one's state. A vehicle deleted meanwhile is left out.
        """
        if self.hosted:
            data = await self._get(HOSTED_PREFIX + "states")
            return data["items"]
        vehicles = await self.vehicles()

        async def state(vehicle_id: str) -> dict[str, Any] | None:
            try:
                return await self._get(f"{CORE_PREFIX}vehicles/{vehicle_id}/state")
            except RunstenNotFoundError:
                return None

        states = await asyncio.gather(*(state(v["id"]) for v in vehicles))
        return [s for s in states if s is not None]

    async def health(self, vehicle_id: str) -> dict[str, Any] | None:
        """Return the vehicle's health (the core's Health).

        None when Runsten does not serve it: a vehicle deleted meanwhile, or an
        instance older than the route.
        """
        try:
            return await self._get(f"{self._prefix}vehicles/{vehicle_id}/health")
        except RunstenNotFoundError:
            return None

    @property
    def _prefix(self) -> str:
        return HOSTED_PREFIX if self.hosted else CORE_PREFIX

    async def _get(self, path: str) -> Any:
        return await self._request(path)

    async def pair_installation(self, instance: str, place: str, secret: str) -> None:
        """Redeem a setup secret without putting it in the request URL."""
        source = "" if self.hosted else "ha/"
        await self._request(
            f"{self._prefix}charger-installations/{source}{instance}",
            {"place": place, "secret": secret},
        )

    async def put_power(
        self, instance: str, reading: dict[str, Any], *, can_send: Callable[[], bool]
    ) -> None:
        """Publish only a current reading, without any retry queue."""
        source = "" if self.hosted else "ha/"
        await self._request(
            f"{self._prefix}charger-installations/{source}{instance}/power",
            reading,
            can_send=can_send,
        )

    async def put_session(
        self,
        instance: str,
        key: str,
        reading: dict[str, Any],
        *,
        can_send: Callable[[], bool] | None = None,
    ) -> None:
        """Replace one completed session at a stable, installation-local key."""
        source = "" if self.hosted else "ha/"
        await self._request(
            f"{self._prefix}charging-measurements/{source}{instance}/{key}",
            reading,
            session_report=True,
            can_send=can_send,
        )

    async def _request(
        self,
        path: str,
        reading: dict[str, Any] | None = None,
        *,
        session_report: bool = False,
        can_send: Callable[[], bool] | None = None,
    ) -> Any:
        if reading is not None and not self._url.startswith("https://"):
            raise RunstenConnectionError("Charger sharing requires HTTPS")
        token = self._token if isinstance(self._token, str) else await self._token()
        # Token renewal can outlive an options change or an entry unload.
        if can_send is not None and not can_send():
            return
        try:
            async with self._session.request(
                "GET" if reading is None else "PUT",
                self._url + path,
                json=reading,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                },
                timeout=TIMEOUT,
                ssl=self._context or True,
                allow_redirects=False,
            ) as resp:
                if resp.status == 401 or (reading is not None and resp.status == 403):
                    raise RunstenAuthError
                if session_report and resp.status == 422:
                    raise RunstenInvalidSessionError
                if session_report and resp.status == 400:
                    error = await _error_detail(resp)
                    if error.get("code") == "invalid_body":
                        # Only downgrade on the old schema's exact rejection.
                        if (
                            reading
                            and "periods" in reading
                            and error.get("message")
                            == "validation failed: body.periods: unexpected property"
                        ):
                            raise RunstenPeriodsUnsupportedError
                        raise RunstenInvalidSessionError
                if resp.status == 404:
                    # An older server or proxy can return a generic 404. Only
                    # explicit refusal can discard a code or pause uploads.
                    if (
                        reading is not None
                        and (await _error_detail(resp)).get("code")
                        != "charger_rejected"
                    ):
                        raise RunstenConnectionError("Charger endpoint unavailable")
                    raise RunstenNotFoundError(path)
                if resp.status == 429:
                    raise RunstenRateLimitedError(_retry_after(resp))
                if reading is not None and resp.status == 204:
                    return None
                if resp.status != 200 or reading is not None:
                    raise RunstenConnectionError(f"HTTP {resp.status} on {path}")
                try:
                    return await resp.json()
                except (aiohttp.ContentTypeError, ValueError) as err:
                    raise RunstenConnectionError(f"not JSON on {path}") from err
        except aiohttp.ClientConnectorCertificateError as err:
            raise RunstenCertificateError("Certificate verification failed") from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise RunstenConnectionError(str(err) or type(err).__name__) from err


async def _error_detail(resp: aiohttp.ClientResponse) -> dict[str, Any]:
    try:
        problem = await resp.json()
    except (aiohttp.ContentTypeError, ValueError):
        return {}
    error = problem.get("error") if isinstance(problem, dict) else None
    return error if isinstance(error, dict) else {}


def _retry_after(resp: aiohttp.ClientResponse) -> float | None:
    try:
        return float(resp.headers["Retry-After"])
    except (KeyError, ValueError):
        return None


async def async_detect(
    session: aiohttp.ClientSession,
    url: str,
    token: str,
    context: ssl.SSLContext | None = None,
) -> RunstenClient:
    """Return a client of the instance at url, after reading it with the token.

    The hosted offer answers its own prefix; an instance that does not know it (404) is
    read through the core's API. Raises RunstenAuthError when the token is refused,
    RunstenConnectionError when neither answers.
    """
    hosted = RunstenClient(session, url, token, hosted=True, context=context)
    try:
        await hosted.account()
    except RunstenNotFoundError:
        pass
    else:
        return hosted
    core = RunstenClient(session, url, token, hosted=False, context=context)
    try:
        await core.vehicles()
    except RunstenNotFoundError as err:
        raise RunstenConnectionError("not a Runsten instance") from err
    return core
