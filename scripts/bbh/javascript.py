"""JavaScript intelligence utilities: enumeration, download, extraction, correlation.

Standard library only. This module reuses the shared scope, normalization,
deduplication, and run helpers. It never executes downloaded JavaScript, never
uses a loopback HTTP server, and never bypasses the scope engine.
"""

from __future__ import annotations

import bisect
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

from . import InputError, ScopeError
from .classify import JS_EXTENSIONS, classify_url, url_parameters
from .dedupe import dedupe_lines
from .js_tools import clean_secret_value, infer_priority, parse_tool_output
from .normalize import canonical_url
from .scope import Scope, load_scope
from .util import atomic_write_json, read_lines, utcnow, write_lines, write_text

DEFAULT_CDX_URL = "https://web.archive.org/cdx/search/cdx"
DEFAULT_USER_AGENT = "bbh-js-fetch/1.0 (+authorized-recon)"
DEFAULT_MAX_FILE_SIZE = 5 * 1024 * 1024
DEFAULT_MAX_TOTAL_SIZE = 100 * 1024 * 1024
DEFAULT_MAX_FILES = 2000
NONE_FOUND = "# none discovered"
REDIRECT_CODES = (301, 302, 303, 307, 308)

ASSET_EXTENSIONS = frozenset(
    {
        ".js", ".mjs", ".cjs", ".jsx", ".map", ".css", ".png", ".jpg", ".jpeg",
        ".gif", ".svg", ".webp", ".ico", ".bmp", ".avif", ".woff", ".woff2",
        ".ttf", ".otf", ".eot", ".mp4", ".webm", ".mp3", ".wav", ".ogg",
        ".pdf", ".zip", ".gz", ".tgz",
    }
)


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------


def _ensure_stage_dirs(root: Path) -> None:
    for name in ("raw", "processed", "rejected", "logs"):
        (root / name).mkdir(parents=True, exist_ok=True)


def _atomic_write_text(path: Path, text: str) -> None:
    """Write mutable metadata atomically (state, cache, summaries)."""

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _jsonl_text(records: Iterable[dict]) -> str:
    return "".join(
        json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n"
        for record in records
    )


def _write_jsonl(path: Path, records: Iterable[dict]) -> str:
    return write_text(path, _jsonl_text(records))


def _read_jsonl(path: Path) -> List[dict]:
    if not path.is_file():
        return []
    records: List[dict] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise InputError("cannot read %s: %s" % (path, exc)) from exc
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        try:
            record = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _write_list(path: Path, lines: Iterable[str], *, comment_if_empty: bool = True) -> str:
    items = list(lines)
    if not items and comment_if_empty:
        items = [NONE_FOUND]
    return write_lines(path, items)


def _host(url: str) -> Optional[str]:
    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return "%s://%s" % (parts.scheme, parts.netloc)


def _is_js_url(url: str) -> bool:
    try:
        path = urlsplit(url).path
    except ValueError:
        return False
    return os.path.splitext(path)[1].lower() in JS_EXTENSIONS


def _line_starts(text: str) -> List[int]:
    starts = [0]
    for match in re.finditer("\n", text):
        starts.append(match.end())
    return starts


def _line_at(text: str, starts: Sequence[int], pos: int) -> Tuple[int, str]:
    index = bisect.bisect_right(starts, pos) - 1
    if index < 0:
        index = 0
    start = starts[index]
    end = text.find("\n", start)
    if end == -1:
        end = len(text)
    return index + 1, text[start:end].strip()


# ---------------------------------------------------------------------------
# Wayback historical enumeration
# ---------------------------------------------------------------------------


def _scope_domain_specs(scope: Scope, extra_domains: Sequence[str]) -> List[Tuple[str, str]]:
    specs_by_host: Dict[str, str] = {}
    order: List[str] = []
    for entry in scope.in_scope:
        if entry.kind == "ip":
            continue
        match_type = "domain" if entry.kind == "wildcard" else "prefix"
        if entry.host not in specs_by_host:
            specs_by_host[entry.host] = match_type
            order.append(entry.host)
        elif match_type == "domain":
            specs_by_host[entry.host] = "domain"
    for raw in extra_domains or []:
        domain = str(raw).strip().lower()
        if not domain:
            continue
        check = scope.check_host(domain)
        if check.verdict == "out_of_scope":
            raise ScopeError("domain is out of scope: %s (%s)" % (domain, check.reason))
        if check.verdict == "ambiguous":
            covered = any(
                entry.host == domain or entry.host.endswith("." + domain) or domain.endswith("." + entry.host)
                for entry in scope.in_scope
                if entry.kind != "ip"
            )
            if not covered:
                raise ScopeError("domain is not clearly in scope: %s (%s)" % (domain, check.reason))
        if domain not in specs_by_host:
            order.append(domain)
        specs_by_host[domain] = "domain"
    return [(host, specs_by_host[host]) for host in order]


def parse_cdx_body(body: str) -> List[Dict[str, str]]:
    """Parse CDX JSON or text output into row dictionaries."""

    text = (body or "").strip()
    if not text:
        return []
    rows: List[Dict[str, str]] = []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, list):
        header: Optional[List[str]] = None
        for item in data:
            if isinstance(item, list):
                if header is None and item and str(item[0]).lower() in (
                    "original", "urlkey", "timestamp",
                ):
                    header = [str(col).lower() for col in item]
                    continue
                if header and len(item) >= len(header):
                    row = {header[i]: str(item[i]) for i in range(len(header))}
                elif item:
                    row = {
                        "original": str(item[0]),
                        "timestamp": str(item[1]) if len(item) > 1 else "",
                        "mimetype": str(item[2]) if len(item) > 2 else "",
                        "statuscode": str(item[3]) if len(item) > 3 else "",
                    }
                else:
                    continue
                rows.append(row)
            elif isinstance(item, dict):
                rows.append({str(k).lower(): str(v) for k, v in item.items()})
        return rows
    if isinstance(data, dict):
        if "original" in data:
            return [{str(k).lower(): str(v) for k, v in data.items()}]
        return []
    header: Optional[List[str]] = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("["):
            try:
                item = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(item, list) and item:
                if (
                    header is None
                    and str(item[0]).lower() in ("original", "urlkey", "timestamp")
                ):
                    header = [str(col).lower() for col in item]
                    continue
                if header and len(item) >= len(header):
                    rows.append({header[i]: str(item[i]) for i in range(len(header))})
                else:
                    rows.append(
                        {
                            "original": str(item[0]),
                            "timestamp": str(item[1]) if len(item) > 1 else "",
                            "mimetype": str(item[2]) if len(item) > 2 else "",
                            "statuscode": str(item[3]) if len(item) > 3 else "",
                        }
                    )
            continue
        parts = stripped.split(None, 3)
        if len(parts) >= 1 and "://" in parts[0]:
            rows.append(
                {
                    "original": parts[0],
                    "timestamp": parts[1] if len(parts) > 1 else "",
                    "mimetype": parts[2] if len(parts) > 2 else "",
                    "statuscode": parts[3] if len(parts) > 3 else "",
                }
            )
    return rows


