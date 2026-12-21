// @ts-check
// Per-browser settings (TKT-133): every localStorage key the web app uses is named in KEYS below, and only this
// module touches localStorage. The settings themselves are moved verbatim from util.js and app.js.
import { state } from './state.js';

// Every key, as the name after the 'lesto.' prefix (prefGet adds it, and still reads the old 'baton.' one).
// Per-project settings end in the project key. Renaming a key here renames it everywhere.
/** A per-project key takes the project key: state.current, which is string | null.
 * @type {{ avatars: () => string, showArchived: () => string, guide: () => string }
 *   & Record<'collapsed' | 'compact' | 'showEpics' | 'bsort' | 'relopen' | 'seen' | 'snippetCopied', (p: string | null) => string>} */
const KEYS = {
  avatars: () => 'avatars',                // 'initials' or 'faces': how people are drawn (project settings)
  collapsed: p => 'collapsed.' + p,        // collapsed columns: JSON list of status ids
  compact: p => 'compact.' + p,            // compact cards: '1' or '0'
  showEpics: p => 'showEpics.' + p,        // epic cards in the columns: '1' or '0'
  bsort: p => 'bsort.' + p,                // Backlog order: manual, priority, epic or age
  relopen: p => 'relopen.' + p,            // open groups in the Released column: JSON list of release names
  seen: p => 'seen.' + p,                  // the newest activity this browser has looked at (server time)
  showArchived: () => 'showArchived',     // '1': archived projects are listed in the sidebar too (TKT-161)
  guide: () => 'guide',                    // 'hidden': the first-run guide was hidden in this browser (TKT-72)
  snippetCopied: p => 'snippetCopied.' + p,  // '1': the project's CLAUDE.md block was copied here (TKT-72, step 3)
};

// Per-browser settings live in localStorage under 'lesto.<name>' (TKT-99). A value saved before the rename
// under 'baton.<name>' is still read, and copied to the new name on first read; the old key is left as is.
// Callers name the key through KEYS (TKT-133).
const PREF_PREFIX = 'lesto.', PREF_OLD_PREFIXES = ['baton.'];
/** @param {string} name @returns {string | null} */
function prefGet(name) {
  try {
    const v = localStorage.getItem(PREF_PREFIX + name);
    if (v !== null) return v;
    for (const old of PREF_OLD_PREFIXES) {
      const legacy = localStorage.getItem(old + name);
      if (legacy !== null) { try { localStorage.setItem(PREF_PREFIX + name, legacy); } catch (e) {} return legacy; }
    }
  } catch (e) {}
  return null;
}
/** @param {string} name @param {string} value */
function prefSet(name, value) { try { localStorage.setItem(PREF_PREFIX + name, value); } catch (e) {} }
// The activity feed's "seen" marker per project (TKT-24); see loadUnread in feed.js.
const seenKey = () => KEYS.seen(state.current);
function getSeen() { return prefGet(seenKey()); }
/** @param {string | null | undefined} ts */
function setSeen(ts) { if (ts) prefSet(seenKey(), ts); }

// The board's per-project view settings.
function compactSetting() { return prefGet(KEYS.compact(state.current)) === '1'; }
function showEpicsSetting() { return prefGet(KEYS.showEpics(state.current)) === '1'; }
function backlogSort() { return prefGet(KEYS.bsort(state.current)) || 'manual'; }
function showArchivedSetting() { return prefGet(KEYS.showArchived()) === '1'; }

export {
  KEYS, prefGet, prefSet, seenKey, getSeen, setSeen, compactSetting, showEpicsSetting, backlogSort, showArchivedSetting,
};
