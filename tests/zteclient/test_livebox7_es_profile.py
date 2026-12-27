"""Orange España Livebox 7 (ZTE firmware): LAN + WiFi hosts in one osp_home_lua.lua response."""

import sys
from pathlib import Path
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_router_details_parsing import _load_client  # noqa: E402

NODE = "OBJ_ACCESSDEVEXT_ID"

RESPONSE = f"""<ajax_response_xml_root><IF_ERRORPARAM>SUCC</IF_ERRORPARAM><IF_ERRORTYPE>SUCC</IF_ERRORTYPE><IF_ERRORSTR>SUCC</IF_ERRORSTR><IF_ERRORID>0</IF_ERRORID>
  <{NODE}>
    <Instance>
      <ParaName>_InstID</ParaName><ParaValue>DEV.Hosts.HI1</ParaValue>
      <ParaName>AliasName</ParaName><ParaValue>SSID2</ParaValue>
      <ParaName>Active</ParaName><ParaValue>1</ParaValue>
      <ParaName>Interface</ParaName><ParaValue>wlan1</ParaValue>
      <ParaName>IPAddress</ParaName><ParaValue>192.168.1.20</ParaValue>
      <ParaName>MACAddress</ParaName><ParaValue>aa:bb:cc:dd:ee:01</ParaValue>
      <ParaName>HostName</ParaName><ParaValue>phone</ParaValue>
      <ParaName>InterfaceType</ParaName><ParaValue>802.11</ParaValue>
    </Instance>
    <Instance>
      <ParaName>_InstID</ParaName><ParaValue>DEV.Hosts.HI2</ParaValue>
      <ParaName>AliasName</ParaName><ParaValue>LAN1</ParaValue>
      <ParaName>Active</ParaName><ParaValue>1</ParaValue>
      <ParaName>Interface</ParaName><ParaValue>eth0</ParaValue>
      <ParaName>IPAddress</ParaName><ParaValue>192.168.1.21</ParaValue>
      <ParaName>MACAddress</ParaName><ParaValue>aa:bb:cc:dd:ee:02</ParaValue>
      <ParaName>HostName</ParaName><ParaValue>desktop</ParaValue>
      <ParaName>InterfaceType</ParaName><ParaValue>Ethernet</ParaValue>
    </Instance>
  </{NODE}>
  <OBJ_WLANSETTING_ID></OBJ_WLANSETTING_ID></ajax_response_xml_root>"""

SESSION_TIMEOUT = "<ajax_response_xml_root><IF_ERRORSTR>SessionTimeout</IF_ERRORSTR></ajax_response_xml_root>"


class _Resp:
    def __init__(self, text):
        self.text = text
        self.status_code = 200
        self.request = None

    def raise_for_status(self):
        pass


class _Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.urls = []

    def get(self, url, **_kwargs):
        self.urls.append(url)
        return _Resp(self.responses.pop(0) if self.responses else RESPONSE)


class TestLivebox7EsProfile(TestCase):
    def setUp(self):
        self.cls = _load_client()

    def _client(self, responses):
        client = self.cls("192.168.1.1", "admin", "pw", "LIVEBOX7_ES")
        client.session = _Session(responses)
        return client

    def test_model_is_listed_and_uses_http(self):
        self.assertIn("LIVEBOX7_ES", self.cls.get_models())
        client = self.cls("192.168.1.1", "admin", "pw", "LIVEBOX7_ES")
        self.assertEqual(client.base_url, "http://192.168.1.1")

    def test_one_request_returns_lan_and_wifi(self):
        client = self._client([RESPONSE])
        devices = client.get_devices_response()
        self.assertEqual(len(devices), 2)
        self.assertEqual(len(client.session.urls), 1)
        self.assertIn("_tag=osp_home_lua.lua", client.session.urls[0])
        self.assertNotIn("localNetStatus", client.session.urls[0])
        by_mac = {d["MACAddress"]: d for d in devices}
        self.assertEqual(by_mac["AA:BB:CC:DD:EE:01"]["NetworkType"], "WLAN")
        self.assertEqual(by_mac["AA:BB:CC:DD:EE:02"]["NetworkType"], "LAN")
        self.assertEqual(by_mac["AA:BB:CC:DD:EE:02"]["HostName"], "desktop")

    def test_session_timeout_loads_home_page_and_retries(self):
        client = self._client([SESSION_TIMEOUT, "<html></html>", RESPONSE])
        devices = client.get_devices_response()
        self.assertEqual(len(devices), 2)
        self.assertEqual(len(client.session.urls), 3)
        self.assertTrue(client.session.urls[1].endswith("192.168.1.1/"))

    def test_wan_and_details_are_skipped(self):
        client = self._client([])
        self.assertEqual(client.get_wan_status(), {})
        self.assertEqual(client.get_router_details(), {})
        self.assertEqual(client.session.urls, [])
