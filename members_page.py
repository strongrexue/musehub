#!/usr/bin/env python3
"""成员卡片页（owner 2026-12-16 要求换回卡片）。

只管呈现：数据走统一成员 API（/admin/api/workers 返回技师+
统一成员、/admin/api/accounts、/admin/api/leader、
/admin/api/quota/snapshots），通用动作按 member_id 走现有接口
（编辑/test/test-proxy/重新登录/详情/灵魂/能力；技师另有
删除账号，成员另有 set-leader/
删账号，领队 test），不改派单/协议/额度逻辑。
全部成员同卡同规格全功能、对话直传。
页面壳无数据，鉴权仍是 session + 带 Bearer 的 API。
"""

MEMBERS_CSS = """
.mtools{display:flex;gap:8px;flex-wrap:nowrap;overflow-x:auto;-webkit-overflow-scrolling:touch;scrollbar-width:none;align-items:center;margin:4px 0 10px}
.mtools input[type=search]{flex:1 1 160px;min-width:110px;width:auto;margin:0;height:44px}
.mtools select{flex:0 0 auto;width:auto;margin:0;height:44px}
.mtools::-webkit-scrollbar,.mhead-row::-webkit-scrollbar{display:none}
.mhead-row{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:nowrap;overflow-x:auto;scrollbar-width:none;margin:4px 0 10px}
.mhead-row h2{margin:0;flex:0 0 auto}
.mback{display:none;flex:0 0 auto;width:38px;height:38px;min-height:38px;border:1px solid var(--border);border-radius:50%;background:var(--card);color:var(--text);text-decoration:none;place-items:center;font-size:24px;line-height:1}


.mhead-btns{display:flex;gap:8px;flex-wrap:nowrap;flex:0 0 auto}
.mcount{flex:0 0 auto;color:var(--muted);font-size:13px;line-height:44px;white-space:nowrap}
.mgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(300px,100%),1fr));
gap:10px;align-items:stretch}

.mcard{background:var(--card);border:1px solid var(--border);
border-radius:14px;padding:12px;display:flex;flex-direction:column;gap:7px;height:100%;box-sizing:border-box}
.mcard.leader{border-color:var(--accent);border-width:2px}
.mcard.account-only{border-style:dashed}
.mhead{display:flex;gap:9px;align-items:center;min-height:38px}
.mhead>div{min-width:0}
.mname{font-weight:700;font-size:15px;line-height:1.4;overflow-wrap:anywhere}
.badge{display:inline-block;border-radius:999px;padding:1px 9px;
font-size:12px;border:1px solid var(--border);vertical-align:2px}
.badge.working{color:var(--orange);border-color:var(--orange)}
.badge.ready{color:var(--green);border-color:var(--green)}
.badge.offline{color:var(--red);border-color:var(--red)}
.badge.account-b{color:var(--accent);border-color:var(--accent)}
.badge.leader-b{color:#fff;background:var(--accent);border-color:var(--accent)}
.badge.gray{color:var(--muted)}
/* owner 2026-12-16: 在途任务/专属代理两行间距收匀——meta 行按内容
   高度(最小一行), 单行不再预留第二行空档; 换行最多两行截断。
   卡高统一靠网格拉伸 + 按钮区 margin-top:auto 吸底。 */
.mmeta{color:var(--muted);font-size:12.5px;line-height:1.5;min-height:19px;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;word-break:break-all}
.mquota{font-size:13px;display:flex;flex-direction:column;gap:5px}
/* 去套餐名后不留空档: 空结果行不占位, 按钮区上贴额度条 */
.mcard .result:empty{display:none}
/* 结果行与卡内 gap 叠加会成 17px, 收匀到与各行一致的 7px */
.mcard .result{margin-top:0}
.mcard .mentrow{border-top:1px solid var(--border);padding-top:10px;margin-top:0}
.mqrow{display:grid;grid-template-columns:14px minmax(0,1fr) 34px 66px;align-items:center;gap:5px}
.mqlabel{flex:0 0 auto;width:14px;font-size:11px;color:var(--muted);
text-align:center}
.mbar{flex:1 1 auto;min-width:0;height:8px;border-radius:99px;
background:var(--bg);border:1px solid var(--border);overflow:hidden}
.mbar i{display:block;height:100%;background:var(--green);
border-radius:99px}
.mbar i.warn{background:var(--orange)}.mbar i.crit{background:#d9480f}
.mbar i.full{background:var(--red)}
.mqtext{font-size:11px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mqpct{font-size:11px;color:var(--muted);white-space:nowrap;text-align:right;font-variant-numeric:tabular-nums}
.mqsuffix{font-size:11px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.macts{display:flex;flex-wrap:wrap;gap:7px;margin-top:auto}
.macts button,.macts a.btn{min-height:44px;padding:9px 12px;
border:1px solid var(--border);border-radius:10px;background:var(--card);
color:var(--text);cursor:pointer;font-size:13.5px;text-decoration:none;
display:inline-flex;align-items:center;touch-action:manipulation}
.macts button.primary{background:var(--accent);border-color:var(--accent);
color:#fff}
.macts button.warn{color:var(--orange);border-color:var(--orange)}
.macts button.danger{color:var(--red);border-color:var(--red)}
.macts button[disabled]{opacity:.55;cursor:default}
/* 弹窗层级必须高于底部胶囊导航(z60), 否则取消按钮被遮点不到
   (owner 2026-12-16 真机); 底部留白含安全区, 按钮行吸底 */
.moverlay{position:fixed;inset:0;background:rgba(0,0,0,.45);display:none;
align-items:flex-end;justify-content:center;z-index:200}
.moverlay.open{display:flex}
.mpop{background:var(--card);color:var(--text);width:min(520px,100%);
max-height:92dvh;overflow:auto;border-radius:16px 16px 0 0;
padding:15px 15px calc(18px + env(safe-area-inset-bottom))}
.mpop .macts{position:sticky;bottom:0;background:var(--card);
padding:10px 0 calc(4px + env(safe-area-inset-bottom));margin-top:14px}
@media (min-width:761px){.moverlay{align-items:center}
.mpop{border-radius:16px}}
.mpop h3{margin:0 0 10px;font-size:15px}
.mpop label{font-size:13px;color:var(--muted);margin:0 0 12px}
.mpop input,.mpop select{font-size:16px;height:44px;min-height:44px;width:100%;margin:0}
.avedit{display:flex;gap:12px;align-items:flex-start;margin:10px 0}
.avswatches{display:flex;flex-wrap:wrap;gap:7px;margin:6px 0}
.avsw{width:34px;height:34px;min-height:34px;border-radius:10px;border:2px solid transparent;padding:0;cursor:pointer}
.avsw.sel{border-color:var(--text);box-shadow:0 0 0 2px var(--card),0 0 0 4px var(--text)}
.avcolors{display:flex;gap:8px;align-items:center}
.avcolors input[type=color]{width:52px;height:44px;padding:2px}
.avedit .avprev{flex:0 0 auto}
.mdetail{width:100%;border-collapse:collapse;font-size:13.5px}
.mdetail th{text-align:left;color:var(--muted);font-weight:500;
padding:7px 10px 7px 0;width:96px;vertical-align:top;white-space:nowrap}
.mdetail td{padding:7px 0;word-break:break-all}
.mdetail tr+tr th,.mdetail tr+tr td{border-top:1px solid var(--border)}
.qcenter{border:1px solid var(--border);border-radius:14px;padding:14px;background:var(--card);margin-bottom:10px}
.qcenter .qhead{display:flex;justify-content:space-between;gap:10px;align-items:flex-start}
.qcenter .qname{font-weight:700;font-size:15px}.qcenter .qsub{font-size:11px;color:var(--muted);margin-top:2px}
.qcenter .qbig{display:flex;justify-content:space-between;align-items:flex-end;gap:12px;margin-top:14px}
.qcenter .qused{font-size:32px;font-weight:700;line-height:1;font-variant-numeric:tabular-nums}
.qcenter .qremain{text-align:right;color:var(--green);font-weight:700}
.qcenter .qbar{height:10px;border-radius:99px;background:var(--bg);border:1px solid var(--border);overflow:hidden;margin-top:10px}
.qcenter .qbar i{display:block;height:100%;background:var(--green);border-radius:99px}
.qcenter .qbar i.warn{background:var(--orange)}.qcenter .qbar i.crit{background:#d9480f}.qcenter .qbar i.full{background:var(--red)}
.qgrid{display:grid;grid-template-columns:1fr 1fr;gap:9px;margin:10px 0}
.qcell{border:1px solid var(--border);border-radius:12px;padding:11px;background:var(--card);min-width:0}
.qcell .k{font-size:11px;color:var(--muted)}.qcell .v{font-size:15px;font-weight:700;margin-top:5px;overflow-wrap:anywhere}
.qcell .d{font-size:11px;color:var(--muted);margin-top:3px;overflow-wrap:anywhere}
.qextra{border:1px solid var(--border);border-radius:12px;padding:12px;background:var(--card)}

.madd{flex:0 0 auto;white-space:nowrap;background:#111;color:#fff;border:0;border-radius:999px;min-height:44px;padding:10px 18px;font-size:14px;font-weight:600;cursor:pointer;touch-action:manipulation}
.mmotion{flex:0 0 auto;background:var(--card);color:var(--text);border:1px solid var(--border);border-radius:999px;min-height:44px;padding:10px 14px;font-size:14px;font-weight:600;cursor:pointer;touch-action:manipulation;white-space:nowrap}
.mmotion[aria-pressed="true"]{border-color:var(--green);color:var(--green)}
.mtheme{flex:0 0 auto;width:44px;min-width:44px;height:44px;min-height:44px;padding:0;border:1px solid var(--border);border-radius:50%;background:var(--card);color:var(--text);font-size:20px;line-height:1;cursor:pointer;touch-action:manipulation}
"""

