import pytest

from arbiter import gate

SECRETS = {
    "aws_access_key": "key = AKIAABCDEFGHIJKLMNOP",
    "github_token": "token ghp_" + "a" * 36,
    "anthropic_key": "ANTHROPIC=sk-ant-api03-" + "b" * 30,
    "openai_key": "OPENAI=sk-proj-" + "c" * 30,
    "slack_token": "xoxb-1234567890-abcdef",
    "private_key": "-----BEGIN RSA PRIVATE KEY-----",
    "secret_assignment": 'password = "hunter2hunter2"',
    "email": "contact jane.doe@corp.example.com",
    "us_ssn": "ssn 123-45-6789",
    "payment_card": "card 4111 1111 1111 1111",
}


@pytest.mark.parametrize("rule,text", SECRETS.items())
def test_each_rule_fires(rule, text):
    assert rule in {f.rule for f in gate.scan(text)}


def test_anthropic_key_is_not_double_counted_as_openai():
    rules = [f.rule for f in gate.scan("sk-ant-api03-" + "x" * 30)]
    assert rules == ["anthropic_key"]


def test_clean_code_is_open():
    code = "def add(a, b):\n    return a + b\n"
    assert gate.scan(code) == []
    assert gate.sensitivity(gate.scan(code)) == "open"


def test_card_number_failing_luhn_is_ignored():
    assert gate.scan("order 4111 1111 1111 1112") == []


def test_finding_never_contains_the_secret():
    secret = "AKIAABCDEFGHIJKLMNOP"
    (finding,) = gate.scan(secret)
    assert secret not in str(finding.to_dict())
    assert finding.preview.startswith("AKIA") and "*" in finding.preview


def test_line_numbers():
    (finding,) = gate.scan("ok\nok\nssn 123-45-6789")
    assert finding.line == 3


def test_json_style_secret_key():
    assert "secret_assignment" in {f.rule for f in gate.scan('{"password": "s3cretpassw0rd"}')}
