import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import approval_cards as ac


def _raw(expires=None):
    now = int(time.time() * 1000)
    return {"pending_approvals": [{
        "approval_id": "ap-1", "status": "pending",
        "requested_at_ms": now - 1000,
        "request_expires_at_ms": expires or now + 600000,
        "message_revision": 0,
        "display": {
            "summary_title": "Share info with example.com",
            "short_explanation": "合成语音 Bearer abc123secret",
            "detail_rows": [{"label": "Host",
                             "value": "tts.example.com"}],
            "permission_question": {
                "text": "Allow {assistant} to share?"},
        },
        "scope": {"thread_id": "sess-1"},
        "decision_options": [
            {"kind": "allow_once", "label_text": "Allow once"},
            {"kind": "allow_always",
             "label": {"kind": "allow_always_scoped",
                       "scope": "destination_domain"},
             "label_text": "Always allow this site"},
            {"kind": "deny", "label_text": "Deny"},
        ],
    }]}


class NormalizeTest(unittest.TestCase):
    def test_card_shape_and_sanitize(self):
        rows = ac.normalize_approvals(_raw(), "mhub-x", "7号技师")
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["session_id"], "sess-1")
        self.assertIn("7号技师", r["title"])
        self.assertNotIn("abc123secret", r["summary"])
        self.assertEqual([o["label"] for o in r["options"]],
                         ["允许一次", "一直允许", "拒绝"])
        self.assertEqual(r["options"][1]["scope"],
                         "destination_domain")

    def test_expired_dropped(self):
        rows = ac.normalize_approvals(
            _raw(expires=int(time.time() * 1000) - 1), "w", "x")
        self.assertEqual(rows, [])


class DecideTest(unittest.TestCase):
    def _ctx(self, calls):
        return {"get_workers": lambda: {"w1": {"label": "7号技师"}},
                "fetch_cookies": lambda w: "cookie"}

    def test_decide_validates_option(self):
        orig_list, orig_gw = ac.list_pending, ac._gateway
        try:
            ac.list_pending = lambda ctx, wid, use_cache=True: {
                "ok": True,
                "approvals": ac.normalize_approvals(_raw(), wid, "x")}
            calls = []
            ac._gateway = lambda ctx, wid, fn: calls.append(fn)
            bad = ac.decide(self._ctx(calls), "w1", "ap-1",
                            "allow_everything")
            self.assertFalse(bad["ok"])
            self.assertEqual(calls, [])
            ok = ac.decide(self._ctx(calls), "w1", "ap-1",
                           "allow_always", "destination_domain", 0)
            self.assertTrue(ok["ok"])
            self.assertEqual(len(calls), 1)
        finally:
            ac.list_pending, ac._gateway = orig_list, orig_gw


class FrontendTest(unittest.TestCase):
    def test_bars_mounted(self):
        import chats_page
        self.assertIn('data-approval-bar="private"',
                      chats_page.CHATS_BODY)
        self.assertNotIn('data-approval-bar="group"',
                         chats_page.CHATS_BODY)
        self.assertIn("/admin/api/approvals/decide",
                      chats_page.CHATS_JS)


if __name__ == "__main__":
    unittest.main()


class LongApprovalIdTest(unittest.TestCase):
    """connector-attempt-<64hex> 共82字符, 曾被80上限截尾致
    网关 unknown approval id (2026-12-22 网页端实测)。"""

    LONG_ID = "connector-attempt-" + "a" * 64

    def test_normalize_keeps_full_id(self):
        raw = _raw()
        raw["pending_approvals"][0]["approval_id"] = self.LONG_ID
        rows = ac.normalize_approvals(raw, "w", "x")
        self.assertEqual(rows[0]["id"], self.LONG_ID)
        self.assertEqual(len(rows[0]["id"]), 82)

    def test_decide_passes_full_id_and_maps_error(self):
        raw = _raw()
        raw["pending_approvals"][0]["approval_id"] = self.LONG_ID
        orig_list, orig_gw = ac.list_pending, ac._gateway
        seen = {}

        class FakeGW:
            def call_json(self, method, path_params=None, body=None,
                          timeout=None):
                seen["path_id"] = (path_params or {}).get(
                    "approval_id")
                seen["body_id"] = (body or {}).get("approval_id")
                raise RuntimeError(
                    'GatewayError: gateway status=404 payload='
                    '{"ok":false,"error":{"code":"not_found",'
                    '"message":"unknown approval id: x"}}')

        try:
            ac.list_pending = lambda ctx, wid, use_cache=True: {
                "ok": True,
                "approvals": ac.normalize_approvals(raw, wid, "x")}
            ac._gateway = lambda ctx, wid, fn: fn(FakeGW())
            ctx = {"get_workers": lambda: {"w1": {}},
                   "fetch_cookies": lambda w: "c"}
            r = ac.decide(ctx, "w1", self.LONG_ID, "allow_once",
                          None, 0)
            self.assertEqual(seen["path_id"], self.LONG_ID)
            self.assertEqual(seen["body_id"], self.LONG_ID)
            self.assertFalse(r["ok"])
            self.assertIn("已失效", r["error"])
            self.assertNotIn("GatewayError", r["error"])
        finally:
            ac.list_pending, ac._gateway = orig_list, orig_gw

    def test_frontend_no_alert(self):
        self.assertNotIn("alert(", ac.APPROVAL_JS)
        self.assertIn("ap-err", ac.APPROVAL_JS)
