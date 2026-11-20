"""The Claude call for one review, with errors sorted into retryable / fatal / auth.

The key is read from a file at start-up, stripped, held in memory only, and never printed: error texts
built here carry only the exception class and HTTP status, never the request, the response body or the key.
"""

import asyncio
import os
from dataclasses import dataclass

from ..evidence import evidence_payload
from . import prompt

REQUEST_TIMEOUT_SEC = 20.0
CONNECT_TIMEOUT_SEC = 5.0
# Repository root from this file's location (anomaly_detection/ai_confirmation/client.py), independent of the
# working directory and of where the repository is checked out.
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_KEY_FILE = os.path.join(REPO_ROOT, "config", "claude_api_key")
KEY_FILE_ENV = "CLAUDE_API_KEY_FILE"

RETRYABLE, FATAL, AUTH = "retryable", "fatal", "auth"


@dataclass(frozen=True)
class ReviewResult:
    outcome: str        # "confirm" | "deny" | "insufficient"
    explanation: str


class ReviewError(Exception):
    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category
        self.message = message


def key_file_path(cli_value: str | None = None) -> str:
    return cli_value or os.environ.get(KEY_FILE_ENV) or DEFAULT_KEY_FILE


def load_api_key(path: str) -> tuple:
    """(key or None, problem or None). Reads the file once; the key is never logged.

    Blank lines and lines starting with # (after leading whitespace) are ignored. Exactly one other line must
    remain: the key, with no whitespace inside and printable ASCII only. Problems name the local configuration
    issue only, never any file content.
    """
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            text = f.read()
    except FileNotFoundError:
        return None, "key file not found"
    except IsADirectoryError:
        return None, "key file path is a directory"
    except UnicodeDecodeError:
        return None, "key file is not UTF-8 text"
    except OSError as exc:
        return None, f"key file unreadable ({exc.__class__.__name__})"
    lines = [line.strip() for line in text.splitlines()]
    values = [line for line in lines if line and not line.startswith("#")]
    if not values:
        if any(lines):
            return None, "key file has only comments: add the key on its own line"
        return None, "key file is empty"
    if len(values) > 1:
        return None, f"key file has {len(values)} non-comment lines; exactly one (the key) is required"
    key = values[0]
    if any(c.isspace() for c in key):
        return None, "the key line contains whitespace (an inline comment or two values?); put only the key on it"
    if not all(0x21 <= ord(c) <= 0x7E for c in key):
        return None, "the key line contains non-ASCII or control characters"
    return key, None


def classify(exc: BaseException) -> ReviewError:
    """Map an SDK / asyncio exception to a short, key-free ReviewError."""
    import anthropic

    if isinstance(exc, ReviewError):
        return exc
    if isinstance(exc, asyncio.TimeoutError | anthropic.APITimeoutError):
        return ReviewError(RETRYABLE, f"timeout ({REQUEST_TIMEOUT_SEC:g} s)")
    if isinstance(exc, anthropic.APIConnectionError):
        return ReviewError(RETRYABLE, "network error")
    if isinstance(exc, anthropic.AuthenticationError | anthropic.PermissionDeniedError):
        return ReviewError(AUTH, f"auth/permission error (HTTP {exc.status_code})")
    if isinstance(exc, anthropic.NotFoundError):
        return ReviewError(AUTH, "model or endpoint not found (HTTP 404)")
    if isinstance(exc, anthropic.APIStatusError):
        status = exc.status_code
        if status in (408, 409, 429) or status >= 500:
            return ReviewError(RETRYABLE, f"temporary service error (HTTP {status})")
        return ReviewError(FATAL, f"request rejected (HTTP {status})")
    return ReviewError(FATAL, f"internal error ({exc.__class__.__name__})")


class ClaudeReviewer(object):
    """Async reviewer on the AI worker's event loop. One AsyncAnthropic client, SDK retries off."""

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key
        self._client = None

    def _get_client(self):
        if self._client is None:
            import anthropic
            self._client = anthropic.AsyncAnthropic(
                api_key=self._api_key, max_retries=0,
                timeout=anthropic.Timeout(REQUEST_TIMEOUT_SEC, connect=CONNECT_TIMEOUT_SEC),
            )
        return self._client

    async def review(self, evidence) -> ReviewResult:
        body = prompt.request_body(evidence.anomaly_type, evidence_payload(evidence))
        try:
            response = await self._get_client().messages.create(**body)
        except Exception as exc:
            raise classify(exc) from None
        if response.stop_reason != "end_turn":
            raise ReviewError(FATAL, f"no usable answer (stop_reason={response.stop_reason})")
        text = "".join(block.text for block in response.content if block.type == "text")
        try:
            outcome, explanation = prompt.parse_verdict(text)
        except prompt.InvalidResponse as exc:
            raise ReviewError(FATAL, f"invalid response: {exc}") from None
        return ReviewResult(outcome, explanation)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()
            self._client = None


class UnavailableReviewer(object):
    """Used when no key could be loaded: every review fails at once as an auth problem, nothing is sent."""

    def __init__(self, reason: str) -> None:
        self.reason = reason

    async def review(self, evidence) -> ReviewResult:
        raise ReviewError(AUTH, f"no API key: {self.reason}")

    async def aclose(self) -> None:
        return None
