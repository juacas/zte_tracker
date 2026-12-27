from __future__ import annotations

import datetime
from os import error

"""ZTE router client with improved security and error handling."""

import base64
import hashlib
import json
import logging
import re
import time
from typing import Any
from urllib.parse import quote, urlencode
import warnings
import xml.etree.ElementTree as ET

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
import requests
from requests import Session
from requests.adapters import HTTPAdapter
from urllib3.exceptions import InsecureRequestWarning
from urllib3.util.retry import Retry

from ..const import DEFAULT_QUERY_ROUTER_DETAILS, DEFAULT_QUERY_WAN_STATUS

# Suppress InsecureRequestWarning only from urllib3 (not globally)
warnings.filterwarnings(
    "ignore", category=InsecureRequestWarning, module=r"urllib3\.connectionpool"
)

_LOGGER = logging.getLogger(__name__)

_MODELS = {
    "F6640": {
        "wlan_script": "wlan_client_stat_lua.lua",
        "wlan_id_element": "OBJ_WLAN_AD_ID",
        "lan_script": "accessdev_landevs_lua.lua",
        "lan_id_element": "OBJ_ACCESSDEV_ID",
        "type_first_request": "menuView",
        "type_main_request": "menuData",
        "tag_wan_status_view": "ethWanStatus&Menu3Location=0",
        "tag_wan_status_data": "wan_internetstatus_lua.lua&TypeUplink=2&pageType=1",
        "topo_data_tag": "topo_lua.lua",
        "default_scheme": "https",
    },
    "H288A": {
        "wlan_script": "accessdev_ssiddev_lua.lua",
        "wlan_id_element": "OBJ_ACCESSDEV_ID",
        "lan_script": "accessdev_landevs_lua.lua",
        "lan_id_element": "OBJ_ACCESSDEV_ID",
        "type_first_request": "menuView",
        "type_main_request": "menuData",
        "tag_wan_status_view": "ethWanStatus&Menu3Location=0",
        "tag_wan_status_data": "wan_internetstatus_lua.lua&TypeUplink=2&pageType=1",
        "default_scheme": "https",
    },    
    "H388X": {
        "wlan_script": "accessdev_ssiddev_lua.lua",
        "wlan_id_element": "OBJ_ACCESSDEV_ID",
        "lan_script": "accessdev_landevs_lua.lua",
        "lan_id_element": "OBJ_ACCESSDEV_ID",
        "type_first_request": "menuView",
        "type_main_request": "menuData",
        "tag_wan_status_view": "ethWanStatus&Menu3Location=0",
        "tag_wan_status_data": "wan_internet_lua.lua&TypeUplink=2&pageType=1",  # Reported in #44 wan_internetstatus_lua does not work on H388X
        "default_scheme": "https",
    },
    "E2631": {
        "wlan_script": "vue_client_data",
        "wlan_id_element": "OBJ_CLIENTS_ID",
        "lan_script": "localnet_lan_info_lua",
        "lan_id_element": "OBJ_LAN_INFO_ID",
        "type_first_request": "vueData",
        "type_main_request": "vueData",
        "tag_wan_status_view": "vue_home_device_data_no_update_sess",
        "tag_wan_status_data": "vue_mainwan_data",
        "default_scheme": "https",
    },
}

# Add synonyms
_MODELS["H169A"] = _MODELS["H288A"]
_MODELS["H168A"] = {
    **_MODELS["H288A"],
    "wlan_id_element": "OBJ_LOCALNETWORK_STATUS_ACCESSDEV_ID",
    "lan_id_element": "OBJ_LOCALNETWORK_STATUS_ACCESSDEV_ID",
}
_MODELS["F6645P"] = _MODELS["F6640"]
# H3600 V9 (Digi Spain, V9.0.0P12_DIGI): H288A endpoints, and the same
# two-step mesh topology as H6745V3 (topo_lua.lua lists the nodes, each
# agent's clients come from a second request, see _fetch_agent_clients).
_MODELS["H3600P"] = {
    **_MODELS["H288A"],
    "topo_data_tag": "topo_lua.lua",
    "topo_agent_clients": True,
}
_MODELS["H6645P"] = _MODELS["H288A"]
# ZTE H3640: shares H288A's endpoints but the WAN data tag
# wan_internetstatus_lua.lua&TypeUplink=2&pageType=1 is not served by
# recent H3640 firmwares - the router answers IF_ERRORSTR SessionTimeout.
# Re-login and retry does not help (the tag is missing, not the session,
# so the #75 retry path cannot recover either). The wan_internet_lua.lua
# variant works on those firmwares and returns the same
# ID_WAN_COMFIG/Instance XML shape - same override as H388X (#44).
_MODELS["H3640"] = {
    **_MODELS["H288A"],
    "tag_wan_status_data": "wan_internet_lua.lua&TypeUplink=2&pageType=1",
}
_MODELS["H6745"] = _MODELS["H288A"]
# Orange Espana Livebox 7 (ZTE firmware). LAN + WiFi hosts come together from
# the home-page data tag osp_home_lua.lua (node OBJ_ACCESSDEVEXT_ID), with no
# menuView step: requesting localNetStatus makes this firmware drop the session.
_MODELS["LIVEBOX7_ES"] = {
    **_MODELS["H288A"],
    "combined_devices_script": "osp_home_lua.lua",
    "combined_id_element": "OBJ_ACCESSDEVEXT_ID",
    "wlan_script": "osp_home_lua.lua",
    "wlan_id_element": "OBJ_ACCESSDEVEXT_ID",
    "lan_script": "osp_home_lua.lua",
    "lan_id_element": "OBJ_ACCESSDEVEXT_ID",
    "tag_wan_status_data": "wan_internetstatus_lua.lua&TypeUplink=2&pageType=1",
    "skip_wan_and_details": True,
    "default_scheme": "http",
}
_MODELS["E2631"] = _MODELS["E2631"]
_MODELS["SR7410"] = _MODELS["E2631"]
_MODELS["SR7110"] = _MODELS["E2631"]
# ZTE H2640: shares H288A's endpoints but the router verifies an
# unencrypted SHA256 hex digest in the reboot Check header, not RSA-encrypted.
# Also a VDSL/ADSL modem: WAN status via dsl_interface_status_lua.lua.
_MODELS["H2640"] = {
    **_MODELS["H288A"],
    "reboot_check_encrypted": False,
    "tag_wan_status_view": "dslWanStatus",
    "tag_wan_status_data": "dsl_interface_status_lua.lua",
    "wan_status_root": "OBJ_DSLINTERFACE_ID",
    "wan_status_kind": "dsl",
}
# ZTE F8748 (GPON ONT) - DIGI Portugal ISP unit, firmware V3.0.10P2N4.
# Defined as a distinct model (not a plain F6640 alias): it shares the F6640
# web-console endpoints, but this firmware also exposes WAN traffic counters
# (RxBytes/TxBytes/packets/errors) in wan_internetstatus_lua.lua. The
# "parse_wan_traffic" flag enables extracting those without assuming other
# F6640-family routers populate the same fields.
_MODELS["F8748"] = {
    **_MODELS["F6640"],
    "parse_wan_traffic": True,
}
# Distinct model, not a plain F6640 alias: only confirmed units expose GPON optical diagnostics, so tag_pon_optical_* stays opt-in per model.
_MODELS["F6600P"] = {
    **_MODELS["F6640"],
    "tag_pon_optical_view": "ponopticalinfo&Menu3Location=0",
    "tag_pon_optical_data": "optical_info_lua.lua",
}
_MODELS["F6745Q"] = _MODELS["F6600P"]
# H6745 V3 (Open Fiber / Italian firmware V3.0.0P9_IT). Same LAN/WLAN scripts
# as H288A, but the WAN status page is ethSfpWanStatus (ethWanStatus does not
# exist on this firmware) and wan_internet_lua.lua returns several instances,
# none named WAN_internet.
_MODELS["H6745V3"] = {
    **_MODELS["H288A"],
    "tag_wan_status_view": "ethSfpWanStatus&Menu3Location=0",
    "tag_wan_status_data": "wan_internet_lua.lua&TypeUplink=2&pageType=1",
    # wan_internet_lua.lua returns several instances, none named
    # WAN_internet, so pick the Connected one. Opt-in per model.
    "prefer_connected_wan": True,
    "tag_wan_traffic_data": "eth_sfp_interface_status_lua.lua",
    # topo_lua.lua lists only the mesh nodes here; each agent's clients come
    # from a second request, see _fetch_agent_clients (#135).
    "topo_data_tag": "topo_lua.lua",
    "topo_agent_clients": True,
}
# Distinct model, not a plain F6640 alias: only confirmed F680 units expose
# parental-control data in firewall_parentctrl_lua.lua, so probing and switch
# creation stay opt-in per model.
_MODELS["F680"] = {
    **_MODELS["F6640"],
    "tag_parentctrl_view": "parentCtrl&Menu3Location=0",
    "tag_parentctrl_data": "firewall_parentctrl_lua.lua",
}
# ZTE G5B (5G CPE, MC888x family): uses the JSON /goform/goform_get_cmd_process
# and /goform/goform_set_cmd_process API rather than Lua/XML menuData tags, and
# exposes detailed 5G NR and 4G LTE radio metrics.
_MODELS["G5B"] = {
    "api_type": "goform",
    "cellular_metrics": True,
    "default_scheme": "https",
}

_GOFORM_WAN_CMD = (
    "loginfo,network_type,network_provider_fullname,rplmn_num,network_rmcc,network_rmnc,"
    "network_simcard_roam,network_signalbar,wan_lte_ca,ppp_status,dhcp_wan_status,"
    "pppoe_status,static_wan_status,opms_wan_mode,opms_wan_auto_mode,"
    "wan_ipaddr,static_wan_ipaddr,ipv6_wan_ipaddr,"
    "flux_realtime_time,flux_realtime_tx_thrpt,flux_realtime_rx_thrpt,"
    "flux_monthly_rx_bytes,flux_monthly_tx_bytes,flux_monthly_time,"
    "realtime_tx_bytes,realtime_rx_bytes,"
    "network_cell_id,lte_pci,network_Z_PCI,wan_active_band,network_ZCELLINFO_band,"
    "wan_active_channel,network_Z_dl_earfcn,bandwidth,network_lte_ca_pcell_band,"
    "network_lte_ca_pcell_bandwidth,network_lte_ca_pcell_arfcn,"
    "network_lte_ca_scell_band,network_lte_ca_scell_bandwidth,lte_ca_scell_arfcn,"
    "network_lte_ca_scell_info,lte_multi_ca_scell_info,lte_multi_ca_scell_sig_info,"
    "network_lte_rsrp,lte_rsrq,network_sinr,lte_snr,lte_rssi,network_rssi,"
    "network_Z5g_CELL_ID,network_Z5g_PCI,nr5g_action_band,network_Z5g_CELLINFO_band,"
    "nr5g_action_channel,network_Z5g_dlEarfcn,nr5g_nsa_bandwidth,"
    "Z5g_rsrp,Z5g_rsrq,Z5g_SINR,Z5g_snr,Z5g_rssi,nr_multi_ca_scell_info"
)


_PUBLIC_KEY_4096_PEM = (
    "-----BEGIN PUBLIC KEY-----\n"
    "MIICIjANBgkqhkiG9w0BAQEFAAOCAg8AMIICCgKCAgEAwlo/vZBnSJ2MyJ0dbNcw\n"
    "DvzPqBN+O/BPvLX93GIJVSZmquJHD9X6Xn6VYeM9mRKzjEbXPlv73Dj/gjjtNj9j\n"
    "Tq2QVyW2Sd4ZkY9e3h1ALCCCfkbjnmSqedyrcvXriTeW+J65jhBje6lTJbafmC5q\n"
    "bGiItjt0OeOkT+Vb4S7hYPSWIjeYYBh+7Y/fg25Rt2a+RgC8dahvJ3ttB1LHXADr\n"
    "oCm6q7G+lpbRAlpC8jjc0rZdS0c6HcBoYgzW8vxjj2fTuFy3CZZTrpPyTv/C8K6B\n"
    "hjTnjRe6ocgFVyQ0RIYfx2hxSJcuauR57OzfMzlgFQv3RAXguDZtuVUFLO2sAiwL\n"
    "ELph3Acfy9Eh58SHcswZvsOSXY0JNb0XeRM9gxpntLRfM6TB7f9hYtYTDw5oKdyN\n"
    "BY+nnEa/IpBUjndGDrSs3Z4BxRbYcJEwkKQZkvw/5TpQYbkD6sTRVSlZPaXSjeCl\n"
    "0hsLCttqwJqRZcjbWXrINBYFw8PYE14Xr9BCyPgqocdQh7FgvasVgG6u5mLR1PBZ\n"
    "o4EFF/LdY0yvMG5rl9egBk1XD/UMayhRtmSQEUzYt3eEWLBbqJB6MbVJ2ygcv5EL\n"
    "ReDY0SWXw1PIEbHeP51A/MyB6kwSgZwdoQW3JiaPnGHMaE0NqfAYPNiGJLMsmvT/\n"
    "rNUI/8iSCW+WvSzx9tByUxsCAwEAAQ==\n"
    "-----END PUBLIC KEY-----"
)

