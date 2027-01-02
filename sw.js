// 홈 화면 앱(PWA)용 서비스워커
// · 같은 사이트의 화면 파일만 저장하고, 항상 "새 버전 먼저" 받아옵니다(인터넷이 끊기면 저장본 사용).
// · 구글 서버(script.google.com) 등 외부 요청은 건드리지 않으므로 실시간 현황·공지·로그는 그대로 동작합니다.
// · cafeteria-menu.json(구내식당 주간 식단)은 network-first — 항상 새 식단을 먼저 받고, 실패하면 캐시본 사용.
// · admin.html(관리자 화면)과 /push/ 아래(OneSignal 전용 워커 OneSignalSDKWorker.js 영역)는 저장·개입하지 않습니다.
const CACHE = 'yuhan-guide-v5';   // 화면(index.html·en.html)을 새로 올릴 때마다 숫자를 올려 예전 저장본을 지웁니다
self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE)
    .then(c => c.addAll(['./', './index.html', './manifest.json', './logo.png']).catch(() => {}))
    .then(() => caches.open(CACHE).then(c => c.add('./cafeteria-menu.json')).catch(() => {}))
    .then(() => self.skipWaiting()));
});
self.addEventListener('activate', e => {
  e.waitUntil(caches.keys()
    .then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET' || url.origin !== location.origin) return;
  if (url.pathname.endsWith('/admin.html')) return;   // 관리자 화면은 저장하지 않음
  if (url.pathname.indexOf('/push/') !== -1) return;  // OneSignal 전용 워커 스코프(/2026-Yuhan-Guide/push/)는 이 워커가 건드리지 않음
  // 구내식당 식단 JSON: network-first, 실패 시 캐시본만 폴백(index.html 로 대신하지 않음)
  if (url.pathname.endsWith('/cafeteria-menu.json')) {
    e.respondWith(
      fetch(e.request).then(r => {
        if (r.ok) { const copy = r.clone(); caches.open(CACHE).then(c => c.put(e.request, copy)); }
        return r;
      }).catch(() => caches.match(e.request))
    );
    return;
  }
  e.respondWith(
    fetch(e.request).then(r => {
      if (r.ok) { const copy = r.clone(); caches.open(CACHE).then(c => c.put(e.request, copy)); }
      return r;
    }).catch(() => caches.match(e.request).then(m => m || caches.match('./index.html')))
  );
});
