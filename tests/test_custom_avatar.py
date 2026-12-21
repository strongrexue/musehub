import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import custom_avatar as ca


class CustomAvatarTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        ca.AVATAR_FILE = os.path.join(self.tmp.name, "avatars.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_set_get_reset(self):
        ca.set_avatar("88", {"gradient": ["#112233", "#445566"],
                             "text": "狐"})
        got = ca.get_avatars()["88"]
        self.assertEqual(got["gradient"], ["#112233", "#445566"])
        self.assertEqual(got["text"], "狐")
        self.assertTrue(ca.reset_avatar("88"))
        self.assertEqual(ca.get_avatars(), {})

    def test_leader_and_image(self):
        img = "data:image/jpeg;base64," + "A" * 100
        ca.set_avatar("leader", {"image": img, "text": "领"})
        self.assertEqual(ca.get_avatars()["leader"]["image"], img)
        ca.set_avatar("leader", {"image": ""})
        self.assertNotIn("image", ca.get_avatars()["leader"])

    def test_validation(self):
        for bad in ({"gradient": ["red", "#445566"]},
                    {"text": "三个字"},
                    {"image": "data:text/html;base64,AAAA"},
                    {}):
            with self.assertRaises(ValueError):
                ca.set_avatar("1", bad)

    def test_default_gradient_deterministic(self):
        self.assertEqual(ca.default_gradient("member-1"),
                         ca.default_gradient("member-1"))
        self.assertEqual(len(ca.default_gradient("member-1")), 2)
        self.assertEqual(ca.default_gradient("leader"),
                         ["#7c5cff", "#b18cff"])


if __name__ == "__main__":
    unittest.main()
