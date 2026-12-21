#!/usr/bin/env python3
"""musehub PWA（owner 2026-12-17）：手机添加到主屏幕后全屏运行，
不再显示浏览器地址栏。

只挂后台监听（内网/反向代理 后台入口），不进公网白名单
（owner_send_service.PUBLIC_ROUTES 不加这些路径）。
Service Worker 只缓存 PWA 图标/清单与离线兜底页：后台页面与
/admin/api/* 一律网络优先/直连，绝不缓存带登录态的数据，
避免改版后手机还跑旧脚本（此前多次踩过）。
"""
import base64
import io
import json
from functools import lru_cache

DESKTOP_VIEWPORT = (
    '<meta name="viewport" content="width=980, viewport-fit=cover, '
    'interactive-widget=resizes-content">'
    '<script>(function(){try{var w=Math.min(screen.width||980,'
    'screen.height||980);if(w>0&&w<980){var sc=(w/980).toFixed(4);'
    'var m=document.querySelector("meta[name=viewport]");'
    # 原生缩放永久锁死在默认倍率: 动态改 meta / 双指时放开
    # maximum-scale 都拦不住 Chrome 聚焦输入框自动放大
    # (2026-12-21 真机视频: 未缩放点输入框整页跳到约 1 倍)。
    # 放大改手动 transform 整页缩放 (见下), 原生永不参与。
    'm.setAttribute("content","width=980, viewport-fit=cover, '
    'interactive-widget=resizes-content, minimum-scale="+sc+'
    '", initial-scale="+sc+", maximum-scale="+sc+'
    '", user-scalable=no");'
    '}}catch(e){}})();</script>'
    # 键盘弹起时浏览器会平移 visualViewport(offsetTop 变大)去露输入框;
    # 只同步高度会让应用壳留在文档顶部, 整页被顶走并露黑块。
    # 高度与 offset 一起同步, 聊天壳锚到可见区, 输入栏贴键盘上方。
    # 手动缩放: 双指捏合整页 transform scale (1~4 倍, 以捏合
    # 中点为锚), 放大后单指拖动平移整页, 捏回 1 倍复位;
    # 点输入框不改倍率 (原生已锁死, 无自动放大)。
    '<script>(function(){var z=1,tx=0,ty=0,pinch=null,pan=null;'
    'function wrapEl(){var im=document.querySelector(".im");'
    'return im&&im.closest?im.closest(".wrap"):null;}'
    'function vvSize(){var vv=window.visualViewport;'
    'return{w:(vv&&vv.width)||window.innerWidth||980,'
    'h:(vv&&vv.height)||window.innerHeight||0};}'
    'function clamp(){if(z<=1.001){z=1;tx=0;ty=0;return;}'
    'var s=vvSize(),el=wrapEl();'
    'var ww=(el&&el.offsetWidth)||s.w,wh=(el&&el.offsetHeight)||s.h;'
    'tx=ww*z<=s.w?(s.w-ww*z)/2:Math.min(0,Math.max(s.w-ww*z,tx));'
    'ty=wh*z<=s.h?(s.h-wh*z)/2:Math.min(0,Math.max(s.h-wh*z,ty));}'
    'function apply(){clamp();var de=document.documentElement;'
    'de.classList.toggle("mh-zoomed",z>1.001);'
    'de.style.setProperty("--mh-zoom",z);'
    'de.style.setProperty("--mh-pan-x",tx+"px");'
    'de.style.setProperty("--mh-pan-y",ty+"px");'
    'window.__mhManualZoom={scale:z,x:tx,y:ty};}'
    'function pt(t){return{x:t.clientX,y:t.clientY};}'
    'function mid(a,b){return{x:(a.x+b.x)/2,y:(a.y+b.y)/2};}'
    'function dist(a,b){var dx=a.x-b.x,dy=a.y-b.y;'
    'return Math.sqrt(dx*dx+dy*dy)||1;}'
    'function zoomAt(m,nz){nz=Math.max(1,Math.min(4,nz));'
    'var px=(m.x-tx)/z,py=(m.y-ty)/z;z=nz;'
    'tx=m.x-px*z;ty=m.y-py*z;apply();}'
    'document.addEventListener("touchstart",function(e){'
    'if(!wrapEl())return;'
    'if(e.touches.length===2){var a=pt(e.touches[0]),'
    'b=pt(e.touches[1]);pinch={d:dist(a,b),m:mid(a,b),z:z,'
    'tx:tx,ty:ty};pan=null;}'
    'else if(e.touches.length===1&&z>1.001){'
    'pan={p:pt(e.touches[0]),tx:tx,ty:ty,moved:false};}'
    '},{capture:true,passive:true});'
    'document.addEventListener("touchmove",function(e){'
    'if(pinch&&e.touches.length>=2){e.preventDefault();'
    'var a=pt(e.touches[0]),b=pt(e.touches[1]),m=mid(a,b);'
    'var nz=Math.max(1,Math.min(4,pinch.z*dist(a,b)/pinch.d));'
    'var px=(pinch.m.x-pinch.tx)/pinch.z,'
    'py=(pinch.m.y-pinch.ty)/pinch.z;'
    'z=nz;tx=m.x-px*z;ty=m.y-py*z;apply();}'
    'else if(pan&&e.touches.length===1){var p=pt(e.touches[0]);'
    'var dx=p.x-pan.p.x,dy=p.y-pan.p.y;'
    'if(!pan.moved&&Math.abs(dx)+Math.abs(dy)<6)return;'
    'pan.moved=true;e.preventDefault();e.stopPropagation();'
    'tx=pan.tx+dx;ty=pan.ty+dy;apply();}'
    '},{capture:true,passive:false});'
    'function touchEnd(e){'
    'if(pinch&&e.touches.length===1){pinch=null;'
    'pan={p:pt(e.touches[0]),tx:tx,ty:ty,moved:true};}'
    'else if(e.touches.length===0){pinch=null;pan=null;apply();}}'
    'document.addEventListener("touchend",touchEnd,'
    '{capture:true,passive:true});'
    'document.addEventListener("touchcancel",touchEnd,'
    '{capture:true,passive:true});'
    'document.addEventListener("gesturestart",function(e){'
    'e.preventDefault();},{passive:false});'
    'document.addEventListener("wheel",function(e){'
    'if(!(e.ctrlKey||e.metaKey)||!wrapEl())return;'
    'e.preventDefault();'
    'zoomAt({x:e.clientX,y:e.clientY},z*Math.exp(-e.deltaY*0.001));'
    '},{capture:true,passive:false});'
    'document.addEventListener("dblclick",function(){'
    'if(z>1.001){z=1;tx=0;ty=0;apply();}});'
    'function ensureVisible(){if(z<=1.001)return;'
    'var a=document.activeElement;'
    'if(!a||!a.getBoundingClientRect)return;'
    'var r=a.getBoundingClientRect(),s=vvSize();'
    'if(r.bottom>s.h-8)ty-=r.bottom-(s.h-8);'
    'else if(r.top<8)ty+=8-r.top;apply();}'
    'function setH(){try{var vv=window.visualViewport;'
    'var de=document.documentElement;var r=de.style;'
    'var h=(vv&&vv.height)||window.innerHeight;'
    'if(h>0)r.setProperty("--mh-app-h",h+"px");'
    'r.setProperty("--mh-vv-top",((vv&&vv.offsetTop)||0)+"px");'
    'r.setProperty("--mh-vv-left",((vv&&vv.offsetLeft)||0)+"px");'
    'if(vv&&vv.width>0)r.setProperty("--mh-vv-width",vv.width+"px");'
    'apply();}catch(e){}}setH();'
    'window.addEventListener("resize",setH);'
    'window.addEventListener("orientationchange",setH);'
    'if(window.visualViewport){visualViewport.addEventListener('
    '"resize",setH);visualViewport.addEventListener('
    '"scroll",setH);}document.addEventListener('
    '"DOMContentLoaded",setH);window.addEventListener("load",setH);'
    'document.addEventListener("focusin",function(){'
    'setTimeout(setH,50);setTimeout(setH,300);'
    'setTimeout(ensureVisible,350);});'
    'document.addEventListener("focusout",function(){'
    'setTimeout(setH,50);setTimeout(setH,300);});'
    'setTimeout(setH,300);setTimeout(setH,1000);})();</script>')

