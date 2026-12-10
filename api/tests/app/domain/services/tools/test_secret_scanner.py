"""P4-07 output secret scanning: deterministic redaction of model-visible tool text."""

import json
import time

import pytest

from app.domain.services.tools.secret_scanner import (
    MAX_REDACTION_SCAN_CHARS,
    REDACTION_MARKER,
    scan_and_redact,
)
from app.domain.services.tools.untrusted import (
    UNTRUSTED_END,
    UNTRUSTED_START,
    fence_untrusted_fields,
    unwrap_untrusted_text,
    wrap_untrusted_text,
)

PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEowIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo4lgOEePzNm0tRgeLezV6ffAt0gun\n"
    "VTLw7onLRnrq0/IzW7yWR7QkrmBL7jTKEn5u+qKhbwKfBstIs+bMY2Zkp18gnTxK\n"
    "-----END RSA PRIVATE KEY-----"
)
AWS_KEY = "AKIAIOSFODNN7EXAMPLE"


def test_private_key_in_shell_output_is_redacted_with_its_span():
    text = f"$ cat id_rsa\n{PEM}\n$ echo done\ndone"
    result = scan_and_redact(text)
    assert "MIIEowIBAAKCAQEA" not in result.text
    assert REDACTION_MARKER.format(kind="pem_private_key") in result.text
    assert result.text.startswith("$ cat id_rsa\n")
    assert result.text.endswith("$ echo done\ndone")
    (hit,) = result.hits
    assert hit.kind == "pem_private_key"
    assert text[hit.span[0] : hit.span[1]] == PEM


def test_truncated_private_key_is_redacted_up_to_the_value_end_only():
    # An excerpt cut inside the key: everything after BEGIN up to the closing
    # JSON quote is hidden; the JSON structure after it survives.
    payload = json.dumps({"stdout": PEM.split("-----END")[0], "returncode": 0})
    result = scan_and_redact(payload)
    assert "MIIEowIBAAKCAQEA" not in result.text
    assert json.loads(result.text)["returncode"] == 0


@pytest.mark.parametrize(
    ("text", "kind", "secret"),
    [
        (
            "Server=db;Database=app;User Id=sa;Password=Sup3rS3cret!;",
            "connection_string_password",
            "Sup3rS3cret!",
        ),
        ("redis://:hunter2hunter2@cache:6379/0", "url_password", "hunter2hunter2"),
        ("postgresql://app:pa55word@db:5432/app", "db_url_credentials", "pa55word"),
        (f"aws key {AWS_KEY} in env", "aws_access_key_id", AWS_KEY),
    ],
)
def test_connection_strings_and_credential_patterns_are_redacted(text, kind, secret):
    result = scan_and_redact(text)
    assert secret not in result.text
    assert kind in {hit.kind for hit in result.hits}


def test_connection_string_keeps_its_keys():
    result = scan_and_redact("Server=db;Password=Sup3rS3cret!;Encrypt=true")
    assert result.text == "Server=db;Password=[REDACTED:connection_string_password];Encrypt=true"


@pytest.mark.parametrize(
    "text",
    [
        "pip install scikit-learn sk-learn",
        "Use a password manager; never share the password",
        "password=<your password>",
        "https://example.com/path?page=2&token=abc",
        "commit 3f2a9c1e5b7d4f6a8c0e2b4d6f8a0c2e4b6d8f0a",
        "user@example.com",
    ],
)
def test_ordinary_text_is_not_redacted(text):
    result = scan_and_redact(text)
    assert result.text == text
    assert result.hits == ()


def test_redaction_is_deterministic_and_idempotent():
    text = f"key={AWS_KEY}\n{PEM}\npostgresql://u:p4ssw0rd@h/db"
    first = scan_and_redact(text)
    assert first == scan_and_redact(text)
    again = scan_and_redact(first.text)
    assert again.text == first.text
    assert again.hits == ()


@pytest.mark.parametrize("order", ["redact_then_fence", "fence_then_redact"])
def test_redaction_composes_with_untrusted_fence(order):
    body = f"output:\n{PEM}\npostgresql://u:p4ssw0rd@h/db\nend"
    if order == "redact_then_fence":
        text = wrap_untrusted_text(scan_and_redact(body).text)
    else:
        text = scan_and_redact(wrap_untrusted_text(body)).text
    inner, fenced = unwrap_untrusted_text(text)
    assert fenced
    assert "p4ssw0rd" not in text
    assert "MIIEowIBAAKCAQEA" not in text
    assert wrap_untrusted_text(text) == text
    assert text == wrap_untrusted_text(scan_and_redact(body).text)
    assert inner.count(REDACTION_MARKER.format(kind="pem_private_key")) == 1


