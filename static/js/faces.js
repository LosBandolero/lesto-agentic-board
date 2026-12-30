// @ts-check
// Avatars and drawn faces (TKT-131, ADR-0011): initials, generated portraits in a shared SVG sprite, photos,
// and the person cards built from them. Moved verbatim from app.js.
import { state } from './state.js';
import { esc, initials, FINE, isActive, isFinished, statusLabel } from './util.js';
import { KEYS, prefGet } from './settings.js';
import { personIn, personOf, roleOf, lookOf, photoOf } from './people.js';
/** @typedef {import('../../types/api').People} People */
/** @typedef {import('../../types/ui').Role} Role @typedef {import('../../types/ui').FaceTraits} FaceTraits */
/** @typedef {import('../../types/ui').Avatar} Avatar */

// Avatars (TKT-20, TKT-26): initials that stay unique (senior-developer-a/-b -> SDa/SDb; otherwise three
// initials, then numbers) for text and the filter list, plus a drawn face per person. The face's role
// (shirt colour + badge) is read from the name; skin, hair, glasses, beard and backdrop come from a hash
// of the name, and teammates with the same role are nudged apart so they never look alike.
const AVATAR_COLORS = ['#2563eb', '#7c3aed', '#db2777', '#c2410c', '#15803d', '#0f766e', '#0369a1', '#a16207', '#4f46e5', '#dc2626'];
const FACE_SKIN = ['#f3d5c0', '#e6b897', '#cf9670', '#ae7650', '#87573a', '#5c3b28'];
const FACE_HAIR = ['#17120f', '#241812', '#33231a', '#4a3121', '#6a4428', '#8e3b1f', '#b98a4e', '#d8bd86', '#8d8f93'];
const FACE_EYES = ['#4a2e1a', '#6b4423', '#7d6a3a', '#3f6b8a', '#4f7a52', '#6b7280'];
const FACE_BG = ['#5b7fa6', '#7a6a9c', '#9c6a7d', '#a8785a', '#6f8f6a', '#4f8a86', '#62788f', '#a08b55', '#6c6f9e', '#8f5f5f'];
const FACE_STYLES = ['short', 'side', 'bun', 'long', 'curly', 'buzz', 'pony', 'bald'];

/** @type {Record<string, string>} */
const FACE_GLYPH = {  // 12x12 white strokes for the corner badge
  'qa': '<circle cx="5" cy="5" r="3.2"/><path d="M7.4 7.4 10.5 10.5"/>',
  'qa-auto': '<circle cx="6" cy="6" r="3.4" stroke-dasharray="1.6 1.07" stroke-width="2.4"/><circle cx="6" cy="6" r="1.1"/>',
  'front': '<path d="M4 3 1.5 6 4 9M8 3l2.5 3L8 9"/>',
  'back': '<rect x="2" y="2" width="8" height="3.2" rx=".8"/><rect x="2" y="6.8" width="8" height="3.2" rx=".8"/>',
  'full': '<path d="M6 1.8 10.5 4 6 6.2 1.5 4zM1.5 6.6 6 8.8l4.5-2.2M1.5 9 6 11.2 10.5 9"/>',
  'ba': '<path d="M2.5 10V7M6 10V3M9.5 10V5.5"/>',
  'owner': '<rect x="1.8" y="4" width="8.4" height="6" rx="1"/><path d="M4.5 4V2.6h3V4"/>',
  'pm': '<rect x="2" y="2" width="8" height="8.5" rx="1"/><path d="M4 6.4l1.5 1.5L8.2 5"/>',
  'design': '<path d="M2.5 9.5 8.5 3.5l1 1-6 6H2.5z"/>',
  'arch': '<path d="M3 10.5 6 2.5l3 8M4 8h4"/>',
  'sre': '<path d="M1 6.5h2.4L5 3l2 6.5 1.5-3H11"/>',
  'dba': '<ellipse cx="6" cy="3.4" rx="3.6" ry="1.4"/><path d="M2.4 3.4v5.2c0 .8 1.6 1.4 3.6 1.4s3.6-.6 3.6-1.4V3.4"/>',
  'dev': '<path d="M2 3.5 4.8 6 2 8.5M6.2 9.2h3.8"/>',
  'ai': '<path d="M6 1.5 7.1 4.9 10.5 6 7.1 7.1 6 10.5 4.9 7.1 1.5 6 4.9 4.9z"/>',
};
/** @param {string} n */
function nameHash(n) { let h = 0; for (const ch of n) h = (h * 31 + /** @type {number} */ (ch.codePointAt(0))) >>> 0; return h; }
/** @param {string} s */
function faceHash(s) {  // FNV-1a + murmur finaliser: well-spread bits for picking traits
  let h = 2166136261; for (const ch of s) { h ^= /** @type {number} */ (ch.codePointAt(0)); h = Math.imul(h, 16777619); }
  h ^= h >>> 16; h = Math.imul(h, 0x85ebca6b); h ^= h >>> 13; h = Math.imul(h, 0xc2b2ae35); h ^= h >>> 16;
  return h >>> 0;
}

