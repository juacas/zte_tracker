"""H6745 V3 (V3.0.0P9_IT, Open Fiber), #128.

The H6745 alias of H288A fails on this firmware: the WAN page is
``ethSfpWanStatus`` (``ethWanStatus`` does not exist) and ``wan_internet_lua.lua``
returns several instances, none named ``WAN_internet``. The profile also opts
into ``prefer_connected_wan`` so the Connected instance is picked instead of
``instances[0]`` (a DHCP instance stuck in Connecting), without changing any
other model.
"""

import json
from unittest import TestCase
from unittest.mock import MagicMock

from test_router_details_parsing import _load_client

# wan_internet_lua.lua: no instance is named WAN_internet; the real connection
# is the PPPoE instance whose ConnStatus is Connected, not instances[0].
WAN_NO_INTERNET_NAME = """<ajax_response_xml_root>
  <IF_ERRORSTR>SUCC</IF_ERRORSTR>
  <ID_WAN_COMFIG>
    <Instance>
      <ParaName>WANCName</ParaName><ParaValue>DHCP</ParaValue>
      <ParaName>ConnStatus</ParaName><ParaValue>Connecting</ParaValue>
      <ParaName>UpTime</ParaName><ParaValue>0</ParaValue>
    </Instance>
    <Instance>
      <ParaName>WANCName</ParaName><ParaValue>PPP Untagged</ParaValue>
      <ParaName>ConnStatus</ParaName><ParaValue>Connected</ParaValue>
      <ParaName>UpTime</ParaName><ParaValue>507868</ParaValue>
    </Instance>
    <Instance>
      <ParaName>WANCName</ParaName><ParaValue>PPP Tagged</ParaValue>
      <ParaName>ConnStatus</ParaName><ParaValue>Connecting</ParaValue>
      <ParaName>UpTime</ParaName><ParaValue>0</ParaValue>
    </Instance>
  </ID_WAN_COMFIG>
</ajax_response_xml_root>"""

# A named WAN_internet instance must still win over the Connected heuristic.
WAN_WITH_INTERNET_NAME = """<ajax_response_xml_root>
  <IF_ERRORSTR>SUCC</IF_ERRORSTR>
  <ID_WAN_COMFIG>
    <Instance>
      <ParaName>WANCName</ParaName><ParaValue>PPP Untagged</ParaValue>
      <ParaName>ConnStatus</ParaName><ParaValue>Connected</ParaValue>
      <ParaName>UpTime</ParaName><ParaValue>111</ParaValue>
    </Instance>
    <Instance>
      <ParaName>WANCName</ParaName><ParaValue>WAN_internet</ParaValue>
      <ParaName>ConnStatus</ParaName><ParaValue>Connected</ParaValue>
      <ParaName>UpTime</ParaName><ParaValue>999</ParaValue>
    </Instance>
  </ID_WAN_COMFIG>
</ajax_response_xml_root>"""

# accessdev_ssiddev_lua.lua (OBJ_ACCESSDEV_ID), one active WLAN client.
WLAN_DEVICES = """<ajax_response_xml_root><IF_ERRORSTR>SUCC</IF_ERRORSTR>
  <OBJ_ACCESSDEV_ID>
    <Instance>
      <ParaName>HostName</ParaName><ParaValue>phone</ParaValue>
      <ParaName>IPAddress</ParaName><ParaValue>192.168.1.10</ParaValue>
      <ParaName>Active</ParaName><ParaValue>1</ParaValue>
      <ParaName>MACAddress</ParaName><ParaValue>aa:bb:cc:dd:ee:01</ParaValue>
      <ParaName>AliasName</ParaName><ParaValue>SSID1</ParaValue>
    </Instance>
  </OBJ_ACCESSDEV_ID></ajax_response_xml_root>"""

