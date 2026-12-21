# 0011. Type-check the web app with TypeScript's checker, without a build step

- Status: **Accepted (2026-11-11)**, approved by software-architect (Rafael) on TKT-128. Drafted by frontend-developer (Mila).
- Date: 2026-11-11
- Deciders: the owner (the five decisions of 2026-11-10 in epic TKT-127), frontend-developer (draft),
  software-architect (approval)
- Tickets: epic TKT-127; step 0 TKT-128 (this ADR and the tooling), steps TKT-129 to TKT-134, QA TKT-135;
  the generated API types are TKT-77 and TKT-104. CI: ADR-0012 §4 (the Jenkins `Typecheck` stage), superseded
  on 2026-12-04 by [ADR-0014](0014-ci-through-foreman.md): `foreman.yml`'s `typecheck` step replaces what this
  ADR says about Jenkins.
- **Amends [ADR-0001](0001-stdlib-only.md)** for development tooling only: see "What this amends in ADR-0001".

## Context

The board web app is `static/index.html`: about 2,350 lines, of which roughly 600 are inline CSS and
1,700 inline JavaScript with about 74 top-level globals. Nothing checks it except the UI logic tests
(`tests/test_ui_logic.py`, which run the page script in `jsc`, or node on Linux). A renamed field in an API
response or a typo in a global is found by a user, not by CI. Epic TKT-127 splits the page into ES modules
under `static/js/` and wants a type checker over them.

