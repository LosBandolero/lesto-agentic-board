# Lesto API: compatibility and deprecation policy

*Status: draft by business-analyst (Iris) for TKT-110, for acceptance by product-owner (Nora).
Source of truth for the rules: [ADR-0009](../adr/0009-public-api-v1.md) §1, §2, §8 and §13, plus owner
decision O1 (2026-11-10). If this page and the ADR disagree, the ADR wins and this page is a bug.*

This page tells you, as someone who builds on the Lesto API, what we promise not to break, how much
warning you get before anything goes away, and what you have to do on your side to stay compatible.
What actually changed in each release is in the [API changelog](CHANGELOG.md).

## 1. When the promise starts

- The promise covers **`/api/v1`** from the **public launch release** onwards.
- Before that release, `/api/v1` is a **preview**. It may still change, and every change is listed in
  the changelog under "Unreleased" or the preview release it shipped in. We avoid breaking changes in
  the preview too, but we don't promise it.
- The unversioned **legacy `/api/...` routes are not covered** by this promise. They were never public.
  See [section 7](#7-the-legacy-unversioned-api).

## 2. How versions work

- The **major version** is in the path: `/api/v1`. It changes only for a breaking change.
- The **minor version** (`1.0`, `1.1`, ...) goes up with each release that adds something to the API.
  The server reports it; you never send it:
  - in the `API-Version` response header on every v1 response, for example `API-Version: 1.3`;
  - as `api_version` in `GET /api/v1/meta`.
- `GET /api` lists the major versions the server offers, for example `{"versions": ["v1"]}`. While two
  majors are supported side by side (section 5), both appear there.
- The changelog groups API changes by minor version and names the Lesto release each one shipped in.

## 3. What can change inside v1 (additive changes)

These may happen in any minor release, without notice. Your integration must tolerate them (section 6).

- New endpoints.
- New optional query parameters and new optional request body fields.
- New fields in responses, including new fields in error bodies and in events.
- New values of **open enums**: ticket `type`, `priority`, `status_kind`, event types, error codes and
  `details[].code`. Status ids are defined per workflow by each team, so they were never a fixed list.
- New error codes, within the HTTP status that fits.
- New event types in the change feed.
- New optional request or response headers.
- Loosening a limit: a larger maximum length, a larger page size maximum, a validation rule that now
  accepts more input.
- More precise timestamps (for example fractional seconds on top of today's whole seconds).

## 4. What counts as breaking (only in a new major version)

- Removing or renaming an endpoint, field, query parameter, error code or event type.
- Changing a field's type or its meaning.
- Making something that was optional required.
- Changing a default: the default sort order, the default page size.
- Changing which HTTP status or error code a condition returns.
- Tightening validation, so that input that used to be accepted is now rejected.
- Removing a value from a closed enum.

**The one exception: security fixes.** If keeping a behaviour would leave Lesto installations
vulnerable, we may tighten it inside v1 (for example a lower size limit or a stricter check). Every
such change is listed in the changelog under **Security**, with what changed and why, in the release
that ships it.

**Not covered at all:**
- Anything marked `x-unstable` in the OpenAPI document. Today that is only the `ui` block of
  `GET /api/v1/meta`, which exists for the web UI and changes with it.
- The `Server` response header, the text of `message` fields, the format of token values (they are
  opaque; a cosmetic prefix may change), and the order of fields in a JSON object.
- Error **messages**. Branch on `error.code`, never on `error.message`.

## 5. Deprecation and removal

When we decide something in v1 should go away, it is **deprecated** first. Deprecated things keep
working exactly as before until they are removed.

**How you find out**, all at the same time:
1. An entry under **Deprecated** in the [API changelog](CHANGELOG.md), naming what is deprecated, what
   to use instead, and the earliest removal date.
2. The OpenAPI document marks the operation, parameter or field `deprecated: true`.
3. Every response from a deprecated endpoint, or to a request that uses a deprecated parameter,
   carries:
   - `Deprecation` ([RFC 9745](https://www.rfc-editor.org/rfc/rfc9745)): when it was deprecated;
   - `Sunset` ([RFC 8594](https://www.rfc-editor.org/rfc/rfc8594)): the earliest date it may stop
     working, once that date is set;
   - `Link: <...>; rel="deprecation"`: a link to the changelog entry that explains it.

   A deprecated **response field** can't carry its own header, so for fields the changelog and the
   OpenAPI document are the notice.

**How long you get.** Something deprecated in v1 is removed only when **both** are true:
- at least **6 months** have passed since the deprecation was announced, **and**
- at least **one minor release** has shipped with the deprecation in place;

**and** the removal happens only in a **new major version** (v2). Nothing is ever removed from v1
itself. In practice: v1 can carry deprecated items for its whole life; you move off them when you move
to v2.

**When a new major version ships:**
- The previous major keeps working for at least **6 months** after the new one ships. Both are served
  side by side during that time, and `GET /api` lists both.
- The old major's responses carry `Deprecation` and `Sunset` headers from the day the new major
  ships.
- The changelog gets a migration section listing every difference between the two majors.

## 6. What we expect from your integration

These are the client-side half of the promise. An integration that follows them keeps working across
every v1 minor release.

- **Ignore fields you don't know**, in responses, error bodies and events.
- **Handle enum values you don't know** (a new ticket `type`, a new event type, a new `status_kind`).
  Skip them or treat them generically; don't crash.
- **Handle error codes you don't know by their HTTP status class.** A new 4xx code is still a client
  error; a 5xx is still worth a retry with back-off.
- **Branch on `error.code`, not `error.message`.**
- **Treat cursors and token values as opaque strings.** Don't parse, build or compare them, apart from
  storing an event cursor and sending it back.
- **Accept fractional seconds** in timestamps.
- **Don't depend on field order** in JSON objects.
- **Watch for `Deprecation` and `Sunset` headers.** Logging a warning when one shows up is enough to
  hear about a removal months ahead.

## 7. The legacy unversioned `/api`

The unversioned `/api/...` routes (used by older versions of the web UI, CLI and MCP server) are frozen
legacy aliases. They were never a public API, so sections 1 to 5 do not apply to them.

- They keep today's request and response shapes and get no new features.
- Until they are removed, every legacy response carries `Deprecation`, `Sunset` (the date of the
  removal release, once it is set) and `Link: </api/v1/...>; rel="successor-version"`.
- **They are removed in the first minor release after the public launch** (owner decision O1,
  2026-11-10). The launch changelog announces this as a separate note.
- If you have scripts on `/api/...`, move them to `/api/v1` before that release. The
  [integration guide](../integration-guide.md) shows the v1 way to do each common job.

## 8. How the promise is enforced

- The contract tests (TKT-108) compare the served OpenAPI document with a frozen baseline that may only
  grow, and fail `bin/test` on any change that section 4 calls breaking. Golden tests cover what a
  schema can't show: default sort and page size, which status and code each condition returns, and
  the legacy response shapes.
- **For contributors:** if the contract tests fail on your change, read this page first. Either make
  the change additive (a new optional field instead of a renamed one, for example), or deprecate the
  old behaviour here and in the changelog and keep it working. Regenerating the baseline is an explicit
  step, and its commit must name the `api_version` minor bump and the changelog entry. The step is
  `bin/api-baseline`: it prints the changes, records additive ones in
  `docs/api/openapi-v1.baseline.json`, and refuses breaking ones unless you pass
  `--accept-breaking "<reason>"` (preview period or a security fix), which writes the reason into the
  changelog.

## 9. Open points for acceptance

For product-owner (Nora) and software-architect (Rafael) before this is marked accepted:

1. **`Deprecation` header value.** ADR-0009 §1 and O1 say legacy responses send `Deprecation: true`.
   That is the value from the IETF draft. The published RFC 9745 defines the value as a date
   (structured-field date, for example `Deprecation: @1767225600`), and `true` is not valid under it.
   This page follows RFC 9745 and says "when it was deprecated". Proposal: the ADR switches to the RFC
   9745 date form for both v1 deprecations and the legacy routes. The contract tests (A.6) should pin
   whichever form is chosen.
2. **Support level of the previous major during its 6 months.** The ADR says it "keeps working". This
   page promises only that. If we also want to promise security fixes for it during that window, say
   so here.
3. **"6 months and one minor release" is a floor.** This page states it as "both must be true" and
   removal only in a new major, which is the AC on TKT-110. Confirm that this is the wording you want
   published.
