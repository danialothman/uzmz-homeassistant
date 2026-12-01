"""Button platform for UZMZ: sign in to USMS again now."""

from typing import Any, Dict

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the UZMZ button."""
    async_add_entities([UZMZSignInButton(hass.data[DOMAIN][config_entry.entry_id])])


class UZMZSignInButton(CoordinatorEntity, ButtonEntity):
    """Start a new USMS session now with the saved password.

    USMS only shows the balance as of sign-in, so this gets fresh figures
    (top-ups are added within the hour anyway). One attempt per press; if USMS
    asks for a captcha, it stops and says to sign in with Reconfigure.
    """

    _attr_has_entity_name = True
    _attr_name = "Sign In Again"
    _attr_icon = "mdi:login"
    _attr_unique_id = f"{DOMAIN}_integration_sign_in"

    @property
    def available(self) -> bool:
        """Always: it's most useful when updates are failing (session ended)."""
        return True

    async def async_press(self) -> None:
        """Sign in again; the error says why not (no saved password, captcha)."""
        await self.coordinator.async_sign_in_now()

    @property
    def device_info(self) -> Dict[str, Any]:
        """Return device info for the integration-status device."""
        return {
            "identifiers": {(DOMAIN, "integration")},
            "name": "UZMZ Integration",
            "manufacturer": "USMS",
            "model": "Integration Status",
        }
