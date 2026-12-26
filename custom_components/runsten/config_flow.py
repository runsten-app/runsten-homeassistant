"""The configuration flow: sign in with Runsten, or a personal access token.

Signing in with Runsten, the default, connects my.runsten.app through Home Assistant's
OAuth 2 flow (oauth.RunstenImplementation): the entry holds its tokens, renewed as they
expire, and is the account's, whose ID is its unique ID. The token, beside it, connects
my.runsten.app or, under the advanced settings, a self-hosted instance. Reauthentication
asks again for the entry's own credential.
"""

from __future__ import annotations

from collections.abc import Mapping
import logging
import ssl
from typing import Any
from uuid import UUID

from yarl import URL

try:  # Home Assistant 2026.10 replaced voluptuous with probatio, its drop-in.
    import probatio as vol
except ImportError:  # pragma: no cover
    import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_TOKEN, CONF_URL
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    TOKEN_PREFIX,
    RunstenAuthError,
    RunstenCertificateError,
    RunstenClient,
    RunstenError,
    async_detect,
    private_context,
)
from .charging import session_options
from .const import (
    CONF_CA_CERT,
    CONF_HOSTED,
    CONF_TRACK_LOCATION,
    DEFAULT_TRACK_LOCATION,
    DEFAULT_URL,
    DOMAIN,
    SECTION_ADVANCED,
)
from .coordinator import RunstenConfigEntry
from .oauth import RunstenImplementation

TOKEN_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

CA_SELECTOR = TextSelector(TextSelectorConfig(multiline=True))

TOKEN_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_TOKEN): TOKEN_SELECTOR,
        vol.Required(SECTION_ADVANCED): section(
            vol.Schema(
                {
                    vol.Required(CONF_URL, default=DEFAULT_URL): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.URL)
                    ),
                    vol.Optional(CONF_CA_CERT): CA_SELECTOR,
                }
            ),
            {"collapsed": True},
        ),
    }
)


def _allows_ca(url: str) -> bool:
    """Only custom HTTPS endpoints can opt into private trust."""
    parsed = URL(url)
    return parsed.scheme == "https" and parsed.host != URL(DEFAULT_URL).host


def normalize_url(url: str) -> str | None:
    """Return the instance's URL, https unless told, without a trailing slash; None when invalid."""
    url = url.strip()
    if "://" not in url:
        url = "https://" + url
    try:
        parsed = URL(url)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.host:
        return None
    return str(parsed.with_query(None).with_fragment(None)).rstrip("/")