/** @type {Record<string, string[]>} */
const LOOK_STYLES = { masculine: ['short', 'side', 'buzz', 'bald', 'curly'], feminine: ['long', 'bun', 'pony', 'curly'],
                      neutral: ['short', 'side', 'curly', 'buzz', 'bun'] };

/** @param {string} n @param {string} [look] @returns {FaceTraits} */
function faceTraits(n, look = 'neutral') {
  const g = (/** @type {string} */ s) => faceHash(n + '#' + s), styles = LOOK_STYLES[look] || LOOK_STYLES.neutral;
  return { role: roleOf(n), look, skin: g('skin') % 6, style: FACE_STYLES.indexOf(styles[g('style') % styles.length]),
           hair: g('hair') % FACE_HAIR.length, glasses: [0, 0, 0, 1, 2][g('glasses') % 5],
           beard: look === 'masculine' && g('beard') % 4 === 0, bg: g('bg') % FACE_BG.length,
           mouth: g('mouth') % 3, eyes: g('eyes') % FACE_EYES.length };
}
/** Unique labels, colours and faces for `names` (empty ones are skipped).
 * @param {string[]} names @param {People} [people] @returns {Map<string, Avatar>} */
function buildAvatars(names, people = state.PEOPLE) {
  const sorted = [...new Set(names.filter(Boolean))].sort(), labels = /** @type {Map<string, string>} */ (new Map()), groups = /** @type {Map<string, string[]>} */ (new Map());
  for (const n of sorted) { const b = initials(personOf(n, people).display || n) || '?'; /** @type {string[]} */ (groups.get(b) || groups.set(b, []).get(b)).push(n); }
  for (const [base, ns] of groups) {
    if (ns.length === 1) { labels.set(ns[0], base); continue; }
    const words = (/** @type {string} */ n) => n.split(/[\s._-]+/).filter(Boolean);
    const suffix = ns.every(n => words(n).length > 2 && /** @type {string} */ (words(n).at(-1)).length <= 2);
    const three = (/** @type {string} */ n) => words(n).slice(0, 3).map(w => w[0].toUpperCase()).join('');
    let cand = ns.map(n => suffix ? base + /** @type {string} */ (words(n).at(-1)).toLowerCase() : three(n));
    if (new Set(cand).size < cand.length) cand = ns.map((n, i) => base + (i + 1));
    ns.forEach((n, i) => labels.set(n, cand[i]));
  }
  const used = /** @type {Set<number>} */ (new Set()), usedBg = /** @type {Set<number>} */ (new Set()),
    looks = /** @type {Map<string, Set<number>>} */ (new Map()), idx = /** @type {Map<string, Avatar>} */ (new Map());
  for (const n of sorted) {
    let c = nameHash(n) % AVATAR_COLORS.length;
    for (let k = 0; k < AVATAR_COLORS.length && used.has(c); k++) c = (c + 1) % AVATAR_COLORS.length;
    used.add(c);
    if (used.size >= AVATAR_COLORS.length) used.clear();  // more people than colours: start reusing
    const f = faceTraits(n, lookOf(n, people)), sig = () => f.style * 16 + f.hair, styles = LOOK_STYLES[f.look];
    const taken = /** @type {Set<number>} */ (looks.get(f.role[0]) || looks.set(f.role[0], new Set()).get(f.role[0]));
    for (let k = 0; k < 72 && taken.has(sig()); k++) {  // next hairstyle that suits the look, then the next colour
      const i = (styles.indexOf(FACE_STYLES[f.style]) + 1) % styles.length;
      f.style = FACE_STYLES.indexOf(styles[i]); if (i === 0) f.hair = (f.hair + 1) % FACE_HAIR.length;
    }
    if (taken.size) f.glasses = (f.glasses + taken.size) % 3;  // a second visible difference between teammates
    taken.add(sig());
    for (let k = 0; k < FACE_BG.length && usedBg.has(f.bg); k++) f.bg = (f.bg + 1) % FACE_BG.length;
    usedBg.add(f.bg); if (usedBg.size >= FACE_BG.length) usedBg.clear();
    idx.set(n, { label: /** @type {string} */ (labels.get(n)), color: AVATAR_COLORS[c], face: f });
  }
  return idx;
}

