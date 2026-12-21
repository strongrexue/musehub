#!/usr/bin/env python3
"""领队/成员自定义头像。

默认头像形态：彩色圆角方块 + 数字/单字，渐变色。编辑弹窗可改：
预设渐变色板、自定义双色、显示文字、上传图片、恢复默认。
持久化 服务器 /svcdata/custom-avatars.json（600），图片以 data URL
存（前端先压到 256px，服务端限大小与类型），不落公网。
未自定义时按 wid 给确定性默认渐变（通用配色），全处一致：
技师卡、私聊侧栏/头部/切换弹窗、气泡回退头像。
"""
import json
import os
import re
import threading

AVATAR_FILE = os.environ.get("MUSEHUB_CUSTOM_AVATAR_FILE",
                             "/svcdata/custom-avatars.json")
_LOCK = threading.Lock()

# 通用配色：成员按 id 哈希取色，领队固定紫色。
_PALETTE = [
    ["#2dd4bf", "#22c55e"], ["#3b82f6", "#7c3aed"],
    ["#f43f5e", "#ef4444"], ["#8b5cf6", "#6366f1"],
    ["#14b8a6", "#0ea5e9"], ["#f59e0b", "#f97316"],
    ["#ec4899", "#a855f7"], ["#06b6d4", "#3b82f6"],
    ["#84cc16", "#16a34a"], ["#6366f1", "#8b5cf6"],
    ["#0ea5e9", "#22d3ee"],
]
DEFAULT_GRADIENTS = {"leader": ["#7c5cff", "#b18cff"]}
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_IMAGE_RE = re.compile(
    r"^data:image/(png|jpeg|webp);base64,[A-Za-z0-9+/=]+$")
MAX_IMAGE_CHARS = 600_000  # 约 450KB 二进制，前端压缩后远小于此


def default_gradient(wid):
    wid = str(wid)
    if wid in DEFAULT_GRADIENTS:
        return list(DEFAULT_GRADIENTS[wid])
    return list(_PALETTE[sum(wid.encode()) % len(_PALETTE)])


def _load():
    try:
        with open(AVATAR_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save(data):
    os.makedirs(os.path.dirname(AVATAR_FILE) or ".", exist_ok=True)
    tmp = AVATAR_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, AVATAR_FILE)


def get_avatars():
    """全部自定义头像 {wid: {gradient:[c1,c2], text, image}}。"""
    with _LOCK:
        return _load()


def validate_avatar(body):
    """校验并归一化头像 body，非法抛 ValueError。"""
    if not isinstance(body, dict):
        raise ValueError("头像数据格式不对")
    out = {}
    grad = body.get("gradient")
    if grad is not None:
        if (not isinstance(grad, (list, tuple)) or len(grad) != 2
                or not all(isinstance(c, str) and _COLOR_RE.match(c)
                           for c in grad)):
            raise ValueError("渐变色需两个 #RRGGBB 颜色")
        out["gradient"] = [c.lower() for c in grad]
    text = body.get("text")
    if text is not None:
        text = str(text).strip()
        if len(text) > 2:
            raise ValueError("头像文字最多 2 个字")
        out["text"] = text
    image = body.get("image")
    if image is not None:
        image = str(image)
        if image and (len(image) > MAX_IMAGE_CHARS
                      or not _IMAGE_RE.match(image)):
            raise ValueError("头像图片过大或格式不支持（png/jpg/webp）")
        out["image"] = image
    if not out:
        raise ValueError("没有可保存的头像字段")
    return out


def set_avatar(wid, body):
    wid = str(wid).strip()
    if not wid or len(wid) > 64:
        raise ValueError("成员 id 不对")
    clean = validate_avatar(body)
    with _LOCK:
        data = _load()
        cur = dict(data.get(wid) or {})
        cur.update(clean)
        if not cur.get("image"):
            cur.pop("image", None)
        data[wid] = cur
        _save(data)
        return cur


def reset_avatar(wid):
    with _LOCK:
        data = _load()
        existed = data.pop(str(wid), None) is not None
        if existed:
            _save(data)
        return existed
