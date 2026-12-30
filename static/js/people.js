// @ts-check
// Who someone is (TKT-131, ADR-0011): role, display name, look and portrait photo from an assignee or actor
// name and the projects' agent files, and who wrote a comment. No markup; faces.js draws them. Moved verbatim
// from app.js.
import { state } from './state.js';
/** @typedef {import('../../types/api').People} People @typedef {import('../../types/api').Person} Person */
/** @typedef {import('../../types/ui').PersonInfo} PersonInfo */

// Roles, read from the name: they pick the face's shirt colour and badge (faces.js) and the role label.
/** @type {[string, RegExp, string, string][]} */
const FACE_ROLES = [  // [id, name pattern, label, shirt colour], first match wins
  ['qa-auto', /qa.*auto|automation|sdet/i, 'QA automation', '#0f766e'],
  ['qa', /qa|tester|test-engineer/i, 'QA manual', '#15803d'],
  ['front', /front/i, 'Frontend developer', '#db2777'],
  ['back', /back/i, 'Backend developer', '#4f46e5'],
  ['full', /full/i, 'Fullstack developer', '#7c3aed'],
  ['ba', /(^|[-_ ])ba($|[-_ ])|business-analyst|analyst/i, 'Business analyst', '#0369a1'],
  ['owner', /owner|(^|[-_ ])po($|[-_ ])/i, 'Business owner', '#a16207'],
  ['pm', /project-manager|(^|[-_ ])pm($|[-_ ])|scrum/i, 'Project manager', '#c2410c'],
  ['design', /design|ux|ui(?![a-z])/i, 'Designer', '#be185d'],
  ['arch', /architect/i, 'Architect', '#334155'],
  ['sre', /sre|devops|ops(?![a-z])|platform/i, 'SRE / DevOps', '#b91c1c'],
  ['dba', /database|dba/i, 'Database admin', '#0e7490'],
  ['dev', /dev|engineer|coder/i, 'Developer', '#2563eb'],
  ['ai', /^(claude|agent|bot|ai)([-_ ]|$)/i, 'AI agent', '#57534e'],
];
/** @type {[string, RegExp | null, string, string]} */
const FACE_PERSON = ['person', null, '', '#64748b'];

// An assignee is a role slug (senior-developer-a), a personal name (Maya, Ann Lee), or both: "Maya (qa-manual-engineer)".
const NAMED = /^\s*(.+?)\s*\((.+)\)\s*$/, SLUG = /^[a-z0-9]+([-_.][a-z0-9]+)*$/;
/** `people[name]`, only when the map itself has that name: an assignee, author or agent called "constructor" or
 * "__proto__" must not read a member of every object (TKT-247). @param {People} people @param {string | null | undefined} name
 * @returns {Person | null} */
const personIn = (people, name) => Object.hasOwn(people, name ?? '') ? people[/** @type {string} */ (name)] : null;
// state.PEOPLE names the current project's agents, state.PEOPLE_ANY every project's (see js/state.js).
/** @param {string} name @param {People} people @returns {Person | null} */
function knownPerson(name, people) { return personIn(people, name) || personIn(state.PEOPLE_ANY, name); }
/** @param {string} name @param {People} [people] @returns {PersonInfo} */
function personOf(name, people = state.PEOPLE) {
  const known = knownPerson(name, people);
  if (known) return { role: FACE_ROLES.find(r => r[1].test(name)) || FACE_PERSON, display: known.name, slug: name };
  const m = name.match(NAMED), slug = m ? m[2].trim() : SLUG.test(name) ? name : '';
  const role = (slug && FACE_ROLES.find(r => r[1].test(slug))) || FACE_PERSON;
  // a display name when there is one: the part before "(role)", a plain name, or an agent's own name (claude)
  const display = m ? m[1] : (role === FACE_PERSON || role[0] === 'ai') ? name : '';
  return { role, display };
}
/** @param {string} name */
function roleOf(name) { return personOf(name).role; }
// An agent's face matches its name: Viktor gets a masculine look, Priya a feminine one. Agent files can set it
// (`look: masculine|feminine|neutral`); names that could be either (Quinn, Alex) and real people stay neutral.
const LOOK_NAMES = {
  masculine: 'aaron adam albert alexander andrew anton arthur ben benjamin bob boris carl charles chris christopher daniel david dmitri edward eric felix frank fred george greg gregory hans harry henry hugo ivan jack jacob james jan john jonathan joseph juan karl kevin lars leo leon liam louis lucas luke marco marcus mark martin matthew max michael mike nathan nick nicholas noah oliver oscar pablo paul pedro peter philip raj ravi richard robert roman ryan scott sergei simon stefan steven thomas tim tom victor viktor vincent walter william',
  feminine: 'alice amelia amy ana anna ann anne aria ava beatrice bella carla carmen charlotte chloe clara diana elena eleanor elizabeth ella emily emma eva fatima fiona grace hannah helen ingrid irene irina isabel isabella jane jennifer jessica julia julie karen kate katherine laura lena lily linda lisa lucy maria marie mary maya mia monica nadia natalie nina olga olivia paula priya rachel rebecca rosa ruby sara sarah sofia sophia sophie susan tanya tara vera victoria yasmin zoe',
};
const LOOK_OF = new Map(Object.entries(LOOK_NAMES).flatMap(([look, names]) => names.split(' ').map(n => [n, look])));