/** @param {string} a @param {string} b @param {number} t */
const fmix = (a, b, t) => '#' + [1, 3, 5].map(i => Math.round(parseInt(a.substr(i, 2), 16) * (1 - t) + parseInt(b.substr(i, 2), 16) * t)
  .toString(16).padStart(2, '0')).join('');
/** @param {string} c @param {number} t */
const fshade = (c, t) => t < 0 ? fmix(c, '#000000', -t) : fmix(c, '#ffffff', t);
/** @param {string} s @param {string} P @param {string} c @param {boolean} front @returns {string} */
function faceHair(s, P, c, front) {
  const f = `url(#${P}h)`, sheen = `<path d="M15 9.6q4-2.4 9-.4" stroke="${fshade(c, .45)}" stroke-width="1.1" fill="none" opacity=".45" stroke-linecap="round"/>`;
  if (!front) return /** @type {Record<string, string>} */ ({
    long: `<path d="M9.6 19C9.6 9.6 14 5.6 20 5.6s10.4 4 10.4 13.4v13H9.6z" fill="${f}"/>`,
    bun: `<circle cx="20" cy="4.8" r="3.9" fill="${f}"/>`,
    pony: `<path d="M26.2 10.2c5.8 1.2 7.2 9.4 4.6 17.4-1.3-3.2-2.4-8-5.8-11.6z" fill="${f}"/>`,
    curly: `<g fill="${f}"><circle cx="12.3" cy="15" r="3.2"/><circle cx="27.7" cy="15" r="3.2"/><circle cx="11.7" cy="20.2" r="2.8"/><circle cx="28.3" cy="20.2" r="2.8"/></g>`,
  })[s] || '';
  const fringe = `<path d="M10.4 19C10 10 14 5.6 20 5.6S30 10 29.6 19c-3.1-2-5.6-4.5-6.8-7.2-2.8 3.2-7.3 5.2-12.4 7.2z" fill="${f}"/>${sheen}`;
  const locks = `<path d="M10.5 16.5c-.7 3.6-.2 6.8 1.4 9.2.1-3.2.4-6 1.5-8.6zM29.5 16.5c.7 3.6.2 6.8-1.4 9.2-.1-3.2-.4-6-1.5-8.6z" fill="${f}"/>`;  // side locks frame the face
  return /** @type {Record<string, string>} */ ({
    short: `<path d="M10.6 18C10 10 14 5.6 20 5.6S30 10 29.4 18c-1.9-4-4.9-5.4-9.4-5.4s-7.5 1.4-9.4 5.4z" fill="${f}"/>${sheen}`,
    side: `<path d="M10.6 18.5C9.8 10 14 5.4 20.5 5.6c6 .2 9.9 4.4 8.9 11.9-1.4-3-3.4-4.5-5.8-5.1-4.1 2.2-8.6 3-13 6.1z" fill="${f}"/>${sheen}`,
    bun: fringe + locks, long: fringe, pony: fringe + locks,
    curly: `<g fill="${f}"><circle cx="13.5" cy="10.5" r="3.8"/><circle cx="20" cy="7.6" r="4.2"/><circle cx="26.5" cy="10.5" r="3.8"/><circle cx="17" cy="8.4" r="3"/><circle cx="23" cy="8.4" r="3"/><circle cx="11.8" cy="15" r="2.8"/><circle cx="28.2" cy="15" r="2.8"/></g><g fill="${fshade(c, .35)}" opacity=".35"><circle cx="18.6" cy="6.4" r="1.2"/><circle cx="12.6" cy="9.4" r="1"/><circle cx="25" cy="8.6" r="1"/></g>`,
    buzz: `<path d="M11 16.5C11 10 15 7.4 20 7.4s9 2.6 9 9.1c-2.5-2.5-5.5-3.7-9-3.7s-6.5 1.2-9 3.7z" fill="${f}" opacity=".85"/>`,
    bald: `<ellipse cx="16.5" cy="11.6" rx="3" ry="1.4" fill="#fff" opacity=".18"/>`,
  })[s];
}
// The portrait as an SVG <symbol> (40x40): studio backdrop and vignette, key light from the upper left.
/** @param {string} id @param {FaceTraits} f @param {boolean} [light] */
function faceSymbol(id, f, light = false) {  // light: brighter backdrop, softer vignette for 24px and below
  const P = id + '-', [rid, , , shirt] = f.role, skin = FACE_SKIN[f.skin], hair = FACE_HAIR[f.hair], bg = FACE_BG[f.bg];
  const defs = `<radialGradient id="${P}bg" cx="35%" cy="28%" r="80%"><stop offset="0" stop-color="${fshade(bg, light ? .5 : .22)}"/><stop offset="1" stop-color="${fshade(bg, light ? -.05 : -.55)}"/></radialGradient>
    <radialGradient id="${P}vg" cx="50%" cy="45%" r="62%"><stop offset=".6" stop-color="#000" stop-opacity="0"/><stop offset="1" stop-color="#000" stop-opacity="${light ? .12 : .45}"/></radialGradient>
    <radialGradient id="${P}sk" cx="38%" cy="32%" r="75%"><stop offset="0" stop-color="${fshade(skin, .14)}"/><stop offset=".55" stop-color="${skin}"/><stop offset="1" stop-color="${fshade(skin, -.3)}"/></radialGradient>
    <linearGradient id="${P}nk" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="${fshade(skin, -.38)}"/><stop offset="1" stop-color="${fshade(skin, -.12)}"/></linearGradient>
    <linearGradient id="${P}sh" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="${fshade(shirt, .12)}"/><stop offset="1" stop-color="${fshade(shirt, -.45)}"/></linearGradient>
    <linearGradient id="${P}h" x1=".2" y1="0" x2=".8" y2="1"><stop offset="0" stop-color="${fshade(hair, .22)}"/><stop offset="1" stop-color="${fshade(hair, -.35)}"/></linearGradient>
    <linearGradient id="${P}mt" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#e7e5e4"/><stop offset="1" stop-color="#8a8580"/></linearGradient>
    <clipPath id="${P}c"><circle cx="20" cy="20" r="20"/></clipPath>`;
  const shoulders = `<path d="M7 40c0-7.5 5.8-11 13-11s13 3.5 13 11z" fill="url(#${P}sh)"/>`;
  let body;
  if (rid === 'ai') {
    body = `${shoulders}<path d="M20 6.3v3.4" stroke="#57534e" stroke-width="1.4" stroke-linecap="round"/><circle cx="20" cy="5.6" r="1.7" fill="#fbbf24"/><circle cx="20" cy="5.6" r="3" fill="#fbbf24" opacity=".25"/>
      <rect x="11.2" y="9.4" width="17.6" height="16" rx="5" fill="url(#${P}mt)"/><rect x="13.4" y="12.6" width="13.2" height="8" rx="3.2" fill="#0c0a09"/>
      <circle cx="17" cy="16.6" r="2.2" fill="#22d3ee" opacity=".3"/><circle cx="23" cy="16.6" r="2.2" fill="#22d3ee" opacity=".3"/>
      <circle cx="17" cy="16.6" r="1.3" fill="#a5f3fc"/><circle cx="23" cy="16.6" r="1.3" fill="#a5f3fc"/>
      <path d="M13 11.2q7-2 14 0" stroke="#fff" stroke-width=".8" opacity=".5" fill="none" stroke-linecap="round"/>`;
  } else {
    const dark = f.skin >= 4, ink = '#1a1210', lip = fmix(fshade(skin, -.2), '#a23b4a', (dark ? .25 : .4) + (f.look === 'feminine' ? .2 : 0)), brow = fshade(hair, -.25);
    const mouth = [
      ['M17.4 23.6q1.3-.9 2.6-.3q1.3-.6 2.6.3q-2.6.6-5.2 0z', 'M17.4 23.6q2.6 1.9 5.2 0q-2.6.5-5.2 0z'],
      ['M17 23.2q1.5-.6 3-.2q1.5-.4 3 .2q-3 .9-6 0z', 'M17 23.2q3 2.8 6 0q-3 .9-6 0z'],
      ['M17.3 23.4q1.4-.8 2.7-.3q1.3-.5 2.7.3q-2.7.7-5.4 0z', 'M17.3 23.4q2.7 2.3 5.4 0q-2.7.6-5.4 0z']][f.mouth];
    const eye = (/** @type {number} */ x) => `<path d="M${x - 1.9} 18.2q1.9-1.5 3.8 0q-1.9 1.3-3.8 0z" fill="#f4efe9"/><circle cx="${x}" cy="18.2" r=".95" fill="${FACE_EYES[f.eyes]}"/>
      <circle cx="${x}" cy="18.2" r=".45" fill="${ink}"/><circle cx="${x - .35}" cy="17.85" r=".28" fill="#fff"/>
      <path d="M${x - 2} 18.1q2-1.8 4 0" stroke="${ink}" stroke-width="${f.look === 'feminine' ? .8 : .55}" fill="none" stroke-linecap="round"/>
      ${f.look === 'feminine' ? `<path d="M${x + 1.9} 17.6l.7-.6M${x - 1.9} 17.6l-.7-.6" stroke="${ink}" stroke-width=".45" stroke-linecap="round"/>` : ''}`;
    const glasses = f.glasses === 0 ? '' : `<g fill="#fff" fill-opacity=".1" stroke="#141414" stroke-width=".8">${f.glasses === 1
      ? '<circle cx="16.4" cy="18.2" r="2.5"/><circle cx="23.6" cy="18.2" r="2.5"/>'
      : '<rect x="13.5" y="16.4" width="5.6" height="3.8" rx="1"/><rect x="20.9" y="16.4" width="5.6" height="3.8" rx="1"/>'}<path d="M18.9 17.9q1.1-.6 2.2 0" fill="none"/></g>`;
    const beard = f.beard ? `<path d="M12.2 19.5c.4 5 3.6 8.2 7.8 8.2s7.4-3.2 7.8-8.2c-1.2 1.8-2.6 2.4-4 1.8-1.4 1.6-6.2 1.6-7.6 0-1.4.6-2.8 0-4-1.8z" fill="url(#${P}h)" opacity=".92"/>` : '';
    const style = FACE_STYLES[f.style], blush = dark ? .1 : .16;
    body = `${faceHair(style, P, hair, false)}${shoulders}
      <path d="M16.4 29.4l3.6 4 3.6-4" fill="none" stroke="${fshade(shirt, -.5)}" stroke-width=".8"/>
      <path d="M16.9 25.5h6.2v4.6c-1.2 1.8-5 1.8-6.2 0z" fill="url(#${P}nk)"/>
      <ellipse cx="11.5" cy="19.4" rx="1.5" ry="2.3" fill="${fshade(skin, -.18)}"/><ellipse cx="28.5" cy="19.4" rx="1.5" ry="2.3" fill="${fshade(skin, -.28)}"/>
      <ellipse cx="20" cy="18.5" rx="8.6" ry="9.4" fill="url(#${P}sk)"/>
      <ellipse cx="15.2" cy="21.4" rx="1.9" ry="1.1" fill="#e0607a" opacity="${blush}"/><ellipse cx="24.8" cy="21.4" rx="1.9" ry="1.1" fill="#e0607a" opacity="${blush}"/>
      ${faceHair(style, P, hair, true)}
      <path d="M14.3 15.6q2-1.1 4-.2M21.7 15.4q2-.9 4 .2" stroke="${brow}" stroke-width=".95" fill="none" stroke-linecap="round"/>
      ${eye(16.4)}${eye(23.6)}
      <path d="M20.3 18.6q-.2 2.4-1.2 3.3q1 .6 2.1.1" stroke="${fshade(skin, -.35)}" stroke-width=".6" fill="none" stroke-linecap="round" opacity=".8"/>
      <ellipse cx="20.4" cy="20.6" rx=".5" ry="1.1" fill="#fff" opacity=".13"/>
      ${beard}<path d="${mouth[0]}" fill="${fshade(lip, -.1)}"/><path d="${mouth[1]}" fill="${lip}"/>${glasses}`;
  }
  return `<symbol id="${id}" viewBox="0 0 40 40"><defs>${defs}</defs><g clip-path="url(#${P}c)"><rect width="40" height="40" fill="url(#${P}bg)"/>
    <ellipse cx="30" cy="12" rx="10" ry="14" fill="#fff" opacity=".07"/>${body}<rect width="40" height="40" fill="url(#${P}vg)"/></g></symbol>`;
}
/** @param {Role} role */
function badgeSymbol(role) {
  const [rid, , , shirt] = role;
  return `<symbol id="fb-${rid}" viewBox="0 0 40 40"><g transform="translate(27 27)"><circle cx="6" cy="6" r="6.6" fill="${shirt}" style="stroke:var(--panel)" stroke-width="1.4"/>
    <g fill="none" stroke="#fff" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" transform="translate(1.2 1.2) scale(.8)">${FACE_GLYPH[rid]}</g></g></symbol>`;
}
// Each portrait is drawn once into a hidden sprite and every avatar on the page is a <use> of it.
/** @type {{ ids: Map<string, string>, badges: Set<string>, clip?: boolean }} */
const faceSprite = { ids: new Map(), badges: new Set() };
/** @param {string} html */
function faceSpriteAdd(html) { const el = document.getElementById('faceSprite'); if (el) el.insertAdjacentHTML('beforeend', html); }
/** @param {string} name @param {FaceTraits} f @param {boolean} light */
function faceId(name, f, light) {
  const key = name + '|' + JSON.stringify(f) + (light ? '|light' : '');
  let id = faceSprite.ids.get(key);
  if (!id) { id = 'fc' + faceSprite.ids.size; faceSprite.ids.set(key, id); faceSpriteAdd(faceSymbol(id, f, light)); }
  return id;
}

