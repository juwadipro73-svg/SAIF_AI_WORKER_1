"""Shared, deterministic error capture and redaction helpers for worker jobs."""
import os
import re

LOG_PATH = "/tmp/saif_job_run.log"
MAX_ERROR_LINES = 80
MAX_ERROR_CHARS = 5000
MAX_SUMMARY_CHARS = 240
_REGISTERED_SECRETS = set()


def register_secret(value):
    if value and len(str(value)) >= 4:
        _REGISTERED_SECRETS.add(str(value))


# Lines worth surfacing to the AI repair loop, ordered by usefulness rather than
# tool-specific formatting. Generic exceptions are included as a useful fallback.
ACTIONABLE = re.compile(
    r"(?:\be:\s|\b(?:error|fatal error|failure:|exception|traceback)\b|"
    r"(?:\.kt|\.java|\.xml|\.gradle|\.js|\.jsx|\.ts|\.tsx|\.html|\.py)(?::\d+){1,2}\b|"
    r"\b(?:ffmpeg|ffprobe):\s*(?:error|conversion failed)|"
    r"\b(?:uncaught|syntaxerror|typeerror|referenceerror|pageerror|renderer error)\b|"
    r"\b(?:failed|failure)\b)", re.IGNORECASE,
)
PRIORITY = re.compile(
    r"(?:\be:\s|\b(?:error|fatal error|failure:|exception|traceback)\b|"
    r"(?:\.kt|\.java|\.xml|\.gradle|\.js|\.jsx|\.ts|\.tsx|\.html|\.py)(?::\d+){1,2}\b|"
    r"\b(?:ffmpeg|ffprobe):\s*(?:error|conversion failed)|"
    r"\b(?:uncaught|syntaxerror|typeerror|referenceerror|pageerror|renderer error)\b)", re.IGNORECASE,
)


def _sensitive_values():
    values = set()
    for name, value in os.environ.items():
        if value and re.search(r"(?:secret|token|password|credential|api.?key|private.?key|auth|firebase.*url|source.?url|drive.*id|file.?id|folder.?id)", name, re.I):
            if len(value) >= 4:
                values.add(value)
    values.update(_REGISTERED_SECRETS)
    return sorted(values, key=len, reverse=True)


def sanitize(text):
    """Redact credentials/URLs and replace infrastructure/vendor identifiers."""
    text = str(text)
    # PEM key blocks must be replaced before line-by-line secret filtering.
    text = re.sub(
        r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----",
        "[REDACTED]", text, flags=re.I | re.S,
    )
    # Also protect streaming, line-at-a-time logs where PEM headers/bodies
    # arrive in separate chunks.
    text = re.sub(r"(?m)^\s*-----\s*(?:BEGIN|END) [^-]*PRIVATE KEY-----.*$", "[REDACTED]", text, flags=re.I)
    text = re.sub(r"(?m)^\s*[A-Za-z0-9+/]{40,}={0,2}\s*$", "[REDACTED]", text)
    text = re.sub(r"\b1//[A-Za-z0-9_-]{20,}\b|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b", "[REDACTED]", text)
    text = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", text)
    text = re.sub(r"(?i)(\b(?:access_token|refresh_token|oauth_token|client_secret|api[_-]?key|firebase[_-]?database[_-]?secret|auth)\b\s*[=:]\s*)[^\s&,;]+", r"\1[REDACTED]", text)
    text = re.sub(r"https?://[^\s\"'<>]*(?:firebaseio\.com|firebasedatabase\.app|firebase[^/]*\.googleapis\.com)[^\s\"'<>]*", "[REDACTED]", text, flags=re.I)
    text = re.sub(r"https?://[^\s\"'<>]*(?:googleapis\.com/drive|drive\.google\.com)[^\s\"'<>]*", "[REDACTED]", text, flags=re.I)
    text = re.sub(r"(?i)(?:fileId|folderId|sourceZipFileId)(?:\s*[=:]\s*|%3[dD])([A-Za-z0-9_-]{10,})", "[REDACTED]", text)
    text = re.sub(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{28,}(?![A-Za-z0-9_-])", "[REDACTED]", text)
    text = re.sub(r"(?i)(?:drive\.google\.com/[^\s\"'<>]*|\b(?:fileId|folderId|sourceZipFileId)\s*[=:]\s*)[^\s\"'<>]*", "[REDACTED]", text)
    text = re.sub(r"\bAIza[0-9A-Za-z_-]{20,}\b", "[REDACTED]", text)
    text = re.sub(r"\bya29\.[0-9A-Za-z_-]{10,}\b", "[REDACTED]", text)
    for value in _sensitive_values():
        text = text.replace(value, "[REDACTED]")
    # User requested this exact neutral branding for infrastructure names.
    text = re.sub(r"(?i)SAIF_AI_WORKER_[12]", "SAIF AI Server", text)
    text = re.sub(r"(?i)GitHub(?:\s+Actions)?|Vercel|Google\s+Drive", "SAIF AI Server", text)
    # Runner names and common hosted-runner hostnames should never escape.
    text = re.sub(r"(?i)\b(?:github|actions)-runner[^\s/]*|\b(?:runner|fv-az)[-_a-z0-9.]*\b", "SAIF AI Server", text)
    for name in ("GITHUB_REPOSITORY", "GITHUB_REPOSITORY_OWNER", "RUNNER_NAME", "RUNNER_ENVIRONMENT"):
        value = os.environ.get(name, "").strip()
        if value:
            text = re.sub(re.escape(value), "SAIF AI Server", text, flags=re.I)
    return text


def actionable_log(path=LOG_PATH):
    try:
        raw = open(path, "r", encoding="utf-8", errors="replace").read()
    except OSError:
        raw = ""
    lines = [sanitize(line).rstrip() for line in raw.splitlines() if line.strip()]
    selected = [line for line in lines if ACTIONABLE.search(line)]
    if not selected:
        selected = lines[-MAX_ERROR_LINES:]
    else:
        selected = selected[-MAX_ERROR_LINES:]
    # Retain a useful tail while respecting Firebase's payload limit and avoid
    # cutting through a UTF-8 character or the middle of an earlier line.
    result = "\n".join(selected)
    if len(result) > MAX_ERROR_CHARS:
        result = result[-MAX_ERROR_CHARS:]
        if "\n" in result:
            result = result.split("\n", 1)[1]
    return result[-MAX_ERROR_CHARS:]


def error_summary(error_log):
    lines = [line.strip() for line in error_log.splitlines() if line.strip()]
    if not lines:
        summary = "Worker job failed; no actionable build or render output was captured."
    else:
        ranked = [line for line in lines if PRIORITY.search(line)]
        # The latest high-signal compiler/renderer exception is usually the root
        # cause; use the preceding error only when it adds distinct context.
        primary = ranked[-1] if ranked else lines[-1]
        secondary = next((line for line in reversed(ranked[:-1]) if line != primary), "")
        summary = primary if not secondary else f"{secondary}\n{primary}"
    summary = sanitize(summary)
    if len(summary) > MAX_SUMMARY_CHARS:
        summary = summary[:MAX_SUMMARY_CHARS].rstrip()
    return summary
