"""Golden corpus for the canonical redaction core.

Cases are merged from the agents-memory and agents-traces redaction suites,
with repo-specific storage/event assertions intentionally left to adapters.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from agents_workspace import REDACTED, Redaction, Redactor, redact_secrets
from agents_workspace import redact as redact_mod
from agents_workspace.redact import MAX_EXTRA_CHUNK

OPENAI = "sk-" + "1234567890abcdef1234567890"
OPENAI_SHORT = "sk-" + "1234567890"
OPENAI_LETTERS = "sk-" + "abcdefghijklmnopqrstuvwxyz"
ANTHROPIC = "sk-" + "ant-api03-abcdefghijklmnopqrstuvwxyz"
OPENAI_PROJ = "sk-" + "proj-ab12cd34ef56gh78zz90"
OPENAI_OR = "sk-" + "or-v1-0123456789abcdef0123456789abcdef"
OPENAI_LIVE = "sk-" + "live-1234567890abcdef"
GITHUB = "gh" + "p_123456789012345678901234567890"
GITHUB_LETTERS = "gh" + "p_" + ("a" * 36)
GITHUB_PAT = "github_" + "pat_" + ("1a" * 16)
GITLAB = "gl" + "pat-" + ("a1" * 10)
RESEND = "re" + "_12345678901234567890"
NETLIFY = "nf" + "p_12345678901234567890"
GOOGLE = "AIza" + "SyD-1234567890123456789012345678901"
AWS = "AK" + "IAIOSFODNN7EXAMPLE"
AWS_SESSION = "AS" + "IA" + ("0" * 16)
JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    ".eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ"
    ".SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)
STRIPE = "sk_" + "live_" + ("a1" * 12)
STRIPE_RESTRICTED = "rk_" + "test_" + ("a1" * 12)
NPM = "np" + "m_" + ("a1" * 18)
HF = "h" + "f_" + ("a1" * 17)
SENDGRID = "S" + "G." + ("a" * 22) + "." + ("b" * 43)
PYPI = "py" + "pi-AgEIcHlwaS5vcmc" + ("a1" * 12)
SLACK = "xox" + "b-123456789012-123456789012-abcdefghijklmnopqrstuvwx"
SLACK_WEBHOOK = "https://hooks.slack." + "com/services/T00000000/B00000000/XXXXXXXX"
GROQ = "gs" + "k_" + ("a1" * 12)
DIGITALOCEAN = "dop_" + "v1_" + ("a1" * 16)
SHOPIFY = "sh" + "pat_" + ("a1" * 16)
GOOGLE_OAUTH = "ya" + "29." + ("a1" * 15)
TELEGRAM = "123456789" + ":AAEabcdefabcdefabcdefabcdefabcdexyz"
ASSIGN = "abcd1234EFGH5678"
PEM_BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7exampleKeyMat"
PEM = (
    "-----BEGIN PRIVATE KEY-----\n"
    f"{PEM_BODY}\n"
    "-----END PRIVATE KEY-----\n"
)

VENDOR_SECRETS = (
    OPENAI,
    OPENAI_SHORT,
    OPENAI_LETTERS,
    ANTHROPIC,
    OPENAI_PROJ,
    OPENAI_OR,
    OPENAI_LIVE,
    GITHUB,
    GITHUB_LETTERS,
    GITHUB_PAT,
    GITLAB,
    RESEND,
    NETLIFY,
    GOOGLE,
    AWS,
    AWS_SESSION,
    JWT,
    STRIPE,
    STRIPE_RESTRICTED,
    NPM,
    HF,
    SENDGRID,
    PYPI,
    SLACK,
    SLACK_WEBHOOK,
    GROQ,
    DIGITALOCEAN,
    SHOPIFY,
    GOOGLE_OAUTH,
    TELEGRAM,
)

BENIGN = """# Notes