function useFaces() { return prefGet(KEYS.avatars()) !== 'initials'; }
/** @param {string} name @param {number} [size] @param {boolean} [badge] @param {People} [people] */
function avatarHtml(name, size = 24, badge = size >= 30, people = state.PEOPLE) {
  const a = (people === state.PEOPLE && state.avatarIndex.get(name)) || { label: initials(personOf(name, people).display || name) || '?',
    color: AVATAR_COLORS[nameHash(name) % AVATAR_COLORS.length], face: faceTraits(name, lookOf(name, people)) };
  const role = a.face.role, display = personOf(name, people).display, tip = esc(display && display !== name ? `${display} (${name})` : name) + (role[2] ? ` · ${role[2]}` : '');
  if (!useFaces()) return `<span class="avatar${a.label.length > 2 ? ' wide' : ''}" style="background:${a.color}" title="${tip}">${esc(a.label)}</span>`;
  let mark = '';
  if (badge && FACE_GLYPH[role[0]]) {
    if (!faceSprite.badges.has(role[0])) { faceSprite.badges.add(role[0]); faceSpriteAdd(badgeSymbol(role)); }
    mark = `<use href="#fb-${role[0]}"/>`;
  }
  const title = FINE.matches ? '' : `<title>${tip}</title>`;  // with a mouse the hover portrait replaces the tooltip
  const photo = photoOf(name, people);
  if (photo) {
    if (!faceSprite.clip) { faceSprite.clip = true; faceSpriteAdd('<clipPath id="fcclip"><circle cx="20" cy="20" r="20"/></clipPath>'); }
    return `<svg class="face photo" width="${size}" height="${size}" viewBox="0 0 40 40" role="img" aria-label="${tip}" data-face="${esc(name)}">${title}<image href="/static/faces/${photo}.jpg" width="40" height="40" preserveAspectRatio="xMidYMid slice" clip-path="url(#fcclip)"/>${mark}</svg>`;
  }
  return `<svg class="face" width="${size}" height="${size}" viewBox="0 0 40 40" role="img" aria-label="${tip}" data-face="${esc(name)}">${title}<use href="#${faceId(name, a.face, size <= 24)}"/>${mark}</svg>`;
}

