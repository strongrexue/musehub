"""群/私聊媒体流式票据回归 (2026-12-21 视频黑屏根治)。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

import group_chat
import private_chat


class MediaStreamTicketTest(unittest.TestCase):
    def test_group_ticket_scope_and_expiry(self):
        ticket, exp = group_chat.make_group_file_ticket("g1")
        self.assertTrue(
            group_chat.verify_group_file_ticket("g1", ticket))
        self.assertFalse(
            group_chat.verify_group_file_ticket("g2", ticket))
        self.assertFalse(group_chat.verify_group_file_ticket(
            "g1", ticket, now=exp + 1))
        self.assertFalse(
            group_chat.verify_group_file_ticket("g1", "bad"))

    def test_chat_ticket_scope_and_expiry(self):
        ticket, exp = private_chat.make_chat_file_ticket(
            "1", "seg.mp4")
        self.assertTrue(private_chat.verify_chat_file_ticket(
            "1", "seg.mp4", ticket))
        self.assertFalse(private_chat.verify_chat_file_ticket(
            "2", "seg.mp4", ticket))
        self.assertFalse(private_chat.verify_chat_file_ticket(
            "1", "other.mp4", ticket))
        self.assertFalse(private_chat.verify_chat_file_ticket(
            "1", "seg.mp4", ticket, now=exp + 1))

    def test_frontend_no_group_blob_queue(self):
        root = os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))
        with open(os.path.join(root, "chats_page.py"),
                  encoding="utf-8") as fh:
            page = fh.read()
        hydrate = page[page.index("async function hydrateGroupMedia"):]
        hydrate = hydrate[:hydrate.index("/* 群语音条播放")]
        self.assertNotIn("res.blob()", hydrate)
        self.assertIn("gStreamUrl", hydrate)
        self.assertIn("IntersectionObserver", hydrate)


if __name__ == "__main__":
    unittest.main()
