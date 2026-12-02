"""The ZTE component."""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import time
from datetime import datetime
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_MODEL, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.typing import ConfigType
import voluptuous as vol

from .const import (
    CONF_JOIN_REFRESH,
    CONF_MESH_TOPOLOGY,
    CONF_QUERY_ROUTER_DETAILS,
    CONF_QUERY_WAN_STATUS,
    CONF_SCAN_INTERVAL,
    CONF_SESSION_REUSE,
    DEFAULT_JOIN_REFRESH,
    DEFAULT_MESH_TOPOLOGY,
    DEFAULT_QUERY_ROUTER_DETAILS,
    DEFAULT_QUERY_WAN_STATUS,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SESSION_REUSE,
    DOMAIN,
    PLATFORMS,
)
from .coordinator import ZteDataCoordinator
from .live_refresh import JoinRefresh
from .support_bundle import BUNDLE_DIRNAME, build_bundle
from .zteclient.zte_client import zteClient

_LOGGER = logging.getLogger(__name__)

# Configuration schema for YAML setup (legacy support)
CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Required(CONF_HOST): cv.string,
                vol.Required(CONF_USERNAME): cv.string,
                vol.Required(CONF_PASSWORD): cv.string,
                vol.Required(CONF_MODEL): vol.In(zteClient.get_models()),
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the ZTE component from YAML configuration."""
    hass.data.setdefault(DOMAIN, {})

    # Legacy YAML configuration support
    if DOMAIN in config:
        _LOGGER.warning(
            "YAML configuration for ZTE Tracker is deprecated. "
            "Please configure through the UI instead."
        )
        # Store for migration purposes
        hass.data[DOMAIN]["yaml_config"] = config[DOMAIN]

    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up ZTE Tracker from a config entry."""
    # Migrate legacy config keys from entry.data to entry.options if present
    try:
        data_copy = dict(entry.data)
        options_copy = dict(entry.options) if entry.options is not None else {}
        migrated = False
        for key in (
            CONF_QUERY_WAN_STATUS,
            CONF_QUERY_ROUTER_DETAILS,
            CONF_SESSION_REUSE,
        ):
            if key in data_copy and key not in options_copy:
                options_copy[key] = data_copy.pop(key)
                migrated = True
        if migrated:
            _LOGGER.info(
                "Migrating ZTE config keys from data to options for entry %s",
                entry.entry_id,
            )
            hass.config_entries.async_update_entry(
                entry, data=data_copy, options=options_copy
            )
    except Exception as ex:  # defensive: don't block setup on migration errors
        _LOGGER.debug("Error migrating config entry options: %s", ex)

    coordinator = ZteDataCoordinator(hass, entry)

    # Fetch initial data
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator

    coordinator.join_refresh = JoinRefresh(hass, coordinator)
    entry.async_on_unload(coordinator.join_refresh.async_shutdown)
    coordinator.join_refresh.async_set_enabled(
        bool(entry.options.get(CONF_JOIN_REFRESH, DEFAULT_JOIN_REFRESH))
    )

    # Set up all platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Register services (once per domain, not per entry)
    if not hass.services.has_service(DOMAIN, "reboot"):
        setup_services(hass)

    # Register an update listener to apply option changes at runtime
    async def _async_options_updated(
        hass: HomeAssistant, updated_entry: ConfigEntry
    ) -> None:
        """Handle updated options for an entry."""
        coordinator = hass.data.get(DOMAIN, {}).get(updated_entry.entry_id)
        if not coordinator:
            return

        # Resolve values with options overriding data
        query_wan = updated_entry.options.get(
            CONF_QUERY_WAN_STATUS,
            updated_entry.data.get(CONF_QUERY_WAN_STATUS, DEFAULT_QUERY_WAN_STATUS),
        )
        query_router = updated_entry.options.get(
            CONF_QUERY_ROUTER_DETAILS,
            updated_entry.data.get(
                CONF_QUERY_ROUTER_DETAILS, DEFAULT_QUERY_ROUTER_DETAILS
            ),
        )
        new_session_reuse = bool(
            updated_entry.options.get(
                CONF_SESSION_REUSE,
                updated_entry.data.get(CONF_SESSION_REUSE, DEFAULT_SESSION_REUSE),
            )
        )

        # session_reuse is wired into the coordinator at __init__ time (it
        # selects between two distinct fetch code paths). Toggling it at
        # runtime requires a full reload so the new path is in effect.
        if bool(getattr(coordinator, "_reuse_session", False)) != new_session_reuse:
            _LOGGER.info(
                "session_reuse changed to %s; scheduling reload of entry %s",
                new_session_reuse,
                updated_entry.entry_id,
            )
            # Use HA's scheduler so the reload runs outside this update
            # listener callback under entry.setup_lock — avoids re-entrancy
            # races that surface as "Config entry was never loaded!" when
            # platforms are unloaded twice. See issue #59.
            hass.config_entries.async_schedule_reload(updated_entry.entry_id)
            return

        # mesh_topology can be toggled at runtime without reload
        new_mesh_topology = bool(
            updated_entry.options.get(
                CONF_MESH_TOPOLOGY,
                updated_entry.data.get(CONF_MESH_TOPOLOGY, DEFAULT_MESH_TOPOLOGY),
            )
        )
        coordinator._mesh_topology = new_mesh_topology

        coordinator.set_scan_interval(
            updated_entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        )
        join_refresh = getattr(coordinator, "join_refresh", None)
        if join_refresh is not None:
            join_refresh.async_set_enabled(
                bool(updated_entry.options.get(CONF_JOIN_REFRESH, DEFAULT_JOIN_REFRESH))
            )

        # Apply to existing client
        client = getattr(coordinator, "client", None)
        if client:
            client.query_wan_status = bool(query_wan)
            client.query_router_details = bool(query_router)
            if client.mesh_topology != new_mesh_topology:
                # mesh_topology change requires session re-init (page load +
                # headers differ). Force logout so next poll creates a fresh
                # session with the correct setup.
                client.mesh_topology = new_mesh_topology
                try:
                    async with coordinator._client_lock:
                        await hass.async_add_executor_job(client.logout)
                        coordinator._last_login_at = None
                except Exception:
                    pass
            else:
                client.mesh_topology = new_mesh_topology

        # Request an immediate refresh so the new options take effect
        try:
            await coordinator.async_request_refresh()
        except Exception:
            # If refresh fails, schedule a full reload of the entry
            hass.config_entries.async_schedule_reload(updated_entry.entry_id)

    # Register listener via async_on_unload so HA removes it on unload —
    # otherwise the listener accumulates on every reload, producing N
    # concurrent reload tasks on the next options change.
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        coordinator = hass.data[DOMAIN].pop(entry.entry_id, None)
        # Stop listening before the logout so no join poll runs after it.
        if join_refresh := getattr(coordinator, "join_refresh", None):
            join_refresh.async_shutdown()
        # Best-effort: cleanly close the persistent router session so we don't
        # leave a stale logged-in session on the device. Wrapped in timeout
        # and broad exception catch so a hung/dead router can never block or
        # fail HA unload/restart.
        if coordinator is not None and getattr(coordinator, "client", None):
            import asyncio

            async def _safe_logout() -> None:
                try:
                    async with coordinator._client_lock:
                        await asyncio.wait_for(
                            hass.async_add_executor_job(coordinator.client.logout),
                            timeout=3,
                        )
                except Exception as ex:  # noqa: BLE001
                    _LOGGER.debug("Ignoring logout error during unload: %s", ex)

            await _safe_logout()

    return unload_ok


