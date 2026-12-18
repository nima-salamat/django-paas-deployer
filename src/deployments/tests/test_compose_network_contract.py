from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[3]


def _network_names(service):
    networks = service.get("networks") or ()
    return set(networks if isinstance(networks, list) else networks.keys())


def test_proxy_network_is_external_and_only_traefik_joins_the_control_plane_stack():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))

    assert compose["networks"]["proxy_net"] == {
        "name": "proxy_net",
        "external": True,
    }
    attached_services = {
        name
        for name, service in compose["services"].items()
        if "proxy_net" in _network_names(service)
    }
    assert attached_services == {"traefik"}


def test_compose_wrapper_prepares_proxy_network_for_the_selected_runtime():
    script = (ROOT / "scripts" / "compose.sh").read_text(encoding="utf-8")

    assert 'prepare_proxy_network "$@" || exit $?' in script
    assert "requires an active Docker Swarm node" in script
    assert "must be started from an active Docker Swarm manager" in script
    assert "docker network create --driver overlay --attachable proxy_net" in script
    assert "actual_scope" in script
    assert "expected_driver=bridge" not in script
    assert "docker network create --driver bridge" not in script
    assert "SWARM_ENABLED" not in script
    assert "actual_scope" in script
    assert "docker network inspect --format '{{.Attachable}}' proxy_net" in script


def test_runtime_log_network_driver_matches_selected_runtime():
    script = (ROOT / "scripts" / "compose.sh").read_text(encoding="utf-8")
    selection = script.split("prepare_runtime_log_ingestion() {", 1)[1].split(
        "# Read-only/lifecycle commands", 1
    )[0]

    assert "active Docker Swarm manager" in selection
    assert "docker network create --driver overlay --attachable --internal" in selection
    assert "runtime_mode=" not in selection
    assert "bridge" not in selection


def test_dotenv_reader_strips_quotes_before_exporting_secret_values():
    script = (ROOT / "scripts" / "compose.sh").read_text(encoding="utf-8")

    assert "substr(value, 1, 1)" in script
    assert "substr(value, length(value), 1)" in script

def test_single_node_fluent_bit_uses_host_loopback_instead_of_overlay_dns():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    collector = compose["services"]["log-collector"]
    web = compose["services"]["web"]

    assert collector["network_mode"] == "host"
    assert "networks" not in collector
    assert collector["environment"]["LOG_INGEST_HOST"] == "127.0.0.1"
    assert collector["environment"]["LOG_INGEST_PORT"] == "8020"
    assert "127.0.0.1:8020:8000" in web["ports"]