def _cdx_fetch(
    cdx_url: str,
    domain: str,
    match_type: str,
    page: int,
    page_size: int,
    timeout: float,
) -> bytes:
    params = {
        "url": domain if match_type == "domain" else domain + "/*",
        "output": "json",
        "fl": "original,timestamp,mimetype,statuscode",
        "collapse": "urlkey",
        "filter": r"original:.*\.(js|mjs|cjs|jsx|map)",
        "page": str(page),
        "pageSize": str(page_size),
    }
    if match_type == "domain":
        params["matchType"] = "domain"
    query = urllib.parse.urlencode(params)
    separator = "&" if "?" in cdx_url else "?"
    request = urllib.request.Request(
        cdx_url + separator + query,
        headers={"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json,text/plain,*/*"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def _normalize_scope_urls(
    urls: Iterable[str],
    scope: Scope,
) -> Tuple[List[str], List[str], List[str]]:
    in_scope: List[str] = []
    out_lines: List[str] = []
    ambiguous_lines: List[str] = []
    seen: Set[str] = set()
    for raw in urls:
        text = raw.strip()
        if not text or text.startswith("#"):
            continue
        canonical = canonical_url(text)
        if canonical is None:
            ambiguous_lines.append("%s\tinvalid or unsupported URL" % text)
            continue
        if canonical in seen:
            continue
        seen.add(canonical)
        check = scope.check_url(canonical)
        if check.verdict == "in_scope":
            in_scope.append(canonical)
        elif check.verdict == "out_of_scope":
            out_lines.append("%s\t%s" % (canonical, check.reason))
        else:
            ambiguous_lines.append("%s\t%s" % (canonical, check.reason))
    return in_scope, out_lines, ambiguous_lines


def js_enum(
    scope_path: str,
    input_path: Optional[str],
    out_dir: str,
    *,
    cdx_url: str = DEFAULT_CDX_URL,
    extra_domains: Optional[Sequence[str]] = None,
    page_size: int = 5000,
    delay: float = 0.5,
    timeout: float = 30.0,
    max_pages: int = 20,
    max_urls: int = 50000,
) -> dict:
    """Enumerate current JS URLs and Wayback CDX historical JS URLs."""

    scope = load_scope(scope_path)
    root = Path(out_dir)
    _ensure_stage_dirs(root)

    current_urls: List[str] = []
    out_lines: List[str] = []
    ambiguous_lines: List[str] = []
    if input_path:
        current_urls, out_lines, ambiguous_lines = _normalize_scope_urls(
            read_lines(input_path), scope
        )

    specs = _scope_domain_specs(scope, extra_domains or [])
    if not specs:
        raise InputError("no enumerable domains in scope")

    raw_rows: List[dict] = []
    errors: List[dict] = []
    truncated = False
    requests_made = 0

    for domain, match_type in specs:
        for page in range(max_pages):
            if delay > 0 and requests_made > 0:
                time.sleep(delay)
            requests_made += 1
            try:
                body = _cdx_fetch(cdx_url, domain, match_type, page, page_size, timeout)
            except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
                errors.append(
                    {
                        "domain": domain,
                        "page": page,
                        "error": "%s: %s" % (type(exc).__name__, exc),
                        "time": utcnow(),
                    }
                )
                break
            except Exception as exc:  # defensive: a malformed CDX response must not abort other domains
                errors.append(
                    {
                        "domain": domain,
                        "page": page,
                        "error": "%s: %s" % (type(exc).__name__, exc),
                        "time": utcnow(),
                    }
                )
                break
            rows = parse_cdx_body(body.decode("utf-8", errors="replace"))
            if not rows:
                break
            for row in rows:
                original = row.get("original", "").strip()
                if not original:
                    continue
                raw_rows.append(
                    {
                        "domain": domain,
                        "page": page,
                        "original": original,
                        "timestamp": row.get("timestamp", ""),
                        "mimetype": row.get("mimetype", ""),
                        "statuscode": row.get("statuscode", ""),
                    }
                )
            if len(rows) < page_size:
                break

    current_set = set(current_urls)
    wayback_meta: Dict[str, dict] = {}
    for row in raw_rows:
        original = row["original"]
        canonical = canonical_url(original)
        if canonical is None or not _is_js_url(canonical):
            continue
        if canonical not in wayback_meta:
            wayback_meta[canonical] = {
                "timestamps": [],
                "mimetypes": set(),
                "statuscodes": set(),
            }
        entry = wayback_meta[canonical]
        if row.get("timestamp") and row["timestamp"] not in entry["timestamps"]:
            entry["timestamps"].append(row["timestamp"])
        if row.get("mimetype"):
            entry["mimetypes"].add(row["mimetype"])
        if row.get("statuscode"):
            entry["statuscodes"].add(row["statuscode"])

    records: List[dict] = []
    wayback_rejected: List[str] = []
    seen_output: Set[str] = set()

    for url in current_urls:
        if url in seen_output:
            continue
        seen_output.add(url)
        in_wayback = url in wayback_meta
        record = {
            "url": url,
            "sources": ["url_enum", "wayback"] if in_wayback else ["url_enum"],
            "historical_only": False,
            "wayback_timestamps": wayback_meta.get(url, {}).get("timestamps", []),
            "mimetypes": sorted(wayback_meta.get(url, {}).get("mimetypes", [])),
            "statuscodes": sorted(wayback_meta.get(url, {}).get("statuscodes", [])),
        }
        records.append(record)

    for url in sorted(wayback_meta):
        if url in current_set or url in seen_output:
            continue
        if len(records) >= max_urls:
            truncated = True
            break
        check = scope.check_url(url)
        if check.verdict == "in_scope":
            seen_output.add(url)
            meta = wayback_meta[url]
            records.append(
                {
                    "url": url,
                    "sources": ["wayback"],
                    "historical_only": True,
                    "wayback_timestamps": meta["timestamps"],
                    "mimetypes": sorted(meta["mimetypes"]),
                    "statuscodes": sorted(meta["statuscodes"]),
                }
            )
        elif check.verdict == "out_of_scope":
            wayback_rejected.append("%s\t%s" % (url, check.reason))
        else:
            wayback_rejected.append("%s\tambiguous: %s" % (url, check.reason))

    all_urls = [record["url"] for record in records]
    historical = [record["url"] for record in records if record["historical_only"]]

    _write_jsonl(root / "raw" / "wayback-raw.jsonl", raw_rows)
    _write_jsonl(root / "raw" / "wayback-errors.jsonl", errors)
    _write_jsonl(root / "processed" / "js-urls.jsonl", records)
    _write_list(root / "processed" / "js-urls.txt", all_urls)
    _write_list(root / "processed" / "js-urls-current.txt", current_urls)
    _write_list(root / "processed" / "js-urls-historical.txt", historical)
    _write_list(
        root / "rejected" / "enum-out-of-scope.txt",
        out_lines + wayback_rejected,
        comment_if_empty=False,
    )
    _write_list(
        root / "rejected" / "enum-ambiguous.txt",
        ambiguous_lines,
        comment_if_empty=False,
    )

    summary = {
        "ok": True,
        "command": "js enum",
        "scope": str(scope_path),
        "scope_sha256": scope.sha256,
        "out_dir": str(root),
        "domains": [domain for domain, _ in specs],
        "counts": {
            "current_input": len(current_urls),
            "wayback_rows": len(raw_rows),
            "wayback_js": len(wayback_meta),
            "js_urls": len(records),
            "current": len(current_urls),
            "historical_only": len(historical),
            "both": sum(1 for r in records if len(r["sources"]) == 2),
            "out_of_scope": len(out_lines) + len(wayback_rejected),
            "ambiguous": len(ambiguous_lines),
            "errors": len(errors),
        },
        "partial": bool(errors),
        "truncated": truncated,
        "paths": {
            "js_urls_jsonl": str(root / "processed" / "js-urls.jsonl"),
            "js_urls": str(root / "processed" / "js-urls.txt"),
            "current": str(root / "processed" / "js-urls-current.txt"),
            "historical": str(root / "processed" / "js-urls-historical.txt"),
            "raw": str(root / "raw" / "wayback-raw.jsonl"),
            "errors": str(root / "raw" / "wayback-errors.jsonl"),
        },
    }
    atomic_write_json(root / "raw" / "enum-summary.json", summary)
    return summary


# ---------------------------------------------------------------------------
# Scope-gated fetch, streaming, dedupe, limits, cache and resume
# ---------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


def classify_content(url: str, content_type: str, head: bytes) -> str:
    """Classify downloaded bytes by header and magic bytes, not status alone."""

    if not head:
        return "empty"
    ct = (content_type or "").lower()
    lower = head[:8192].lower()
    stripped = lower.lstrip()
    try:
        extension = os.path.splitext(urlsplit(url).path)[1].lower()
    except ValueError:
        extension = ""

    if extension == ".map" or (b'"mappings"' in lower and b'"sources"' in lower):
        return "sourcemap"
    if stripped.startswith((b"<!doctype html", b"<html", b"<head", b"<body", b"<script")):
        return "html"
    if b"<html" in lower[:1024] or b"<title" in lower[:1024]:
        return "html"
    if "json" in ct or stripped.startswith((b"{", b"[")):
        return "json"
    if "javascript" in ct or "ecmascript" in ct:
        return "javascript"
    if extension in (".js", ".mjs", ".cjs", ".jsx"):
        return "javascript"
    js_markers = (
        b"function ", b"=>", b"const ", b"var ", b"let ", b"import ",
        b"export ", b"window.", b"document.", b"prototype.",
    )
    if any(marker in lower for marker in js_markers):
        return "javascript"
    return "binary"


def _safe_basename(url: str) -> str:
    try:
        name = Path(unquote(urlsplit(url).path)).name
    except ValueError:
        name = ""
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    if not name:
        name = "file.js"
    if len(name) > 80:
        suffix = Path(name).suffix[:16]
        stem = name[: max(1, 80 - len(suffix))]
        name = stem + suffix
    return name


def _stored_relpath(sha256: str, url: str) -> str:
    return "raw/files/%s-%s" % (sha256[:16], _safe_basename(url))


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _reuse_cache(entry: dict, files_dir: Path, max_file_size: int) -> Optional[dict]:
    raw_path = entry.get("path")
    if not raw_path:
        return None
    cached = Path(str(raw_path))
    if not cached.is_file():
        return None
    try:
        size = cached.stat().st_size
    except OSError:
        return None
    if size > max_file_size:
        return None
    digest = hashlib.sha256()
    head = b""
    try:
        with open(cached, "rb") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
                if len(head) < 8192:
                    head += chunk[: 8192 - len(head)]
    except OSError:
        return None
    sha256 = digest.hexdigest()
    if entry.get("sha256") and entry["sha256"] != sha256:
        return None
    fd, temp_path = tempfile.mkstemp(prefix=".tmp-", dir=str(files_dir))
    os.close(fd)
    try:
        shutil.copyfile(cached, temp_path)
    except OSError:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        return None
    return {
        "status": "ok",
        "final_url": entry.get("final_url", entry.get("url", "")),
        "http_status": entry.get("http_status", 200),
        "content_type": entry.get("content_type", ""),
        "sha256": sha256,
        "size": size,
        "temp_path": temp_path,
        "head": head,
        "cache_hit": True,
    }


def _download_to_temp(
    url: str,
    files_dir: Path,
    scope: Scope,
    *,
    max_file_size: int,
    timeout: float,
    max_redirects: int,
    user_agent: str,
) -> dict:
    opener = urllib.request.build_opener(_NoRedirect)
    current = url
    for _hop in range(max_redirects + 1):
        check = scope.check_url(current)
        if check.verdict != "in_scope":
            return {
                "status": "rejected",
                "reason": "redirect_scope_%s" % check.verdict,
                "final_url": current,
                "scope_reason": check.reason,
            }
        request = urllib.request.Request(
            current,
            headers={"User-Agent": user_agent, "Accept": "*/*"},
        )
        try:
            response = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            code = exc.code
            if code in REDIRECT_CODES:
                location = exc.headers.get("Location") if exc.headers else None
                try:
                    exc.close()
                except Exception:
                    pass
                if not location:
                    return {
                        "status": "failed",
                        "reason": "redirect_without_location",
                        "http_status": code,
                        "final_url": current,
                    }
                current = urljoin(current, location.strip())
                continue
            try:
                exc.close()
            except Exception:
                pass
            status = "rejected" if 400 <= code < 500 else "failed"
            return {
                "status": status,
                "reason": "http_%d" % code,
                "http_status": code,
                "final_url": current,
            }
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            return {
                "status": "failed",
                "reason": "%s: %s" % (type(exc).__name__, exc),
                "final_url": current,
            }
        except Exception as exc:
            return {
                "status": "failed",
                "reason": "%s: %s" % (type(exc).__name__, exc),
                "final_url": current,
            }

        with response:
            http_status = getattr(response, "status", 200)
            if http_status not in (200, 206):
                return {
                    "status": "rejected" if 400 <= http_status < 500 else "failed",
                    "reason": "http_%d" % http_status,
                    "http_status": http_status,
                    "final_url": current,
                }
            content_type = response.headers.get("Content-Type", "")
            declared = response.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > max_file_size:
                return {
                    "status": "skipped_limit",
                    "reason": "max_file_size_exceeded",
                    "http_status": http_status,
                    "content_type": content_type,
                    "size": int(declared),
                    "final_url": current,
                }
            fd, temp_path = tempfile.mkstemp(prefix=".tmp-", dir=str(files_dir))
            digest = hashlib.sha256()
            total = 0
            head = b""
            try:
                with os.fdopen(fd, "wb") as handle:
                    while True:
                        chunk = response.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_file_size:
                            handle.close()
                            try:
                                os.unlink(temp_path)
                            except OSError:
                                pass
                            return {
                                "status": "skipped_limit",
                                "reason": "max_file_size_exceeded",
                                "http_status": http_status,
                                "content_type": content_type,
                                "size": total,
                                "final_url": current,
                            }
                        digest.update(chunk)
                        if len(head) < 8192:
                            head += chunk[: 8192 - len(head)]
                        handle.write(chunk)
            except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
                return {
                    "status": "failed",
                    "reason": "read_error: %s" % exc,
                    "http_status": http_status,
                    "final_url": current,
                }
            return {
                "status": "ok",
                "final_url": current,
                "http_status": http_status,
                "content_type": content_type,
                "sha256": digest.hexdigest(),
                "size": total,
                "temp_path": temp_path,
                "head": head,
                "cache_hit": False,
            }

    return {
        "status": "failed",
        "reason": "too_many_redirects",
        "final_url": current,
    }


def _load_cache_index(path: Optional[str]) -> Dict[str, dict]:
    if not path:
        return {}
    entries: Dict[str, dict] = {}
    for record in _read_jsonl(Path(path)):
        url = record.get("url")
        if isinstance(url, str) and record.get("path"):
            entries[url] = record
    return entries


def _write_cache_index(path: Optional[str], entries: Dict[str, dict]) -> None:
    if not path:
        return
    records = [entries[key] for key in sorted(entries)]
    _atomic_write_text(Path(path), _jsonl_text(records))


def _state_to_mapping(entry: dict) -> dict:
    return {
        "url": entry.get("url"),
        "final_url": entry.get("final_url"),
        "status": entry.get("status"),
        "reason": entry.get("reason"),
        "http_status": entry.get("http_status"),
        "content_type": entry.get("content_type"),
        "classification": entry.get("classification"),
        "size": entry.get("size"),
        "sha256": entry.get("sha256"),
        "file": entry.get("file"),
        "duplicate": entry.get("status") == "duplicate",
        "cache_hit": bool(entry.get("cache_hit")),
        "sources": entry.get("sources", []),
        "historical_only": bool(entry.get("historical_only")),
    }


def fetch_js(
    scope_path: str,
    input_path: str,
    out_dir: str,
    *,
    cache_index: Optional[str] = None,
    enum_jsonl: Optional[str] = None,
    workers: int = 4,
    per_host: int = 2,
    max_file_size: int = DEFAULT_MAX_FILE_SIZE,
    max_total_size: int = DEFAULT_MAX_TOTAL_SIZE,
    max_files: int = DEFAULT_MAX_FILES,
    timeout: float = 30.0,
    max_redirects: int = 5,
    retry_failed: bool = False,
    user_agent: str = DEFAULT_USER_AGENT,
) -> dict:
    """Download in-scope JS URLs with bounded concurrency, limits, and resume."""

    if workers < 1:
        raise InputError("workers must be >= 1")
    if per_host < 1:
        raise InputError("per_host must be >= 1")
    if max_file_size < 1 or max_total_size < 1 or max_files < 1:
        raise InputError("size and file limits must be >= 1")

    scope = load_scope(scope_path)
    root = Path(out_dir)
    _ensure_stage_dirs(root)
    files_dir = root / "raw" / "files"
    files_dir.mkdir(parents=True, exist_ok=True)

    urls, out_lines, ambiguous_lines = _normalize_scope_urls(
        read_lines(input_path), scope
    )
    if not urls:
        # Still write explicit rejected files and summary.
        pass

    meta: Dict[str, dict] = {}
    if enum_jsonl:
        for record in _read_jsonl(Path(enum_jsonl)):
            url = record.get("url")
            if isinstance(url, str):
                meta[url] = record

    state_path = root / "raw" / "fetch-state.jsonl"
    existing_state: Dict[str, dict] = {}
    for record in _read_jsonl(state_path):
        url = record.get("url")
        if isinstance(url, str):
            existing_state[url] = record

    cache_entries = _load_cache_index(cache_index)
    cache_lock = threading.Lock()

    reused: Dict[str, dict] = {}
    pending: List[str] = []
    for url in urls:
        prior = existing_state.get(url)
        if not prior:
            pending.append(url)
            continue
        status = prior.get("status")
        if status in ("downloaded", "duplicate"):
            rel = prior.get("file")
            if rel and (root / str(rel)).is_file():
                reused[url] = prior
            else:
                pending.append(url)
        elif status == "skipped_limit":
            pending.append(url)
        elif status == "failed" and retry_failed:
            pending.append(url)
        else:
            reused[url] = prior

    sha_to_rel: Dict[str, str] = {}
    stored_files = 0
    total_bytes = 0
    for url, entry in reused.items():
        if entry.get("status") in ("downloaded", "duplicate") and entry.get("sha256") and entry.get("file"):
            sha_to_rel.setdefault(entry["sha256"], entry["file"])
            if entry.get("status") == "downloaded":
                stored_files += 1
                total_bytes += int(entry.get("size") or 0)

    commit_lock = threading.Lock()
    host_sems: Dict[str, threading.Semaphore] = {}
    host_lock = threading.Lock()

    def host_semaphore(url: str) -> threading.Semaphore:
        name = _host(url) or ""
        with host_lock:
            sem = host_sems.get(name)
            if sem is None:
                sem = threading.Semaphore(per_host)
                host_sems[name] = sem
            return sem

    def finalize(url: str, result: dict) -> dict:
        nonlocal stored_files, total_bytes
        now = utcnow()
        info = meta.get(url, {})
        base = {
            "url": url,
            "final_url": result.get("final_url", url),
            "status": result.get("status", "failed"),
            "reason": result.get("reason"),
            "http_status": result.get("http_status"),
            "content_type": result.get("content_type"),
            "classification": result.get("classification"),
            "size": result.get("size"),
            "sha256": result.get("sha256"),
            "file": None,
            "cache_hit": bool(result.get("cache_hit")),
            "sources": info.get("sources", []),
            "historical_only": bool(info.get("historical_only", False)),
            "fetched_at": now,
            "error": None,
        }
        if result.get("status") != "ok":
            if result.get("status") == "failed":
                base["error"] = result.get("reason")
            return base

        classification = classify_content(
            result.get("final_url", url),
            result.get("content_type", ""),
            result.get("head", b""),
        )
        base["classification"] = classification
        if classification not in ("javascript", "sourcemap"):
            temp_path = result.get("temp_path")
            if temp_path:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
            base["status"] = "rejected"
            base["reason"] = "not_javascript:%s" % classification
            return base

        temp_path = Path(str(result.get("temp_path")))
        sha256 = str(result.get("sha256"))
        size = int(result.get("size") or 0)
        with commit_lock:
            if sha256 in sha_to_rel:
                try:
                    temp_path.unlink()
                except OSError:
                    pass
                base["status"] = "duplicate"
                base["reason"] = "duplicate_content"
                base["file"] = sha_to_rel[sha256]
                return base
            if stored_files >= max_files:
                try:
                    temp_path.unlink()
                except OSError:
                    pass
                base["status"] = "skipped_limit"
                base["reason"] = "max_files_exceeded"
                return base
            if total_bytes + size > max_total_size:
                try:
                    temp_path.unlink()
                except OSError:
                    pass
                base["status"] = "skipped_limit"
                base["reason"] = "max_total_size_exceeded"
                return base

            rel = _stored_relpath(sha256, url)
            dest = root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                try:
                    existing_sha = _file_sha256(dest)
                except OSError:
                    existing_sha = ""
                if existing_sha == sha256:
                    try:
                        temp_path.unlink()
                    except OSError:
                        pass
                else:
                    rel = "raw/files/%s-%s" % (sha256, _safe_basename(url))
                    dest = root / rel
                    if dest.exists():
                        try:
                            dest.unlink()
                        except OSError:
                            pass
                    os.replace(temp_path, dest)
            else:
                os.replace(temp_path, dest)

            sha_to_rel[sha256] = rel
            stored_files += 1
            total_bytes += size
            base["status"] = "downloaded"
            base["file"] = rel
            return base

    def process(url: str) -> dict:
        with host_semaphore(url):
            with commit_lock:
                at_limit = stored_files >= max_files or total_bytes >= max_total_size
            if at_limit:
                return finalize(
                    url,
                    {
                        "status": "skipped_limit",
                        "reason": "max_files_exceeded"
                        if stored_files >= max_files
                        else "max_total_size_exceeded",
                        "final_url": url,
                    },
                )
            cache_entry = cache_entries.get(url)
            result = None
            if cache_entry:
                result = _reuse_cache(cache_entry, files_dir, max_file_size)
            if result is None:
                result = _download_to_temp(
                    url,
                    files_dir,
                    scope,
                    max_file_size=max_file_size,
                    timeout=timeout,
                    max_redirects=max_redirects,
                    user_agent=user_agent,
                )
            return finalize(url, result)

    new_entries: Dict[str, dict] = {}

    def persist_state() -> None:
        merged: Dict[str, dict] = {}
        merged.update(existing_state)
        merged.update(reused)
        merged.update(new_entries)
        records = sorted(merged.values(), key=lambda r: str(r.get("url", "")))
        _atomic_write_text(state_path, _jsonl_text(records))

    if pending:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(process, url): url for url in pending}
            for future in concurrent.futures.as_completed(futures):
                url = futures[future]
                try:
                    new_entries[url] = future.result()
                except Exception as exc:  # pragma: no cover - defensive
                    new_entries[url] = {
                        "url": url,
                        "final_url": url,
                        "status": "failed",
                        "reason": "%s: %s" % (type(exc).__name__, exc),
                        "error": str(exc),
                        "fetched_at": utcnow(),
                        "sources": meta.get(url, {}).get("sources", []),
                        "historical_only": bool(meta.get(url, {}).get("historical_only", False)),
                    }
                # Persist after every completion so an interrupted run can resume.
                persist_state()

    all_entries: Dict[str, dict] = {}
    all_entries.update(existing_state)
    all_entries.update(reused)
    all_entries.update(new_entries)
    # Keep only entries for the current input in the state/mapping view.
    current_entries = [all_entries[url] for url in urls if url in all_entries]

    state_records = sorted(all_entries.values(), key=lambda r: str(r.get("url", "")))
    _atomic_write_text(state_path, _jsonl_text(state_records))
    mapping_records = [_state_to_mapping(entry) for entry in current_entries]
    _atomic_write_text(
        root / "raw" / "url-file-map.jsonl", _jsonl_text(mapping_records)
    )

    reachability_lines = [
        "url\tstatus\tcontent_type\tlength\tfinal_url\tclassification\tfile\tsha256"
    ]
    for entry in current_entries:
        def clean(value) -> str:
            return str(value if value is not None else "").replace("\t", " ").replace("\n", " ")

        reachability_lines.append(
            "\t".join(
                clean(value)
                for value in (
                    entry.get("url"),
                    entry.get("status"),
                    entry.get("content_type"),
                    entry.get("size"),
                    entry.get("final_url"),
                    entry.get("classification"),
                    entry.get("file"),
                    entry.get("sha256"),
                )
            )
        )
    _atomic_write_text(
        root / "raw" / "reachability.tsv", "\n".join(reachability_lines) + "\n"
    )
    _write_list(
        root / "rejected" / "fetch-out-of-scope.txt", out_lines, comment_if_empty=False
    )
    _write_list(
        root / "rejected" / "fetch-ambiguous.txt", ambiguous_lines, comment_if_empty=False
    )

    counts: Dict[str, int] = {
        "input": len(urls),
        "scope_out_of_scope": len(out_lines),
        "scope_ambiguous": len(ambiguous_lines),
        "reused": len(reused),
        "processed": len(new_entries),
        "downloaded": 0,
        "duplicate": 0,
        "rejected": 0,
        "skipped_limit": 0,
        "failed": 0,
        "cache_hits": 0,
    }
    for entry in current_entries:
        status = str(entry.get("status") or "failed")
        if status in counts:
            counts[status] += 1
        if entry.get("cache_hit"):
            counts["cache_hits"] += 1

    if cache_index:
        for entry in current_entries:
            if entry.get("status") in ("downloaded", "duplicate") and entry.get("file"):
                path_abs = (root / str(entry["file"])).resolve()
                if path_abs.is_file():
                    with cache_lock:
                        cache_entries[str(entry["url"])] = {
                            "url": entry["url"],
                            "final_url": entry.get("final_url"),
                            "path": str(path_abs),
                            "sha256": entry.get("sha256"),
                            "size": entry.get("size"),
                            "content_type": entry.get("content_type"),
                            "classification": entry.get("classification"),
                            "http_status": entry.get("http_status"),
                            "fetched_at": entry.get("fetched_at"),
                        }
        _write_cache_index(cache_index, cache_entries)

    summary = {
        "ok": True,
        "command": "js fetch",
        "scope": str(scope_path),
        "scope_sha256": scope.sha256,
        "input": str(input_path),
        "out_dir": str(root),
        "resumed": bool(existing_state),
        "limits": {
            "workers": workers,
            "per_host": per_host,
            "max_file_size": max_file_size,
            "max_total_size": max_total_size,
            "max_files": max_files,
            "timeout": timeout,
            "max_redirects": max_redirects,
        },
        "counts": counts,
        "stored_files": stored_files,
        "stored_bytes": total_bytes,
        "cache_index": str(cache_index) if cache_index else None,
        "cache_index_entries": len(cache_entries),
        "paths": {
            "files_dir": str(files_dir),
            "mapping": str(root / "raw" / "url-file-map.jsonl"),
            "state": str(state_path),
            "reachability": str(root / "raw" / "reachability.tsv"),
        },
    }
    atomic_write_json(root / "raw" / "fetch-summary.json", summary)
    return summary


# ---------------------------------------------------------------------------
# Static extraction from local downloaded files (never executes JavaScript)
# ---------------------------------------------------------------------------

STRING_RE = re.compile(
    r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`'
)
ABS_URL_RE = re.compile(r"(?:https?|wss?)://[^\s\"'<>\\`]+", re.IGNORECASE)
SOURCE_MAP_RE = re.compile(r"sourceMappingURL\s*=\s*([^\s*]+)")
PARAM_RE = re.compile(r"[?&]([A-Za-z_][A-Za-z0-9_\-\[\].]{0,60})=")
TEMPLATE_EXPR_RE = re.compile(r"\$\{[^}]{0,120}\}")
PRIVATE_BLOCK_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----"
    r"[\s\S]{0,8000}?-----END (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----"
)
PLACEHOLDER_RE = re.compile(
    r"(?i)(example|placeholder|changeme|change_me|your[_-]|xxxx|\*\*\*\*|"
    r"process\.env|window\.|document\.|undefined|\bnull\b|\btrue\b|\bfalse\b|"
    r"\$\{|\{\{|%s|%d|^<|>$)"
)
NOISE_PATH_RE = re.compile(r"[\^$*+|()\[\]\\]")
PRIORITY_RANK = {"high": 0, "medium": 1, "low": 2}

