#!/usr/bin/env python3
"""后台骨架（admin_shell）测试: 导航渲染（总览/任务/角色剧本已删）、
未登录拦截、成员详情 404/200、设置归拢。假数据，不碰真实环境/网络。

运行: PYTHONPATH=/tmp/pylibs:$PWD python3 -m unittest tests.test_admin_shell -v
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)


class CommonJsSyntaxTest(unittest.TestCase):
    def test_fmt_extra_left_no_param_shadow(self):
        # 2026-12-17: 参数 yi 与 const yi 同名使全站共享 JS 语法错误,
        # 所有后台页面加载不出来。内层变量必须改名。
        with open(os.path.join(ROOT, "admin_shell.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("function fmtExtraLeft(v, yi)", src)
        self.assertNotIn("const yi =", src)
        self.assertIn("const yiCalc =", src)

    def test_avatar_video_node_reuse(self):
        # 2026-12-17: 未读轮询整表重建使侧栏头像视频反复
        # 重载频闪、切换卡顿。视频节点必须复用、离屏暂停,
        # 气泡只播最后一条, 详情全队预取+缓存先显。
        def read(name):
            with open(os.path.join(ROOT, name),
                      encoding="utf-8") as f:
                return f.read()
        shell = read("admin_shell.py")
        chats = read("chats_page.py")
        members = read("members_page.py")
        self.assertIn("function setHtmlPreservingAvatarVideos", shell)
        self.assertIn('data-avatar-wid="', shell)
        self.assertIn("IntersectionObserver", shell)
        self.assertIn(
            "setHtmlPreservingAvatarVideos($('#workerList')", chats)
        self.assertIn(
            "setHtmlPreservingAvatarVideos($('#switchMenu')", chats)
        self.assertIn(
            "setHtmlPreservingAvatarVideos(ha,", chats)
        self.assertIn(
            "setHtmlPreservingAvatarVideos($('#members')", members)
        self.assertIn("function avatarMotionOn()", chats)
        self.assertIn("function prefetchAllDetails", chats)
        self.assertIn("prefetchAllDetails();", chats)
        self.assertIn("prefetchOnHover", chats)
        # 未缓存切换不得先等 sync 同步增量才上屏
        load = chats.split("async function loadDetail")[1]
        load = load.split("let LOADALL_SEQ")[0]
        self.assertIn("d = await fetchDetail(wid, sid);", load)

    def test_avatar_local_cache_preload_no_old_flash(self):
        # owner 2026-12-17: 每次加载先闪旧头像。共用脚本须
        # Cache Storage 预载新动画, 未就绪白底占位不显旧头像。
        def read(name):
            with open(os.path.join(ROOT, name),
                      encoding="utf-8") as f:
                return f.read()
        shell = read("admin_shell.py")
        chats = read("chats_page.py")
        members = read("members_page.py")
        private = read("private_chat.py")
        self.assertIn("MH_AVATAR_VERSION = 'alpha-activity1'", shell)
        self.assertIn("caches.open(MH_AVATAR_CACHE)", shell)
        self.assertIn("cache.match(path)", shell)
        self.assertIn("const MH_AVATAR_PRELOAD = preloadAvatarVideos", shell)
        self.assertIn("MH_AVATAR_CACHE", shell)
        self.assertIn("loadAvatarMedia(wid, 'video', scene)", chats)
        self.assertIn("cachedAvatarVideo(CURRENT.worker_id", chats)
        self.assertIn("loadAvatarMedia(wid, 'video', scene)", members)
        self.assertNotIn("fullbody1", chats + members)
        self.assertIn("stale-while-revalidate=604800", private)

try:
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient
    import admin_shell
except ImportError as e:  # 本地没装 fastapi 时跳过（容器镜像里有）
    raise unittest.SkipTest(f"fastapi unavailable: {e}")

WORKERS = {
    "1": {"label": "1号技师", "account_id": "acc-1", "proxy": None},
    "2": {"label": "2号技师", "account_id": "acc-2",
          "proxy": {"server": "http://proxy.test:8080"}},
    "88": {"label": "88号技师", "account_id": "", "proxy": None},
}
PRESENCE = {"1": {"present": True, "enabled": True},
            "2": {"present": True, "enabled": True},
            "88": {"present": False, "enabled": False}}
IN_FLIGHT = {"1": 2, "2": 0, "88": 0}
ACCOUNTS = [
    {"id": "acc-1", "label": "w1-acc", "source": "musehub", "enabled": True},
    {"id": "acc-2", "label": "w2-acc", "source": "musehub", "enabled": True},
    {"id": "acc-x", "label": "未入编账号", "source": "musehub",
     "enabled": True},
]


def fake_admin_worker(wid, cfg, tests=None, session_present=None):
    """模拟 admin._admin_worker 的口径: 状态自动算、代理只给 server。"""
    if not session_present:
        status = "离线"
    elif IN_FLIGHT.get(wid, 0) > 0:
        status = "工作中"
    else:
        status = "待命"
    proxy = cfg.get("proxy")
    return {"id": wid, "label": cfg["label"], "status": status,
            "in_flight": IN_FLIGHT.get(wid, 0),
            "session_present": bool(session_present),
            "installed": True, "upload_key_masked": "专属已设置",
            "proxy": ({"server": proxy["server"], "username": "",
                       "has_password": False} if proxy else None),
            "proxy_test": (tests or {}).get(wid)}


def make_client():
    app = FastAPI()

    def check_session(authorization):
        if authorization != "Bearer good-token":
            raise HTTPException(status_code=401, detail="bad session token")
        return "good-token"

    admin_shell.register_admin_shell(app, {
        "check_session": check_session,
        "get_workers": lambda: dict(WORKERS),
        "admin_worker": fake_admin_worker,
        "accounts_view": lambda: [
            {**a, "onboarded": a["id"] in ("acc-1", "acc-2"),
             "role": "worker" if a["id"] in ("acc-1", "acc-2") else None,
             "worker_id": None} for a in ACCOUNTS],
        "load_proxy_tests": lambda: {
            "2": {"ok": True, "exit_ip": "203.0.113.7",
                  "latency_ms": 42, "tested_at": "2026-12-16T10:00:00"}},
        "list_session_presence": lambda: dict(PRESENCE),
        "list_all_accounts": lambda: list(ACCOUNTS),
        "leader_view": lambda: {
            "label": "领队", "session_present": True, "in_flight": 1,
            "send_key_masked": "专属已设置",
            "proxy": {"server": "http://proxy.test:20201",
                      "username": "", "has_password": False},
            "proxy_test": {"ok": True, "exit_ip": "203.0.113.9",
                           "latency_ms": 55},
            "account": {"id": "acc-leader", "label": "leader-acc",
                        "source": "musehub", "enabled": True},
            "notes": ""},
    })
    return TestClient(app)


AUTH = {"Authorization": "Bearer good-token"}


class NavRenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = make_client()

    def test_no_nav_and_overview_redirect(self):
        # 总览与导航栏已删: 旧址 302 回聊天，入口走聊天页图标
        r = self.client.get("/admin/overview", follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.headers["location"], "/admin/chats")
        r = self.client.get("/admin/members")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn('<nav class="sections">', r.text)
        self.assertNotIn('data-nav=', r.text)

    def test_shell_redirects_to_login_without_session(self):
        # 页面壳无数据; 无 token / 401 时前端跳回 / 登录页
        for path in ("/admin/members", "/admin/settings"):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertIn("musehub-admin-session", r.text, path)
            self.assertIn("location.replace('/?login=1')", r.text, path)

    def test_deleted_and_domain_pages_not_in_shell(self):
        # 任务/角色剧本已删; 作品/记忆真页面由各域模块挂载
        for path in ("/admin/tasks", "/admin/works", "/admin/memory",
                     "/admin/roles"):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 404, path)

    def test_members_page_is_card_grid(self):
        # owner 2026-12-16: 技师页换回卡片墙, 搜索/筛选/动作齐全
        r = self.client.get("/admin/members")
        self.assertEqual(r.status_code, 200)
        for needle in ("mgrid", "mcard", "mSearch", "mFilter",
                       "成员账号（统一全功能）", "leaderCard",
                       "memberCard", "quotaHtml",
                       "/admin/api/workers", "/admin/api/accounts",
                       "/admin/api/leader", "/test-proxy",
                       "/set-leader", "更换领队",
                       "轮换发送 Key",
                       "/admin/api/rotate-send-key", "min-height:44px",
                       "grid-template-columns:1fr"):
            self.assertIn(needle, r.text, needle)
        for gone in ("仅账号", "设为技师", "未入编", "安装单"):
            self.assertNotIn(gone, r.text, gone)
        # 不再是旧表格形态
        self.assertNotIn("<th>技师</th><th>账号</th>", r.text)

    def test_settings_aggregates_existing_entries(self):
        r = self.client.get("/admin/settings")
        self.assertEqual(r.status_code, 200)
        for needle in ("公网地址", "/admin/api/access", "后台账号",
                       "/admin/api/change-credentials",
                       # 桌面布局: 顶部两卡同排, 宽屏三卡同行;
                       # 手机端就是桌面端 980 等比缩放, 无堆叠适配
                       "set-top",
                       "grid-template-columns:repeat(2,minmax(0,1fr))",
                       "grid-template-columns:repeat(3,minmax(0,1fr))"):
            self.assertIn(needle, r.text)
        self.assertNotIn(
            ".set-top{grid-template-columns:minmax(0,1fr);gap:10px}",
            r.text)
        # owner 2026-12-16: 领队操作统一到技师页, 设置页不再有领队区块
        for gone in ("更换领队", "leaderSelect", "leaderChangeBtn",
                     "leaderTestBtn", "leaderInstallBtn",
                     "rotateSendKeyBtn", "/admin/api/rotate-send-key",
                     # owner 2026-12-16: 五件套改卡片弹窗, 设置页区块撤
                     "fiveFilesCard", "五件套编辑", "fiveFilesEditor", "协议通道", "set-proto", "protoToggleBtn",
                     "/admin/api/proto-settings"):
            self.assertNotIn(gone, r.text, gone)


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = make_client()

    def test_api_requires_session(self):
        for path in ("/admin/api/members/1",):
            self.assertEqual(self.client.get(path).status_code, 401, path)
            bad = self.client.get(
                path, headers={"Authorization": "Bearer nope"})
            self.assertEqual(bad.status_code, 401, path)

    def test_overview_api_gone(self):
        r = self.client.get("/admin/api/overview", headers=AUTH)
        self.assertEqual(r.status_code, 404)

    def test_member_detail_200_aggregation(self):
        r = self.client.get("/admin/api/members/2", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual(d["worker"]["label"], "2号技师")
        self.assertEqual(d["worker"]["status"], "待命")
        self.assertEqual(d["worker"]["proxy_test"]["exit_ip"],
                         "203.0.113.7")
        self.assertEqual(d["account"]["label"], "w2-acc")
        self.assertEqual(d["quota"]["status"], "placeholder")
        self.assertEqual(d["quota"]["endpoint"],
                         "/admin/api/quota/snapshots")
        self.assertNotIn("tasks", d)  # 任务聚合已删
        # 代理密码等敏感字段不出现在聚合结果里
        self.assertNotIn("password", r.text.replace("has_password", ""))

    def test_leader_detail_same_spec(self):
        # owner 2026-12-16 21:36: 领队详情与技师同规格
        r = self.client.get("/admin/api/members/leader", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual(d["worker"]["label"], "领队")
        self.assertEqual(d["worker"]["proxy"]["server"],
                         "http://proxy.test:20201")
        self.assertEqual(d["worker"]["proxy_test"]["exit_ip"],
                         "203.0.113.9")
        self.assertEqual(d["account"]["label"], "leader-acc")

    def test_card_button_order_edit_first(self):
        # owner 2026-12-16 21:36: 编辑排第一, 领队补测代理/详情
        r = self.client.get("/admin/members")
        wk = r.text.split("function memberCard")[1].split(
            "function leaderCard")[0]
        self.assertLess(wk.index('data-act="edit"'),
                        wk.index('data-act="test"'))
        ld = r.text.split("function leaderCard")[1].split(
            "function unboardedCard")[0]
        order = [ld.index(x) for x in (
            'data-act="edit-leader"', 'data-act="test-leader"',
            'data-act="test-proxy-leader"',
            'data-act="relogin-leader"', 'data-act="detail"',
            'data-act="change-leader"')]
        self.assertEqual(order, sorted(order))
        self.assertIn("pxLeaderServer", r.text)
        self.assertIn("/admin/api/leader/test-proxy", r.text)

    def test_member_detail_404(self):
        r = self.client.get("/admin/api/members/999", headers=AUTH)
        self.assertEqual(r.status_code, 404)

    def test_member_page_removed_detail_is_modal(self):
        # 详情改弹窗 (owner 2026-12-16 21:40): 详情页路由撤,
        # 聚合 API 保留给弹窗。
        r = self.client.get("/admin/member/999")
        self.assertEqual(r.status_code, 404)
        r = self.client.get("/admin/members")
        self.assertIn("openDetail", r.text)
        self.assertNotIn("/admin/member/", r.text)

    def test_shell_routes_match_registered(self):
        app_paths = {getattr(rt, "path", "") for rt in
                     self.client.app.routes}
        for entry in admin_shell.SHELL_ROUTES:
            _method, path = entry.split(" ", 1)
            self.assertIn(path, app_paths, entry)


class AdminMountTest(unittest.TestCase):
    def test_admin_py_mount_point_and_nav(self):
        with open(os.path.join(ROOT, "admin.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("from admin_shell import register_admin_shell", src)
        # 旧主页/总览已撤: /admin 直达聊天
        self.assertIn('RedirectResponse(url="/admin/chats"', src)
        self.assertIn("/admin/settings?must_change=1", src)
        self.assertIn('@app.get("/admin", include_in_schema=False)', src)
        self.assertNotIn("旧版主页", src)


class LocalTimeTest(unittest.TestCase):
    def test_common_js_forces_shanghai(self):
        self.assertIn("const MH_TZ = Intl.DateTimeFormat()"
                      ".resolvedOptions().timeZone",
                      admin_shell._COMMON_JS)
        self.assertIn("timeZone: MH_TZ", admin_shell._COMMON_JS)
        self.assertIn("fmtLocalTime(at)", admin_shell._COMMON_JS)
        self.assertIn("fmtResetLocalTime(reset)", admin_shell._COMMON_JS)


class NoBrandHeaderTest(unittest.TestCase):
    def test_shell_has_no_brand_header(self):
        # owner 2026-12-16 21:28: 左上角 musehub 管理后台删掉
        html = admin_shell.render_shell("members", "技师", "<div>x</div>")
        self.assertNotIn('class="topbar"', html)
        self.assertNotIn('class="brand"', html)
        self.assertNotIn("<small>管理后台</small>", html)
        self.assertIn('<link rel="icon"', html)
        self.assertIn("<title>musehub · 技师</title>", html)



class DesktopViewportTest(unittest.TestCase):
    def test_chats_uses_exact_desktop_viewport_on_phone(self):
        # 2026-12-20: 手机端就是桌面端, 全后台 980 布局视口等比缩放
        html = admin_shell.render_shell("chats", "私聊", "<div>x</div>")
        self.assertIn(
            '<meta name="viewport" content="width=980, viewport-fit=cover, '
            'interactive-widget=resizes-content">',
            html)
        self.assertIn("text-size-adjust:100%", html)
        # 原生缩放锁死在 980 等比倍率, 放大走手动整页 transform
        for needle in ("minimum-scale=", "initial-scale=",
                       "maximum-scale=", "user-scalable=no",
                       "__mhManualZoom"):
            self.assertIn(needle, html, needle)
        for active in ("members", "settings", "works", "memory"):
            page = admin_shell.render_shell(active, "页", "<div>x</div>")
            self.assertIn(
                "width=980, viewport-fit=cover, "
                "interactive-widget=resizes-content", page, active)
            self.assertNotIn("width=device-width", page, active)
            self.assertNotIn("musehub-mobile-css", page, active)


class ThemeToggleTest(unittest.TestCase):
    def test_three_mode_theme_persisted_globally(self):
        # owner 2026-12-17: 深浅主题恢复浅/深/跟随系统三档持久
        html = admin_shell.render_shell("members", "技师", "<div>x</div>")
        self.assertIn("musehub-theme", html)
        self.assertIn('html[data-theme="dark"]', html)
        self.assertIn("mhCycleTheme", html)
        self.assertIn("◐ 系统", html)
        self.assertIn("☀ 浅色", html)
        self.assertIn("☾ 深色", html)
        # boot 脚本在样式前, 首帧定主题防闪烁
        self.assertLess(html.index("dataset.themeMode"),
                        html.index("<style>"))
        for name in ("chats_page.py",):
            with open(os.path.join(ROOT, name), encoding="utf-8") as f:
                src = f.read()
            self.assertNotIn("prefers-color-scheme", src, name)
            self.assertIn('html[data-theme="dark"]', src, name)
        with open(os.path.join(ROOT, "members_page.py"),
                  encoding="utf-8") as f:
            members = f.read()
        self.assertIn('class="mh-theme-btn mtheme"', members)
        self.assertIn('data-theme-icon="1"', members)
        self.assertLess(members.index('id="avatarMotionBtn"'),
                        members.index('class="mh-theme-btn mtheme"'))

    def test_theme_not_in_settings_page(self):
        r = make_client().get("/admin/settings")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("<h2>主题</h2>", r.text)
        self.assertNotIn('class="mh-theme-btn', r.text)


if __name__ == "__main__":
    unittest.main()
