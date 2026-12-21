#!/usr/bin/env python3
"""musehub 管理后台骨架：页面壳 + 成员页 + 设置页。

页面壳本身不含数据，数据走带 Bearer 的 API；无 token 或
API 回 401 时前端跳回 / 登录页。额度走约定接口
GET /admin/api/quota/snapshots，本模块不实现。

路径：GET /admin/overview（旧址重定向聊天）、/admin/members、
/admin/settings、GET /admin/api/members/{wid}、
GET|POST /admin/api/global-proxy(+/test)。
"""
import html

from fastapi import Header, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse

from favicon_data import FAVICON_LINK
from pwa import DESKTOP_VIEWPORT, PWA_HEAD, PWA_SCRIPT

# 后台页面内嵌 JS/CSS，禁止浏览器缓存旧版（owner 2026-12-16）
PAGE_HEADERS = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache", "Expires": "0",
                "Clear-Site-Data": '"cache"'}

SHELL_ROUTES = (
    "GET /admin/overview",
    "GET /admin/members",
    "GET /admin/settings",
    "GET /admin/api/members/{wid}",
    "GET /admin/api/global-proxy",
    "POST /admin/api/global-proxy",
    "POST /admin/api/global-proxy/test",
)

QUOTA_SNAPSHOTS_ENDPOINT = "/admin/api/quota/snapshots"

# 深浅主题 (owner 2026-12-17 恢复): 旧主页撤除时三档切换丢失,
# 只剩跟随系统。恢复浅色/深色/跟随系统三档, 选择存 localStorage
# musehub-theme, head 内 boot 脚本首帧前定 data-theme 防闪烁。
THEME_BOOT_JS = (
    "<script>(function(){try{var m=localStorage.getItem('musehub-theme');"
    "if(m!=='light'&&m!=='dark'&&m!=='system')m='system';"
    "var d=m==='dark'||(m==='system'&&window.matchMedia&&"
    "matchMedia('(prefers-color-scheme: dark)').matches);"
    "document.documentElement.dataset.themeMode=m;"
    "document.documentElement.dataset.theme=d?'dark':'light';"
    "}catch(e){document.documentElement.dataset.themeMode='system';"
    "document.documentElement.dataset.theme='light';}})();</script>")

_CSS = """
:root{--bg:#eef0f6;--text:#1c1c1e;--muted:#6b6b70;--card:#fff;
--border:rgba(120,120,128,.22);--accent:#0a84ff;--green:#248a3d;
--orange:#b25e09;--red:#d70015;color-scheme:light}
html[data-theme="dark"]{--bg:#0b0d14;--text:#f5f5f7;
--muted:#9a9aad;--card:#1c1c22;--border:rgba(255,255,255,.14);
color-scheme:dark}
@media (prefers-color-scheme:dark){
html:not([data-theme]){--bg:#0b0d14;--text:#f5f5f7;
--muted:#9a9aad;--card:#1c1c22;--border:rgba(255,255,255,.14);
color-scheme:dark}}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%;text-size-adjust:100%}body{margin:0;background:var(--bg);color:var(--text);
font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
font-size:15px;line-height:1.45}
.wrap{width:100%;max-width:1080px;margin:0 auto;padding:12px 14px 24px}
.card{background:var(--card);border:1px solid var(--border);max-width:100%;
min-width:0;border-radius:14px;padding:13px 14px;margin:10px 0}
.card h2{margin:0 0 6px;font-size:15px;display:flex;align-items:center;
gap:8px;flex-wrap:wrap}
.card h2 .tag{margin-left:0}
.card h2 button{margin-left:auto;flex:0 0 auto}
.card h2 button+button{margin-left:0}
.sub,.muted{color:var(--muted);font-size:12.5px;line-height:1.5}
.tag{display:inline-block;border:1px solid var(--border);border-radius:999px;
padding:1px 8px;font-size:12px;margin-left:6px}
.tag.phase{color:var(--orange);border-color:var(--orange)}
table{width:100%;border-collapse:collapse;font-size:13px}
td,th{text-align:left;padding:6px 6px;border-bottom:1px solid var(--border)}
a{color:var(--accent)}
/* 全后台控件统一规格 (owner 2026-12-16 21:50 全面审视不齐排版):
   input/select/button 同高 44、同圆角 10、同横 padding, 字体继承;
   以前壳只给 input 样式, select/textarea 桌面端裸奔导致筛选行
   控件高矮不一。label 纵向排: 标签一行、控件一行, 间距统一。 */
:root{--ctl-h:44px;--ctl-r:10px}
input,select,textarea,button{font:inherit}
input:not([type=checkbox]):not([type=radio]):not([type=color]):not([type=file]):not([type=range]):not([type=hidden]),select{
display:block;width:100%;height:var(--ctl-h);min-height:var(--ctl-h);
padding:0 12px;margin:0;border:1px solid var(--border);
border-radius:var(--ctl-r);background:var(--bg);color:var(--text);
font-size:14px;line-height:1.2}
input[type=checkbox],input[type=radio]{display:inline-block;width:20px;
height:20px;min-height:20px;margin:0;flex:0 0 auto;vertical-align:middle;
accent-color:var(--accent)}
textarea{display:block;width:100%;padding:10px 12px;margin:0;
border:1px solid var(--border);border-radius:var(--ctl-r);
background:var(--bg);color:var(--text);font-size:14px;line-height:1.5;
resize:vertical}
label{display:flex;flex-direction:column;gap:6px;margin:0 0 12px;
font-size:13px;line-height:1.35;color:var(--muted);min-width:0}
label:has(>input[type=checkbox]),label:has(>input[type=radio]){
flex-direction:row;align-items:center;gap:7px;margin:0;
font-size:13.5px;color:var(--text)}
button{display:inline-flex;align-items:center;justify-content:center;
gap:6px;border:1px solid var(--border);border-radius:var(--ctl-r);
padding:0 14px;min-height:var(--ctl-h);font-size:13.5px;line-height:1.2;
background:var(--card);color:var(--text);cursor:pointer;
touch-action:manipulation}
button:disabled{opacity:.5;cursor:default}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
.result{margin-top:10px;font-size:13px}.result.bad{color:var(--red)}
.result.ok{color:var(--green)}.hidden{display:none!important}
footer{color:var(--muted);font-size:12px;margin:14px 0}
/* 自定义头像（owner 2026-12-16 参考设计）：彩色圆角方块+数字/字 */
.mh-avatar{position:relative;flex:0 0 auto;display:inline-flex;
align-items:center;justify-content:center;border-radius:28%;
color:#fff;font-weight:700;overflow:hidden;background:var(--accent)}
.mh-avatar img{position:absolute;inset:0;width:100%;height:100%;
object-fit:contain;background:transparent;display:block}
/* 动态形象无边框无背景 (owner 2026-12-17 左上角边框):
   alpha 透明素材直接贴页面, 不套圆角/白底/描边/阴影。 */
.mh-avatar[data-avatar-wid]{background:transparent!important;
border:0!important;outline:0!important;box-shadow:none!important;
border-radius:0!important;overflow:visible!important}
.mh-avatar[data-avatar-wid] img,.mh-avatar[data-avatar-wid] video{
background:transparent!important;border:0!important;outline:0!important;
box-shadow:none!important;border-radius:0!important}
/* activity 活动图: 官方只有单帧透明 WebP (无视频变体, 实测
   25 张全单帧), 接入时用轻微浮动让全身活动图动起来。 */
@keyframes mh-activity-bob{0%,100%{transform:translateY(0) rotate(-1deg)}
50%{transform:translateY(-4%) rotate(1.5deg)}}
.mh-avatar img.mh-activity{animation:mh-activity-bob 2.6s ease-in-out infinite;
transform-origin:50% 85%}
/* PC 全屏模式：桌面取消居中窄容器铺满全宽，不设导航栏
   （桌面布局，本段管 ≥761）。选择器带 body .wrap 提权，
   压过各页 body 内嵌样式的同名规则。 */
@media (min-width:761px){
.wrap{max-width:none;margin:0;padding:16px 22px 24px}
.card{padding:15px 17px}
body .wrap .mgrid{grid-template-columns:
  repeat(auto-fill,minmax(min(320px,100%),1fr));gap:12px}
body .wrap .works-grid{grid-template-columns:
  repeat(auto-fill,minmax(min(260px,100%),1fr));gap:12px}
.mtools input[type=search]{max-width:540px}
}
@media (min-width:761px) and (max-width:1023px){
.wrap{padding:12px 16px 16px}
}
@media (min-width:1024px){
.wrap{padding:18px 28px 34px}
/* 设置 (owner 2026-12-16 21:52): PC 公网地址/后台账号/全局代理
   同一行三列等高; 手机堆叠不变 */
body:has(.set-top) .wrap{display:grid;
  grid-template-columns:repeat(3,minmax(0,1fr));
  gap:0 14px;align-items:stretch}
body:has(.set-top) .set-top{display:contents}
body:has(.set-top) footer{
  grid-column:1/-1}
body:has(.set-top) .wrap>.card,
body:has(.set-top) .set-top>.set-card{margin:7px 0}
body:has(.set-top) .set-global{display:flex;flex-direction:column}
body:has(.set-top) .set-global .set-actions{margin-top:auto}
/* 成员详情：卡片双列 */
body:has(#mBasic) .wrap{display:grid;
  grid-template-columns:repeat(2,minmax(0,1fr));
  gap:0 14px;align-items:start}
body:has(#mBasic) footer{grid-column:1/-1}
body:has(#mBasic) .wrap>.card{margin:7px 0}
}
@media (min-width:1280px){
/* 记忆：联搜宽列 + 钉选窄列 */
body:has(#memResults) .wrap{display:grid;
  grid-template-columns:minmax(0,3fr) minmax(0,2fr);
  gap:0 14px;align-items:start}
body:has(#memResults) footer{
  grid-column:1/-1}
body:has(#memResults) .wrap>.card{margin:7px 0}
}
@media (min-width:1750px){
body .wrap .mgrid{grid-template-columns:
  repeat(auto-fill,minmax(min(340px,100%),1fr))}
}
/* 参考灯箱 (owner 2026-12-16): 全屏黑底居中大图/视频, 左右切换,
   关闭, 缩放; 预览不跳新页, 素材库与私聊共用。 */
.mh-lightbox{position:fixed;inset:0;z-index:1000;background:rgba(0,0,0,.94);
display:none;align-items:center;justify-content:center}
.mh-lightbox.open{display:flex}
.mh-lb-stage{max-width:96vw;max-height:92dvh;display:flex;
align-items:center;justify-content:center;overflow:hidden}
.mh-lb-stage img{max-width:96vw;max-height:92dvh;object-fit:contain;
transition:transform .18s ease;cursor:zoom-in;touch-action:pinch-zoom}
.mh-lb-stage img.zoomed{cursor:zoom-out}
.mh-lb-stage video{max-width:96vw;max-height:92dvh;background:#000}
.mh-lb-btn{position:absolute;z-index:2;width:48px;height:48px;min-height:48px;
border-radius:50%;border:0;background:rgba(255,255,255,.14);color:#fff;
font-size:26px;line-height:1;padding:0}
.mh-lb-close{top:14px;right:14px}
.mh-lb-prev{left:12px;top:50%;transform:translateY(-50%)}
.mh-lb-next{right:12px;top:50%;transform:translateY(-50%)}
.mh-lb-zoom{top:14px;right:72px;font-size:20px}
.mh-lb-dl{top:14px;left:14px;font-size:20px}
.mh-lb-cap{position:absolute;left:0;right:0;bottom:14px;text-align:center;
color:rgba(255,255,255,.85);font-size:13px;padding:0 70px;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis}


"""

