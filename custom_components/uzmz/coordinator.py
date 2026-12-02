"""Data update coordinator for UZMZ integration."""

import logging
from datetime import date, datetime, timedelta
from typing import Any, Dict, Optional

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.components.persistent_notification import async_create, async_dismiss

from .api import InvalidCredentials, SessionExpired, USMSClient, USMSError
from .usage_statistics import async_has_history, async_publish
from .const import (
    AUTO_SIGN_IN_DELAY,
    BRUNEI_TZ,
    CONF_AUTO_SIGN_IN_BLOCKED,
    CONF_AUTO_SIGN_IN_TRIED,
    CONF_BASE_URL,
    CONF_IC_NUMBER,
    CONF_PASSWORD,
    CONF_SAVE_PASSWORD,
    CONF_SESSION_ENDED,
    CONF_FRESH_SESSION,
    CONF_PLATFORM_VERSION,
    CONF_SESSION_COOKIES,
    CONF_TOP_UP_SEEN,
    CONF_TOP_UPS,
    CONF_USAGE_ANCHORS,
    CONF_USAGE_CHANGED,
    CONF_USAGE_RATES,
    CONF_USAGE_SEEN,
    DOMAIN,
    DEFAULT_BASE_URL,
    DEFAULT_SCAN_INTERVAL,
    KEEPALIVE_INTERVAL,
    KNOWN_PLATFORM_VERSION,
)
from .usage import (
    ELECTRIC_TARIFF,
    WATER_TARIFF,
    add_credit,
    with_credit,
    average_daily_use,
    current_readings,
    ordered,
    history_layers,
    history_month,
    infer_layers,
    last_estimate,
    last_posted,
    last_top_up,
    learn_rate,
    make_anchor,
    month_top_ups,
    new_session_start,
    next_price_change,
    parse_number,
    recent_usage,
    settle_layers,
    top_up_advice,
    top_up_plan,
    usage_changed,
    window_start,
)

_LOGGER = logging.getLogger(__name__)

NOTIFICATION_ID = "uzmz_update_failure"
# Fixed so automations can trigger on it (e.g. to push to a phone).
REAUTH_NOTIFICATION_ID = "uzmz_reauth_required"
PLATFORM_NOTIFICATION_ID = "uzmz_platform_changed"
AUTO_SIGN_IN_NOTIFICATION_ID = "uzmz_auto_sign_in"
UNSUPPORTED_METERS_NOTIFICATION_ID = "uzmz_unsupported_meters"
ISSUES_URL = "https://github.com/danialothman/uzmz-homeassistant/issues"
MAX_FAILURES_BEFORE_NOTIFY = 3
# Days of Daily report written to the statistics the first time.
HISTORY_DAYS = 30
FAILURE_RETRY_INTERVAL = timedelta(minutes=5)


