# types/

Hand-written TypeScript declarations for the web app, checked with `tsc --noEmit` (ADR-0011).
Nothing here is served or shipped: browsers run the plain JS in `static/`, and these files only feed the
type checker.

- `api.d.ts`: the legacy /api request and response shapes the web app uses, written by hand in step 4
  (TKT-132); `static/js/api.js` (the only code that calls `fetch`) and `state.js` use them. Later generated
  from OpenAPI (TKT-77, TKT-104).

Run the check with `bin/typecheck` (needs Node 22 and npm; optional, see CONTRIBUTING.md). `bin/test`
doesn't need Node.
