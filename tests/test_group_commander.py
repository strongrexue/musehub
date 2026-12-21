#!/usr/bin/env python3
"""群聊领队指挥官回归 (2026-12-20 老板定: 所有群活先领队拆派)。

纯逻辑测试, 无 fastapi 也能跑:
  python3 -m unittest tests.test_group_commander
"""
import os
import sys
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

import group_chat as gc  # noqa: E402

MEMBERS = {
    "leader": {"label": "领队", "is_leader": True},
    "88": {"label": "88号技师"},
    "1": {"label": "1号技师", "quota_tier": "unlimited"},
    "2": {"label": "2号技师", "responsibilities": "视频生成"},
    "3": {"label": "3号技师", "responsibilities": "视频生成"},
    "4": {"label": "4号技师"},
    "5": {"label": "5号技师", "responsibilities": "配音旁白"},
    "6": {"label": "6号技师"},
    "7": {"label": "7号技师", "persona_name": "百合",
          "responsibilities": "短视频"},
    "8": {"label": "8号技师"},
    "9": {"label": "9号技师"},
    "10": {"label": "10号技师"},
    "11": {"label": "11号技师"},
}
IDS = list(MEMBERS)


def route(text, ids=IDS):
    return gc._commander_route(text, ids, MEMBERS)


class CommanderRouteTest(unittest.TestCase):
    def test_named_goes_leader_first(self):
        # 点名也不直派, 先交领队指挥官转派
        self.assertEqual(route("3号把这段视频做一下")[0], ["leader"])
        self.assertEqual(route("百合来一条竖屏")[0], ["leader"])
        self.assertEqual(route("11号剪辑一下")[0], ["leader"])
        self.assertEqual(route("领队你看看")[0], ["leader"])

    def test_88_named_goes_leader_first(self):
        # 88暂停已解除: 点名也先交领队拆派, 不直派
        targets, _ = route("88号写个剧本")
        self.assertNotIn("88", targets)
        targets, _ = route("写个剧本")
        self.assertEqual(targets, ["leader"])

    def test_domain_goes_leader_first(self):
        # 单一专长也先交领队拆派, 不直派对口技师
        for text in ("配个音，旁白温柔点", "来段配乐",
                     "画一张场景图", "做个分镜",
                     "这段视频动起来", "配音和配乐都做一下"):
            self.assertEqual(route(text)[0], ["leader"], text)

    def test_dispatch_by_script_goes_leader(self):
        # 回归: 「按剧本派活」曾被剧本专长词截走误派 8号
        targets, reason = route("按剧本派活")
        self.assertEqual(targets, ["leader"])
        self.assertIn("领队", reason)

    def test_complex_to_leader(self):
        targets, reason = route(
            "安排一下这个成片项目，剧本分镜视频配音配乐全流程")
        self.assertEqual(targets, ["leader"])
        self.assertIn("指挥官", reason)

    def test_tasky_fallback_leader(self):
        self.assertEqual(route("帮我处理一下这个")[0], ["leader"])

    def test_progress_query_wakes_leader(self):
        # 回归: 老板群里问进度曾当闲聊沉淀, 指挥官没反应
        self.assertEqual(route("汇报一下进度，还差什么")[0],
                         ["leader"])
        self.assertEqual(route("汇报一下进度")[0], ["leader"])

    def test_settle_no_dispatch(self):
        self.assertEqual(route("记录一下，明天再说")[0], [])
        # 老板直接说话等同 @指挥官, 闲聊也唤起领队响应
        self.assertEqual(route("哈哈不错")[0], ["leader"])
        self.assertEqual(route("在吗")[0], ["leader"])

    def test_member_not_in_group(self):
        ids = ["leader", "5"]
        self.assertEqual(route("来段配乐", ids)[0], ["leader"])

    def test_leader_reply_targets(self):
        reply = ("好，我来派：\n@3号技师: 做视频\n"
                 "@5号技师: 配音\n@88号技师: 写剧本\n"
                 "@领队: 汇总。")
        self.assertEqual(
            gc._commander_leader_targets(reply, IDS, MEMBERS),
            ["3", "5", "88"])

    def test_leader_reply_all_twelve_not_truncated(self):
        reply = "\n".join(
            f"@{MEMBERS[w]['label']}: 准备活"
            for w in IDS if w != "leader")
        self.assertEqual(
            gc._commander_leader_targets(reply, IDS, MEMBERS),
            [w for w in IDS if w != "leader"])

    def test_narrative_mention_no_dispatch(self):
        # 验收/下一步叙述里 @ 人本不该触发真派活
        for reply in (
                "老板验收过，下一步 @3号技师 接 act1-b。",
                "老板，@3号技师 的视频合格，@4号技师 图也过了。",
                "下一步3号接尾帧，9号11号等回报。"):
            self.assertEqual(
                gc._commander_leader_targets(reply, IDS, MEMBERS),
                [], reply)

    def test_member_reply_at_leader_escalates(self):
        # 回归: 8号拆派建议 @领队 后链路停住, 指挥官没接
        reply = ("老板，8号建议这样派：先出锁定版。\n"
                 "@领队 请按各人专长落到具体编号。")
        self.assertEqual(
            gc._commander_member_escalation(
                reply, "8", IDS, MEMBERS), "leader")

    def test_member_reply_without_at_leader_no_escalate(self):
        self.assertIsNone(gc._commander_member_escalation(
            "老板，8号锁定版写好了。", "8", IDS, MEMBERS))
        # @ 其他技师不连锁, 只 @领队 才唤起指挥官
        self.assertIsNone(gc._commander_member_escalation(
            "@3号技师 你看看", "8", IDS, MEMBERS))

    def test_escalation_88_ok_leader_self_no(self):
        self.assertEqual(gc._commander_member_escalation(
            "@领队 剧本好了", "88", IDS, MEMBERS), "leader")
        self.assertIsNone(gc._commander_member_escalation(
            "@领队 汇总", "leader", IDS, MEMBERS))
        # 领队不在群里不触发
        self.assertIsNone(gc._commander_member_escalation(
            "@领队 看看", "8", ["8", "3"], MEMBERS))

    def test_unified_group_delivery_prompt(self):
        g = {"title": "短剧项目", "member_ids": IDS,
             "messages": [], "conclusions": [], "sessions": {}}
        prompt, _wm, _full = gc._build_prompt(
            g, MEMBERS, "leader", "按剧本派活", "m1")
        self.assertIn("派活、进度、交付、验收全在群", prompt)
        self.assertIn("只复用本群专用旁聊、不新建项目旁聊",
                      prompt)
        self.assertIn("不能并行的依赖任务串行", prompt)
        self.assertIn("传完回群确认", prompt)

    def test_commander_default_on(self):
        self.assertTrue(gc._commander_enabled({}))
        self.assertFalse(gc._commander_enabled(
            {"commander": False}))


