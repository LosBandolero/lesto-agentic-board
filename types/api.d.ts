// Types for the board's REST API, as the web app sees it (ADR-0011, TKT-127).
// Written by hand (TKT-132). Since TKT-106 the web app calls the public /api/v1 only, and these follow
// docs/api/openapi-v1.json response by response (the parts the page reads). tests/test_openapi_spec.py fails if the
// page calls anything that is not in that document.
// static/js/api.js is the only code that talks to the server; it and state.js use these types through JSDoc.

/** A ticket key, e.g. "TKT-12": the project key, a dash and the ticket number. */
export type TicketKey = `${string}-${number}`;

/** RFC 3339 timestamp in UTC with `Z`, e.g. "2026-11-12T08:05:09Z". */
export type Timestamp = string;

// ---- shared parts ----------------------------------------------------------------------------------------

/** How a status counts (openapi Status.kind). */
export type StatusKind = 'waiting' | 'active' | 'finished' | 'ready' | 'released';

/** One column of a workflow (openapi Status). */
export interface Status {
  id: string;
  label: string;
  /** "#rrggbb" */
  color: string;
  kind: StatusKind;
}

/** An agent from a project's .claude/agents/*.md files (openapi Person). */
export interface Person {
  name: string;
  alias?: string;
  look?: 'masculine' | 'feminine' | 'neutral' | string;
}

/** Role slug (e.g. "senior-developer-a") -> person. */
export type People = Record<string, Person>;

/** Who did something (openapi Attribution): the authenticated principal (`local` in token-free mode, null on rows
 * from before v1, a user's username once accounts exist) and the agent the client named in `actor` (the board
 * sends "web" only on an instance without accounts; a signed-in person's change has no agent). */
export interface Attribution {
  principal: string | null;
  agent: string | null;
  /** The name to show (TKT-320): "principal via agent" under accounts, the agent's name without them. Absent on
   * a server from before it. */
  display?: string | null;
  /** The principal is a service token (TKT-320). Absent on a server from before it. */
  service?: boolean;
}

/** A token's scope, and what a role may do (ADR-0017 §2): viewer = read, member = write, admin = admin. */
export type Scope = 'read' | 'write' | 'admin';
export type Role = 'viewer' | 'member' | 'admin';

/** A user account (openapi User): never a password or its hash. */
export interface User {
  username: string;
  display_name: string;
  role: Role;
  disabled: boolean;
  disabled_at: string | null;
  /** The password is a one-time one: the session may only read /me and change it. */
  must_change_password: boolean;
  created_at: string;
  password_changed_at: string | null;
}

/** An API token (openapi Token): never its secret. `user` is the owner's username; null for a service token, which
 * acts under its own `name`. */
export interface Token {
  id: number;
  name: string;
  scope: Scope;
  user: string | null;
  created_by: Attribution;
  created_at: string;
  expires_at: string | null;
  revoked_at: string | null;
  last_used_at: string | null;
}

/** The answer of POST /tokens and POST /me/tokens (openapi TokenCreated): the only time the secret is sent. */
export interface TokenCreated extends Token {
  secret: string;
}

/** GET /me, and the answer of POST /session (openapi Me): who the request acts as. `auth` is how it was
 * authenticated: a login session, a token, or 'none' on an instance in token-free mode (principal `local`). */
export interface Me {
  principal: string | null;
  scope: Scope | null;
  auth: 'session' | 'token' | 'none' | string;
  user: User | null;
}

/** Every non-2xx answer (openapi Error, ADR-0009 §5). api() throws Error(error.message). */
export interface ApiError {
  error: { code: string; message: string; field?: string | null; request_id: string };
}

/** Every list but /events (openapi *Page): `next_cursor` is null exactly when nothing is left. */
export interface Page<T> {
  items: T[];
  next_cursor: string | null;
}

// ---- GET /meta -------------------------------------------------------------------------------------------