MEMBERS_BODY = """
<style>""" + MEMBERS_CSS + """</style>
<div class="mhead-row">
<a class="mback" href="/admin/chats" aria-label="返回聊天" title="返回聊天">‹</a>
<h2>成员</h2>
<div class="mhead-btns">
<button type="button" class="mmotion" id="avatarMotionBtn"
aria-pressed="true" title="点击开启/关闭头像动效">头像动效 开</button>
<button type="button" class="mh-theme-btn mtheme" data-theme-icon="1"
title="主题：系统（点击切换 跟随系统/浅色/深色）"
aria-label="主题：系统（点击切换 跟随系统/浅色/深色）">◐</button>
<button type="button" class="madd" id="mAddBtn">+ 添加成员</button>
</div>
</div>
<div id="mLoginBanner" class="result ok" style="display:none;margin:4px 0 10px"></div>
<div class="mtools">
<input type="search" id="mSearch" placeholder="搜成员名 / 账号 / 职责 / 代理"
autocomplete="off">
<select id="mFilter">
<option value="">全部状态</option><option>工作中</option>
<option>待命</option><option>离线</option>
</select>
<span class="mcount" id="mCount"></span>
</div>
<div id="members" class="mgrid"><p class="sub">加载中…</p></div>
<p class="sub" style="margin:14px 0 calc(8px + env(safe-area-inset-bottom))">添加成员走云端登录：点右上「+ 添加成员」填备注名、身份、岗位/职责、独立代理后打开登录窗。成员统一全功能、对话直传；领队单独保留。存量成员登录失效或换专属代理时，点卡片上的「重新登录」复用原 profile 重登（正常不用点）。</p>
<div class="moverlay" id="mOverlay"><div class="mpop" id="mPop"></div></div>
"""

try:
    from soul_modal import render_soul_modal as _render_soul_modal
    MEMBERS_BODY += _render_soul_modal()
    from ability_modal import render_ability_modal as _render_ability
    MEMBERS_BODY += _render_ability()
except Exception:  # noqa: BLE001 - 弹窗模块缺失不拖垮技师页
    pass

