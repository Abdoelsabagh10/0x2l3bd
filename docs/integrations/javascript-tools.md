# JavaScript tools — installation and verification record

Verified 2026-12-21 on Windows with Python 3.13.5, Git 2.48.1, Node 22.14.0,
and a shared Go 1.27.5 toolchain installed under `tools/javascript/go/`
(gitignored). Only entries in `shared/tools.json` may be installed or executed.
The approved JavaScript tool set is `jsecret`, `mantra`, `jsleak`, and
`SecretFinder`; JSluice is not used.

## Shared Go toolchain

- Version: `go1.27.5 windows/amd64`
- Source: `https://go.dev/dl/go1.27.5.windows-amd64.zip`
- SHA-256: `d32fac0b088b92c35df5c230fd5e8a71f3b68c5196c5c53dd349cbcb989e1847`
- Path: `tools/javascript/go/bin/go.exe`
- Build settings: `CGO_ENABLED=0`, `GOTOOLCHAIN=local`, `GOOS=windows`,
  `GOARCH=amd64`, caches under `tools/javascript/.go/`.

## jsecret

- Repo: `https://github.com/raoufmaklouf/jsecret`
- Commit: `eb95d4c02687f2e55c22929e59e09140751085bb`
- Source archive SHA-256:
  `998be18244c64fc80808dc34e956dc1cc493fb8a292e7dd15e051d2cdcea3fa6`
- Build: native Windows `jsecret.exe` with Go 1.27.5; standard library only.
- License: no `LICENSE`/`COPYING` file and GitHub license `null`. Installed
  locally for operator use only; not redistributed.
- Input: HTTP/HTTPS URLs on stdin. No local-file mode; the tool fetches URLs
  itself.
- Flags: none. It starts an unbounded goroutine per stdin URL, so feed bounded
  URL chunks.
- Output: ANSI-colored lines `<url> <pattern-name> : <match>` with full values.
- Command: `tools/javascript/jsecret/jsecret.exe < <input> > <outfile> 2> <logdir>/jsecret.log`
- Controlled fixture test passed (fake AWS, Google, and Stripe keys detected).

## mantra

- Repo: `https://github.com/brosck/mantra`
- Commit: `6026816210df756f8cc8e9d637b9f49fb277a5f0`
- Source archive SHA-256:
  `e6592ff7df5bc0d03d0fed0151241cda79cad41cdfb4a0403cec20070108b8e8`
- Build: native Windows `mantra.exe` with Go 1.27.5; standard library only.
- License: GPL-3.0.
- Version: banner reports Version 3.2.
- Flags verified with `-h`: `-c` cookies, `-d` detailed, `-ep` extra regex,
  `-s` silent, `-t` threads (default 50), `-ua` user agent.
- Input: URLs containing `http` on stdin. No local-file mode; the tool fetches
  URLs itself.
- Output: ANSI-colored `[+] <url> [<match>]` lines with full values.
- Command: `tools/javascript/mantra/mantra.exe -t 4 < <input> > <outfile> 2> <logdir>/mantra.log`
- Controlled fixture test passed.

## jsleak

- Repo: `https://github.com/byt3hx/jsleak`
- Commit: `f625a968d57ddc741a20ca7528e8d24506304f36`
- Source archive SHA-256:
  `412f1d4edadaa25dcc4264cdca3c192800978e63d4e72f8fbfacaa7db2117802`
- Build: repository had `main.go` only and no `go.mod`. Initialized a module
  named `jsleak`, pinned `gopkg.in/yaml.v2@v2.4.0`, and built a native Windows
  `jsleak.exe` with Go 1.27.5 and `CGO_ENABLED=0`.
- License: no `LICENSE` file and GitHub license `null`. Installed locally for
  operator use only; not redistributed.
- Flags verified with `-h`: `-l` link finder, `-s` secret finder, `-t` YAML
  patterns, `-c` workers (default 10), `-e` complete URL, `-k` status.