/** openapi MetaUi: display data for the board, documented but x-unstable (outside the v1 promise). */
export interface MetaUi {
  /** Lower-case names with a portrait photo (static/faces/<name>.jpg and <name>-bust.jpg). */
  photos: string[];
  /** Days in an active column before a card counts as stuck. */
  stuck_days: number;
  /** The built-in Default workflow. */
  statuses: Status[];
  /** Status id -> label across every workflow (feed text for statuses not in the open project's workflow). */
  status_labels: Record<string, string>;
  /** How this install's MCP server is started (TKT-285): `lesto mcp` for a package, `python3 <path>/mcp_server.py`
   * for a checkout (`command` is left out there without the read scope). An older server sends none. */
  mcp?: { install?: string; command?: string[] };
}

export interface Meta {
  api_version: string;
  /** The release version, e.g. "0.3.0". */
  server_version: string;
  /** A stamp of the web app's files; it changes on every deploy (auto-update). */
  build: string;
  types: string[];
  priorities: string[];
  status_kinds: StatusKind[];
  scopes: string[];
  ui: MetaUi;
}

// ---- GET /health -----------------------------------------------------------------------------------------

/** openapi Health.backups */
export interface HealthBackups {
  last_snapshot: Timestamp | null;
  last_snapshot_file: string | null;
  mirror: boolean;
  last_mirror: Timestamp | null;
  backup_error: { at: Timestamp; message: string } | null;
  mirror_error: { at: Timestamp; message: string } | null;
  unsaved_since?: Timestamp | null;
  interval_seconds?: number;
  /** Plain sentences, shown in the banner. */
  warnings: string[];
}

/** openapi Health.database (TKT-122, ADR-0010 §4, §6). Optional fields appear only when they apply. */
export interface HealthDatabase {
  type: 'sqlite' | 'postgresql' | string;
  schema: 'current' | 'pending' | 'newer' | 'blocked' | 'unknown' | string;
  schema_revision?: string | null;
  schema_reason?: string;
  reachable?: boolean;
  latency_ms?: number;
  pool_exhausted?: boolean;
  starting?: boolean;
  since?: Timestamp;
  reason?: string;
  lease?: 'held' | 'lost' | string;
  pool_size?: number;
  pool_checked_out?: number;
  warnings?: string[];
}

/** `exposed`, `backups`, `database` and `warnings` need the read scope (token-free mode is admin, so the board has them). */
export interface Health {
  ok: boolean;
  version: string;
  build: string;
  /** The server listens beyond loopback (TKT-57). */
  exposed?: boolean;
  backups?: HealthBackups;
  database?: HealthDatabase;
  /** How the server is reached: a public URL without https, a bind without a public URL, too wide a proxy trust (TKT-296). */
  warnings?: string[];
}

// ---- projects and the board ------------------------------------------------------------------------------

/** openapi WorkflowRef */
export interface WorkflowRef {
  id: number;
  name: string;
}

/** listProjects items, getProject, createProject, updateProject, setProjectWorkflow. */
export interface Project {
  key: string;
  name: string;
  description: string;
  path: string;
  archived: boolean;
  workflow: WorkflowRef;
  statuses: Status[];
  /** Status id -> number of tickets. */
  counts: Record<string, number>;
  total: number;
  people: People;
  created_at: Timestamp;
  updated_at: Timestamp;
  version: number;
}

/** A ticket (openapi Ticket): getTicket, the board's columns, listTickets. */
export interface Ticket {
  key: TicketKey;
  /** The project key. */
  project: string;
  number: number;
  title: string;
  description: string;
  status: string;
  status_label: string;
  status_kind: StatusKind | null;
  /** When the ticket entered its current status. */
  status_since?: Timestamp;
  type: string;
  priority: string;
  /** null when nobody. */
  assignee: string | null;
  labels: string[];
  /** The parent's key. */
  parent: TicketKey | null;
  /** Keys of its child tickets. */
  children: TicketKey[];
  blocked_by: TicketKey[];
  /** Keys of the tickets this one blocks. */
  blocks: TicketKey[];
  blocked: boolean;
  release: string | null;
  position: number;
  comment_count?: number;
  last_comment_at?: Timestamp | null;
  created_by: Attribution;
  created_at: Timestamp;
  updated_at: Timestamp;
  version: number;
}

/** openapi BoardColumn: the first `per_column` tickets, `count` of all, and the cursor of the rest. */
export interface BoardColumn {
  status: string;
  label: string;
  color: string;
  kind: StatusKind;
  count: number;
  tickets: Ticket[];
  /** The cursor of `tickets?status=<status>&sort=position`; null when the column is complete. */
  next_cursor: string | null;
}