REBOOT_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional("host"): vol.Coerce(str),
    }
)

REFRESH_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional("host"): cv.string,
    }
)

REMOVE_TRACKED_ENTITY_SCHEMA = vol.Schema(
    {
        vol.Required("mac"): cv.string,
    }
)

REMOVE_UNIDENTIFIED_SERVICE_SCHEMA = vol.Schema({})

EXPORT_SUPPORT_BUNDLE_SCHEMA = vol.Schema(
    {
        # No default, and refused when false: the point is that the caller has
        # to state that they understand what the file will contain, before a
        # single request reaches the router.
        vol.Required("acknowledge_sensitive_data"): vol.All(
            cv.boolean, vol.Range(min=True)
        ),
        vol.Optional("host"): cv.string,
    }
)


async def async_reboot_service(call: ServiceCall):
    """Reboot router(s) for the specified host, or all if not specified."""
    hass = call.hass
    host = call.data.get("host")
    rebooted = []

    for entry_id, coordinator in hass.data[DOMAIN].items():
        if entry_id == "yaml_config":
            continue
        client = getattr(coordinator, "client", None)
        if not client:
            continue
        if host:
            if getattr(client, "host", None) == host:
                # Use coordinator's async method to avoid blocking the event loop
                if await coordinator.async_reboot_router():
                    rebooted.append(host)
        else:
            if await coordinator.async_reboot_router():
                rebooted.append(client.host)

    if rebooted:
        _LOGGER.info("Rebooted routers: %s", ", ".join(rebooted))
    else:
        _LOGGER.warning("No routers rebooted. Host: %s", host)
        raise HomeAssistantError(f"No routers rebooted for host: {host}")


