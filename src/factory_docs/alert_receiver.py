"""The local alert receiver, S4-18 (decision 36): Alertmanager posts its webhook here, and every
alert becomes one JSON line on stdout (`docker compose logs alert-receiver`). It stands in for
a pager or a chat channel, so nothing leaves the machine. Standard library only.

- `POST /alerts` takes an Alertmanager webhook payload (version 4: `status`, `alerts` with
  `labels`, `annotations`, `startsAt`, `endsAt`) and answers 200.
- stdout: per alert, the time received, firing or resolved, the alert name, severity, summary,
  description, and the start and end times. No other field of the payload is printed.
- `ALERT_LOG` (default `results/alerts/alerts.jsonl`, gitignored; a volume in compose): the
  whole payload, one line per post, for a later look.
- A wrong path is 404, another method 405, a body over 1 MB 413, a body that is not a webhook
  payload 400.

Run: `python -m factory_docs.alert_receiver`; `ALERT_RECEIVER_HOST` and `ALERT_RECEIVER_PORT`
(default 127.0.0.1:9095; compose sets 0.0.0.0, and the port is not published).
"""

import json
import os
import sys
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TextIO

from factory_docs.config import ROOT

PATH = "/alerts"
MAX_BODY = 1_000_000
HOST_ENV, PORT_ENV, LOG_ENV = "ALERT_RECEIVER_HOST", "ALERT_RECEIVER_PORT", "ALERT_LOG"
DEFAULT_HOST, DEFAULT_PORT = "127.0.0.1", 9095
DEFAULT_LOG = ROOT / "results" / "alerts" / "alerts.jsonl"


def alert_lines(payload: object, received: str) -> list[dict]:
    """One line per alert of a webhook payload; ValueError when it is not one."""
    if not isinstance(payload, dict) or not isinstance(payload.get("alerts"), list):
        raise ValueError("not an Alertmanager webhook payload")
    lines = []
    for alert in payload["alerts"]:
        if not isinstance(alert, dict):
            raise ValueError("an alert is not an object")
        labels = alert.get("labels") or {}
        notes = alert.get("annotations") or {}
        lines.append(
            {
                "received": received,
                "status": alert.get("status") or payload.get("status"),
                "alertname": labels.get("alertname"),
                "severity": labels.get("severity"),
                "summary": notes.get("summary"),
                "description": notes.get("description"),
                "startsAt": alert.get("startsAt"),
                "endsAt": alert.get("endsAt"),
            }
        )
    return lines


def make_server(
    host: str, port: int, log_path: Path, out: TextIO = sys.stdout
) -> ThreadingHTTPServer:
    """The receiver bound to host:port (port 0: any free port)."""
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            if self.path != PATH:
                return self._reply(404, "not_found")
            try:
                length = int(self.headers.get("Content-Length") or "")
            except ValueError:
                return self._reply(411, "length_required")
            if length > MAX_BODY:
                return self._reply(413, "too_large")
            body = self.rfile.read(length)
            try:
                payload = json.loads(body)
                lines = alert_lines(payload, datetime.now(UTC).isoformat(timespec="seconds"))
            except ValueError:  # json.JSONDecodeError and UnicodeDecodeError are ValueErrors
                return self._reply(400, "invalid_payload")
            with lock:
                for line in lines:
                    out.write(json.dumps(line, ensure_ascii=False) + "\n")
                out.flush()
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with log_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self._reply(200, "ok")

        def _not_allowed(self) -> None:
            if self.path != PATH:
                return self._reply(404, "not_found")
            self._reply(405, "method_not_allowed")

        do_GET = do_PUT = do_DELETE = do_PATCH = _not_allowed

        def _reply(self, status: int, code: str) -> None:
            body = json.dumps({"status": code}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass  # stdout holds only alert lines

    return ThreadingHTTPServer((host, port), Handler)


def main() -> None:
    host = os.environ.get(HOST_ENV, DEFAULT_HOST)
    port = int(os.environ.get(PORT_ENV, DEFAULT_PORT))
    log_path = Path(os.environ.get(LOG_ENV) or DEFAULT_LOG)
    server = make_server(host, port, log_path)
    print(
        json.dumps({"listening": f"{host}:{port}{PATH}", "log": str(log_path)}),
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