if __name__ == "__main__":
    unittest.main()


class CommanderLoopTest(unittest.TestCase):
    def test_structured_tasks_per_member(self):
        reply = ("派活：\n@3号技师: 做第1段视频，附文件\n"
                 "@5号技师: 配旁白，附音频\n"
                 "@88号技师: 写剧本\n一句话汇总。")
        tasks = gc._commander_dispatch_tasks(
            reply, ["3", "5"], MEMBERS)
        self.assertIn("第1段视频", tasks["3"])
        self.assertNotIn("旁白", tasks["3"])
        self.assertIn("配旁白", tasks["5"])
        self.assertNotIn("写剧本", tasks["5"])

    def test_wait_all_then_claim_once(self):
        g = {"messages": []}
        rnd = gc._commander_new_round(
            g, "m1", ["3", "5", "6"],
            {"3": "视频", "5": "配音", "6": "配乐"}, 1, 1)
        _r, done = gc._commander_mark_result(
            g, "m1", "3", "done", "a", "好了", [])
        self.assertFalse(done)
        gc._commander_mark_result(g, "m1", "5", "failed",
                                  None, "失败", [])
        _r, done = gc._commander_mark_result(
            g, "m1", "6", "done", "b", "好了", [])
        self.assertTrue(done)
        self.assertTrue(gc._commander_claim_acceptance(g, rnd))
        self.assertFalse(gc._commander_claim_acceptance(g, rnd))
        text = gc._commander_acceptance_text(rnd, MEMBERS)
        self.assertIn("验收", text)
        self.assertIn("失败", text)

    def test_timeout_claim_marks_pending(self):
        g = {"messages": []}
        rnd = gc._commander_new_round(
            g, "m2", ["3", "5"], {}, 2, 1)
        gc._commander_mark_result(g, "m2", "3", "done",
                                  "a", "好了", [])
        self.assertFalse(gc._commander_claim_acceptance(g, rnd))
        self.assertTrue(gc._commander_claim_acceptance(
            g, rnd, timed_out=True))
        self.assertEqual(rnd["results"]["5"]["status"],
                         "timeout")
        self.assertEqual(rnd["pending"], [])

    def test_duplicate_dispatch_not_recreated(self):
        g = {"messages": [], "commander_rounds": []}
        tasks = {"3": "生成 act1-a 并附回"}
        rnd, created, _ = gc._commander_try_new_round(
            g, "m1", ["3"], tasks, 3, 1, now=1000)
        self.assertTrue(created)
        # 同派单重复回复: 不建第二轮
        rnd2, created2, why = gc._commander_try_new_round(
            g, "m2", ["3"], tasks, 3, 1, now=1100)
        self.assertFalse(created2)
        self.assertEqual(why, "active_overlap")
        self.assertEqual(len(g["commander_rounds"]), 1)
        # 执行中同文同任务才去重
        _r, created3, why3 = gc._commander_try_new_round(
            g, "m3", ["3"], tasks, 3, 1, now=1200)
        self.assertFalse(created3)
        self.assertEqual(why3, "active_overlap")
        # 执行中领队改任务 = 改派, 必须触发不能吞单
        r4, created4, why4 = gc._commander_try_new_round(
            g, "m4", ["3"], {"3": "生成 act1-b"}, 3, 1,
            now=1300)
        self.assertTrue(created4)
        self.assertEqual(why4, "updated_active")
        self.assertEqual(r4.pop("_trigger_targets"), ["3"])

    def test_leader_update_active_round_after_blockers(self):
        g = {"messages": [], "commander_rounds": []}
        rnd, created, _ = gc._commander_try_new_round(
            g, "m1", ["3", "9", "11"],
            {"3": "生成 act1-c", "9": "核原片",
             "11": "拼片"}, 2, 1, now=1000)
        self.assertTrue(created)
        g["messages"] = [
            {"kind": "member", "worker_id": w, "ts": 1010,
             "text": "卡住"} for w in ("3", "9", "11")]
        rnd2, created2, why = gc._commander_try_new_round(
            g, "m2", ["2", "9", "11"],
            {"2": "按尾帧重做 act1-c 并回群 @领队",
             "9": "原片已到逐帧核", "11": "列缺口"},
            3, 1, now=1100)
        self.assertTrue(created2)
        self.assertEqual(why, "updated_active")
        self.assertIs(rnd2, rnd)
        # 旧名单人不丢: 3号被移出记终态, 不卡等齐
        self.assertEqual(rnd["targets"],
                         ["3", "9", "11", "2"])
        self.assertEqual(rnd["pending"], ["9", "11", "2"])
        self.assertEqual(rnd["results"]["3"]["status"],
                         "failed")
        self.assertEqual(rnd.pop("_trigger_targets"),
                         ["2", "9", "11"])

    def test_duplicate_message_and_attachment(self):
        g = {"messages": [{
            "kind": "member", "worker_id": "leader",
            "text": "老板，act1-a 验收过。", "ts": 1000,
            "attachments": []}, {
            "kind": "member", "worker_id": "3",
            "text": "交 act1-a", "ts": 1000,
            "attachments": [{"name": "act1-a.mp4",
                             "source_key": "k1"}]}]}
        self.assertTrue(gc._recent_duplicate_message(
            g, "leader", "老板，act1-a 验收过。", [], now=1100))
        self.assertFalse(gc._recent_duplicate_message(
            g, "leader", "老板，act1-b 验收过。", [], now=1100))
        self.assertEqual(gc._filter_duplicate_atts(
            g, "3", [{"name": "act1-a.mp4", "source_key": "k1"}],
            now=1100), [])

    def test_status_reply_not_final(self):
        g = {"messages": []}
        rnd = gc._commander_new_round(
            g, "m1", ["3"], {"3": "生成视频并附回"}, 1, 1,
            now=1000)
        self.assertFalse(gc._commander_result_is_final(
            g, rnd, "3", "3号确认收到，act1-a 已开生成中", []))
        self.assertFalse(gc._commander_result_is_final(
            g, rnd, "3", "3号状态不变，等领队核过再接", []))
        self.assertTrue(gc._commander_result_is_final(
            g, rnd, "3", "交 act1-a", [{"name": "a.mp4"}]))
        text_rnd = gc._commander_new_round(
            g, "m2", ["8"], {"8": "写锁定版说明"}, 1, 1,
            now=1000)
        self.assertTrue(gc._commander_result_is_final(
            g, text_rnd, "8", "锁定版写好了", []))
        # 回归: 11号改完字幕文本无附件, 任务含媒体词也终态
        sub_rnd = gc._commander_new_round(
            g, "m2b", ["11"],
            {"11": "字幕时间表和剪辑字幕里改词"}, 1, 1,
            now=1000)
        self.assertTrue(gc._commander_result_is_final(
            g, sub_rnd, "11",
            "老板，11号字幕这边改完了，已清零旧词", []))
        self.assertFalse(gc._commander_result_is_final(
            g, sub_rnd, "11", "还没改完，正在改", []))

    def test_stopped_round_ignores_replies(self):
        g = {"messages": []}
        rnd = gc._commander_new_round(g, "m3", ["3"], {}, 1, 1)
        rnd["status"] = "stopped"
        r, done = gc._commander_mark_result(
            g, "m3", "3", "done", "a", "好了", [])
        self.assertIsNone(r)
        self.assertFalse(done)