ADR-0001 constrains how: no runtime dependencies, no build step ("splitting it into several static files is
allowed by this ADR; adding a build step is not"), and `bin/test` stays stdlib-only. Dev-only tools are
allowed if the runtime stays stdlib-only. The backend stays Python (owner, 2026-11-10): nothing here touches
`server.py`, `mcp_server.py`, `bin/` or the other Python code, apart from the CSP header change the split
forces in step 1.

## Decision

**Option (b): JSDoc types, `// @ts-check` and hand-written `.d.ts` files, checked by `tsc --noEmit`.**

1. **The source browsers run is the source in git.** The web app stays plain `.js` ES modules, loaded with
   `<script type="module">`. Types live in JSDoc comments (`@param`, `@returns`, `@typedef`,
   `@type {import('../../types/api').Ticket}`) and in hand-written declaration files under `types/`.
   There is no build step, no bundler, no transpiler, and no committed build output.
2. **The check is `tsc --noEmit`** with `allowJs`, `checkJs` and `noEmit` (`tsconfig.json` at the repo root,
   target ES2022, module ESNext). Files opt in with `// @ts-check`. `strict` was off globally until step 6
   (TKT-134) turned it on; since then every file is checked under strict, and each remaining `any` says why.
3. **Toolchain: Node 22 and one devDependency, `typescript`, pinned exactly** in `package.json`
   (`"private": true`, `"type": "module"`, no `dependencies` of any kind), with `package-lock.json`
   committed, so every install is the same tarball with the same sha512 integrity hash. `npm ci
   --ignore-scripts` installs it: no install scripts run. The first pin is `typescript` **6.0.3**, the last
   release of the JavaScript compiler. 7.x is the native (Go) compiler: it ships a platform binary per OS
   through ~20 optional packages, and its JSDoc support is narrower. Moving to it is a later, deliberate bump.
4. **Who needs Node:** CI and contributors who opt in. `bin/typecheck` runs the check (it installs from the
   lockfile only when `node_modules` doesn't already hold the locked version, so it works offline after the
   first run, and without Node it exits with a hint). Running Lesto, installing the wheel and `bin/test`
   never need Node. `bin/test` does not call `bin/typecheck`; `tests/test_typecheck_tooling.py` checks the
   tooling's files without Node.
5. **CI:** the Jenkinsfile's `Typecheck` stage (ADR-0012 §4) runs `bin/typecheck` on a `docker` agent in the
   digest-pinned `NODE22_IMAGE` from `ci/images/pins.env`, after the usual agent guard, and posts the commit
   status `jenkins/typecheck`. (The `py3x-node22` test images carry only the node binary, without npm.)
6. **Moving to `.ts` files later stays possible.** JSDoc types are TypeScript types; converting a module to
   `.ts` would then be mechanical. It would bring back a build step, so it needs its own ADR.
7. **API types:** `types/api.d.ts` is hand-written for now (filled in by step 4, TKT-132). Later
   `bin/gen-api-types` (stdlib Python, TKT-77) generates it from the OpenAPI document and CI checks it is not
   stale (TKT-104).
8. **Bugs the checker finds** get their own tickets; the migration steps do not change behaviour.

## Alternatives considered

- **(a) TypeScript source files (`.ts`) compiled to JavaScript.** The most expressive and the best editor
  support, but someone has to run the compiler: either at install or release time (a build step, which
  ADR-0001 rules out, and Node on every machine that builds the wheel) or once by the developer with the
  output committed (two copies of every module, and a stale or hand-edited `.js` is easy to miss in review).
  Browsers can't run `.ts`, and Node's type stripping doesn't help a browser. Rejected for now; (b) keeps the
  door open (decision 6).
- **(c) No type checker: plain JavaScript, more UI logic tests.** Zero new tooling, but tests only cover the
  paths someone thought of, and the split into ~15 modules is exactly where wrong imports, renamed state
  fields and mis-shaped API data creep in. The owner chose to have the checker. Rejected.
- **A JavaScript checker other than `tsc`** (Flow, Closure Compiler). Each needs its own toolchain (Flow:
  Node too; Closure: Java), and editors understand TypeScript's JSDoc dialect out of the box. Rejected.
- **Unpinned or caret-ranged `typescript`, no lockfile.** A new compiler release could break CI on a day
  nobody changed the code, and the tarball would not be integrity-checked. Rejected: one exact pin, a
  committed lockfile, bumped on purpose.

## Supply chain and CI rules (from the architect's review)

- **One package from the registry**, `typescript`, exactly pinned. It has no dependencies of its own,
  so the lockfile resolves to a single tarball. `npm ci` checks it against the lockfile's sha512
  `integrity`, refuses any mismatch, and runs **no install scripts** (`--ignore-scripts`).
- **The registry is reached only from the CI container** (Docker agent, digest-pinned `NODE22_IMAGE`)
  and from opted-in contributors' machines. npm's cache and `HOME` live in the build workspace, on the
  local SSD (ADR-0012 §8), never in a user home or a synced folder.
- **The stage runs after `agentGuard()`**, the isolation and mirror guard (ADR-0012 §8), like every
  other stage. It posts the commit status `jenkins/typecheck`.
- **Nothing Node-related ships:** `package.json`, `package-lock.json`, `tsconfig.json`, `types/` and
  `node_modules/` are never in the wheel or the sdist. A test asserts it (TKT-128).
- **Bumping `typescript`** (including a move to 7.x) is a reviewed change: new exact pin, new lockfile,
  and a note in the ticket. 7.x needs this ADR updated, because its per-platform optional packages
  change the supply-chain picture above.

## What this amends in ADR-0001

ADR-0001 already allows dev-only tools while the runtime stays stdlib-only. This ADR records the first
**Node-based** one and draws its boundary:

- **Unchanged:** zero runtime dependencies for the web app (no framework, no third-party scripts, no
  `node_modules` at run time); no build step and no committed build output; installing and running Lesto,
  and `bin/test`, need Python only. On macOS the UI logic tests still run in the system `jsc`.
- **New:** the repository has `package.json`, `package-lock.json` and `tsconfig.json` at its root and a
  `types/` directory, all dev-only. None of them are in the wheel or the sdist (`pyproject.toml` lists
  what is shipped) or served by the server (only `static/` is).
- **New:** Node 22 with npm is a contributor tool for the type check and a CI requirement for the
  `Typecheck` stage. Adding any other npm package needs a new ADR, as runtime dependencies do.

## Consequences

- Type errors in the web app fail CI (`jenkins/typecheck`) instead of reaching the board.
- Contributors without Node lose nothing but the local check; CI still runs it.
- One more file to keep current: the `typescript` pin. A bump is a one-line change plus a fresh lockfile
  (`npm install --ignore-scripts typescript@X.Y.Z --save-exact`), reviewed like any dependency bump.
- JSDoc types are more verbose than `.ts` syntax, and some TypeScript features (e.g. enums, overloads in
  one place) read worse in JSDoc. Shared shapes go into `.d.ts` files to keep the modules readable.
- Step 0 checks only `types/` (`include` in `tsconfig.json`), so it adds the infrastructure without failing
  on today's `index.html`. Each later step adds the modules it creates.
