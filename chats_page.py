#!/usr/bin/env python3
"""私聊分区 IM 页（owner 2026-12-16 私聊页改造）。

只管呈现：左侧技师列表 + 右侧 1 对 1 对话气泡，数据走现有 API
（/admin/api/chats 摘要与详情含 messages 时间线、
/admin/api/workers 状态在途、/admin/api/quota/snapshots 额度），
发送走 /admin/api/chats/{wid}/send（幂等键防重复，协议关时后端
拒绝指定旁聊，前端同样不给旁聊入口）。历史气泡来自任务注册表/
回单/私聊日志的真实记录，协议关时旁聊与实时回复明示不可见，
不伪造在线聊天记录。群聊为本页原生功能 (2026-12-18):
合并列表点群在第二栏打开群对话, 数据走 /admin/api/groups。
"""

CHATS_CSS = """
body:has(.im) .wrap{padding-bottom:16px}
.im{display:grid;grid-template-columns:320px 1fr;gap:12px;
height:calc(100dvh - 124px);min-height:420px}
.im-panel{position:relative;background:color-mix(in srgb,var(--card) 94%,var(--bg));border:1px solid color-mix(in srgb,var(--border) 55%,transparent);
border-radius:20px;display:flex;flex-direction:column;min-height:0;
overflow:hidden}
.im-list-head{padding:12px 12px 8px;border-bottom:1px solid var(--border)}
.im-list-head h2{margin:0 0 8px;font-size:16px}
.im-list-head input{margin:0;font-size:16px;min-height:44px}
.im-mode{font-size:12px;color:var(--muted);margin-top:8px;line-height:1.5}
.im-workers{overflow-y:auto;padding:6px;flex:1;min-height:0;
-webkit-overflow-scrolling:touch}
.im-worker{display:flex;gap:10px;width:100%;text-align:left;border:0;
background:transparent;padding:8px 10px;border-radius:12px;cursor:pointer;
color:var(--text);align-items:center;min-height:56px}
.im-worker:hover{background:var(--bg)}
.im-worker.active{background:color-mix(in srgb,var(--accent) 14%,var(--card));outline:2px solid var(--accent);outline-offset:-2px}
.im-worker.leader:not(.active){outline:none}
.im-leader-tag{flex:0 0 auto;font-size:11px;color:var(--accent);
border:1px solid var(--accent);border-radius:999px;padding:1px 8px}
.im-account-tag{flex:0 0 auto;font-size:11px;color:var(--muted);border:1px solid var(--border);border-radius:999px;padding:1px 8px}
.im-avatar{position:relative;flex:0 0 auto;width:44px;height:44px;
border:0;outline:0;box-shadow:none;border-radius:0;overflow:visible;
background:transparent;color:#fff;font-weight:700;
font-size:14px;display:flex;align-items:center;justify-content:center}
.im-dot{position:absolute;right:-1px;bottom:-1px;width:12px;height:12px;
border-radius:50%;border:2px solid var(--card);background:var(--muted)}
.im-dot.working{background:var(--orange)}
.im-dot.ready{background:var(--green)}
.im-dot.offline{background:var(--red)}
.im-wmain{flex:1;min-width:0}
.im-wrow{display:flex;align-items:baseline;gap:6px}
.im-wname{font-weight:700;font-size:15px;flex:1;min-width:0;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.im-wtime{font-size:11px;color:var(--muted);flex:0 0 auto}
.im-wsub{font-size:12px;color:var(--muted);white-space:nowrap;
overflow:hidden;text-overflow:ellipsis;margin-top:2px}
.im-quota{margin-top:5px;display:flex;flex-direction:column;gap:3px}
.im-qrow{display:grid;grid-template-columns:14px minmax(0,1fr) 34px 66px;align-items:center;gap:5px}
.im-qlabel{flex:0 0 auto;width:14px;font-size:11px;color:var(--muted);
text-align:center}
.im-qbar{flex:1 1 auto;min-width:0;height:6px;border-radius:99px;
background:var(--bg);border:1px solid var(--border);overflow:hidden}
.im-qbar i{display:block;height:100%;background:var(--green);
border-radius:99px}
.im-qbar i.warn{background:var(--orange)}
.im-qbar i.crit{background:#d9480f}
.im-qbar i.full{background:var(--red)}
.im-qtext{font-size:11px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.im-qpct{font-size:11px;color:var(--muted);white-space:nowrap;text-align:right;font-variant-numeric:tabular-nums}
.im-qsuffix{font-size:11px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.im-head .im-quota{margin-top:4px;max-width:420px}
.im-head .im-qbar{height:7px}
.im-badge{display:inline-block;min-width:20px;text-align:center;
border-radius:999px;padding:0 6px;font-size:12px;background:var(--red);
color:#fff;flex:0 0 auto}
.im-flight{font-size:11px;color:var(--orange);border:1px solid
var(--orange);border-radius:999px;padding:0 6px;flex:0 0 auto}
/* 点头像/名字快速换私聊对象（owner 2026-12-16） */
#headAvatar,.im-title{cursor:pointer}
.im-switch{position:absolute;top:56px;left:10px;z-index:12;
width:min(330px,calc(100vw - 20px));max-height:min(70dvh,520px);
overflow-y:auto;background:var(--card);border:1px solid var(--border);
border-radius:16px;box-shadow:0 12px 32px rgba(0,0,0,.2);padding:6px;
display:none;-webkit-overflow-scrolling:touch}
.im-switch.show{display:block}
.im-switch .im-worker{width:100%}
.im-switch .im-worker.active{background:color-mix(in srgb,var(--accent) 14%,var(--card))}
.im-tool.busy{opacity:.55;pointer-events:none}
.im-quota[data-quota-sync]{user-select:none;-webkit-user-select:none;-webkit-touch-callout:none}
.im-quota.syncing{opacity:.65}
.im-quota.syncing .im-qbar{background:repeating-linear-gradient(45deg,var(--bg) 0 6px,color-mix(in srgb,var(--accent) 25%,var(--bg)) 6px 12px);background-size:17px 100%;animation:im-qsync .7s linear infinite}
@keyframes im-qsync{to{background-position:17px 0}}
.im-head{display:flex;align-items:center;gap:10px;padding:10px 14px;
border-bottom:1px solid color-mix(in srgb,var(--border) 45%,transparent)}
.im-back{display:none;min-height:44px;min-width:44px;font-size:18px;
padding:6px 10px}
.im-title{flex:1;min-width:0}
.im-title .n{font-weight:700;font-size:16px}
.im-title .s{font-size:12px;color:var(--muted);white-space:nowrap;
overflow:hidden;text-overflow:ellipsis}
.im-tabs{display:flex;gap:6px;padding:8px 14px 0;flex-wrap:wrap;
align-items:center}
.im-tab{min-height:36px;padding:6px 12px;border-radius:999px;
font-size:13px}
.im-tab.active{background:var(--text);border-color:var(--text);
color:var(--card)}
.im-tab-note{font-size:12px;color:var(--muted)}
.im-msgs{flex:1;min-height:0;overflow-y:auto;padding:18px 16px 20px;
display:flex;flex-direction:column;gap:18px;background:transparent;
-webkit-overflow-scrolling:touch}
.im-day{align-self:center;font-size:12px;color:var(--muted);
background:color-mix(in srgb,var(--bg) 82%,var(--card));border-radius:999px;padding:4px 14px}
.im-row{display:flex;gap:9px;max-width:86%;align-items:flex-start}
.im-row.owner{align-self:flex-end;flex-direction:row-reverse}
.im-row.worker{align-self:flex-start}
.im-bubble{-webkit-touch-callout:none}
/* 媒体长按走自有菜单: 禁原生文本选择/长按callout (owner 2026-12-18) */
.im-filewrap,.im-filemedia,.im-filecard,.im-voicebar{-webkit-touch-callout:none;-webkit-user-select:none;user-select:none}
.im-filemedia img,.im-filemedia video{-webkit-user-drag:none}
.im-ctxmenu{position:fixed;z-index:120;width:196px;background:var(--card);
border:1px solid var(--border);border-radius:18px;padding:6px;
box-shadow:0 14px 44px rgba(0,0,0,.20);display:none}
.im-ctxmenu.show{display:block}
.im-ctxmenu button{display:flex;align-items:center;gap:12px;width:100%;
border:0;background:transparent;color:var(--text);min-height:48px;
padding:0 14px;border-radius:12px;font-size:15px;cursor:pointer;text-align:left}
.im-ctxmenu button:hover,.im-ctxmenu button:active{background:var(--bg)}
.im-ctxmenu button svg{flex:0 0 auto;width:20px;height:20px}
.im-ctxmenu .sep{height:1px;background:var(--border);margin:5px 8px}
.im-ctxmenu button.danger{color:#d92d20}
.im-pinbar{display:none;flex-direction:column;gap:4px;padding:8px 12px;
background:color-mix(in srgb,var(--orange) 10%,var(--card));
border-bottom:1px solid var(--border);font-size:12px}
.im-pinbar.show{display:flex}
.im-pinbar .pin{display:flex;gap:6px;align-items:center}
.im-pinbar .pin span{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.im-pinbar button{border:0;background:transparent;color:var(--muted);cursor:pointer;min-height:32px}

.im-bmain{display:flex;flex-direction:column;min-width:0}
.im-row.owner .im-bmain{align-items:flex-end}
.im-bubble{border-radius:22px;padding:11px 15px;font-size:15px;
line-height:1.55;white-space:pre-wrap;word-break:break-word;
background:color-mix(in srgb,var(--bg) 88%,var(--card));border:0;color:var(--text)}
.im-row.owner .im-bubble{background:#dbc6f1;color:#241d3d;
border-bottom-right-radius:8px}
.im-row.worker .im-bubble{border-bottom-left-radius:8px}
.im-bubble a{color:inherit;text-decoration:underline}
.im-meta{font-size:10.5px;color:var(--muted);margin-top:4px;
display:flex;gap:5px;flex-wrap:wrap;align-items:center;opacity:.85}
.im-row.owner .im-meta{justify-content:flex-end}
.im-meta a{display:inline-block;border:1px solid var(--border);
background:var(--card);border-radius:999px;padding:1px 8px;
color:var(--muted);text-decoration:none}
.im-meta .bad{color:var(--red)}
.im-meta button{min-height:32px;padding:2px 10px;font-size:12px;
color:var(--red);border-color:var(--red)}
.im-empty{margin:auto;text-align:center;color:var(--muted);
font-size:13px;line-height:1.7;padding:20px}
.im-composer{flex:0 0 auto;position:sticky;bottom:0;z-index:5;
background:transparent;border-top:0;
padding:8px 12px calc(10px + env(safe-area-inset-bottom))}
.im-card{position:relative;border:1px solid transparent;
border-radius:28px;background:color-mix(in srgb,var(--bg) 90%,var(--card));padding:6px 8px 8px}
.im-card:focus-within{border-color:color-mix(in srgb,var(--accent) 45%,transparent);
box-shadow:0 0 0 3px rgba(124,102,200,.14)}
.im-composer textarea{display:block;width:100%;min-width:0;margin:0;
box-sizing:border-box;padding:11px 12px 4px;border:0;background:transparent;
color:var(--text);font:inherit;font-size:16px;line-height:24px;
resize:none;height:48px;min-height:48px;max-height:132px;
overflow-y:auto;outline:none;-webkit-overflow-scrolling:touch}
.im-composer textarea::placeholder{color:var(--muted);opacity:1}
.im-tools{display:flex;align-items:center;gap:2px;margin-top:2px}
.im-tools .spacer{flex:1}
.im-tool{display:inline-flex;align-items:center;gap:5px;min-height:44px;
min-width:44px;padding:0 10px;border:0;border-radius:999px;
background:transparent;color:var(--muted);font-size:13px;cursor:pointer;
justify-content:center}
.im-tool:hover{background:var(--card);color:var(--text)}
.im-tool.on{color:var(--accent);background:rgba(10,132,255,.12)}
.im-tool svg{width:19px;height:19px;flex:0 0 auto}
.im-tool.rec{color:var(--red)}
.im-send{flex:0 0 auto!important;width:44px!important;height:44px;
min-height:44px;min-width:44px;padding:0;border-radius:50%;
display:inline-flex;align-items:center;justify-content:center;
background:#c9bdf0;border:1px solid transparent;color:#2e2450;
cursor:pointer}
.im-send svg{width:19px;height:19px}
.im-send[disabled]{background:color-mix(in srgb,var(--bg) 70%,var(--card));border-color:transparent;
color:var(--muted);opacity:1;cursor:not-allowed}
.im-send.sending{opacity:.7}
.im-plus,.im-imgbtn{display:none}
/* 菜单锚定触发按钮一侧：+ 左对齐 composer，
   三个点右对齐头部；宽度适中、手机不溢出（owner 2026-12-16） */
.im-menu{position:absolute;left:8px;bottom:calc(100% + 6px);z-index:9;
width:180px;max-width:calc(100vw - 24px);
max-height:min(70dvh,520px);overflow-y:auto;
background:var(--card);border:1px solid var(--border);
border-radius:16px;box-shadow:0 12px 32px rgba(0,0,0,.18);padding:6px;
display:none}
.im-worker-wrap.dragging{position:relative;z-index:6;opacity:.92;box-shadow:0 10px 28px rgba(0,0,0,.22);border-radius:16px;background:var(--card)}
.im-workers.dragging{touch-action:none;user-select:none;-webkit-user-select:none}
.im-worker-wrap.dragging{transform-origin:center;will-change:transform;pointer-events:none}
.im-worker-wrap.dragging .im-worker{transform:scale(1.02);background:var(--card)}
.im-worker-wrap.flip{transition:transform .18s ease;will-change:transform}
.im-drag-ph{border-radius:14px;margin:1px 0;
background:color-mix(in srgb,var(--accent) 10%,transparent);
border:1.5px dashed color-mix(in srgb,var(--accent) 45%,transparent);
box-sizing:border-box}
.im-worker-wrap{-webkit-touch-callout:none;user-select:none;
-webkit-user-select:none}
.im-menu.show{display:block;z-index:60}
.im-menu.right{left:auto;right:8px;width:220px}
#plusMenu{width:164px}
#plusMenu button{justify-content:flex-start;text-align:left}
.im-menu button{display:flex;width:100%;align-items:center;gap:8px;
height:44px;min-height:44px;padding:0 12px;border:0;border-radius:10px;
background:transparent;color:var(--text);font-size:14px;cursor:pointer;
text-align:left}
.im-menu button:hover{background:var(--bg)}
.im-menu button.on{color:var(--accent)}
.im-attach{display:none;flex-wrap:wrap;gap:6px;padding:6px 6px 0}
.im-attach.show{display:flex}
.im-chip{display:inline-flex;align-items:center;gap:6px;font-size:12px;
border:1px solid var(--border);border-radius:999px;padding:5px 6px 5px 12px;
background:var(--card);color:var(--text);max-width:100%}
.im-chip span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.im-chip button{border:0;background:transparent;color:var(--muted);
min-width:28px;min-height:28px;cursor:pointer;font-size:14px}
.im-chip.task{color:var(--accent);border-color:var(--accent)}
.im-chip .im-chip-main{color:inherit;font-size:12px;min-width:0;
min-height:28px;padding:0}
.im-card input[type=file]{display:none!important}
/* owner 2026-12-16：不要 composer 下方常驻提示行，状态走 toast/chip */
/* 顶部小条 (owner 2026-12-17): 不再底部巨大椭圆遮列表 */
.im-toast{position:fixed;top:calc(10px + env(safe-area-inset-top));
left:50%;right:auto;width:fit-content;transform:translate(-50%,-8px);
z-index:80;max-width:calc(100vw - 32px);background:#1c1c1e;color:#fff;
border-radius:999px;padding:6px 14px;font-size:12.5px;line-height:1.4;
text-align:center;white-space:nowrap;text-overflow:ellipsis;
box-shadow:0 8px 24px rgba(0,0,0,.25);opacity:0;pointer-events:none;
transition:opacity .18s,transform .18s;text-align:left;
display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;
overflow:hidden;overflow-wrap:anywhere}
.im-toast.show{opacity:1;transform:translate(-50%,0)}
.im-toast.bad{background:#b42318}
.im-toast.clickable{pointer-events:auto;cursor:pointer}
.im-toast.message{background:#6941c6;border:1px solid #bdb4fe}
.im-tool.rec{animation:im-pulse 1.1s ease-in-out infinite}
@keyframes im-pulse{0%,100%{background:rgba(255,59,48,.08)}
50%{background:rgba(255,59,48,.26)}}
/* 派任务弹窗：移动端底部抽屉，桌面居中卡 */
.im-modal{display:none;position:fixed;inset:0;z-index:70;
background:rgba(0,0,0,.42);align-items:flex-end;justify-content:center}
.im-modal.show{display:flex}
.im-sheet{width:100%;max-width:560px;max-height:92dvh;overflow-y:auto;
background:var(--card);
color:var(--text);border-radius:24px 24px 0 0;
padding:18px 18px calc(18px + env(safe-area-inset-bottom));
box-shadow:0 -12px 40px rgba(0,0,0,.25)}
.im-sheet h3{margin:0 0 4px;font-size:17px}
.im-sheet .im-sheet-sub{font-size:12px;color:var(--muted);
margin:0 0 12px;line-height:1.5}
.im-sheet label{font-size:13px;color:var(--muted);margin:0 0 12px}
.im-sheet input{width:100%;box-sizing:border-box;margin:0;
height:48px;min-height:48px;font-size:16px;padding:0 14px;border-radius:14px;
border:1px solid var(--border);background:var(--bg);color:var(--text)}
.im-sheet-btns{display:flex;gap:8px;margin-top:18px}
.im-sheet-btns button{flex:1;min-height:48px;border-radius:999px;
font-size:15px;cursor:pointer;border:1px solid var(--border);
background:var(--bg);color:var(--text)}
.im-sheet-btns .im-sheet-save{background:var(--accent);
border-color:var(--accent);color:#fff;font-weight:700}
.im-sheet-btns .im-sheet-clear{flex:0 0 auto;padding:0 18px;
color:var(--red)}
/* 更多菜单内嵌弹窗 (2026-12-18 全部弹窗不跳转) */
.im-embed-modal{display:none;position:fixed;inset:0;z-index:80;
background:rgba(0,0,0,.45);align-items:center;justify-content:center;
padding:14px}
.im-embed-modal.show{display:flex}
.im-embed-sheet{width:min(1180px,100%);height:min(92dvh,980px);
background:var(--card);color:var(--text);border-radius:18px;
overflow:hidden;display:flex;flex-direction:column;
box-shadow:0 24px 70px rgba(0,0,0,.3)}
.im-embed-head{display:flex;align-items:center;gap:10px;
padding:12px 16px;border-bottom:1px solid var(--border);flex:0 0 auto}
.im-embed-head h3{margin:0;flex:1;font-size:16px;min-width:0;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.im-embed-head button{min-height:40px;padding:0 16px;border-radius:999px;
border:1px solid var(--border);background:var(--bg);color:var(--text);
cursor:pointer;flex:0 0 auto}
.im-embed-sheet iframe{flex:1;width:100%;border:0;background:var(--bg)}

/* 顶部面板抽屉：定时/文件/记忆（owner 2026-12-18 删动态） */
/* 面板锚点弹窗：锚定面板按钮下方（owner 2026-12-16，
   不要底部 sheet），手机宽度适配不溢出、最大高度内滚 */
.im-drawer{display:none;position:absolute;top:56px;right:10px;
z-index:65;width:min(392px,calc(100% - 20px))}
.im-drawer.show{display:block}
.im-drawer-box{background:var(--card);color:var(--text);
border:1px solid var(--border);border-radius:20px;
box-shadow:0 16px 44px rgba(0,0,0,.24);display:flex;
flex-direction:column;max-height:min(72dvh,640px);overflow:hidden}
.im-drawer-head{display:flex;align-items:center;gap:8px;
padding:14px 16px 10px;flex:0 0 auto}
.im-drawer-head h3{margin:0;font-size:16px;flex:1}
.im-drawer-close{width:36px;height:36px;border-radius:50%;
border:1px solid var(--border);background:var(--bg);
color:var(--text);cursor:pointer;font-size:15px}
.im-drawer-tabs{display:flex;gap:4px;padding:0 14px 10px;
border-bottom:1px solid var(--border);flex:0 0 auto;
overflow-x:auto;overflow-y:hidden;scrollbar-width:none;
-webkit-overflow-scrolling:touch;overscroll-behavior-x:contain}
.im-drawer-tabs::-webkit-scrollbar{display:none}
.im-drawer-tab{flex:1 1 0;min-width:0;white-space:nowrap;
padding:0 2px;height:36px;text-align:center;
border-radius:999px;
border:1px solid var(--border);background:var(--bg);
color:var(--muted);font-size:13px;cursor:pointer}
.im-drawer-tab.active{background:#1c1c1e;border-color:#1c1c1e;
color:#fff;font-weight:700}
.im-drawer-body{flex:1 1 auto;min-height:0;overflow-y:auto;
padding:12px 14px 20px;-webkit-overflow-scrolling:touch;
overscroll-behavior:contain;touch-action:pan-y}
.im-drow{border:1px solid var(--border);border-radius:14px;
padding:10px 12px;margin-bottom:8px;background:var(--card)}
.im-drow .t{font-weight:600;font-size:13.5px;line-height:1.45}
.im-drow .s{font-size:11.5px;color:var(--muted);margin-top:3px;
line-height:1.5;word-break:break-word}
.im-dchips{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px}
.im-dchip{min-height:32px;padding:4px 12px;border-radius:999px;
border:1px solid var(--border);background:var(--bg);
color:var(--muted);font-size:12px;cursor:pointer}
.im-dchip.active{background:#1c1c1e;border-color:#1c1c1e;color:#fff}
.im-dnote{font-size:12px;color:var(--muted);line-height:1.6;
background:var(--bg);border-radius:12px;padding:9px 12px;
margin-bottom:10px}
.im-dsearch{display:flex;gap:6px;margin-bottom:10px}
.im-dsearch input{flex:1;height:44px;min-height:44px;font-size:16px;margin:0;
padding:0 14px;border-radius:999px;border:1px solid var(--border);
background:var(--bg);color:var(--text)}
.im-dsearch button{height:44px;min-height:44px;border-radius:999px;padding:0 16px;
border:1px solid var(--accent);background:var(--accent);color:#fff;
cursor:pointer}

.im-sched-acts{display:flex;gap:6px;margin-top:8px;flex-wrap:wrap}
.im-sched-acts button{min-height:36px;padding:0 14px;
border-radius:999px;border:1px solid var(--border);
background:var(--bg);color:var(--text);font-size:13px;cursor:pointer}
.im-sched-acts button.danger{color:var(--red)}
.im-sched-acts button[disabled]{opacity:.45;cursor:not-allowed}
/* 成员详情额度中心 (与技师页详情同款, owner 2026-12-18) */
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
.qextra .qbar{height:10px;border-radius:99px;background:var(--bg);border:1px solid var(--border);overflow:hidden;margin-top:10px}
.qextra .qbar i{display:block;height:100%;background:var(--green);border-radius:99px}
.qextra .qbar i.warn{background:var(--orange)}
.qextra .qsub{font-size:11px;color:var(--muted)}
#detailQuotaRefresh{min-height:40px;padding:0 16px;border-radius:999px;
border:1px solid var(--border);background:var(--bg);color:var(--text);cursor:pointer}


/* owner 2026-12-16 官方样式：顶部瘦身 + 单行胶囊 composer */
.im-head{padding:6px 10px;gap:7px}
.im-head .im-avatar{width:34px;height:34px;font-size:12px}
/* 头部三按钮轻圆钮（owner 2026-12-16 太大不好看）：
   视觉 36px，触控区靠伪元素扩到 44px */
.im-back,.im-more,.im-panelbtn{position:relative;flex:0 0 auto;
width:36px;height:36px;min-width:36px;min-height:36px;padding:0;
border-radius:50%;border:1px solid var(--border);
background:var(--bg);color:var(--muted);cursor:pointer;
display:inline-flex;align-items:center;justify-content:center}
.im-back{display:none}
.im-back::after,.im-more::after,.im-panelbtn::after{content:"";
position:absolute;inset:-4px;border-radius:50%}
.im-back svg,.im-more svg,.im-panelbtn svg{width:17px;height:17px}
.im-more svg{width:19px;height:19px}
.im-head .im-quota{max-width:200px;gap:2px;margin-top:2px}
.im-head .im-qbar{height:4px}
.im-head .im-qrow{grid-template-columns:12px minmax(0,1fr) 32px 62px}
.im-head .im-qtext{font-size:9.5px}
.im-head .im-qlabel{width:12px;font-size:10px}
.im-title .n{font-size:14px;display:inline}
.im-title .s{display:inline;margin-left:6px;font-size:11px}
.im-tabs{padding:3px 12px 1px;gap:4px}
.im-tab{min-height:28px;padding:3px 12px;font-size:12px;
border:1px solid var(--border);background:var(--bg);color:var(--muted);
cursor:pointer}
.im-tab.active{background:var(--card);border-color:var(--border);
color:var(--text);font-weight:700;box-shadow:0 1px 5px rgba(0,0,0,.10)}
.im-composer{border-top:0;background:transparent;
padding:8px 12px calc(10px + env(safe-area-inset-bottom))}
.im-card{border-radius:28px;padding:6px;background:color-mix(in srgb,var(--bg) 90%,var(--card));
box-shadow:0 4px 18px rgba(0,0,0,.05)}
.im-compose-row{display:flex;align-items:flex-end;gap:4px}
.im-compose-row textarea{flex:1 1 auto;width:auto;padding:12px 6px;
min-height:48px}
.im-plus{display:inline-flex!important;width:44px;height:44px;
flex:0 0 auto;border-radius:50%;background:var(--bg);
border:1px solid var(--border);color:var(--text);padding:0}
.im-plus svg{width:20px;height:20px}
#micBtn{flex:0 0 auto}
.im-menu{left:6px;bottom:calc(100% + 8px);
border-radius:18px;padding:6px;z-index:30}
.im-menu.right{left:auto;right:6px}
.im-menu button{height:44px;min-height:44px;font-size:14px;gap:10px;
border-radius:12px;padding:0 12px}
.im-menu .im-menu-sep{height:1px;background:var(--border);
margin:6px 4px}
.im-menu button svg{width:21px;height:21px;flex:0 0 auto}
.im-card input[type=file]{display:block!important;position:absolute;
width:1px;height:1px;opacity:0;pointer-events:none}

/* owner 2026-12-16 输入框还原官方：浅灰大圆角卡、文字在上、
   底部左 + 右麦克风+浅紫圆发送；无蓝聚焦边、无可见滚动条 */
.im-card{border:0;border-radius:26px;padding:8px 10px 6px;
background:color-mix(in srgb,var(--bg) 92%,var(--card));
box-shadow:none}
.im-card:focus-within{border-color:transparent;
box-shadow:0 2px 12px rgba(0,0,0,.05)}
.im-composer textarea{padding:8px 8px 2px;min-height:44px;height:44px;
scrollbar-width:none;-ms-overflow-style:none}
.im-composer textarea::-webkit-scrollbar{display:none;width:0;height:0}
.im-compose-tools{display:flex;align-items:center;gap:2px}
.im-compose-tools .spacer{flex:1}
.im-plus{background:transparent;border:0;color:var(--text)}
.im-plus:hover{background:color-mix(in srgb,var(--bg) 70%,var(--card))}
#micBtn{background:transparent;border:0;color:var(--text)}
#sendBtn.im-send{background:#c9bdf0!important;color:#2e2450!important;
border:0!important}
#sendBtn.im-send[disabled]{background:#e4e4e8!important;
color:#a8a8b0!important}
.im-chip.quote{border:0;background:rgba(124,102,200,.14);
color:#4a3d75;max-width:100%}
/* owner 2026-12-16 官方 composer 行为：空输入单行胶囊
   (+ 左 / 占位 / 麦克风右，无发送钮)；有文字展开为卡片，
   麦克风让位浅紫圆形发送钮，+ 落到底部行左。 */
.im-card{transition:border-radius .18s ease}
#micBtn,#sendBtn{transition:opacity .15s ease,transform .15s ease}
.im-card:not(.has-text) #sendBtn{display:none!important}
.im-card.has-text #micBtn{display:none!important}
.im-card.dictating #micBtn{display:inline-flex!important}
.im-card.dictating #sendBtn{display:none!important}
.im-card:not(.has-text){border-radius:999px;padding:4px 6px}
.im-card:not(.has-text) textarea{padding:12px 52px;min-height:48px}
.im-card:not(.has-text) .im-compose-tools{position:absolute;
left:6px;right:6px;bottom:6px;pointer-events:none}
.im-card:not(.has-text) .im-compose-tools button{pointer-events:auto}
.im-card.has-text textarea{padding:8px 8px 2px}
@keyframes imSendIn{from{opacity:0;transform:scale(.7)}
to{opacity:1;transform:scale(1)}}
.im-card.has-text #sendBtn{animation:imSendIn .15s ease}
/* 空/单行：单行浅灰胶囊 (+/占位或文字/麦克风或发送同排)；
   多行才长高两段卡，删回单行收回 (owner 2026-12-16) */
.im-card:not(.multiline){border-radius:999px;padding:4px 6px}
.im-card:not(.multiline) textarea{padding:12px 52px;min-height:48px}
.im-card:not(.multiline) .im-compose-tools{position:absolute;
left:6px;right:6px;bottom:6px;pointer-events:none}
.im-card:not(.multiline) .im-compose-tools button{pointer-events:auto}
.im-card.multiline{border-radius:26px;padding:8px 10px 6px}
.im-card.multiline textarea{padding:8px 8px 2px}
.im-card.multiline .im-compose-tools{position:static}
/* 官方审计对齐 (owner 2026-12-16)：间距圆角字号颜色 */
.im-head{border-bottom:0;padding:8px 12px 4px}
.im-headbtns{display:flex;align-items:center;gap:2px;flex:0 0 auto;
background:color-mix(in srgb,var(--bg) 88%,var(--card));
border-radius:999px;padding:3px}
.im-panelbtn,.im-more{background:transparent!important;border:0!important}
.im-tabs{padding:2px 14px 4px}
.im-tab{min-height:30px;font-size:12.5px}
.im-msgs{gap:14px;padding:14px 14px 18px;overscroll-behavior:contain}
.im-row{max-width:84%}
.im-bubble{border-radius:24px!important;padding:12px 16px;
font-size:16px;line-height:1.5}
.im-row.owner .im-bubble{background:#dbc6f1;color:#241d3d}
.im-row.worker .im-bubble{background:#e9eaeb;color:#1c1c22}
html[data-theme="dark"] .im-row.worker .im-bubble{background:#26262e;color:#f2f2f5}
html[data-theme="dark"] .im-row.owner .im-bubble{background:#4a3d75;color:#efeaff}
.im-draft{align-self:flex-start;max-width:84%;background:#e9eaeb;color:#1c1c22;
border-radius:22px;border-bottom-left-radius:8px;padding:11px 15px;
font-size:15px;line-height:1.55;white-space:pre-wrap;word-break:break-word}
.im-draft .dots i{display:inline-block;width:6px;height:6px;border-radius:50%;
background:#8b8b8b;margin-right:3px;animation:imblink 1.2s infinite}
.im-draft .dots i:nth-child(2){animation-delay:.2s}
.im-draft .dots i:nth-child(3){animation-delay:.4s}
@keyframes imblink{0%,80%,100%{opacity:.25}40%{opacity:1}}
html[data-theme="dark"] .im-draft{background:#26262e;color:#f2f2f5}
.im-day{background:color-mix(in srgb,var(--bg) 88%,var(--card));
padding:3px 12px;font-size:11.5px}
.im-ctxmenu{border-radius:20px}





/* owner 2026-12-16 分屏对照：字号放大到官方观感（正文约 17px），
   composer 高度收紧不虚高——单行胶囊约 52px、多行按钮行 40px，
   内边距/行高对齐官方键盘弹出状态；键盘贴合靠 fitViewport。 */
.im-bubble{font-size:17px;line-height:1.55;padding:12px 17px}
.im-composer{padding:4px 8px calc(6px + env(safe-area-inset-bottom))}
.im-composer textarea{font-size:17px;line-height:25px;
min-height:46px;height:46px;max-height:128px}
.im-card:not(.multiline){padding:3px 5px}
.im-card:not(.multiline) textarea{padding:10px 52px;min-height:46px}
.im-card:not(.multiline) .im-compose-tools{left:5px;right:5px;bottom:3px}
.im-card.multiline{padding:6px 8px 4px;border-radius:24px}
.im-card.multiline textarea{padding:5px 8px 0}
.im-compose-tools{min-height:40px}
.im-plus,.im-tool{min-height:40px;min-width:40px}
.im-plus{width:40px;height:40px}
.im-plus svg{width:23px;height:23px}
#micBtn svg{width:22px;height:22px}
.im-send{width:42px!important;height:42px;min-height:42px;min-width:42px}
.im-send svg{width:20px;height:20px}


/* owner 2026-12-16 纠正回退：头部恢复改前收窄形态
   （左返回、编号头像、名字状态、周/永双条、右面板/更多胶囊），
   点头像快速切换、长按额度同步保留；气泡区保持干净形态不动 */
.im-head{display:flex;align-items:center;gap:7px;padding:6px 10px 4px}
.im-headmain{display:flex;align-items:center;gap:8px;flex:1;
min-width:0;cursor:pointer}
.im-head .im-avatar{width:34px;height:34px;font-size:12px;flex:0 0 auto}
.im-head .im-avatar.leader{outline:0;border:0;box-shadow:none;
background:transparent}
.im-title{flex:1;min-width:0;width:auto}
.im-title .n{display:inline;font-size:14px;font-weight:700}
.im-title .s{display:inline;margin-left:6px;font-size:11px}
.im-head .im-quota{max-width:230px;margin-top:2px;width:auto}
.im-headbtns{margin-top:0}
.im-switch{top:56px;left:10px;transform:none;margin-top:0}
.im-tabs{justify-content:flex-start;padding:3px 12px 1px}
.im-row{gap:8px;max-width:88%;align-items:flex-start}
.im-row.owner{flex-direction:row-reverse}
.im-bavatar{width:34px;height:34px;flex:0 0 auto;border-radius:50%;
overflow:hidden;background:var(--accent);color:#fff;font-weight:700;
font-size:12px;display:flex;align-items:center;justify-content:center;
margin-top:18px}
.im-bavatar img{width:100%;height:100%;object-fit:contain;background:transparent;display:block}
.im-bavatar video{width:100%;height:100%;object-fit:contain;background:transparent;display:block}
.im-bavatar:has(video),.im-bavatar:has(img){background:transparent;
border:0;outline:0;box-shadow:none;border-radius:0;overflow:visible}
.im-bavatar img.mh-activity{animation:mh-activity-bob 2.6s ease-in-out infinite;
transform-origin:50% 85%}
.im-bavatar.owner{background:#dbc6f1;color:#5b4a8a}
/* 动态气泡头像对齐参考: 只播 Muse 原生 status.* 视频,
   不叠 CSS 呼吸/跳动/光圈/三点 (owner 2026-12-17 指出不一样)。 */
.im-bavatar{position:relative}
.im-bhead{display:flex;align-items:baseline;gap:6px;margin:0 2px 3px;
font-size:12.5px;color:var(--muted)}
.im-bhead .bn{font-weight:700;color:var(--text);font-size:13px}
.im-row.owner .im-bhead{flex-direction:row-reverse}
.im-bmain{min-width:0}
.im-ctx-time{padding:8px 14px 4px;font-size:12px;color:var(--muted);
text-align:center;border-bottom:1px solid var(--border);
margin-bottom:4px;display:none}
.im-ctx-time.show{display:block}

/* 私聊附件文件卡（owner 2026-12-16 对照参考项目）：独立卡，
   类型徽标+文件名截断+大小+下载钮，媒体直接预览。 */
.im-filewrap{display:block;width:100%;max-width:340px}
.im-bubble:has(.im-filemedia),.im-bubble:has(.im-filewrap){width:min(352px,100%);max-width:100%;box-sizing:border-box;padding:6px}
.im-bubble .im-filecard a{text-decoration:none}
.im-filecard{display:flex;align-items:center;gap:11px;margin-top:10px;
padding:11px 12px;border:1px solid color-mix(in srgb,var(--border) 75%,transparent);
border-radius:16px;background:color-mix(in srgb,var(--card) 88%,transparent);
color:var(--text);text-decoration:none;width:100%;box-sizing:border-box;
min-width:0}
.im-filecard:first-child{margin-top:0}
.im-filebadge{flex:0 0 auto;min-width:40px;height:40px;padding:0 6px;
border-radius:10px;display:flex;align-items:center;justify-content:center;
background:color-mix(in srgb,var(--bg) 88%,var(--card));color:var(--muted);
font-size:11px;font-weight:800;letter-spacing:.02em}
.im-fileopen{flex:1;min-width:0;display:flex;align-items:center;gap:11px;
color:inherit;text-decoration:none}
.im-filemain{flex:1;min-width:0;display:flex;flex-direction:column}
.im-filename{font-size:14.5px;line-height:1.35;font-weight:600;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.im-filesize{font-size:12px;color:var(--muted);margin-top:2px}
.im-filedl{flex:0 0 auto;width:40px;height:40px;border-radius:50%;
display:flex;align-items:center;justify-content:center;color:#1677ff;
text-decoration:none}
.im-filedl svg{width:21px;height:21px}
.im-filemedia{margin-top:10px;border-radius:16px;overflow:hidden;
width:100%;max-width:100%;box-sizing:border-box;
background:color-mix(in srgb,var(--card) 88%,transparent);
border:1px solid color-mix(in srgb,var(--border) 75%,transparent)}
.im-filemedia:first-child{margin-top:0}
.im-filemedia img,.im-filemedia video{display:block;width:100%;
max-width:100%;max-height:360px;height:auto;min-height:160px;
object-fit:contain;background:transparent;margin:0}
.im-filemedia video{width:100%;aspect-ratio:16/9}
.im-filemedia .im-filemain{overflow:hidden}
.im-filemedia img{cursor:zoom-in}
.im-filemedia audio{display:block;width:100%;padding:8px;box-sizing:border-box}
.im-filemedia .im-filecard{margin-top:0;border:0;border-radius:0}

/* owner 2026-12-16 左右对照：整体像放大版，密度收一档对齐参考项目。
   正文 17→15px、行高/内边距/圆角/间距同步收，触控仍≥44px。 */
.im-msgs{gap:10px;padding:10px 12px 14px}
.im-row{gap:7px;max-width:82%}
.im-bubble{font-size:15px;line-height:1.45;padding:9px 13px;
border-radius:18px!important;width:fit-content;max-width:100%;
box-sizing:border-box}
/* 官方截图取色 (owner 2026-12-16): 画布 #fcfcfc, 技师 #e9eaeb, 老板 #dbc6f1, 字 #111112 */
.im-chat,.im-msgs{background:#fcfcfc}
.im-row.worker .im-bubble{background:#e9eaeb!important;color:#111112!important}
.im-row.owner .im-bubble{background:#dbc6f1!important;color:#111112!important}
html[data-theme="dark"] .im-chat,html[data-theme="dark"] .im-msgs{background:#17171c}
html[data-theme="dark"] .im-row.worker .im-bubble{background:#26262e!important;color:#f2f2f5!important}
html[data-theme="dark"] .im-row.owner .im-bubble{background:#3a3260!important;color:#efeaff!important}
/* 图片独立圆角, 文字独立气泡在下方 (官方排版) */
.im-bmain{display:flex;flex-direction:column;gap:5px;min-width:0}
.im-row.owner .im-bmain{align-items:flex-end}
.im-row.worker .im-bmain{align-items:flex-start}
.im-filemedia{background:transparent;border:0;overflow:visible}
.im-filemedia img,.im-filemedia video{border-radius:18px}
.im-filemedia{position:relative}
.im-mediadl{position:absolute;top:8px;right:8px;z-index:3;width:40px;
height:40px;min-height:40px;border-radius:50%;border:0;padding:0;
background:rgba(20,20,24,.55);color:#fff;font-size:18px;line-height:1;
display:flex;align-items:center;justify-content:center;cursor:pointer}
.im-voicebar .voice-dl{flex:0 0 auto;width:36px;height:36px;
border-radius:50%;border:0;padding:0;background:transparent;
color:inherit;font-size:16px;cursor:pointer}
.im-filemedia .im-filecard{margin-top:6px;border:1px solid
color-mix(in srgb,var(--border) 75%,transparent);border-radius:14px}
.im-row.owner .im-bubble{border-bottom-right-radius:7px!important}
.im-row.worker .im-bubble{border-bottom-left-radius:7px!important}
/* 官方选项按钮 (owner 2026-12-17): 气泡内虚线边框整行按钮,
   点击发送对应回复; 已选/发送中禁用。 */
.im-options{display:flex;flex-direction:column;gap:7px;margin-top:9px}
.im-optbtn{display:block;width:100%;box-sizing:border-box;
min-height:44px;padding:9px 13px;border-radius:13px;
border:1.5px dashed color-mix(in srgb,currentColor 42%,transparent);
background:transparent;color:inherit;font:inherit;font-size:14.5px;
line-height:1.4;text-align:left;cursor:pointer;white-space:pre-wrap;
word-break:break-word}
.im-optbtn:active{background:color-mix(in srgb,currentColor 9%,transparent)}
.im-optbtn:disabled{opacity:.55;cursor:default}
.im-optbtn.picked{border-style:solid;
background:color-mix(in srgb,currentColor 10%,transparent)}
.im-bubble.has-options{width:min(430px,100%)}
.im-bavatar{width:28px;height:28px;font-size:11px;margin-top:15px}
.im-bhead{font-size:11px;gap:5px;margin:0 2px 2px}
.im-bhead .bn{font-size:12px}
.im-day{font-size:11px;padding:2px 10px}
.im-head{gap:6px;padding:5px 8px 3px}
.im-head .im-avatar{width:30px;height:30px;font-size:11px}
.im-title .n{font-size:13px}
.im-title .s{font-size:10.5px;margin-left:5px}
.im-head .im-quota{max-width:200px}
.im-tabs{padding:2px 10px 1px}
.im-tab{min-height:28px;padding:2px 10px;font-size:12px}
.im-tab-note{font-size:11px}
.im-composer{padding:3px 7px calc(5px + env(safe-area-inset-bottom))}
.im-composer textarea{font-size:15px;line-height:21px;
min-height:42px;height:42px;max-height:118px}
.im-card:not(.multiline){padding:2px 4px}
.im-card:not(.multiline) textarea{padding:9px 48px;min-height:42px}
.im-card:not(.multiline) .im-compose-tools{left:4px;right:4px;bottom:2px}
.im-card.multiline{padding:5px 7px 3px;border-radius:22px}
.im-card.multiline textarea{padding:4px 7px 0}
.im-compose-tools{min-height:38px}
.im-plus,.im-tool{min-height:44px;min-width:40px}
.im-plus{width:38px;height:38px}
.im-plus svg{width:21px;height:21px}
#micBtn svg{width:20px;height:20px}
.im-send{width:40px!important;height:40px;min-height:44px;min-width:40px}
.im-send svg{width:18px;height:18px}
.im-filecard{gap:9px;margin-top:8px;padding:9px 10px;border-radius:14px}
.im-filebadge{min-width:34px;height:34px;border-radius:9px;font-size:10px}
.im-filename{font-size:13.5px}
.im-filesize{font-size:11.5px}
.im-filedl{width:36px;height:36px}
.im-ctxmenu button{min-height:44px;font-size:14px}



/* 会话单按钮+弹窗切换（owner 2026-12-16）：只留一个按钮，
   点击弹窗列主会话+旁聊，旁聊行带改名铅笔。 */
.im-tabs{position:relative;overflow:visible}
/* 移动 tab 行 overflow-y:hidden 会裁掉旁聊弹窗 (19:35/21:10 两次实测
   手机弹窗 DOM 在但看不见、点了像没反应), 会话区只有一个按钮
   不需横滚。用 ID 选择器压过 mobile_css 后注入的同名类规则。 */
#sessionTabs{overflow:visible!important}
.im-syncstate{align-self:center;font-size:11px;color:var(--muted);white-space:nowrap}
.im-syncstate.bad{color:var(--red)}
.im-newpill[hidden]{display:none!important}
/* 官方浅紫条数胶囊 (owner 2026-12-16): 离底显示, 点击快速回底 */
.im-newpill{position:absolute;left:50%;transform:translateX(-50%);bottom:86px;z-index:95;pointer-events:auto;cursor:pointer;touch-action:manipulation;min-height:40px;border:0;border-radius:999px;padding:8px 16px;background:#e6d7f8;color:#111112;font-size:13px;font-weight:600;box-shadow:0 4px 16px rgba(90,60,160,.18)}
html[data-theme="dark"] .im-newpill{background:#3a3260;color:#efeaff}
.im-sessbtn{display:inline-flex;align-items:center;gap:6px;
min-height:32px;padding:4px 12px;border-radius:999px;
border:1px solid var(--border);background:var(--card);
color:var(--text);font-size:12.5px;font-weight:700;cursor:pointer;
max-width:min(78vw,340px)}
.im-sessbtn .nm{white-space:nowrap;overflow:hidden;
text-overflow:ellipsis}
.im-sessbtn .car{color:var(--muted);font-size:10px;flex:0 0 auto}
.im-sessbtn .bdg{background:var(--accent);color:#fff;border-radius:999px;
font-size:10px;padding:0 6px;flex:0 0 auto}
.im-sessmenu{position:absolute;left:12px;top:calc(100% + 4px);
z-index:90;width:min(320px,calc(100vw - 32px));background:var(--card);
border:1px solid var(--border);border-radius:16px;padding:6px;
box-shadow:0 14px 44px rgba(0,0,0,.20);display:none;
max-height:46dvh;overflow-y:auto}
.im-sessmenu.show{display:block}
.im-sessrow{display:flex;align-items:center;gap:4px;border-radius:11px}
.im-sessrow.active{background:var(--bg);outline:1px solid var(--border)}
.im-sessmain{flex:1;min-width:0;display:flex;align-items:center;
gap:7px;min-height:44px;padding:6px 10px;border:0;background:none;
color:var(--text);font-size:13.5px;cursor:pointer;text-align:left}
.im-sessmain .nm{flex:1;min-width:0;white-space:nowrap;
overflow:hidden;text-overflow:ellipsis}
.im-sessmain .ck{color:var(--accent);font-weight:700;flex:0 0 auto}
.im-sessmain .src{font-size:10.5px;color:var(--muted);flex:0 0 auto}
.im-sessmain .bdg{background:var(--accent);color:#fff;
border-radius:999px;font-size:10px;padding:0 6px;flex:0 0 auto}
.im-renamebtn{flex:0 0 auto;width:40px;height:40px;border:0;
background:none;color:var(--muted);cursor:pointer;font-size:14px;
border-radius:10px}
.im-renamebtn:hover{background:var(--bg);color:var(--text)}
.im-archivebtn{flex:0 0 auto;min-width:44px;height:40px;border:0;
background:none;color:var(--muted);cursor:pointer;font-size:12.5px;
border-radius:10px;padding:0 6px}
.im-archivebtn:hover{background:var(--bg);color:var(--red)}
.im-archivebtn:disabled{opacity:.55;cursor:default}
.im-sessedit{display:flex;gap:6px;align-items:center;padding:6px}
.im-sessedit input{flex:1;min-width:0;height:40px;min-height:40px;font-size:16px;
padding:0 12px;border:1px solid var(--border);border-radius:10px;
background:var(--bg);color:var(--text)}
.im-sessedit button{height:40px;min-height:40px;padding:0 14px;
border-radius:10px;border:1px solid var(--border);cursor:pointer;
background:var(--card);color:var(--text);font-size:13px}
.im-sessedit .save{background:var(--text);color:var(--card);
border-color:var(--text);font-weight:700}
.im-sessnote{font-size:12px;color:var(--muted);padding:8px 10px}

.im-skel{display:flex;flex-direction:column;gap:10px;padding:12px}
.im-skel i{display:block;height:54px;border-radius:14px;
background:linear-gradient(90deg,var(--bg) 25%,color-mix(in srgb,var(--accent) 12%,var(--bg)) 50%,var(--bg) 75%);
background-size:200% 100%;animation:imSkel 1.2s ease-in-out infinite}
@keyframes imSkel{from{background-position:200% 0}to{background-position:-200% 0}}
@media (prefers-reduced-motion:reduce){.im-skel i{animation:none}}

/* PC 全屏三栏（owner 2026-12-16 21:22 参考图）：成员侧栏+对话+
   右侧面板常驻可收起。桌面面板由 JS 移为 .im 第三栏（不再是
   锚点弹窗），panelBtn/关闭钮收起展开；手机保持锚点弹窗不变。 */
/* 窄桌面 761-1023: 双栏收窄不挤压 (2026-12-18 截图) */
@media (min-width:761px) and (max-width:1023px){
body:has(.im) .wrap{padding:10px 12px 12px}
.im{grid-template-columns:248px minmax(0,1fr);gap:10px;
height:calc(100dvh - 44px);min-height:440px}
.im-msgs{padding:14px 16px 16px}
.im-row{max-width:88%}
.im-head .im-quota{max-width:220px}
.im-composer{padding:6px 12px 10px}
}
@media (min-width:1024px){
body:has(.im) .wrap{padding:14px 22px 16px}
.im{grid-template-columns:330px minmax(0,1fr);gap:14px;
height:calc(100dvh - 64px);min-height:480px}
.im.panel-open{grid-template-columns:330px minmax(0,1fr) 384px}
.im-panel{border-radius:18px}
.im-msgs{padding:16px 26px 18px}
.im-row{max-width:min(76%,860px)}
.im-composer{padding:6px 22px 12px}
.im-card{max-width:980px;margin:0 auto}
.im-drawer{position:static;width:auto;min-height:0}
.im-drawer.show{display:flex}
.im-drawer-box{flex:1;min-height:0;max-height:none;width:100%;
border-radius:18px;box-shadow:none;
background:color-mix(in srgb,var(--card) 94%,var(--bg));
border-color:color-mix(in srgb,var(--border) 55%,transparent)}
.im-list-head h2{font-size:17px}
}
@media (min-width:1024px) and (max-width:1400px){
.im{grid-template-columns:282px minmax(0,1fr)}
.im.panel-open{grid-template-columns:282px minmax(0,1fr) 340px}
.im-msgs{padding-left:18px;padding-right:18px}
}
@media (min-width:1600px){
.im{grid-template-columns:360px minmax(0,1fr)}
.im.panel-open{grid-template-columns:360px minmax(0,1fr) 420px}
.im-msgs{padding-left:44px;padding-right:44px}
}
"""


CHATS_CSS += """
/* 微信式会话列表/手势/表情/语音/转发/多选 */
.im-worker-wrap{position:relative;overflow:hidden;border-radius:14px;margin:1px 0;background:var(--card)}
.im-worker-wrap .im-worker{position:relative;z-index:1;background:var(--card);
touch-action:pan-y}
.im-worker-wrap.pinned .im-worker{background:color-mix(in srgb,var(--accent) 7%,var(--card))}
.im-avatar-badge{position:absolute;top:-5px;right:-7px;z-index:3;min-width:19px;
height:19px;padding:0 5px;border-radius:999px;background:#ff3b30;color:#fff;
font-size:11px;font-weight:800;display:flex;align-items:center;justify-content:center;
border:2px solid var(--card);box-sizing:border-box}
.im-avatar-badge.muted{background:#aeaeb2}
.im-wtime{margin-left:auto}
.im-listmenu{position:fixed;z-index:130;width:210px;background:var(--card);
border:1px solid var(--border);border-radius:18px;padding:6px;display:none;
box-shadow:0 14px 44px rgba(0,0,0,.22)}
.im-listmenu.show{display:block}
.im-listmenu button{display:flex;width:100%;min-height:46px;align-items:center;
border:0;background:transparent;color:var(--text);border-radius:12px;
padding:0 14px;font-size:15px;cursor:pointer;text-align:left}
.im-listmenu button:hover{background:var(--bg)}
.im-readmeta{font-size:11px;color:var(--muted);margin-top:3px;text-align:right}
.im-readmeta.read{color:var(--accent)}
.im-row.selecting{cursor:pointer}
.im-select-dot{align-self:center;width:24px;height:24px;border-radius:50%;
border:2px solid var(--border);flex:0 0 auto;display:flex;align-items:center;
justify-content:center;color:#fff;font-size:14px;background:var(--card)}
.im-row.selected .im-select-dot{background:var(--accent);border-color:var(--accent)}
.im-selectbar{display:none;align-items:center;gap:8px;padding:8px 10px;
border-top:1px solid var(--border);background:var(--card)}
.im-selectbar.show{display:flex}
.im-selectbar button{flex:1;min-height:44px;border:1px solid var(--border);
border-radius:12px;background:var(--bg);color:var(--text);font-weight:700;cursor:pointer}
.im-emoji-panel{display:none;grid-template-columns:repeat(8,1fr);gap:2px;
padding:8px 4px 2px;max-height:240px;overflow-y:auto}
.im-emoji-panel.show{display:grid}
.im-emoji-panel button{min-width:0;min-height:44px;border:0;background:transparent;
font-size:25px;border-radius:10px;cursor:pointer;padding:0}
.im-emoji-panel button:active{background:var(--bg)}
.im-voicebar{display:flex;align-items:center;gap:9px;
width:min(300px,74vw);min-height:48px;box-sizing:border-box;
border-radius:16px;background:color-mix(in srgb,currentColor 7%,transparent);
color:inherit;cursor:pointer;padding:6px 10px;font:inherit;text-align:left;
touch-action:manipulation;-webkit-tap-highlight-color:transparent}
.im-voicebar .play{width:36px;height:36px;border-radius:50%;flex:0 0 auto;
border:0;display:flex;align-items:center;justify-content:center;
background:color-mix(in srgb,currentColor 12%,transparent);color:inherit;
font-size:14px;cursor:pointer;padding:0}
.im-voicebar .voice-main{flex:1;min-width:0;display:flex;
flex-direction:column;gap:1px}
.im-voicebar .wave{letter-spacing:2px;opacity:.55;white-space:nowrap;
overflow:hidden;font-size:12px;line-height:1}
.im-voicebar .voice-prog{width:100%;height:20px;margin:0;cursor:pointer;
accent-color:#7c5cd6}
.im-voicebar .voice-time{font-size:12px;opacity:.7;white-space:nowrap;
font-variant-numeric:tabular-nums}
.im-voicebar audio{display:none!important}
.im-voicebar.playing .wave{opacity:.95}
.im-forward-list{display:flex;flex-direction:column;gap:2px;max-height:52dvh;overflow-y:auto}
.im-forward-list button{display:flex;align-items:center;gap:10px;width:100%;
box-sizing:border-box;min-height:52px;border:0;background:transparent;
color:var(--text);border-radius:12px;padding:7px 10px;cursor:pointer;
text-align:left;font-size:15px}
.im-forward-list button:hover{background:var(--bg)}
.im-forward-list .fw-main{flex:1;min-width:0;display:flex;
flex-direction:column;gap:1px}
.im-forward-list .fw-name{overflow:hidden;text-overflow:ellipsis;
white-space:nowrap;font-weight:600}
.im-forward-list .fw-sub{font-size:12px;color:var(--muted);
overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.im-forward-list .fw-tag{flex:0 0 auto;font-size:11px;font-weight:700;
color:var(--accent);border:1px solid color-mix(in srgb,
var(--accent) 45%,transparent);border-radius:999px;padding:2px 8px}
.im-forward-list .fw-chev{flex:0 0 auto;color:var(--muted);font-size:18px}
.im-forward-list .fw-note{font-size:12.5px;color:var(--muted);
padding:10px;line-height:1.5}
#forwardBack{display:none}
#forwardModal.step-session #forwardBack{display:block}
.im-forward-preview{background:var(--bg);border-radius:12px;padding:10px 12px;
font-size:13.5px;color:var(--muted);max-height:96px;overflow:hidden;margin-bottom:10px;
white-space:pre-wrap;word-break:break-word}
.im-chat.swipe-back{transition:none;will-change:transform}
.im-chat.swipe-return{transition:transform .18s ease}
/* 通用液态玻璃顶栏: 头像+名字+绿点 / 额度胶囊+设置 */
.im-head{position:relative;z-index:20}
.im-quota-capsule{display:none}
.im-online-dot{display:none}


"""

CHATS_CSS += """
/* composer 工具位: + 表情 | 输入 | 听写/发送；无按住说话 */
.im-card:not(.multiline) textarea{padding-left:88px;padding-right:52px}
.im-card.has-text:not(.multiline) textarea{padding-right:52px}

"""


CHATS_CSS += """
/* 微信式悬浮头: 不要顶栏, 返回/会话选择/额度/更多悬浮;
   头像名称移除, 会话框选择移到顶行 (手机端) */


"""

CHATS_CSS += """
/* 私聊页原生群聊 (2026-12-18): 搜索框右加号新建群,
   合并列表点群在第二栏打开群对话 */
.im-searchrow{display:flex;gap:8px;align-items:center}
.im-searchrow input{flex:1;min-width:0;height:36px;min-height:36px;
border-radius:999px;padding:0 14px;font-size:14px}

.im-list-head{padding:10px 12px;background:transparent!important;
border:0!important;box-shadow:none!important;
-webkit-backdrop-filter:none!important;backdrop-filter:none!important;
margin:0!important;border-radius:0!important}
.im-searchrow input{border:1px solid color-mix(in srgb,#fff 55%,var(--border));
background:color-mix(in srgb,var(--card) 72%,transparent);
-webkit-backdrop-filter:blur(20px) saturate(1.8);
backdrop-filter:blur(20px) saturate(1.8);
box-shadow:inset 0 1px 0 rgba(255,255,255,.6),0 8px 24px rgba(0,0,0,.12);
color:var(--text);outline:none}
.im-newgroup,.im-entrybtn{border:1px solid color-mix(in srgb,#fff 55%,var(--border));
background:color-mix(in srgb,var(--card) 72%,transparent);
-webkit-backdrop-filter:blur(20px) saturate(1.8);
backdrop-filter:blur(20px) saturate(1.8);
box-shadow:inset 0 1px 0 rgba(255,255,255,.6),0 8px 24px rgba(0,0,0,.12)}
.im-newgroup,.im-entrybtn{flex:0 0 auto;width:36px;height:36px;
min-height:36px;border-radius:50%;border:1px solid var(--border);
background:var(--card);color:var(--text);font-size:22px;
line-height:1;cursor:pointer}
.im-entrybtn{display:grid;place-items:center;padding:0}
.im-entrybtn svg{width:20px;height:20px}
.im-group{display:none;min-height:0;min-width:0;height:100%;grid-area:1/2/2/3}
.im-list{grid-area:1/1/2/2}
.im-chat{grid-area:1/2/2/3}
@media(min-width:761px){
.im.show-group .im-list{display:block}
.im.show-group .im-chat{display:none!important}
}

.im.show-group .im-chat{display:none!important}
.im.show-group .im-group{display:block}

"""

CHATS_CSS += """
/* 表情面板锚定图标悬浮矩形 (2026-12-18 真机巨圆遮输入):
   脱离输入胶囊, 在输入区上方弹出, 不撑高不遮输入。 */
.im-emoji-panel{position:absolute;left:8px;right:8px;bottom:calc(100% + 8px);
z-index:120;width:auto;max-width:336px;box-sizing:border-box;
grid-template-columns:repeat(auto-fill,minmax(40px,1fr));
background:var(--card);border:1px solid var(--border);border-radius:18px;
box-shadow:0 18px 50px rgba(0,0,0,.24);padding:8px;
max-height:min(216px,36dvh);overflow-y:auto;overscroll-behavior:contain}
/* 悬浮胶囊输入框 (owner 2026-12-18): 私聊/群聊统一。桌面端输入框浮在
   消息区上方、居中限宽 980px、带阴影; 单行全圆角胶囊, 多行大圆角卡片。 */
@media (min-width:761px){
.im-composer{padding:10px 22px 18px}
.grp-composer{padding:10px 22px 18px;background:transparent;border:0}
.im-card,.grp-card{max-width:980px;margin:0 auto;
box-shadow:0 10px 30px rgba(0,0,0,.14),0 2px 8px rgba(0,0,0,.06)}
.im-card:focus-within,.grp-card:focus-within{
box-shadow:0 10px 30px rgba(0,0,0,.16),0 2px 8px rgba(0,0,0,.08)}
.im-card:not(.multiline),.grp-card:not(.multiline){border-radius:999px}
.im-card.multiline,.grp-card.multiline{border-radius:26px}}
/* 对话内容通屏 + 输入胶囊去外框 (owner 2026-12-18): 桌面消息行占满,
   胶囊只留圆角背景壳, 无边框/阴影/焦点圈。 */
@media (min-width:761px){
.im-row,.grp-row{max-width:100%}
.im-card,.grp-card{border:0!important;box-shadow:none!important}
.im-card:focus-within,.grp-card:focus-within{border:0!important;box-shadow:none!important}
.im-composer,.grp-composer{background:transparent!important;border:0!important}
}
/* 对话区连外框也去掉 (owner 2026-12-18): 右侧聊天面板三端通屏 */
@media (min-width:761px){
.im-chat{border:0!important;box-shadow:none!important;border-radius:0!important}
.im-panel:has(.im-chat){border:0!important;box-shadow:none!important;
border-radius:0!important;background:transparent!important}
.im-chat,.im-msgs{background:transparent!important}
}
/* 消息区铺满 + 顶栏/输入栏悬浮 (owner 2026-12-18): 桌面端消息占满整块,
   顶栏与输入栏浮在消息层之上, 消息上下留白避开覆盖层。
   背景恢复官方取色 #fcfcfc / 深色 #17171c; 顶栏胶囊; 输入框恢复可见边框阴影。 */
@media (min-width:761px){
.im-chat{position:relative;overflow:hidden;background:#fcfcfc!important}
.im-msgs{position:absolute!important;inset:0;padding:140px 26px 124px!important;
background:#fcfcfc!important}
html[data-theme="dark"] .im-chat,html[data-theme="dark"] .im-msgs{background:#17171c!important}
.im-head{position:absolute;top:10px;left:16px;right:16px;z-index:22;
border:1px solid color-mix(in srgb,#fff 55%,var(--border))!important;
border-radius:999px!important;padding:7px 14px!important;
background:color-mix(in srgb,var(--card) 78%,transparent)!important;
-webkit-backdrop-filter:blur(22px) saturate(1.8);backdrop-filter:blur(22px) saturate(1.8);
box-shadow:inset 0 1px 0 rgba(255,255,255,.55),0 8px 24px rgba(0,0,0,.10)}
.im-tabs,.im-pinbar{position:absolute;left:16px;right:16px;z-index:23}
.im-tabs{top:86px}.im-pinbar{top:132px}
.im-composer{position:absolute;bottom:0;left:0;right:0;z-index:22;
background:var(--card)!important;border-top:1px solid var(--border)!important}
.im-card{border:1px solid color-mix(in srgb,#fff 50%,var(--border))!important;
background:color-mix(in srgb,var(--card) 66%,transparent)!important;
box-shadow:inset 0 1px 0 rgba(255,255,255,.55),0 10px 30px rgba(0,0,0,.10)!important}
.im-newpill{bottom:124px!important}
}
"""

CHATS_CSS += """
/* iOS 26 液态玻璃 (Liquid Glass) 统一皮肤 owner 2026-12-19:
   半透明模糊 + 内部高光 + 边缘亮线 + 彩色辉光, 明暗双主题; 整页覆盖。 */
:root{
  --lg-tint: 235,235,245;
  --lg-fill: rgba(255,255,255,.58);
  --lg-fill-strong: rgba(255,255,255,.72);
  --lg-fill-soft: rgba(255,255,255,.42);
  --lg-stroke: rgba(255,255,255,.75);
  --lg-inner: rgba(255,255,255,.62);
  --lg-shadow: rgba(28,32,60,.16);
  --lg-glow: rgba(120,140,255,.20);
}
html[data-theme="dark"]:root{
  --lg-tint: 26,26,34;
  --lg-fill: rgba(38,38,48,.62);
  --lg-fill-strong: rgba(48,48,60,.78);
  --lg-fill-soft: rgba(32,32,42,.5);
  --lg-stroke: rgba(255,255,255,.20);
  --lg-inner: rgba(255,255,255,.12);
  --lg-shadow: rgba(0,0,0,.42);
  --lg-glow: rgba(140,150,255,.16);
}
.im-panel,.im-list-head,.im-head,.im-quota-capsule,.im-panelbtn,.im-more,.im-back,
.im-card,.im-sessbtn,.im-searchrow input,.im-newgroup,.im-entrybtn,
.grp-head,.grp-iconbtn,.grp-card,.grp-side-head,.grp-sheet,
.im-listmenu,.im-ctxmenu,.im-embed-sheet,.grp-menu,.grp-atpanel,.im-emoji-panel,
.im-forward-preview,.im-filecard,.grp-file,.grp-side-close{
  background:var(--lg-fill)!important;
  -webkit-backdrop-filter:blur(28px) saturate(2) brightness(1.06)!important;
  backdrop-filter:blur(28px) saturate(2) brightness(1.06)!important;
  border:1px solid var(--lg-stroke)!important;
  box-shadow:inset 0 1px 0 var(--lg-inner),inset 0 -1px 0 rgba(255,255,255,.14),
             0 10px 30px var(--lg-shadow),0 0 0 1px var(--lg-glow)!important;
}
/* 列表项: 选中态液态胶囊 */
.im-worker-wrap,.im-worker{background:transparent!important}
.im-worker{transition:background .2s ease,box-shadow .2s ease,transform .2s ease}
.im-worker:hover{background:var(--lg-fill-soft)!important}
.im-worker.active,.im-worker-wrap.pinned .im-worker{
  background:color-mix(in srgb,var(--accent) 16%,var(--lg-fill))!important;
  border:1px solid color-mix(in srgb,var(--accent) 45%,var(--lg-stroke))!important;
  box-shadow:inset 0 1px 0 var(--lg-inner),0 6px 20px color-mix(in srgb,var(--accent) 22%,transparent)!important;
  border-radius:16px!important}
/* 对话区消息气泡: 液态玻璃 (提高特异性压过旧实心规则) */
.im-row.worker .im-bubble,.im-row.owner .im-bubble,
.grp-row .grp-bubble,.im-bubble,.grp-bubble{
  background:var(--lg-fill-soft)!important;
  -webkit-backdrop-filter:blur(20px) saturate(1.8);backdrop-filter:blur(20px) saturate(1.8);
  border:1px solid var(--lg-stroke)!important;
  box-shadow:inset 0 1px 0 var(--lg-inner),0 6px 18px var(--lg-shadow)!important}
.im-row.owner .im-bubble,.grp-row.owner .grp-bubble{
  background:color-mix(in srgb,#a78bfa 30%,var(--lg-fill))!important}
html[data-theme="dark"] .im-row.owner .im-bubble,
html[data-theme="dark"] .grp-row.owner .grp-bubble{
  background:color-mix(in srgb,#6d5ba8 40%,var(--lg-fill))!important}
/* 页面背景: 柔和渐变 + 光斑 */
body:has(.im){background:
  radial-gradient(1100px 700px at 12% -10%,rgba(150,170,255,.20),transparent 60%),
  radial-gradient(900px 620px at 105% 5%,rgba(190,150,255,.16),transparent 55%),
  linear-gradient(160deg,#f4f5fa 0%,#eef0f7 52%,#e9ecf6 100%)!important;
  background-attachment:fixed!important}
html[data-theme="dark"] body:has(.im){background:
  radial-gradient(1000px 680px at 10% -10%,rgba(90,110,220,.20),transparent 60%),
  radial-gradient(900px 640px at 100% 0%,rgba(140,90,220,.14),transparent 55%),
  linear-gradient(160deg,#16161d 0%,#101016 60%,#0c0c11 100%)!important}
.im-chat,.im-msgs,.grp-chat,.grp-msgs{background:transparent!important}

@media (min-width:761px){
 .im-panel:has(.im-list){background:var(--lg-fill)!important;
   -webkit-backdrop-filter:blur(30px) saturate(1.9);backdrop-filter:blur(30px) saturate(1.9);
   border-radius:22px!important}
}
/* 输入胶囊: 高特异性覆盖旧的去边框规则 */
.im-composer .im-card,.grp-composer .grp-card{
  border:1px solid var(--lg-stroke)!important;
  box-shadow:inset 0 1px 0 var(--lg-inner),0 8px 26px var(--lg-shadow)!important;
  border-radius:999px!important;background:var(--lg-fill)!important}
html[data-theme="dark"] .im-composer .im-card,
html[data-theme="dark"] .grp-composer .grp-card{
  border:1px solid var(--lg-stroke)!important;
  box-shadow:inset 0 1px 0 var(--lg-inner),0 8px 26px var(--lg-shadow)!important}
/* 群聊输入区外层与私聊统一: 只留胶囊本体, 外层无底/框/影/模糊
   (2026-12-20 真机群聊多一圈矩形外框底)。 */
.grp-composer{background:transparent!important;border:0!important;
  box-shadow:none!important;border-radius:0!important;
  -webkit-backdrop-filter:none!important;backdrop-filter:none!important}
"""



CHATS_CSS += """
/* 手机桌面版高度锁可见区 (2026-12-20 真机输入框在屏外):
   980 桌面视口缩放后 100dvh 按大视口算, 比 Chrome 可见区高,
   底部输入栏被挤出屏。用 visualViewport 实时高度 (--mh-app-h,
   pwa.DESKTOP_VIEWPORT 首帧脚本维护) 锁整页, 输入栏贴可见底部;
   键盘弹起时高度同步收缩。桌面端同口径, 布局不变。 */
html:has(.im),body:has(.im){height:var(--mh-app-h,100%);overflow:hidden;
overscroll-behavior:none}
html:has(.im){background:var(--bg)}
/* 壳锚 visualViewport 可见区: 键盘平移 offsetTop 时整壳跟随,
   输入栏贴键盘上方, 不再整页顶飞/露黑块 (2026-12-20 真机)。 */
body:has(.im) .wrap{position:fixed;top:var(--mh-vv-top,0px);
left:var(--mh-vv-left,0px);width:var(--mh-vv-width,100%);margin:0;
height:var(--mh-app-h,100%);max-height:var(--mh-app-h,100%);
box-sizing:border-box;background:inherit}
.im{height:100%!important;min-height:0!important}
.im-list,.im-chat,.im-group,.grp,.grp-chat{min-height:0;height:100%}
.im-composer,.grp-composer{bottom:0!important}
/* 整页手动缩放可拖动 (2026-12-21): 原生缩放锁死防点输入框
   自动放大, 双指捏合由 pwa 脚本 transform 整页 (含列表+聊天),
   放大后单指拖动平移; 不放行原生捏合, 原生永不参与。 */
body:has(.im) .wrap{transform:translate(var(--mh-pan-x,0px),
var(--mh-pan-y,0px)) scale(var(--mh-zoom,1));transform-origin:0 0}
html.mh-zoomed body:has(.im) .wrap{will-change:transform}
html,body,.im,.im-msgs,.grp-msgs,.im-workers,.grp{
touch-action:pan-x pan-y}
.im-worker-wrap .im-worker,.im-drawer-body{
touch-action:pan-y}
"""

CHATS_BODY = """
<style>""" + CHATS_CSS + """</style>
<div class="im" id="imRoot">
<section class="im-panel im-list">
<div class="im-list-head">
<div class="im-searchrow"><input type="search" id="imSearch"
placeholder="搜索" autocomplete="off">
<button type="button" id="newGroupBtn" class="im-newgroup"
aria-label="新建群聊" title="新建群聊">+</button>
<button type="button" id="membersBtn" class="im-entrybtn"
aria-label="技师" title="技师"><svg viewBox="0 0 24 24"
fill="none" stroke="currentColor" stroke-width="1.8"
stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
<circle cx="9" cy="8" r="3.2"/><path d="M3.5 19c.7-3 2.8-4.5 5.5-4.5s4.8 1.5 5.5 4.5"/>
<path d="M16 5.4a3.2 3.2 0 0 1 0 5.9M17.8 14.7c1.6.5 2.7 1.9 3.2 4.3"/></svg></button>
<button type="button" id="settingsBtn" class="im-entrybtn"
aria-label="设置" title="设置"><svg viewBox="0 0 24 24"
fill="none" stroke="currentColor" stroke-width="1.8"
stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
<path d="M12 15.2a3.2 3.2 0 1 0 0-6.4 3.2 3.2 0 0 0 0 6.4Z"/><path d="M19.4 15a1.7 1.7 0 0 0 .34 1.87l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06A1.7 1.7 0 0 0 15 19.4a1.7 1.7 0 0 0-1 1.55V21a2 2 0 1 1-4 0v-.09A1.7 1.7 0 0 0 9 19.4a1.7 1.7 0 0 0-1.87.34l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06A1.7 1.7 0 0 0 4.6 15a1.7 1.7 0 0 0-1.55-1H3a2 2 0 1 1 0-4h.09A1.7 1.7 0 0 0 4.6 9a1.7 1.7 0 0 0-.34-1.87l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06A1.7 1.7 0 0 0 9 4.6a1.7 1.7 0 0 0 1-1.55V3a2 2 0 1 1 4 0v.09a1.7 1.7 0 0 0 1 1.51 1.7 1.7 0 0 0 1.87-.34l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06A1.7 1.7 0 0 0 19.4 9c.24.6.86 1 1.51 1H21a2 2 0 1 1 0 4h-.09a1.7 1.7 0 0 0-1.51 1Z"/></svg></button></div>
</div>
<div class="im-workers" id="workerList"><div class="im-skel"
aria-label="加载中"><i></i><i></i><i></i><i></i><i></i><i></i></div></div>
</section>
<section class="im-panel im-chat">
<div class="im-head">
<button type="button" class="im-back" id="backBtn"
aria-label="返回列表"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m14.5 5.5-6 6.5 6 6.5"/></svg></button>
<div class="im-headmain" id="headIdentity" title="点击切换私聊对象">
<div class="im-avatar" id="headAvatar">—</div>
<div class="im-title"><div class="n" id="detailTitle">选一位技师</div>
<div class="s" id="detailMeta">左侧点一位技师开始私聊</div>
<div id="detailQuota"></div></div></div>
<div class="im-quota-capsule" id="quotaCapsule" title="长按同步额度"><span class="qdot"></span><span id="quotaCapsuleText">额度 —</span></div>
<div class="im-headbtns"><button type="button" class="im-panelbtn" id="panelBtn"
aria-label="打开面板" aria-haspopup="dialog"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><rect x="3.5" y="4.5" width="17" height="15" rx="3.5"/><path d="M15 4.5v15"/></svg></button>
<button type="button" class="im-more" id="moreBtn"
aria-label="设置" title="设置" aria-haspopup="menu"><svg viewBox="0 0 24 24" fill="currentColor"><circle cx="12" cy="5" r="1.7"/><circle cx="12" cy="12" r="1.7"/><circle cx="12" cy="19" r="1.7"/></svg></button></div>
</div>
<div class="im-menu right" id="moreMenu" role="menu"
style="position:absolute;top:52px;right:14px;bottom:auto">
<button type="button" data-more="member">成员详情</button>
<button type="button" data-more="email">邮箱</button>
<button type="button" data-more="ability">能力与模型</button>
<button type="button" data-more="soul">灵魂/文件</button>
<div class="im-menu-sep"></div>
<button type="button" data-more="memory">记忆联搜</button>
<button type="button" data-more="works">作品墙</button>
<button type="button" data-more="export">导出 Markdown</button>
</div>
<div class="im-switch" id="switchMenu" role="menu" aria-label="切换私聊对象"></div>
<div class="im-tabs" id="sessionTabs"></div>
<div class="im-pinbar" id="pinBar"></div>
<div class="im-msgs" id="msgList">
<div class="im-empty">还没有打开对话。<br>
历史气泡来自对话记录。</div></div>
<button type="button" id="newMsgPill" class="im-newpill" hidden>有新消息 ↓</button>
<div class="im-composer">
<div class="im-card" id="composerCard">
<div class="im-attach" id="attachRow"></div>
<textarea id="composer" rows="1" autocomplete="off"
aria-label="私聊消息输入框" placeholder="先选一位技师"></textarea>
<div class="im-emoji-panel" id="emojiPanel" aria-label="表情"></div>
<div class="im-compose-tools">
<button type="button" class="im-tool im-plus" id="plusBtn"
aria-label="添加附件与动作" aria-haspopup="menu"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg></button>
<button type="button" class="im-tool" id="emojiBtn"
aria-label="表情" aria-haspopup="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><path d="M8.5 14.5c1 1.2 2.2 1.8 3.5 1.8s2.5-.6 3.5-1.8"/><circle cx="9" cy="9.5" r=".6" fill="currentColor"/><circle cx="15" cy="9.5" r=".6" fill="currentColor"/></svg></button>
<span class="spacer"></span>
<button type="button" class="im-tool" id="micBtn"
aria-label="听写"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/></svg></button>
<button type="button" class="im-send" id="sendBtn" disabled
aria-label="发送私聊消息"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V5M5 12l7-7 7 7"/></svg></button>
</div>
<div class="im-menu" id="plusMenu" role="menu">
<button type="button" data-plus="camera"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 8h3l2-3h6l2 3h3v11H4Z"/><circle cx="12" cy="13" r="3.5"/></svg>相机</button>
<button type="button" data-plus="photo"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="9" cy="9" r="2"/><path d="m21 15-4.5-4.5L6 21"/></svg>照片</button>
<button type="button" data-plus="video"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="6" width="13" height="12" rx="3"/><path d="m16 10 5-3v10l-5-3"/></svg>视频</button>
<button type="button" data-plus="file"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8Z"/><path d="M14 3v5h5"/></svg>文件</button>
<div class="im-menu-sep"></div>
<button type="button" data-plus="task">📋 派任务</button>
</div>
<input type="file" id="cameraInput" accept="image/*" capture="environment">
<input type="file" id="photoInput" accept="image/*">
<input type="file" id="videoInput" accept="video/*">
<input type="file" id="fileInput">
</div>
</div>
<div class="im-selectbar" id="selectBar">
<button type="button" data-select-act="forward">转发</button>
<button type="button" data-select-act="copy">复制</button>
<button type="button" data-select-act="delete">删除</button>
<button type="button" data-select-act="cancel">取消</button></div>
<div class="im-modal" id="forwardModal" role="dialog" aria-modal="true"
aria-labelledby="forwardTitle"><div class="im-sheet">
<h3 id="forwardTitle">转发给</h3>
<div class="im-sheet-sub" id="forwardSub"></div>
<div class="im-forward-preview" id="forwardPreview"></div>
<div class="im-forward-list" id="forwardList"></div>
<div class="im-sheet-btns"><button type="button" id="forwardBack">‹ 返回选人</button><button type="button" id="forwardCancel">取消</button></div>
</div></div>
<div class="im-modal" id="contractModal" role="dialog"
aria-modal="true" aria-labelledby="contractTitle">
<div class="im-sheet">
<h3 id="contractTitle">派任务</h3>
<p class="im-sheet-sub">填了随这条消息一起派发；取消不丢已填内容，
清空才删除。</p>
<label>期望产出<input id="contractExpected" type="text"
placeholder="如：完整剧本大纲卷 md" autocomplete="off"></label>
<label>验收标准<input id="contractAcceptance" type="text"
placeholder="如：十一场齐全、结尾留钩子" autocomplete="off"></label>
<div class="im-sheet-btns">
<button type="button" class="im-sheet-clear"
id="contractClear">清空</button>
<button type="button" id="contractCancel">取消</button>
<button type="button" class="im-sheet-save"
id="contractSave">保存</button>
</div>
</div>
</div>
<div class="im-modal" id="infoModal" role="dialog" aria-modal="true"
aria-labelledby="infoTitle">
<div class="im-sheet">
<h3 id="infoTitle"></h3>
<div id="infoBody" style="font-size:14px;line-height:1.7"></div>
<div class="im-sheet-btns">
<button type="button" id="infoClose">关闭</button>
<button type="button" class="im-sheet-save" id="infoAction"
style="display:none"></button>
</div>
</div>
</div>

<div class="im-drawer" id="panelDrawer" role="dialog"
aria-modal="true" aria-labelledby="drawerTitle">
<div class="im-drawer-box">
<div class="im-drawer-head"><h3 id="drawerTitle">面板</h3>
<button type="button" class="im-drawer-close" id="drawerClose"
aria-label="关闭面板">×</button></div>
<div class="im-drawer-tabs" id="drawerTabs">
<button type="button" class="im-drawer-tab active"
data-dtab="scheduled">定时 <span data-dcount="scheduled"></span></button>
<button type="button" class="im-drawer-tab"
data-dtab="files">文件 <span data-dcount="files"></span></button>
<button type="button" class="im-drawer-tab"
data-dtab="memory">记忆</button>
</div>
<div class="im-drawer-body" id="drawerBody"></div>
</div>
</div>
</section>
<section class="im-group" id="imGroup">
<style>
.grp{display:grid;grid-template-columns:minmax(0,1fr) 300px;
gap:12px;height:100%;min-height:0}
.grp-new{width:100%;margin-top:10px;padding:11px;border:0;
border-radius:12px;background:var(--text);color:var(--card);
font-weight:700;cursor:pointer;min-height:44px}
.grp-sub{color:var(--muted);font-size:12px;margin-top:3px;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.grp-chat{position:relative;display:flex;flex-direction:column;
height:100%;min-height:0;min-width:0;width:100%;box-sizing:border-box}
.grp-head{display:flex;align-items:center;gap:8px;padding:10px 12px;
border-bottom:1px solid var(--border)}
.grp-back{display:none}
.grp-title{flex:1;min-width:0}
.grp-title .n{font-weight:800;font-size:16px;white-space:nowrap;
overflow:hidden;text-overflow:ellipsis}
.grp-title .s{color:var(--muted);font-size:12px}
.grp-dot{display:inline-block;width:9px;height:9px;border-radius:50%;
background:#34c759;margin-left:5px;vertical-align:middle}
.grp-iconbtn{width:40px;height:40px;min-width:40px;border-radius:50%;
border:1px solid var(--border);background:var(--card);
color:var(--text);cursor:pointer;font-size:17px}
/* 指挥官开关 (2026-12-20): 开=不 @ 自动派活, 关=只沉淀 */
#grpCmdBtn.cmd-off,#grpReviewBtn.cmd-off{opacity:.38;filter:grayscale(1)}
.grp-msgs{flex:1;overflow:auto;padding:14px 12px 20px;
background:var(--bg);overflow-anchor:none}
/* 快速回底胶囊 (老板 2026-12-18): 与私聊 .im-newpill 同款,
   离底显示 N 条消息/新消息, 点击快速回底。bottom 由 JS 按
   输入区实际高度定位, PC/手机同口径。 */
.grp-newpill[hidden]{display:none!important}
.grp-newpill{position:absolute;left:50%;transform:translateX(-50%);
bottom:132px;z-index:95;pointer-events:auto;cursor:pointer;
touch-action:manipulation;min-height:40px;border:0;
border-radius:999px;padding:8px 16px;background:#e6d7f8;
color:#111112;font-size:13px;font-weight:600;
box-shadow:0 4px 16px rgba(90,60,160,.18)}
html[data-theme="dark"] .grp-newpill{background:#3a3260;color:#efeaff}
.grp-row{display:flex;gap:8px;margin:14px 0;align-items:flex-start}
.grp-row.owner{flex-direction:row-reverse}
.grp-bava{width:36px;height:36px;flex:0 0 auto;border-radius:50%;
display:grid;place-items:center;background:#e9eaeb;color:#555;
font-size:12px;font-weight:750;overflow:hidden}
.grp-bava img{width:100%;height:100%;object-fit:contain}
.grp-bava.owner{background:#dbc6f1;color:#5b4a8a}
.grp-bmain{max-width:min(72%,620px);min-width:0}
.grp-row.owner .grp-bmain{text-align:right}
.grp-bhead{font-size:11px;color:var(--muted);margin:0 3px 4px}
.grp-bubble{display:inline-block;text-align:left;padding:9px 12px;
border-radius:16px;background:#e9eaeb;color:#111112;
white-space:pre-wrap;word-break:break-word;line-height:1.45;
font-size:15px}
.grp-row.owner .grp-bubble{background:#dbc6f1}
.grp-bubble.has-options{width:min(520px,100%);box-sizing:border-box}
.grp-options{display:flex;flex-direction:column;gap:7px;margin-top:9px}
.grp-optbtn{display:block;width:100%;box-sizing:border-box;
min-height:44px;padding:9px 13px;border-radius:13px;
border:1.5px dashed color-mix(in srgb,currentColor 42%,transparent);
background:transparent;color:inherit;font:inherit;font-size:14.5px;
line-height:1.4;text-align:left;cursor:pointer;white-space:pre-wrap;
word-break:break-word}
.grp-optbtn:active{background:color-mix(in srgb,currentColor 9%,transparent)}
.grp-optbtn:disabled{opacity:.55;cursor:default}
.grp-optbtn.picked{border-style:solid;
background:color-mix(in srgb,currentColor 10%,transparent)}
.grp-quote{font-size:12px;color:var(--muted);border-left:3px solid
#b7a6e8;padding:2px 8px;margin-bottom:6px;text-align:left}
.grp-file{display:block;margin-top:7px;padding:9px 11px;
border-radius:12px;background:var(--card);color:var(--text);
text-decoration:none;border:1px solid var(--border);
text-align:left;font-size:13px}
.grp-media{margin:0 0 6px;text-align:left;position:relative;
width:fit-content;max-width:100%}
.grp-row.owner .grp-media{margin-left:auto}
.grp-mediadl{position:absolute;top:8px;right:8px;z-index:3;width:40px;
height:40px;min-height:40px;border-radius:50%;border:0;padding:0;
background:rgba(20,20,24,.55);color:#fff;font-size:18px;line-height:1;
display:flex;align-items:center;justify-content:center;cursor:pointer}
.grp-voicebar .voice-dl{flex:0 0 auto;width:36px;height:36px;
border-radius:50%;border:0;padding:0;background:transparent;
color:inherit;font-size:16px;cursor:pointer}
.grp-lb-dl{position:absolute;top:14px;left:14px;z-index:2;width:48px;
height:48px;min-height:48px;border-radius:50%;border:0;padding:0;
background:rgba(255,255,255,.14);color:#fff;font-size:20px}
.grp-row.owner .grp-media{text-align:right}
.grp-media img{display:block;max-width:min(320px,100%);
max-height:420px;width:auto;height:auto;min-height:160px;
border-radius:14px;cursor:zoom-in;background:var(--card);
object-fit:contain}
.grp-row.owner .grp-media img{margin-left:auto}
.grp-media video{display:block;width:min(320px,100%);
aspect-ratio:16/9;max-height:420px;border-radius:14px;
background:#000;object-fit:contain}
.grp-voicebar{display:flex;align-items:center;gap:9px;
width:min(300px,74vw);min-height:48px;box-sizing:border-box;
border-radius:16px;background:color-mix(in srgb,currentColor 7%,transparent);
cursor:pointer;padding:6px 10px;text-align:left;
touch-action:manipulation;-webkit-tap-highlight-color:transparent}
.grp-row.owner .grp-voicebar{margin-left:auto}
.grp-voicebar .play{width:36px;height:36px;border-radius:50%;flex:0 0 auto;
border:0;display:flex;align-items:center;justify-content:center;
background:color-mix(in srgb,currentColor 12%,transparent);color:inherit;
font-size:14px;cursor:pointer;padding:0}
.grp-voicebar .voice-main{flex:1;min-width:0;display:flex;
flex-direction:column;gap:1px}
.grp-voicebar .wave{letter-spacing:2px;opacity:.55;white-space:nowrap;
overflow:hidden;font-size:12px;line-height:1}
.grp-voicebar .voice-prog{width:100%;height:20px;margin:0;cursor:pointer;
accent-color:#7c5cd6}
.grp-voicebar .voice-time{font-size:12px;opacity:.7;white-space:nowrap;
font-variant-numeric:tabular-nums}
.grp-voicebar audio{display:none!important}
.grp-voicebar.playing .wave{opacity:.95}
.grp-att-err{font-size:12px;color:var(--muted);margin-top:3px;
text-align:left}
.grp-resend{display:inline-block;margin-left:8px;padding:3px 12px;
border:1px solid var(--border);border-radius:999px;
background:var(--card);color:var(--text);cursor:pointer;
font-size:12px;min-height:28px}
.grp-lightbox{position:fixed;inset:0;z-index:200;display:none;
background:rgba(0,0,0,.92);align-items:center;
justify-content:center;padding:16px;box-sizing:border-box}
.grp-lightbox.show{display:flex}
.grp-lightbox img{max-width:100%;max-height:100%;
border-radius:10px;object-fit:contain}
.grp-lightbox video{max-width:100%;max-height:100%;
border-radius:10px;background:#000}
.grp-lb-open{position:absolute;top:8px;left:8px;z-index:3;
width:40px;height:40px;min-height:40px;border-radius:50%;
border:0;padding:0;background:rgba(20,20,24,.55);color:#fff;
font-size:17px;display:flex;align-items:center;
justify-content:center;cursor:pointer}
.grp-sys{text-align:center;color:var(--muted);font-size:12px;
margin:14px auto;max-width:92%;width:fit-content;
padding:7px 12px;border-radius:14px;line-height:1.5;
background:color-mix(in srgb,var(--card) 72%,transparent);
border:1px solid color-mix(in srgb,var(--border) 70%,transparent)}
.grp-read{font-size:11px;color:var(--muted);margin-top:3px}
.grp-read.read{color:#7c6cf0}
.grp-composer{padding:9px 10px calc(9px + env(safe-area-inset-bottom));
border-top:1px solid var(--border);background:var(--card)}
.grp-plus{width:40px;height:44px;min-width:40px;border:0;
background:transparent;color:var(--text);cursor:pointer;
display:inline-flex;align-items:center;justify-content:center;
border-radius:50%;padding:0}
.grp-plus svg{width:23px;height:23px}
.grp-plus:hover{background:color-mix(in srgb,var(--bg) 70%,var(--card))}
.grp-plus.rec{color:#d33}
.grp-plusmenu{display:none;position:absolute;left:8px;
bottom:calc(100% + 8px);z-index:121;min-width:190px;max-width:calc(100vw - 16px);
padding:6px;border-radius:16px;background:var(--card);
border:1px solid var(--border);box-shadow:0 18px 50px rgba(0,0,0,.24)}
.grp-plusmenu.show{display:block}
.grp-plusmenu button{display:block;width:100%;text-align:left;border:0;
background:none;color:var(--text);padding:11px 12px;border-radius:10px;
cursor:pointer;font-size:14.5px;min-height:44px}
.grp-plusmenu button:hover{background:var(--bg)}
.grp-atpanel{display:none;position:absolute;left:8px;right:8px;
bottom:calc(100% + 8px);z-index:122;max-width:360px;
max-height:min(264px,40dvh);overflow-y:auto;overscroll-behavior:contain;
padding:6px;border-radius:16px;background:var(--card);
border:1px solid var(--border);box-shadow:0 18px 50px rgba(0,0,0,.24)}
.grp-atpanel.show{display:block}
.grp-atpanel button{display:block;width:100%;text-align:left;border:0;
background:none;color:var(--text);padding:10px 12px;border-radius:10px;
cursor:pointer;font-size:14.5px;min-height:42px}
.grp-atpanel button.active,.grp-atpanel button:hover{background:var(--bg)}
.grp-atpanel button.picked{background:color-mix(in srgb,#2e9e5b 14%,var(--card))}
.grp-atpanel button.picked::after{content:'✓';float:right;color:#2e9e5b;font-weight:800}
.grp-inputrow{display:flex;gap:7px;align-items:flex-end}
.grp-inputrow textarea{flex:1;min-width:0;box-sizing:border-box;
min-height:44px;
max-height:120px;resize:none;padding:11px 13px;border-radius:22px;
border:1px solid var(--border);background:var(--bg);
color:var(--text);font-size:15px;line-height:1.4}
.grp-send{width:44px;height:44px;min-width:44px;border:0;
border-radius:50%;background:#c9b8f5;color:#3d2b6b;font-size:18px;
cursor:pointer}
.grp-attach{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:7px}
.grp-chip{font-size:12px;padding:5px 9px;border-radius:999px;
background:var(--bg);border:1px solid var(--border)}
.grp-chip button{border:0;background:none;color:inherit;cursor:pointer}
.grp-side{padding:14px;overflow:auto;background:var(--card);
color:var(--text);box-sizing:border-box}
.grp-side h3{margin:4px 0 10px;font-size:15px}
.grp-side-head{display:flex;align-items:center;gap:8px}
.grp-side-head h3{flex:1;margin:0}
.grp-side-close{display:none;align-items:center;gap:2px;
border:1px solid var(--border);background:var(--bg);
color:var(--text);border-radius:999px;padding:7px 13px;
cursor:pointer;min-height:40px;font-size:14px}
.grp-side-scrim{display:none}
.grp-members{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));
gap:8px;margin:8px 0 4px}
.grp-member{display:flex;flex-direction:column;gap:3px;padding:9px 10px;
border:1px solid var(--border);border-radius:12px;background:var(--bg);
font-size:13px;min-width:0}
.grp-member .nm{font-weight:650;white-space:nowrap;overflow:hidden;
text-overflow:ellipsis}
.grp-member .st{color:var(--muted);font-size:11px;overflow-wrap:anywhere}
.grp-member .st.failed{color:#d33}
.grp-retry{flex:0 0 auto;border:1px solid var(--border);
background:var(--bg);color:var(--text);border-radius:999px;
padding:6px 12px;cursor:pointer;min-height:36px;font-size:13px}
.grp-concl{padding:10px;border:1px solid var(--border);
border-radius:12px;margin-bottom:8px;font-size:13px;line-height:1.45}
.grp-concl .tag{font-weight:800;margin-right:6px}
.grp-concl.done .tag{color:#16a34a}
.grp-concl.todo .tag{color:#d97706}
.grp-concl button{border:1px solid var(--border);background:var(--bg);
color:var(--text);border-radius:999px;padding:4px 9px;cursor:pointer;
margin:7px 5px 0 0}
.grp-modal{position:fixed;inset:0;z-index:90;display:none;
background:rgba(0,0,0,.32)}
.grp-modal.show{display:block}
.grp-sheet{position:fixed;width:min(560px,calc(100vw - 16px));
max-height:calc(100dvh - 16px);overflow:auto;overscroll-behavior:contain;
background:var(--card);color:var(--text);border-radius:18px;
border:1px solid var(--border);box-shadow:0 18px 50px rgba(0,0,0,.28);
padding:0 16px 14px;box-sizing:border-box;
animation:grp-pop .16s ease-out}
@keyframes grp-pop{from{opacity:0;transform:scale(.96)}to{opacity:1}}
.grp-sheet h3{position:sticky;top:0;z-index:2;margin:0 -16px 10px;
padding:14px 16px 10px;background:var(--card);
border-bottom:1px solid var(--border);font-size:16px}
.grp-sheet input[type="text"],.grp-sheet textarea{width:100%;
box-sizing:border-box;padding:11px 12px;border:1px solid var(--border);
border-radius:12px;background:var(--bg);color:var(--text);
font-size:15px;margin-bottom:10px}
.grp-pick{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));
gap:6px;margin:8px 0}
.grp-pick label{display:flex;gap:7px;align-items:center;padding:7px 9px;
border:1px solid var(--border);background:var(--bg);
border-radius:11px;cursor:pointer;min-height:40px;box-sizing:border-box;
font-size:13.5px;min-width:0}
.grp-pick input{width:17px;height:17px;flex:0 0 auto;margin:0}
.grp-pick label:hover{background:var(--bg)}
.grp-pick label span{min-width:0;overflow-wrap:anywhere}
.grp-fwd-sess{max-height:34dvh;overflow-y:auto}
.grp-sheet .row{position:sticky;bottom:-14px;z-index:2;
display:flex;gap:9px;justify-content:flex-end;flex-wrap:wrap;
margin:12px -16px -14px;padding:11px 16px
calc(11px + env(safe-area-inset-bottom));
background:var(--card);border-top:1px solid var(--border)}
.grp-sheet .row button{border:1px solid var(--border);
background:var(--bg);color:var(--text);border-radius:12px;
padding:10px 16px;cursor:pointer;min-height:44px}
.grp-sheet .row button.primary{background:var(--text);
color:var(--card);border-color:var(--text);font-weight:750}
.grp-menu{position:fixed;z-index:95;display:none;min-width:176px;
padding:6px;border-radius:14px;background:var(--card);
border:1px solid var(--border);box-shadow:0 14px 40px rgba(0,0,0,.2)}
.grp-menu.show{display:block}
.grp-menu button{display:block;width:100%;text-align:left;border:0;
background:none;color:var(--text);padding:10px 12px;
border-radius:9px;cursor:pointer;font-size:14px}
.grp-menu button:hover{background:var(--bg)}
.grp-emoji{display:none;grid-template-columns:repeat(8,1fr);gap:2px;
padding:8px 2px;max-height:190px;overflow:auto}
.grp-emoji.show{display:grid}
.grp-emoji button{min-width:0;border:0;background:none;font-size:24px;
padding:7px 0;cursor:pointer;border-radius:10px}
.grp-empty{padding:34px 18px;text-align:center;color:var(--muted);
line-height:1.7}
@media (max-width:1100px){
.grp{grid-template-columns:minmax(0,1fr)}
.grp-side{position:fixed;top:0;right:0;bottom:0;z-index:80;
width:min(320px,86vw);border-radius:0;transform:translateX(105%);
visibility:hidden;background:var(--card);color:var(--text);
transition:transform .22s,visibility 0s linear .22s;
box-shadow:-12px 0 36px rgba(0,0,0,.18);
padding:calc(14px + env(safe-area-inset-top)) 16px
calc(18px + env(safe-area-inset-bottom))}
.grp-side.show{transform:none;visibility:visible;
transition:transform .22s}
.grp-side-close{display:inline-flex}
.grp-side-scrim{display:block;position:fixed;inset:0;z-index:79;
background:rgba(0,0,0,.38);opacity:0;pointer-events:none;
transition:opacity .22s}
.grp-side-scrim.show{opacity:1;pointer-events:auto}
}

html[data-theme="dark"] .grp-bubble{background:#2c2c34;color:#f2f2f5}
html[data-theme="dark"] .grp-row.owner .grp-bubble{
background:#4a3a72;color:#fff}

.grp-composer{position:relative}
.grp-emoji{position:absolute;left:8px;right:8px;bottom:calc(100% + 8px);z-index:120;
width:auto;max-width:336px;box-sizing:border-box;
grid-template-columns:repeat(auto-fill,minmax(40px,1fr));background:var(--card);
border:1px solid var(--border);border-radius:18px;
box-shadow:0 18px 50px rgba(0,0,0,.24);padding:8px;
max-height:min(216px,36dvh);overflow-y:auto;overscroll-behavior:contain}

/* 共享上下文锚定图标弹窗 (2026-12-18 老板: 以图标为锚点):
   位置由 anchorSide() 按 #grpSideBtn 实时计算, 收回朝图标收缩。 */
.grp{grid-template-columns:minmax(0,1fr)}
.grp-side{position:fixed;inset:auto;top:0;left:0;
width:min(420px,calc(100vw - 16px));
height:auto;max-height:calc(100dvh - 16px);z-index:130;box-sizing:border-box;
background:var(--card);color:var(--text);border:1px solid var(--border);
border-radius:18px;box-shadow:0 18px 50px rgba(0,0,0,.26);
padding:0 16px 16px;overflow:auto;overscroll-behavior:contain;
visibility:hidden;opacity:0;transform:scale(.96);
transform-origin:top right;transition:opacity .16s,transform .16s,visibility 0s linear .16s}
.grp-side.show{visibility:visible;opacity:1;transform:none;transition:opacity .16s,transform .16s}
.grp-side-head{position:sticky;top:0;z-index:2;background:var(--card);
margin:0 -16px;padding:13px 16px 11px;border-bottom:1px solid var(--border)}
.grp-side-close{display:inline-flex;min-height:40px;padding:8px 14px;background:var(--bg)}
.grp-side-scrim{display:block;position:fixed;inset:0;z-index:129;
background:transparent;opacity:0;pointer-events:none}
.grp-side-scrim.show{opacity:1;pointer-events:auto}

/* 群聊输入框官方私聊同款 (2026-12-18 老板截图): 群聊区底色
   与私聊一致 #fcfcfc, 浅灰胶囊壳才看得见; 尺寸逐项对齐
   私聊最终值 (胶囊 padding2/4, 输入42高, 工具38);
   + 菜单窄宽180, 相机/照片/视频/文件/派任务 */
.grp-chat,.grp-msgs{background:#fcfcfc}
html[data-theme="dark"] .grp-chat,
html[data-theme="dark"] .grp-msgs{background:var(--card)}
.grp-composer{background:transparent;border:0;border-radius:0;
-webkit-backdrop-filter:none;backdrop-filter:none;
padding:3px 6px calc(5px + env(safe-area-inset-bottom))}
.grp-card{position:relative;border:0;border-radius:999px;
padding:2px 4px;background:color-mix(in srgb,var(--bg) 92%,var(--card));
box-shadow:none;transition:border-radius .18s ease}
.grp-card textarea{display:block;width:100%;box-sizing:border-box;
border:0;background:transparent;resize:none;outline:none;
font:inherit;font-size:15px;line-height:21px;color:var(--text);
min-height:42px;height:42px;max-height:118px;
padding:9px 48px 9px 88px;scrollbar-width:none;
-ms-overflow-style:none}
.grp-card textarea::-webkit-scrollbar{display:none;width:0;height:0}
.grp-card textarea::placeholder{color:var(--muted);opacity:1}
.grp-tools{display:flex;align-items:center;gap:2px;min-height:38px}
.grp-tools .spacer{flex:1}
.grp-card:not(.multiline) .grp-tools{position:absolute;left:4px;
right:4px;bottom:2px;pointer-events:none}
.grp-card:not(.multiline) .grp-tools button{pointer-events:auto}
.grp-card.multiline{border-radius:22px;padding:5px 7px 3px}
.grp-card.multiline textarea{padding:4px 7px 0}
.grp-tool{width:38px;height:38px;min-width:38px;min-height:44px;
border:0;border-radius:50%;background:transparent;color:var(--text);
cursor:pointer;display:inline-flex;align-items:center;
justify-content:center;padding:0}
.grp-tool svg{width:21px;height:21px}
.grp-tool:hover{background:color-mix(in srgb,var(--bg) 70%,var(--card))}
.grp-tool.rec{color:#d33}
.grp-card:not(.has-text) .grp-send{display:none!important}
.grp-card.has-text #grpMicBtn{display:none!important}
.grp-card.dictating #grpMicBtn{display:inline-flex!important}
.grp-card.dictating .grp-send{display:none!important}
.grp-send{width:40px;height:40px;min-width:40px;min-height:44px;border:0;
border-radius:50%;background:#c9bdf0;color:#2e2450;cursor:pointer;
display:inline-flex;align-items:center;justify-content:center;padding:0}
.grp-send svg{width:18px;height:18px}
.grp-attach{margin:2px 6px 0}
.grp-attach:empty{margin:0}
#grpQuote:not(:empty){margin:4px 8px 0}
.grp-plusmenu{left:6px;bottom:calc(100% + 8px);width:164px;min-width:164px;
max-width:calc(100vw - 24px);border-radius:18px;padding:6px}
.grp-plusmenu button{display:flex;align-items:center;justify-content:flex-start;text-align:left;gap:10px;
height:44px;min-height:44px;padding:0 12px;border-radius:12px;
font-size:14px}
.grp-plusmenu button svg{width:21px;height:21px;flex:0 0 auto}
.grp-plusmenu .grp-menu-sep{height:1px;background:var(--border);
margin:6px 4px}

/* 悬浮胶囊输入框 (owner 2026-12-18): 私聊/群聊统一。桌面端输入框浮在
   消息区上方、居中限宽 980px、带阴影; 单行全圆角胶囊, 多行大圆角卡片。 */
@media (min-width:761px){
.im-composer{padding:10px 22px 18px}
.grp-composer{padding:10px 22px 18px;background:transparent;border:0}
.im-card,.grp-card{max-width:980px;margin:0 auto;
box-shadow:0 10px 30px rgba(0,0,0,.14),0 2px 8px rgba(0,0,0,.06)}
.im-card:focus-within,.grp-card:focus-within{
box-shadow:0 10px 30px rgba(0,0,0,.16),0 2px 8px rgba(0,0,0,.08)}
.im-card:not(.multiline),.grp-card:not(.multiline){border-radius:999px}
.im-card.multiline,.grp-card.multiline{border-radius:26px}}
/* 对话内容通屏 + 输入胶囊去外框 (owner 2026-12-18): 桌面消息行占满,
   胶囊只留圆角背景壳, 无边框/阴影/焦点圈。 */
@media (min-width:761px){
.im-row,.grp-row{max-width:100%}
.im-card,.grp-card{border:0!important;box-shadow:none!important}
.im-card:focus-within,.grp-card:focus-within{border:0!important;box-shadow:none!important}
.im-composer,.grp-composer{background:transparent!important;border:0!important}
}
/* 对话区连外框也去掉 (owner 2026-12-18): 右侧聊天面板三端通屏 */
@media (min-width:761px){
.im-chat{border:0!important;box-shadow:none!important;border-radius:0!important}
.im-panel:has(.im-chat){border:0!important;box-shadow:none!important;
border-radius:0!important;background:transparent!important}
}
/* 群聊: 消息区铺满 + 顶栏/输入栏悬浮 (owner 2026-12-18)
   背景恢复 #fcfcfc / 深色 #17171c; 顶栏胶囊; 输入栏实底。 */
@media (min-width:761px){
.grp-chat{position:relative;overflow:hidden;background:#fcfcfc!important}
.grp-msgs{position:absolute!important;inset:0;padding:90px 26px 124px!important;
background:#fcfcfc!important}
html[data-theme="dark"] .grp-chat,html[data-theme="dark"] .grp-msgs{background:#17171c!important}
.grp-head{position:absolute;top:10px;left:16px;right:16px;z-index:22;
border:1px solid color-mix(in srgb,#fff 55%,var(--border))!important;
border-radius:999px!important;padding:7px 14px!important;
background:color-mix(in srgb,var(--card) 78%,transparent)!important;
-webkit-backdrop-filter:blur(22px) saturate(1.8);backdrop-filter:blur(22px) saturate(1.8);
box-shadow:inset 0 1px 0 rgba(255,255,255,.55),0 8px 24px rgba(0,0,0,.10)}
/* 底部与私聊一致: 输入区背景融进消息区, 无分界横线 */
.grp-composer{position:absolute;bottom:0;left:0;right:0;z-index:22;
background:transparent!important;border-top:0!important}
.grp-card{border:1px solid color-mix(in srgb,#fff 50%,var(--border))!important;
background:color-mix(in srgb,var(--card) 66%,transparent)!important;
box-shadow:inset 0 1px 0 rgba(255,255,255,.55),0 10px 30px rgba(0,0,0,.10)!important}
}
</style>
<div class="grp" id="grpRoot">
  <section class="grp-chat" id="grpChat">
    <div class="grp-head">
      <button class="grp-back" id="grpBack" type="button"
        aria-label="返回聊天列表">‹</button>
      <div class="grp-title">
        <div class="n"><span id="grpTitle">群聊</span><span
          class="grp-dot"></span></div>
        <div class="s" id="grpSub"></div>
      </div>
      <button class="grp-iconbtn" id="grpCmdBtn" type="button"
        aria-label="指挥官自动派活开关"
        title="领队指挥官：开（发活不用 @，先交领队拆派）">🎖</button>
      <button class="grp-iconbtn" id="grpReviewBtn" type="button"
        aria-label="剧本评审模式开关"
        title="剧本评审：串行互审，最后汇总定稿">📝</button>
      <button class="grp-iconbtn" id="grpSideBtn" type="button"
        aria-label="共享上下文">☰</button>
      <button class="grp-iconbtn" id="grpMoreBtn" type="button"
        aria-label="群设置" title="群设置">⚙</button>
    </div>
    <div class="grp-msgs" id="grpMsgs"></div>
    <button type="button" id="grpNewPill" class="grp-newpill"
      hidden>有新消息 ↓</button>
    <div class="grp-composer">
     <div class="grp-card" id="grpCard">
      <div class="grp-atpanel" id="grpAtPanel"></div>
      <div class="grp-plusmenu" id="grpPlusMenu" role="menu">
        <button type="button" data-gplus="camera"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 8h3l2-3h6l2 3h3v11H4Z"/><circle cx="12" cy="13" r="3.5"/></svg>相机</button>
        <button type="button" data-gplus="photo"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="9" cy="9" r="2"/><path d="m21 15-4.5-4.5L6 21"/></svg>照片</button>
        <button type="button" data-gplus="video"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="6" width="13" height="12" rx="3"/><path d="m16 10 5-3v10l-5-3"/></svg>视频</button>
        <button type="button" data-gplus="file"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8Z"/><path d="M14 3v5h5"/></svg>文件</button>
        <div class="grp-menu-sep"></div>
        <button type="button" id="grpDispatchBtn">📋 派任务</button>
      </div>
      <div class="grp-emoji" id="grpEmoji"></div>
      <div class="grp-attach" id="grpAttach"></div>
      <div id="grpQuote"></div>
      <textarea id="grpInput" rows="1" autocomplete="off"
        aria-label="群聊消息输入框"
        placeholder="发活，领队指挥官拆派（不用 @）"></textarea>
      <div class="grp-tools">
        <button type="button" class="grp-tool" id="grpPlusBtn"
          aria-label="添加附件与动作" aria-haspopup="menu"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg></button>
        <button type="button" class="grp-tool" id="grpEmojiBtn"
          aria-label="表情" aria-haspopup="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><path d="M8.5 14.5c1 1.2 2.2 1.8 3.5 1.8s2.5-.6 3.5-1.8"/><circle cx="9" cy="9.5" r=".6" fill="currentColor"/><circle cx="15" cy="9.5" r=".6" fill="currentColor"/></svg></button>
        <span class="spacer"></span>
        <button type="button" class="grp-tool" id="grpMicBtn"
          aria-label="听写"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/></svg></button>
        <button class="grp-send" id="grpSend" type="button"
          aria-label="发送"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V5M5 12l7-7 7 7"/></svg></button>
      </div>
      <input type="file" id="grpFile" hidden multiple>
     </div>
    </div>
  </section>
  <aside class="grp-side" id="grpSide"></aside>
</div>
<div class="grp-side-scrim" id="grpSideScrim"></div>
<div class="grp-modal" id="grpModal"><div class="grp-sheet"
  id="grpSheet"></div></div>
<div class="grp-menu" id="grpMenu"></div>
<div class="grp-lightbox" id="grpLightbox">
<button type="button" class="grp-lb-dl" id="grpLbDl"
aria-label="下载">⬇</button><img alt="">
<video controls playsinline style="display:none"></video></div>
</section>
<div class="im-embed-modal" id="embedModal" role="dialog" aria-modal="true"
aria-labelledby="embedTitle"><div class="im-embed-sheet">
<div class="im-embed-head"><h3 id="embedTitle"></h3>
<button type="button" id="embedClose">关闭</button></div>
<iframe id="embedFrame" title="内嵌弹窗"></iframe>
</div></div>
</div>
"""

try:
    from soul_modal import render_soul_modal as _render_soul_modal
    CHATS_BODY += _render_soul_modal()
    from ability_modal import render_ability_modal as _render_ability
    CHATS_BODY += _render_ability()
except Exception:  # noqa: BLE001 - 弹窗模块缺失不拖垮私聊页
    pass

CHATS_JS = r"""
let WORKERS = [], META = {}, QUOTA = {}, CURRENT = null, MODE = {};
let TARGET = '', PENDING = [], SENDING = false;
/* 统一会话状态: {kind:'w',wid,sid} | {kind:'g',gid}; null=纯列表态。
   私聊/群聊共用这一个变量驱动高亮与返回, 不再各用一套 (2026-12-19)。 */
let ACTIVE = null;
let ATTACH = [], UPLOADING = false;
let CONTRACT = null;
let CHAT_PREFS = {pinned:{}, muted:{}, read_at:{}};
let SELECT_MODE = false;
const SELECTED_MSGS = new Map();
let FORWARD_PAYLOAD = null;
let FORWARD_TARGET = '';
let AVATAR_URL = null, AVATAR_WID = null;
let AVATAR_VIDEO = {};  // scene -> objectURL（状态视频素材，取不到走 CSS 动态）
/* 必须动态读开关: 旧版 const 在进页时冻结, 关闭后气泡仍播
   动效 (owner 2026-12-17)。 */
function avatarMotionOn(){
  return (typeof avatarMotionEnabled === 'function')
    ? avatarMotionEnabled() : true;
}
/* 动态头像场景（参考 muse-hub avatarScene 状态机）：
   派发中=waking、生图/视频=making_something、工作中=working、
   完成=milestone_level_up、离线=offline、其余 idle。 */
function avatarScene(){
  if(!CURRENT) return 'idle';
  const m = META[CURRENT.worker_id] || {};
  const st = m.status || CURRENT.status || '';
  if(PENDING.some(p => p.worker_id === CURRENT.worker_id &&
     p.status === 'dispatching')) return 'waking';
  const step = String(m.current_step || m.step || CURRENT.current_step || '');
  if(st === '工作中' || (m.in_flight ?? CURRENT.in_flight ?? 0) > 0)
    return /生图|生成图片|生成视频|图片|视频|截图|image|video/i.test(step)
      ? 'making_something' : 'working';
  if((m.progress ?? CURRENT.progress) >= 100 &&
     /完成|回复完成/.test(step)) return 'milestone_level_up';
  return 'idle';
}
function avatarSceneFor(w){
  const m = workerMeta(w);
  const st = m.status || w.status || '';
  if(PENDING.some(p => p.worker_id === w.worker_id &&
     p.status === 'dispatching')) return 'waking';
  const step = String(m.current_step || m.step || w.current_step || '');
  if(st === '工作中' || (m.in_flight ?? w.in_flight ?? 0) > 0)
    return /生成.*(图片|图像|视频|截图)|(图片|图像|视频|截图).*生成|生图|文生图|图生图|画图|绘图|出图|screenshot|image|video/i.test(step)
      ? 'making_something' : 'working';
  if((m.progress ?? w.progress) >= 100 && /完成|通过/.test(step))
    return 'milestone_level_up';
  return 'idle';
}
const LIST_AVATAR_VIDEO = {};  // wid -> {scene:url}
const LIST_AVATAR_LOADING = new Set();
function listAvatarHtml(w, size){
  const scene = avatarSceneFor(w);
  const url = (LIST_AVATAR_VIDEO[w.worker_id] || {})[scene] ||
    (LIST_AVATAR_VIDEO[w.worker_id] || {}).idle;
  return motionAvatarHtml(w.worker_id, w.label, size, url, scene);
}
function ensureListAvatarVideos(){
  if(!avatarMotionOn()) return;
  preloadAvatarVideos(WORKERS.map(w => w.worker_id));
  WORKERS.forEach(w => {
    const scene = avatarSceneFor(w);
    const cache = LIST_AVATAR_VIDEO[w.worker_id] ||
      (LIST_AVATAR_VIDEO[w.worker_id] = {});
    const ready = cachedAvatarVideo(w.worker_id, scene);
    if(ready){ cache[scene] = ready; return; }
    const key = w.worker_id + ':' + scene;
    if(LIST_AVATAR_LOADING.has(key)) return;
    LIST_AVATAR_LOADING.add(key);
    loadAvatarMedia(w.worker_id, 'video', scene).then(url => {
      if(url){
        cache[scene] = url;
        renderWorkers(); renderSwitch();
        if(CURRENT && CURRENT.worker_id === w.worker_id) renderHead();
      }
    }).finally(() => LIST_AVATAR_LOADING.delete(key));
  });
}
let AVATAR_READY_TIMER = null;
document.addEventListener('mh-avatar-ready', ev => {
  /* 头像逐个就绪曾逐个整页重绘 (切换卡顿): 合并 250ms
     一次, 只刷侧栏/头部, 气泡只在当前成员头像到时刷。 */
  const wid = ev.detail && String(ev.detail.wid || '');
  clearTimeout(AVATAR_READY_TIMER);
  AVATAR_READY_TIMER = setTimeout(() => {
    if(WORKERS.length){ renderWorkers(); renderSwitch(); }
    if(CURRENT){ renderHead();
      if(!wid || wid === String(CURRENT.worker_id))
        renderMessages(); }
  }, 250);
});
/* 开关实时生效: 关时气泡/侧栏/头部/切换弹窗全换静态,
   开时补拉并恢复动画 (含其他标签页 storage 同步)。 */
function applyAvatarMotionChange(){
  if(WORKERS.length){ renderWorkers(); renderSwitch(); }
  if(CURRENT){ renderHead(); renderMessages(); }
  if(avatarMotionOn()){
    ensureListAvatarVideos();
    if(CURRENT) loadAvatar(CURRENT.worker_id);
  }
}
document.addEventListener('mh-avatar-motion',
  applyAvatarMotionChange);
window.addEventListener('storage', e => {
  if(e.key === 'muse-avatar-motion' ||
     e.key === 'musehub-avatar-motion')
    applyAvatarMotionChange();
});
/* 气泡头像（owner 2026-12-16 定版）：每条挂头像名字时间，头部收窄版 */
const STATUS_DOT = {'工作中':'working','待命':'ready','离线':'offline'};
function avatarText(label, wid){
  if(String(wid) === 'leader') return '领';
  const lab = String(label || '').trim();
  if(/^\d+\s*号/.test(lab)) return lab.match(/^\d+/)[0];
  if(/^\d+$/.test(String(wid || ''))) return String(wid);
  const cleaned = lab.replace(/mhub-[\w-]+/gi, '')
    .replace(/号技师$/, '').trim();
  return cleaned ? cleaned.slice(0, 1) : '成';
}
/* 非数字 member id(mhub-...)头像 fallback/activity 不把
   raw id 里的数字当编号显示。 */
if(typeof avatarSpec === 'function'){
  const _baseAvatarSpec = avatarSpec;
  avatarSpec = function(wid, label){
    const spec = _baseAvatarSpec(wid, label);
    if(spec && !spec.image &&
       (String(wid || '').startsWith('mhub-') ||
        String(label || '').includes('mhub-')))
      spec.text = avatarText(label, wid);
    return spec;
  };
}
function fmtTime(iso){
  const p = localParts(iso);
  if(!p) return iso ? String(iso).slice(5, 16).replace('T', ' ') : '';
  const hm = p.hour + ':' + p.minute;
  if(fmtLocalDay(iso) === todayLocal()) return hm;
  return Number(p.month) + '月' + Number(p.day) + '日 ' + hm;
}
function dayLabel(iso){
  const p = localParts(iso);
  if(!p) return '';
  const day = fmtLocalDay(iso);
  if(day === todayLocal()) return '今天';
  if(day === fmtLocalDay(Date.now() - 86400000)) return '昨天';
  return p.year + '年' + Number(p.month) + '月' + Number(p.day) + '日';
}
function qBarRow(label, pct, pctText, suffix){
  const cls = pct === null ? '' : (pct >= 99 ? 'full'
    : (pct >= 95 ? 'crit' : (pct >= 80 ? 'warn' : '')));
  const fill = pct === null ? ''
    : '<i class="' + cls + '" style="width:' +
      Math.min(100, Math.max(0, pct)) + '%"></i>';
  return '<div class="im-qrow"><span class="im-qlabel">' + label +
    '</span><div class="im-qbar">' + fill + '</div>' +
    '<span class="im-qpct">' + esc(pctText) + '</span>' +
    '<span class="im-qsuffix">' + esc(suffix || '') + '</span></div>';
}
function quotaBarHtml(wid){
  // owner 2026-12-16：额度双条「周/永」，与技师卡同规格；
  // 80 橙 / 95 深橙 / 99 红，读不到空条占位不猜数
  let snap = QUOTA[wid];
  if(!snap && wid === 'leader'){
    const lw = WORKERS.find(w => w.worker_id === 'leader');
    snap = lw && lw.quota;
  }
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
  const stale = snap && snap.stale
    ? '<div class="im-qrow"><span class="im-qlabel"></span>' +
      '<span class="im-qpct"></span>' +
      '<span class="im-qsuffix">数据已过期</span></div>' : '';
  return '<div class="im-quota" data-quota-sync="' + esc(wid) +
    '" title="长按额度条同步最新额度">' +
    qBarRow('周', pct, weekPct, weekSuffix) +
    qBarRow('永', extraPct, extraPctText, extraSuffix) + stale + '</div>';
}
function channelName(c){
  if(c === 'proto') return '协议';
  if(c === 'browser') return '浏览器主对话';
  return c || '';
}
function statusName(s){
  return {'sent':'已发送','failed':'发送失败','dispatching':'发送中',
    'confirming':'发送确认中','uncertain':'发送结果不确定',
    'reported':'已回单','done':'已完成','registered':'已登记未派',
    'blocked':'被前置阻塞','received':'已收到',
    'checkpoint':'检查点'}[s] || s || '';
}
let TOAST_TIMER = null, TOAST_META = null;
let TOAST_QUEUE = [];
function hideToast(){
  clearTimeout(TOAST_TIMER); TOAST_META = null;
  const el = document.getElementById('imToast');
  if(el){ el.className = 'im-toast'; el.onclick = null; }
  const next = TOAST_QUEUE.shift();
  if(next) showResult(next.ok, next.text, next.onClick,
    next.kind, next.meta);
}
function hideToastFor(wid, kind, sid){
  if(TOAST_META && String(TOAST_META.worker_id) === String(wid) &&
     (!kind || TOAST_META.kind === kind) &&
     (sid === undefined ||
      String(TOAST_META.session_id || '') === String(sid || '')))
    hideToast();
}
function showResult(ok, text, onClick, kind, meta){
  if(kind === 'message' && meta && isMuted(meta.worker_id))
    return;  // 免打扰: 不弹 toast, 未读角标保留
  // 多成员同时新消息逐条提示, 不互相覆盖 (应用全局)。
  if(TOAST_META && kind === 'message' &&
     TOAST_META.kind === 'message' && meta &&
     String(TOAST_META.worker_id) !== String(meta.worker_id)){
    TOAST_QUEUE.push({ok, text, onClick, kind, meta});
    return;
  }
  // owner 2026-12-16：不要 composer 下方常驻提示行，改短暂 toast
  let el = document.getElementById('imToast');
  if(!el){
    el = document.createElement('div');
    el.id = 'imToast';
    el.setAttribute('role', 'status');
    document.body.appendChild(el);
  }
  clearTimeout(TOAST_TIMER);
  TOAST_META = meta || null;
  el.onclick = null;
  if(!text){ el.className = 'im-toast'; return; }
  el.textContent = text;
  el.className = 'im-toast show' + (ok ? '' : ' bad') +
    (onClick ? ' clickable' : '') + (kind ? ' ' + kind : '');
  if(onClick) el.onclick = () => { hideToast(); onClick(); };
  // 新消息提示自动消失; 已读切入由 hideToastFor 立即清
  TOAST_TIMER = setTimeout(hideToast,
    kind === 'message' ? 5000 : onClick ? 8000 :
    (ok ? 2400 : 4200));
}
function autoGrow(){
  const t = $('#composer');
  t.style.height = '46px';
  const need = t.scrollHeight + 2;
  t.style.height = Math.max(46, Math.min(need, 128)) + 'px';
  const card = $('#composerCard');
  if(card) card.classList.toggle('multiline', need > 54);
}
function updateComposer(){
  const t = $('#composer'), b = $('#sendBtn');
  if(!t || !b) return;
  b.disabled = SENDING || UPLOADING || !CURRENT ||
    (!t.value.trim() && !ATTACH.length);
  b.classList.toggle('sending', SENDING);
  const card = $('#composerCard');
  if(card) card.classList.toggle('has-text',
    !!t.value.trim() || ATTACH.length > 0 || SENDING);
  b.setAttribute('aria-label', SENDING ? '发送中' : '发送私聊消息');
  t.placeholder = CURRENT ? (innerWidth <= 380 ? '发消息'
    : '发送给 ' + displayLabel(CURRENT))
    : '先选一位技师';
  updateContractEntry();
  renderChatAttach();
}
function renderChatAttach(){
  const row = $('#attachRow');
  if(!row) return;
  const chips = [];
  if(typeof QUOTE !== 'undefined' && QUOTE) chips.push(
    '<span class="im-chip quote"><span>引用「' +
    esc(QUOTE.replace(/\s+/g, ' ').slice(0, 60)) +
    (QUOTE.length > 60 ? '…' : '') + '」</span>' +
    '<button type="button" data-unquote="1" ' +
    'aria-label="取消引用">×</button></span>');
  chips.push(...ATTACH.map((a, i) =>
    '<span class="im-chip"><span>📎 ' + esc(a.name) + '</span>' +
    '<button type="button" data-unattach="' + i +
    '" aria-label="移除附件">×</button></span>'));
  if(CONTRACT && contractAllowed(CURRENT)) chips.push(
    '<span class="im-chip task">' +
    '<button type="button" class="im-chip-main" data-chip-task="1">' +
    '📋 派任务 · 已填</button>' +
    '<button type="button" data-unchip-task="1" ' +
    'aria-label="删除派任务">×</button></span>');
  if(UPLOADING) chips.push(
    '<span class="im-chip"><span>上传中…</span></span>');
  row.innerHTML = chips.join('');
  row.classList.toggle('show', chips.length > 0);
}
function currentContract(){
  return CONTRACT;
}
function openContractModal(){
  if(CURRENT && !contractAllowed(CURRENT)){
    showResult(false, '领队不作派单对象。');
    return;
  }
  // 弹窗输入，取消保留草稿，保存后只留小 chip
  if(CONTRACT){
    $('#contractExpected').value = CONTRACT.expected_output || '';
    $('#contractAcceptance').value = CONTRACT.acceptance || '';
  }
  $('#contractModal').classList.add('show');
  setTimeout(() => $('#contractExpected').focus(), 60);
}
function closeContractModal(){
  $('#contractModal').classList.remove('show');
}
function saveContract(){
  if(CURRENT && !contractAllowed(CURRENT)){
    CONTRACT = null; closeContractModal();
    updateComposer();
    showResult(false, '领队不作派单对象。');
    return;
  }
  const expected = $('#contractExpected').value.trim();
  const acceptance = $('#contractAcceptance').value.trim();
  if(!expected && !acceptance){
    CONTRACT = null;
    showResult(true, '派任务未填写，已清除。');
  }else{
    CONTRACT = {};
    if(expected) CONTRACT.expected_output = expected;
    if(acceptance) CONTRACT.acceptance = acceptance;
    showResult(true, '派任务已保存，随消息派发。');
  }
  closeContractModal();
  updateComposer();
}
function clearContract(){
  CONTRACT = null;
  $('#contractExpected').value = '';
  $('#contractAcceptance').value = '';
  closeContractModal();
  updateComposer();
  showResult(true, '派任务已删除。');
}
async function uploadFile(file){
  if(!CURRENT){ showResult(false, '先选一位技师。'); return; }
  if(!file) return;
  if(file.size > 100 * 1024 * 1024){
    showResult(false, '文件超过 100MB 上限。'); return;
  }
  UPLOADING = true; updateComposer();
  try{
    let res = null;
    for(let attempt = 0; attempt < 2; attempt++){
      const fd = new FormData();
      fd.append('file', file);
      try{
        res = await fetch('/admin/api/chats/' +
          encodeURIComponent(CURRENT.worker_id) + '/upload',
          {method:'POST',
           headers:{'Authorization':'Bearer ' + SESSION}, body: fd});
      }catch(netErr){
        if(attempt === 0){
          showResult(true, '网络中断，自动重试上传…');
          await new Promise(r => setTimeout(r, 2500));
          continue;
        }
        throw netErr;
      }
      if([502, 503, 504].includes(res.status) && attempt === 0){
        showResult(true, '服务重启中，自动重试上传…');
        await new Promise(r => setTimeout(r, 2500));
        continue;
      }
      break;
    }
    let data = {}; try{ data = await res.json(); }catch(e){}
    if(res.status === 401){
      localStorage.removeItem('musehub-admin-session');
      location.replace('/?login=1'); return;
    }
    if(!res.ok || !data.ok)
      throw new Error(data.detail || ('HTTP ' + res.status));
    ATTACH.push(data.file);
    showResult(true, '附件已上传');
    UPLOADING = false; updateComposer();
    return data.file;
  }catch(e){
    showResult(false, '上传失败：' + e.message);
  }
  UPLOADING = false; updateComposer();
}
function fitViewport(){
  const root = $('#imRoot');
  if(root) root.style.height = '';
}
function protoOn(){
  if(CURRENT && typeof CURRENT.protocol_enabled === 'boolean')
    return CURRENT.protocol_enabled;
  return !!MODE.protocol_enabled;
}
function renderMode(){
  const mb = $('#modeBanner'); if(!mb) return;
  mb.innerHTML = protoOn()
    ? '协议已开启 · 1 对 1 私聊'
    : '协议已关闭 · 走浏览器主对话';
}
function workerMeta(w){
  return META[w.worker_id] || {};
}
function contractAllowed(obj, wid){
  const id = String(wid !== undefined ? wid
    : (obj && obj.worker_id) || '');
  return id !== 'leader' && !(obj && (obj.role === 'leader' ||
    obj.is_leader === true));
}
function displayLabel(obj, wid){
  const id = String(wid !== undefined ? wid
    : (obj && obj.worker_id) || '');
  const label = typeof obj === 'string' ? obj
    : (obj && obj.label) || '';
  if(label && !/^mhub-[\w-]+$/i.test(String(label).trim()))
    return label;
  if(id === 'leader') return '领队';
  if(/^\d+$/.test(id)) return id + '号技师';
  return '成员';
}
function memberLabel(wid){
  const w = WORKERS.find(x => String(x.worker_id) === String(wid));
  return displayLabel(w || null, wid);
}
function updateContractEntry(){
  const btn = document.querySelector('[data-plus="task"]');
  const allowed = !CURRENT || contractAllowed(CURRENT);
  if(btn) btn.style.display = allowed ? '' : 'none';
  if(CURRENT && !allowed && CONTRACT){
    CONTRACT = null;
    const e1 = $('#contractExpected');
    const e2 = $('#contractAcceptance');
    if(e1) e1.value = '';
    if(e2) e2.value = '';
  }
}
let UNREAD_SEEN = null, UNREAD_SYNCING = false;
function unreadTargetSid(wid){
  const w = WORKERS.find(x =>
    String(x.worker_id) === String(wid));
  if(!w || !(Number(w.unread_total) > 0)) return '';
  return String((w.unread_target &&
    w.unread_target.session_id) || '');
}
function currentRemainingUnread(){
  if(!CURRENT) return 0;
  const sides = (CURRENT.side_chats || [])
    .filter(x => x.session_id !== TARGET)
    .reduce((a, x) => a + (Number(x.unread) || 0), 0);
  const main = TARGET
    ? (Number((CURRENT.main || {}).unread) || 0) : 0;
  const total = Math.max(0, Number(CURRENT.unread_total) || 0);
  const targetSid = String((CURRENT.unread_target &&
    CURRENT.unread_target.session_id) || '');
  // 未读在其他会话: 打开当前会话不误清; 同会话/无目标
  // 时以组件剩余为准, 旧缓存 total 不顶住角标。
  if(total > main + sides && targetSid !== TARGET) return total;
  return Math.min(total, main + sides);
}
async function syncMessageBadges(){
  if(UNREAD_SYNCING) return;
  UNREAD_SYNCING = true;
  try{
    const d = await api('/admin/api/chats');
    const rows = (d && d.workers) || [];
    const next = {};
    rows.forEach(r => {
      next[String(r.worker_id)] = Number(r.unread_total) || 0;
    });
    // 新增成员自动入列/删除成员自动出列, 不等刷新页面;
    // 后端顺序即领队第一、技师固定序、新成员在后。
    const oldById = Object.fromEntries(WORKERS.map(w =>
      [String(w.worker_id), w]));
    if(d && d.chat_prefs) CHAT_PREFS = d.chat_prefs;
    WORKERS = rows.map(r => Object.assign(
      {}, oldById[String(r.worker_id)] || {}, r));
    if(CURRENT && !WORKERS.some(w =>
        String(w.worker_id) === String(CURRENT.worker_id))){
      // 当前成员被删: 保留对话画面, 不硬切走。
      WORKERS.push({worker_id: CURRENT.worker_id,
        label: CURRENT.label, unread_total: 0});
    }
    if(UNREAD_SEEN){
      // 未读带 session_id (owner 2026-12-17): 点查看直达
      // 消息所在旁聊, 不跳主会话; 当前成员其他会话也提示。
      const targetOf = r => String(
        (r.unread_target && r.unread_target.session_id) ||
        (r.last_message && r.last_message.session_id) || '');
      const fresh = rows.filter(r =>
        next[String(r.worker_id)] >
          (Number(UNREAD_SEEN[String(r.worker_id)]) || 0) &&
        !(CURRENT && String(CURRENT.worker_id) ===
          String(r.worker_id) && TARGET === targetOf(r)));
      fresh.forEach(r => {
        const sid = targetOf(r);
        const prev = (String((r.unread_target &&
          r.unread_target.text) || (r.last_message &&
          r.last_message.text) || r.last_reply || '')
          .replace(/\[\[hatch_widget:[^\]]*\]\]/g, '')
          .replace(/\[(image|file|video|audio):[^\]]*\]/g, '')
          .replace(/\s+/g, ' ').trim() || '新消息').slice(0, 36);
        showResult(true, '💬 ' + (r.label ||
          memberLabel(r.worker_id)) +
          ' 新消息：' + prev + '，点此查看',
          async () => {
            await loadDetail(r.worker_id, sid);
            enterChatView();
          }, 'message',
          {worker_id: r.worker_id, kind: 'message',
           session_id: sid});
      });
    }
    // 摘要请求可能在标已读前发出、返回时把刚清的角标
    // 顶回来: 当前贴底会话同目标未读以本地已读为准,
    // 其他会话新未读仍保留提示。
    if(CURRENT && CHAT_STICK){
      const row = rows.find(r =>
        String(r.worker_id) === String(CURRENT.worker_id));
      const targetSid = row ? String((row.unread_target &&
        row.unread_target.session_id) || '') : '';
      if(row && targetSid === TARGET){
        const remain = currentRemainingUnread();
        row.unread_total = remain;
        next[String(row.worker_id)] = remain;
        const w = WORKERS.find(x =>
          String(x.worker_id) === String(CURRENT.worker_id));
        if(w) w.unread_total = remain;
      }
      hideToastFor(CURRENT.worker_id, 'message', TARGET);
    }
    UNREAD_SEEN = next;
    renderWorkers();
  }catch(e){ /* 下轮再同步 */ }
  finally{ UNREAD_SYNCING = false; }
}
// 跨成员提示轮询 2s (探针优先+限流后压延迟)
setInterval(() => { if(!document.hidden) syncMessageBadges(); },
  5000);
function isPinned(wid){
  const w = WORKERS.find(x => String(x.worker_id) === String(wid));
  return !!(w && w.pinned) ||
    !!(CHAT_PREFS.pinned && CHAT_PREFS.pinned[String(wid)]);
}
function isMuted(wid){
  const w = WORKERS.find(x => String(x.worker_id) === String(wid));
  return !!(w && w.muted) ||
    !!(CHAT_PREFS.muted && CHAT_PREFS.muted[String(wid)]);
}
async function updateChatPref(wid, patch){
  const w = WORKERS.find(x => String(x.worker_id) === String(wid));
  if(w) Object.assign(w, patch);
  if(patch.pinned !== undefined){
    CHAT_PREFS.pinned = CHAT_PREFS.pinned || {};
    if(patch.pinned) CHAT_PREFS.pinned[String(wid)] = Date.now()/1000;
    else delete CHAT_PREFS.pinned[String(wid)];
    if(w) w.pinned_at = CHAT_PREFS.pinned[String(wid)] || null;
  }
  if(patch.muted !== undefined){
    CHAT_PREFS.muted = CHAT_PREFS.muted || {};
    if(patch.muted) CHAT_PREFS.muted[String(wid)] = true;
    else delete CHAT_PREFS.muted[String(wid)];
  }
  sortWorkers(); renderWorkers();
  try{
    const d = await api('/admin/api/chats/prefs', {method:'POST',
      body: JSON.stringify(Object.assign(
        {worker_id: String(wid)}, patch))});
    if(d && d.prefs && (d.prefs.order || []).length)
      CHAT_PREFS = d.prefs;
  }catch(e){ showResult(false, '保存失败：' + e.message); }
  renderWorkers();
}
function sortWorkers(){
  const order = new Map(WORKERS.map((w,i) => [String(w.worker_id), i]));
  WORKERS.sort((a,b) => {
    const pa = isPinned(a.worker_id), pb = isPinned(b.worker_id);
    if(pa !== pb) return pa ? -1 : 1;
    if(pa && pb){
      const ta = Number(a.pinned_at ||
        (CHAT_PREFS.pinned || {})[String(a.worker_id)] || 0);
      const tb = Number(b.pinned_at ||
        (CHAT_PREFS.pinned || {})[String(b.worker_id)] || 0);
      if(tb !== ta) return tb - ta;
    }
    return (order.get(String(a.worker_id)) || 0) -
      (order.get(String(b.worker_id)) || 0);
  });
}
async function markWorkerRead(wid){
  const w = WORKERS.find(x => String(x.worker_id) === String(wid));
  if(w) w.unread_total = 0;
  if(UNREAD_SEEN) UNREAD_SEEN[String(wid)] = 0;
  hideToastFor(wid, 'message');
  renderWorkers();
  try{
    await api('/admin/api/chats/' + encodeURIComponent(wid) +
      '/mark-read', {method:'POST', body:'{}'});
    showResult(true, '已标为已读');
  }catch(e){ showResult(false, '标已读失败：' + e.message); }
  syncMessageBadges();
}
function workerSearchText(w){
  const m = workerMeta(w);
  const sides = (w.side_chats || []).map(x => x.title || '')
    .filter(t => !t.startsWith('群聊：') &&
      !t.startsWith('项目：')).join(' ');
  /* 搜索只按名字/编号/旁聊名筛 (老板 2026-12-18):
     匹配消息正文会让搜「项目」全员命中; 群聊/项目专用
     旁聊人人都有, 带上会让搜「短剧」全员命中淹掉群 */
  return [w.label, displayLabel(w), w.worker_id, sides,
    w.is_leader ? '领队' : '成员']
    .filter(Boolean).join(' ').toLowerCase();
}

let CHAT_GROUPS = [];
async function fetchGroups(){
  try{
    const d = await api('/admin/api/groups');
    CHAT_GROUPS = (d && d.groups) || [];
    renderWorkers();
  }catch(e){ /* 群聊拉不到不堵私聊列表 */ }
}
setInterval(() => { if(!document.hidden) fetchGroups(); }, 15000);
function groupSearchText(g){
  /* 群只按群名筛: 带成员名会让搜「88」误带群 */
  return [g.title, '群聊']
    .filter(Boolean).join(' ').toLowerCase();
}
function groupItemHtml(g){
  const unread = Number(g.unread) || 0;
  const pinned = !!g.pinned, muted = !!g.muted;
  return '<div class="im-worker-wrap' + (pinned ? ' pinned' : '') +
    '" data-wrap="group:' + esc(g.id) + '" data-key="g:' +
    esc(g.id) + '">' +
    '<button type="button" class="im-worker' +
    (ACTIVE && ACTIVE.kind === 'g' && ACTIVE.gid === g.id
     ? ' active' : '') + '" data-group="' +
    esc(g.id) + '">' +
    '<span style="position:relative;flex:0 0 auto;display:inline-flex">' +
    '<span class="im-avatar" style="width:44px;height:44px;' +
    'font-size:15px;background:linear-gradient(135deg,#7c5cff,#38b6ff);' +
    'color:#fff;display:inline-flex;align-items:center;' +
    'justify-content:center;border-radius:50%">群</span>' +
    (unread ? '<span class="im-avatar-badge' +
      (muted ? ' muted' : '') + '">' +
      esc(unread > 99 ? '99+' : unread) + '</span>' : '') +
    '</span>' +
    '<span class="im-wmain"><span class="im-wrow">' +
    '<span class="im-wname">' + esc(g.title || '群聊') +
    (pinned ? ' 📌' : '') + (muted ? ' 🔕' : '') + '</span>' +
    '<span class="im-leader-tag">群聊</span>' +
    (g.last_at ? '<span class="im-wtime">' +
      esc(fmtTime(g.last_at)) + '</span>' : '') +
    '</span>' +
    '<span class="im-wsub">' +
    esc((g.member_ids || []).length) + ' 人</span>' +
    '</span></button></div>';
}
function renderWorkers(){
  if(typeof DRAG !== 'undefined' && DRAG) return;
  const q = $('#imSearch').value.trim().toLowerCase();
  const list = WORKERS.filter(w => !q ||
    workerSearchText(w).includes(q));
  const workerItems = list.map(w => {
    const m = workerMeta(w);
    // 侧栏不显示最近一条对话摘要，只留状态、时间与额度条
    const sub = m.status || w.status || '';
    const pinned = isPinned(w.worker_id);
    const muted = isMuted(w.worker_id);
    const unread = Number(w.unread_total) || 0;
    const when = w.last_at || (w.last_message && w.last_message.at);
    return '<div class="im-worker-wrap' + (pinned ? ' pinned' : '') +
      '" data-wrap="' + esc(w.worker_id) +
      '" data-key="w:' + esc(w.worker_id) + '">' +
      '<button type="button" class="im-worker' +
      (w.is_leader ? ' leader' : '') +
      (ACTIVE && ACTIVE.kind === 'w' && ACTIVE.wid === w.worker_id && !document.getElementById('imRoot').classList.contains('show-group') ? ' active' : '') +
      '" data-worker="' + esc(w.worker_id) + '">' +
      '<span style="position:relative;flex:0 0 auto;display:inline-flex">' +
      listAvatarHtml(w, 44) +
      '<span class="im-dot ' + (STATUS_DOT[m.status] || '') +
      '"></span>' +
      (unread ? '<span class="im-avatar-badge' +
        (muted ? ' muted' : '') + '">' +
        esc(unread > 99 ? '99+' : unread) + '</span>' : '') +
      '</span>' +
      '<span class="im-wmain"><span class="im-wrow">' +
      '<span class="im-wname">' + esc(displayLabel(w)) +
      (pinned ? ' 📌' : '') + (muted ? ' 🔕' : '') + '</span>' +
      (w.is_leader ? '<span class="im-leader-tag">领队</span>' : '') +
      (when ? '<span class="im-wtime">' + esc(fmtTime(when)) +
        '</span>' : '') +
      '</span>' +
      (sub ? '<span class="im-wsub">' + esc(sub) + '</span>' : '') +
      quotaBarHtml(w.worker_id) + '</span></button></div>';
  });
  const groupItems = CHAT_GROUPS.filter(g => !q ||
    groupSearchText(g).includes(q)).map(g => ({
      key: 'g:' + g.id, html: groupItemHtml(g)}));
  const items = list.map((w, i) => ({
      key: 'w:' + w.worker_id, html: workerItems[i]}))
    .concat(groupItems);
  const order = (CHAT_PREFS && CHAT_PREFS.order) || [];
  if(order.length){
    const idx = new Map(order.map((k, i) => [k, i]));
    items.sort((a, b) =>
      (idx.has(a.key) ? idx.get(a.key) : 9999) -
      (idx.has(b.key) ? idx.get(b.key) : 9999));
  }
  setHtmlPreservingAvatarVideos($('#workerList'),
    items.length ? items.map(x => x.html).join('')
    : '<p class="sub" style="padding:10px">没有匹配的会话。</p>');
  ensureListAvatarVideos();
}

let SESS_MENU_OPEN = false;
let RENAME_SID = null;
function sessTitle(sid){
  if(!sid) return '主会话';
  const s = (CURRENT.side_chats || []).find(x =>
    x.session_id === sid);
  return s ? ('旁聊：' + (s.title || s.session_id)) : '旁聊';
}

function syncStateHtml(){
  const h = (CURRENT && CURRENT.proto_history) || {};
  const t = h.fetched_at
    ? fmtTime(new Date(h.fetched_at * 1000).toISOString()) : '';
  const bad = h.error || ['proto_read_failed','proto_error']
    .includes(h.status);
  // 对话框内不累计新消息数 (贴底已读、离底看回底胶囊);
  // 旧同步计数只增不清, 全队都会攒出假计数。
  const txt = bad ? '同步失败，自动重试中'
    : ('已同步 ' + (t || '—'));
  return '<span class="im-syncstate' + (bad ? ' bad' : '') +
    '" id="syncState">' + esc(txt) + '</span>';
}
function renderTabs(){
  const box = $('#sessionTabs');
  if(!CURRENT){ box.innerHTML = ''; SESS_MENU_OPEN = false; return; }
  const sides = protoOn()
    ? (CURRENT.side_chats || []).filter(s => !s.archived) : [];
  const otherUnread = sides.filter(s => s.session_id !== TARGET)
    .reduce((a, s) => a + (Number(s.unread) || 0), 0)
    + (TARGET ? 0 : 0);
  let html = '<button type="button" class="im-sessbtn" ' +
    'id="sessBtn" aria-haspopup="menu" aria-expanded="' +
    (SESS_MENU_OPEN ? 'true' : 'false') + '">' +
    '<span class="nm">' + esc(sessTitle(TARGET)) + '</span>' +
    (otherUnread ? '<span class="bdg">' + esc(otherUnread) +
      '</span>' : '') +
    '<span class="car">▾</span></button>' + syncStateHtml();
  html += '<div class="im-sessmenu' + (SESS_MENU_OPEN ? ' show' : '') +
    '" id="sessMenu" role="menu" aria-label="切换会话">';
  html += '<div class="im-sessrow' + (TARGET === '' ? ' active' : '') +
    '"><button type="button" class="im-sessmain" data-session="">' +
    '<span class="nm">主会话</span>' +
    (TARGET === '' ? '<span class="ck">✓</span>' : '') +
    '</button></div>';
  if(protoOn()){
    html += sides.map(s => {
      if(RENAME_SID === s.session_id){
        return '<div class="im-sessedit">' +
          '<input id="renameInput" maxlength="60" value="' +
          esc(s.title || '') + '" aria-label="旁聊新名">' +
          '<button type="button" class="save" data-rename-save="' +
          esc(s.session_id) + '">保存</button>' +
          '<button type="button" data-rename-cancel="1">取消</button>' +
          '</div>';
      }
      const isGroupSess = [s.title, s.official_title].some(t =>
        String(t || '').startsWith('群聊：'));
      return '<div class="im-sessrow' +
        (TARGET === s.session_id ? ' active' : '') + '">' +
        '<button type="button" class="im-sessmain" data-session="' +
        esc(s.session_id) + '"><span class="nm">旁聊：' +
        esc(s.title || s.session_id) + '</span>' +
        (isGroupSess
          ? '<span class="src">群聊专用</span>'
          : (s.title_source === 'local'
            ? '<span class="src">本地命名</span>' : '')) +
        (s.unread ? '<span class="bdg">' + esc(s.unread) +
          '</span>' : '') +
        (TARGET === s.session_id ? '<span class="ck">✓</span>' : '') +
        '</button>' +
        '<button type="button" class="im-renamebtn" data-rename="' +
        esc(s.session_id) + '" aria-label="改旁聊名" ' +
        'title="改名">✎</button>' +
        (isGroupSess ? '' :
          '<button type="button" class="im-archivebtn" ' +
          'data-archive="' + esc(s.session_id) +
          '" aria-label="归档旁聊" title="归档">归档</button>') +
        '</div>';
    }).join('');
    if(!sides.length){
      /* owner 2026-12-16 17:15：加载中/失败绝不误报暂无 */
      const st = CURRENT.side_chats_status || '';
      const note = st === 'loading' ? '旁聊加载中…'
        : (st && st !== 'ok' && st !== 'disabled')
          ? '旁聊加载失败，正在重试…'
          : '暂无旁聊';
      html += '<div class="im-sessnote">' + note + '</div>';
    }else if(CURRENT.side_chats_status === 'stale'){
      html += '<div class="im-sessnote">旁聊显示缓存，刷新中…</div>';
    }
  }else{
    html += '<div class="im-sessnote">协议已关闭，旁聊暂不可见</div>';
  }
  html += '</div>';
  box.innerHTML = html;
  const inp = $('#renameInput');
  if(inp){ inp.focus(); inp.select(); }
}
/* 私聊附件文件卡（owner 2026-12-16）：独立卡形态，作品墙
   ticket stream/download/thumb 异步补大小与媒体预览（Range/鉴权
   沿用作品墙），不再正文下划线链接。 */
const WORK_FILE_CACHE = {};
function fileExt(name){
  const m = String(name || '').match(/\.([A-Za-z0-9]{1,10})$/);
  return m ? m[1].toLowerCase() : '';
}
function fileBadge(name){
  const ext = fileExt(name);
  const map = {markdown:'MD', jpeg:'JPG', mpeg:'MP3', quicktime:'MOV'};
  return (map[ext] || ext || '文件').toUpperCase().slice(0, 5);
}
function fileKind(name){
  if(/^voice-\d+s\./i.test(String(name || ''))) return 'audio';
  const ext = fileExt(name);
  if(['png','jpg','jpeg','gif','webp','bmp','svg','avif'].includes(ext))
    return 'image';
  if(['mp4','mov','webm','mkv','m4v'].includes(ext)) return 'video';
  if(['mp3','wav','m4a','aac','ogg','flac','opus'].includes(ext))
    return 'audio';
  if(ext === 'pdf') return 'pdf';
  if(['zip','rar','7z','tar','gz','tgz'].includes(ext)) return 'archive';
  return 'other';
}
function fmtFileSize(n){
  n = Number(n) || 0;
  if(!n) return '文件';
  if(n < 1024) return n + ' B';
  if(n < 1048576) return (n / 1024).toFixed(1) + ' KB';
  if(n < 1073741824) return (n / 1048576).toFixed(1) + ' MB';
  return (n / 1073741824).toFixed(2) + ' GB';
}
function messageFiles(m){
  const raw = [];
  const add = f => {
    if(!f || !f.name) return;
    const stored = String(f.stored_name || f.rel_path || f.name)
      .replace(/^sandbox:\/\//, '').replace(/^\/+/, '');
    raw.push({name: stored.split('/').pop(), stored_name: stored,
      rel_path: stored.includes('/') ? stored : f.rel_path,
      size: f.size});
  };
  const text = String(m.text || '');
  const pathRe = /(?:sandbox:\/\/)?(workspace\/[\w\-\u4e00-\u9fff.\/]+\.(?:png|jpe?g|gif|webp|bmp|svg|mp4|mov|webm|mkv|mp3|wav|m4a|pdf|zip|md|txt))/gi;
  const markerPaths = [];
  let mm;
  while((mm = pathRe.exec(text)) !== null) markerPaths.push(mm[1]);
  (m.attachments || []).forEach(a => {
    const nm = String(a.name || a.stored_name || '');
    if(markerPaths.length && !String(a.stored_name || '').includes('/')
        && /^(image|file|video|audio)\.[a-z0-9]+$/i.test(nm)) return;
    add({name: nm, stored_name: a.stored_name,
      size: a.size, rel_path: a.rel_path});
  });
  // 正文唯一标记路径与 m.file 通用名 (image.png) 是同一附件:
  // 有标记时不再加 m.file, 防重复卡+通用名串图 (22:37)。
  if(m.file && !markerPaths.length)
    add({name: String(m.file).split('/').pop(),
      stored_name: String(m.file)});
  markerPaths.forEach(rel =>
    add({name: rel.split('/').pop(), stored_name: rel}));
  const attRe = /【附件】([^（\n]+)/g;
  while((mm = attRe.exec(text)) !== null)
    add({name: mm[1].trim(), stored_name: mm[1].trim()});
  /* 同一媒体常被协议同时报完整路径、纯文件名、m.file 与
     【附件】行 (goals.png 一图两卡, owner 2026-12-17):
     有完整路径时同名纯文件名/通用名副本全去掉, 图片视频音频
     文件全局同口径; 无路径时按文件名只留一张卡。 */
  const pathNames = new Set(raw
    .filter(f => f.stored_name.includes('/'))
    .map(f => f.name.toLowerCase()));
  const out = [], seen = new Set();
  raw.forEach(f => {
    const hasPath = f.stored_name.includes('/');
    if(!hasPath && pathNames.size &&
       (pathNames.has(f.name.toLowerCase()) ||
        /^(image|file|video|audio)\.[a-z0-9]+$/i.test(f.name)))
      return;
    const key = f.stored_name.toLowerCase();
    if(seen.has(key)){
      const first = out.find(x =>
        x.stored_name.toLowerCase() === key);
      if(first && !first.size && f.size) first.size = f.size;
      return;
    }
    seen.add(key); out.push(f);
  });
  return out;
}
function cleanBubbleText(text, files){
  let out = String(text || '')
    .replace(/\[\[hatch_widget:[^\]]*\]\]/g, '');
  // 标记原文隐藏: [image:..]/sandbox 链接/【附件】行/widget 标记
  out = out.split('\n').filter(line => {
    const t = line.trim();
    if(/^\[(image|file|video|audio):/.test(t)) return false;
    if(/^!\[[^\]]*\]\(sandbox:\/\//.test(t)) return false;
    if(/^【附件】/.test(t)) return false;
    if(/^\[\[hatch_widget:/.test(t)) return false;
    if(/^(sandbox:\/\/)?workspace\/[\w\-\u4e00-\u9fff.\/]+\.[A-Za-z0-9]+$/.test(t))
      return false;
    return true;
  }).join('\n');
  (files || []).forEach(f => {
    [f.name, f.stored_name].filter(Boolean).forEach(name => {
      out = out.split('\n').filter(line =>
        !(line.trim() === name ||
          line.trim() === String(name).split('/').pop() ||
          (line.includes(name) &&
           (line.includes('📎') || line.includes('作品墙查看')))))
        .join('\n');
    });
  });
  return out.trim();
}
function fileCardHtml(f){
  const lookup = f.stored_name || f.name;
  const dl = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' +
    '<path d="M12 3v12m0 0 4.5-4.5M12 15 7.5 10.5M4 19h16"/></svg>';
  return '<div class="im-filewrap" data-lookup="' + esc(lookup) +
    '" data-name="' + esc(f.name) + '" data-kind="' +
    esc(fileKind(f.name)) + '">' +
    '<div class="im-filecard">' +
    '<a class="im-fileopen" href="/admin/works?q=' +
    encodeURIComponent(lookup) + '" target="_blank" rel="noopener">' +
    '<span class="im-filebadge">' + esc(fileBadge(f.name)) + '</span>' +
    '<span class="im-filemain"><span class="im-filename" title="' +
    esc(f.name) + '">' + esc(f.name) + '</span>' +
    '<span class="im-filesize">' + esc(fmtFileSize(f.size)) +
    '</span></span></a>' +
    '<a class="im-filedl" data-download data-name="' + esc(f.name) +
    '" data-download-url="' + (CURRENT
      ? '/admin/api/chats/' + encodeURIComponent(CURRENT.worker_id) +
        '/file?name=' + encodeURIComponent(lookup) : '') +
    '" href="#" aria-label="下载文件">' + dl +
    '</a></div></div>';
}
const DIRECT_FILE_CACHE = {};
async function directFileUrl(lookup, widOverride, thumb){
  // 附件直读交付目录 (图片/视频内联, 不靠作品墙索引命中);
  // Bearer 鉴权 fetch blob, 缓存 objectURL 切会话不重拉。
  // wid 必须在发起时绑定, 异步回来不能串到新切换的成员。
  const wid = widOverride || (CURRENT ? CURRENT.worker_id : '');
  const key = wid + '|' + lookup + (thumb ? '|thumb' : '');
  if(DIRECT_FILE_CACHE[key] !== undefined)
    return DIRECT_FILE_CACHE[key];
  const path = '/admin/api/chats/' + encodeURIComponent(wid) +
    '/file?name=' + encodeURIComponent(lookup) +
    (thumb ? '&thumb=1' : '');
  try{
    /* 缩略图/封面 Cache Storage 持久预载, 刷新/切回秒显 */
    if(thumb && window.caches){
      const cache = await caches.open('musehub-media-thumb-v1');
      const hit = await cache.match(path);
      if(hit){
        const out = {url: URL.createObjectURL(await hit.blob()),
                     size: 0};
        DIRECT_FILE_CACHE[key] = out;
        return out;
      }
    }
    const res = await fetch(path,
      {headers: {'Authorization': 'Bearer ' + SESSION}});
    if(!res.ok) throw new Error('HTTP ' + res.status);
    if(thumb && window.caches){
      try{
        const cache = await caches.open('musehub-media-thumb-v1');
        await cache.put(path, res.clone());
      }catch(e){}
    }
    const blob = await res.blob();
    const out = {url: URL.createObjectURL(blob), size: blob.size};
    DIRECT_FILE_CACHE[key] = out;
    return out;
  }catch(e){
    DIRECT_FILE_CACHE[key] = null;
    return null;
  }
}
async function chatStreamUrl(lookup, wid){
  // 私聊媒体票据流式 (老板 2026-12-21): 不整包下载 blob。
  const base = '/admin/api/chats/' + encodeURIComponent(wid) +
    '/file?name=' + encodeURIComponent(lookup);
  const res = await fetch('/admin/api/chats/' +
    encodeURIComponent(wid) + '/file-ticket?name=' +
    encodeURIComponent(lookup),
    {headers: {'Authorization': 'Bearer ' + SESSION}});
  if(!res.ok) throw new Error('ticket ' + res.status);
  const d = await res.json();
  return base + '&ticket=' + encodeURIComponent(d.ticket);
}
function mediaDlBtn(dlUrl, name){
  return '<button type="button" class="im-mediadl" ' +
    'data-media-download="' + esc(dlUrl || '') +
    '" data-media-name="' + esc(name || '') +
    '" aria-label="下载">⬇</button>';
}
function mediaCardHtml(kind, url, name, poster, dlUrl){
  if(kind === 'image')
    return '<div class="im-filemedia">' +
      '<img src="' + esc(url) + '" alt="' + esc(name) +
      '" loading="lazy" decoding="async" data-lightbox="' + esc(url) +
      '" data-lb-kind="image" data-lb-name="' + esc(name) +
      '" data-lb-download="' + esc(dlUrl || url) +
      '" style="cursor:zoom-in">' + mediaDlBtn(dlUrl || url, name) +
      '</div>';
  if(kind === 'video')
    return '<div class="im-filemedia">' +
      '<video src="' + esc(url) + '"' +
      (poster ? ' poster="' + esc(poster) + '"' : '') +
      ' controls preload="none" playsinline></video>' +
      mediaDlBtn(dlUrl || url, name) +
      '<button type="button" data-lightbox="' + esc(url) +
      '" data-lb-kind="video" data-lb-name="' + esc(name) +
      '" data-lb-download="' + esc(dlUrl || url) +
      '">灯箱播放</button>' +
      '</div>';
  const dur = (String(name || '').match(/voice-(\d+)s/) || [])[1];
  return '<div class="im-filemedia"><div class="im-voicebar" ' +
    'data-voice-play="1">' +
    '<button type="button" class="play" aria-label="播放语音">▶</button>' +
    '<span class="voice-main"><span class="wave">▂▅▇▅▃▆▂▅▃▅▇</span>' +
    '<input type="range" class="voice-prog" min="0" max="1000" ' +
    'value="0" aria-label="语音进度"></span>' +
    '<span class="voice-time">0:00 / ' +
    (dur ? '0:' + String(dur).padStart(2, '0') : '--:--') + '</span>' +
    '<button type="button" class="voice-dl" data-media-download="' +
    esc(dlUrl || url) + '" data-media-name="' + esc(name || '') +
    '" aria-label="下载语音">⬇</button>' +
    '<audio src="' + esc(url) + '" preload="metadata"></audio>' +
    '</div></div>';
}
async function enrichFileCards(){
  const wid = CURRENT ? CURRENT.worker_id : '';
  const label = CURRENT ? CURRENT.label : '';
  const wraps = [...document.querySelectorAll(
    '#msgList .im-filewrap[data-lookup]')];
  const queue = wraps.slice();
  const worker = async () => { while(queue.length){
    const wrap = queue.shift();
    const lookup = wrap.dataset.lookup;
    const kind = wrap.dataset.kind;
    const cacheKey = wid + '|' + lookup;
    try{
      // 图片/视频/音频先直读内联 (老板与技师一致, 历史补预览)
      if(['image', 'video', 'audio'].includes(kind)){
        const thumb = kind === 'audio' ? null
          : await directFileUrl(lookup, wid, true);
        const dlUrl = '/admin/api/chats/' +
          encodeURIComponent(wid) + '/file?name=' +
          encodeURIComponent(lookup);
        if(thumb && wrap.isConnected && kind === 'image'){
          wrap.innerHTML = mediaCardHtml(
            kind, thumb.url, wrap.dataset.name, null, dlUrl);
          chatStreamUrl(lookup, wid).then(stream => {
            if(!wrap.isConnected) return;
            const img = wrap.querySelector('img');
            if(img) img.dataset.lightbox = stream;
          }).catch(() => {});
          continue;
        }
        if(kind === 'video' || kind === 'audio'){
          // 票据流式直连 Range, 不整包下载 (2026-12-21)
          try{
            const stream = await chatStreamUrl(lookup, wid);
            if(wrap.isConnected){
              wrap.innerHTML = mediaCardHtml(
                kind, stream, wrap.dataset.name,
                thumb && thumb.url, dlUrl);
              continue;
            }
          }catch(e){ /* 落回作品墙/文件卡 */ }
        }else{
          const direct = await directFileUrl(lookup, wid);
          if(direct && wrap.isConnected){
            wrap.innerHTML = mediaCardHtml(
              kind, direct.url, wrap.dataset.name,
              thumb && thumb.url, dlUrl);
            continue;
          }
        }
      }
      let w = WORK_FILE_CACHE[cacheKey];
      if(w === undefined){
        const d = await api('/admin/api/works?q=' +
          encodeURIComponent(lookup) + '&page_size=50');
        const items = (d && d.items) || [];
        const exact = items.filter(x =>
          x.filename === lookup || x.name === lookup ||
          String(x.rel_path || '').split('/').pop() === lookup);
        /* 只认本成员作品, 同名文件绝不拿其他成员的顶替。 */
        w = exact.find(x =>
          x.worker_label === label ||
          String(x.worker_id) === String(wid)) || null;
        WORK_FILE_CACHE[cacheKey] = w;
      }
      if(!w || !wrap.isConnected) continue;
      const open = wrap.querySelector('.im-fileopen');
      const size = wrap.querySelector('.im-filesize');
      if(size) size.textContent = fmtFileSize(w.size);
      if(open && w.stream_url) open.href = w.stream_url;
      const dl = wrap.querySelector('[data-download]');
      if(dl && w.download_url)
        dl.setAttribute('data-download-url', w.download_url);
      const wkind = w.kind || kind;
      if(['image', 'video', 'audio'].includes(wkind) &&
         w.stream_url){
        wrap.innerHTML = mediaCardHtml(
          wkind, w.thumb_url && wkind === 'image'
            ? w.thumb_url : w.stream_url,
          wrap.dataset.name, null,
          w.download_url || w.stream_url);
      }
    }catch(e){ /* 保留文件卡 */ }
  } };
  await Promise.all([worker(), worker(), worker(), worker()]);
}
document.addEventListener('click', async ev => {
  const dlBtn = ev.target.closest(
    '[data-media-download],[data-download]');
  if(dlBtn){
    ev.preventDefault(); ev.stopPropagation();
    const url = dlBtn.getAttribute('data-media-download') ||
      dlBtn.getAttribute('data-download-url');
    const name = dlBtn.getAttribute('data-media-name') ||
      dlBtn.getAttribute('data-name') || '';
    if(!url){ showResult(false, '文件取不到'); return; }
    dlBtn.disabled = true;
    try{ await window.mhDownload(url, name);
      showResult(true, '已开始下载'); }
    catch(e){ showResult(false, e.message || '下载失败'); }
    dlBtn.disabled = false;
    return;
  }
});
document.addEventListener('click', ev => {
  const el = ev.target.closest('[data-lightbox]');
  if(!el || typeof openLightbox !== 'function') return;
  // 当前会话全部图片/视频左右切换 (owner 2026-12-16)
  const media = [...document.querySelectorAll(
    '#msgList [data-lightbox]')].map(x => ({
      url: x.dataset.lightbox, kind: x.dataset.lbKind || 'image',
      name: x.dataset.lbName || '',
      download: x.dataset.lbDownload || x.dataset.lightbox}));
  const idx = media.findIndex(x => x.url === el.dataset.lightbox);
  openLightbox(media, Math.max(idx, 0));
});
/* 气泡头像: 动效关时只显编号静态头像 (渐变+编号/自定义图),
   不走 activity 浮动图/状态视频/形象静图 (owner 2026-12-17
   关了气泡没生效: 旧逻辑关时仍落到 cachedAvatarStill 静图)。 */
function bubbleAvatarHtml(owner, isLastWorker){
  if(owner) return '<div class="im-bavatar owner">AD</div>';
  const spec = avatarSpec(CURRENT.worker_id, CURRENT.label);
  if(!avatarMotionOn()){
    return '<div class="im-bavatar" style="' +
      avatarStyle(spec) + ';border-radius:28%">' +
      (spec.image ? '<img src="' + spec.image + '" alt="">'
                  : esc(spec.text)) + '</div>';
  }
  const scene = avatarScene();
  const still = cachedAvatarStill(CURRENT.worker_id, scene) ||
    (AVATAR_URL && AVATAR_WID === CURRENT.worker_id ? AVATAR_URL : '');
  const video = cachedAvatarVideo(CURRENT.worker_id, scene) ||
    AVATAR_VIDEO[scene] || AVATAR_VIDEO.idle;
  let inner;
  if(scene === 'idle' &&
     cachedAvatarStill(CURRENT.worker_id, 'activity')){
    inner = '<img class="mh-activity" src="' +
      cachedAvatarStill(CURRENT.worker_id, 'activity') + '" alt="">';
  }else if(isLastWorker && video){
    inner = '<video src="' + video + '"' +
      (still ? ' poster="' + still + '"' : '') +
      ' autoplay loop muted playsinline aria-hidden="true"></video>';
  }else if(still){
    inner = '<img src="' + still + '" alt="">';
  }else if(spec.image){
    inner = '<img src="' + spec.image + '" alt="">';
  }else{
    inner = esc(spec.text);
  }
  return '<div class="im-bavatar scene-' + scene + '"' +
    (!still && !video && inner === esc(spec.text)
      ? ' style="' + avatarStyle(spec) + ';border-radius:28%"' : '') +
    '>' + inner + '</div>';
}
function bubbleHtml(m, idx, isLastWorker){
  const owner = m.kind === 'owner';
  // owner 2026-12-16 定版：气泡旁每条都挂头像+名字+时间，
  // 连续消息不合并；技师/领队自设形象取不到回退编号圆，老板 AD。
  // 失败/重试保留小字。
  const files = messageFiles(m);
  const file = files.map(fileCardHtml).join('');
  const text = cleanBubbleText(m.text, files);
  // 官方选项按钮: options 来自 payload.widgets, 点击发送原文
  const opts = (!owner && Array.isArray(m.options))
    ? m.options.filter(o => typeof o === 'string' && o.trim())
    : [];
  const optHtml = opts.length
    ? '<div class="im-options">' + opts.map(o =>
        '<button type="button" class="im-optbtn' +
        (m._pickedOption === o ? ' picked' : '') +
        '" data-opt="' + esc(o) + '"' +
        (m._pickedOption ? ' disabled' : '') + '>' +
        esc(o) + '</button>').join('') + '</div>'
    : '';
  let meta = '';
  if(!owner && m.incomplete)
    meta = '<span>生成中…</span>';
  if(owner && !m._pending){
    meta = m._readByReply
      ? '<span class="im-readmeta read" title="对方已回复">已读</span>'
      : '<span class="im-readmeta" title="已送达，等待回复">已送达</span>';
  }
  if(m._pending){
    const pkey = esc(m.idempotency_key || '');
    if(m.status === 'confirming' ||
       m.status === 'dispatching')
      meta = '<span>' +
        esc(m.detail || '发送确认中…') + '</span>';
    else if(m.status === 'uncertain' || m.uncertain)
      meta = '<span class="bad">' +
        esc(m.detail || '发送结果不确定，请核对历史') +
        '</span><button type="button" data-reconcile="' +
        pkey + '">核对历史</button>';
    else if(m._failed || m.status === 'failed')
      meta = '<span class="bad">' +
        esc(m.detail || '发送失败') + '</span>' +
        (m.safe_to_retry
          ? '<button type="button" data-retry="' +
            pkey + '">重试</button>'
          : '<button type="button" data-reconcile="' +
            pkey + '">核对历史</button>');
  }
  const bkey = bubbleKey(m);
  return '<div class="im-row ' + (owner ? 'owner' : 'worker') +
    (typeof SELECT_MODE !== 'undefined' && SELECT_MODE ? ' selecting' : '') +
    (typeof SELECTED_MSGS !== 'undefined' && SELECTED_MSGS.has(msgId(m)) ? ' selected' : '') +
    '" data-mid="' + esc(msgId(m)) + '" data-bkey="' + esc(bkey) + '" data-btext="' +
    esc(String(m.text || '').slice(0, 500)) + '" data-bat="' +
    esc(m.at || '') + '" data-bfiles="' +
    esc(JSON.stringify(files)) + '">' +
    (SELECT_MODE ? '<span class="im-select-dot">' +
      (SELECTED_MSGS.has(msgId(m)) ? '✓' : '') + '</span>' : '') +
    bubbleAvatarHtml(owner, isLastWorker) +
    '<div class="im-bmain">' +
    '<div class="im-bhead"><span class="bn">' +
    esc(owner ? '老板' : displayLabel(CURRENT)) + '</span><span>' +
    esc(fmtTime(m.at)) + '</span></div>' +
    file +
    ((text || optHtml)
      ? '<div class="im-bubble' + (optHtml ? ' has-options' : '') +
        '">' + esc(text) + optHtml + '</div>' : '') +
    (meta ? '<div class="im-meta">' + meta + '</div>' : '') +
    '</div></div>';
}

let CHAT_STICK = true;
/* 渲染 innerHTML 时滚动高度短暂塌陷，浏览器会误报“已到底”；
   渲染/程序回底期间抑制 scroll 判定，只认用户滚动意图
   (owner 2026-12-16 上翻被拽底)。 */
let CHAT_RENDERING = false;
let CHAT_SCROLL_SUPPRESS_UNTIL = 0;
function chatDistBottom(box){
  return box.scrollHeight - box.scrollTop - box.clientHeight;
}
function chatStickBottom(force){
  const box = $('#msgList');
  if(!box || (!CHAT_STICK && !force)) return;
  /* 已回底不显示新消息胶囊 (owner 2026-12-16) */
  NEW_MSG_COUNT = 0;
  const pill = $('#newMsgPill');
  if(pill) pill.hidden = true;
  CHAT_SCROLL_SUPPRESS_UNTIL = Date.now() + 300;
  box.scrollTop = box.scrollHeight;
  requestAnimationFrame(() => {
    if(CHAT_STICK || force){
      CHAT_SCROLL_SUPPRESS_UNTIL = Date.now() + 300;
      box.scrollTop = box.scrollHeight;
    }
  });
}
let NEW_MSG_COUNT = 0;
function msgId(m){
  return (m.seq!=null?('seq:'+m.seq):'') ||
    ((m.kind||'')+'|'+(m.at||'')+'|'+String(m.text||'').slice(0,200));
}
function chatAtBottom(box){
  if(chatDistBottom(box)<120) return true;
  const rows=box.querySelectorAll('.im-row');
  const last=rows[rows.length-1];
  return !!last && last.getBoundingClientRect().bottom <=
    box.getBoundingClientRect().bottom + 4;
}
function updateNewPill(){
  const box=$('#msgList'), pill=$('#newMsgPill');
  if(!box||!pill) return;
  if(chatAtBottom(box)){
    NEW_MSG_COUNT=0; CHAT_STICK=true; clearCurrentUnread();
    pill.hidden=true;
    return;
  }
  /* 离底快速回底 (owner 2026-12-16): 上翻无新消息也要有
     官方浅紫条数胶囊, 不能只在有新消息时才显示。
     贴底态 (刚打开/渲染中) 不闪现。 */
  if(CHAT_STICK){ NEW_MSG_COUNT=0; pill.hidden=true; return; }
  let below=0;
  const bb=box.getBoundingClientRect().bottom;
  box.querySelectorAll('.im-row').forEach(r=>{
    if(r.getBoundingClientRect().top>=bb-4) below++;
  });
  pill.hidden=false;
  pill.textContent = NEW_MSG_COUNT>0
    ? NEW_MSG_COUNT+' 条新消息 ↓'
    : (below>0 ? below+' 条消息 ↓' : '回到底部 ↓');
}
function noteNewMessages(n){
  // 当前会话贴底不计数, 离底才累计 (owner 2026-12-17
  // 对话框内新消息 16 计数): 贴底态或实际距底近都清零,
  // 不把贴底期间到达的消息攒到上翻时再显示。
  const box = $('#msgList');
  if(CHAT_STICK || (box && chatAtBottom(box))){
    CHAT_STICK = true;
    NEW_MSG_COUNT = 0;
  }else{
    NEW_MSG_COUNT += Math.max(0, Number(n) || 0);
  }
  updateNewPill();
}
function clearCurrentUnread(){
  if(!CURRENT) return;
  hideToastFor(CURRENT.worker_id, 'message', TARGET);
  if(TARGET){
    const side=(CURRENT.side_chats||[]).find(x=>x.session_id===TARGET);
    if(side) side.unread=0;
  }else if(CURRENT.main){
    CURRENT.main.unread=0;
  }
  // 详情已按本地水位标已读当前会话, 其 unread_total 是
  // 该成员其余会话未读; 侧栏直接对齐, 全队同一口径。
  const w=WORKERS.find(x=>
    String(x.worker_id)===String(CURRENT.worker_id));
  const total=currentRemainingUnread();
  CURRENT.unread_total=total;
  if(w) w.unread_total=total;
  if(UNREAD_SEEN && CURRENT)
    UNREAD_SEEN[String(CURRENT.worker_id)]=total;
  renderWorkers(); renderHead(); renderTabs();
}
function chatGoBottom(){
  CHAT_STICK = true;
  NEW_MSG_COUNT = 0;
  const pill = $('#newMsgPill');
  if(pill) pill.hidden = true;
  chatStickBottom(true);
  setTimeout(() => chatStickBottom(true), 60);
  setTimeout(() => chatStickBottom(true), 350);
}
function renderMessages(preserveScroll){
  const box = $('#msgList');
  const prevH = preserveScroll ? box.scrollHeight : 0;
  const prevT = preserveScroll ? box.scrollTop : 0;
  if(!CURRENT){
    box.innerHTML = '<div class="im-empty">还没有打开对话。</div>';
    return;
  }
  renderPins();
  const msgs = (CURRENT.messages || []).filter(m => !HIDDEN.has(bubbleKey(m))).filter(m =>
    TARGET === '' ? !m.session_id : m.session_id === TARGET).filter(m =>
    // 错误事件不渲染气泡 (owner 2026-12-16 历史 Error 气泡):
    // 裸 Error/错误标记不是技师回复正文。
    !(m.kind !== 'owner' && !messageFiles(m).length &&
      (/^(error|错误|失败)[:：]?\s*$/i.test(
        String(m.text || '').trim()) ||
       /^Error:\s+(It looks like you are using Playwright\b|Please use the Async API instead\b)/i.test(
        String(m.text || '').trim()))));
  const pending = PENDING.filter(p =>
    p.worker_id === CURRENT.worker_id &&
    (p.session_id || '') === TARGET);
  // 同文件回单重复合并：正文带文件 +「已传完」一条只留
  // 一条消息 + 文件卡（owner 2026-12-16 截图对照）。
  const merged = [];
  msgs.concat(pending).forEach(m0 => {
    const m = {...m0};
    const names = messageFiles(m).map(f =>
      String(f.stored_name || f.name).toLowerCase());
    const uploaded = m.kind !== 'owner' &&
      /^已传完[:：\s]/.test(String(m.text || '').trim());
    if(uploaded && names.length){
      const t = m.at ? new Date(m.at).getTime() : 0;
      const prev = [...merged].reverse().find(x => {
        if(x.kind === 'owner') return false;
        const xt = x.at ? new Date(x.at).getTime() : 0;
        if(t && xt && Math.abs(t - xt) > 60 * 60 * 1000) return false;
        const xnames = messageFiles(x).map(f =>
          String(f.stored_name || f.name).toLowerCase());
        return names.some(n => xnames.includes(n) ||
          String(x.text || '').toLowerCase().includes(n));
      });
      if(prev){
        if(!messageFiles(prev).length) prev.file = m.file;
        return;
      }
    }
    merged.push(m);
  });
  // 同内容短时重复（回单与任务两源）合并只留一条
  const seen = [];
  const all = merged.filter(m => {
    const key = (m.kind || '') + '|' +
      String(m.text || '').trim().replace(/\s+/g, ' ');
    const t = m.at ? new Date(m.at).getTime() : 0;
    const dup = seen.some(x => x.key === key &&
      (!t || !x.t || Math.abs(t - x.t) < 5 * 60 * 1000));
    if(!dup) seen.push({key: key, t: t});
    return !dup;
  });
  if(!all.length){
    box.innerHTML = '<div class="im-empty">' +
      (TARGET ? '这个旁聊暂无记录（历史已拉取或同步中）。'
        : (CURRENT.worker_id === 'leader'
          ? '领队主对话历史同步中或暂无记录' +
            ((CURRENT.leader_history &&
              CURRENT.leader_history.detail)
              ? '：' + esc(CURRENT.leader_history.detail) : '') +
            '。点三个点可重试同步。'
          : '暂无历史记录。派发与回单会以气泡出现在这里。')) +
      '</div>';
    return;
  }
  // 选项已选标记: 该气泡之后老板发过与某选项完全一致的
  // 消息, 视为已点选, 按钮禁用防重复发送。
  all.forEach((m, i) => {
    if(m.kind === 'owner' || !Array.isArray(m.options) ||
       !m.options.length) return;
    const later = all.slice(i + 1).filter(x => x.kind === 'owner')
      .map(x => String(x.text || '').trim());
    m._pickedOption = m.options.find(o => later.includes(o)) || null;
  });
  all.forEach((m, i) => {
    if(m.kind === 'owner')
      m._readByReply = all.slice(i + 1)
        .some(x => x.kind !== 'owner');
  });
  let html = '', lastDay = '';
  let lastWorker = -1;
  all.forEach((m, i) => { if(m.kind !== 'owner') lastWorker = i; });
  all.forEach((m, i) => {
    const day = dayLabel(m.at);
    if(day && day !== lastDay){
      html += '<div class="im-day">' + esc(day) + '</div>';
      lastDay = day;
    }
    html += bubbleHtml(m, -1, i === lastWorker);
  });
  // 滚动锚定 (owner 2026-12-16): 在底部贴底新消息可见;
  // 上翻历史按首个可见气泡锚定不跳。异步媒体撑高后由
  // enrichFileCards/图片 load 再贴底。
  /* 锚点用行序号而非 bkey：短消息 bkey 大量重复，
     querySelector 会命中更早同文气泡导致跳位。 */
  let anchorIdx = -1, anchorOff = 0, anchorMid = '';
  const keepTop = box.scrollTop;
  const oldRowCount = box.querySelectorAll('.im-row').length;
  if(!CHAT_STICK || preserveScroll){
    const top = box.getBoundingClientRect().top;
    [...box.querySelectorAll('.im-row')].forEach((row, i) => {
      if(anchorIdx >= 0) return;
      const r = row.getBoundingClientRect();
      if(r.bottom > top){ anchorIdx = i; anchorOff = r.top - top; anchorMid = row.dataset.mid || ''; }
    });
  }
  /* 无变化不重建 (2026-12-18 群聊回跳同查私聊): 整表
     innerHTML 会销毁 video/img 反复加载塌陷; HTML 没变
     就保留现有 DOM (含已 enrich 的媒体), 不动滚动。 */
  if(html === box._lastHtml && box.children.length){
    requestAnimationFrame(updateNewPill);
    return;
  }
  box._lastHtml = html;
  CHAT_RENDERING = true;
  CHAT_SCROLL_SUPPRESS_UNTIL = Date.now() + 400;
  box.innerHTML = html;
  /* 翻页锚定 (owner 2026-12-16 翻页回底): prepend 后按
     首个可见行序号偏移恢复, 异步媒体撑高再恢复同一锚点,
     绝不走贴底。 */
  const restoreAnchor = () => {
    if(anchorIdx < 0){ box.scrollTop = keepTop; return; }
    const rows = box.querySelectorAll('.im-row');
    const row = (anchorMid && [...rows].find(r=>r.dataset.mid===anchorMid)) ||
      rows[anchorIdx + Math.max(0, rows.length - oldRowCount)];
    if(row){
      const top = box.getBoundingClientRect().top;
      CHAT_SCROLL_SUPPRESS_UNTIL = Date.now() + 400;
      box.scrollTop += row.getBoundingClientRect().top - top - anchorOff;
    }else box.scrollTop = keepTop;
  };
  if(preserveScroll){
    restoreAnchor();
  }else if(CHAT_STICK){
    chatStickBottom();
    setTimeout(chatStickBottom, 60);
    setTimeout(chatStickBottom, 350);
  }else if(anchorIdx >= 0){
    const row = box.querySelectorAll('.im-row')[anchorIdx];
    if(row){
      const top = box.getBoundingClientRect().top;
      box.scrollTop += row.getBoundingClientRect().top - top - anchorOff;
    }else box.scrollTop = keepTop;
  }else{
    box.scrollTop = keepTop;
  }
  requestAnimationFrame(() => { CHAT_RENDERING = false; });
  const mediaSettled = () => {
    if(CHAT_STICK && !preserveScroll) chatStickBottom();
    else if(anchorIdx >= 0) restoreAnchor();
  };
  box.querySelectorAll('img,video').forEach(el => {
    el.addEventListener('load', mediaSettled);
    el.addEventListener('loadedmetadata', mediaSettled);
  });
  enrichFileCards().then(mediaSettled);
  requestAnimationFrame(updateNewPill);
}
async function loadOlder(){
  if(LOADING_OLDER || !CURRENT) return;
  if(!CURRENT.has_more_older) return;
  CHAT_STICK = false;
  LOADING_OLDER = true;
  try{
    const next = MSG_OFFSET + 50;
    const d = await api('/admin/api/chats/' +
      encodeURIComponent(CURRENT.worker_id) +
      '?limit=50&offset=' + next +
      (TARGET ? '&session_id=' + encodeURIComponent(TARGET) : ''));
    const older = (d.conversation && d.conversation.messages) || [];
    if(older.length){
      MSG_OFFSET = next;
      CURRENT.messages = older.concat(CURRENT.messages || []);
      CURRENT.has_more_older = d.conversation.has_more_older;
      CURRENT.messages_total = d.conversation.messages_total;
      const box=$('#msgList'), pH=box.scrollHeight, pT=box.scrollTop;
      renderMessages(true);
      CHAT_SCROLL_SUPPRESS_UNTIL=Date.now()+400;
      box.scrollTop = pT + (box.scrollHeight - pH);
    }else{
      CURRENT.has_more_older = false;
    }
  }catch(e){ /* 上滑加载失败静默，下次再试 */ }
  LOADING_OLDER = false;
}
function renderHead(){
  if(!CURRENT) return;
  const m = META[CURRENT.worker_id] || {};
  const ha = $('#headAvatar');
  ha.classList.toggle('leader', CURRENT.worker_id === 'leader');
  setHtmlPreservingAvatarVideos(ha, listAvatarHtml(CURRENT, 30));
  ha.style.background = 'transparent';
  const _st = m.status || CURRENT.status || '';
  const _dotCls = _st === '工作中' ? ' busy'
    : (_st === '离线' ? ' off' : '');
  $('#detailTitle').innerHTML = esc(displayLabel(CURRENT)) +
    '<span class="im-online-dot' + _dotCls + '" title="' +
    esc(_st || '待命') + '"></span>';
  const _snap = QUOTA[CURRENT.worker_id] ||
    (WORKERS.find(x => String(x.worker_id) ===
      String(CURRENT.worker_id)) || {}).quota;
  const _pct = _snap ? quotaPct(_snap) : null;
  const _cap = $('#quotaCapsule');
  if(_cap){
    _cap.dataset.quotaSync = CURRENT.worker_id;
    _cap.className = 'im-quota-capsule' +
      (_pct !== null && _pct >= 99 ? ' full'
       : (_pct !== null && _pct >= 80 ? ' warn' : ''));
    $('#quotaCapsuleText').textContent =
      (innerWidth <= 380 ? '' : '额度 ') +
      (_pct === null ? '—' : _pct + '%');
  }
  const parts = [];
  if(!CURRENT.is_leader) parts.push('成员');
  if(m.status) parts.push(m.status);
  if(CURRENT.unread_total)
    parts.push('未读 ' + CURRENT.unread_total);
  const errs = Object.keys(CURRENT.errors || {});
  if(errs.length) parts.push('部分数据源降级：' + errs.join('、'));
  $('#detailMeta').textContent = parts.join(' · ') || '私聊';
  $('#detailQuota').innerHTML = quotaBarHtml(CURRENT.worker_id);
  updateContractEntry();
  updateComposer();
}
function renderDetail(){
  renderHead(); renderTabs(); renderMessages(); renderWorkers();
}
/* 头部大头像：各账号 Muse 自设形象缓存图，取不到回退编号圆 */
const AVATAR_CACHE = {};  // wid -> {url, video:{scene:url}} 切回不重拉
async function loadAvatar(wid){
  if(AVATAR_WID === wid && AVATAR_URL) return;
  AVATAR_WID = wid;
  const cached = AVATAR_CACHE[wid] || (AVATAR_CACHE[wid] = {video:{}});
  AVATAR_URL = cached.url || cachedAvatarStill(wid, 'idle') || null;
  AVATAR_VIDEO = cached.video;
  if(cachedAvatarVideo(wid, 'idle')) cached.video.idle = cachedAvatarVideo(wid, 'idle');
  renderHead();
  if(!cached.url){
    const url = await loadAvatarMedia(wid, 'still', 'idle');
    if(url){
      cached.url = url;
      if(AVATAR_WID === wid){
        AVATAR_URL = cached.url;
        renderMessages();
      }
    }
  }
  /* 状态视频只拉当前场景（此前 5 个场景顺序全量拉 blob、
     每到一个重渲染一遍，首进拖慢）；场景变了再补拉。 */
  if(avatarMotionOn()){
    const scene = avatarScene();
    if(!cached.video[scene]){
      const url = await loadAvatarMedia(wid, 'video', scene);
      if(url){
        cached.video[scene] = url;
        if(AVATAR_WID === wid) renderMessages();
      }
    }
  }
}
/* 气泡动作条：复制/引用/置顶/删除（本地记录） */
function bubbleKey(m){
  return (CURRENT ? CURRENT.worker_id : '') + '|' +
    (m.kind || '') + '|' +
    String(m.text || '').trim().slice(0, 80);
}
function loadJsonLocal(k, d){
  try{ return JSON.parse(localStorage.getItem(k)) || d; }
  catch(e){ return d; }
}
let PINS = loadJsonLocal('musehub-pins', {});
let HIDDEN = new Set(loadJsonLocal('musehub-hidden-msgs', []));
let QUOTE = null;
function saveLocal(){
  localStorage.setItem('musehub-pins', JSON.stringify(PINS));
  localStorage.setItem('musehub-hidden-msgs',
    JSON.stringify([...HIDDEN].slice(-500)));
}
function renderPins(){
  const bar = $('#pinBar');
  const list = (CURRENT && PINS[CURRENT.worker_id]) || [];
  bar.classList.toggle('show', !!list.length);
  bar.innerHTML = list.map((t, i) =>
    '<div class="pin">📌<span>' + esc(t) + '</span>' +
    '<button type="button" data-unpin="' + i +
    '">取消置顶</button></div>').join('');
}
/* 官方长按菜单：长按气泡约450ms（桌面右键）弹竖排锚点卡，
   普通点按不弹；回复/复制/选择/置顶/删除，无建任务/表情/朗读 */
const CTX_ICONS = {
  quote: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 17l-5-5 5-5"/><path d="M4 12h9a7 7 0 0 1 7 7v1"/></svg>',
  copy: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
  select: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 7V5a1 1 0 0 1 1-1h2M17 4h2a1 1 0 0 1 1 1v2M20 17v2a1 1 0 0 1-1 1h-2M7 20H5a1 1 0 0 1-1-1v-2"/><path d="M8 12h8"/></svg>',
  pin: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 17v5"/><path d="M9 3h6l1 7 3 3H5l3-3z"/></svg>',
  del: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"/></svg>'
};
let CTX_ROW = null;
function ctxMenu(){
  let m = document.getElementById('imCtxMenu');
  if(m) return m;
  m = document.createElement('div');
  m.id = 'imCtxMenu'; m.className = 'im-ctxmenu';
  m.innerHTML =
    '<div class="im-ctx-time" id="ctxTime"></div>' +
    '<button type="button" data-act="quote">' + CTX_ICONS.quote + '回复</button>' +
    '<button type="button" data-act="copy">' + CTX_ICONS.copy + '复制</button>' +
    '<button type="button" data-act="forward">' + CTX_ICONS.quote + '转发</button>' +
    '<button type="button" data-act="download">' + CTX_ICONS.copy + '下载</button>' +
    '<button type="button" data-act="select">' + CTX_ICONS.select + '选择</button>' +
    '<button type="button" data-act="pin">' + CTX_ICONS.pin + '置顶</button>' +
    '<div class="sep"></div>' +
    '<button type="button" data-act="del" class="danger">' + CTX_ICONS.del + '删除</button>';
  document.body.appendChild(m);
  return m;
}
function closeCtx(){ ctxMenu().classList.remove('show'); CTX_ROW = null; }
const CTX_TARGET = '.im-bubble,.im-filewrap,.im-filemedia,.im-filecard,.im-voicebar';
let CTX_SUPPRESS_CLICK_UNTIL = 0;
function openCtx(row, x, y, anchor){
  CTX_ROW = row;
  const m = ctxMenu();
  const tEl = m.querySelector('#ctxTime');
  const at = row.getAttribute('data-bat') || '';
  if(tEl){
    tEl.textContent = at ? fmtTime(at) : '';
    tEl.classList.toggle('show', !!at);
  }
  const dlItem = m.querySelector('[data-act="download"]');
  if(dlItem) dlItem.style.display =
    row.querySelector('[data-media-download],[data-download]')
      ? '' : 'none';
  m.classList.add('show');
  const r = (anchor || row.querySelector('.im-bubble') || row)
    .getBoundingClientRect();
  const mw = 196, mh = m.offsetHeight || 262;
  let left = (x != null ? x : r.left + r.width / 2 - mw / 2);
  let top = (y != null ? y : r.bottom + 6);
  left = Math.max(8, Math.min(left, innerWidth - mw - 8));
  if(top + mh > innerHeight - 8) top = Math.max(8, r.top - mh - 6);
  m.style.left = left + 'px'; m.style.top = top + 'px';
  if(navigator.vibrate) navigator.vibrate(10);
}
let PRESS_TIMER = null, PRESS_XY = null;
document.addEventListener('pointerdown', ev => {
  if(ev.target.closest('#imCtxMenu')) return;
  const bubble = ev.target.closest(CTX_TARGET);
  if(!bubble){ closeCtx(); return; }
  if(ev.pointerType === 'mouse' && ev.button !== 0) return;
  const row = bubble.closest('.im-row');
  if(!row){ closeCtx(); return; }
  PRESS_XY = [ev.clientX, ev.clientY];
  clearTimeout(PRESS_TIMER);
  PRESS_TIMER = setTimeout(() => {
    /* 长按松手后的 click 不触发播放/灯箱/下载 */
    CTX_SUPPRESS_CLICK_UNTIL = Date.now() + 800;
    if(window.getSelection) window.getSelection().removeAllRanges();
    openCtx(row, null, null, bubble);
  }, 450);
});
['pointerup','pointercancel'].forEach(t =>
  document.addEventListener(t, () => clearTimeout(PRESS_TIMER)));
document.addEventListener('pointermove', ev => {
  if(PRESS_XY && Math.hypot(ev.clientX - PRESS_XY[0],
      ev.clientY - PRESS_XY[1]) > 10) clearTimeout(PRESS_TIMER);
});
document.addEventListener('contextmenu', ev => {
  const bubble = ev.target.closest(CTX_TARGET);
  if(!bubble) return;
  const row = bubble.closest('.im-row');
  if(!row) return;
  ev.preventDefault(); clearTimeout(PRESS_TIMER);
  if(window.getSelection) window.getSelection().removeAllRanges();
  openCtx(row, ev.clientX, ev.clientY, bubble);
});
/* 媒体长按不触发浏览器原生选择菜单 */
document.addEventListener('selectstart', ev => {
  if(ev.target.closest('.im-filewrap,.im-filemedia,.im-filecard,.im-voicebar'))
    ev.preventDefault();
});
document.addEventListener('click', ev => {
  if(Date.now() < CTX_SUPPRESS_CLICK_UNTIL &&
     !ev.target.closest('#imCtxMenu') &&
     ev.target.closest(CTX_TARGET)){
    ev.preventDefault(); ev.stopPropagation();
  }
}, true);
document.addEventListener('scroll', () => closeCtx(), true);
document.addEventListener('click', ev => {
  const unpin = ev.target.closest('[data-unpin]');
  if(unpin && CURRENT){
    PINS[CURRENT.worker_id].splice(
      Number(unpin.getAttribute('data-unpin')), 1);
    saveLocal(); renderPins(); return;
  }
  const actBtn = ev.target.closest('#imCtxMenu [data-act]');
  if(!actBtn || !CTX_ROW) return;
  const row = CTX_ROW;
  const text = row.getAttribute('data-btext') || '';
  const key = row.getAttribute('data-bkey') || '';
  const act = actBtn.getAttribute('data-act');
  closeCtx();
  if(act === 'copy'){
    navigator.clipboard.writeText(text)
      .then(() => showResult(true, '已复制'))
      .catch(() => showResult(false, '复制失败'));
  }else if(act === 'quote'){
    QUOTE = text;
    const t = $('#composer');
    autoGrow(); updateComposer(); t.focus();
    showResult(true, '已引用，写回复后发送');
  }else if(act === 'download'){
    const b = row.querySelector(
      '[data-media-download],[data-download]');
    const url = b && (b.getAttribute('data-media-download') ||
      b.getAttribute('data-download-url'));
    const name = b && (b.getAttribute('data-media-name') ||
      b.getAttribute('data-name') || '');
    if(url) window.mhDownload(url, name)
      .then(() => showResult(true, '已开始下载'))
      .catch(e => showResult(false, e.message || '下载失败'));
    else showResult(false, '文件取不到');
  }else if(act === 'forward'){
    openForward(rowPayload(row));
  }else if(act === 'select'){
    SELECTED_MSGS.clear();
    SELECTED_MSGS.set(row.getAttribute('data-mid'),
      Object.assign(rowPayload(row), {key:key}));
    setSelectMode(true);
  }else if(act === 'pin' && CURRENT){
    PINS[CURRENT.worker_id] = PINS[CURRENT.worker_id] || [];
    if(!PINS[CURRENT.worker_id].includes(text))
      PINS[CURRENT.worker_id].push(text.slice(0, 200));
    saveLocal(); renderPins(); showResult(true, '已置顶');
  }else if(act === 'del'){
    if(confirm('删除这条？只删后台本地显示记录，不删技师对话。')){
      HIDDEN.add(key); saveLocal(); renderMessages();
      showResult(true, '已删除本地记录');
    }
  }
});
const QUOTA_SYNCING = new Set();
async function syncQuota(wid){
  // 长按额度条同步单人最新额度（owner 2026-12-16 改长按，
  // 单击容易误触、且要留给切换技师），防连长按重复
  if(QUOTA_SYNCING.has(wid)) return;
  QUOTA_SYNCING.add(wid);
  document.querySelectorAll('[data-quota-sync="' + wid + '"]')
    .forEach(el => el.classList.add('syncing'));
  const before = JSON.stringify(QUOTA[wid] || null);
  try{
    await api('/admin/api/quota/refresh',
      {method:'POST', body: JSON.stringify({worker_id: wid})});
    showResult(true, '正在同步额度…');
    for(let i = 0; i < 15; i++){
      await new Promise(r => setTimeout(r, 2000));
      const q = await fetchQuota();
      const snaps = (q && q.snapshots) || {};
      if(JSON.stringify(snaps[wid] || null) !== before){
        QUOTA = snaps;
        renderWorkers(); renderHead(); renderSwitch();
        const snap = snaps[wid];
        if(snap && snap.ok === false)
          showResult(false, '额度同步失败：' +
            (snap.error || '抓取失败'));
        else showResult(true, '额度已同步');
        return;
      }
    }
    showResult(false, '额度同步超时，稍后再长按一次');
  }catch(e){
    showResult(false, '额度同步失败：' + e.message);
  }finally{
    QUOTA_SYNCING.delete(wid);
    document.querySelectorAll('[data-quota-sync="' + wid + '"]')
      .forEach(el => el.classList.remove('syncing'));
  }
}
/* 额度条长按同步（owner 2026-12-16）：单击放行原行为
   （侧栏选人 / 头部快速切换 / 切换窗选人），长按约 500ms
   或桌面右键才同步；长按后的 click 抑制掉防误切换。 */
let QLP_TIMER = null, QLP_FIRED_AT = 0, QLP_X = 0, QLP_Y = 0;
function fireQuotaSync(wid){
  const now = Date.now();
  if(now - QLP_FIRED_AT < 800) return;
  QLP_FIRED_AT = now;
  if(navigator.vibrate) navigator.vibrate(30);
  showResult(true, '已触发额度同步…');
  syncQuota(wid);
}
document.addEventListener('pointerdown', ev => {
  const q = ev.target.closest('[data-quota-sync]');
  if(!q) return;
  if(ev.pointerType === 'mouse' && ev.button !== 0) return;
  QLP_X = ev.clientX; QLP_Y = ev.clientY;
  clearTimeout(QLP_TIMER);
  const wid = q.getAttribute('data-quota-sync');
  QLP_TIMER = setTimeout(() => fireQuotaSync(wid), 500);
}, true);
['pointerup', 'pointercancel'].forEach(t =>
  document.addEventListener(t, () => clearTimeout(QLP_TIMER), true));
document.addEventListener('pointermove', ev => {
  if(Math.abs(ev.clientX - QLP_X) > 10 ||
     Math.abs(ev.clientY - QLP_Y) > 10)
    clearTimeout(QLP_TIMER);
}, true);
document.addEventListener('contextmenu', ev => {
  const q = ev.target.closest('[data-quota-sync]');
  if(!q) return;
  ev.preventDefault(); ev.stopPropagation();
  clearTimeout(QLP_TIMER);
  fireQuotaSync(q.getAttribute('data-quota-sync'));
}, true);
document.addEventListener('click', ev => {
  if(Date.now() - QLP_FIRED_AT < 800 &&
     ev.target.closest('[data-quota-sync]')){
    ev.stopPropagation(); ev.preventDefault();
  }
}, true);
async function syncLeaderHistory(){
  try{
    showResult(true, '正在同步领队主对话历史…');
    const d = await api('/admin/api/chats/leader/history',
      {method:'POST', body:'{}'});
    if(d && d.ok){
      await loadDetail('leader');
      showResult(true, '领队历史已同步（' +
        ((d.messages || []).length) + ' 条）');
    }else{
      showResult(false, '领队历史同步失败：' +
        ((d && d.detail) || '未知原因'));
      if(CURRENT && CURRENT.worker_id === 'leader')
        renderMessages();
    }
  }catch(e){ showResult(false, '领队历史同步失败：' + e.message); }
}
let MSG_OFFSET = 0, LOADING_OLDER = false;
/* 详情前端缓存 (owner 2026-12-16 21:39): 主/旁切换秒显
   缓存、后台增量刷新, 不每次进旁聊都等加载。key=wid|sid。 */
const DETAIL_CACHE = {}, DETAIL_INFLIGHT = {};
/* 详情持久缓存 (owner 2026-12-17 经常等加载): 内存缓存刷新
   页面即丢。落 localStorage (最近 24 会话/每会话最近 50 条),
   进页先秒显缓存、后台 sync 追赶, 不等同步。 */
try{
  const saved = JSON.parse(localStorage.getItem(
    'musehub-detail-cache-v1') || '{}');
  Object.entries(saved).forEach(([k, v]) => {
    if(v && v.d && v.d.conversation) DETAIL_CACHE[k] = v.d;
  });
}catch(e){}
let DETAIL_SAVE_TIMER = null;
function saveDetailCache(){
  clearTimeout(DETAIL_SAVE_TIMER);
  DETAIL_SAVE_TIMER = setTimeout(() => {
    try{
      const entries = Object.entries(DETAIL_CACHE).slice(-24)
        .map(([k, d]) => [k, {at: Date.now(), d}]);
      let text = JSON.stringify(Object.fromEntries(entries));
      while(text.length > 3500000 && entries.length > 4){
        entries.shift();
        text = JSON.stringify(Object.fromEntries(entries));
      }
      localStorage.setItem('musehub-detail-cache-v1', text);
    }catch(e){}
  }, 300);
}
function detailKey(wid, sid){ return wid + '|' + (sid || ''); }
async function fetchDetail(wid, sid, sync, peek){
  const key = detailKey(wid, sid) + (sync ? '|sync' : '') +
    (peek ? '|peek' : '');
  if(DETAIL_INFLIGHT[key]) return DETAIL_INFLIGHT[key];
  const run = (async () => {
    let lastErr = null;
    // 轮询 sync 单次 20 秒不重试, 免得一轮卡 120 秒挡住
    // 后续轮询 (owner 2026-12-16 不止 6 秒没新消息)。
    for(let attempt = 0; attempt < (sync ? 1 : 2); attempt++){
      try{
        const d = await api('/admin/api/chats/' +
          encodeURIComponent(wid) + '?limit=50&offset=0' +
          (sid ? '&session_id=' + encodeURIComponent(sid) : '') +
          (sync ? '&sync=1' : '') + (peek ? '&peek=1' : ''),
          {timeout_ms: sync ? 4000 : 60000});
        DETAIL_CACHE[detailKey(wid, sid)] = d;
        saveDetailCache();
        return d;
      }catch(e){ lastErr = e; }
    }
    throw lastErr;
  })();
  DETAIL_INFLIGHT[key] = run;
  try{ return await run; }
  finally{ delete DETAIL_INFLIGHT[key]; }
}
function applyDetail(wid, sid, d){
  if(!CURRENT || CURRENT.worker_id !== wid || TARGET !== sid)
    CHAT_STICK = true;
  ACTIVE = {kind:'w', wid:wid, sid:sid};
  CURRENT = d.conversation;
  MODE = d;
  TARGET = sid;
  try{ localStorage.setItem('musehub-last-chat',
    JSON.stringify({wid, sid})); }catch(e){}
  if(!protoOn()) TARGET = '';
  MSG_OFFSET = 0;
  reconcilePendingFromHistory(wid, sid,
    (CURRENT && CURRENT.messages) || []);
  renderMode(); renderDetail(); if(CHAT_STICK) clearCurrentUnread(); loadAvatar(wid); connectEvents(wid);
  if(typeof maybeAutoDrawer === 'function') maybeAutoDrawer();
}
function prefetchSideDetails(wid){
  // 当前成员主会话+全部旁聊预取进前端缓存, 切换不重拉
  const sides = ((CURRENT && CURRENT.side_chats) || [])
    .filter(x => !x.archived).map(x => x.session_id);
  ['', ...sides].forEach(sid => {
    if(!DETAIL_CACHE[detailKey(wid, sid)])
      fetchDetail(wid, sid, false, true).catch(() => {});
  });
}
/* 全队主会话详情空闲预取 (owner 2026-12-17 切换卡顿):
   首屏后错峰把每位成员详情拉进前端缓存 (后端落盘缓存,
   不 sync 不抢当前会话), 之后侧栏切换全部秒显。 */
let PREFETCH_ALL_STARTED = false;
function prefetchAllDetails(){
  if(PREFETCH_ALL_STARTED) return;
  PREFETCH_ALL_STARTED = true;
  const queue = WORKERS.map(w => w.worker_id)
    .filter(wid => !DETAIL_CACHE[detailKey(wid, '')]);
  const step = () => {
    const wid = queue.shift();
    if(wid === undefined) return;
    fetchDetail(wid, '', false, true).catch(() => {})
      .finally(() => setTimeout(step, 250));
  };
  setTimeout(step, 1500);
}
/* 悬停/触摸侧栏先预取该成员详情, 点下去已在缓存。 */
function prefetchOnHover(ev){
  const btn = ev.target.closest &&
    ev.target.closest('[data-worker],[data-switch]');
  if(!btn) return;
  const wid = btn.getAttribute('data-worker') ||
    btn.getAttribute('data-switch');
  if(!wid) return;
  const sid = unreadTargetSid(wid);
  if(!DETAIL_CACHE[detailKey(wid, sid)])
    fetchDetail(wid, sid, false, true).catch(() => {});
}
document.addEventListener('pointerover', prefetchOnHover,
  {passive: true});
document.addEventListener('touchstart', prefetchOnHover,
  {passive: true});

/* 增量轮询 (owner 2026-12-16 主旁一致): 参考 WS 实时推送,
   我们 6 秒 sync 增量拉当前会话, 有新消息自动追加。 */
let CHAT_POLLING = false;
setInterval(async () => {
  if(CHAT_POLLING || !CURRENT || document.hidden || SENDING) return;
  CHAT_POLLING = true;
  const wid = CURRENT.worker_id, sid = TARGET;
  try{
    const prevMsgs = CURRENT.messages || [];
    const prevIds = new Set(prevMsgs.map(msgId));
    const maxSeq = Math.max(0,...prevMsgs.map(m=>+m.seq||0));
    const maxAt = Math.max(0,...prevMsgs.map(m=>Date.parse(m.at||'')||0));
    const d = await fetchDetail(wid, sid, true);
    if(!CURRENT || CURRENT.worker_id !== wid || TARGET !== sid)
      return;
    const msgs = (d.conversation && d.conversation.messages) || [];
    const freshMsgs = msgs.filter(m =>
      !prevIds.has(msgId(m)) &&
      ((+m.seq||0) > maxSeq && maxSeq>0 ||
       (maxSeq===0 && (Date.parse(m.at||'')||0) > maxAt && maxAt>0)));
    // 草稿补全同 seq 文本变长/完成标志翻转也要刷新,
    // 且不一定在末尾 (2026-12-18 私聊截断)。
    const _sig = list => list.map(m =>
      (m.seq || m.id || '') + ':' +
      String(m.text || '').length + ':' +
      (m.incomplete ? 1 : 0)).join(',');
    const changed = _sig(msgs) !== _sig(prevMsgs);
    if(freshMsgs.length || changed){
      const keepOffset = MSG_OFFSET;
      const older = keepOffset>0 ? prevMsgs.filter(m =>
        !msgs.some(x=>msgId(x)===msgId(m)) &&
        ((+m.seq||0) < (+(msgs[0]||{}).seq||Infinity))) : [];
      applyDetail(wid, sid, d);
      if(older.length){
        CURRENT.messages = older.concat(CURRENT.messages||[]);
        MSG_OFFSET = keepOffset;
        renderMessages(true);
      }
      if(freshMsgs.length) noteNewMessages(freshMsgs.length);
      else updateNewPill();
    }
  }catch(e){ /* 下轮再试 */ }
  finally{ CHAT_POLLING = false; }
}, 5000);
/* 协议事件流实时 (owner 2026-12-16 像真网页): chat.subscribe
   delta 经后端 SSE 推前端; 正在输入/思考、流式草稿;
   轮询保留兜底。 */
let SSE_WID = null, SSE_SID = null, SSE_ABORT = null, DRAFT_TEXT = '', SSE_OK = false;
function showDraft(text, thinking){
  const box = $('#msgList'); if(!box) return;
  let el = $('#draftRow');
  if(!el){ el = document.createElement('div'); el.id='draftRow';
    el.className='im-draft'; }
  el.innerHTML = text ? esc(text) :
    '<span class="dots"><i></i><i></i><i></i></span> ' +
    esc(thinking || '正在思考…');
  box.appendChild(el);
  if(CHAT_STICK) chatStickBottom();
}
function hideDraft(){ const el=$('#draftRow'); if(el) el.remove();
  DRAFT_TEXT=''; }
async function connectEvents(wid){
  // 切旁聊必须重连带 session_id, 否则订阅追赶只追主会话,
  // 当前旁聊缺口没人补 (2026-12-16 23:40 增量慢)。
  if(SSE_WID === wid && SSE_SID === TARGET && SSE_OK) return;
  if(SSE_ABORT) SSE_ABORT.abort();
  SSE_WID = wid; SSE_SID = TARGET; SSE_OK = false;
  const ctrl = new AbortController(); SSE_ABORT = ctrl;
  try{
    const res = await fetch('/admin/api/chats/' +
      encodeURIComponent(wid) + '/events' +
      (TARGET ? '?session_id=' + encodeURIComponent(TARGET) : ''),
      {headers:{'Authorization':'Bearer ' + SESSION},
       signal: ctrl.signal});
    if(!res.ok || !res.body) throw new Error('sse ' + res.status);
    SSE_OK = true;
    const reader = res.body.getReader();
    const dec = new TextDecoder(); let buf = '';
    while(true){
      const {done, value} = await reader.read();
      if(done) break;
      buf += dec.decode(value, {stream:true});
      let i;
      while((i = buf.indexOf('\n\n')) >= 0){
        const frame = buf.slice(0, i); buf = buf.slice(i + 2);
        const line = frame.split('\n').find(l => l.startsWith('data:'));
        if(!line) continue;
        let ev; try{ ev = JSON.parse(line.slice(5)); }catch(e){ continue; }
        handleStreamEvent(wid, ev);
      }
    }
  }catch(e){ /* 轮询兜底 */ }
  SSE_OK = false;
  if(SSE_WID === wid && CURRENT && CURRENT.worker_id === wid)
    setTimeout(() => connectEvents(wid), 5000);
}
function handleStreamEvent(wid, ev){
  if(!CURRENT || CURRENT.worker_id !== wid) return;
  const sid = ev.session_id || '';
  const mine = !sid || sid === TARGET ||
    (!TARGET && !ev.session_id);
  if(ev.event === 'stream.ready' ||
     ev.event === 'stream.catchup'){
    // 订阅就绪/缺口追赶完成: 强制增量刷新当前会话,
    // 补齐订阅前产生的消息 (owner 2026-12-16 23:28)。
    if(mine) fetchDetail(wid, TARGET, true).then(d => {
      if(CURRENT && CURRENT.worker_id === wid &&
         MSG_OFFSET === 0) applyDetail(wid, TARGET, d);
      updateNewPill();
    }).catch(() => {});
    return;
  }
  if(ev.event === 'delta.message_start'){
    if(mine){ DRAFT_TEXT=''; showDraft('', '正在思考…'); }
  }else if(ev.event === 'delta.text_append'){
    if(mine){ DRAFT_TEXT += ev.text || ''; showDraft(DRAFT_TEXT); }
  }else if(ev.event === 'delta.message_done' ||
           ev.event === 'message.assistant'){
    // delta 直达上屏: 成稿文本先本地追加, 不等历史增量
    // 拉取 (被巡检/entry 锁堵时要几十秒); 后台 fetchDetail
    // 对账去重 (同文同会话本地条会被真条替换)。
    const finalText = (ev.text || DRAFT_TEXT || '').trim();
    if(mine) hideDraft();
    if(mine && finalText && CURRENT &&
       !(CURRENT.messages || []).some(m =>
         m.kind !== 'owner' &&
         String(m.text || '').trim() === finalText)){
      CURRENT.messages = (CURRENT.messages || []).concat([{
        id: 'delta-' + Date.now(), kind: 'worker',
        text: finalText, at: new Date().toISOString(),
        session_id: TARGET || null, source: 'delta'}]);
      renderMessages(true);
      if(CHAT_STICK) chatStickBottom();
      noteNewMessages(1);
    }
    // 附件/成稿即时刷新当前会话
    fetchDetail(wid, TARGET, true).then(d => {
      if(CURRENT && CURRENT.worker_id === wid && MSG_OFFSET === 0)
        applyDetail(wid, TARGET, d);
      updateNewPill();
    }).catch(() => {});
  }else if(false){
  }else if(ev.event === 'commentary' && mine && ev.text){
    showDraft('', ev.text.slice(0, 80));
  }
}
function detailSig(d){
  const c = (d && d.conversation) || {};
  const msgs = c.messages || [];
  const last = msgs[msgs.length - 1] || {};
  return [msgs.length, last.seq || '', last.at || '',
    String(last.text || '').length, c.unread_total || 0,
    (c.side_chats || []).length].join('|');
}
async function loadDetail(wid, sessionId){
  hideToastFor(wid, 'message', sessionId || '');
  const sid = sessionId || '';
  const cached = DETAIL_CACHE[detailKey(wid, sid)];
  if(cached){
    applyDetail(wid, sid, cached);
    // 后台刷新: 回来时仍在同一会话才更新画面
    fetchDetail(wid, sid, true).then(d => {
      if(CURRENT && CURRENT.worker_id === wid && TARGET === sid &&
         detailSig(d) !== detailSig({conversation: CURRENT})){
        const keepOffset = MSG_OFFSET;
        applyDetail(wid, sid, d);
        MSG_OFFSET = keepOffset;
      }
    }).catch(() => {});
    prefetchSideDetails(wid);
    return;
  }
  /* 未缓存切换也缓存先显 (owner 2026-12-17 切换卡顿):
     旧路先等 sync=1 同步增量 (后端最长等 2.5 秒) 才上屏,
     首次切每位技师都卡。改后端落盘缓存立即回先上屏,
     sync 增量后台追赶, 回来仍在同一会话才刷新。 */
  let d;
  try{ d = await fetchDetail(wid, sid); }
  catch(e){
    d = await fetchDetail(wid, sid, true);
    applyDetail(wid, sid, d);
    prefetchSideDetails(wid);
    return;
  }
  applyDetail(wid, sid, d);
  fetchDetail(wid, sid, true).then(d2 => {
    if(CURRENT && CURRENT.worker_id === wid && TARGET === sid &&
       detailSig(d2) !== detailSig({conversation: CURRENT})){
      const keepOffset = MSG_OFFSET;
      applyDetail(wid, sid, d2);
      MSG_OFFSET = keepOffset;
    }
  }).catch(() => {});
  prefetchSideDetails(wid);
  if(wid === 'leader'){
    const stale = !(CURRENT.messages || []).length;
    if(stale && !window.__leaderHistSyncing){
      window.__leaderHistSyncing = true;
      syncLeaderHistory().finally(() =>
        window.__leaderHistSyncing = false);
    }
  }
}
let LOADALL_SEQ = 0;
let CHAT_ENTRY_PENDING = true;
async function loadAll(selectId, sessionId){
  /* 手机一跳进对话 (owner 2026-12-17): 总览查看带
     worker/session 直达对应主/旁会话; 普通进私聊恢复
     上次会话。旧逻辑缓存先行会先设 CURRENT, 摘要回来
     locate 条件失效, 只剩列表; 普通手机入口又不恢复
     last, 必须两跳。入口意图独立保存, 摘要回来仍展开
     对话; 点返回写 ?list=1, 刷新停列表, 之后内部刷新
     不把用户从列表拽回对话。 */
  const params0 = new URLSearchParams(location.search);
  const qWorker0 = params0.get('worker') || '';
  const listIntent = params0.get('list') === '1' && !qWorker0;
  let entryIntent = !listIntent &&
    (CHAT_ENTRY_PENDING || !!qWorker0);
  /* 手机首屏直接进列表: 不靠 last-chat 自动恢复进对话区;
     带 ?worker 直达会话除外 (owner 2026-12-19) */
  let last0 = null;
  try{ last0 = JSON.parse(localStorage.getItem(
    'musehub-last-chat') || 'null'); }catch(e){}
  try{
    const earlyWid = selectId || qWorker0 ||
      (last0 && last0.wid);
    const earlySid = sessionId !== undefined ? sessionId
      : (qWorker0 ? (params0.get('session') || '')
         : ((last0 && last0.sid) || ''));
    if(earlyWid && DETAIL_CACHE[detailKey(earlyWid, earlySid)] &&
       (entryIntent || selectId || true) &&
       !(CURRENT && CURRENT.worker_id === earlyWid &&
         TARGET === earlySid)){
      window.__earlyDetailKey = detailKey(earlyWid, earlySid);
      loadDetail(earlyWid, earlySid).catch(() => {});
    }
  }catch(e){}
  // 首屏不互相等（owner 2026-12-16 首进缓慢）：摘要/状态/额度
  // 各自到达各自渲染，任一慢或失败不堵列表；骨架先出。
  const seq = ++LOADALL_SEQ;
  const workersP = api('/admin/api/workers').then(workers => {
    if(seq !== LOADALL_SEQ) return;
    META = {};
    ((workers && workers.workers) || []).forEach(w => {
      META[w.id] = w;
    });
    if(WORKERS.length) renderWorkers();
    if(CURRENT) renderHead();
  }).catch(() => null);
  fetchAvatars().then(() => {
    if(seq !== LOADALL_SEQ) return;
    if(WORKERS.length) renderWorkers();
    if(CURRENT){ renderHead(); renderMessages(); }
  }).catch(() => null);
  const quotaP = fetchQuota().then(quota => {
    if(seq !== LOADALL_SEQ) return;
    QUOTA = (quota && quota.snapshots) || {};
    if(WORKERS.length) renderWorkers();
    if(CURRENT) renderHead();
  }).catch(() => null);
  let chats;
  try{
    chats = await api('/admin/api/chats');
  }catch(e){
    if(seq === LOADALL_SEQ && !WORKERS.length){
      $('#workerList').innerHTML =
        '<div style="padding:14px"><p class="sub">私聊列表加载失败：' +
        esc(e.message) + '</p><button type="button" id="chatsRetry" ' +
        'style="min-height:44px;padding:0 18px;border-radius:999px;' +
        'border:0;background:#111;color:#fff;font-weight:600">重试</button></div>';
      const rb = $('#chatsRetry');
      if(rb) rb.addEventListener('click', () =>
        loadAll(selectId).catch(() => {}));
    }
    throw e;
  }
  if(seq !== LOADALL_SEQ) return;
  WORKERS = chats.workers || [];
  if(chats.chat_prefs) CHAT_PREFS = chats.chat_prefs;
  // 首屏摘要即建未读基线, 之后增量才弹 toast (旧首轮
  // syncMessageBadges 才建基线, 首轮前到达的新消息被吞)
  if(!UNREAD_SEEN) UNREAD_SEEN = Object.fromEntries(
    WORKERS.map(w => [String(w.worker_id),
                      Number(w.unread_total) || 0]));
  MODE = chats;
  renderMode(); renderWorkers();
  const hasWorker = wid => !!wid && WORKERS.some(w =>
    String(w.worker_id) === String(wid));
  const validLast = hasWorker(last0 && last0.wid) ? last0 : null;
  let pick = selectId ||
    (hasWorker(qWorker0) ? qWorker0 : '') ||
    (CURRENT && CURRENT.worker_id) ||
    (validLast && validLast.wid) ||
    (WORKERS[0] && WORKERS[0].worker_id);
  let keepSid = sessionId !== undefined ? sessionId
    : (hasWorker(qWorker0) ? (params0.get('session') || '')
       : (pick && CURRENT && pick === CURRENT.worker_id ? TARGET
          : (validLast && pick === validLast.wid
             ? (validLast.sid || '') : '')));
  const locate = entryIntent && !!pick;
  if(qWorker0 && history.replaceState)
    history.replaceState(null, '', '/admin/chats');
  if(pick){
    if(!(window.__earlyDetailKey ===
         detailKey(pick, keepSid) && CURRENT &&
         CURRENT.worker_id === pick && TARGET === keepSid))
      await loadDetail(pick, keepSid);
    window.__earlyDetailKey = '';
  }
  CHAT_ENTRY_PENDING = false;
  // 旁聊后台拉取/失败重试（owner 2026-12-16 17:15/19:35）：
  // 节点故障可能持续远超 1 分钟，旧上限 20 次停重试导致恢复
  // 后页面不自动补。改为不封顶退避：前 20 次 3 秒、之后
  // 30 秒一轮，补齐即停并清计数；保留当前旁聊与弹窗开合。
  const sidePending = w => ['loading', 'stale'].includes(
      w.side_chats_status) ||
    (w.side_chats_status && !['ok', 'disabled'].includes(
      w.side_chats_status) && !w.side_chat_count);
  const anyPending = WORKERS.some(sidePending) ||
    (CURRENT && sidePending(CURRENT));
  if(anyPending && !window.__sideRepoll){
    window.__sideRepoll = true;
    window.__sideRepollN = (window.__sideRepollN || 0) + 1;
    const delay = window.__sideRepollN <= 20 ? 3000 : 30000;
    setTimeout(() => {
      window.__sideRepoll = false;
      loadAll(CURRENT && CURRENT.worker_id, TARGET)
        .catch(() => {});
    }, delay);
  }else if(!anyPending){
    window.__sideRepollN = 0;
  }
  prefetchAllDetails();
  await Promise.allSettled([workersP, quotaP]);
}
/* 异步发送确认: POST 只等受理(约30秒), dispatching/超时/网络错
   转 confirming 轮询 send-status(约2秒,最长约10分钟)并靠历史
   对账; 只有明确 safe_to_retry 的 failed 才给重试, uncertain
   只给核对历史, 绝不盲目重发防重复。 */
const SEND_ACCEPT_TIMEOUT_MS = 30000;
const SEND_CONFIRM_DEADLINE_MS = 10 * 60 * 1000;
const SEND_STATUS_POLL_MS = 2000;
const SEND_NOT_FOUND_GRACE_MS = 30000;
function createPendingEntry(text, extra){
  return Object.assign({
    _pending: true, kind: 'owner', source: 'private_log',
    worker_id: CURRENT.worker_id, session_id: TARGET || null,
    text: text, at: new Date().toISOString(),
    status: 'dispatching', detail: '发送确认中…',
    contract: null, sensitive: false, attachments: [],
    safe_to_retry: false, uncertain: false, _failed: false,
    _startedAt: Date.now(),
    idempotency_key: 'ui-' + Date.now().toString(36) + '-' +
      Math.random().toString(36).slice(2, 10),
  }, extra || {});
}
function pendingByKey(key){
  return PENDING.find(p =>
    String(p.idempotency_key || '') === String(key || '')) || null;
}
function entryIsCurrent(entry){
  return !!(CURRENT &&
    String(CURRENT.worker_id) === String(entry.worker_id) &&
    (TARGET || '') === (entry.session_id || ''));
}
function renderPendingEntry(entry){
  if(entryIsCurrent(entry)) renderMessages();
}
function clearSendPoll(entry){
  if(entry._pollTimer){ clearTimeout(entry._pollTimer);
    entry._pollTimer = null; }
}
function removePending(entry){
  clearSendPoll(entry);
  PENDING = PENDING.filter(p => p !== entry);
}
function normalizeMsgText(text, files){
  return cleanBubbleText(text, files || [])
    .replace(/\s+/g, ' ').trim();
}
function attachmentNames(list){
  const names = new Set();
  (list || []).forEach(a => {
    [a && a.stored_name, a && a.rel_path, a && a.name]
      .forEach(n => {
        if(!n) return;
        const s = String(n).replace(/^sandbox:\/\//, '')
          .replace(/^\/+/, '');
        names.add(s.toLowerCase());
        names.add(s.split('/').pop().toLowerCase());
      });
  });
  return names;
}
/* 历史对账: 同成员同会话的老板历史消息, 规范化文本一致或
   附件 stored_name 一致(且文本不冲突), 时间窗内才移除
   pending; 一条历史只对掉一条, 防同文误删。 */
function reconcilePendingFromHistory(wid, sid, messages){
  const msgs = (messages || []).filter(m => m && !m._pending &&
    (m.kind === 'owner' || m.kind === 'boss' ||
     m.role === 'user' || m.role === 'owner' ||
     m.role === 'boss') &&
    String(m.session_id || '') === String(sid || ''));
  if(!msgs.length || !PENDING.length) return 0;
  const used = new Set();
  let removed = 0;
  [...PENDING].forEach(entry => {
    if(String(entry.worker_id) !== String(wid) ||
       String(entry.session_id || '') !== String(sid || ''))
      return;
    if(!['dispatching', 'confirming', 'uncertain', 'failed']
        .includes(entry.status)) return;
    const entryAt = entry._attemptAt ||
      Date.parse(entry.at || '') || entry._startedAt || 0;
    const entryText = normalizeMsgText(entry.text,
      messageFiles(entry));
    const entryFiles = attachmentNames(
      (entry.attachments || []).concat(messageFiles(entry)));
    const hit = msgs.find(m => {
      if(used.has(m)) return false;
      const at = Date.parse(m.at || '');
      if(!at || !entryAt) return false;
      if(at < entryAt - 120000 || at > Date.now() + 300000)
        return false;
      const mText = normalizeMsgText(m.text, messageFiles(m));
      if(entryText && mText) return entryText === mText;
      const mFiles = attachmentNames(messageFiles(m));
      return [...entryFiles].some(n => mFiles.has(n));
    });
    if(hit){
      used.add(hit);
      const wasConfirming = entry.status !== 'failed';
      removePending(entry);
      removed++;
      if(wasConfirming) showResult(true, '已发送');
    }
  });
  if(removed && CURRENT &&
     String(CURRENT.worker_id) === String(wid) &&
     (TARGET || '') === String(sid || '')) renderMessages();
  return removed;
}
async function refreshEntryDetail(entry){
  if(!entryIsCurrent(entry)) return;
  try{
    const d = await fetchDetail(entry.worker_id,
      entry.session_id || '', true);
    if(entryIsCurrent(entry) && MSG_OFFSET === 0)
      applyDetail(entry.worker_id, entry.session_id || '', d);
  }catch(e){ /* 轮询兜底刷新 */ }
}
function finishSent(entry, d){
  if(!PENDING.includes(entry)) return;
  removePending(entry);
  entry.status = 'sent'; entry._failed = false;
  entry.uncertain = false; entry.safe_to_retry = false;
  showResult(true, '已发送 · ' +
    (channelName(d && d.channel) || '现有通道') +
    (d && d.duplicate ? ' · 幂等命中未重复发送' : '') +
    (d && d.detail && /回退|fallback/i.test(d.detail)
      ? ' · ' + d.detail : ''));
  renderPendingEntry(entry);
  refreshEntryDetail(entry);
}
function markSendFailed(entry, detail, safe){
  clearSendPoll(entry);
  entry.status = 'failed'; entry._failed = true;
  entry.uncertain = false;
  entry.safe_to_retry = !!safe;
  entry.detail = detail || '发送失败';
  showResult(false, '发送失败：' + entry.detail);
  renderPendingEntry(entry);
}
function markSendUncertain(entry, detail){
  clearSendPoll(entry);
  entry.status = 'uncertain'; entry._failed = true;
  entry.uncertain = true; entry.safe_to_retry = false;
  entry.detail = detail || '发送结果不确定，请核对历史';
  showResult(false, entry.detail);
  renderPendingEntry(entry);
}
function scheduleSendPoll(entry, delay){
  clearSendPoll(entry);
  entry._pollTimer = setTimeout(() => pollSendStatus(entry),
    delay || SEND_STATUS_POLL_MS);
}
function startConfirming(entry, detail){
  entry.status = 'confirming'; entry._failed = false;
  entry.detail = detail || '发送确认中…';
  if(!entry._confirmDeadline ||
     entry._confirmDeadline < Date.now())
    entry._confirmDeadline = Date.now() +
      SEND_CONFIRM_DEADLINE_MS;
  renderPendingEntry(entry);
  scheduleSendPoll(entry, 1500);
}
async function checkEntryHistory(entry){
  const now = Date.now();
  if(entry._lastHistCheck && now - entry._lastHistCheck < 15000)
    return;
  entry._lastHistCheck = now;
  try{
    const d = await fetchDetail(entry.worker_id,
      entry.session_id || '', true);
    const msgs = (d.conversation && d.conversation.messages) || [];
    reconcilePendingFromHistory(entry.worker_id,
      entry.session_id || '', msgs);
    if(entryIsCurrent(entry) && MSG_OFFSET === 0 &&
       !PENDING.includes(entry))
      applyDetail(entry.worker_id, entry.session_id || '', d);
  }catch(e){ /* 状态轮询继续 */ }
}
async function pollSendStatus(entry){
  if(!PENDING.includes(entry) || entry._polling) return;
  if(entry.status !== 'confirming' &&
     entry.status !== 'dispatching') return;
  if(entry._confirmDeadline &&
     Date.now() > entry._confirmDeadline){
    markSendUncertain(entry,
      '发送确认超时，结果不确定，请核对历史');
    return;
  }
  entry._polling = true;
  try{
    const d = await api('/admin/api/chats/' +
      encodeURIComponent(entry.worker_id) +
      '/send-status?idempotency_key=' +
      encodeURIComponent(entry.idempotency_key),
      {timeout_ms: 10000});
    entry._notFoundSince = 0;
    const st = d.status ||
      ((d.record && d.record.status) || '');
    if(st === 'sent'){ finishSent(entry, d); return; }
    if(st === 'failed'){
      if(d.safe_to_retry && !d.uncertain)
        markSendFailed(entry, d.detail || '发送失败', true);
      else markSendUncertain(entry,
        d.detail || '发送结果不确定，请核对历史');
      return;
    }
    if(st === 'uncertain' || d.uncertain){
      markSendUncertain(entry,
        d.detail || '发送结果不确定，请核对历史');
      return;
    }
    entry.status = 'confirming';
    entry.detail = '发送确认中…';
    renderPendingEntry(entry);
    await checkEntryHistory(entry);
    if(PENDING.includes(entry)) scheduleSendPoll(entry,
      Date.now() - (entry._attemptAt || 0) > 60000 ? 3000
        : SEND_STATUS_POLL_MS);
  }catch(e){
    if(!PENDING.includes(entry)) return;
    if(e && e.status === 404){
      if(!entry._notFoundSince)
        entry._notFoundSince = Date.now();
      if(Date.now() - entry._notFoundSince >
          SEND_NOT_FOUND_GRACE_MS){
        markSendFailed(entry,
          '未找到发送记录，可安全重试', true);
        return;
      }
      scheduleSendPoll(entry, SEND_STATUS_POLL_MS);
      return;
    }
    entry.status = 'confirming';
    entry.detail = '发送确认中…';
    renderPendingEntry(entry);
    await checkEntryHistory(entry);
    if(PENDING.includes(entry)) scheduleSendPoll(entry, 3000);
  }finally{ entry._polling = false; }
}
function handleSendResult(entry, d){
  const st = (d && d.status) || (d && d.ok ? 'sent' : '');
  if(st === 'sent' || (d && d.ok && st !== 'dispatching')){
    finishSent(entry, d); return;
  }
  if(st === 'failed'){
    if(d.safe_to_retry && !d.uncertain)
      markSendFailed(entry, d.detail || '发送失败', true);
    else markSendUncertain(entry,
      d.detail || '发送结果不确定，请核对历史');
    return;
  }
  if(st === 'uncertain' || (d && d.uncertain)){
    markSendUncertain(entry,
      d.detail || '发送结果不确定，请核对历史');
    return;
  }
  startConfirming(entry);
}
async function doSend(entry, opts){
  opts = opts || {};
  if(entry._sending) return;
  entry._sending = true;
  SENDING = true;
  updateComposer();
  entry._failed = false;
  entry.uncertain = false;
  entry.safe_to_retry = false;
  entry.status = 'dispatching';
  entry.detail = '发送确认中…';
  entry._startedAt = entry._startedAt || Date.now();
  entry._attemptAt = Date.now();
  entry._notFoundSince = 0;
  entry._confirmDeadline = 0;
  clearSendPoll(entry);
  renderPendingEntry(entry);
  const body = {message: entry.text,
    idempotency_key: entry.idempotency_key};
  if(entry.session_id) body.session_id = entry.session_id;
  if(entry.contract) body.contract = entry.contract;
  if(entry.sensitive) body.sensitive = true;
  if(entry.attachments && entry.attachments.length)
    body.attachments = entry.attachments;
  if(opts.retry_failed) body.retry_failed = true;
  try{
    const d = await api('/admin/api/chats/' +
      encodeURIComponent(entry.worker_id) + '/send',
      {method:'POST', body: JSON.stringify(body),
       timeout_ms: SEND_ACCEPT_TIMEOUT_MS});
    handleSendResult(entry, d || {});
  }catch(e){
    const code = e && e.status;
    if(code && code >= 400 && code < 500 &&
       ![404, 408, 429].includes(code)){
      markSendFailed(entry, e.message, true);
    }else{
      /* 受理超时/网络错/5xx: 可能已受理, 不假失败,
         转 confirming 轮询状态并靠历史对账。 */
      startConfirming(entry);
    }
  }finally{
    entry._sending = false;
    SENDING = false;
    updateComposer();
  }
}
async function retryFailed(entry){
  if(!entry || entry._sending || SENDING) return;
  if(entry.status !== 'failed' || !entry.safe_to_retry ||
     entry.uncertain) return;
  await doSend(entry, {retry_failed: true});
}
function reconcileEntry(entry){
  if(!entry || entry._sending) return;
  entry._confirmDeadline = 0;
  entry._notFoundSince = 0;
  entry._lastHistCheck = 0;
  startConfirming(entry, '核对历史中…');
  clearSendPoll(entry);
  pollSendStatus(entry);
  checkEntryHistory(entry);
}
async function sendCurrent(){
  if(SENDING) return;
  if(!CURRENT){ showResult(false, '先选一位技师。'); return; }
  let text = $('#composer').value.trim();
  if(!text && ATTACH.length) text = '发你一个文件，麻烦看一下。';
  if(text && QUOTE)
    text = '引用「' + QUOTE.slice(0, 300) + '」\n' + text;
  if(!text){ showResult(false, '先写点什么。'); return; }
  if(TARGET && !protoOn()){
    showResult(false, '协议已关闭，不能指定旁聊发送。');
    return;
  }
  const entry = createPendingEntry(text, {
    contract: contractAllowed(CURRENT)
      ? currentContract() : null,
    attachments: ATTACH.slice(),
  });
  PENDING.push(entry);
  CHAT_STICK = true;
  $('#composer').value = '';
  ATTACH = []; CONTRACT = null; QUOTE = null;
  $('#contractExpected').value = '';
  $('#contractAcceptance').value = '';
  autoGrow(); updateComposer();
  await doSend(entry);
}
document.addEventListener('click', async ev => {
  const optBtn = ev.target.closest('[data-opt]');
  if(optBtn && !optBtn.disabled){
    // 官方选项按钮: 点击发送对应回复原文到当前会话
    if(SENDING || !CURRENT) return;
    if(TARGET && !protoOn()){
      showResult(false, '协议已关闭，不能指定旁聊发送。');
      return;
    }
    const wrap = optBtn.closest('.im-options');
    if(wrap) wrap.querySelectorAll('[data-opt]').forEach(b => {
      b.disabled = true;
      if(b === optBtn) b.classList.add('picked');
    });
    const entry = createPendingEntry(
      optBtn.getAttribute('data-opt'), {
      idempotency_key: 'ui-opt-' +
        Date.now().toString(36) + '-' +
        Math.random().toString(36).slice(2, 10),
    });
    PENDING.push(entry);
    CHAT_STICK = true;
    await doSend(entry);
    return;
  }
  const retry = ev.target.closest('[data-retry]');
  if(retry){
    const entry = pendingByKey(
      retry.getAttribute('data-retry'));
    if(entry) await retryFailed(entry);
    return;
  }
  const reconcileBtn =
    ev.target.closest('[data-reconcile]');
  if(reconcileBtn){
    const entry = pendingByKey(
      reconcileBtn.getAttribute('data-reconcile'));
    if(entry) reconcileEntry(entry);
    return;
  }
  const sessBtn = ev.target.closest('#sessBtn');
  if(sessBtn){
    SESS_MENU_OPEN = !SESS_MENU_OPEN;
    if(!SESS_MENU_OPEN) RENAME_SID = null;
    renderTabs();
    return;
  }
  const archiveBtn = ev.target.closest('[data-archive]');
  if(archiveBtn && CURRENT){
    const sid = archiveBtn.getAttribute('data-archive');
    const s = (CURRENT.side_chats || []).find(x =>
      x.session_id === sid);
    const nm = (s && (s.title || s.session_id)) || sid;
    if(!confirm('归档旁聊「' + nm + '」？\n' +
        '归档后它会从会话列表消失' +
        '（协议只有归档、不是彻底删除）。')) return;
    archiveBtn.disabled = true;
    archiveBtn.textContent = '归档中…';
    try{
      await api('/admin/api/chats/' +
        encodeURIComponent(CURRENT.worker_id) +
        '/archive-session',
        {method:'POST',
         body: JSON.stringify({session_id: sid})});
      CURRENT.side_chats = (CURRENT.side_chats || []).filter(
        x => x.session_id !== sid);
      if(RENAME_SID === sid) RENAME_SID = null;
      showResult(true, '旁聊已归档');
      if(TARGET === sid){
        TARGET = '';
        SESS_MENU_OPEN = false;
        renderTabs();
        await loadDetail(CURRENT.worker_id, '');
      }else{
        renderTabs();
      }
    }catch(e){
      showResult(false, '归档失败：' + e.message);
      renderTabs();
    }
    return;
  }
  const renameBtn = ev.target.closest('[data-rename]');
  if(renameBtn){
    RENAME_SID = renameBtn.getAttribute('data-rename');
    renderTabs();
    return;
  }
  if(ev.target.closest('[data-rename-cancel]')){
    RENAME_SID = null;
    renderTabs();
    return;
  }
  const renameSave = ev.target.closest('[data-rename-save]');
  if(renameSave && CURRENT){
    const sid = renameSave.getAttribute('data-rename-save');
    const title = ($('#renameInput').value || '').trim();
    if(!title){ showResult(false, '旁聊名不能为空。'); return; }
    renameSave.disabled = true;
    renameSave.textContent = '保存中…';
    try{
      const d = await api('/admin/api/chats/' +
        encodeURIComponent(CURRENT.worker_id) + '/rename-session',
        {method:'POST',
         body: JSON.stringify({session_id: sid, title: title})});
      const s = (CURRENT.side_chats || []).find(x =>
        x.session_id === sid);
      if(s){ s.title = d.title; s.title_source = d.title_source; }
      RENAME_SID = null;
      renderTabs();
      showResult(true, d.title_source === 'official'
        ? '旁聊已改名（官方）' : '已存本地别名（仅后台显示）');
    }catch(e){
      showResult(false, '改名失败：' + e.message);
      renderTabs();
    }
    return;
  }
  if(SESS_MENU_OPEN && !ev.target.closest('#sessionTabs')){
    SESS_MENU_OPEN = false;
    RENAME_SID = null;
    renderTabs();
  }
  const tab = ev.target.closest('[data-session]');
  if(tab && CURRENT){
    const sid = tab.getAttribute('data-session') || '';
    TARGET = sid;
    SESS_MENU_OPEN = false;
    RENAME_SID = null;
    renderTabs();
    if(!DETAIL_CACHE[detailKey(CURRENT.worker_id, sid)])
      $('#msgList').innerHTML =
        '<div class="im-empty">正在加载' +
        (sid ? '旁聊历史' : '主对话') + '…</div>';
    try{ await loadDetail(CURRENT.worker_id, sid); }
    catch(e){ showResult(false, '加载失败：' + e.message); }
    return;
  }
  const btn = ev.target.closest('[data-worker]');
  if(!btn) return;
  if(btn.dataset.longPressed){
    delete btn.dataset.longPressed; return;
  }
  $('#imRoot').classList.remove('show-group');
  // 手动点技师同未读查看: 有未读直达对应主/旁会话贴底
  // 清零, 无未读进主会话 (owner 2026-12-17)。
  const wid = btn.getAttribute('data-worker');
  TARGET = unreadTargetSid(wid);
  try{
    await loadDetail(wid, TARGET);
    enterChatView();
  }catch(e){ showResult(false, e.message); }
});
$('#backBtn').addEventListener('click', () => leaveChatView(false));
$('#msgList').addEventListener('wheel', ev => {
  if(ev.deltaY < 0) CHAT_STICK = false;
}, {passive: true});
let _touchY = null;
$('#msgList').addEventListener('touchstart', ev => {
  _touchY = ev.touches[0].clientY;
}, {passive: true});
$('#msgList').addEventListener('touchmove', ev => {
  if(_touchY !== null && ev.touches[0].clientY > _touchY + 6)
    CHAT_STICK = false;
}, {passive: true});
/* 胶囊点击走 document 捕获委托：不怕局部层叠/重渲染，
   点击必回底并隐藏 (owner 2026-12-16 点不了)。 */
document.addEventListener('click', ev => {
  if(!ev.target.closest('#newMsgPill')) return;
  ev.preventDefault();
  ev.stopPropagation();
  chatGoBottom();
}, true);
$('#msgList').addEventListener('keydown', ev => {
  if(['ArrowUp','PageUp','Home'].includes(ev.key))
    CHAT_STICK = false;
});
let LAST_SCROLL_TOP = 0;
$('#msgList').addEventListener('scroll', () => {
  const box = $('#msgList');
  const movedUp = box.scrollTop < LAST_SCROLL_TOP - 4;
  LAST_SCROLL_TOP = box.scrollTop;
  if(CHAT_RENDERING || Date.now() < CHAT_SCROLL_SUPPRESS_UNTIL){
    // 渲染撑高时 scrollTop 不变、距底变大, 不能误判离底
    // 把贴底计数攒起来; 只有用户上拖才关贴底。
    if(movedUp && chatDistBottom(box) > 160) CHAT_STICK = false;
    updateNewPill();
    if(box.scrollTop < 80 && !CHAT_STICK) loadOlder();
    return;
  }
  const dist = chatDistBottom(box);
  if(dist < 120 || chatAtBottom(box)){
    CHAT_STICK = true;
    NEW_MSG_COUNT = 0;
    const pill = $('#newMsgPill');
    if(pill) pill.hidden = true;
  }else if(dist > 160){
    CHAT_STICK = false;
  }
  updateNewPill();
  if(box.scrollTop < 80) loadOlder();
});
$('#imSearch').addEventListener('input', renderWorkers);
$('#imSearch').addEventListener('compositionend', renderWorkers);
$('#imSearch').addEventListener('search', renderWorkers);
$('#sendBtn').addEventListener('click', sendCurrent);
['input','keyup','compositionend','change'].forEach(evt =>
  $('#composer').addEventListener(evt, () => {
    autoGrow(); updateComposer();
  }));
$('#composer').addEventListener('focus', () => {
  setTimeout(() => {
    fitViewport();
    if(CHAT_STICK) chatStickBottom();
  }, 300);
});
$('#composer').addEventListener('keydown', ev => {
  if(ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing &&
      ev.keyCode !== 229){
    ev.preventDefault();
    sendCurrent();
  }
});
window.addEventListener('resize', fitViewport);
window.addEventListener('orientationchange', () =>
  setTimeout(fitViewport, 300));
if(window.visualViewport){
  window.visualViewport.addEventListener('resize', fitViewport);
  window.visualViewport.addEventListener('scroll', fitViewport);
}
function toggleMenu(id){
  const m = $(id);
  const show = !m.classList.contains('show');
  document.querySelectorAll('.im-menu').forEach(x =>
    x.classList.remove('show'));
  if(show) m.classList.add('show');
}
function toggleContract(){
  openContractModal();
}
$('#plusBtn').addEventListener('click', () => toggleMenu('#plusMenu'));
$('#contractSave').addEventListener('click', saveContract);
$('#contractCancel').addEventListener('click', closeContractModal);
$('#contractClear').addEventListener('click', clearContract);
$('#contractModal').addEventListener('click', ev => {
  if(ev.target.id === 'contractModal') closeContractModal();
});
document.addEventListener('keydown', ev => {
  if(ev.key === 'Escape'){
    closeContractModal(); closeInfo(); closeDrawer();
    closeChatSearch();
    document.querySelectorAll('.im-menu').forEach(x =>
      x.classList.remove('show'));
  }
});





['fileInput','cameraInput','photoInput','videoInput'].forEach(id => {
  const el = document.getElementById(id);
  if(el) el.addEventListener('change', ev => {
    uploadFile(ev.target.files[0]); ev.target.value = '';
  });
});
document.addEventListener('click', ev => {
  const un = ev.target.closest('[data-unattach]');
  if(un){
    ATTACH.splice(Number(un.getAttribute('data-unattach')), 1);
    updateComposer(); return;
  }
  if(ev.target.closest('[data-unquote]')){
    QUOTE = null; updateComposer(); return;
  }
  if(ev.target.closest('[data-unchip-task]')){
    CONTRACT = null;
    $('#contractExpected').value = '';
    $('#contractAcceptance').value = '';
    updateComposer(); return;
  }
  if(ev.target.closest('[data-chip-task]')){
    openContractModal(); return;
  }
  const plus = ev.target.closest('[data-plus]');
  if(plus){
    $('#plusMenu').classList.remove('show');
    const act = plus.getAttribute('data-plus');
    if(act === 'file') $('#fileInput').click();
    else if(act === 'camera') $('#cameraInput').click();
    else if(act === 'photo') $('#photoInput').click();
    else if(act === 'video') $('#videoInput').click();
    else if(act === 'task') toggleContract();
    return;
  }
  if(!ev.target.closest('.im-card,.im-menu,#moreBtn'))
    document.querySelectorAll('.im-menu').forEach(x =>
      x.classList.remove('show'));
});
$('#moreBtn').addEventListener('click', () => toggleMenu('#moreMenu'));
let INFO_ACTION = null;
function showInfo(title, html, actionText, actionFn){
  $('#infoTitle').textContent = title;
  $('#infoBody').innerHTML = html;
  const b = $('#infoAction');
  INFO_ACTION = actionFn || null;
  b.style.display = actionText ? '' : 'none';
  b.textContent = actionText || '';
  $('#infoModal').classList.add('show');
}
function closeInfo(){ $('#infoModal').classList.remove('show'); }
$('#infoClose').addEventListener('click', closeInfo);
$('#infoAction').addEventListener('click', () => {
  if(INFO_ACTION) INFO_ACTION();
});
$('#infoModal').addEventListener('click', ev => {
  if(ev.target.id === 'infoModal') closeInfo();
});
async function moreMemberDetail(){
  // 成员详情与技师页详情同款 (owner 2026-12-18): 额度中心 +
  // 成员详情表, 不跳转; 领队成员同规格。
  const wid = CURRENT.worker_id, label = CURRENT.label;
  showInfo('详情 · ' + label, '<p class="sub">加载中…</p>');
  try{
    const d = await api('/admin/api/members/' +
      encodeURIComponent(wid));
    const w = d.worker || d.member || {};
    const isLeader = wid === 'leader';
    const pt = w.proxy_test;
    const sessPresent = w.session_present;
    const rows = [
      ['身份', isLeader ? '领队' : '成员'],
      ['状态', w.status],
      ['交付', isLeader ? '领队' : '对话直传'],
      ['账号', d.account ? d.account.label
        : (w.account_label || '未关联')],
      ['会话', sessPresent ? '已登录' : '会话缺失'],
      ...(isLeader ? [['发送 Key', w.send_key_masked || '未设置']] : []),
      ['代理', (w.proxy && w.proxy.server) ||
        '直连（未配专属代理）'],
      ['代理测试', pt ? ((pt.ok ? '通过' : '未通过') +
        (pt.exit_ip ? ' · 出口 ' + pt.exit_ip : '') +
        (pt.latency_ms != null ? ' · ' + pt.latency_ms + 'ms' : '') +
        (!pt.ok && pt.error_detail ? ' · ' + pt.error_detail : ''))
        : '还没有与当前代理相符的测试结果'],
      ['岗位', w.position],
      ['职责', w.responsibilities],
      ['性格', w.personality],
      ['备注', w.notes],
    ].filter(([, v]) => v !== undefined && v !== null && v !== '');
    const snap = QUOTA[wid] || null;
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
      '</div><div style="padding:10px 0 0">' +
      '<button type="button" id="detailQuotaRefresh">刷新额度</button>' +
      '</div></section>';
    showInfo('详情 · ' + label, quotaCenter +
      '<h3 style="margin:14px 0 8px">成员详情</h3>' +
      '<table class="mdetail">' + rows.map(([k, v]) =>
        '<tr><th>' + esc(k) + '</th><td>' + esc(v) +
        '</td></tr>').join('') + '</table>');
    const qr = $('#detailQuotaRefresh');
    if(qr) qr.addEventListener('click', async () => {
      qr.disabled = true; qr.textContent = '刷新中…';
      await syncQuota(wid);
      if(CURRENT && CURRENT.worker_id === wid)
        await moreMemberDetail();
    });
  }catch(e){ showInfo('详情 · ' + label, esc(e.message)); }
}

function openEmbedModal(title, url){
  $('#embedTitle').textContent = title;
  $('#embedFrame').src = url;
  $('#embedModal').classList.add('show');
}
function closeEmbedModal(){
  $('#embedModal').classList.remove('show');
  $('#embedFrame').src = 'about:blank';
}
$('#embedClose').addEventListener('click', closeEmbedModal);
$('#membersBtn').addEventListener('click', () =>
  openEmbedModal('技师', '/admin/members?embed=1'));
$('#settingsBtn').addEventListener('click', () =>
  openEmbedModal('设置', '/admin/settings?embed=1'));
$('#embedModal').addEventListener('click', ev => {
  if(ev.target.id === 'embedModal') closeEmbedModal();
});
function moreEmail(){
  // 邮箱只看当前账号, 弹窗内打开不跳转 (2026-12-18)
  openEmbedModal('邮箱 · ' + CURRENT.label,
    '/admin/email?worker=' +
    encodeURIComponent(CURRENT.worker_id) + '&embed=1');
}
function moreAbility(){
  if(typeof openAbility === 'function')
    openAbility(CURRENT.worker_id, CURRENT.label);
}
function moreSoul(){
  // owner 2026-12-16：私聊三点灵魂/文件同卡片弹窗，不跳转设置页。
  if(typeof openSoulFiles === 'function')
    openSoulFiles(CURRENT.worker_id, CURRENT.label);
}
document.addEventListener('click', ev => {
  const more = ev.target.closest('[data-more]');
  if(!more) return;
  $('#moreMenu').classList.remove('show');
  if(!CURRENT) return;
  const act = more.getAttribute('data-more');
  if(act === 'member') moreMemberDetail();
  else if(act === 'email') moreEmail();
  else if(act === 'ability') moreAbility();
  else if(act === 'soul') moreSoul();
  else if(act === 'works') openEmbedModal('作品墙', '/admin/works?embed=1');
  else if(act === 'memory') openEmbedModal('记忆联搜', '/admin/memory?embed=1');
  else if(act === 'export') exportMarkdown();
});
/* ---- 三点菜单：成员/邮箱/能力/灵魂/记忆/作品/导出 ---- */

function exportMarkdown(){
  if(!CURRENT) return;
  const lines = ['# 私聊记录 · ' + CURRENT.label, ''];
  (CURRENT.messages || []).forEach(m => {
    const who = m.kind === 'owner' ? '老板' : CURRENT.label;
    lines.push('## ' + who + ' · ' + fmtTime(m.at));
    lines.push('');
    lines.push(m.text || '');
    if(m.file) lines.push('');
    if(m.file) lines.push('附件：' + m.file);
    if(m.task_code) lines.push('');
    if(m.task_code) lines.push('任务：' + m.task_code);
    lines.push('');
  });
  const blob = new Blob([lines.join('\n')],
    {type:'text/markdown;charset=utf-8'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = '私聊-' + CURRENT.label + '.md';
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 2000);
  showResult(true, '已导出 Markdown');
}
/* ---- 面板：原生定时/文件/记忆（默认原生定时） ----
   手机锚点弹窗；PC 全屏三栏右侧常驻可收起（owner 2026-12-16
   21:22）：桌面把面板节点移为 .im 第三栏，收起后对话区变宽。 */
let DRAWER_TAB = 'scheduled';
/* 面板缓存（owner 2026-12-17）：五 tab 按成员缓存（新增成员
   自动同理，key 就是 worker_id），首次加载后落 localStorage，
   二次打开/切回成员/刷新页面都秒显缓存，后台静默刷新，
   数据变了才重绘；10 秒内刚刷过的不重复请求。 */
const PANEL_CACHE = {scheduled:{}, files:{}, memory:{}};
try{
  const saved = JSON.parse(localStorage.getItem(
    'musehub-panel-cache-v2') || '{}');
  Object.keys(PANEL_CACHE).forEach(k => {
    if(saved[k] && typeof saved[k] === 'object')
      PANEL_CACHE[k] = saved[k];
  });
}catch(e){}
let PANEL_SAVE_TIMER = null;
function savePanelCache(){
  clearTimeout(PANEL_SAVE_TIMER);
  PANEL_SAVE_TIMER = setTimeout(() => {
    try{
      localStorage.setItem('musehub-panel-cache-v2',
        JSON.stringify(PANEL_CACHE));
    }catch(e){
      try{ /* 配额满先丢文件缓存再存其余 tab */
        localStorage.setItem('musehub-panel-cache-v2',
          JSON.stringify({...PANEL_CACHE, files:{}}));
      }catch(e2){}
    }
  }, 250);
}
function panelCacheSet(tab, wid, val){
  PANEL_CACHE[tab][wid] = {...val, at: Date.now()};
  savePanelCache();
  return PANEL_CACHE[tab][wid];
}
function panelFresh(entry){
  return !!(entry && Date.now() - (entry.at || 0) < 10000);
}
/* 面板上下文令牌 (owner 2026-12-17 面板串会话): 每次切成员/
   tab 都换令牌; 异步请求、后台刷新、按钮动作回来时
   必须仍是同一令牌才准上屏/执行。定时/文件/记忆是
   成员级。新增成员同理, 全部只认 worker_id, 不写死任何人。 */
let PANEL_CTX = null, PANEL_CTX_SEQ = 0, PANEL_RENDER_KEY = '';
function panelRenderKey(tab, wid, sid){
  return tab + '|' + wid + '|';
}
const PANEL_INFLIGHT = {};
function panelFetch(key, fn, force){
  if(PANEL_INFLIGHT[key]){
    /* 强制刷新（如增删定时后）不能被在途的后台请求顶掉：
       等它结束再真打一次，拿到最新数据。 */
    if(force) return PANEL_INFLIGHT[key].catch(() => {})
      .then(() => panelFetch(key, fn));
    return PANEL_INFLIGHT[key];
  }
  const p = Promise.resolve().then(fn)
    .finally(() => { delete PANEL_INFLIGHT[key]; });
  PANEL_INFLIGHT[key] = p;
  return p;
}
function drawerStill(tab, wid, ctx){
  return !!(ctx && PANEL_CTX === ctx && ctx.tab === tab &&
    ctx.wid === wid && CURRENT && CURRENT.worker_id === wid &&
    DRAWER_TAB === tab &&
    $('#panelDrawer').classList.contains('show'));
}
function setDrawerHtml(html, ctx){
  if(ctx && !drawerStill(ctx.tab, ctx.wid, ctx)) return false;
  const body = $('#drawerBody');
  const st = body.scrollTop;
  body.innerHTML = html;
  body.dataset.panelKey = ctx
    ? panelRenderKey(ctx.tab, ctx.wid, ctx.sid) : '';
  body.scrollTop = st;
  return true;
}
function clearDrawerCounts(){
  ['scheduled','files','memory']
    .forEach(t => setDrawerCount(t, null));
}
function panelSig(v){
  try{ return JSON.stringify(v); }catch(e){ return ''; }
}
const DESK_MQ = window.matchMedia('(min-width:1024px)');
let DRAWER_HOME = null, DRAWER_AUTO = false;
function placeDrawer(){
  const d = $('#panelDrawer'), root = $('#imRoot');
  if(!d || !root) return;
  if(DESK_MQ.matches){
    if(d.parentElement !== root) root.appendChild(d);
  }else if(DRAWER_HOME && d.parentElement !== DRAWER_HOME){
    DRAWER_HOME.appendChild(d);
    root.classList.remove('panel-open');
  }
}
function openDrawer(){
  if(!CURRENT){ showResult(false, '先选一位技师。'); return; }
  placeDrawer();
  $('#drawerTitle').textContent =
    displayLabel(CURRENT) + ' · 面板';
  $('#panelDrawer').classList.add('show');
  if(DESK_MQ.matches){
    $('#imRoot').classList.add('panel-open');
    document.documentElement.style.overflow = '';
  }else{
    document.documentElement.style.overflow = 'hidden';
  }
  renderDrawer(true);
}
function closeDrawer(){
  PANEL_CTX = null; PANEL_RENDER_KEY = '';
  $('#panelDrawer').classList.remove('show');
  $('#imRoot').classList.remove('panel-open');
  document.documentElement.style.overflow = '';
}
function maybeAutoDrawer(){
  /* 桌面首次选人自动常驻右栏；用户手动收起后不再自动弹。
     右栏已开时换人同步刷新标题与内容。 */
  if(!DESK_MQ.matches || !CURRENT) return;
  if($('#panelDrawer').classList.contains('show')){
    $('#drawerTitle').textContent =
    displayLabel(CURRENT) + ' · 面板';
    renderDrawer();
    return;
  }
  if(DRAWER_AUTO) return;
  DRAWER_AUTO = true;
  openDrawer();
}
$('#panelBtn').addEventListener('click', () => {
  DRAWER_AUTO = true;
  if(DESK_MQ.matches &&
     $('#panelDrawer').classList.contains('show')) closeDrawer();
  else openDrawer();
});
$('#drawerClose').addEventListener('click', () => {
  DRAWER_AUTO = true; closeDrawer();
});
document.addEventListener('click', ev => {
  if(DESK_MQ.matches) return;  /* 桌面常驻栏点外部不收 */
  const d = $('#panelDrawer');
  if(d.classList.contains('show') &&
     !ev.target.closest('#panelDrawer,#panelBtn'))
    closeDrawer();
});
DRAWER_HOME = $('#panelDrawer').parentElement;
placeDrawer();
if(DESK_MQ.addEventListener)
  DESK_MQ.addEventListener('change', () => {
    placeDrawer();
    if(DESK_MQ.matches) maybeAutoDrawer();
    else closeDrawer();
  });
document.addEventListener('click', ev => {
  const t = ev.target.closest('[data-dtab]');
  if(t){
    const next = t.getAttribute('data-dtab');
    const same = DRAWER_TAB === next;
    DRAWER_TAB = next;
    document.querySelectorAll('.im-drawer-tab').forEach(x =>
      x.classList.toggle('active', x === t));
    renderDrawer(same);
    return;
  }
});
async function renderDrawer(force){
  if(!CURRENT) return;
  const body = $('#drawerBody');
  const wid = CURRENT.worker_id, sid = TARGET || '';
  const tab = DRAWER_TAB;
  const key = panelRenderKey(tab, wid, sid);
  /* 同成员同 tab 的轮询 applyDetail 不重绘面板:
     防文件搜索被冲掉, 只更新计数。 */
  if(!force && PANEL_CTX && PANEL_RENDER_KEY === key &&
     $('#panelDrawer').classList.contains('show')){
    PANEL_CTX.label = CURRENT.label;
    updateDrawerCounts();
    return;
  }
  const prevWid = PANEL_CTX && PANEL_CTX.wid;
  const ctx = {seq: ++PANEL_CTX_SEQ, tab, wid,
    sid: '', label: CURRENT.label};
  PANEL_CTX = ctx; PANEL_RENDER_KEY = key;
  if(prevWid && prevWid !== wid){
    SCHED_ARCHIVED_OPEN = false;
  }
  $('#drawerTitle').textContent =
    displayLabel(CURRENT) + ' · 面板';
  clearDrawerCounts();
  updateDrawerCounts();
  /* 记忆本身秒显；其余 tab 有本成员缓存直接显缓存，
     只有首次加载才显示加载中。切人先清旧计数/旧内容。 */
  const hasCache = tab === 'memory' ||
    (tab === 'files'
      ? !!panelFilesView(wid, panelFilesStateFor(wid))
      : !!PANEL_CACHE[tab][wid]);
  if(!hasCache){
    body.innerHTML = '<p class="sub">加载中…</p>';
    body.dataset.panelKey = key;
  }
  try{
    if(tab === 'scheduled') await renderDrawerScheduled(ctx);
    else if(tab === 'files') await renderDrawerFiles(ctx);
    else if(tab === 'memory') renderDrawerMemory(ctx);
  }catch(e){
    if(!hasCache && drawerStill(tab, wid, ctx))
      body.innerHTML = '<p class="sub">加载失败：' +
        esc(e.message) + '</p>';
  }
}
function setDrawerCount(tab, n){
  const el = document.querySelector('[data-dcount="' + tab + '"]');
  if(el) el.textContent = (n === null || n === undefined)
    ? '' : '(' + n + ')';
}
async function updateDrawerCounts(){
  if(!CURRENT) return;
  const wid = CURRENT.worker_id;
  clearDrawerCounts();
  const sc = PANEL_CACHE.scheduled[wid];
  if(sc) setDrawerCount('scheduled', scheduledCount(sc.d));
  const f = panelFilesLast(wid);
  if(f && f.counts) setDrawerCount('files', f.counts.all);
  /* 后台静默刷新并顺带暖各 tab 缓存，不挡面板显示；
     与 tab 自己的刷新共用 in-flight，不重复请求。 */
  fetchDrawerScheduled(wid).catch(() => {});
  fetchDrawerFilesView(wid, panelFilesStateFor(wid))
    .catch(() => {});
}
let SCHED_ARCHIVED_OPEN = false;
function nativeExpired(i){
  const next = i.next_run_at_utc ? Number(i.next_run_at_utc)*1000 : null;
  if(String(i.schedule_key||'').startsWith('runonce') &&
     (!next || next <= Date.now())) return true;
  return !!(next && next <= Date.now());
}
function nativeActive(items){
  return (items||[]).filter(i => i.enabled && !nativeExpired(i));
}
function describeScheduleKey(key){
  const v=String(key||'').trim(), low=v.toLowerCase();
  if(!v) return '—';
  if(low.startsWith('runonce')) return '一次';
  if(low.startsWith('daily@')) return '每天 ' + v.slice(6);
  if(low.startsWith('interval@')){
    const sec=Number(v.slice(9))||0;
    if(sec && sec%3600===0) return '每 '+(sec/3600)+' 小时';
    if(sec && sec%60===0) return '每 '+(sec/60)+' 分钟';
    return '每 '+sec+' 秒';
  }
  const parts=v.split(/\s+/);
  if(parts.length===5 && /^\d+$/.test(parts[0]) && /^\d+$/.test(parts[1])){
    const time=parts[1].padStart(2,'0')+':'+parts[0].padStart(2,'0');
    if(parts[2]==='*'&&parts[3]==='*'&&parts[4]==='*')
      return '每天 '+time;
    if(parts[2]==='*'&&parts[3]==='*'&&
       (parts[4]==='1-5'||parts[4].toUpperCase()==='MON-FRI'))
      return '工作日 '+time;
    if(parts[2]==='*'&&parts[3]==='*'&&/^[0-6]$/.test(parts[4]))
      return '每'+['周日','周一','周二','周三','周四','周五','周六'][Number(parts[4])]+' '+time;
  }
  return v;
}
function fmtNativeNext(i){
  if(!i.next_run_at_utc)
    return String(i.schedule_key||'').startsWith('runonce')
      ? '已到期' : '—';
  const ms=Number(i.next_run_at_utc)*1000;
  const diff=Math.round((ms-Date.now())/60000);
  const when=fmtTime(new Date(ms).toISOString());
  if(diff<=0) return '已到期 · '+when;
  if(diff<60) return diff+' 分钟后 · '+when;
  if(diff<1440) return Math.floor(diff/60)+' 小时后 · '+when;
  return '下次 '+when;
}
function scheduledCount(d){
  if(!d) return null;
  return nativeActive(((d.meta_native || {}).items) || []).length;
}
async function fetchDrawerScheduled(wid, refreshNative, force){
  const hit = PANEL_CACHE.scheduled[wid];
  if(hit && !force && !refreshNative && panelFresh(hit))
    return hit;
  return panelFetch(
    'scheduled:' + wid + (refreshNative ? ':refresh' : ''),
    async () => {
      const d = await api('/admin/api/scheduled?worker_id=' +
        encodeURIComponent(wid) +
        (refreshNative ? '&refresh=1' : ''),
        {timeout_ms:60000});
      const entry = panelCacheSet('scheduled', wid, {wid, d});
      if(CURRENT && CURRENT.worker_id === wid)
        setDrawerCount('scheduled', scheduledCount(d));
      return entry;
    }, force || refreshNative);
}
async function renderDrawerScheduled(ctx, refreshNative, force){
  if(!drawerStill('scheduled', ctx.wid, ctx)) return;
  const wid = ctx.wid;
  const entry = PANEL_CACHE.scheduled[wid];
  if(entry && (!entry.wid || entry.wid === wid) &&
     !force && !refreshNative){
    paintDrawerScheduled(entry.d, ctx);
    const before = panelSig(entry.d);
    fetchDrawerScheduled(wid).then(fresh => {
      if(drawerStill('scheduled', wid, ctx) &&
         panelSig(fresh.d) !== before)
        paintDrawerScheduled(fresh.d, ctx);
    }).catch(() => {});
    return;
  }
  const fresh = await fetchDrawerScheduled(
    wid, refreshNative, force || refreshNative);
  if(drawerStill('scheduled', wid, ctx))
    paintDrawerScheduled(fresh.d, ctx);
}
function paintDrawerScheduled(d, ctx){
  const wid = ctx.wid, label = ctx.label;
  const body = $('#drawerBody');
  const meta = d.meta_native || {};
  const native = meta.items || [];
  const activeNative = nativeActive(native);
  const archivedNative = native.filter(i =>
    !i.enabled || nativeExpired(i));
  setDrawerCount('scheduled', activeNative.length);
  const nativeCard = (i, archived) => {
    const status = !i.enabled ? '已暂停'
      : nativeExpired(i) ? '已过期'
      : String(i.schedule_key||'').startsWith('runonce')
        ? '待执行' : '定时中';
    return '<div class="im-drow"><div class="t">' + esc(i.title) +
      ' <span class="im-dchip">' + status + '</span></div>' +
      '<div class="s">@' + esc(label) + ' · ' +
      esc(describeScheduleKey(i.schedule_key)) + ' · ' +
      esc(fmtNativeNext(i)) + '</div>' +
      '<div class="im-sched-acts">' +
      (i.enabled && !archived
        ? '<button type="button" data-native-act="pause" data-job="' +
          esc(i.job_id) + '">暂停</button>' : '') +
      (!i.enabled
        ? '<button type="button" data-native-act="resume" data-job="' +
          esc(i.job_id) + '">恢复</button>' : '') +
      (!archived
        ? '<button type="button" data-native-act="run" data-job="' +
          esc(i.job_id) + '">立即执行</button>' : '') +
      '<button type="button" class="danger" data-native-act="delete" data-job="' +
      esc(i.job_id) + '">删除</button></div></div>';
  };
  setDrawerHtml(
    '<div class="im-dnote" style="display:flex;justify-content:space-between;align-items:center;gap:8px">' +
    '<b>Meta 原生定时 (' + activeNative.length + ')</b>' +
    '<button type="button" id="schedMetaSync">同步</button></div>' +
    (meta.error
      ? '<p class="sub">原生定时读取失败：' + esc(meta.error) + '</p>'
      : activeNative.length
        ? activeNative.map(i => nativeCard(i, false)).join('')
        : '<p class="sub">暂无 Meta 原生定时。</p>') +
    (archivedNative.length
      ? '<div class="im-dnote"><button type="button" id="schedArchivedToggle">' +
        (SCHED_ARCHIVED_OPEN ? '▾' : '▸') + ' 已暂停/已过期 (' +
        archivedNative.length + ')</button></div>' +
        (SCHED_ARCHIVED_OPEN
          ? archivedNative.map(i => nativeCard(i, true)).join('') : '')
      : ''), ctx);
  if(!drawerStill('scheduled', wid, ctx)) return;
  if(meta.refreshing && !window._schedPoll){
    window._schedPoll = setTimeout(() => {
      window._schedPoll = null;
      if(drawerStill('scheduled', wid, ctx))
        renderDrawerScheduled(ctx, false, true);
    }, 3000);
  }
  const archBtn = $('#schedArchivedToggle');
  if(archBtn) archBtn.addEventListener('click', () => {
    SCHED_ARCHIVED_OPEN = !SCHED_ARCHIVED_OPEN;
    paintDrawerScheduled(d, ctx);
  });
  $('#schedMetaSync').addEventListener('click', async ev => {
    ev.currentTarget.disabled = true;
    ev.currentTarget.textContent = '同步中…';
    try{ await renderDrawerScheduled(ctx, true); }
    catch(e){ showResult(false, '同步失败：' + e.message); }
  });
  body.querySelectorAll('[data-native-act]').forEach(b =>
    b.addEventListener('click', async () => {
      if(!drawerStill('scheduled', wid, ctx)){ renderDrawer(); return; }
      const act = b.getAttribute('data-native-act');
      const names = {pause:'暂停', resume:'恢复',
                     run:'立即执行', delete:'删除'};
      if((act === 'delete' || act === 'run') &&
         !confirm(names[act] + '这条 Meta 原生定时？')) return;
      b.disabled = true; b.textContent = names[act] + '中…';
      try{
        await api('/admin/api/scheduled/native/' +
          encodeURIComponent(wid) + '/' +
          encodeURIComponent(b.getAttribute('data-job')) + '/' + act,
          {method:'POST', body:'{}', timeout_ms:60000});
        showResult(true, 'Meta 原生定时已' + names[act]);
        renderDrawerScheduled(ctx, true);
      }catch(e){
        showResult(false, names[act] + '失败：' + e.message);
        renderDrawerScheduled(ctx, false, true);
      }
    }));
}

let DRAWER_FILE_FILTER = 'all', DRAWER_FILE_SOURCE = 'all';
let DRAWER_FILE_PAGE = 1, DRAWER_FILE_ITEMS = [];
let DRAWER_FILE_TOTAL = 0, DRAWER_FILE_COUNTS = null;
let DRAWER_FILE_Q = '', DRAWER_FILE_MORE = false;
let DRAWER_FILE_WID = null;
function panelFileKey(st){
  return [st.filter, st.source, st.q].join('|');
}
function panelFilesLast(wid){
  const box = PANEL_CACHE.files[wid];
  if(!box || !box.views) return null;
  return box.views[box.last] || null;
}
function panelFilesStateFor(wid){
  const last = panelFilesLast(wid);
  if(last) return {filter: last.filter, source: last.source,
    q: last.q};
  return {filter: 'all', source: 'all', q: ''};
}
function panelFilesView(wid, st){
  const box = PANEL_CACHE.files[wid];
  return (box && box.views)
    ? (box.views[panelFileKey(st)] || null) : null;
}
function panelFilesStore(wid, entry){
  let box = PANEL_CACHE.files[wid];
  if(!box || !box.views) box = {views: {}, last: ''};
  const key = panelFileKey(entry);
  box.views[key] = {...entry, at: Date.now()};
  box.last = key;
  Object.keys(box.views)
    .sort((a, b) => (box.views[b].at || 0) -
      (box.views[a].at || 0))
    .slice(4).forEach(k => delete box.views[k]);
  PANEL_CACHE.files[wid] = box;
  savePanelCache();
  return box.views[key];
}
async function fetchDrawerFilesView(wid, st, force, page,
                                    appendEntry){
  const hit = panelFilesView(wid, st);
  /* 已加载多页时不后台刷回第一页，保住用户已展开的列表 */
  if(hit && !force &&
     (panelFresh(hit) || (hit.page || 1) > 1)) return hit;
  return panelFetch(
    'files:' + wid + ':' + panelFileKey(st) + ':' + (page || 1),
    async () => {
      const params = new URLSearchParams({
        worker_id: wid, page: page || 1, page_size: 30,
        kind: st.filter === 'all' ? '' : st.filter,
        source: st.source === 'all' ? '' : st.source,
        q: st.q});
      /* 后端缓存秒显+后台刷新, 不再同步等全量聚合 */
      const d = await api('/admin/api/panel-files?' + params,
        {timeout_ms:20000});
      const entry = panelFilesStore(wid, {
        wid, filter: st.filter, source: st.source, q: st.q,
        page: page || 1,
        items: appendEntry
          ? (appendEntry.items || []).concat(d.items || [])
          : (d.items || []),
        total: d.total || 0, counts: d.counts || {},
        more: !!d.has_more, refreshing: !!d.refreshing,
        ws_error: d.workspace_error || null});
      if(CURRENT && CURRENT.worker_id === wid && entry.counts)
        setDrawerCount('files', entry.counts.all);
      return entry;
    }, force);
}
let DRAWER_FILE_POLL = 0;
function pollDrawerFiles(ctx, st, entry, tries){
  /* 工作区后台刷新中: 3 秒轮询到齐, 不让用户对着 504/空等 */
  if(!entry || !entry.refreshing || (entry.page || 1) > 1)
    return;
  const token = ++DRAWER_FILE_POLL;
  const step = n => {
    if(n > 40 || token !== DRAWER_FILE_POLL) return;
    setTimeout(async () => {
      if(token !== DRAWER_FILE_POLL ||
         !drawerStill('files', ctx.wid, ctx)) return;
      if(panelFileKey({filter: DRAWER_FILE_FILTER,
           source: DRAWER_FILE_SOURCE, q: DRAWER_FILE_Q}) !==
           panelFileKey(st)) return;
      try{
        const fresh = await fetchDrawerFilesView(
          ctx.wid, st, true, 1);
        if(token !== DRAWER_FILE_POLL ||
           !drawerStill('files', ctx.wid, ctx)) return;
        if(!fileSearchDirty()) paintDrawerFiles(fresh, ctx);
        if(fresh.refreshing) step(n + 1);
      }catch(e){ step(n + 1); }
    }, 3000);
  };
  step(tries || 0);
}
function fileSearchDirty(){
  const q = $('#drawerFileQ');
  return !!(q && (document.activeElement === q ||
    q.value.trim() !== DRAWER_FILE_Q));
}
async function renderDrawerFiles(ctx, append){
  if(!drawerStill('files', ctx.wid, ctx)) return;
  const wid = ctx.wid;
  if(DRAWER_FILE_WID !== wid){
    DRAWER_FILE_WID = wid;
    const st0 = panelFilesStateFor(wid);
    DRAWER_FILE_FILTER = st0.filter;
    DRAWER_FILE_SOURCE = st0.source;
    DRAWER_FILE_Q = st0.q;
  }
  const st = {filter: DRAWER_FILE_FILTER,
    source: DRAWER_FILE_SOURCE, q: DRAWER_FILE_Q};
  if(append){
    const cur = panelFilesView(wid, st);
    const fresh = await fetchDrawerFilesView(
      wid, st, true, (cur ? (cur.page || 1) + 1
        : DRAWER_FILE_PAGE), cur);
    if(drawerStill('files', wid, ctx))
      paintDrawerFiles(fresh, ctx);
    return;
  }
  const entry = panelFilesView(wid, st);
  if(entry && (!entry.wid || entry.wid === wid)){
    paintDrawerFiles(entry, ctx);
    const sig = e => panelSig([e.items, e.total, e.counts,
      e.more, e.ws_error, e.refreshing]);
    const before = sig(entry);
    fetchDrawerFilesView(wid, st, !!entry.refreshing).then(fresh => {
      if(drawerStill('files', wid, ctx) &&
         panelFileKey({filter: DRAWER_FILE_FILTER,
           source: DRAWER_FILE_SOURCE, q: DRAWER_FILE_Q}) ===
           panelFileKey(st) &&
         sig(fresh) !== before && !fileSearchDirty())
        paintDrawerFiles(fresh, ctx);
      if(drawerStill('files', wid, ctx))
        pollDrawerFiles(ctx, st, fresh);
    }).catch(() => {});
    return;
  }
  if(drawerStill('files', wid, ctx))
    $('#drawerBody').innerHTML =
      '<p class="sub">读取主旁聊附件与工作区文件…</p>';
  const fresh = await fetchDrawerFilesView(wid, st, false, 1);
  if(drawerStill('files', wid, ctx)){
    paintDrawerFiles(fresh, ctx);
    pollDrawerFiles(ctx, st, fresh);
  }
}
const PANEL_THUMB_CACHE = {};
async function panelThumbUrl(x, wid, thumbUrl){
  if(!thumbUrl) return null;
  const key = wid + '|' + (x.path || x.name);
  if(PANEL_THUMB_CACHE[key] !== undefined)
    return PANEL_THUMB_CACHE[key];
  try{
    if(window.caches){
      const cache = await caches.open('musehub-panel-thumb-v1');
      const hit = await cache.match('/panel-thumb/' +
        encodeURIComponent(key));
      if(hit){
        const url = URL.createObjectURL(await hit.blob());
        PANEL_THUMB_CACHE[key] = url;
        return url;
      }
      const res = await fetch(thumbUrl);
      if(!res.ok) throw new Error('HTTP ' + res.status);
      await cache.put('/panel-thumb/' + encodeURIComponent(key),
        res.clone());
      const url = URL.createObjectURL(await res.blob());
      PANEL_THUMB_CACHE[key] = url;
      return url;
    }
  }catch(e){}
  PANEL_THUMB_CACHE[key] = thumbUrl;
  return thumbUrl;
}
function paintDrawerFiles(entry, ctx){
  if(entry.wid && entry.wid !== ctx.wid) return;
  const wid = ctx.wid, label = ctx.label;
  const items = entry.items || [];
  const body = $('#drawerBody');
  DRAWER_FILE_PAGE = entry.page || 1;
  DRAWER_FILE_ITEMS = items;
  DRAWER_FILE_TOTAL = entry.total || 0;
  DRAWER_FILE_COUNTS = entry.counts || {};
  DRAWER_FILE_MORE = !!entry.more;
  DRAWER_FILE_WID = wid;
  setDrawerCount('files', DRAWER_FILE_COUNTS.all);
  const counts = DRAWER_FILE_COUNTS;
  const d = {workspace_error: entry.ws_error};
  const chip = (group, key, label, n) =>
    '<button type="button" class="im-dchip' +
    ((group === 'kind' ? DRAWER_FILE_FILTER
      : DRAWER_FILE_SOURCE) === key ? ' active' : '') +
    '" data-file-' + group + '="' + key + '">' + label +
    (n === undefined ? '' : ' (' + n + ')') + '</button>';
  setDrawerHtml(
    '<div class="im-dsearch"><input type="search" id="drawerFileQ" ' +
    'placeholder="搜文件名/路径" value="' + esc(DRAWER_FILE_Q) +
    '" autocomplete="off">' +
    '<button type="button" id="drawerFileSearch">搜索</button></div>' +
    '<div class="im-dchips">' +
    chip('source','all','全部来源',counts.all) +
    chip('source','conversation','对话',counts.conversation) +
    chip('source','workspace','工作区',counts.workspace) +
    '</div><div class="im-dchips">' +
    chip('kind','all','全部',counts.all) +
    chip('kind','image','图片',counts.image) +
    (counts.media ? chip('kind','media','音视频',counts.media) : '') +
    chip('kind','file','文件',counts.file) + '</div>' +
    '<p class="sub">共 ' + DRAWER_FILE_TOTAL + ' 条 · 已显示 ' +
    DRAWER_FILE_ITEMS.length + ' 条（主旁聊附件 + 工作区真实文件）</p>' +
    (entry.refreshing
      ? '<p class="sub">工作区文件后台刷新中，先显示已有结果…</p>'
      : '') +
    (d.workspace_error
      ? '<p class="sub">工作区读取失败：' +
        esc(d.workspace_error) + '</p>' : '') +
    (DRAWER_FILE_ITEMS.length ? DRAWER_FILE_ITEMS.map((x, n) =>
      '<div class="im-drow" data-drawer-file="' + n + '">' +
      '<div class="drawer-file-media"></div>' +
      '<div class="t">' + esc(x.name) + '</div>' +
      '<div class="s">' + esc(x.source_label || '') +
      (x.sender ? ' · ' + esc(x.sender) : '') + ' · ' +
      esc(fmtTime(x.at)) +
      (x.size ? ' · ' + esc(fmtFileSize(x.size)) : '') + '</div>' +
      (x.path ? '<div class="s">' + esc(x.path) + '</div>' : '') +
      '<div class="im-sched-acts">' +
      (x.source === 'conversation'
        ? '<button type="button" data-file-jump="' + n +
          '">定位消息</button>' : '') +
      '<button type="button" data-file-download="' + n +
      '">下载</button></div></div>').join('')
    : '<p class="sub">没有符合的文件。</p>') +
    (DRAWER_FILE_MORE
      ? '<button type="button" class="im-sched-create" ' +
        'id="drawerFileMore" style="width:100%">加载更多</button>'
      : ''), ctx);
  if(!drawerStill('files', wid, ctx)) return;
  const search = () => {
    DRAWER_FILE_Q = $('#drawerFileQ').value.trim();
    renderDrawerFiles(ctx);
  };
  $('#drawerFileSearch').addEventListener('click', search);
  $('#drawerFileQ').addEventListener('keydown', ev => {
    if(ev.key === 'Enter') search();
  });
  body.querySelectorAll('[data-file-kind]').forEach(b =>
    b.addEventListener('click', () => {
      DRAWER_FILE_FILTER = b.getAttribute('data-file-kind');
      renderDrawerFiles(ctx);
    }));
  body.querySelectorAll('[data-file-source]').forEach(b =>
    b.addEventListener('click', () => {
      DRAWER_FILE_SOURCE = b.getAttribute('data-file-source');
      renderDrawerFiles(ctx);
    }));
  const more = $('#drawerFileMore');
  if(more) more.addEventListener('click', async () => {
    more.disabled = true; more.textContent = '加载中…';
    DRAWER_FILE_PAGE += 1;
    try{ await renderDrawerFiles(ctx, true); }
    catch(e){ showResult(false, e.message); }
  });
  body.querySelectorAll('[data-file-jump]').forEach(b =>
    b.addEventListener('click', async () => {
      if(!drawerStill('files', wid, ctx)){ renderDrawer(); return; }
      const x = items[Number(b.getAttribute('data-file-jump'))];
      if(!x || String(x.worker_id) !== String(wid)) return;
      const sid = x.session_id || '';
      if(CURRENT.worker_id !== wid || TARGET !== sid)
        await loadDetail(x.worker_id, sid);
      if(!DESK_MQ.matches) closeDrawer();
      const row = [...document.querySelectorAll('#msgList .im-row')]
        .find(r => r.dataset.mid === ('seq:' + x.seq));
      if(row){
        CHAT_STICK = false;
        row.scrollIntoView({block:'center', behavior:'smooth'});
        row.style.outline = '2px solid var(--accent,#7c5cff)';
        setTimeout(() => { row.style.outline = ''; }, 1800);
      }else showResult(false,
        '该消息不在已加载记录里，上翻加载后再定位。');
    }));
  const resolveUrl = async x => {
    if(x.stream_url)
      return {url:x.stream_url, download:x.download_url,
              thumb:x.thumb_url, size:x.size};
    const lookup = x.path || x.name;
    if(['image','video','audio'].includes(x.kind)){
      // 票据流式, 不整包下载 blob (2026-12-21)
      try{
        const stream = await chatStreamUrl(lookup, wid);
        const thumb = ['image','video'].includes(x.kind)
          ? await directFileUrl(lookup, wid, true) : null;
        return {url: stream, thumb: thumb && thumb.url,
                size: x.size};
      }catch(e){ /* 落回作品墙 */ }
    }else{
      const direct = await directFileUrl(lookup, wid);
      if(direct) return direct;
    }
    try{
      const dd = await api('/admin/api/works?q=' +
        encodeURIComponent(lookup) + '&page_size=50');
      const items = (dd && dd.items) || [];
      const exact = items.filter(w =>
        w.filename === lookup || w.name === lookup ||
        String(w.rel_path || '').split('/').pop() ===
          String(lookup).split('/').pop());
      const w = exact.find(w =>
        w.worker_label === label ||
        String(w.worker_id) === String(wid));
      if(w && (w.stream_url || w.download_url))
        return {url:w.stream_url || w.download_url,
                download:w.download_url, thumb:w.thumb_url,
                size:w.size};
    }catch(e){}
    return null;
  };
  body.querySelectorAll('[data-file-download]').forEach(b =>
    b.addEventListener('click', async () => {
      if(!drawerStill('files', wid, ctx)){ renderDrawer(); return; }
      const x = items[
        Number(b.getAttribute('data-file-download'))];
      if(!x || String(x.worker_id) !== String(wid)) return;
      b.disabled = true; b.textContent = '读取中…';
      const got = await resolveUrl(x);
      b.disabled = false; b.textContent = '下载';
      if(!got){ showResult(false, '文件读取失败，稍后重试。'); return; }
      const a = document.createElement('a');
      a.href = got.download || got.url; a.download = x.name;
      document.body.appendChild(a); a.click(); a.remove();
    }));
  const mediaQueue = items.map((x, n) => [x, n]).filter(
    ([x]) => ['image','video','audio'].includes(x.kind));
  const mediaWorker = async () => { while(mediaQueue.length){
    const [x, n] = mediaQueue.shift();
    const got = await resolveUrl(x);
    const host = body.querySelector(
      '[data-drawer-file="' + n + '"] .drawer-file-media');
    if(!got || !host || !host.isConnected ||
       !drawerStill('files', wid, ctx)) continue;
    const thumb = got.thumb
      ? await panelThumbUrl(x, wid, got.thumb) : null;
    if(!host.isConnected || !drawerStill('files', wid, ctx))
      continue;
    const src = x.kind === 'image' && thumb ? thumb : got.url;
    host.innerHTML = x.kind === 'image'
      ? '<img src="' + esc(src) + '" alt="' + esc(x.name) +
        '" loading="lazy" data-lightbox="' + esc(got.url) +
        '" data-lb-kind="image" data-lb-name="' + esc(x.name) +
        '" style="width:100%;max-height:160px;object-fit:cover;border-radius:10px;cursor:zoom-in">'
      : x.kind === 'video'
        ? '<video src="' + esc(got.url) + '"' +
          (thumb ? ' poster="' + esc(thumb) + '"' : '') +
          ' controls preload="none" playsinline ' +
          'style="width:100%;max-height:160px;border-radius:10px"></video>'
        : '<audio src="' + esc(got.url) +
          '" controls preload="metadata" style="width:100%"></audio>';
  } };
  Promise.all([mediaWorker(), mediaWorker(), mediaWorker(),
               mediaWorker()]).catch(() => {});
}

function renderDrawerMemory(ctx){
  if(!drawerStill('memory', ctx.wid, ctx)) return;
  const wid = ctx.wid;
  const rawEntry = PANEL_CACHE.memory[wid];
  const entry = rawEntry && (!rawEntry.wid || rawEntry.wid === wid)
    ? rawEntry : null;
  const q0 = entry ? (entry.q || '') : '';
  setDrawerHtml(
    '<div class="im-dsearch">' +
    '<input type="search" id="drawerMemQ" ' +
    'placeholder="搜该技师相关记忆" autocomplete="off" value="' +
    esc(q0) + '">' +
    '<button type="button" id="drawerMemBtn">搜索</button></div>' +
    '<div id="drawerMemOut">' +
    (entry && entry.html ? entry.html
      : '<p class="sub">输入关键词联搜领队记忆、账本与该技师记忆。</p>') +
    '</div>', ctx);
  if(!drawerStill('memory', wid, ctx)) return;
  const run = async (bg, q) => {
    const out = $('#drawerMemOut');
    if(!bg) out.innerHTML = '<p class="sub">搜索中…</p>';
    try{
      const d = await api('/admin/api/memory/search?q=' +
        encodeURIComponent(q) + '&workers=' +
        encodeURIComponent(wid) + '&limit=10');
      const groups = (d.groups || []).filter(g =>
        (g.results || []).length);
      const html = groups.length ? groups.map(g =>
        '<p class="sub"><b>' + esc(g.label || g.source) +
        '</b></p>' + g.results.map(r =>
          '<div class="im-drow"><div class="t">' +
          esc(r.title || r.ref || '条目') + '</div>' +
          '<div class="s">' +
          esc(r.snippet || r.body || '') + '</div></div>'
        ).join('')).join('')
        : '<p class="sub">没有命中。</p>';
      panelCacheSet('memory', wid, {wid, q, html});
      /* 后台刷新只在用户没改搜索词时更新结果区 */
      const input = $('#drawerMemQ');
      if(drawerStill('memory', wid, ctx) && input &&
         input.value.trim() === q)
        $('#drawerMemOut').innerHTML = html;
    }catch(e){
      if(!bg && drawerStill('memory', wid, ctx))
        $('#drawerMemOut').innerHTML =
          '<p class="sub">搜索失败：' + esc(e.message) + '</p>';
    }
  };
  $('#drawerMemBtn').addEventListener('click', () =>
    run(false, $('#drawerMemQ').value.trim()));
  $('#drawerMemQ').addEventListener('keydown', ev => {
    if(ev.key === 'Enter')
      run(false, $('#drawerMemQ').value.trim());
  });
  if(q0 && entry && !panelFresh(entry)) run(true, q0);
}
/* ---- 点头像快速换私聊对象（owner 2026-12-16） ---- */
function renderSwitch(){
  setHtmlPreservingAvatarVideos($('#switchMenu'), WORKERS.map(w => {
    const m = workerMeta(w);
    const sub = m.status || w.status || '';
    return '<button type="button" class="im-worker' +
      (w.is_leader ? ' leader' : '') +
      (ACTIVE && ACTIVE.kind === 'w' && ACTIVE.wid === w.worker_id && !document.getElementById('imRoot').classList.contains('show-group') ? ' active' : '') +
      '" data-switch="' + esc(w.worker_id) + '">' +
      '<span style="position:relative;flex:0 0 auto;display:inline-flex">' +
      listAvatarHtml(w, 44) +
      '<span class="im-dot ' + (STATUS_DOT[m.status] || '') +
      '"></span></span>' +
      '<span class="im-wmain"><span class="im-wrow">' +
      '<span class="im-wname">' + esc(displayLabel(w)) + '</span>' +
      (w.is_leader ? '<span class="im-leader-tag">领队</span>' : '') +
      (w.unread_total ? '<span class="im-badge">' +
        esc(w.unread_total) + '</span>' : '') + '</span>' +
      (sub ? '<span class="im-wsub">' + esc(sub) + '</span>' : '') +
      quotaBarHtml(w.worker_id) + '</span></button>';
  }).join('') || '<p class="sub" style="padding:10px">名单加载中…</p>');
}
function toggleSwitch(){
  const m = $('#switchMenu');
  const show = !m.classList.contains('show');
  document.querySelectorAll('.im-menu').forEach(x =>
    x.classList.remove('show'));
  if(show) renderSwitch();
  m.classList.toggle('show', show);
}
$('#headIdentity').addEventListener('click', ev => {
  if(ev.target.closest('[data-quota-sync]')) return;
  toggleSwitch();
});
document.addEventListener('click', async ev => {
  const sw = ev.target.closest('[data-switch]');
  if(sw){
    $('#switchMenu').classList.remove('show');
    const wid = sw.getAttribute('data-switch');
    TARGET = unreadTargetSid(wid);
    try{
      await loadDetail(wid, TARGET);
      $('#imRoot').classList.add('show-chat');
      fitViewport();
    }catch(e){ showResult(false, e.message); }
    return;
  }
  if(!ev.target.closest('#switchMenu,#headIdentity'))
    $('#switchMenu').classList.remove('show');
});

/* ---- 听写（owner 2026-12-16 真机没作用修复） ----
   Edge Android 暴露 webkitSpeechRecognition 但背后无语音服务：
   不报错、不出结果。策略：Edge/无 SR 直接走录音上传后台
   whisper 转写；其余浏览器先 SR（中间结果实时填入、错误
   明说），8 秒无任何结果自动降级录音通道。 */
let RECOG = null, RECORDER = null, REC_STREAM = null;
let RECOG_FALLBACK = false;
const IS_EDGE = /EdgA?\//.test(navigator.userAgent);
function micState(state){
  const b = $('#micBtn');
  b.classList.toggle('rec', state === 'rec');
  b.classList.toggle('busy', state === 'busy');
  b.setAttribute('aria-label', state === 'rec' ? '听写中，再点结束'
    : state === 'busy' ? '转写中' : '听写');
  const card = $('#composerCard');
  if(card) card.classList.toggle('dictating',
    state === 'rec' || state === 'busy');
}
function fillDictation(txt){
  if(!txt) return;
  const t = $('#composer');
  t.value = (t.value ? t.value.replace(/\s+$/, '') : '') + txt;
  autoGrow(); updateComposer();
}
const SR_ERR = {
  'not-allowed': '麦克风权限被拒，请在浏览器站点设置里允许麦克风',
  'service-not-allowed': '浏览器不允许语音服务，改用录音转写',
  'no-speech': '没听清，请再说一次',
  'network': '语音服务网络不通，改用录音转写',
  'audio-capture': '找不到麦克风设备',
  'language-not-supported': '浏览器不支持中文听写，改用录音转写',
  'aborted': '听写已取消',
};
function startRecorder(){
  if(RECORDER){ RECORDER.stop(); return; }
  if(!navigator.mediaDevices || !window.MediaRecorder){
    showResult(false, '当前浏览器不支持录音听写，请换 Chrome/Edge。');
    return;
  }
  showResult(true, '正在请求麦克风权限…');
  navigator.mediaDevices.getUserMedia({audio: true})
    .then(stream => {
      REC_STREAM = stream;
      const mime = ['audio/webm;codecs=opus', 'audio/webm',
        'audio/mp4', 'audio/ogg'].find(m =>
        MediaRecorder.isTypeSupported(m)) || '';
      RECORDER = new MediaRecorder(stream,
        mime ? {mimeType: mime} : undefined);
      const chunks = [];
      RECORDER.ondataavailable = ev => {
        if(ev.data && ev.data.size) chunks.push(ev.data);
      };
      RECORDER.onstop = async () => {
        const type = RECORDER.mimeType || 'audio/webm';
        RECORDER = null;
        REC_STREAM.getTracks().forEach(t => t.stop());
        REC_STREAM = null;
        const blob = new Blob(chunks, {type: type});
        if(blob.size < 800){
          micState(''); showResult(false, '录音太短，没听清。');
          return;
        }
        micState('busy');
        showResult(true, '录音完成，正在转写…');
        try{
          const ext = type.includes('mp4') ? 'm4a'
            : type.includes('ogg') ? 'ogg' : 'webm';
          const fd = new FormData();
          fd.append('file', blob, 'voice.' + ext);
          const res = await fetch('/admin/api/chats/transcribe',
            {method: 'POST',
             headers: {'Authorization': 'Bearer ' + SESSION},
             body: fd});
          let data = {}; try{ data = await res.json(); }catch(e){}
          if(res.status === 401){
            localStorage.removeItem('musehub-admin-session');
            location.replace('/?login=1'); return;
          }
          if(!res.ok || !data.ok)
            throw new Error(data.detail || ('HTTP ' + res.status));
          if(data.text){
            fillDictation(data.text);
            showResult(true, '听写完成');
          }else showResult(false, '没识别出内容，请再说一次。');
        }catch(e){
          showResult(false, '转写失败：' + e.message);
        }
        micState('');
      };
      RECORDER.start();
      micState('rec');
      showResult(true, '正在录音，再点麦克风结束并转写');
    })
    .catch(e => {
      micState('');
      showResult(false, e && e.name === 'NotAllowedError'
        ? '麦克风权限被拒，请在浏览器站点设置里允许麦克风'
        : '麦克风启动失败：' + (e.message || e.name || e));
    });
}
function startSR(SR){
  RECOG_FALLBACK = false;
  RECOG = new SR();
  RECOG.lang = 'zh-CN';
  RECOG.interimResults = true;
  RECOG.continuous = false;
  let got = false, base = $('#composer').value;
  const watchdog = setTimeout(() => {
    if(!got && RECOG){
      RECOG_FALLBACK = true;
      try{ RECOG.abort(); }catch(e){}
      showResult(true, '浏览器听写无响应，改用录音转写');
      setTimeout(() => {
        if(RECOG_FALLBACK){ RECOG_FALLBACK = false; RECOG = null;
          micState(''); startRecorder(); }
      }, 600);
    }
  }, 8000);
  RECOG.onstart = () => {
    micState('rec');
    showResult(true, '正在聆听，再点麦克风结束');
  };
  RECOG.onresult = ev => {
    got = true;
    let interim = '', final = '';
    for(const r of ev.results){
      if(r.isFinal) final += r[0].transcript;
      else interim += r[0].transcript;
    }
    const t = $('#composer');
    t.value = base + final + interim;
    if(final) base = t.value;
    autoGrow(); updateComposer();
  };
  RECOG.onerror = ev => {
    clearTimeout(watchdog);
    const code = ev.error || '';
    if(['service-not-allowed','network','language-not-supported',
        'audio-capture'].includes(code)){
      RECOG_FALLBACK = true;
      showResult(true, '浏览器听写不可用，改用录音转写');
      return;
    }
    showResult(false, '听写失败：' +
      (SR_ERR[code] || code || '未知错误'));
  };
  RECOG.onend = () => {
    clearTimeout(watchdog);
    RECOG = null; micState('');
    if(RECOG_FALLBACK){ RECOG_FALLBACK = false; startRecorder(); }
  };
  try{ RECOG.start(); }catch(e){
    clearTimeout(watchdog);
    RECOG = null; micState('');
    showResult(false, '听写启动失败：' + e.message);
  }
}
$('#micBtn').addEventListener('click', () => {
  if(RECOG){ RECOG.stop(); return; }
  if(RECORDER){ RECORDER.stop(); return; }
  const SR = window.SpeechRecognition ||
    window.webkitSpeechRecognition;
  // Edge 有壳无服务，直接录音转写，不让用户干等无反应
  if(!SR || IS_EDGE) startRecorder();
  else startSR(SR);
});


/* ---- 转发 / 多选 / 表情 / 语音条 / 文件手势 ---- */
function rowPayload(row){
  const text = row ? (row.getAttribute('data-btext') || '') : '';
  let files = [];
  try{ files = JSON.parse(row.getAttribute('data-bfiles') || '[]'); }
  catch(e){}
  return {text: text, files: files,
    source_worker_id: CURRENT ? CURRENT.worker_id : ''};
}
function forwardSideChats(w){
  // 当前成员以详情旁聊为准 (更新), 其余用摘要旁聊;
  // 已归档不给选 (owner 2026-12-18 转发选指定旁聊)。
  const src = (CURRENT &&
    String(CURRENT.worker_id) === String(w.worker_id) &&
    Array.isArray(CURRENT.side_chats))
    ? CURRENT.side_chats : (w.side_chats || []);
  return src.filter(s => s && s.session_id && !s.archived);
}
function forwardSessionTag(title){
  const t = String(title || '');
  if(t.startsWith('群聊：')) return '群聊专用';
  if(t.startsWith('项目：')) return '项目旁聊';
  return '旁聊';
}
function renderForwardMembers(){
  FORWARD_TARGET = '';
  $('#forwardModal').classList.remove('step-session');
  $('#forwardTitle').textContent = '转发给';
  $('#forwardSub').textContent =
    '先选成员，再选主会话或旁聊（默认主会话）';
  $('#forwardList').innerHTML = WORKERS.map(w => {
    const n = forwardSideChats(w).length;
    return '<button type="button" data-forward-member="' +
      esc(w.worker_id) + '">' + listAvatarHtml(w, 36) +
      '<span class="fw-main"><span class="fw-name">' +
      esc(displayLabel(w)) + (w.is_leader ? ' · 领队' : '') +
      '' + '</span>' +
      '<span class="fw-sub">主会话' +
      (n ? ' · ' + n + ' 个旁聊可选' : '') + '</span></span>' +
      '<span class="fw-chev">›</span></button>';
  }).join('');
}
function renderForwardSessions(w){
  FORWARD_TARGET = String(w.worker_id);
  $('#forwardModal').classList.add('step-session');
  $('#forwardTitle').textContent =
    '转发给 ' + displayLabel(w);
  $('#forwardSub').textContent =
    '选择会话，默认主会话；文件直传到该成员工作区';
  const sides = forwardSideChats(w);
  let html = '<button type="button" data-forward-to="' +
    esc(w.worker_id) + '" data-forward-session="" ' +
    'data-forward-session-label="主会话">' +
    '<span class="fw-main"><span class="fw-name">主会话</span>' +
    '<span class="fw-sub">直接转发到主会话</span></span>' +
    '<span class="fw-tag">默认</span></button>';
  html += sides.map(s => {
    const title = s.title || s.official_title || s.session_id;
    const sub = [forwardSessionTag(title),
      s.unread ? ('未读 ' + s.unread) : '',
      s.last_at ? fmtTime(s.last_at) : '']
      .filter(Boolean).join(' · ');
    return '<button type="button" data-forward-to="' +
      esc(w.worker_id) + '" data-forward-session="' +
      esc(s.session_id) + '" data-forward-session-label="' +
      esc('旁聊：' + title) + '">' +
      '<span class="fw-main"><span class="fw-name">旁聊：' +
      esc(title) + '</span><span class="fw-sub">' + esc(sub) +
      '</span></span><span class="fw-tag">' +
      esc(forwardSessionTag(title)) + '</span></button>';
  }).join('');
  if(!sides.length){
    const st = w.side_chats_status || '';
    const note = (st === 'loading' || st === 'stale')
      ? '旁聊列表加载中，稍后重开转发可再选；现在可转发主会话。'
      : (st && st !== 'ok' && st !== 'disabled')
        ? '旁聊列表暂时取不到，可先转发主会话。'
        : '该成员暂无旁聊，可转发主会话。';
    html += '<div class="fw-note">' + esc(note) + '</div>';
  }
  $('#forwardList').innerHTML = html;
}
async function refreshForwardSessions(wid){
  // 摘要旁聊可能滞后 (新建项目旁聊): 进选会话步后台拉
  // 一次详情缓存补齐, 不阻塞选主会话, 失败不打扰。
  try{
    const d = await api('/admin/api/chats/' +
      encodeURIComponent(wid));
    const conv = (d && d.conversation) || {};
    const w = WORKERS.find(x =>
      String(x.worker_id) === String(wid));
    if(!w || !Array.isArray(conv.side_chats)) return;
    w.side_chats = conv.side_chats;
    w.side_chats_status = conv.side_chats_status || 'ok';
    if(FORWARD_PAYLOAD && FORWARD_TARGET === String(wid) &&
       $('#forwardModal').classList.contains('show'))
      renderForwardSessions(w);
  }catch(e){ /* 摘要列表兜底 */ }
}
function openForward(payload){
  FORWARD_PAYLOAD = payload;
  const preview = [payload.text]
    .concat((payload.files || []).map(f => '📎 ' + f.name))
    .filter(Boolean).join('\n');
  $('#forwardPreview').textContent = preview || '（附件）';
  renderForwardMembers();
  $('#forwardModal').classList.add('show');
}
function closeForward(){
  $('#forwardModal').classList.remove('show', 'step-session');
  FORWARD_PAYLOAD = null;
  FORWARD_TARGET = '';
}
async function doForward(targetWid, sessionId, sessionLabel){
  const payload = FORWARD_PAYLOAD;
  if(!payload) return;
  closeForward();
  const target = WORKERS.find(w =>
    String(w.worker_id) === String(targetWid));
  const dest = (target ? displayLabel(target) : targetWid) +
    ' · ' + (sessionLabel || '主会话');
  showResult(true, '正在转发给 ' + dest + '…');
  try{
    const attachments = [];
    for(const f of (payload.files || [])){
      const sameMember = payload.source_worker_id &&
        String(payload.source_worker_id) === String(targetWid);
      if(payload.source_worker_id && !sameMember){
        // 直传: 源 workspace 字节直写目标 workspace, 不经
        // 服务器; 失败明确报错, 不拼文件名路径假装转发成功。
        const d = await api('/admin/api/chats/' +
          encodeURIComponent(payload.source_worker_id) +
          '/forward-file', {method:'POST', body: JSON.stringify({
            target_worker_id: String(targetWid),
            stored_name: f.stored_name, rel_path: f.rel_path || '',
            name: f.name})});
        if(!(d && d.file)) throw new Error('附件直传失败：' + f.name);
        attachments.push(d.file);
      }else if(sameMember && f.rel_path &&
               String(f.rel_path).startsWith('workspace/')){
        // 同成员转旁聊: 文件已在本人工作区, 带 sandbox
        // 引用即可内联, 不重复直传。
        attachments.push({
          name: f.name || String(f.rel_path).split('/').pop(),
          stored_name: f.stored_name ||
            String(f.rel_path).split('/').pop(),
          rel_path: f.rel_path, size: f.size || 0,
          direct: true});
      }else if(sameMember && f.stored_name){
        attachments.push(f);
      }else{
        throw new Error('附件取不到，无法转发：' +
          (f.name || '文件'));
      }
    }
    let text = payload.text || '';
    if(!text && attachments.length) text = '转发一个文件，麻烦看一下。';
    if(!text) throw new Error('没有可转发内容');
    const entry = {
      _pending:true, kind:'owner', source:'private_log',
      worker_id:String(targetWid),
      session_id:sessionId || null, text:text,
      at:new Date().toISOString(), status:'dispatching',
      detail:'发送确认中…', contract:null, sensitive:false,
      attachments:attachments, safe_to_retry:false,
      uncertain:false, _failed:false, _startedAt:Date.now(),
      idempotency_key:'ui-fwd-' + Date.now().toString(36) + '-' +
        Math.random().toString(36).slice(2,10)};
    PENDING.push(entry);
    await doSend(entry);
    showResult(true, '已转发给 ' + dest);
  }catch(e){ showResult(false, '转发失败：' + e.message); }
}
document.addEventListener('click', ev => {
  const member = ev.target.closest('[data-forward-member]');
  if(member && FORWARD_PAYLOAD){
    const wid = member.getAttribute('data-forward-member');
    const w = WORKERS.find(x =>
      String(x.worker_id) === String(wid));
    if(w){
      renderForwardSessions(w);
      refreshForwardSessions(wid);
    }
    return;
  }
  const to = ev.target.closest('[data-forward-to]');
  if(to){
    doForward(to.getAttribute('data-forward-to'),
      to.getAttribute('data-forward-session') || '',
      to.getAttribute('data-forward-session-label') || '主会话');
    return;
  }
  if(ev.target.closest('#forwardBack') && FORWARD_PAYLOAD){
    renderForwardMembers(); return;
  }
  if(ev.target.closest('#forwardCancel') ||
     ev.target.id === 'forwardModal') closeForward();
});
function setSelectMode(on){
  SELECT_MODE = !!on;
  if(!on) SELECTED_MSGS.clear();
  $('#selectBar').classList.toggle('show', SELECT_MODE);
  renderMessages(true);
}
document.addEventListener('click', ev => {
  const act = ev.target.closest('[data-select-act]');
  if(act){
    const kind = act.getAttribute('data-select-act');
    const items = [...SELECTED_MSGS.values()];
    if(kind === 'cancel'){ setSelectMode(false); return; }
    if(!items.length){ showResult(false, '先选一条消息'); return; }
    if(kind === 'copy'){
      navigator.clipboard.writeText(
        items.map(x => x.text).filter(Boolean).join('\n'))
        .then(() => showResult(true, '已复制 ' + items.length + ' 条'))
        .catch(() => showResult(false, '复制失败'));
      setSelectMode(false);
    }else if(kind === 'delete'){
      if(confirm('删除选中的 ' + items.length +
          ' 条本地记录？不删成员对话。')){
        items.forEach(x => HIDDEN.add(x.key));
        saveLocal(); setSelectMode(false);
        showResult(true, '已删除本地记录');
      }
    }else if(kind === 'forward'){
      const payload = {
        text: items.map(x => x.text).filter(Boolean).join('\n'),
        files: items.flatMap(x => x.files || []),
        source_worker_id: CURRENT ? CURRENT.worker_id : ''};
      setSelectMode(false);
      openForward(payload);
    }
    return;
  }
  if(SELECT_MODE){
    const row = ev.target.closest('#msgList .im-row');
    if(row && !ev.target.closest('a,button,audio,video')){
      ev.preventDefault(); ev.stopPropagation();
      const mid = row.getAttribute('data-mid');
      if(SELECTED_MSGS.has(mid)) SELECTED_MSGS.delete(mid);
      else SELECTED_MSGS.set(mid, Object.assign(
        rowPayload(row), {key: row.getAttribute('data-bkey')}));
      row.classList.toggle('selected', SELECTED_MSGS.has(mid));
    }
  }
}, true);
/* 气泡左滑引用 */
(function(){
  let sx=0, sy=0, row=null;
  document.addEventListener('touchstart', ev => {
    row = ev.target.closest('#msgList .im-row');
    if(!row) return;
    sx = ev.touches[0].clientX; sy = ev.touches[0].clientY;
  }, {passive:true});
  document.addEventListener('touchend', ev => {
    if(!row) return;
    const dx = ev.changedTouches[0].clientX - sx;
    const dy = ev.changedTouches[0].clientY - sy;
    if(dx < -64 && Math.abs(dy) < 44 && !SELECT_MODE){
      QUOTE = row.getAttribute('data-btext') || '';
      autoGrow(); updateComposer();
      $('#composer').focus();
      showResult(true, '已引用，写回复后发送');
      if(navigator.vibrate) navigator.vibrate(8);
    }
    row = null;
  }, {passive:true});
})();
/* 表情面板: 常用 + 最近, 插入光标处 */
const EMOJIS = ['😀','😄','😁','😂','🤣','😊','😍','😘','😎','🤔',
'😅','😭','😡','🥳','😴','🤯','👍','👎','👏','🙏','💪','🔥','✨','🎉',
'❤️','💯','✅','❌','⚠️','📌','📎','🚀','👀','💡','📝','⏰','🌙','☀️','🍀','🎬'];
function renderEmojiPanel(){
  let recent = [];
  try{ recent = JSON.parse(localStorage.getItem(
    'musehub-recent-emoji') || '[]'); }catch(e){}
  const all = [...new Set(recent.concat(EMOJIS))];
  $('#emojiPanel').innerHTML = all.map(e =>
    '<button type="button" data-emoji="' + e + '">' + e +
    '</button>').join('');
}
$('#emojiBtn').addEventListener('click', () => {
  renderEmojiPanel();
  $('#emojiPanel').classList.toggle('show');
  fitViewport();
});
document.addEventListener('click', ev => {
  const b = ev.target.closest('[data-emoji]');
  if(b){
    const emoji = b.getAttribute('data-emoji');
    const t = $('#composer');
    const start = t.selectionStart || t.value.length;
    const end = t.selectionEnd || t.value.length;
    t.value = t.value.slice(0,start) + emoji + t.value.slice(end);
    t.focus();
    t.setSelectionRange(start + emoji.length,
      start + emoji.length);
    let recent = [];
    try{ recent = JSON.parse(localStorage.getItem(
      'musehub-recent-emoji') || '[]'); }catch(e){}
    recent = [emoji].concat(recent.filter(x => x !== emoji))
      .slice(0,16);
    localStorage.setItem('musehub-recent-emoji',
      JSON.stringify(recent));
    autoGrow(); updateComposer();
    return;
  }
  if(!ev.target.closest('#emojiPanel,#emojiBtn'))
    $('#emojiPanel').classList.remove('show');
});
/* 历史语音条播放: 播放/暂停图标、进度拖动、时长; 失败明示不静默。
   audio 不嵌 button (手机 Chrome 点击被吞), 整条可点。 */
function fmtVoiceTime(s){
  if(!isFinite(s) || s < 0) return '--:--';
  s = Math.round(s);
  return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
}
function syncVoiceBar(bar){
  const audio = bar.querySelector('audio');
  if(!audio) return;
  const playing = !audio.paused && !audio.ended;
  bar.classList.toggle('playing', playing);
  const btn = bar.querySelector('.play');
  if(btn){
    btn.textContent = playing ? '❚❚' : '▶';
    btn.setAttribute('aria-label', playing ? '暂停语音' : '播放语音');
  }
  const time = bar.querySelector('.voice-time');
  if(time) time.textContent = fmtVoiceTime(audio.currentTime) +
    ' / ' + fmtVoiceTime(audio.duration);
  const prog = bar.querySelector('.voice-prog');
  if(prog && document.activeElement !== prog)
    prog.value = audio.duration
      ? Math.round(audio.currentTime / audio.duration * 1000) : 0;
}
['loadedmetadata','durationchange','timeupdate','play','pause',
 'ended'].forEach(t => document.addEventListener(t, ev => {
  const a = ev.target;
  if(!a || a.tagName !== 'AUDIO') return;
  const bar = a.closest('[data-voice-play]');
  if(bar) syncVoiceBar(bar);
}, true));
document.addEventListener('error', ev => {
  const a = ev.target;
  if(!a || a.tagName !== 'AUDIO') return;
  const bar = a.closest('[data-voice-play]');
  if(!bar) return;
  if(!bar.dataset.retried){ bar.dataset.retried = '1'; a.load(); return; }
  syncVoiceBar(bar);
  showResult(false, '语音加载失败，请刷新后再试');
}, true);
document.addEventListener('click', ev => {
  const bar = ev.target.closest('[data-voice-play]');
  if(!bar || ev.target.closest('.voice-prog') ||
     ev.target.closest('[data-media-download]')) return;
  const audio = bar.querySelector('audio');
  if(!audio) return;
  document.querySelectorAll('[data-voice-play] audio')
    .forEach(a => { if(a !== audio) a.pause(); });
  if(audio.paused){
    if(audio.ended) audio.currentTime = 0;
    if(audio.readyState === 0) audio.load();
    const p = audio.play();
    if(p) p.catch(() => {
      syncVoiceBar(bar);
      showResult(false, '语音播放失败，请再点一次');
    });
  }else audio.pause();
  syncVoiceBar(bar);
});
document.addEventListener('input', ev => {
  const prog = ev.target.closest('.voice-prog');
  if(!prog) return;
  const bar = prog.closest('[data-voice-play]');
  const audio = bar && bar.querySelector('audio');
  if(!audio || !audio.duration) return;
  audio.currentTime = Number(prog.value) / 1000 * audio.duration;
  const time = bar.querySelector('.voice-time');
  if(time) time.textContent = fmtVoiceTime(audio.currentTime) +
    ' / ' + fmtVoiceTime(audio.duration);
});
/* 文件: 拖放 + 粘贴图片/文件直接上传 */
document.addEventListener('dragover', ev => {
  if(ev.target.closest('.im-chat')) ev.preventDefault();
});
document.addEventListener('drop', ev => {
  if(!ev.target.closest('.im-chat')) return;
  ev.preventDefault();
  [...(ev.dataTransfer.files || [])].forEach(f => uploadFile(f));
});
$('#composer').addEventListener('paste', ev => {
  const files = [...(ev.clipboardData.files || [])];
  if(files.length){
    ev.preventDefault();
    files.forEach(f => uploadFile(f));
  }
});

function enterChatView(){
  $('#imRoot').classList.add('show-chat');
  fitViewport();
}
function leaveChatView(){
  const root = $('#imRoot');
  if(!root.classList.contains('show-chat')) return false;
  if(typeof renderWorkers === 'function') renderWorkers();
  root.classList.remove('show-chat');
  CHAT_ENTRY_PENDING = false;
  if(history.replaceState)
    history.replaceState(null, '', '/admin/chats?list=1');
  fitViewport();
  return true;
}
/* 面板/抽屉/弹窗/会话菜单开着时, 系统返回只关最上层,
   不跳级回私聊列表 (与群聊共享上下文面板同口径)。 */
function closeTopChatOverlay(){
  if($('#forwardModal').classList.contains('show')){
    closeForward(); return true;
  }
  if($('#contractModal').classList.contains('show')){
    closeContractModal(); return true;
  }
  if($('#infoModal').classList.contains('show')){
    closeInfo(); return true;
  }
  if($('#panelDrawer').classList.contains('show')){
    DRAWER_AUTO = true; closeDrawer(); return true;
  }
  if(SESS_MENU_OPEN){
    SESS_MENU_OPEN = false; RENAME_SID = null;
    renderTabs(); return true;
  }
  const ctx = document.getElementById('imCtxMenu');
  if(ctx && ctx.classList.contains('show')){
    closeCtx(); return true;
  }
  return false;
}
/* 会话列表长按/右键菜单 (左滑动作层已删 2026-12-20) */
let LIST_MENU_WID = null, LIST_PRESS_TIMER = null;
function closeListMenu(){
  const m = document.getElementById('imListMenu');
  if(m) m.classList.remove('show');
  LIST_MENU_WID = null;
}
function openListMenu(wid, x, y){
  let m = document.getElementById('imListMenu');
  if(!m){
    m = document.createElement('div');
    m.id = 'imListMenu'; m.className = 'im-listmenu';
    document.body.appendChild(m);
  }
  LIST_MENU_WID = String(wid);
  m.innerHTML =
    '<button type="button" data-list-menu="pin">' +
      (isPinned(wid) ? '取消置顶' : '置顶会话') + '</button>' +
    '<button type="button" data-list-menu="mute">' +
      (isMuted(wid) ? '取消免打扰' : '消息免打扰') + '</button>' +
    '<button type="button" data-list-menu="read">标为已读</button>' +
    '<button type="button" data-list-menu="clear">清空本地记录</button>';
  m.classList.add('show');
  m.style.left = Math.max(8, Math.min(x || 40,
    innerWidth - 218)) + 'px';
  m.style.top = Math.max(8, Math.min(y || 120,
    innerHeight - 220)) + 'px';
  if(navigator.vibrate) navigator.vibrate(10);
}
document.addEventListener('click', async ev => {
  const menuAct = ev.target.closest('[data-list-menu]');
  if(menuAct && LIST_MENU_WID){
    const wid = LIST_MENU_WID;
    const kind = menuAct.getAttribute('data-list-menu');
    closeListMenu();
    if(kind === 'pin') updateChatPref(wid, {pinned: !isPinned(wid)});
    else if(kind === 'mute') updateChatPref(wid, {muted: !isMuted(wid)});
    else if(kind === 'read') markWorkerRead(wid);
    else if(kind === 'clear'){
      if(confirm('清空该会话后台本地记录？不删成员对话。')){
        try{
          await api('/admin/api/chats/' + encodeURIComponent(wid) +
            '/clear-log', {method:'POST', body:'{}'});
          showResult(true, '已清空本地记录');
        }catch(e){ showResult(false, e.message); }
      }
    }
    return;
  }
  if(!ev.target.closest('#imListMenu')) closeListMenu();
});
document.addEventListener('contextmenu', ev => {
  const btn = ev.target.closest('[data-worker]');
  if(!btn) return;
  ev.preventDefault();
  openListMenu(btn.getAttribute('data-worker'),
    ev.clientX, ev.clientY);
});
/* 合并列表长按拖动排序 (2026-12-18): 长按 450ms 进入拖动,
   上下移动实时换位, 松手存服务端顺序跨设备。右键/长按
   是置顶/免打扰/已读菜单。 */
let DRAG = null;
function dragWraps(){
  return [...document.querySelectorAll('#workerList .im-worker-wrap')];
}
function dragApply(){
  if(!DRAG) return;
  DRAG.wrap.style.top =
    (DRAG.top0 + DRAG.lastY - DRAG.startY) + 'px';
}
function dragSwapCheck(){
  if(!DRAG) return;
  /* 不等高行 (群行矮/成员行高) 真机口径: 按拖动开始时
     快照的内容坐标中心判定目标槽位, 不读实时 rect,
     占位移动引起的行位移不会反馈成来回跳/重叠。 */
  const list = $('#workerList');
  const lr = list.getBoundingClientRect();
  const center = DRAG.top0 + (DRAG.lastY - DRAG.startY)
    + DRAG.height / 2 - lr.top + list.scrollTop;
  let target = null;
  for(const slot of DRAG.slots){
    if(center < slot.center){ target = slot.el; break; }
  }
  if(target){
    if(DRAG.ph.nextSibling !== target)
      list.insertBefore(DRAG.ph, target);
  }else if(list.lastElementChild !== DRAG.ph){
    list.appendChild(DRAG.ph);
  }
}
function dragAutoScroll(){
  if(!DRAG){ return; }
  const list = $('#workerList');
  const r = list.getBoundingClientRect();
  const edge = 64;
  let step = 0;
  if(DRAG.lastY < r.top + edge)
    step = -Math.ceil((r.top + edge - DRAG.lastY) / 6);
  else if(DRAG.lastY > r.bottom - edge)
    step = Math.ceil((DRAG.lastY - (r.bottom - edge)) / 6);
  if(step){ list.scrollTop += step; dragSwapCheck(); }
  DRAG.raf = requestAnimationFrame(dragAutoScroll);
}
document.addEventListener('pointerdown', ev => {
  const btn = ev.target.closest('[data-worker],[data-group]');
  if(!btn || DRAG) return;
  if(ev.pointerType === 'mouse' && ev.button !== 0) return;
  if($('#imSearch') && $('#imSearch').value.trim()) return;
  const wrap = btn.closest('.im-worker-wrap');
  if(!wrap) return;
  const startY = ev.clientY, startX = ev.clientX;
  const pointerId = ev.pointerId;
  const timer = setTimeout(() => {
    const rect = wrap.getBoundingClientRect();
    const ph = document.createElement('div');
    ph.className = 'im-drag-ph';
    ph.style.height = rect.height + 'px';
    wrap.parentNode.insertBefore(ph, wrap);
    const list = $('#workerList');
    const lr = list.getBoundingClientRect();
    const slots = dragWraps().filter(w => w !== wrap).map(w => {
      const r = w.getBoundingClientRect();
      return {el: w, center: r.top - lr.top + list.scrollTop
        + r.height / 2};
    });
    DRAG = {wrap, btn, pointerId, startY, lastY: startY,
      moved: false, raf: 0, ph, top0: rect.top,
      height: rect.height, slots,
      origIndex: dragWraps().indexOf(wrap)};
    try{ btn.setPointerCapture(pointerId); }catch(e){}
    wrap.style.position = 'fixed';
    wrap.style.left = rect.left + 'px';
    wrap.style.top = rect.top + 'px';
    wrap.style.width = rect.width + 'px';
    wrap.style.margin = '0';
    wrap.classList.add('dragging');
    $('#workerList').classList.add('dragging');
    btn.dataset.longPressed = '1';
    if(navigator.vibrate) navigator.vibrate(15);
    DRAG.raf = requestAnimationFrame(dragAutoScroll);
  }, 450);
  const cancel = () => {
    clearTimeout(timer);
    document.removeEventListener('pointerup', cancel);
    document.removeEventListener('pointercancel', cancel);
    document.removeEventListener('pointermove', moveCancel);
  };
  const moveCancel = e2 => {
    /* 长按成立前移动超阈值 = 滚动, 取消防误触 */
    if(!DRAG && (Math.abs(e2.clientY - startY) > 10 ||
        Math.abs(e2.clientX - startX) > 10)) cancel();
  };
  document.addEventListener('pointerup', cancel);
  document.addEventListener('pointercancel', cancel);
  document.addEventListener('pointermove', moveCancel,
    {passive: true});
});
document.addEventListener('touchmove', ev => {
  if(DRAG) ev.preventDefault();
}, {passive: false});
document.addEventListener('pointermove', ev => {
  if(!DRAG || ev.pointerId !== DRAG.pointerId) return;
  ev.preventDefault();
  DRAG.lastY = ev.clientY;
  if(Math.abs(ev.clientY - DRAG.startY) > 4) DRAG.moved = true;
  dragApply();
  dragSwapCheck();
}, {passive: false});
async function endDrag(ev){
  if(!DRAG || ev.pointerId !== DRAG.pointerId) return;
  const wrap = DRAG.wrap, btn = DRAG.btn, ph = DRAG.ph;
  const cancelled = ev.type === 'pointercancel';
  const origIndex = DRAG.origIndex;
  cancelAnimationFrame(DRAG.raf);
  if(ph && ph.parentNode){
    if(cancelled){
      const others = dragWraps().filter(w => w !== wrap);
      ph.parentNode.insertBefore(wrap,
        others[origIndex] || null);
    }else{
      ph.parentNode.insertBefore(wrap, ph);
    }
    ph.remove();
  }
  wrap.classList.remove('dragging');
  wrap.style.position = ''; wrap.style.left = '';
  wrap.style.top = ''; wrap.style.width = '';
  wrap.style.margin = ''; wrap.style.transform = '';
  $('#workerList').classList.remove('dragging');
  DRAG = null;
  /* 松手后的 click 一律吞掉, 防误触打开会话 */
  btn.dataset.longPressed = '1';
  setTimeout(() => delete btn.dataset.longPressed, 400);
  if(cancelled){ renderWorkers(); return; }
  const order = dragWraps().map(
    el => el.dataset.key).filter(Boolean);
  CHAT_PREFS.order = order;
  try{
    const d = await api('/admin/api/chats/prefs', {method:'POST',
      body: JSON.stringify({order})});
    if(d && d.prefs && (d.prefs.order || []).length)
      CHAT_PREFS = d.prefs;
    showResult(true, '顺序已保存');
  }catch(e){ showResult(false, '顺序保存失败：' + e.message); }
  renderWorkers();
}
document.addEventListener('pointerup', endDrag);
document.addEventListener('pointercancel', endDrag);
document.addEventListener('click', ev => {
  const gbtn = ev.target.closest('[data-group]');
  if(!gbtn) return;
  if(gbtn.dataset.longPressed){
    delete gbtn.dataset.longPressed; return;
  }
  openGroupChat(gbtn.getAttribute('data-group'));
});

autoGrow(); updateComposer(); fitViewport();
window.openGroupChat = function(gid){
  const root = $('#imRoot');
  root.classList.add('show-group'); root.classList.add('show-chat');
  ACTIVE = {kind:'g', gid:gid};
  CURRENT = null; TARGET = null;
  if(typeof CURRENT_G !== 'undefined') CURRENT_G = gid;
  /* 不把 group 写进 URL: 刷新回聊天列表 */
  history.replaceState({musehubGroup:1}, '', '/admin/chats');
  if(typeof loadGroups === 'function')
    loadGroups(true).then(() => {
      if(typeof enterGroup === 'function') enterGroup(false);
    }).catch(() => {});
  renderWorkers();
};
window.closeGroupChat = function(){
  const root = $('#imRoot');
  root.classList.remove('show-group');
  root.classList.remove('show-chat');
  if(typeof CURRENT_G !== 'undefined') CURRENT_G = null;
  if(typeof CURRENT !== 'undefined') CURRENT = null;
  if(typeof TARGET !== 'undefined') TARGET = null;
  history.replaceState({}, '', '/admin/chats?list=1');
  fetchGroups();
};
$('#newGroupBtn').addEventListener('click', async () => {
  /* 先开弹窗再后台刷新成员, 不等接口 (点不了/没反应修复) */
  if(typeof MEMBERS !== 'undefined' && MEMBERS.length &&
     typeof newGroupSheet === 'function'){
    newGroupSheet();
    if(typeof loadGroups === 'function')
      loadGroups(true).then(() => {
        if(document.querySelector('#grpModal.show') &&
           typeof newGroupSheet === 'function') newGroupSheet();
      }).catch(() => {});
    return;
  }
  if(typeof loadGroups === 'function')
    await loadGroups(true).catch(() => {});
  if(typeof newGroupSheet === 'function') newGroupSheet();
});
window.syncNativeGroups = function(gs){
  CHAT_GROUPS = gs || []; renderWorkers();
};
fetchGroups();
loadAll().catch(e => {
  $('#workerList').innerHTML = '<p class="result bad" ' +
    'style="padding:10px">' + esc(e.message) + '</p>';
});

let GROUPS = [], MEMBERS = [], CURRENT_G = null;
const GRP_URL = '/admin/chats';
let G_ATTACH = [], G_QUOTE = '', G_MENTIONS = new Set();
/* 滚动贴底状态 (2026-12-18 回跳修复): 与私聊 CHAT_STICK
   同口径。旧逻辑每 5 秒轮询整表 innerHTML 重建, 图片/视频
   元素被销毁重建反复加载、高度塌陷再撑高, 且贴底只在
   show-chat 时执行 (PC 首屏没点过群就没有该类), 到底后
   被撑高顶上去一截。现: 无变化跳过重渲染 + 贴底/锚点
   双模式 + 媒体加载后校正。 */
let G_STICK = true, G_RENDER_SIG = '', G_LAST_SCROLL = 0;
let G_SUPPRESS_UNTIL = 0;
/* 快速回底胶囊 + 上次群恢复 (老板 2026-12-18): 与私聊
   NEW_MSG_COUNT / musehub-last-chat 同口径。 */
let G_NEW_COUNT = 0, G_LAST_MSG_N = -1, G_LAST_GID = '';
function saveLastGroup(){
  try{ if(CURRENT_G) localStorage.setItem(
    'musehub-last-group', CURRENT_G); }catch(e){}
}
function lastGroupId(){
  try{ return localStorage.getItem('musehub-last-group') || ''; }
  catch(e){ return ''; }
}
function gAtBottom(box){
  if(gDistBottom(box) < 120) return true;
  const rows = box.querySelectorAll('.grp-row,.grp-sys');
  const last = rows[rows.length - 1];
  return !!last && last.getBoundingClientRect().bottom <=
    box.getBoundingClientRect().bottom + 4;
}
function updateGroupPill(){
  const box = $g('#grpMsgs'), pill = $g('#grpNewPill');
  if(!box || !pill) return;
  if(!currentGroup()){ pill.hidden = true; return; }
  if(gAtBottom(box)){
    G_NEW_COUNT = 0; G_STICK = true; pill.hidden = true;
    return;
  }
  if(G_STICK){ G_NEW_COUNT = 0; pill.hidden = true; return; }
  const comp = document.querySelector('.grp-composer');
  if(comp) pill.style.bottom = (comp.offsetHeight + 14) + 'px';
  let below = 0;
  const bb = box.getBoundingClientRect().bottom;
  box.querySelectorAll('.grp-row,.grp-sys').forEach(r => {
    if(r.getBoundingClientRect().top >= bb - 4) below++;
  });
  pill.hidden = false;
  pill.textContent = G_NEW_COUNT > 0
    ? G_NEW_COUNT + ' 条新消息 ↓'
    : (below > 0 ? below + ' 条消息 ↓' : '回到底部 ↓');
}
function gDistBottom(box){
  return box.scrollHeight - box.scrollTop - box.clientHeight;
}
function gStickBottom(force){
  const box = $g('#grpMsgs');
  if(!box || (!G_STICK && !force)) return;
  G_SUPPRESS_UNTIL = Date.now() + 300;
  box.scrollTop = box.scrollHeight;
  requestAnimationFrame(() => {
    if(G_STICK || force){
      G_SUPPRESS_UNTIL = Date.now() + 300;
      box.scrollTop = box.scrollHeight;
    }
  });
}
const $g = s => document.querySelector(s);
function gToast(text){
  const old = document.getElementById('grpToast');
  if(old) old.remove();
  const el = document.createElement('div');
  el.id = 'grpToast'; el.textContent = text;
  el.style.cssText = 'position:fixed;left:50%;bottom:110px;' +
    'transform:translateX(-50%);z-index:120;background:#222;' +
    'color:#fff;padding:10px 16px;border-radius:999px;' +
    'font-size:14px;max-width:86vw;text-align:center';
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 3200);
}
function gTime(v){
  if(!v) return '';
  const fmt = typeof fmtLocalTime === 'function' ? fmtLocalTime
    : (typeof fmtLocal === 'function' ? fmtLocal : null);
  if(fmt){
    const s = fmt(v);
    if(s){
      const today = typeof todayLocal === 'function'
        ? todayLocal() : '';
      return today && s.startsWith(today) ? s.slice(11) : s.slice(5);
    }
  }
  const d = new Date(v), now = new Date();
  const hm = d.toLocaleTimeString([], {hour:'2-digit',
    minute:'2-digit', hour12:false});
  if(d.toDateString() === now.toDateString()) return hm;
  return (d.getMonth()+1) + '-' + d.getDate() + ' ' + hm;
}
function currentGroup(){
  return GROUPS.find(g => g.id === CURRENT_G) || null;
}
async function loadGroups(keep){
  const d = await api('/admin/api/groups');
  GROUPS = d.groups || []; MEMBERS = d.members || [];
  if(!keep || !currentGroup()){
    const q = new URLSearchParams(location.search).get('group');
    const last = lastGroupId();
    CURRENT_G = (q && GROUPS.some(g => g.id === q)) ? q
      : (last && GROUPS.some(g => g.id === last)) ? last
      : (GROUPS[0] ? GROUPS[0].id : null);
  }
  if(window.syncNativeGroups) syncNativeGroups(GROUPS); renderGroupChat(); renderGroupSide();
}
function enterGroup(push){
  saveLastGroup();
  $g('#grpRoot').classList.add('show-chat');
  const g = currentGroup();
  if(g && g.unread){
    g.unread = 0; if(window.syncNativeGroups) syncNativeGroups(GROUPS);
    api('/admin/api/groups/' + g.id + '/mark-read',
      {method:'POST', body:'{}'}).catch(() => {});
  }
  scrollGroupBottom();
}
function anchorSide(){
  const el = $g('#grpSide'), btn = $g('#grpSideBtn');
  if(!el || !btn) return;
  const vw = innerWidth, vh = innerHeight, gap = 8;
  const w = Math.min(420, vw - 16);
  el.style.width = w + 'px';
  const a = btn.getBoundingClientRect();
  let left = a.right - w;
  left = Math.max(8, Math.min(left, vw - w - 8));
  const top = Math.max(8, a.bottom + gap);
  el.style.left = left + 'px';
  el.style.top = top + 'px';
  el.style.maxHeight = (vh - top - 8) + 'px';
  el.style.transformOrigin =
    Math.max(0, Math.min(a.left + a.width / 2 - left, w)) + 'px ' +
    Math.max(0, a.top + a.height / 2 - top) + 'px';
}
function openSide(){
  anchorSide();
  $g('#grpSide').classList.add('show');
  $g('#grpSideScrim').classList.add('show');
  if(!(history.state && history.state.musehubGroupSide))
    history.pushState({musehubGroup:1, musehubGroupSide:1},
      '', GRP_URL);
}
function closeSide(fromPop){
  const was = $g('#grpSide').classList.contains('show');
  $g('#grpSide').classList.remove('show');
  $g('#grpSideScrim').classList.remove('show');
  if(was && !fromPop &&
     history.state && history.state.musehubGroupSide){
    /* 手动关面板 (返回钮/遮罩/右滑) 只回对话框: 用
       replaceState 撤掉面板那层历史, 不能 history.back()——
       back 触发 popstate 时面板已关, 处理会顺手 leaveGroup
       直接跳到群聊列表 (2026-12-17 真机反馈)。撤层后
       再按系统返回, 才从对话框回列表。 */
    const inChat = false;
    history.replaceState(inChat ? {musehubGroup:1} : {},
      '', GRP_URL);
  }
}
function leaveGroup(fromPop){
  $g('#grpRoot').classList.remove('show-chat');
  $g('#grpSide').classList.remove('show');
  $g('#grpSideScrim').classList.remove('show');
  if(window.closeGroupChat) closeGroupChat();
}
function scrollGroupBottom(){
  G_STICK = true;
  G_NEW_COUNT = 0;
  const pill = $g('#grpNewPill');
  if(pill) pill.hidden = true;
  gStickBottom(true);
  setTimeout(() => gStickBottom(true), 60);
  setTimeout(() => gStickBottom(true), 350);
}
function renderGroupChat(){
  const g = currentGroup();
  if(!g){
    $g('#grpTitle').textContent = '群聊';
    $g('#grpSub').textContent = '';
    $g('#grpMsgs').innerHTML =
      '<div class="grp-empty">新建群聊后，成员自动开专用旁聊；' +
      '<br>@ 谁谁回复，共享上下文全群可见。</div>';
    const pill0 = $g('#grpNewPill');
    if(pill0) pill0.hidden = true;
    return;
  }
  $g('#grpTitle').textContent = g.title;
  const cmdOn = g.commander !== false;
  const reviewOn = g.mode === 'review';
  const cmdBtn = $g('#grpCmdBtn');
  if(cmdBtn){
    cmdBtn.classList.toggle('cmd-off', !cmdOn || reviewOn);
    cmdBtn.title = reviewOn
      ? '当前剧本评审模式，点按切回指挥官派活'
      : cmdOn
        ? '领队指挥官：开（发活不用 @，先交领队拆派）点按关闭'
        : '指挥官：关（不 @ 只沉淀）点按开启';
  }
  const revBtn = $g('#grpReviewBtn');
  if(revBtn){
    revBtn.classList.toggle('cmd-off', !reviewOn);
    revBtn.title = reviewOn
      ? '剧本评审：开（串行互审，领队汇总）点按切回指挥官'
      : '剧本评审：点按开启（@谁按@顺序串行互审，领队汇总）';
  }
  const grpIn = $g('#grpInput');
  const projPhase = (g.commander_project || {}).phase || 'executing';
  if(grpIn) grpIn.placeholder = reviewOn
    ? '发剧本要求，串行互审汇总（@谁按@顺序）'
    : !cmdOn
    ? '发消息 @谁回复'
    : projPhase === 'confirming'
      ? '先跟指挥官确认项目细节，确认后回「确认开始」'
      : '发活，领队指挥官拆派（不用 @）';
  const cr = g.commander_round;
  const crTxt = cr ? '🎖第' + cr.round + '轮' +
    ({running:'执行中 ' + ((cr.targets||[]).length-(cr.pending||[]).length) + '/' + (cr.targets||[]).length,
      accepting:'验收中', done:'已汇总', stopped:'已停止',
      failed:'失败'}[cr.status] || cr.status) + ' · ' : '';
  const phaseTxt = cmdOn ? ({confirming:'待确认细节 · ',
    executing:'执行调度中 · ', done:'已汇总完成 · '}[projPhase] || '') : '';
  const rv = g.review;
  const rvTxt = reviewOn && rv ? '📝评审' +
    ({running:'第' + Math.min((rv.idx||0)+1,(rv.order||[]).length) + '/' + (rv.order||[]).length + '棒',
      done:'已定稿', stopped:'已停止', failed:'已中断'}[rv.status] || rv.status) + ' · ' : '';
  $g('#grpSub').textContent = g.member_ids.length + ' 位成员 · ' +
    (reviewOn ? '📝剧本评审 · ' + rvTxt
      : (cmdOn ? '🎖指挥官开 · ' : '指挥官关 · ') + phaseTxt + crTxt) +
    g.members.map(m => m.label).join('、');
  const msgs = g.messages || [];
  const box = $g('#grpMsgs');
  /* 无变化不重渲染: 5 秒轮询整表重建会销毁 video/img
     元素反复加载并塌陷高度, 是回跳主因。签名含消息全文
     与附件, 有新消息/附件/已读变化才重建。 */
  const sig = g.id + '|' + JSON.stringify(msgs);
  if(sig === G_RENDER_SIG && box.children.length){
    updateGroupPill(); return;
  }
  /* 离底期间新消息累计进胶囊 (同私聊 noteNewMessages);
     切群重置基线, 贴底不清零不累计。 */
  if(G_LAST_GID !== g.id){
    G_LAST_GID = g.id; G_LAST_MSG_N = msgs.length;
    G_NEW_COUNT = 0;
  }else if(msgs.length > G_LAST_MSG_N){
    if(!G_STICK && !gAtBottom(box))
      G_NEW_COUNT += msgs.length - G_LAST_MSG_N;
    G_LAST_MSG_N = msgs.length;
  }else G_LAST_MSG_N = msgs.length;
  G_RENDER_SIG = sig;
  let anchorMid = '', anchorOff = 0;
  const keepTop = box.scrollTop;
  if(!G_STICK){
    const top = box.getBoundingClientRect().top;
    [...box.querySelectorAll('.grp-row,.grp-sys')].forEach(row => {
      if(anchorMid) return;
      const r = row.getBoundingClientRect();
      if(r.bottom > top){
        anchorMid = row.dataset.mid || '';
        anchorOff = r.top - top;
      }
    });
  }
  G_SUPPRESS_UNTIL = Date.now() + 400;
  box.innerHTML = msgs.map((m, i) => {
    if(m.kind === 'system')
      return '<div class="grp-sys" data-mid="' + esc(m.id) + '">' +
        esc(String(m.text || '')
          .replace(/\[\[hatch_widget:[^\]]*\]\]/g, '').trim()) +
        (m.resend_wid
          ? '<button type="button" class="grp-resend" ' +
            'data-gresend="' + esc(m.id) + '">重发</button>'
          : '') + '</div>';
    const owner = m.kind === 'owner';
    const read = owner && msgs.slice(i+1)
      .some(x => x.kind === 'member');
    const cleanText = String(m.text || '')
      .replace(/\[\[hatch_widget:[^\]]*\]\]/g, '').trim();
    const opts = (!owner && Array.isArray(m.options))
      ? m.options.filter(o => typeof o === 'string' && o.trim())
      : [];
    const laterOwner = msgs.slice(i+1)
      .filter(x => x.kind === 'owner')
      .map(x => String(x.text || '').trim());
    const optHtml = opts.length
      ? '<div class="grp-options">' + opts.map(o =>
          '<button type="button" class="grp-optbtn' +
          (laterOwner.includes(o.trim()) ? ' picked' : '') +
          '" data-gopt="' + esc(o) + '"' +
          (laterOwner.length ? ' disabled' : '') + '>' +
          esc(o) + '</button>').join('') + '</div>'
      : '';
    /* 附件内联: 图片/视频/音频直接显示 (媒体在上文字在下,
       不再挂重复文件卡); 普通文件才文件卡。落盘附件走群
       文件通道, 未落盘的走成员私聊文件通道按 rel_path 取。 */
    const attUrl = a => a.stored_name
      ? '/admin/api/groups/' + g.id + '/file/' +
        encodeURIComponent(a.stored_name)
      : (a.rel_path && a.worker_id
        ? '/admin/api/chats/' +
          encodeURIComponent(a.worker_id) + '/file?name=' +
          encodeURIComponent(a.rel_path)
        : '');
    const kindOf = a => (/^voice-\d+s\./i.test(a.name || '')
        ? 'audio' : a.kind) || (/\.(png|jpe?g|gif|webp|bmp|svg|avif)$/i
        .test(a.name || '') ? 'image'
      : /\.(mp4|mov|webm|mkv|m4v)$/i.test(a.name || '') ? 'video'
      : /\.(mp3|wav|m4a|ogg|flac|aac|opus)$/i.test(a.name || '')
        ? 'audio' : 'file');
    let media = '', files = '';
    const gDl = a => '<button type="button" class="grp-mediadl" ' +
      'data-gdownload="' + esc(attUrl(a)) + '" data-gname="' +
      esc(a.name || '') + '" aria-label="下载">⬇</button>';
    (m.attachments || []).forEach(a => {
      const url = attUrl(a), kind = kindOf(a);
      if(url && kind === 'image')
        media += '<div class="grp-media"><img loading="lazy" ' +
          'decoding="async" data-gmedia="' +
          esc(url) + '" data-gname="' + esc(a.name || '') +
          '" alt="' + esc(a.name || '图片') + '">' + gDl(a) + '</div>';
      else if(url && kind === 'video')
        media += '<div class="grp-media"><video controls ' +
          'playsinline preload="metadata" data-gmedia="' +
          esc(url) + '" data-gname="' + esc(a.name || '') +
          '"></video>' +
          '<button type="button" class="grp-lb-open" ' +
          'data-glb-video="' + esc(url) + '" data-gname="' +
          esc(a.name || '') + '" aria-label="灯箱播放">⛶</button>' +
          gDl(a) + '</div>';
      else if(url && kind === 'audio')
        media += '<div class="grp-media"><div class="grp-voicebar" ' +
          'data-gvoice-play="1">' +
          '<button type="button" class="play" ' +
          'aria-label="播放语音">▶</button>' +
          '<span class="voice-main">' +
          '<span class="wave">▂▅▇▅▃▆▂▅▃▅▇</span>' +
          '<input type="range" class="voice-prog" min="0" ' +
          'max="1000" value="0" aria-label="语音进度"></span>' +
          '<span class="voice-time">0:00 / --:--</span>' +
          '<button type="button" class="voice-dl" ' +
          'data-gdownload="' + esc(url) + '" data-gname="' +
          esc(a.name || '') + '" aria-label="下载语音">⬇</button>' +
          '<audio preload="metadata" data-gmedia="' + esc(url) +
          '"></audio></div></div>';
      else
        files += '<a class="grp-file" href="#" data-gfile="' +
          esc(a.stored_name || '') + '" data-grel="' +
          esc(a.rel_path || '') + '" data-gwid="' +
          esc(a.worker_id || '') + '" data-gname="' +
          esc(a.name || '') + '">📎 ' +
          esc(a.name || '附件') + '</a>';
      if(a.error && !a.stored_name)
        files += '<div class="grp-att-err">' + esc(a.error) +
          '</div>';
    });
    const ava = owner ? '<div class="grp-bava owner">老板</div>'
      : '<div class="grp-bava"><img alt="" src="' +
        '/admin/api/chats/' + encodeURIComponent(m.worker_id) +
        '/avatar" onerror="this.remove()">' +
        esc((m.label || '?').slice(0,2)) + '</div>';
    return '<div class="grp-row ' + (owner ? 'owner' : '') +
      '" data-mid="' + esc(m.id) + '" data-text="' +
      esc(cleanText.slice(0,500)) + '">' + ava +
      '<div class="grp-bmain"><div class="grp-bhead">' +
      esc(owner ? '老板' : (m.label || '')) + ' ' +
      esc(gTime(m.at)) + '</div>' +
      (m.quote ? '<div class="grp-quote">引用「' + esc(m.quote) +
        '」</div>' : '') + media +
      ((cleanText || optHtml)
        ? '<div class="grp-bubble' +
          (optHtml ? ' has-options' : '') + '">' +
          esc(cleanText) + optHtml + '</div>' : '') + files +
      (owner ? '<div class="grp-read' + (read ? ' read' : '') +
        '">' + (read ? '已读' : '已送达') + '</div>' : '') +
      '</div></div>';
  }).join('') || '<div class="grp-empty">群里发第一条，@ 成员开聊。</div>';
  const restoreAnchor = () => {
    if(G_STICK){ gStickBottom(); return; }
    const row = anchorMid &&
      box.querySelector('[data-mid="' + anchorMid + '"]');
    if(row){
      const top = box.getBoundingClientRect().top;
      G_SUPPRESS_UNTIL = Date.now() + 400;
      box.scrollTop +=
        row.getBoundingClientRect().top - top - anchorOff;
    }else box.scrollTop = keepTop;
  };
  box._gRestoreAnchor = restoreAnchor;
  if(G_STICK){
    gStickBottom();
    setTimeout(gStickBottom, 60);
    setTimeout(gStickBottom, 350);
  }else restoreAnchor();
  hydrateGroupMedia();
  updateGroupPill();
}
/* 群媒体流式播放 (老板 2026-12-21 根治视频黑屏): 旧版
   逐个整包下载 blob 才赋值, 群里几百 MB 媒体排队堵住
   最新视频。改短期票据直连 FileResponse Range 流式:
   图片 lazy、视频近视口才挂 src、音频 metadata, 不再
   整包预下载全群媒体。灯箱同口径。 */
const G_TICKETS = {};
async function gMediaTicket(url, force){
  let ticketUrl = '';
  let m = url.match(/^\/admin\/api\/groups\/([^/]+)\/file\//);
  if(m) ticketUrl = '/admin/api/groups/' + m[1] + '/file-ticket';
  else{
    m = url.match(/^\/admin\/api\/chats\/([^/]+)\/file\?name=([^&]+)/);
    if(m) ticketUrl = '/admin/api/chats/' + m[1] +
      '/file-ticket?name=' + m[2];
  }
  if(!ticketUrl) return '';
  const cached = G_TICKETS[ticketUrl];
  if(!force && cached && cached.exp * 1000 > Date.now() + 600000)
    return cached.ticket;
  if(!force && cached && cached.promise) return cached.promise;
  const promise = (async () => {
    const res = await fetch(ticketUrl, {headers:
      {'Authorization':'Bearer ' + SESSION}});
    if(!res.ok) throw new Error('ticket ' + res.status);
    const d = await res.json();
    G_TICKETS[ticketUrl] = {ticket: d.ticket, exp: d.expires_at};
    return d.ticket;
  })();
  G_TICKETS[ticketUrl] = {promise};
  try{ return await promise; }
  catch(e){ delete G_TICKETS[ticketUrl]; throw e; }
}
async function gStreamUrl(url, force){
  const ticket = await gMediaTicket(url, force);
  if(!ticket) return url;
  return url + (url.includes('?') ? '&' : '?') +
    'ticket=' + encodeURIComponent(ticket);
}
function gOpenLightbox(kind, streamUrl, dlUrl, name){
  const box = $g('#grpLightbox');
  const img = box.querySelector('img');
  const video = box.querySelector('video');
  box.dataset.dlUrl = dlUrl || '';
  box.dataset.dlName = name || '';
  if(kind === 'video'){
    img.style.display = 'none'; img.removeAttribute('src');
    video.style.display = ''; video.src = streamUrl;
    video.play().catch(() => {});
  }else{
    video.pause(); video.removeAttribute('src'); video.load();
    video.style.display = 'none';
    img.style.display = ''; img.src = streamUrl;
  }
  box.classList.add('show');
}
function gCloseLightbox(){
  const box = $g('#grpLightbox');
  const video = box.querySelector('video');
  if(video){ video.pause(); video.removeAttribute('src');
    video.load(); }
  box.classList.remove('show');
}
async function hydrateGroupMedia(){
  const els = [...document.querySelectorAll(
    '[data-gmedia]:not([data-gloaded])')];
  const assign = async el => {
    const url = el.getAttribute('data-gmedia');
    if(!url || el.dataset.gloaded) return;
    el.dataset.gloaded = '1';
    const box = $g('#grpMsgs');
    const prevH = el.getBoundingClientRect().height;
    const settled = () => {
      if(G_STICK){ gStickBottom(); return; }
      updateGroupPill();
      const delta = el.getBoundingClientRect().height - prevH;
      if(delta && box &&
         el.getBoundingClientRect().bottom <
         box.getBoundingClientRect().top + 4){
        G_SUPPRESS_UNTIL = Date.now() + 400;
        box.scrollTop += delta;
      }
    };
    el.addEventListener('load', settled);
    el.addEventListener('loadedmetadata', settled);
    try{
      el.src = await gStreamUrl(url);
      if(el.tagName === 'IMG'){
        if(el.complete) settled();
        el.onclick = async () => {
          try{ gOpenLightbox('image', await gStreamUrl(url),
            url, el.getAttribute('data-gname') || ''); }
          catch(e){ gToast('图片加载失败，请刷新后再试'); }
        };
      }
      el.addEventListener('error', async () => {
        if(el.dataset.gretried || !el.src) return;
        el.dataset.gretried = '1';
        try{ el.src = await gStreamUrl(url, true); }
        catch(e){ /* 保留控件, 老板可点下载 */ }
      }, {once: true});
    }catch(e){
      if(el.tagName === 'IMG')
        el.outerHTML = '<div class="grp-att-err">' +
          '附件加载失败，刷新再试</div>';
    }
  };
  const videos = els.filter(el => el.tagName === 'VIDEO');
  els.filter(el => el.tagName !== 'VIDEO')
    .forEach(el => { assign(el); });
  if(!videos.length) return;
  if(!('IntersectionObserver' in window)){
    videos.forEach(el => { assign(el); }); return;
  }
  const io = new IntersectionObserver(entries => {
    entries.forEach(en => {
      if(en.isIntersecting){ io.unobserve(en.target);
        assign(en.target); }
    });
  }, {root: $g('#grpMsgs'), rootMargin: '600px 0px'});
  videos.forEach(el => io.observe(el));
}
/* 群语音条播放: 与私聊同口径 (图标/进度/时长/失败明示) */
function gFmtVoiceTime(s){
  if(!isFinite(s) || s < 0) return '--:--';
  s = Math.round(s);
  return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
}
function gSyncVoiceBar(bar){
  const audio = bar.querySelector('audio');
  if(!audio) return;
  const playing = !audio.paused && !audio.ended;
  bar.classList.toggle('playing', playing);
  const btn = bar.querySelector('.play');
  if(btn){
    btn.textContent = playing ? '❚❚' : '▶';
    btn.setAttribute('aria-label', playing ? '暂停语音' : '播放语音');
  }
  const time = bar.querySelector('.voice-time');
  if(time) time.textContent = gFmtVoiceTime(audio.currentTime) +
    ' / ' + gFmtVoiceTime(audio.duration);
  const prog = bar.querySelector('.voice-prog');
  if(prog && document.activeElement !== prog)
    prog.value = audio.duration
      ? Math.round(audio.currentTime / audio.duration * 1000) : 0;
}
['loadedmetadata','durationchange','timeupdate','play','pause',
 'ended'].forEach(t => document.addEventListener(t, ev => {
  const a = ev.target;
  if(!a || a.tagName !== 'AUDIO') return;
  const bar = a.closest('[data-gvoice-play]');
  if(bar) gSyncVoiceBar(bar);
}, true));
document.addEventListener('error', ev => {
  const a = ev.target;
  if(!a || a.tagName !== 'AUDIO') return;
  const bar = a.closest('[data-gvoice-play]');
  if(!bar || !a.src) return;
  if(!bar.dataset.retried){ bar.dataset.retried = '1'; a.load(); return; }
  gSyncVoiceBar(bar);
  gToast('语音加载失败，请刷新后再试');
}, true);
document.addEventListener('click', ev => {
  const bar = ev.target.closest('[data-gvoice-play]');
  if(!bar || ev.target.closest('.voice-prog') ||
     ev.target.closest('[data-gdownload]')) return;
  const audio = bar.querySelector('audio');
  if(!audio) return;
  if(!audio.src){ gToast('语音加载中，稍等再点'); return; }
  document.querySelectorAll('[data-gvoice-play] audio')
    .forEach(a => { if(a !== audio) a.pause(); });
  if(audio.paused){
    if(audio.ended) audio.currentTime = 0;
    if(audio.readyState === 0) audio.load();
    const p = audio.play();
    if(p) p.catch(() => {
      gSyncVoiceBar(bar);
      gToast('语音播放失败，请再点一次');
    });
  }else audio.pause();
  gSyncVoiceBar(bar);
});
document.addEventListener('input', ev => {
  const prog = ev.target.closest('.voice-prog');
  if(!prog) return;
  const bar = prog.closest('[data-gvoice-play]');
  const audio = bar && bar.querySelector('audio');
  if(!audio || !audio.duration) return;
  audio.currentTime = Number(prog.value) / 1000 * audio.duration;
  const time = bar.querySelector('.voice-time');
  if(time) time.textContent = gFmtVoiceTime(audio.currentTime) +
    ' / ' + gFmtVoiceTime(audio.duration);
});
function memberRoleTag(m){
  if(m.role === 'leader')
    return m.label.includes('领队') ? '' : ' · 领队';
  return m.role === 'leader' ? ' · 领队' : '';
}
function reviewCardHtml(g){
  if(g.mode !== 'review') return '';
  const rv = g.review;
  const labelOf = w => (g.members.find(m=>m.worker_id===w)||{}).label || w;
  let html = '<h3 style="margin-top:16px">📝 剧本评审</h3>' +
    '<div class="grp-sub" style="white-space:normal">串行互审：第一棒初稿，中间逐个互审改稿，最后一棒汇总定稿；后一棒拿到前面全部产出，失败停链。发剧本要求即开链，@ 谁按 @ 顺序，不 @ 按群成员顺序，领队最后汇总。</div>';
  if(rv && (rv.order||[]).length){
    const st = {running:'评审中',done:'已汇总定稿',stopped:'已停止',failed:'已中断'}[rv.status]||rv.status;
    html += '<div class="grp-sub" style="white-space:normal">状态：' + esc(st) +
      (rv.topic ? '<br>题目：' + esc(String(rv.topic).slice(0,200)) : '') + '</div>' +
      '<div class="grp-members">' + rv.order.map((w,i) =>
        '<div class="grp-member"><span class="nm">' + esc(labelOf(w)) + '</span>' +
        '<span class="st">' + (i < (rv.idx||0) ? '已交稿'
          : rv.status==='running' && i === (rv.idx||0) ? '评审中…' : '待评审') +
        (i === rv.order.length-1 ? ' · 汇总定稿' : i === 0 ? ' · 初稿' : ' · 互审') +
        '</span></div>').join('') + '</div>';
    if(rv.status==='running')
      html += '<div class="grp-concl"><button type="button" data-review-action="stop">停止评审</button></div>';
  }
  return html;
}
function commanderCardHtml(g){
  const cr = g.commander_round;
  const proj = g.commander_project || {};
  const phaseName = {confirming:'待确认细节（老板确认后派活）',
    executing:'执行调度中', done:'已汇总完成'}[proj.phase] || '执行调度中';
  const projHtml = '<div class="grp-sub" style="white-space:normal">' +
    '项目阶段：' + esc(phaseName) +
    '<br>流程：确认细节 → 指挥官派活 → 技师群里汇报传文件 → 等齐验收追派汇总，全过程在群里。' +
    (proj.brief ? '<br>' + esc(String(proj.brief).slice(0,800)) : '') +
    '</div>';
  if(!cr) return '<h3 style="margin-top:16px">🎖 指挥官</h3>' + projHtml;
  const labelOf = w => (g.members.find(m=>m.worker_id===w)||{}).label || w;
  const st = {running:'执行中',accepting:'领队验收中',done:'已汇总',stopped:'已停止',failed:'失败'}[cr.status]||cr.status;
  const rows = (cr.targets||[]).map(w =>
    '<div class="grp-member"><span class="nm">' + esc(labelOf(w)) + '</span>' +
    '<span class="st">' + ((cr.pending||[]).includes(w) ? '等待回复' : '已回') +
    ' · ' + esc(String((cr.tasks||{})[w]||'').slice(0,60)) + '</span></div>').join('');
  const btn = (a,t) => '<button type="button" data-cmd-action="' + a + '">' + t + '</button>';
  let acts = '';
  if(cr.status==='running'||cr.status==='accepting') acts += btn('stop','停止');
  if(cr.status==='stopped'||cr.status==='accepting') acts += btn('resume','继续指挥');
  if(!(cr.pending||[]).length) acts += btn('retry_failed','重试失败') + btn('resummarize','重新汇总');
  return '<h3 style="margin-top:16px">🎖 指挥官 · 第' + cr.round + '轮 ' + st + '</h3>' +
    projHtml +
    '<div class="grp-members">' + rows + '</div>' +
    (acts ? '<div class="grp-concl">' + acts + '</div>' : '');
}
function renderGroupSide(){
  const g = currentGroup();
  if(!g){ $g('#grpSide').innerHTML = ''; return; }
  const stHtml = m => {
    const s = m.session || {};
    if(s.status === 'ready')
      return '<span class="st">专用旁聊已开通</span>';
    if(s.status === 'archived')
      return '<span class="st">已归档</span>';
    const retry = '<button type="button" class="grp-retry" ' +
      'data-session-retry="' + esc(m.worker_id) + '">重试开通</button>';
    if(s.status === 'failed')
      return '<span class="st failed">开通失败' +
        (s.error ? '：' + esc(String(s.error).slice(0, 80)) : '') +
        '</span>' + retry;
    if(s.status === 'creating'){
      const age = s.started_at
        ? Date.now() / 1000 - s.started_at : 0;
      if(age > 150)
        return '<span class="st failed">开通超时</span>' + retry;
      return '<span class="st">开通中…' +
        (s.error ? esc(s.error) : '') + '</span>';
    }
    return '<span class="st">未开通</span>' + retry;
  };
  $g('#grpSide').innerHTML =
    '<div class="grp-side-head"><h3>共享上下文</h3>' +
    '<button type="button" class="grp-side-close" ' +
    'id="grpSideClose" aria-label="返回群聊">‹ 返回</button></div>' +
    '<div class="grp-sub" style="white-space:normal;margin-top:8px">' +
    '入群自动专用旁聊；' +
    '@ 时把成员、结论与最近群聊注入该成员旁聊。' +
    '群讨论不登记任务，转派单才走正式链。</div>' +
    reviewCardHtml(g) + commanderCardHtml(g) +
    '<h3 style="margin-top:16px">成员 · 专用旁聊</h3>' +
    '<div class="grp-members">' + g.members.map(m =>
      '<div class="grp-member"><span class="nm">' + esc(m.label) +
      memberRoleTag(m) + '</span>' + stHtml(m) + '</div>').join('') +
    '</div>' +
    '<h3 style="margin-top:16px">结论</h3>' +
    ((g.conclusions || []).map(c =>
      '<div class="grp-concl ' + c.status + '">' +
      '<span class="tag">' + (c.status === 'done' ? '已定' : '待定') +
      '</span>' + esc(c.text) + '<br>' +
      '<button data-concl-toggle="' + c.id + '">' +
      (c.status === 'done' ? '改待定' : '改已定') + '</button>' +
      '<button data-concl-dispatch="' + c.id + '">转派单</button>' +
      '<button data-concl-del="' + c.id + '">删除</button></div>'
    ).join('') || '<div class="grp-sub">暂无结论，长按消息可沉淀。</div>') +
    '<button class="grp-new" id="grpAddConcl" type="button">' +
    '+ 添加结论</button>';
}
let GRP_ANCHOR = null;
document.addEventListener('click', ev => {
  const t = ev.target.closest('button,a,[role="button"]');
  if(t && !t.closest('#grpSheet')) GRP_ANCHOR = t;
}, true);
function anchorSheet(){
  const sheet = $g('#grpSheet');
  const vw = innerWidth, vh = innerHeight, gap = 8;
  const w = Math.min(420, vw - 16);
  sheet.style.width = w + 'px';
  sheet.style.maxHeight = (vh - 16) + 'px';
  const a = GRP_ANCHOR && GRP_ANCHOR.isConnected
    ? GRP_ANCHOR.getBoundingClientRect() : null;
  if(!a || (!a.width && !a.height)){
    sheet.style.left = ((vw - w) / 2) + 'px';
    sheet.style.top = Math.max(8, (vh - sheet.offsetHeight) / 2) + 'px';
    sheet.style.transformOrigin = '50% 50%'; return;
  }
  const h = sheet.offsetHeight;
  let left = a.right > vw / 2 ? a.right - w : a.left;
  left = Math.max(8, Math.min(left, vw - w - 8));
  let top = a.bottom + gap;
  if(top + h > vh - 8) top = a.top - gap - h;
  top = Math.max(8, Math.min(top, Math.max(8, vh - h - 8)));
  sheet.style.left = left + 'px';
  sheet.style.top = top + 'px';
  sheet.style.maxHeight = (vh - top - 8) + 'px';
  sheet.style.transformOrigin =
    (a.left + a.width / 2 - left) + 'px ' +
    (a.top + a.height / 2 - top) + 'px';
}
function openSheet(html){
  /* 群区未打开时 display:none, 弹窗/菜单/灯箱挪到 body
     才看得见 (加号点不了根因)。 */
  ['#grpModal', '#grpMenu', '#grpLightbox',
   '#grpSideScrim'].forEach(sel => {
    const el = $g(sel);
    if(el && el.parentNode !== document.body)
      document.body.appendChild(el);
  });
  $g('#grpSheet').innerHTML = html;
  $g('#grpModal').classList.add('show');
  anchorSheet();
  requestAnimationFrame(anchorSheet); }
function closeSheet(){ $g('#grpModal').classList.remove('show'); }
function memberPicker(checked, dispatchOnly){
  return '<div class="grp-pick">' + MEMBERS
    .filter(m => !dispatchOnly || m.dispatch_enabled)
    .map(m => '<label><input type="checkbox" value="' +
      esc(m.worker_id) + '"' +
      (checked.includes(m.worker_id) ? ' checked' : '') + '><span>' +
      esc(m.label) + memberRoleTag(m) + '</span>' +
      '</label>').join('') + '</div>';
}
function pickedValues(){
  return [...$g('#grpSheet').querySelectorAll(
    'input[type="checkbox"]:checked')].map(x => x.value);
}
function newGroupSheet(){
  openSheet('<h3>新建群聊</h3>' +
    '<input type="text" id="sheetTitle" placeholder="群名" maxlength="60">' +
    '<div class="grp-sub">选成员，入群自动开专用旁聊</div>' +
    memberPicker([], false) +
    '<div class="row"><button data-close>取消</button>' +
    '<button class="primary" id="sheetCreate">创建</button></div>');
  $g('#sheetCreate').onclick = async () => {
    try{
      const d = await api('/admin/api/groups', {method:'POST',
        body: JSON.stringify({
          title: $g('#sheetTitle').value,
          member_ids: pickedValues()})});
      CURRENT_G = d.group.id; closeSheet();
      await loadGroups(true);
      if(window.openGroupChat) openGroupChat(CURRENT_G);
      gToast('群聊已创建，专用旁聊开通中');
    }catch(e){ gToast(e.message); }
  };
}
function manageSheet(){
  const g = currentGroup(); if(!g) return;
  openSheet('<h3>群设置</h3>' +
    '<input type="text" id="sheetTitle" maxlength="60" value="' +
    esc(g.title) + '">' +
    '<div class="grp-sub">成员（新增自动开专用旁聊，移出自动归档）</div>' +
    memberPicker(g.member_ids, false) +
    '<div class="row"><button id="sheetDelete" ' +
    'style="margin-right:auto;color:#d33">解散群聊</button>' +
    '<button data-close>取消</button>' +
    '<button class="primary" id="sheetSave">保存</button></div>');
  $g('#sheetSave').onclick = async () => {
    try{
      const picked = pickedValues();
      await api('/admin/api/groups/' + g.id + '/rename',
        {method:'POST', body: JSON.stringify({
          title: $g('#sheetTitle').value})});
      await api('/admin/api/groups/' + g.id + '/members',
        {method:'POST', body: JSON.stringify({
          add: picked.filter(w => !g.member_ids.includes(w)),
          remove: g.member_ids.filter(w => !picked.includes(w))})});
      closeSheet(); await loadGroups(true);
      gToast('群设置已保存');
    }catch(e){ gToast(e.message); }
  };
  $g('#sheetDelete').onclick = async () => {
    if(!confirm('解散群聊？将清除群记录和群文件、归档成员专用旁聊，且不可恢复。')) return;
    await api('/admin/api/groups/' + g.id + '/delete',
      {method:'POST', body:'{}'});
    if(lastGroupId() === g.id){
      try{ localStorage.removeItem('musehub-last-group'); }
      catch(e){}
    }
    CURRENT_G = null; closeSheet(); leaveGroup(false);
    await loadGroups(false); gToast('群聊已解散');
  };
}
function dispatchSheet(text){
  const g = currentGroup(); if(!g) return;
  openSheet('<h3>派任务</h3>' +
    '<textarea id="sheetText" rows="4">' + esc(text || '') +
    '</textarea>' +
    '<input type="text" id="sheetOut" placeholder="期望产出">' +
    '<input type="text" id="sheetAcc" placeholder="验收标准">' +
    '<div class="grp-sub">选成员直发；带群共享上下文，契约随正文</div>' +
    memberPicker([], true) +
    '<div class="row"><button data-close>取消</button>' +
    '<button class="primary" id="sheetDispatch">派单</button></div>');
  $g('#sheetDispatch').onclick = async () => {
    try{
      const d = await api('/admin/api/groups/' + g.id + '/dispatch',
        {method:'POST', body: JSON.stringify({
          worker_ids: pickedValues(),
          text: $g('#sheetText').value,
          expected_output: $g('#sheetOut').value,
          acceptance: $g('#sheetAcc').value,
          attachments: G_ATTACH})});
      closeSheet(); await loadGroups(true); scrollGroupBottom();
      gToast(d.ok ? '已转派单' : '部分派单失败，见群系统消息');
    }catch(e){ gToast(e.message); }
  };
}
async function sendGroup(){
  const g = currentGroup();
  if(!g){ gToast('先新建群聊'); return; }
  const text = $g('#grpInput').value.trim();
  if(!text && !G_ATTACH.length) return;
  const mentions = [...G_MENTIONS];
  $g('#grpInput').value = ''; G_MENTIONS.clear();
  grpComposerSync();
  const attachments = G_ATTACH; G_ATTACH = [];
  renderAttach();
  const quote = G_QUOTE; G_QUOTE = ''; renderQuote();
  try{
    const d = await api('/admin/api/groups/' + g.id + '/send',
      {method:'POST', body: JSON.stringify({
        text: text, mentions: mentions, quote: quote,
        attachments: attachments})});
    await loadGroups(true); scrollGroupBottom();
    if(d.commander)
      gToast('🎖 指挥官已自动派活 ' +
        d.mentions.length + ' 位');
    else if(d.mentions && d.mentions.length)
      gToast('已 @ ' + d.mentions.length + ' 位，回复生成中');
  }catch(e){ gToast('发送失败：' + e.message); }
}
/* 输入框私聊同款: 单行胶囊/多行卡片, 空显麦克风有字显发送 */
function grpComposerSync(){
  const t = $g('#grpInput'), card = $g('#grpCard');
  if(!t || !card) return;
  t.style.height = '46px';
  const need = t.scrollHeight + 2;
  t.style.height = Math.max(46, Math.min(need, 128)) + 'px';
  card.classList.toggle('multiline', need > 54);
  card.classList.toggle('has-text',
    !!t.value.trim() || G_ATTACH.length > 0);
}
function renderAttach(){
  grpComposerSync();
  $g('#grpAttach').innerHTML = G_ATTACH.map((a, i) =>
    '<span class="grp-chip">📎 ' + esc(a.name) +
    ' <button data-att-del="' + i + '">×</button></span>').join('');
}
function renderQuote(){
  $g('#grpQuote').innerHTML = G_QUOTE
    ? '<div class="grp-quote">引用「' + esc(G_QUOTE) +
      '」 <button id="grpQuoteDel" style="border:0;background:none;' +
      'cursor:pointer">×</button></div>' : '';
  const del = $g('#grpQuoteDel');
  if(del) del.onclick = () => { G_QUOTE = ''; renderQuote(); };
}
async function uploadGroupFile(file){
  const g = currentGroup(); if(!g) return;
  const fd = new FormData(); fd.append('file', file);
  const res = await fetch('/admin/api/groups/' + g.id + '/upload',
    {method:'POST',
     headers:{'Authorization':'Bearer ' + SESSION}, body: fd});
  const d = await res.json().catch(() => ({}));
  if(!res.ok) throw new Error(d.detail || '上传失败');
  G_ATTACH.push(d.file); renderAttach();
}
$g('#grpBack').onclick = () => leaveGroup(false);
$g('#grpSend').onclick = sendGroup;
$g('#grpInput').addEventListener('keydown', ev => {
  if(atState && $g('#grpAtPanel').classList.contains('show')){
    if(ev.key === 'ArrowDown' || ev.key === 'ArrowUp'){
      ev.preventDefault();
      const n = atState.items.length;
      atState.idx = (atState.idx +
        (ev.key === 'ArrowDown' ? 1 : -1) + n) % n;
      $g('#grpAtPanel').querySelectorAll('[data-at]')
        .forEach((b, i) =>
          b.classList.toggle('active', i === atState.idx));
      return;
    }
    if((ev.key === 'Enter' && !ev.shiftKey) || ev.key === 'Tab'){
      ev.preventDefault();
      pickAt(atState.items[atState.idx].worker_id); return;
    }
    if(ev.key === 'Escape'){ closeAt(); return; }
  }
  if(ev.key === 'Enter' && !ev.shiftKey){
    ev.preventDefault(); sendGroup();
  }
});
$g('#grpSideBtn').onclick = () => {
  if($g('#grpSide').classList.contains('show')) closeSide(false);
  else openSide();
};
$g('#grpSideScrim').onclick = () => closeSide(false);
$g('#grpMoreBtn').onclick = manageSheet;
$g('#grpReviewBtn').onclick = async () => {
  const g = currentGroup(); if(!g) return;
  const next = g.mode === 'review' ? 'commander' : 'review';
  try{
    await api('/admin/api/groups/' + g.id + '/mode',
      {method:'POST', body: JSON.stringify({mode: next})});
    await loadGroups(true); scrollGroupBottom();
    gToast(next === 'review'
      ? '📝 剧本评审开：发要求串行互审汇总'
      : '🎖 已切回指挥官派活');
  }catch(e){ gToast('切换失败：' + e.message); }
};
$g('#grpCmdBtn').onclick = async () => {
  const g = currentGroup(); if(!g) return;
  if(g.mode === 'review'){ $g('#grpReviewBtn').click(); return; }
  const next = g.commander === false;
  try{
    await api('/admin/api/groups/' + g.id + '/commander',
      {method:'POST', body: JSON.stringify({enabled: next})});
    await loadGroups(true); scrollGroupBottom();
    gToast(next ? '🎖 领队指挥官已开：不用 @，先交领队拆派'
                : '指挥官已关：不 @ 只沉淀');
  }catch(e){ gToast('切换失败：' + e.message); }
};
$g('#grpDispatchBtn').onclick = () =>
  dispatchSheet($g('#grpInput').value.trim());
const grpPlusMenu = $g('#grpPlusMenu');
$g('#grpPlusBtn').onclick = ev => {
  ev.stopPropagation();
  $g('#grpEmoji').classList.remove('show');
  grpPlusMenu.classList.toggle('show');
};
grpPlusMenu.addEventListener('click', () =>
  grpPlusMenu.classList.remove('show'));
document.addEventListener('click', ev => {
  if(!ev.target.closest('#grpPlusMenu,#grpPlusBtn'))
    grpPlusMenu.classList.remove('show');
});

/* 输入 @ 自动弹成员面板: 按 @ 后文字筛选, 点选/回车插入并记 mention */
let atState = null;
let G_AT_PICKED = new Set(); /* 本次 @ 面板已选成员(多选) */
let G_AT_SPANS = {}; /* wid -> 输入框中该 @片段 [start,end) */
function atQuery(){
  const inp = $g('#grpInput');
  const pos = inp.selectionStart == null ? inp.value.length
    : inp.selectionStart;
  const m = inp.value.slice(0, pos).match(/@([^\s@]*)$/);
  return m ? {start: pos - m[0].length, q: m[1]} : null;
}
function closeAt(){
  atState = null;
  G_AT_PICKED.clear();
  G_AT_SPANS = {};
  $g('#grpAtPanel').classList.remove('show');
}
function renderAt(){
  const aq = atQuery(), g = currentGroup();
  const panel = $g('#grpAtPanel');
  if(!aq || !g){ closeAt(); return; }
  const q = aq.q.toLowerCase();
  let items = [{worker_id: '__all__', label: '所有人'}]
    .concat(g.members || []);
  items = items.filter(m => !q ||
    m.label.toLowerCase().includes(q) ||
    String(m.worker_id).toLowerCase().includes(q));
  if(!items.length){ closeAt(); return; }
  atState = {start: aq.start, items: items, idx: 0};
  panel.innerHTML = items.map((m, i) => {
    const picked = G_AT_PICKED.has(m.worker_id);
    const cls = (i === 0 ? 'active' : '') + (picked ? ' picked' : '');
    return '<button type="button" data-at="' + esc(m.worker_id) + '"' +
      (cls ? ' class="' + cls.trim() + '"' : '') + '>@' + esc(m.label) +
      '</button>';
  }).join('');
  panel.classList.add('show');
  panel.querySelectorAll('[data-at]').forEach(b =>
    b.onmousedown = ev => {
      ev.preventDefault();
      pickAt(b.getAttribute('data-at'));
    });
}
function pickAt(wid){
  if(!atState) return;
  const g = currentGroup(), inp = $g('#grpInput');
  let label, ids;
  if(wid === '__all__'){
    label = '所有人'; ids = g.member_ids || [];
  }else{
    const m = (g.members || []).find(x => x.worker_id === wid);
    if(!m){ closeAt(); return; }
    label = m.label; ids = [wid];
  }
  if(G_AT_PICKED.has(wid)){
    /* 再次点选 = 取消: 删掉输入框里该 @片段, 移出 mention */
    const sp = G_AT_SPANS[wid];
    if(sp){
      inp.value = inp.value.slice(0, sp.start) + inp.value.slice(sp.end);
      const d = sp.end - sp.start;
      Object.keys(G_AT_SPANS).forEach(k => {
        if(G_AT_SPANS[k].start >= sp.end){
          G_AT_SPANS[k].start -= d; G_AT_SPANS[k].end -= d;
        }
      });
      if(atState.start >= sp.end) atState.start -= d;
      else if(atState.start > sp.start) atState.start = sp.start;
      inp.setSelectionRange(sp.start, sp.start);
    }
    G_AT_PICKED.delete(wid);
    delete G_AT_SPANS[wid];
    ids.forEach(id => G_MENTIONS.delete(id));
  }else{
    const pos = inp.selectionStart == null ? inp.value.length
      : inp.selectionStart;
    const ins = '@' + label + ' ';
    inp.value = inp.value.slice(0, atState.start) + ins +
      inp.value.slice(pos);
    const start = atState.start, end = start + ins.length;
    Object.keys(G_AT_SPANS).forEach(k => {
      if(G_AT_SPANS[k].start >= atState.start){
        G_AT_SPANS[k].start += ins.length;
        G_AT_SPANS[k].end += ins.length;
      }
    });
    G_AT_SPANS[wid] = {start:start, end:end};
    atState.start = end;
    ids.forEach(id => G_MENTIONS.add(id));
    G_AT_PICKED.add(wid);
    inp.setSelectionRange(end, end);
  }
  $g('#grpAtPanel').querySelectorAll('[data-at]').forEach(b =>
    b.classList.toggle('picked',
      G_AT_PICKED.has(b.getAttribute('data-at'))));
  grpComposerSync(); inp.focus();
}
$g('#grpInput').addEventListener('input', renderAt);
$g('#grpInput').addEventListener('input', grpComposerSync);
document.addEventListener('click', ev => {
  if(!ev.target.closest('#grpAtPanel,#grpInput')) closeAt();
});
grpPlusMenu.querySelectorAll('[data-gplus]').forEach(b =>
  b.onclick = () => {
    const kind = b.getAttribute('data-gplus');
    const f = $g('#grpFile');
    f.removeAttribute('capture');
    if(kind === 'camera'){
      f.accept = 'image/*'; f.setAttribute('capture', 'environment');
    }else if(kind === 'photo') f.accept = 'image/*';
    else if(kind === 'video') f.accept = 'video/*';
    else f.removeAttribute('accept');
    f.click();
  });
$g('#grpFile').onchange = async ev => {
  for(const f of ev.target.files){
    try{ await uploadGroupFile(f); }
    catch(e){ gToast(e.message); }
  }
  ev.target.value = '';
};
const G_EMOJIS = ['😀','😄','😂','😊','😎','🤔','😅','😭','🥳','👍',
'👏','🙏','💪','🔥','✨','🎉','❤️','💯','✅','❌','⚠️','📌','🚀','👀'];
$g('#grpEmoji').innerHTML = G_EMOJIS.map(e =>
  '<button type="button" data-gemoji="' + e + '">' + e +
  '</button>').join('');
$g('#grpEmojiBtn').onclick = () => {
  grpPlusMenu.classList.remove('show');
  $g('#grpEmoji').classList.toggle('show');
};
/* 群聊麦克风听写: 与私聊同口径。Chrome 先浏览器听写，Edge/无
   SpeechRecognition 录音上传后台 whisper；只填输入框，不自动发送。 */
let gRecog = null, gRecorder = null, gRecStream = null;
let gRecogFallback = false;
function grpMicState(state){
  const b = $g('#grpMicBtn'), card = $g('#grpCard');
  b.classList.toggle('rec', state === 'rec');
  b.classList.toggle('busy', state === 'busy');
  b.setAttribute('aria-label', state === 'rec' ? '听写中，再点结束'
    : state === 'busy' ? '转写中' : '听写');
  card.classList.toggle('dictating', state === 'rec' || state === 'busy');
}
function fillGroupDictation(txt){
  if(!txt) return;
  const t = $g('#grpInput');
  t.value = (t.value ? t.value.replace(/\s+$/, '') : '') + txt;
  grpComposerSync(); renderAt();
}
function startGroupRecorder(){
  if(gRecorder){ gRecorder.stop(); return; }
  if(!navigator.mediaDevices || !window.MediaRecorder){
    gToast('当前浏览器不支持录音听写，请换 Chrome/Edge'); return;
  }
  gToast('正在请求麦克风权限…');
  navigator.mediaDevices.getUserMedia({audio:true}).then(stream => {
    gRecStream = stream;
    const mime = ['audio/webm;codecs=opus','audio/webm',
      'audio/mp4','audio/ogg'].find(m =>
      MediaRecorder.isTypeSupported(m)) || '';
    gRecorder = new MediaRecorder(stream,
      mime ? {mimeType:mime} : undefined);
    const chunks = [];
    gRecorder.ondataavailable = ev => {
      if(ev.data && ev.data.size) chunks.push(ev.data);
    };
    gRecorder.onstop = async () => {
      const type = gRecorder.mimeType || 'audio/webm';
      gRecorder = null;
      if(gRecStream) gRecStream.getTracks().forEach(t => t.stop());
      gRecStream = null;
      const blob = new Blob(chunks, {type:type});
      if(blob.size < 800){
        grpMicState(''); gToast('录音太短，没听清'); return;
      }
      grpMicState('busy'); gToast('录音完成，正在转写…');
      try{
        const ext = type.includes('mp4') ? 'm4a'
          : type.includes('ogg') ? 'ogg' : 'webm';
        const fd = new FormData();
        fd.append('file', blob, 'voice.' + ext);
        const res = await fetch('/admin/api/chats/transcribe',
          {method:'POST',
           headers:{'Authorization':'Bearer ' + SESSION}, body:fd});
        let data = {}; try{ data = await res.json(); }catch(e){}
        if(res.status === 401){
          localStorage.removeItem('musehub-admin-session');
          location.replace('/?login=1'); return;
        }
        if(!res.ok || !data.ok)
          throw new Error(data.detail || ('HTTP ' + res.status));
        if(data.text){ fillGroupDictation(data.text); gToast('听写完成'); }
        else gToast('没识别出内容，请再说一次');
      }catch(e){ gToast('转写失败：' + e.message); }
      grpMicState('');
    };
    gRecorder.start(); grpMicState('rec');
    gToast('正在录音，再点麦克风结束并转写');
  }).catch(e => {
    grpMicState('');
    gToast(e && e.name === 'NotAllowedError'
      ? '麦克风权限被拒，请在浏览器站点设置里允许麦克风'
      : '麦克风启动失败：' + (e.message || e.name || e));
  });
}
function startGroupSR(SR){
  gRecogFallback = false;
  gRecog = new SR();
  gRecog.lang = 'zh-CN'; gRecog.interimResults = true;
  gRecog.continuous = false;
  let got = false, base = $g('#grpInput').value;
  const watchdog = setTimeout(() => {
    if(!got && gRecog){
      gRecogFallback = true;
      try{ gRecog.abort(); }catch(e){}
      gToast('浏览器听写无响应，改用录音转写');
      setTimeout(() => {
        if(gRecogFallback){ gRecogFallback = false; gRecog = null;
          grpMicState(''); startGroupRecorder(); }
      }, 600);
    }
  }, 8000);
  gRecog.onstart = () => {
    grpMicState('rec'); gToast('正在聆听，再点麦克风结束');
  };
  gRecog.onresult = ev => {
    got = true;
    let interim = '', final = '';
    for(const r of ev.results){
      if(r.isFinal) final += r[0].transcript;
      else interim += r[0].transcript;
    }
    const t = $g('#grpInput');
    t.value = base + final + interim;
    if(final) base = t.value;
    grpComposerSync(); renderAt();
  };
  gRecog.onerror = ev => {
    clearTimeout(watchdog);
    const code = ev.error || '';
    if(['service-not-allowed','network','language-not-supported',
        'audio-capture'].includes(code)){
      gRecogFallback = true;
      gToast('浏览器听写不可用，改用录音转写');
      return;
    }
    gToast('听写失败：' + (SR_ERR[code] || code || '未知错误'));
  };
  gRecog.onend = () => {
    clearTimeout(watchdog); gRecog = null; grpMicState('');
    if(gRecogFallback){ gRecogFallback = false; startGroupRecorder(); }
  };
  try{ gRecog.start(); }catch(e){
    clearTimeout(watchdog); gRecog = null; grpMicState('');
    gToast('听写启动失败：' + e.message);
  }
}
$g('#grpMicBtn').onclick = () => {
  if(gRecog){ gRecog.stop(); return; }
  if(gRecorder){ gRecorder.stop(); return; }
  const SR = window.SpeechRecognition ||
    window.webkitSpeechRecognition;
  if(!SR || IS_EDGE) startGroupRecorder();
  else startGroupSR(SR);
};
document.addEventListener('click', async ev => {
  if(ev.target.closest('#grpSideClose')){ closeSide(false); return; }
  const retryBtn = ev.target.closest('[data-session-retry]');
  if(retryBtn){
    const g = currentGroup(); if(!g) return;
    retryBtn.disabled = true; retryBtn.textContent = '开通中…';
    try{
      await api('/admin/api/groups/' + g.id + '/sessions/' +
        encodeURIComponent(
          retryBtn.getAttribute('data-session-retry')) + '/retry',
        {method:'POST', body:'{}'});
      gToast('已重新开通专用旁聊');
      await loadGroups(true);
    }catch(e){ gToast(e.message); }
    return;
  }
  if(ev.target.closest('[data-close]') ||
     ev.target.id === 'grpModal') closeSheet();
  const emoji = ev.target.closest('[data-gemoji]');
  if(emoji){
    $g('#grpInput').value += emoji.getAttribute('data-gemoji');
    grpComposerSync(); $g('#grpInput').focus(); return;
  }
  const attDel = ev.target.closest('[data-att-del]');
  if(attDel){
    G_ATTACH.splice(Number(attDel.getAttribute('data-att-del')), 1);
    renderAttach(); return;
  }
  const gdl = ev.target.closest('[data-gdownload]');
  if(gdl){
    ev.preventDefault(); ev.stopPropagation();
    gdl.disabled = true;
    try{ await window.mhDownload(
        gdl.getAttribute('data-gdownload'),
        gdl.getAttribute('data-gname') || '');
      gToast('已开始下载');
    }catch(e){ gToast(e.message || '下载失败'); }
    gdl.disabled = false;
    return;
  }
  if(ev.target.closest('#grpLbDl')){
    const box = $g('#grpLightbox');
    try{ await window.mhDownload(box.dataset.dlUrl,
        box.dataset.dlName || '');
      gToast('已开始下载');
    }catch(e){ gToast(e.message || '下载失败'); }
    return;
  }
  const glb = ev.target.closest('[data-glb-video]');
  if(glb){
    ev.preventDefault(); ev.stopPropagation();
    const url = glb.getAttribute('data-glb-video');
    try{ gOpenLightbox('video', await gStreamUrl(url), url,
        glb.getAttribute('data-gname') || ''); }
    catch(e){ gToast('视频加载失败，请刷新后再试'); }
    return;
  }
  if(ev.target.id === 'grpLightbox'){
    gCloseLightbox();
    return;
  }
  const gopt = ev.target.closest('[data-gopt]');
  if(gopt && !gopt.disabled){
    const g = currentGroup(); if(!g) return;
    const wrap = gopt.closest('.grp-options');
    const buttons = wrap
      ? [...wrap.querySelectorAll('[data-gopt]')] : [gopt];
    buttons.forEach(b => {
      b.disabled = true;
      if(b === gopt) b.classList.add('picked');
    });
    try{
      const d = await api('/admin/api/groups/' + g.id + '/send',
        {method:'POST', body: JSON.stringify({
          text: gopt.getAttribute('data-gopt'),
          mentions: [], quote: '', attachments: []})});
      await loadGroups(true); scrollGroupBottom();
      if(d.commander)
        gToast('🎖 指挥官已自动派活 ' +
          d.mentions.length + ' 位');
    }catch(e){
      buttons.forEach(b => {
        b.disabled = false;
        b.classList.remove('picked');
      });
      gToast('发送失败：' + e.message);
    }
    return;
  }
  const resend = ev.target.closest('[data-gresend]');
  if(resend){
    const g = currentGroup();
    resend.disabled = true;
    try{
      const d = await api('/admin/api/groups/' + g.id + '/resend',
        {method:'POST', body: JSON.stringify({
          message_id: resend.getAttribute('data-gresend')})});
      gToast(d.detail || '已重发');
      setTimeout(() => loadGroups(true), 4000);
    }catch(e){ gToast(e.message); resend.disabled = false; }
    return;
  }
  const file = ev.target.closest('[data-gfile]');
  if(file){
    ev.preventDefault();
    const g = currentGroup();
    const stored = file.getAttribute('data-gfile');
    const rel = file.getAttribute('data-grel');
    const wid = file.getAttribute('data-gwid');
    const url = stored
      ? '/admin/api/groups/' + g.id + '/file/' +
        encodeURIComponent(stored)
      : (rel && wid
        ? '/admin/api/chats/' + encodeURIComponent(wid) +
          '/file?name=' + encodeURIComponent(rel)
        : '');
    if(!url){ gToast('文件取不到'); return; }
    try{ await window.mhDownload(url,
        file.getAttribute('data-gname') || '');
      gToast('已开始下载');
    }catch(e){ gToast(e.message || '下载失败'); }
    return;
  }
  const revAct = ev.target.closest('[data-review-action]');
  if(revAct){
    const gg = currentGroup(); if(!gg) return;
    revAct.disabled = true;
    try{
      await api('/admin/api/groups/' + gg.id + '/review/action',
        {method:'POST', body: JSON.stringify({
          action: revAct.getAttribute('data-review-action')})});
      await loadGroups(true); scrollGroupBottom();
      gToast('📝 评审已停止');
    }catch(e){ gToast(e.message); revAct.disabled = false; }
    return;
  }
  const cmdAct = ev.target.closest('[data-cmd-action]');
  if(cmdAct){
    const gg = currentGroup(); if(!gg) return;
    cmdAct.disabled = true;
    try{
      await api('/admin/api/groups/' + gg.id + '/commander/action',
        {method:'POST', body: JSON.stringify({
          action: cmdAct.getAttribute('data-cmd-action')})});
      await loadGroups(true); scrollGroupBottom();
      gToast('🎖 指挥官动作已执行');
    }catch(e){ gToast(e.message); cmdAct.disabled = false; }
    return;
  }
  const tog = ev.target.closest('[data-concl-toggle]');
  const del = ev.target.closest('[data-concl-del]');
  const dsp = ev.target.closest('[data-concl-dispatch]');
  const g = currentGroup();
  if(g && (tog || del || dsp)){
    if(dsp){
      const c = g.conclusions.find(x =>
        x.id === dsp.getAttribute('data-concl-dispatch'));
      dispatchSheet(c ? c.text : ''); return;
    }
    const cid = (tog || del).getAttribute(
      tog ? 'data-concl-toggle' : 'data-concl-del');
    const c = g.conclusions.find(x => x.id === cid);
    await api('/admin/api/groups/' + g.id + '/conclusions',
      {method:'POST', body: JSON.stringify(del
        ? {id:cid, delete:true}
        : {id:cid, status: c && c.status === 'done'
            ? 'todo' : 'done'})});
    await loadGroups(true); return;
  }
  if(ev.target.id === 'grpAddConcl'){
    openSheet('<h3>添加结论</h3>' +
      '<textarea id="sheetText" rows="3" placeholder="结论内容"></textarea>' +
      '<div class="row"><button data-close>取消</button>' +
      '<button class="primary" id="sheetConcl">添加</button></div>');
    $g('#sheetConcl').onclick = async () => {
      await api('/admin/api/groups/' + g.id + '/conclusions',
        {method:'POST', body: JSON.stringify({
          text: $g('#sheetText').value, status:'todo'})});
      closeSheet(); await loadGroups(true);
    };
  }
});
/* 长按/右键消息: 引用/复制/转发私聊/沉淀结论/转派单 */
function groupMenu(x, y, row){
  const menu = $g('#grpMenu');
  const text = row.getAttribute('data-text') || '';
  const hasDl = row.querySelector('[data-gdownload],[data-gfile]');
  menu.innerHTML =
    '<button data-gm="quote">引用</button>' +
    (hasDl ? '<button data-gm="download">下载</button>' : '') +
    '<button data-gm="copy">复制</button>' +
    '<button data-gm="forward">转发到私聊</button>' +
    '<button data-gm="concl">沉淀为结论</button>' +
    '<button data-gm="dispatch">转派单</button>';
  menu.style.left = Math.min(x, innerWidth - 190) + 'px';
  menu.style.top = Math.min(y, innerHeight - 260) + 'px';
  menu.classList.add('show');
  menu.querySelectorAll('[data-gm]').forEach(btn => {
    btn.onclick = async () => {
      menu.classList.remove('show');
      const kind = btn.getAttribute('data-gm');
      const g = currentGroup();
      if(kind === 'download'){
        const b = row.querySelector('[data-gdownload]');
        const f = row.querySelector('[data-gfile]');
        let url = b && b.getAttribute('data-gdownload');
        let name = (b && b.getAttribute('data-gname')) ||
          (f && f.getAttribute('data-gname')) || '';
        if(!url && f){
          const stored = f.getAttribute('data-gfile');
          const rel = f.getAttribute('data-grel');
          const wid = f.getAttribute('data-gwid');
          url = stored ? '/admin/api/groups/' + g.id + '/file/' +
              encodeURIComponent(stored)
            : (rel && wid ? '/admin/api/chats/' +
              encodeURIComponent(wid) + '/file?name=' +
              encodeURIComponent(rel) : '');
        }
        if(url) window.mhDownload(url, name)
          .then(() => gToast('已开始下载'))
          .catch(e => gToast(e.message || '下载失败'));
        else gToast('文件取不到');
      }else if(kind === 'quote'){
        G_QUOTE = text; renderQuote(); $g('#grpInput').focus();
      }else if(kind === 'copy'){
        navigator.clipboard.writeText(text)
          .then(() => gToast('已复制'));
      }else if(kind === 'concl'){
        await api('/admin/api/groups/' + g.id + '/conclusions',
          {method:'POST', body: JSON.stringify(
            {text:text, status:'todo'})});
        await loadGroups(true); gToast('已沉淀为待定结论');
      }else if(kind === 'dispatch'){
        dispatchSheet(text);
      }else if(kind === 'forward'){
        // 转发选指定旁聊 (owner 2026-12-18): 选成员后可选
        // 主会话 (默认) / 项目旁聊 / 群聊专用旁聊, 与私聊
        // 转发同口径; 旁聊列表取私聊摘要 side_chats。
        openSheet('<h3>转发到私聊</h3>' +
          '<div class="grp-sub">' + esc(text.slice(0,120)) + '</div>' +
          '<div class="grp-sub">选成员，再选会话（默认主会话）</div>' +
          '<div class="grp-pick">' + MEMBERS.map(m =>
            '<label><input type="radio" name="fwdTo" value="' +
            esc(m.worker_id) + '"> <span>' + esc(m.label) +
            '</span></label>').join('') + '</div>' +
          '<div id="fwdSessBox"></div>' +
          '<div class="row"><button data-close>取消</button>' +
          '<button class="primary" id="fwdOk">转发</button></div>');
        let fwdSides = {};
        const renderFwdSess = wid => {
          const box = $g('#fwdSessBox');
          if(!box) return;
          const sides = (fwdSides[wid] || [])
            .filter(s => s && s.session_id && !s.archived);
          box.innerHTML =
            '<div class="grp-sub">转发到会话</div>' +
            '<div class="grp-pick grp-fwd-sess">' +
            '<label><input type="radio" name="fwdSess" value="" ' +
            'checked> <span>主会话（默认）</span></label>' +
            sides.map(s => {
              const t = s.title || s.official_title ||
                s.session_id;
              const tag = String(t).startsWith('群聊：')
                ? '群聊专用'
                : (String(t).startsWith('项目：')
                  ? '项目旁聊' : '旁聊');
              return '<label><input type="radio" name="fwdSess" ' +
                'value="' + esc(s.session_id) + '"> <span>旁聊：' +
                esc(t) + ' · ' + tag + '</span></label>';
            }).join('') + '</div>' +
            (sides.length ? '' :
              '<div class="grp-sub">该成员暂无旁聊可选，' +
              '将转发主会话。</div>');
        };
        api('/admin/api/chats').then(d => {
          (d.workers || []).forEach(w => {
            fwdSides[String(w.worker_id)] =
              w.side_chats || [];
          });
          const sel = $g('#grpSheet').querySelector(
            'input[name="fwdTo"]:checked');
          if(sel) renderFwdSess(sel.value);
        }).catch(() => {});
        $g('#grpSheet').querySelectorAll(
          'input[name="fwdTo"]').forEach(r => {
          r.onchange = () => renderFwdSess(r.value);
        });
        $g('#fwdOk').onclick = async () => {
          const sel = $g('#grpSheet').querySelector(
            'input[name="fwdTo"]:checked');
          if(!sel){ gToast('选一位成员'); return; }
          const sess = $g('#grpSheet').querySelector(
            'input[name="fwdSess"]:checked');
          const body = {
            message: '群聊转发：' + text,
            idempotency_key: 'ui-gfwd-' + Date.now()
              .toString(36) + '-' +
              Math.random().toString(36).slice(2,10)};
          if(sess && sess.value) body.session_id = sess.value;
          try{
            await api('/admin/api/chats/' +
              encodeURIComponent(sel.value) + '/send',
              {method:'POST', body: JSON.stringify(body)});
            closeSheet();
            gToast(sess && sess.value
              ? '已转发到指定旁聊' : '已转发到私聊主会话');
          }catch(e){ gToast('转发失败：' + e.message); }
        };
      }
    };
  });
}
document.addEventListener('contextmenu', ev => {
  const row = ev.target.closest('.grp-row');
  if(row){
    ev.preventDefault();
    groupMenu(ev.clientX, ev.clientY, row);
  }
});
document.addEventListener('click', ev => {
  if(!ev.target.closest('#grpMenu'))
    $g('#grpMenu').classList.remove('show');
});
/* 键盘贴合 + 输入区置底 (与私聊 fitViewport 同口径)。 */
function fitGroupViewport(){
  const root = $g('#grpRoot');
  if(root) root.style.height = '100%';
}
window.addEventListener('resize', fitGroupViewport);
if(window.visualViewport){
  window.visualViewport.addEventListener(
    'resize', fitGroupViewport);
  window.visualViewport.addEventListener(
    'scroll', fitGroupViewport);
}
$g('#grpInput').addEventListener('focus', () => {
  setTimeout(fitGroupViewport, 80);
  setTimeout(fitGroupViewport, 320);
});
$g('#grpInput').addEventListener('blur', () => {
  setTimeout(fitGroupViewport, 80);
});
fitGroupViewport();
loadGroups(false).then(() => {
  const q = new URLSearchParams(location.search);
  if(q.get('group') && currentGroup() && window.openGroupChat)
    openGroupChat(q.get('group'));
}).catch(e => gToast('群聊加载失败：' + e.message));
setInterval(() => {
  if(document.hidden) return;
  /* 贴底/锚点由 renderGroupChat 按 G_STICK 处理, PC 首屏
     没点过群 (无 show-chat) 也要贴底; 无变化签名跳过
     重渲染, 不再每 5 秒重建视频。 */
  loadGroups(true).catch(() => {});
}, 5000);
/* 用户滚动意图: 上翻关贴底, 回到底开贴底 (同私聊)。 */
(function(){
  const box = $g('#grpMsgs');
  if(!box) return;
  box.addEventListener('wheel', ev => {
    if(ev.deltaY < 0) G_STICK = false;
  }, {passive:true});
  let touchY = null;
  box.addEventListener('touchstart', ev => {
    touchY = ev.touches[0].clientY;
  }, {passive:true});
  box.addEventListener('touchmove', ev => {
    if(touchY !== null && ev.touches[0].clientY > touchY + 6)
      G_STICK = false;
  }, {passive:true});
  box.addEventListener('keydown', ev => {
    if(['ArrowUp','PageUp','Home'].includes(ev.key))
      G_STICK = false;
  });
  box.addEventListener('scroll', () => {
    const movedUp = box.scrollTop < G_LAST_SCROLL - 4;
    G_LAST_SCROLL = box.scrollTop;
    if(Date.now() < G_SUPPRESS_UNTIL){
      if(movedUp && gDistBottom(box) > 160) G_STICK = false;
      updateGroupPill();
      return;
    }
    const dist = gDistBottom(box);
    if(dist < 80) G_STICK = true;
    else if(dist > 160 && movedUp) G_STICK = false;
    updateGroupPill();
  }, {passive:true});
  const pill = $g('#grpNewPill');
  if(pill) pill.addEventListener('click', () => {
    scrollGroupBottom();
    const g = currentGroup();
    if(g && g.unread){
      g.unread = 0; if(window.syncNativeGroups) syncNativeGroups(GROUPS);
      api('/admin/api/groups/' + g.id + '/mark-read',
        {method:'POST', body:'{}'}).catch(() => {});
    }
  });
})();

"""

