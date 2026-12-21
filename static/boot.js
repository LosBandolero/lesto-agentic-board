// @ts-check
// Load watchdog for the web app (TKT-165). A classic script, loaded before the app's module graph, so it runs
// even when a module fails to load. If any of the modules 404s or throws (a deploy in progress, a network blip,
// a cached partial update), the browser shows a blank page and the app's own update poll never starts. This
// script notices and says so, then reloads with a cache-busting URL a few times so a tab left open during a
// deploy recovers on its own.
//
// It never draws anything while the app loads normally: js/main.js calls LestoBoot.started() at the end of its top
// level, which also drops the retry parameter from the address bar.
// CSP: served from 'self' like the rest; the message is built with DOM calls and styled through the CSSOM.
'use strict';

const LestoBoot = {
  /** Query parameter carrying the attempt number of an automatic reload. */
  PARAM: 'lesto-retry',
  /** Seconds to wait before automatic reload n (1-based); its length is the retry limit. */
  DELAYS: [2, 4, 8, 15, 30],
  /** Show the message if the app hasn't started this long after the page began loading (a stalled fetch). */
  STALL_MS: 15000,
  /** This page's watch() controller (none under the UI tests). any: it is what watch() returns. @type {any} */
  boot: null,

  /** Called by js/main.js once its top level has run. */
  started() { if (LestoBoot.boot) LestoBoot.boot.started(); },

  /** The attempt number in a query string ('' or '?a=1&lesto-retry=2'), 0 when absent or not a number.
   * @param {string} search */
  attempt(search) {
    const m = new RegExp('[?&]' + LestoBoot.PARAM + '=(\\d+)').exec(search || '');
    return m ? Math.min(+m[1], 99) : 0;
  },

  /** `href` with the attempt number set to `n` plus a fresh cache-busting stamp; `n` 0 removes both. The hash
   * (the open project) is kept.
   * @param {string} href @param {number} n @param {number} [stamp] */
  withAttempt(href, n, stamp) {
    const hashAt = href.indexOf('#'), hash = hashAt < 0 ? '' : href.slice(hashAt);
    const base = hashAt < 0 ? href : href.slice(0, hashAt), qAt = base.indexOf('?');
    const path = qAt < 0 ? base : base.slice(0, qAt);
    const kept = (qAt < 0 ? '' : base.slice(qAt + 1)).split('&')
      .filter(p => p && p.split('=')[0] !== LestoBoot.PARAM && p.split('=')[0] !== LestoBoot.PARAM + '-t');
    if (n > 0) kept.push(LestoBoot.PARAM + '=' + n, LestoBoot.PARAM + '-t=' + (stamp ?? Date.now()));
    return path + (kept.length ? '?' + kept.join('&') : '') + hash;
  },

  /** What to do after a failed load on attempt `n` (0 = the first load): { delay (s), next } to retry, or null
   * once the retries are used up.
   * @param {number} n */
  plan(n) {
    return n < LestoBoot.DELAYS.length ? { delay: LestoBoot.DELAYS[n], next: n + 1 } : null;
  },

  /** The message box's text for a plan from plan(). @param {{ delay: number } | null} p */
  text(p) {
    return p ? 'Lesto couldn’t load. Retrying…' : 'Lesto couldn’t load. Check that the server is running, then reload.';
  },

  /** Watch this page load. `win` is the window (or a stand-in in tests); returns the controller.
   * @param {any} win  any: the browser window, or a plain stand-in object in tests */
  watch(win) {
    const doc = win.document;
    /** @type {{ started: boolean, failed: boolean, box: HTMLElement | null, retry: ReturnType<typeof setTimeout> | 0, stall: ReturnType<typeof setTimeout> | 0 }} */
    const st = { started: false, failed: false, box: null, retry: 0, stall: 0 };
    const reloadTo = (/** @type {number} */ n) => win.location.replace(LestoBoot.withAttempt(win.location.href, n));
    const show = () => {
      const p = LestoBoot.plan(LestoBoot.attempt(win.location.search));
      if (!st.box) {
        const box = doc.createElement('div'), msg = doc.createElement('span'), btn = doc.createElement('button');
        box.id = 'bootFail'; box.setAttribute('role', 'alert');
        box.style.cssText = 'position:fixed;left:0;right:0;top:0;z-index:2147483647;display:flex;gap:12px;align-items:center;'
          + 'justify-content:center;flex-wrap:wrap;padding:14px 16px;background:#2a1d0a;color:#ffd58a;'
          + 'font:15px/1.4 system-ui,-apple-system,sans-serif;border-bottom:1px solid #ffb224';
        btn.type = 'button'; btn.textContent = 'Reload';
        btn.style.cssText = 'min-height:44px;padding:0 18px;font:inherit;font-weight:600;border-radius:8px;'
          + 'border:1px solid #ffb224;background:#ffb224;color:#0b0b0c;cursor:pointer';
        btn.addEventListener('click', () => reloadTo(1));
        box.append(msg, btn);
        (doc.body || doc.documentElement).append(box);
        st.box = box;
      }
      /** @type {Node} */ (/** @type {HTMLElement} */ (st.box).firstChild).textContent = LestoBoot.text(p);  // set above; its first child is the message
      if (p && !st.retry) st.retry = win.setTimeout(() => reloadTo(p.next), p.delay * 1000);
    };
    const ctl = {
      state: st,
      /** The app's top level ran to the end: nothing to show, and the address bar loses the retry parameter. */
      started() {
        st.started = true;
        win.clearTimeout(st.stall); win.clearTimeout(st.retry); st.retry = 0;
        if (st.box) { st.box.remove(); st.box = null; }
        if (LestoBoot.attempt(win.location.search) && win.history?.replaceState) {
          try { win.history.replaceState(win.history.state, '', LestoBoot.withAttempt(win.location.href, 0)); } catch (e) { /* keep it */ }
        }
      },
      /** The module graph failed, or the page finished parsing without the app starting. */
      failed() {
        if (st.started || st.failed) return;
        st.failed = true;
        win.clearTimeout(st.stall);
        show();
      },
    };
    // A module that can't be fetched fires `error` on its <script> (resource errors don't bubble: capture them).
    // any: error events of every kind come here; only a module <script>'s failure counts (checked below)
    win.addEventListener('error', (/** @type {any} */ e) => {
      const t = e && e.target;
      if (t && t.tagName === 'SCRIPT' && t.type === 'module') ctl.failed();
    }, true);
    // Module scripts run before DOMContentLoaded, so by then the app has started or never will (a module threw).
    doc.addEventListener('DOMContentLoaded', () => win.setTimeout(() => { if (!st.started) ctl.failed(); }, 0));
    st.stall = win.setTimeout(() => { if (!st.started) ctl.failed(); }, LestoBoot.STALL_MS);
    return ctl;
  },
};

// any (twice): page-wide globals this script sets and the UI test stubs set, which the checker can't know
/** @type {any} */ (globalThis).LestoBoot = LestoBoot;
// The UI tests import this file with stand-ins for the browser; they drive watch() themselves.
if (!(/** @type {any} */ (globalThis).LESTO_TEST)) LestoBoot.boot = LestoBoot.watch(window);