class CommanderQuotaSwapTest(unittest.TestCase):
    def _round(self, targets, tasks):
        g = {"messages": [], "member_ids": IDS,
             "commander_rounds": []}
        rnd = gc._commander_new_round(
            g, "m1", targets, tasks, 1, 1)
        return g, rnd

    def test_quota_fail_detection_and_final(self):
        self.assertTrue(gc._commander_quota_failed(
            "act1-c 还没生成，卡在视频额度已达上限"))
        self.assertFalse(gc._commander_quota_failed("交片了"))
        g, rnd = self._round(["3"], {"3": "生成视频并附回"})
        self.assertTrue(gc._commander_result_is_final(
            g, rnd, "3", "还没生成，视频额度已达上限", []))

    def test_same_domain_swap_with_handoff(self):
        g, rnd = self._round(
            ["3", "5"], {"3": "生成 act1-c 视频接尾帧附回",
                         "5": "配音"})
        rnd["task_atts"] = [{"name": "act1-b-tail.png"}]
        gc._commander_mark_result(g, "m1", "5", "done", "a",
                                  "配音好了", [{"name": "v.mp3"}])
        swap = gc._commander_quota_swap(
            g, rnd, "3", "视频额度已达上限，无可播放MP4",
            MEMBERS, snapshots={})
        self.assertEqual(swap["wid"], "2")  # 视频同专长备选
        self.assertTrue(swap["same_domain"])
        self.assertEqual(rnd["pending"], ["2"])
        self.assertIn("2", rnd["targets"])
        for key in ("【目标】", "【进度】", "【文件】",
                    "【锚点】", "【失败原因】",
                    "act1-b-tail.png", "act1-c"):
            self.assertIn(key, swap["task"])

    def test_generic_swap_by_quota_unlimited_first(self):
        # 配音只有5号档案命中且已在轮内, 额度失败 -> 通用换人
        g, rnd = self._round(["5"], {"5": "配旁白附音频"})
        snaps = {"6": {"ok": True, "weekly_pct": 90},
                 "9": {"ok": True, "weekly_pct": 5},
                 "88": {"ok": True, "weekly_pct": 0}}
        # quota_tier=unlimited 优先于周额度低者
        swap = gc._commander_quota_swap(
            g, rnd, "5", "额度用满", MEMBERS, snapshots=snaps)
        self.assertEqual(swap["wid"], "1")
        self.assertNotEqual(swap["wid"], "88")
        self.assertFalse(swap["same_domain"])

    def test_swap_chain_no_repeat(self):
        g, rnd = self._round(["3"], {"3": "生成视频附回"})
        s1 = gc._commander_quota_swap(
            g, rnd, "3", "额度上限", MEMBERS, snapshots={})
        s2 = gc._commander_quota_swap(
            g, rnd, s1["wid"], "额度上限", MEMBERS,
            snapshots={})
        self.assertNotEqual(s1["wid"], s2["wid"])
        self.assertEqual(len(rnd["quota_swaps"]), 2)

    def test_video_quota_cooldown(self):
        g, rnd = self._round(["3"], {"3": "生成视频附回"})
        swap = gc._commander_quota_swap(
            g, rnd, "3", "视频额度已达上限", MEMBERS,
            snapshots={})
        self.assertEqual(swap["wid"], "2")
        self.assertGreater(
            g["quota_cooldown"]["3"]["until"], 0)
        # 新一轮视频活: 3号冷却中不派, 换2号
        rnd2 = gc._commander_new_round(
            g, "m2", ["7"], {"7": "生成短视频附回"}, 2, 1)
        swap2 = gc._commander_quota_swap(
            g, rnd2, "7", "视频额度用满", MEMBERS,
            snapshots={})
        self.assertEqual(swap2["wid"], "2")


