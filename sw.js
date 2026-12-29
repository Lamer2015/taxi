/* Такси Рождествено — service worker (v155): network-only fetch + FCM web-push в фоне; версия кэша и очистка старых кэшей */
var CACHE_PREFIX='taxi-rozhdestveno-';
var CACHE_NAME='taxi-rozhdestveno-v155';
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
self.addEventListener('install',function(e){self.skipWaiting();});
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
self.addEventListener('fetch',function(e){
 if(e.request.method!=='GET')return;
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