SECRET_PATTERNS: List[Tuple[str, re.Pattern, bool]] = [
    (
        "aws_access_key_id",
        re.compile(r"\b(?P<value>(?:AKIA|ASIA|AIDA|AROA)[A-Z0-9]{16})\b"),
        False,
    ),
    (
        "google_api_key",
        re.compile(r"\b(?P<value>AIza[0-9A-Za-z_\-]{35})\b"),
        False,
    ),
    (
        "stripe_live_secret",
        re.compile(r"\b(?P<value>sk_live_[0-9A-Za-z]{16,})\b"),
        False,
    ),
    (
        "stripe_test_secret",
        re.compile(r"\b(?P<value>sk_test_[0-9A-Za-z]{16,})\b"),
        False,
    ),
    (
        "github_token",
        re.compile(r"\b(?P<value>(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}))\b"),
        False,
    ),
    (
        "slack_token",
        re.compile(r"\b(?P<value>xox[baprs]-[0-9A-Za-z-]{10,})\b"),
        False,
    ),
    (
        "slack_webhook",
        re.compile(r"(?P<value>https://hooks\.slack\.com/services/[A-Za-z0-9/_-]+)"),
        False,
    ),
    (
        "jwt",
        re.compile(
            r"\b(?P<value>eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b"
        ),
        False,
    ),
    (
        "private_key_header",
        re.compile(
            r"(?P<value>-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY(?: BLOCK)?-----)"
        ),
        False,
    ),
    (
        "generic_secret_assignment",
        re.compile(
            r"(?i)\b(?P<key>api[_-]?key|apikey|client[_-]?secret|secret[_-]?key|"
            r"access[_-]?token|auth[_-]?token|password|passwd|pwd|token)\b"
            r"\s*[:=]\s*(?P<q>['\"])(?P<value>[^'\"\s]{8,200})(?P=q)"
        ),
        True,
    ),
]


