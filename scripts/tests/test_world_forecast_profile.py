"""Render-only: the world forecast job is opt-in, closed off, and shares one folder with the backend."""
import json
import os
from pathlib import Path
import subprocess

import yaml

ROOT = Path(__file__).parents[2]
BASE = ROOT / "testnet/docker-compose.testnet.yml"
OVERLAY = ROOT / "testnet/docker-compose.world-forecast.yml"


def render(*args):
    result = subprocess.run(["docker", "compose", "--env-file", "/dev/null", "-f", str(BASE), *args,
                             "config", "--no-interpolate", "--format", "json"], capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


def active(*args):
    """The services `up` would start. Compose leaves switched-off profiles out only when it fills in the values."""
    names = ("POSTGRES_PASSWORD", "REDIS_PASSWORD", "WRFCOIN_OPERATOR_TOKEN", "WRFCOIN_CONTRIBUTOR_TOKEN", "JWT_SECRET",
             "OAUTH_STATE_SECRET", "RPC_API_KEY", "ADMIN_TOKEN", "GRAFANA_ADMIN_PASSWORD", "N8N_WEBHOOK_SECRET")
    result = subprocess.run(["docker", "compose", "--env-file", "/dev/null", "-f", str(BASE), *args, "config", "--services"],
                            capture_output=True, text=True, check=True,
                            env={"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/"), **{n: "x" for n in names}})
    return result.stdout.split()


def env(service):
    e = service["environment"]
    return dict(item.split("=", 1) for item in e) if isinstance(e, list) else e


def test_the_job_starts_only_with_the_overlay_and_the_profile():
    assert "world-forecast" not in active()
    assert "world-forecast" not in active("-f", str(OVERLAY))
    assert "world-forecast" in active("-f", str(OVERLAY), "--profile", "world-forecast")
    assert render("-f", str(OVERLAY), "--profile", "world-forecast")["services"]["world-forecast"]["profiles"] == ["world-forecast"]


def test_the_job_is_closed_off():
    config = render("-f", str(OVERLAY), "--profile", "world-forecast")
    job = config["services"]["world-forecast"]
    assert job["user"] == "1001:1001"
    assert job["read_only"] is True
    assert job["cap_drop"] == ["ALL"] and not job.get("cap_add") and not job.get("privileged")
    assert job["security_opt"] == ["no-new-privileges:true"]
    assert not job.get("ports") and not job.get("expose")
    limits = job["deploy"]["resources"]["limits"]
    assert limits["memory"] and limits["cpus"] and limits["pids"] == 64
    # Its own network, so it reaches no other service; and nothing secret is handed to it.
    assert list(job["networks"]) == ["world-forecast-egress"]
    others = {n for name, s in config["services"].items() if name != "world-forecast" for n in (s.get("networks") or {})}
    assert "world-forecast-egress" not in others
    assert set(env(job)) == {"WORLD_FORECAST_JOB_ENABLED", "WORLD_FORECAST_DIR", "WORLD_FORECAST_KEEP_FREE_GB", "NODE_OPTIONS"}
    # The image's health check (no run, or an old one) must stay.
    assert "healthcheck" not in job
    assert not job.get("depends_on")


def test_the_backend_reads_the_same_folder_and_cannot_change_it():
    services = render("-f", str(OVERLAY), "--profile", "world-forecast")["services"]
    [data] = services["world-forecast"]["volumes"]
    assert (data["type"], data["target"]) == ("volume", env(services["world-forecast"])["WORLD_FORECAST_DIR"])
    assert not data.get("read_only")
    backend = services["wrfcoin-backend"]
    [shared] = [v for v in backend["volumes"] if v["source"] == data["source"]]
    assert shared["read_only"] is True and shared["target"] == env(backend)["WORLD_FORECAST_DIR"]
    # The base compose has only the switch, off, and no folder.
    base = env(render()["services"]["wrfcoin-backend"])
    assert base["WORLD_FORECAST_ENABLED"] == "${WORLD_FORECAST_ENABLED:-false}"
    assert "WORLD_FORECAST_DIR" not in base


def test_the_alert_asks_the_backend_with_the_module_that_refuses_an_old_forecast():
    [job] = yaml.safe_load((ROOT / "testnet/prometheus-scrape.optional/world-forecast.yml").read_text())["scrape_configs"]
    [module] = job["params"]["module"]
    http = yaml.safe_load((ROOT / "testnet/blackbox.yml").read_text())["modules"][module]["http"]
    assert http["valid_status_codes"] == [200]
    assert '"old":false' in http["fail_if_body_not_matches_regexp"]
    rules = [r for g in yaml.safe_load((ROOT / "testnet/alert-rules.yml").read_text())["groups"] for r in g["rules"]]
    [rule] = [r for r in rules if r.get("alert") == "WorldForecastMissingOrOld"]
    assert f'job="{job["job_name"]}"' in rule["expr"]


def test_names_and_steps_are_documented():
    example = (ROOT / "testnet/.env.testnet.example").read_text()
    assert "# WORLD_FORECAST_ENABLED=false" in example and "# WORLD_FORECAST_KEEP_FREE_GB=5" in example
    doc = (ROOT / "testnet/WORLD_FORECAST.md").read_text()
    for name in ("WORLD_FORECAST_ENABLED", "VITE_ENABLE_WORLD_FORECAST", "WorldForecastMissingOrOld", "WORLD_FORECAST_KEEP_FREE_GB"):
        assert name in doc
