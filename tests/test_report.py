import pytest

from weighbridge.redact import redact
from weighbridge.report import _plain as plain
from weighbridge.report import code_block as block
from weighbridge.report import for_terminal, points


@pytest.mark.parametrize(
    ("value", "text"),
    [(0.004, "no change"), (0.01, "1 point better"), (-0.126, "13 points worse")],
)
def test_points(value, text):
    assert points(value) == text


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (-0.096, "9.6 points worse"),
        (-0.1004, "10.04 points worse"),
        (-0.1, "10 points worse"),
        (-0.0721, "7 points worse"),
        (0.1, "10 points better"),
        (-0.002, "0.2 points worse"),
        (0, "no change"),
    ],
)
def test_points_near_the_limit_show_which_side_they_are_on(value, text):
    assert points(value, limit=0.1) == text


def test_redact_hides_secrets_but_not_ordinary_settings():
    env = {
        "API_KEY": "abcdefgh",
        "LONG_TOKEN": "abcdefgh-more",
        "MY_KEY": "x",
        "HOME": "/users/maria",
        "PWD": "/users/maria/shop",
        "OLDPWD": "/users/maria",
        "GIT_AUTHOR_NAME": "Maria Lopez",
        "AUTHORIZATION": "Bearer abc",
        "BASIC_AUTH": "maria:hunter2",
    }
    text = "abcdefgh-more abcdefgh x /users/maria/shop Maria Lopez Bearer abc maria:hunter2"
    expected = "[hidden] [hidden] x /users/maria/shop Maria Lopez [hidden] [hidden]"
    assert redact(text, env) == expected


def test_redact_hides_secrets_by_any_usual_name_and_line_by_line():
    env = {
        "SLACK_WEBHOOK": "https://hooks.example/T0/B0",
        "DB_PASS": "correct-horse",
        "DEPLOY_KEY": "-----BEGIN KEY-----\nc2VjcmV0bGluZQ\n-----END KEY-----\n",
        "SAVED_TOKEN": "ends-in-a-newline\n",
    }
    text = "https://hooks.example/T0/B0 correct-horse c2VjcmV0bGluZQ ends-in-a-newline."
    assert redact(text, env) == "[hidden] [hidden] [hidden] [hidden]."


def test_redact_hides_the_login_in_any_address():
    text = "can't reach postgres://app:hunter2@db.example/shop, see https://example.com/a@b"
    expected = "can't reach postgres://[hidden]@db.example/shop, see https://example.com/a@b"
    assert redact(text, {}) == expected


def test_redact_hides_account_ids_in_provider_errors():
    assert redact("in organization org_01abcdefghijklmnop on", {}) == "in organization [hidden] on"


def test_a_block_cannot_be_closed_by_its_content():
    text = block("before\n````\n# heading\n")
    assert text.startswith("`````text\n") and text.endswith("\n`````")


def test_long_text_is_shortened():
    assert "3,500 more characters" in block("x" * 5000)


def test_plain_text_cannot_format_or_mention():
    text = plain("**bold** @team\n<img src=x> [a](b) &commat;team")
    assert "@team" not in text and "<img" in text.replace("\\", "")
    assert "\\&commat;" in text
    assert "\\*\\*bold" in text and "\\<img" in text


def test_control_characters_are_removed():
    assert "\x1b" not in block("\x1b[2Jfake report")
    assert plain("a\u202eb") == "ab"


def test_terminal_text_has_no_tags_but_keeps_agent_output():
    text = for_terminal(
        "<details>\n<summary><code>a</code>: 1\\_2</summary>\n**So:** 2\\*\\*3\n"
        "```text\n<sub>\\_ **\n```"
    )
    assert text == "\na: 1_2\nSo: 2**3\n```text\n<sub>\\_ **\n```\n"