_PUBLIC_KEY_2048_PEM = (
    "-----BEGIN PUBLIC KEY-----\n"
    "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAodPTerkUVCYmv28SOfRV\n"
    "7UKHVujx/HjCUTAWy9l0L5H0JV0LfDudTdMNPEKloZsNam3YrtEnq6jqMLJV4ASb\n"
    "1d6axmIgJ636wyTUS99gj4BKs6bQSTUSE8h/QkUYv4gEIt3saMS0pZpd90y6+B/9\n"
    "hZxZE/RKU8e+zgRqp1/762TB7vcjtjOwXRDEL0w71Jk9i8VUQ59MR1Uj5E8X3WIc\n"
    "fYSK5RWBkMhfaTRM6ozS9Bqhi40xlSOb3GBxCmliCifOJNLoO9kFoWgAIw5hkSIb\n"
    "GH+4Csop9Uy8VvmmB+B3ubFLN35qIa5OG5+SDXn4L7FeAA5lRiGxRi8tsWrtew8w\n"
    "nwIDAQAB\n"
    "-----END PUBLIC KEY-----"
)


class zteClient:
    """ZTE router client with improved security and reliability."""

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        model: str,
        verify_ssl: bool = False,
        query_wan_status: bool = DEFAULT_QUERY_WAN_STATUS,
        query_router_details: bool = DEFAULT_QUERY_ROUTER_DETAILS,
        scheme: str = "auto",
        mesh_topology: bool = False,
    ) -> None:
        """Initialize the client."""
        self.statusmsg: str | None = None
        # Action that returned an agent's clients, and the ones the topology page names (#135).
        self._agent_action: str | None = None
        self._page_actions: list[str] = []
        self.host = host
        self.username = username
        self.password = password
        # Flags to enable/disable optional router queries
        self.query_wan_status = bool(query_wan_status)
        self.query_router_details = bool(query_router_details)
        self.mesh_topology = bool(mesh_topology)
        self.session: Session | None = None
        self.login_data: dict[str, Any] | None = None
        self.status = "on"
        self.device_info: dict[str, Any] | None = None
        self.guid = int(time.time() * 1000)
        self.model = model
        self.paths = _MODELS[model]
        # Resolve scheme: "auto" uses model default, else user override
        if scheme == "auto":
            self.scheme = self.paths.get("default_scheme", "https")
        else:
            self.scheme = scheme
        self.base_url = f"{self.scheme}://{self.host}"
        self.verify_ssl = verify_ssl if self.scheme == "https" else False

    @staticmethod
    def get_models() -> list[str]:
        """Return the list of supported model keys."""
        return list(_MODELS.keys())

    @staticmethod
    def get_profiles() -> dict[str, dict[str, Any]]:
        """Return the distinct endpoint profiles behind the model list.

        Most model names are aliases of the same handful of profiles, and
        several share the same dict object. Deduplicate by identity so a caller
        that wants to walk every endpoint the client knows about, such as the
        support bundle, does each one once and gets a stable name for it.
        """
        profiles: dict[str, dict[str, Any]] = {}
        seen: set[int] = set()
        for name, paths in _MODELS.items():
            if id(paths) in seen:
                continue
            seen.add(id(paths))
            profiles[name] = paths
        return profiles

    def _is_goform(self) -> bool:
        """Return True when the configured model uses the ZTE goform JSON API."""
        return self.paths.get("api_type") == "goform"

    @staticmethod
    def _sha256_upper(value: str) -> str:
        """Return uppercase hexadecimal SHA-256 digest used by ZTE goform firmware."""
        return hashlib.sha256(value.encode("utf-8")).hexdigest().upper()

    def _goform_get(
        self, cmd: str, multi_data: bool = True, timeout: int = 10
    ) -> dict[str, Any]:
        """Execute a GET query against /goform/goform_get_cmd_process."""
        if not self.session:
            raise RuntimeError("Session not initialized")
        params: dict[str, Any] = {"isTest": "false", "cmd": cmd}
        if multi_data:
            params["multi_data"] = "1"
        params["_"] = str(self.get_guid())
        url = f"{self.base_url}/goform/goform_get_cmd_process?{urlencode(params)}"
        r = self.session.get(url, verify=self.verify_ssl, timeout=timeout)
        self.log_request(r)
        r.raise_for_status()
        return r.json()

    def _goform_set(
        self, data: dict[str, Any], timeout: int = 10
    ) -> dict[str, Any]:
        """Execute a POST command against /goform/goform_set_cmd_process."""
        if not self.session:
            raise RuntimeError("Session not initialized")
        url = f"{self.base_url}/goform/goform_set_cmd_process"
        payload = {"isTest": "false", **data}
        r = self.session.post(
            url, data=payload, verify=self.verify_ssl, timeout=timeout
        )
        self.log_request(r)
        r.raise_for_status()
        return r.json()

    def _goform_compute_ad(self) -> str:
        """Compute the AD verification digest required by authenticated goform POSTs."""
        login_data = self.login_data or {}
        rd0 = login_data.get("rd0")
        rd1 = login_data.get("rd1")
        if rd0 is None or rd1 is None:
            ver = self._goform_get(
                "Language,cr_version,wa_inner_version", multi_data=True
            )
            rd0 = str(ver.get("wa_inner_version") or "")
            rd1 = str(ver.get("cr_version") or "")
        rd_resp = self._goform_get("RD", multi_data=False)
        rd = str(rd_resp.get("RD") or "")
        return self._sha256_upper(self._sha256_upper(f"{rd0}{rd1}") + rd)

    def _setup_session(self) -> None:
        """Set up HTTP session with retry strategy and security settings."""
        self.session = Session()

        # Set up retry strategy
        retry_strategy = Retry(
            total=0,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504],
        )

        adapter = HTTPAdapter(max_retries=retry_strategy)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

        # Set headers
        self.session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "DNT": "1",
            }
        )

        if self._is_goform():
            # Goform CPE firmware returns empty strings if Referer is absent,
            # and direct LAN requests should not be routed via env HTTP proxies.
            self.session.trust_env = False
            self.session.headers.update(
                {
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": f"{self.base_url}/index.html",
                }
            )
            return

        if self.mesh_topology:
            # Mesh topology requires browser-like session initialization:
            # 1. Page load to set cookies (_TESTCOOKIESUPPORT / SID)
            # 2. XHR headers for subsequent API calls
            # Without this, topology endpoint returns SessionTimeout.
            try:
                self.session.get(
                    f"{self.base_url}/", verify=self.verify_ssl, timeout=10
                )
            except Exception:
                pass  # Best-effort; login will fail later if unreachable

            self.session.headers.update(
                {
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": f"{self.base_url}/",
                }
            )

    def _login_goform(self) -> bool:
        """Authenticate against ZTE goform JSON API (e.g. G5B)."""
        try:
            if self.login_data is not None and self.session is not None:
                if self.login_data.get("login_need_refresh") == 0:
                    try:
                        info = self._goform_get("loginfo", multi_data=False)
                        if str(info.get("loginfo") or "").lower() == "ok":
                            _LOGGER.debug("Already logged in (goform), session active.")
                            return True
                    except Exception:
                        pass

            if self.session is None:
                self._setup_session()
            try:
                ver_info = self._goform_get(
                    "Language,cr_version,wa_inner_version", multi_data=True
                )
            except requests.exceptions.ConnectionError:
                self.statusmsg = f"Cannot connect to router at {self.host}. Please check network and address."
                return False
            except requests.exceptions.Timeout:
                self.statusmsg = f"Connection to router at {self.host} timed out."
                return False
            except Exception as e:
                self.statusmsg = f"Error getting router version info: {e}"
                return False

            rd0 = str(ver_info.get("wa_inner_version") or "")
            rd1 = str(ver_info.get("cr_version") or "")

            try:
                ld_info = self._goform_get("LD", multi_data=False)
            except requests.exceptions.ConnectionError:
                self.statusmsg = (
                    f"Cannot connect to router at {self.host} (login token)."
                )
                return False
            except requests.exceptions.Timeout:
                self.statusmsg = (
                    f"Connection to router at {self.host} timed out (login token)."
                )
                return False
            except Exception as e:
                self.statusmsg = f"Error getting login token: {e}"
                return False

            ld = str(ld_info.get("LD") or "")
            if not ld:
                self.statusmsg = "Empty login_token received from router."
                return False

            password_param = self._sha256_upper(
                self._sha256_upper(self.password) + ld
            )
            try:
                res = self._goform_set(
                    {
                        "goformId": "LOGIN",
                        "user": self.username,
                        "password": password_param,
                    }
                )
            except requests.exceptions.ConnectionError:
                self.statusmsg = (
                    f"Cannot connect to router at {self.host} (login entry)."
                )
                return False
            except requests.exceptions.Timeout:
                self.statusmsg = (
                    f"Connection to router at {self.host} timed out (login entry)."
                )
                return False
            except Exception as e:
                self.statusmsg = f"Error during login entry: {e}"
                return False

            result = str(res.get("result", ""))
            if result in ("0", "4"):
                self.login_data = {
                    "login_need_refresh": 0,
                    "rd0": rd0,
                    "rd1": rd1,
                    "result": result,
                }
                self.status = "on"
                self.statusmsg = "Login successful."
                return True

            self.login_data = None
            if result == "2":
                self.statusmsg = "Login denied: Another user is currently logged in."
                return False
            if result in ("1", "3"):
                try:
                    lock_info = self._goform_get(
                        "psw_fail_num_str,login_lock_time", multi_data=True
                    )
                    lock_time = int(lock_info.get("login_lock_time") or 0)
                except Exception:
                    lock_time = 0
                if lock_time > 0:
                    self.statusmsg = f"Router is locked for {lock_time} seconds: Too many login errors."
                else:
                    self.statusmsg = "Login denied: Bad password"
                return False

            self.statusmsg = f"Login denied: code {result}"
            return False
        except Exception as e:
            self.statusmsg = f"Failed login: {e}"
            _LOGGER.error(self.statusmsg)
            self.login_data = None
            if self.session:
                self.session.close()
                self.session = None
            return False

    def login(self) -> bool:
        """Login procedure using ZTE challenge. Returns True if successful, False otherwise. Sets statusmsg for error reporting."""
        if self._is_goform():
            return self._login_goform()
        try:
            # Check if we are logged in already.
            if self.login_data is not None and self.session is not None:
                if self.login_data.get("login_need_refresh") == 0:
                    _LOGGER.debug("Already logged in, no need to refresh.")
                    return True

            self._setup_session()
            # Step1: Get session token
            try:
                session_token = self.get_session_token()
            except requests.exceptions.ConnectionError:
                self.statusmsg = f"Cannot connect to router at {self.host}. Please check network and address."
                return False
            except requests.exceptions.Timeout:
                self.statusmsg = f"Connection to router at {self.host} timed out."
                return False
            except Exception as e:
                self.statusmsg = f"Error getting session token: {e}"
                return False

            # Step2: Query for login token
            try:
                r = self.session.get(
                    f"{self.base_url}/?_type=loginData&_tag=login_token&_={self.get_guid()}",
                    verify=self.verify_ssl,
                    timeout=10,
                )
                self.log_request(r)
                r.raise_for_status()
            except requests.exceptions.ConnectionError:
                self.statusmsg = (
                    f"Cannot connect to router at {self.host} (login token)."
                )
                return False
            except requests.exceptions.Timeout:
                self.statusmsg = (
                    f"Connection to router at {self.host} timed out (login token)."
                )
                return False
            except Exception as e:
                self.statusmsg = f"Error getting login token: {e}"
                return False

            # Parse XML response
            try:
                xml_response = self._parse_response(r.content)
                if xml_response.tag != "ajax_response_xml_root":
                    self.statusmsg = (
                        f"Unexpected response format from router: {xml_response.tag}"
                    )
                    return False
                login_token = xml_response.text
                if not login_token:
                    self.statusmsg = "Empty login_token received from router."
                    return False
            except Exception as e:
                self.statusmsg = f"Error parsing login token XML: {e}"
                return False

            # Step3: Login entry
            pass_hash = self.password + login_token
            password_param = hashlib.sha256(pass_hash.encode()).hexdigest()
            try:
                r = self.session.post(
                    f"{self.base_url}/?_type=loginData&_tag=login_entry",
                    verify=self.verify_ssl,
                    timeout=10,
                    data={
                        "action": "login",
                        "Password": password_param,
                        "Username": self.username,
                        "_sessionTOKEN": session_token,
                    },
                )
                self.log_request(r)
                r.raise_for_status()
                self.login_data = r.json()
            except requests.exceptions.ConnectionError:
                self.statusmsg = (
                    f"Cannot connect to router at {self.host} (login entry)."
                )
                return False
            except requests.exceptions.Timeout:
                self.statusmsg = (
                    f"Connection to router at {self.host} timed out (login entry)."
                )
                return False
            except Exception as e:
                self.statusmsg = f"Error during login entry: {e}"
                return False

            # Handle refresh requirement
            if self.login_data.get("login_need_refresh") == 1:
                _LOGGER.debug("Login refresh required")
                if self.mesh_topology:
                    try:
                        self.session.get(
                            f"{self.base_url}/",
                            verify=self.verify_ssl,
                            timeout=10,
                        )
                    except Exception:
                        pass  # Best-effort reload
            # Check for error messaging.
            if self.login_data.get("lockingTime", 0) == -1:
                self.statusmsg = f"Router is locked: {self.login_data.get('loginErrMsg', 'Unknown error')}"
                return False
            if self.login_data.get("lockingTime", 0) > 0:
                self.statusmsg = f"Router is locked for {self.login_data.get('lockingTime', 0)} seconds: Too many login errors."
                return False

            # Detect login denied due to bad username or password
            if (
                self.login_data is not None
                and "loginErrMsg" in self.login_data
                and self.login_data["loginErrMsg"]
                and "password" in self.login_data["loginErrMsg"].lower()
            ):
                self.statusmsg = f"Login denied: {self.login_data['loginErrMsg']}"
                return False

            self.statusmsg = "Login successful."
            return True
        except Exception as e:
            self.statusmsg = f"Failed login: {e}"
            _LOGGER.error(self.statusmsg)
            self.login_data = None
            if self.session:
                self.session.close()
                self.session = None
            return False

    def get_guid(self) -> int:
        """Get next GUID for requests."""
        guid = self.guid
        self.guid += 1
        return guid

    def get_session_token(self) -> str:
        """Get session token from router."""
        if not self.session:
            raise RuntimeError("Session not initialized")

        r = self.session.get(
            f"{self.base_url}/?_type=loginData&_tag=login_entry",
            verify=self.verify_ssl,
            timeout=10,
        )
        self.log_request(r)
        r.raise_for_status()

        self.status = "on"
        device_info = r.json()

        if device_info.get("lockingTime", 1) != 0 or not device_info.get("sess_token"):
            raise ValueError("Device is locked or session token unavailable")

        return device_info["sess_token"]

    def logout(self) -> None:
        """Logout from router."""
        try:
            # Check if we are logged in.
            if self.login_data is None or not self.session:
                return

            if self._is_goform():
                ad = self._goform_compute_ad()
                self._goform_set({"goformId": "LOGOUT", "AD": ad})
                _LOGGER.debug("Logged out successfully (goform)")
                return

            r = self.session.post(
                f"{self.base_url}?_type=loginData&_tag=logout_entry",
                data={"IF_LogOff": "1"},
                verify=self.verify_ssl,
                timeout=10,
            )
            self.log_request(r)
            r.raise_for_status()
            _LOGGER.debug("Logged out successfully")

        except Exception as e:
            _LOGGER.error("Failed to logout: %s", e)
        finally:
            if self.session:
                self.session.close()
                self.session = None
            self.login_data = None

    def _get_combined_devices(self) -> list[dict[str, Any]] | None:
        """Livebox 7 (ES): one request returns LAN and WiFi hosts."""
        try:
            if not self.session:
                raise RuntimeError("Session not initialized")
            tag = self.paths["combined_devices_script"]
            url = f"{self.base_url}/?_type=menuData&_tag={tag}&_={self.get_guid()}"
            r = self.session.get(url, verify=self.verify_ssl, timeout=15)
            self.log_request(r)
            r.raise_for_status()
            if self._parse_response(r.text).findtext("IF_ERRORSTR") == "SessionTimeout":
                # Load the home page like the browser does, then retry once.
                self.session.get(f"{self.base_url}/", verify=self.verify_ssl, timeout=15)
                r = self.session.get(
                    f"{self.base_url}/?_type=menuData&_tag={tag}&_={self.get_guid()}",
                    verify=self.verify_ssl,
                    timeout=15,
                )
                self.log_request(r)
                r.raise_for_status()
            devices = self.parse_devices(r.text, self.paths["combined_id_element"], "WLAN")
            for dev in devices:
                if str(dev.get("Port", "")).upper().startswith("LAN"):
                    dev["NetworkType"] = "LAN"
            self.statusmsg = "OK"
            return devices
        except Exception as e:
            self.statusmsg = f"Failed to get devices: {e}"
            _LOGGER.error(self.statusmsg)
            return None

    def get_devices_response(self) -> list[dict[str, Any]] | None:
        """Get the list of devices with connection reuse optimization."""
        if self.paths.get("combined_devices_script"):
            return self._get_combined_devices()
        try:
            lan_devices = self.get_lan_devices()
            wifi_devices = self.get_wifi_devices()

            if lan_devices is None and wifi_devices is None:
                return None

            devices: list[dict[str, Any]] = []
            if lan_devices:
                devices.extend(lan_devices)
            if wifi_devices:
                devices.extend(wifi_devices)

            return devices

        except Exception as e:
            _LOGGER.error("Error getting device response: %s", e)
            return None

    def _get_goform_hostname_map(self) -> dict[str, str]:
        """Fetch user-customized MAC -> hostname overrides on goform routers."""
        custom_names: dict[str, str] = {}
        try:
            resp = self._goform_get("hostNameList", multi_data=False)
            entries = resp.get("devices") or resp.get("hostNameList") or []
            if isinstance(entries, list):
                for item in entries:
                    if isinstance(item, dict):
                        mac = str(item.get("mac") or "").strip().upper()
                        name = str(item.get("hostname") or "").strip()
                        if mac and name and name != "--":
                            custom_names[mac] = name
            elif isinstance(entries, str):
                for part in entries.split(";"):
                    if "," in part:
                        mac_raw, name_raw = part.split(",", 1)
                        mac = mac_raw.strip().upper()
                        name = name_raw.strip()
                        if mac and name and name != "--":
                            custom_names[mac] = name
        except Exception as ex:
            _LOGGER.debug("Could not fetch goform hostNameList: %s", ex)
        return custom_names

    @staticmethod
    def _clean_goform_hostname(raw_name: Any, mac: str, custom_map: dict[str, str]) -> str:
        """Resolve a goform station hostname, preferring custom_map and dropping '--'."""
        if mac in custom_map:
            return custom_map[mac]
        name = str(raw_name or "").strip()
        if name in ("--", "unknown", "Unknown"):
            return ""
        return name

    def _get_lan_devices_goform(self) -> list[dict[str, Any]] | None:
        """Fetch connected LAN devices via goform lan_station_list."""
        try:
            if not self.session:
                raise RuntimeError("Session not initialized")
            data = self._goform_get("lan_station_list", multi_data=False)
            custom_map = self._get_goform_hostname_map()
            raw_list = data.get("lan_station_list") or []
            devices: list[dict[str, Any]] = []
            if isinstance(raw_list, list):
                for item in raw_list:
                    if not isinstance(item, dict):
                        continue
                    mac = str(item.get("mac_addr") or "").strip().upper()
                    if not mac:
                        continue
                    devices.append(
                        {
                            "Active": True,
                            "IconType": None,
                            "NetworkType": "LAN",
                            "MACAddress": mac,
                            "IPAddress": str(item.get("ip_addr") or "").strip(),
                            "HostName": self._clean_goform_hostname(
                                item.get("hostname"), mac, custom_map
                            ),
                            "Port": "LAN",
                            "LinkTime": str(item.get("connect_time") or "").strip(),
                            "ConnectTime": "",
                        }
                    )
            self.statusmsg = "OK"
            return devices
        except Exception as e:
            self.statusmsg = f"Failed to get LAN devices: {e}"
            _LOGGER.error(self.statusmsg)
            return None

    def _request_localnet_context(self) -> None:
        """Ask for the localNetStatus view that prepares the session for the device tables.

        Not every firmware serves this tag (SR7110/E2631 answer 404, #137) while the device tables themselves are still served, so an HTTP error here is not fatal: the table request that follows reports any real failure.
        """
        if not self.session:
            raise RuntimeError("Session not initialized")
        try:
            r = self.session.get(
                f"{self.base_url}/?_type={self.paths['type_first_request']}&_tag=localNetStatus&_={self.get_guid()}",
                verify=self.verify_ssl,
                timeout=10,
            )
            self.log_request(r)
            r.raise_for_status()
        except requests.exceptions.HTTPError as exc:
            _LOGGER.debug(
                "localNetStatus context request failed (%s); requesting the device table directly",
                exc,
            )

    def get_lan_devices(self) -> list[dict[str, Any]] | None:
        """Get the list of devices connected to the LAN ports."""
        if self._is_goform():
            return self._get_lan_devices_goform()
        try:
            if not self.session:
                raise RuntimeError("Session not initialized")

            self._request_localnet_context()

            # Main request for LAN devices
            lan_request = f"{self.base_url}/?_type={self.paths['type_main_request']}&_tag={self.paths['lan_script']}&_={self.get_guid()}"
            r = self.session.get(lan_request, verify=self.verify_ssl, timeout=10)
            self.log_request(r)
            r.raise_for_status()

            devices = self.parse_devices(r.text, self.paths["lan_id_element"], "LAN")
            self.statusmsg = "OK"
            return devices

        except Exception as e:
            self.statusmsg = f"Failed to get LAN devices: {e}"
            _LOGGER.error(self.statusmsg)
            return None

    def _get_wifi_devices_goform(self) -> list[dict[str, Any]] | None:
        """Fetch connected WiFi devices via goform station_list."""
        try:
            if not self.session:
                raise RuntimeError("Session not initialized")
            data = self._goform_get("station_list", multi_data=False)
            custom_map = self._get_goform_hostname_map()
            raw_list = data.get("station_list") or []
            devices: list[dict[str, Any]] = []
            if isinstance(raw_list, list):
                for item in raw_list:
                    if not isinstance(item, dict):
                        continue
                    mac = str(item.get("mac_addr") or "").strip().upper()
                    if not mac:
                        continue
                    iface = str(item.get("interfacetype") or "").strip()
                    if any(b in iface for b in ("3", "4", "6")):
                        port = "5GHz"
                    elif iface:
                        port = "2.4GHz"
                    else:
                        port = "WLAN"
                    devices.append(
                        {
                            "Active": True,
                            "IconType": None,
                            "NetworkType": "WLAN",
                            "MACAddress": mac,
                            "IPAddress": str(item.get("ip_addr") or "").strip(),
                            "HostName": self._clean_goform_hostname(
                                item.get("hostname"), mac, custom_map
                            ),
                            "Port": port,
                            "LinkTime": str(item.get("connect_time") or "").strip(),
                            "ConnectTime": "",
                        }
                    )
            self.statusmsg = "OK"
            return devices
        except Exception as e:
            self.statusmsg = f"Failed to get WiFi devices: {e}"
            _LOGGER.error(self.statusmsg)
            return None

    def get_wifi_devices(self) -> list[dict[str, Any]] | None:
        """Get the list of devices connected to the wifi."""
        if self._is_goform():
            return self._get_wifi_devices_goform()
        try:
            if not self.session:
                raise RuntimeError("Session not initialized")

            # Since we might have already called the menu view for LAN,
            # we can try to skip it for efficiency, but keep it for safety
            try:
                # Try direct request first
                wlan_request = f"{self.base_url}/?_type={self.paths['type_main_request']}&_tag={self.paths['wlan_script']}&_={self.get_guid()}"
                r = self.session.get(wlan_request, verify=self.verify_ssl, timeout=10)
                r.raise_for_status()
                if self._parse_response(r.text).findtext("IF_ERRORSTR") == "SessionTimeout":
                    # HTTP 200 with a SessionTimeout error body means the
                    # WLAN tag was not advertised by a view in this session.
                    # Compare the parsed IF_ERRORSTR, not a substring of the
                    # whole body, so a hostname like "SessionTimeout-pc" is
                    # not mistaken for an error. Treat it as a failure so the
                    # localNetStatus fallback below runs.
                    raise RuntimeError("WLAN view not advertised; falling back")
            except Exception as exc:
                # Fallback to full setup if direct request fails
                _LOGGER.debug(
                    "WLAN direct request failed (%s); falling back to localNetStatus view",
                    exc,
                )
                self._request_localnet_context()

                wlan_request = f"{self.base_url}/?_type={self.paths['type_main_request']}&_tag={self.paths['wlan_script']}&_={self.get_guid()}"
                r = self.session.get(wlan_request, verify=self.verify_ssl, timeout=10)
                r.raise_for_status()

            self.log_request(r)
            devices = self.parse_devices(r.text, self.paths["wlan_id_element"], "WLAN")
            self.statusmsg = "OK"
            return devices

        except Exception as e:
            self.statusmsg = f"Failed to get WiFi devices: {e}"
            _LOGGER.error(self.statusmsg)
            return None

    def _try_topology(self) -> list[dict[str, Any]] | None:
        """Fetch all devices via the mesh topology endpoint.

        Uses the existing session to navigate to the topology page
        (menuView mmTopology) and fetch device data (menuData
        topo_lua.lua).  Requires ``mesh_topology=True`` so that
        ``_setup_session()`` performed the initial page load and set
        browser-like XHR headers.

        Includes a circuit breaker: disables topology after 3
        consecutive failures, resets after 5-minute cooldown.
        """
        topo_tag = self.paths.get("topo_data_tag")
        if not topo_tag:
            return None

        # Circuit breaker
        failures = getattr(self, "_topo_failures", 0)
        if failures >= 3:
            import time as _time

            last_fail = getattr(self, "_topo_last_fail", 0)
            if _time.time() - last_fail < 300:
                return None
            failures = 0
            self._topo_failures = 0

        if self.session:
            return self._fetch_topology_inline(topo_tag, failures)
        else:
            return None

    def _fetch_topology_inline(
        self, topo_tag: str, failures: int
    ) -> list[dict[str, Any]] | None:
        """Fetch topology using the existing session (no extra login).

        Navigates to the topology page via menuView, then fetches the
        topology data — exactly as the browser does when switching tabs.
        """
        try:
            # Navigate to topology context (like clicking "Topology" tab)
            view = self.session.get(
                f"{self.base_url}/?_type=menuView&_tag=mmTopology"
                f"&Menu3Location=0&_={self.get_guid()}",
                verify=self.verify_ssl,
                timeout=10,
            )
            if self.paths.get("topo_agent_clients"):
                self._page_actions = self.agent_actions_in(view.text)[:3]
                _LOGGER.debug(
                    "Topology page actions: %s", self.all_actions_in(view.text)
                )

            r = self.session.get(
                f"{self.base_url}/?_type=menuData&_tag={topo_tag}"
                f"&_={self.get_guid()}",
                verify=self.verify_ssl,
                timeout=10,
            )
            self.log_request(r)

            text = r.text
            if "SessionTimeout" in text or "<html" in text[:500].lower():
                _LOGGER.debug("Topology inline: error response (len=%d)", len(text))
                self._topo_failures = failures + 1
                self._topo_last_fail = time.time()
                return None

            data = json.loads(text)
            if self.paths.get("topo_agent_clients"):
                devices = self._fetch_agent_clients(topo_tag, data)
            else:
                devices = self._parse_topology_json(data)
            # Agents that answered with no clients are a valid, empty result
            if devices or (devices is not None and self.paths.get("topo_agent_clients")):
                _LOGGER.info("Topology returned %d mesh devices (inline)", len(devices))
                self._topo_failures = 0
                self.statusmsg = "OK"
                return devices

            _LOGGER.debug("Topology inline: valid JSON but no devices")
            self._topo_failures = failures + 1
            self._topo_last_fail = time.time()
            return None

        except json.JSONDecodeError:
            _LOGGER.debug("Topology inline: non-JSON response")
            self._topo_failures = failures + 1
            self._topo_last_fail = time.time()
            return None
        except Exception as ex:
            _LOGGER.debug("Topology inline failed: %s", ex)
            self._topo_failures = failures + 1
            self._topo_last_fail = time.time()
            return None

    _OUTLINE_KEYS = re.compile(
        r"^(?:lan|master|wlan[256]G|controllerData|agentlay\d|IF_ERROR(?:STR|TYPE|ID|PARAM))$"
    )
    _OUTLINE_ENUM = re.compile(r"^[A-Za-z0-9_.+-]{1,16}$")

    @staticmethod
    def _json_outline(value: Any, depth: int = 2) -> Any:
        """Shape of a JSON value for the debug log: known keys and types, no client data.

        Other keys are only counted (a reply can be keyed by MAC or hostname).
        ``IF_ERROR*`` values are shown when short and plain, so a refusal reads as one.
        """
        if isinstance(value, dict):
            if depth <= 0:
                return f"dict[{len(value)}]"
            out: dict[str, Any] = {}
            other = 0
            for k, v in value.items():
                if not zteClient._OUTLINE_KEYS.match(str(k)):
                    other += 1
                elif str(k).startswith("IF_ERROR") and isinstance(v, (str, int)):
                    text = str(v)
                    out[str(k)] = text if zteClient._OUTLINE_ENUM.match(text) else "str"
                else:
                    out[str(k)] = zteClient._json_outline(v, depth - 1)
            if other:
                out["+other_keys"] = other
            return out
        if isinstance(value, list):
            return f"list[{len(value)}]"
        return type(value).__name__

    # Read-only names only: the page also has write actions (SET_ALIAS) that must never be tried.
    _AGENT_ACTION_RE = re.compile(r"ParentID=[^;\n]{0,80}?&Action=(Get[A-Za-z0-9_]+)")
    _AGENT_ACTION_DEFAULTS = ("GetPopData", "GetTopoData")

    _ANY_ACTION_RE = re.compile(r"[&?]Action=([A-Za-z_]\w{0,40})")

    @classmethod
    def all_actions_in(cls, page: Any) -> list[str]:
        """Every Action name the page mentions, for the log and the bundle only."""
        if not isinstance(page, str):
            return []
        return list(dict.fromkeys(cls._ANY_ACTION_RE.findall(page)))[:15]

    @classmethod
    def agent_actions_in(cls, page: Any) -> list[str]:
        """Action names the topology page itself sends together with a ParentID."""
        if not isinstance(page, str):
            return []
        return list(dict.fromkeys(cls._AGENT_ACTION_RE.findall(page)))

    def _agent_action_candidates(self) -> list[str]:
        """The action that worked last, then the page's own, then the known ones."""
        ordered = [
            self._agent_action,
            *self._page_actions,
            *self._AGENT_ACTION_DEFAULTS,
        ]
        return list(dict.fromkeys(a for a in ordered if a))

    def _request_agent_sections(
        self, topo_tag: str, agent_mac: str
    ) -> dict[str, Any] | None:
        """Ask for one agent's clients; the sections dict, or None.

        The router answers an action it does not know with the plain topology
        (#135: HTTP 200 with none of the expected sections), so each candidate
        action is tried until one returns client sections, and that one is
        remembered. A session error is retried once after re-opening the
        topology page, the way the Web UI reaches it. Each failure logs what
        the router sent instead.
        """
        session_error = False
        for attempt in (1, 2):
            if attempt == 2:
                if not session_error:
                    break
                self.session.get(
                    f"{self.base_url}/?_type=menuView&_tag=mmTopology"
                    f"&Menu3Location=0&_={self.get_guid()}",
                    verify=self.verify_ssl,
                    timeout=10,
                )
            for action in self._agent_action_candidates():
                r = self.session.get(
                    f"{self.base_url}/?_type=menuData&_tag={topo_tag}"
                    f"&ParentID={quote(agent_mac, safe=':')}&Action={action}"
                    f"&_={self.get_guid()}",
                    verify=self.verify_ssl,
                    timeout=10,
                )
                self.log_request(r)
                text = r.text
                if "SessionTimeout" in text or "<html" in text[:500].lower():
                    _LOGGER.debug(
                        "Topology agent clients (try %d, %s): error response, %d bytes",
                        attempt,
                        action,
                        len(text),
                    )
                    if "SessionTimeout" in text:
                        session_error = True
                        break
                    continue
                try:
                    sections = json.loads(text)
                except json.JSONDecodeError:
                    _LOGGER.debug(
                        "Topology agent clients (try %d, %s): non-JSON, %d bytes, starts %r",
                        attempt,
                        action,
                        len(text),
                        text[:1],
                    )
                    continue
                if isinstance(sections, dict) and any(
                    k in sections for k in ("lan", "wlan2G", "wlan5G")
                ):
                    if action != self._agent_action:
                        _LOGGER.info("Mesh agent clients are read with Action=%s", action)
                        self._agent_action = action
                    return sections
                _LOGGER.debug(
                    "Topology agent clients (try %d, %s): unexpected response, "
                    "status %s, %d bytes, %s",
                    attempt,
                    action,
                    r.status_code,
                    len(text),
                    self._json_outline(sections),
                )
        return None

    @staticmethod
    def mesh_agents(data: dict) -> list[dict[str, Any]]:
        """The agent nodes of a ``topo_lua.lua`` answer, layer by layer.

        H6745V3 sends each ``agentlayN`` as a list. H3600P sends it as a dict
        keyed by instance, with ``MGET_INST_NUM`` next to the agents, like the
        client sections::

            "agentlay1": {"<inst>": {"MacAddr": ..., ...}, "MGET_INST_NUM": 1}
        """
        agents: list[dict[str, Any]] = []
        for key in sorted(data):
            if not key.startswith("agentlay"):
                continue
            layer = data[key]
            if isinstance(layer, dict):
                layer = list(layer.values())
            if not isinstance(layer, list):
                continue
            agents.extend(
                agent
                for agent in layer
                if isinstance(agent, dict) and agent.get("MacAddr")
            )
        return agents

    def _fetch_agent_clients(
        self, topo_tag: str, data: dict
    ) -> list[dict[str, Any]] | None:
        """Fetch the clients of every mesh agent (H6745V3, #135).

        ``topo_lua.lua`` answers ``controllerData`` plus ``agentlay1``,
        ``agentlay2``, ... with one entry per agent and no clients. Each agent
        is then asked for its own clients, as the Web UI does::

            topo_lua.lua&ParentID=<agent MAC>&Action=<name the page uses>
            -> {"lan": {...}, "wlan2G": {...}, "wlan5G": {...}, "master": {...}}

        Returns None unless every agent answered, so a failed agent never
        leaves its clients labelled as the controller's.
        """
        controller = data.get("controllerData")
        controller_name = (
            controller.get("DeviceName") if isinstance(controller, dict) else None
        ) or "Controller"

        agents = self.mesh_agents(data)
        if not agents:
            return None

        _LOGGER.debug(
            "Topology: %d agent(s): %s",
            len(agents),
            [a.get("DeviceName") or a.get("instID") for a in agents],
        )

        devices: list[dict[str, Any]] = []
        for agent in agents:
            agent_mac = str(agent["MacAddr"])
            sections = self._request_agent_sections(topo_tag, agent_mac)
            if sections is None:
                return None
            node = agent.get("DeviceName") or agent.get("instID") or agent_mac

            for section, network_type, default_access in (
                ("lan", "LAN", "0"),
                ("wlan2G", "WLAN", "1"),
                ("wlan5G", "WLAN", "2"),
            ):
                clients = sections.get(section)
                if not isinstance(clients, dict):
                    continue
                for entry in clients.values():
                    # MGET_INST_NUM and other non-client entries are not dicts
                    if not isinstance(entry, dict) or not entry.get("MacAddr"):
                        continue
                    devices.append(
                        {
                            "MACAddress": str(entry["MacAddr"]).upper(),
                            "HostName": entry.get("HostName", ""),
                            "IPAddress": entry.get("IpAddr", ""),
                            "Active": True,
                            "IconType": "",
                            "NetworkType": network_type,
                            "_AccessType": str(entry.get("AccessType", default_access)),
                            "Port": entry.get("Essid", ""),
                            "LinkTime": "",
                            "ConnectTime": "",
                            "MeshNode": node,
                            "_MeshOverlay": True,
                            "_ControllerNode": controller_name,
                        }
                    )

        return devices

    def _parse_topology_json(self, data: dict) -> list[dict[str, Any]] | None:
        """Parse mesh topology JSON into the standard device list format.

        Expected JSON structure from ``topo_lua.lua``::

            {
              "slave": [{"instID": "MESH.AGENT1", ...}],
              "master": {"instID": "MESH.CONTROLLER", ...},
              "ad": {
                "1": {"parent": "...", "MacAddr": "...", "IpAddr": "...",
                      "HostName": "...", "AccessType": "0|1|2"},
                "MGET_INST_NUM": 30
              }
            }

        AccessType: ``"0"`` = LAN, ``"1"`` = 2.4 GHz WiFi, ``"2"`` = 5 GHz WiFi.
        """
        ad = data.get("ad")
        if not ad or not isinstance(ad, dict):
            return None

        # Build mesh-node name lookup from master + slaves
        node_names: dict[str, str] = {}
        master = data.get("master")
        if master and isinstance(master, dict):
            node_names[master.get("instID", "")] = master.get(
                "DeviceName", "Controller"
            )
        for slave in data.get("slave") or []:
            if isinstance(slave, dict):
                inst = slave.get("instID", "")
                node_names[inst] = slave.get("DeviceName", inst)

        access_type_map = {"0": "LAN", "1": "WLAN", "2": "WLAN"}

        devices: list[dict[str, Any]] = []
        for key, entry in ad.items():
            if not isinstance(entry, dict):
                continue  # skip MGET_INST_NUM and other non-device entries

            mac = entry.get("MacAddr", "")
            if not mac:
                continue

            parent_id = entry.get("parent", "")
            access = str(entry.get("AccessType", ""))

            devices.append(
                {
                    "MACAddress": mac.upper(),
                    "HostName": entry.get("HostName", ""),
                    "IPAddress": entry.get("IpAddr", ""),
                    "Active": True,
                    "IconType": "",
                    "NetworkType": access_type_map.get(access, "Unknown"),
                    "_AccessType": access,
                    "Port": "",
                    "LinkTime": "",
                    "ConnectTime": "",
                    "MeshNode": node_names.get(parent_id, parent_id),
                }
            )

        return devices if devices else None

    def _get_router_details_goform(self) -> dict[str, Any] | None:
        """Fetch router details via goform command process."""
        try:
            if not self.session:
                raise RuntimeError("Session not initialized")
            data = self._goform_get(
                "hardware_version,wa_inner_version,web_version,system_uptime",
                multi_data=True,
            )
            details: dict[str, Any] = {
                "ManuFacturer": "ZTE",
                "ModelName": self.model,
            }
            hw_ver = str(data.get("hardware_version") or "").strip()
            sw_ver = str(
                data.get("wa_inner_version") or data.get("web_version") or ""
            ).strip()
            uptime_raw = str(data.get("system_uptime") or "").strip()
            if hw_ver:
                details["HardwareVer"] = hw_ver
            if sw_ver:
                details["SoftwareVer"] = sw_ver
            if uptime_raw.isdigit():
                details["PowerOnTime"] = int(uptime_raw)
            return details
        except Exception as e:
            _LOGGER.error("Error fetching router details (goform): %s", e)
            return None

    def get_router_details(self) -> dict[str, Any] | None:
        """Get router details."""
        if self.paths.get("skip_wan_and_details"):
            return {}
        if not getattr(self, "query_router_details", True):
            _LOGGER.debug("Router details query disabled by client flag")
            return {}
        if self._is_goform():
            return self._get_router_details_goform()
        try:
            if not self.session:
                raise RuntimeError("Session not initialized")

            # call first: https://10.0.0.1/?_type=menuView&_tag=statusMgr&Menu3Location=0&_=1756620757061
            url = f"{self.base_url}/?_type=menuView&_tag=statusMgr&Menu3Location=0&_={self.get_guid()}"
            r = self.session.get(url, verify=self.verify_ssl, timeout=10)
            r.raise_for_status()
            self.log_request(r)

            url = f"{self.base_url}/?_type=menuData&_tag=devmgr_statusmgr_lua.lua&_={self.get_guid()}"
            r = self.session.get(url, verify=self.verify_ssl, timeout=10)
            r.raise_for_status()
            self.log_request(r)
            # Router details.
            router_details = {}

            # Parse XML response (see routers/RouterDetail.md)
            xml = self._parse_response(r.text)

            # node OBJ_CPUMEMUSAGE_ID has CpuUsage1 to CpuUsage4, MemUsage.
            router_details.update(
                self._parse_instance(xml.find("OBJ_CPUMEMUSAGE_ID/Instance"))
            )
            # node OBJ_POWERONTIME_ID has PowerOnTime.
            # coerce_numeric is False here to preserve the original behaviour
            # exactly: the old loop int-coerced PowerOnTime alone and left every
            # sibling in this node as a string. Changing that would silently
            # alter the type of an existing sensor attribute.
            power = self._parse_instance(
                xml.find("OBJ_POWERONTIME_ID/Instance"), coerce_numeric=False
            )
            if (
                isinstance(power.get("PowerOnTime"), str)
                and power["PowerOnTime"].isdigit()
            ):
                power["PowerOnTime"] = int(power["PowerOnTime"])
            router_details.update(power)
            # node OBJ_DEVINFO_ID identifies the hardware itself: ModelName,
            # HardwareVer, SoftwareVer. This endpoint is model independent (the
            # tag is hardcoded above, not read from self.paths), so it is the
            # one place that can answer "which router is this?" without the
            # caller already knowing. SerialNumber is deliberately dropped: it
            # identifies the unit, it is of no use to the integration, and users
            # paste these attributes into public issues.
            devinfo = self._parse_instance(xml.find("OBJ_DEVINFO_ID/Instance"))
            json_devinfo = self._json_instances(xml, "ModelName")
            if not devinfo and json_devinfo:
                # JSON firmwares (#106) rename the node and use the TR-181 field names.
                devinfo = self._parse_instance(json_devinfo[0])
                for src, dst in (
                    ("HardwareVersion", "HardwareVer"),
                    ("SoftwareVersion", "SoftwareVer"),
                    ("Manufacturer", "ManuFacturer"),
                ):
                    if src in devinfo:
                        devinfo[dst] = devinfo.pop(src)
                if "PowerOnTime" not in router_details and isinstance(
                    devinfo.get("UpTime"), int
                ):
                    router_details["PowerOnTime"] = devinfo["UpTime"]
            for field in ("ModelName", "HardwareVer", "SoftwareVer", "ManuFacturer"):
                if devinfo.get(field):
                    router_details[field] = devinfo[field]
            return router_details

        except Exception as e:
            _LOGGER.error("Error fetching router details: %s", e)
            return None

    @staticmethod
    def _parse_response(body: str | bytes) -> ET.Element:
        """Parse a router response into the XML tree every parser expects; some firmwares answer the same endpoints in JSON (#106)."""
        text = body.decode("utf-8", "replace") if isinstance(body, bytes) else body
        if not text.lstrip().startswith(("{", "[")):
            return ET.fromstring(body)
        data = json.loads(text)
        # Tagged so callers can fall back when the JSON node names differ from the XML ones.
        root = ET.Element("ajax_response_xml_root", {"format": "json"})
        if not isinstance(data, dict):
            return root
        for key, value in data.items():
            node = ET.SubElement(root, str(key))
            if not isinstance(value, dict):
                if not isinstance(value, list) and value is not None:
                    node.text = str(value)
                continue
            instances = value.get("Instance")
            if isinstance(instances, dict):
                instances = [instances]
            if not isinstance(instances, list):
                continue
            for inst in instances:
                if not isinstance(inst, dict):
                    continue
                params = inst.get("parameters")
                if not isinstance(params, dict):
                    params = {k: v for k, v in inst.items() if k != "path"}
                elem = ET.SubElement(node, "Instance")
                for name, val in [("_InstID", inst.get("path")), *params.items()]:
                    if isinstance(val, (dict, list)):
                        continue
                    ET.SubElement(elem, "ParaName").text = str(name)
                    ET.SubElement(elem, "ParaValue").text = (
                        None if val is None else str(val)
                    )
        return root

    @classmethod
    def _json_instances(cls, xml: ET.Element, *fields: str) -> list[ET.Element]:
        """Instances of a JSON response carrying any of `fields`, whatever their node is called."""
        if xml.get("format") != "json":
            return []
        return [
            inst
            for inst in xml.iter("Instance")
            if any(f in cls._parse_instance(inst, coerce_numeric=False) for f in fields)
        ]

    @staticmethod
    def _parse_instance_fields(node: Any) -> dict[str, str]:
        """Flatten raw ParaName and ParaValue pairs, preserving _InstID."""
        parsed: dict[str, str] = {}
        if node is None:
            return parsed
        children = list(node)
        for i in range(0, len(children), 2):
            name_elem = children[i]
            value_elem = children[i + 1] if i + 1 < len(children) else None
            pname = name_elem.text if name_elem is not None else None
            pvalue = value_elem.text if value_elem is not None else None
            if pname and pvalue:
                parsed[pname] = pvalue
        return parsed

    @staticmethod
    def _parse_instance(node: Any, coerce_numeric: bool = True) -> dict[str, Any]:
        """Flatten a ZTE <Instance> node into a dict.

        The firmware emits ParaName/ParaValue as sibling pairs rather than
        nesting the value inside the name, and ElementTree has no getnext(),
        so the children are walked two at a time. Numeric strings are coerced
        to int when `coerce_numeric` is set; _InstID is dropped as an internal
        identifier.

        Note the `is not None` test. The previous `if node:` form produced the
        same result for an empty node, so this is not a behaviour fix, but
        Python already warns that truth-testing an Element will become an
        error, and the intent is clearer.
        """
        parsed: dict[str, Any] = {}
        for pname, pvalue in zteClient._parse_instance_fields(node).items():
            if pname == "_InstID":
                continue
            if coerce_numeric and pvalue.isdigit():
                parsed[pname] = int(pvalue)
            else:
                parsed[pname] = pvalue
        return parsed

    def _open_parental_view(self) -> str:
        """Open the parental-control page the way the web UI does; return its HTML."""
        view_tag = self.paths.get("tag_parentctrl_view")
        if not view_tag:
            return ""
        url = (
            f"{self.base_url}/?_type={self.paths['type_first_request']}"
            f"&_tag={view_tag}&_={self.get_guid()}"
        )
        r = self.session.get(url, verify=self.verify_ssl, timeout=10)
        self.log_request(r)
        r.raise_for_status()
        return r.text

    def get_parental_controls(self) -> list[dict[str, Any]] | None:
        """Fetch the model-gated parental-control rules as HA switch state.

        Returns None when the read fails, so callers can tell it apart from a
        router that has no rules.
        """
        tag = self.paths.get("tag_parentctrl_data")
        if not tag or not self.session:
            _LOGGER.debug(
                "Parental controls skipped: model=%s has_parentctrl_tag=%s "
                "has_session=%s (only the F680 profile exposes parental controls)",
                self.model,
                bool(tag),
                bool(self.session),
            )
            return [] if not tag else None

        try:
            self._open_parental_view()
            url = (
                f"{self.base_url}/?_type={self.paths['type_main_request']}"
                f"&_tag={tag}&_={self.get_guid()}"
            )
            r = self.session.get(url, verify=self.verify_ssl, timeout=10)
            self.log_request(r)
            r.raise_for_status()
            xml = self._parse_response(r.text)

            error_str = xml.findtext("IF_ERRORSTR")
            if error_str and error_str not in ("SUCC", "SUCCESS", "OK"):
                raise Exception(f"Router error: {error_str}")
            error_id = xml.findtext("IF_ERRORID")
            if error_id is not None and error_id.strip() not in ("", "0"):
                raise Exception(f"Router error id: {error_id.strip()}")
            instances = xml.findall(".//Instance")
            if error_str is None and error_id is None and not instances:
                raise Exception("Router response carries no parental-control data")

            rules: list[dict[str, Any]] = []
            for instance in instances:
                fields = self._parse_instance_fields(instance)
                inst_id = fields.get("_InstID")
                enable = fields.get("Enable")
                if not inst_id or enable is None:
                    continue
                rules.append(
                    {
                        "id": inst_id,
                        "name": (fields.get("Name") or inst_id).strip(),
                        "enabled": enable.strip().lower()
                        in ("1", "true", "yes", "on"),
                    }
                )

            if instances and not rules:
                raise Exception("Parental-control instances lack _InstID or Enable")

            # Names and counts only: rule names and MACs stay out of the log.
            _LOGGER.debug(
                "Parental controls: %d rule(s) parsed from %d instance(s), "
                "top-level nodes %s",
                len(rules),
                len(xml.findall(".//Instance")),
                [child.tag for child in xml][:10],
            )
            self._parental_fetch_failed = False
            return sorted(rules, key=lambda rule: str(rule["id"]))
        except Exception as ex:
            # Warn once per outage so a firmware without this page does not flood the log every poll.
            log = (
                _LOGGER.debug
                if getattr(self, "_parental_fetch_failed", False)
                else _LOGGER.warning
            )
            self._parental_fetch_failed = True
            log("Failed to fetch parental controls: %s", ex)
            return None

    def set_parental_control_enabled(self, inst_id: str, enabled: bool) -> bool:
        """Toggle an existing parental-control rule on routers that expose it."""
        tag = self.paths.get("tag_parentctrl_data")
        if not tag or not self.session:
            return False

        try:
            view_html = self._open_parental_view()
            match = re.search(r'_sessionTmpToken\s*=\s*["\']([^"\']+)["\']', view_html)
            if match:
                # The page embeds the token with \xNN escapes.
                session_token = re.sub(
                    r"\\x([0-9a-fA-F]{2})",
                    lambda item: chr(int(item.group(1), 16)),
                    match.group(1),
                )
            else:
                session_token = self.get_session_token()
            if not session_token:
                raise ValueError("Session token missing for parental-control write")

            post_data = urlencode(
                {
                    "IF_ACTION": "Apply",
                    "Enable": "1" if enabled else "0",
                    "_InstID": inst_id,
                    "_sessionTOKEN": session_token,
                }
            )
            url = (
                f"{self.base_url}/?_type={self.paths['type_main_request']}"
                f"&_tag={tag}&_={self.get_guid()}"
            )
            r = self.session.post(
                url,
                data=post_data,
                headers={
                    "Check": self._check_header(post_data),
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                },
                verify=self.verify_ssl,
                timeout=10,
            )
            self.log_request(r)
            r.raise_for_status()
            xml = self._parse_response(r.text)
            error_str = xml.findtext("IF_ERRORSTR")
            error_id = xml.findtext("IF_ERRORID")
            if error_str is None and error_id is None:
                raise Exception("Router response carries no result status")
            if (error_id and error_id != "0") or (
                error_str and error_str not in ("SUCC", "SUCCESS", "OK")
            ):
                raise Exception(
                    f"Router error: {error_str or error_id or 'unknown error'}"
                )
            return True
        except Exception as ex:
            _LOGGER.warning(
                "Failed to set parental-control rule %s to %s: %s",
                inst_id,
                enabled,
                ex,
            )
            return False

    def _fetch_wan_status_xml(self) -> ET.Element:
        """GET the model's WAN status view, then its data page: the router only answers a data tag advertised by a preceding view request in the same session (#75)."""
        url = f"{self.base_url}/?_type={self.paths['type_first_request']}&_tag={self.paths['tag_wan_status_view']}&_={self.get_guid()}"
        r = self.session.get(url, verify=self.verify_ssl, timeout=10)
        r.raise_for_status()
        url = f"{self.base_url}/?_type={self.paths['type_main_request']}&_tag={self.paths['tag_wan_status_data']}&_={self.get_guid()}"
        r = self.session.get(url, verify=self.verify_ssl, timeout=10)
        r.raise_for_status()
        self.log_request(r)
        xml = self._parse_response(r.text)
        error_str = xml.findtext("IF_ERRORSTR")
        if error_str and error_str not in ("SUCC", "SUCCESS", "OK"):
            raise Exception(f"Router error: {error_str}")
        return xml

    @staticmethod
    def _to_int(val: Any) -> int | None:
        if val is None:
            return None
        s = str(val).strip()
        if not s or not s.lstrip("-").isdigit():
            return None
        return int(s)

    @staticmethod
    def _to_hex_int(val: Any) -> int | None:
        if val is None:
            return None
        s = str(val).strip()
        if not s:
            return None
        try:
            return int(s, 16)
        except ValueError:
            return None

    @staticmethod
    def _to_float(val: Any) -> float | None:
        if val is None:
            return None
        s = str(val).strip()
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            return None

    def _parse_goform_wan_status(self, data: dict[str, Any]) -> dict[str, Any]:
        """Parse WAN status and 5G/LTE radio metrics from goform command response."""
        wan_attrs: dict[str, Any] = {}

        ppp_status = str(data.get("ppp_status") or "").strip()
        dhcp_status = str(data.get("dhcp_wan_status") or "").strip()
        pppoe_status = str(data.get("pppoe_status") or "").strip()
        static_status = str(data.get("static_wan_status") or "").strip()
        wan_attrs["WAN_connected"] = (
            ppp_status in ("ppp_connected", "ipv4_ipv6_connected", "ipv6_connected")
            or dhcp_status == "1"
            or pppoe_status in ("pppoe_connected", "ppp_connected")
            or static_status == "static_wan_connected"
        )

        wan_ip = str(
            data.get("wan_ipaddr") or data.get("static_wan_ipaddr") or ""
        ).strip()
        if wan_ip:
            wan_attrs["WAN_public_ip"] = wan_ip

        ipv6_ip = str(data.get("ipv6_wan_ipaddr") or "").strip()
        if ipv6_ip and ipv6_ip != "::":
            wan_attrs["WAN_ipv6_ip"] = ipv6_ip

        wan_mode = str(data.get("opms_wan_mode") or "").strip()
        if wan_mode:
            wan_attrs["WAN_mode"] = wan_mode

        uptime = self._to_int(data.get("flux_realtime_time"))
        if uptime is not None:
            wan_attrs["WAN_uptime"] = uptime

        rx_bytes = self._to_int(data.get("flux_monthly_rx_bytes"))
        if rx_bytes is None:
            rx_bytes = self._to_int(data.get("realtime_rx_bytes"))
        if rx_bytes is not None:
            wan_attrs["WAN_rx_bytes"] = rx_bytes

        tx_bytes = self._to_int(data.get("flux_monthly_tx_bytes"))
        if tx_bytes is None:
            tx_bytes = self._to_int(data.get("realtime_tx_bytes"))
        if tx_bytes is not None:
            wan_attrs["WAN_tx_bytes"] = tx_bytes

        rx_thrpt = self._to_int(data.get("flux_realtime_rx_thrpt"))
        if rx_thrpt is not None:
            wan_attrs["WAN_rx_throughput_bps"] = rx_thrpt

        tx_thrpt = self._to_int(data.get("flux_realtime_tx_thrpt"))
        if tx_thrpt is not None:
            wan_attrs["WAN_tx_throughput_bps"] = tx_thrpt

        # General cellular status
        network_type = str(data.get("network_type") or "").strip()
        if network_type:
            wan_attrs["cellular_network_type"] = network_type

        operator = str(data.get("network_provider_fullname") or "").strip()
        if operator:
            wan_attrs["cellular_operator"] = operator

        plmn = str(data.get("rplmn_num") or "").strip()
        if not plmn:
            rmcc = str(data.get("network_rmcc") or "").strip()
            rmnc = str(data.get("network_rmnc") or "").strip()
            if rmcc and rmnc:
                plmn = f"{rmcc}{rmnc}"
        if plmn:
            wan_attrs["cellular_plmn"] = plmn

        roaming = str(data.get("network_simcard_roam") or "").strip()
        if roaming:
            wan_attrs["cellular_roaming"] = roaming

        signal_bars = self._to_int(data.get("network_signalbar"))
        if signal_bars is not None:
            wan_attrs["cellular_signal_bars"] = signal_bars

        ca_status = str(data.get("wan_lte_ca") or "").strip()
        if ca_status:
            wan_attrs["cellular_ca_status"] = ca_status

        # 4G / LTE cell metrics (System -> Device Information)
        lte_cell_id_hex = str(data.get("network_cell_id") or "").strip()
        lte_cell_id = self._to_hex_int(lte_cell_id_hex)
        if lte_cell_id is not None:
            wan_attrs["lte_cell_id"] = lte_cell_id
            wan_attrs["lte_cell_id_hex"] = lte_cell_id_hex

        lte_pci = self._to_hex_int(data.get("lte_pci") or data.get("network_Z_PCI"))
        if lte_pci is not None:
            wan_attrs["lte_pci"] = lte_pci

        lte_band = str(
            data.get("wan_active_band") or data.get("network_ZCELLINFO_band") or ""
        ).strip()
        if not lte_band and data.get("network_lte_ca_pcell_band"):
            lte_band = f"LTE BAND {str(data['network_lte_ca_pcell_band']).strip()}"
        if lte_band:
            wan_attrs["lte_band"] = lte_band

        lte_earfcn = self._to_int(
            data.get("wan_active_channel")
            or data.get("network_Z_dl_earfcn")
            or data.get("network_lte_ca_pcell_arfcn")
        )
        if lte_earfcn is not None:
            wan_attrs["lte_earfcn"] = lte_earfcn

        lte_bw = str(data.get("bandwidth") or "").strip()
        if not lte_bw and data.get("network_lte_ca_pcell_bandwidth"):
            lte_bw = f"{str(data['network_lte_ca_pcell_bandwidth']).strip()}MHz"
        if lte_bw:
            wan_attrs["lte_bandwidth"] = lte_bw

        lte_rsrp = self._to_float(data.get("network_lte_rsrp"))
        if lte_rsrp is not None:
            wan_attrs["lte_rsrp_dbm"] = lte_rsrp

        lte_rsrq = self._to_float(data.get("lte_rsrq"))
        if lte_rsrq is not None:
            wan_attrs["lte_rsrq_db"] = lte_rsrq

        lte_sinr = self._to_float(data.get("network_sinr") or data.get("lte_snr"))
        if lte_sinr is not None:
            wan_attrs["lte_sinr_db"] = lte_sinr

        lte_rssi = self._to_float(data.get("lte_rssi") or data.get("network_rssi"))
        if lte_rssi is not None:
            wan_attrs["lte_rssi_dbm"] = lte_rssi

        scell_info_raw = str(data.get("network_lte_ca_scell_info") or "").strip()
        if scell_info_raw:
            wan_attrs["lte_ca_scell_info"] = scell_info_raw

        if any(
            v is not None
            for v in (lte_pci, lte_earfcn, lte_rsrp, lte_rsrq, lte_sinr, lte_rssi)
        ) or lte_band:
            pcc_band_num = (
                re.sub(r"[^0-9]", "", lte_band)
                if lte_band
                else str(data.get("network_lte_ca_pcell_band") or "").strip()
            )
            lte_cells: list[dict[str, Any]] = [
                {
                    "id": "PCC",
                    "pci": lte_pci,
                    "state": "Active",
                    "band": f"Band{pcc_band_num}" if pcc_band_num else lte_band,
                    "dl_arfcn": lte_earfcn,
                    "dl_bandwidth": lte_bw or None,
                    "ul_configured": True,
                    "rsrp_dbm": lte_rsrp,
                    "rsrq_db": lte_rsrq,
                    "sinr_db": lte_sinr,
                    "rssi_dbm": lte_rssi,
                }
            ]
            scell_sig_raw = str(
                data.get("lte_multi_ca_scell_sig_info") or ""
            ).strip()
            if scell_info_raw:
                scells = [s for s in scell_info_raw.split(";") if s]
                sig_parts = [s for s in scell_sig_raw.split(";") if s]
                for idx, scell in enumerate(scells):
                    fields = scell.split(",")
                    if len(fields) >= 6:
                        scell_entry: dict[str, Any] = {
                            "id": f"SCC{idx}",
                            "pci": self._to_int(fields[1]),
                            "state": "Active" if fields[2] == "2" else "Inactive",
                            "band": f"Band{fields[3]}",
                            "dl_arfcn": self._to_int(fields[4]),
                            "dl_bandwidth": (
                                fields[5]
                                if fields[5].endswith("MHz")
                                else f"{fields[5]}MHz"
                            ),
                        }
                        if idx < len(sig_parts):
                            sfields = sig_parts[idx].split(",")
                            if len(sfields) >= 5:
                                scell_entry["rsrp_dbm"] = self._to_float(sfields[0])
                                scell_entry["rsrq_db"] = self._to_float(sfields[1])
                                scell_entry["sinr_db"] = self._to_float(sfields[2])
                                scell_entry["rssi_dbm"] = self._to_float(sfields[3])
                                scell_entry["ul_configured"] = sfields[4] == "1"
                        lte_cells.append(scell_entry)
            wan_attrs["lte_cells"] = lte_cells

        # 5G NR cell metrics (System -> Device Information)
        nr_cell_id_hex = str(data.get("network_Z5g_CELL_ID") or "").strip()
        nr_cell_id = self._to_hex_int(nr_cell_id_hex)
        if nr_cell_id is not None:
            wan_attrs["nr5g_cell_id"] = nr_cell_id
            wan_attrs["nr5g_cell_id_hex"] = nr_cell_id_hex

        nr_pci = self._to_hex_int(data.get("network_Z5g_PCI"))
        if nr_pci is not None:
            wan_attrs["nr5g_pci"] = nr_pci

        nr_band_raw = str(
            data.get("nr5g_action_band")
            or data.get("network_Z5g_CELLINFO_band")
            or ""
        ).strip()
        nr_band = nr_band_raw.upper() if nr_band_raw else ""
        if nr_band:
            wan_attrs["nr5g_band"] = nr_band

        nr_arfcn = self._to_int(
            data.get("network_Z5g_dlEarfcn") or data.get("nr5g_action_channel")
        )
        if nr_arfcn is not None:
            wan_attrs["nr5g_arfcn"] = nr_arfcn

        is_sa = network_type.upper() in ("SA", "NR5G-SA")
        nr_bw = str(
            (data.get("bandwidth") if is_sa else data.get("nr5g_nsa_bandwidth"))
            or data.get("nr5g_nsa_bandwidth")
            or ""
        ).strip()
        if nr_bw:
            wan_attrs["nr5g_bandwidth"] = nr_bw

        nr_rsrp = self._to_float(data.get("Z5g_rsrp"))
        if nr_rsrp is not None:
            wan_attrs["nr5g_rsrp_dbm"] = nr_rsrp

        nr_rsrq = self._to_float(data.get("Z5g_rsrq"))
        if nr_rsrq is not None:
            wan_attrs["nr5g_rsrq_db"] = nr_rsrq

        nr_sinr = self._to_float(data.get("Z5g_SINR") or data.get("Z5g_snr"))
        if nr_sinr is not None:
            wan_attrs["nr5g_sinr_db"] = nr_sinr

        nr_rssi = self._to_float(data.get("Z5g_rssi"))
        if nr_rssi is not None:
            wan_attrs["nr5g_rssi_dbm"] = nr_rssi

        if any(
            v is not None
            for v in (nr_pci, nr_arfcn, nr_rsrp, nr_rsrq, nr_sinr, nr_rssi)
        ) or nr_band:
            nr_cells: list[dict[str, Any]] = [
                {
                    "id": "PCC",
                    "pci": nr_pci,
                    "state": "Active",
                    "band": nr_band or None,
                    "dl_arfcn": nr_arfcn,
                    "dl_bandwidth": nr_bw or None,
                    "ul_configured": True,
                    "rsrp_dbm": nr_rsrp,
                    "rsrq_db": nr_rsrq,
                    "sinr_db": nr_sinr,
                    "rssi_dbm": nr_rssi,
                }
            ]
            nr_scell_raw = str(data.get("nr_multi_ca_scell_info") or "").strip()
            if nr_scell_raw:
                for idx, scell in enumerate(
                    s for s in nr_scell_raw.split(";") if s
                ):
                    fields = scell.split(",")
                    if len(fields) >= 11:
                        nr_cells.append(
                            {
                                "id": f"SCC{idx}",
                                "pci": self._to_int(fields[1]),
                                "state": "Active" if fields[2] == "2" else "Inactive",
                                "band": fields[3].upper(),
                                "dl_arfcn": self._to_int(fields[4]),
                                "dl_bandwidth": fields[5],
                                "ul_configured": fields[6] == "1",
                                "rsrp_dbm": self._to_float(fields[7]),
                                "rsrq_db": self._to_float(fields[8]),
                                "sinr_db": self._to_float(fields[9]),
                                "rssi_dbm": self._to_float(fields[10]),
                            }
                        )
            wan_attrs["nr5g_cells"] = nr_cells

        return wan_attrs

    def _get_wan_status_goform(self) -> dict[str, Any]:
        """Fetch WAN status and 5G/LTE radio metrics via goform API."""
        try:
            data = self._goform_get(_GOFORM_WAN_CMD, multi_data=True)
            if (
                str(data.get("loginfo") or "").lower() != "ok"
                and not data.get("network_type")
                and not data.get("ppp_status")
            ):
                self.logout()
                if self.login():
                    data = self._goform_get(_GOFORM_WAN_CMD, multi_data=True)
            return self._parse_goform_wan_status(data)
        except Exception as ex:
            _LOGGER.warning("Failed to fetch WAN status (goform): %s", ex)
            return {"WAN_status_error": str(ex)}

    def get_wan_status(self) -> dict[str, Any]:
        """Fetch WAN status and return relevant attributes."""
        if self.paths.get("skip_wan_and_details"):
            return {}
        if not getattr(self, "query_wan_status", True):
            _LOGGER.debug("WAN status query disabled by client flag")
            return {}
        if self._is_goform():
            return self._get_wan_status_goform()

        wan_attrs = {}
        try:
            try:
                xml = self._fetch_wan_status_xml()
            except Exception as ex:
                # An evicted session fails as a SessionTimeout router error, not as an HTTP error, so re-login and retry once (#75).
                if "SessionTimeout" not in str(ex):
                    raise
                self.logout()
                if not self.login():
                    raise
                xml = self._fetch_wan_status_xml()
            wan_status_root = self.paths.get("wan_status_root", "ID_WAN_COMFIG")
            instances = xml.findall(f"{wan_status_root}/Instance")
            if not instances:
                instances = self._json_instances(xml, "WANCName", "ConnStatus")
            tr181 = []
            if not instances:
                tr181 = [
                    self._parse_instance(inst, coerce_numeric=False)
                    for inst in self._json_instances(xml, "ConnectionStatus")
                ]
            if tr181:
                # TR-181 JSON firmwares (#106): one instance per IP stack, prefer IPv4.
                wan = next((p for p in tr181 if p.get("IPVersion") != "IPv6"), tr181[0])
                wan_attrs["WAN_connected"] = wan["ConnectionStatus"] == "Connected"
                if wan.get("IPAddress"):
                    wan_attrs["WAN_public_ip"] = wan["IPAddress"]
                if wan.get("RemoteGateway"):
                    wan_attrs["WAN_gateway"] = wan["RemoteGateway"]
                dns = [d for d in (wan.get("DNSServers") or "").split(",") if d]
                if dns:
                    wan_attrs["WAN_dns_servers"] = dns
            elif not instances:
                # Router answered SUCC but with an unexpected shape: report it instead of returning {}, which is what hid #75 on the entity.
                wan_attrs["WAN_status_error"] = (
                    f"Router response had no <{wan_status_root}/Instance> data."
                )
                return wan_attrs

            if self.paths.get("wan_status_kind") == "dsl":
                # DSL sync status, kept separate from WAN_connected (Internet reachability).
                dsl_map = {
                    "Status": ("DSL_line_status", str),
                    "Upstream_current_rate": ("DSL_upstream_rate_kbps", int),
                    "Downstream_current_rate": ("DSL_downstream_rate_kbps", int),
                    "Upstream_max_rate": ("DSL_upstream_max_rate_kbps", int),
                    "Downstream_max_rate": ("DSL_downstream_max_rate_kbps", int),
                    "Upstream_noise_margin": ("DSL_upstream_noise_margin", int),
                    "Downstream_noise_margin": ("DSL_downstream_noise_margin", int),
                    "Upstream_attenuation": ("DSL_upstream_attenuation", int),
                    "Downstream_attenuation": ("DSL_downstream_attenuation", int),
                    "CurrentProfile": ("DSL_profile", str),
                    "tLinkEncapsulationUsed": ("DSL_encapsulation", str),
                }
                for inst in instances:
                    for i in range(0, len(inst) // 2):
                        pname = inst[i * 2].text
                        pvalue = inst[i * 2 + 1].text
                        if pname in dsl_map and pvalue is not None:
                            key, caster = dsl_map[pname]
                            try:
                                wan_attrs[key] = caster(pvalue)
                            except (TypeError, ValueError):
                                pass
                # DSL models expose no PON optics, so the shared tail below does not apply.
                return wan_attrs

            wan_node = None
            for inst in instances:
                for i in range(0, len(inst) // 2):
                    pname = inst[i * 2].text
                    pvalue = inst[i * 2 + 1].text
                    if pname == "WANCName" and pvalue == "WAN_internet":
                        wan_node = inst
                        break
                if wan_node is not None:  # truth-testing an Element is deprecated
                    break
            if (
                wan_node is None
                and instances
                and self.paths.get("prefer_connected_wan")
            ):
                # No instance is named WAN_internet on this firmware; prefer the
                # one whose ConnStatus is Connected (the PPPoE instance) over
                # instances[0], which can be a DHCP instance stuck in Connecting.
                # Opt-in per model (prefer_connected_wan), so other models keep
                # the instances[0] fallback unchanged.
                for inst in instances:
                    kv = {inst[i * 2].text: inst[i * 2 + 1].text for i in range(len(inst) // 2)}
                    if kv.get("ConnStatus") == "Connected":
                        wan_node = inst
                        break
            if wan_node is None and instances:
                wan_node = instances[0]
            if wan_node is not None:  # truth-testing an Element is deprecated
                for i in range(0, len(wan_node) // 2):
                    pname = wan_node[i * 2].text
                    pvalue = wan_node[i * 2 + 1].text
                    if pname == "UpTime":
                        wan_attrs["WAN_uptime"] = int(pvalue)
                    elif pname == "ConnError":
                        wan_attrs["WAN_error_message"] = pvalue
                    elif pname == "RemainLeaseTime":
                        wan_attrs["WAN_remain_leasetime"] = int(pvalue)
                    elif pname == "ConnStatus":
                        wan_attrs["WAN_connected"] = pvalue == "Connected"
                    elif pname == "IPAddress":
                        wan_attrs["WAN_public_ip"] = pvalue
                    elif pname == "GateWay":
                        wan_attrs["WAN_gateway"] = pvalue
                    elif pname == "SubnetMask":
                        wan_attrs["WAN_subnet_mask"] = pvalue
                    elif pname in ("DNS1", "DNS2", "DNS3") and pvalue:
                        wan_attrs.setdefault("WAN_dns_servers", []).append(pvalue)
            # WAN traffic counters. Model-gated: only enabled for firmwares
            # confirmed (via web-console capture) to expose these fields, since
            # other F6640-family routers may not populate them. On the F8748 the
            # counters live on the routed/PPPoE instance, which may differ from
            # the status instance above, so scan all instances.
            if self.paths.get("parse_wan_traffic"):
                traffic_map = {
                    "RxBytes": "WAN_rx_bytes",
                    "TxBytes": "WAN_tx_bytes",
                    "RxPackets": "WAN_rx_packets",
                    "TxPackets": "WAN_tx_packets",
                    "ErrorsReceived": "WAN_rx_errors",
                    "ErrorsSent": "WAN_tx_errors",
                }
                for inst in instances:
                    for i in range(0, len(inst) // 2):
                        pn = inst[i * 2].text
                        pv = inst[i * 2 + 1].text
                        if (
                            pn in traffic_map
                            and pv is not None
                            and pv.strip().lstrip("-").isdigit()
                        ):
                            wan_attrs[traffic_map[pn]] = int(pv)
            if self.paths.get("tag_wan_traffic_data"):
                wan_attrs.update(self._get_wan_port_traffic())
        except Exception as ex:
            _LOGGER.warning(f"Failed to fetch WAN status: {ex}")
            # Surfaced on the entity, not only in the log, so a failure is diagnosable without an export_support_bundle round-trip (#75).
            wan_attrs["WAN_status_error"] = str(ex)
        # model-gated no-op elsewhere; see get_pon_optical_info().
        wan_attrs.update(self.get_pon_optical_info())
        return wan_attrs

    def _get_wan_port_traffic(self) -> dict[str, Any]:
        """Byte/packet counters of the active WAN Ethernet/SFP port.

        On firmwares that set tag_wan_traffic_data (H6745V3) the WAN byte
        counters live on eth_sfp_interface_status_lua.lua rather than in the
        WAN connection data. UPnP IGD on this router saturates its 32-bit
        counters, so these are the only usable source for throughput.
        """
        out: dict[str, Any] = {}
        try:
            url = (
                f"{self.base_url}/?_type={self.paths['type_first_request']}"
                f"&_tag={self.paths['tag_wan_status_view']}&_={self.get_guid()}"
            )
            self.session.get(url, verify=self.verify_ssl, timeout=10).raise_for_status()
            url = (
                f"{self.base_url}/?_type={self.paths['type_main_request']}"
                f"&_tag={self.paths['tag_wan_traffic_data']}&_={self.get_guid()}"
            )
            r = self.session.get(url, verify=self.verify_ssl, timeout=10)
            r.raise_for_status()
            xml = self._parse_response(r.text)
            err = xml.findtext("IF_ERRORSTR")
            if err and err not in ("SUCC", "SUCCESS", "OK"):
                raise RuntimeError(f"Router error: {err}")
            ports = [
                self._parse_instance(i, coerce_numeric=False)
                for i in xml.iter("Instance")
            ]
            port = next((p for p in ports if p.get("Status") == "Up"), None)
            if port is None:
                return out
            field_map = {
                "BytesReceived": "WAN_rx_bytes",
                "BytesSent": "WAN_tx_bytes",
                "PacketsReceived": "WAN_rx_packets",
                "PacketsSent": "WAN_tx_packets",
                "LinkSpeed": "WAN_link_speed_mbps",
            }
            for key, attr in field_map.items():
                value = port.get(key)
                if value is not None and str(value).isdigit():
                    out[attr] = int(value)
        except Exception as ex:
            _LOGGER.debug("WAN port traffic not available: %s", ex)
        return out

    def get_pon_optical_info(self) -> dict[str, Any]:
        """Fetch GPON optical diagnostics. Model-gated: {} unless tag_pon_optical_* is set (F6600P, F6745Q)."""
        view_tag = self.paths.get("tag_pon_optical_view")
        data_tag = self.paths.get("tag_pon_optical_data")
        if not view_tag or not data_tag:
            return {}

        pon_attrs: dict[str, Any] = {}
        try:
            # view must run before data, same reason as get_wan_status().
            url = f"{self.base_url}/?_type={self.paths['type_first_request']}&_tag={view_tag}&_={self.get_guid()}"
            r = self.session.get(url, verify=self.verify_ssl, timeout=10)
            r.raise_for_status()
            url = f"{self.base_url}/?_type={self.paths['type_main_request']}&_tag={data_tag}&_={self.get_guid()}"
            r = self.session.get(url, verify=self.verify_ssl, timeout=10)
            r.raise_for_status()
            self.log_request(r)
            xml = self._parse_response(r.text)

            error_str = xml.findtext("IF_ERRORSTR")
            if error_str and error_str not in ("SUCC", "SUCCESS", "OK"):
                _LOGGER.error("Router error: %s", error_str)
                raise Exception(f"Router error: {error_str}")

            def _fields(node_name: str) -> dict[str, str]:
                inst = xml.find(f"{node_name}/Instance")
                if inst is None:
                    return {}
                return {
                    inst[i * 2].text: inst[i * 2 + 1].text
                    for i in range(len(inst) // 2)
                }

            optical = _fields("OBJ_PON_OPTICALPARA_ID")
            # Volt/Current/RFTxPower are plain ints of unconfirmed unit, left out rather than guessed at.
            if optical.get("RxPower") is not None:
                pon_attrs["PON_rx_power_dbm"] = float(optical["RxPower"])
            if optical.get("TxPower") is not None:
                pon_attrs["PON_tx_power_dbm"] = float(optical["TxPower"])
            if optical.get("Temp") is not None:
                pon_attrs["PON_temperature_c"] = float(optical["Temp"])

            los = _fields("OBJ_LOS_INFO_ID")
            if los.get("LosInfo") is not None:
                pon_attrs["PON_loss_of_signal"] = los["LosInfo"] != "0"

            reg = _fields("OBJ_GPONREGSTATUS_ID")
            if reg.get("RegStatus") is not None:
                pon_attrs["PON_registration_status"] = int(reg["RegStatus"])
        except Exception as ex:
            _LOGGER.warning(f"Failed to fetch PON optical info: {ex}")
        return pon_attrs

    _SENSITIVE_HEADERS = frozenset({"cookie", "authorization", "set-cookie", "check"})

    def log_request(self, r):
        """Log request details, filtering sensitive headers."""
        if not r or not r.request:
            return
        safe_headers = {
            k: v
            for k, v in r.request.headers.items()
            if k.lower() not in self._SENSITIVE_HEADERS
        }
        _LOGGER.debug(
            "Request %d URL: %s Headers: %s",
            r.status_code,
            re.sub(r"(ParentID=)[^&]*", r"\1<mac>", str(r.request.url)),
            safe_headers,
        )

    def parse_devices(
        self,
        xml_response: str,
        node_name: str = "OBJ_WLAN_AD_ID",
        network_type: str = "WLAN",
    ) -> list[dict[str, Any]]:
        """Parse the xml response and return a list of devices."""
        devices = []

        try:
            if not xml_response.strip():
                _LOGGER.warning("Empty XML response received")
                return devices

            xml = self._parse_response(xml_response)
            if xml.tag != "ajax_response_xml_root":
                _LOGGER.warning("Unexpected XML root tag: %s", xml.tag)
                raise Exception("Invalid XML format")
            # If contains IF_ERRORSTR then response is in error.
            error_str = xml.findtext("IF_ERRORSTR")
            if error_str and error_str not in ("SUCC", "SUCCESS", "OK"):
                _LOGGER.warning("Router error: %s", error_str)
                raise Exception(f"Router error: {error_str}")

            # Parse WLAN AP info for ESSID mapping
            wlanap_map = {}
            for ap_instance in xml.findall("OBJ_WLANAP_ID/Instance"):
                ap_id = None
                essid = None
                for i in range(0, len(ap_instance) // 2):
                    pname = ap_instance[i * 2].text
                    pvalue = ap_instance[i * 2 + 1].text
                    if pname == "_InstID":
                        ap_id = pvalue
                    elif pname == "ESSID":
                        essid = pvalue
                if ap_id and essid:
                    wlanap_map[ap_id] = essid

            instances = xml.findall(f"{node_name}/Instance")
            if not instances and xml.get("format") == "json":
                instances = [
                    inst
                    for node in xml
                    if node.tag != "OBJ_WLANAP_ID"
                    for inst in node.findall("Instance")
                ]
            _LOGGER.debug("Found %d device instances in XML", len(instances))

            for device in instances:
                device_info = {
                    "Active": True,
                    "IconType": None,
                    "NetworkType": network_type,
                    "MACAddress": "",
                    "IPAddress": "",
                    "HostName": "",
                    "Port": "",  # LAN port or WLAN ESSID
                    "LinkTime": "",
                    "ConnectTime": "",
                }

                # Parse device parameters
                child_count = len(device)
                if child_count % 2 != 0:
                    _LOGGER.warning(
                        "Unexpected device XML structure, child count: %d", child_count
                    )
                    continue

                for i in range(0, child_count // 2):
                    try:
                        param_name = device[i * 2].text
                        param_value = device[i * 2 + 1].text

                        if param_name and param_value:
                            pname = param_name.strip()
                            pvalue = param_value.strip()
                            if pname == "MACAddress" or (
                                pname == "PhysAddress" and xml.get("format") == "json"
                            ):
                                device_info["MACAddress"] = pvalue.upper()
                            elif pname == "IPAddress":
                                device_info["IPAddress"] = pvalue
                            elif pname == "HostName":
                                device_info["HostName"] = pvalue
                            elif pname == "IconType":
                                device_info["IconType"] = pvalue
                            elif pname == "Active":
                                device_info["Active"] = pvalue.lower() in (
                                    "1",
                                    "true",
                                    "yes",
                                )
                            elif pname == "LinkTime":
                                device_info["LinkTime"] = pvalue
                            elif pname == "ConnectTime":
                                # Parse pvalue 2025/11/17 Mon 14:23:45 into HA datetime ISO Format.
                                try:
                                    dt = datetime.datetime.strptime(
                                        pvalue, "%Y/%m/%d %a %H:%M:%S"
                                    )
                                    device_info["ConnectTime"] = dt.isoformat()
                                except ValueError:
                                    device_info["ConnectTime"] = pvalue
                            elif pname == "AliasName":  # Contains the LAN port.
                                device_info["Port"] = pvalue
                            elif (
                                pname in ("Layer1Interface", "SSID")
                                and not device_info["Port"]
                                and xml.get("format") == "json"
                            ):
                                device_info["Port"] = pvalue

                    except (IndexError, AttributeError) as e:
                        _LOGGER.warning("Error parsing device parameter %d: %s", i, e)
                        continue

                # Remap Port from WLAN AP map
                if device_info["Port"] and device_info["Port"] in wlanap_map:
                    device_info["Port"] = wlanap_map[device_info["Port"]]

                # Only add devices with valid MAC addresses
                if device_info["MACAddress"]:
                    devices.append(device_info)
                else:
                    _LOGGER.debug(
                        "Skipping device without MAC address: %s", device_info
                    )

        except ET.ParseError as e:
            _LOGGER.error("Failed to parse XML response: %s", e)
            _LOGGER.debug("XML content: %s", xml_response[:500])
            raise e

        _LOGGER.debug("Parsed %d valid devices", len(devices))
        return devices

    def _check_header(self, post_data: str, encrypted: bool = True) -> str:
        """Build the Check header the router verifies on signed form POSTs."""
        digest_str = hashlib.sha256(post_data.encode("utf-8")).hexdigest()
        if not encrypted:
            # H2640 and similar: the router directly verifies
            # SHA256(post_data) in hexadecimal, without RSA encryption.
            return digest_str
        # F6600P uses a 4096-bit RSA key, other models use 2048-bit
        pub_key_pem = (
            _PUBLIC_KEY_4096_PEM if self.model == "F6600P" else _PUBLIC_KEY_2048_PEM
        )
        public_key = serialization.load_pem_public_key(pub_key_pem.encode("utf-8"))
        encrypted_digest = public_key.encrypt(
            digest_str.encode("utf-8"), padding.PKCS1v15()
        )
        return base64.b64encode(encrypted_digest).decode("utf-8")

    def reboot(self) -> bool:
        """Reboot the router using the secure endpoint."""
        try:
            if not self.login():
                _LOGGER.error("Login failed: %s", self.statusmsg)
                return False

            if self._is_goform():
                ad = self._goform_compute_ad()
                res = self._goform_set(
                    {"goformId": "REBOOT_DEVICE", "AD": ad}, timeout=30
                )
                result = str(res.get("result") or "").strip().lower()
                if result not in ("success", "0"):
                    raise Exception(f"Router error: {res.get('result')}")
                self.statusmsg = "Reboot command sent successfully."
                return True

            # First load menuView url https://10.0.0.1/?_type=menuView&_tag=rebootAndReset&Menu3Location=0&_=1756621946066
            menu_view_url = f"{self.base_url}/?_type=menuView&_tag=rebootAndReset&Menu3Location=0&_={self.get_guid()}"
            r = self.session.get(menu_view_url, verify=self.verify_ssl, timeout=30)
            self.log_request(r)
            r.raise_for_status()

            # Now prepare the reboot request.
            session_token = self.get_session_token()
            if not session_token:
                self.statusmsg = "Session token missing after login"
                _LOGGER.error(self.statusmsg)
                return False

            post_data = f"IF_ACTION=Restart&Btn_restart=&_sessionTOKEN={session_token}"
            headers = {
                "Check": self._check_header(
                    post_data, self.paths.get("reboot_check_encrypted", True)
                ),
                "Content-Type": "application/x-www-form-urlencoded",
            }

            url = f"{self.base_url}/?_type=menuData&_tag=devmgr_restartmgr_lua.lua&_={self.get_guid()}"
            r = self.session.post(
                url, data=post_data, headers=headers, verify=self.verify_ssl, timeout=30
            )
            self.log_request(r)
            r.raise_for_status()
            # Check error in response.
            xml = self._parse_response(r.content)
            error_str = xml.findtext("IF_ERRORSTR")
            if error_str and error_str not in ("SUCC", "SUCCESS", "OK"):
                _LOGGER.error("Router error: %s", error_str)
                _LOGGER.debug("Reboot response XML: %s", r.text)
                raise Exception(f"Router error: {error_str}")

            self.statusmsg = "Reboot command sent successfully."
            return True
        except Exception as e:
            self.statusmsg = f"Failed to reboot: {e}"
            _LOGGER.error(self.statusmsg)
            return False
        finally:
            self.logout()