# 共用前端逻辑: session 校验/跳登录、api()、额度快照防御性取数。
_COMMON_JS = r"""
const $ = s => document.querySelector(s);
/* 深浅主题三档 (owner 2026-12-17): 跟随系统/浅色/深色, 技师页图标按钮循环切换, localStorage 持久, 跨标签页/弹窗 iframe 同步。 */
const MH_THEME_KEY = 'musehub-theme';
const MH_THEME_LABEL = {system:'◐ 系统', light:'☀ 浅色', dark:'☾ 深色'};
function mhThemeMode(){
  try{
    const m = localStorage.getItem(MH_THEME_KEY);
    return (m === 'light' || m === 'dark') ? m : 'system';
  }catch(e){ return 'system'; }
}
function mhApplyTheme(){
  const mode = mhThemeMode();
  const dark = mode === 'dark' || (mode === 'system' &&
    window.matchMedia &&
    matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.dataset.themeMode = mode;
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
  document.querySelectorAll('.mh-theme-btn').forEach(b => {
    b.textContent = b.dataset.themeIcon ?
      MH_THEME_LABEL[mode].slice(0, 1) : MH_THEME_LABEL[mode];
    b.title = '主题：' + MH_THEME_LABEL[mode].slice(2) +
      '（点击切换 跟随系统/浅色/深色）';
    b.setAttribute('aria-label', b.title);
  });
}
window.mhCycleTheme = function(){
  const order = ['system', 'light', 'dark'];
  const next = order[(order.indexOf(mhThemeMode()) + 1) % 3];
  try{ localStorage.setItem(MH_THEME_KEY, next); }catch(e){}
  mhApplyTheme();
};
document.addEventListener('click', e => {
  if(e.target.closest && e.target.closest('.mh-theme-btn'))
    window.mhCycleTheme();
});
if(window.matchMedia)
  matchMedia('(prefers-color-scheme: dark)')
    .addEventListener('change', mhApplyTheme);
window.addEventListener('storage', e => {
  if(e.key === MH_THEME_KEY) mhApplyTheme();
});
mhApplyTheme();
if(new URLSearchParams(location.search).get('embed') === '1'){
  // 弹窗内嵌: 藏页脚, 内容功能完整。
  const st = document.createElement('style');
  // 单层弹窗 (owner 2026-12-16 21:48): 去内层页面卡壳与
  // 重复标题, 内容直接进弹窗; 后续区块卡保留但去边框阴影。
  document.body.classList.add('embed');
  st.textContent = 'footer{display:none!important}' +
    'body{background:var(--card)!important;padding:0!important}' +
    'body .wrap{padding:0!important;margin:0!important;' +
    'max-width:none!important}' +
    'body .wrap>.card{border:0!important;border-radius:0!important;' +
    'box-shadow:none!important;margin:0!important;' +
    'padding:12px 14px!important;background:transparent!important}' +
    'body .wrap>.card:first-of-type>h2{display:none!important}' +
    'body .wrap>.card:first-of-type>p.sub:first-of-type' +
    '{display:none!important}' +
    'body.embed .em-shell{height:calc(100dvh - 84px)!important;' +
    'min-height:0!important}';
  document.head.appendChild(st);
}
let SESSION = localStorage.getItem('musehub-admin-session') || '';
if(!SESSION){ location.replace('/?login=1'); }
function esc(s){ return String(s ?? '').replace(/[&<>\"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
async function api(path, opts){
  opts = Object.assign({}, opts || {});
  let timer = null;
  if(!opts.signal && typeof AbortController !== 'undefined'){
    const ctl = new AbortController();
    opts.signal = ctl.signal;
    timer = setTimeout(() => ctl.abort(), opts.timeout_ms || 20000);
  }
  let res;
  try{
    res = await fetch(path, Object.assign({headers:{
      'Authorization':'Bearer ' + SESSION,
      'Content-Type':'application/json'}}, opts));
  }catch(e){
    if(timer) clearTimeout(timer);
    if(e && e.name === 'AbortError')
      throw new Error('请求超时（' + Math.round((opts.timeout_ms || 20000) / 1000) + '秒），点重试');
    throw e;
  }
  if(timer) clearTimeout(timer);
  if(res.status === 401){
    localStorage.removeItem('musehub-admin-session');
    location.replace('/?login=1'); throw new Error('unauthorized');
  }
  let data = {}; try{ data = await res.json(); }catch(e){}
  if(res.status === 403 && data && data.must_change_password){
    document.body.insertAdjacentHTML('afterbegin',
      '<div class="card" style="margin:12px">当前仍是默认口令，' +
      '请先<a href="/admin/settings?must_change=1">去设置改密</a>再继续。</div>');
    throw new Error(data.detail || 'must change password');
  }
  if(!res.ok){
    const err = new Error((data && data.detail) || ('HTTP ' + res.status));
    err.status = res.status; throw err;
  }
  return data;
}

/* 全后台时间按浏览器本地时区显示：
   存量时间戳不改值；带时区按瞬时换算，无时区按本地解释。 */
const MH_TZ = Intl.DateTimeFormat().resolvedOptions().timeZone;
function parseLocalTime(v){
  if(v === null || v === undefined || v === '') return null;
  if(typeof v === 'number' && isFinite(v))
    return new Date(v < 1e12 ? v * 1000 : v);
  let s = String(v).trim();
  if(/^\d{4}-\d{2}-\d{2}$/.test(s)) s += 'T00:00:00';
  else if(/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2}(\.\d+)?)?$/.test(s))
    s = s.replace(' ', 'T');
  const d = new Date(s);
  return isNaN(d) ? null : d;
}
function localParts(v){
  const d = parseLocalTime(v);
  if(!d) return null;
  const parts = {};
  new Intl.DateTimeFormat('zh-CN', {timeZone: MH_TZ,
    year:'numeric', month:'2-digit', day:'2-digit', hour:'2-digit',
    minute:'2-digit', second:'2-digit', hourCycle:'h23'})
    .formatToParts(d).forEach(p => { parts[p.type] = p.value; });
  return parts;
}
function fmtLocalTime(v){
  const p = localParts(v);
  if(!p) return v === null || v === undefined ? '' : String(v);
  return p.year + '-' + p.month + '-' + p.day + ' ' +
    p.hour + ':' + p.minute;
}
function fmtLocalDay(v){
  const p = localParts(v);
  return p ? p.year + '-' + p.month + '-' + p.day : '';
}
function todayLocal(){ return fmtLocalDay(Date.now()); }
function fmtResetLocalTime(v){
  if(v === null || v === undefined || v === '') return '';
  const s = String(v).trim();
  if(/^-?\d{2}-\d{2}$/.test(s)) return s.replace(/^-/, '');
  if(/^\d{4}-\d{2}-\d{2}$/.test(s)) return s.slice(5);
  const p = localParts(s);
  return p ? p.month + '-' + p.day + ' ' + p.hour + ':' + p.minute : s;
}

/* 额度快照约定: GET /admin/api/quota/snapshots ->
   {snapshots:{wid:{...}}, updated_at}。接口未上线/报错一律返回 null,
   页面显示占位, 不报错、不猜数。 */
async function fetchQuota(){
  try{
    const r = await api('/admin/api/quota/snapshots');
    if(r && r.snapshots && typeof r.snapshots === 'object') return r;
    return null;
  }catch(e){ return null; }
}
function quotaPct(snap){
  if(!snap || typeof snap !== 'object') return null;
  for(const k of ['weekly_pct','week_pct','weekly_percent','base_pct',
                  'usage_pct','percent','pct']){
    const v = snap[k];
    if(typeof v === 'number' && isFinite(v)) return v;
  }
  return null;
}
function fmtYi(yi){
  // 精确亿数保留小数 (308.25亿), 不再整 B 粗算成 300亿
  const t = Number(yi).toFixed(4).replace(/0+$/, '').replace(/\.$/, '');
  return t + '亿';
}
function fmtExtraLeft(v, yi){
  // owner 2026-12-17：优先官方中文精确亿数, 英文整 B 只兜底
  if(typeof yi === 'number' && isFinite(yi))
    return '(剩' + fmtYi(yi) + ')';
  if(v === null || v === undefined || v === '') return '';
  const s = String(v).trim();
  const m = s.match(/^([\d,]+(?:\.\d+)?)\s*([BMK])?\s*(?:tokens?\s*left)?$/i);
  if(!m) return s;
  const n = parseFloat(m[1].replace(/,/g, ''));
  if(!isFinite(n)) return s;
  const unit = (m[2] || '').toUpperCase();
  const yiCalc = n * (unit === 'B' ? 10 : unit === 'M' ? 0.01
    : unit === 'K' ? 0.00001 : 0.00000001);
  return '(剩' + fmtYi(yiCalc) + ')';
}
function quotaLine(snap){
  if(!snap) return '额度快照未就绪（占位）';
  const parts = [];
  const pct = quotaPct(snap);
  if(pct !== null) parts.push('周额度 ' + pct + '%');
  if(typeof snap.extra_pct === 'number' || snap.extra_left)
    parts.push('永 ' + (typeof snap.extra_pct === 'number'
      ? snap.extra_pct + '% ' : '') +
      (snap.extra_left ? fmtExtraLeft(snap.extra_left, snap.extra_left_yi) : ''));
  const reset = snap.reset_at || snap.weekly_reset_at || snap.resets_at;
  if(reset) parts.push('重置 ' + fmtResetLocalTime(reset));
  const at = snap.fetched_at || snap.captured_at || snap.updated_at;
  if(at) parts.push('抓取 ' + fmtLocalTime(at));
  if(snap.stale) parts.push('（数据已过期）');
  return parts.length ? parts.join(' · ') : '已抓取（字段待额度接口定版）';
}
/* 自定义头像（owner 2026-12-16 参考设计）：领队/技师编辑弹窗
   可改渐变/文字/图片，技师卡/私聊侧栏头部切换/气泡回退全处一致。
   未自定义按预设配色给确定性默认渐变。 */
const AVATAR_PRESETS = [
  ['#2dd4bf','#22c55e'],['#3b82f6','#7c3aed'],['#f43f5e','#ef4444'],
  ['#8b5cf6','#6366f1'],['#14b8a6','#0ea5e9'],['#f59e0b','#f97316'],
  ['#ec4899','#a855f7'],['#06b6d4','#3b82f6'],['#84cc16','#16a34a'],
  ['#6366f1','#8b5cf6'],['#0ea5e9','#22d3ee'],['#7c5cff','#b18cff'],
  ['#111827','#4b5563'],['#b45309','#f59e0b']];
const AVATAR_DEFAULTS = {'leader':11};
let CUSTOM_AVATARS = {};
async function fetchAvatars(){
  try{
    const r = await api('/admin/api/avatars');
    CUSTOM_AVATARS = (r && r.avatars) || {};
  }catch(e){ CUSTOM_AVATARS = {}; }
  return CUSTOM_AVATARS;
}
function avatarDefaultText(label, wid){
  if(String(wid) === 'leader') return '领';
  const m = String(label || '').match(/\d+/);
  return m ? m[0] : String(wid || '?').slice(0, 2);
}
function avatarSpec(wid, label){
  const c = CUSTOM_AVATARS[String(wid)] || {};
  const idx = AVATAR_DEFAULTS[String(wid)];
  const grad = (c.gradient && c.gradient.length === 2) ? c.gradient
    : AVATAR_PRESETS[idx !== undefined ? idx
      : (String(wid).split('').reduce((a,ch)=>a+ch.charCodeAt(0),0)
         % AVATAR_PRESETS.length)];
  return {gradient: grad, text: c.text || avatarDefaultText(label, wid),
          image: c.image || ''};
}
function avatarStyle(spec){
  return 'background:linear-gradient(135deg,' + spec.gradient[0] +
    ',' + spec.gradient[1] + ')';
}
function avatarMotionEnabled(){
  try{
    const v = localStorage.getItem('muse-avatar-motion');
    if(v !== null) return v !== '0';
    return localStorage.getItem('musehub-avatar-motion') !== '0';
  }catch(e){ return true; }
}
function setAvatarMotion(on){
  try{
    localStorage.setItem('muse-avatar-motion', on ? '1' : '0');
    localStorage.setItem('musehub-avatar-motion', on ? '1' : '0');
  }catch(e){}
  document.dispatchEvent(new CustomEvent('mh-avatar-motion',
    {detail: {enabled: !!on}}));
}
/* 头像本地缓存预载 (owner 2026-12-17 每次加载闪旧头像):
   旧逻辑页面先渲染渐变/编号旧头像, 再 fetch blob 换动画。
   现共用脚本一执行就从 Cache Storage 预载 idle 动画+静图
   (跨页/刷新持久), 首帧直接新动画; 缓存未就绪时只显白底
   占位, 绝不先闪旧头像。版本号隔离旧近景素材缓存。 */
const MH_AVATAR_VERSION = 'alpha-activity1';
const MH_AVATAR_CACHE = 'musehub-avatar-' + MH_AVATAR_VERSION;
const MH_AVATAR_VIDEO_URLS = {};
const MH_AVATAR_STILL_URLS = {};
const MH_AVATAR_LOADING = {};
const MH_AVATAR_UNAVAILABLE = new Set();
const MH_AVATAR_REVALIDATED = new Set();
function mhAvatarPath(wid, kind, scene){
  return '/admin/api/chats/' + encodeURIComponent(wid) +
    (kind === 'video' ? '/avatar/video?scene=' : '/avatar?scene=') +
    encodeURIComponent(scene || 'idle') + '&v=' + MH_AVATAR_VERSION;
}
function mhRememberAvatarMembers(wids){
  try{
    const old = JSON.parse(localStorage.getItem(
      'musehub-avatar-members') || '[]');
    const merged = [...new Set([...(Array.isArray(old) ? old : []),
      ...(wids || []).map(String)])].slice(-64);
    localStorage.setItem('musehub-avatar-members',
      JSON.stringify(merged));
    return merged;
  }catch(e){ return (wids || []).map(String); }
}
async function mhRevalidateAvatar(wid, kind, scene, path, cached){
  const key = wid + '|' + kind + '|' + scene;
  if(MH_AVATAR_REVALIDATED.has(key) || !window.caches) return;
  MH_AVATAR_REVALIDATED.add(key);
  try{
    const head = await fetch(path, {method: 'HEAD', headers: {
      'Authorization': 'Bearer ' + SESSION}});
    const etag = head.headers.get('etag') || '';
    const oldEtag = cached && cached.headers.get('etag') || '';
    if(!head.ok || !etag || etag === oldEtag) return;
    const res = await fetch(path, {headers: {
      'Authorization': 'Bearer ' + SESSION}});
    if(res.ok){
      const cache = await caches.open(MH_AVATAR_CACHE);
      await cache.put(path, res.clone());
    }
  }catch(e){ /* 下次加载再校验, 当前动画不闪换 */ }
}
function loadAvatarMedia(wid, kind, scene){
  wid = String(wid); scene = scene || 'idle';
  const store = kind === 'video' ? MH_AVATAR_VIDEO_URLS
    : MH_AVATAR_STILL_URLS;
  const byScene = store[wid] || (store[wid] = {});
  if(byScene[scene]) return Promise.resolve(byScene[scene]);
  const key = wid + '|' + kind + '|' + scene;
  if(MH_AVATAR_UNAVAILABLE.has(key)) return Promise.resolve('');
  if(MH_AVATAR_LOADING[key]) return MH_AVATAR_LOADING[key];
  const path = mhAvatarPath(wid, kind, scene);
  MH_AVATAR_LOADING[key] = (async () => {
    try{
      let res = null;
      if(window.caches){
        const cache = await caches.open(MH_AVATAR_CACHE);
        res = await cache.match(path);
        if(res) setTimeout(() =>
          mhRevalidateAvatar(wid, kind, scene, path, res), 1500);
      }
      if(!res){
        res = await fetch(path, {headers: {
          'Authorization': 'Bearer ' + SESSION}});
        if(!res.ok){
          MH_AVATAR_UNAVAILABLE.add(key);
          return '';
        }
        if(window.caches){
          try{
            const cache = await caches.open(MH_AVATAR_CACHE);
            await cache.put(path, res.clone());
          }catch(e){}
        }
      }
      const url = URL.createObjectURL(await res.blob());
      byScene[scene] = url;
      MH_AVATAR_UNAVAILABLE.delete(key);
      document.dispatchEvent(new CustomEvent('mh-avatar-ready',
        {detail: {wid: wid, kind: kind, scene: scene}}));
      return url;
    }catch(e){
      MH_AVATAR_UNAVAILABLE.add(key);
      document.dispatchEvent(new CustomEvent('mh-avatar-ready',
        {detail: {wid: wid, kind: kind, scene: scene}}));
      return '';
    }finally{ delete MH_AVATAR_LOADING[key]; }
  })();
  return MH_AVATAR_LOADING[key];
}
function cachedAvatarVideo(wid, scene){
  const byScene = MH_AVATAR_VIDEO_URLS[String(wid)] || {};
  return byScene[scene || 'idle'] || byScene.idle || '';
}
function cachedAvatarStill(wid, scene){
  const byScene = MH_AVATAR_STILL_URLS[String(wid)] || {};
  return byScene[scene || 'idle'] || byScene.idle || '';
}
function preloadAvatarVideos(wids){
  const ids = mhRememberAvatarMembers(wids || []);
  if(!avatarMotionEnabled() || !SESSION) return Promise.resolve([]);
  return Promise.all(ids.flatMap(wid => [
    loadAvatarMedia(wid, 'still', 'activity'),
    loadAvatarMedia(wid, 'video', 'working'),
    loadAvatarMedia(wid, 'still', 'idle')]));
}
const MH_AVATAR_PRELOAD = preloadAvatarVideos(
  ['leader']);
function motionAvatarHtml(wid, label, size, videoUrl, scene){
  scene = scene || 'idle';
  /* 空闲用 activity 全身活动图 (透明单帧 + 浮动动画),
     不再用 call.idle 白底全身视频 (边框背景来源)。 */
  if(scene === 'idle' && avatarMotionEnabled()){
    const act = cachedAvatarStill(wid, 'activity');
    if(act)
      return '<span class="mh-avatar" data-avatar-wid="' + esc(wid) +
        '" style="width:' + size + 'px;height:' + size +
        'px;padding:0;background:transparent">' +
        '<img class="mh-activity" src="' + act + '" alt=""></span>';
    if(!MH_AVATAR_UNAVAILABLE.has(String(wid) + '|still|activity')){
      loadAvatarMedia(wid, 'still', 'activity');
      return '<span class="mh-avatar" data-avatar-wid="' + esc(wid) +
        '" aria-hidden="true" style="width:' + size + 'px;height:' +
        size + 'px;padding:0;background:transparent"></span>';
    }
  }
  const url = videoUrl || cachedAvatarVideo(wid, scene);
  if(avatarMotionEnabled() && url){
    const poster = cachedAvatarStill(wid, scene);
    return '<span class="mh-avatar" data-avatar-wid="' + esc(wid) +
      '" style="width:' + size + 'px;height:' +
      size + 'px;padding:0;background:transparent">' +
      '<video src="' + url + '"' +
      (poster ? ' poster="' + poster + '"' : '') +
      ' preload="auto" autoplay loop muted playsinline ' +
      'aria-hidden="true" style="width:100%;height:100%;object-fit:contain;background:transparent;border:0;display:block"></video></span>';
  }
  if(avatarMotionEnabled() &&
     !MH_AVATAR_UNAVAILABLE.has(String(wid) + '|video|' + scene) &&
     !MH_AVATAR_UNAVAILABLE.has(String(wid) + '|video|idle')){
    loadAvatarMedia(wid, 'video', scene);
    loadAvatarMedia(wid, 'still', 'idle');
    return '<span class="mh-avatar" data-avatar-wid="' + esc(wid) +
      '" aria-hidden="true" style="width:' + size + 'px;height:' +
      size + 'px;padding:0;background:transparent"></span>';
  }
  return avatarHtml(wid, label, size);
}
/* 头像视频节点复用 (owner 2026-12-17 侧栏频闪/切换卡顿):
   未读轮询 2 秒整表 innerHTML 重建, 12 个视频节点反复重载
   解码, 头像频闪成蓝块。重渲染时同成员同视频源的旧节点
   直接搬回新 DOM (同步完成, 不重载不归零); 场景变了源不同
   才新建。离屏/隐藏的头像暂停解码, 可见才播, 压同播数量。 */
function setHtmlPreservingAvatarVideos(box, html){
  if(!box) return;
  const keep = {};
  box.querySelectorAll('.mh-avatar[data-avatar-wid] video')
    .forEach(v => {
      const wrap = v.closest('.mh-avatar');
      const src = v.getAttribute('src') || '';
      if(wrap && src)
        keep[wrap.getAttribute('data-avatar-wid') + '|' + src] = wrap;
    });
  box.innerHTML = html;
  box.querySelectorAll('.mh-avatar[data-avatar-wid] video')
    .forEach(v => {
      const wrap = v.closest('.mh-avatar');
      if(!wrap) return;
      const old = keep[wrap.getAttribute('data-avatar-wid') + '|' +
        (v.getAttribute('src') || '')];
      if(old && old !== wrap){
        old.style.width = wrap.style.width;
        old.style.height = wrap.style.height;
        wrap.replaceWith(old);
      }
    });
  if(box._avatarIO) box._avatarIO.disconnect();
  const vids = box.querySelectorAll('.mh-avatar video');
  if(!vids.length || typeof IntersectionObserver !== 'function')
    return;
  box._avatarIO = new IntersectionObserver(entries => {
    entries.forEach(en => {
      if(en.isIntersecting){
        if(en.target.paused)
          en.target.play().catch(() => {});
      }else if(!en.target.paused) en.target.pause();
    });
  }, {threshold: 0.05});
  vids.forEach(v => box._avatarIO.observe(v));
}
function avatarHtml(wid, label, size, extra){
  const spec = avatarSpec(wid, label);
  const fs = Math.max(10, Math.round(size * (spec.text.length > 1
    ? 0.36 : 0.44)));
  return '<span class="mh-avatar" style="width:' + size + 'px;height:' +
    size + 'px;font-size:' + fs + 'px;' + avatarStyle(spec) + '">' +
    (spec.image ? '<img src="' + spec.image + '" alt="">'
                : esc(spec.text)) + (extra || '') + '</span>';
}
/* 顶部/底部 tab：当前项自动滚入可见（owner 2026-12-16 17:23） */
{
  const SEL = '.im-drawer-tab.active,.im-tab.active';
  const roll = el => { try{
    el.scrollIntoView({inline:'center', block:'nearest'}); }catch(e){} };
  const rollAll = () => document.querySelectorAll(SEL).forEach(roll);
  rollAll();
  /* 各页 tab/chips 多为 JS 后渲染，延时再滚一次 */
  setTimeout(rollAll, 350); setTimeout(rollAll, 1200);
  document.addEventListener('click', e => {
    const t = e.target.closest(
      '.im-drawer-tab,.im-tab');
    if(t) setTimeout(() => roll(t), 60);
  }, true);
}
/* 媒体下载 (老板 2026-12-18 语音图片视频无法下载): 鉴权接口
   img/a 不能直连, 带 Bearer 拉 blob 再 a[download] 落盘;
   blob: 预览直接下载; 文件名优先响应头 filename*。 */
window.mhDownload = async function(url, name){
  if(!url) throw new Error('文件取不到');
  let blob, fname = name || 'download';
  if(String(url).startsWith('blob:')){
    blob = await (await fetch(url)).blob();
  }else{
    const sep = url.includes('?') ? '&' : '?';
    const res = await fetch(url + sep + 'download=1',
      {headers: {'Authorization': 'Bearer ' + SESSION}});
    if(!res.ok) throw new Error('下载失败 HTTP ' + res.status);
    const cd = res.headers.get('content-disposition') || '';
    const m = cd.match(/filename\*=UTF-8''([^;]+)/i) ||
      cd.match(/filename="?([^";]+)"?/i);
    if(m){ try{ fname = decodeURIComponent(m[1]); }catch(e){} }
    blob = await res.blob();
  }
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = fname;
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 4000);
};
/* 参考灯箱: window.openLightbox([{url,kind,name,download}], index) */
let LB_ITEMS = [], LB_IDX = 0, LB_ZOOM = 1;
function lbEnsure(){
  let el = document.getElementById('mhLightbox');
  if(el) return el;
  el = document.createElement('div');
  el.id = 'mhLightbox'; el.className = 'mh-lightbox';
  el.innerHTML = '<button type="button" class="mh-lb-btn mh-lb-dl" ' +
    'aria-label="下载">⬇</button>' +
    '<button type="button" class="mh-lb-btn mh-lb-close" ' +
    'aria-label="关闭">×</button>' +
    '<button type="button" class="mh-lb-btn mh-lb-zoom" ' +
    'aria-label="缩放">＋</button>' +
    '<button type="button" class="mh-lb-btn mh-lb-prev" ' +
    'aria-label="上一张">‹</button>' +
    '<div class="mh-lb-stage"></div>' +
    '<button type="button" class="mh-lb-btn mh-lb-next" ' +
    'aria-label="下一张">›</button>' +
    '<div class="mh-lb-cap"></div>';
  document.body.appendChild(el);
  el.querySelector('.mh-lb-close').addEventListener('click', lbClose);
  el.querySelector('.mh-lb-prev').addEventListener('click',
    () => lbGo(LB_IDX - 1));
  el.querySelector('.mh-lb-next').addEventListener('click',
    () => lbGo(LB_IDX + 1));
  el.querySelector('.mh-lb-zoom').addEventListener('click', lbZoom);
  el.querySelector('.mh-lb-dl').addEventListener('click', async e => {
    const item = LB_ITEMS[LB_IDX];
    if(!item) return;
    const btn = e.currentTarget;
    btn.disabled = true; btn.textContent = '…';
    try{ await window.mhDownload(item.download || item.url,
      item.name); }
    catch(err){ btn.textContent = '✕';
      setTimeout(() => { btn.textContent = '⬇'; }, 1500); }
    btn.disabled = false;
    if(btn.textContent === '…') btn.textContent = '⬇';
  });
  el.addEventListener('click', e => { if(e.target === el) lbClose(); });
  let tx = null;
  el.addEventListener('touchstart', e => {
    tx = e.touches[0].clientX; }, {passive:true});
  el.addEventListener('touchend', e => {
    if(tx === null) return;
    const dx = e.changedTouches[0].clientX - tx; tx = null;
    if(Math.abs(dx) > 60) lbGo(LB_IDX + (dx < 0 ? 1 : -1));
  }, {passive:true});
  return el;
}
function lbRender(){
  const el = lbEnsure(), item = LB_ITEMS[LB_IDX];
  if(!item) return;
  LB_ZOOM = 1;
  el.querySelector('.mh-lb-stage').innerHTML = item.kind === 'video'
    ? '<video src="' + esc(item.url) + '" controls autoplay ' +
      'playsinline></video>'
    : '<img src="' + esc(item.url) + '" alt="' +
      esc(item.name || '') + '">';
  const img = el.querySelector('.mh-lb-stage img');
  if(img) img.addEventListener('click', lbZoom);
  el.querySelector('.mh-lb-cap').textContent =
    (item.name || '') + '  ' + (LB_IDX + 1) + ' / ' + LB_ITEMS.length;
  el.querySelector('.mh-lb-prev').style.display =
    LB_ITEMS.length > 1 ? '' : 'none';
  el.querySelector('.mh-lb-next').style.display =
    LB_ITEMS.length > 1 ? '' : 'none';
  el.querySelector('.mh-lb-zoom').style.display =
    item.kind === 'video' ? 'none' : '';
}
function lbGo(i){
  if(!LB_ITEMS.length) return;
  LB_IDX = (i + LB_ITEMS.length) % LB_ITEMS.length;
  lbRender();
}
function lbZoom(){
  const img = document.querySelector('#mhLightbox .mh-lb-stage img');
  if(!img) return;
  LB_ZOOM = LB_ZOOM >= 2.5 ? 1 : LB_ZOOM + 0.75;
  img.style.transform = 'scale(' + LB_ZOOM + ')';
  img.classList.toggle('zoomed', LB_ZOOM > 1);
}
function lbClose(){
  const el = document.getElementById('mhLightbox');
  if(el){ el.classList.remove('open');
    el.querySelector('.mh-lb-stage').innerHTML = ''; }
}
window.openLightbox = function(items, index){
  LB_ITEMS = (items || []).filter(x => x && x.url);
  if(!LB_ITEMS.length) return;
  LB_IDX = Math.min(Math.max(index || 0, 0), LB_ITEMS.length - 1);
  lbEnsure().classList.add('open');
  lbRender();
};
document.addEventListener('keydown', e => {
  const el = document.getElementById('mhLightbox');
  if(!el || !el.classList.contains('open')) return;
  if(e.key === 'Escape') lbClose();
  if(e.key === 'ArrowLeft') lbGo(LB_IDX - 1);
  if(e.key === 'ArrowRight') lbGo(LB_IDX + 1);
});

"""


