#!/usr/bin/env python3
"""PWA 回归（owner 2026-12-17 手机全屏去地址栏）。"""
import io
import os
import sys
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

import pwa  # noqa: E402


class PwaTest(unittest.TestCase):
    def test_manifest_standalone_fullscreen(self):
        m = pwa.MANIFEST
        self.assertEqual(m["display"], "standalone")
        self.assertEqual(m["start_url"], "/admin/chats")
        self.assertEqual(m["scope"], "/")
        sizes = {(i["sizes"], i["purpose"]) for i in m["icons"]}
        self.assertIn(("192x192", "any"), sizes)
        self.assertIn(("512x512", "any"), sizes)
        self.assertIn(("512x512", "maskable"), sizes)

    def test_icons_real_png_sizes(self):
        from PIL import Image
        for size, maskable in ((192, False), (512, False), (512, True)):
            img = Image.open(io.BytesIO(pwa._icon_png(size, maskable)))
            self.assertEqual(img.size, (size, size))
            self.assertEqual(img.format, "PNG")

    def test_service_worker_never_caches_api(self):
        sw = pwa.SERVICE_WORKER_JS
        self.assertIn("startsWith('/admin/api/')", sw)
        self.assertIn("req.mode === 'navigate'", sw)
        self.assertIn("skipWaiting", sw)
        # 页面网络优先，不把后台 HTML 写进缓存
        self.assertNotIn("c.put(req", sw.split("navigate")[1])

    def test_head_and_install_prompt(self):
        self.assertIn('rel="manifest"', pwa.PWA_HEAD)
        self.assertIn("apple-mobile-web-app-capable", pwa.PWA_HEAD)
        self.assertIn("beforeinstallprompt", pwa.PWA_SCRIPT)
        self.assertIn("serviceWorker.register(", pwa.PWA_SCRIPT)
        # 现行注册带版本查询串破缓存 (如 ?v=11), 不锁死版本号;
        # scope 根路径 + updateViaCache none 保证 SW 及时更新。
        self.assertIn("'/service-worker.js?v=", pwa.PWA_SCRIPT)
        self.assertIn("{scope:'/', updateViaCache:'none'}",
                      pwa.PWA_SCRIPT)
        self.assertIn("display-mode: standalone", pwa.PWA_SCRIPT)
        # 内嵌横幅不遮挡：非 fixed、锚点聊天列表头下方（总览已删）
        self.assertNotIn("position:fixed", pwa.PWA_SCRIPT)
        self.assertIn("chats", pwa.PWA_SCRIPT)
        self.assertIn(".im-list-head", pwa.PWA_SCRIPT)

    def test_shell_and_login_injected(self):
        try:
            import admin_shell
        except ModuleNotFoundError:
            with open(os.path.join(ROOT, "admin_shell.py"),
                      encoding="utf-8") as f:
                shell = f.read()
            self.assertIn("PWA_HEAD", shell)
            self.assertIn("PWA_SCRIPT", shell)
        else:
            html = admin_shell.render_shell("members", "技师", "<div>x</div>")
            self.assertIn('rel="manifest"', html)
            self.assertIn("mhPwaBar", html)
        with open(os.path.join(ROOT, "admin.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("register_pwa(app)", src)
        self.assertIn("__PWA_HEAD__", src)
        self.assertIn("__PWA_SCRIPT__", src)
        with open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8") as f:
            self.assertIn("pwa.py", f.read())
        # 公网白名单不放行 PWA 路径（后台入口专用）
        with open(os.path.join(ROOT, "owner_send_service.py"),
                  encoding="utf-8") as f:
            owner = f.read()
        self.assertNotIn('"/manifest.webmanifest"', owner)
        self.assertNotIn('"/service-worker.js"', owner)


    def test_webview_disables_pwa_and_login_banner_in_card(self):
        s = pwa.PWA_SCRIPT
        # WebView 整段禁用（UA "; wv)"）
        self.assertIn(r"; wv\)", s)
        self.assertLess(s.index(r"; wv\)"),
                        s.index("serviceWorker.register("))
        # 登录页横幅插卡片内顶部，不做 body flex 项竖排遮挡
        self.assertIn("querySelector('.card .head')", s)
        self.assertIn("loginCard.insertBefore(bar, loginCard.firstChild)", s)
        self.assertIn("box-sizing:border-box", s)

if __name__ == "__main__":
    unittest.main()