class CommanderProjectPhaseTest(unittest.TestCase):
    def test_new_project_confirming_blocks_dispatch(self):
        g = {"commander_project": {"phase": "confirming",
                                   "brief": ""}}
        self.assertEqual(gc._project_phase(g), "confirming")
        self.assertFalse(gc._commander_dispatch_allowed(g))
        gc._project_set(g, "executing")
        self.assertTrue(gc._commander_dispatch_allowed(g))

    def test_legacy_group_not_blocked(self):
        # 旧群无阶段字段按执行中, 不打断在跑项目
        self.assertEqual(gc._project_phase({}), "executing")
        self.assertTrue(gc._commander_dispatch_allowed({}))

    def test_boss_confirm_and_reset_words(self):
        self.assertTrue(gc._boss_confirms_project("确认开始"))
        self.assertTrue(gc._boss_confirms_project("直接做吧"))
        self.assertTrue(gc._boss_confirms_project(
            "老板娘声音也换青年女音，其他不变，开工"))
        self.assertFalse(gc._boss_confirms_project(
            "看一下这个开工包，不急着派单"))
        self.assertFalse(gc._boss_confirms_project("先不开工"))
        self.assertFalse(gc._boss_confirms_project(
            "做一条60秒短视频，细节你先看看"))
        self.assertTrue(gc._boss_resets_project("新项目，重新确认"))

    def test_leader_brief_extract(self):
        reply = ("老板，【项目确认单】\n目标：60秒竖屏\n"
                 "交付：成片附群\n@3号技师: 生成视频\n"
                 "请回确认开始。")
        brief = gc._leader_project_brief(reply)
        self.assertIn("目标：60秒竖屏", brief)
        self.assertNotIn("@3号技师", brief)
        self.assertEqual(gc._leader_project_brief("好的"), "")

    def test_confirming_prompt_asks_brief_first(self):
        g = {"title": "新项目", "member_ids": IDS,
             "messages": [], "conclusions": [], "sessions": {},
             "commander_project": {"phase": "confirming",
                                   "brief": ""}}
        prompt, _wm, _full = gc._build_prompt(
            g, MEMBERS, "leader", "做个新项目", "m1")
        self.assertIn("待确认细节", prompt)
        self.assertIn("【项目确认单】", prompt)
        self.assertIn("确认开始", prompt)