async def async_refresh_service(call: ServiceCall):
    """Poll router(s) now, for the specified host or all if not specified."""
    host = call.data.get("host")
    refreshed = 0

    for entry_id, coordinator in list(call.hass.data[DOMAIN].items()):
        if entry_id == "yaml_config":
            continue
        client = getattr(coordinator, "client", None)
        if not client or (host and getattr(client, "host", None) != host):
            continue
        await coordinator.async_request_refresh()
        refreshed += 1

    if not refreshed:
        raise HomeAssistantError(
            "No ZTE router found to refresh" + (f" (host={host})" if host else "")
        )


def _client_coordinators(hass: HomeAssistant) -> list[Any]:
    """Return the loaded router coordinators (hass.data also holds yaml_config)."""
    return [
        value
        for value in hass.data.get(DOMAIN, {}).values()
        if hasattr(value, "async_forget_devices")
    ]


def _is_router_device(device: dr.DeviceEntry, entry_id: str) -> bool:
    """Return True for the router's own device, which is never removable."""
    return (DOMAIN, entry_id) in device.identifiers


def _would_come_back(coordinators: list[Any], macs: set[str]) -> bool:
    """Return True if any router's next poll would re-create a tracker for these MACs."""
    return any(
        coordinator.register_new_devices and macs & coordinator.last_scan_macs
        for coordinator in coordinators
    )


def _remove_client_device(
    device_registry: dr.DeviceRegistry, device_id: str, entry_id: str | None
) -> None:
    """Remove a client device, or only detach this entry from a shared one.

    HA 2026.11 gives every config entry its own device; older cores share one
    device between integrations, and removing it would remove theirs too.
    """
    device = device_registry.async_get(device_id)
    if device is None:
        return
    shared = getattr(device, "config_entries", set())
    if (
        not hasattr(device, "config_entry_id")
        and entry_id in shared
        and len(shared) > 1
    ):
        device_registry.async_update_device(device_id, remove_config_entry_id=entry_id)
    else:
        device_registry.async_remove_device(device_id)


async def async_remove_tracked_entity(call: ServiceCall):
    """Remove a client's tracker entity and its device by MAC address."""
    hass = call.hass
    mac = call.data.get("mac")
    if not mac:
        _LOGGER.error("No MAC address provided for removal.")
        return

    def _normalize_mac(m: str) -> str:
        """Normalize MAC into upper-case colon-separated format (AA:BB:CC:DD:EE:FF)."""
        raw = re.sub(r"[^0-9A-Fa-f]", "", m or "")
        raw = raw.upper()
        if len(raw) == 12:
            return ":".join(raw[i : i + 2] for i in range(0, 12, 2))
        return m.strip().upper()

    canonical_mac = _normalize_mac(mac)
    macs = {canonical_mac.lower()}
    coordinators = _client_coordinators(hass)
    if _would_come_back(coordinators, macs):
        raise HomeAssistantError(
            f"{canonical_mac} is still listed by the router, so it would be re-created."
            " Remove it after it leaves, or turn off Register New Devices first."
        )

    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    removed = False
    device_entries: dict[str, str | None] = {}

    for entity_id, entity in list(entity_registry.entities.items()):
        if entity.domain != "device_tracker" or entity.platform != DOMAIN:
            continue

        # The tracker unique_id is the MAC exactly as the router reported it.
        if _normalize_mac(entity.unique_id or "") == canonical_mac:
            if entity.device_id:
                device_entries[entity.device_id] = getattr(
                    entity, "config_entry_id", None
                )
            entity_registry.async_remove(entity_id)
            _LOGGER.info(
                "Removed tracked entity for MAC: %s (entity: %s)",
                canonical_mac,
                entity_id,
            )
            removed = True

    # Also a client device whose tracker entity is already gone.
    for entry in hass.config_entries.async_entries(DOMAIN):
        for device in dr.async_entries_for_config_entry(
            device_registry, entry.entry_id
        ):
            if (
                dr.CONNECTION_NETWORK_MAC,
                canonical_mac.lower(),
            ) in device.connections and not _is_router_device(device, entry.entry_id):
                device_entries[device.id] = entry.entry_id

    for device_id, entry_id in device_entries.items():
        if any(e.device_id == device_id for e in entity_registry.entities.values()):
            continue
        try:
            _remove_client_device(device_registry, device_id, entry_id)
        except Exception as ex:  # defensive: log but don't fail the service
            _LOGGER.debug("Failed removing device %s: %s", device_id, ex)
            continue
        _LOGGER.info("Removed device %s for MAC: %s", device_id, canonical_mac)
        removed = True

    if not removed:
        _LOGGER.warning("No entity found for MAC: %s", mac)
        raise HomeAssistantError(f"No entity found for MAC: {mac}")

    for coordinator in coordinators:
        coordinator.async_forget_devices(macs)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Let the user delete a client's device unless the next poll would re-create it."""
    if _is_router_device(device_entry, entry.entry_id):
        return False
    macs = {
        value.lower()
        for kind, value in device_entry.connections
        if kind == dr.CONNECTION_NETWORK_MAC
    }
    coordinators = _client_coordinators(hass)
    if _would_come_back(coordinators, macs):
        return False
    for coordinator in coordinators:
        coordinator.async_forget_devices(macs)
    return True

