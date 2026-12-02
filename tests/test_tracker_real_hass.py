"""Device trackers on a real Home Assistant core, with only the router mocked."""

from unittest.mock import patch

import pytest
from homeassistant.const import CONF_HOST, CONF_MODEL, CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zte_tracker.const import DOMAIN
from custom_components.zte_tracker.zteclient.zte_client import zteClient

MAC = "02:13:7A:00:13:70"
DEVICES = [
    {
        "MACAddress": MAC,
        "IPAddress": "192.168.1.51",
        "HostName": "nas",
        "Active": True,
        "NetworkType": "LAN",
    }
]


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations):
    yield


async def test_new_device_tracker_is_enabled_and_home(hass) -> None:
    """HA 2026.11 creates scanner trackers disabled unless the integration overrides it (#137)."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.168.1.1",
            CONF_USERNAME: "admin",
            CONF_PASSWORD: "x",
            CONF_MODEL: "F6640",
        },
    )
    entry.add_to_hass(hass)
    with (
        patch.object(zteClient, "login", return_value=True),
        patch.object(zteClient, "logout", return_value=None),
        patch.object(zteClient, "get_devices_response", return_value=DEVICES),
        patch.object(zteClient, "get_wan_status", return_value=None),
        patch.object(zteClient, "get_router_details", return_value=None),
        patch.object(zteClient, "get_parental_controls", return_value=[]),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        registry = er.async_get(hass)
        entity_id = registry.async_get_entity_id("device_tracker", DOMAIN, MAC)
        assert entity_id is not None
        assert registry.async_get(entity_id).disabled_by is None
        assert hass.states.get(entity_id).state == "home"

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
