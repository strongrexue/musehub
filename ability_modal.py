"""能力与模型总控弹窗（参考总控七 tab）。

手机底部 sheet、桌面居中；tab 同行横滚；当前成员可切换领队/技师。
数据 /admin/api/fleet/{wid} 协议真读，读不到明示原因。
"""
ABILITY_MODAL_HTML = r"""
<style>
.ability-overlay{position:fixed;inset:0;background:rgba(0,0,0,.45);z-index:1200;display:none;align-items:center;justify-content:center;padding:20px;box-sizing:border-box}
.ability-overlay.show{display:flex}
.ability-sheet{background:var(--card);color:var(--text);width:100%;max-width:760px;max-height:min(90dvh,820px);border-radius:16px;border:1px solid var(--border);display:flex;flex-direction:column;overflow:hidden;box-shadow:0 18px 50px rgba(0,0,0,.28)}
.ability-head{padding:14px 16px 10px;border-bottom:1px solid var(--border)}
.ability-head .top{display:flex;align-items:flex-start;gap:10px}
.ability-head .tt{flex:1;min-width:0}.ability-head .n{font-weight:700;font-size:15px}
.ability-head .s{font-size:12px;color:var(--muted)}
.ability-x{flex:0 0 auto;width:40px;height:40px;min-height:40px;padding:0;border:1px solid var(--border);border-radius:10px;background:var(--card);color:var(--text);font-size:17px;cursor:pointer}
.ability-agent{display:flex;align-items:center;gap:8px;margin-top:10px;font-size:12px;color:var(--muted)}
.ability-agent select{flex:1;min-width:0;width:auto;height:44px;min-height:44px;border:1px solid var(--border);border-radius:10px;background:var(--card);color:var(--text);padding:0 12px;margin:0;font-size:14px}
.ability-tabs{display:flex;gap:16px;overflow-x:auto;overflow-y:hidden;white-space:nowrap;padding:0 16px;border-bottom:1px solid var(--border);scrollbar-width:none}
.ability-tabs::-webkit-scrollbar{display:none}
.ability-tabs button{flex:0 0 auto;border:0;border-bottom:2px solid transparent;background:none;color:var(--muted);padding:10px 2px;font-size:13px;cursor:pointer;min-height:44px}
.ability-tabs button.on{color:var(--text);border-bottom-color:var(--text);font-weight:600}
.ability-body{flex:1;min-height:0;overflow:auto;padding:14px 16px;display:flex;flex-direction:column;gap:14px}
.ability-sec h4{margin:0 0 8px;font-size:13px;color:var(--muted);font-weight:600}
.ability-card{border:1px solid var(--border);border-radius:12px;padding:12px;background:var(--bg)}
.ability-row{display:flex;gap:10px;font-size:14px;line-height:1.6}
.ability-row .k{flex:0 0 76px;color:var(--muted)}.ability-row .v{flex:1;min-width:0;overflow-wrap:anywhere}
.ability-chips{display:flex;flex-wrap:wrap;gap:6px}
.ability-chip{border:1px solid var(--border);border-radius:999px;padding:3px 10px;font-size:12.5px;background:var(--card)}
.ability-bar{display:grid;grid-template-columns:14px 1fr 34px 66px;gap:5px;align-items:center;font-size:13px;margin:5px 0}
.ability-bar .track{height:6px;border-radius:3px;background:var(--border);overflow:hidden}
.ability-bar .fill{height:100%;background:#4a7dff}.ability-bar .pct{text-align:right}
.ability-bar .sfx{color:var(--muted);white-space:nowrap}
.ability-note{font-size:12.5px;color:var(--muted);line-height:1.6}
.ability-err{font-size:12.5px;color:#c0392b;line-height:1.6}
.ability-item{display:flex;gap:10px;align-items:flex-start;padding:10px 0;border-bottom:1px solid var(--border)}
.ability-item:last-child{border-bottom:0}.ability-item .grow{flex:1;min-width:0}
.ability-item .t{font-size:14px;font-weight:600;overflow-wrap:anywhere}
.ability-item .d{font-size:12px;color:var(--muted);line-height:1.5;overflow-wrap:anywhere}
.ability-btn{flex:0 0 auto;height:44px;min-height:44px;border:1px solid var(--border);border-radius:10px;background:var(--card);color:var(--text);padding:6px 12px;cursor:pointer;font-size:13px}
.ability-btn.on{border-color:#2563eb;color:#2563eb}
.ability-seg{display:inline-flex;border:1px solid var(--border);border-radius:10px;overflow:hidden}
.ability-seg button{border:0;background:var(--card);color:var(--muted);padding:0 14px;height:40px;min-height:40px;cursor:pointer}
.ability-seg button.on{background:var(--text);color:var(--card);font-weight:600}
.ability-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px}
.ability-grid button{text-align:left;border:1px solid var(--border);border-radius:12px;background:var(--card);color:var(--text);padding:10px;min-height:52px;cursor:pointer}
.ability-grid button.on{border-color:#2563eb}


</style>
<div class="ability-overlay" id="abilityOverlay" role="dialog" aria-modal="true" aria-label="能力与模型">
<div class="ability-sheet">
<div class="ability-head"><div class="top"><div class="tt">
<div class="n">能力与模型</div><div class="s" id="abilitySub">协议真读 · 读不到明示原因</div></div>
<button type="button" class="ability-x" id="abilityClose" aria-label="关闭">✕</button></div>
<div class="ability-agent"><span>当前成员</span>
<select id="abilityAgent" aria-label="当前成员"></select>
<button type="button" class="ability-btn" id="abilityRefresh">刷新</button></div></div>
<nav class="ability-tabs" id="abilityTabs"></nav>
<div class="ability-body" id="abilityBody"><p class="ability-note">加载中…</p></div>
</div></div>
<script>
(function(){
  var $=function(s){return document.querySelector(s);};
  var escA=(typeof esc==='function')?esc:function(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});};
  function apiA(path,opts){
    var session=localStorage.getItem('musehub-admin-session')||'';
    opts=opts||{}; opts.headers=Object.assign({'Authorization':'Bearer '+session,'Content-Type':'application/json'},opts.headers||{});
    return fetch(path,opts).then(function(res){return res.json().catch(function(){return{};}).then(function(d){
      if(!res.ok) throw new Error((d&&d.detail)||('HTTP '+res.status)); return d;});});
  }
  var TABS=[['model','模型'],['skills','技能'],['connectors','连接器'],['security','安全审计'],['spaces','Spaces'],['device','设备与音色'],['native','原生能力']];
  var wid='leader',tab='model',fleet=null,roles=[],snaps={},busy=false;
  var CAP={coordinator:'统筹',pm:'产品',architect:'架构',developer:'研发',auditor:'审查',qa:'测试',ops:'运维',researcher:'调研',writer:'文档',assistant:'助理'};
  function sec(k){return (fleet&&fleet.sections&&fleet.sections[k])||{data:null,error:'暂无数据'};}
  function errHtml(e){return e?'<p class="ability-err">'+escA(e)+'</p>':'';}
  function row(k,v){return '<div class="ability-row"><span class="k">'+k+'</span><span class="v">'+v+'</span></div>';}
  function fmtLeft(snap){if(snap&&typeof snap.extra_left_yi==='number')return '(剩'+Number(snap.extra_left_yi.toFixed(4))+'亿)';var raw=snap&&snap.extra_left;var m=String(raw||'').match(/([\d.]+)\s*B/i);if(!m)return raw?'('+raw+')':'';return '(剩'+(Math.round(parseFloat(m[1])*100)/10)+'亿)';}
  function bar(lbl,pct,sfx){var w=typeof pct==='number'?Math.max(0,Math.min(100,pct)):0;
    return '<div class="ability-bar"><span>'+lbl+'</span><div class="track"><div class="fill" style="width:'+w+'%"></div></div><span class="pct">'+(typeof pct==='number'?pct+'%':'—')+'</span><span class="sfx">'+escA(sfx||'')+'</span></div>';}
  function ctxFmt(n){if(!n)return'';return n>=1000?Math.round(n/1000)+'K 上下文':n+' 上下文';}
  function seg(name,val){return '<span class="ability-seg" data-seg="'+name+'">'+[['low','低'],['medium','中'],['high','高']].map(function(x){
    return '<button type="button" data-val="'+x[0]+'" class="'+(val===x[0]?'on':'')+'">'+x[1]+'</button>';}).join('')+'</span>';}
  function renderTabs(){$('#abilityTabs').innerHTML=TABS.map(function(t){
    return '<button type="button" data-tab="'+t[0]+'" class="'+(tab===t[0]?'on':'')+'">'+t[1]+'</button>';}).join('');}
  function modelHtml(){
    var m=sec('model'),r=sec('reasoning'),h='';
    h+='<div class="ability-sec"><h4>已生效模型</h4>'+errHtml(m.error);
    if(m.data){h+='<div class="ability-card"><div style="font-size:17px;font-weight:700">'+escA(m.data.display_name||m.data.selected||'—')+'</div>'+
      '<p class="ability-note">'+escA(m.data.selected||'')+(m.data.default?' · 默认 '+escA(m.data.default):'')+'</p></div>';
      h+='<h4 style="margin-top:14px">该账号可用模型（'+(m.data.available||[]).length+'）</h4>';
      (m.data.available||[]).forEach(function(o){var cur=o.id===m.data.selected;
        h+='<div class="ability-item"><div class="grow"><div class="t">'+escA(o.display_name)+'</div><div class="d">'+escA(o.id)+(o.context_window_tokens?' · '+ctxFmt(o.context_window_tokens):'')+(o.preview?' · 预览':'')+'</div></div>'+
        (cur?'<span class="ability-btn on">使用中</span>':'<button type="button" class="ability-btn" data-act="model" data-id="'+escA(o.id)+'">切换</button>')+'</div>';});
      if((m.data.available||[]).length<=1)h+='<p class="ability-note">Meta 目前只给这个账号开放了 '+(escA(m.data.display_name||'Auto'))+'，暂无其他模型可切换。</p>';}
    h+='</div><div class="ability-sec"><h4>思考深度</h4>'+errHtml(r.error);
    if(r.data){if(r.data.available){h+='<div class="ability-card">'+row('主 Agent',seg('root_effort',r.data.root_effort))+row('子 Agent',seg('subagent_effort',r.data.subagent_effort))+
      '<p class="ability-note">低强度更省额度，高强度适合架构与排障。修改后对新会话生效。</p></div>';}
      else h+='<p class="ability-note">网关未提供推理配置，暂不可修改。</p>';}
    h+='</div>';
    var role=roles.filter(function(x){return String(x.worker_id)===wid;})[0];
    h+='<div class="ability-sec"><h4>角色与额度</h4>';
    if(wid==='leader')h+=row('角色','领队（统筹派单/验收/汇报）');
    else if(role){h+=row('角色',escA(role.role_name||'—'));
      h+=row('能力标签','<span class="ability-chips">'+(role.capabilities||[]).map(function(c){return '<span class="ability-chip">'+escA(CAP[c]||c)+'</span>';}).join('')+'</span>');}
    var snap=snaps[wid];
    if(snap){var reset=snap.reset_date||snap.reset_at||snap.weekly_reset_at;
      h+=bar('周',snap.weekly_pct,reset?'重置 '+String(reset).slice(-5):'');
      h+=bar('永',snap.extra_pct,fmtLeft(snap));}
    else h+='<p class="ability-note">暂无额度快照。</p>';
    return h+'</div>';
  }
  function listHtml(items,empty,fn){if(!items||!items.length)return '<p class="ability-note">'+empty+'</p>';
    return items.map(fn).join('');}
  function render(){
    renderTabs(); var h='';
    if(!fleet){$('#abilityBody').innerHTML='<p class="ability-note">加载中…</p>';return;}
    if(!fleet.ok){$('#abilityBody').innerHTML=errHtml(fleet.error||'读取失败');return;}
    if(tab==='model')h=modelHtml();
    else if(tab==='skills'){var s=sec('skills');h='<div class="ability-sec"><h4>技能</h4>'+errHtml(s.error)+
      listHtml(s.data,'没有可用技能',function(x){return '<div class="ability-item"><div class="grow"><div class="t">'+escA(x.name)+'</div><div class="d">'+escA(x.description||x.id)+'</div></div><button type="button" class="ability-btn '+(x.disabled?'':'on')+'" data-act="skill" data-id="'+escA(x.id)+'" data-dis="'+(x.disabled?'0':'1')+'">'+(x.disabled?'已禁用':'已启用')+'</button></div>';})+'</div>';}
    else if(tab==='connectors'){var c=sec('connectors'),cu=sec('custom_connectors');
      h='<div class="ability-sec"><h4>连接器（'+((c.data||[]).length)+'）</h4>'+errHtml(c.error)+'<input id="abilityConnQ" placeholder="搜索连接器" style="width:100%;min-height:44px;border:1px solid var(--border);border-radius:10px;padding:8px 12px;margin-bottom:6px;background:var(--card);color:var(--text);font-size:16px;box-sizing:border-box"><div id="abilityConnList">'+listHtml((c.data||[]).filter(function(x){return x.connected;}).concat((c.data||[]).filter(function(x){return !x.connected;})).slice(0,60),'暂无连接器',function(x){
        return '<div class="ability-item"><div class="grow"><div class="t">'+escA(x.name||x.id)+'</div><div class="d">'+escA(x.description||'')+' '+(x.accounts||[]).map(function(a){return escA(a.label||a.id);}).join('、')+'</div></div><span class="ability-btn '+(x.connected?'on':'')+'">'+(x.needs_reauth?'需重新授权':x.connected?'已连接':escA(x.status||'未连接'))+'</span></div>';})+'</div></div>';
      h+='<div class="ability-sec"><h4>自定义连接器</h4>'+errHtml(cu.error)+listHtml(cu.data,'暂无自定义连接器',function(x){
        return '<div class="ability-item"><div class="grow"><div class="t">'+escA(x.name||x.id||'')+'</div><div class="d">'+escA(x.endpoint||x.url||x.description||'')+'</div></div></div>';})+'</div>';}
    else if(tab==='security'){var s2=sec('security');h='<div class="ability-sec"><h4>安全审计</h4>'+errHtml(s2.error);
      if(s2.data){var d=s2.data;
        Object.keys(d.errors||{}).forEach(function(k){h+=errHtml(k+'：'+d.errors[k]);});
        h+=row('权限设置','<span class="ability-chips">'+Object.keys(d.settings||{}).slice(0,20).map(function(k){return '<span class="ability-chip">'+escA(k)+': '+escA(JSON.stringify(d.settings[k]).slice(0,40))+'</span>';}).join('')+'</span>');
        h+=row('长期授权',(d.active||[]).length+' 项');
        h+=listHtml(d.active,'',function(x){return '<div class="ability-item"><div class="grow"><div class="t">'+escA(x.label||x.title||x.name||x.kind||x.type||'授权')+'</div><div class="d">'+escA(x.scope||x.host||x.domain||x.lifetime||'')+'</div></div></div>';});
        h+=row('凭据元数据',(d.credentials||[]).length+' 项（只显示名称/域名，不显示密钥）');
        h+=listHtml(d.credentials,'',function(x){return '<div class="ability-item"><div class="grow"><div class="t">'+escA(x.name)+'</div><div class="d">'+escA((x.domains||[]).join('、'))+'</div></div></div>';});}
      h+='</div>';}
    else if(tab==='spaces'){var sp=sec('spaces');h='<div class="ability-sec"><h4>Spaces</h4>'+errHtml(sp.error)+
      listHtml(sp.data,'暂无 Space',function(x){return '<div class="ability-item"><div class="grow"><div class="t">'+escA(x.name||x.slug)+'</div><div class="d">'+escA(x.description||x.slug)+' '+escA(x.visibility||'')+' '+escA(x.construction_status||'')+'</div></div></div>';})+'</div>';}
    else if(tab==='device'){var dv=sec('device');h='<div class="ability-sec"><h4>配对设备</h4>'+errHtml(dv.error);
      if(dv.data){Object.keys(dv.data.errors||{}).forEach(function(k){h+=errHtml(k+'：'+dv.data.errors[k]);});
        h+=listHtml(dv.data.nodes,'暂无已绑定的手机或桌面设备',function(x){
          return '<div class="ability-item"><div class="grow"><div class="t">'+escA(x.name||x.id)+' <span class="ability-note">'+escA(x.platform||'')+'</span></div><div class="d">'+escA(x.model||'')+' '+(x.commands||[]).slice(0,8).map(escA).join('、')+'</div></div><span class="ability-btn '+(x.online?'on':'')+'">'+(x.online?'在线':'离线')+'</span></div>';});
        var v=dv.data.voice||{};h+='</div><div class="ability-sec"><h4>原生音色</h4>'+row('当前音色',escA(v.voice_name||'未设置'));
        if(v.sample_line)h+='<p class="ability-note">'+escA(v.sample_line)+'</p>';
        h+='<div class="ability-grid">'+(v.available||[]).map(function(o){
          return '<button type="button" data-act="voice" data-id="'+escA(o.id)+'" class="'+(o.selected?'on':'')+'"><b>'+escA(o.name)+'</b><div class="d" style="font-size:12px;color:var(--muted)">'+escA(o.description||o.sample_line||'')+(o.selected?' · 使用中':'')+'</div></button>';}).join('')+'</div>';
        if(!(v.available||[]).length)h+='<p class="ability-note">暂无可切换的音色。</p>';}
      h+='</div>';}
    else{var n=sec('native');h='<div class="ability-sec"><h4>原生能力</h4>'+errHtml(n.error);
      if(n.data){var d2=n.data;Object.keys(d2.errors||{}).forEach(function(k){h+=errHtml(k+'：'+d2.errors[k]);});
        if(d2.identity)h+=row('身份',escA(d2.identity.name||'—')+(d2.identity.tagline?' · '+escA(d2.identity.tagline):''));
        if(d2.avatar)h+=row('形象素材',d2.avatar.asset_count+' 项');
        if(d2.channels)h+='<h4 style="margin-top:12px">外部渠道</h4>'+listHtml(d2.channels.channels,'暂无渠道',function(x){
          return '<div class="ability-item"><div class="grow"><div class="t">'+escA(x.label||x.provider)+'</div><div class="d">'+escA(x.status||'')+'</div></div><span class="ability-btn '+(x.linked?'on':'')+'">'+(x.linked?'已关联':'未关联')+'</span></div>';});
        if(d2.themes)h+=row('主题',escA(d2.themes.selected||'—')+'（'+(d2.themes.options||[]).length+' 个可选）');}
      h+='</div>';}
    $('#abilityBody').innerHTML=h;
    var q=$('#abilityConnQ');
    if(q)q.addEventListener('input',function(){
      var kw=q.value.trim().toLowerCase(),all=sec('connectors').data||[];
      var rows=all.filter(function(x){return !kw||(x.name+' '+x.id).toLowerCase().indexOf(kw)>=0;}).slice(0,60);
      $('#abilityConnList').innerHTML=rows.map(function(x){
        return '<div class="ability-item"><div class="grow"><div class="t">'+escA(x.name||x.id)+'</div><div class="d">'+escA(x.description||'')+'</div></div><span class="ability-btn '+(x.connected?'on':'')+'">'+(x.needs_reauth?'需重新授权':x.connected?'已连接':escA(x.status||'未连接'))+'</span></div>';}).join('')||'<p class="ability-note">无匹配连接器</p>';
    });
  }
  function load(refresh){
    fleet=null;render();
    Promise.all([
      apiA('/admin/api/fleet/'+encodeURIComponent(wid)+(refresh?'?refresh=1':'')).catch(function(e){return{ok:false,error:e.message};}),
      apiA('/admin/api/roles').catch(function(){return null;}),
      apiA('/admin/api/quota/snapshots').catch(function(){return null;})
    ]).then(function(res){fleet=res[0];roles=(res[1]&&res[1].roles)||[];snaps=(res[2]&&res[2].snapshots)||{};
      $('#abilitySub').textContent='协议真读'+(fleet.fetched_at?' · '+fleet.fetched_at:'')+(fleet.refreshing?' · 后台刷新中':'');
      render();
      if(fleet.refreshing && !window._fleetPoll){
        var pollWid=wid;
        window._fleetPoll=setTimeout(function(){window._fleetPoll=null;
          if(wid===pollWid && $('#abilityOverlay').classList.contains('show'))load(false);},3000);
      }});
  }
  function fillAgents(current,label){
    return Promise.all([apiA('/admin/api/workers').catch(function(){return{workers:[]};}),
      apiA('/admin/api/leader').catch(function(){return{leader:{}};})]).then(function(res){
      var sel=$('#abilityAgent'),opts='';
      var leader=(res[1]&&res[1].leader)||{};
      opts+='<option value="leader">领队'+(leader.label?' · '+escA(leader.label):'')+'</option>';
      (res[0].workers||[]).forEach(function(w){opts+='<option value="'+escA(w.id||w.worker_id)+'">'+escA(w.label||w.id)+'</option>';});
      sel.innerHTML=opts; sel.value=current;
      if(sel.value!==current){sel.innerHTML+='<option value="'+escA(current)+'">'+escA(label||current)+'</option>';sel.value=current;}
    });
  }
  window.openAbility=function(w,label){wid=String(w);tab='model';
    $('#abilityOverlay').classList.add('show');document.body.style.overflow='hidden';
    fillAgents(wid,label).then(function(){load(false);});};
  function close(){$('#abilityOverlay').classList.remove('show');document.body.style.overflow='';}
  $('#abilityClose').addEventListener('click',close);
  $('#abilityOverlay').addEventListener('click',function(ev){if(ev.target===this)close();});
  document.addEventListener('keydown',function(ev){if(ev.key==='Escape'&&$('#abilityOverlay').classList.contains('show'))close();});
  $('#abilityTabs').addEventListener('click',function(ev){var b=ev.target.closest('[data-tab]');if(!b)return;tab=b.dataset.tab;render();
    b.scrollIntoView({block:'nearest',inline:'nearest'});});
  $('#abilityAgent').addEventListener('change',function(){wid=this.value;load(false);});
  $('#abilityRefresh').addEventListener('click',function(){load(true);});
  $('#abilityBody').addEventListener('click',function(ev){
    var segBtn=ev.target.closest('[data-seg] button');
    var btn=ev.target.closest('[data-act]');
    if(busy||(!segBtn&&!btn))return; busy=true;
    var body=null;
    if(segBtn){body={action:'reasoning_set'};body[segBtn.parentNode.dataset.seg]=segBtn.dataset.val;}
    else if(btn.dataset.act==='model')body={action:'model_set',model:btn.dataset.id};
    else if(btn.dataset.act==='skill')body={action:'skill_toggle',skill_id:btn.dataset.id,disabled:btn.dataset.dis==='1'};
    else if(btn.dataset.act==='voice')body={action:'voice_set',voice_id:btn.dataset.id};
    apiA('/admin/api/fleet/'+encodeURIComponent(wid)+'/action',{method:'POST',body:JSON.stringify(body)})
      .then(function(d){busy=false;if(!d.ok)alert(d.error||'操作失败');load(true);})
      .catch(function(e){busy=false;alert(e.message);});
  });
})();
</script>
"""


def render_ability_modal() -> str:
    """能力与模型总控弹窗 HTML+CSS+JS，嵌技师页/私聊页 body。"""
    return ABILITY_MODAL_HTML
