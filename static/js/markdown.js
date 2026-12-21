// @ts-check
// The comment and description renderer (TKT-131, ADR-0011). Moved verbatim from app.js.
import { state } from './state.js';
import { esc } from './util.js';

// ~~strikethrough~~ (TKT-169, TKT-170), with GFM's delimiter rules, on text that is already escaped and whose code
// spans and links are stashed (\u0000n\u0001, which count as ordinary characters here). Only a run of exactly two
// tildes counts. It can open when it is left-flanking (the next character isn't a space, and isn't punctuation unless
// the one before it is a space or punctuation) and close when it is right-flanking (the mirror image). A closer pairs
// with the nearest open opener; anything left unpaired stays literal. Runs before ** so the tags bold adds can't be
// taken for text next to a closer. The only markup it adds is <del> and </del>.
const PUNCT = /[\p{P}\p{S}]/u;
/** @param {string} t */
function strike(t) {
  const kind = (/** @type {string | undefined} */ c) => c === undefined || /\s/.test(c) ? 'space' : PUNCT.test(c) ? 'punct' : 'char';
  /** @type {{ at: number, open: boolean, close: boolean }[]} */
  const runs = [];
  for (const m of t.matchAll(/~+/g)) {
    if (m[0].length !== 2) continue;
    const before = kind(t[(m.index ?? 0) - 1]), after = kind(t[(m.index ?? 0) + 2]);
    runs.push({ at: m.index ?? 0,
                open: after !== 'space' && (after === 'char' || before !== 'char'),
                close: before !== 'space' && (before === 'char' || after !== 'char') });
  }
  const openers = /** @type {number[]} */ ([]), tags = /** @type {Map<number, string>} */ (new Map());
  for (const r of runs) {
    if (r.close && openers.length) { tags.set(/** @type {number} */ (openers.pop()), '<del>'); tags.set(r.at, '</del>'); }  // not empty: checked
    else if (r.open) openers.push(r.at);
  }
  if (!tags.size) return t;
  let out = '', last = 0;
  for (const at of [...tags.keys()].sort((a, b) => a - b)) { out += t.slice(last, at) + tags.get(at); last = at + 2; }
  return out + t.slice(last);
}

/** True when every <del> in `html` is closed inside it, in order: bold may wrap it without crossing (TKT-170).
 * @param {string} html */
function balanced(html) {
  let depth = 0;
  for (const m of html.matchAll(/<(\/?)del>/g)) { depth += m[1] ? -1 : 1; if (depth < 0) return false; }
  return depth === 0;
}

// Minimal markdown (TKT-11): text is HTML-escaped first, so only the tags made here can appear.
/** @param {string | null | undefined} src @returns {string} */
function md(src) {
  const keys = new Set(state.projects.map(p => p.key));
  const inline = (/** @type {string} */ t) => {
    // Code spans and links are stashed first so later rules can't rewrite inside them.
    const stash = /** @type {string[]} */ ([]), keep = (/** @type {string} */ html) => `\u0000${stash.push(html) - 1}\u0001`;
    const restore = (/** @type {string} */ s) => s.replace(/\u0000(\d+)\u0001/g, (_, i) => stash[i]);
    return restore(strike(t
      .replace(/`([^`]+)`/g, (_, c) => keep(`<code>${c}</code>`))
      // a URL never takes in a stashed code span (\u0000); a link's text does, and is filled in here (TKT-247)
      .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)\u0000]+)\)/g, (_, txt, url) => keep(`<a href="${url}" target="_blank" rel="noopener">${restore(txt)}</a>`))
      .replace(/(^|[\s(])(https?:\/\/[^\s<)\u0000]+)/g, (_, pre, url) => pre + keep(`<a href="${url}" target="_blank" rel="noopener">${url}</a>`))
      .replace(/\b([A-Z][A-Z0-9]{1,9})-([1-9]\d*)\b/g, (m, k) =>  // no leading zeros: ABC-061 is an old external ID
        keys.has(k) ? keep(`<a href="#" data-open="${m}">${m}</a>`) : m))  // ~~ before ** (TKT-170)
      .replace(/\*\*([^*]+)\*\*/g, (m, c) => balanced(c) ? `<strong>${c}</strong>` : m)  // never across a <del> (TKT-170)
      .replace(/(^|[^\w*])\*([^*\s][^*]*)\*(?!\w)/g, '$1<em>$2</em>')
      .replace(/(^|[^\w])_([^_\s][^_]*)_(?!\w)/g, '$1<em>$2</em>'));
  };
  // A list item; "[ ] text" / "[x] text" is a task (TKT-168): a read-only checkbox, as on GitHub. The box is fixed
  // markup, and the text after it goes through inline() like any other item.
  const item = (/** @type {string} */ i) => {
    const task = i.match(/^\[([ xX])\](?:\s+(.*))?$/);
    return task ? `<li class="task"><input type="checkbox" disabled${task[1] === ' ' ? '' : ' checked'}> ${inline(task[2] || '')}</li>`
      : `<li>${inline(i)}</li>`;
  };
  const out = /** @type {string[]} */ ([]), lines = esc((src || '').replace(/[\u0000\u0001]/g, '')).split('\n');  // the stash's marks can't be typed
  let para = /** @type {string[]} */ ([]), list = /** @type {{ tag: string, items: string[] } | null} */ (null);
  const flush = () => {
    if (para.length) out.push(`<p>${para.map(inline).join('<br>')}</p>`);
    if (list) out.push(`<${list.tag}>${list.items.map(item).join('')}</${list.tag}>`);
    para = []; list = null;
  };
  for (let i = 0; i < lines.length; i++) {
    const l = lines[i];
    let m;
    if (/^\s*```/.test(l)) {
      flush();
      const code = [];
      while (++i < lines.length && !/^\s*```/.test(lines[i])) code.push(lines[i]);
      out.push(`<pre><code>${code.join('\n')}</code></pre>`);
    } else if (!l.trim()) flush();
    else if ((m = l.match(/^(#{1,6})\s+(.*)$/))) { flush(); out.push(`<h${Math.min(m[1].length + 3, 6)}>${inline(m[2])}</h${Math.min(m[1].length + 3, 6)}>`); }
    else if ((m = l.match(/^\s*&gt;\s?(.*)$/))) { flush(); out.push(`<blockquote>${inline(m[1])}</blockquote>`); }
    else if ((m = l.match(/^\s*([-*+]|\d+[.)])\s+(.*)$/))) {
      const tag = /\d/.test(m[1]) ? 'ol' : 'ul';
      if (para.length || (list && list.tag !== tag)) flush();
      list = list || { tag, items: [] };
      list.items.push(m[2]);
    } else if (list && /^\s{2,}\S/.test(l)) list.items[list.items.length - 1] += ' ' + l.trim();
    else { if (list) flush(); para.push(l); }
  }
  flush();
  return out.join('');
}

export {
  md,
};
