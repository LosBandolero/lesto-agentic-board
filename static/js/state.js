// @ts-check
// The web app's mutable state (TKT-130, ADR-0011): every top-level variable the app reassigns, as fields of one
// object. A module's top-level `let` can't be written from another module (imports are read-only bindings), so
// code and tests read and write `state.x` instead. Constants and helpers stay where they are; they move into
// their own modules in TKT-131 to TKT-133. API shapes come from types/api.d.ts (TKT-132).

export const state = {
  // ---- server data ----
  /** /api/v1/meta: types, priorities, the build stamp, and in `ui` the default workflow, photos and stuck days. Typed as always
   * there: loadMeta() (api.js) sets it at startup before anything reads it, so null only exists until then.
   * @type {import('../../types/api').Meta} */
  META: /** @type {any} */ (null),  // any: see above
  /** /api/v1/projects, every page. @type {import('../../types/api').Project[]} */
  projects: [],
  /** The open project's key. @type {string | null} */
  current: null,
  /** The open project's board, every column complete, with its releases (api.js loadBoardView).
   * @type {import('../../types/api').BoardView | null} */
  boardData: null,
  /** That board as JSON: the 5 s refresh re-renders only when it changed. */
  boardJson: '',
  /** Agents of the current project: role slug -> { name, alias?, look? }, read by the server from
   * <path>/.claude/agents/*.md. @type {import('../../types/api').People} */
  PEOPLE: {},
  /** Agents of every project, for a role this project doesn't name itself (a business-owner named only in another
   * project's agent files): one name is one person across projects. Only faces and names use it; pickers stay per project.
   * @type {import('../../types/api').People} */
  PEOPLE_ANY: {},
  /** Lower-case names with a portrait photo (static/faces/<name>.jpg), from /meta. @type {Set<string>} */
  PHOTOS: new Set(),

  // ---- board view ----
  /** Toolbar filters. @type {{ q: string, type: string, assignee: string, labels: string[], blocked: boolean, stuck: boolean, epic: string }} */
  filter: { q: '', type: '', assignee: '', labels: [], blocked: false, stuck: false, epic: '' },
  /** Epic key -> its progress (TKT-23). @type {Map<string, import('../../types/ui').EpicSummary>} */
  epicIndex: new Map(),
  /** Name -> { label, color, face } for everyone on the board (TKT-20, TKT-26).
   * @type {Map<string, import('../../types/ui').Avatar>} */
  avatarIndex: new Map(),
  /** The epic strip shows finished epics too. */
  epicsShowDone: false,
  /** Backlog: the Later / Icebox group is open (TKT-32). */
  laterOpen: false,
  /** Backlog: epic groups folded by the user. @type {Set<string>} */
  epicGroupsClosed: new Set(),
  /** Label counts for the label picker (TKT-21). @type {{ label: string, count: number }[]} */
  boardLabels: [],
  boardBlocked: 0,
  boardStuck: 0,
  pickerShowAll: false,
  /** The folded "Filters (n)" popover is open (TKT-22). */
  filtersOpen: false,
  descExpanded: false,

  // ---- interaction ----
  /** A card is being dragged: polling and auto-update wait. */
  dragging: false,
  /** Ignore the click that ends a touch drag until this time (ms). */
  suppressClickUntil: 0,
  /** The hover portrait (TKT-26): its timer and the face it is for. @type {ReturnType<typeof setTimeout> | 0} */
  faceCardTimer: 0,
  /** @type {Element | null} */
  faceCardFor: null,
  /** The debounce of re-measuring after a resize. @type {ReturnType<typeof setTimeout> | 0} */
  clipTimer: 0,

  // ---- activity feed and unread (TKT-24) ----
  /** Tickets changed since this browser last looked. @type {Set<string>} */
  freshKeys: new Set(),
  unseenCount: 0,
  /** @type {string | null} */
  feedSeenOnClose: null,

  // ---- account (TKT-245, ADR-0017) ----
  /** GET /api/v1/me: who this page acts as and with which scope. `auth` is 'session' for a signed-in user and
   * 'none' on an instance without accounts (token-free, as before accounts existed). null until main.js has
   * asked, and when the answer could not be read: then nothing is hidden and the server decides.
   * @type {import('../../types/api').Me | null} */
  me: null,
  /** This page is the login page: a 401 is an answer there, not a reason to go to it. */
  onLoginPage: false,
  /** A 401 sent this page to the login page; it is on its way there. */
  leaving: false,
  /** Login page only: the one-time password just typed to sign in, kept in memory until it is replaced, so the
   * person isn't asked for it twice. Never stored. */
  loginTyped: '',

  // ---- auto-update ----
  /** The build stamp this page was loaded with. @type {string | null} */
  APP_VERSION: null,
  /** A newer build is out; the page reloads at the next quiet moment. */
  updatePending: false,
  /** The newest build stamp seen and when it was first seen (ms): the page reloads only once it has stayed the
   * same for a few seconds, never in the middle of a deploy (TKT-132). @type {string | null} */
  updateBuild: null,
  updateSince: 0,
  /** A /meta re-check before reloading is in flight. */
  updateChecking: false,
};