/** GET /projects/<key>/board */
export interface Board {
  project: Project;
  columns: BoardColumn[];
}

/** openapi Release (listReleases, newest first). */
export interface Release {
  name: string;
  created_at: Timestamp;
  created_by: Attribution;
  /** Tickets of this release currently in the released status. */
  ticket_count: number;
}

/** What the board page holds (api.js loadBoardView): the board with every column complete (each `next_cursor`
 * followed), plus the project's releases, newest first. */
export interface BoardView extends Board {
  releases: Release[];
}

// ---- one ticket ------------------------------------------------------------------------------------------

/** openapi Comment (listComments, oldest first). */
export interface Comment {
  id: number;
  ticket: TicketKey;
  author: Attribution;
  body: string;
  created_at: Timestamp;
}

/** openapi HistoryEntry (listHistory, oldest first). */
export interface HistoryEntry {
  id: number;
  field: string;
  old: string | null;
  new: string | null;
  actor: Attribution;
  created_at: Timestamp;
}

/** The ticket dialog's ticket (api.js getTicketDetail): getTicket plus its listComments and listHistory. */
export interface TicketDetail extends Ticket {
  comments: Comment[];
  history: HistoryEntry[];
}

// ---- events (the activity feed) --------------------------------------------------------------------------

/** openapi TicketSummary: the ticket as it was when the event happened (absent on backfilled events). */
export interface TicketSummary {
  key: TicketKey;
  title: string;
  status: string;
  type: string;
  priority: string;
  assignee: string | null;
}

/** openapi Change: old/new, or `changed` for text that is not repeated (description). */
export interface Change {
  old?: string | number | boolean | string[] | null;
  new?: string | number | boolean | string[] | null;
  changed?: boolean;
}

/** openapi Event (listEvents). `data` holds what x-event-types lists per type; the board reads ticket events. */
export interface Event {
  id: string;
  type: string;
  occurred_at: Timestamp;
  project: string | null;
  subject: { type: string; key: string };
  actor: Attribution;
  request_id: string;
  data: {
    ticket?: TicketSummary;
    comment?: { id: number; body: string };
    changes?: Record<string, Change>;
    from?: string | null;
    to?: string | null;
    release?: string;
    /** ticket.created on a backfilled event (TKT-106 G1): the status it was created in. */
    status?: string;
    backfilled?: boolean;
    [k: string]: unknown;
  };
}

/** openapi EventPage: `next_cursor` is always there; `has_more` says to ask again. */
export interface EventPage {
  items: Event[];
  next_cursor: string;
  has_more: boolean;
}

/** One change as the activity feed shows it (feed.js eventChanges): a ticket event split per field, newest first
 * in a list. `actor` is who did it as a key (api.js actorOf().key): the principal under accounts, else the agent. */
export interface ActivityEntry {
  ticket: TicketKey;
  title: string;
  type: string;
  /** 'created', 'status', 'comment', 'labels', 'assignee', ... */
  field: string;
  old: string | null;
  new: string | null;
  actor: string;
  /** The name to show for `actor` (api.js actorOf().label), and whether `actor` is an authenticated principal. */
  by?: string;
  account?: boolean;
  /** The service token the change was written through (actorOf().token), '' or absent when none. */
  token?: string;
  at: Timestamp;
}

// ---- labels, releases ------------------------------------------------------------------------------------

/** listLabels items */
export interface LabelCount {
  label: string;
  count: number;
}

/** POST /projects/<key>/releases: the release plus the tickets this request released. */
export interface ReleaseResult extends Release {
  tickets: TicketKey[];
}

// ---- workflows (TKT-35) ----------------------------------------------------------------------------------

/** listWorkflows items (also ?project=<key>), createWorkflow, updateWorkflow */
export interface Workflow {
  id: number;
  name: string;
  description: string;
  statuses: Status[];
  visibility: 'all' | 'selected';
  builtin: boolean;
  /** Keys of the projects using it. */
  used_by: string[];
  /** Status id -> tickets in it, across the projects using it. */
  usage: Record<string, number>;
  /** Keys of the projects that may use it when visibility is 'selected'. */
  projects: string[];
  created_at: Timestamp;
  updated_at: Timestamp;
  version: number;
}