Prefer token-based auth. Password managers are part of the stack.
The token budget is 2000 characters.
kind=note name=preferences collection=preferences
stack: typescript, python
Authorization model is role-based for this service.
Bearer instrument of record.
sk-implementation is a documentation stem, not a credential.
See the ghp_ prefix in GitHub's docs before rotating keys.
fragments plus app.css tokens only.
https://example.com/docs/api-reference
user/notes/programming/chat-stores.md:3#a1b2c3d4
sha256 a1b2c3d4e5f6789012345678901234567890abcd
password=changeme
password: required
password: policy
token: preferences
token: none
API_KEY=${API_KEY}
API_KEY=$API_KEY
password: ****
password: <secret>
token=1.3.0
export const token = "short"
password: https://example.com/reset
Rank-4 kernel survives a read-back check

-----BEGIN PRIVATE KEY-----
(not key material)
-----END PRIVATE KEY-----
"""


def test_public_api_exports_and_dataclass():
    result = redact_secrets(f"see {OPENAI}")
    assert isinstance(result, Redaction)
    assert result.text == f"see {REDACTED}"
    assert result.count == 1
    assert result.changed
    clean = redact_secrets("ordinary prose")
    assert not clean.changed
    assert clean.count == 0


@pytest.mark.parametrize("secret", VENDOR_SECRETS)
def test_vendor_tokens_are_replaced_without_eating_context(secret):
    out = redact_secrets(f"prefix {secret} suffix")
    assert out.text == f"prefix {REDACTED} suffix"
    assert out.count == 1
    assert secret not in out.text


def test_fixed_prefix_digit_gate_is_rejected_for_valid_charset():
    # Canonical ruling: GitHub/JWT token alphabets permit letters-only bodies.
    # Requiring a digit would miss valid-shaped credentials; length plus the
    # vendor prefix is the high-confidence signal.
    for secret in (
        "ghp_" + ("b" * 36),
        "gho_" + ("b" * 20),
        "github_pat_" + ("b" * 24),
        "eyJ" + ("a" * 12) + "." + ("b" * 12) + "." + ("c" * 12),
    ):
        assert redact_secrets(f"see {secret}").text == f"see {REDACTED}"


def test_headers_assignments_userinfo_cli_and_pem():
    cases = [
        (f"API_KEY={ASSIGN}", ASSIGN),
        (f'password="{ASSIGN}"', ASSIGN),
        ('{"api_key": "' + ASSIGN + '"}', ASSIGN),
        (f"?access_token={ASSIGN}&x=1", ASSIGN),
        (f"export SECRET={ASSIGN}", ASSIGN),
        ("password: supersecret", "supersecret"),
        ("password: hunter2", "hunter2"),
        ("password: 123456", "123456"),
        (f"client_secret={ASSIGN}", ASSIGN),
        (f"Authorization: Bearer {JWT}", JWT),
        ("Authorization: Basic dXNlcjpzM2NyZXQh", "dXNlcjpzM2NyZXQh"),
        (f"Proxy-Authorization: Bearer {GITHUB}", GITHUB),
        ("Authorization: abcd1234EFGH5678abcd", "abcd1234EFGH5678abcd"),
        ("https://deploy:s3cret-token@example.com/repo.git", "s3cret-token"),
        ("postgres://user:pass@host/db", "pass"),
        (f"run --token {ASSIGN} now", ASSIGN),
        (f"run --api-key {ASSIGN} now", ASSIGN),
        (f"keep\n{PEM}tail", PEM_BODY),
    ]
    for text, secret in cases:
        out = redact_secrets(text)
        assert secret not in out.text, text
        assert REDACTED in out.text, text
        assert out.count >= 1, text


def test_escaped_single_line_pem_is_redacted():
    escaped = "-----BEGIN PRIVATE KEY-----\\n" + PEM_BODY + "\\n-----END PRIVATE KEY-----"
    out = redact_secrets(f"prefix {escaped} suffix")
    assert out.text == f"prefix {REDACTED} suffix"
    assert PEM_BODY not in out.text


def test_private_key_labels_redact_but_public_armor_stays():
    for label in ("PRIVATE KEY", "RSA PRIVATE KEY", "ENCRYPTED PRIVATE KEY", "OPENSSH PRIVATE KEY"):
        block = f"-----BEGIN {label}-----\n{PEM_BODY}\n-----END {label}-----"
        assert redact_secrets(block).text == REDACTED
    certificate = "-----BEGIN CERTIFICATE-----\n" + PEM_BODY + "\n-----END CERTIFICATE-----"
    assert redact_secrets(certificate).text == certificate


def test_benign_memory_canary_is_byte_for_byte():
    out = redact_secrets(BENIGN)
    assert out.text == BENIGN
    assert out.count == 0
    again = redact_secrets(out.text)
    assert again.text == BENIGN
    assert again.count == 0


@pytest.mark.parametrize(
    "sample",
    [
        "token count is 12",
        "MAX_TOKENS=4096",
        "TOKEN_COUNT=3",
        "http://localhost:8080/health",
        "src/tokens.py",
        "sk-implementation-details",
        "sk-short",
        "password policy: use a manager",
        "the password is hunter2",
        "Bearer of bad news",
        "Bearer authentication is required",
        "Basic configuration for the server",
        "Authorization is required for this route",
        "authorization: enabled",
        "password: use a manager",
        "password: manager",
        "api_key=example",
        "const token = process.env.TOKEN",
        "token = os.environ.API_KEY",
        "eyJ",
        "2026-11-14T20:00:00Z",
        "a" * 64,
        "widget-123456",
    ],
)
def test_traces_false_positives_stay(sample):
    assert redact_secrets(sample).text == sample


def test_markdown_around_secret_stays_and_redaction_is_idempotent():
    body = f"# Title\n\n- Keep this fact.\n\n```\nAPI_KEY={ASSIGN}\n```\n\n{PEM}\n- Tail stays.\n"
    out = redact_secrets(body)
    assert "# Title" in out.text
    assert "- Keep this fact." in out.text
    assert "- Tail stays." in out.text
    assert "```" in out.text
    assert "API_KEY=[redacted]" in out.text
    assert ASSIGN not in out.text
    assert PEM_BODY not in out.text
    assert out.text.count("\n") > 4
    again = redact_secrets(out.text)
    assert again.text == out.text
    assert again.count == 0


def test_explicit_short_secrets_and_environment_names():
    redactor = Redactor()
    assert redactor.redact_text('{"api_key": "example"}') == '{"api_key": "[redacted]"}'
    assert redactor.redact_text("pwd=abc") == "pwd=[redacted]"
    assert redactor.redact_text("GITHUB_TOKEN=abc") == "GITHUB_TOKEN=[redacted]"
    assert redactor.redact_text('OPENAI_API_KEY="supersecretvalue1"') == (
        'OPENAI_API_KEY="[redacted]"'
    )
    assert "hunter2" not in redactor.redact_text("note: password: hunter2")
    assert redactor.redact_text("api_key=examplekey12") == "api_key=[redacted]"


def test_assignment_edge_semantics_are_explicit():
    # Unquoted lowercase api_key example/prose is documentation. A quoted JSON
    # literal is structured data and remains high-signal. Bare ``token`` is
    # more ambiguous than provider-qualified token keys.
    assert redact_secrets("api_key=example").text == "api_key=example"
    assert redact_secrets('{"api_key":"example"}').text == '{"api_key":"[redacted]"}'
    assert redact_secrets('export const token = "short"').text == 'export const token = "short"'
    assert redact_secrets("token=abcd1234").text == "token=[redacted]"
    assert redact_secrets("token=somevalue").text == "token=somevalue"


def test_count_is_per_nonoverlapping_replaced_span():
    text = f"API_KEY={ASSIGN} and {GITHUB}"
    out = redact_secrets(text)
    assert out.count == 2
    assert out.text.count(REDACTED) == 2
    assert ASSIGN not in out.text
    assert GITHUB not in out.text


def test_redact_obj_walks_dicts_lists_tuples_and_preserves_structure():
    redactor = Redactor()
    source = {
        "cmd": f"curl -H 'Authorization: Bearer {JWT}' https://alice:s3cret-pass@example.com/db",
        "headers": {"Authorization": f"Bearer {JWT}"},
        "auth": {"token": "nested-secret-value", "scheme": "bearer"},
        "password": 99112233,
        "items": [f"aws {AWS}", ("plain", f"slack {SLACK}")],
        "note": "keep-this-sentence",
        "MAX_TOKENS": 4096,
        "enabled": True,
        "empty": None,
    }
    out, count = redactor.redact_obj_counted(source)
    assert count >= 6
    assert "nested-secret-value" not in str(out)
    assert JWT not in str(out)
    assert AWS not in str(out)
    assert SLACK not in str(out)
    assert "s3cret-pass" not in str(out)
    assert out["auth"]["scheme"] == "bearer"
    assert out["note"] == "keep-this-sentence"
    assert out["MAX_TOKENS"] == 4096
    assert out["enabled"] is True
    assert out["empty"] is None
    assert isinstance(out["items"][1], tuple)
    assert source["auth"]["token"] == "nested-secret-value"


def test_redact_obj_secret_keys_force_short_and_numeric_values():
    redactor = Redactor()
    out = redactor.redact_obj(
        {
            "api_key": "example",
            "password": 123,
            "GITHUB_TOKEN": "abc",
            "nested": {"token": ["x", "y"]},
            "kind": "token",
        }
    )
    assert out["api_key"] == REDACTED
    assert out["password"] == REDACTED
    assert out["GITHUB_TOKEN"] == REDACTED
    assert out["nested"]["token"] == [REDACTED, REDACTED]
    assert out["kind"] == "token"


def test_redact_obj_force_and_custom_replacement():
    redactor = Redactor(replacement="<secret>")
    out = redactor.redact_obj({"outer": {"data": ["abc", 4, None]}}, force=True)
    assert out == {"outer": {"data": ["<secret>", "<secret>", None]}}


def test_disabled_mode_returns_input_and_zero_count():
    text = f"API_KEY={ASSIGN} {OPENAI}"
    out = redact_secrets(text, enabled=False)
    assert out.text == text
    assert out.count == 0
    obj = {"password": "hunter2"}
    assert Redactor(enabled=False).redact_obj(obj) == obj


def test_custom_replacement_is_used_everywhere():
    out = redact_secrets(f"token {OPENAI}", replacement="***")
    assert out.text == "token ***"
    assert out.count == 1
    assert Redactor(replacement="***").redact_obj({"token": "abc"}) == {"token": "***"}


def test_non_string_text_input_is_type_error():
    with pytest.raises(TypeError):
        redact_secrets(None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        Redactor().redact_text(1)  # type: ignore[arg-type]


def test_extra_pattern_basic_and_count():
    secret = "corp_Abcd1234Wxyz"
    out = redact_secrets(f"shipped {secret} today", extra_patterns=[r"corp_[A-Za-z0-9]{12}"])
    assert out.text == f"shipped {REDACTED} today"
    assert out.count == 1


def test_extra_pattern_rejects_unsafe_and_invalid_without_leaking_pattern():
    redactor = Redactor(
        extra_patterns=[r"(a+)+b", r"(a|aa)+", r".*widget.*\d", "ab", r"widget-\d{6}"]
    )
    text = ("a" * 24) + "b widget-123456"
    assert redactor.redact_text(text) == ("a" * 24) + f"b {REDACTED}"
    with pytest.raises(ValueError) as exc:
        Redactor(extra_patterns=["("])
    assert "(" not in str(exc.value)


def test_extra_pattern_scans_late_offsets_and_chunk_border():
    secret = "corp_Abcd1234Wxyz"
    pattern = r"corp_[A-Za-z0-9]{12}"
    late = ("n" * 20000) + secret + " tail"
    found = redact_secrets(late, extra_patterns=[pattern])
    assert found.text == ("n" * 20000) + REDACTED + " tail"
    assert found.count == 1

    start = MAX_EXTRA_CHUNK - 8
    border = ("q" * start) + secret + ("z" * 40)
    crossed = redact_secrets(border, extra_patterns=[pattern])
    assert crossed.text == ("q" * start) + REDACTED + ("z" * 40)
    assert crossed.count == 1


def test_long_extra_match_across_windows_is_replaced_once():
    redactor = Redactor(extra_patterns=[r"tok_[A-Za-z0-9]+"])
    for length in (201, 500, 4097, 9000):
        token = "tok_" + ("A" * (length - 4))
        start = MAX_EXTRA_CHUNK - 10
        text = ("." * start) + token + "!"
        out = redactor.redact(text)
        assert out.text == ("." * start) + REDACTED + "!"
        assert out.count == 1
        assert out.text.count(REDACTED) == 1

    token = "tok_" + ("B" * 496)
    start = MAX_EXTRA_CHUNK - 8
    text = ("你" * start) + token + "終"
    out = redactor.redact(text)
    assert out.text == ("你" * start) + REDACTED + "終"
    assert out.count == 1

    word_redactor = Redactor(extra_patterns=[r"tok_\w+"])
    for length in (201, 500, 4097, 9000):
        token = "tok_" + ("字" * (length - 4))
        start = MAX_EXTRA_CHUNK - 10
        text = ("q" * start) + token + " tail"
        out = word_redactor.redact(text)
        assert token not in out.text
        assert out.text.count(REDACTED) == 1
        assert out.count == 1


def test_chunk_edge_non_match_does_not_wipe_tail():
    redactor = Redactor(extra_patterns=[r"marker$"])
    pad = "x" * (MAX_EXTRA_CHUNK - len("marker"))
    text = pad + "marker" + " safe-tail-must-stay"
    out = redactor.redact(text)
    assert out.text == text
    assert out.count == 0


def test_window_timeout_fails_closed_through_eof(monkeypatch):
    def slow_finditer(pattern, chunk):
        raise TimeoutError("slow")

    monkeypatch.setattr(redact_mod, "_finditer", slow_finditer)
    tail_secret = "widget-123456"
    text = ("x" * (MAX_EXTRA_CHUNK + 500)) + tail_secret
    out = Redactor(extra_patterns=[r"widget-\d{6}"]).redact(text)
    assert out.text == REDACTED
    assert out.count == 1
    assert tail_secret not in out.text


def test_match_completion_timeout_redacts_match_start_through_eof(monkeypatch):
    class FakeMatch:
        def start(self):
            return 10

        def end(self):
            return MAX_EXTRA_CHUNK

    monkeypatch.setattr(redact_mod, "_finditer", lambda pattern, chunk: [FakeMatch()])

    def slow_match_at(pattern, text, pos):
        raise TimeoutError("slow")

    monkeypatch.setattr(redact_mod, "_match_at", slow_match_at)
    tail_secret = "widget-123456"
    text = "0123456789" + ("x" * MAX_EXTRA_CHUNK) + tail_secret
    out = Redactor(extra_patterns=[r"widget-\d{6}"]).redact(text)
    assert out.text == "0123456789" + REDACTED
    assert out.count == 1
    assert tail_secret not in out.text


def test_explicit_broad_extra_pattern_is_caller_trusted_and_linear():
    # Canonical-core ruling: repo config canary filtering belongs in adapters.
    # An explicit caller-supplied broad pattern is honored, while chunking
    # keeps execution bounded and linear in input size.
    redactor = Redactor(extra_patterns=[r"[a-z]+"])
    text = "a" * 80_000
    started = time.perf_counter()
    out = redactor.redact(text)
    elapsed = time.perf_counter() - started
    assert out.text == REDACTED
    assert out.count == 1
    assert elapsed < 0.5


def test_pathological_builtin_inputs_finish_fast():
    redactor = Redactor()
    for sample in ("a" * 80_000, "http://" * 10_000, "a:b@" * 10_000):
        started = time.perf_counter()
        redactor.redact_text(sample)
        assert time.perf_counter() - started < 0.5