- Patterns: `high-confidence.yml` from `mazen160/secrets-patterns-db` commit
  `24984df1a3f78475132ed183cebce4452b601161`, SHA-256
  `6ab0b72b1d107ef4039115036933fdf8c7cff6e4c0f59408dd1b65f618ccd3e1`.
  The repository's `trufflehog-v3.yml` was too noisy (Mapbox regex matched
  ordinary words) and is not the default.
- Input: URLs on stdin. No local-file mode; the tool fetches URLs itself.
- Output: `[+] Found [name] [value] [url]` and
  `[+] Found link: [link] in [url]`.
- Command: `tools/javascript/jsleak/jsleak.exe -l -s -t tools/javascript/jsleak/patterns/high-confidence.yml -c 4 < <input> > <outfile> 2> <logdir>/jsleak.log`
- Controlled fixture test passed.

## SecretFinder

- Repo: `https://github.com/m4ll0k/SecretFinder`
- Commit: `d06119dedd9c1505137d1ec4792d5d5b65c7425d`
- Source archive SHA-256:
  `6115443eca60eb95fc8af92013a43b1b5faf3d22f3a91e5910a81aba16bb7028`
- License: GPL-3.0.
- Install: source at `tools/javascript/secretfinder/src`, Python 3.13.5 virtual
  environment at `tools/javascript/secretfinder/venv`, and a lock file at
  `tools/javascript/secretfinder/requirements.lock.txt`:
  `certifi==2026.11.20`, `charset-normalizer==3.5.3`,
  `EditorConfig==0.17.1`, `idna==3.22`, `jsbeautifier==2.0.3`,
  `lxml==6.2.1`, `requests==2.34.2`, `requests-file==3.0.1`,
  `urllib3==2.8.1`.
- Input: URL, local file, folder, or wildcard via `-i`. On Windows, plain
  paths and wildcards fail because the tool builds an invalid `file://C:\...`
  URL. A proper `file:///C:/...` URI works. The verified invocation is a Git
  Bash per-file loop using `cygpath -m`:
  `for f in {input}/*; do tools/javascript/secretfinder/venv/Scripts/python.exe tools/javascript/secretfinder/src/SecretFinder.py -i "file:///$(cygpath -m "$f")" -o cli; done > {outfile} 2> {logdir}/secretfinder.log`
- Output with `-o cli`: `[ + ] URL: ...` followed by
  `<name>\t->\t<matched>` with full values. Always use `-o cli`.
- Known upstream issue: open issue #99 (`getContext` regex crash).
- Controlled fixture test passed.

## Approved workflow implementation

The JS Analysis workflow was approved after a successful single-file
end-to-end validation run:

- `js extract` runs on the local downloaded files.
- All four approved tools (`jsecret`, `mantra`, `jsleak`, `SecretFinder`) are
  launched concurrently with each other, while Track B (independent agent
  source review) runs during the same period.
- Each task has its own input, output, log, exit code, timing, and status; one
  tool's failure, timeout, or missing output must not cancel, block, or prevent
  the others from running. Existing command templates and concurrency/rate
  limits are preserved, and protected secret outputs stay under gitignored
  `programs/` artifacts.
- Parsing starts only after all four tools and Track B have completed. Each
  tool output is parsed separately, then `js correlate` merges the tracks and
  freshly revalidates discovered endpoints, hosts, and URLs against the current
  `scope.md`; rejected items are recorded with reasons.
- Out-of-scope, ambiguous, or unrevalidated tool output is never automatically
  tested, followed, or handed to App Mapper.

The validation run observed genuine overlap across all five tasks (0.035 s
launch spread and 1.132 s common overlap), zero tool errors, and successful
correlation with out-of-scope results rejected.

## Known limitations and future improvements

These are accepted for this release and do not block the workflow.

### URL-only tools and redirect scope