PWA_HEAD = (
    '<link rel="manifest" href="/manifest.webmanifest">'
    '<meta name="theme-color" media="(prefers-color-scheme: light)" '
    'content="#eef0f6">'
    '<meta name="theme-color" media="(prefers-color-scheme: dark)" '
    'content="#0b0d14">'
    '<meta name="mobile-web-app-capable" content="yes">'
    '<meta name="apple-mobile-web-app-capable" content="yes">'
    '<meta name="apple-mobile-web-app-status-bar-style" '
    'content="black-translucent">'
    '<meta name="apple-mobile-web-app-title" content="musehub">'
    '<link rel="apple-touch-icon" sizes="192x192" '
    'href="/pwa-icon-192.png">'
)

# 注册 SW + 安装提示。已安装(standalone)/桌面端/iframe 内不弹；
# 关掉后 14 天不再提示。beforeinstallprompt 能用就一键安装，
# 不能用（iOS/部分浏览器）给菜单添加主屏幕的手动指引。
PWA_SCRIPT = r"""
<script>
(function(){
  // 任意 WebView 内不跑 PWA：安装/推送横幅只会遮挡
  // （owner 2026-12-17 截图登录页横幅竖排），靠 WebView 的 "; wv)" 识别。
  if(/; wv\)/.test(navigator.userAgent)) return;
  if(!('serviceWorker' in navigator)) return;
  var standalone = window.matchMedia &&
    matchMedia('(display-mode: standalone)').matches ||
    window.navigator.standalone === true;
  var ua = navigator.userAgent || '';
  var isIOS = /iPhone|iPad|iPod/i.test(ua) ||
    (/Macintosh/i.test(ua) && navigator.maxTouchPoints > 1);
  var isSafari = /Safari/i.test(ua) &&
    !/CriOS|FxiOS|EdgiOS|OPiOS/i.test(ua);
  var swReady = navigator.serviceWorker.register(
    '/service-worker.js?v=11', {scope:'/', updateViaCache:'none'})
    .then(function(r){ if(r) r.update(); return r; })
    .catch(function(){return null;});
  // 通知点击深链兜底（owner 2026-12-17 点通知卡没直达对话）：
  // iOS PWA 热启时 SW 的 client.navigate 可能不生效/返回空，
  // SW 改 postMessage 给已打开页面，由页面自己跳对应会话。
  // 监听必须在下方 iframe/宽度/路径提前 return 之前注册，
  // 全后台页面生效；只接受同源 /admin/ 路径防开放重定向。
  if(navigator.serviceWorker.addEventListener){
    navigator.serviceWorker.addEventListener('message', function(ev){
      var d = ev && ev.data;
      if(!d || d.type !== 'musehub-open' || !d.url) return;
      try{
        var u = new URL(d.url, location.origin);
        if(u.origin !== location.origin ||
           u.pathname.indexOf('/admin/') !== 0) return;
        if(location.href !== u.href) location.assign(u.href);
      }catch(e){}
    });
  }
  if(window.top !== window.self) return;
  if(!matchMedia('(max-width: 900px)').matches &&
     !/Android|iPhone|iPad/i.test(navigator.userAgent)) return;
  // 只在总览/登录页内嵌提示，私聊等操作页不弹、不遮挡输入区
  if(!/^\/(admin\/(overview|chats|groups))?$/.test(location.pathname) &&
     location.pathname !== '/admin/login') return;
  var KEY = 'musehub-pwa-dismissed';
  var PKEY = 'musehub-push-dismissed';
  function dismissed(k){
    try{ return Date.now() < Number(localStorage.getItem(k) || 0); }
    catch(e){ return false; }
  }
  function snooze(k){
    try{ localStorage.setItem(k, String(Date.now() + 14*864e5)); }
    catch(e){}
  }
  function session(){
    try{ return localStorage.getItem('musehub-admin-session') || ''; }
    catch(e){ return ''; }
  }
  function apiPush(path, opts){
    opts = opts || {};
    opts.headers = Object.assign({
      'Authorization':'Bearer ' + session(),
      'Content-Type':'application/json'}, opts.headers || {});
    return fetch(path, opts).then(function(r){
      return r.json().then(function(d){
        if(!r.ok) throw new Error((d && d.detail) || ('HTTP ' + r.status));
        return d; }); });
  }
  function urlB64(s){
    var pad = '='.repeat((4 - s.length % 4) % 4);
    var raw = atob((s + pad).replace(/-/g,'+').replace(/_/g,'/'));
    return Uint8Array.from(raw, function(c){ return c.charCodeAt(0); });
  }
  function ensurePush(requestPerm){
    if(isIOS && !standalone)
      return Promise.reject(new Error(
        'iPhone 尚未从主屏幕打开：先在 Safari 点分享 → 添加到主屏幕，' +
        '再从主屏幕 musehub 图标打开'));
    if(!('PushManager' in window) || !('Notification' in window))
      return Promise.reject(new Error('此浏览器不支持系统通知'));
    return swReady.then(function(reg){
      if(!reg) throw new Error('Service Worker 未就绪');
      var permP = Notification.permission === 'granted'
        ? Promise.resolve('granted')
        : (requestPerm ? Notification.requestPermission()
                       : Promise.resolve(Notification.permission));
      return permP.then(function(perm){
        if(perm !== 'granted') throw new Error(isIOS
          ? '通知未授权：到 iPhone 设置 → 通知 → musehub → 允许通知，' +
            '再回主屏幕 App 重试'
          : '通知权限未开启');
        return reg.pushManager.getSubscription().then(function(sub){
          if(sub) return sub;
          return apiPush('/admin/api/push/config').then(function(cfg){
            return reg.pushManager.subscribe({
              userVisibleOnly:true,
              applicationServerKey:urlB64(cfg.public_key)});
          });
        });
      }).then(function(sub){
        return apiPush('/admin/api/push/subscribe', {
          method:'POST',
          body:JSON.stringify({
            subscription:sub.toJSON(),
            device:{
              standalone:!!standalone,
              platform:/Android/i.test(ua) ? 'Android' :
                (isIOS ? 'iOS' : 'other'),
              browser:/EdgA|EdgiOS|Edge/i.test(ua) ? 'Edge' :
                (/CriOS|Chrome/i.test(ua) ? 'Chrome' :
                (/Firefox|FxiOS/i.test(ua) ? 'Firefox' :
                (isSafari ? 'Safari' : 'other')))
            }})});
      });
    });
  }
  function banner(id, text, btnText, onBtn, dismissKey){
    if(document.getElementById(id)) return null;
    var bar = document.createElement('div');
    bar.id = id;
    bar.style.cssText = 'display:flex;align-items:center;gap:10px;' +
      'box-sizing:border-box;width:auto;min-width:0;' +
      'margin:10px 12px;padding:10px 12px;max-width:720px;' +
      'border-radius:16px;background:var(--card,#fff);' +
      'color:var(--text,#111);' +
      'border:1px solid var(--border,rgba(120,120,128,.25));' +
      'font-size:14px';
    var icon = document.createElement('img');
    icon.src = '/pwa-icon-192.png'; icon.alt = '';
    icon.style.cssText = 'width:40px;height:40px;border-radius:10px;' +
      'flex:0 0 auto';
    var txt = document.createElement('div');
    txt.style.cssText = 'flex:1;min-width:0;line-height:1.35';
    txt.textContent = text;
    var btn = document.createElement('button');
    btn.type = 'button'; btn.textContent = btnText;
    btn.style.cssText = 'flex:0 0 auto;min-height:44px;padding:0 16px;' +
      'border:0;border-radius:999px;background:#0a84ff;color:#fff;' +
      'font-weight:700;cursor:pointer';
    btn.onclick = function(){ onBtn(bar, txt, btn); };
    var x = document.createElement('button');
    x.type = 'button'; x.textContent = '×';
    x.setAttribute('aria-label', '关闭提示');
    x.style.cssText = 'flex:0 0 auto;width:44px;height:44px;border:0;' +
      'border-radius:999px;background:transparent;color:inherit;' +
      'font-size:20px;cursor:pointer';
    x.onclick = function(){ snooze(dismissKey); bar.remove(); };
    bar.appendChild(icon); bar.appendChild(txt);
    bar.appendChild(btn); bar.appendChild(x);
    // 锚点：总览入口行下方；登录页 body 是 flex 居中，横幅插卡片
    // 外会成 flex 项被挤成竖排（owner 截图），改插登录卡片内顶部。
    var anchor = document.querySelector('.ov-head,.im-list-head');
    var loginCard = document.querySelector('.card .head') &&
      document.querySelector('.card');
    if(anchor && anchor.parentNode)
      anchor.parentNode.insertBefore(bar, anchor.nextSibling);
    else if(loginCard){
      bar.style.margin = '0 0 14px';
      bar.style.maxWidth = 'none';
      loginCard.insertBefore(bar, loginCard.firstChild);
    } else {
      var main = document.querySelector('main');
      if(main) main.prepend(bar); else document.body.prepend(bar);
    }
    return bar;
  }
  function testPush(txt, btn){
    btn.disabled = true; btn.textContent = '发送中…';
    var beforeAck = 0;
    return ensurePush(false).then(function(){
      return apiPush('/admin/api/push/config');
    }).then(function(cfg){
      beforeAck = Number(cfg.last_ack_at || 0);
      return apiPush('/admin/api/push/test', {method:'POST'});
    }).then(function(d){
      var myHost = isIOS ? 'web.push.apple.com' : '';
      var myResult = (d.last_results || []).filter(function(r){
        return !myHost || r.host === myHost; })[0];
      if(myResult && !myResult.ok){
        btn.disabled = false; btn.textContent = '测试通知';
        txt.textContent = (isIOS ? 'Apple 推送拒绝' : '推送服务拒绝') +
          '（' + (myResult.status || '失败') +
          (myResult.reason ? ' ' + myResult.reason : '') +
          '），不是未安装/未授权；请刷新后重试，仍失败把这句发给领队';
        return;
      }
      if(!(d.sent > 0)){
        btn.disabled = false; btn.textContent = '测试通知';
        txt.textContent = '没有可用订阅设备，点开启通知重新授权';
        return;
      }
      txt.textContent = '推送服务已接受，等待手机回执…';
      return new Promise(function(resolve){
        setTimeout(resolve, 3500);
      }).then(function(){
        return apiPush('/admin/api/push/config');
      }).then(function(cfg){
        btn.disabled = false; btn.textContent = '测试通知';
        var acked = Number(cfg.last_ack_at || 0) > beforeAck &&
          (!isIOS || cfg.last_ack_host === 'web.push.apple.com');
        txt.textContent = acked
          ? '手机已回执，通知链路通'
          : (isIOS
            ? '已安装、已授权且 Apple 已接受，但手机未回执：检查' +
              '设置 → 通知 → musehub 已允许、专注模式未拦截；' +
              '划掉后从主屏幕图标重开再测'
            : '推送服务已接受但手机未回执：后台多半被系统/浏览器省电拦截，' +
              '请允许浏览器自启动、后台运行并关闭省电限制');
      });
    }).catch(function(e){
      btn.disabled = false; btn.textContent = '重试';
      txt.textContent = '测试失败：' + e.message;
    });
  }
  // 系统通知: 已授权则静默续订+留测试入口; 未授权内嵌横幅点开
  if(session() && isIOS && !standalone){
    if(!dismissed(PKEY)){
      setTimeout(function(){
        banner('mhPushBar',
          'iPhone 通知需先安装：Safari 点分享 → 添加到主屏幕 → ' +
          '从主屏幕 musehub 图标打开 → 登录聊天开启通知',
          '知道了',
          function(bar){ snooze(PKEY); bar.remove(); }, PKEY);
      }, 1200);
    }
  } else if(session() && 'PushManager' in window &&
            'Notification' in window){
    if(Notification.permission === 'denied' && !dismissed(PKEY)){
      setTimeout(function(){
        banner('mhPushBar',
          isIOS
            ? '已从主屏幕打开，但通知未授权：iPhone 设置 → 通知 → ' +
              'musehub → 允许通知，再回主屏幕 App 点测试通知'
            : '通知权限已被拒绝：到浏览器/系统设置允许 musehub 通知后重试',
          '知道了',
          function(bar){ snooze(PKEY); bar.remove(); }, PKEY);
      }, 1200);
    } else
    if(Notification.permission === 'granted'){
      ensurePush(false).catch(function(){});
      var lastEnsure = Date.now();
      function refreshPush(){
        if(document.visibilityState !== 'visible' ||
           Date.now() - lastEnsure < 60000) return;
        lastEnsure = Date.now();
        ensurePush(false).catch(function(){});
      }
      document.addEventListener('visibilitychange', refreshPush);
      window.addEventListener('pageshow', refreshPush);
      if(!dismissed('musehub-push-test-dismissed')){
        setTimeout(function(){
          banner('mhPushBar', '系统通知已开启，可发一条测试确认手机能收到',
            '测试通知',
            function(bar, txt, btn){ testPush(txt, btn); },
            'musehub-push-test-dismissed');
        }, 1200);
      }
    } else if(Notification.permission === 'default' &&
              !dismissed(PKEY)){
      setTimeout(function(){
        banner('mhPushBar',
          isIOS
            ? '已从主屏幕打开：点开启通知，并在系统弹窗选允许'
            : '开启系统通知：未读新消息直接推到手机，点开直达',
          '开启通知',
          function(bar, txt, btn){
            btn.disabled = true; btn.textContent = '开启中…';
            ensurePush(true).then(function(){
              // 开启后立即发测试通知, 当场确认手机真能收到
              return testPush(txt, btn);
            }).catch(function(e){
              btn.disabled = false; btn.textContent = '重试';
              txt.textContent = '开启失败：' + e.message;
            });
          }, PKEY);
      }, 1200);
    }
  }
  if(isIOS && !standalone) return;
  if(standalone || dismissed(KEY)) return;
  var deferred = null;
  function showInstall(manual){
    banner('mhPwaBar',
      manual
        ? '添加到主屏幕，全屏打开 musehub（浏览器菜单里选“添加到主屏幕”）'
        : '安装 musehub 到主屏幕，全屏打开，不再显示地址栏',
      manual ? '知道了' : '安装',
      function(bar){
        if(manual || !deferred){ snooze(KEY); bar.remove(); return; }
        deferred.prompt();
        deferred.userChoice.then(function(){
          deferred = null; snooze(KEY); bar.remove();
        }).catch(function(){ snooze(KEY); bar.remove(); });
      }, KEY);
  }
  window.addEventListener('beforeinstallprompt', function(e){
    e.preventDefault(); deferred = e; showInstall(false);
  });
  window.addEventListener('appinstalled', function(){
    snooze(KEY);
    var b = document.getElementById('mhPwaBar');
    if(b) b.remove();
  });
  setTimeout(function(){ if(!deferred) showInstall(true); }, 3500);
})();
</script>
"""