# A real client whose hostname contains the word SessionTimeout must not be
# mistaken for the SessionTimeout error body (IF_ERRORSTR is SUCC here).
WLAN_DEVICES_TIMEOUT_HOSTNAME = """<ajax_response_xml_root><IF_ERRORSTR>SUCC</IF_ERRORSTR>
  <OBJ_ACCESSDEV_ID>
    <Instance>
      <ParaName>HostName</ParaName><ParaValue>SessionTimeout-pc</ParaValue>
      <ParaName>IPAddress</ParaName><ParaValue>192.168.1.20</ParaValue>
      <ParaName>Active</ParaName><ParaValue>1</ParaValue>
      <ParaName>MACAddress</ParaName><ParaValue>aa:bb:cc:dd:ee:09</ParaValue>
      <ParaName>AliasName</ParaName><ParaValue>SSID1</ParaValue>
    </Instance>
  </OBJ_ACCESSDEV_ID></ajax_response_xml_root>"""

TIMEOUT = (
    "<ajax_response_xml_root><IF_ERRORSTR>SessionTimeout</IF_ERRORSTR>"
    "</ajax_response_xml_root>"
)


def _response(text=""):
    r = MagicMock()
    r.raise_for_status = MagicMock()
    r.text = text
    return r


class TestH6745V3Profile(TestCase):
    def setUp(self):
        self.cls = _load_client()

    def _client(self, model):
        client = self.cls("192.168.1.1", "admin", "pw", model)
        client.session = MagicMock()
        return client

    # --- profile -------------------------------------------------------
    def test_model_is_listed(self):
        self.assertIn("H6745V3", self.cls.get_models())

    def test_profile_tags_and_inherited_endpoints(self):
        p = self.cls("192.168.1.1", "admin", "pw", "H6745V3").paths
        self.assertEqual(p["tag_wan_status_view"], "ethSfpWanStatus&Menu3Location=0")
        self.assertEqual(
            p["tag_wan_status_data"], "wan_internet_lua.lua&TypeUplink=2&pageType=1"
        )
        self.assertTrue(p["prefer_connected_wan"])
        # LAN/WLAN scripts are inherited from H288A.
        h288a = self.cls("192.168.1.1", "admin", "pw", "H288A").paths
        self.assertEqual(p["wlan_script"], h288a["wlan_script"])
        self.assertEqual(p["lan_script"], h288a["lan_script"])

    def test_other_models_do_not_get_the_flag(self):
        for model in ("H288A", "H6745", "F6640"):
            paths = self.cls("192.168.1.1", "admin", "pw", model).paths
            self.assertNotIn("prefer_connected_wan", paths, model)

    # --- WAN instance selection ---------------------------------------
    def test_wan_prefers_the_connected_instance(self):
        client = self._client("H6745V3")
        client.session.get.side_effect = [_response(), _response(WAN_NO_INTERNET_NAME)]

        attrs = client.get_wan_status()

        view_url = client.session.get.call_args_list[0].args[0]
        self.assertIn("_type=menuView&_tag=ethSfpWanStatus", view_url)
        self.assertEqual(attrs["WAN_connected"], True)
        self.assertEqual(attrs["WAN_uptime"], 507868)

    def test_named_wan_internet_still_wins(self):
        client = self._client("H6745V3")
        client.session.get.side_effect = [_response(), _response(WAN_WITH_INTERNET_NAME)]

        attrs = client.get_wan_status()

        self.assertEqual(attrs["WAN_uptime"], 999)

    def test_other_models_keep_the_instances0_fallback(self):
        """Without the flag, the first instance wins even if a later one is Connected."""
        client = self._client("F6640")
        client.session.get.side_effect = [_response(), _response(WAN_NO_INTERNET_NAME)]

        attrs = client.get_wan_status()

        # instances[0] is the Connecting DHCP instance.
        self.assertEqual(attrs["WAN_connected"], False)
        self.assertEqual(attrs["WAN_uptime"], 0)

    # --- WiFi SessionTimeout fallback ---------------------------------
    def test_wifi_session_timeout_falls_back_then_succeeds(self):
        client = self._client("H6745V3")
        # direct WLAN request -> SessionTimeout body; fallback view ok; WLAN data ok.
        client.session.get.side_effect = [
            _response(TIMEOUT),
            _response(),
            _response(WLAN_DEVICES),
        ]

        devices = client.get_wifi_devices()

        self.assertEqual(client.session.get.call_count, 3)
        self.assertEqual([d["MACAddress"] for d in devices], ["AA:BB:CC:DD:EE:01"])

    def test_wifi_session_timeout_twice_returns_none(self):
        client = self._client("H6745V3")
        client.session.get.side_effect = [
            _response(TIMEOUT),
            _response(),
            _response(TIMEOUT),
        ]

        self.assertIsNone(client.get_wifi_devices())

    def test_hostname_containing_sessiontimeout_is_not_an_error(self):
        """A direct WLAN response with IF_ERRORSTR=SUCC is used as-is, even if a
        hostname contains the word SessionTimeout; no fallback, device returned."""
        client = self._client("H6745V3")
        client.session.get.side_effect = [_response(WLAN_DEVICES_TIMEOUT_HOSTNAME)]

        devices = client.get_wifi_devices()

        self.assertEqual(client.session.get.call_count, 1)
        self.assertEqual([d["MACAddress"] for d in devices], ["AA:BB:CC:DD:EE:09"])


