#!/usr/bin/env python3
"""额度探针 (2026-12-16, 已批准)。

独立只读脚本, 在 musehub 容器内运行:
  docker exec musehub python3 /work/quota_probe.py [worker_id] [runs]

复用该技师现成的 Playwright profile + workers.json 里的代理配置,
打开 muse.ai, 用 官方页面步进 JS 点菜单→设置→用量,
解析对话框文案 (UsageQuota.swift 的 Python 移植 + 重置日期解析)。
不发消息、不产生生成; 读不到就报失败, 绝不猜数。
不打印任何 Cookie / key / 代理凭据。

串行约束: 本脚本在服务进程外运行, 拿不到 BrowserManager.lock;
调用方须先确认无派单进行 (账本零 pending), 脚本每次起浏览器前
再查一遍容器内有无其它 Chromium 进程, 有就中止, 绝不并发抢 profile。
正式批量时应把探针做成服务内接口排进同一把锁。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pw_engine import PlaywrightSender, SITE_URL  # noqa: E402
from mh_proxy import normalize_server, split_proxy_url  # noqa: E402

WORKERS_FILE = os.environ.get("MUSEHUB_WORKERS_FILE", "/svcdata/workers.json")
ACCOUNTS_FILE = os.environ.get("MUSEHUB_ACCOUNTS_FILE", "/svcdata/accounts.json")
PROFILES_ROOT = os.environ.get("MUSEHUB_PROFILES_ROOT", "/svcdata/profiles")
SHOT_PATH = "/svcdata/quota-probe-shot.png"

# 官方用量页步进脚本:
# 每 800ms 调一步, 状态机走 菜单入口 -> Settings -> 读 dialog 文案。
STEP_JS = '(function () {\n  \'use strict\';\n\n  var SETTINGS_TEXTS = [\'Settings\', \'設定\', \'设置\'];\n  var RE_USAGE_SECTION = /^(Usage|用量|使用量|使用情况|使用情況)$/m;\n  var RE_USED_PCT = /(\\d{1,3}(\\.\\d+)?\\s*%\\s*(used|已使用|已用)|(used|已使用|已用)\\s*\\d{1,3}(\\.\\d+)?\\s*%)/i;\n  var RE_QUOTA_CONTEXT = /(weekly|additional tokens|extra tokens|free plan|power plan|maximum plan|每周|每週|额外|額外|免费计划|免費計劃|重置|resets)/i;\n  function hasQuotaText(text) {\n    return RE_USED_PCT.test(text) && (RE_USAGE_SECTION.test(text) || RE_QUOTA_CONTEXT.test(text));\n  }\n  var MAX_TEXT = 20000;\n\n  var probe = window.__museUsageProbe;\n  if (!probe) {\n    probe = window.__museUsageProbe = {\n      step: 0, menuClicks: 0, settingsClicks: 0, shortcuts: 0, dialogScrolls: 0,\n      lastMenuStep: -99, lastSettingsStep: -99, lastShortcutStep: -99\n    };\n  }\n  probe.step += 1;\n\n  function norm(s) { return (s || \'\').replace(/\\s+/g, \' \').trim(); }\n\n  function isSettingsText(s) {\n    var text = norm(s);\n    for (var i = 0; i < SETTINGS_TEXTS.length; i++) {\n      if (text === SETTINGS_TEXTS[i]) return true;\n    }\n    return false;\n  }\n\n  function isVisible(el) {\n    if (!el || !el.isConnected || !el.getClientRects) return false;\n    if (el.disabled || el.getAttribute(\'aria-disabled\') === \'true\') return false;\n    var r = el.getBoundingClientRect();\n    if (!r || r.width <= 0 || r.height <= 0) return false;\n    var node = el;\n    while (node && node.nodeType === 1) {\n      var cs = null;\n      try { cs = window.getComputedStyle(node); } catch (e) { cs = null; }\n      if (cs && (cs.display === \'none\' || cs.visibility === \'hidden\')) return false;\n      if (node.hasAttribute && (node.hasAttribute(\'hidden\') || node.getAttribute(\'aria-hidden\') === \'true\')) return false;\n      node = node.parentElement;\n    }\n    return true;\n  }\n\n  function result(state, text, detail) {\n    var payload = { v: 1, state: state };\n    if (typeof text === \'string\') payload.text = text.slice(0, MAX_TEXT);\n    if (typeof detail === \'string\' && detail) payload.detail = detail;\n    return JSON.stringify(payload);\n  }\n\n  function canAttempt(count, max, lastStep, cooldown) {\n    return count < max && probe.step - lastStep >= cooldown;\n  }\n\n  // Radix 菜单对裸 element.click() 可能无反应：派发带中心坐标的完整指针序列。\n  function dispatchPointerClick(el) {\n    var r = el.getBoundingClientRect();\n    var x = r.left + r.width / 2;\n    var y = r.top + r.height / 2;\n    var types = [\'pointerdown\', \'mousedown\', \'pointerup\', \'mouseup\', \'click\'];\n    for (var i = 0; i < types.length; i++) {\n      var type = types[i];\n      var down = type === \'pointerdown\' || type === \'mousedown\';\n      var init = {\n        bubbles: true, cancelable: true, composed: true, view: window,\n        clientX: x, clientY: y,\n        screenX: (window.screenX || 0) + x, screenY: (window.screenY || 0) + y,\n        button: 0, buttons: down ? 1: 0,\n        pointerId: 1, pointerType: \'mouse\', isPrimary: true\n      };\n      var event;\n      if (type.indexOf(\'pointer\') === 0 && typeof PointerEvent === \'function\') {\n        event = new PointerEvent(type, init);\n      } else {\n        event = new MouseEvent(type, init);\n      }\n      el.dispatchEvent(event);\n      if (type === \'mousedown\' && el.focus) {\n        try { el.focus({ preventScroll: true }); } catch (e) { try { el.focus(); } catch (ignored) {} }\n      }\n    }\n  }\n\n  function clickElement(el) {\n    try {\n      dispatchPointerClick(el);\n      return true;\n    } catch (e) {\n      try { el.click(); return true; } catch (ignored) { return false; }\n    }\n  }\n\n  // 1) 对话框已打开：读可见 dialog/aria-modal 文本。innerText 可能漏掉折叠线以下的\n  //    Usage 区（content-visibility/滚动容器），textContent 兜底；仍没有就点 General\n  //    并滚动对话框内的可滚动容器，下一轮再读。\n  var rawDialogs = document.querySelectorAll(\'[role="dialog"],[aria-modal="true"]\');\n  var sawDialog = false;\n  for (var d = 0; d < rawDialogs.length; d++) {\n    var dialog = rawDialogs[d];\n    if (!isVisible(dialog)) continue;\n    var nested = false;\n    for (var nd = 0; nd < rawDialogs.length; nd++) {\n      if (nd !== d && isVisible(rawDialogs[nd]) && rawDialogs[nd].contains(dialog)) nested = true;\n    }\n    if (nested) continue;\n    sawDialog = true;\n    var dialogText = dialog.innerText || \'\';\n    if (hasQuotaText(dialogText)) {\n      return result(\'ready\', dialogText, \'dialog\');\n    }\n    var textParts = [];\n    var walker = document.createTreeWalker(dialog, NodeFilter.SHOW_TEXT);\n    var textNode;\n    while ((textNode = walker.nextNode())) {\n      var part = norm(textNode.nodeValue);\n      if (part) textParts.push(part);\n    }\n    var dialogAllText = textParts.join(\'\\n\');\n    if (hasQuotaText(dialogAllText)) {\n      return result(\'ready\', dialogAllText, \'dialog-textcontent\');\n    }\n    probe.dialogFlags = \'len=\' + dialogAllText.length\n      + \' usage=\' + (RE_USAGE_SECTION.test(dialogAllText) ? 1: 0)\n      + \' used=\' + (RE_USED_PCT.test(dialogAllText) ? 1: 0)\n      + \' ctx=\' + (RE_QUOTA_CONTEXT.test(dialogAllText) ? 1: 0);\n    if (probe.dialogScrolls < 6) {\n      probe.dialogScrolls += 1;\n      var generalTexts = [\'General\', \'通用\', \'一般\'];\n      var navItems = dialog.querySelectorAll(\'button,[role="button"],[role="tab"],li,a\');\n      for (var g = 0; g < navItems.length; g++) {\n        if (isVisible(navItems[g]) && generalTexts.indexOf(norm(navItems[g].textContent)) >= 0) {\n          clickElement(navItems[g]);\n          break;\n        }\n      }\n      var scrollers = [dialog].concat([].slice.call(dialog.querySelectorAll(\'*\')));\n      var scrolled = false;\n      for (var sc = 0; sc < scrollers.length; sc++) {\n        var el = scrollers[sc];\n        if (el.scrollHeight > el.clientHeight + 40 && el.clientHeight > 0) {\n          el.scrollTop = Math.min(el.scrollHeight, el.scrollTop + el.clientHeight);\n          scrolled = true;\n        }\n      }\n      return result(\'waiting\', null, scrolled ? \'dialog-scrolled\': \'dialog-general\');\n    }\n  }\n  if (sawDialog) return result(\'waiting\', null,\n    \'dialog-no-usage-content \' + (probe.dialogFlags || \'len=0\'));\n\n  // Settings 也有可能以整页打开而不是对话框：这时页面正文里就有 Usage\n  // 区。只当正文同时含 Usage 小节标题和已用百分比才认，避免把普通聊天\n  // 页的文案误认成额度。\n  var bodyText = (document.body && document.body.innerText) || \'\';\n  if (RE_USAGE_SECTION.test(bodyText) && RE_USED_PCT.test(bodyText)) {\n    return result(\'ready\', bodyText, \'body\');\n  }\n\n  // 2) 菜单已打开：在 menuitem 中找精确 Settings/設定/设置（自身或子 span/div，\n  //    菜单项可能带 Ctrl+, 后缀）；兜底 [role=menu] 内 button/span/div 精确文案。\n  var settingsTarget = null;\n  var settingsDetail = \'menuitem\';\n  var menuItems = document.querySelectorAll(\'[role="menuitem"]\');\n  for (var i = 0; i < menuItems.length && !settingsTarget; i++) {\n    var item = menuItems[i];\n    if (!isVisible(item)) continue;\n    if (isSettingsText(item.textContent)) {\n      settingsTarget = item;\n      break;\n    }\n    var children = item.querySelectorAll(\'span,div\');\n    for (var c = 0; c < children.length; c++) {\n      if (isSettingsText(children[c].textContent)) {\n        settingsTarget = item;\n        break;\n      }\n    }\n  }\n  if (!settingsTarget) {\n    var menuFallbacks = document.querySelectorAll(\'[role="menu"] button,[role="menu"] span,[role="menu"] div\');\n    var fallbackCandidates = [];\n    for (var f = 0; f < menuFallbacks.length; f++) {\n      var fallback = menuFallbacks[f];\n      if (isVisible(fallback) && isSettingsText(fallback.textContent)) {\n        var fr = fallback.getBoundingClientRect();\n        fallbackCandidates.push({ el: fallback, area: fr.width * fr.height });\n      }\n    }\n    fallbackCandidates.sort(function (a, b) { return a.area - b.area; });\n    if (fallbackCandidates.length) {\n      settingsTarget = fallbackCandidates[0].el;\n      settingsDetail = \'menu-fallback\';\n    }\n  }\n  if (settingsTarget) {\n    if (!canAttempt(probe.settingsClicks, 2, probe.lastSettingsStep, 3)) {\n      return result(\'waiting\', null,\n        probe.settingsClicks >= 2 ? \'settings-click-exhausted\': \'settings-click-cooldown\');\n    }\n    probe.settingsClicks += 1;\n    probe.lastSettingsStep = probe.step;\n    if (!clickElement(settingsTarget)) return result(\'waiting\', null, \'settings-click-failed\');\n    return result(\'clicked-settings\', null, settingsDetail);\n  }\n  if (probe.menuClicks > 0 && probe.step - probe.lastMenuStep < 3) {\n    return result(\'waiting\', null, \'menu-no-settings-item\');\n  }\n\n  // 3) 菜单入口：优先 hatch-dock-more，兜底 aria-label 精确 Settings/設定/设置。\n  var entry = null;\n  var entryDetail = \'hatch-dock-more\';\n  var dockMore = document.querySelectorAll(\'[data-testid="hatch-dock-more"]\');\n  for (var e = 0; e < dockMore.length; e++) {\n    if (isVisible(dockMore[e])) { entry = dockMore[e]; break; }\n  }\n  if (!entry) {\n    var ariaCandidates = document.querySelectorAll(\'button,[role="button"]\');\n    for (var a = 0; a < ariaCandidates.length; a++) {\n      var candidate = ariaCandidates[a];\n      if (isVisible(candidate) && isSettingsText(candidate.getAttribute(\'aria-label\'))) {\n        entry = candidate;\n        entryDetail = \'aria-settings-entry\';\n        break;\n      }\n    }\n  }\n  if (!entry) {\n    // 兜底：aria-label / title 含 更多/More/菜单/Menu 的可见按钮（dock\n    // 的 "更多" 入口在不同版本里 testid/label 可能不同）。\n    var menuWords = [\'更多\', \'More\', \'菜单\', \'Menu\'];\n    var wordButtons = document.querySelectorAll(\'button,[role="button"]\');\n    for (var w = 0; w < wordButtons.length; w++) {\n      var wb = wordButtons[w];\n      if (!isVisible(wb)) continue;\n      var lab = (wb.getAttribute(\'aria-label\') || \'\') + \' \' + (wb.getAttribute(\'title\') || \'\');\n      for (var wi = 0; wi < menuWords.length; wi++) {\n        if (lab.indexOf(menuWords[wi]) >= 0) { entry = wb; entryDetail = \'menu-word-entry\'; break; }\n      }\n      if (entry) break;\n    }\n  }\n  if (entry && canAttempt(probe.menuClicks, 2, probe.lastMenuStep, 3)) {\n    probe.menuClicks += 1;\n    probe.lastMenuStep = probe.step;\n    if (!clickElement(entry)) return result(\'waiting\', null, \'menu-click-failed\');\n    return result(\'clicked-menu\', null, entryDetail);\n  }\n\n  // 4) 快捷键兜底：先 Ctrl+,，隔几步再 Meta+,，避免同一步双发开关两次。\n  if (probe.step >= 6 && probe.step - probe.lastMenuStep >= 3\n      && canAttempt(probe.shortcuts, 2, probe.lastShortcutStep, 4)) {\n    var useMeta = probe.shortcuts >= 1;\n    probe.shortcuts += 1;\n    probe.lastShortcutStep = probe.step;\n    var target = document.activeElement || document.body || document;\n    try {\n      target.dispatchEvent(new KeyboardEvent(\'keydown\', {\n        key: \',\', code: \'Comma\', keyCode: 188, which: 188,\n        ctrlKey: !useMeta, metaKey: useMeta, bubbles: true, cancelable: true\n      }));\n    } catch (err) {\n      return result(\'waiting\', null, \'shortcut-failed\');\n    }\n    return result(\'waiting\', null, useMeta ? \'shortcut-meta-comma\': \'shortcut-ctrl-comma\');\n  }\n\n  return result(\'waiting\', null, entry ? \'menu-no-settings-item\': \'no-menu-entry\');\n})();'


# ---------- 配置 (只读, 凭据不外泄) ----------
def _normalize_proxy(raw):
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return None
        raw = {"server": raw}
    if not isinstance(raw, dict):
        return None
    d = split_proxy_url(dict(raw))
    server = (d.get("server") or "").strip()
    if not server:
        return None
    return {"server": normalize_server(server),
            "username": str(d.get("username") or ""),
            "password": str(d.get("password") or "")}


def load_target(wid):
    with open(WORKERS_FILE, encoding="utf-8") as f:
        obj = json.load(f)
    items = obj.get("workers") if isinstance(obj, dict) else obj
    cfg = next((it for it in items
                if isinstance(it, dict) and str(it.get("id")) == wid), None)
    if not cfg:
        raise RuntimeError(f"worker {wid} not in workers.json")
    with open(ACCOUNTS_FILE, encoding="utf-8") as f:
        accs = [a for a in json.load(f) if isinstance(a, dict)]
    acc = next((a for a in accs if a.get("id") == cfg.get("account_id")),
               None) or next(
        (a for a in accs if a.get("label") == cfg.get("label")), None)
    if not acc:
        raise RuntimeError(f"worker {wid} account record not found")
    name = acc.get("profile") or acc.get("id") or ""
    if not name:
        raise RuntimeError(f"worker {wid} account has no profile")
    return (os.path.join(PROFILES_ROOT, name),
            _normalize_proxy(__import__("global_proxy").effective_proxy(cfg)), acc.get("id"))


def other_chromium_running():
    """容器内除本进程外有无 Chromium 在跑 (派单/登录进行中)。"""
    me = str(os.getpid())
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or pid == me:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read().decode(errors="replace")
        except OSError:
            continue
        if "headless_shell" in cmd or ("chrom" in cmd and "--user-data-dir" in cmd):
            return True
    return False


# ---------- 解析 (UsageQuota.swift 移植 + 重置日期) ----------
_PCT_AFTER = re.compile(r"(?:used|usage|已用|使用率|使用)\s*[:：]?\s*(\d{1,3}(?:\.\d+)?)\s*%", re.I)
_PCT_BEFORE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%\s*(?:used|usage|已用|使用率|使用)", re.I)
_REM_AFTER = re.compile(r"(?:remaining|left|剩余|剩餘|还剩|還剩)\s*[:：]?\s*(\d{1,3}(?:\.\d+)?)\s*%", re.I)
_REM_BEFORE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%\s*(?:remaining|left|剩余|剩餘|还剩|還剩)", re.I)
_BARE_PCT = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
_LEFT_PAREN = re.compile(
    r"[\(（]\s*([^()]{0,60}?(?:(?:tokens?|credits?)\s*(?:left|remaining)"
    r"|remaining\s*(?:tokens?|credits?)|剩余|剩餘|还剩|還剩)[^()]{0,60}?)\s*[\)）]", re.I)
_LEFT_BARE = re.compile(
    r"(\d[\d,.]*\s*[BMK]?\s*(?:tokens?|credits?)\s*(?:left|remaining)"
    r"|remaining\s*\d[\d,.]*\s*[BMK]?\s*(?:tokens?|credits?)"
    r"|(?:剩余|剩餘|还剩|還剩)\s*\d[\d,.]*\s*[BMK]?(?:\s*(?:tokens?|credits?))?)", re.I)
_SECTION_START = re.compile(r"^(?:Usage|用量|使用量)\s*[:：]?$", re.I)
_SECTION_END = re.compile(r"^(?:Language|语言|語言)(?:\s*[:：].*)?$", re.I)
_DIVIDER = re.compile(r"^(?:Additional tokens|额外.*(?:令牌|词元|符元|使用额度|额度)|額外.*(?:令牌|詞元|符元|使用額度|額度))\s*[:：]?$", re.I)
_PLAN_EN = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*)\s+plan$", re.I)
_PLAN_ZH = re.compile(r"^(.{1,12}?)(?:计划|計劃)$")
_RESET_KW = ("resets", "reset", "重置", "重設")
_KNOWN_PLANS = ("Free", "Power", "Maximum")
_MONTHS = {m: i + 1 for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"])}
_MONTHS.update({m[:3]: i for m, i in list(_MONTHS.items())})


def _clamp(v):
    return min(100.0, max(0.0, v))


def _used_pct(line):
    for rx in (_PCT_AFTER, _PCT_BEFORE):
        m = rx.search(line)
        if m:
            return _clamp(float(m.group(1)))
    return None


def _any_pct(line):
    v = _used_pct(line)
    if v is not None:
        return v
    for rx in (_REM_AFTER, _REM_BEFORE):
        m = rx.search(line)
        if m:
            return _clamp(100 - _clamp(float(m.group(1))))
    m = _BARE_PCT.search(line)
    return _clamp(float(m.group(1))) if m else None


def _parse_reset(lines):
    """在用量区找 resets/重置 行, 解析日期。返回 (原文行, ISO日期或None)。"""
    for line in lines:
        low = line.lower()
        if not any(k in low for k in _RESET_KW):
            continue
        m = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", line)
        if m:
            return line, "%04d-%02d-%02d" % tuple(int(x) for x in m.groups())
        m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", line)
        if m:
            return line, "-%02d-%02d" % tuple(int(x) for x in m.groups())
        m = re.search(r"([A-Za-z]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?"
                      r"(?:\s*,\s*(\d{4}))?", line)
        if m and m.group(1).lower() in _MONTHS:
            y = m.group(3) or ""
            return line, "%s-%02d-%02d" % (y, _MONTHS[m.group(1).lower()],
                                           int(m.group(2)))
        m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", line)
        if m:
            return line, "%04d-%02d-%02d" % tuple(int(x) for x in m.groups())
        m = re.search(r"(\d{1,2})[-/](\d{1,2})(?:[-/](\d{2,4}))?", line)
        if m:
            return line, "%s-%02d-%02d" % (m.group(3) or "",
                                           int(m.group(1)), int(m.group(2)))
        return line, None
    return None, None


def parse_quota_text(text):
    lines = [ln.strip() for ln in (text or "").split("\n") if ln.strip()]
    if not lines:
        return None
    start = next((i for i, ln in enumerate(lines)
                  if _SECTION_START.match(ln)), None)
    if start is not None:
        end = next((i for i in range(start + 1, len(lines))
                    if _SECTION_END.match(lines[i])), len(lines))
        section = lines[start:end]
    else:
        section = lines
    divider = next((i for i, ln in enumerate(section)
                    if _DIVIDER.match(ln)), -1)
    weekly = topup = None
    for i, ln in enumerate(section):
        pct = _used_pct(ln)
        if pct is None:
            continue
        if divider < 0 or i < divider:
            if weekly is None:
                weekly = pct
        elif i > divider and topup is None:
            topup = pct
    left = None
    left_lines = section[divider:divider + 3] if divider >= 0 else section
    if True:
        for ln in left_lines:
            m = _LEFT_PAREN.search(ln) or _LEFT_BARE.search(ln)
            if m:
                left = m.group(1).strip()
                break
    plan = None
    for ln in section:
        m = _PLAN_EN.match(ln)
        if m and m.group(1).lower() not in ("current", "your", "subscription"):
            plan = m.group(1)
            break
        m = _PLAN_ZH.match(ln)
        if m and m.group(1).strip() not in ("当前", "目前", "订阅", "訂閱"):
            plan = m.group(1).strip()
            break
    if plan is None:
        plan = next((p for ln in lines for p in _KNOWN_PLANS
                     if ln.lower() == p.lower()), None)
    left_yi = None
    if left:
        m = re.search(r"([\d,]+(?:\.\d+)?)\s*亿", left)
        if m:
            left_yi = float(m.group(1).replace(",", ""))
        else:
            m = re.search(r"([\d,]+(?:\.\d+)?)\s*([BMK])", left, re.I)
            if m:
                n = float(m.group(1).replace(",", ""))
                left_yi = n * {"B": 10, "M": 0.01, "K": 0.00001}[
                    m.group(2).upper()]
    reset_line, reset_date = _parse_reset(section)
    if weekly is None and topup is None and plan is None:
        return None
    return {"weekly_used_pct": weekly, "topup_used_pct": topup,
            "topup_left_label": left, "topup_left_yi": left_yi,
            "plan": plan,
            "reset_line": reset_line, "reset_date": reset_date}


# ---------- 单次探针 ----------
def probe_once(sender, profile_dir, proxy, account_id, shot=False):
    t0 = time.time()
    if other_chromium_running():
        return {"ok": False, "error": "busy",
                "detail": "容器内已有 Chromium 在跑 (疑似派单/登录进行中), 中止",
                "ms": round((time.time() - t0) * 1000)}
    pw = context = None
    states = []
    try:
        pw, context = sender._launch(profile_dir, proxy, locale="zh-CN")
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(SITE_URL, wait_until="domcontentloaded", timeout=60_000)
        sender._wait_ws_ready(page, timeout=60)
        st = sender._auth_state(page)
        if st.get("has_login_form") or not st.get("authenticated"):
            return {"ok": False, "error": "session_expired",
                    "detail": "页面未登进应用 (登录表单或未认证), 停下不绕过",
                    "ms": round((time.time() - t0) * 1000)}
        deadline = time.time() + 45
        text = None
        while time.time() < deadline:
            raw = page.evaluate(STEP_JS)
            step = json.loads(raw) if isinstance(raw, str) else {}
            states.append(step.get("state") + ":" + str(step.get("detail")))
            if step.get("state") == "ready" and step.get("text"):
                text = step["text"]
                break
            time.sleep(0.8)
        if text is None:
            return {"ok": False, "error": "probe_timeout",
                    "detail": "45s 内没读到用量文案",
                    "states_tail": states[-6:],
                    "ms": round((time.time() - t0) * 1000)}
        if shot:
            try:
                page.screenshot(path=SHOT_PATH)
            except Exception:  # noqa: BLE001
                pass
        parsed = parse_quota_text(text)
        if parsed is None:
            return {"ok": False, "error": "parse_failed",
                    "detail": "读到对话框文案但解析不出额度字段",
                    "states_tail": states[-4:],
                    "ms": round((time.time() - t0) * 1000)}
        # 对照校验: 解析出的百分比须能在原文案中找到对应数字
        parsed["verify_pct_in_text"] = all(
            v is None or (("%g" % v) in text)
            for v in (parsed["weekly_used_pct"], parsed["topup_used_pct"]))
        return {"ok": True, **parsed,
                "ms": round((time.time() - t0) * 1000)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": type(e).__name__,
                "detail": str(e)[:300],
                "ms": round((time.time() - t0) * 1000)}
    finally:
        if context is not None:
            sender._close(pw, context)


def main():
    wid = sys.argv[1] if len(sys.argv) > 1 else ""
    runs = int(sys.argv[2]) if len(sys.argv) > 2 else 3
    profile_dir, proxy, account_id = load_target(wid)
    sender = PlaywrightSender(login_wait=60)
    results = []
    for i in range(runs):
        if i:
            time.sleep(2)
        results.append(probe_once(sender, profile_dir, proxy, account_id,
                                  shot=(i == 0)))
        print(json.dumps({"run": i + 1, **results[-1]},
                         ensure_ascii=False), flush=True)
        if not results[-1].get("ok"):
            break
    ok = [r for r in results if r.get("ok")]
    if ok:
        avg = sum(r["ms"] for r in ok) / len(ok)
        print(json.dumps({"summary": {
            "runs_ok": len(ok), "avg_ms": round(avg),
            "est_11_workers_s": round(avg * 11 / 1000, 1)}},
            ensure_ascii=False))
    return 0 if len(ok) == runs else 1


if __name__ == "__main__":
    raise SystemExit(main())
