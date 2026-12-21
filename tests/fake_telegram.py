"""A local stand-in for the Telegram Bot API (TKT-231). No test ever calls the real one.

    fake = FakeTelegram({"100": [403], "200": [(429, 2), 200]}).start()
    ... point the sender at fake.url ...
    fake.messages            [(chat_id, text), ...] of every sendMessage it accepted (answered 200)
    fake.requests            every request: {"token", "chat_id", "text", "status"}

Scripted answers are per chat id, used in order; when a chat's list is used up (or it has none) the answer is 200.
An answer is a status, or (429, retry_after). `delay` seconds are slept before every answer (a hanging Telegram).
echo_path=True makes every error description quote the request URL, token included (a worst-case receiver).

The deploy approval (TKT-232) adds getMe, getUpdates, answerCallbackQuery and editMessageText:

    fake.on_prompt = fn      called with {"chat_id", "message_id", "text", "buttons": {label: callback_data}} for
                             every accepted sendMessage that carries an inline keyboard (a test taps from here)
    fake.tap(chat_id, data, message_id=None, from_id=None, after=0)
                             queue a callback_query update, as if someone pressed a button: message_id defaults to
                             the newest message, from_id to chat_id; `after` getUpdates calls pass before it shows
    fake.push({"message": {...}})    queue any other update
    fake.on_poll = fn        called at every getUpdates before it answers (a test moves its fake clock here)
    fake.fail(method, *answers)      scripted answers for a method, used in order before the normal one: a status,
                             (429, retry_after) or "drop" (the connection closes without an answer)
    fake.polls, fake.edits, fake.answers     what getUpdates, editMessageText and answerCallbackQuery were sent

getUpdates honours `offset` (updates below it are gone for good) and waits at most `poll_wait` seconds for an
update, whatever `timeout` asks for, so no test sleeps.

By hand, for QA against a throwaway server (never the live one):
    python3 tests/fake_telegram.py [PORT]      prints each message; set LESTO_TELEGRAM_API_BASE to the URL it prints
"""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DESCRIPTIONS = {400: "Bad Request: chat not found", 401: "Unauthorized",
                403: "Forbidden: bot was blocked by the user", 404: "Not Found",
                409: "Conflict: can't use getUpdates method while webhook is active; use deleteWebhook to delete "
                     "the webhook first",
                429: "Too Many Requests: retry after {retry_after}", 500: "Internal Server Error",
                502: "Bad Gateway"}
METHODS = ("sendMessage", "getMe", "getUpdates", "answerCallbackQuery", "editMessageText")