MANIFEST = {
    "name": "musehub 管理后台",
    "short_name": "musehub",
    "description": "musehub 聊天：私聊与群聊，配置在电脑端完成。",
    "id": "/admin/chats",
    "start_url": "/admin/chats",
    "scope": "/",
    "display": "standalone",
    "orientation": "any",
    "lang": "zh-CN",
    "background_color": "#eef0f6",
    "theme_color": "#0a84ff",
    "icons": [
        {"src": "/pwa-icon-192.png", "sizes": "192x192",
         "type": "image/png", "purpose": "any"},
        {"src": "/pwa-icon-512.png", "sizes": "512x512",
         "type": "image/png", "purpose": "any"},
        {"src": "/pwa-icon-maskable-512.png", "sizes": "512x512",
         "type": "image/png", "purpose": "maskable"},
    ],
    "shortcuts": [
        {"name": "私聊", "short_name": "私聊", "url": "/admin/chats",
         "icons": [{"src": "/pwa-icon-192.png", "sizes": "192x192",
                    "type": "image/png"}]},
        {"name": "群聊", "short_name": "群聊", "url": "/admin/chats",
         "icons": [{"src": "/pwa-icon-192.png", "sizes": "192x192",
                    "type": "image/png"}]},
    ],
}

SERVICE_WORKER_JS = r"""
const CACHE = 'musehub-pwa-v11';
const ASSETS = ['/manifest.webmanifest', '/pwa-icon-192.png',
  '/pwa-icon-512.png', '/pwa-icon-maskable-512.png'];
const OFFLINE = '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">' +
  '<meta name="viewport" content="width=980,viewport-fit=cover">' +
  '<title>musehub · 离线</title><style>body{font-family:-apple-system,' +
  '"PingFang SC",sans-serif;margin:0;min-height:100dvh;display:flex;' +
  'align-items:center;justify-content:center;background:#eef0f6;color:#1c1c1e}' +
  'div{text-align:center;padding:24px}button{min-height:48px;padding:0 22px;' +
  'border:0;border-radius:999px;background:#0a84ff;color:#fff;font-size:16px}' +
  '</style></head><body><div><h1>musehub</h1><p>网络连不上，稍后再试。</p>' +
  '<button onclick="location.reload()">重新加载</button></div></body></html>';
self.addEventListener('install', event => {
  event.waitUntil(caches.open(CACHE).then(c => c.addAll(ASSETS))
    .then(() => self.skipWaiting()));
});
self.addEventListener('activate', event => {
  event.waitUntil(caches.keys().then(keys => Promise.all(
    keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener('fetch', event => {
  const req = event.request;
  if(req.method !== 'GET') return;
  const url = new URL(req.url);
  if(url.origin !== self.location.origin) return;
  // API 与带登录态的接口永不缓存
  if(url.pathname.startsWith('/admin/api/')) return;
  if(ASSETS.includes(url.pathname)){
    event.respondWith(caches.match(req).then(hit => hit || fetch(req).then(
      resp => { const copy = resp.clone();
        caches.open(CACHE).then(c => c.put(req, copy)); return resp; })));
    return;
  }
  if(req.mode === 'navigate'){
    // 旧书签/推送的群聊路由: 落聊天列表 (旧页已整删)
    const target = url.pathname === '/admin/groups'
      ? self.location.origin + '/admin/chats?list=1' : req;
    // 页面网络优先，保证永远最新版；断网才给离线兜底
    event.respondWith(fetch(target).catch(() => new Response(OFFLINE, {
      headers: {'Content-Type': 'text/html; charset=utf-8'}})));
  }
});
self.addEventListener('push', event => {
  let data = {};
  try{ data = event.data ? event.data.json() : {}; }catch(e){}
  const title = data.title || 'musehub';
  const tag = data.tag || 'musehub-summary';
  const actions = Array.isArray(data.actions) ? data.actions.slice(0, 2)
    .filter(a => a && a.action && a.title)
    .map(a => ({action: String(a.action), title: String(a.title)})) : [];
  // 汇总卡同 tag 替换旧卡；顺手关掉旧版一条一张的通知卡，
  // 通知栏最终只留一张可展开的 musehub-summary。
  const cleanup = tag === 'musehub-summary' &&
      self.registration.getNotifications
    ? self.registration.getNotifications().then(list => {
        list.forEach(n => {
          if(n.tag && n.tag !== tag &&
             n.tag !== 'push-test') n.close();
        });
      }).catch(() => null)
    : Promise.resolve(null);
  const shown = cleanup.then(() =>
    self.registration.showNotification(title, {
      body: data.body || '有新消息',
      icon: '/pwa-icon-192.png',
      badge: '/pwa-icon-192.png',
      tag: tag,
      renotify: true,
      silent: false,
      requireInteraction: !!data.require_interaction,
      timestamp: data.timestamp || Date.now(),
      vibrate: [200, 100, 200],
      actions: actions,
      data: {
        url: data.url || '/admin/chats',
        action_urls: data.action_urls || {},
        items: data.items || [],
        total: data.total || 0
      }
    })).then(() => {
      if(data.total && navigator.setAppBadge)
        return navigator.setAppBadge(data.total).catch(() => null);
      return null;
    });
  // 回执只证明 Service Worker 已收到并调用显示；FCM 返回 201
  // 本身不证明手机显示。回执失败不影响通知本身。
  const ack = data.ack_id ? Promise.resolve(
    self.registration.pushManager.getSubscription()).then(sub => {
      let host = '';
      try{ host = sub ? new URL(sub.endpoint).hostname : ''; }catch(e){}
      return fetch('/admin/api/push/ack', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          ack_id: data.ack_id, ack_token: data.ack_token,
          tag: data.tag || '', host: host})
      });
    }).catch(() => null) : Promise.resolve(null);
  event.waitUntil(Promise.all([shown, ack]));
});
self.addEventListener('pushsubscriptionchange', event => {
  // 订阅轮换后尽量用旧 applicationServerKey 续订；服务端登记
  // 需要后台 session，下次打开聊天时页面会静默补登记。
  const key = event.oldSubscription &&
    event.oldSubscription.options &&
    event.oldSubscription.options.applicationServerKey;
  if(!key) return;
  event.waitUntil(self.registration.pushManager.subscribe({
    userVisibleOnly: true, applicationServerKey: key
  }).catch(() => null));
});
self.addEventListener('notificationclick', event => {
  event.notification.close();
  if(navigator.clearAppBadge)
    navigator.clearAppBadge().catch(() => null);
  const payload = event.notification.data || {};
  const raw = (event.action && payload.action_urls &&
    payload.action_urls[event.action]) ||
    payload.url || '/admin/chats';
  // 绝对地址：iOS PWA 冷启 openWindow 相对路径可能只开
  // start_url（私聊），丢掉 worker/session 深链。
  let target;
  try{ target = new URL(raw, self.location.origin).href; }
  catch(e){ target = self.location.origin + '/admin/chats'; }
  event.waitUntil((async () => {
    const list = await clients.matchAll({
      type:'window', includeUncontrolled:true});
    const same = list.filter(c => {
      try{
        return new URL(c.url).origin === self.location.origin;
      }catch(e){ return false; }
    });
    // 热启优先已聚焦/可见窗口，不随便抓第一个（可能是旧页）。
    const client = same.find(c => c.focused) ||
      same.find(c => c.visibilityState === 'visible') || same[0];
    if(client){
      // navigate 必须 await：旧版不等待就 focus，iOS 上
      // 导航被丢弃，只把聊天拉到前台（没直达对话根因之一）。
      try{
        if('navigate' in client){
          const nav = await client.navigate(target);
          if(nav){ await nav.focus(); return; }
        }
      }catch(e){}
      // navigate 不可用/返回空（iOS PWA 常见）：通知页面
      // 自己 location.assign 深链，再聚焦。
      try{
        client.postMessage({type:'musehub-open', url:target});
      }catch(e){}
      await client.focus();
      return;
    }
    // 冷启：直接以深链开窗，进对应成员对应会话。
    await clients.openWindow(target);
  })());
});
""".strip() + "\n"


