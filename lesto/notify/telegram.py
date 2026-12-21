"""The Telegram sender and the bot token file (TKT-231). Stdlib only (urllib).

- load_token(path): the bot token from a private file (mode 0600, owned by the running user: the database password
  file's check, lesto.secrets.private_file_problem). None when the file is absent; TokenFileError when the file is
  exposed or doesn't hold one token. No message ever quotes the file's content.
- send(token, chat_id, text): one sendMessage, plain text (no parse_mode). The result says what the worker does
  next: ok; permanent (Telegram refused this chat: 400, 403), so the event is skipped; retry_after (429);
  token_rejected (401, 404: the token is wrong, which is nobody's chat); anything else is retried later.
  With reply_markup (an inline keyboard) the message carries buttons; message_id is the sent message's id.
- get_me, get_updates, answer_callback, edit_message (TKT-232): what the maintainer's deploy script
  needs to ask the owner for an approval and hear his tap. Only that script calls them, and only while it waits: the server never
  polls for updates and has no inbound listener. Each returns a CallResult and never raises for a failed call.

The token is part of the request URL, so the URL never leaves this module: a result's detail is Telegram's own
`description` or an exception's class name, with the token cut out of it for good measure, and redirects are not
followed.

The host is fixed (API_BASE). resolve_api_base() accepts one other form, http://127.0.0.1:<port>, for the tests'
fake receiver (LESTO_TELEGRAM_API_BASE); anything else is refused, so a setting can't send the token elsewhere.
"""
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from ..secrets import private_file_problem

API_BASE = "https://api.telegram.org"
TIMEOUT = 15
DETAIL_MAX = 300
_TOKEN = re.compile(r"[0-9]{1,20}:[A-Za-z0-9_-]{10,100}")
_LOOPBACK = re.compile(r"http://127\.0\.0\.1:[0-9]{1,5}")


class TokenFileError(Exception):
    """The token file can't be used. The message names the path and the fix, never the content."""


@dataclass(frozen=True)
class SendResult:
    ok: bool
    permanent: bool = False          # Telegram refused this chat (400, 403): skip the event
    retry_after: float = None        # 429: seconds to wait before the next send to this chat
    detail: str = ""                 # never holds the token or the request URL
    token_rejected: bool = False     # 401, 404: Telegram doesn't know the token
    message_id: int = None           # the sent message's id (ok only)


@dataclass(frozen=True)
class CallResult:
    """The answer to a call other than sendMessage (TKT-232)."""
    ok: bool
    result: object = None            # Telegram's `result` (ok only)
    status: int = None               # the HTTP status; None when no answer arrived (DNS, reset, timeout)
    detail: str = ""                 # never holds the token or the request URL
    retry_after: float = None        # 429
    token_rejected: bool = False     # 401, 404
    conflict: bool = False           # 409: a webhook is set, or someone else is polling getUpdates


def load_token(path):
    """The token in `path`, None when there is no such file. Raises TokenFileError for a file that is readable by
    others, owned by someone else, not a regular file, unreadable, or not exactly one bot token."""
    path = Path(path)
    if not path.exists():
        return None
    problem = private_file_problem(path)
    if problem:
        raise TokenFileError(problem)
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise TokenFileError(f"{path} can't be read ({type(e).__name__})") from None
    token = content[:-1] if content.endswith("\n") else content
    if not _TOKEN.fullmatch(token):
        raise TokenFileError(f"{path} doesn't hold a Telegram bot token: expected one line, <digits>:<key>, as "
                             "BotFather gives it")
    return token


def resolve_api_base(value):
    """API_BASE, or the tests' override when `value` (LESTO_TELEGRAM_API_BASE) is exactly http://127.0.0.1:<port>.
    ValueError for any other value: no user, path, query, other host or scheme."""
    value = (value or "").strip()
    if not value or value == API_BASE:
        return API_BASE
    candidate = value[:-1] if value.endswith("/") else value
    if not _LOOPBACK.fullmatch(candidate):
        raise ValueError("the Telegram API base can only be overridden with http://127.0.0.1:<port> (tests)")
    parts = urlsplit(candidate)  # belt and braces: what urllib will connect to
    if parts.hostname != "127.0.0.1" or parts.username is not None or parts.path or parts.query:
        raise ValueError("the Telegram API base can only be overridden with http://127.0.0.1:<port> (tests)")
    return candidate


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a 3xx becomes an HTTPError: the token never follows a redirect


_OPENER = urllib.request.build_opener(_NoRedirect)


def _clean(text, token):
    text = " ".join(str(text or "").split())
    if token:
        text = text.replace(token, "[token]")
    return _TOKEN.sub("[token]", text)[:DETAIL_MAX]


def _result(status, payload, header_retry, token):
    """The SendResult for an HTTP status and Telegram's JSON body (a dict, or None when it wasn't JSON)."""
    payload = payload if isinstance(payload, dict) else {}
    detail = _clean(payload.get("description") or f"HTTP {status}", token)
    if status == 200 and payload.get("ok") is True:
        return SendResult(True, detail="sent")
    if status == 429:
        return SendResult(False, retry_after=_retry_after(payload, header_retry), detail=detail)
    if status in (400, 403):
        return SendResult(False, permanent=True, detail=detail)
    if status in (401, 404):
        return SendResult(False, detail=detail, token_rejected=True)
    return SendResult(False, detail=detail)


