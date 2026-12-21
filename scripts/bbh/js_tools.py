"""Parsers for the approved JavaScript analysis tools.

Only output parsing lives here. No network access, no local HTTP server and no
execution of downloaded JavaScript happens in this module.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, Optional

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
JSECRET_LINE = re.compile(r"^(?P<url>https?://\S+)\s+(?P<rest>.+?)\s*$")
MANTRA_LINE = re.compile(r"^\[\+\]\s+(?P<url>https?://\S+)\s+\[(?P<value>.*)\]\s*$")
JSLEAK_SECRET = re.compile(
    r"^\[\+\]\s+Found\s+\[(?P<name>[^\]]+)\]\s+\[(?P<value>.*)\]\s+"
    r"\[(?P<url>https?://[^\]]+)\]\s*$"
)
JSLEAK_LINK = re.compile(
    r"^\[\+\]\s+Found link:\s+\[(?P<link>.*?)\]\s+in\s+"
    r"\[(?P<url>https?://[^\]]+)\]\s*$"
)
SECRETFINDER_URL = re.compile(r"^\[\s*\+\s*\]\s*URL:\s*(?P<url>.+?)\s*$")
SECRETFINDER_SECRET = re.compile(r"^(?P<name>.+?)\s*->\s*(?P<value>.+?)\s*$")
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\-\[\]]*\s*[:=]\s*(?P<value>.+)$")

HIGH_PATTERNS = (
    "aws",
    "amazon",
    "google",
    "gcp",
    "private key",
    "private_key",
    "stripe_live",
    "stripe live",
    "stripe_standard",
    "github",
    "slack",
    "sendgrid",
    "twilio",
    "digitalocean",
    "heroku",
    "mailgun",
    "mailchimp",
    "square",
)
MEDIUM_PATTERNS = (
    "token",
    "secret",
    "password",
    "passwd",
    "jwt",
    "oauth",
    "bearer",
    "stripe_test",
    "stripe test",
    "api key",
    "api_key",
    "apikey",
    "access_key",
    "auth",
)
HIGH_VALUE = re.compile(
    r"(?:AKIA|ASIA|AIDA|AROA)[A-Z0-9]{16}|AIza[0-9A-Za-z_\-]{35}|"
    r"sk_live_[0-9A-Za-z]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[0-9A-Za-z-]{10,}|"
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY"
)


def strip_ansi(text: str) -> str:
    """Remove ANSI colour sequences emitted by the Go tools."""

    return ANSI_RE.sub("", text or "")


def clean_secret_value(raw: str) -> str:
    """Return the full secret value, unwrapping simple key/quote wrappers.

    The complete value is kept. Only presentation wrappers such as
    ``awsKey: "VALUE"`` are removed so the same secret can be grouped across
    tools.
    """

    text = (raw or "").strip()
    if not text:
        return ""
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'`":
        return text[1:-1].strip()
    match = ASSIGNMENT.match(text)
    if match:
        inner = match.group("value").strip().rstrip(",").strip()
        if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in "\"'`":
            inner = inner[1:-1].strip()
        else:
            inner = inner.strip("\"'`").strip()
        if len(inner) >= 4 and not inner.startswith(("{", "[", "function", "=>")):
            return inner
    return text.strip("\"'`").strip()


def infer_priority(pattern: str, value: Optional[str] = None) -> str:
    """Classify a secret lead as high, medium, or low priority."""

    if value and HIGH_VALUE.search(value):
        return "high"
    name = (pattern or "").lower()
    if any(token in name for token in HIGH_PATTERNS):
        return "high"
    if any(token in name for token in MEDIUM_PATTERNS):
        return "medium"
    return "low"


def _secret_record(
    tool: str,
    pattern: str,
    raw_value: str,
    url: str,
    raw_line: str,
) -> Optional[Dict[str, str]]:
    value = clean_secret_value(raw_value)
    if not value:
        return None
    return {
        "tool": tool,
        "pattern": (pattern or tool).strip(),
        "value": value,
        "raw_value": (raw_value or "").strip(),
        "url": url,
        "priority": infer_priority(pattern, value),
        "raw_line": raw_line.strip(),
    }


def parse_jsecret(text: str) -> List[Dict[str, str]]:
    """Parse ANSI jsecret output lines: ``<url> <pattern> : <match>``."""

    records: List[Dict[str, str]] = []
    for raw_line in strip_ansi(text).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("http") is False:
            continue
        match = JSECRET_LINE.match(line)
        if not match:
            continue
        rest = match.group("rest")
        if " : " not in rest:
            continue
        pattern, raw_value = rest.split(" : ", 1)
        record = _secret_record(
            "jsecret", pattern.strip(), raw_value.strip(), match.group("url"), line
        )
        if record:
            records.append(record)
    return records


def parse_mantra(text: str) -> List[Dict[str, str]]:
    """Parse ANSI mantra output lines: ``[+] <url> [<match>]``."""

    records: List[Dict[str, str]] = []
    for raw_line in strip_ansi(text).splitlines():
        line = raw_line.strip()
        match = MANTRA_LINE.match(line)
        if not match:
            continue
        record = _secret_record(
            "mantra", "mantra", match.group("value"), match.group("url"), line
        )
        if record:
            records.append(record)
    return records


def _endpoint_kind(value: str) -> Optional[str]:
    text = value.strip()
    if not text:
        return None
    lowered = text.lower()
    if lowered.startswith(("data:", "javascript:", "mailto:", "tel:")):
        return None
    if lowered.startswith(("http://", "https://")):
        return "url"
    if text.startswith("//"):
        return "url"
    if text.startswith("/"):
        return "path"
    return None


def parse_jsleak(text: str) -> Dict[str, List[Dict[str, str]]]:
    """Parse jsleak secret and link lines into separate lists."""

    secrets: List[Dict[str, str]] = []
    endpoints: List[Dict[str, str]] = []
    for raw_line in strip_ansi(text).splitlines():
        line = raw_line.strip()
        if not line:
            continue
        secret = JSLEAK_SECRET.match(line)
        if secret:
            record = _secret_record(
                "jsleak",
                secret.group("name"),
                secret.group("value"),
                secret.group("url"),
                line,
            )
            if record:
                secrets.append(record)
            continue
        link = JSLEAK_LINK.match(line)
        if link:
            value = link.group("link").strip()
            kind = _endpoint_kind(value)
            if kind:
                endpoints.append(
                    {
                        "tool": "jsleak",
                        "value": value,
                        "kind": kind,
                        "url": link.group("url"),
                        "raw_line": line,
                    }
                )
    return {"secrets": secrets, "endpoints": endpoints}


def parse_secretfinder(text: str) -> List[Dict[str, str]]:
    """Parse SecretFinder ``-o cli`` output.

    Format: ``[ + ] URL: <url-or-file-uri>`` followed by
    ``name<TAB>-><TAB>value`` lines.
    """

    records: List[Dict[str, str]] = []
    current_url = ""
    for raw_line in strip_ansi(text).splitlines():
        line = raw_line.strip()
        if not line:
            continue
        url_match = SECRETFINDER_URL.match(line)
        if url_match:
            current_url = url_match.group("url").strip()
            continue
        if not current_url:
            continue
        secret = SECRETFINDER_SECRET.match(line)
        if not secret:
            continue
        record = _secret_record(
            "secretfinder",
            secret.group("name"),
            secret.group("value"),
            current_url,
            line,
        )
        if record:
            records.append(record)
    return records


def parse_tool_output(tool: str, text: str) -> Dict[str, List[Dict[str, str]]]:
    """Parse one approved tool's raw output.

    Returns ``{"secrets": [...], "endpoints": [...]}``. Unknown tools raise
    ``ValueError`` so a typo cannot silently produce an empty result.
    """

    name = (tool or "").strip().lower()
    if name == "jsecret":
        return {"secrets": parse_jsecret(text), "endpoints": []}
    if name == "mantra":
        return {"secrets": parse_mantra(text), "endpoints": []}
    if name == "jsleak":
        return parse_jsleak(text)
    if name == "secretfinder":
        return {"secrets": parse_secretfinder(text), "endpoints": []}
    raise ValueError("unsupported tool: %r" % tool)


def summarize_records(records: Iterable[Dict[str, str]]) -> Dict[str, int]:
    """Small count helper used by CLI summaries."""

    counts: Dict[str, int] = {}
    for record in records:
        key = record.get("tool") or record.get("pattern") or "unknown"
        counts[key] = counts.get(key, 0) + 1
    return counts