@lru_cache(maxsize=4)
def _icon_png(size, maskable=False):
    """由现有 128px 应用图标放大生成 PWA 图标（Pillow 容器已装）。"""
    from PIL import Image
    from favicon_data import _ICON
    src = Image.open(io.BytesIO(base64.b64decode(_ICON))).convert("RGBA")
    if maskable:
        # 安全区留白: 图标占 80%，底色取图标角落色，避免裁切吃掉 M
        bg = src.getpixel((2, 2))
        canvas = Image.new("RGBA", (size, size), bg)
        inner = int(size * 0.8)
        canvas.alpha_composite(
            src.resize((inner, inner), Image.LANCZOS),
            ((size - inner) // 2, (size - inner) // 2))
        img = canvas
    else:
        img = src.resize((size, size), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def register_pwa(app):
    from fastapi.responses import JSONResponse, Response
    no_cache = {"Cache-Control": "no-cache, must-revalidate"}

    @app.get("/manifest.webmanifest", include_in_schema=False)
    def pwa_manifest():
        return JSONResponse(
            MANIFEST, media_type="application/manifest+json",
            headers=no_cache)

    @app.get("/service-worker.js", include_in_schema=False)
    def pwa_service_worker():
        return Response(
            SERVICE_WORKER_JS, media_type="application/javascript",
            headers={**no_cache, "Service-Worker-Allowed": "/"})

    def _icon(size, maskable=False):
        return Response(
            _icon_png(size, maskable), media_type="image/png",
            headers={"Cache-Control": "public, max-age=604800"})

    @app.get("/pwa-icon-192.png", include_in_schema=False)
    def pwa_icon_192():
        return _icon(192)

    @app.get("/pwa-icon-512.png", include_in_schema=False)
    def pwa_icon_512():
        return _icon(512)

    @app.get("/pwa-icon-maskable-512.png", include_in_schema=False)
    def pwa_icon_maskable():
        return _icon(512, maskable=True)


__all__ = ["DESKTOP_VIEWPORT", "PWA_HEAD", "PWA_SCRIPT", "MANIFEST", "SERVICE_WORKER_JS",
           "register_pwa"]
