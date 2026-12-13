"""The local alert receiver (S4-18, factory_docs.alert_receiver): a real server on loopback gets
Alertmanager webhook payloads and writes one JSON line per alert, plus the raw payload to its
log file. Bad requests get the right status and write nothing."""

import http.client
import io
import json
import threading

import pytest

from factory_docs import alert_receiver
from factory_docs.alert_receiver import MAX_BODY, PATH, alert_lines, make_server

DESCRIPTION = "40% of the model calls of the last 5 minutes failed on the primary model."


def alert(status: str, ends: str = "0001-01-01T00:00:00Z") -> dict:
    """One alert as Alertmanager's webhook (version 4) sends it."""
    return {
        "status": status,
        "labels": {"alertname": "PrimaryModelFailing", "severity": "page"},
        "annotations": {
            "summary": "The primary model is failing or replaced by the fallback",
            "description": DESCRIPTION,
            "runbook": 'README.md, "Alert: the primary model is failing"',
        },
        "startsAt": "2026-12-13T10:00:00Z",
        "endsAt": ends,
        "generatorURL": "http://prometheus:9090/graph?g0.expr=...",
        "fingerprint": "6d2b1c3a",
    }


def payload(status: str, *alerts: dict) -> dict:
    return {
        "version": "4",
        "groupKey": '{}:{alertname="PrimaryModelFailing"}',
        "status": status,
        "receiver": "local-log",
        "groupLabels": {"alertname": "PrimaryModelFailing"},
        "commonLabels": {},
        "commonAnnotations": {},
        "externalURL": "http://alertmanager:9093",
        "alerts": list(alerts),
    }


@pytest.fixture
def receiver(tmp_path):
    out = io.StringIO()
    log = tmp_path / "alerts" / "alerts.jsonl"
    server = make_server("127.0.0.1", 0, log, out)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield server.server_address[1], out, log
    server.shutdown()
    server.server_close()


def send(port: int, method: str, path: str, body: bytes | None = None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request(method, path, body=body, headers=headers or {})
    response = conn.getresponse()
    reply = json.loads(response.read())
    conn.close()
    return response.status, reply


def post(port: int, body: object) -> tuple[int, dict]:
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    return send(port, "POST", PATH, data, {"Content-Type": "application/json"})


def test_a_firing_payload_prints_one_line_per_alert_and_logs_the_payload(receiver):
    port, out, log = receiver
    sent = payload("firing", alert("firing"), alert("firing"))
    assert post(port, sent) == (200, {"status": "ok"})
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    assert len(lines) == 2
    line = lines[0]
    assert set(line) == {
        "received",
        "status",
        "alertname",
        "severity",
        "summary",
        "description",
        "startsAt",
        "endsAt",
    }
    assert line["status"] == "firing" and line["alertname"] == "PrimaryModelFailing"
    assert line["severity"] == "page" and line["description"] == DESCRIPTION
    assert line["startsAt"] == "2026-12-13T10:00:00Z" and line["received"].endswith("+00:00")
    assert [json.loads(row) for row in log.read_text(encoding="utf-8").splitlines()] == [sent]


def test_a_resolved_payload_prints_resolved_with_its_end_time(receiver):
    port, out, log = receiver
    post(port, payload("firing", alert("firing")))
    post(port, payload("resolved", alert("resolved", ends="2026-12-13T10:09:00Z")))
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [line["status"] for line in lines] == ["firing", "resolved"]
    assert lines[1]["endsAt"] == "2026-12-13T10:09:00Z"
    assert len(log.read_text(encoding="utf-8").splitlines()) == 2


def test_the_printed_line_leaves_out_every_other_field(receiver):
    """Only the alert's own fields reach stdout: no generator URL, group key or fingerprint."""
    port, out, _ = receiver
    post(port, payload("firing", alert("firing")))
    text = out.getvalue()
    for field in ("generatorURL", "fingerprint", "groupKey", "runbook", "externalURL"):
        assert field not in text


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"\xff\xfe",
        json.dumps([1, 2]).encode(),
        json.dumps({"status": "firing"}).encode(),
        json.dumps({"alerts": "x"}).encode(),
        json.dumps({"alerts": [1]}).encode(),
    ],
)
def test_a_body_that_is_not_a_webhook_payload_is_400_and_writes_nothing(receiver, body):
    port, out, log = receiver
    assert post(port, body) == (400, {"status": "invalid_payload"})
    assert out.getvalue() == "" and not log.exists()


def test_other_methods_and_paths_are_refused(receiver):
    port, out, log = receiver
    assert send(port, "GET", PATH) == (405, {"status": "method_not_allowed"})
    assert send(port, "DELETE", PATH) == (405, {"status": "method_not_allowed"})
    assert send(port, "GET", "/")[0] == 404
    status, _ = send(port, "POST", "/other", b"{}", {"Content-Type": "application/json"})
    assert status == 404
    assert out.getvalue() == "" and not log.exists()


def test_a_body_over_the_limit_is_413_before_it_is_read(receiver):
    """The length is checked first, so the server never reads the body (only the header is
    sent here; sending 1 MB would only meet a closed connection)."""
    port, out, log = receiver
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.putrequest("POST", PATH)
    conn.putheader("Content-Length", str(MAX_BODY + 1))
    conn.endheaders()
    response = conn.getresponse()
    assert (response.status, json.loads(response.read())) == (413, {"status": "too_large"})
    conn.close()
    assert out.getvalue() == "" and not log.exists()


def test_a_post_with_no_length_is_411(receiver):
    port, out, _ = receiver
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.putrequest("POST", PATH)
    conn.endheaders()
    response = conn.getresponse()
    assert response.status == 411
    conn.close()
    assert out.getvalue() == ""


def test_alert_lines_takes_the_payload_status_when_an_alert_has_none():
    sent = payload("resolved", {"labels": {"alertname": "A"}})
    assert alert_lines(sent, "t")[0]["status"] == "resolved"


def test_main_reads_host_port_and_log_from_the_environment(monkeypatch, tmp_path):
    seen = {}

    class Server:
        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            seen["closed"] = True

    def fake_make_server(host, port, log_path):
        seen.update(host=host, port=port, log=log_path)
        return Server()

    monkeypatch.setattr(alert_receiver, "make_server", fake_make_server)
    monkeypatch.setenv("ALERT_RECEIVER_HOST", "0.0.0.0")
    monkeypatch.setenv("ALERT_RECEIVER_PORT", "9999")
    monkeypatch.setenv("ALERT_LOG", str(tmp_path / "a.jsonl"))
    alert_receiver.main()
    assert seen == {"host": "0.0.0.0", "port": 9999, "log": tmp_path / "a.jsonl", "closed": True}
