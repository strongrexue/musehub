import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import chats_page  # noqa: E402
import members_page  # noqa: E402


class ChatEntryTest(unittest.TestCase):
    def test_member_and_settings_icons_right_of_new_group(self):
        body = chats_page.CHATS_BODY
        self.assertLess(body.index('id="newGroupBtn"'),
                        body.index('id="membersBtn"'))
        self.assertLess(body.index('id="membersBtn"'),
                        body.index('id="settingsBtn"'))
        self.assertIn('aria-label="技师"', body)
        self.assertIn('aria-label="设置"', body)
        self.assertNotIn('技师设置', body)
        js = chats_page.CHATS_JS
        self.assertIn("openEmbedModal('技师', '/admin/members?embed=1')", js)
        self.assertIn("openEmbedModal('设置', '/admin/settings?embed=1')", js)

    def test_group_composer_has_no_outer_glass_frame(self):
        css = chats_page.CHATS_CSS
        self.assertNotIn(".grp-card,.grp-composer,.grp-side-head", css)
        self.assertIn(
            ".grp-composer{background:transparent!important;border:0!important;",
            css)
        self.assertIn("box-shadow:none!important;border-radius:0!important;",
                      css)
        self.assertIn("backdrop-filter:none!important}", css)

    def test_members_page_desktop_no_bounce(self):
        with open(os.path.join(ROOT, "admin_shell.py"),
                  encoding="utf-8") as f:
            shell = f.read()
        self.assertNotIn("MOBILE_CHAT_BOOT_JS", shell)
        # 980 桌面视口统一定义在 pwa.DESKTOP_VIEWPORT, 壳只引用
        self.assertIn(
            "from pwa import DESKTOP_VIEWPORT, PWA_HEAD, PWA_SCRIPT",
            shell)
        import pwa
        self.assertIn(
            "width=980, viewport-fit=cover, "
            "interactive-widget=resizes-content",
            pwa.DESKTOP_VIEWPORT)
        self.assertIn('class="mback" href="/admin/chats"',
                      members_page.MEMBERS_BODY)

    def test_backend_root_goes_straight_to_chat(self):
        with open(os.path.join(ROOT, "admin.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn('request.query_params.get("login") != "1"', src)
        self.assertIn('RedirectResponse(url="/admin/chats"', src)
        with open(os.path.join(ROOT, "admin_shell.py"),
                  encoding="utf-8") as f:
            shell = f.read()
        self.assertIn("location.replace('/?login=1')", shell)


if __name__ == "__main__":
    unittest.main()
