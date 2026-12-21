import os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import owner_send_service as owner

class UnifiedMembersTest(unittest.TestCase):
    def test_former_account_only_is_full_member(self):
        old=(owner._get_worker_configs, owner._load_accounts_file, owner.load_leader_record)
        owner._get_worker_configs=lambda: {"88":{"label":"88号技师","account_id":"a88"}}
        owner._load_accounts_file=lambda path: [
            {"id":"a88","label":"88号技师"},
            {"id":"mhub-baihe","label":"7号技师","member_id":"7"},
            {"id":"leader-acc","label":"领队"}]
        owner.load_leader_record=lambda: {"account_id":"leader-acc","label":"领队"}
        try:
            members=owner.get_workers()
            # 统一全功能: role/onboarded 旧标记已剥除,
            # 只看 is_leader/dispatch_enabled。
            self.assertNotIn("role",members["7"])
            self.assertNotIn("onboarded",members["7"])
            self.assertFalse(members["7"]["is_leader"])
            self.assertTrue(members["7"]["dispatch_enabled"])
            self.assertNotIn("leader",members)
            self.assertTrue(owner.is_dispatch_member("7"))
            self.assertFalse(owner.is_dispatch_member("leader"))
        finally:
            owner._get_worker_configs,owner._load_accounts_file,owner.load_leader_record=old

    def test_members_chats_js_syntax(self):
        # 2026-12-18 取消入编残片 (多余 ]), / 孤儿 : ['交付'...])
        # 让技师页+私聊页主脚本语法错误整页加载不出, 锁死回归。
        import shutil, subprocess
        node=shutil.which("node")
        if not node:
            self.skipTest("node unavailable")
        import chats_page, members_page
        for name, js in (("members", members_page.MEMBERS_JS),
                         ("chats", chats_page.CHATS_JS)):
            with tempfile.NamedTemporaryFile(
                    "w", suffix=".js", delete=False,
                    encoding="utf-8") as f:
                f.write(js); path=f.name
            try:
                r=subprocess.run([node, "--check", path],
                                 capture_output=True, text=True)
                self.assertEqual(r.returncode, 0,
                                 f"{name} JS syntax: {r.stderr[:400]}")
            finally:
                os.unlink(path)

    def test_proxy_result_survives_rerender(self):
        # 2026-12-21 测代理结果一闪而过: setRes 后 loadMembers
        # 重建卡片 DOM 把结果冲掉。结果须存 MRES 状态随卡片渲染,
        # 且测代理先刷新再写结果 (技师+领队同口径)。
        import members_page
        js = members_page.MEMBERS_JS
        self.assertIn("const MRES = {};", js)
        self.assertIn("MRES[id] = {ok: !!ok", js)
        self.assertIn("resHtml('res-' + mid)", js)
        self.assertIn("resHtml('res-leader')", js)
        for marker in ("setRes('res-' + wid, !!r.ok, r.ok ?",
                       "setRes('res-leader', !!r.ok, r.ok ?"):
            i = js.index(marker)
            self.assertLess(js.rindex("await loadMembers(false);", 0, i), i)

    def test_no_task_entries(self):
        root=os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        src={n:open(os.path.join(root,n),encoding='utf-8').read() for n in ('admin_shell.py','chats_page.py','works_wall.py','memory_hub.py','admin.py')}
        # 角色剧本/Playbook/巡检/任务注册表模块已删
        for gone in ('roles_page.py','role_library.py','playbook_engine.py',
                     'patrol_service.py','task_registry.py'):
            self.assertFalse(os.path.exists(os.path.join(root,gone)),gone)
        self.assertNotIn('data-ov-modal="/admin/tasks"',src['admin_shell.py'])
        self.assertNotIn('data-dtab="tasks"',src['chats_page.py'])
        self.assertNotIn('data-more="tasks"',src['chats_page.py'])
        self.assertNotIn('/admin/tasks?task_code=',src['works_wall.py'])
        self.assertNotIn('value="tasks"',src['memory_hub.py'])
        self.assertNotIn('register_task_admin(app',src['admin.py'])

    def test_private_more_menu(self):
        # 2026-12-18 私聊更多菜单: 删对话内搜索/刷新额度,
        # 详情技师页同款额度中心, 加邮箱只当前账号。
        import chats_page
        self.assertNotIn('data-more="search"', chats_page.CHATS_BODY)
        self.assertNotIn('data-more="quota"', chats_page.CHATS_BODY)
        self.assertNotIn('chatSearch', chats_page.CHATS_JS)
        self.assertIn('data-more="email"', chats_page.CHATS_BODY)
        self.assertIn('/admin/email?worker=', chats_page.CHATS_JS)
        self.assertIn('openEmbedModal', chats_page.CHATS_JS)
        self.assertNotIn("location.href = '/admin/", chats_page.CHATS_JS)
        # 保留记忆/作品/邮箱/能力/灵魂；角色剧本入口已删
        for k in ('memory','works','email','ability','soul'):
            self.assertIn(f'data-more="{k}"', chats_page.CHATS_BODY)
        self.assertNotIn('data-more="roles"', chats_page.CHATS_BODY)
        self.assertIn('qcenter', chats_page.CHATS_JS)
        self.assertIn('额度中心 · ', chats_page.CHATS_JS)
        root=os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        fleet=open(os.path.join(root,'fleet_extras.py'),encoding='utf-8').read()
        self.assertIn('def email_page(worker: str = "")', fleet)
        self.assertIn('EM_ONLY', fleet)

if __name__=="__main__":
    unittest.main()