MEMBERS_JS = r"""
/* 云端登录成功自动跳回本页时带 ?login=done&label=, 明示结果
   后清掉参数, 刷新不再重复提示。 */
(function(){
  const p = new URLSearchParams(location.search);
  if(p.get('login') !== 'done') return;
  const el = document.getElementById('mLoginBanner');
  if(el){
    el.textContent = '✓ ' + (p.get('label') || '账号') +
      ' 登录成功，已保存。';
    el.style.display = '';
  }
  history.replaceState(null, '', location.pathname);
})();
let MDATA = {workers:[], accounts:[], leader:null, quota:null};
/* 卡片结果(测代理/测试等)存状态再渲染: loadMembers/renderMembers
   重建卡片 DOM 时结果不被冲掉, 不再一闪而过。 */
const MRES = {};
function resHtml(id){
  const r = MRES[id];
  return '<div class="result' + (r ? ' ' + (r.ok ? 'ok' : 'bad') : '') +
    '" id="' + esc(id) + '">' + (r ? esc(r.text) : '') + '</div>';
}
const STATUS_ORDER = {'工作中':0,'待命':1,'离线':2};
const BADGE = {'工作中':'working','待命':'ready','离线':'offline'};
/* 统一成员同卡同规格。通用动作按 member_id, 设领队/
   删账号按 account_id。 */
function memberIdOf(w){
  return String((w && (w.member_id ?? w.id)) ?? '');
}
function accountIdOf(w){
  if(w && w.account_id != null && w.account_id !== '')
    return String(w.account_id);
  const mid = memberIdOf(w);
  const a = (MDATA.accounts || []).find(x =>
    String(x.member_id ?? '') === mid ||
    String(x.worker_id ?? '') === mid);
  return a ? String(a.id) : '';
}
function quotaSnapOf(w){
  const snaps = (MDATA.quota && MDATA.quota.snapshots) || {};
  return snaps[memberIdOf(w)] || snaps[w.id] ||
    (w.account_id != null ? snaps[w.account_id] : null) || null;
}
/* 非数字 id(mhub-...)头像 fallback 用名字首字, 不显示 raw id */
function ensureAvatarFallbackText(wid, label){
  try{
    const id = String(wid ?? '');
    if(!id || id === 'leader' || /^\d+$/.test(id)) return;
    if(typeof CUSTOM_AVATARS === 'undefined' || !CUSTOM_AVATARS)
      return;
    const cur = CUSTOM_AVATARS[id] || {};
    if(cur.text) return;
    const lbl = String(label || '').trim();
    if(/\d/.test(lbl)) return;
    CUSTOM_AVATARS[id] = Object.assign({}, cur,
      {text: lbl ? Array.from(lbl)[0] : '号'});
  }catch(e){ /* 头像 fallback 失败不拖垮成员页 */ }
}
/* workers 已含全部成员; accounts 里未被覆盖的成员再
   补进来(后端未统一/过渡期也不丢卡, 已覆盖的不重复)。 */
function unifiedMembers(workers, accounts, leader){
  const list = (workers || []).slice();
  const seen = new Set();
  const mark = v => { if(v != null && v !== '') seen.add(String(v)); };
  list.forEach(w => { mark(memberIdOf(w)); mark(w.id);
    mark(w.account_id); });
  const leaderAccId = leader && leader.account
    ? String(leader.account.id) : '';
  (accounts || []).forEach(a => {
    const role = a.role || 'member';
    if(role === 'leader' || String(a.id) === leaderAccId) return;
    const keys = [a.member_id, a.worker_id, a.id]
      .filter(v => v != null && v !== '').map(String);
    if(keys.some(k => seen.has(k))) return;
    const label = a.label || '成员';
    list.push({id: a.member_id ?? a.id,
      member_id: a.member_id ?? a.id, account_id: a.id,
      label: label, account_label: label,
      account_source: a.source, role: 'member',
      dispatch_enabled: true,
      status: a.status ||
        (a.session_present === false ? '离线' : '待命'),
      session_present: a.session_present, proxy: a.proxy,
      proxy_test: a.proxy_test, position: a.position,
      responsibilities: a.responsibilities,
      personality: a.personality, notes: a.notes,
      capabilities: a.capabilities, in_flight: 0});
    keys.forEach(k => seen.add(k));
  });
  return list;
}
function mqBarRow(label, pct, pctText, suffix){
  const cls = pct === null ? '' : (pct >= 99 ? 'full'
    : (pct >= 95 ? 'crit' : (pct >= 80 ? 'warn' : '')));
  const fill = pct === null ? ''
    : '<i class="' + cls + '" style="width:' +
      Math.min(100, Math.max(0, pct)) + '%"></i>';
  return '<div class="mqrow"><span class="mqlabel">' + label +
    '</span><div class="mbar">' + fill + '</div>' +
    '<span class="mqpct">' + esc(pctText) + '</span>' +
    '<span class="mqsuffix">' + esc(suffix || '') + '</span></div>';
}
function quotaHtml(snap, wid){
  // owner 2026-12-16：额度双条「周/永」，与私聊页同规格
  const pct = snap ? quotaPct(snap) : null;
  const extraPct = snap && typeof snap.extra_pct === 'number'
    ? snap.extra_pct : null;
  const reset = snap && (snap.reset_date || snap.reset_at ||
    snap.weekly_reset_at);
  const weekPct = pct === null ? '—' : pct + '%';
  const weekSuffix = pct === null ? '暂无快照'
    : (reset ? '重置 ' + fmtResetLocalTime(reset) : '');
  const extraPctText = extraPct !== null ? extraPct + '%' : '—';
  const extraSuffix = snap && snap.extra_left
    ? fmtExtraLeft(snap.extra_left, snap.extra_left_yi)
    : (extraPct !== null ? '' : '暂无');
  const notes = [];
  if(snap && snap.stale) notes.push('数据已过期');
  if(snap && snap.ok === false) notes.push('本次抓取失败');
  return '<div class="mquota"' +
    (wid ? ' data-quota-sync="' + esc(wid) +
      '" title="长按额度条同步最新额度"' +
      ' style="user-select:none;-webkit-user-select:none;' +
      '-webkit-touch-callout:none"' : '') +
    '>' +
    mqBarRow('周', pct, weekPct, weekSuffix) +
    mqBarRow('永', extraPct, extraPctText, extraSuffix) +
    (notes.length
      ? '<div class="mqtext">' + esc(notes.join(' · ')) + '</div>'
      : '') + '</div>';
}
function proxyLine(w){
  const p = w.proxy;
  if(!p || !p.server) return '直连（未配代理）';
  let s = '专属代理 ' + esc(p.server);
  if(w.proxy_test && w.proxy_test.ok)
    s += ' · 出口 ' + esc(w.proxy_test.exit_ip || '—') +
      (w.proxy_test.latency_ms != null ?
        ' · ' + w.proxy_test.latency_ms + 'ms' : '');
  else if(w.proxy_test) s += ' · 代理测试未通过';
  else s += ' · 未测试';
  return s;
}
function entryRow(wid){
  // owner 2026-12-16 收窄：卡片只补「能力与模型」「灵魂/文件」两入口
  return '<div class="macts mentrow">' +
    '<button type="button" style="flex:1" data-act="ability" data-wid="' +
    esc(wid) + '">能力与模型</button>' +
    '<button type="button" style="flex:1" data-act="soul" data-wid="' +
    esc(wid) + '">灵魂/文件</button></div>';
}
const MEMBER_AVATAR_VIDEO = {};
const MEMBER_AVATAR_LOADING = new Set();
function memberScene(w){
  if(w.status === '工作中' || (w.in_flight || 0) > 0) return 'working';
  return 'idle';
}
function memberAvatarHtml(wid, label, scene){
  ensureAvatarFallbackText(wid, label);
  const url = (MEMBER_AVATAR_VIDEO[wid] || {})[scene] ||
    (MEMBER_AVATAR_VIDEO[wid] || {}).idle;
  return motionAvatarHtml(wid, label, 42, url, scene);
}
function ensureMemberAvatarVideos(){
  if(typeof avatarMotionEnabled === 'function' &&
     !avatarMotionEnabled()) return;
  const targets = MDATA.workers.map(w =>
    [memberIdOf(w), memberScene(w)]);
  if(MDATA.leader) targets.unshift(['leader',
    (MDATA.leader.in_flight || 0) > 0 ? 'working' : 'idle']);
  preloadAvatarVideos(targets.map(t => t[0]));
  targets.forEach(([wid, scene]) => {
    const cache = MEMBER_AVATAR_VIDEO[wid] ||
      (MEMBER_AVATAR_VIDEO[wid] = {});
    const ready = cachedAvatarVideo(wid, scene);
    if(ready){ cache[scene] = ready; return; }
    const key = wid + ':' + scene;
    if(MEMBER_AVATAR_LOADING.has(key)) return;
    MEMBER_AVATAR_LOADING.add(key);
    loadAvatarMedia(wid, 'video', scene).then(url => {
      if(url){ cache[scene] = url; renderMembers(); }
    }).finally(() => MEMBER_AVATAR_LOADING.delete(key));
  });
}
document.addEventListener('mh-avatar-ready', () => {
  if(MDATA.workers && MDATA.workers.length) renderMembers();
});
/* 头像动效开关 (owner 2026-12-17): 从设置页移到技师页,
   只一个按钮, 点击开启/关闭, 全局实时生效。 */
function syncAvatarMotionBtn(){
  const b = $('#avatarMotionBtn'); if(!b) return;
  const on = avatarMotionEnabled();
  b.textContent = '头像动效 ' + (on ? '开' : '关');
  b.setAttribute('aria-pressed', on ? 'true' : 'false');
}
document.addEventListener('click', e => {
  if(!e.target.closest('#avatarMotionBtn')) return;
  const on = !avatarMotionEnabled();
  setAvatarMotion(on); syncAvatarMotionBtn();
  if(MDATA.workers && MDATA.workers.length) renderMembers();
  if(on) ensureMemberAvatarVideos();
});
document.addEventListener('mh-avatar-motion', syncAvatarMotionBtn);
window.addEventListener('storage', e => {
  if(e.key === 'muse-avatar-motion' ||
     e.key === 'musehub-avatar-motion'){
    syncAvatarMotionBtn();
    if(MDATA.workers && MDATA.workers.length) renderMembers();
  }
});
syncAvatarMotionBtn();
function memberCard(w){
  const mid = memberIdOf(w);
  const aid = accountIdOf(w) || mid;
  const label = w.label || w.account_label || '成员';
  const snap = quotaSnapOf(w);
  const sess = w.session_present === false ?
    '<span class="badge offline">会话缺失</span>' :
    '<span class="badge ready">已登录</span>';
  const dispatchMeta = '成员 · 全功能 · 对话直传';
  const tailActs =
    '<button type="button" data-act="mk-leader" data-wid="' +
    esc(mid) + '" data-aid="' + esc(aid) + '">设为领队</button>' +
    '<button type="button" class="danger" data-act="del-acc"' +
    ' data-wid="' + esc(mid) + '" data-aid="' + esc(aid) +
    '">删除账号</button>';
  return '<article class="mcard' +
    '' +
    '"><div class="mhead">' +
    memberAvatarHtml(mid, label, memberScene(w)) +
    '<div><div class="mname">' + esc(label) + ' ' +
    
    '<span class="badge ' + (BADGE[w.status] || 'gray') + '">' +
    esc(w.status || '待命') + '</span> ' + sess + '</div>' +
    '<div class="mmeta">账号 ' + esc(w.account_label || label) +
    (w.account_source ? ' · 来源 ' + esc(w.account_source) : '') +
    '</div></div></div>' +
    '<div class="mmeta">' + dispatchMeta + '</div>' +
    '<div class="mmeta">' + proxyLine(w) + '</div>' +
    quotaHtml(snap, mid) +
    resHtml('res-' + mid) +
    '<div class="macts">' +
    '<button type="button" data-act="edit" data-wid="' +
    esc(mid) + '">编辑</button>' +
    '<button type="button" data-act="test" data-wid="' +
    esc(mid) + '">测试</button>' +
    '<button type="button" data-act="test-proxy" data-wid="' +
    esc(mid) + '">测代理</button>' +
    '<button type="button"' +
    (w.session_present === false || w.status === '离线'
      ? ' class="warn"' : '') +
    ' data-act="relogin" data-wid="' + esc(mid) +
    '">重新登录</button>' +
    '<button type="button" data-act="detail" data-wid="' +
    esc(mid) + '">详情</button>' +
    tailActs +
    '</div>' + entryRow(mid) + '</article>';
}
function leaderCard(ld){
  if(!ld) return '';
  const acc = ld.account;
  const sess = !acc ? '' : (ld.session_present === false ?
    ' <span class="badge offline">会话缺失</span>' :
    ' <span class="badge ready">已登录</span>');
  return '' +
    '<article class="mcard leader"><div class="mhead">' +
    memberAvatarHtml('leader', ld.label || '领队', (ld.in_flight || 0) > 0 ? 'working' : 'idle') + '<div>' +
    '<div class="mname">' + esc(ld.label || '领队') +
    ' <span class="badge leader-b">领队</span> ' +
    '<span class="badge gray">' +
    '领队' + '</span>' + sess + '</div>' +
    '<div class="mmeta">账号 ' +
    esc(acc ? acc.label : '未关联') + '</div>' +
    '</div></div>' +
    '<div class="mmeta">领队 · 发送 Key ' +
    esc(ld.send_key_masked || '未设置') + '</div>' +
    '<div class="mmeta">' + proxyLine(ld) + '</div>' +
    quotaHtml(MDATA.quota ? MDATA.quota.snapshots['leader'] : null, 'leader') +
    resHtml('res-leader') +
    '<div class="macts">' +
    // 与技师卡同序: 编辑/测试/测代理/重新登录/详情, 领队专属动作在后
    '<button type="button" data-act="edit-leader">编辑</button>' +
    (acc ? '<button type="button" data-act="test-leader">测试</button>' : '') +
    '<button type="button" data-act="test-proxy-leader">测代理</button>' +
    (acc ? '<button type="button"' +
      (ld.session_present === false ? ' class="warn"' : '') +
      ' data-act="relogin-leader">重新登录</button>' : '') +
    '<button type="button" data-act="detail" data-wid="leader">详情</button>' +
    '<button type="button" data-act="change-leader">更换领队</button>' +
    '<button type="button" class="warn" data-act="rotate-send-key">轮换发送 Key</button>' +
    '</div>' + entryRow('leader') + '</article>';
}
function setRes(id, ok, text){
  MRES[id] = {ok: !!ok, text: String(text == null ? '' : text)};
  const el = document.getElementById(id);
  if(!el) return;
  el.textContent = text;
  el.className = 'result ' + (ok ? 'ok' : 'bad');
}
function openPop(title, bodyHtml, buttons){
  const pop = $('#mPop');
  pop.innerHTML = '<h3>' + esc(title) + '</h3>' + bodyHtml +
    '<div class="macts" id="mPopBtns"></div>';
  const bb = $('#mPopBtns');
  (buttons || []).forEach(b => {
    const btn = document.createElement('button');
    btn.type = 'button'; btn.textContent = b.text;
    if(b.kind) btn.className = b.kind;
    btn.addEventListener('click', () => b.onClick && b.onClick(btn));
    bb.appendChild(btn);
  });
  const cancel = document.createElement('button');
  cancel.type = 'button'; cancel.textContent = '取消';
  cancel.addEventListener('click', closePop);
  bb.appendChild(cancel);
  $('#mOverlay').classList.add('open');
  fitOverlay();
}
function closePop(){
  $('#mOverlay').classList.remove('open');
  $('#mOverlay').style.height = '';
}
/* 手机键盘弹出时弹窗贴合可视区, 底部按钮不被键盘遮 */
function fitOverlay(){
  const ov = $('#mOverlay');
  if(!ov.classList.contains('open')) return;
  const vv = window.visualViewport;
  ov.style.height = vv ? (vv.height + 'px') : '';
  ov.style.top = vv ? (vv.offsetTop + 'px') : '';
}
if(window.visualViewport){
  window.visualViewport.addEventListener('resize', fitOverlay);
  window.visualViewport.addEventListener('scroll', fitOverlay);
}
function openAddMember(){
  openPop('添加成员 · 云端登录',
    '<label>备注名（账号标签）<input id="addLabel" placeholder="例如 member-1" autocomplete="off"></label>' +
    '<label>成员名字<input id="addWorkerLabel" placeholder="例如 成员甲（留空用备注名）" autocomplete="off"></label>' +
    '<label>身份<select id="addRole">' +
    '<option value="member">成员账号（统一全功能）</option>' +
    '<option value="leader">领队账号</option></select></label>' +
    '<label>岗位/职责（可选）<input id="addDuty" placeholder="例如 写作、设计、开发（留空以后再分）" autocomplete="off"></label>' +
    '<label>独立代理（可选）<input id="addProxy" placeholder="留空 = 直连；填了登录/验证/派单/协议同出口" autocomplete="off"></label>' +
    '<p class="sub">点「打开云端登录窗」后在 服务器 浏览器里登录 muse.ai，登上自动保存验证。成员登录后直接进私聊/群聊/协议，额度/头像/历史/未读/五件套/能力/原生定时/记忆/作品/邮箱全功能，对话直传；设为领队即生效。登录前预检出口，不通不开窗。</p>' +
    '<div class="result" id="addResult"></div>',
    [{text:'打开云端登录窗', kind:'primary', onClick: async btn => {
      const label = $('#addLabel').value.trim();
      if(!label){ setRes('addResult', false, '先填备注名'); return; }
      const duty = [$('#addDuty').value.trim(), ''];
      btn.disabled = true; btn.textContent = '正在打开…';
      try{
        await api('/admin/api/login-session/start', {method:'POST',
          body: JSON.stringify({label: label,
            worker_label: $('#addWorkerLabel').value.trim() || label,
            role: $('#addRole').value,
            position: duty[0] || '', responsibilities: duty[1] || '',
            proxy: $('#addProxy').value.trim()})});
        location.href = '/admin/login/vnc';
      }catch(e){
        btn.disabled = false; btn.textContent = '打开云端登录窗';
        setRes('addResult', false, e.message);
      }
    }}]);
}

/* 头像编辑（owner 2026-12-16 参考设计）：预设渐变色板/自定义双色/
   显示文字/上传图片/恢复默认，领队技师同。保存走 /admin/api/avatars。 */
let AVEDIT = null;
function avatarEditorHtml(wid, label){
  ensureAvatarFallbackText(wid, label);
  const spec = avatarSpec(wid, label);
  AVEDIT = {wid: String(wid), label: label,
    gradient: spec.gradient.slice(), text: spec.text,
    image: spec.image || '', dirtyImage: false};
  const sw = AVATAR_PRESETS.map((g, i) =>
    '<button type="button" class="avsw' +
    (g[0] === spec.gradient[0] && g[1] === spec.gradient[1]
      ? ' sel' : '') + '" data-avsw="' + i +
    '" style="background:linear-gradient(135deg,' + g[0] + ',' + g[1] +
    ')" aria-label="渐变色' + (i + 1) + '"></button>').join('');
  return '<div class="avedit"><div class="avprev" id="avPrev">' +
    avatarHtml(wid, label, 64) + '</div><div style="flex:1;min-width:0">' +
    '<div class="sub">头像（参考设计：圆角方块+数字/字）</div>' +
    '<div class="avswatches">' + sw + '</div>' +
    '<div class="avcolors"><span class="sub">自定义</span>' +
    '<input type="color" id="avC1" value="' + spec.gradient[0] + '">' +
    '<input type="color" id="avC2" value="' + spec.gradient[1] + '">' +
    '<input id="avText" maxlength="2" value="' + esc(spec.text) +
    '" placeholder="字" style="width:64px;text-align:center"></div>' +
    '<label>上传图片头像<input type="file" id="avFile" ' +
    'accept="image/png,image/jpeg,image/webp"></label>' +
    '<div class="macts" style="margin-top:6px">' +
    '<button type="button" id="avReset">恢复默认头像</button>' +
    (spec.image ? '<button type="button" id="avClearImg">去掉图片</button>' : '') +
    '</div><div class="result" id="avResult"></div></div></div>';
}
function avPreview(){
  if(!AVEDIT) return;
  const prev = $('#avPrev');
  if(!prev) return;
  const fs = AVEDIT.text.length > 1 ? 23 : 28;
  prev.innerHTML = '<span class="mh-avatar" style="width:64px;height:64px;' +
    'font-size:' + fs + 'px;background:linear-gradient(135deg,' +
    AVEDIT.gradient[0] + ',' + AVEDIT.gradient[1] + ')">' +
    (AVEDIT.image ? '<img src="' + AVEDIT.image + '" alt="">'
                  : esc(AVEDIT.text)) + '</span>';
}
function bindAvatarEditor(){
  document.querySelectorAll('[data-avsw]').forEach(b =>
    b.addEventListener('click', () => {
      AVEDIT.gradient = AVATAR_PRESETS[Number(b.dataset.avsw)].slice();
      AVEDIT.image = ''; AVEDIT.dirtyImage = true;
      $('#avC1').value = AVEDIT.gradient[0];
      $('#avC2').value = AVEDIT.gradient[1];
      document.querySelectorAll('.avsw').forEach(x =>
        x.classList.toggle('sel', x === b));
      avPreview();
    }));
  ['avC1', 'avC2'].forEach((id, i) => {
    const el = document.getElementById(id);
    if(el) el.addEventListener('input', () => {
      AVEDIT.gradient[i] = el.value;
      AVEDIT.image = ''; AVEDIT.dirtyImage = true;
      document.querySelectorAll('.avsw').forEach(x =>
        x.classList.remove('sel'));
      avPreview();
    });
  });
  const tx = $('#avText');
  if(tx) tx.addEventListener('input', () => {
    AVEDIT.text = tx.value.trim(); avPreview();
  });
  const file = $('#avFile');
  if(file) file.addEventListener('change', () => {
    const f = file.files && file.files[0];
    if(!f) return;
    const img = new Image();
    img.onload = () => {
      const c = document.createElement('canvas');
      c.width = c.height = 256;
      const ctx = c.getContext('2d');
      const side = Math.min(img.width, img.height);
      ctx.drawImage(img, (img.width - side) / 2,
        (img.height - side) / 2, side, side, 0, 0, 256, 256);
      AVEDIT.image = c.toDataURL('image/jpeg', 0.88);
      AVEDIT.dirtyImage = true;
      URL.revokeObjectURL(img.src);
      avPreview();
    };
    img.onerror = () => setRes('avResult', false, '图片读不了，换一张试试');
    img.src = URL.createObjectURL(f);
  });
  const clr = $('#avClearImg');
  if(clr) clr.addEventListener('click', () => {
    AVEDIT.image = ''; AVEDIT.dirtyImage = true; avPreview();
  });
  const rst = $('#avReset');
  if(rst) rst.addEventListener('click', async () => {
    try{
      await api('/admin/api/avatars/' + encodeURIComponent(AVEDIT.wid),
        {method: 'DELETE'});
      delete CUSTOM_AVATARS[AVEDIT.wid];
      ensureAvatarFallbackText(AVEDIT.wid, AVEDIT.label);
      const spec = avatarSpec(AVEDIT.wid, AVEDIT.label);
      AVEDIT.gradient = spec.gradient.slice();
      AVEDIT.text = spec.text; AVEDIT.image = '';
      AVEDIT.dirtyImage = false;
      const tx2 = $('#avText'); if(tx2) tx2.value = spec.text;
      avPreview(); renderMembers();
      setRes('avResult', true, '已恢复默认头像');
    }catch(e){ setRes('avResult', false, '恢复失败：' + e.message); }
  });
}
async function saveAvatarEditor(){
  if(!AVEDIT) return;
  const body = {gradient: AVEDIT.gradient, text: AVEDIT.text};
  if(AVEDIT.dirtyImage) body.image = AVEDIT.image;
  const r = await api('/admin/api/avatars/' +
    encodeURIComponent(AVEDIT.wid),
    {method: 'POST', body: JSON.stringify(body)});
  CUSTOM_AVATARS[AVEDIT.wid] = r.avatar || body;
}

function openRelogin(memberId, label, proxy){
  // 存量重登 (owner 2026-12-16): 复用原 profile 不清数据,
  // 预填现有专属代理可改; 先预检 muse.ai/auth.meta.com,
  // 不通不开窗并明示; 成功验证后保存代理 (登录/验证/派单
  // 同出口) 并触发额度/头像/历史刷新。正常不用点, 登录
  // 失效或换专属代理时才用。
  const p = proxy || {};
  const proxyBody = () => {
    const server = $('#rlServer').value.trim();
    return server ? {server: server,
      username: $('#rlUser').value.trim(),
      password: $('#rlPass').value} : null;
  };
  const doPreflight = async () => {
    const r = await api('/admin/api/relogin/preflight',
      {method:'POST', body: JSON.stringify(
        {member_id: memberId, proxy: proxyBody()})});
    setRes('rlResult', !!r.ok, (r.ok ? '✓ ' : '✗ ') + r.detail);
    return r;
  };
  openPop('重新登录 · ' + label,
    '<p class="sub">复用原 profile 打开云端登录窗，不清数据' +
    '（登录窗里的「清缓存重登」才会清）。登录失效或换专属' +
    '代理时才需要，正常状态不用点。</p>' +
    '<label>专属代理地址（留空 = 直连）<input id="rlServer" value="' +
    esc(p.server || '') +
    '" placeholder="http://主机IP:20201" autocomplete="off"></label>' +
    '<label>代理用户名<input id="rlUser" value="' +
    esc(p.username || '') + '" autocomplete="off"></label>' +
    '<label>代理密码<input id="rlPass" type="password" placeholder="' +
    (p.has_password ? '留空 = 保留原密码' : '无密码可留空') + '"></label>' +
    '<p class="sub">打开前预检 muse.ai / auth.meta.com（走上面' +
    '的出口），不通不开窗。登录验证成功后保存代理，之后' +
    '登录/验证/派单同出口，并自动刷新额度/头像/历史。</p>' +
    '<div class="result" id="rlResult"></div>',
    [{text:'预检出口', onClick: async btn => {
      await actBtn(btn, '预检中…', async () => {
        try{ await doPreflight(); }
        catch(e){ setRes('rlResult', false, '✗ ' + e.message); }
      });
    }},
     {text:'打开云端登录窗', kind:'primary', onClick: async btn => {
      await actBtn(btn, '预检中…', async () => {
        try{
          const pre = await doPreflight();
          if(!pre.ok) return;
          btn.textContent = '正在打开…';
          await api('/admin/api/relogin/start', {method:'POST',
            body: JSON.stringify({member_id: memberId,
              proxy: proxyBody()})});
          location.href = '/admin/login/vnc';
        }catch(e){ setRes('rlResult', false, '✗ ' + e.message); }
      });
    }}]);
}
document.addEventListener('click', e => {
  if(e.target.closest('#mAddBtn')) openAddMember();
});
$('#mOverlay').addEventListener('click', e => {
  if(e.target.id === 'mOverlay') closePop();
});
async function actBtn(btn, busyText, fn){
  btn.disabled = true; const old = btn.textContent;
  btn.textContent = busyText;
  try{ await fn(); }
  finally{ btn.disabled = false; btn.textContent = old; }
}
function renderMembers(){
  const q = ($('#mSearch').value || '').trim().toLowerCase();
  const f = $('#mFilter').value;
  const matchQ = w => !q || [w.label, w.account_label,
    w.position, w.responsibilities, w.status,
    '成员',
    (w.proxy && w.proxy.server) || ''].join(' ').toLowerCase()
    .indexOf(q) !== -1;
  let list = MDATA.workers.slice();
  if(f) list = list.filter(w => w.status === f);
  const numKey = w => { const n = parseInt(w.id, 10);
    return isNaN(n) ? 999 : (n === 88 ? 0 : n); };
  // owner 2026-12-16 21:53: 领队固定第一位进同一网格, 技师按
  // 88/1/2/3... 固定顺序顺排 (不再按状态重排), 手机桌面一致
  list = list.filter(matchQ).sort((a,b) => numKey(a) - numKey(b));
  $('#mCount').textContent = MDATA.workers.length + ' 位成员';
  const leaderHtml = (f === '' || f === '待命') && (!q ||
      ('领队 ' + String((MDATA.leader || {}).label || '') + ' ' +
        String(((MDATA.leader || {}).account || {}).label || '')).toLowerCase()
        .indexOf(q) !== -1) ? leaderCard(MDATA.leader) : '';
  const cardsHtml = leaderHtml + list.map(memberCard).join('');
  setHtmlPreservingAvatarVideos($('#members'), cardsHtml ||
    '<p class="sub">没有符合筛选的成员。</p>');
  bindActions();
  ensureMemberAvatarVideos();
}
function bindActions(){
  document.querySelectorAll('[data-act]').forEach(btn => {
    btn.addEventListener('click', () => onAction(btn));
  });
}
async function openDetail(wid, label){
  // 详情弹窗 (owner 2026-12-16 21:40): 手机底部 sheet/桌面
  // 居中 (moverlay 规格), 不跳转详情页; 领队技师同规格。
  openPop('详情 · ' + label,
    '<div id="detailBody"><p class="sub">加载中…</p></div>', []);
  try{
    const d = await api('/admin/api/members/' +
      encodeURIComponent(wid));
    const w = d.worker || d.member || {};
    const listed = MDATA.workers.find(x =>
      memberIdOf(x) === String(wid));
    const isLeader = wid === 'leader';
    const pt = w.proxy_test || (listed && listed.proxy_test);
    const sessPresent = w.session_present !== undefined
      ? w.session_present : (listed && listed.session_present);
    const rows = [
      ['身份', isLeader ? '领队' : '成员'],
      ['状态', w.status || (listed && listed.status)],
      ['交付', isLeader ? '领队' : '对话直传'],
      ['账号', d.account ? d.account.label
        : (w.account_label ||
           (listed && listed.account_label) || '未关联')],
      ['会话', sessPresent ? '已登录' : '会话缺失'],
      ...(isLeader ? [['发送 Key', w.send_key_masked || '未设置']] : []),
      ['代理', (w.proxy && w.proxy.server) ||
        (listed && listed.proxy && listed.proxy.server) ||
        '直连（未配专属代理）'],
      ['代理测试', pt ? ((pt.ok ? '通过' : '未通过') +
        (pt.exit_ip ? ' · 出口 ' + pt.exit_ip : '') +
        (pt.latency_ms != null ? ' · ' + pt.latency_ms + 'ms' : '') +
        (!pt.ok && pt.error_detail ? ' · ' + pt.error_detail : ''))
        : '还没有与当前代理相符的测试结果'],
      ['岗位', w.position || (listed && listed.position)],
      ['职责', w.responsibilities ||
        (listed && listed.responsibilities)],
      ['性格', w.personality || (listed && listed.personality)],
      ['备注', w.notes || (listed && listed.notes)],
    ].filter(([, v]) => v !== undefined && v !== null && v !== '');
    const snap = (MDATA.quota &&
      MDATA.quota.snapshots[wid]) ||
      (listed ? quotaSnapOf(listed) : null);
    // 详情额度中心式 (owner 2026-12-17 参考额度中心):
    // 大周用量/剩余/重置 + 四格 + 额外词元精确亿数。
    const used = snap ? quotaPct(snap) : null;
    const remain = used === null ? null
      : Math.max(0, Math.round((100 - used) * 10) / 10);
    const reset = snap && (snap.reset_date || snap.reset_at ||
      snap.weekly_reset_at);
    const extraPct = snap && typeof snap.extra_pct === 'number'
      ? snap.extra_pct : null;
    const exactYi = snap && typeof snap.extra_left_yi === 'number'
      ? fmtYi(snap.extra_left_yi) : null;
    const fetched = snap && (snap.fetched_at || snap.last_ok_at);
    const level = used === null ? '未知' : used >= 90 ? '告急'
      : used >= 70 ? '偏高' : '充足';
    const barCls = used === null ? '' : used >= 99 ? 'full'
      : used >= 95 ? 'crit' : used >= 80 ? 'warn' : '';
    const qSubRole = isLeader ? ' · 领队' : ' · 成员';
    const quotaCenter = '<section class="qcenter"><div class="qhead">' +
      '<div><div class="qname">额度中心 · ' + esc(label) + '</div>' +
      '<div class="qsub">' + esc(w.status || '') + qSubRole + ' · ' +
      esc(d.account ? d.account.label : (w.account_label || '未关联')) +
      '</div></div><span class="badge ' +
      (used !== null && used >= 90 ? 'offline' : 'ready') + '">' +
      level + '</span></div>' +
      '<div class="qbig"><div><span class="qused">' +
      (used === null ? '—' : used + '%') +
      '</span> <span class="qsub">本周已用</span></div>' +
      '<div class="qremain">剩 ' +
      (remain === null ? '—' : remain + '%') +
      '<div class="qsub">' + (reset
        ? '重置 ' + esc(fmtResetLocalTime(reset)) : '重置时间未知') +
      '</div></div></div>' +
      '<div class="qbar"><i class="' + barCls + '" style="width:' +
      (used === null ? 0 : Math.min(100, Math.max(0, used))) +
      '%"></i></div></section>' +
      '<div class="qgrid">' +
      '<div class="qcell"><div class="k">额度状态</div><div class="v">' +
      level + '</div><div class="d">周额度已用 ' +
      (used === null ? '—' : used + '%') + '</div></div>' +
      '<div class="qcell"><div class="k">重置时间</div><div class="v">' +
      (reset ? esc(fmtResetLocalTime(reset)) : '—') +
      '</div><div class="d">本地时区</div></div>' +
      '<div class="qcell"><div class="k">账号状态</div><div class="v">' +
      esc(w.status || '—') + '</div><div class="d">' +
      (sessPresent ? '已登录' : '会话缺失') +
      (isLeader ? ' · 领队' : ' · 成员 · 对话直传') +
      '</div></div>' +
      '<div class="qcell"><div class="k">额外词元余额</div><div class="v">' +
      (exactYi || (snap && snap.extra_left
        ? esc(fmtExtraLeft(snap.extra_left)) : '—')) +
      '</div><div class="d">永不过期 · 精确到小数</div></div></div>' +
      '<section class="qextra"><div style="display:flex;justify-content:space-between;gap:10px">' +
      '<b>额外使用额度</b><span>' +
      (extraPct === null ? '—' : extraPct + '% 已用') + '</span></div>' +
      '<div class="qbar"><i class="' +
      (extraPct !== null && extraPct >= 80 ? 'warn' : '') +
      '" style="width:' +
      (extraPct === null ? 0 : Math.min(100, Math.max(0, extraPct))) +
      '%"></i></div><div class="qsub" style="margin-top:7px">剩余 ' +
      (exactYi || '—') + (fetched
        ? ' · 更新 ' + esc(fmtLocalTime(fetched)) : '') +
      (snap && snap.stale ? ' · 数据已过期' : '') +
      (snap && snap.ok === false ? ' · 本次抓取失败，显示上次成功值' : '') +
      '</div><div class="macts" style="position:static;padding:10px 0 0">' +
      '<button type="button" id="detailQuotaRefresh">刷新额度</button>' +
      '</div></section>';
    $('#detailBody').innerHTML = quotaCenter +
      '<h3 style="margin:14px 0 8px">成员详情</h3>' +
      '<table class="mdetail">' + rows.map(([k, v]) =>
        '<tr><th>' + esc(k) + '</th><td>' + esc(v) +
        '</td></tr>').join('') + '</table>';
    const qr = $('#detailQuotaRefresh');
    if(qr) qr.addEventListener('click', async () => {
      qr.disabled = true; qr.textContent = '刷新中…';
      await syncMemberQuota(wid, null);
      await openDetail(wid, label);
    });
  }catch(e){
    const el = $('#detailBody');
    if(el) el.innerHTML = '<p class="result bad">' +
      esc(e.message) + '</p>';
  }
}
async function onAction(btn){
  const act = btn.dataset.act, wid = btn.dataset.wid;
  let aid = btn.dataset.aid;
  const w = MDATA.workers.find(x => memberIdOf(x) === String(wid) ||
    String(x.id) === String(wid));
  if(!aid && w && w.account_id != null) aid = String(w.account_id);
  let a = MDATA.accounts.find(x => String(x.id) === String(aid));
  if(!a && w && aid)
    a = {id: aid, label: w.label, source: w.account_source};
  if(act === 'ability'){
    const lbl = wid === 'leader'
      ? ((MDATA.leader && MDATA.leader.label) || '领队')
      : (w ? w.label
         : (/^\d+$/.test(wid) ? wid : '成员'));
    if(typeof openAbility === 'function') openAbility(wid, lbl);
    return;
  }
  if(act === 'soul'){
    // owner 2026-12-16：卡片直接弹窗设置，不跳转设置页五件套。
    const lbl = wid === 'leader'
      ? ((MDATA.leader && MDATA.leader.label) || '领队')
      : (w ? w.label
         : (/^\d+$/.test(wid) ? wid : '成员'));
    if(typeof openSoulFiles === 'function') openSoulFiles(wid, lbl);
    return;
  }
  if(act === 'detail'){
    const lbl = wid === 'leader'
      ? ((MDATA.leader && MDATA.leader.label) || '领队')
      : (w ? w.label
         : (/^\d+$/.test(wid) ? wid : '成员'));
    return openDetail(wid, lbl);
  }
  if(act === 'relogin' && w)
    return openRelogin(memberIdOf(w), w.label, w.proxy);
  if(act === 'relogin-leader' && MDATA.leader)
    return openRelogin('leader',
      MDATA.leader.label || '领队', MDATA.leader.proxy);
  if(act === 'test') return actBtn(btn, '测试中…', async () => {
    setRes('res-' + wid, true, '正在验证登录状态（只读，不发消息）…');
    try{
      const r = await api('/admin/api/workers/' + encodeURIComponent(wid) + '/test',
        {method:'POST', body:'{}'});
      setRes('res-' + wid, !!r.ok, (r.ok ? '✓ ' : '✗ ') +
        (r.detail || '') + (r.ms ? '（' + r.ms + 'ms）' : ''));
    }catch(e){ setRes('res-' + wid, false, '✗ ' + e.message); }
  });
  if(act === 'test-proxy') return actBtn(btn, '测速中…', async () => {
    setRes('res-' + wid, true, '正在经该代理测连通性…');
    try{
      const r = await api('/admin/api/workers/' + encodeURIComponent(wid) + '/test-proxy',
        {method:'POST', body:'{}'});
      await loadMembers(false);
      setRes('res-' + wid, !!r.ok, r.ok ?
        '✓ 代理可用，出口 ' + (r.exit_ip || '—') + '，延迟 ' +
          r.latency_ms + 'ms' :
        '✗ 代理不可用：' + (r.error_detail || r.error || ''));
    }catch(e){ setRes('res-' + wid, false, '✗ ' + e.message); }
  });
  if(act === 'edit' && w){
    const p = w.proxy || {};
    openPop('编辑 · ' + w.label,
      '<label>名字<input id="edName" value="' + esc(w.label) + '"></label>' +
      avatarEditorHtml(memberIdOf(w), w.label) +
      '<label>岗位<input id="edPosition" value="' +
      esc(w.position || '') + '"></label>' +
      '<label>职责<input id="edResp" value="' +
      esc(w.responsibilities || '') + '"></label>' +
      '<label>代理地址（留空 = 直连）<input id="pxServer" value="' +
      esc(p.server || '') + '" placeholder="http://主机IP:20201"></label>' +
      '<label>代理用户名<input id="pxUser" value="' +
      esc(p.username || '') + '"></label>' +
      '<label>代理密码<input id="pxPass" type="password" placeholder="' +
      (p.has_password ? '留空 = 保留原密码' : '无密码可留空') + '"></label>' +
      '<p class="sub">状态由系统自动算（待命/离线），不手动改。</p>',
      [{text:'保存', kind:'primary', onClick: async b => {
        const server = $('#pxServer').value.trim();
        const body = {label: $('#edName').value.trim(),
          position: $('#edPosition').value.trim(),
          responsibilities: $('#edResp').value.trim(),
          proxy: server ? {server: server,
            username: $('#pxUser').value.trim(),
            password: $('#pxPass').value} : null};
        await actBtn(b, '保存中…', async () => {
          try{
            await saveAvatarEditor();
            await api('/admin/api/workers/' + encodeURIComponent(wid),
              {method:'POST', body: JSON.stringify(body)});
            closePop(); await loadMembers(false);
          }catch(e){ alert('保存失败：' + e.message); }
        });
      }}]);
    bindAvatarEditor();
    return;
  }
  if(act === 'edit-leader' && MDATA.leader){
    // owner 2026-12-16 21:36: 领队编辑与技师同规格独立代理配置
    const ld = MDATA.leader;
    const p = ld.proxy || {};
    openPop('编辑 · ' + (ld.label || '领队'),
      '<label>名字<input id="edLeaderName" value="' +
      esc(ld.label || '领队') + '"></label>' +
      avatarEditorHtml('leader', ld.label || '领队') +
      '<label>代理地址（留空 = 直连/全局代理）<input id="pxLeaderServer" value="' +
      esc(p.server || '') + '" placeholder="http://主机IP:20201"></label>' +
      '<label>代理用户名<input id="pxLeaderUser" value="' +
      esc(p.username || '') + '"></label>' +
      '<label>代理密码<input id="pxLeaderPass" type="password" placeholder="' +
      (p.has_password ? '留空 = 保留原密码' : '无密码可留空') + '"></label>' +
      '<p class="sub">领队只有一个；换账号走「更换领队」。独立代理保存后登录/协议/额度/派单同出口，留空走全局代理（未配全局则直连）。</p>',
      [{text:'保存', kind:'primary', onClick: async b => {
        await actBtn(b, '保存中…', async () => {
          try{
            await saveAvatarEditor();
            const server = $('#pxLeaderServer').value.trim();
            await api('/admin/api/leader', {method:'POST',
              body: JSON.stringify({
                account_id: ld.account ? ld.account.id : null,
                label: $('#edLeaderName').value.trim() ||
                  (ld.label || '领队'),
                proxy: server ? {server: server,
                  username: $('#pxLeaderUser').value.trim(),
                  password: $('#pxLeaderPass').value} : null})});
            closePop(); await loadMembers(false);
          }catch(e){ alert('保存失败：' + e.message); }
        });
      }}]);
    bindAvatarEditor();
    return;
  }
  if(act === 'mk-leader') return openPop('设为领队 · ' + ((w && w.label) || (a ? a.label : '成员')),
    '<p class="sub">领队只有一个，设了就换掉现任领队。</p>',
    [{text:'确认设为领队', kind:'primary', onClick: async b => {
      await actBtn(b, '处理中…', async () => {
        try{
          await api('/admin/api/accounts/' + encodeURIComponent(aid) +
            '/set-leader',
            {method:'POST', body:'{}'});
          closePop(); await loadMembers(false);
        }catch(e){ alert('失败：' + e.message); }
      });
    }}]);
  if(act === 'del-acc') return openPop('删除账号 · ' + ((w && w.label) || (a ? a.label : '成员')),
    '<p class="sub">删账号登录会话与 profile 目录，私聊/协议随之停止，不可恢复。</p>',
    [{text:'确认删除', kind:'danger', onClick: async b => {
      await actBtn(b, '删除中…', async () => {
        try{
          await api('/admin/api/accounts/' + encodeURIComponent(aid),
            {method:'DELETE'});
          closePop(); await loadMembers(false);
        }catch(e){ alert('删除失败：' + e.message); }
      });
    }}]);
  if(act === 'change-leader'){
    const cur = MDATA.leader && MDATA.leader.account
      ? MDATA.leader.account.id : '';
    const opts = (MDATA.accounts || []).map(a =>
      '<option value="' + esc(a.id) + '"' +
      (String(a.id) === String(cur) ? ' selected' : '') + '>' +
      esc(a.label) + (String(a.id) === String(cur) ? '（现任领队）' : '') +
      '</option>').join('');
    return openPop('更换领队',
      '<label>选已导入账号<select id="leaderSelect">' + opts +
      '</select></label>' +
      '<p class="sub">领队只有一个，换了账号会自动入协议、探额度、拉头像、预取历史。</p>' +
      '<div class="result" id="leaderChangeResult"></div>',
      [{text:'设为领队', kind:'primary', onClick: async b => {
        const sel = $('#leaderSelect');
        if(!sel || !sel.value){
          setRes('leaderChangeResult', false, '先选账号'); return;
        }
        if(String(sel.value) === String(cur)){
          setRes('leaderChangeResult', false, '已是现任领队'); return;
        }
        await actBtn(b, '处理中…', async () => {
          try{
            await api('/admin/api/leader', {method:'POST',
              body: JSON.stringify({account_id: sel.value})});
            closePop(); await loadMembers(false);
            setRes('res-leader', true, '✓ 已更换领队');
          }catch(e){
            setRes('leaderChangeResult', false, '失败：' + e.message);
          }
        });
      }}]);
  }
  if(act === 'rotate-send-key') return openPop('轮换发送 Key',
    '<p class="sub">轮换后旧发送 Key 立即失效，领队需读 服务器 新 Key。' +
    '页面不显示明文。</p>',
    [{text:'确认轮换', kind:'warn', onClick: async b => {
      await actBtn(b, '轮换中…', async () => {
        try{
          const r = await api('/admin/api/rotate-send-key',
            {method:'POST', body:'{}'});
          closePop(); await loadMembers(false);
          setRes('res-leader', true,
            '✓ 发送 Key 已轮换' + (r.detail ? '：' + r.detail : ''));
        }catch(e){ alert('轮换失败：' + e.message); }
      });
    }}]);
  if(act === 'test-proxy-leader') return actBtn(btn, '测速中…', async () => {
    setRes('res-leader', true, '正在经领队出口测连通性…');
    try{
      const r = await api('/admin/api/leader/test-proxy',
        {method:'POST', body:'{}'});
      await loadMembers(false);
      setRes('res-leader', !!r.ok, r.ok ?
        '✓ 代理可用，出口 ' + (r.exit_ip || '—') + '，延迟 ' +
          r.latency_ms + 'ms' :
        '✗ 代理不可用：' + (r.error_detail || r.error || ''));
    }catch(e){ setRes('res-leader', false, '✗ ' + e.message); }
  });
  if(act === 'test-leader') return actBtn(btn, '测试中…', async () => {
    try{
      const r = await api('/admin/api/leader/test',
        {method:'POST', body:'{}'});
      setRes('res-leader', !!r.ok, (r.ok ? '✓ ' : '✗ ') +
        (r.detail || '') + (r.ms ? '（' + r.ms + 'ms）' : ''));
    }catch(e){ setRes('res-leader', false, '✗ ' + e.message); }
  });
}
async function loadMembers(first){
  try{
    const [wk, acc, ld, q] = await Promise.all([
      api('/admin/api/workers'), api('/admin/api/accounts'),
      api('/admin/api/leader').catch(() => null), fetchQuota(),
      fetchAvatars()]);
    MDATA.accounts = acc.accounts || [];
    MDATA.leader = ld ? ld.leader : null;
    MDATA.workers = unifiedMembers(wk.workers || [],
      MDATA.accounts, MDATA.leader);
    MDATA.quota = q;
    renderMembers();
  }catch(e){
    if(first) $('#members').innerHTML =
      '<p class="result bad">' + esc(e.message) + '</p>';
  }
}
$('#mSearch').addEventListener('input', renderMembers);
$('#mFilter').addEventListener('change', renderMembers);
loadMembers(true);

const MQ_SYNCING = new Set();
async function syncMemberQuota(wid, q){
  if(MQ_SYNCING.has(wid)) return;
  MQ_SYNCING.add(wid);
  if(q) q.style.opacity = '.55';
  setRes('res-' + wid, true, '已触发额度同步…');
  const before = JSON.stringify(
    (MDATA.quota && MDATA.quota.snapshots[wid]) || null);
  try{
    await api('/admin/api/quota/refresh',
      {method:'POST', body: JSON.stringify(
        {worker_id: wid, member_id: wid})});
    for(let i = 0; i < 15; i++){
      await new Promise(r => setTimeout(r, 2000));
      const d = await api('/admin/api/quota/snapshots');
      if(JSON.stringify((d.snapshots || {})[wid] || null) !== before){
        MDATA.quota = d; renderMembers();
        setRes('res-' + wid, true, '额度已同步');
        break;
      }
    }
  }catch(e){ /* 失败保持旧条，下次再长按 */
    setRes('res-' + wid, false, '额度同步失败：' + e.message);
  }
  MQ_SYNCING.delete(wid);
  document.querySelectorAll('[data-quota-sync]')
    .forEach(el => { if(el.getAttribute('data-quota-sync') ===
      String(wid)) el.style.opacity = ''; });
}
/* 额度条长按同步（owner 2026-12-16）：单击不触发，
   长按约 500ms 或桌面右键才同步，防连长按重复。 */
let MQLP_TIMER = null, MQLP_FIRED_AT = 0, MQLP_X = 0, MQLP_Y = 0;
function fireMemberQuota(q){
  const now = Date.now();
  if(now - MQLP_FIRED_AT < 800) return;
  MQLP_FIRED_AT = now;
  if(navigator.vibrate) navigator.vibrate(30);
  syncMemberQuota(q.getAttribute('data-quota-sync'), q);
}
document.addEventListener('pointerdown', ev => {
  const q = ev.target.closest('[data-quota-sync]');
  if(!q) return;
  if(ev.pointerType === 'mouse' && ev.button !== 0) return;
  MQLP_X = ev.clientX; MQLP_Y = ev.clientY;
  clearTimeout(MQLP_TIMER);
  MQLP_TIMER = setTimeout(() => fireMemberQuota(q), 500);
}, true);
['pointerup', 'pointercancel'].forEach(t =>
  document.addEventListener(t, () => clearTimeout(MQLP_TIMER), true));
document.addEventListener('pointermove', ev => {
  if(Math.abs(ev.clientX - MQLP_X) > 10 ||
     Math.abs(ev.clientY - MQLP_Y) > 10)
    clearTimeout(MQLP_TIMER);
}, true);
document.addEventListener('contextmenu', ev => {
  const q = ev.target.closest('[data-quota-sync]');
  if(!q) return;
  ev.preventDefault(); ev.stopPropagation();
  clearTimeout(MQLP_TIMER);
  fireMemberQuota(q);
}, true);
document.addEventListener('click', ev => {
  if(Date.now() - MQLP_FIRED_AT < 800 &&
     ev.target.closest('[data-quota-sync]')){
    ev.stopPropagation(); ev.preventDefault();
  }
}, true);
"""

__all__ = ["MEMBERS_BODY", "MEMBERS_JS", "MEMBERS_CSS"]