# #135: topo_lua.lua lists only the nodes; the clients of each agent come from
# a second request (ParentID=<agent MAC>&Action=GetPopData, see _agent_action_candidates).
TOPO_NODES = {
    "controllerData": {"instID": "MESH.CONTROLLER", "DeviceName": "ZTE:H6745 V3"},
    "agentlay1": [
        {
            "instID": "MESH.AGENT1",
            "MacAddr": "02:00:00:00:00:02",
            "DeviceName": "ZTE:H6701V11",
            "accdevCount": 3,
        }
    ],
    "agentlay2": [],
}
TOPO_AGENT_CLIENTS = {
    "lan": {"MGET_INST_NUM": 0},
    "master": {"instID": "02:00:00:00:00:02"},
    "wlan2G": {
        "1": {
            "MacAddr": "02:00:00:00:02:01",
            "HostName": "client-24g-01",
            "IpAddr": "192.0.2.201",
            "AccessType": "1",
            "Essid": "TestNet_2.4",
        },
        "MGET_INST_NUM": 1,
    },
    "wlan5G": {
        "1": {
            "MacAddr": "02:00:00:00:01:01",
            "HostName": "client-5g-01",
            "IpAddr": "192.0.2.101",
            "AccessType": "2",
            "Essid": "TestNet_5.0",
        },
        "2": {"MacAddr": "", "HostName": "no-mac"},
        "MGET_INST_NUM": 2,
    },
}