`jsecret`, `mantra`, and `jsleak` have no local-file mode and fetch URLs
themselves. The workflow does not start a loopback HTTP server or add extra
infrastructure. It feeds only URLs from scope-validated `url-file-map.jsonl`
entries with status `downloaded` or `duplicate` (each entry's `url` field) and
accepts that resources already downloaded by `js fetch` are fetched again.

The residual redirect risk is accepted: `jsecret` and `mantra` follow redirects
themselves, including cross-host redirects, without scope checks, while
`jsleak` does not follow redirects. Every endpoint, host, or URL discovered in
tool output is freshly revalidated against the current `scope.md` before being
treated as eligible; out-of-scope, ambiguous, or unrevalidated results are
flagged with reasons and evidence, never automatically tested or followed, and
presented to the operator for the final decision. A future improvement is a
scope-enforcing redirect-aware wrapper or proxy for `jsecret` and `mantra`; it
is not part of this release. `SecretFinder` and `js extract` analyze the local
downloaded files. Downloaded JavaScript is never executed.

### mantra performance on large bundles

`mantra` can take minutes on a single large JavaScript bundle; the single-file
validation took about 121 seconds on a 3.4 MB bundle with `-t 4`. Keep existing
concurrency/rate limits and use bounded batches or chunks for larger corpora. A
slow `mantra` run must not cancel or block the other tools.

### Secret candidates require validation

Secret matches from `js extract` and all four tools are unvalidated candidates,
not findings. A candidate must not be treated or reported as a finding until
the program permits validation, the operator explicitly authorizes a specific
safe validation check, the check is performed, and the operator confirms the
result. Do not validate secrets by default, and preserve full values only in
protected local run artifacts and approved private channels.

## Workflow commands

All shared utilities are standard-library Python under `scripts/bbh/` and are
invoked through `scripts/bbh_cli.py`:

```sh
python scripts/bbh_cli.py js enum --scope <scope.md> --input <js-url-list> --out-dir <run-dir>
python scripts/bbh_cli.py js fetch --scope <scope.md> --input <run-dir>/processed/js-urls.txt --out-dir <run-dir> --enum-jsonl <run-dir>/processed/js-urls.jsonl
python scripts/bbh_cli.py js extract --scope <scope.md> --files-dir <run-dir>/raw/files --out-dir <run-dir> --map <run-dir>/raw/url-file-map.jsonl
python scripts/bbh_cli.py js tools parse --tool <jsecret|mantra|jsleak|secretfinder> --input <run-dir>/raw/tools/<tool>.out --out-dir <run-dir> --map <run-dir>/raw/url-file-map.jsonl
python scripts/bbh_cli.py js correlate --scope <scope.md> --out-dir <run-dir> --enum-jsonl <run-dir>/processed/js-urls.jsonl --agent-endpoints <run-dir>/processed/endpoints-agent.txt --agent-notes <run-dir>/processed/agent-notes.md
python scripts/bbh_cli.py runs verify --program <program> --run-id <run_id> --stage javascript
```

## Tests

- `python -m unittest scripts.tests.test_js` — 36 tests passed (parsers, CDX
  parsing, enumeration, scope filtering, fetch limits/dedupe/redirects/resume,
  extraction, tool parsing, correlation, Burp unavailable handling, CLI
  errors, and repository hygiene).
- Controlled fixture test harness (temporary local HTTP server used only by the
  test harness) exercised all four tools against a fixture JS file with fake
  AWS, Google, and Stripe keys.
- End-to-end controlled fixture workflow passed: mock Wayback CDX enumeration
  (including historical-only, out-of-scope, and ambiguous URLs), scoped fetch
  with duplicate and 404 handling, local extraction, all four real tools, tool
  output parsing, simulated independent agent review, correlation with URL
  recon and Burp history, required output files, and `runs verify` status
  `completed`. Tool results: jsecret 6 secrets, mantra 5 secrets, jsleak 8
  secrets and 6 links, SecretFinder 3 secrets; correlation merged 3 high-priority
  secrets and 6 endpoints with agent-only and tool-only differences preserved.
- Single-file end-to-end validation passed: four real tools plus independent
  Track B review ran concurrently with separate outputs, logs, exit codes, and
  statuses; parsing and correlation started after all tasks completed; fresh
  scope revalidation rejected out-of-scope results; `runs verify` passed.
- Full suite `python -m unittest discover -s scripts/tests -p "test_*.py"` —
  239 tests; only the six pre-existing configuration/scope-expectation failures
  remain (Burp remote config, Playwright disabled expectation, Cake scope
  restriction count).
