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


def test_redact_hides_secrets_but_not_ordinary_settings():
    env = {"API_KEY": "abcdefgh", "LONG_TOKEN": "abcdefgh-more", "HOME": "/users/me", "MY_KEY": "x"}
    text = redact("abcdefgh-more and abcdefgh in /users/me x", env)
    assert text == "[hidden] and [hidden] in /users/me x"


def test_redact_hides_account_ids_in_provider_errors():
    assert redact("in organization org_01abcdefghijklmnop on", {}) == "in organization [hidden] on"


def test_a_block_cannot_be_closed_by_its_content():
    text = block("before\n````\n# heading\n")
    assert text.startswith("`````text\n") and text.endswith("\n`````")


def test_long_text_is_shortened():
    assert "3,500 more characters" in block("x" * 5000)


def test_plain_text_cannot_format_or_mention():
    text = plain("**bold** @team\n<img src=x> [a](b)")
    assert "@team" not in text and "<img" in text.replace("\\", "")
    assert "\\*\\*bold" in text and "\\<img" in text


def test_control_characters_are_removed():
    assert "\x1b" not in block("\x1b[2Jfake report")
    assert plain("a\u202eb") == "ab"


def test_terminal_text_has_no_tags_but_keeps_agent_output():
    text = for_terminal(
        "<details>\n<summary><code>a</code>: 1\\_2</summary>\n```text\n<sub>\\_\n```"
    )
    assert text == "\na: 1_2\n```text\n<sub>\\_\n```\n"