async def async_remove_unidentified_entities_service(call: ServiceCall):
    """Service to remove all device_tracker entities for this integration that have no unique_id."""
    hass = call.hass
    entity_registry = er.async_get(hass)
    removed = 0
    for entity_id, entity in entity_registry.entities.items():
        if entity.domain == "device_tracker" and not entity.unique_id:
            entity_registry.async_remove(entity_id)
            _LOGGER.info("Removed unidentified device_tracker entity: %s", entity_id)
            removed += 1
    if removed == 0:
        _LOGGER.info("No unidentified device_tracker entities found to remove.")
    else:
        _LOGGER.info("Removed %d unidentified device_tracker entities.", removed)


BUNDLE_MAX_AGE_SECONDS = 24 * 60 * 60


def _prune_old_bundles(hass: HomeAssistant) -> None:
    """Drop bundles older than a day.

    They accumulate in the configuration directory otherwise, and every one of
    them is a copy of the household's network. Only files this integration
    created are considered, by name, and symlinks are ignored.
    """
    directory = hass.config.path(BUNDLE_DIRNAME)
    try:
        names = os.listdir(directory)
    except OSError:
        return
    cutoff = time.time() - BUNDLE_MAX_AGE_SECONDS
    for name in names:
        if not name.startswith("export-") or not name.endswith(".json"):
            continue
        path = os.path.join(directory, name)
        try:
            if os.path.islink(path) or os.stat(path).st_mtime > cutoff:
                continue
            os.remove(path)
        except OSError:  # noqa: PERF203 - one bad file must not stop the sweep
            _LOGGER.debug("Support bundle: could not prune %s", name)