def render_shell(active, title, body_html, script_js=""):
    """渲染骨架页: 内容区 + 共用 session 逻辑。
    页面壳不含数据, 数据由 script_js 走带 Bearer 的 API 拉。
    手机端就是桌面端 (2026-12-20): 全后台固定 980px 桌面布局
    视口, 整页等比缩到手机屏宽, 不做手机适配。"""
    return (
        "<!doctype html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        + DESKTOP_VIEWPORT
        + "<meta name=\"color-scheme\" "
        "content=\"light dark\">"
        f"<title>musehub · {html.escape(title)}</title>"
        + FAVICON_LINK + PWA_HEAD + THEME_BOOT_JS
        + f"<style>{_CSS}</style></head><body><div class=\"wrap\">"
        + body_html
        # 私聊页是 IM 布局，页脚会挤占对话空间，该页隐藏（其他页不变）。
        + ("" if active == "chats" else
           "<footer>musehub 管理后台。</footer>")
        + "</div>"
        f"<script>{_COMMON_JS}\n{script_js}</script>"
        + PWA_SCRIPT + "</body></html>")


_SETTINGS_BODY = """
<style>
/* 设置页统一卡片式（owner 2026-12-16）：标题/说明/控件/底部操作对齐 */
.set-card{padding:16px 16px 14px;
max-width:100%;min-width:0;overflow:hidden}
/* 顶部公网地址/后台账号：PC 同一排、手机堆叠（owner 2026-12-16 18:47） */
.set-top{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));
gap:10px;align-items:stretch;margin:10px 0}
.set-top>.set-card{margin:0;min-width:0;display:flex;
flex-direction:column}
.set-top .set-fields{grid-template-columns:minmax(0,1fr)}
.set-top .set-actions{margin-top:auto}
.set-top input{min-width:0;text-overflow:ellipsis}
.set-head{display:flex;align-items:center;gap:8px;margin-bottom:4px}
.set-head h2{margin:0;flex:1}
.set-pill{flex:0 0 auto;font-size:12px;padding:2px 10px;border-radius:999px;
border:1px solid var(--border);color:var(--muted)}
.set-pill.on{color:var(--green);border-color:var(--green)}
.set-desc{margin:0 0 12px;overflow-wrap:anywhere}
.set-fields{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));
gap:12px 14px;align-items:end}
.set-fields label{margin:0;font-size:13px;color:var(--muted);min-width:0}
.set-fields input{min-width:0;max-width:100%}
.set-fields .wide{grid-column:1/-1}
.set-actions{display:flex;gap:8px;justify-content:flex-end;flex-wrap:wrap;
border-top:1px solid var(--border);margin-top:12px;padding-top:12px}
.set-state{margin:0 0 10px;overflow-wrap:anywhere}
@media (min-width:1024px){
/* 三卡同行时全局代理字段单列, 与公网/账号卡同节奏 */
.set-global .set-fields{grid-template-columns:minmax(0,1fr)}
.set-top .set-desc,.set-global .set-desc{min-height:57px}
.set-global .set-actions button{flex:1 1 auto;min-width:0}
}

</style>
<div class="set-top">
<div class="card set-card"><div class="set-head"><h2>公网地址</h2></div>
<p class="sub set-desc">技师/领队只经这个公网 HTTPS 地址回连。</p>
<div class="set-fields"><label class="wide">公网地址（必填，https）
<input id="accessPublicUrl" placeholder="https://你的域名:高位端口"
autocomplete="off"></label></div>
<p class="sub set-state" id="accessEffective">当前生效：—</p>
<div class="set-actions"><button class="primary" id="accessSaveBtn"
type="button">保存公网地址</button></div>
<div class="result hidden" id="accessResult"></div></div>

<div class="card set-card"><div class="set-head"><h2>后台账号</h2></div>
<p class="sub set-desc">改后台登录的用户名/密码（至少改一项，须输当前密码确认）。</p>
<div class="set-fields">
<label class="wide">当前密码<input id="credCurrent" type="password"
autocomplete="current-password"></label>
<label>新用户名（留空不改）<input id="credUser" autocomplete="off"></label>
<label>新密码（留空不改，10–64 字）<input id="credPass" type="password"
autocomplete="new-password"></label></div>
<div class="set-actions"><button class="primary" id="credSaveBtn"
type="button">保存账号设置</button></div>
<div class="result hidden" id="credResult"></div></div>
</div>



<div class="card set-card set-global"><div class="set-head"><h2>全局代理</h2>
<span class="set-pill" id="gpPill">加载中</span></div>
<p class="sub set-desc">没有专属代理的技师与领队默认走全局代理，专属代理优先。
登录、协议、额度、派单同出口。密码不回显，留空保存保留原密码。</p>
<div class="set-fields">
<label class="wide">代理地址<input id="gpServer" placeholder="http://主机:端口 或 socks5://主机:端口" autocomplete="off"></label>
<label>账号（可空）<input id="gpUser" autocomplete="off"></label>
<label>密码（留空不改）<input id="gpPass" type="password" autocomplete="new-password"></label>
</div>
<p class="sub set-state" id="gpState">加载中…</p>
<div class="set-actions">
<button type="button" id="gpClearBtn">清空全局代理</button>
<button type="button" id="gpTestBtn">测试连通</button>
<button class="primary" type="button" id="gpSaveBtn">保存全局代理</button></div>
<div class="result hidden" id="gpResult"></div></div>

"""

