"""Unit tests for the JavaScript intelligence utilities and tool parsers."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from bbh import InputError, ScopeError  # noqa: E402
from bbh import cli  # noqa: E402
from bbh import javascript as js  # noqa: E402
from bbh.js_tools import (  # noqa: E402
    clean_secret_value,
    infer_priority,
    parse_jsecret,
    parse_jsleak,
    parse_mantra,
    parse_secretfinder,
    parse_tool_output,
    strip_ansi,
)
from bbh.runs import init_run, verify_run  # noqa: E402

FAKE_AWS = "AKIAIOSFODNN7EXAMPLE"
FAKE_GOOGLE = "AIzaSyA1234567890abcdefghijklmnopqrstuv"
FAKE_STRIPE = "sk_" + "live_" + "0123456789abcdefghijklmn"


def scope_text(
    program="acme",
    in_scope=None,
    out_of_scope=None,
    allowed_ports=None,
    restrictions=None,
):
    if in_scope is None:
        in_scope = ["acme.test", "*.acme.test"]
    if out_of_scope is None:
        out_of_scope = ["admin.acme.test", "https://acme.test/private"]
    data = {
        "program": program,
        "in_scope": list(in_scope),
        "out_of_scope": list(out_of_scope),
        "allowed_ports": list(allowed_ports or []),
        "restrictions": list(restrictions or []),
        "updated": "2026-12-21",
        "notes": "",
    }
    return "# Scope\n\n```json\n" + json.dumps(data, indent=2) + "\n```\n"


def read_jsonl(path):
    records = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        records.append(json.loads(text))
    return records


def write_jsonl(path, records):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(record, sort_keys=True) + "\n" for record in records)
    path.write_text(text, encoding="utf-8")
    return path


def respond(
    handler,
    status=200,
    body=b"",
    content_type="application/javascript",
    headers=None,
    include_length=True,
    delay=0.0,
):
    if delay:
        time.sleep(delay)
    if isinstance(body, str):
        body = body.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    if headers:
        for name, value in headers.items():
            handler.send_header(name, value)
    if include_length:
        handler.send_header("Content-Length", str(len(body)))
    else:
        handler.send_header("Connection", "close")
        handler.close_connection = True
    handler.end_headers()
    if handler.command != "HEAD" and body:
        try:
            handler.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


class MockHTTPServer:
    """Small local HTTP server used only inside the test harness."""

    def __init__(self, responder):
        self.responder = responder
        self.requests = []
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                with outer.lock:
                    outer.requests.append(self.path)
                    outer.active += 1
                    outer.max_active = max(outer.max_active, outer.active)
                try:
                    outer.responder(self)
                finally:
                    with outer.lock:
                        outer.active -= 1

            def do_HEAD(self):
                self.do_GET()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path):
        return "http://127.0.0.1:%d%s" % (self.port, path)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class WorkspaceTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bbh-js-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.old_cwd = Path.cwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, self.old_cwd)

    def make_program(self, program="acme", **overrides):
        pdir = self.tmp / "programs" / program
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "program.md").write_text("# Program\n", encoding="utf-8")
        scope_path = pdir / "scope.md"
        scope_path.write_text(scope_text(program=program, **overrides), encoding="utf-8")
        return pdir, scope_path

    def start_server(self, responder):
        server = MockHTTPServer(responder)
        self.addCleanup(server.close)
        return server

    def write_input(self, name, lines):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
        return path

    def run_cli(self, argv):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        payload = None
        text = out.getvalue().strip()
        if text:
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                payload = None
        return code, payload, out.getvalue(), err.getvalue()


class JsToolParserTests(unittest.TestCase):
    def test_strip_ansi(self):
        self.assertEqual(strip_ansi("\x1b[32mhello\x1b[00m"), "hello")

    def test_clean_secret_value_keeps_full_value(self):
        self.assertEqual(
            clean_secret_value('awsKey: "%s"' % FAKE_AWS), FAKE_AWS
        )
        self.assertEqual(
            clean_secret_value('"%s' % FAKE_AWS), FAKE_AWS
        )
        self.assertEqual(clean_secret_value(FAKE_GOOGLE), FAKE_GOOGLE)

    def test_infer_priority(self):
        self.assertEqual(infer_priority("aws_access_key_id", FAKE_AWS), "high")
        self.assertEqual(infer_priority("google_api_key", FAKE_GOOGLE), "high")
        self.assertEqual(infer_priority("stripe_live_secret", FAKE_STRIPE), "high")
        self.assertEqual(infer_priority("generic_secret_assignment", "abc"), "medium")
        self.assertEqual(infer_priority("custom", "short"), "low")

    def test_parse_jsecret_full_values(self):
        output = (
            "http://app.acme.test/app.js  \x1b[32m  credentials-disclosure[695] : "
            'awsKey: "%s" \x1b[00m\n' % FAKE_AWS
            + "http://app.acme.test/app.js  \x1b[32m  google_api : %s \x1b[00m\n"
            % FAKE_GOOGLE
            + "http://app.acme.test/app.js  \x1b[32m  AMAZON_KEY : \"%s \x1b[00m\n"
            % FAKE_AWS
        )
        records = parse_jsecret(output)
        self.assertEqual(len(records), 3)
        self.assertEqual(records[0]["tool"], "jsecret")
        self.assertEqual(records[0]["pattern"], "credentials-disclosure[695]")
        self.assertEqual(records[0]["value"], FAKE_AWS)
        self.assertEqual(records[0]["priority"], "high")
        self.assertEqual(records[0]["url"], "http://app.acme.test/app.js")
        self.assertNotIn("\x1b", records[0]["raw_line"])
        self.assertEqual(records[1]["value"], FAKE_GOOGLE)
        self.assertEqual(records[2]["value"], FAKE_AWS)

    def test_parse_mantra_full_values(self):
        output = (
            "\x1b[31m\n\tMANTRA banner\n"
            "\x1b[1;32m[+]\x1b[37m http://app.acme.test/app.js "
            "\x1b[1;32m[\x1b[37m%s\x1b[1;32m]\x1b[37m\n" % FAKE_GOOGLE
            + "[+] http://app.acme.test/app.js [%s]\n" % FAKE_STRIPE
            + "[+] not a match line\n"
        )
        records = parse_mantra(output)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["value"], FAKE_GOOGLE)
        self.assertEqual(records[1]["value"], FAKE_STRIPE)
        self.assertEqual(records[0]["tool"], "mantra")
        self.assertEqual(records[0]["priority"], "high")

    def test_parse_jsleak_secrets_and_links_separately(self):
        output = (
            "[+] Found [Stripe Live Key] [%s] [http://app.acme.test/app.js]\n"
            % FAKE_STRIPE
            + "[+] Found link: [/api/v1/users?include=profile] in [http://app.acme.test/app.js]\n"
            + "[+] Found link: [https://api.acme.test/v2] in [http://app.acme.test/app.js]\n"
            + "[+] Found link: [mailto:test@example.com] in [http://app.acme.test/app.js]\n"
        )
        parsed = parse_jsleak(output)
        self.assertEqual(len(parsed["secrets"]), 1)
        self.assertEqual(parsed["secrets"][0]["value"], FAKE_STRIPE)
        self.assertEqual(parsed["secrets"][0]["priority"], "high")
        self.assertEqual(len(parsed["endpoints"]), 2)
        self.assertEqual(parsed["endpoints"][0]["value"], "/api/v1/users?include=profile")
        self.assertEqual(parsed["endpoints"][0]["kind"], "path")
        self.assertEqual(parsed["endpoints"][1]["value"], "https://api.acme.test/v2")
        self.assertEqual(parsed["endpoints"][1]["kind"], "url")

    def test_parse_secretfinder_output(self):
        output = (
            "[ + ] URL: https://app.acme.test/app.js\n"
            "AWS Access Key ID Value\t->\t%s\n" % FAKE_AWS
            + "Google API Key\t->\t%s\n" % FAKE_GOOGLE
        )
        records = parse_secretfinder(output)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["pattern"], "AWS Access Key ID Value")
        self.assertEqual(records[0]["value"], FAKE_AWS)
        self.assertEqual(records[0]["url"], "https://app.acme.test/app.js")
        self.assertEqual(records[0]["priority"], "high")

    def test_parse_tool_output_unknown_tool(self):
        with self.assertRaises(ValueError):
            parse_tool_output("unknown", "")


class CdxParsingTests(unittest.TestCase):
    def test_parse_cdx_json_array_with_header(self):
        body = json.dumps(
            [
                ["original", "timestamp", "mimetype", "statuscode"],
                ["https://acme.test/app.js", "20240101000000", "application/javascript", "200"],
            ]
        )
        rows = js.parse_cdx_body(body)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["original"], "https://acme.test/app.js")
        self.assertEqual(rows[0]["timestamp"], "20240101000000")

    def test_parse_cdx_json_lines_with_header(self):
        body = "\n".join(
            [
                json.dumps(["original", "timestamp", "mimetype", "statuscode"]),
                json.dumps(["https://acme.test/old.js", "20230101000000", "application/javascript", "200"]),
            ]
        )
        rows = js.parse_cdx_body(body)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["original"], "https://acme.test/old.js")

    def test_parse_cdx_text(self):
        rows = js.parse_cdx_body("https://acme.test/app.js 20240101000000 application/javascript 200")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["statuscode"], "200")

    def test_parse_cdx_empty(self):
        self.assertEqual(js.parse_cdx_body(""), [])
        self.assertEqual(js.parse_cdx_body("[]"), [])


class EnumTests(WorkspaceTestCase):
    def make_cdx_server(self, rows_by_page, fail_domains=None):
        fail_domains = set(fail_domains or [])

        def responder(handler):
            query = parse_qs(urlsplit(handler.path).query)
            domain = query.get("url", [""])[0]
            if any(domain.startswith(item) for item in fail_domains):
                respond(handler, 500, "cdx failure", "text/plain")
                return
            page = int(query.get("page", ["0"])[0])
            rows = rows_by_page.get(page, [])
            payload = [["original", "timestamp", "mimetype", "statuscode"]] + rows
            respond(handler, 200, json.dumps(payload), "application/json")

        return self.start_server(responder)

    def test_enum_pagination_correlation_and_scope_filtering(self):
        _, scope = self.make_program()
        rows_by_page = {
            0: [
                ["https://acme.test/static/app.js", "20240101000000", "application/javascript", "200"],
                ["https://acme.test/api/data.json", "20240101000000", "application/json", "200"],
            ],
            1: [
                ["https://acme.test/static/old.js", "20230101000000", "application/javascript", "200"],
                ["https://admin.acme.test/static/admin.js", "20230101000000", "application/javascript", "200"],
                ["https://acme.test/private/hidden.js", "20220101000000", "application/javascript", "200"],
            ],
            2: [],
        }
        server = self.make_cdx_server(rows_by_page)
        current = self.write_input(
            "current-js.txt",
            [
                "https://acme.test/static/app.js",
                "https://ACME.test/static/app.js#frag",
                "https://admin.acme.test/static/admin.js",
                "https://acme.test/static/app.js?b=2&a=1",
                "ftp://acme.test/static/ftp.js",
            ],
        )
        out = self.tmp / "run-enum"
        summary = js.js_enum(
            str(scope),
            str(current),
            str(out),
            cdx_url=server.url("/cdx"),
            page_size=2,
            delay=0,
            timeout=5,
        )
        counts = summary["counts"]
        self.assertTrue(summary["ok"])
        self.assertFalse(summary["partial"])
        self.assertFalse(summary["truncated"])
        self.assertEqual(counts["current_input"], 2)
        self.assertEqual(counts["wayback_rows"], 5)
        self.assertEqual(counts["wayback_js"], 4)
        self.assertEqual(counts["js_urls"], 3)
        self.assertEqual(counts["current"], 2)
        self.assertEqual(counts["historical_only"], 1)
        self.assertEqual(counts["both"], 1)
        self.assertEqual(counts["out_of_scope"], 3)
        self.assertEqual(counts["ambiguous"], 1)
        self.assertEqual(counts["errors"], 0)

        records = read_jsonl(out / "processed" / "js-urls.jsonl")
        by_url = {record["url"]: record for record in records}
        app = by_url["https://acme.test/static/app.js"]
        self.assertEqual(app["sources"], ["url_enum", "wayback"])
        self.assertFalse(app["historical_only"])
        self.assertEqual(app["wayback_timestamps"], ["20240101000000"])
        self.assertIn("https://acme.test/static/app.js?a=1&b=2", by_url)
        old = by_url["https://acme.test/static/old.js"]
        self.assertEqual(old["sources"], ["wayback"])
        self.assertTrue(old["historical_only"])

        urls_text = (out / "processed" / "js-urls.txt").read_text(encoding="utf-8")
        self.assertIn("https://acme.test/static/old.js", urls_text)
        self.assertNotIn("admin.acme.test", urls_text)
        self.assertNotIn("/private/", urls_text)
        historical = (out / "processed" / "js-urls-historical.txt").read_text(encoding="utf-8")
        self.assertEqual(historical.strip(), "https://acme.test/static/old.js")
        rejected = (out / "rejected" / "enum-out-of-scope.txt").read_text(encoding="utf-8")
        self.assertIn("https://admin.acme.test/static/admin.js", rejected)
        self.assertIn("https://acme.test/private/hidden.js", rejected)
        ambiguous = (out / "rejected" / "enum-ambiguous.txt").read_text(encoding="utf-8")
        self.assertIn("ftp://acme.test/static/ftp.js", ambiguous)

        raw_rows = read_jsonl(out / "raw" / "wayback-raw.jsonl")
        self.assertEqual(len(raw_rows), 5)
        self.assertEqual({row["page"] for row in raw_rows}, {0, 1})
        self.assertEqual(read_jsonl(out / "raw" / "wayback-errors.jsonl"), [])

        cdx_requests = [urlsplit(path) for path in server.requests]
        self.assertEqual(len(cdx_requests), 3)
        pages = [parse_qs(item.query)["page"][0] for item in cdx_requests]
        self.assertEqual(pages, ["0", "1", "2"])
        for item in cdx_requests:
            query = parse_qs(item.query)
            self.assertEqual(query["url"], ["acme.test"])
            self.assertEqual(query["matchType"], ["domain"])
            self.assertEqual(query["pageSize"], ["2"])
            self.assertIn("original:.*\\.(js|mjs|cjs|jsx|map)", query["filter"][0])

    def test_enum_partial_failure_continues_other_domain(self):
        _, scope = self.make_program(
            in_scope=["acme.test", "*.acme.test", "*.other.test"],
            out_of_scope=["admin.acme.test"],
        )

        def responder(handler):
            query = parse_qs(urlsplit(handler.path).query)
            domain = query.get("url", [""])[0]
            if domain.startswith("other.test"):
                respond(handler, 500, "boom", "text/plain")
                return
            payload = [
                ["original", "timestamp", "mimetype", "statuscode"],
                ["https://acme.test/static/app.js", "20240101000000", "application/javascript", "200"],
            ]
            respond(handler, 200, json.dumps(payload), "application/json")

        server = self.start_server(responder)
        out = self.tmp / "run-partial"
        summary = js.js_enum(
            str(scope),
            None,
            str(out),
            cdx_url=server.url("/cdx"),
            page_size=10,
            delay=0,
            timeout=5,
        )
        self.assertTrue(summary["ok"])
        self.assertTrue(summary["partial"])
        self.assertEqual(summary["counts"]["errors"], 1)
        self.assertEqual(summary["counts"]["js_urls"], 1)
        errors = read_jsonl(out / "raw" / "wayback-errors.jsonl")
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["domain"], "other.test")
        records = read_jsonl(out / "processed" / "js-urls.jsonl")
        self.assertEqual(records[0]["url"], "https://acme.test/static/app.js")

    def test_enum_out_of_scope_explicit_domain_rejected(self):
        _, scope = self.make_program()
        server = self.make_cdx_server({0: []})
        out = self.tmp / "run-explicit"
        with self.assertRaises(ScopeError):
            js.js_enum(
                str(scope),
                None,
                str(out),
                cdx_url=server.url("/cdx"),
                extra_domains=["evil.test"],
                delay=0,
            )
        self.assertEqual(server.requests, [])

    def test_enum_truncates_historical_urls(self):
        _, scope = self.make_program()
        rows = {
            0: [
                ["https://acme.test/static/old-a.js", "20230101000000", "application/javascript", "200"],
                ["https://acme.test/static/old-b.js", "20230101000000", "application/javascript", "200"],
            ],
            1: [],
        }
        server = self.make_cdx_server(rows)
        current = self.write_input("current.txt", ["https://acme.test/static/app.js"])
        out = self.tmp / "run-truncated"
        summary = js.js_enum(
            str(scope),
            str(current),
            str(out),
            cdx_url=server.url("/cdx"),
            page_size=2,
            delay=0,
            max_urls=1,
        )
        self.assertTrue(summary["truncated"])
        self.assertEqual(summary["counts"]["js_urls"], 1)
        self.assertEqual(summary["counts"]["historical_only"], 0)


APP_JS = "\n".join(
    [
        "const config = {",
        '  awsKey: "%s",' % FAKE_AWS,
        '  googleApiKey: "%s",' % FAKE_GOOGLE,
        '  stripeKey: "%s",' % FAKE_STRIPE,
        '  apiBase: "https://api.acme.test/v2",',
        '  adminBase: "https://admin.acme.test/internal",',
        '  external: "https://thirdparty.invalid/x",',
        '  relative: "/api/v1/users?include=profile",',
        '  templ: `/api/v3/items/${id}/details`,',
        '  regex: "/^[a-z]+$/",',
        '  spaced: "hello world",',
        "};",
        'fetch("/api/v2/orders?limit=10");',
        "//# sourceMappingURL=app.js.map",
        "",
    ]
)
OTHER_JS = 'const other = "/api/v3/other";\n'
PLAIN_JS = "function plain(){return 1;}\n"
NOEXT_JS = "const noext = 1;\n"
MAP_JSON = '{"version":3,"sources":["app.ts"],"mappings":"AAAA"}\n'


class FetchTests(WorkspaceTestCase):
    def fetch_scope(self):
        return self.make_program(
            in_scope=["127.0.0.1", "acme.test", "*.acme.test"],
            out_of_scope=["admin.acme.test", "https://acme.test/private"],
        )

    def test_fetch_scope_gate_classification_dedupe_and_redirects(self):
        _, scope = self.fetch_scope()
        routes = {
            "/app.js": (200, APP_JS, "application/javascript", None, True),
            "/same.js": (200, APP_JS, "application/javascript", None, True),
            "/other.js": (200, OTHER_JS, "application/javascript", None, True),
            "/plain.js": (200, PLAIN_JS, "text/plain", None, True),
            "/noext": (200, NOEXT_JS, "application/javascript", None, True),
            "/app.js.map": (200, MAP_JSON, "application/json", None, True),
            "/json.js": (200, '{"hello":"world"}', "application/json", None, True),
            "/html.js": (200, "<!doctype html><html><body>hi</body></html>", "text/html", None, True),
            "/img.png": (200, b"\x89PNG\r\n\x1a\n" + b"\x00" * 100, "image/png", None, True),
            "/redirect-in.js": (302, b"", "text/plain", {"Location": "/app.js"}, True),
            "/redirect-out.js": (302, b"", "text/plain", {"Location": "http://evil.test/x.js"}, True),
        }

        def responder(handler):
            path = urlsplit(handler.path).path
            if path == "/missing.js":
                respond(handler, 404, "not found", "text/plain")
                return
            if path not in routes:
                respond(handler, 404, "unknown", "text/plain")
                return
            status, body, ctype, headers, length = routes[path]
            respond(handler, status, body, ctype, headers=headers, include_length=length)

        server = self.start_server(responder)
        marker = self.tmp / "should-not-exist.txt"
        input_urls = [
            server.url("/app.js"),
            server.url("/same.js"),
            server.url("/other.js"),
            server.url("/plain.js"),
            server.url("/noext"),
            server.url("/app.js.map"),
            server.url("/json.js"),
            server.url("/html.js"),
            server.url("/missing.js"),
            server.url("/img.png"),
            server.url("/redirect-in.js"),
            server.url("/redirect-out.js"),
            "https://admin.acme.test/static/admin.js",
            "https://acme.test/private/secret.js",
            "ftp://acme.test/static/ftp.js",
        ]
        input_path = self.write_input("fetch-urls.txt", input_urls)
        out = self.tmp / "run-fetch"
        summary = js.fetch_js(
            str(scope),
            str(input_path),
            str(out),
            workers=4,
            per_host=2,
            timeout=5,
        )
        self.assertTrue(summary["ok"])
        counts = summary["counts"]
        self.assertEqual(counts["input"], 12)
        self.assertEqual(counts["scope_out_of_scope"], 2)
        self.assertEqual(counts["scope_ambiguous"], 1)
        self.assertEqual(counts["downloaded"], 5)
        self.assertEqual(counts["duplicate"], 2)
        self.assertEqual(counts["rejected"], 5)
        self.assertEqual(counts["skipped_limit"], 0)
        self.assertEqual(counts["failed"], 0)
        self.assertEqual(summary["stored_files"], 5)

        mapping = read_jsonl(out / "raw" / "url-file-map.jsonl")
        self.assertEqual(len(mapping), 12)
        by_path = {urlsplit(record["url"]).path: record for record in mapping}
        self.assertEqual(by_path["/other.js"]["status"], "downloaded")
        self.assertEqual(by_path["/plain.js"]["classification"], "javascript")
        self.assertEqual(by_path["/noext"]["classification"], "javascript")
        self.assertEqual(by_path["/app.js.map"]["classification"], "sourcemap")
        self.assertEqual(by_path["/json.js"]["status"], "rejected")
        self.assertEqual(by_path["/json.js"]["classification"], "json")
        self.assertEqual(by_path["/html.js"]["classification"], "html")
        self.assertEqual(by_path["/missing.js"]["status"], "rejected")
        self.assertEqual(by_path["/missing.js"]["http_status"], 404)
        self.assertEqual(by_path["/img.png"]["classification"], "binary")
        self.assertIn(by_path["/redirect-in.js"]["status"], ("downloaded", "duplicate"))
        self.assertTrue(by_path["/redirect-in.js"]["final_url"].endswith("/app.js"))
        self.assertEqual(by_path["/redirect-out.js"]["status"], "rejected")
        self.assertEqual(by_path["/redirect-out.js"]["reason"], "redirect_scope_out_of_scope")
        self.assertEqual(by_path["/redirect-out.js"]["final_url"], "http://evil.test/x.js")
        self.assertNotIn("/redirect-out.js", [urlsplit(r["url"]).path for r in mapping if r["status"] == "downloaded"])

        # One copy for the three identical app.js responses, with duplicates linked to it.
        app_records = [
            by_path["/app.js"],
            by_path["/same.js"],
            by_path["/redirect-in.js"],
        ]
        downloaded_app = [r for r in app_records if r["status"] == "downloaded"]
        duplicate_app = [r for r in app_records if r["status"] == "duplicate"]
        self.assertEqual(len(downloaded_app), 1)
        self.assertEqual(len(duplicate_app), 2)
        for record in duplicate_app:
            self.assertTrue(record["duplicate"])
            self.assertEqual(record["file"], downloaded_app[0]["file"])

        files = sorted((out / "raw" / "files").iterdir())
        self.assertEqual(len(files), 5)
        for path in files:
            self.assertRegex(path.name, r"^[0-9a-f]{16}-")
        app_file = out / downloaded_app[0]["file"]
        self.assertEqual(app_file.read_bytes(), APP_JS.encode("utf-8"))
        self.assertFalse(marker.exists())

        state = read_jsonl(out / "raw" / "fetch-state.jsonl")
        self.assertEqual(len(state), 12)
        reachability = (out / "raw" / "reachability.tsv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(reachability), 13)
        self.assertTrue(reachability[0].startswith("url\tstatus"))
        rejected = (out / "rejected" / "fetch-out-of-scope.txt").read_text(encoding="utf-8")
        self.assertIn("https://admin.acme.test/static/admin.js", rejected)
        self.assertIn("https://acme.test/private/secret.js", rejected)
        ambiguous = (out / "rejected" / "fetch-ambiguous.txt").read_text(encoding="utf-8")
        self.assertIn("ftp://acme.test/static/ftp.js", ambiguous)
        # The out-of-scope redirect target was never requested from this server.
        self.assertFalse(any("evil.test" in path for path in server.requests))

    def test_fetch_per_host_concurrency_bound(self):
        _, scope = self.fetch_scope()

        def responder(handler):
            index = urlsplit(handler.path).path.rsplit("/", 1)[-1]
            respond(
                handler,
                200,
                "const n = %s;\n" % index.replace("f", ""),
                "application/javascript",
                delay=0.15,
            )

        server = self.start_server(responder)
        urls = [server.url("/f%d.js" % index) for index in range(6)]
        input_path = self.write_input("many.txt", urls)
        out = self.tmp / "run-concurrency"
        summary = js.fetch_js(
            str(scope),
            str(input_path),
            str(out),
            workers=4,
            per_host=2,
            timeout=5,
        )
        self.assertEqual(summary["counts"]["downloaded"], 6)
        self.assertLessEqual(server.max_active, 2)
        self.assertGreaterEqual(server.max_active, 2)

    def test_fetch_size_and_file_limits(self):
        _, scope = self.fetch_scope()

        def responder(handler):
            path = urlsplit(handler.path).path
            if path == "/big-cl.js":
                respond(handler, 200, b"var big = '" + b"A" * 2000 + b"';", "application/javascript")
            elif path == "/big-stream.js":
                respond(
                    handler,
                    200,
                    b"var stream = '" + b"B" * 2000 + b"';",
                    "application/javascript",
                    include_length=False,
                )
            else:
                respond(handler, 200, "const ok = '%s';\n" % path, "application/javascript")

        server = self.start_server(responder)
        input_path = self.write_input(
            "limits.txt",
            [server.url("/big-cl.js"), server.url("/big-stream.js")],
        )
        out = self.tmp / "run-file-size"
        summary = js.fetch_js(
            str(scope),
            str(input_path),
            str(out),
            max_file_size=200,
            timeout=5,
        )
        self.assertEqual(summary["counts"]["skipped_limit"], 2)
        mapping = read_jsonl(out / "raw" / "url-file-map.jsonl")
        self.assertEqual({r["reason"] for r in mapping}, {"max_file_size_exceeded"})
        self.assertEqual(list((out / "raw" / "files").iterdir()), [])

        # max_files and resume after skipped_limit.
        _, scope2 = self.fetch_scope()
        files_urls = [server.url("/small-%d.js" % i) for i in range(3)]
        input2 = self.write_input("three.txt", files_urls)
        out2 = self.tmp / "run-max-files"
        before = len(server.requests)
        first = js.fetch_js(
            str(scope2),
            str(input2),
            str(out2),
            workers=1,
            max_files=2,
            timeout=5,
        )
        self.assertEqual(first["counts"]["downloaded"], 2)
        self.assertEqual(first["counts"]["skipped_limit"], 1)
        self.assertEqual(len(server.requests) - before, 2)
        second = js.fetch_js(
            str(scope2),
            str(input2),
            str(out2),
            workers=1,
            max_files=10,
            timeout=5,
        )
        self.assertTrue(second["resumed"])
        self.assertEqual(second["counts"]["downloaded"], 3)
        self.assertEqual(second["counts"]["skipped_limit"], 0)
        self.assertEqual(second["counts"]["reused"], 2)
        self.assertEqual(second["counts"]["processed"], 1)
        self.assertEqual(len(server.requests) - before, 3)
        third = js.fetch_js(
            str(scope2),
            str(input2),
            str(out2),
            workers=1,
            max_files=10,
            timeout=5,
        )
        self.assertEqual(third["counts"]["reused"], 3)
        self.assertEqual(third["counts"]["processed"], 0)
        self.assertEqual(len(server.requests) - before, 3)

        # max_total_size with workers=1 keeps the first file and skips the second.
        _, scope3 = self.fetch_scope()

        def two_files(handler):
            index = urlsplit(handler.path).path.rsplit("-", 1)[-1].split(".")[0]
            body = ("const body%d = '%s';\n" % (int(index), "X" * 80)).encode()
            respond(handler, 200, body, "application/javascript")

        server2 = self.start_server(two_files)
        input3 = self.write_input(
            "total.txt",
            [server2.url("/total-0.js"), server2.url("/total-1.js")],
        )
        out3 = self.tmp / "run-max-total"
        summary3 = js.fetch_js(
            str(scope3),
            str(input3),
            str(out3),
            workers=1,
            max_file_size=1000,
            max_total_size=100,
            timeout=5,
        )
        self.assertEqual(summary3["counts"]["downloaded"], 1)
        self.assertEqual(summary3["counts"]["skipped_limit"], 1)
        mapping3 = read_jsonl(out3 / "raw" / "url-file-map.jsonl")
        reasons = {r["url"]: r["reason"] for r in mapping3}
        self.assertEqual(reasons[server2.url("/total-1.js")], "max_total_size_exceeded")

    def test_fetch_resume_reuses_state_and_retries_failed(self):
        _, scope = self.fetch_scope()
        state = {"flaky_calls": 0}

        def responder(handler):
            path = urlsplit(handler.path).path
            if path == "/flaky.js":
                state["flaky_calls"] += 1
                if state["flaky_calls"] == 1:
                    respond(handler, 500, "temporary error", "text/plain")
                else:
                    respond(handler, 200, "const flaky = 1;\n", "application/javascript")
                return
            respond(handler, 200, "const first = 1;\n", "application/javascript")

        server = self.start_server(responder)
        input_one = self.write_input("one.txt", [server.url("/first.js")])
        input_two = self.write_input(
            "two.txt", [server.url("/first.js"), server.url("/flaky.js")]
        )
        out = self.tmp / "run-resume"
        js.fetch_js(str(scope), str(input_one), str(out), workers=1, timeout=5)
        self.assertEqual(len(server.requests), 1)
        second = js.fetch_js(str(scope), str(input_two), str(out), workers=1, timeout=5)
        self.assertTrue(second["resumed"])
        self.assertEqual(second["counts"]["reused"], 1)
        self.assertEqual(second["counts"]["processed"], 1)
        self.assertEqual(second["counts"]["failed"], 1)
        self.assertEqual(len(server.requests), 2)

        third = js.fetch_js(str(scope), str(input_two), str(out), workers=1, timeout=5)
        self.assertEqual(third["counts"]["reused"], 2)
        self.assertEqual(third["counts"]["processed"], 0)
        self.assertEqual(third["counts"]["failed"], 1)
        self.assertEqual(len(server.requests), 2)

        fourth = js.fetch_js(
            str(scope),
            str(input_two),
            str(out),
            workers=1,
            timeout=5,
            retry_failed=True,
        )
        self.assertEqual(fourth["counts"]["downloaded"], 2)
        self.assertEqual(fourth["counts"]["failed"], 0)
        self.assertEqual(len(server.requests), 3)

    def test_fetch_cache_index_reuse_across_runs(self):
        _, scope = self.fetch_scope()

        def responder(handler):
            path = urlsplit(handler.path).path
            respond(handler, 200, "const cached = '%s';\n" % path, "application/javascript")

        server = self.start_server(responder)
        urls = [server.url("/cached-a.js"), server.url("/cached-b.js")]
        input_path = self.write_input("cache.txt", urls)
        cache_index = self.tmp / "js-cache-index.jsonl"
        out_a = self.tmp / "run-cache-a"
        first = js.fetch_js(
            str(scope),
            str(input_path),
            str(out_a),
            cache_index=str(cache_index),
            workers=2,
            timeout=5,
        )
        self.assertEqual(first["counts"]["downloaded"], 2)
        self.assertEqual(len(server.requests), 2)
        self.assertEqual(len(read_jsonl(cache_index)), 2)

        out_b = self.tmp / "run-cache-b"
        second = js.fetch_js(
            str(scope),
            str(input_path),
            str(out_b),
            cache_index=str(cache_index),
            workers=2,
            timeout=5,
        )
        self.assertEqual(second["counts"]["downloaded"], 2)
        self.assertEqual(second["counts"]["cache_hits"], 2)
        self.assertEqual(len(server.requests), 2)
        files_b = list((out_b / "raw" / "files").iterdir())
        self.assertEqual(len(files_b), 2)
        self.assertEqual(len(read_jsonl(cache_index)), 2)

    def test_classify_content_direct(self):
        self.assertEqual(js.classify_content("https://x.test/a.js", "application/json", b'{"a":1}'), "json")
        self.assertEqual(js.classify_content("https://x.test/a.js", "application/javascript", b"var a=1;"), "javascript")
        self.assertEqual(js.classify_content("https://x.test/a.js", "text/html", b"<!doctype html><html>"), "html")
        self.assertEqual(js.classify_content("https://x.test/a.map", "application/json", b'{"mappings":"A","sources":[]}'), "sourcemap")
        self.assertEqual(js.classify_content("https://x.test/a.js", "application/javascript", b""), "empty")
        self.assertEqual(js.classify_content("https://x.test/a.png", "image/png", b"\x89PNG\r\n\x1a\n"), "binary")

    def test_fetch_invalid_limits(self):
        _, scope = self.fetch_scope()
        input_path = self.write_input("empty.txt", [])
        with self.assertRaises(InputError):
            js.fetch_js(str(scope), str(input_path), str(self.tmp / "x"), workers=0)
        with self.assertRaises(InputError):
            js.fetch_js(str(scope), str(input_path), str(self.tmp / "x"), per_host=0)


APP_EXTRACT_JS = "\n".join(
    [
        "const config = {",
        '  awsKey: "%s",' % FAKE_AWS,
        '  googleApiKey: "%s",' % FAKE_GOOGLE,
        '  stripeKey: "%s",' % FAKE_STRIPE,
        '  apiKey: "example_placeholder_123",',
        '  password: "SuperSecretPassword123!",',
        '  apiBase: "https://api.acme.test/v2",',
        '  adminBase: "https://admin.acme.test/internal",',
        '  external: "https://thirdparty.invalid/x",',
        '  relative: "/api/v1/users?include=profile",',
        '  privatePath: "/private/hidden",',
        '  socket: "wss://socket.acme.test/realtime",',
        '  regex: "/^[a-z]+$/",',
        '  spaced: "hello world",',
        "  templ: `/api/v3/items/${id}/details`,",
        "};",
        'fetch("/api/v2/orders?limit=10");',
        "//# sourceMappingURL=app.js.map",
        "",
    ]
)
OLD_JS = 'fetch("/legacy/export?legacyParam=1");\n//# sourceMappingURL=old.js.map\n'


class ExtractTests(WorkspaceTestCase):
    def build_run(self):
        pdir, scope = self.make_program()
        run = pdir / "recon" / "javascript" / "test-run"
        files = run / "raw" / "files"
        files.mkdir(parents=True)
        (files / "aaaa-app.js").write_text(APP_EXTRACT_JS, encoding="utf-8")
        (files / "bbbb-old.js").write_text(OLD_JS, encoding="utf-8")
        write_jsonl(
            run / "raw" / "url-file-map.jsonl",
            [
                {
                    "url": "https://acme.test/static/app.js",
                    "file": "raw/files/aaaa-app.js",
                    "status": "downloaded",
                    "sources": ["url_enum"],
                },
                {
                    "url": "https://acme.test/static/old.js",
                    "file": "raw/files/bbbb-old.js",
                    "status": "downloaded",
                    "sources": ["wayback"],
                    "historical_only": True,
                },
            ],
        )
        return pdir, scope, run, files

    def test_extract_endpoints_parameters_sourcemaps_and_secrets(self):
        _, scope, run, files = self.build_run()
        summary = js.extract_js(str(scope), str(files), str(run))
        self.assertTrue(summary["ok"])
        counts = summary["counts"]
        self.assertEqual(counts["files_scanned"], 2)
        self.assertEqual(counts["endpoints"], 5)
        self.assertEqual(counts["parameters"], 3)
        self.assertEqual(counts["hosts"], 2)
        self.assertEqual(counts["sourcemaps"], 2)
        self.assertEqual(counts["secrets"], 4)
        self.assertEqual(counts["out_of_scope_endpoints"], 3)

        extract_dir = run / "processed" / "extract"
        endpoints = (extract_dir / "endpoints.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            endpoints,
            [
                "/api/v1/users",
                "/api/v2/orders",
                "/api/v3/items/{param}/details",
                "/legacy/export",
                "https://api.acme.test/v2",
            ],
        )
        self.assertNotIn("wss://socket.acme.test/realtime", endpoints)
        self.assertNotIn("/^[a-z]+$/", endpoints)
        params = (extract_dir / "parameters.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(params, ["include", "legacyParam", "limit"])
        hosts = (extract_dir / "hosts.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(hosts, ["acme.test", "api.acme.test"])
        maps = (extract_dir / "sourcemaps.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            maps,
            [
                "https://acme.test/static/app.js.map",
                "https://acme.test/static/old.js.map",
            ],
        )

        records = read_jsonl(extract_dir / "endpoints.jsonl")
        by_value = {}
        for record in records:
            by_value.setdefault(record["value"], record)
        self.assertEqual(by_value["/api/v1/users"]["category"], "same_host")
        self.assertEqual(by_value["https://api.acme.test/v2"]["category"], "other_in_scope_host")
        self.assertEqual(by_value["/legacy/export"]["source_url"], "https://acme.test/static/old.js")

        rejected = (run / "rejected" / "out-of-scope-endpoints.txt").read_text(encoding="utf-8")
        self.assertIn("https://admin.acme.test/internal", rejected)
        self.assertIn("https://thirdparty.invalid/x", rejected)
        self.assertIn("/private/hidden", rejected)
        self.assertEqual(
            (run / "rejected" / "out-of-scope-sourcemaps.txt").read_text(encoding="utf-8"),
            "",
        )

        secrets = read_jsonl(extract_dir / "secrets.jsonl")
        by_value_secret = {record["value"]: record for record in secrets}
        self.assertEqual(
            set(by_value_secret),
            {FAKE_AWS, FAKE_GOOGLE, FAKE_STRIPE, "SuperSecretPassword123!"},
        )
        self.assertNotIn("example_placeholder_123", by_value_secret)
        self.assertEqual(by_value_secret[FAKE_AWS]["line"], 2)
        self.assertEqual(by_value_secret[FAKE_AWS]["pattern"], "aws_access_key_id")
        self.assertEqual(by_value_secret[FAKE_AWS]["priority"], "high")
        self.assertIn("awsKey", by_value_secret[FAKE_AWS]["context"])
        self.assertEqual(by_value_secret[FAKE_AWS]["file"], "raw/files/aaaa-app.js")
        self.assertEqual(by_value_secret[FAKE_AWS]["source_url"], "https://acme.test/static/app.js")
        self.assertEqual(by_value_secret["SuperSecretPassword123!"]["priority"], "medium")

        leads = (extract_dir / "secret-leads.md").read_text(encoding="utf-8")
        self.assertIn("LOCAL ONLY", leads)
        for value in (FAKE_AWS, FAKE_GOOGLE, FAKE_STRIPE, "SuperSecretPassword123!"):
            self.assertIn(value, leads)
        self.assertNotIn("example_placeholder_123", leads)

    def test_extract_without_map_keeps_relative_paths_and_sourcemaps(self):
        _, scope = self.make_program()
        files = self.tmp / "loose-files"
        files.mkdir()
        (files / "x.js").write_text(
            'fetch("/relative/api");\n//# sourceMappingURL=x.js.map\n',
            encoding="utf-8",
        )
        out = self.tmp / "loose-run"
        summary = js.extract_js(str(scope), str(files), str(out))
        self.assertEqual(summary["counts"]["files_scanned"], 1)
        endpoints = (out / "processed" / "extract" / "endpoints.txt").read_text(
            encoding="utf-8"
        ).splitlines()
        self.assertEqual(endpoints, ["/relative/api"])
        record = read_jsonl(out / "processed" / "extract" / "endpoints.jsonl")[0]
        self.assertEqual(record["category"], "unknown")
        sourcemaps = (out / "processed" / "extract" / "sourcemaps.txt").read_text(
            encoding="utf-8"
        ).splitlines()
        self.assertEqual(sourcemaps, ["x.js.map"])
        hosts = (out / "processed" / "extract" / "hosts.txt").read_text(
            encoding="utf-8"
        ).splitlines()
        self.assertEqual(hosts, ["# none discovered"])

    def test_extract_missing_files_dir(self):
        _, scope = self.make_program()
        with self.assertRaises(InputError):
            js.extract_js(str(scope), str(self.tmp / "missing"), str(self.tmp / "out"))


class ToolParseCliTests(WorkspaceTestCase):
    def setUp(self):
        super().setUp()
        self.pdir, self.scope = self.make_program()
        self.run = self.pdir / "recon" / "javascript" / "tools-run"
        files = self.run / "raw" / "files"
        files.mkdir(parents=True)
        self.app_file = files / "aaaa-app.js"
        self.app_file.write_text("const a = 1;\n", encoding="utf-8")
        self.map_path = write_jsonl(
            self.run / "raw" / "url-file-map.jsonl",
            [
                {
                    "url": "https://acme.test/static/app.js",
                    "file": "raw/files/aaaa-app.js",
                    "status": "downloaded",
                }
            ],
        )

    def test_parse_all_four_tools_and_secretfinder_uri_resolution(self):
        jsecret_out = self.write_input(
            "jsecret.out",
            [
                "https://acme.test/static/app.js  \x1b[32m  credentials-disclosure[695] : "
                'awsKey: "%s" \x1b[00m' % FAKE_AWS,
                "https://acme.test/static/app.js  \x1b[32m  google_api : %s \x1b[00m"
                % FAKE_GOOGLE,
            ],
        )
        summary = js.parse_tool_cli("jsecret", str(jsecret_out), str(self.run))
        self.assertEqual(summary["counts"]["secrets"], 2)
        records = read_jsonl(self.run / "processed" / "tools" / "jsecret-secrets.jsonl")
        self.assertEqual(records[0]["value"], FAKE_AWS)
        self.assertEqual(records[0]["pattern"], "credentials-disclosure[695]")

        mantra_out = self.write_input(
            "mantra.out",
            [
                "\x1b[31mMANTRA banner",
                "\x1b[1;32m[+]\x1b[37m https://acme.test/static/app.js "
                "\x1b[1;32m[\x1b[37m%s\x1b[1;32m]\x1b[37m" % FAKE_STRIPE,
            ],
        )
        summary = js.parse_tool_cli("mantra", str(mantra_out), str(self.run))
        self.assertEqual(summary["counts"]["secrets"], 1)
        records = read_jsonl(self.run / "processed" / "tools" / "mantra-secrets.jsonl")
        self.assertEqual(records[0]["value"], FAKE_STRIPE)

        jsleak_out = self.write_input(
            "jsleak.out",
            [
                "[+] Found [Stripe Live Key] [%s] [https://acme.test/static/app.js]"
                % FAKE_STRIPE,
                "[+] Found link: [/api/v1/users?include=profile] in [https://acme.test/static/app.js]",
                "[+] Found link: [https://api.acme.test/v2] in [https://acme.test/static/app.js]",
            ],
        )
        summary = js.parse_tool_cli("jsleak", str(jsleak_out), str(self.run))
        self.assertEqual(summary["counts"]["secrets"], 1)
        self.assertEqual(summary["counts"]["endpoints"], 2)
        endpoints = read_jsonl(self.run / "processed" / "tools" / "jsleak-endpoints.jsonl")
        self.assertEqual(
            [record["value"] for record in endpoints],
            ["/api/v1/users?include=profile", "https://api.acme.test/v2"],
        )

        uri = self.app_file.resolve().as_uri()
        secretfinder_out = self.write_input(
            "secretfinder.out",
            [
                "[ + ] URL: %s" % uri,
                "AWS Access Key ID Value\t->\t%s" % FAKE_AWS,
                "Google API Key\t->\t%s" % FAKE_GOOGLE,
            ],
        )
        summary = js.parse_tool_cli(
            "secretfinder",
            str(secretfinder_out),
            str(self.run),
            map_path=str(self.map_path),
        )
        self.assertEqual(summary["counts"]["secrets"], 2)
        records = read_jsonl(self.run / "processed" / "tools" / "secretfinder-secrets.jsonl")
        self.assertEqual(records[0]["url"], "https://acme.test/static/app.js")
        self.assertEqual(records[0]["value"], FAKE_AWS)
        self.assertEqual(records[1]["value"], FAKE_GOOGLE)

    def test_parse_cli_and_unknown_tool_errors(self):
        jsleak_out = self.write_input(
            "jsleak-cli.out",
            [
                "[+] Found link: [/cli/endpoint] in [https://acme.test/static/app.js]",
            ],
        )
        cli_run = self.pdir / "recon" / "javascript" / "cli-tools-run"
        code, payload, _, _ = self.run_cli(
            [
                "js",
                "tools",
                "parse",
                "--tool",
                "jsleak",
                "--input",
                str(jsleak_out),
                "--out-dir",
                str(cli_run),
            ]
        )
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["counts"]["endpoints"], 1)
        self.assertTrue((cli_run / "processed" / "tools" / "jsleak-endpoints.jsonl").is_file())

        code, payload, _, err = self.run_cli(
            [
                "js",
                "tools",
                "parse",
                "--tool",
                "nope",
                "--input",
                str(jsleak_out),
                "--out-dir",
                str(cli_run),
            ]
        )
        self.assertEqual(code, 2)
        self.assertIsNone(payload)
        self.assertIn("invalid choice", err)
        with self.assertRaises(InputError):
            js.parse_tool_cli("unknown", str(jsleak_out), str(cli_run))


class CorrelateTests(WorkspaceTestCase):
    def build_correlated_run(self):
        pdir, scope = self.make_program()
        run = pdir / "recon" / "javascript" / "test-run"
        files = run / "raw" / "files"
        files.mkdir(parents=True)
        (files / "aaaa-app.js").write_text(APP_EXTRACT_JS, encoding="utf-8")
        (files / "bbbb-old.js").write_text(OLD_JS, encoding="utf-8")
        write_jsonl(
            run / "raw" / "url-file-map.jsonl",
            [
                {
                    "url": "https://acme.test/static/app.js",
                    "file": "raw/files/aaaa-app.js",
                    "status": "downloaded",
                    "sources": ["url_enum"],
                },
                {
                    "url": "https://acme.test/static/old.js",
                    "file": "raw/files/bbbb-old.js",
                    "status": "downloaded",
                    "sources": ["wayback"],
                    "historical_only": True,
                },
            ],
        )
        js.extract_js(str(scope), str(files), str(run))
        write_jsonl(
            run / "processed" / "js-urls.jsonl",
            [
                {
                    "url": "https://acme.test/static/app.js",
                    "sources": ["url_enum"],
                    "historical_only": False,
                },
                {
                    "url": "https://acme.test/static/old.js",
                    "sources": ["wayback"],
                    "historical_only": True,
                },
            ],
        )
        jsecret_out = self.write_input(
            "jsecret.out",
            [
                "https://acme.test/static/app.js  \x1b[32m  credentials-disclosure[695] : "
                'awsKey: "%s" \x1b[00m' % FAKE_AWS,
                "https://acme.test/static/app.js  \x1b[32m  google_api : %s \x1b[00m"
                % FAKE_GOOGLE,
            ],
        )
        js.parse_tool_cli("jsecret", str(jsecret_out), str(run))
        jsleak_out = self.write_input(
            "jsleak.out",
            [
                "[+] Found [Stripe Live Key] [%s] [https://acme.test/static/app.js]"
                % FAKE_STRIPE,
                "[+] Found link: [/api/v1/users?include=profile] in [https://acme.test/static/app.js]",
                "[+] Found link: [https://api.acme.test/v2] in [https://acme.test/static/app.js]",
                "[+] Found link: [/tool-only/orders?toolParam=1] in [https://acme.test/static/app.js]",
                "[+] Found link: [https://admin.acme.test/tool-out] in [https://acme.test/static/app.js]",
            ],
        )
        js.parse_tool_cli("jsleak", str(jsleak_out), str(run))
        agent_endpoints = run / "processed" / "endpoints-agent.txt"
        agent_endpoints.write_text(
            "\n".join(
                [
                    "/api/v1/users",
                    "/agent-only/feature?agentParam=1",
                    "https://api.acme.test/agent-only",
                    "https://admin.acme.test/agent-out",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        url_recon = self.write_input(
            "url-recon.txt",
            [
                "https://acme.test/static/app.js",
                "https://acme.test/api/v1/users",
                "https://api.acme.test/v2",
                "https://acme.test/static/old.js",
            ],
        )
        burp = self.tmp / "burp-history.json"
        burp.write_text(
            json.dumps(
                [
                    {"url": "https://acme.test/api/v2/orders"},
                    {"url": "https://acme.test/api/v1/users"},
                ]
            ),
            encoding="utf-8",
        )
        agent_notes = self.write_input(
            "agent-notes.md", ["Observed: checkout flow uses /api/v2/orders."]
        )
        feature_notes = self.write_input("feature-notes-input.md", ["Feature: orders"])
        return {
            "pdir": pdir,
            "scope": scope,
            "run": run,
            "url_recon": url_recon,
            "burp": burp,
            "agent_notes": agent_notes,
            "feature_notes": feature_notes,
            "agent_endpoints": agent_endpoints,
        }

    def test_correlate_full_outputs_tracks_secrets_and_verify(self):
        ctx = self.build_correlated_run()
        summary = js.correlate_js(
            str(ctx["scope"]),
            str(ctx["run"]),
            url_list=str(ctx["url_recon"]),
            enum_jsonl=str(ctx["run"] / "processed" / "js-urls.jsonl"),
            agent_notes=str(ctx["agent_notes"]),
            burp_history=str(ctx["burp"]),
            feature_notes=str(ctx["feature_notes"]),
        )
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["burp_history"], "available")
        self.assertTrue(summary["url_recon_available"])
        self.assertTrue(summary["agent_track_available"])
        counts = summary["counts"]
        self.assertEqual(counts["endpoints"], 8)
        self.assertEqual(counts["extract_endpoints"], 5)
        self.assertEqual(counts["tool_endpoints"], 3)
        self.assertEqual(counts["agent_endpoints"], 3)
        self.assertEqual(counts["agent_only"], 2)
        self.assertEqual(counts["tool_only"], 2)
        self.assertEqual(counts["agent_tool_both"], 1)
        self.assertEqual(counts["parameters"], 5)
        self.assertEqual(counts["hosts"], 2)
        self.assertEqual(counts["sourcemaps"], 2)
        self.assertEqual(counts["secrets"], 4)
        self.assertEqual(counts["high_secrets"], 3)
        self.assertEqual(counts["medium_secrets"], 1)
        self.assertEqual(counts["low_secrets"], 0)
        self.assertEqual(counts["in_burp"], 2)
        self.assertEqual(counts["historical_only"], 1)
        self.assertEqual(counts["out_of_scope_rejected"], 2)
        rejected_extract = (
            ctx["run"] / "rejected" / "out-of-scope-endpoints.txt"
        ).read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(rejected_extract), 3)

        processed = ctx["run"] / "processed"
        for name in (
            "endpoints.txt",
            "parameters.txt",
            "hosts.txt",
            "sourcemaps.txt",
            "secret-leads.md",
            "endpoints-tools.txt",
            "correlated-endpoints.jsonl",
            "correlated-secrets.jsonl",
            "historical-endpoints.txt",
            "historical-endpoints.jsonl",
            "unobserved-endpoints.txt",
            "unobserved-endpoints.jsonl",
            "prioritized-findings.md",
            "correlation.md",
            "feature-notes.md",
        ):
            path = processed / name
            self.assertTrue(path.is_file(), name)
            self.assertGreater(path.stat().st_size, 0, name)

        correlated = read_jsonl(processed / "correlated-endpoints.jsonl")
        by_value = {record["value"]: record for record in correlated}
        self.assertEqual(
            by_value["/api/v1/users"]["sources"],
            ["agent", "extract", "tool:jsleak"],
        )
        self.assertTrue(by_value["/api/v1/users"]["in_url_recon"])
        self.assertTrue(by_value["/api/v1/users"]["in_burp"])
        self.assertEqual(by_value["/api/v2/orders"]["sources"], ["extract"])
        self.assertTrue(by_value["/api/v2/orders"]["in_burp"])
        self.assertTrue(by_value["/api/v2/orders"]["not_in_url_recon"])
        self.assertEqual(by_value["/legacy/export"]["sources"], ["extract"])
        self.assertTrue(by_value["/legacy/export"]["historical_only"])
        self.assertTrue(by_value["/legacy/export"]["not_in_url_recon"])
        self.assertEqual(by_value["/tool-only/orders"]["sources"], ["tool:jsleak"])
        self.assertEqual(by_value["/agent-only/feature"]["sources"], ["agent"])
        self.assertEqual(
            by_value["https://api.acme.test/agent-only"]["sources"], ["agent"]
        )
        self.assertTrue(by_value["https://api.acme.test/v2"]["in_url_recon"])
        self.assertNotIn("https://admin.acme.test/tool-out", by_value)
        self.assertNotIn("https://admin.acme.test/agent-out", by_value)

        tool_endpoints = (processed / "endpoints-tools.txt").read_text(
            encoding="utf-8"
        ).splitlines()
        self.assertEqual(
            tool_endpoints,
            ["/api/v1/users", "/tool-only/orders", "https://api.acme.test/v2"],
        )
        self.assertNotIn("/agent-only/feature", tool_endpoints)
        agent_lines = ctx["agent_endpoints"].read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(agent_lines), 4)
        union_endpoints = (processed / "endpoints.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(union_endpoints), 8)
        self.assertIn("/agent-only/feature", union_endpoints)
        self.assertIn("/tool-only/orders", union_endpoints)
        historical = (processed / "historical-endpoints.txt").read_text(
            encoding="utf-8"
        ).splitlines()
        self.assertEqual(historical, ["/legacy/export"])
        unobserved = (processed / "unobserved-endpoints.txt").read_text(
            encoding="utf-8"
        ).splitlines()
        self.assertIn("/api/v2/orders", unobserved)
        self.assertIn("/legacy/export", unobserved)
        self.assertIn("/tool-only/orders", unobserved)
        params = (processed / "parameters.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            params, ["agentParam", "include", "legacyParam", "limit", "toolParam"]
        )
        hosts = (processed / "hosts.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(hosts, ["acme.test", "api.acme.test"])

        secrets = read_jsonl(processed / "correlated-secrets.jsonl")
        secret_by_value = {record["value"]: record for record in secrets}
        self.assertEqual(
            set(secret_by_value),
            {FAKE_AWS, FAKE_GOOGLE, FAKE_STRIPE, "SuperSecretPassword123!"},
        )
        self.assertEqual(
            secret_by_value[FAKE_AWS]["sources"], ["extract", "tool:jsecret"]
        )
        self.assertEqual(
            secret_by_value[FAKE_GOOGLE]["sources"], ["extract", "tool:jsecret"]
        )
        self.assertEqual(
            secret_by_value[FAKE_STRIPE]["sources"], ["extract", "tool:jsleak"]
        )
        self.assertEqual(secret_by_value[FAKE_STRIPE]["priority"], "high")
        self.assertIn(
            "aws_access_key_id", secret_by_value[FAKE_AWS]["patterns"]
        )
        self.assertIn(
            "credentials-disclosure[695]", secret_by_value[FAKE_AWS]["patterns"]
        )
        self.assertEqual(
            secret_by_value["SuperSecretPassword123!"]["sources"], ["extract"]
        )
        self.assertEqual(secret_by_value["SuperSecretPassword123!"]["priority"], "medium")

        leads = (processed / "secret-leads.md").read_text(encoding="utf-8")
        self.assertIn("LOCAL ONLY", leads)
        for value in (FAKE_AWS, FAKE_GOOGLE, FAKE_STRIPE, "SuperSecretPassword123!"):
            self.assertIn(value, leads)

        prioritized = (processed / "prioritized-findings.md").read_text(encoding="utf-8")
        self.assertIn("burp_history: available", prioritized)
        self.assertIn(FAKE_AWS, prioritized)
        self.assertIn("/legacy/export", prioritized)
        self.assertIn("/agent-only/feature", prioritized)
        self.assertIn("/tool-only/orders", prioritized)
        self.assertIn("not a", prioritized.lower())
        report = (processed / "correlation.md").read_text(encoding="utf-8")
        self.assertIn("burp_history: available", report)
        self.assertIn("Agent source-review track available: `true`", report)
        self.assertIn("App Mapper / Notion handoff", report)
        features = (processed / "feature-notes.md").read_text(encoding="utf-8")
        self.assertIn("Observed: checkout flow uses /api/v2/orders.", features)
        self.assertIn("Feature: orders", features)
        self.assertIn("| Host | Feature segment |", features)
        self.assertIn("/api/v2/orders", features)
        rejected = (ctx["run"] / "rejected" / "correlated-out-of-scope-endpoints.txt").read_text(
            encoding="utf-8"
        )
        self.assertIn("https://admin.acme.test/tool-out", rejected)
        self.assertIn("https://admin.acme.test/agent-out", rejected)

        init_run("acme", "javascript", str(ctx["scope"]), run_id="test-run")
        result, code = verify_run("acme", "test-run", "javascript")
        self.assertEqual(code, 0)
        self.assertTrue(result["ok"])

    def test_correlate_burp_history_not_available(self):
        _, scope = self.make_program()
        run = self.tmp / "programs" / "acme" / "recon" / "javascript" / "empty-run"
        summary = js.correlate_js(str(scope), str(run))
        self.assertEqual(summary["burp_history"], "not_available")
        self.assertFalse(summary["url_recon_available"])
        self.assertFalse(summary["agent_track_available"])
        self.assertEqual(summary["counts"]["endpoints"], 0)
        processed = run / "processed"
        for name in (
            "endpoints.txt",
            "parameters.txt",
            "hosts.txt",
            "sourcemaps.txt",
            "secret-leads.md",
            "prioritized-findings.md",
            "correlation.md",
            "feature-notes.md",
        ):
            self.assertTrue((processed / name).is_file(), name)
            self.assertGreater((processed / name).stat().st_size, 0, name)
        prioritized = (processed / "prioritized-findings.md").read_text(encoding="utf-8")
        self.assertIn("burp_history: not_available", prioritized)
        self.assertIn("absence", prioritized.lower())
        self.assertIn("no absence claim is made", prioritized.lower())
        report = (processed / "correlation.md").read_text(encoding="utf-8")
        self.assertIn("burp_history: not_available", report)
        self.assertIn("Agent endpoint file was not provided", prioritized)
        self.assertIn("URL enumeration data was not supplied", prioritized)

    def test_correlate_missing_input_files_raise(self):
        _, scope = self.make_program()
        run = self.tmp / "programs" / "acme" / "recon" / "javascript" / "missing-run"
        missing = self.tmp / "does-not-exist.txt"
        with self.assertRaises(InputError):
            js.correlate_js(str(scope), str(run), url_list=str(missing))
        with self.assertRaises(InputError):
            js.correlate_js(str(scope), str(run), agent_endpoints=str(missing))
        with self.assertRaises(InputError):
            js.correlate_js(str(scope), str(run), enum_jsonl=str(missing))
        with self.assertRaises(InputError):
            js.correlate_js(str(scope), str(run), agent_notes=str(missing))
        with self.assertRaises(InputError):
            js.correlate_js(str(scope), str(run), feature_notes=str(missing))


class JsCliErrorTests(WorkspaceTestCase):
    def setUp(self):
        super().setUp()
        _, self.scope = self.make_program()

    def test_extract_missing_files_dir_returns_error(self):
        code, payload, _, err = self.run_cli(
            [
                "js",
                "extract",
                "--scope",
                str(self.scope),
                "--files-dir",
                str(self.tmp / "missing"),
                "--out-dir",
                str(self.tmp / "cli-out"),
            ]
        )
        self.assertNotEqual(code, 0)
        self.assertIsNotNone(payload)
        self.assertFalse(payload["ok"])
        self.assertIn("files directory not found", payload["error"])
        self.assertIn("error:", err)

    def test_fetch_invalid_workers_returns_error(self):
        input_path = self.write_input("one.txt", ["https://acme.test/static/app.js"])
        code, payload, _, _ = self.run_cli(
            [
                "js",
                "fetch",
                "--scope",
                str(self.scope),
                "--input",
                str(input_path),
                "--out-dir",
                str(self.tmp / "cli-fetch"),
                "--workers",
                "0",
            ]
        )
        self.assertNotEqual(code, 0)
        self.assertIsNotNone(payload)
        self.assertFalse(payload["ok"])
        self.assertIn("workers", payload["error"])

    def test_enum_out_of_scope_domain_returns_error(self):
        code, payload, _, _ = self.run_cli(
            [
                "js",
                "enum",
                "--scope",
                str(self.scope),
                "--out-dir",
                str(self.tmp / "cli-enum"),
                "--domain",
                "evil.test",
                "--delay",
                "0",
            ]
        )
        self.assertNotEqual(code, 0)
        self.assertIsNotNone(payload)
        self.assertFalse(payload["ok"])
        self.assertIn("out of scope", payload["error"])

    def test_correlate_missing_url_list_returns_error(self):
        code, payload, _, _ = self.run_cli(
            [
                "js",
                "correlate",
                "--scope",
                str(self.scope),
                "--out-dir",
                str(self.tmp / "cli-corr"),
                "--url-list",
                str(self.tmp / "missing.txt"),
            ]
        )
        self.assertNotEqual(code, 0)
        self.assertIsNotNone(payload)
        self.assertFalse(payload["ok"])
        self.assertIn("URL recon file not found", payload["error"])


class RepoHygieneTests(unittest.TestCase):
    def test_new_modules_present_and_sensitive_paths_ignored(self):
        root = Path(__file__).resolve().parents[2]
        gitignore = (root / ".gitignore").read_text(encoding="utf-8")
        for pattern in (
            "tools/",
            "programs/*",
            "!programs/_template/",
            ".env",
            "shared/tools.local.json",
        ):
            self.assertIn(pattern, gitignore)
        for relative in (
            "scripts/bbh/javascript.py",
            "scripts/bbh/js_tools.py",
            "scripts/tests/test_js.py",
        ):
            self.assertTrue((root / relative).is_file(), relative)
