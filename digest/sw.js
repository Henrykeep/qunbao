const C="qunbao-v0.44.349",MAXC=40;
/* 离线缓存只留最近 MAXC 条（消息按群/分页各一条，不限会越积越多） */
/* 核心页（首页壳/状态/摘要/群列表）永远不被挤掉：逛了很多群后断网，首页和今日仍在；只淘汰最旧的群消息分页 */
const CORE=p=>p==="/"||p==="/icon.png"||p==="/manifest.json"||p.startsWith("/api/state")||p.startsWith("/api/digest")||p==="/api/chats";
const core=u=>CORE(new URL(u).pathname);
/* 哪些 GET 走离线缓存：核心页 + 群消息分页/群简报（只此一处，淘汰与拦截共用） */
const cached=p=>CORE(p)||p.startsWith("/api/messages")||p==="/api/chat_brief";
const put=(r,res)=>caches.open(C).then(c=>c.put(r,res).then(()=>c.keys()).then(ks=>{const old=ks.filter(k=>!core(k.url));return Promise.all(old.slice(0,Math.max(0,old.length-MAXC)).map(k=>c.delete(k)))}));
/* 连不上服务器时返回的缓存副本打上标记，页面据此提示「显示的是旧内容」（手机有网但服务器挂了也算） */
const stale=m=>{const h=new Headers(m.headers);h.set("X-From-Cache","1");return m.blob().then(b=>new Response(b,{status:m.status,headers:h}))};
self.addEventListener("install",e=>{self.skipWaiting()});
self.addEventListener("activate",e=>{e.waitUntil(caches.keys().then(ks=>Promise.all(ks.filter(k=>k!==C).map(k=>caches.delete(k)))).then(()=>self.clients.claim()))});
self.addEventListener("fetch",e=>{
  const r=e.request,u=new URL(r.url);
  if(r.method!=="GET"||u.origin!==location.origin)return;
  if(!cached(u.pathname))return;
  const back=res=>caches.match(r).then(m=>m?stale(m):res||new Response("离线且无缓存",{status:503}));  // 没网/服务器重启（网关返回 5xx）都退回缓存副本，没有缓存才原样给错误
  /* 会话过期时 / 会 303 到登录页：被重定向的响应不缓存，免得登录页被当成首页存下 */
  e.respondWith(fetch(r).then(res=>{if(res.ok&&res.status===200&&!res.redirected){e.waitUntil(put(r,res.clone()))}return res.status>=500?back(res):res}).catch(()=>back()));
});
/* Web Push：服务器发来的通知。iOS 要求每条推送都必须弹出通知，不能静默 */
self.addEventListener("push",e=>{
  let d={};try{d=e.data?e.data.json():{}}catch(_){d={body:e.data?e.data.text():""}}
  /* 载荷是 null/数字/字符串时当作正文，别因读属性抛错而漏弹（iOS 漏弹会被撤销推送权限） */
  if(!d||typeof d!=="object")d={body:d==null?"":String(d)};
  const opt={body:d.body||"",icon:"/icon.png",badge:"/icon.png",data:{url:d.url||"/"}};
  if(d.tag){opt.tag=d.tag;opt.renotify=true}
  const jobs=[self.registration.showNotification(d.title||"群报",opt)];
  // 主屏幕图标角标 = 未完成待办数
  if(typeof d.badge==="number"&&self.navigator&&self.navigator.setAppBadge)
    jobs.push((d.badge>0?self.navigator.setAppBadge(d.badge):self.navigator.clearAppBadge()).catch(()=>{}));
  e.waitUntil(Promise.all(jobs));
});
/* 点通知：已经开着群报就切过去并定位到那件待办 / 那个群；没开就打开 */
self.addEventListener("notificationclick",e=>{
  e.notification.close();
  /* 推送里的网址只认本站：被塞进外站地址时退回首页，不跟着跳出去 */
  let u=new URL((e.notification.data&&e.notification.data.url)||"/",self.location.origin);if(u.origin!==self.location.origin)u=new URL("/",self.location.origin);
  const url=u.href;
  e.waitUntil(self.clients.matchAll({type:"window",includeUncontrolled:true}).then(ws=>{
    const w=ws.find(x=>new URL(x.url).origin===self.location.origin);
    if(w){w.postMessage({type:"qb-nav",url});return w.focus().catch(()=>{})}
    return self.clients.openWindow(url);
  }));
});
/* 浏览器换了推送订阅（过期/被系统轮换）：用同一把公钥重订并交给服务器，旧订阅自然失效，不用用户重新开通知 */
self.addEventListener("pushsubscriptionchange",e=>{
  e.waitUntil((async()=>{
    const old=e.oldSubscription,key=old&&old.options&&old.options.applicationServerKey;
    const sub=e.newSubscription||(key&&await self.registration.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:key}));
    if(!sub)return;
    await fetch("/api/push/sub",{method:"POST",credentials:"same-origin",headers:{"Content-Type":"application/json"},body:JSON.stringify({sub:sub.toJSON()})});
    if(old&&old.endpoint&&old.endpoint!==sub.endpoint)await fetch("/api/push/sub",{method:"POST",credentials:"same-origin",headers:{"Content-Type":"application/json"},body:JSON.stringify({remove:true,sub:{endpoint:old.endpoint}})});
  })().catch(()=>{}));
});