class FakeTelegram:
    def __init__(self, responses=None, delay=0.0, port=0, echo=False, echo_path=False, poll_wait=0.05):
        self.responses = {str(k): list(v) for k, v in (responses or {}).items()}
        self.delay, self.echo = delay, echo
        self.echo_path = echo_path  # error descriptions quote the request path (which holds the token)
        self.requests, self.messages = [], []
        self.method_responses = {}   # fail(): method -> scripted answers
        self.poll_wait = poll_wait
        self.on_prompt = self.on_poll = None
        self.polls, self.edits, self.answers = [], [], []
        self._updates = []           # [update, getUpdates calls still to pass before it shows]
        self._next_update = 1000
        self._lock = threading.Lock()
        self._arrived = threading.Condition(self._lock)
        self._release = threading.Event()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                fake._answer(self)

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05},
                                        daemon=True, name="fake-telegram")
        self._thread.start()
        return self

    def stop(self):
        self._release.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def script(self, chat_id, *answers):
        with self._lock:
            self.responses.setdefault(str(chat_id), []).extend(answers)

    def texts(self, chat_id=None):
        with self._lock:
            return [t for c, t in self.messages if chat_id is None or c == str(chat_id)]

    def fail(self, method, *answers):
        with self._lock:
            self.method_responses.setdefault(method, []).extend(answers)

    def push(self, update, after=0):
        """Queue an update of any type; returns its update_id."""
        with self._arrived:
            update = dict(update, update_id=self._next_update)
            self._next_update += 1
            self._updates.append([update, after])
            self._arrived.notify_all()
            return update["update_id"]

    def tap(self, chat_id, data, message_id=None, from_id=None, after=0):
        """Someone pressed an inline button: a callback_query update, with ids as numbers, as Telegram sends them."""
        if message_id is None:
            with self._lock:
                message_id = len(self.messages)
        query = {"id": f"cq{self._next_update}", "from": {"id": int(chat_id if from_id is None else from_id)},
                 "message": {"message_id": message_id, "chat": {"id": int(chat_id), "type": "private"}},
                 "chat_instance": "1", "data": data}
        return self.push({"callback_query": query}, after)

    def _get_updates(self, body):
        """The updates a getUpdates call sees: the confirmed ones (below offset) are dropped for good; if none is
        due, wait up to poll_wait for one to arrive."""
        if self.on_poll is not None:
            self.on_poll()
        offset, timeout = body.get("offset"), body.get("timeout") or 0
        with self._arrived:
            self.polls.append({"offset": offset, "timeout": timeout, "allowed_updates": body.get("allowed_updates")})
            if isinstance(offset, int):
                self._updates = [u for u in self._updates if u[0]["update_id"] >= offset]
            due = [u[0] for u in self._updates if u[1] <= 0]
            if not due and timeout:
                self._arrived.wait(min(timeout, self.poll_wait))
                due = [u[0] for u in self._updates if u[1] <= 0]
            for u in self._updates:
                u[1] -= 1
            return due

    def _answer(self, handler):
        raw = handler.rfile.read(int(handler.headers.get("Content-Length") or 0))
        parts = handler.path.strip("/").split("/")
        token = parts[0][3:] if parts and parts[0].startswith("bot") else None
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {}
        chat_id, text = str(body.get("chat_id")), body.get("text")
        method = parts[1] if len(parts) == 2 and token is not None and parts[1] in METHODS else None
        if self.delay:
            self._release.wait(self.delay)
        prompt = None
        with self._lock:
            scripted = self.method_responses.get(method) or []
            queue = self.responses.get(chat_id) or []
            answer = scripted.pop(0) if scripted else queue.pop(0) if queue and method in (None, "sendMessage") \
                else 200
            status, retry_after = answer if isinstance(answer, tuple) else (answer, None)
            if method is None:
                status = 404
            self.requests.append({"token": token, "chat_id": chat_id, "text": text, "status": status,
                                  "path": handler.path, "body": body, "method": method,
                                  "content_type": handler.headers.get("Content-Type")})
            if status == 200 and method == "sendMessage":
                self.messages.append((chat_id, text))
                result = {"message_id": len(self.messages), "chat": {"id": chat_id}}
                rows = (body.get("reply_markup") or {}).get("inline_keyboard")
                if rows:
                    prompt = {"chat_id": chat_id, "message_id": result["message_id"], "text": text,
                              "buttons": {b["text"]: b.get("callback_data") for row in rows for b in row}}
            elif status == 200 and method == "editMessageText":
                self.edits.append({"chat_id": chat_id, "message_id": body.get("message_id"), "text": text,
                                   "reply_markup": body.get("reply_markup")})
                result = {"message_id": body.get("message_id"), "chat": {"id": chat_id}, "text": text}
            elif status == 200 and method == "answerCallbackQuery":
                self.answers.append({"callback_query_id": body.get("callback_query_id"), "text": text})
                result = True
            elif status == 200 and method == "getMe":
                result = {"id": 4242, "is_bot": True, "first_name": "Fake", "username": "fake_lesto_bot"}
        if status == "drop":
            handler.close_connection = True   # no answer at all: the caller sees the connection close
            return
        if status == 200 and method == "getUpdates":
            result = self._get_updates(body)
        if prompt is not None and self.on_prompt is not None:
            self.on_prompt(prompt)
        if status == 200:
            payload = {"ok": True, "result": result}
        else:
            payload = {"ok": False, "error_code": status,
                       "description": DESCRIPTIONS.get(status, "Error").format(retry_after=retry_after)}
            if self.echo_path:
                payload["description"] += f" (POST http://127.0.0.1:{self.port}{handler.path})"
            if retry_after is not None:
                payload["parameters"] = {"retry_after": retry_after}
        if self.echo:
            print(f"[{status}] chat {chat_id}:\n{text}\n", flush=True)
        data = json.dumps(payload).encode()
        try:
            handler.send_response(status)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)
        except OSError:
            pass  # the sender gave up waiting


if __name__ == "__main__":
    fake = FakeTelegram(port=int(sys.argv[1]) if len(sys.argv) > 1 else 0, echo=True)
    print(f"fake Telegram at {fake.url}  (LESTO_TELEGRAM_API_BASE={fake.url}); Ctrl-C to stop", flush=True)
    try:
        fake.httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        fake.httpd.server_close()
