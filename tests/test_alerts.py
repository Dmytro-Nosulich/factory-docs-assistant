"""The alert rule and the code that feeds it (S4-18), read as plain text like test_docker.py
(PyYAML is not a dependency). promtool runs the rule itself (`make test-alerts`, CI); these
tests catch a rule that names a metric, a label value or a role the service never exports,
because promtool's synthetic series would not notice."""

import re

from factory_docs.config import ROOT
from factory_docs.service.metrics import MODEL_OUTCOMES, Metrics, attempt_outcome
from tests.test_service import CONFIG

MONITORING = ROOT / "monitoring"
RULES = (MONITORING / "alerts.yml").read_text(encoding="utf-8")
TESTS = (MONITORING / "alerts.test.yml").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
EXPR = RULES.split("expr: |\n", 1)[1].split("\n        for:", 1)[0]


def registered_names() -> set[str]:
    names = set()
    for family in Metrics().registry.collect():
        names.add(f"{family.name}_total" if family.type == "counter" else family.name)
    return names


def test_there_is_one_alert_and_its_tests_and_the_readme_name_it():
    alerts = re.findall(r"^\s+- alert: (\w+)$", RULES, re.MULTILINE)
    assert alerts == ["PrimaryModelFailing"]
    tested = set(re.findall(r"alertname: (\w+)", TESTS))
    assert tested == {"PrimaryModelFailing"}
    assert "\n### Alert: the primary model is failing\n" in README
    assert "`PrimaryModelFailing`" in README


def test_the_rule_reads_only_registered_metrics():
    used = set(re.findall(r"\b(fd_[a-z_]+)\{", EXPR))
    assert used == {"fd_model_calls_total"}
    assert used <= registered_names()


def test_the_outcomes_and_roles_the_rule_names_are_the_ones_the_service_exports():
    """ok and cancelled come from attempt_outcome; the failures the alert is for (402 credit,
    429, 5xx, no response) are created at 0 by init_series, so the first one is counted."""
    assert set(re.findall(r'outcome[!=~]+"([^"]+)"', EXPR)) == {"ok|cancelled", "cancelled"}
    assert attempt_outcome({"status": "ok"}) == "ok"
    assert attempt_outcome({"status": "cancelled"}) == "cancelled"
    assert {"ok", "402", "429", "500", "502", "503", "504", "no_response"} <= set(MODEL_OUTCOMES)
    assert set(re.findall(r'role="([^"]+)"', EXPR)) == {"primary", "fallback"}


def test_init_series_creates_the_series_the_rule_divides_by():
    metrics = Metrics()
    metrics.init_series(CONFIG, ["ask", "ask_stream"])
    series = {
        (s.labels["role"], s.labels["outcome"])
        for family in metrics.registry.collect()
        if family.name == "fd_model_calls"
        for s in family.samples
        if s.name == "fd_model_calls_total"
    }
    for outcome in ("ok", "402", "429", "503", "no_response"):
        assert ("primary", outcome) in series
    assert ("fallback", "ok") in series


def test_the_numerator_survives_a_missing_role():
    """A sum over no series is empty, and empty + x is empty: each term of the numerator falls
    back to 0 (the 402 test in alerts.test.yml has no fallback series)."""
    numerator = EXPR.split("/ sum(", 1)[0]
    assert numerator.count("or vector(0)") == 2


def test_the_rule_has_the_roadmap_threshold_window_floor_and_wait():
    assert "> 0.2" in EXPR and EXPR.count("[5m]") == 4 and ">= 5" in EXPR
    assert re.search(r"^        for: 1m$", RULES, re.MULTILINE)
    assert "severity: page" in RULES
