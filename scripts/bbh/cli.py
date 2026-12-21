"""Command line entry point for the shared bbh utilities."""

from __future__ import annotations

import argparse
import json
import sys

from . import BbhError, InputError
from .classify import classify_lines
from .dedupe import dedupe_lines
from .javascript import (
    DEFAULT_CDX_URL,
    correlate_js,
    extract_js,
    fetch_js,
    js_enum,
    parse_tool_cli,
)
from .normalize import canonical_url, normalize_host_line, normalize_url_line
from .runs import STAGES, init_run, verify_run
from .scope import canonical_host, load_scope
from .util import read_lines, write_lines

EXIT_OK = 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bbh", description="Deterministic scope, filtering and run utilities"
    )
    parser.add_argument("--version", action="version", version="bbh 1.0.0")
    commands = parser.add_subparsers(dest="command", required=True)

    runs = commands.add_parser("runs", help="run metadata")
    run_actions = runs.add_subparsers(dest="action", required=True)

    run_init = run_actions.add_parser("init", help="create or resume a run")
    run_init.add_argument("--program", required=True)
    run_init.add_argument("--stage", required=True, choices=list(STAGES))
    run_init.add_argument("--scope", required=True)
    run_init.add_argument("--run-id", dest="run_id")

    run_verify = run_actions.add_parser("verify", help="verify stage outputs")
    run_verify.add_argument("--program", required=True)
    run_verify.add_argument("--run-id", dest="run_id", required=True)
    run_verify.add_argument("--stage", required=True, choices=list(STAGES))

    normalize = commands.add_parser("normalize", help="canonicalize hosts or URLs")
    normalize.add_argument("--kind", required=True, choices=["host", "url"])
    normalize.add_argument("-i", "--input", required=True)
    normalize.add_argument("-o", "--output", required=True)

    scope = commands.add_parser("scope", help="scope decisions")
    scope_actions = scope.add_subparsers(dest="action", required=True)
    check = scope_actions.add_parser("check", help="check hosts or URLs")
    check.add_argument("--scope", required=True)
    check.add_argument("--kind", required=True, choices=["host", "url"])
    check.add_argument("-i", "--input")
    check.add_argument("--in", dest="in_output")
    check.add_argument("--out", dest="out_output")
    check.add_argument("--review", dest="review_output")
    check.add_argument("--value")

    dedupe = commands.add_parser("dedupe", help="remove duplicate lines")
    dedupe.add_argument("-i", "--input", required=True)
    dedupe.add_argument("-o", "--output", required=True)

    classify = commands.add_parser("classify", help="categorize URLs")
    classify.add_argument("--kind", required=True, choices=["url"])
    classify.add_argument("-i", "--input", required=True)
    classify.add_argument("--out-dir", dest="out_dir", required=True)

    js = commands.add_parser("js", help="JavaScript intelligence utilities")
    js_actions = js.add_subparsers(dest="action", required=True)

    js_enum_p = js_actions.add_parser("enum", help="enumerate current and historical JS URLs")
    js_enum_p.add_argument("--scope", required=True)
    js_enum_p.add_argument("--input", help="current JS URL list")
    js_enum_p.add_argument("--out-dir", dest="out_dir", required=True)
    js_enum_p.add_argument("--cdx-url", dest="cdx_url", default=DEFAULT_CDX_URL)
    js_enum_p.add_argument("--domain", action="append", dest="domains", default=[])
    js_enum_p.add_argument("--page-size", dest="page_size", type=int, default=5000)
    js_enum_p.add_argument("--delay", type=float, default=0.5)
    js_enum_p.add_argument("--timeout", type=float, default=30.0)
    js_enum_p.add_argument("--max-pages", dest="max_pages", type=int, default=20)
    js_enum_p.add_argument("--max-urls", dest="max_urls", type=int, default=50000)

    js_fetch_p = js_actions.add_parser("fetch", help="scope-gated JS download")
    js_fetch_p.add_argument("--scope", required=True)
    js_fetch_p.add_argument("--input", required=True)
    js_fetch_p.add_argument("--out-dir", dest="out_dir", required=True)
    js_fetch_p.add_argument("--cache-index", dest="cache_index")
    js_fetch_p.add_argument("--enum-jsonl", dest="enum_jsonl")
    js_fetch_p.add_argument("--workers", type=int, default=4)
    js_fetch_p.add_argument("--per-host", dest="per_host", type=int, default=2)
    js_fetch_p.add_argument("--max-file-size", dest="max_file_size", type=int, default=5 * 1024 * 1024)
    js_fetch_p.add_argument("--max-total-size", dest="max_total_size", type=int, default=100 * 1024 * 1024)
    js_fetch_p.add_argument("--max-files", dest="max_files", type=int, default=2000)
    js_fetch_p.add_argument("--timeout", type=float, default=30.0)
    js_fetch_p.add_argument("--max-redirects", dest="max_redirects", type=int, default=5)
    js_fetch_p.add_argument("--retry-failed", action="store_true")
    js_fetch_p.add_argument("--user-agent", dest="user_agent", default="bbh-js-fetch/1.0 (+authorized-recon)")

    js_extract_p = js_actions.add_parser("extract", help="extract endpoints and secrets locally")
    js_extract_p.add_argument("--scope", required=True)
    js_extract_p.add_argument("--files-dir", dest="files_dir", required=True)
    js_extract_p.add_argument("--out-dir", dest="out_dir", required=True)
    js_extract_p.add_argument("--map", dest="map_path")

    js_tools_p = js_actions.add_parser("tools", help="parse approved JS tool outputs")
    js_tool_actions = js_tools_p.add_subparsers(dest="tool_action", required=True)
    js_parse_p = js_tool_actions.add_parser("parse", help="parse one tool output file")
    js_parse_p.add_argument(
        "--tool", required=True, choices=["jsecret", "mantra", "jsleak", "secretfinder"]
    )
    js_parse_p.add_argument("--input", required=True)
    js_parse_p.add_argument("--out-dir", dest="out_dir", required=True)
    js_parse_p.add_argument("--map", dest="map_path")

    js_corr_p = js_actions.add_parser("correlate", help="correlate JS findings with recon data")
    js_corr_p.add_argument("--scope", required=True)
    js_corr_p.add_argument("--out-dir", dest="out_dir", required=True)
    js_corr_p.add_argument("--url-list", dest="url_list")
    js_corr_p.add_argument("--urls-all", dest="urls_all")
    js_corr_p.add_argument("--enum-jsonl", dest="enum_jsonl")
    js_corr_p.add_argument("--agent-endpoints", dest="agent_endpoints")
    js_corr_p.add_argument("--agent-notes", dest="agent_notes")
    js_corr_p.add_argument("--burp-history", dest="burp_history")
    js_corr_p.add_argument("--feature-notes", dest="feature_notes")

    return parser


def emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, sort_keys=True) + "\n")


def cmd_runs_init(args: argparse.Namespace) -> int:
    result = init_run(args.program, args.stage, args.scope, args.run_id)
    emit(result)
    return EXIT_OK


def cmd_runs_verify(args: argparse.Namespace) -> int:
    result, code = verify_run(args.program, args.run_id, args.stage)
    emit(result)
    return code


def cmd_normalize(args: argparse.Namespace) -> int:
    lines = read_lines(args.input)
    if args.kind == "host":
        output = [normalize_host_line(line) for line in lines]
    else:
        output = [normalize_url_line(line) for line in lines]
    output = [line for line in output if line]

    status = write_lines(args.output, output)
    emit(
        {
            "ok": True,
            "command": "normalize",
            "kind": args.kind,
            "input": args.input,
            "output": args.output,
            "count": len(output),
            "write": status,
        }
    )
    return EXIT_OK


def _scope_decision(scope, kind: str, value: str):
    if kind == "host":
        return scope.check_host(value)
    return scope.check_url(value)


def cmd_scope_check(args: argparse.Namespace) -> int:
    scope = load_scope(args.scope)

    if args.value is not None:
        result = _scope_decision(scope, args.kind, args.value)
        sys.stdout.write(result.verdict + "\n")
        sys.stderr.write("reason: %s\n" % result.reason)
        return EXIT_OK

    missing = [
        name
        for name, value in (
            ("-i/--input", args.input),
            ("--in", args.in_output),
            ("--out", args.out_output),
            ("--review", args.review_output),
        )
        if not value
    ]
    if missing:
        raise InputError("missing required arguments: %s" % ", ".join(missing))

    in_scope = []
    out_of_scope = []
    ambiguous = []

    for line in read_lines(args.input):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        result = _scope_decision(scope, args.kind, text)
        if result.verdict == "in_scope":
            if args.kind == "host":
                in_scope.append(canonical_host(text) or text)
            else:
                in_scope.append(canonical_url(text) or text)
        elif result.verdict == "out_of_scope":
            out_of_scope.append("%s\t%s" % (text, result.reason))
        else:
            ambiguous.append("%s\t%s" % (text, result.reason))

    writes = {
        "in_scope": write_lines(args.in_output, in_scope),
        "out_of_scope": write_lines(args.out_output, out_of_scope),
        "ambiguous": write_lines(args.review_output, ambiguous),
    }

    emit(
        {
            "ok": True,
            "command": "scope check",
            "kind": args.kind,
            "scope": args.scope,
            "counts": {
                "in_scope": len(in_scope),
                "out_of_scope": len(out_of_scope),
                "ambiguous": len(ambiguous),
                "total": len(in_scope) + len(out_of_scope) + len(ambiguous),
            },
            "paths": {
                "in_scope": args.in_output,
                "out_of_scope": args.out_output,
                "ambiguous": args.review_output,
            },
            "write": writes,
        }
    )
    return EXIT_OK