_SETTINGS_JS = r"""
function showResult(id, ok, text){
  const el = $(id); el.textContent = text;
  el.className = 'result ' + (ok ? 'ok' : 'bad');
}
(async () => {
  try{
    const ac = await api('/admin/api/access');
    $('#accessPublicUrl').value = ac.public_url || '';
    $('#accessEffective').textContent =
      '当前生效：公网直连 ' + (ac.effective_url || '未配置') + ' · 无代理';
  }catch(e){ showResult('#accessResult', false, e.message); }
})();
async function loadGp(){
  try{
    const d = await api('/admin/api/global-proxy');
    $('#gpServer').value = d.server || '';
    $('#gpUser').value = d.username || '';
    $('#gpPass').value = '';
    $('#gpPill').textContent = d.configured ? '已配置' : '未配置';
    $('#gpPill').className = 'set-pill' + (d.configured ? ' on' : '');
    $('#gpState').textContent = d.configured
      ? '当前生效：' + d.server + (d.has_password ? '（已设密码）' : '（无密码）')
      : '当前未配置：无专属代理成员直连。';
  }catch(e){ showResult('#gpResult', false, e.message); }
}
loadGp();
function gpBody(){
  return {server: $('#gpServer').value.trim(),
          username: $('#gpUser').value.trim(),
          password: $('#gpPass').value};
}
$('#gpTestBtn').addEventListener('click', async () => {
  showResult('#gpResult', true, '测试中…');
  try{
    const r = await api('/admin/api/global-proxy/test', {method:'POST',
      body: JSON.stringify(gpBody())});
    showResult('#gpResult', !!r.ok, r.detail || (r.ok ? '连通' : '不通'));
  }catch(e){ showResult('#gpResult', false, e.message); }
});
$('#gpSaveBtn').addEventListener('click', async () => {
  try{
    await api('/admin/api/global-proxy', {method:'POST',
      body: JSON.stringify(gpBody())});
    $('#gpPass').value = '';
    showResult('#gpResult', true, '已保存，无专属代理成员立即走全局。');
    loadGp();
  }catch(e){ showResult('#gpResult', false, e.message); }
});
$('#gpClearBtn').addEventListener('click', async () => {
  if(!confirm('清空后无专属代理成员恢复直连。继续？')) return;
  try{
    await api('/admin/api/global-proxy', {method:'POST',
      body: JSON.stringify({clear: true})});
    showResult('#gpResult', true, '已清空。');
    loadGp();
  }catch(e){ showResult('#gpResult', false, e.message); }
});

$('#accessSaveBtn').addEventListener('click', async () => {
  try{
    const r = await api('/admin/api/access', {method:'POST',
      body: JSON.stringify({
        public_url: $('#accessPublicUrl').value.trim()})});
    $('#accessEffective').textContent =
      '当前生效：公网直连 ' + (r.effective_url || '未配置') + ' · 无代理';
    showResult('#accessResult', true, '已保存。');
  }catch(e){ showResult('#accessResult', false, e.message); }
});
$('#credSaveBtn').addEventListener('click', async () => {
  try{
    const r = await api('/admin/api/change-credentials', {method:'POST',
      body: JSON.stringify({
        current_password: $('#credCurrent').value,
        new_username: $('#credUser').value.trim(),
        new_password: $('#credPass').value})});
    $('#credCurrent').value = ''; $('#credPass').value = '';
    showResult('#credResult', true,
      '已保存，当前用户名 ' + (r.username || '') + '。');
    if(new URLSearchParams(location.search).get('must_change') === '1'){
      setTimeout(() => location.replace(
        '/admin/chats'), 500);
    }
  }catch(e){ showResult('#credResult', false, e.message); }
});
"""


