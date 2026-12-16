# Investigations

An investigation covers one feature on one target host: what it does, how it
behaves, what was tested, and what was found. **Local Markdown is the source of
truth. One Notion page per feature mirrors it for reading and review.** Only the
`app-mapper` explores the live application and sends requests, and only for a URL
that passed the scope check and that `AGENTS.md` §1 rule 2 authorizes. Nothing
here bypasses scope or confirms a vulnerability.

## Layout

```text
programs/<program>/targets/<host>/investigations/<feature>/
├── README.md              # index: identity, scope hash, Notion page ID (Hunter only)
├── analysis.md            # app-mapper only: mirror of the feature page
└── evidence/              # curated exports, screenshots, saved exchanges
```

Existing `targets/<host>/recon/`, `notes/`, and `findings/` keep their current meaning
and are not replaced by this structure.

`Test Accounts` is the only table on the feature page and the only place a
credential is stored. The mirror contains no credentials.

## Naming

- `<host>` is one lowercase hostname that already passed `scope check`. No wildcards,
  schemes, ports, or paths.
- `<feature>` matches `^[a-z0-9][a-z0-9-]{0,40}$` and names one feature on that host.
- A second feature on the same host is a sibling directory with a different name.

## Ownership

| File / page | Owner |
| --- | --- |
| `README.md` | Hunter |
| `analysis.md`, feature page (create and content) | app-mapper |
| report drafts | report |

Only the owner writes a file. Other agents read it. One exception: `app-mapper`
writes the `Feature page` ID field of `README.md` when it creates the page, and
nothing else in that file.

## Two phases

One investigation runs in two invocations, with the operator in between.

1. **Phase 1 — plan.** `app-mapper` explores the feature, correlates it with Recon
   artifacts, and writes the seven sections. Test cases are `Ready for Review`.
   No modified requests, no fuzzing, no validation. Burp MCP is used for Proxy
   history and liveness only.
2. **Approval.** The operator reads the page and replies `Start Hunting`,
   `ابدأ Hunting`, or `Start Hunting: TC-01,TC-02`. Nothing between the two phases
   is approval; a previous approval never carries over. Hunter verifies the
   operator's message in the current conversation and passes the exact phrase and
   approved IDs to `app-mapper`. This is prompt-level protection, not technical
   verification of message provenance.
3. **Phase 2 — hunt.** `/app_map <program> <host> <feature> hunt <ids>` resumes
   from `analysis.md`, executes only those IDs, and appends results to
   `Hunting Execution`. Sections 1–5 are immutable. Section 6's test-case content
   and order are immutable, except that an explicitly approved case's `Status`
   may change from `Ready for Review` to `Approved`. Section 7 is append-only.

## Live investigation (app-mapper only)

Active testing is allowed only for a URL that is inside the declared program
scope and permitted by `program.md`. Before every request sent through Burp MCP
(`send_http1_request`, `send_http2_request`), and before every browser navigation
or interaction, validate the full URL:

```sh
python scripts/bbh_cli.py scope check --scope <scope.md> --kind url --value <url>
```

- `in_scope`: continue.
- `out_of_scope`: block. Do not send.
- `ambiguous`: stop and ask the operator.

Burp Project Scope is not an enforcement mechanism. Do not rely on it.

- Phase 1: explore only the investigation host. Never navigate to an external
  host. A redirect or link to another host stops the walk: do not follow it, even
  when that host is in scope. Identify and document the dependency passively.
- Burp MCP is read-only in Phase 1: Proxy history and `output_project_options`
  only. Sends belong to Phase 2 and to a specific approved case.
- An external dependency the page loads, such as `api.example.com`, is recorded as
  a dependency and checked against `scope.md`. If it is missing or ambiguous, ask
  the operator; never add it to scope automatically.
- Phase 2: direct navigation to a dependency is allowed only when the operator
  explicitly authorizes it, updates `scope.md`, the program permits testing it,
  and an approved test case names it. Run the URL scope check before every
  navigation and request.
- Never automatically follow an external link or redirect to another host. Stop
  unless the destination is independently authorized and explicitly included in
  the approved test case.
- Authenticate in this order: existing session, an existing investigation test
  account, operator-supplied test credentials, then OTPKit only if `program.md`
  explicitly permits account creation and the operator approves it. Never bypass
  authentication or use personal data.
- Never pass `filename` to a Playwright browser tool; results come back inline.
  `browser_run_code_unsafe`, `browser_file_upload`, and `browser_drop` are denied
  to `app-mapper`.
- Redact cookies, tokens, OTPs, and personal data. Distilled evidence goes under
  `evidence/live/`; raw captures stay local and never go to Notion.

## Bootstrap (Hunter only)

