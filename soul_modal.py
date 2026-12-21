#!/usr/bin/env python3
"""灵魂/文件弹窗（定版）。

卡片/私聊点「灵魂/文件」直接弹窗设置，不再跳转设置页五件套卡
（设置页区块已撤，后端 /admin/api/five-files 接口保留给弹窗用）。
形态：手机底部 sheet 近全屏、桌面居中大弹窗——锚点弹窗太小，
不适合编辑长文件。参考图：标题成员、五文件 tab、编辑/预览/对比、
版本历史/重读、底部字符数 + 保存。

读写走既有协议接口：GET 原文记 base sha -> 保存先 dry_run 拿
diff 计数确认 -> confirm 保存（乐观锁/先备份/回读校验都在后端）。
领队与技师同弹窗（wid='leader' 后端 fetch_cookies 已支持）。
依赖壳的 api()/esc()；不在壳里时自带 fetch 回退。
"""

__all__ = ["SOUL_MODAL_HTML", "render_soul_modal"]

SOUL_MODAL_HTML = r"""
<style>
.soul-overlay{position:fixed;inset:0;background:rgba(0,0,0,.45);
z-index:1200;display:none;align-items:center;justify-content:center;
padding:20px;box-sizing:border-box}
.soul-overlay.show{display:flex}
.soul-sheet{background:var(--card);color:var(--text);width:100%;
max-width:880px;height:min(86dvh,900px);border-radius:16px;
border:1px solid var(--border);display:flex;flex-direction:column;
overflow:hidden;box-shadow:0 18px 50px rgba(0,0,0,.28)}
.soul-head{display:flex;align-items:flex-start;gap:10px;
padding:14px 16px 10px;border-bottom:1px solid var(--border)}
.soul-head .ic{flex:0 0 auto;width:34px;height:34px;border-radius:10px;
border:1px solid var(--border);display:flex;align-items:center;
justify-content:center;font-size:16px}
.soul-head .tt{flex:1;min-width:0}
.soul-head .tt .n{font-weight:700;font-size:15px;white-space:nowrap;
overflow:hidden;text-overflow:ellipsis}
.soul-head .tt .s{font-size:12px;color:var(--muted);white-space:nowrap;
overflow:hidden;text-overflow:ellipsis}
.soul-x{flex:0 0 auto;width:40px;height:40px;border:1px solid var(--border);
border-radius:10px;background:var(--card);color:var(--text);
font-size:17px;cursor:pointer}
.soul-tabs{display:flex;align-items:center;gap:6px;padding:10px 14px 0;
flex-wrap:nowrap;overflow-x:auto;overflow-y:hidden;scrollbar-width:none;
-webkit-overflow-scrolling:touch}
.soul-tabs::-webkit-scrollbar{display:none}
.soul-tab,.soul-mini{flex:0 0 auto;white-space:nowrap}
.soul-tab{border:1px solid transparent;background:transparent;
color:var(--muted);border-radius:9px;padding:7px 12px;font-size:13px;
cursor:pointer;min-height:36px;font-family:ui-monospace,monospace}
.soul-tab.on{background:var(--text);color:var(--card);font-weight:700}
.soul-tab .dot{color:var(--orange);font-weight:700}
.soul-tab.on .dot{color:#ffb020}
.soul-tabs .sp{flex:1}
.soul-mini{border:1px solid var(--border);background:var(--card);
color:var(--text);border-radius:999px;padding:6px 12px;font-size:12.5px;
cursor:pointer;min-height:36px}
.soul-tools{display:flex;align-items:center;gap:8px;padding:10px 14px;
border-bottom:1px solid var(--border);flex-wrap:nowrap}
.soul-seg{flex:0 0 auto}
.soul-seg{display:flex;border:1px solid var(--border);border-radius:10px;
overflow:hidden}
.soul-seg button{border:0;background:var(--card);color:var(--muted);
padding:8px 14px;font-size:13px;cursor:pointer;min-height:38px}
.soul-seg button.on{background:var(--bg);color:var(--text);font-weight:700}
.soul-state{font-size:12.5px;color:var(--muted);flex:1;min-width:0;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
overflow-wrap:anywhere}
.soul-state.bad{color:var(--red)}
.soul-state.ok{color:var(--green)}
.soul-body{flex:1;min-height:0;display:flex;flex-direction:column}
.soul-editor{flex:1;min-height:0;width:100%;box-sizing:border-box;
border:0;outline:none;resize:none;padding:14px 16px;background:var(--card);
color:var(--text);font-family:ui-monospace,SFMono-Regular,Menlo,monospace;
font-size:13.5px;line-height:1.65}
.soul-view{flex:1;min-height:0;overflow:auto;padding:14px 16px;
font-size:14px;line-height:1.7;overflow-wrap:anywhere}
.soul-view pre{white-space:pre-wrap;font-family:ui-monospace,monospace;
font-size:12.5px;line-height:1.6;margin:0}
.soul-view h1{font-size:20px}.soul-view h2{font-size:17px}
.soul-view h3{font-size:15px}
.soul-view code{font-family:ui-monospace,monospace;font-size:12.5px;
background:var(--bg);border:1px solid var(--border);border-radius:5px;
padding:0 4px}
.soul-versions{border-top:1px solid var(--border);max-height:38%;
overflow:auto;padding:10px 16px;font-size:12.5px;color:var(--muted)}
.soul-versions .vrow{display:flex;gap:8px;align-items:center;
padding:6px 0;border-bottom:1px dashed var(--border);flex-wrap:wrap}
.soul-versions .vrow span{flex:1;min-width:200px;overflow-wrap:anywhere}
.soul-foot{display:flex;align-items:center;gap:10px;
padding:10px 16px calc(10px + env(safe-area-inset-bottom));
border-top:1px solid var(--border)}
.soul-foot .cnt{flex:1;font-size:12.5px;color:var(--muted)}
.soul-save{background:var(--text);color:var(--card);border:0;
border-radius:10px;padding:11px 18px;font-size:14px;font-weight:700;
cursor:pointer;min-height:44px}
.soul-save:disabled{opacity:.45;cursor:default}

</style>
<div class="soul-overlay" id="soulOverlay" role="dialog" aria-modal="true"
aria-label="灵魂与文件">
<div class="soul-sheet">
<div class="soul-head"><div class="ic">✦</div>
<div class="tt"><div class="n" id="soulTitle">灵魂与文件</div>
<div class="s">直读直写该成员配置文件（先备份再写）</div></div>
<button type="button" class="soul-x" id="soulClose" aria-label="关闭">✕</button>
</div>
<div class="soul-tabs" id="soulTabs"></div>
<div class="soul-tools">
<div class="soul-seg" id="soulSeg">
<button type="button" data-mode="edit" class="on">✎ 编辑</button>
<button type="button" data-mode="preview">◉ 预览</button>
<button type="button" data-mode="diff">⇄ 对比</button>
</div>
<div class="soul-state" id="soulState"></div>
</div>
<div class="soul-body">
<textarea class="soul-editor" id="soulEditor" spellcheck="false"
aria-label="文件内容"></textarea>
<div class="soul-view" id="soulView" style="display:none"></div>
<div class="soul-versions" id="soulVersions" style="display:none"></div>
<div class="soul-versions" id="soulProposals" style="display:none"></div>
</div>
<div class="soul-foot"><span class="cnt" id="soulCount"></span>
<button type="button" class="soul-save" id="soulSave">保存</button>
</div>
</div></div>
<script>
(function(){
  var FILES = ['SOUL.md','IDENTITY.md','USER.md','AGENTS.md','MEMORY.md'];
  var $ = function(s){ return document.querySelector(s); };
  var escS = (typeof esc === 'function') ? esc: function(s){
    return String(s == null ? '': s).replace(/[&<>\"']/g, function(c){
      return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',
              "'":'&#39;'}[c]; }); };
  function apiS(path, opts){
    if(typeof api === 'function') return api(path, opts);
    var session = localStorage.getItem('musehub-admin-session') || '';
    return fetch(path, Object.assign({headers:{
      'Authorization':'Bearer ' + session,
      'Content-Type':'application/json'}}, opts || {}))
      .then(function(res){ return res.json().catch(function(){return {};})
        .then(function(data){
          if(!res.ok) throw new Error((data && data.detail) ||
                                      ('HTTP ' + res.status));
          return data; }); });
  }
  var wid = null, label = '', cur = 'SOUL.md', mode = 'edit';
  var cache = {};   // file -> {content, baseSha, loaded, error}
  // 页面级缓存: 重开秒显; 悬停/触摸灵魂按钮预取 ()
  var pageCache = {};  // wid -> {ts, files:{name:{content,sha256}}}
  var prefetching = {};
  var busy = false, showVersions = false, showProposals = false;

  function entry(f){
    if(!cache[f]) cache[f] = {content:'', baseSha:null,
                               loaded:false, error:''};
    return cache[f];
  }
  function dirty(f){
    var e = entry(f);
    return e.loaded && e.content !== e.original;
  }
  function anyDirty(){ return FILES.some(dirty); }
  function setState(text, cls){
    var el = $('#soulState');
    el.textContent = text || '';
    el.className = 'soul-state' + (cls ? ' ' + cls: '');
  }
  function renderTabs(){
    $('#soulTabs').innerHTML = FILES.map(function(f){
      return '<button type="button" class="soul-tab' +
        (f === cur ? ' on': '') + '" data-file="' + f + '">' + f +
        (dirty(f) ? ' <span class="dot">●</span>': '') + '</button>';
    }).join('') + '<span class="sp"></span>' +
      '<button type="button" class="soul-mini" id="soulVersionsBtn">' +
      (showVersions ? '收起版本': '版本历史') + '</button>' +
      '<button type="button" class="soul-mini" id="soulProposalsBtn">' +
      (showProposals ? '收起提案': '提案') + '</button>' +
      '<button type="button" class="soul-mini" id="soulReload">重读</button>';
    Array.prototype.forEach.call(
      document.querySelectorAll('.soul-tab'), function(btn){
        btn.addEventListener('click', function(){
          switchFile(btn.getAttribute('data-file')); }); });
    $('#soulVersionsBtn').addEventListener('click', toggleVersions);
    $('#soulReload').addEventListener('click', reload);
    $('#soulProposalsBtn').addEventListener('click', toggleProposals);
  }
  function renderCount(){
    var e = entry(cur);
    $('#soulCount').textContent = cur + ' · ' +
      (e.loaded ? e.content.length + ' 字符': '未加载') +
      (dirty(cur) ? ' · 未保存': '');
    $('#soulSave').disabled = busy || !e.loaded || !dirty(cur);
  }
  function mdPreview(text){
    // 极简 markdown 预览：先转义再套标题/粗体/行内代码/列表。
    return escS(text).split('\n').map(function(ln){
      var m;
      if(m = ln.match(/^(#{1,3})\s+(.*)$/))
        return '<h' + m[1].length + '>' + inline(m[2]) +
               '</h' + m[1].length + '>';
      if(m = ln.match(/^\s*[-*]\s+(.*)$/))
        return '<div>• ' + inline(m[1]) + '</div>';
      if(!ln.trim()) return '<div style="height:8px"></div>';
      return '<div>' + inline(ln) + '</div>';
    }).join('');
    function inline(s){
      return s.replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>')
              .replace(/`([^`]+)`/g, '<code>$1</code>');
    }
  }
  function renderBody(){
    var e = entry(cur);
    var ed = $('#soulEditor'), view = $('#soulView');
    Array.prototype.forEach.call(
      document.querySelectorAll('#soulSeg button'), function(b){
        b.classList.toggle('on', b.getAttribute('data-mode') === mode);
      });
    if(mode === 'edit'){
      ed.style.display = ''; view.style.display = 'none';
      if(ed.value !== e.content) ed.value = e.content;
      ed.disabled = busy || !e.loaded;
      ed.placeholder = e.error ? ('加载失败：' + e.error + '（点重读重试）')
       : (e.loaded ? '': '加载中…');
    } else if(mode === 'preview'){
      ed.style.display = 'none'; view.style.display = '';
      view.innerHTML = e.loaded ? mdPreview(e.content)
       : '<p>' + escS(e.error || '加载中…') + '</p>';
    } else {
      ed.style.display = 'none'; view.style.display = '';
      if(!e.loaded){
        view.innerHTML = '<p>' + escS(e.error || '加载中…') + '</p>';
      } else if(!dirty(cur)){
        view.innerHTML = '<p>与现文件一致，无改动。</p>';
      } else {
        view.innerHTML = '<p>对比加载中…</p>';
        diffPreview();
      }
    }
    renderTabs(); renderCount();
  }
  function filePath(f){
    return '/admin/api/five-files/' + encodeURIComponent(wid) + '/' +
           encodeURIComponent(f);
  }
  function applyBulk(files){
    (files || []).forEach(function(got){
      if(!got || !got.file) return;
      var e = entry(got.file);
      if(dirty(got.file)) return;  // 不覆盖未保存改动
      if(got.ok){
        e.content = got.content || ''; e.original = e.content;
        e.baseSha = got.sha256; e.loaded = true; e.error = '';
      } else if(!e.loaded){
        e.error = got.error || '读取失败';
      }
    });
  }
  function bulkPath(w, force){
    return '/admin/api/five-files/' + encodeURIComponent(w) +
           '?full=1' + (force ? '&force=1': '');
  }
  function loadAll(force){
    var w = wid;
    busy = true; setState('读取五文件…'); renderBody();
    return apiS(bulkPath(w, force)).then(function(d){
      pageCache[w] = {ts: Date.now(), files: d.files};
      if(w !== wid) return d;
      applyBulk(d.files);
      busy = false;
      setState(d.cached ? (d.stale ? '已加载（后台更新中）': '已加载')
                       : '已加载', 'ok');
      renderBody();
      if(d.stale){  // 后台刷新完再拉一次拿新值
        setTimeout(function(){
          if(wid === w && !anyDirty()) loadAll(false);
        }, 4000);
      }
      return d;
    }).catch(function(err){
      if(w === wid){
        busy = false;
        if(!entry(cur).loaded) entry(cur).error = err.message;
        setState('加载失败：' + err.message, 'bad');
        renderBody();
      }
      throw err;
    });
  }
  window.prefetchSoulFiles = function(w){
    w = String(w);
    var hit = pageCache[w];
    if(prefetching[w] || (hit && Date.now() - hit.ts < 300000)) return;
    prefetching[w] = true;
    apiS(bulkPath(w, false)).then(function(d){
      pageCache[w] = {ts: Date.now(), files: d.files};
    }).catch(function(){}).then(function(){ delete prefetching[w]; });
  };
  // 卡片灵魂/文件按钮悬停/触摸/聚焦即预取, 点开时多半已就绪
  ['mouseover', 'touchstart', 'focusin'].forEach(function(ev){
    document.addEventListener(ev, function(e){
      var btn = e.target && e.target.closest
        ? e.target.closest('[data-act="soul"][data-wid]'): null;
      if(btn) window.prefetchSoulFiles(btn.getAttribute('data-wid'));
    }, {passive: true});
  });
  function loadFile(f, force){
    var e = entry(f);
    if(e.loaded && !force){ renderBody(); return; }
    loadAll(force).catch(function(){});
  }
  function switchFile(f){
    if(f === cur || busy) return;
    cur = f; mode = 'edit'; showVersions = false; showProposals = false;
    $('#soulVersions').style.display = 'none';
    $('#soulProposals').style.display = 'none';
    setState('');
    loadFile(f, false);
  }
  function reload(){
    if(busy) return;
    if(anyDirty() && !confirm('有未保存改动，重读会丢掉，继续？'))
      return;
    cache = {};
    loadAll(true).catch(function(){});
    if(showVersions) loadVersions();
  }
  function diffPreview(){
    var e = entry(cur), f = cur;
    apiS(filePath(f) + '/save', {method:'POST', body:JSON.stringify({
      content: e.content, base_sha256: e.baseSha, dry_run: true})})
    .then(function(d){
      if(f !== cur || mode !== 'diff') return;
      var head = d.conflict
        ? '<p style="color:var(--red)">文件已被他人改动（基线不符），' +
          '保存会被拒绝，请重读合并。</p>': '';
      $('#soulView').innerHTML = head + '<pre>' +
        escS((d.diff && d.diff.preview) || '（无 diff）') + '</pre>';
      setState('对比：+' + d.diff.added + ' / -' + d.diff.removed + ' 行',
               d.conflict ? 'bad': '');
    }).catch(function(err){
      if(f !== cur || mode !== 'diff') return;
      $('#soulView').innerHTML = '<p>对比失败：' +
        escS(err.message) + '</p>';
      setState('对比失败：' + err.message, 'bad');
    });
  }
  function toggleVersions(){
    showVersions = !showVersions;
    $('#soulVersions').style.display = showVersions ? '': 'none';
    renderTabs();
    if(showVersions) loadVersions();
  }
  function loadVersions(){
    var box = $('#soulVersions'), f = cur;
    box.textContent = '版本加载中…';
    apiS(filePath(f) + '/versions').then(function(d){
      if(f !== cur) return;
      var list = d.versions || [];
      box.innerHTML = '<b>版本历史（写入前快照，可回滚）</b>' +
        (list.length ? list.map(function(v){
          return '<div class="vrow"><span>' + escS(v.ts) + ' · ' +
            escS(v.action) + ' · ' + escS(v.actor) + ' · 快照 ' +
            escS(String(v.sha256 || '').slice(0, 12)) + '… → ' +
            escS(String(v.result_sha256 || '').slice(0, 12)) + '… · +' +
            escS(v.diff ? v.diff.added: '?') + '/-' +
            escS(v.diff ? v.diff.removed: '?') + '</span>' +
            '<button type="button" class="soul-mini soul-rb" data-v="' +
            escS(v.id) + '">回滚到此快照</button></div>';
        }).join(''): '<div class="vrow"><span>暂无版本记录。</span></div>');
      Array.prototype.forEach.call(
        box.querySelectorAll('.soul-rb'), function(btn){
          btn.addEventListener('click', function(){
            rollback(btn.getAttribute('data-v')); }); });
    }).catch(function(err){
      box.textContent = '版本加载失败：' + err.message; });
  }
  function rollback(versionId){
    if(busy) return;
    if(!confirm('确认把 ' + label + ' 的 ' + cur +
                ' 回滚到该快照？回滚前会先备份当前状态。')) return;
    busy = true; setState('回滚中…'); renderCount();
    apiS(filePath(cur) + '/rollback', {method:'POST',
      body:JSON.stringify({version_id: versionId, confirm: true})})
    .then(function(d){
      busy = false;
      setState(d.changed ? '已回滚并回读校验。': '当前已是该版本，未写。',
               'ok');
      loadFile(cur, true); loadVersions();
    }).catch(function(err){
      busy = false; setState('回滚失败：' + err.message, 'bad');
      renderCount();
    });
  }
  function toggleProposals(){
    showProposals = !showProposals;
    $('#soulProposals').style.display = showProposals ? '': 'none';
    renderTabs();
    if(showProposals) loadProposals();
  }
  function loadProposals(){
    var box = $('#soulProposals');
    box.textContent = '提案加载中…';
    apiS('/admin/api/soul-proposals?worker_id=' +
         encodeURIComponent(wid)).then(function(d){
      var list = d.proposals || [];
      box.innerHTML = '<b>Soul 提案（批准才写入，先备份回读）</b>' +
        (list.length ? list.map(function(p){
          var head = '<div class="vrow"><span><b>' + escS(p.title) +
            '</b> · ' + escS(p.target_file) + ' · ' + escS(p.status) +
            (p.reason ? '<br>' + escS(p.reason): '') +
            '<pre style="white-space:pre-wrap;margin:4px 0">' +
            escS(p.diff ? p.diff.preview: '') + '</pre></span>';
          if(p.status === 'pending')
            head += '<button type="button" class="soul-mini soul-pa" ' +
              'data-id="' + escS(p.id) + '">批准写入</button>' +
              '<button type="button" class="soul-mini soul-pr" ' +
              'data-id="' + escS(p.id) + '">拒绝</button>';
          return head + '</div>';
        }).join(''): '<div class="vrow"><span>暂无提案。</span></div>');
      Array.prototype.forEach.call(box.querySelectorAll('.soul-pa'),
        function(btn){ btn.addEventListener('click', function(){
          decideProposal(btn.getAttribute('data-id'), true); }); });
      Array.prototype.forEach.call(box.querySelectorAll('.soul-pr'),
        function(btn){ btn.addEventListener('click', function(){
          decideProposal(btn.getAttribute('data-id'), false); }); });
    }).catch(function(err){
      box.textContent = '提案加载失败：' + err.message; });
  }
  function decideProposal(id, approve){
    if(busy) return;
    var body;
    if(approve){
      if(!confirm('确认批准并写入？将先备份目标文件再整份写入。')) return;
      body = {confirm: true};
    } else {
      var reason = prompt('拒绝理由（可空）：', '');
      if(reason === null) return;
      body = {reason: reason};
    }
    busy = true; setState(approve ? '批准写入中…': '拒绝中…'); renderCount();
    apiS('/admin/api/soul-proposals/' + encodeURIComponent(id) +
         (approve ? '/approve': '/reject'),
         {method:'POST', body:JSON.stringify(body)})
    .then(function(){
      busy = false;
      setState(approve ? '提案已批准写入。': '提案已拒绝。', 'ok');
      loadProposals(); loadFile(cur, true);
    }).catch(function(err){
      busy = false;
      setState((approve ? '批准': '拒绝') + '失败：' + err.message, 'bad');
      renderCount();
    });
  }
  function save(){
    var e = entry(cur), f = cur;
    if(busy || !e.loaded || !dirty(f)) return;
    busy = true; setState('保存前对比…'); renderCount();
    apiS(filePath(f) + '/save', {method:'POST', body:JSON.stringify({
      content: e.content, base_sha256: e.baseSha, dry_run: true})})
    .then(function(d){
      if(d.conflict){
        busy = false;
        setState('文件已被他人改动，拒绝覆盖；请重读合并后再保存。', 'bad');
        mode = 'diff'; renderBody(); return null;
      }
      if(!d.changed){
        busy = false; e.original = e.content;
        setState('内容与现文件相同，未写。', 'ok'); renderBody();
        return null;
      }
      if(!confirm('确认保存 ' + label + ' 的 ' + f + '？\n' +
                  '改动 +' + d.diff.added + ' / -' + d.diff.removed +
                  ' 行，将先备份再整份写入。')){
        busy = false; setState('已取消保存。'); renderCount();
        return null;
      }
      setState('写入中（先备份再写、回读校验）…');
      return apiS(filePath(f) + '/save', {method:'POST',
        body:JSON.stringify({content: e.content,
          base_sha256: e.baseSha, confirm: true})});
    }).then(function(d){
      if(!d) return;
      busy = false;
      e.original = e.content; e.baseSha = d.sha256;
      setState(d.changed
        ? '已保存并回读校验，备份 ' + (d.backup_ref || '')
       : '内容无变化，未写。', 'ok');
      renderBody();
      if(showVersions) loadVersions();
    }).catch(function(err){
      busy = false; setState('保存失败：' + err.message, 'bad');
      renderCount();
    });
  }
  function close(){
    if(anyDirty() && !confirm('有未保存改动，关闭会丢掉，继续？')) return;
    $('#soulOverlay').classList.remove('show');
    document.body.style.overflow = '';
  }
  window.openSoulFiles = function(w, lbl){
    wid = String(w); label = lbl || (wid === 'leader' ? '领队': wid);
    cur = 'SOUL.md'; mode = 'edit'; cache = {};
    showVersions = false; showProposals = false;
    $('#soulVersions').style.display = 'none';
    $('#soulProposals').style.display = 'none';
    $('#soulTitle').textContent = label + ' · 灵魂与文件';
    setState('');
    $('#soulOverlay').classList.add('show');
    document.body.style.overflow = 'hidden';
    var hit = pageCache[wid];
    if(hit && hit.files){  // 先缓存秒显, 后台刷新
      applyBulk(hit.files);
      renderBody();
      if(Date.now() - hit.ts > 60000) loadAll(false).catch(function(){});
      else setState('已加载', 'ok');
    } else {
      renderBody();  // 骨架先出
      loadAll(false).catch(function(){});
    }
  };
  $('#soulClose').addEventListener('click', close);
  $('#soulOverlay').addEventListener('click', function(ev){
    if(ev.target === this) close(); });
  document.addEventListener('keydown', function(ev){
    if(ev.key === 'Escape' &&
       $('#soulOverlay').classList.contains('show')) close(); });
  $('#soulEditor').addEventListener('input', function(){
    entry(cur).content = this.value;
    renderTabs(); renderCount();
  });
  Array.prototype.forEach.call(
    document.querySelectorAll('#soulSeg button'), function(b){
      b.addEventListener('click', function(){
        mode = b.getAttribute('data-mode'); renderBody(); }); });
  $('#soulSave').addEventListener('click', save);
})();
</script>
"""


def render_soul_modal() -> str:
    """灵魂/文件弹窗 HTML+CSS+JS 片段，嵌进技师页/私聊页 body。"""
    return SOUL_MODAL_HTML
