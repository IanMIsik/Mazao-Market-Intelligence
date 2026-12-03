// Reports how long this page is open and being used, to the site owner's usage page (POST /usage/ping).
// Every 30 s while the tab is visible, and when it is hidden or closed, it sends how many seconds the tab
// was visible and how many of those the visitor did something (mouse, key, scroll, touch within 60 s).
// Nothing else is sent: not the address query, not what was typed.
(function () {
  if (!window.fetch || /^\/(login|logout|admin|usage)/.test(location.pathname)) return;
  var TICK = 30000, IDLE_AFTER = 60000;
  var visibleMs = 0, activeMs = 0, last = Date.now(), lastInput = Date.now(), wasVisible = isVisible();

  function isVisible() { return document.visibilityState === 'visible'; }

  // Adds the time since the last call to the totals, counted as visible if the tab WAS visible then
  // (when it is hidden, the event fires after the fact, so the state it reports is already the new one).
  function account() {
    var now = Date.now(), dt = Math.min(now - last, 90000);
    last = now;
    if (wasVisible) {
      visibleMs += dt;
      if (now - lastInput < IDLE_AFTER) activeMs += dt;
    }
    wasVisible = isVisible();
  }

  function send() {
    account();
    var v = Math.round(visibleMs / 1000), a = Math.round(activeMs / 1000);
    if (v < 1) return;
    visibleMs = 0; activeMs = 0;
    var body = JSON.stringify({ p: location.pathname, v: v, a: a });
    try {
      if (navigator.sendBeacon && navigator.sendBeacon('/usage/ping', new Blob([body], { type: 'application/json' }))) return;
    } catch (e) { /* fall through to fetch */ }
    try { fetch('/usage/ping', { method: 'POST', body: body, headers: { 'Content-Type': 'application/json' }, keepalive: true, credentials: 'same-origin' }); } catch (e) { /* never break the page */ }
  }

  ['mousemove', 'keydown', 'scroll', 'touchstart', 'click'].forEach(function (name) {
    window.addEventListener(name, function () { lastInput = Date.now(); }, { passive: true, capture: true });
  });
  document.addEventListener('visibilitychange', send);
  window.addEventListener('pagehide', send);
  setInterval(send, TICK);
})();