def _unescape_js_string(raw: str) -> str:
    if len(raw) < 2:
        return raw
    value = raw[1:-1]
    value = value.replace("\\/", "/").replace("\\'", "'").replace('\\"', '"')
    return TEMPLATE_EXPR_RE.sub("{param}", value)


def _is_noise_path(path: str) -> bool:
    if not path or len(path) < 2 or len(path) > 500:
        return True
    if not path.startswith("/") or path.startswith("//"):
        return True
    if any(char.isspace() for char in path) or "\\" in path:
        return True
    if path.startswith("/^") or NOISE_PATH_RE.search(path):
        return True
    extension = os.path.splitext(path.split("?", 1)[0])[1].lower()
    if extension in ASSET_EXTENSIONS:
        return True
    return False


def _context_snippet(text: str, starts: Sequence[int], pos: int, span: int = 0) -> str:
    index = bisect.bisect_right(starts, pos) - 1
    if index < 0:
        index = 0
    start = starts[index]
    end = text.find("\n", start)
    if end == -1:
        end = len(text)
    line = text[start:end].strip()
    if len(line) <= 320:
        return line
    offset = max(0, pos - start - 100)
    snippet = line[offset : offset + 240 + span]
    prefix = "..." if offset > 0 else ""
    suffix = "..." if offset + 240 + span < len(line) else ""
    return prefix + snippet + suffix


