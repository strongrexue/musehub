#!/usr/bin/env python3
"""登录输入框测试: noVNC 登录窗的粘贴填入框 (quickText)。

旧截图轮询登录页的逐字转发输入框 (loginTypeInput/typeInput +
attachLoginTypeInput) 已随截图登录一并删除, 现行登录只走云端
浏览器 noVNC: 本地键盘打好整段, 经 quickSend 转发到
/admin/api/login-session/input, 发送成功即清空不保留密码。

运行: python3 -m unittest tests.test_mobile_login_input -v
不碰真实账号/网络, 只读 vnc_login.py 并在 node 里跑抽出的
quickSend/pasteFill 函数。
"""
import os
import re
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
with open(os.path.join(ROOT, "vnc_login.py"), encoding="utf-8") as f:
    SRC = f.read()
with open(os.path.join(ROOT, "admin.py"), encoding="utf-8") as f:
    ADMIN_SRC = f.read()


def quick_block():
    """抽出 quickSend + pasteFill 两函数原文。"""
    m = re.search(
        r"async function quickSend\(payload\)\{.*?\n\}\n"
        r"async function pasteFill\(withEnter\)\{.*?\n\}\n",
        SRC, re.S)
    assert m, "quickSend/pasteFill not found"
    return m.group(0)


class DomAttrTest(unittest.TestCase):
    def test_quick_input_real_input(self):
        m = re.search(r'<input[^>]*id="quickText"[^>]*>', SRC, re.S)
        self.assertIsNotNone(m, "quickText")
        tag = m.group(0)
        for attr in ('autocomplete="off"', 'autocapitalize="off"',
                     'autocorrect="off"', 'spellcheck="false"'):
            self.assertIn(attr, tag, attr)
        self.assertNotIn("readonly", tag)
        # 填入/填入并回车/回车/退格/Tab 按钮齐全
        for needle in ('id="quickSendBtn"', 'id="quickSendEnterBtn"',
                       'data-quick-key="Enter"',
                       'data-quick-key="Backspace"',
                       'data-quick-key="Tab"'):
            self.assertIn(needle, SRC, needle)

    def test_old_screenshot_login_input_gone(self):
        # 截图轮询登录已删, 逐字转发 helper 不应复活
        for gone in ("loginTypeInput", "attachLoginTypeInput",
                     "login-type-input:start"):
            self.assertNotIn(gone, SRC, gone)
            self.assertNotIn(gone, ADMIN_SRC, gone)

    def test_enter_key_triggers_fill(self):
        self.assertIn("$('#quickText').addEventListener('keydown'", SRC)
        self.assertIn("ev.key === 'Enter'", SRC)
        self.assertIn("$('#quickSendBtn').click()", SRC)
        self.assertIn(
            "$('#quickSendBtn').addEventListener('click', "
            "() => pasteFill(false))", SRC)
        self.assertIn("pasteFill(true)", SRC)

    def test_no_value_logging(self):
        block = quick_block()
        self.assertNotIn("console.", block)
        self.assertNotIn("localStorage", block)
        # 只走登录会话输入通道, browse 已删不留残留分支
        self.assertIn("'/admin/api/login-session/input'", block)
        self.assertNotIn("browse", block)


NODE_HARNESS = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const m = src.match(/async function quickSend\(payload\)\{[\s\S]*?\n\}\nasync function pasteFill\(withEnter\)\{[\s\S]*?\n\}\n/);
if(!m){ console.error('helper not found'); process.exit(2); }

let sent = [], shown = [], failNext = false;
const input = {value: ''};
globalThis.$ = sel => {
  if(sel !== '#quickText') throw new Error('bad sel ' + sel);
  return input;
};
globalThis.api = async (path, opts) => {
  if(failNext){ failNext = false; throw new Error('boom'); }
  sent.push([path, JSON.parse(opts.body)]);
  return {};
};
globalThis.showQuick = (ok, text) => shown.push([ok, text]);
eval(m[0]);

let failures = 0;
function eq(name, got, want){
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if(g === w){ console.log('ok - ' + name); }
  else { failures++; console.log('FAIL - ' + name + ' got=' + g + ' want=' + w); }
}
(async () => {
  // 1. 整段填入: 转发到登录输入通道并清空
  input.value = 'hello@example.com';
  await pasteFill(false);
  eq('fill sends+clears', [sent, input.value],
     [[['/admin/api/login-session/input',
        {type:'text', text:'hello@example.com'}]], '']);
  // 2. 填入并回车: 先文字后 Enter
  sent = []; input.value = 'code123';
  await pasteFill(true);
  eq('fill+enter', [sent.map(x => x[1]), input.value],
     [[{type:'text', text:'code123'}, {type:'key', key:'Enter'}], '']);
  // 3. 空框不发送并提示
  sent = []; shown = []; input.value = '';
  await pasteFill(false);
  eq('empty held', [sent, shown.length, shown[0][0]], [[], 1, false]);
  // 4. 发送失败保留输入不清空 (密码不用重打), 且不发回车
  sent = []; input.value = 'secret'; failNext = true;
  await pasteFill(true);
  eq('failure keeps input', [sent, input.value], [[], 'secret']);
  // 5. 快捷键直发
  sent = [];
  eq('quickSend key ok', await quickSend({type:'key', key:'Backspace'}), true);
  eq('quickSend key payload', sent.map(x => x[1]),
     [{type:'key', key:'Backspace'}]);
  process.exit(failures ? 1 : 0);
})();
"""


class ForwardLogicTest(unittest.TestCase):
    def test_node_harness(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        with tempfile.TemporaryDirectory() as td:
            harness = os.path.join(td, "harness.js")
            with open(harness, "w", encoding="utf-8") as f:
                f.write(NODE_HARNESS)
            r = subprocess.run(
                [node, harness, os.path.join(ROOT, "vnc_login.py")],
                capture_output=True, text=True, timeout=60)
        print(r.stdout)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.count("ok - "), 6)


if __name__ == "__main__":
    unittest.main()
