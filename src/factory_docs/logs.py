"""JSON logs with the request's trace ID, S4-16 (decision 36).

`JsonFormatter` writes each record as one JSON line: time (UTC), level, logger, message, the
trace ID of the request the line was logged in, and the traceback when there is one. The trace ID
comes from factory_docs.tracing, which the service's middleware and the worker set per request,
so a log line can be found from the `X-Trace-Id` of a reply and the other way round (a line
logged outside a request has `null`). The record's message is not changed: the existing
`trace_id=...` text in it stays.

`logging.json` (repo root) is the dictConfig that uses it: `make serve` and the image pass it to
uvicorn (`--log-config`), and the worker loads it with `configure`. It sets the `factory_docs`
and uvicorn loggers to INFO, so the service's INFO lines show (they did not under plain uvicorn,
S4-12), and leaves other libraries at WARNING. It is not applied by `create_app`, so the tests'
log capture is unchanged.
"""

import json
import logging
import logging.config
from datetime import UTC, datetime
from pathlib import Path

from factory_docs.config import ROOT
from factory_docs.tracing import current_trace_id

LOGGING_CONFIG = ROOT / "logging.json"


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "trace_id": getattr(record, "trace_id", None) or current_trace_id(),
        }
        if record.exc_info:
            line["exc"] = self.formatException(record.exc_info)
        return json.dumps(line, ensure_ascii=False)


def configure(path: Path = LOGGING_CONFIG) -> None:
    """Apply the JSON logging config (the worker; uvicorn reads the file itself)."""
    logging.config.dictConfig(json.loads(path.read_text(encoding="utf-8")))
