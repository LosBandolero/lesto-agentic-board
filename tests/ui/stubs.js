// Browser stand-ins for the UI logic tests (tests/test_ui_logic.py, TKT-130). The entry module imports this
// first, so the page module's top level (event wiring, matchMedia, the startup fetch) runs harmlessly in a
// bare JS shell: jsc -m, node or qjs --module. Globals are defined as properties because node already has
// some of them (navigator, fetch, setInterval), some as getters a plain assignment can't replace.
const dummy = new Proxy(function () {}, {
  get: (t, k) => k === Symbol.iterator ? function* () {} : k === Symbol.toPrimitive ? () => '' : k === 'then' ? undefined : dummy,
  set: () => true, apply: () => dummy,
});
const define = (name, value) => Object.defineProperty(globalThis, name, { value, writable: true, configurable: true, enumerable: true });
define('window', globalThis);
define('document', dummy);
define('navigator', {});
define('location', { hash: '' });
define('addEventListener', () => {});
define('matchMedia', () => ({ matches: false, addEventListener() {} }));
define('localStorage', { getItem: () => null, setItem() {}, removeItem() {} });
define('fetch', () => new Promise(() => {}));
define('setInterval', () => 0);
define('LESTO_TEST', true);  // static/boot.js: the tests drive its watchdog themselves
define('requestAnimationFrame', () => 0);
define('cancelAnimationFrame', () => {});
// jsc and qjs have a global print(); node only has console.log.
if (typeof globalThis.print === 'undefined') define('print', (...a) => console.log(...a));
// jsc has no console (node and qjs do). Without one, code that logs threw a TypeError in jsc only, and took another
// path there than on Linux (TKT-261: alertErr). Errors go to stderr, which the harness shows when a run fails.
if (typeof globalThis.console === 'undefined') {
  const toErr = (/** @type {unknown[]} */ ...a) => (globalThis.printErr || globalThis.print)(...a);
  define('console', { log: (/** @type {unknown[]} */ ...a) => globalThis.print(...a), error: toErr, warn: toErr, info: toErr, debug: toErr });
}
// node ends a run with exit 1 on a promise rejection nobody handled; jsc carries on and exits 0, so a test that
// leaves one behind passed on macOS and failed on Linux (TKT-261). Say so in jsc too: run_js fails on this line.
if (typeof globalThis.setUnhandledRejectionCallback === 'function') {
  globalThis.setUnhandledRejectionCallback((/** @type {unknown} */ _promise, /** @type {unknown} */ reason) =>
    globalThis.print(`UNHANDLED REJECTION: ${reason}`));
}