def cmd_dedupe(args: argparse.Namespace) -> int:
    output = dedupe_lines(read_lines(args.input))
    status = write_lines(args.output, output)
    emit(
        {
            "ok": True,
            "command": "dedupe",
            "input": args.input,
            "output": args.output,
            "count": len(output),
            "write": status,
        }
    )
    return EXIT_OK


def cmd_classify(args: argparse.Namespace) -> int:
    result = classify_lines(read_lines(args.input), args.out_dir)
    result["ok"] = True
    result["command"] = "classify"
    emit(result)
    return EXIT_OK


def cmd_js_enum(args: argparse.Namespace) -> int:
    result = js_enum(
        args.scope,
        args.input,
        args.out_dir,
        cdx_url=args.cdx_url,
        extra_domains=args.domains,
        page_size=args.page_size,
        delay=args.delay,
        timeout=args.timeout,
        max_pages=args.max_pages,
        max_urls=args.max_urls,
    )
    emit(result)
    return EXIT_OK


def cmd_js_fetch(args: argparse.Namespace) -> int:
    result = fetch_js(
        args.scope,
        args.input,
        args.out_dir,
        cache_index=args.cache_index,
        enum_jsonl=args.enum_jsonl,
        workers=args.workers,
        per_host=args.per_host,
        max_file_size=args.max_file_size,
        max_total_size=args.max_total_size,
        max_files=args.max_files,
        timeout=args.timeout,
        max_redirects=args.max_redirects,
        retry_failed=args.retry_failed,
        user_agent=args.user_agent,
    )
    emit(result)
    return EXIT_OK


def cmd_js_extract(args: argparse.Namespace) -> int:
    result = extract_js(
        args.scope,
        args.files_dir,
        args.out_dir,
        map_path=args.map_path,
    )
    emit(result)
    return EXIT_OK


def cmd_js_tools(args: argparse.Namespace) -> int:
    if getattr(args, "tool_action", None) != "parse":
        raise InputError("unsupported js tools action")
    result = parse_tool_cli(
        args.tool,
        args.input,
        args.out_dir,
        map_path=args.map_path,
    )
    emit(result)
    return EXIT_OK


def cmd_js_correlate(args: argparse.Namespace) -> int:
    result = correlate_js(
        args.scope,
        args.out_dir,
        url_list=args.url_list,
        urls_all=args.urls_all,
        enum_jsonl=args.enum_jsonl,
        agent_endpoints=args.agent_endpoints,
        agent_notes=args.agent_notes,
        burp_history=args.burp_history,
        feature_notes=args.feature_notes,
    )
    emit(result)
    return EXIT_OK


HANDLERS = {
    ("runs", "init"): cmd_runs_init,
    ("runs", "verify"): cmd_runs_verify,
    ("normalize", None): cmd_normalize,
    ("scope", "check"): cmd_scope_check,
    ("dedupe", None): cmd_dedupe,
    ("classify", None): cmd_classify,
    ("js", "enum"): cmd_js_enum,
    ("js", "fetch"): cmd_js_fetch,
    ("js", "extract"): cmd_js_extract,
    ("js", "tools"): cmd_js_tools,
    ("js", "correlate"): cmd_js_correlate,
}


def main(argv=None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse help and usage errors
        return int(exc.code or 0)

    handler = HANDLERS.get((args.command, getattr(args, "action", None)))
    if handler is None:
        emit({"ok": False, "error": "unsupported command", "code": 2})
        return 2

    try:
        return handler(args)
    except BbhError as exc:
        emit({"ok": False, "error": str(exc), "code": exc.exit_code})
        sys.stderr.write("error: %s\n" % exc)
        return exc.exit_code
    except OSError as exc:
        emit({"ok": False, "error": str(exc), "code": 5})
        sys.stderr.write("error: %s\n" % exc)
        return 5


if __name__ == "__main__":
    raise SystemExit(main())
