"""The deployment files (S4-11), read as plain text (PyYAML is not a dependency): what compose
starts and in what order, and what the image may not contain."""

import re

from factory_docs.config import ROOT, load_config

COMPOSE = (ROOT / "compose.yaml").read_text(encoding="utf-8")
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")
IGNORE = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()


def service(name: str) -> str:
    """The text of one service block in compose.yaml."""
    match = re.search(rf"^  {name}:\n((?:    .*\n|\n)+)", COMPOSE, re.MULTILINE)
    assert match, f"no service {name}"
    return match.group(1)


def test_compose_starts_the_six_services():
    services = re.findall(
        r"^  (\w[\w-]*):\n",
        COMPOSE.split("\nservices:\n")[1].split("\nvolumes:\n")[0],
        re.MULTILINE,
    )
    assert services == ["init", "qdrant", "redis", "api", "worker", "prometheus"]


def test_api_and_worker_wait_for_init_and_redis():
    api = service("api")
    assert "init:\n        condition: service_completed_successfully" in api
    assert "redis:\n        condition: service_healthy" in api
    assert "depends_on: *ready" in service("worker")


def test_api_and_worker_search_the_qdrant_server_and_init_runs_the_init_script():
    assert (
        "QDRANT_URL: http://qdrant:6333" in COMPOSE and "REDIS_URL: redis://redis:6379/0" in COMPOSE
    )
    assert 'command: ["sh", "scripts/docker_init.sh"]' in service("init")
    assert 'command: ["python", "-m", "factory_docs.worker"]' in service("worker")
    init_script = (ROOT / "scripts" / "docker_init.sh").read_text(encoding="utf-8")
    steps = re.findall(r"^python (scripts/\S+)", init_script, re.MULTILINE)
    assert steps == ["scripts/build_index.py", "scripts/build_registry.py", "scripts/load_index.py"]


def test_only_the_api_and_prometheus_ports_are_published_on_loopback():
    published = re.findall(r'^\s+- "(.*:\d+:\d+)"', COMPOSE, re.MULTILINE)
    assert published == ["127.0.0.1:8000:8000", "127.0.0.1:9090:9090"]  # S4-17: the Prometheus UI
    assert "ports:" not in service("worker")  # its metrics port stays on the compose network


def test_prometheus_scrapes_the_api_and_the_worker_on_their_configured_ports():
    """S4-17: monitoring/prometheus.yml names the API's port and [metrics] worker_port, the
    worker listens on every interface inside its container only, and Prometheus gets no keys."""
    scrape = (ROOT / "monitoring" / "prometheus.yml").read_text(encoding="utf-8")
    port = load_config().metrics.worker_port
    assert re.findall(r'targets: \["([^"]+)"\]', scrape) == ["api:8000", f"worker:{port}"]
    assert "metrics_path: /metrics" in scrape
    assert "METRICS_HOST: 0.0.0.0" in service("worker")
    prometheus = service("prometheus")
    assert "./monitoring/prometheus.yml:/etc/prometheus/prometheus.yml:ro" in prometheus
    assert "env_file" not in prometheus and "<<: *app" not in prometheus


def test_secrets_reach_only_api_and_worker_at_run_time():
    assert "env_file" not in service("init") and "env_file" in service("api")
    assert ".env" in IGNORE and "!.env.example" in IGNORE
    assert not re.search(r"^(COPY|ADD) .*\.env", DOCKERFILE, re.MULTILINE)


def test_the_image_runs_as_a_non_root_user():
    users = re.findall(r"^USER (\S+)", DOCKERFILE, re.MULTILINE)
    assert users == ["app"]


def test_the_image_uses_the_python_and_qdrant_versions_of_the_repo():
    python = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
    assert DOCKERFILE.startswith("# ") and f"FROM python:{python}-slim" in DOCKERFILE
    lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
    client = re.search(r'name = "qdrant-client"\nversion = "(\d+\.\d+)\.', lock).group(1)
    assert f"image: qdrant/qdrant:v{client}." in COMPOSE


def test_the_model_cache_volume_is_the_configured_cache_dir():
    assert f"models:/app/{load_config().embedding.cache_dir}" in COMPOSE
