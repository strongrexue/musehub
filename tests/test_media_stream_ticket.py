"""私聊媒体流式票据回归 (2026-12-21 视频黑屏根治)。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

import private_chat


class MediaStreamTicketTest(unittest.TestCase):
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

if __name__ == "__main__":
    unittest.main()