/** The small mark after a name that was written through a service token (TKT-320): the agent named itself, the
 * token is what the server checked. '' without a token. @param {string | null | undefined} token */
function tokenMarkHtml(token) {
  if (!token) return '';
  const tip = esc(`Through the service token “${token}”: the name is the one the agent gave itself`);
  return `<i class="via-token" title="${tip}" aria-label="${tip}"></i>`;
}

/** A face and a name. `label` (TKT-320: people.js shownAs under accounts) is the name as given: `who` then only
 * picks the face, and no agent's name is read from it.
 * @param {string} who @param {People} people @param {string} fallback @param {string} [label] */
function whoHtml(who, people, fallback, label) {
  if (label) return (who ? avatarHtml(who, 20, false, people) : '') + `<span title="${esc(label)}">${esc(label)}</span>`;
  const a = personIn(people, who);
  return (who && who !== 'web' ? avatarHtml(who, 20, false, people) : '') + `<span title="${esc(who || '')}">${esc(a ? a.name : (who || fallback))}</span>`;
}

// The assignee as a "character card": their head-and-shoulders photo (static/faces/<name>-bust.jpg), name and role.
/** @param {string} name @param {string | null | undefined} key @param {People} [people] */
function bustCard(name, key, people = state.PEOPLE) {
  const photo = photoOf(name, people);
  if (!photo) return '';
  const p = personOf(name, people), a = personIn(people, name), live = key && state.boardData ? state.boardData.columns.flatMap(c => c.tickets).some(t => t.key === key && t.assignee === name && isActive(t.status)) : false;
  const role = [p.role[2], a?.alias].filter(Boolean).join(' · ');
  return `<div class="bust-card"><img src="/static/faces/${photo}-bust.jpg" alt="" loading="lazy"><div class="bc-name">${live ? '<i title="On it now"></i>' : ''}<div><b>${esc(p.display || name)}</b>${role ? `<span>${esc(role)}</span>` : ''}</div></div></div>`;
}