class TestH6745V3MeshTopology(TestCase):
    def setUp(self):
        self.cls = _load_client()

    def _client(self, model="H6745V3"):
        client = self.cls("192.168.1.1", "admin", "pw", model)
        client.session = MagicMock()
        return client

    def test_profile_opts_into_agent_clients(self):
        p = self.cls("192.168.1.1", "admin", "pw", "H6745V3").paths
        self.assertEqual(p["topo_data_tag"], "topo_lua.lua")
        self.assertTrue(p["topo_agent_clients"])

    def test_other_models_do_not_get_the_flag(self):
        for model in ("H6745", "H288A", "F6640", "F6600P", "F6745Q"):
            p = self.cls("192.168.1.1", "admin", "pw", model).paths
            self.assertFalse(p.get("topo_agent_clients"), model)

    def test_h3600p_opts_into_agent_clients_and_keeps_h288a_endpoints(self):
        p = self.cls("192.168.1.1", "admin", "pw", "H3600P").paths
        h288a = self.cls("192.168.1.1", "admin", "pw", "H288A").paths
        self.assertEqual(p["topo_data_tag"], "topo_lua.lua")
        self.assertTrue(p["topo_agent_clients"])
        self.assertEqual({k: p[k] for k in h288a}, h288a)
        # The H3600P entry is its own dict, so H288A is not changed with it.
        self.assertNotIn("topo_agent_clients", h288a)

    def test_agent_layers_sent_as_dicts_are_read_too(self):
        """H3600P: agentlayN is a dict keyed by instance with MGET_INST_NUM."""
        nodes = {
            "controllerData": {"instID": "MESH.CONTROLLER", "DeviceName": "ZTE:H3600"},
            "agentlay1": {
                "a": dict(TOPO_NODES["agentlay1"][0], DeviceName="ZTE:H3600"),
                "MGET_INST_NUM": 1,
            },
            "agentlay2": {"MGET_INST_NUM": 0},
        }
        client = self._client("H3600P")
        client.session.get.side_effect = [
            _response(),
            _response(json.dumps(nodes)),
            _response(json.dumps(TOPO_AGENT_CLIENTS)),
        ]

        devices = client._try_topology()

        urls = [c.args[0] for c in client.session.get.call_args_list]
        self.assertIn(
            "_tag=topo_lua.lua&ParentID=02:00:00:00:00:02&Action=GetPopData", urls[2]
        )
        self.assertEqual(
            [(d["MACAddress"], d["MeshNode"]) for d in devices],
            [("02:00:00:00:02:01", "ZTE:H3600"), ("02:00:00:00:01:01", "ZTE:H3600")],
        )
        self.assertEqual(client._topo_failures, 0)

    def test_mesh_agents_skips_counters_and_entries_without_mac(self):
        data = {
            "controllerData": {"MacAddr": "02:00:00:00:00:01"},
            "agentlay1": [{"MacAddr": "02:00:00:00:00:02"}, {"MacAddr": ""}],
            "agentlay2": {
                "b": {"MacAddr": "02:00:00:00:00:03"},
                "c": "not-an-agent",
                "MGET_INST_NUM": 2,
            },
            "agentlay3": None,
        }
        self.assertEqual(
            [a["MacAddr"] for a in self.cls.mesh_agents(data)],
            ["02:00:00:00:00:02", "02:00:00:00:00:03"],
        )

    def test_view_then_nodes_then_each_agent(self):
        client = self._client()
        client.session.get.side_effect = [
            _response(),
            _response(json.dumps(TOPO_NODES)),
            _response(json.dumps(TOPO_AGENT_CLIENTS)),
        ]

        devices = client._try_topology()

        urls = [c.args[0] for c in client.session.get.call_args_list]
        self.assertIn("_tag=mmTopology&Menu3Location=0", urls[0])
        self.assertIn("_type=menuData&_tag=topo_lua.lua&_=", urls[1])
        self.assertIn(
            "_tag=topo_lua.lua&ParentID=02:00:00:00:00:02&Action=GetPopData", urls[2]
        )
        self.assertEqual(
            [(d["MACAddress"], d["NetworkType"], d["Port"], d["MeshNode"]) for d in devices],
            [
                ("02:00:00:00:02:01", "WLAN", "TestNet_2.4", "ZTE:H6701V11"),
                ("02:00:00:00:01:01", "WLAN", "TestNet_5.0", "ZTE:H6701V11"),
            ],
        )
        self.assertEqual(devices[0]["_ControllerNode"], "ZTE:H6745 V3")
        self.assertEqual(client._topo_failures, 0)

    def test_failed_agent_request_discards_everything(self):
        client = self._client()
        client.session.get.side_effect = [
            _response(),
            _response(json.dumps(TOPO_NODES)),
            _response("<IF_ERRORSTR>SessionTimeout</IF_ERRORSTR>"),
            _response(),
            _response("<IF_ERRORSTR>SessionTimeout</IF_ERRORSTR>"),
        ]

        self.assertIsNone(client._try_topology())
        # view, nodes, agent, view again, agent again
        self.assertEqual(client.session.get.call_count, 5)
        self.assertEqual(client._topo_failures, 1)

    def test_agent_reply_without_client_sections_is_a_failure(self):
        client = self._client()
        client.session.get.side_effect = [
            _response(),
            _response(json.dumps(TOPO_NODES)),
            _response(json.dumps({"IF_ERRORSTR": "SUCC", "IF_ERRORID": -1})),
            _response(json.dumps({"IF_ERRORSTR": "SUCC", "IF_ERRORID": -1})),
            _response(),
            _response(json.dumps({"IF_ERRORSTR": "SUCC", "IF_ERRORID": -1})),
            _response(json.dumps({"IF_ERRORSTR": "SUCC", "IF_ERRORID": -1})),
        ]

        self.assertIsNone(client._try_topology())
        self.assertEqual(client._topo_failures, 1)
        # a plain-topology answer is not a session error: no second try
        self.assertEqual(client.session.get.call_count, 4)

    def test_agent_request_is_retried_once_after_reopening_the_view(self):
        client = self._client()
        client.session.get.side_effect = [
            _response(),
            _response(json.dumps(TOPO_NODES)),
            _response("<IF_ERRORSTR>SessionTimeout</IF_ERRORSTR>"),
            _response(),
            _response(json.dumps(TOPO_AGENT_CLIENTS)),
        ]

        devices = client._try_topology()

        urls = [c.args[0] for c in client.session.get.call_args_list]
        self.assertIn("_tag=mmTopology&Menu3Location=0", urls[3])
        self.assertEqual(len(devices), 2)
        self.assertEqual(client._topo_failures, 0)

    def test_unexpected_agent_reply_is_logged_as_an_outline_without_values(self):
        client = self._client()
        reply = {
            "IF_ERRORSTR": "SUCC",
            "other": {"HostName": "secret-host", "MacAddr": "02:00:00:00:09:09"},
            "AA-BB-CC-DD-EE-FF": {"x": 1},
            "IF_ERRORPARAM": "ParentID=02:00:00:00:09:09",
            "wlan6G": [1, 2, 3],
        }
        client.session.get.side_effect = [
            _response(),
            _response(json.dumps(TOPO_NODES)),
            _response(json.dumps(reply)),
            _response(json.dumps(reply)),
            _response(),
            _response(json.dumps(reply)),
            _response(json.dumps(reply)),
        ]

        with self.assertLogs(level="DEBUG") as logs:
            self.assertIsNone(client._try_topology())

        text = "\n".join(logs.output)
        self.assertIn("unexpected response", text)
        self.assertIn("'IF_ERRORSTR': 'SUCC'", text)
        self.assertIn("'wlan6G': 'list[3]'", text)
        self.assertIn("'+other_keys': 2", text)
        self.assertNotIn("secret-host", text)
        self.assertNotIn("02:00:00:00:09:09", text)
        self.assertNotIn("AA-BB-CC-DD-EE-FF", text)

    def test_non_json_agent_reply_logs_no_text_and_the_url_hides_the_mac(self):
        client = self._client()
        body = "AA-BB-CC-DD-EE-FF 192.168.1.20 secret-host"
        request = MagicMock(url="http://r/?ParentID=aa:bb:cc:dd:ee:ff&Action=GetTopoData")
        request.headers = {}
        replies = [
            _response(),
            _response(json.dumps(TOPO_NODES)),
            _response(body),
            _response(body),
            _response(),
            _response(body),
            _response(body),
        ]
        for i in (2, 3, 5, 6):
            replies[i].request = request
        client.session.get.side_effect = replies

        with self.assertLogs(level="DEBUG") as logs:
            self.assertIsNone(client._try_topology())

        text = "\n".join(logs.output)
        self.assertIn("non-JSON", text)
        self.assertIn("ParentID=<mac>", text)
        for leaked in ("AA-BB-CC-DD-EE-FF", "192.168.1.20", "secret-host", "aa:bb:cc:dd:ee:ff"):
            self.assertNotIn(leaked, text)

    def test_no_agents_returns_none(self):
        client = self._client()
        nodes = {"controllerData": {"instID": "MESH.CONTROLLER"}, "agentlay1": []}
        client.session.get.side_effect = [_response(), _response(json.dumps(nodes))]

        self.assertIsNone(client._try_topology())
        self.assertEqual(client.session.get.call_count, 2)

    def _router(self, client, answers, page=""):
        """Answer by Action; any other agent request gets the plain topology."""
        plain = json.dumps({"controllerData": {}, "agentlay1": [], "agentlay2": []})

        def get(url, **kwargs):
            if "_tag=mmTopology" in url:
                return _response(page)
            if "ParentID=" not in url:
                return _response(json.dumps(TOPO_NODES))
            for action, body in answers.items():
                if f"Action={action}&" in url:
                    return _response(json.dumps(body))
            return _response(plain)

        client.session.get.side_effect = get

    def _agent_actions_sent(self, client):
        return [
            c.args[0].split("Action=")[1].split("&")[0]
            for c in client.session.get.call_args_list
            if "ParentID=" in c.args[0]
        ]

    def test_action_that_returns_the_plain_topology_is_skipped_and_remembered(self):
        client = self._client()
        self._router(client, {"GetTopoData": TOPO_AGENT_CLIENTS})

        self.assertEqual(len(client._try_topology()), 2)
        self.assertEqual(self._agent_actions_sent(client), ["GetPopData", "GetTopoData"])

        client.session.get.reset_mock()
        self.assertEqual(len(client._try_topology()), 2)
        self.assertEqual(self._agent_actions_sent(client), ["GetTopoData"])

    def test_action_named_by_the_topology_page_is_tried_first_and_only_reads(self):
        client = self._client()
        page = (
            'url = base + "&ParentID=" + id + "&Action=GetAgentData";'
            'url = base + "&ParentID=" + id + "&Action=SET_ALIAS";'
        )
        self._router(client, {"GetAgentData": TOPO_AGENT_CLIENTS}, page)

        self.assertEqual(len(client._try_topology()), 2)
        self.assertEqual(self._agent_actions_sent(client), ["GetAgentData"])
        self.assertEqual(client._agent_action, "GetAgentData")

    def test_agents_without_clients_are_an_empty_success_not_a_failure(self):
        client = self._client()
        self._router(client, {"GetPopData": {"lan": {"MGET_INST_NUM": 0}}})

        self.assertEqual(client._try_topology(), [])
        self.assertEqual(client._topo_failures, 0)

    def test_html_error_from_one_action_does_not_skip_the_next(self):
        client = self._client()
        client._agent_action = "GetStale"
        plain = _response("<html><body>error</body></html>")
        client.session.get.side_effect = [
            _response(),
            _response(json.dumps(TOPO_NODES)),
            plain,
            _response(json.dumps(TOPO_AGENT_CLIENTS)),
        ]

        self.assertEqual(len(client._try_topology()), 2)
        self.assertEqual(client._agent_action, "GetPopData")

    def test_every_action_name_on_the_page_is_logged_even_when_not_tried(self):
        client = self._client()
        page = '"&ParentID=" + id + "&Action=getLower"; "?Action=SET_ALIAS"'
        self._router(client, {"GetPopData": TOPO_AGENT_CLIENTS}, page)

        with self.assertLogs(level="DEBUG") as logs:
            client._try_topology()

        self.assertIn("['getLower', 'SET_ALIAS']", "\n".join(logs.output))
        self.assertNotIn("getLower", "\n".join(self._agent_actions_sent(client)))
