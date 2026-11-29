"""API key file: default path and format. FAKE keys only; nothing reaches the Claude API (tests/conftest.py)."""

import os
import shutil
import subprocess
import sys

import pytest

import main
from anomaly_detection.ai_confirmation import UnavailableReviewer, key_file_path, load_api_key
from anomaly_detection.ai_confirmation import client
from anomaly_detection.ai_confirmation.client import ClaudeReviewer

FAKE = "sk-ant-api03-FAKE-test-key-0123456789abcdefABCDEF_-"
REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TEMPLATE = ("# Replace all contents with your Claude API key.\n"
            "# The claude_api_key file must contain only the key, without comments.\n"
            "# Never commit the real key to Git.")


def write(tmp_path, text, name="claude_api_key"):
    path = tmp_path / name
    path.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)
    return str(path)


# --- default path ---------------------------------------------------------------------------------------

def test_default_is_config_claude_api_key_in_this_repository(monkeypatch):
    monkeypatch.delenv(client.KEY_FILE_ENV, raising=False)
    assert client.DEFAULT_KEY_FILE == os.path.join(REPO, "config", "claude_api_key")
    assert key_file_path() == client.DEFAULT_KEY_FILE
    assert "anomaly_model" not in client.DEFAULT_KEY_FILE


def test_cli_then_env_then_default(monkeypatch, tmp_path):
    monkeypatch.setenv(client.KEY_FILE_ENV, str(tmp_path / "env_key"))
    assert key_file_path(str(tmp_path / "cli_key")) == str(tmp_path / "cli_key")
    assert key_file_path() == str(tmp_path / "env_key")
    monkeypatch.delenv(client.KEY_FILE_ENV)
    assert key_file_path() == client.DEFAULT_KEY_FILE


def test_default_follows_the_checkout_not_the_working_directory(tmp_path):
    """A copy of the package elsewhere (another device / checkout), imported from an unrelated cwd, reads its
    own config/claude_api_key."""
    other = tmp_path / "deployed" / "anomaly_detection_repo"
    for package in ("anomaly_detection", "temporal"):
        shutil.copytree(os.path.join(REPO, package), other / package,
                        ignore=shutil.ignore_patterns("__pycache__"))
    (other / "config").mkdir()
    (other / "config" / "claude_api_key").write_text("# deployed key\n" + FAKE + "\n")
    cwd = tmp_path / "somewhere_else"
    cwd.mkdir()
    code = ("import sys; sys.path.insert(0, sys.argv[1]);"
            "from anomaly_detection.ai_confirmation import client as c;"
            "key, problem = c.load_api_key(c.key_file_path());"
            "print(c.DEFAULT_KEY_FILE); print(key == sys.argv[2], problem)")
    env = {k: v for k, v in os.environ.items() if k != client.KEY_FILE_ENV}
    out = subprocess.run([sys.executable, "-c", code, str(other), FAKE], cwd=cwd, env=env,
                         capture_output=True, text=True, check=True).stdout.splitlines()
    assert out == [str(other / "config" / "claude_api_key"), "True None"]


# --- format ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    FAKE,
    FAKE + "\n",
    "# comment\n\n" + FAKE + "\n\n# trailing comment\n",
    "   # indented comment\n   " + FAKE + "   \n",
    TEMPLATE + "\n" + FAKE + "\n",                         # the tracked template with the key added
    "\r\n# windows\r\n" + FAKE + "\r\n",
    b"\xef\xbb\xbf" + FAKE.encode() + b"\n",               # UTF-8 BOM
])
def test_one_key_line_among_comments_and_blank_lines(tmp_path, text):
    assert load_api_key(write(tmp_path, text)) == (FAKE, None)


@pytest.mark.parametrize("text, problem", [
    ("", "key file is empty"),
    ("\n  \n\n", "key file is empty"),
    (TEMPLATE, "key file has only comments"),               # the tracked template as is
    ("# a\n#" + FAKE + "\n", "key file has only comments"),  # commented-out key
    (FAKE + "\n" + FAKE + "x\n", "2 non-comment lines"),
    ("ANTHROPIC_API_KEY=" + FAKE + "\nother\n", "2 non-comment lines"),
    (FAKE + "  # my key\n", "contains whitespace"),
    ("Bearer " + FAKE + "\n", "contains whitespace"),
    (FAKE + "é\n", "non-ASCII or control"),
    (b"\xff\xfe" + FAKE.encode(), "not UTF-8"),
])
def test_bad_files_are_reported_without_their_content(tmp_path, text, problem):
    key, reason = load_api_key(write(tmp_path, text))
    assert key is None and problem in reason
    assert FAKE not in reason and "FAKE" not in reason


def test_missing_file_and_directory(tmp_path):
    assert load_api_key(str(tmp_path / "nope")) == (None, "key file not found")
    assert load_api_key(str(tmp_path)) == (None, "key file path is a directory")


# --- start-up behaviour ---------------------------------------------------------------------------------

def test_bad_key_file_keeps_detection_running_without_api_requests(tmp_path, capsys):
    path = write(tmp_path, TEMPLATE)
    reviewer = main.default_reviewer(path)
    out = capsys.readouterr().out
    assert isinstance(reviewer, UnavailableReviewer)          # fails every review locally: nothing is sent
    assert "local configuration problem: key file has only comments" in out and path in out
    assert "Rule-based detection and publishing continue" in out


def test_good_fake_key_builds_the_reviewer_and_is_never_printed(tmp_path, capsys):
    reviewer = main.default_reviewer(write(tmp_path, "# fake\n" + FAKE + "\n"))
    assert isinstance(reviewer, ClaudeReviewer) and reviewer._client is None   # no client, no request yet
    assert FAKE not in capsys.readouterr().out