def test_unterminated_key_never_consumes_the_fence_end():
    fenced = wrap_untrusted_text("-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC")
    result = scan_and_redact(fenced)
    assert result.text.endswith("\n" + UNTRUSTED_END)
    assert result.text.startswith(UNTRUSTED_START + "\n")
    assert unwrap_untrusted_text(result.text)[1]


def test_field_mode_fenced_json_stays_well_formed_after_redaction():
    payload = json.dumps(
        fence_untrusted_fields({"stdout": f"{PEM[:120]}", "returncode": 0, "stderr": "ok"}),
        ensure_ascii=False,
    )
    result = scan_and_redact(payload)
    decoded = json.loads(result.text)
    assert decoded["returncode"] == 0
    assert unwrap_untrusted_text(decoded["stdout"])[1]
    assert unwrap_untrusted_text(decoded["stderr"]) == ("ok", True)
    assert "MIIEowIBAAKCAQEA" not in result.text


def test_oversized_text_is_redacted_whole():
    result = scan_and_redact("a" * (MAX_REDACTION_SCAN_CHARS + 1))
    assert result.text == REDACTION_MARKER.format(kind="oversized")
    assert [hit.kind for hit in result.hits] == ["oversized"]


@pytest.mark.parametrize(
    "adversarial",
    [
        "-----BEGIN PRIVATE KEY-----" * 15000,
        "Password=" * 40000,
        ";password=" * 40000,
        "a://:" * 80000,
        "x" * 200000 + "://",
        "\\n" * 150000,
    ],
)
def test_scanning_is_linear_time_on_adversarial_input(adversarial):
    started = time.perf_counter()
    scan_and_redact(adversarial[:MAX_REDACTION_SCAN_CHARS])
    assert time.perf_counter() - started < 1.0


@pytest.mark.parametrize(
    "text",
    [
        "    password = get_password()",
        "pwd = os.getcwd()",
        "PWD=/home/u\nHOME=/home/u",
        "password=$DB_PASSWORD",
        "password=`cat /run/secret`",
        "password=os.environ.get(KEY)",
    ],
)
def test_code_and_environment_assignments_are_not_redacted(text):
    assert scan_and_redact(text).hits == ()


def test_ini_password_on_a_later_line_of_a_fenced_json_result_is_redacted():
    payload = json.dumps(
        fence_untrusted_fields({"content": "[db]\npassword=hunter2\nhost=db", "filepath": "a.ini"})
    )
    result = scan_and_redact(payload)
    assert "hunter2" not in result.text
    content = json.loads(result.text)["content"]
    assert "password=[REDACTED:connection_string_password]\nhost=db" in content
    assert unwrap_untrusted_text(content)[1]


def test_dsn_passwords_are_still_redacted():
    text = "Driver={ODBC};Server=db;Uid=sa;Pwd=S3cr3tValue;"
    assert scan_and_redact(text).text == (
        "Driver={ODBC};Server=db;Uid=sa;Pwd=[REDACTED:connection_string_password];"
    )


def test_unterminated_private_key_hides_the_rest_of_its_text():
    text = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\nmore output"
    result = scan_and_redact(text)
    assert result.text == "[REDACTED:pem_private_key]"
    assert result.hits[0].span == (0, len(text))


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("Server=db;User Id=sa;Password = p4ssW0rd;Encrypt=true", "p4ssW0rd"),
        ("DB_PASSWORD=hunter2\nDEBUG=1", "hunter2"),
        ("export AWS_SESSION_TOKEN=FwoGZXIvYXdzEJr\n", "FwoGZXIvYXdzEJr"),
        ('{"content": "x=1\\nAPI_SECRET=s3cr3tv4lue\\n"}', "s3cr3tv4lue"),
        ('password="hunter2"', "hunter2"),
        ("password='hunter2'", "hunter2"),
        ('{"stdout": "ok\\npassword=\\"hunter2\\"\\n"}', "hunter2"),
    ],
)
def test_dsn_env_and_quoted_password_values_are_redacted(text, secret):
    result = scan_and_redact(text)
    assert secret not in result.text.replace("[REDACTED:connection_string_password]", "")
    assert "connection_string_password" in {hit.kind for hit in result.hits}


@pytest.mark.parametrize(
    "text",
    [
        'DB_PASSWORD = os.environ["DB_PASSWORD"]',
        "DB_PASSWORD=$(cat /run/secrets/db)",
        "GITHUB_TOKEN=${{ secrets.GITHUB_TOKEN }}",
        'password="${PASS}"',
        "MAX_TOKENS=4096",
        "password=get_password()",
        '    db_password = "x"',
        "page_token = response.next_page_token",
    ],
)
def test_env_and_quoted_forms_do_not_flag_code(text):
    assert scan_and_redact(text).hits == ()