def _relative_to_root(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return path.as_posix()


def _priority_sort_key(record: dict) -> Tuple[int, str, str, str, int]:
    priority = str(record.get("priority") or "low")
    return (
        PRIORITY_RANK.get(priority, 3),
        str(record.get("value") or ""),
        str(record.get("pattern") or ""),
        str(record.get("file") or record.get("url") or ""),
        int(record.get("line") or 0),
    )


def render_secret_leads_md(secrets: Sequence[dict], heading: str = "Secret Leads") -> str:
    """Render full secret values to a local-only Markdown artifact."""

    lines = [
        "# %s" % heading,
        "",
        "> LOCAL ONLY. Full secret values are preserved for authorized analysis.",
        "> Never commit, push, or paste into public channels. Validation is allowed",
        "> only when the program permits it and the operator explicitly authorizes a",
        "> specific safe check. Every entry is a lead, not a confirmed finding.",
        "",
    ]
    if not secrets:
        lines.append("No secret leads observed.")
        return "\n".join(lines) + "\n"

    def cell(value) -> str:
        return str(value if value is not None else "").replace("|", "\\|").replace("\n", "<br>")

    lines.append("| Priority | Pattern | Secret value (full) | Source | Location | Context |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for record in sorted(secrets, key=_priority_sort_key):
        source = (
            record.get("source")
            or record.get("source_url")
            or record.get("url")
            or ""
        )
        if record.get("location"):
            location = record.get("location")
        elif record.get("file"):
            location = "%s:%s" % (record.get("file"), record.get("line") or "?")
        else:
            location = record.get("url") or ""
        lines.append(
            "| %s | %s | %s | %s | %s | %s |"
            % (
                cell(record.get("priority") or "low"),
                cell(record.get("pattern") or record.get("tool") or ""),
                cell(record.get("value") or ""),
                cell(source),
                cell(location),
                cell(record.get("context") or ""),
            )
        )
    return "\n".join(lines) + "\n"


def _collect_file_secrets(
    text: str,
    starts: Sequence[int],
    source_url: Optional[str],
    file_rel: str,
) -> List[dict]:
    records: List[dict] = []
    seen: Set[Tuple[str, str, int]] = set()
    for line_no, line in enumerate(text.splitlines(), 1):
        line_pos = starts[line_no - 1] if line_no - 1 < len(starts) else 0
        for name, regex, generic in SECRET_PATTERNS:
            for match in regex.finditer(line):
                value = match.group("value").strip()
                if len(value) < 4:
                    continue
                if generic:
                    if PLACEHOLDER_RE.search(value):
                        continue
                    if value.lower().startswith(("http://", "https://", "/", "data:")):
                        continue
                    key = (match.groupdict().get("key") or "").lower()
                    if value.lower() == key:
                        continue
                pos = line_pos + match.start()
                context = _context_snippet(text, starts, pos, len(match.group(0)))
                key = (name, value, line_no)
                if key in seen:
                    continue
                seen.add(key)
                records.append(
                    {
                        "pattern": name,
                        "priority": infer_priority(name, value),
                        "value": value,
                        "file": file_rel,
                        "line": line_no,
                        "context": context,
                        "source_url": source_url or "",
                        "tool": "extract",
                    }
                )
    for match in PRIVATE_BLOCK_RE.finditer(text):
        value = match.group(0).strip()
        line_no, _ = _line_at(text, starts, match.start())
        key = ("private_key_block", value, line_no)
        if key in seen:
            continue
        seen.add(key)
        records.append(
            {
                "pattern": "private_key_block",
                "priority": "high",
                "value": value,
                "file": file_rel,
                "line": line_no,
                "context": "[private key block]",
                "source_url": source_url or "",
                "tool": "extract",
            }
        )
    blocks = [r["value"] for r in records if r["pattern"] == "private_key_block"]
    if blocks:
        records = [
            r
            for r in records
            if not (
                r["pattern"] == "private_key_header"
                and any(r["value"] in block for block in blocks)
            )
        ]
    return records


def extract_js(
    scope_path: str,
    files_dir: str,
    out_dir: str,
    *,
    map_path: Optional[str] = None,
) -> dict:
    """Extract endpoints, parameters, hosts, sourcemaps and full secrets locally."""

    scope = load_scope(scope_path)
    root = Path(out_dir)
    _ensure_stage_dirs(root)
    fdir = Path(files_dir)
    if not fdir.is_dir():
        raise InputError("files directory not found: %s" % fdir)

    resolved_map = map_path
    if resolved_map is None:
        default_map = root / "raw" / "url-file-map.jsonl"
        if default_map.is_file():
            resolved_map = str(default_map)
    map_entries = _read_jsonl(Path(resolved_map)) if resolved_map else []
    file_meta: Dict[Path, dict] = {}
    for entry in map_entries:
        rel = entry.get("file")
        if not rel:
            continue
        candidate = (root / str(rel)).resolve()
        file_meta[candidate] = entry
        file_meta[(fdir / Path(str(rel)).name).resolve()] = entry

    files = sorted(
        path
        for path in fdir.rglob("*")
        if path.is_file() and not path.name.startswith(".tmp-")
    )

    endpoint_records: List[dict] = []
    endpoint_seen: Set[Tuple[str, str, int]] = set()
    parameters: Set[str] = set()
    hosts: Set[str] = set()
    sourcemaps: Set[str] = set()
    rejected_endpoints: Set[str] = set()
    rejected_sourcemaps: Set[str] = set()
    secrets: List[dict] = []
    secret_seen: Set[Tuple[str, str, str, int]] = set()
    errors: List[dict] = []
    scanned = 0

    def add_endpoint(
        value: str,
        kind: str,
        category: str,
        source_url: Optional[str],
        file_rel: str,
        line_no: int,
        context: str,
    ) -> None:
        key = (value, file_rel, line_no)
        if key in endpoint_seen:
            return
        endpoint_seen.add(key)
        endpoint_records.append(
            {
                "value": value,
                "kind": kind,
                "category": category,
                "source_url": source_url or "",
                "file": file_rel,
                "line": line_no,
                "context": context,
            }
        )

    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            errors.append({"file": str(path), "error": str(exc)})
            continue
        scanned += 1
        entry = file_meta.get(path.resolve(), {})
        source_url = entry.get("url") if isinstance(entry.get("url"), str) else None
        file_rel = _relative_to_root(path, root)
        starts = _line_starts(text)
        source_host = _host(source_url) if source_url else None
        if source_host:
            hosts.add(source_host)

        def consider_absolute(
            raw_url: str, line_no: int, context: str
        ) -> None:
            trimmed = raw_url.rstrip(".,;:!?)]}'\"")
            canonical = canonical_url(trimmed)
            if canonical is None:
                return
            parsed = urlsplit(canonical)
            path_value = parsed.path or "/"
            extension = os.path.splitext(path_value)[1].lower()
            check = scope.check_url(canonical)
            if extension == ".map":
                if check.verdict == "in_scope":
                    sourcemaps.add(canonical)
                else:
                    rejected_sourcemaps.add(
                        "%s\t%s: %s\t%s:%s"
                        % (canonical, check.verdict, check.reason, file_rel, line_no)
                    )
                return
            if _is_noise_path(path_value):
                return
            if check.verdict != "in_scope":
                rejected_endpoints.add(
                    "%s\t%s: %s\t%s:%s\t%s"
                    % (canonical, check.verdict, check.reason, file_rel, line_no, context)
                )
                return
            host = parsed.hostname
            if host:
                hosts.add(host)
            for name in url_parameters(canonical):
                parameters.add(name)
            if source_host and host == source_host:
                add_endpoint(
                    path_value, "path", "same_host", source_url, file_rel, line_no, context
                )
            else:
                add_endpoint(
                    canonical,
                    "url",
                    "other_in_scope_host" if source_host else "in_scope_host",
                    source_url,
                    file_rel,
                    line_no,
                    context,
                )

        def consider_path(raw_path: str, line_no: int, context: str) -> None:
            path_part, _, query = raw_path.partition("?")
            path_part = path_part.split("#", 1)[0]
            if _is_noise_path(path_part):
                return
            for name, _value in parse_qsl(query, keep_blank_values=True):
                if name:
                    parameters.add(name)
            if source_url:
                full = urljoin(source_url, path_part)
                check = scope.check_url(full)
                if check.verdict != "in_scope":
                    rejected_endpoints.add(
                        "%s\t%s: %s\t%s:%s\t%s"
                        % (
                            path_part,
                            check.verdict,
                            check.reason,
                            file_rel,
                            line_no,
                            context,
                        )
                    )
                    return
                add_endpoint(
                    path_part, "path", "same_host", source_url, file_rel, line_no, context
                )
            else:
                add_endpoint(
                    path_part, "path", "unknown", None, file_rel, line_no, context
                )

        for match in SOURCE_MAP_RE.finditer(text):
            reference = match.group(1).strip().strip("'\"").rstrip("*/")
            if not reference or reference.lower().startswith("data:"):
                continue
            resolved = urljoin(source_url, reference) if source_url else reference
            if resolved.startswith(("http://", "https://")):
                canonical = canonical_url(resolved)
                if canonical is None:
                    continue
                check = scope.check_url(canonical)
                line_no, _ = _line_at(text, starts, match.start())
                if check.verdict == "in_scope":
                    sourcemaps.add(canonical)
                else:
                    rejected_sourcemaps.add(
                        "%s\t%s: %s\t%s:%s"
                        % (canonical, check.verdict, check.reason, file_rel, line_no)
                    )
            else:
                sourcemaps.add(resolved)

        if source_url and os.path.splitext(urlsplit(source_url).path)[1].lower() == ".map":
            check = scope.check_url(source_url)
            if check.verdict == "in_scope":
                sourcemaps.add(source_url)

        for match in STRING_RE.finditer(text):
            value = _unescape_js_string(match.group(0))
            if not value:
                continue
            line_no, _ = _line_at(text, starts, match.start())
            context = _context_snippet(text, starts, match.start(), len(match.group(0)))
            for url_match in ABS_URL_RE.finditer(value):
                consider_absolute(url_match.group(0), line_no, context)
            if value.startswith("//") and len(value) > 2 and not value.startswith(("//#", "//*")):
                if not any(char.isspace() for char in value):
                    scheme = urlsplit(source_url).scheme if source_url else "https"
                    consider_absolute("%s:%s" % (scheme, value), line_no, context)
            if value.startswith("/") and not value.startswith("//") and not value.startswith("/*"):
                consider_path(value, line_no, context)

        for match in PARAM_RE.finditer(text):
            parameters.add(match.group(1))

        file_secrets = _collect_file_secrets(text, starts, source_url, file_rel)
        for record in file_secrets:
            key = (
                str(record["pattern"]),
                str(record["value"]),
                str(record["file"]),
                int(record["line"]),
            )
            if key in secret_seen:
                continue
            secret_seen.add(key)
            secrets.append(record)

    endpoint_records.sort(key=lambda r: (r["value"], r["file"], int(r["line"])))
    secrets.sort(key=_priority_sort_key)
    endpoint_values = sorted({record["value"] for record in endpoint_records})

    extract_dir = root / "processed" / "extract"
    _write_jsonl(extract_dir / "endpoints.jsonl", endpoint_records)
    _write_list(extract_dir / "endpoints.txt", endpoint_values)
    _write_list(extract_dir / "parameters.txt", sorted(parameters))
    _write_list(extract_dir / "hosts.txt", sorted(hosts))
    _write_list(extract_dir / "sourcemaps.txt", sorted(sourcemaps))
    _write_jsonl(extract_dir / "secrets.jsonl", secrets)
    write_text(extract_dir / "secret-leads.md", render_secret_leads_md(secrets))
    _write_list(
        root / "rejected" / "out-of-scope-endpoints.txt",
        sorted(rejected_endpoints),
        comment_if_empty=False,
    )
    _write_list(
        root / "rejected" / "out-of-scope-sourcemaps.txt",
        sorted(rejected_sourcemaps),
        comment_if_empty=False,
    )

    summary = {
        "ok": True,
        "command": "js extract",
        "scope": str(scope_path),
        "scope_sha256": scope.sha256,
        "files_dir": str(fdir),
        "out_dir": str(root),
        "counts": {
            "files_scanned": scanned,
            "endpoint_records": len(endpoint_records),
            "endpoints": len(endpoint_values),
            "parameters": len(parameters),
            "hosts": len(hosts),
            "sourcemaps": len(sourcemaps),
            "secrets": len(secrets),
            "out_of_scope_endpoints": len(rejected_endpoints),
            "out_of_scope_sourcemaps": len(rejected_sourcemaps),
            "errors": len(errors),
        },
        "errors": errors,
        "paths": {
            "extract_dir": str(extract_dir),
            "endpoints_jsonl": str(extract_dir / "endpoints.jsonl"),
            "endpoints": str(extract_dir / "endpoints.txt"),
            "parameters": str(extract_dir / "parameters.txt"),
            "hosts": str(extract_dir / "hosts.txt"),
            "sourcemaps": str(extract_dir / "sourcemaps.txt"),
            "secrets": str(extract_dir / "secrets.jsonl"),
            "secret_leads": str(extract_dir / "secret-leads.md"),
        },
    }
    atomic_write_json(root / "raw" / "extract-summary.json", summary)
    return summary


# ---------------------------------------------------------------------------
# Tool output parsing into per-tool artifacts
# ---------------------------------------------------------------------------


def _resolve_file_uri(url: str, map_entries: Sequence[dict], out_dir: Path) -> str:
    if not str(url).startswith("file:"):
        return url
    try:
        parsed = urlsplit(url)
        raw_path = unquote(parsed.path)
    except ValueError:
        return url
    if os.name == "nt" and raw_path.startswith("/") and len(raw_path) > 2 and raw_path[2] == ":":
        raw_path = raw_path[1:]
    target = Path(raw_path)
    try:
        target_key = os.path.normcase(str(target.resolve()))
    except OSError:
        target_key = os.path.normcase(str(target))
    for entry in map_entries:
        rel = entry.get("file")
        if not rel:
            continue
        for candidate in (out_dir / str(rel), Path(str(rel))):
            try:
                key = os.path.normcase(str(candidate.resolve()))
            except OSError:
                continue
            if key == target_key:
                return str(entry.get("url") or url)
    return url


def parse_tool_cli(
    tool: str,
    input_path: str,
    out_dir: str,
    *,
    map_path: Optional[str] = None,
) -> dict:
    """Parse one tool's raw output and write per-tool JSONL artifacts."""

    source = Path(input_path)
    if not source.is_file():
        raise InputError("input file not found: %s" % source)
    try:
        text = source.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise InputError("cannot read input file %s: %s" % (source, exc)) from exc
    try:
        parsed = parse_tool_output(tool, text)
    except ValueError as exc:
        raise InputError(str(exc)) from exc

    root = Path(out_dir)
    _ensure_stage_dirs(root)
    map_entries = _read_jsonl(Path(map_path)) if map_path else []
    if tool == "secretfinder" and map_entries:
        for record in parsed["secrets"]:
            record["url"] = _resolve_file_uri(record.get("url", ""), map_entries, root)

    tools_dir = root / "processed" / "tools"
    _write_jsonl(tools_dir / ("%s-secrets.jsonl" % tool), parsed["secrets"])
    _write_jsonl(tools_dir / ("%s-endpoints.jsonl" % tool), parsed["endpoints"])
    summary = {
        "ok": True,
        "command": "js tools parse",
        "tool": tool,
        "input": str(source),
        "out_dir": str(root),
        "counts": {
            "secrets": len(parsed["secrets"]),
            "endpoints": len(parsed["endpoints"]),
        },
        "paths": {
            "secrets": str(tools_dir / ("%s-secrets.jsonl" % tool)),
            "endpoints": str(tools_dir / ("%s-endpoints.jsonl" % tool)),
        },
    }
    atomic_write_json(tools_dir / ("%s-summary.json" % tool), summary)
    return summary


# ---------------------------------------------------------------------------
# Correlation against URL enumeration, Wayback, Burp history, and tracks
# ---------------------------------------------------------------------------


def _read_plain_lines(path: Path) -> List[str]:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise InputError("cannot read %s: %s" % (path, exc)) from exc
    result: List[str] = []
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        result.append(text)
    return result


def _load_url_recon(paths: Sequence[Optional[str]]) -> Tuple[Set[str], Set[str], bool]:
    urls: Set[str] = set()
    paths_set: Set[str] = set()
    available = False
    for raw in paths:
        if not raw:
            continue
        path = Path(raw)
        if not path.is_file():
            raise InputError("URL recon file not found: %s" % path)
        available = True
        for line in _read_plain_lines(path):
            if line.startswith("/") and not line.startswith("//"):
                paths_set.add(line.split("?", 1)[0].split("#", 1)[0])
                continue
            canonical = canonical_url(line)
            if canonical is not None:
                urls.add(canonical)
                paths_set.add(urlsplit(canonical).path or "/")
    return urls, paths_set, available


def _load_enum_meta(path: Path) -> Dict[str, Set[str]]:
    current: Set[str] = set()
    historical: Set[str] = set()
    wayback: Set[str] = set()
    wayback_paths: Set[str] = set()
    for record in _read_jsonl(path):
        url = record.get("url")
        if not isinstance(url, str) or not url:
            continue
        sources = record.get("sources") or []
        if isinstance(sources, list) and "wayback" in sources:
            wayback.add(url)
            try:
                wayback_paths.add(urlsplit(url).path or "/")
            except ValueError:
                pass
        if isinstance(sources, list) and "url_enum" in sources:
            current.add(url)
        if record.get("historical_only"):
            historical.add(url)
    return {
        "current": current,
        "historical": historical,
        "wayback": wayback,
        "wayback_paths": wayback_paths,
    }


def _extract_burp_urls(path: Optional[str]) -> Optional[Set[str]]:
    if not path:
        return None
    source = Path(path)
    if not source.is_file():
        return None
    try:
        text = source.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    urls: Set[str] = set()

    def add_text(value: str) -> None:
        for match in re.finditer(r"https?://[^\s\"'<>\\]+", value, re.IGNORECASE):
            canonical = canonical_url(match.group(0).rstrip(".,;:!?)]}'\""))
            if canonical:
                urls.add(canonical)

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        add_text(text)
    else:
        def walk(node) -> None:
            if isinstance(node, str):
                add_text(node)
            elif isinstance(node, dict):
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(data)
    return urls


def _endpoint_token(line: str) -> str:
    text = line.strip()
    if not text or any(char.isspace() for char in text) is False:
        return text
    tokens = [
        token
        for token in text.split()
        if token.startswith(("/", "http://", "https://", "//"))
    ]
    return tokens[-1] if tokens else ""


def _normalize_corr_endpoint(
    value: str,
    source_url: Optional[str],
    scope: Scope,
) -> Tuple[Optional[dict], Optional[str], Set[str], Set[str]]:
    text = _endpoint_token(value)
    if not text:
        return None, None, set(), set()
    if text.startswith("//"):
        scheme = urlsplit(source_url).scheme if source_url else "https"
        text = "%s:%s" % (scheme, text)
    source_host = _host(source_url) if source_url else None
    params: Set[str] = set()
    hosts: Set[str] = set()

    if text.startswith(("http://", "https://")):
        canonical = canonical_url(text)
        if canonical is None:
            return None, "%s\tambiguous: invalid URL" % text, params, hosts
        check = scope.check_url(canonical)
        if check.verdict != "in_scope":
            return (
                None,
                "%s\t%s: %s" % (canonical, check.verdict, check.reason),
                params,
                hosts,
            )
        parsed = urlsplit(canonical)
        path_value = parsed.path or "/"
        if _is_noise_path(path_value):
            return None, None, params, hosts
        for name in url_parameters(canonical):
            params.add(name)
        host = parsed.hostname
        if host:
            hosts.add(host)
        if source_host and host == source_host:
            return (
                {"value": path_value, "kind": "path", "category": "same_host"},
                None,
                params,
                hosts,
            )
        return (
            {
                "value": canonical,
                "kind": "url",
                "category": "other_in_scope_host" if source_host else "in_scope_host",
            },
            None,
            params,
            hosts,
        )

    if text.startswith("/") and not text.startswith("//"):
        path_part, _, query = text.partition("?")
        path_part = path_part.split("#", 1)[0]
        if _is_noise_path(path_part):
            return None, None, params, hosts
        for name, _value in parse_qsl(query, keep_blank_values=True):
            if name:
                params.add(name)
        if source_url:
            full = urljoin(source_url, path_part)
            check = scope.check_url(full)
            if check.verdict != "in_scope":
                return (
                    None,
                    "%s\t%s: %s" % (path_part, check.verdict, check.reason),
                    params,
                    hosts,
                )
            return (
                {"value": path_part, "kind": "path", "category": "same_host"},
                None,
                params,
                hosts,
            )
        return (
            {"value": path_part, "kind": "path", "category": "unknown"},
            None,
            params,
            hosts,
        )
    return None, None, params, hosts


def correlate_js(
    scope_path: str,
    out_dir: str,
    *,
    url_list: Optional[str] = None,
    urls_all: Optional[str] = None,
    enum_jsonl: Optional[str] = None,
    agent_endpoints: Optional[str] = None,
    agent_notes: Optional[str] = None,
    burp_history: Optional[str] = None,
    feature_notes: Optional[str] = None,
) -> dict:
    """Correlate extraction, tool, agent, URL recon, Wayback and Burp data."""

    scope = load_scope(scope_path)
    root = Path(out_dir)
    _ensure_stage_dirs(root)
    extract_dir = root / "processed" / "extract"
    extract_endpoints = _read_jsonl(extract_dir / "endpoints.jsonl")
    extract_params = set(_read_plain_lines(extract_dir / "parameters.txt"))
    extract_hosts = set(_read_plain_lines(extract_dir / "hosts.txt"))
    extract_sourcemaps = set(_read_plain_lines(extract_dir / "sourcemaps.txt"))
    extract_secrets = _read_jsonl(extract_dir / "secrets.jsonl")

    tools_dir = root / "processed" / "tools"
    tool_endpoint_records: List[dict] = []
    for path in sorted(tools_dir.glob("*-endpoints.jsonl")):
        tool_endpoint_records.extend(_read_jsonl(path))
    tool_secret_records: List[dict] = []
    for path in sorted(tools_dir.glob("*-secrets.jsonl")):
        tool_secret_records.extend(_read_jsonl(path))

    agent_path = (
        Path(agent_endpoints) if agent_endpoints else root / "processed" / "endpoints-agent.txt"
    )
    if agent_endpoints and not agent_path.is_file():
        raise InputError("agent endpoints file not found: %s" % agent_path)
    agent_available = agent_path.is_file()
    agent_raw_lines = _read_plain_lines(agent_path) if agent_available else []

    agent_notes_path: Optional[Path] = None
    if agent_notes:
        agent_notes_path = Path(agent_notes)
        if not agent_notes_path.is_file():
            raise InputError("agent notes file not found: %s" % agent_notes_path)
    feature_notes_path: Optional[Path] = None
    if feature_notes:
        feature_notes_path = Path(feature_notes)
        if not feature_notes_path.is_file():
            raise InputError("feature notes file not found: %s" % feature_notes_path)

    url_recon_urls, url_recon_paths, url_recon_available = _load_url_recon(
        [url_list, urls_all]
    )
    enum_path = Path(enum_jsonl) if enum_jsonl else root / "processed" / "js-urls.jsonl"
    if enum_jsonl and not enum_path.is_file():
        raise InputError("enum JSONL not found: %s" % enum_path)
    if enum_path.is_file():
        enum_meta = _load_enum_meta(enum_path)
    else:
        enum_meta = {
            "current": set(),
            "historical": set(),
            "wayback": set(),
            "wayback_paths": set(),
        }

    burp_urls = _extract_burp_urls(burp_history)
    burp_status = "available" if burp_urls is not None else "not_available"
    burp_paths: Set[str] = set()
    for url in burp_urls or set():
        try:
            burp_paths.add(urlsplit(url).path or "/")
        except ValueError:
            pass

    endpoint_map: Dict[str, dict] = {}
    rejected: Set[str] = set()
    parameters: Set[str] = set(extract_params)
    hosts: Set[str] = set(extract_hosts)

    def register(
        value: str,
        kind: str,
        category: str,
        source_label: str,
        source_url: Optional[str],
        file_rel: Optional[str],
        line: Optional[int],
        context: Optional[str],
    ) -> None:
        record = endpoint_map.get(value)
        if record is None:
            record = {
                "value": value,
                "kind": kind,
                "category": category or "unknown",
                "sources": set(),
                "locations": [],
                "contexts": [],
                "source_urls": set(),
            }
            endpoint_map[value] = record
        record["sources"].add(source_label)
        if category and record["category"] == "unknown":
            record["category"] = category
        if source_url:
            record["source_urls"].add(source_url)
        if file_rel:
            location = "%s:%s" % (file_rel, line if line is not None else "?")
        else:
            location = source_url or ""
        if location and location not in record["locations"]:
            record["locations"].append(location)
        if context and context not in record["contexts"]:
            record["contexts"].append(context)

    for record in extract_endpoints:
        value = record.get("value")
        if not isinstance(value, str) or not value:
            continue
        kind = record.get("kind") or ("url" if value.startswith("http") else "path")
        register(
            value,
            kind,
            record.get("category") or "unknown",
            "extract",
            record.get("source_url") or None,
            record.get("file"),
            record.get("line"),
            record.get("context"),
        )
        if kind == "url":
            parameters.update(url_parameters(value))

    tool_endpoint_values: Set[str] = set()
    for record in tool_endpoint_records:
        tool = str(record.get("tool") or "tool")
        source_url = record.get("url") or None
        normalized, rejection, params, found_hosts = _normalize_corr_endpoint(
            str(record.get("value") or ""), source_url, scope
        )
        parameters.update(params)
        hosts.update(found_hosts)
        if rejection:
            rejected.add("%s\ttool:%s" % (rejection, tool))
            continue
        if normalized:
            register(
                normalized["value"],
                normalized["kind"],
                normalized["category"],
                "tool:%s" % tool,
                source_url,
                None,
                None,
                record.get("raw_line"),
            )
            tool_endpoint_values.add(normalized["value"])

    agent_values: Set[str] = set()
    for line in agent_raw_lines:
        normalized, rejection, params, found_hosts = _normalize_corr_endpoint(
            line, None, scope
        )
        parameters.update(params)
        hosts.update(found_hosts)
        if rejection:
            rejected.add("%s\tagent" % rejection)
            continue
        if normalized:
            register(
                normalized["value"],
                normalized["kind"],
                normalized["category"],
                "agent",
                None,
                None,
                None,
                "agent source review",
            )
            agent_values.add(normalized["value"])

    for record in endpoint_map.values():
        for source_url in record["source_urls"]:
            host = _host(source_url)
            if host:
                hosts.add(host)

    correlated: List[dict] = []
    for value in sorted(endpoint_map):
        record = endpoint_map[value]
        kind = record["kind"]
        path_key = value if kind == "path" else (urlsplit(value).path or "/")
        in_url_recon = bool(
            url_recon_available
            and (value in url_recon_urls or path_key in url_recon_paths)
        )
        in_burp = bool(
            burp_status == "available"
            and (value in (burp_urls or set()) or path_key in burp_paths)
        )
        in_wayback = bool(
            path_key in enum_meta["wayback_paths"]
            or (kind == "url" and value in enum_meta["wayback"])
        )
        source_historical = any(
            source_url in enum_meta["historical"] for source_url in record["source_urls"]
        )
        historical_only = bool(source_historical or (in_wayback and not in_url_recon))
        correlated.append(
            {
                "value": value,
                "kind": kind,
                "category": record["category"],
                "sources": sorted(record["sources"]),
                "locations": list(record["locations"]),
                "contexts": list(record["contexts"]),
                "source_urls": sorted(record["source_urls"]),
                "in_url_recon": in_url_recon,
                "not_in_url_recon": bool(url_recon_available and not in_url_recon),
                "in_burp": in_burp,
                "in_wayback": in_wayback,
                "historical_only": historical_only,
            }
        )

    secret_map: Dict[str, dict] = {}

    def add_secret(record: dict, default_source: str) -> None:
        value = str(record.get("value") or "").strip()
        if not value:
            return
        entry = secret_map.get(value)
        if entry is None:
            entry = {
                "value": value,
                "priority": "low",
                "patterns": set(),
                "sources": set(),
                "locations": [],
                "urls": set(),
                "contexts": [],
            }
            secret_map[value] = entry
        pattern = str(record.get("pattern") or record.get("tool") or default_source)
        entry["patterns"].add(pattern)
        tool_name = str(record.get("tool") or default_source)
        source = "extract" if tool_name == "extract" else "tool:%s" % tool_name
        entry["sources"].add(source)
        priority = str(record.get("priority") or infer_priority(pattern, value))
        if PRIORITY_RANK.get(priority, 3) < PRIORITY_RANK.get(entry["priority"], 3):
            entry["priority"] = priority
        if record.get("file"):
            location = "%s:%s" % (record.get("file"), record.get("line") or "?")
            if location not in entry["locations"]:
                entry["locations"].append(location)
        if record.get("url"):
            entry["urls"].add(str(record["url"]))
            if not record.get("file"):
                location = str(record["url"])
                if location not in entry["locations"]:
                    entry["locations"].append(location)
        context = record.get("context") or record.get("raw_line")
        if context and str(context) not in entry["contexts"]:
            entry["contexts"].append(str(context))

    for record in extract_secrets:
        add_secret(record, "extract")
    for record in tool_secret_records:
        add_secret(record, str(record.get("tool") or "tool"))

    secret_serializable: List[dict] = []
    for value in sorted(
        secret_map,
        key=lambda item: (PRIORITY_RANK.get(secret_map[item]["priority"], 3), item),
    ):
        entry = secret_map[value]
        secret_serializable.append(
            {
                "value": entry["value"],
                "priority": entry["priority"],
                "patterns": sorted(entry["patterns"]),
                "sources": sorted(entry["sources"]),
                "locations": list(entry["locations"]),
                "urls": sorted(entry["urls"]),
                "contexts": list(entry["contexts"]),
            }
        )

    md_records: List[dict] = []
    for entry in secret_serializable:
        locations = entry["locations"]
        location_text = "; ".join(locations[:4])
        if len(locations) > 4:
            location_text += " (+%d more)" % (len(locations) - 4)
        contexts = entry["contexts"]
        context_text = " | ".join(contexts[:2])
        if len(contexts) > 2:
            context_text += " (+%d more)" % (len(contexts) - 2)
        md_records.append(
            {
                "priority": entry["priority"],
                "pattern": ", ".join(entry["patterns"]),
                "value": entry["value"],
                "source": ", ".join(entry["sources"]),
                "location": location_text,
                "context": context_text,
            }
        )

    endpoint_values = [record["value"] for record in correlated]
    historical_records = [record for record in correlated if record["historical_only"]]
    unobserved_records = [record for record in correlated if record["not_in_url_recon"]]

    _write_list(root / "processed" / "endpoints.txt", endpoint_values)
    _write_list(root / "processed" / "parameters.txt", sorted(parameters))
    _write_list(root / "processed" / "hosts.txt", sorted(hosts))
    _write_list(root / "processed" / "sourcemaps.txt", sorted(extract_sourcemaps))
    write_text(
        root / "processed" / "secret-leads.md",
        render_secret_leads_md(md_records, heading="Secret Leads (full values, local only)"),
    )
    _write_list(root / "processed" / "endpoints-tools.txt", sorted(tool_endpoint_values))
    _write_jsonl(root / "processed" / "correlated-endpoints.jsonl", correlated)
    _write_jsonl(root / "processed" / "correlated-secrets.jsonl", secret_serializable)
    _write_list(
        root / "processed" / "historical-endpoints.txt",
        [record["value"] for record in historical_records],
    )
    _write_jsonl(root / "processed" / "historical-endpoints.jsonl", historical_records)
    _write_list(
        root / "processed" / "unobserved-endpoints.txt",
        [record["value"] for record in unobserved_records],
    )
    _write_jsonl(root / "processed" / "unobserved-endpoints.jsonl", unobserved_records)
    _write_list(
        root / "rejected" / "correlated-out-of-scope-endpoints.txt",
        sorted(rejected),
        comment_if_empty=False,
    )

    agent_only = sorted(agent_values - tool_endpoint_values)
    tool_only = sorted(tool_endpoint_values - agent_values)
    both_tracks = sorted(agent_values & tool_endpoint_values)

    # Feature notes grouped by host and first path segment.
    feature_groups: Dict[Tuple[str, str], dict] = {}
    for record in correlated:
        host = ""
        if record["kind"] == "url":
            host = _host(record["value"]) or ""
        if not host:
            for source_url in record["source_urls"]:
                host = _host(source_url) or ""
                if host:
                    break
        if not host:
            host = "unknown"
        path_value = (
            record["value"]
            if record["kind"] == "path"
            else (urlsplit(record["value"]).path or "/")
        )
        segment = next((part for part in path_value.split("/") if part), "root")
        key = (host, segment)
        group = feature_groups.setdefault(key, {"endpoints": [], "sources": set()})
        group["endpoints"].append(record["value"])
        group["sources"].update(record["sources"])

    feature_lines = [
        "# Feature Notes",
        "",
        "> Observed groups are inferred from endpoint paths. Auth requirements and",
        "> business purpose remain hypotheses unless verified by the operator.",
        "",
    ]
    if agent_notes_path:
        feature_lines.append("- Agent notes input: `%s`" % agent_notes_path)
    if feature_notes_path:
        feature_lines.append("- Supplied feature notes input: `%s`" % feature_notes_path)
    feature_lines.extend(
        [
            "",
            "| Host | Feature segment | Observed endpoints | Sources | Sample endpoints | Notes |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
    )
    for host, segment in sorted(feature_groups):
        group = feature_groups[(host, segment)]
        samples = ", ".join("`%s`" % value for value in group["endpoints"][:5])
        if len(group["endpoints"]) > 5:
            samples += " (+%d more)" % (len(group["endpoints"]) - 5)
        feature_lines.append(
            "| %s | `%s` | %d | %s | %s | Auth: unknown. Hypothesis: feature group inferred from path prefix. |"
            % (
                host,
                segment,
                len(group["endpoints"]),
                ", ".join(sorted(group["sources"])),
                samples,
            )
        )
    if not feature_groups:
        feature_lines.append("| — | — | 0 | — | — | No endpoint feature groups observed. |")
    if agent_notes_path:
        try:
            agent_text = agent_notes_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            agent_text = ""
        if agent_text:
            feature_lines.extend(["", "## Agent Notes", "", agent_text])
    if feature_notes_path:
        try:
            supplied_text = feature_notes_path.read_text(
                encoding="utf-8", errors="replace"
            ).strip()
        except OSError:
            supplied_text = ""
        if supplied_text:
            feature_lines.extend(["", "## Supplied Feature Notes", "", supplied_text])
    write_text(root / "processed" / "feature-notes.md", "\n".join(feature_lines) + "\n")

    def sample_lines(values: Sequence[str], limit: int = 100) -> List[str]:
        output = ["- `%s`" % value for value in values[:limit]]
        if len(values) > limit:
            output.append(
                "- ... showing %d of %d; full list in the referenced JSONL artifact"
                % (limit, len(values))
            )
        return output

    in_burp_records = [record for record in correlated if record["in_burp"]]
    not_in_burp_records = [
        record for record in correlated if not record["in_burp"]
    ]
    high_secrets = [e for e in secret_serializable if e["priority"] == "high"]
    medium_secrets = [e for e in secret_serializable if e["priority"] == "medium"]
    low_secrets = [e for e in secret_serializable if e["priority"] == "low"]

    prioritized = [
        "# Prioritized Findings",
        "",
        "> Every entry is a lead or hypothesis from JavaScript intelligence, not a",
        "> confirmed finding. Full secret values are local-only; never commit, push,",
        "> or paste them into public channels. Validation only when explicitly authorized.",
        "",
        "## 1. Secrets (full values, local only)",
        "",
    ]
    if secret_serializable:
        for entry in secret_serializable:
            locations = "; ".join(entry["locations"][:3])
            if len(entry["locations"]) > 3:
                locations += " (+%d more)" % (len(entry["locations"]) - 3)
            prioritized.append(
                "- **%s** `%s` — `%s` (sources: %s; locations: %s)"
                % (
                    entry["priority"].upper(),
                    ", ".join(entry["patterns"]),
                    entry["value"],
                    ", ".join(entry["sources"]),
                    locations,
                )
            )
    else:
        prioritized.append("No secret leads observed.")

    prioritized.extend(["", "## 2. Source Maps", ""])
    if extract_sourcemaps:
        prioritized.extend("- `%s`" % item for item in sorted(extract_sourcemaps))
        prioritized.append("")
        prioritized.append(
            "Hypothesis: exposed source maps may reveal unminified source and routes; confirm only if fetched."
        )
    else:
        prioritized.append("No source maps discovered.")

    prioritized.extend(
        ["", "## 3. Endpoints Not Observed in URL Enumeration", ""]
    )
    if not url_recon_available:
        prioritized.append(
            "URL enumeration data was not supplied; no absence claim is made."
        )
    elif unobserved_records:
        prioritized.append(
            "- Count: %d (full list: `processed/unobserved-endpoints.txt`)"
            % len(unobserved_records)
        )
        prioritized.extend(sample_lines([r["value"] for r in unobserved_records]))
    else:
        prioritized.append("All endpoints were observed in the supplied URL enumeration data.")

    prioritized.extend(["", "## 4. Historical / Legacy Endpoints", ""])
    if historical_records:
        prioritized.append(
            "- Count: %d (full list: `processed/historical-endpoints.txt`)"
            % len(historical_records)
        )
        prioritized.extend(sample_lines([r["value"] for r in historical_records]))
    else:
        prioritized.append("No historical-only endpoints observed.")

    prioritized.extend(["", "## 5. Agent vs Tool Track Differences", ""])
    if not agent_available:
        prioritized.append(
            "Agent endpoint file was not provided; the agent/tool comparison is incomplete."
        )
    prioritized.append("- Agent-only: %d" % len(agent_only))
    prioritized.extend(sample_lines(agent_only, limit=50))
    prioritized.append("- Tool-only: %d" % len(tool_only))
    prioritized.extend(sample_lines(tool_only, limit=50))
    prioritized.append("- Present in both tracks: %d" % len(both_tracks))

    prioritized.extend(["", "## 6. Burp History Correlation", ""])
    prioritized.append("- `burp_history: %s`" % burp_status)
    if burp_status == "not_available":
        prioritized.append(
            "No Burp history data was available. Absence from Burp is not claimed."
        )
    else:
        prioritized.append("- Burp URLs loaded: %d" % len(burp_urls or set()))
        prioritized.append("- Endpoints observed in Burp: %d" % len(in_burp_records))
        prioritized.append(
            "- Endpoints not observed in supplied Burp data: %d"
            % len(not_in_burp_records)
        )

    prioritized.extend(
        [
            "",
            "## 7. Feature Notes",
            "",
            "See `processed/feature-notes.md` for observed feature groups.",
        ]
    )
    write_text(
        root / "processed" / "prioritized-findings.md",
        "\n".join(prioritized) + "\n",
    )

    counts = {
        "endpoints": len(correlated),
        "endpoint_records": len(extract_endpoints)
        + len(tool_endpoint_records)
        + len(agent_raw_lines),
        "extract_endpoints": len({r.get("value") for r in extract_endpoints if r.get("value")}),
        "tool_endpoints": len(tool_endpoint_values),
        "agent_endpoints": len(agent_values),
        "agent_only": len(agent_only),
        "tool_only": len(tool_only),
        "agent_tool_both": len(both_tracks),
        "parameters": len(parameters),
        "hosts": len(hosts),
        "sourcemaps": len(extract_sourcemaps),
        "secrets": len(secret_serializable),
        "high_secrets": len(high_secrets),
        "medium_secrets": len(medium_secrets),
        "low_secrets": len(low_secrets),
        "in_url_recon": sum(1 for r in correlated if r["in_url_recon"]),
        "not_in_url_recon": len(unobserved_records),
        "in_burp": len(in_burp_records),
        "historical_only": len(historical_records),
        "in_wayback": sum(1 for r in correlated if r["in_wayback"]),
        "out_of_scope_rejected": len(rejected),
    }

    report = [
        "# JS Correlation Report",
        "",
        "- Scope: `%s`" % scope_path,
        "- Scope SHA-256: `%s`" % scope.sha256,
        "- `burp_history: %s`" % burp_status,
        "- URL enumeration correlation available: `%s`"
        % str(url_recon_available).lower(),
        "- Agent source-review track available: `%s`" % str(agent_available).lower(),
        "- Enumeration metadata loaded: `%s`" % str(enum_path.is_file()).lower(),
        "",
        "## Observed Counts",
        "",
    ]
    for key in (
        "endpoints",
        "endpoint_records",
        "extract_endpoints",
        "tool_endpoints",
        "agent_endpoints",
        "parameters",
        "hosts",
        "sourcemaps",
        "secrets",
        "high_secrets",
        "medium_secrets",
        "low_secrets",
        "in_url_recon",
        "not_in_url_recon",
        "in_burp",
        "in_wayback",
        "historical_only",
        "out_of_scope_rejected",
    ):
        report.append("- %s: %d" % (key, counts[key]))
    report.extend(
        [
            "",
            "## Track Differences",
            "",
            "- Agent-only endpoints: %d" % len(agent_only),
            "- Tool-only endpoints: %d" % len(tool_only),
            "- Present in both agent and tool tracks: %d" % len(both_tracks),
            "",
            "## Burp History",
            "",
            "- `burp_history: %s`" % burp_status,
        ]
    )
    if burp_status == "not_available":
        report.append(
            "- No Burp history data was available; absence from Burp is not claimed."
        )
    else:
        report.append("- Burp URLs loaded: %d" % len(burp_urls or set()))
        report.append("- Endpoints observed in Burp: %d" % len(in_burp_records))
    report.extend(
        [
            "",
            "## Handoff",
            "",
            "- Local feature notes: `processed/feature-notes.md`",
            "- Prioritized leads: `processed/prioritized-findings.md`",
            "- Separate outputs: `processed/endpoints-tools.txt` and the agent-owned `processed/endpoints-agent.txt`",
            "- App Mapper / Notion handoff: the JS agent may invoke `app-mapper` for a",
            "  deeper feature investigation and mirror concise notes to the appropriate",
            "  existing `notion-bb` parent page. Notion or App Mapper failure must not",
            "  block local analysis; raw HTTP, cookies, tokens and full secrets never go",
            "  to Notion.",
        ]
    )
    write_text(root / "processed" / "correlation.md", "\n".join(report) + "\n")

    summary = {
        "ok": True,
        "command": "js correlate",
        "scope": str(scope_path),
        "scope_sha256": scope.sha256,
        "out_dir": str(root),
        "burp_history": burp_status,
        "url_recon_available": url_recon_available,
        "agent_track_available": agent_available,
        "enum_meta_available": enum_path.is_file(),
        "counts": counts,
        "paths": {
            "endpoints": str(root / "processed" / "endpoints.txt"),
            "parameters": str(root / "processed" / "parameters.txt"),
            "hosts": str(root / "processed" / "hosts.txt"),
            "sourcemaps": str(root / "processed" / "sourcemaps.txt"),
            "secret_leads": str(root / "processed" / "secret-leads.md"),
            "endpoints_tools": str(root / "processed" / "endpoints-tools.txt"),
            "endpoints_agent": str(agent_path) if agent_available else None,
            "correlated_endpoints": str(root / "processed" / "correlated-endpoints.jsonl"),
            "correlated_secrets": str(root / "processed" / "correlated-secrets.jsonl"),
            "historical_endpoints": str(root / "processed" / "historical-endpoints.txt"),
            "unobserved_endpoints": str(root / "processed" / "unobserved-endpoints.txt"),
            "prioritized_findings": str(root / "processed" / "prioritized-findings.md"),
            "correlation_report": str(root / "processed" / "correlation.md"),
            "feature_notes": str(root / "processed" / "feature-notes.md"),
        },
    }
    atomic_write_json(root / "raw" / "correlate-summary.json", summary)
    return summary


# === JS_SECTION_BELOW ===