1. Read `program.md` and `scope.md`; the JSON scope block must parse.
2. Scope-check the host:
   `python scripts/bbh_cli.py scope check --scope <scope.md> --kind host --value <host>`
   `out_of_scope` or `ambiguous` means stop; create nothing.
3. Create the directory tree and `README.md` (template below).
4. In Notion, search the exact feature title. If the page exists, record its ID
   in `README.md`. If it does not, leave creation to the app-mapper's first run.
   `Test Accounts` is a section of that page, not a child page. Restrict access
   to the page; its table holds credentials.
5. If Notion fails, write `notion: unavailable — <reason>` in `README.md` and continue.
   Local work is never blocked by Notion.

Resuming: if `README.md` exists, read it, report the artifact status, and offer the next
stage. Do not recreate directories or pages.

## README template

```md
# Investigation — <program> / <host> / <feature>

| Field | Value |
| --- | --- |
| Program | <program> |
| Host | <host> |
| Feature | <feature> |
| Scope hash | <sha256 of scope.md> |
| Created | YYYY-MM-DD |
| Phase | plan |
| Status | planning |

## Artifacts

| File | Owner | State |
| --- | --- | --- |
| analysis.md | app-mapper | not started |

## Notion

| Page | ID |
| --- | --- |
| Feature page | <id> |
```

Hunter refreshes the Phase, Status, and Artifacts rows when it resumes.
`Phase` is `plan` or `hunt`. `Status` is `planning`, `plan ready`, `hunting`, or
`paused`.

## Notion mirroring

```text
Bug Bounty Programs
└── <program>
    └── Application Map — <program> / <host> / <feature>   # one page per feature; access-restricted
```

The app-mapper, after writing its local file:

1. Read the `Feature page` ID from `README.md`. If there is none, create the page
   `Application Map — <program> / <host> / <feature>` under the program page and
   write that ID into the `Feature page` field of `README.md`. That field is the
   only part of `README.md` you may write.
2. Push the mirror verbatim:
   `API-update-page-markdown { page_id, type: "replace_content", replace_content: { new_str: <file>, allow_deleting_content: false } }`.
   The server expects `new_str` nested inside `replace_content`.
   In Phase 2, first carry forward any `Hunting Execution` block, prior result, or
   `Test Accounts` row the local file does not hold. Phase 2 never rewrites
   sections 1–5, never changes section 6's test-case content or order (an
   explicitly approved case's `Status` may become `Approved`), and only appends to
   `Hunting Execution`.
3. On 403/404/429: report `notion: failed — <reason>` and keep the local file. Do not retry in a loop.
4. Carry any existing `Test Accounts` table forward unchanged when rewriting the page, and keep it out of `analysis.md`.

Write GFM tables as input. `Test Accounts` is the only table the page may contain.
As verified in Stage 0, the markdown reader returns a table as `<table>` HTML;
never paste that back into the mirror. Regenerate from the local GFM source.
Keep the mirrored Markdown simple: headings, lists, tables, fenced code. No HTML,
no footnotes.

## Test accounts

Use this order when a run needs authentication:

1. Reuse an existing valid investigation test account if the `Test Accounts`
   table lists one. Do not create a duplicate for the same purpose.
2. Otherwise ask the operator whether to supply an account or approve creating
   one.
3. Create an account through OTPKit only after that approval and only when
   `program.md` permits account creation.
4. After a successful registration, the app-mapper records the account in the
   feature page's access-restricted `Test Accounts` table: email, password,
   account type, creation date, authentication method, and status.

Never store OTPs, cookies, session tokens, or authorization tokens. Credentials
live only in that table; never in `README.md`, `analysis.md`, evidence, Git, or
chat. That table is the only place in Notion that may hold a credential, and it
is never mirrored from a local file.

## What never goes to Notion

Raw HTTP dumps, cookies, `Authorization` values, API keys, tokens, personal data.
Summaries plus local paths only. The one exception is the `Test Accounts` table
on the feature page, which may hold the test account's email and password.
`programs/` is gitignored, so evidence stays local; Notion is the review surface,
not an evidence store.

## Status vocabulary

- Test-case plan status (section 6): `Ready for Review`, `Approved`, `Blocked`.
- Test-case result (section 7): `Testing`, `Validated`, `Not Vulnerable`, `Blocked`,
  `Needs Review`.
- Findings: `Potential`, `Needs Review`, `Confirmed`, `Rejected`.

Agents may propose `Validated` from execution evidence. Only the operator marks a
test case `Validated` or a finding `Confirmed`.

## Evidence homes

- Investigation-specific exports and screenshots: `investigations/<feature>/evidence/`.
- Live browser screenshots, distilled network captures, and JavaScript notes:
  `investigations/<feature>/evidence/live/`.
- Live HTTP exchanges produced through Burp: `targets/<host>/notes/http/` per
  `AGENTS.md` §8, cited from the investigation by relative path.

No copies. One artifact, one home.
