#!/usr/bin/env python3
"""PC 全屏模式回归（owner 2026-12-16 21:22）。

桌面取消居中窄容器、无导航栏、私聊三栏右面板常驻可收起；
手机端就是桌面端等比缩放。
"""
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


class DesktopFullscreenTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shell = read("admin_shell.py")
        cls.chats = read("chats_page.py")

    def test_desktop_wrap_full_width_no_nav(self):
        self.assertIn("@media (min-width:1024px)", self.shell)
        self.assertIn(".wrap{max-width:none;margin:0", self.shell)
        self.assertNotIn("body{padding-left:78px}", self.shell)
        self.assertNotIn("nav.sections", self.shell)
        self.assertNotIn("_nav_html", self.shell)

    def test_desktop_grids(self):
        # 总览/角色剧本/任务网格已删，保留成员/作品/记忆/设置
        for sel in (".mgrid", ".works-grid", "#memResults", ".set-top"):
            self.assertIn(sel, self.shell)

    def test_chats_three_columns_panel_resident(self):
        self.assertIn(".im.panel-open{grid-template-columns:330px",
                      self.chats)
        self.assertIn("placeDrawer", self.chats)
        self.assertIn("maybeAutoDrawer", self.chats)
        # 桌面常驻栏点外部不收
        self.assertIn("if(DESK_MQ.matches) return;", self.chats)

    def test_settings_three_cards_one_row(self):
        # owner 2026-12-16 21:52: PC 公网/账号/全局代理同行;
        # 守则卡已删
        self.assertIn("grid-template-columns:repeat(3,minmax(0,1fr))",
                      self.shell)
        self.assertIn("body:has(.set-top) .set-top{display:contents}",
                      self.shell)
        self.assertNotIn(".set-proto", self.shell)
        self.assertNotIn("@media (max-width:760px)", self.shell)

    def test_unified_control_spec(self):
        # owner 2026-12-16 21:50: 全后台控件同高 44/同圆角,
        # select/textarea 不再裸奔; 筛选行标签纵向+底线对齐
        self.assertIn("--ctl-h:44px", self.shell)
        self.assertIn("height:var(--ctl-h)", self.shell)
        self.assertIn("label{display:flex;flex-direction:column",
                      self.shell)
        for name in ("works_wall.py", "memory_hub.py"):
            body = read(name)
            self.assertIn("align-items:end", body, name)
            self.assertIn("margin:0", body, name)

    def test_leader_first_in_members_grid(self):
        # owner 2026-12-16 21:53: 领队固定第一格, 技师 88/1/2 顺排
        members = read("members_page.py")
        self.assertNotIn("leaderBox", members)
        self.assertIn("leaderHtml + list.map(memberCard)", members)
        self.assertIn("sort((a,b) => numKey(a) - numKey(b))", members)

    def test_no_mobile_adaptation(self):
        self.assertFalse(os.path.exists(os.path.join(ROOT, "mobile_css.py")))
        for name in ("admin_shell.py", "chats_page.py", "members_page.py"):
            src = read(name)
            self.assertNotIn("@media (max-width:760px)", src, name)
            self.assertNotIn("innerWidth <= 760", src, name)
        self.assertIn("width=980, viewport-fit=cover", read("pwa.py"))


if __name__ == "__main__":
    unittest.main()


class EmailEmbedTests(unittest.TestCase):
    """邮箱弹窗套壳+刷新不出 (owner 2026-12-16 23:12)。"""

    def test_email_js_not_raw_escaped(self):
        import fleet_extras
        # raw 字符串会把 \n 原样喂给浏览器导致整段语法错误
        self.assertNotIn("\\n", fleet_extras._EMAIL_JS)
        self.assertIn("emLoad(false);", fleet_extras._EMAIL_JS)

    def test_embed_single_layer(self):
        js = read("admin_shell.py")
        self.assertIn("classList.add('embed')", js)
        self.assertIn("padding:0!important", js)
        self.assertIn("body.embed .em-shell", js)