class CommanderDependencyTest(unittest.TestCase):
    def test_dependency_detection(self):
        # 显式依赖标注
        self.assertEqual(
            gc._commander_task_dependencies(
                "拼成片（依赖：2号技师完成）", "11",
                ["2", "11"], MEMBERS), ["2"])
        # 等素材齐了才拼: 依赖同轮产出者
        self.assertEqual(
            gc._commander_task_dependencies(
                "素材齐了就按节拍拼成片", "11",
                ["2", "11"], MEMBERS), ["2"])
        # 无依赖并行不误挂起
        self.assertEqual(
            gc._commander_task_dependencies(
                "生成补段2视频附回群", "2",
                ["2", "11"], MEMBERS), [])
        self.assertEqual(
            gc._commander_task_dependencies(
                "配旁白附音频", "5", ["5", "6"], MEMBERS), [])

    def test_dependent_step_held_until_prereq_done(self):
        g = {"messages": [], "commander_rounds": []}
        tasks = {"2": "生成补段2视频附回群",
                 "11": "拼成片（依赖：2号技师完成）"}
        rnd, created, _ = gc._commander_try_new_round(
            g, "m1", ["2", "11"], tasks, 1, 1, now=1000,
            members=MEMBERS)
        self.assertTrue(created)
        self.assertEqual(rnd.pop("_trigger_targets"), ["2"])
        self.assertEqual(rnd.pop("_held_targets"), ["11"])
        self.assertEqual(rnd["blocked_by"], {"11": ["2"]})
        self.assertEqual(rnd["pending"], ["2", "11"])
        # 上一步没完成不解锁
        ready, failed = gc._commander_dependency_unlocks(g, rnd)
        self.assertEqual((ready, failed), ([], []))
        gc._commander_mark_result(
            g, "m1", "2", "done", "a", "补段2好了",
            [{"name": "supplement2.mp4"}])
        ready, failed = gc._commander_dependency_unlocks(g, rnd)
        self.assertEqual(ready, ["11"])
        self.assertEqual(failed, [])
        self.assertEqual(rnd["blocked_by"], {})

    def test_dependent_step_not_dispatched_on_prereq_fail(self):
        g = {"messages": [], "commander_rounds": []}
        rnd, _c, _w = gc._commander_try_new_round(
            g, "m1", ["2", "11"],
            {"2": "生成补段2", "11": "拼片（依赖：2号技师完成）"},
            1, 1, now=1000, members=MEMBERS)
        rnd.pop("_trigger_targets"); rnd.pop("_held_targets")
        gc._commander_mark_result(
            g, "m1", "2", "failed", None, "生成失败", [])
        ready, failed = gc._commander_dependency_unlocks(g, rnd)
        self.assertEqual(ready, [])
        self.assertEqual(failed, ["11"])
        self.assertEqual(rnd["pending"], [])
        self.assertEqual(
            rnd["results"]["11"]["status"], "failed")

    def test_retrigger_after_dependency_arrives(self):
        # 回归 2026-12-20: 11号等补段2, 到齐后领队重新
        # 通知同一拼片任务被去重误拦, 群里卡住。
        g = {"messages": [], "commander_rounds": []}
        rnd, created, _ = gc._commander_try_new_round(
            g, "m1", ["2", "11"],
            {"2": "生成补段2附回群",
             "11": "素材齐了就按节拍拼成片附回群"},
            1, 1, now=1000, members=MEMBERS)
        self.assertTrue(created)
        rnd.pop("_trigger_targets"); rnd.pop("_held_targets")
        # 旧版误派后 11号回等待 (最新回复)
        g["messages"] = [{
            "kind": "member", "worker_id": "11", "ts": 1010,
            "text": "只差补段2还没到我工作区，到齐立刻拼。"}]
        # 补段2到齐, 领队派 11号拼片: 更新本轮触发
        task = "补段2已到，素材全齐，现在开始按节拍拼成片附回群"
        rnd2, created2, why = gc._commander_try_new_round(
            g, "m2", ["11"], {"11": task}, 1, 1, now=1100,
            members=MEMBERS)
        self.assertTrue(created2, why)
        self.assertEqual(rnd2.pop("_trigger_targets"), ["11"])
        rnd2.pop("_held_targets")
        # 领队立刻连发同文: 去重, 不双触发
        _r, created3, why3 = gc._commander_try_new_round(
            g, "m3", ["11"], {"11": task}, 1, 1, now=1110,
            members=MEMBERS)
        self.assertFalse(created3)
        self.assertEqual(why3, "active_overlap")
        # 过几分钟没回, 老板让重新通知: 同文也重触发
        task2 = "重新通知：补段2已到，素材全齐，现在开始拼成片"
        rnd4, created4, why4 = gc._commander_try_new_round(
            g, "m4", ["11"], {"11": task2}, 1, 1, now=1450,
            members=MEMBERS)
        self.assertTrue(created4, why4)
        self.assertEqual(rnd4.pop("_trigger_targets"), ["11"])

    def test_quota_swap_remaps_dependency(self):
        g = {"messages": [], "member_ids": IDS,
             "commander_rounds": []}
        rnd, _c, _w = gc._commander_try_new_round(
            g, "m1", ["3", "11"],
            {"3": "生成视频附回",
             "11": "拼片（依赖：3号技师完成）"},
            1, 1, now=1000, members=MEMBERS)
        rnd.pop("_trigger_targets"); rnd.pop("_held_targets")
        swap = gc._commander_quota_swap(
            g, rnd, "3", "视频额度已达上限", MEMBERS,
            snapshots={})
        self.assertEqual(swap["wid"], "2")
        self.assertEqual(rnd["blocked_by"], {"11": ["2"]})