def _write_bundle(path: str, bundle: dict) -> None:
    """Write the bundle to disk. Blocking; call from the executor.

    Written 0600 inside its own directory rather than at default umask in the
    configuration root: on Supervised and HAOS installs that directory is
    exported to the whole LAN by the Samba add-on, and this is the most
    sensitive artifact the integration produces.
    """
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    # Never follow a link here. chmod and the write below would otherwise act
    # on whatever it points at, and the docstring's own scenario, a config
    # directory shared over Samba, is one where something else can create it.
    if os.path.islink(directory):
        raise HomeAssistantError(
            f"{BUNDLE_DIRNAME} is a symbolic link. Remove it and try again."
        )
    # Both mode arguments above are ignored when the target already exists, and
    # after the first export it always does. Set them explicitly.
    os.chmod(directory, 0o700)
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600
    )
    os.fchmod(descriptor, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(bundle, handle, indent=2, ensure_ascii=False)


async def async_export_support_bundle_service(call: ServiceCall) -> ServiceResponse:
    """Probe every known endpoint profile and describe what came back.

    This exists so a router model nobody owns can still be added: the reporter
    runs one service call and attaches the result, instead of being talked
    through browser devtools. Only structure is recorded (see support_shape),
    because these files end up in public issues.
    """
    hass = call.hass

    # Admin only. This is the same check async_register_admin_service performs,
    # done inline because that helper only accepts supports_response from HA
    # 2025.6: passing it on an older core raises TypeError inside
    # async_setup_entry and takes the entire integration down, presence
    # detection included. A service that needs a version floor to register is
    # not worth breaking every older installation for.
    # An empty user_id means an automation or script, which stays allowed.
    if call.context.user_id:
        user = await hass.auth.async_get_user(call.context.user_id)
        if user is None or not user.is_admin:
            raise Unauthorized(context=call.context)

    if not call.data.get("acknowledge_sensitive_data"):
        raise HomeAssistantError(
            "Set acknowledge_sensitive_data to true. The bundle describes "
            "your router's response structure, including the field and node "
            "names its firmware uses: have a look before sharing it."
        )

    host = call.data.get("host")
    _prune_old_bundles(hass)
    results: dict[str, dict] = {}

    # Snapshot the mapping: the walk below awaits for minutes and an entry
    # unload pops from this same dict, which would raise RuntimeError mid-probe.
    for entry_id, coordinator in list(hass.data[DOMAIN].items()):
        if entry_id == "yaml_config":
            continue
        client = getattr(coordinator, "client", None)
        if not client:
            continue
        if host and getattr(client, "host", None) != host:
            continue

        lock = getattr(coordinator, "_client_lock", None)
        if lock is not None:
            # Serialise against the coordinator's own poll: the client holds a
            # single session and the router drops it if two walks interleave.
            # The walk bounds itself with WALK_DEADLINE; an asyncio timeout here
            # would only release the lock while the worker thread kept going.
            async with lock:
                bundle = await hass.async_add_executor_job(build_bundle, client)
        else:
            bundle = await hass.async_add_executor_job(build_bundle, client)

        settings = getattr(coordinator, "settings_summary", None)
        if callable(settings):
            bundle["integration_settings"] = settings()

        if bundle.get("error") and not bundle.get("preauth"):
            # A failed login is the one case the pre-auth probes exist for, so
            # the file is written whenever they captured anything: it is the
            # only evidence a broken login can be reported with.
            results[client.host] = {"error": bundle["error"]}
            continue

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        # The filename must not carry the host: users attach the file by name
        # and a DDNS hostname would be disclosed before anyone opens it. A short
        # digest still separates two routers and still sorts.
        # Random, not derived from the host: the set of plausible router hosts
        # is small enough that a digest of one is a dictionary away from the
        # value it was meant to hide.
        export_id = secrets.token_hex(3)
        filename = os.path.join(BUNDLE_DIRNAME, f"export-{export_id}-{stamp}.json")
        path = hass.config.path(filename)
        await hass.async_add_executor_job(_write_bundle, path, bundle)

        probes = bundle.get("probes", {})
        results[client.host] = {
            "file": filename,
            "path": path,
            "reported": bundle.get("reported", {}),
            "probes_total": len(probes),
            "probes_ok": len([p for p in probes.values() if p.get("status") == 200]),
            "error": bundle.get("error"),
            # A slow router can burn the whole deadline before the walk starts,
            # which produced an empty file and reported no error at all.
            "truncated": bool(
                bundle.get("walk_truncated") or bundle.get("preauth_truncated")
            ),
        }
        _LOGGER.info("Support bundle written to %s", path)

    if results:
        return {
            "bundles": results,
            "note": (
                "No hostname, SSID, serial number, MAC address or IP address "
                "is collected. Field and node names are printed as your "
                "firmware supplies them, so open the file and have a look "
                "before attaching it to a public issue."
            ),
        }

    if not results:
        raise HomeAssistantError(
            "No ZTE router found to export a support bundle from"
            + (f" (host={host})" if host else "")
        )


def setup_services(hass):
    hass.services.async_register(
        DOMAIN,
        "reboot",
        async_reboot_service,
        schema=REBOOT_SERVICE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        "refresh",
        async_refresh_service,
        schema=REFRESH_SERVICE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        "remove_tracked_entity",
        async_remove_tracked_entity,
        schema=REMOVE_TRACKED_ENTITY_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        "remove_unidentified_entities",
        async_remove_unidentified_entities_service,
        schema=REMOVE_UNIDENTIFIED_SERVICE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        "export_support_bundle",
        async_export_support_bundle_service,
        schema=EXPORT_SUPPORT_BUNDLE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