def register_admin_shell(app, ctx):
    """把骨架路由挂到 sender 的 FastAPI app 上。

    ctx 是 admin.py register_admin 传入的数据函数 dict:
      check_session(authorization)  现有 session 鉴权（失败抛 401）
      get_workers() -> {wid: cfg}
      admin_worker(wid, cfg, tests, session_present) -> 技师视图
        （现有 _admin_worker，状态/代理测试/打码都在里面）
      accounts_view() -> 账号列表（带 role/worker_id）
      load_proxy_tests() -> {wid: proxy_test}
      list_session_presence() -> {wid: {present, enabled}}
      list_all_accounts() -> 全部账号（成员详情找账号标签）
    """
    check_session = ctx["check_session"]
    get_workers = ctx["get_workers"]
    admin_worker = ctx["admin_worker"]
    accounts_view = ctx["accounts_view"]
    load_proxy_tests = ctx["load_proxy_tests"]
    list_session_presence = ctx["list_session_presence"]
    list_all_accounts = ctx.get("list_all_accounts") or (lambda: [])
    leader_view = ctx.get("leader_view")

    # ---------- 页面（壳无数据，鉴权在前端 session + API） ----------
    @app.get("/admin/overview", include_in_schema=False)
    def shell_overview_page():
        # 总览已删: 旧址回聊天。
        return RedirectResponse(url="/admin/chats", status_code=302)

    @app.get("/admin/members", include_in_schema=False)
    def shell_members_page():
        # 技师页卡片墙（owner 2026-12-16 要求换回卡片）；
        # members_page 缺失时回退旧列表页，不拖垮后台。
        from members_page import MEMBERS_BODY, MEMBERS_JS
        body, script = MEMBERS_BODY, MEMBERS_JS
        return HTMLResponse(render_shell(
            "members", "技师", body, script), headers=PAGE_HEADERS)

    @app.get("/admin/settings", include_in_schema=False)
    def shell_settings_page():
        body = _SETTINGS_BODY
        # 五件套设置页区块已撤（owner 2026-12-16）：卡片/私聊
        # 灵魂/文件直接弹窗，后端 five-files 接口保留给弹窗用。
        return HTMLResponse(render_shell(
            "settings", "设置", body, _SETTINGS_JS),
            headers=PAGE_HEADERS)

    # ---------- API（/admin/api/ 前缀，只新增子路径） ----------
    @app.get("/admin/api/members/{wid}")
    def shell_member_api(wid: str,
                         authorization: str | None = Header(default=None)):
        """成员详情聚合: 基本信息/状态/代理测试复用 _admin_worker；
        额度走约定快照接口。"""
        check_session(authorization)
        if wid == "leader" and leader_view is not None:
            # 领队详情与技师同规格 (owner 2026-12-16 21:36):
            # 同一详情页/聚合形状, 字段换领队语义。
            ld = leader_view()
            acc = ld.get("account")
            worker = {
                "id": "leader", "member_id": "leader",
                "role": "leader",
                "dispatch_enabled": False,
                "label": ld.get("label") or "领队",
                "status": ("待命" if ld.get("session_present")
                           else "离线"),
                "in_flight": ld.get("in_flight", 0),
                "account_label": acc["label"] if acc else "未关联",
                "account_source": acc.get("source", "") if acc else "",
                "session_present": bool(ld.get("session_present")),
                "send_key_masked": ld.get("send_key_masked"),
                "proxy": ld.get("proxy"),
                "proxy_test": ld.get("proxy_test"),
                "notes": ld.get("notes") or "",
            }
            return {"ok": True, "worker": worker, "account": acc,
                    "quota": {"status": "placeholder",
                              "endpoint": QUOTA_SNAPSHOTS_ENDPOINT}}
        cfg = get_workers().get(wid)
        if cfg is None:
            acc0 = next((a for a in accounts_view()
                         if str(a.get("member_id") or "") == str(wid)), None)
            if acc0 is not None:
                cfg = {"label": acc0.get("label") or wid,
                       "account_id": acc0.get("id"), "role": "member",
                       "dispatch_enabled": True}
        if cfg is None:
            raise HTTPException(status_code=404, detail="member not found")
        tests = load_proxy_tests()
        presence = list_session_presence()
        p = presence.get(wid, {}) if isinstance(presence, dict) else {}
        worker = admin_worker(wid, cfg, tests,
                              session_present=bool(p.get("present")))
        worker["session_enabled"] = bool(p.get("enabled"))
        acc = next((a for a in list_all_accounts()
                    if a.get("id") == (cfg.get("account_id") or "")), None)
        if acc is None:
            acc = next((a for a in list_all_accounts()
                        if a.get("label") == cfg.get("label")), None)
        worker["account_label"] = acc["label"] if acc else cfg.get("label")
        worker["account_source"] = acc.get("source", "") if acc else ""
        return {"ok": True, "worker": worker,
                "account": ({"id": acc.get("id"), "label": acc.get("label"),
                             "source": acc.get("source"),
                             "enabled": bool(acc.get("enabled", True))}
                            if acc else None),
                "quota": {"status": "placeholder",
                          "endpoint": QUOTA_SNAPSHOTS_ENDPOINT}}


    # ---------- 全局代理设置 (owner 2026-12-16) ----------
    @app.get("/admin/api/global-proxy")
    def shell_global_proxy_get(
            authorization: str | None = Header(default=None)):
        check_session(authorization)
        import global_proxy as gp
        return {"ok": True, **gp.public_view()}

    def _gp_raw(body):
        body = body or {}
        if body.get("clear"):
            return None
        server = str(body.get("server") or "").strip()
        if not server:
            raise HTTPException(status_code=400, detail="代理地址不能为空")
        password = body.get("password") or ""
        if password == "":
            cur = __import__("global_proxy").load_global_proxy()
            if cur and cur.get("server") == server:
                password = cur.get("password") or ""
        return {"server": server,
                "username": str(body.get("username") or "").strip(),
                "password": password}

    @app.post("/admin/api/global-proxy/test")
    def shell_global_proxy_test(body: dict | None = None,
            authorization: str | None = Header(default=None)):
        check_session(authorization)
        import global_proxy as gp
        try:
            return {"ok": True, **gp.test_proxy(_gp_raw(body))}
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001 不回显凭据
            raise HTTPException(status_code=400,
                                detail="代理格式不正确") from e

    @app.post("/admin/api/global-proxy")
    def shell_global_proxy_post(body: dict | None = None,
            authorization: str | None = Header(default=None)):
        check_session(authorization)
        import global_proxy as gp
        try:
            gp.save_global_proxy(_gp_raw(body))
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=400,
                                detail="代理格式不正确") from e
        return {"ok": True, **gp.public_view()}


# 供协调者/测试对表: 本模块新增的全部路径（方法 + 路径）。
__all__ = ["SHELL_ROUTES", "QUOTA_SNAPSHOTS_ENDPOINT",
           "register_admin_shell", "render_shell"]