class RunstenConfigFlow(
    config_entry_oauth2_flow.AbstractOAuth2FlowHandler, domain=DOMAIN
):
    """Connect an account of Runsten."""

    DOMAIN = DOMAIN
    VERSION = 1

    @property
    def logger(self) -> logging.Logger:
        """Log the OAuth 2 flow's steps."""
        return logging.getLogger(__name__)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer to sign in with Runsten, or to paste an access token."""
        return self.async_show_menu(step_id="user", menu_options=["oauth", "token"])

    async def async_step_oauth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Sign in with Runsten, in the browser, back through My Home Assistant."""
        # A new implementation, its PKCE verifier with it, for each sign-in; the one in
        # use renews the entries' tokens, which need no verifier.
        config_entry_oauth2_flow.async_register_implementation(
            self.hass,
            DOMAIN,
            RunstenImplementation(
                self.hass,
                measurements=self.source == SOURCE_REAUTH
                and bool(
                    self._get_reauth_entry().options.get("share_sessions")
                    or self._get_reauth_entry().options.get("share_power")
                ),
            ),
        )
        return await self.async_step_pick_implementation({"implementation": DOMAIN})

    async def async_oauth_create_entry(self, data: dict[str, Any]) -> ConfigFlowResult:
        """Read the account the sign-in gave, then make or renew its entry."""
        client = RunstenClient(
            async_get_clientsession(self.hass),
            DEFAULT_URL,
            data["token"]["access_token"],
            hosted=True,
        )
        try:
            account = await client.account()
        except RunstenError:
            return self.async_abort(reason="cannot_connect")
        if account is None or not account.account_id:
            return self.async_abort(reason="cannot_connect")
        await self.async_set_unique_id(account.account_id)
        data = {**data, CONF_URL: DEFAULT_URL, CONF_HOSTED: True}
        if self.source == SOURCE_REAUTH:
            self._abort_if_unique_id_mismatch(reason="wrong_account")
            if (
                self._get_reauth_entry().options.get("share_sessions")
                or self._get_reauth_entry().options.get("share_power")
            ) and "measurements:write" not in data["token"].get("scope", "").split():
                return self.async_abort(reason="missing_write")
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(), data=data
            )
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=URL(DEFAULT_URL).host, data=data)

    async def async_step_token(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the token, and under the advanced settings the instance's URL."""
        errors: dict[str, str] = {}
        if user_input is not None:
            token = user_input[CONF_TOKEN].strip()
            url = normalize_url(user_input[SECTION_ADVANCED][CONF_URL])
            pem = user_input[SECTION_ADVANCED].get(CONF_CA_CERT, "").strip()
            if url is None:
                errors["base"] = "invalid_url"
            elif pem and not _allows_ca(url):
                errors["base"] = "ca_requires_self_hosted"
            else:
                self._async_abort_entries_match({CONF_URL: url, CONF_TOKEN: token})
                client = await self._async_check(url, token, errors, pem)
                if client is not None:
                    return self.async_create_entry(
                        title=URL(url).host or url,
                        data={
                            CONF_URL: url,
                            **({CONF_CA_CERT: pem} if pem else {}),
                            CONF_TOKEN: token,
                            CONF_HOSTED: client.hosted,
                        },
                    )
        return self.async_show_form(
            step_id="token",
            data_schema=self.add_suggested_values_to_schema(TOKEN_SCHEMA, user_input),
            errors=errors,
            description_placeholders={"default_url": DEFAULT_URL},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Rotate the CA without changing the entry that owns queued sessions."""
        entry = self._get_reconfigure_entry()
        url = entry.data[CONF_URL]
        if entry.data[CONF_HOSTED] or not _allows_ca(url):
            return self.async_abort(reason="ca_requires_self_hosted")
        errors: dict[str, str] = {}
        if user_input is not None:
            pem = user_input.get(CONF_CA_CERT, "").strip()
            client = await self._async_check(url, entry.data[CONF_TOKEN], errors, pem)
            if errors.get("base") == "invalid_auth":
                # TLS succeeded but the saved token was refused. Keep the candidate
                # CA in this flow until both credentials have been validated.
                self._candidate_ca = pem
                return await self.async_step_reauth_confirm()
            if client is not None:
                if client.hosted:
                    return self.async_abort(reason="ca_requires_self_hosted")
                data = dict(entry.data)
                if pem:
                    data[CONF_CA_CERT] = pem
                else:
                    data.pop(CONF_CA_CERT, None)
                return self.async_update_reload_and_abort(entry, data=data)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Optional(CONF_CA_CERT): CA_SELECTOR}),
                entry.data if user_input is None else user_input,
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Runsten refused the entry's credential: ask for another of the same kind."""
        if "auth_implementation" in entry_data:
            return await self.async_step_reauth_oauth()
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_oauth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Tell why, then sign in with Runsten again, with the same account."""
        if user_input is None:
            return self.async_show_form(
                step_id="reauth_charging"
                if (
                    self._get_reauth_entry().options.get("share_sessions")
                    or self._get_reauth_entry().options.get("share_power")
                )
                else "reauth_oauth"
            )
        return await self.async_step_oauth()

    async def async_step_reauth_charging(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask the current account to consent to completed sessions."""
        return await self.async_step_oauth()

    _candidate_ca: str | None = None

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new token of the same instance."""
        entry = (
            self._get_reconfigure_entry()
            if self.source == SOURCE_RECONFIGURE
            else self._get_reauth_entry()
        )
        url = entry.data[CONF_URL]
        allow_ca = not entry.data[CONF_HOSTED] and _allows_ca(url)
        fields = {vol.Required(CONF_TOKEN): TOKEN_SELECTOR}
        if allow_ca:
            fields[vol.Optional(CONF_CA_CERT)] = CA_SELECTOR
        pem = (
            self._candidate_ca
            if self._candidate_ca is not None
            else entry.data.get(CONF_CA_CERT, "")
        )
        errors: dict[str, str] = {}
        if user_input is not None:
            token = user_input[CONF_TOKEN].strip()
            if allow_ca:
                pem = user_input.get(CONF_CA_CERT, "").strip()
            client = await self._async_check(url, token, errors, pem)
            if client is not None:
                data = {**entry.data, CONF_TOKEN: token, CONF_HOSTED: client.hosted}
                if pem:
                    data[CONF_CA_CERT] = pem
                else:
                    data.pop(CONF_CA_CERT, None)
                # A replacement personal token can belong to another account.
                # Require fresh consent before sending anything to that account.
                return self.async_update_reload_and_abort(
                    entry,
                    options={
                        CONF_TRACK_LOCATION: entry.options.get(
                            CONF_TRACK_LOCATION, DEFAULT_TRACK_LOCATION
                        )
                    },
                    data=data,
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(fields), {CONF_CA_CERT: pem}
            ),
            errors=errors,
            description_placeholders={"url": entry.data[CONF_URL]},
        )

    async def _async_check(
        self, url: str, token: str, errors: dict[str, str], pem: str | None
    ) -> RunstenClient | None:
        """Read the instance with the token; the client, or None with the error set."""
        if not token.startswith(TOKEN_PREFIX):
            errors[CONF_TOKEN] = "invalid_token"
            return None
        try:
            context = (
                await self.hass.async_add_executor_job(private_context, pem)
                if pem
                else None
            )
        except (ValueError, ssl.SSLError):
            errors["base"] = "invalid_ca"
            return None
        try:
            client = await async_detect(
                async_get_clientsession(self.hass), url, token, context
            )
            if pem and client.hosted:
                errors["base"] = "ca_requires_self_hosted"
                return None
            return client
        except RunstenCertificateError as err:
            cause = err.__cause__
            detail = getattr(cause, "certificate_error", None)
            self.logger.debug(
                "TLS verification failed: %s",
                getattr(detail, "verify_message", "unknown reason"),
            )
            errors["base"] = "invalid_certificate"
        except RunstenAuthError:
            errors["base"] = "invalid_auth"
        except RunstenError as err:
            self.logger.debug(
                "Runsten connection failed: %s", type(err.__cause__ or err).__name__
            )
            errors["base"] = "cannot_connect"
        return None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: RunstenConfigEntry) -> OptionsFlow:
        """Return the integration options."""
        return RunstenOptionsFlow()


class RunstenOptionsFlow(OptionsFlowWithReload):
    """Control position tracking and optional charging reports independently."""

    _pairing_retry: tuple[str, str, str] | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Require a dedicated counter, plug signal and destination together."""
        current = self.config_entry.options
        runtime = getattr(self.config_entry, "runtime_data", None)
        labels = runtime.data.labels if runtime and runtime.data else {}
        choices = dict(labels)
        if saved := current.get("power_vehicle"):
            choices.setdefault(saved, self.config_entry.title)
        fields = {
            vol.Required(
                CONF_TRACK_LOCATION,
                default=current.get(CONF_TRACK_LOCATION, DEFAULT_TRACK_LOCATION),
            ): bool,
            vol.Optional("share_sessions"): bool,
            vol.Optional("share_periods"): bool,
            vol.Optional("period_power"): EntitySelector(
                EntitySelectorConfig(domain="sensor", device_class="power")
            ),
            vol.Optional("share_power"): bool,
            vol.Optional("power"): EntitySelector(
                EntitySelectorConfig(domain="sensor", device_class="power")
            ),
            vol.Optional("live_solar"): bool,
            vol.Optional("import_power"): EntitySelector(
                EntitySelectorConfig(domain="sensor", device_class="power")
            ),
            vol.Optional("export_power"): EntitySelector(
                EntitySelectorConfig(domain="sensor", device_class="power")
            ),
            vol.Optional("power_vehicle"): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        {"value": key, "label": name} for key, name in choices.items()
                    ]
                )
            ),
            vol.Optional("meter"): EntitySelector(
                EntitySelectorConfig(domain="sensor", device_class="energy")
            ),
            vol.Optional("session_meter"): bool,
            vol.Optional("plug"): EntitySelector(
                EntitySelectorConfig(domain="binary_sensor")
            ),
            vol.Optional("pairing"): TOKEN_SELECTOR,
            vol.Optional("estimate_solar"): bool,
            vol.Optional("grid_import"): EntitySelector(
                EntitySelectorConfig(domain="sensor", device_class="energy")
            ),
            vol.Optional("grid_export"): EntitySelector(
                EntitySelectorConfig(domain="sensor", device_class="energy")
            ),
        }
        errors = {}
        if user_input is not None:
            if not user_input.get("share_sessions") and not user_input.get(
                "share_power"
            ):
                return self.async_create_entry(
                    data={CONF_TRACK_LOCATION: user_input[CONF_TRACK_LOCATION]}
                )
            if user_input.get("share_power"):
                if not user_input.get("power") or user_input.get(
                    "power_vehicle"
                ) not in (labels or choices):
                    errors["share_power"] = "power_sensors"
            else:
                user_input.pop("power", None)
                user_input.pop("power_vehicle", None)
                user_input.pop("live_solar", None)
            if user_input.get("live_solar"):
                sources = [
                    user_input.get(k) for k in ("power", "import_power", "export_power")
                ]
                if not all(sources) or len(set(sources)) != 3:
                    errors["live_solar"] = "live_sources"
            else:
                user_input.pop("import_power", None)
                user_input.pop("export_power", None)
            if not user_input.get("share_sessions"):
                user_input.pop("share_periods", None)
                user_input.pop("estimate_solar", None)
                user_input.pop("meter", None)
                user_input.pop("session_meter", None)
            if not user_input.get("share_periods"):
                user_input.pop("period_power", None)
            if user_input.get("estimate_solar"):
                counters = [
                    user_input.get(k) for k in ("meter", "grid_import", "grid_export")
                ]
                if (
                    not all(counters)
                    or len(set(counters)) != 3
                    or any(
                        (state := self.hass.states.get(entity)) is None
                        or state.attributes.get("state_class")
                        not in ("total", "total_increasing")
                        or state.attributes.get("unit_of_measurement")
                        not in ("Wh", "kWh", "MWh")
                        or state.attributes.get("device_class") != "energy"
                        for entity in counters
                    )
                ):
                    errors["estimate_solar"] = "solar_sensors"
            else:
                user_input.pop("grid_import", None)
                user_input.pop("grid_export", None)
            code = user_input.pop("pairing", "").strip()
            # Keep the secret in this flow only, never in the redisplayed form.
            retry = self._pairing_retry
            self._pairing_retry = None
            if (
                not code
                and retry
                and retry[:2] == (user_input.get("meter", ""), user_input.get("plug"))
            ):
                code = retry[2]
            same = (
                current.get("paired")
                and current.get("plug") == user_input.get("plug")
                and (
                    not user_input.get("share_sessions")
                    or not current.get("share_sessions")
                    or current.get("meter") == user_input.get("meter")
                )
            )
            if not code and same:
                user_input.update(
                    place=current["place"], instance=current["instance"], paired=True
                )
            else:
                try:
                    place, instance, secret = code.split(".")
                    if len(secret) != 64 or any(
                        c not in "0123456789abcdef" for c in secret
                    ):
                        raise ValueError
                    user_input.update(
                        place=str(UUID(place)),
                        instance=str(UUID(instance)),
                        pending_secret=secret,
                    )
                except ValueError:
                    errors["pairing"] = "destination"
            if URL(self.config_entry.data[CONF_URL]).scheme != "https":
                errors = {"base": "https_required"}
            elif (
                (user_input.get("share_sessions") and not user_input.get("meter"))
                or not user_input.get("plug")
                or user_input.get("period_power")
                in {
                    user_input.get(k)
                    for k in ("meter", "grid_import", "grid_export", "plug")
                    if user_input.get(k)
                }
            ):
                errors["base"] = "sensors"
            elif any(
                other.entry_id != self.config_entry.entry_id
                and (
                    other.options.get("share_sessions")
                    or other.options.get("share_power")
                )
                and (
                    other.options.get("plug") == user_input["plug"]
                    or (
                        user_input.get("meter")
                        and other.options.get("share_sessions")
                        and other.options.get("meter") == user_input["meter"]
                    )
                    or any(
                        user_input.get(k)
                        and user_input[k]
                        in (
                            other.options.get("power"),
                            other.options.get("period_power"),
                        )
                        for k in ("power", "period_power")
                    )
                )
                for other in self.hass.config_entries.async_entries(DOMAIN)
            ):
                errors["base"] = "duplicate"
            if not errors:
                # The running tracker subscribes to live option changes. Reloading
                # would discard the current cable cycle before unplugging.
                if (
                    runtime
                    and runtime.stop_charging
                    and current.get("paired")
                    and session_options(current) == session_options(user_input)
                ):
                    self.automatic_reload = False
                    if runtime.subscribe_power:
                        runtime.subscribe_power(
                            user_input.get("power")
                            if user_input.get("share_power")
                            else None
                        )
                return self.async_create_entry(data=user_input)
            if (
                errors
                and errors.keys() <= {"estimate_solar", "share_power", "live_solar"}
                and code
            ):
                self._pairing_retry = (
                    user_input.get("meter", ""),
                    user_input["plug"],
                    code,
                )
            user_input.pop("pending_secret", None)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(fields), user_input or current
            ),
            errors=errors,
        )