class UZMZDataUpdateCoordinator(DataUpdateCoordinator):
    """Fetch UZMZ data over a session that was logged in via the config flow.

    It reads pages with the stored session and keeps that session alive.
    When USMS ends the session it raises ConfigEntryAuthFailed, which starts
    the reauth flow where the user signs in (with a captcha if USMS asks).
    With a saved password it first tries once to sign in by itself,
    AUTO_SIGN_IN_DELAY after the session ended, and only falls back to reauth
    if that fails.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: USMSClient,
        update_interval: timedelta = DEFAULT_SCAN_INTERVAL,
    ) -> None:
        """Initialize the data updater."""
        self.client = client
        self._consecutive_failures = 0
        self._normal_update_interval = update_interval
        self._notification_active = False
        self._session_expired = False
        self._auto_sign_in_timer: Optional[CALLBACK_TYPE] = None
        self._auto_sign_in_error: Optional[str] = None
        self._signing_in = False
        self._meters_checked = False
        # Meters whose statistics have history (checked once per start).
        self._history_ready: set[str] = set()
        self.last_successful_refresh: Optional[datetime] = None
        self.last_attempt_time: Optional[datetime] = None

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=update_interval,
        )

    async def _async_update_data(self) -> Dict[str, Any]:
        """Fetch data from UZMZ website."""
        self.last_attempt_time = datetime.now(BRUNEI_TZ)
        try:
            try:
                data, usage_state = await self._async_fetch()
            except SessionExpired:
                if not await self._async_auto_sign_in():
                    raise
                data, usage_state = await self._async_fetch()
        except SessionExpired as err:
            self._session_expired = True
            self._async_notify_reauth()
            raise ConfigEntryAuthFailed(
                "USMS session expired; re-authenticate and solve the captcha"
            ) from err
        except USMSError as err:
            await self._async_handle_failure(str(err))
            raise UpdateFailed(str(err)) from err
        except UpdateFailed:
            raise  # waiting to sign in again
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.exception("Unexpected error fetching UZMZ data")
            await self._async_handle_failure(f"Unexpected error: {err}")
            raise UpdateFailed(f"Error fetching data: {err}") from err

        self._session_expired = False
        async_dismiss(self.hass, REAUTH_NOTIFICATION_ID)
        if self._consecutive_failures > 0:
            _LOGGER.info(
                "UZMZ update succeeded after %d consecutive failure(s)",
                self._consecutive_failures,
            )
            self._consecutive_failures = 0
        if self._notification_active:
            async_dismiss(self.hass, NOTIFICATION_ID)
            self._notification_active = False
        self.last_successful_refresh = datetime.now(BRUNEI_TZ)
        if self.update_interval != self._normal_update_interval:
            _LOGGER.info(
                "Restored normal polling interval (%s) after recovery",
                self._normal_update_interval,
            )
            self.update_interval = self._normal_update_interval
        self._async_check_platform_version(usage_state)
        self._async_check_meter_counts()
        entry_data = self.config_entry.data
        if entry_data.get(CONF_SESSION_ENDED) or entry_data.get(CONF_AUTO_SIGN_IN_TRIED):
            # The session works, so a stale end time mustn't skip the next wait.
            self._async_update_entry_data({CONF_SESSION_ENDED: None, CONF_AUTO_SIGN_IN_TRIED: None})
        self._async_persist(usage_state)
        return data

    async def _async_fetch(self) -> tuple[Dict[str, Any], Dict[str, Any]]:
        """Read the meters and bring them up to date from the usage reports."""
        data = await self.hass.async_add_executor_job(self.client.fetch_meter_data)
        return data, await self._async_apply_live_usage(data)

    async def _async_apply_live_usage(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Replace the login-time readings in data with current ones.

        Returns the anchors/rates to store. Raises SessionExpired; other
        report failures leave that meter's login-time readings in place.
        """
        entry_data = self.config_entry.data
        fresh = entry_data.get(CONF_FRESH_SESSION, False)
        # Entries from before 1.3.0 have no anchors and a session of unknown age.
        legacy = CONF_USAGE_ANCHORS not in entry_data
        anchors = dict(entry_data.get(CONF_USAGE_ANCHORS) or {})
        rates = dict(entry_data.get(CONF_USAGE_RATES) or {})
        seen = dict(entry_data.get(CONF_USAGE_SEEN) or {})
        changed = dict(entry_data.get(CONF_USAGE_CHANGED) or {})
        top_ups = dict(entry_data.get(CONF_TOP_UPS) or {})
        top_up_seen = dict(entry_data.get(CONF_TOP_UP_SEEN) or {})
        now = datetime.now(BRUNEI_TZ)
        today = now.date()
        # Keep the fresh-login flag until every meter has been anchored.
        unanchored = False

        for meter, readings in data.items():
            units = parse_number(readings.get("remaining_unit"))
            balance = parse_number(readings.get("remaining_balance"))
            path = readings.get("usage_path")
            if units is None or balance is None or not path:
                continue
            anchor = anchors.get(meter)
            # Both have published tariffs, applied to each month's top-ups.
            tariff = {"electric": ELECTRIC_TARIFF, "water": WATER_TARIFF}.get(meter)
            unit = "kWh" if meter == "electric" else "m³"
            if tariff:
                top_ups[meter] = month_top_ups(top_ups.get(meter), today)
                readings.update(top_up_plan(top_ups[meter], tariff))
                readings["top_up_advice"] = top_up_advice(top_ups[meter], tariff, unit)
            # USMS only changes the Home snapshot at login, so a changed
            # snapshot without a flow login means a session we didn't see start.
            snapshot_changed = bool(anchor) and (
                anchor["units"] != units or anchor["balance"] != balance
            )
            new_session = fresh or anchor is None or snapshot_changed
            start = new_session_start(today) if new_session else window_start(anchor, today)[0]
            try:
                usage_now = await self.hass.async_add_executor_job(
                    self.client.fetch_usage, path, start, today, meter == "electric"
                )
            except SessionExpired:
                raise
            except USMSError as err:
                _LOGGER.warning("Could not read USMS %s usage report: %s", meter, err)
                if not new_session:
                    readings.update(last_estimate((self.data or {}).get(meter)))
                readings["live"] = False
                unanchored = unanchored or new_session
                continue

            # When USMS last posted readings, to spot it falling behind.
            recent = recent_usage(usage_now, today)
            if usage_changed(seen.get(meter), recent):
                changed[meter] = now.isoformat()
            elif meter not in changed and (posted := last_posted(usage_now, now)):
                changed[meter] = posted
            seen[meter] = recent
            if meter in changed:
                readings["usage_updated"] = changed[meter]

            # USMS's own top-up list: exact amounts, even from before setup.
            # Read every poll: a new session's snapshot can include new ones,
            # and one made during a session is credited straight away (the
            # snapshot only changes at the next sign-in).
            history = None
            if tariff:
                history = await self._async_fetch_top_ups(meter, path, today)
            new_top_ups = credit = None
            if history is not None:
                top_ups[meter] = history_month(history, today)
                readings.update(top_up_plan(top_ups[meter], tariff))
                readings.update(last_top_up(history))
                readings["top_up_advice"] = top_up_advice(top_ups[meter], tariff, unit)
                ids = {top_up["id"] for top_up in history}
                if meter in top_up_seen:
                    known = set(top_up_seen[meter])
                elif new_session:
                    known = ids  # all in the new snapshot
                else:
                    # First read: the anchor already includes what came before it.
                    signed_in = (anchor or {}).get("time", now.isoformat())[:19]
                    known = {t["id"] for t in history if t["time"] <= signed_in}
                if new_session and meter in top_up_seen:
                    new_top_ups = history_layers(history, ids - known, tariff)
                elif not new_session and ids - known:
                    credit = history_layers(history, ids - known, tariff)
                top_up_seen[meter] = sorted(ids)

            if new_session:
                # The last session's snapshot plus what was topped up during it.
                previous = ordered(with_credit(anchor), (top_ups.get(meter) or {}).get("units"))
                if previous and fresh:
                    rates[meter] = learn_rate(previous, units, balance, rates.get(meter))
                layers = None
                if tariff:
                    # Price what's left: usage since the last sign-in comes off
                    # the old layers, and a top-up adds new ones.
                    used = (
                        current_readings(previous, usage_now, start, None, tariff)["used_since_sign_in"]
                        if previous
                        else 0.0
                    )
                    layers, top_ups[meter], topped_up = settle_layers(
                        previous, units, balance, used, tariff, top_ups[meter], new_top_ups
                    )
                    if topped_up is not None:
                        _LOGGER.info("USMS %s top-up of B$%.2f seen at sign-in", meter, topped_up)
                    readings.update(top_up_plan(top_ups[meter], tariff))
                    readings["top_up_advice"] = top_up_advice(top_ups[meter], tariff, unit)
                anchor = make_anchor(
                    units, balance, today, usage_now,
                    approximate=(legacy or snapshot_changed) and not fresh,
                    start=start,
                    layers=layers,
                    signed_in=now.isoformat(),
                )
                anchors[meter] = anchor
            elif tariff and "layers" not in anchor:
                # An anchor from before 1.8.0: price its units once.
                anchor = {**anchor, "layers": infer_layers(anchor["units"], anchor["balance"], tariff)}
                anchors[meter] = anchor
            if credit:
                anchor = anchors[meter] = add_credit(anchor, credit)
                _LOGGER.info("USMS %s top-up of B$%.2f seen during the session", meter, credit["amount"])

            # In USMS's order: leftovers from earlier months first, most
            # expensive first (this also reorders them on the 1st).
            bought = (top_ups.get(meter) or {}).get("units") if tariff else None
            current = current_readings(
                ordered(with_credit(anchor), bought), usage_now, start, rates.get(meter), tariff
            )
            readings.update(current)
            if tariff:
                readings.update(
                    next_price_change(
                        current["price_layers"], average_daily_use(usage_now, today), today
                    )
                )
            readings.update(
                {
                    "live": True,
                    "sign_in_units": anchor["units"],
                    "sign_in_balance": anchor["balance"],
                    "sign_in_date": anchor["date"],
                    "approximate": anchor["approximate"] or window_start(anchor, today)[1],
                }
            )
            await self._async_publish_history(meter, path, usage_now, current.get("rate"), today)

        return {
            CONF_USAGE_ANCHORS: anchors,
            CONF_USAGE_RATES: rates,
            CONF_USAGE_SEEN: seen,
            CONF_USAGE_CHANGED: changed,
            CONF_TOP_UPS: top_ups,
            CONF_TOP_UP_SEEN: top_up_seen,
            CONF_FRESH_SESSION: fresh and unanchored,
        }

    async def _async_publish_history(
        self, meter: str, path: str, usage_now: Dict[str, float], price: Optional[float], today: date
    ) -> None:
        """Write the meter's hours to the statistics; never fails the update.

        The first time, the last HISTORY_DAYS of the Daily report go in too.
        """
        usage = dict(usage_now)
        if meter not in self._history_ready:
            try:
                if not await async_has_history(self.hass, meter):
                    older = await self.hass.async_add_executor_job(
                        self.client.fetch_usage, path, today - timedelta(days=HISTORY_DAYS), today, False
                    )
                    usage = {**older, **usage_now}
                self._history_ready.add(meter)
            except SessionExpired:
                raise
            except USMSError as err:
                _LOGGER.warning("Could not read USMS %s usage history: %s", meter, err)
        hours = self.client.hourly_usage.get(path) if meter == "electric" else None
        try:
            await async_publish(self.hass, meter, usage, hours, price)
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Could not write UZMZ %s usage statistics", meter)

    async def _async_fetch_top_ups(
        self, meter: str, path: str, today: date
    ) -> Optional[list[Dict[str, Any]]]:
        """USMS's top-up history from the 1st of last month, or None if unreadable.

        From last month so a top-up made just before the 1st is priced right.
        """
        start = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
        try:
            history = await self.hass.async_add_executor_job(
                self.client.fetch_top_ups, path, start, today
            )
        except SessionExpired:
            raise
        except USMSError as err:
            _LOGGER.warning("Could not read USMS %s top-up history: %s", meter, err)
            return None
        # The page shows the meter of the last usage report opened; make sure.
        expected = "kWh" if meter == "electric" else "m"
        if any(not top_up["unit"].startswith(expected) for top_up in history):
            _LOGGER.warning("USMS %s top-up history showed another meter's top-ups", meter)
            return None
        return history

    async def _async_handle_failure(self, reason: str) -> None:
        """Count a transient failure, switch to fast retry and notify if it persists."""
        self._consecutive_failures += 1
        _LOGGER.warning(
            "UZMZ update failed (%d consecutive): %s",
            self._consecutive_failures,
            reason,
        )
        if self.update_interval != FAILURE_RETRY_INTERVAL:
            _LOGGER.info(
                "Switched to fast retry interval (%s) after failure",
                FAILURE_RETRY_INTERVAL,
            )
            self.update_interval = FAILURE_RETRY_INTERVAL
        if self._consecutive_failures >= MAX_FAILURES_BEFORE_NOTIFY:
            async_create(
                self.hass,
                (
                    f"UZMZ has failed to update {self._consecutive_failures} times in a row.\n\n"
                    f"**Reason:** {reason}\n\n"
                    "The integration will keep retrying automatically. "
                    "If this persists, check your internet connection or the USMS website."
                ),
                title="UZMZ Utility Meter — Update Failure",
                notification_id=NOTIFICATION_ID,
            )
            self._notification_active = True

    async def _async_auto_sign_in(self) -> bool:
        """Sign in again with the saved password, once per ended session.

        Returns True once signed in (self.client then holds the new session),
        or False if it isn't allowed or failed, so the user is asked instead.
        Raises UpdateFailed while waiting for AUTO_SIGN_IN_DELAY to pass.
        """
        entry = self.config_entry
        if (
            not entry.options.get(CONF_SAVE_PASSWORD, False)
            or not entry.data.get(CONF_PASSWORD)
            or entry.data.get(CONF_AUTO_SIGN_IN_BLOCKED)
            or entry.data.get(CONF_AUTO_SIGN_IN_TRIED)
            or self._signing_in
        ):
            return False

        now = datetime.now(BRUNEI_TZ)
        ended = entry.data.get(CONF_SESSION_ENDED)
        if not ended:
            ended = now.isoformat()
            self._async_update_entry_data({CONF_SESSION_ENDED: ended})
        due = datetime.fromisoformat(ended) + AUTO_SIGN_IN_DELAY
        if now < due:
            # Stop the keep-alive until then; it would only find the same.
            self._session_expired = True
            if self._auto_sign_in_timer is None:
                _LOGGER.info(
                    "USMS session ended; signing in again automatically at %s",
                    due.strftime("%H:%M"),
                )
                self._auto_sign_in_timer = async_call_later(
                    self.hass, due - now, self._async_sign_in_when_due
                )
                entry.async_on_unload(self._async_cancel_auto_sign_in)
                async_create(
                    self.hass,
                    (
                        f"The USMS session ended, so readings are paused. UZMZ will sign in "
                        f"again by itself at {due.strftime('%H:%M')}. It waits in case you are "
                        "using the USMS website or app: USMS allows one session per account, "
                        "so signing in would end yours."
                    ),
                    title="UZMZ — Signing in again soon",
                    notification_id=AUTO_SIGN_IN_NOTIFICATION_ID,
                )
            raise UpdateFailed(
                f"USMS session ended; signing in again automatically at {due.strftime('%H:%M')}"
            )

        # The one attempt for this session, even across restarts.
        self._async_update_entry_data({CONF_AUTO_SIGN_IN_TRIED: True})
        async_dismiss(self.hass, AUTO_SIGN_IN_NOTIFICATION_ID)
        error = await self._async_try_sign_in()
        if error is not None:
            _LOGGER.warning("Automatic USMS sign-in failed: %s", error)
            self._auto_sign_in_error = error
            return False

        _LOGGER.info("Signed in to USMS again automatically")
        async_create(
            self.hass,
            f"USMS ended the session, so UZMZ signed in again by itself at "
            f"{datetime.now(BRUNEI_TZ).strftime('%H:%M')}. Readings are back.",
            title="UZMZ — Signed in again",
            notification_id=AUTO_SIGN_IN_NOTIFICATION_ID,
        )
        return True

    def can_sign_in(self) -> Optional[str]:
        """Why UZMZ can't sign in by itself now, or None if it can."""
        entry = self.config_entry
        if not entry.options.get(CONF_SAVE_PASSWORD, False) or not entry.data.get(CONF_PASSWORD):
            return "Turn on Remember password in UZMZ's options, then sign in once with Reconfigure."
        if entry.data.get(CONF_AUTO_SIGN_IN_BLOCKED):
            return "USMS rejected the saved password. Sign in with Reconfigure."
        if self._signing_in:
            return "UZMZ is already signing in."
        return None

    async def async_sign_in_now(self) -> None:
        """Sign in again now with the saved password: one attempt, from the button.

        Raises HomeAssistantError if it isn't allowed or doesn't work (a
        captcha, a rejected password), so the user can sign in with
        Reconfigure instead. Ends a USMS website/app session, like any login.
        """
        if (reason := self.can_sign_in()) is not None:
            raise HomeAssistantError(reason)
        self._signing_in = True
        try:
            error = await self._async_try_sign_in()
        finally:
            self._signing_in = False
        if error is not None:
            _LOGGER.warning("USMS sign-in from the button failed: %s", error)
            raise HomeAssistantError(f"Couldn't sign in to USMS: {error}. Sign in with Reconfigure.")
        _LOGGER.info("Signed in to USMS again from the button")
        self._async_cancel_auto_sign_in()
        async_dismiss(self.hass, AUTO_SIGN_IN_NOTIFICATION_ID)
        # A reauth prompt from the ended session is answered now.
        for flow in self.config_entry.async_get_active_flows(self.hass, {SOURCE_REAUTH}):
            self.hass.config_entries.flow.async_abort(flow["flow_id"])
        await self.async_refresh()

    async def _async_try_sign_in(self) -> Optional[str]:
        """One sign-in with the saved password; None on success, else why not.

        On success self.client holds the new session and the entry is marked
        for re-anchoring, as after a manual sign-in.
        """
        entry = self.config_entry
        client = USMSClient(entry.data.get(CONF_BASE_URL, DEFAULT_BASE_URL))
        try:
            signed_in = await self.hass.async_add_executor_job(
                client.sign_in, entry.data[CONF_IC_NUMBER], entry.data[CONF_PASSWORD]
            )
            error = None if signed_in else "USMS asked for a captcha"
        except InvalidCredentials as err:
            # Never retry a rejected password: 5 failures lock the account.
            error = f"USMS rejected the saved password ({err})"
            self._async_update_entry_data({CONF_AUTO_SIGN_IN_BLOCKED: True})
        except USMSError as err:
            error = str(err)
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.exception("Unexpected error signing in to USMS")
            error = f"Unexpected error: {err}"

        if error is not None:
            client.close()
            return error

        old, self.client = self.client, client
        old.close()
        entry.async_on_unload(client.close)
        data = {
            key: value
            for key, value in entry.data.items()
            if key not in (CONF_SESSION_ENDED, CONF_AUTO_SIGN_IN_TRIED)
        }
        data.update({CONF_SESSION_COOKIES: client.get_cookies(), CONF_FRESH_SESSION: True})
        self.hass.config_entries.async_update_entry(entry, data=data)
        self._session_expired = False
        return None

    async def _async_sign_in_when_due(self, _now: datetime) -> None:
        self._auto_sign_in_timer = None
        await self.async_refresh()

    @callback
    def _async_cancel_auto_sign_in(self) -> None:
        if self._auto_sign_in_timer is not None:
            self._auto_sign_in_timer()
            self._auto_sign_in_timer = None

    @callback
    def _async_update_entry_data(self, updates: Dict[str, Any]) -> None:
        entry = self.config_entry
        self.hass.config_entries.async_update_entry(entry, data={**entry.data, **updates})

    @callback
    def _async_notify_reauth(self) -> None:
        """Tell the user to log in again; HA's reauth prompt alone is easy to miss."""
        tried = (
            f"UZMZ tried to sign in again by itself, but couldn't: {self._auto_sign_in_error}.\n\n"
            if self._auto_sign_in_error
            else ""
        )
        async_create(
            self.hass,
            (
                "The USMS session has ended, so meter readings have stopped updating. "
                "This happens whenever you sign in on the USMS website or app, "
                "because USMS allows one session per account.\n\n"
                f"{tried}"
                "Open [Settings → Devices & services](/config/integrations/integration/uzmz), "
                "choose **Reconfigure** on UZMZ and sign in again (solving the captcha if USMS shows one)."
            ),
            title="UZMZ — Sign-in required",
            notification_id=REAUTH_NOTIFICATION_ID,
        )

    @callback
    def async_set_scan_interval(self, interval: timedelta) -> None:
        """Apply a polling interval changed in the options flow."""
        if interval == self._normal_update_interval:
            return
        self._normal_update_interval = interval
        # In fast-retry mode after a failure, leave update_interval alone;
        # the next success restores the normal interval.
        if self._consecutive_failures == 0:
            self.update_interval = interval
        _LOGGER.info("Updated scan interval to %s", interval)

    @property
    def platform_version(self) -> Optional[str]:
        """USMS platform version from the last MainPage read."""
        return self.client.platform_version

    @callback
    def _async_check_meter_counts(self) -> None:
        """Say once per start if the account has meters UZMZ can't show."""
        if self._meters_checked:
            return
        self._meters_checked = True
        counts = self.client.meter_counts
        extra = [
            f"{counts[kind]} {kind} meters" if kind != "other" else f"{counts[kind]} meter(s) of another type"
            for kind in ("electric", "water", "other")
            if counts.get(kind, 0) > (0 if kind == "other" else 1)
        ]
        if not extra:
            return
        _LOGGER.warning(
            "USMS account has %s; UZMZ only supports one electric and one water meter",
            ", ".join(extra),
        )
        async_create(
            self.hass,
            (
                f"Your USMS account has {', '.join(extra)}. UZMZ currently supports one "
                "electric and one water meter per account, so it only shows the first "
                "of each type and ignores the rest.\n\n"
                f"If you'd like the others supported, please [open an issue]({ISSUES_URL}) "
                "and, if you can, attach a screenshot of the USMS home page with your "
                "name, IC number and account details blurred."
            ),
            title="UZMZ — Some meters aren't shown",
            notification_id=UNSUPPORTED_METERS_NOTIFICATION_ID,
        )

    @callback
    def _async_check_platform_version(self, state: Dict[str, Any]) -> None:
        """Warn once when the USMS platform version changes; add it to state."""
        current = self.client.platform_version
        if not current:
            return
        previous = self.config_entry.data.get(CONF_PLATFORM_VERSION, KNOWN_PLATFORM_VERSION)
        state[CONF_PLATFORM_VERSION] = current
        if current == previous:
            return
        _LOGGER.warning("USMS platform version changed from %s to %s", previous, current)
        async_create(
            self.hass,
            (
                f"USMS updated its website from version {previous} to {current}.\n\n"
                "UZMZ is still reading your meters. If readings stop or look wrong, "
                "check for a UZMZ update in HACS, or report it on "
                f"[GitHub]({ISSUES_URL})."
            ),
            title="UZMZ — USMS website updated",
            notification_id=PLATFORM_NOTIFICATION_ID,
        )

    @callback
    def _async_persist(self, usage_state: Dict[str, Any]) -> None:
        """Save cookies and usage anchors so a restart can carry on the session."""
        updates = {CONF_SESSION_COOKIES: self.client.get_cookies(), **usage_state}
        data = self.config_entry.data
        if any(data.get(key) != value for key, value in updates.items()):
            self.hass.config_entries.async_update_entry(
                self.config_entry, data={**data, **updates}
            )

    @callback
    def async_start_keepalive(self) -> CALLBACK_TYPE:
        """Ping USMS periodically so the session outlives the polling interval."""
        return async_track_time_interval(
            self.hass, self._async_keepalive, KEEPALIVE_INTERVAL
        )

    async def _async_keepalive(self, _now: datetime) -> None:
        if self._session_expired:
            return
        try:
            await self.hass.async_add_executor_job(self.client.keep_alive)
        except SessionExpired:
            _LOGGER.warning("USMS session expired; requesting re-authentication")
            # The refresh hits SessionExpired too and starts the reauth flow.
            await self.async_refresh()
        except USMSError as err:
            _LOGGER.debug("USMS keep-alive failed: %s", err)
