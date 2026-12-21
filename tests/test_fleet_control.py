import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import fleet_control as fc  # noqa: E402
from ability_modal import render_ability_modal  # noqa: E402


class FakeGw:
    def __init__(self, cookies):
        self.cookies = cookies

    def call_json(self, method, body=None, timeout=None, path_params=None):
        data = {
            "model.get": {"selected_model": "auto/auto", "display_name": "Auto",
                          "default_model": "auto/auto",
                          "available_models": [{"id": "auto/auto", "display_name": "Auto",
                                                "context_window_tokens": 350000}]},
            "config.get": {"config": {"llm": {"reasoning": {
                "root_agent": {"effort": "high"}, "subagent": {"effort": "medium"}}}}},
            "skills.list": {"skills": [{"id": "s1", "name": "技能一", "enabled": True}]},
            "connectors.list": {"connectors": [{"id": "gmail", "name": "Gmail",
                                                "state": "connected", "accounts": []}]},
            "custom_connectors.list": {"connectors": []},
            "egress.permissions": {"token": "x", "mode": "ask"},
            "permissions.settings": {"hitl_mode": "standard"},
            "egress.permissions.active": {"permissions": []},
            "credentials.list": {"credentials": [{"name": "c1", "domains": ["a.com"],
                                                 "token": "secret"}]},
            "spaces.list": {"spaces": [{"slug": "sp1", "name": "Space 一"}]},
            "node.list": {"nodes": [{"node_id": "n1", "display_name": "手机",
                                     "platform": "ios", "online": True,
                                     "commands_v2": [{"name": "contacts.search"}]}]},
            "voice.active_voice": {"voice_id": "v1", "voice_name": "音色一"},
            "voice.available_voices": {"voices": [{"id": "v1", "name": "音色一"}]},
            "identity": {"name": "Muse", "tagline": "伙伴"},
            "avatar.assets": {"assets": [{"id": "status.idle"}]},
            "channels.status": {"channels": [{"provider": "email", "linked": True}]},
            "chat.themes": {"selected_theme_id": "default", "options": [{"id": "default"}]},
        }
        if method not in data:
            raise RuntimeError("route not found")
        return data[method]

    def close(self):
        pass


class FleetTest(unittest.TestCase):
    def test_read_all_sections(self):
        out = fc.read_fleet("88", fetch_cookies=lambda wid: "hatch_sess=x",
                            enabled=True, gateway_factory=FakeGw)
        self.assertTrue(out["ok"])
        s = out["sections"]
        self.assertEqual(s["model"]["data"]["display_name"], "Auto")
        self.assertEqual(s["model"]["data"]["available"][0]["context_window_tokens"], 350000)
        self.assertEqual(s["reasoning"]["data"]["root_effort"], "high")
        self.assertEqual(s["skills"]["data"][0]["disabled"], False)
        self.assertTrue(s["connectors"]["data"][0]["connected"])
        self.assertNotIn("token", s["security"]["data"]["permissions"])
        self.assertNotIn("token", s["security"]["data"]["credentials"][0])
        self.assertEqual(s["spaces"]["data"][0]["slug"], "sp1")
        self.assertTrue(s["device"]["data"]["nodes"][0]["online"])
        self.assertTrue(s["device"]["data"]["voice"]["available"][0]["selected"])
        self.assertEqual(s["native"]["data"]["identity"]["name"], "Muse")

    def test_modal_tabs(self):
        html = render_ability_modal()
        for label in ("模型", "技能", "连接器", "安全审计", "Spaces", "设备与音色", "原生能力"):
            self.assertIn(label, html)
        self.assertIn("overflow-x:auto", html)
        self.assertIn("abilityAgent", html)


if __name__ == "__main__":
    unittest.main()