class GroupAttachmentSyncTest(unittest.TestCase):
    def test_referenced_group_atts_carried_to_dispatch(self):
        # 11号回归: 修订素材在群里, 派活点名即带附件本体身份
        att = {"name": "act1-c-reshoot.mp4", "size": 16546855,
               "worker_id": "2",
               "rel_path": "workspace/user/files/act1-c-reshoot.mp4"}
        g = {"messages": [{"attachments": [att]}]}
        out = gc._referenced_group_atts(
            g, "@11号技师: 拿 act1-c-reshoot.mp4 重拼")
        self.assertEqual(out, [att])
        self.assertEqual(gc._merge_atts([], [att], out), [att])


class ScriptReviewModeTest(unittest.TestCase):
    """剧本评审 (2026-12-20 老板定): 串行互审, 最后汇总。"""

    def test_default_order_script_chain_leader_last(self):
        # 默认链: 群成员顺序串行互审, 领队最后汇总
        self.assertEqual(
            gc._review_order(IDS, MEMBERS),
            [w for w in IDS if w != "leader"] + ["leader"])

    def test_mention_order_leader_moved_last(self):
        self.assertEqual(
            gc._review_order(IDS, MEMBERS, ["leader", "10", "8"]),
            ["10", "8", "leader"])
        self.assertEqual(
            gc._review_order(["leader", "5"], MEMBERS),
            ["5", "leader"])


    def test_serial_advance_carries_prior_outputs(self):
        g = {"mode": "review", "member_ids": IDS,
             "messages": []}
        order = ["88", "8", "10", "leader"]
        gc._review_start(g, "写个示例项目剧本", order, "m1")
        self.assertEqual(gc._review_current(g), "88")
        t0 = gc._review_stage_text(g, MEMBERS, "88")
        self.assertIn("初稿", t0)
        self.assertIn("世界观", t0)
        # 不是当前棒交稿不推进
        self.assertEqual(
            gc._review_advance(g, "8", "抢跑", "mx"),
            (None, False))
        nxt, fin = gc._review_advance(g, "88", "初稿全文", "m2")
        self.assertEqual((nxt, fin), ("8", False))
        t1 = gc._review_stage_text(g, MEMBERS, "8")
        self.assertIn("互审改稿", t1)
        self.assertIn("初稿全文", t1)
        nxt, _ = gc._review_advance(g, "8", "二稿全文", "m3")
        self.assertEqual(nxt, "10")
        t2 = gc._review_stage_text(g, MEMBERS, "10")
        self.assertIn("互审改稿", t2)
        self.assertIn("二稿全文", t2)
        nxt, _ = gc._review_advance(g, "10", "三稿全文", "m4")
        self.assertEqual(nxt, "leader")
        t3 = gc._review_stage_text(g, MEMBERS, "leader")
        self.assertIn("汇总定稿", t3)
        for prev in ("初稿全文", "二稿全文", "三稿全文"):
            self.assertIn(prev, t3)
        nxt, fin = gc._review_advance(g, "leader", "定稿", "m5")
        self.assertEqual((nxt, fin), (None, True))
        self.assertEqual(g["review"]["status"], "done")
        self.assertIsNone(gc._review_current(g))

    def test_failure_stops_chain(self):
        g = {"mode": "review", "member_ids": IDS,
             "messages": []}
        gc._review_start(g, "剧本", ["88", "8", "10", "leader"], "m1")
        self.assertTrue(gc._review_fail(g, "88", "额度用满"))
        self.assertEqual(g["review"]["status"], "failed")
        self.assertEqual(
            gc._review_advance(g, "88", "迟到稿", "m2"),
            (None, False))

    def test_mode_default_commander(self):
        self.assertEqual(gc._group_mode({}), "commander")
        self.assertEqual(
            gc._group_mode({"mode": "review"}), "review")

