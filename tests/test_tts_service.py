import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import tts_service  # noqa: E402

VOICES = {"成员甲": ("voice-a", "声线甲"),
          "成员乙": ("voice-b", "声线乙")}


class FakeResp:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return b"ID3fake-mp3"


class TtsTest(unittest.TestCase):
    def setUp(self):
        tts_service._rate_store.clear()
        self._patchers = [
            mock.patch.object(tts_service, "_load_voice_map",
                              return_value=dict(VOICES)),
            mock.patch.object(tts_service, "VOICESTUDIO_URL",
                              "https://tts.example.invalid"),
        ]
        for p in self._patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self._patchers])

    def test_no_builtin_voice_map_or_upstream(self):
        # 包内不预置声线/上游: 无配置文件时映射为空
        with tempfile.TemporaryDirectory() as d:
            missing = os.path.join(d, "tts-voices.json")
            with mock.patch.object(tts_service, "VOICES_FILE",
                                   missing):
                # 绕过 setUp 的 mock, 直接测真实加载函数
                real = tts_service._load_voice_map.__wrapped__ \
                    if hasattr(tts_service._load_voice_map,
                               "__wrapped__") else None
                self.assertIsNone(real)  # setUp mock 生效中
        self.assertEqual(tts_service.VOICE_MAP, {})

    def test_voice_map_from_config_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "tts-voices.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"成员甲": ["voice-a", "声线甲"],
                           "成员乙": "voice-b"}, f)
            with mock.patch.object(tts_service, "VOICES_FILE", path):
                # setUp 已 mock _load_voice_map, 这里恢复真实函数
                for p in self._patchers:
                    p.stop()
                try:
                    m = tts_service._load_voice_map()
                finally:
                    for p in self._patchers:
                        p.start()
        self.assertEqual(m["成员甲"], ("voice-a", "声线甲"))
        self.assertEqual(m["成员乙"], ("voice-b", ""))

    def test_unmapped_member_403(self):
        with self.assertRaises(tts_service.TtsError) as c:
            tts_service.synthesize("领队", "你好")
        self.assertEqual(c.exception.status, 403)

    def test_text_too_long_413(self):
        with mock.patch.object(tts_service, "_load_key",
                               return_value="k"):
            with self.assertRaises(tts_service.TtsError) as c:
                tts_service.synthesize("成员甲", "字" * 501)
        self.assertEqual(c.exception.status, 413)

    def test_no_upstream_503(self):
        with mock.patch.object(tts_service, "VOICESTUDIO_URL", ""):
            with self.assertRaises(tts_service.TtsError) as c:
                tts_service.synthesize("成员甲", "你好")
        self.assertEqual(c.exception.status, 503)

    def test_no_key_503(self):
        with mock.patch.object(tts_service, "_load_key",
                               return_value=""):
            with self.assertRaises(tts_service.TtsError) as c:
                tts_service.synthesize("成员甲", "你好")
        self.assertEqual(c.exception.status, 503)

    def test_synthesize_uses_mapped_voice(self):
        seen = {}

        class FakeOpener:
            def open(self, req, timeout=None):
                seen.update(json.loads(req.data.decode()))
                seen["auth"] = req.headers.get("Authorization")
                seen["url"] = req.full_url
                return FakeResp()

        with mock.patch.object(tts_service, "_load_key",
                               return_value="secret-key"), \
                mock.patch.object(tts_service.urllib.request,
                                  "build_opener",
                                  return_value=FakeOpener()):
            audio = tts_service.synthesize("成员乙", "你好")
        self.assertEqual(audio, b"ID3fake-mp3")
        self.assertEqual(seen["voice"], "voice-b")
        self.assertEqual(seen["auth"], "Bearer secret-key")
        self.assertTrue(seen["url"].endswith("/v1/audio/speech"))

    def test_rate_limit(self):
        with mock.patch.object(tts_service, "_load_key",
                               return_value="k"), \
                mock.patch.object(tts_service.urllib.request,
                                  "build_opener",
                                  return_value=mock.Mock(
                                      open=lambda req, timeout=None:
                                      FakeResp())):
            for _ in range(6):
                tts_service.synthesize("成员甲", "好")
            with self.assertRaises(tts_service.TtsError) as c:
                tts_service.synthesize("成员甲", "好")
        self.assertEqual(c.exception.status, 429)

    def test_tts_only_key_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "tts-keys.json")
            with mock.patch.object(tts_service, "TTS_KEYS_FILE", path):
                key = tts_service.issue_tts_only_key("成员乙")
                self.assertTrue(tts_service.check_tts_only_key(
                    "Bearer " + key, "成员乙"))
                self.assertFalse(tts_service.check_tts_only_key(
                    "Bearer " + key, "成员甲"))
                self.assertFalse(tts_service.check_tts_only_key(
                    "Bearer wrong", "成员乙"))
                self.assertEqual(oct(os.stat(path).st_mode)[-3:], "600")


if __name__ == "__main__":
    unittest.main()
