"""Canonical secret redaction engine shared by agents planes.

The engine replaces credential spans and preserves surrounding text. It has no
environment or config-file policy of its own; adapters own those concerns.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional, Sequence

try:
    import regex as _regex_mod
except ImportError:  # optional; stdlib re has no match timeout
    _regex_mod = None

REDACTED = "[redacted]"
__all__ = ["REDACTED", "Redaction", "Redactor", "redact_secrets"]
MAX_EXTRA_CHUNK = 8192
MAX_EXTRA_OVERLAP = 4096
MAX_EXTRA_PATTERN = 200
MIN_EXTRA_PATTERN = 4
EXTRA_TIMEOUT_SEC = 0.05


@dataclass(frozen=True)
class Redaction:
    """Replacement result. ``count`` is the number of replaced spans."""

    text: str
    count: int

    @property
    def changed(self) -> bool:
        return self.count > 0


_PLACEHOLDERS = frozenset(
    {
        "changeme",
        "change-me",
        "change_me",
        "password",
        "secret",
        "token",
        "passwd",
        "your-token",
        "your_token",
        "your-api-key",
        "your_api_key",
        "your-password",
        "your_password",
        "your-secret",
        "your_secret",
        "your-key",
        "your_key",
        "todo",
        "fixme",
        "placeholder",
        "example",
        "sample",
        "dummy",
        "redacted",
        "none",
        "null",
        "undefined",
        "nil",
        "false",
        "true",
        "test",
        "testing",
        "required",
        "optional",
        "enabled",
        "disabled",
        "missing",
        "empty",
        "default",
        "hidden",
        "stored",
        "rotated",
        "unset",
        "blank",
        "unknown",
        "n/a",
        "na",
        "tbd",
        "foo",
        "bar",
        "baz",
        "localhost",
        "policy",
        "policies",
        "rotation",
        "handling",
        "storage",
        "hygiene",
        "scanning",
        "detection",
        "manager",
        "managers",
        "quarterly",
        "practice",
        "practices",
        "workflow",
        "workflows",
        "material",
        "materials",
        "value",
        "values",
        "string",
        "strings",
        "field",
        "fields",
        "note",
        "notes",
        "memory",
        "memories",
        "budget",
        "characters",
        "auth",
        "model",
        "based",
        "role",
        "preferences",
        "preference",
        "management",
        "managed",
    }
)

_ALWAYS_PLACEHOLDERS = frozenset(
    {
        "changeme",
        "change-me",
        "change_me",
        "password",
        "secret",
        "token",
        "passwd",
        "placeholder",
        "redacted",
        "none",
        "null",
        "undefined",
        "nil",
        "false",
        "true",
        "tbd",
    }
)

_PROSE_WORDS = frozenset(
    """
    a an the and or but if then else of to in on for with at by from as is are
    was were be been being it its this that these those i you we they he she me
    my your our their his her not no yes do does did done use used using user
    users manager managers manage managed management please change changed
    required require optional policy policies password passwords secret secrets
    token tokens key keys value values note notes text word words only just also
    into over after before about above below between through during without
    within again further once here there when where why how all each few more
    most other some such than too very can will should would could may might
    must need make made see saw get got set let put keep take good new old first
    last long great little own same right high low small large next early public
    private strong weak safe best better full sure still back well even much many
    both under off out up down now so because while which who what whose have has
    had having say said go going come came want wanted know known think thought
    look looks like really actually simply thanks thank hello help helpful via per
    etc example sample enabled disabled missing empty default hidden stored
    rotated unset blank unknown practice practices workflow workflows material
    materials string strings field fields memory memories budget characters auth
    model based role preferences preference handling storage hygiene scanning
    detection rotation quarterly following current previous local remote always
    never often sometimes
    """.split()
)

_HARD_PARTS = frozenset(
    {
        "SECRET",
        "PASSWORD",
        "PASSWD",
        "PASSPHRASE",
        "PWD",
        "APIKEY",
        "CREDENTIAL",
        "CREDENTIALS",
    }
)
_COUNTER_PARTS = frozenset(
    {
        "COUNT",
        "TOTAL",
        "LIMIT",
        "MAX",
        "MIN",
        "NUM",
        "NUMBER",
        "SIZE",
        "LENGTH",
        "USAGE",
        "BUDGET",
        "PERCENT",
        "PCT",
    }
)

_ANY_SUFFIXES = (
    "password",
    "passwd",
    "passphrase",
    "pwd",
    "client_secret",
    "private_key",
    "session_secret",
    "aws_secret_access_key",
)
_TOKEN_SUFFIXES = (
    "api_key",
    "api_token",
    "access_token",
    "refresh_token",
    "session_token",
    "id_token",
    "auth_token",
    "authorization_token",
    "aws_access_key_id",
    "account_key",
    "password_hash",
    "secret_key",
    "api_secret",
    "x_api_key",
    "secret",
    "token",
)
_SHAPED_SUFFIXES = ("proxy_authorization", "authorization")
_SCHEME_WORDS = frozenset(
    {"bearer", "basic", "token", "digest", "apikey", "api-key", "negotiate", "oauth"}
)

_PEM_RE = re.compile(
    r"-----BEGIN ([A-Z0-9][A-Z0-9 ]{0,48})-----([\s\S]*?)-----END \1-----"
)
_B64_RUN = re.compile(r"[A-Za-z0-9+/]{24,}={0,2}")
_USERINFO_RE = re.compile(
    r"(?i)(\b[a-z][a-z0-9+.-]*://[^/\s:@]+:)([^/\s:@]+)(@)"
)
_AUTH_SCHEME_RE = re.compile(
    r"(?i)(\b(?:proxy-)?authorization\b\s*[:=]\s*[\"']?\s*)"
    r"(bearer|basic|token|digest|apikey|api-key|negotiate|oauth)(\s+)"
    r"([A-Za-z0-9._~+/=-]{8,})"
)
_AUTH_VALUE_RE = re.compile(r"(?i)(\b(?:proxy-)?authorization\b\s*[:=]\s*[\"']?\s*)(\S+)")
_BEARER_RE = re.compile(r"(?i)(\bbearer\s+)([A-Za-z0-9._~+/=-]{12,})(?![A-Za-z0-9._~+/=-])")
_BASIC_RE = re.compile(r"(?i)(\bbasic\s+)([A-Za-z0-9._~+/=-]{12,})(?![A-Za-z0-9._~+/=-])")

_JSON_PAIR = re.compile(
    r"(?P<q1>[\"'])(?P<key>[A-Za-z][A-Za-z0-9_\-]{0,80})(?P=q1)"
    r"(?P<sep>\s*:\s*)(?P<q>[\"'])(?P<qval>(?:\\.|(?!(?P=q)).)*)(?P=q)"
)
_ASSIGN = re.compile(
    r"(?<![A-Za-z0-9_])(?P<key>[A-Za-z][A-Za-z0-9_\-]{0,80})(?P<sep>\s*=\s*)"
    r"(?:(?P<q>[\"'])(?P<qval>(?:\\.|(?!(?P=q)).)*)(?P=q)|(?P<val>[^\s\"',;&`]+))"
)
_COLON = re.compile(
    r"(?<![A-Za-z0-9_])(?P<key>[A-Za-z][A-Za-z0-9_\-]{0,80})(?P<sep>\s*:\s*)"
    r"(?:(?P<q>[\"'])(?P<qval>(?:\\.|(?!(?P=q)).)*)(?P=q)|(?P<val>[^\s\"',;&`]+))"
)
_ASSIGN_HEAD = re.compile(
    r"(?<![A-Za-z0-9_])(?P<key>[A-Za-z][A-Za-z0-9_\-]{0,80})(?P<sep>\s*=\s*)"
)
_COLON_HEAD = re.compile(
    r"(?<![A-Za-z0-9_])(?P<key>[A-Za-z][A-Za-z0-9_\-]{0,80})(?P<sep>\s*:\s*)"
)
_CLI_PAIR = re.compile(
    r"(?<![A-Za-z0-9_])(?P<flag>--?(?P<key>[A-Za-z][A-Za-z0-9_\-]{0,80}))"
    r"(?P<sep>\s+)(?:(?P<q>[\"'])(?P<qval>(?:\\.|(?!(?P=q)).)*)(?P=q)|"
    r"(?P<val>[^\s\"',;&`]+))"
)

_SK_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])sk-(?:ant-api\d{2}-|ant-|proj-|or-v\d+-|live-)?"
    r"(?:(?=[A-Za-z0-9_]{20,}(?![A-Za-z0-9_-]))[A-Za-z0-9_]+"
    r"|(?=[A-Za-z0-9_-]{10,}(?![A-Za-z0-9_-]))[A-Za-z_-]*[0-9][A-Za-z0-9_-]*)"
    r"(?![A-Za-z0-9_-])"
)

# (pattern, require at least one digit in the match). Fixed-prefix shapes are
# credentials even when a particular token body happens to be letters-only.
_TOKEN_SPECS: tuple[tuple[re.Pattern[str], bool], ...] = (
    (_SK_TOKEN_RE, False),
    (re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}(?![A-Za-z0-9_])"), False),
    (re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9_]{16,}(?![A-Za-z0-9_])"), False),
    (re.compile(r"(?<![A-Za-z0-9])glpat-(?=[A-Za-z0-9_-]*[0-9])[A-Za-z0-9_-]{16,}(?![A-Za-z0-9_-])"), False),
    (re.compile(r"(?<![A-Za-z0-9])xox[baprs]-(?=[0-9A-Za-z-]*[0-9])[0-9A-Za-z-]{10,}(?![0-9A-Za-z-])"), False),
    (re.compile(r"(?<![A-Za-z0-9])xapp-\d-[A-Za-z0-9-]{10,}(?![A-Za-z0-9-])"), False),
    (re.compile(r"https://hooks\.slack\.com/services/T[A-Z0-9]+/B[A-Z0-9]+/[A-Za-z0-9]+"), False),
    (re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Z0-9])"), False),
    (re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_\-]{35}(?![A-Za-z0-9_\-])"), False),
    (re.compile(r"(?<![A-Za-z0-9])(?:sk|rk|pk)_(?:live|test)_[0-9A-Za-z]{16,}(?![A-Za-z0-9])"), False),
    (re.compile(r"(?<![A-Za-z0-9])npm_[A-Za-z0-9]{36}(?![A-Za-z0-9])"), False),
    (re.compile(r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{20,}(?![A-Za-z0-9])"), False),
    (re.compile(r"(?<![A-Za-z0-9])gsk_(?=[A-Za-z0-9]*[0-9])[A-Za-z0-9]{20,}(?![A-Za-z0-9])"), False),
    (re.compile(r"(?<![A-Za-z0-9])SG\.[A-Za-z0-9_\-]{22}\.[A-Za-z0-9_\-]{43}(?![A-Za-z0-9_\-])"), False),
    (re.compile(r"(?<![A-Za-z0-9])pypi-AgEIcHlwaS5vcmc[A-Za-z0-9_-]{20,}"), False),
    (re.compile(r"(?<![A-Za-z0-9])pypi-(?=[A-Za-z0-9_\-]*[0-9])[A-Za-z0-9_\-]{16,}(?![A-Za-z0-9_\-])"), False),
    (re.compile(r"(?<![A-Za-z0-9])re_(?=[A-Za-z0-9_]*[0-9])[A-Za-z0-9_]{15,}(?![A-Za-z0-9_])"), False),
    (re.compile(r"(?<![A-Za-z0-9])nfp_(?=[A-Za-z0-9_]*[0-9])[A-Za-z0-9_]{15,}(?![A-Za-z0-9_])"), False),
    (re.compile(r"(?<![A-Za-z0-9])dop_v1_[a-f0-9]{32,}(?![a-f0-9])"), False),
    (re.compile(r"(?<![A-Za-z0-9])shpat_(?=[a-fA-F0-9]*[0-9])[a-fA-F0-9]{32}(?![a-fA-F0-9])"), False),
    (re.compile(r"(?<![A-Za-z0-9])ya29\.(?=[0-9A-Za-z_\-]*[0-9])[0-9A-Za-z_\-]{20,}(?![A-Za-z0-9_\-])"), False),
    (re.compile(r"(?<![A-Za-z0-9_])eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}(?![A-Za-z0-9_])"), False),
    (re.compile(r"(?<![A-Za-z0-9])\d{6,12}:[A-Za-z0-9_-]{30,}(?![A-Za-z0-9_-])"), False),
)

_PREFIXES = (
    "sk-",
    "sk_",
    "rk_",
    "pk_",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "github_pat_",
    "glpat-",
    "xoxa-",
    "xoxb-",
    "xoxp-",
    "xoxr-",
    "xoxs-",
    "xapp-",
    "AKIA",
    "ASIA",
    "AIza",
    "hf_",
    "npm_",
    "eyJ",
    "SG.",
    "pypi-",
    "gsk_",
    "re_",
    "nfp_",
    "dop_v1_",
    "shpat_",
    "ya29.",
    "hooks.slack.com",
    "-----BEGIN",
)

_VERSION_RE = re.compile(r"v?\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z.]+)?\Z")
_ENV_REF_RE = re.compile(
    r"\A(?:\$[A-Za-z_][A-Za-z0-9_]*|\$\{[A-Za-z_][A-Za-z0-9_]*\}|%[A-Za-z_][A-Za-z0-9_]*%)\Z"
)
_LOW_WORD_RE = re.compile(r"[A-Za-z][A-Za-z_-]{0,30}\Z")


def _norm_key(key: str) -> str:
    raw = key.strip().strip("'\"")
    raw = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", raw)
    return re.sub(r"[^a-z0-9]+", "_", raw.lower()).strip("_")


def _has_suffix(norm: str, suffixes: tuple[str, ...]) -> bool:
    return any(norm == suffix or norm.endswith("_" + suffix) for suffix in suffixes)


def _env_parts(name: str) -> list[str]:
    return [part for part in re.sub(r"[^A-Za-z0-9]+", "_", name).upper().split("_") if part]


def _env_marked_secret(name: str) -> bool:
    parts = _env_parts(name)
    if not parts or parts == ["TOKEN"]:
        return False
    hard = any(part in _HARD_PARTS for part in parts)
    if any(part in _COUNTER_PARTS for part in parts) and not hard:
        return False
    if hard or "TOKEN" in parts:
        return True
    if "API" in parts and "KEY" in parts:
        return True
    if "ACCESS" in parts and "KEY" in parts:
        return True
    if "PRIVATE" in parts and "KEY" in parts:
        return True
    return False


def _looks_env_name(key: str) -> bool:
    return bool(re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", key.strip().strip("'\"")))


def _key_class(key: str) -> str:
    """Classify a key as ``any``, ``token``, ``ambiguous``, ``shaped``, or empty."""
    raw = key.strip().strip("'\"")
    norm = _norm_key(raw)
    if not norm:
        return ""
    if _has_suffix(norm, _ANY_SUFFIXES):
        return "any"
    if _looks_env_name(raw) and _env_marked_secret(raw):
        return "any"
    if norm == "token":
        return "ambiguous"
    if _has_suffix(norm, _TOKEN_SUFFIXES):
        return "token"
    if _has_suffix(norm, _SHAPED_SUFFIXES):
        return "shaped"
    if _env_marked_secret(raw):
        return "token"
    return ""


def _is_env_or_angle_placeholder(value: str) -> bool:
    stripped = value.strip()
    if _ENV_REF_RE.fullmatch(stripped):
        return True
    if stripped.startswith("<") and stripped.endswith(">") and len(stripped) < 64:
        return True
    if re.fullmatch(r"[xX*]+", stripped):
        return True
    return False


def _is_placeholder(value: str) -> bool:
    stripped = value.strip()
    low = stripped.lower()
    if low in _PLACEHOLDERS:
        return True
    if _is_env_or_angle_placeholder(stripped):
        return True
    if re.fullmatch(
        r"(your[-_ ]?(api[-_ ]?)?(key|token|secret|password)|change[-_ ]?me|placeholder|insert[-_ ]?(token|key|secret))",
        low,
    ):
        return True
    return False


def _is_always_placeholder(value: str) -> bool:
    stripped = value.strip()
    low = stripped.lower()
    return low in _ALWAYS_PLACEHOLDERS or _is_env_or_angle_placeholder(stripped)


def _is_version(value: str) -> bool:
    return _VERSION_RE.fullmatch(value.strip()) is not None


def _is_low_entropy_word(value: str) -> bool:
    stripped = value.strip()
    return _LOW_WORD_RE.fullmatch(stripped) is not None and len(stripped) < 16


def _looks_like_reference(value: str) -> bool:
    stripped = value.strip()
    if re.fullmatch(
        r"(?i)(?:process\.env|os\.environ)(?:\.[A-Za-z_][A-Za-z0-9_]*|\.get)?",
        stripped,
    ):
        return True
    if re.match(r"(?i)^(?:https?|file|git\+https)://", stripped):
        rest = stripped.split("://", 1)[1]
        host = rest.split("/", 1)[0]
        if "@" in host:
            return False
        if re.search(
            r"(?i)[?&](?:api[_-]?key|token|secret|password|access[_-]?token)=",
            stripped,
        ):
            return False
        return True
    if stripped.startswith(("/", "./", "../", "~/", "user/", "project/", "rules/")):
        return True
    if re.match(r"^[A-Za-z]:[\\/]", stripped):
        return True
    return False


def _high_entropy(value: str) -> bool:
    if re.fullmatch(r"\d{8,}", value):
        return True
    if re.search(r"\d", value) and re.search(r"[A-Za-z]", value):
        return True
    if re.search(r"[a-z]", value) and re.search(r"[A-Z]", value):
        return True
    if re.search(r"[!@#$%^&*+=/~]", value):
        return True
    return False


def _credential_is_secret(value: str) -> bool:
    if len(value) < 12 or len(value) > 4096:
        return False
    if _is_placeholder(value) or _is_version(value) or _is_low_entropy_word(value):
        return False
    return _high_entropy(value)


def _explicit_scheme_secret(value: str) -> bool:
    if len(value) < 8 or len(value) > 4096:
        return False
    if _is_placeholder(value) or _is_version(value):
        return False
    return not _is_prose_word(value)


def _looks_credential(value: str) -> bool:
    if not value:
        return False
    lower = value.lower()
    for scheme in ("bearer ", "basic "):
        if lower.startswith(scheme):
            rest = value[len(scheme) :].strip()
            if len(rest) >= 8 and not any(ch.isspace() for ch in rest):
                return True
    if any(ch.isspace() for ch in value):
        return False
    if len(value) >= 12:
        return True
    if len(value) >= 6 and any(not ch.isalpha() for ch in value):
        return True
    return False


def _is_prose_word(value: str) -> bool:
    word = value.strip().strip(".,:;!?)]}")
    if not word:
        return False
    parts = [part for part in re.split(r"[-']", word.lower()) if part]
    return bool(parts) and all(part in _PROSE_WORDS for part in parts)


def _should_wipe_assignment(
    kind: str,
    value: str,
    *,
    quoted: bool,
    sep: str,
    replacement: str,
) -> bool:
    value = value.strip()
    if not kind or not value or value == replacement or len(value) > 4096:
        return False
    if _is_version(value) or _looks_like_reference(value) or _is_env_or_angle_placeholder(value):
        return False
    if kind == "any":
        if _is_always_placeholder(value):
            return False
        if not quoted and (_is_placeholder(value) or _is_prose_word(value)):
            return False
        return True
    if kind == "ambiguous":
        if _is_always_placeholder(value) or _is_low_entropy_word(value) or _is_prose_word(value):
            return False
        if quoted or sep.strip() == "=":
            return True
        return _looks_credential(value) or _high_entropy(value)
    if kind == "token":
        if quoted:
            return not _is_always_placeholder(value)
        if _is_placeholder(value) or _is_prose_word(value):
            return False
        return _looks_credential(value)
    if kind == "shaped":
        if not quoted and _is_prose_word(value):
            return False
        return _looks_credential(value) or _credential_is_secret(value)
    return False


def _strip_tail(raw: str) -> tuple[str, str]:
    value = raw.rstrip(".,;:)]}\"'")
    return value, raw[len(value) :]


def _has_actionable_pair_key(text: str, pattern: re.Pattern[str]) -> bool:
    for match in pattern.finditer(text):
        if _key_class(match.group("key")):
            return True
    return False


def _has_trigger(text: str) -> bool:
    if "=" in text or ":" in text or "@" in text or "--" in text:
        return True
    if any(prefix in text for prefix in _PREFIXES):
        return True
    lower = text.lower()
    return "bearer " in lower or "basic " in lower or "private key" in lower


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if _regex_mod is None:
        return False
    timeout_type = getattr(_regex_mod, "TimeoutError", None)
    return bool(timeout_type) and isinstance(exc, timeout_type)


def _uses_regex(pattern: Any) -> bool:
    return _regex_mod is not None and isinstance(pattern, _regex_mod.Pattern)


def _finditer(pattern: Any, text: str) -> Any:
    if _uses_regex(pattern):
        return pattern.finditer(text, timeout=EXTRA_TIMEOUT_SEC)
    return pattern.finditer(text)


def _match_at(pattern: Any, text: str, pos: int) -> Any:
    if _uses_regex(pattern):
        return pattern.match(text, pos, timeout=EXTRA_TIMEOUT_SEC)
    return pattern.match(text, pos)


def _unsafe_quantifiers(source: str) -> bool:
    group_has_quant: list[bool] = []
    group_has_alt: list[bool] = []
    prev_has_quant = False
    prev_has_alt = False
    prev_is_atom = False
    prev_is_dot = False
    unbounded_dots = 0
    i = 0
    n = len(source)

    def _atom() -> None:
        nonlocal prev_has_quant, prev_has_alt, prev_is_atom, prev_is_dot
        prev_has_quant = False
        prev_has_alt = False
        prev_is_atom = True
        prev_is_dot = False

    def _quantifier(*, unbounded_dot: bool) -> bool:
        nonlocal prev_has_quant, prev_has_alt, prev_is_atom, prev_is_dot, unbounded_dots
        if prev_has_alt or prev_has_quant or not prev_is_atom:
            return True
        if unbounded_dot:
            unbounded_dots += 1
            if unbounded_dots > 1:
                return True
        prev_has_quant = True
        prev_has_alt = False
        prev_is_atom = True
        prev_is_dot = False
        if group_has_quant:
            group_has_quant[-1] = True
        return False

    while i < n:
        ch = source[i]
        if ch == "\\":
            i += 2 if i + 1 < n else 1
            _atom()
            continue
        if ch == "[":
            i += 1
            if i < n and source[i] == "^":
                i += 1
            if i < n and source[i] == "]":
                i += 1
            while i < n and source[i] != "]":
                if source[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                i += 1
            if i < n:
                i += 1
            _atom()
            continue
        if ch == "|":
            if group_has_alt:
                group_has_alt[-1] = True
            prev_has_quant = False
            prev_has_alt = False
            prev_is_atom = False
            prev_is_dot = False
            i += 1
            continue
        if ch == "(":
            group_has_quant.append(False)
            group_has_alt.append(False)
            prev_has_quant = False
            prev_has_alt = False
            prev_is_atom = False
            prev_is_dot = False
            i += 1
            if i < n and source[i] == "?":
                i += 1
                if i + 1 < n and source[i] == "P" and source[i + 1] == "<":
                    i += 2
                    while i < n and source[i] != ">":
                        i += 1
                    if i < n:
                        i += 1
                else:
                    while i < n and source[i] not in ":)":
                        i += 1
                    if i < n and source[i] == ":":
                        i += 1
            continue
        if ch == ")":
            inner_quant = group_has_quant.pop() if group_has_quant else False
            inner_alt = group_has_alt.pop() if group_has_alt else False
            prev_has_quant = inner_quant
            prev_has_alt = inner_alt
            prev_is_atom = True
            prev_is_dot = False
            i += 1
            continue
        if ch == "{":
            end = source.find("}", i + 1)
            body = source[i + 1 : end] if end != -1 else ""
            if end != -1 and re.fullmatch(r"\d+(,\d*)?", body):
                unbounded_dot = prev_is_dot and "," in body and body.split(",", 1)[1] == ""
                if _quantifier(unbounded_dot=unbounded_dot):
                    return True
                i = end + 1
                continue
        if ch in "*+?":
            if ch == "?" and not prev_is_atom:
                i += 1
                continue
            if _quantifier(unbounded_dot=ch in "*+" and prev_is_dot):
                return True
            i += 1
            continue
        if ch == ".":
            prev_has_quant = False
            prev_has_alt = False
            prev_is_atom = True
            prev_is_dot = True
            i += 1
            continue
        _atom()
        i += 1
    return False


def _reject_extra(source: str) -> bool:
    if len(source) < MIN_EXTRA_PATTERN or len(source) > MAX_EXTRA_PATTERN:
        return True
    return _unsafe_quantifiers(source)


def _matches_empty(pattern: Any) -> bool:
    try:
        if _uses_regex(pattern):
            found = pattern.search("", timeout=EXTRA_TIMEOUT_SEC)
        else:
            found = pattern.search("")
    except Exception:
        return True
    return found is not None


def _compile_one(pattern: str, *, strict: bool) -> Any:
    if not isinstance(pattern, str) or pattern == "":
        if strict:
            raise ValueError("redaction pattern must be a non-empty string")
        return None
    try:
        compiled = _regex_mod.compile(pattern) if _regex_mod is not None else re.compile(pattern)
    except re.error as exc:
        if strict:
            raise ValueError("invalid redaction pattern") from exc
        return None
    except Exception:
        if strict:
            raise ValueError("invalid redaction pattern") from None
        return None
    if _reject_extra(pattern) or _matches_empty(compiled):
        return None
    return compiled


def _compile_list(patterns: Sequence[str], *, strict: bool) -> tuple[Any, ...]:
    compiled: list[Any] = []
    for pattern in patterns:
        item = _compile_one(pattern, strict=strict)
        if item is not None:
            compiled.append(item)
    return tuple(compiled)


def _merge_spans(spans: dict[int, int]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for span_start, span_end in sorted(spans.items()):
        if span_end <= span_start:
            continue
        if merged and span_start < merged[-1][1]:
            if span_end > merged[-1][1]:
                merged[-1] = (merged[-1][0], span_end)
            continue
        merged.append((span_start, span_end))
    return merged


def _apply_merged(text: str, merged: list[tuple[int, int]], replacement: str) -> str:
    parts: list[str] = []
    prev = 0
    for span_start, span_end in merged:
        parts.append(text[prev:span_start])
        parts.append(replacement)
        prev = span_end
    parts.append(text[prev:])
    return "".join(parts)


def _sub_extra(pattern: Any, text: str, replacement: str) -> tuple[str, int]:
    if not text:
        return text, 0
    step = MAX_EXTRA_CHUNK - MAX_EXTRA_OVERLAP
    if step < 1:
        step = 1
    found: dict[int, int] = {}
    n = len(text)
    win = 0
    max_end = 0
    timed_out = False
    while win < n:
        end = min(n, win + MAX_EXTRA_CHUNK)
        next_win = win + step
        covered_max_end = next_win
        chunk = text[win:end]
        try:
            iterable = _finditer(pattern, chunk)
            if iterable is None:
                raise TimeoutError("redaction pattern timed out")
            matches = list(iterable)
        except Exception as exc:
            if _is_timeout(exc):
                previous = found.get(win)
                if previous is None or n > previous:
                    found[win] = n
                break
            raise
        for match in matches:
            if match.end() <= match.start():
                continue
            abs_start = win + match.start()
            abs_end = win + match.end()
            if abs_start < max_end:
                continue
            touches_end = end < n and match.end() == len(chunk)
            too_long = (match.end() - match.start()) > MAX_EXTRA_OVERLAP
            if touches_end or too_long:
                try:
                    full = _match_at(pattern, text, abs_start)
                except Exception as exc:
                    if not _is_timeout(exc):
                        raise
                    previous = found.get(abs_start)
                    if previous is None or n > previous:
                        found[abs_start] = n
                    timed_out = True
                    break
                if full is not None and full.end() > abs_start:
                    abs_end = full.end()
                elif touches_end:
                    continue
            previous = found.get(abs_start)
            if previous is None or abs_end > previous:
                found[abs_start] = abs_end
            if abs_end > max_end:
                max_end = abs_end
            if abs_start <= covered_max_end and abs_end > covered_max_end:
                covered_max_end = abs_end
        if timed_out or end == n:
            break
        win = max(next_win, covered_max_end)
    if not found:
        return text, 0
    merged = _merge_spans(found)
    return _apply_merged(text, merged, replacement), len(merged)


class Redactor:
    """Built-in credential redaction plus caller-supplied extra patterns."""

    def __init__(
        self,
        extra_patterns: Sequence[str] = (),
        *,
        enabled: bool = True,
        replacement: str = REDACTED,
    ) -> None:
        if not replacement:
            raise ValueError("replacement must be non-empty")
        self.replacement = replacement
        self.enabled = bool(enabled)
        self._extra = _compile_list(extra_patterns or (), strict=True)

    def is_enabled(self) -> bool:
        return self.enabled

    def set_extra_patterns(self, patterns: Sequence[str]) -> None:
        self._extra = _compile_list(patterns, strict=True)

    def _sub_count(self, text: str, pattern: re.Pattern[str], repl: Any) -> tuple[str, int]:
        count = 0

        def counted(match: re.Match[str]) -> str:
            nonlocal count
            rendered = repl(match)
            if rendered != match.group(0):
                count += 1
            return rendered

        return pattern.sub(counted, text), count

    def _redact_pem(self, text: str) -> tuple[str, int]:
        def repl(match: re.Match[str]) -> str:
            if "PRIVATE KEY" not in match.group(1):
                return match.group(0)
            if not _B64_RUN.search(match.group(2) or ""):
                return match.group(0)
            return self.replacement

        return self._sub_count(text, _PEM_RE, repl)

    def _redact_userinfo(self, text: str) -> tuple[str, int]:
        def repl(match: re.Match[str]) -> str:
            secret = match.group(2)
            if secret == self.replacement or _is_placeholder(secret) or _is_version(secret):
                return match.group(0)
            return f"{match.group(1)}{self.replacement}{match.group(3)}"

        return self._sub_count(text, _USERINFO_RE, repl)

    def _redact_auth_scheme(self, text: str) -> tuple[str, int]:
        def repl(match: re.Match[str]) -> str:
            raw = match.group(4)
            value, tail = _strip_tail(raw)
            if value == self.replacement or not _explicit_scheme_secret(value):
                return match.group(0)
            return f"{match.group(1)}{match.group(2)}{match.group(3)}{self.replacement}{tail}"

        return self._sub_count(text, _AUTH_SCHEME_RE, repl)

    def _redact_auth_value(self, text: str) -> tuple[str, int]:
        def repl(match: re.Match[str]) -> str:
            raw = match.group(2)
            value, tail = _strip_tail(raw)
            if value.lower() in _SCHEME_WORDS or value == self.replacement:
                return match.group(0)
            if not _credential_is_secret(value):
                return match.group(0)
            return f"{match.group(1)}{self.replacement}{tail}"

        return self._sub_count(text, _AUTH_VALUE_RE, repl)

    def _redact_bare_credential(self, text: str, pattern: re.Pattern[str], *, strict: bool) -> tuple[str, int]:
        def repl(match: re.Match[str]) -> str:
            raw = match.group(2)
            value, tail = _strip_tail(raw)
            if value == self.replacement:
                return match.group(0)
            if strict:
                ok = _credential_is_secret(value)
            elif len(value) >= 24:
                ok = _explicit_scheme_secret(value)
            else:
                ok = _credential_is_secret(value)
            if not ok:
                return match.group(0)
            return f"{match.group(1)}{self.replacement}{tail}"

        return self._sub_count(text, pattern, repl)

    def _redact_tokens(self, text: str) -> tuple[str, int]:
        count = 0
        for pattern, require_digit in _TOKEN_SPECS:
            def repl(match: re.Match[str]) -> str:
                token = match.group(0)
                if token == self.replacement:
                    return token
                if require_digit and not any(ch.isdigit() for ch in token):
                    return token
                return self.replacement

            text, n = self._sub_count(text, pattern, repl)
            count += n
        return text, count

    def _sub_pair(self, match: re.Match[str]) -> tuple[str, bool]:
        key = match.group("key")
        kind = _key_class(key)
        if not kind:
            return match.group(0), False
        quote = match.groupdict().get("q")
        value = match.group("qval") if quote else match.groupdict().get("val")
        sep = match.group("sep")
        if value is None or not _should_wipe_assignment(
            kind,
            value,
            quoted=quote is not None,
            sep=sep,
            replacement=self.replacement,
        ):
            return match.group(0), False
        key_quote = match.groupdict().get("q1")
        flag = match.groupdict().get("flag")
        if flag:
            shown = flag
        elif key_quote:
            shown = f"{key_quote}{key}{key_quote}"
        else:
            shown = key
        if quote:
            return f"{shown}{sep}{quote}{self.replacement}{quote}", True
        return f"{shown}{sep}{self.replacement}", True

    def _apply_pairs(self, text: str, pattern: re.Pattern[str]) -> tuple[str, int]:
        out: list[str] = []
        pos = 0
        count = 0
        while pos < len(text):
            match = pattern.search(text, pos)
            if match is None:
                out.append(text[pos:])
                break
            rendered, changed = self._sub_pair(match)
            if not changed:
                nxt = match.end("key")
                if nxt <= pos:
                    nxt = pos + 1
                out.append(text[pos:nxt])
                pos = nxt
                continue
            out.append(text[pos : match.start()])
            out.append(rendered)
            pos = match.end()
            count += 1
        return "".join(out), count

    def redact(self, text: str) -> Redaction:
        if not isinstance(text, str):
            raise TypeError("redact expects str")
        if not self.is_enabled() or not text:
            return Redaction(text, 0)
        if text == self.replacement:
            return Redaction(text, 0)
        out = text
        count = 0
        if _has_trigger(out):
            for step in (
                self._redact_pem,
                self._redact_userinfo,
                self._redact_auth_scheme,
                self._redact_auth_value,
            ):
                out, n = step(out)
                count += n
            out, n = self._redact_bare_credential(out, _BEARER_RE, strict=False)
            count += n
            out, n = self._redact_bare_credential(out, _BASIC_RE, strict=True)
            count += n
            out, n = self._redact_tokens(out)
            count += n
            out, n = self._apply_pairs(out, _JSON_PAIR)
            count += n
            if _has_actionable_pair_key(out, _ASSIGN_HEAD):
                out, n = self._apply_pairs(out, _ASSIGN)
                count += n
            if _has_actionable_pair_key(out, _COLON_HEAD):
                out, n = self._apply_pairs(out, _COLON)
                count += n
            out, n = self._apply_pairs(out, _CLI_PAIR)
            count += n
        for pattern in self._extra:
            out, n = _sub_extra(pattern, out, self.replacement)
            count += n
        return Redaction(out, count)

    def redact_text(self, text: str) -> str:
        return self.redact(text).text

    def redact_obj_counted(self, value: Any, *, key: Optional[str] = None, force: bool = False) -> tuple[Any, int]:
        if not self.is_enabled():
            return value, 0
        if isinstance(value, dict):
            out: dict[Any, Any] = {}
            count = 0
            for raw_key, raw_val in value.items():
                key_text = raw_key if isinstance(raw_key, str) else None
                kind = _key_class(key_text) if key_text else ""
                child_force = force or kind in {"any", "token", "ambiguous"}
                if isinstance(raw_key, str):
                    key_redaction = self.redact(raw_key)
                    stored_key = key_redaction.text
                    count += key_redaction.count
                else:
                    stored_key = raw_key
                stored_val, n = self.redact_obj_counted(raw_val, key=key_text, force=child_force)
                count += n
                out[stored_key] = stored_val
            return out, count
        if isinstance(value, list):
            children = [self.redact_obj_counted(item, force=force) for item in value]
            return [item for item, _ in children], sum(n for _, n in children)
        if isinstance(value, tuple):
            children = [self.redact_obj_counted(item, force=force) for item in value]
            return tuple(item for item, _ in children), sum(n for _, n in children)
        if isinstance(value, str):
            if value == "" or value == self.replacement:
                return value, 0
            if force:
                return self.replacement, 1
            if key and _should_wipe_assignment(
                _key_class(key),
                value,
                quoted=True,
                sep=":",
                replacement=self.replacement,
            ):
                return self.replacement, 1
            redaction = self.redact(value)
            return redaction.text, redaction.count
        if isinstance(value, bool) or value is None:
            return value, 0
        if isinstance(value, (int, float)):
            if force or (key and _key_class(key) in {"any", "token", "ambiguous"}):
                return self.replacement, 1
            return value, 0
        return value, 0

    def redact_obj(self, value: Any, *, key: Optional[str] = None, force: bool = False) -> Any:
        return self.redact_obj_counted(value, key=key, force=force)[0]


def redact_secrets(
    text: str,
    *,
    extra_patterns: Sequence[str] = (),
    enabled: bool = True,
    replacement: str = REDACTED,
) -> Redaction:
    """Redact one string with a temporary canonical redactor."""
    return Redactor(extra_patterns, enabled=enabled, replacement=replacement).redact(text)
