---
description: Run the JavaScript intelligence and source-code review stage for a program in a background child session
agent: js-analysis
subagent: true
---

Run the JavaScript intelligence and source-code review stage.

## Progress updates

Keep the operator informed in simple, conversational language during execution;
follow `shared/workflows/progress-updates.md`.

## Arguments

- `$1` — program slug, or a wildcard scope declaration such as `*.example.com`
- `$2` — optional JS URL list path, or a run ID to resume

## Program bootstrap (wildcard first argument)

If `$1` starts with `*.`, it is an operator-declared wildcard scope, not a
program slug. Follow `shared/workflows/program-bootstrap.md` exactly:

1. Run `python scripts/bootstrap_program.py --wildcard "$1"`.
2. On any non-zero exit, stop and report the JSON `error`, `conflicts`, and
   `warnings` verbatim.
3. Use the returned `program`, `program_dir`, and `scope` below.

Bootstrap never edits an existing program. A wildcard is not official program
authorization. When `$1` is a wildcard, `$2` may only be an input path or a run
ID; the wildcard already fixes the program and scope.

## Resolve inputs yourself

Do not rely on the parent conversation. Resolve everything from disk:

1. Program: bootstrap `program` when `$1` was a wildcard; otherwise `$1` is the
   slug. If empty, stop and return `blocked: program slug or wildcard required`.
2. Program directory: `programs/<program>`. Required files: `program.md`,
   `scope.md`. Missing either one means `blocked: program context missing`.
3. Scope file: absolute path to `programs/<program>/scope.md`.
4. JS URL list, in priority order:
   - `$2` when it is a path ending in `.txt` that exists
   - newest `programs/<program>/recon/urls/<run_id>/processed/categories/javascript.txt`
   If none exists, stop and return
   `blocked: no JavaScript URL list (run /urls_enum first)`.
5. Optional run ID: `$2` when it is not an existing `.txt` path and matches an
   existing run ID under `programs/<program>/recon/javascript/`; otherwise let
   `runs init` create or resume the run.
6. Output root: `programs/<program>/recon/javascript/`.
7. URL recon context for correlation: newest
   `programs/<program>/recon/urls/<run_id>/processed/urls.txt` (and
   `AllURLs.txt` when present). Pass these to `js correlate` only when they
   exist; never fail if they are absent.
8. Burp history: best effort. If Burp MCP is connected and exposes a Proxy
   history read tool, export in-scope history to a local file under the run's
   `raw/` directory and pass it with `--burp-history`. If not, omit it and
   record `burp_history: not_available`; never claim absence from Burp without
   data and never block on Burp.
9. Report the resolved absolute paths at the top of your summary.

## Preconditions

- `scripts/bbh/cli.py` and `scripts/bbh_cli.py` must exist and expose `js enum`,
  `js fetch`, `js extract`, `js tools parse`, and `js correlate`. If either file
  is missing, stop and return exactly:
  `blocked: Phase 3 shared utilities not implemented`.
- `shared/tools.json` must contain the approved `stage: javascript` entries:
  `jsecret`, `mantra`, `jsleak`, `secretfinder`, and the `go-toolchain` helper.
  JSluice is not part of this workspace. If an approved executable is missing,
  follow `shared/tools-policy.md` to install it from pinned metadata and verify
  its sha256; on failure stop and return `blocked: approved JavaScript tool
  unavailable`. Never substitute another tool.
- The JSON scope block in `scope.md` must parse. If not, stop and return
  `blocked: invalid scope data`.
- Show exclusions and restrictions before running. If a restriction prohibits a
  technique, skip that step and report why; do not block unrelated steps.
- Notion (`notion-bb` only) and `app-mapper` are optional and best effort. Their
  failure must never block local analysis.

## Execute

Follow the workflow in the `js-analysis` agent instructions:

1. `runs init` and `js enum` for current plus Wayback historical JS URLs.
2. `js fetch` for scope-gated download with bounded concurrency, limits, dedupe,
   resume, URL→file mapping, reachability, and classification. Never execute
   downloaded JavaScript.
3. Run the two concurrent tracks:
   - Track A: `js extract` on local files, then run `jsecret`, `mantra`,
     `jsleak` (URL-only tools fetch URLs themselves; feed only entries from
     scope-validated `raw/url-file-map.jsonl` with status `downloaded` or
     `duplicate`, using each entry's `url` field; bounded chunks for `jsecret`)
     and `SecretFinder` (Git Bash `file:///` loop over local files), then
     `js tools parse` per tool.
   - Track B: independent agent source review of the downloaded files, writing
     `processed/endpoints-agent.txt`, `processed/agent-notes.md`, and
     `processed/feature-notes-agent.md` separately from tool outputs.
4. `js correlate` with URL enumeration context, optional Burp history (or
   `burp_history: not_available`), agent endpoints/notes, and feature notes.
   It writes the required stage files, separate tool/agent endpoint outputs,
   correlated endpoints/secrets, historical/unobserved endpoints,
   prioritized-findings, correlation report, and feature notes.
   Every endpoint, host, or URL discovered in tool output must be freshly
   scope-revalidated against the current `scope.md` before being treated as an
   eligible finding or investigated further. Flag out-of-scope, ambiguous, or
   unrevalidated results with the reason and evidence; never automatically
   test, request, follow, or hand them to App Mapper. Present flagged items and
   their scope status to the operator, who makes the final decision on whether
   to proceed.
5. Preserve full secret values locally, in private Chat, and on the designated
   writable `notion-bb` JS notes page only; mask values in summaries and never
   commit or push secrets, raw output, program data, tool binaries, or
   investigation evidence. Validation only when the program permits it and the
   operator explicitly authorizes a specific safe check.
6. Notion: discover existing program pages with `notion-bb` (`API-post-search`),
   reuse an appropriate parent page, and append/update concise JS notes. Never
   write to `notion-main`. If Notion fails, record the reason and continue.
7. App Mapper: optionally invoke `app-mapper` for a deeper in-scope feature
   investigation; App Mapper owns its `analysis.md` and feature page. Never
   write App Mapper files yourself; failure never blocks local analysis.
8. Update run metadata and summaries, then run
   `python scripts/bbh_cli.py runs verify --program <program> --run-id <run_id> --stage javascript`
   and confirm required files exist and are non-empty.

## Outputs

```text
programs/<program>/recon/javascript/<run_id>/{raw,processed,rejected,logs}/
programs/<program>/recon/javascript/<run_id>/summary.md
programs/<program>/recon/runs/<run_id>/run.json
```

## Return

Return only the `Stage result` block defined in the agent instructions. No file
contents, endpoint dumps, raw tool output, or secret values.