def _retry_after(payload, header_retry):
    retry = (payload.get("parameters") or {}).get("retry_after", header_retry)
    try:
        return max(0.0, float(retry))
    except (TypeError, ValueError):
        return 1.0


def _post(token, method, body, api_base, timeout):
    """(status, payload, Retry-After header, error): one POST of JSON `body` to {api_base}/bot{token}/{method}.
    status is None when no HTTP answer arrived, and error then says why (an exception's class name, or the refusal
    of an api_base that is not Telegram). payload is the JSON body as a dict, {} when it wasn't one. Never raises."""
    try:
        base = resolve_api_base(api_base)
    except ValueError:
        return None, {}, None, "refused: not the Telegram API"
    request = urllib.request.Request(f"{base}/bot{token}/{method}", data=json.dumps(body).encode("utf-8"),
                                     method="POST", headers={"Content-Type": "application/json"})
    try:
        try:
            with _OPENER.open(request, timeout=timeout) as response:
                status, raw, retry = response.status, response.read(), response.headers.get("Retry-After")
        except urllib.error.HTTPError as e:
            with e:
                status, raw, retry = e.code, e.read(), e.headers.get("Retry-After")
    except Exception as e:  # noqa: BLE001 -- URLError, a timeout, a reset: all "try again later". The text of
        return None, {}, None, type(e).__name__  # such an error can name the URL, so only its class.
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = None
    return status, payload if isinstance(payload, dict) else {}, retry, ""


def send(token, chat_id, text, *, api_base=API_BASE, timeout=TIMEOUT, reply_markup=None):
    """POST {"chat_id", "text"} (and "reply_markup", when given) to {api_base}/bot{token}/sendMessage. Never raises
    for a failed send."""
    body = {"chat_id": str(chat_id), "text": text}
    if reply_markup is not None:
        body["reply_markup"] = reply_markup
    status, payload, retry, error = _post(token, "sendMessage", body, api_base, timeout)
    if status is None:
        return SendResult(False, detail=error)
    result = _result(status, payload, retry, token)
    sent = payload.get("result")
    message_id = sent.get("message_id") if isinstance(sent, dict) else None
    if result.ok and isinstance(message_id, int) and not isinstance(message_id, bool):
        return SendResult(True, detail="sent", message_id=message_id)
    return result


def _call(token, method, body, api_base, timeout):
    status, payload, retry, error = _post(token, method, body, api_base, timeout)
    if status is None:
        return CallResult(False, detail=error)
    detail = _clean(payload.get("description") or f"HTTP {status}", token)
    if status == 200 and payload.get("ok") is True:
        return CallResult(True, result=payload.get("result"), status=200, detail="ok")
    if status == 200:
        detail = "HTTP 200 without ok" if "description" not in payload else detail
    return CallResult(False, status=status, detail=detail,
                      retry_after=_retry_after(payload, retry) if status == 429 else None,
                      token_rejected=status in (401, 404), conflict=status == 409)


def get_me(token, *, api_base=API_BASE, timeout=TIMEOUT):
    """getMe: does Telegram know this token? result is the bot's own User object."""
    r = _call(token, "getMe", {}, api_base, timeout)
    if r.ok and not isinstance(r.result, dict):
        return CallResult(False, status=r.status, detail="unexpected answer to getMe")
    return r


def get_updates(token, offset=None, *, poll=25, allowed_updates=("callback_query",), api_base=API_BASE,
                timeout=None):
    """getUpdates as one long poll of `poll` seconds. `offset` confirms (drops) every update with a lower id.
    result is a list of Update dicts, possibly empty. conflict (409) means a webhook is set or another process is
    polling: the caller must not go on. The HTTP timeout defaults to poll + TIMEOUT."""
    body = {"timeout": int(poll), "allowed_updates": list(allowed_updates)}
    if offset is not None:
        body["offset"] = int(offset)
    r = _call(token, "getUpdates", body, api_base, int(poll) + TIMEOUT if timeout is None else timeout)
    if r.ok and not (isinstance(r.result, list) and all(isinstance(u, dict) for u in r.result)):
        return CallResult(False, status=r.status, detail="unexpected answer to getUpdates")
    return r


def answer_callback(token, callback_query_id, text=None, *, api_base=API_BASE, timeout=TIMEOUT):
    """answerCallbackQuery: stops the button's spinner on the phone; `text` shows as a short notice."""
    body = {"callback_query_id": str(callback_query_id)}
    if text:
        body["text"] = text
    return _call(token, "answerCallbackQuery", body, api_base, timeout)


def edit_message(token, chat_id, message_id, text, *, api_base=API_BASE, timeout=TIMEOUT):
    """editMessageText, plain text, with an empty inline keyboard: the message's buttons are removed."""
    body = {"chat_id": str(chat_id), "message_id": int(message_id), "text": text,
            "reply_markup": {"inline_keyboard": []}}
    return _call(token, "editMessageText", body, api_base, timeout)
