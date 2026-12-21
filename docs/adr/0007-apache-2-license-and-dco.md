# 0007. Apache-2.0 licence with DCO sign-off, no CLA

- Status: Accepted
- Date: 2026-11-10
- Deciders: the owner
- Tickets: TKT-53 (decision), TKT-61 (LICENSE, SECURITY.md, CONTRIBUTING.md), TKT-46 (income later)

## Context

The repository is going public. With no licence, nobody may legally use or contribute to it. The owner
wants to keep the option of paid add-ons later.

## Decision

- The code is licensed under **Apache-2.0** (explicit patent grant and patent-retaliation clause).
- Contributions need a **Developer Certificate of Origin** sign-off (`git commit -s`). No CLA.
- Paid add-ons, if any, are separate closed-source code that runs beside or on top of Lesto, not a
  relicensed core.

## Alternatives considered

- **MIT.** Shorter, but no patent grant.
- **AGPL or BSL.** Protects against hosted competitors but deters adoption and contributors.
- **CLA.** Would allow relicensing contributions; adds friction and was not needed for the chosen
  open-core shape.

## Consequences (architectural)

- Paid add-ons must be possible **without** modifying the core. That makes stable extension points
  part of the architecture: the public REST API with tokens (ADR-0006), outbound webhooks (TKT-92),
  and MCP. The core should not grow private hooks that only closed code uses.
- Bundled assets need compatible licences: self-hosted fonts (TKT-58) and portraits (TKT-59) must be
  Apache-compatible and listed in a NOTICE file if their licences require it.
- ADR-0001 (no dependencies) keeps licence compliance trivial.
- CI should check the DCO sign-off on pull requests (TKT-69 or TKT-61).