/** @param {string} slug @param {People} [people] @returns {string} */
function lookOf(slug, people = state.PEOPLE) {
  const a = knownPerson(slug, people);
  return (a && (a.look || LOOK_OF.get(a.name.split(/\s+/)[0].toLowerCase()))) || 'neutral';
}

// Portrait photos (static/faces/<name>.jpg), one per person name; the server lists them in /meta.
/** @param {string} name @param {People} [people] */
function photoOf(name, people = state.PEOPLE) {
  const p = personOf(name, people), who = p.display || (SLUG.test(name) ? '' : name);
  const key = (who || '').trim().toLowerCase().replace(/\s+/g, '-');
  return key && state.PHOTOS.has(key) ? key : null;
}

// Who wrote a comment or made a change: the stored author when it is a known agent, otherwise the agent the
// comment opens with ("Marcus (backend-developer), ...", "**Dev A review ...", "Architect: ..."), else the author.
/** @param {string | null | undefined} ticketKey @returns {People} */
function peopleOf(ticketKey) { const p = state.projects.find(p => ticketKey && ticketKey.startsWith(p.key + '-')); return (p && p.people) || {}; }
/** @param {string} author @param {string | null | undefined} body @param {People} people */
function speaker(author, body, people) {
  if (personIn(people, author)) return author;
  const head = (body || '').replace(/^[\s*_>#]+/, '').slice(0, 80).toLowerCase();
  let best = '', len = 0;
  for (const [slug, a] of Object.entries(people)) for (const k of [a.name, slug, a.alias]) {
    const kl = (k || '').toLowerCase();
    if (kl && kl.length > len && head.startsWith(kl) && !/[\p{L}\p{N}]/u.test(head[kl.length] || '')) { best = slug; len = kl.length; }
  }
  return best || author;
}
/** Whom to draw for a change or a comment by `actor` (api.js actorOf; TKT-320): `who` picks the face, `name` is
 * the text, `person` the project's agent when it is one. Under accounts the face follows the principal and the
 * name is the server's "user via agent" text: no agent is looked up by the claimed name or by how the comment
 * opens, so nobody gets an agent's face and name by claiming them. Without accounts it is speaker(), as always.
 * @param {import('../../types/ui').Actor} actor @param {string | null | undefined} body @param {People} people
 * @returns {{ who: string, name: string, person: Person | null, face: boolean }} */
function shownAs(actor, body, people) {
  if (actor.account) return { who: actor.key, name: actor.label, person: null, face: true };
  const who = speaker(actor.label, body, people), person = personIn(people, who);
  return { who, name: person ? person.name : who, person, face: !!who && who !== 'web' };
}

export {
  FACE_ROLES, FACE_PERSON, NAMED, SLUG, personIn, personOf, roleOf, lookOf, photoOf, peopleOf, speaker, shownAs,
};
