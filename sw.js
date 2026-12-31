/* Такси Рождествено — service worker (v156, APP_V=156): версия кэша = релиз (taxi-rozhdestveno-v156);
   навигация — network-first с офлайн-фоллбэком на закэшированный index (./), остальные GET — network-only;
   FCM web-push в фоне; очистка старых кэшей приложения в activate. */
var APP_V=156;
var CACHE_PREFIX='taxi-rozhdestveno-';
var CACHE_NAME='taxi-rozhdestveno-v156'; /* = CACHE_PREFIX+'v'+APP_V; при смене релиза менять синхронно с APP_V (проверяет test_sw_v153.js) */
try{
 importScripts('https://www.gstatic.com/firebasejs/9.23.0/firebase-app-compat.js');
 importScripts('https://www.gstatic.com/firebasejs/9.23.0/firebase-messaging-compat.js');
 firebase.initializeApp({apiKey:'AIzaSyA3J1C0f3P1_JYPXYOV7VdFDQj8gKAxCm4',appId:'1:494671943271:web:c02c5a26f8253ac42526c2',authDomain:'taxi-rozhdestveno.firebaseapp.com',databaseURL:'https://taxi-rozhdestveno-default-rtdb.europe-west1.firebasedatabase.app',messagingSenderId:'494671943271',projectId:'taxi-rozhdestveno',storageBucket:'taxi-rozhdestveno.firebasestorage.app'});
 var messaging=firebase.messaging();
 messaging.onBackgroundMessage(function(payload){
  var d=(payload&&payload.data)||{};var n=(payload&&payload.notification)||{};
  var title=d.title||n.title||'Такси Рождествено';
  var body=d.body||n.body||'';
  self.registration.showNotification(title,{body:body,tag:'taxi-order',renotify:true,vibrate:[120,80,120],data:{url:'./',orderId:d.orderId||''}});
 });
}catch(e){}
self.addEventListener('install',function(e){
 var cacheIndex=Promise.resolve();
 try{
  if(typeof caches!=='undefined'&&caches&&typeof caches.open==='function'){
   cacheIndex=caches.open(CACHE_NAME).then(function(c){return c.add(new Request('./',{cache:'reload'}));}).catch(function(){});
  }
 }catch(e1){cacheIndex=Promise.resolve();}
 try{if(e&&typeof e.waitUntil==='function')e.waitUntil(cacheIndex);}catch(e2){}
 try{self.skipWaiting();}catch(e3){}
});
self.addEventListener('activate',function(e){
 var cleanup=Promise.resolve();
 try{
  if(typeof caches!=='undefined'&&caches&&typeof caches.keys==='function'){
   cleanup=caches.keys().then(function(keys){
    return Promise.all((keys||[]).filter(function(k){return k&&k!==CACHE_NAME&&k.indexOf(CACHE_PREFIX)===0;}).map(function(k){return caches.delete(k);}));
   });
  }
 }catch(e2){}
 e.waitUntil(cleanup.then(function(){return self.clients.claim();},function(){return self.clients.claim();}));
});
/* v156-fix12 (AUD-43): офлайн-фоллбэк для навигации — закэшированный index (./) или понятный 503, если кэша нет. */
function offlineIndexFallback(){
 var cached=null;
 try{
  if(typeof caches!=='undefined'&&caches&&typeof caches.match==='function')cached=caches.match('./');
 }catch(e1){cached=null;}
 return Promise.resolve(cached).catch(function(){return null;}).then(function(r){
  return r||new Response('Нет сети — откройте приложение позже',{status:503,headers:{'Content-Type':'text/plain; charset=utf-8'}});
 });
}
self.addEventListener('fetch',function(e){
 if(e.request.method!=='GET')return;
 if(e.request.mode==='navigate'||e.request.destination==='document'){
  e.respondWith(fetch(e.request).catch(offlineIndexFallback));
  return;
 }
 e.respondWith(fetch(e.request));
});
self.addEventListener('notificationclick',function(e){
 e.notification.close();
 var data=(e.notification&&e.notification.data)||{};
 var target=data.url||'./';
 e.waitUntil(self.clients.matchAll({type:'window',includeUncontrolled:true}).then(function(list){
  for(var i=0;i<list.length;i++){var c=list[i];if(c.url&&c.url.indexOf(self.registration.scope)===0){return c.focus();}}
  return self.clients.openWindow(target);
 }));
});
