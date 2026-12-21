---
description: Plan a feature investigation (Phase 1); after operator approval, execute only the approved test cases (Phase 2). Maintains analysis.md and its Notion page.
agent: app-mapper
subagent: true
---

Investigate one feature on one target host, in two phases.

## Progress updates

Keep the operator informed in simple, conversational language during execution;
follow `shared/workflows/progress-updates.md`.

## Arguments

- `$1` — program slug (required)
- `$2` — target hostname (required, for example `clients.acme.test`)
- `$3` — feature slug (required, for example `billing-portal`)
- `$4` — phase (optional): `plan` or `hunt`. Default `plan`.
- `$5` — Phase 2 only: `all`, or a comma-separated list of case IDs such as
  `TC-01,TC-03`. Default `all`.

For `hunt`, the delegation prompt must also contain the exact approval phrase
from the current conversation. It is not a command argument and is never read
from disk.

Examples:

```text
/app_map acme clients.acme.test billing-portal
/app_map acme clients.acme.test billing-portal hunt
/app_map acme clients.acme.test billing-portal hunt TC-01,TC-03
```

`main` is still a legal slug; it names the pre-existing investigation directory
for a host. It is not a default and is never assumed.

## Resolve inputs

Resolve program context from disk. The approval phrase and approved case IDs are
the only inputs that come from the caller's delegation prompt; never read them
from disk or reuse an earlier approval.

1. Program directory: `programs/$1`. Require `program.md` and `scope.md`. If
   either is missing, stop and return `blocked: program context missing`.
2. Host: `$2`. Reject URLs, wildcards, ports, and lists.
3. Feature: `$3`. Required. It must match `^[a-z0-9][a-z0-9-]{0,40}$`. If it is
   missing, stop and return `blocked: feature slug required`.
4. Phase: `$4` or `plan`. Anything other than `plan` or `hunt` is
   `blocked: unknown phase`.
5. Case set: `$5` or `all`, Phase 2 only, together with the exact approval phrase
   from the current conversation. Both are required for `hunt`; neither is read
   from disk.
6. Investigation directory:
   `programs/$1/targets/$2/investigations/$3/`.
   Require `README.md`; if it is missing, return
   `blocked: investigation not initialized; ask Hunter to start it`.
7. Scope file: absolute path to `programs/$1/scope.md`.
8. Report the resolved absolute paths and phase at the top of your summary.

## Preconditions

- The scope block in `scope.md` must parse.
- Scope-check the host with the shared launcher:
  `python scripts/bbh_cli.py scope check --scope <scope> --kind host --value <host>`
  `out_of_scope` or `ambiguous` means stop immediately and report the result.
- Read `program.md`. Do not create an account unless it explicitly permits
  account creation and the operator authorised it.
- Live work uses Playwright MCP for the browser and Burp MCP for Proxy history.
  If either is unavailable, return `blocked: engine unavailable — <reason>`; do
  not fall back to a recon-only document.
- Phase 2 additionally requires `analysis.md` with test cases and a non-empty
  approved set. Missing document is `blocked: no test plan`; empty set is
  `blocked: no approved test cases`.
- Every navigation and request in either phase follows the per-URL scope gate.

## Execute

Follow the `app-mapper` agent instructions.

- `plan`: Phase 1 only. Explore, correlate with Recon artifacts, write the seven
  sections, propose test cases as `Ready for Review`, push the page. Send no
  modified requests.
- `hunt`: Phase 2 only. Resume from `analysis.md`, execute only the approved case
  IDs, append results to `Hunting Execution`, and push the page. Sections 1–5 are
  immutable. Section 6's test-case content and order are immutable, except that
  an explicitly approved case's `Status` may change from `Ready for Review` to
  `Approved`. Section 7 is append-only.

## Outputs

```text
programs/<program>/targets/<host>/investigations/<feature>/analysis.md
programs/<program>/targets/<host>/investigations/<feature>/evidence/live/
programs/<program>/targets/<host>/notes/http/            # Phase 2 replays
```

## Return

Return only the `Stage result` block defined in the agent instructions. Do not
include the document itself.