// Hover portrait (TKT-26): 56px face, name, role and open work, shown after a short hover on any face.
// With a photo it shows the head-and-shoulders bust; otherwise the 56px face.
/** @param {string} name */
function faceCardHtml(name) {
  const a = state.avatarIndex.get(name), p = personOf(name), role = [p.role[2], personIn(state.PEOPLE, name)?.alias].filter(Boolean).join(' · ');
  const mine = state.boardData ? state.boardData.columns.flatMap(c => c.tickets).filter(t => t.assignee === name) : [];
  const open = mine.filter(t => !isFinished(t.status)).length, done = mine.length - open;
  const live = mine.filter(t => isActive(t.status)), now = nowOn(name);
  const stats = state.boardData && mine.length ? `<span class="fc-st"><span><b>${open}</b> open</span><span><b>${live.length}</b> in flight</span><span><b>${done}</b> done</span></span>` : '';
  const photo = photoOf(name);
  const pic = photo && useFaces() ? `<img class="fc-bust" src="/static/faces/${photo}-bust.jpg" alt="">` : avatarHtml(name, 56);
  return `${pic}<div class="fc-text"><b>${esc(p.display || name)}</b>${role ? `<span>${esc(role)}</span>` : ''}
    ${a && a.label ? `<span class="fc-meta">${esc(p.slug || a.label)}</span>` : ''}${stats}
    ${now ? `<span class="fc-now"><i></i>Now on <code>${esc(now.key)}</code> · ${esc(statusLabel(now.status))}</span>` : ''}</div>`;
}

// The ticket someone is on right now: their most recently moved In Progress / In Review / In Test ticket.
/** @param {string} name */
function nowOn(name) {
  if (!state.boardData) return null;
  return state.boardData.columns.flatMap(c => c.tickets).filter(t => t.assignee === name && isActive(t.status))
    .sort((x, y) => (y.status_since || '').localeCompare(x.status_since || ''))[0] || null;
}

export {
  AVATAR_COLORS, FACE_STYLES, faceTraits, buildAvatars, faceSymbol, useFaces, avatarHtml, whoHtml, tokenMarkHtml, bustCard,
  faceCardHtml, nowOn,
};