class CommanderNoSwallowTest(unittest.TestCase):
    """2026-12-21 示例项目第2轮整轮被吞回归。"""

    def test_dispatch_during_accepting_creates_next_round(self):
        g = {"messages": [], "commander_rounds": []}
        rnd, created, _ = gc._commander_try_new_round(
            g, "m1", ["4", "2"],
            {"4": "补锚点", "2": "报额度"}, 1, 1, now=1000)
        self.assertTrue(created)
        rnd["status"] = "accepting"
        rnd["pending"] = []
        rnd2, created2, why = gc._commander_try_new_round(
            g, "m2", ["4", "2"],
            {"4": "补马鞍山锚点", "2": "开 seg01"}, 2, 1,
            now=1100)
        self.assertTrue(created2, why)
        self.assertEqual(rnd["status"], "done")
        self.assertEqual(rnd2["round"], 2)
        self.assertEqual(rnd2.pop("_trigger_targets"),
                         ["4", "2"])

    def test_same_dispatch_after_failure_redispatches_todo(self):
        g = {"messages": [], "commander_rounds": []}
        tasks = {"4": "补锚点", "2": "开 seg01"}
        rnd, _, _ = gc._commander_try_new_round(
            g, "m1", ["4", "2"], tasks, 1, 1, now=1000)
        rnd["status"] = "done"
        rnd["pending"] = []
        rnd["results"] = {
            "4": {"status": "done"},
            "2": {"status": "failed"}}
        rnd2, created, why = gc._commander_try_new_round(
            g, "m2", ["4", "2"], tasks, 2, 1, now=1100)
        self.assertTrue(created, why)
        # 已完成的4号不重做, 失败的2号必须再派
        self.assertEqual(rnd2["targets"], ["2"])
        self.assertEqual(rnd2.pop("_trigger_targets"), ["2"])

    def test_same_dispatch_all_done_still_deduped(self):
        g = {"messages": [], "commander_rounds": []}
        tasks = {"4": "补锚点"}
        rnd, _, _ = gc._commander_try_new_round(
            g, "m1", ["4"], tasks, 1, 1, now=1000)
        rnd["status"] = "done"
        rnd["pending"] = []
        rnd["results"] = {"4": {"status": "done"}}
        _r, created, why = gc._commander_try_new_round(
            g, "m2", ["4"], tasks, 2, 1, now=1100)
        self.assertFalse(created)
        self.assertEqual(why, "same_dispatch")

    def test_failed_member_same_task_retriggered_in_round(self):
        g = {"messages": [], "commander_rounds": []}
        tasks = {"2": "报额度", "4": "补锚点"}
        rnd, _, _ = gc._commander_try_new_round(
            g, "m1", ["2", "4"], tasks, 1, 1, now=1000)
        rnd["results"] = {"2": {"status": "failed"}}
        rnd["pending"] = ["4"]
        _r, created, why = gc._commander_try_new_round(
            g, "m2", ["2", "4"], tasks, 1, 1, now=1100)
        self.assertTrue(created, why)
        self.assertEqual(rnd.pop("_trigger_targets"), ["2"])
    def test_reference_not_dependency(self):
        # 「直接生成（按10号段表」是引用不是依赖, 不挂起
        deps = gc._commander_task_dependencies(
            "有额度直接生成seg01（按10号段表seg01与剧本"
            "对应拍、88号台词表）", "2", ["2", "10", "88"],
            MEMBERS)
        self.assertEqual(deps, [])

    def test_byte_count_not_dependency(self):
        # 字节数里的数字不是技师号: seg02 任务曾误判依赖8号
        deps = gc._commander_task_dependencies(
            "先补发尾帧（1,189,284字节）回群报字节，接着用"
            "尾帧生成seg02（与88号台词表对齐），原片回群",
            "2", ["2", "8", "5", "6"], MEMBERS)
        self.assertEqual(deps, [])

    def test_prompt_fits_protocol_frame(self):
        prompt = "状态快照" + "历" * 30000 + "本次任务seg01"
        out = gc._fit_prompt_bytes(prompt)
        self.assertLessEqual(len(out.encode("utf-8")), 20000)
        self.assertIn("本次任务seg01", out)
        self.assertIn("状态快照", out)


    def _claim_round(self, g, results, round_no=1):
        rnd = gc._commander_new_round(
            g, f"m{round_no}", list(results), {}, round_no, 1,
            now=1000 + round_no)
        rnd["results"] = {w: {"status": st}
                          for w, st in results.items()}
        rnd["pending"] = []
        self.assertTrue(gc._commander_claim_acceptance(g, rnd))
        return rnd

    def test_progress_round_resets_no_progress_cap(self):
        # 有交付不限轮: 计数再高, 一轮有人交付就清零
        g = {"messages": [], "commander_rounds": [],
             "commander_no_progress_rounds": 7}
        self._claim_round(g, {"2": "done", "4": "failed"})
        self.assertEqual(g["commander_no_progress_rounds"], 0)
        self.assertFalse(gc._commander_auto_cap_reached(g))

    def test_no_progress_rounds_reach_cap(self):
        # 全员失败/超时才计数, 连续8轮才拦
        g = {"messages": [], "commander_rounds": []}
        for i in range(1, 9):
            self._claim_round(
                g, {"2": "failed", "4": "timeout"}, i)
            self.assertEqual(
                g["commander_no_progress_rounds"], i)
        self.assertTrue(gc._commander_auto_cap_reached(g))

    def test_reclaim_same_round_not_double_counted(self):
        # 重新汇总重开同一轮验收不重复计; 重试后交付清零
        g = {"messages": [], "commander_rounds": []}
        rnd = self._claim_round(g, {"2": "failed"})
        self.assertEqual(g["commander_no_progress_rounds"], 1)
        rnd["status"] = "running"
        self.assertTrue(gc._commander_claim_acceptance(g, rnd))
        self.assertEqual(g["commander_no_progress_rounds"], 1)
        rnd["status"] = "running"
        rnd["results"] = {"2": {"status": "done"}}
        self.assertTrue(gc._commander_claim_acceptance(g, rnd))
        self.assertEqual(g["commander_no_progress_rounds"], 0)

    def test_watchdog_not_wake_at_no_progress_cap(self):
        g = {"messages": [{"kind": "member", "ts": 1000.0,
                           "text": "派单"}],
             "commander_rounds": [],
             "commander_project": {"phase": "executing"},
             "commander_no_progress_rounds":
                 gc._COMMANDER_MAX_NO_PROGRESS_ROUNDS}
        wake, why, _ = gc._watchdog_should_wake(
            g, now=2000.0, threshold_s=300.0)
        self.assertFalse(wake)
        self.assertEqual(why, "no_progress_cap")
