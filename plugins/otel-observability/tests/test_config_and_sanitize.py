"""Tests for OTEL configuration parsing, inertness, and attribute sanitization."""

from __future__ import annotations

import importlib
import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any

PLUGIN_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = PLUGIN_DIR.parents[1]

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


_PKG_NAME = "_otel_observability_pkg"


def _load_plugin_module(name: str):
    if _PKG_NAME not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            _PKG_NAME,
            PLUGIN_DIR / "__init__.py",
            submodule_search_locations=[str(PLUGIN_DIR)],
        )
        assert spec is not None and spec.loader is not None
        pkg = importlib.util.module_from_spec(spec)
        sys.modules[_PKG_NAME] = pkg
        spec.loader.exec_module(pkg)
    return importlib.import_module(f"{_PKG_NAME}.{name}")


class _FakeCtx:
    def __init__(self, settings: dict[str, Any] | None = None) -> None:
        self._settings = settings or {}
        self.hooks: dict[str, Any] = {}
        self.unload_callbacks: list[Any] = []

    def get_config(self, key: str, default: Any = None) -> Any:
        return self._settings.get(key, default)

    def register_hook(self, name: str, callback: Any) -> None:
        self.hooks[name] = callback

    def on_unload(self, callback: Any) -> None:
        self.unload_callbacks.append(callback)


def test_unconfigured_register_does_not_import_opentelemetry() -> None:
    script = f"""
import importlib.util, sys
spec = importlib.util.spec_from_file_location(
    "_otel_inert_pkg",
    {str(PLUGIN_DIR / "__init__.py")!r},
    submodule_search_locations=[{str(PLUGIN_DIR)!r}],
)
mod = importlib.util.module_from_spec(spec)
sys.modules["_otel_inert_pkg"] = mod
spec.loader.exec_module(mod)
class Ctx:
    def __init__(self):
        self.hooks = {{}}
        self.unloads = []
    def get_config(self, key, default=None):
        return default
    def register_hook(self, name, cb):
        self.hooks[name] = cb
    def on_unload(self, cb):
        self.unloads.append(cb)
ctx = Ctx()
mod.register(ctx)
otel_mods = [m for m in sys.modules if m == "opentelemetry" or m.startswith("opentelemetry.")]
assert not otel_mods, f"Unexpected opentelemetry imports: {{otel_mods}}"
assert not ctx.hooks, f"Unexpected hooks registered: {{list(ctx.hooks)}}"
assert not ctx.unloads
print("INERT_OK")
"""
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(REPO_ROOT)}
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
    assert "INERT_OK" in proc.stdout


def test_sdk_disabled_and_exporters_none(monkeypatch) -> None:
    config_mod = _load_plugin_module("config")
    cfg = config_mod.load_otel_config(
        _FakeCtx(),
        env={"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318", "OTEL_SDK_DISABLED": "true"},
    )
    assert not cfg.active
    assert cfg.disabled_reason == "sdk_disabled"

    cfg_none = config_mod.load_otel_config(
        _FakeCtx(),
        env={
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
            "OTEL_TRACES_EXPORTER": "none",
            "OTEL_METRICS_EXPORTER": "none",
        },
    )
    assert not cfg_none.active
    assert cfg_none.disabled_reason == "no_active_signals"

    cfg_disabled = config_mod.load_otel_config(
        _FakeCtx({"enabled": False, "endpoint": "http://127.0.0.1:4318"}),
        env={},
    )
    assert not cfg_disabled.active
    assert cfg_disabled.disabled_reason == "config_disabled"


def test_endpoint_resolution_and_validation() -> None:
    config_mod = _load_plugin_module("config")
    cfg = config_mod.load_otel_config(
        _FakeCtx(),
        env={"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318/"},
    )
    assert cfg.active
    assert cfg.traces_endpoint == "http://127.0.0.1:4318/v1/traces"
    assert cfg.metrics_endpoint == "http://127.0.0.1:4318/v1/metrics"

    cfg_exact = config_mod.load_otel_config(
        _FakeCtx(),
        env={
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://collector.example.invalid/custom/traces",
            "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "https://collector.example.invalid/custom/metrics",
        },
    )
    assert cfg_exact.traces_endpoint == "https://collector.example.invalid/custom/traces"
    assert cfg_exact.metrics_endpoint == "https://collector.example.invalid/custom/metrics"

    cfg_idempotent = config_mod.load_otel_config(
        _FakeCtx(),
        env={"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318/v1/traces"},
    )
    assert cfg_idempotent.traces_endpoint == "http://127.0.0.1:4318/v1/traces"

    cfg_bad_scheme = config_mod.load_otel_config(
        _FakeCtx(),
        env={"OTEL_EXPORTER_OTLP_ENDPOINT": "ftp://127.0.0.1:4318"},
    )
    assert not cfg_bad_scheme.active

    cfg_bad_proto = config_mod.load_otel_config(
        _FakeCtx(),
        env={
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
            "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc",
        },
    )
    assert not cfg_bad_proto.active
    assert cfg_bad_proto.disabled_reason == "unsupported_protocol"


def test_headers_resource_attrs_overrides_and_clamps() -> None:
    config_mod = _load_plugin_module("config")
    ctx = _FakeCtx({
        "service_name": "hermes-custom",
        "max_queue_size": 999999,
        "export_timeout_ms": 10,
        "metric_export_interval_ms": 100,
    })
    cfg = config_mod.load_otel_config(
        ctx,
        env={
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
            "OTEL_EXPORTER_OTLP_HEADERS": "x-api-key=tok%20value,x-env=live",
            "OTEL_RESOURCE_ATTRIBUTES": "service.namespace=obs,secret.drop=nope,host.name=alice@example.invalid",
            "OTEL_BSP_SCHEDULE_DELAY": "1",
            "OTEL_BSP_MAX_EXPORT_BATCH_SIZE": "999999",
            "OTEL_METRIC_EXPORT_TIMEOUT": "999999",
        },
    )
    assert cfg.active
    assert cfg.service_name == "hermes-custom"
    assert cfg.headers == {"x-api-key": "tok value", "x-env": "live"}
    assert cfg.resource_attributes["service.name"] == "hermes-custom"
    assert cfg.resource_attributes["service.namespace"] == "obs"
    assert "secret.drop" not in cfg.resource_attributes
    assert "alice@example.invalid" not in cfg.resource_attributes["host.name"]
    assert cfg.bsp_max_queue_size == 65536
    assert cfg.bsp_export_timeout_ms == 500
    assert cfg.bsp_schedule_delay_ms == 500
    assert cfg.bsp_max_export_batch_size == 65536
    assert cfg.metric_export_interval_ms == 5000
    assert cfg.metric_export_timeout_ms == 30000


def test_sanitize_scrubs_secrets_and_enforces_allowlists() -> None:
    san = _load_plugin_module("sanitize")
    linux_secret_path = "/" + "home/user/private/token.json"
    macos_secret_path = "/Users/alice/private/token.json"
    dirty = {
        "hermes.note": "Bearer topsecret123 sk-1234567890abcdef1234567890 alice@example.invalid",
        "url.full": "https://user:pass@api.example.invalid/v1/chat?key=secret#frag",
        "hermes.path": linux_secret_path,
        "hermes.mac_path": macos_secret_path,
        "hermes.long": "z" * 250,
        "prompt.text": "must be dropped",
        "hermes.flag": True,
        "hermes.count": 7,
        "hermes.list": ["ok", "fine"],
        "hermes.mixed": ["ok", 1],
    }
    clean = san.sanitize_attributes(dirty, max_str_len=128)
    assert "prompt.text" not in clean
    assert "hermes.mixed" not in clean
    assert "topsecret123" not in clean["hermes.note"]
    assert "sk-1234567890abcdef1234567890" not in clean["hermes.note"]
    assert "alice@example.invalid" not in clean["hermes.note"]
    assert "pass" not in clean["url.full"]
    assert "key=secret" not in clean["url.full"]
    assert linux_secret_path not in clean["hermes.path"]
    assert macos_secret_path not in clean["hermes.mac_path"]
    assert len(clean["hermes.long"]) == 128
    assert clean["hermes.flag"] is True
    assert clean["hermes.count"] == 7
    assert clean["hermes.list"] == ["ok", "fine"]

    assert san.status_code_class(429) == "4xx"
    assert san.status_code_class(503) == "5xx"
    assert san.status_code_class(None) == "none"
    assert san.status_code_class(True) == "none"
    assert san.parse_mcp_tool("mcp__docs__search") == (True, "docs")
    assert san.parse_mcp_tool("terminal") == (False, None)
    assert san.hash_opaque_id("sess-raw").startswith("sha256:")
    assert san.hash_opaque_id("") == ""

    assert san.sanitize_error_type("rate_limit", "RateLimitError") == "rate_limit"
    assert san.sanitize_error_type("Bearer secret-xyz", "TimeoutError") == "TimeoutError"
    assert san.sanitize_error_type("sk-1234567890abcdef1234567890", "not valid prose!") == "error"

    labels = san.sanitize_metric_labels({
        "gen_ai.provider.name": "openai",
        "session_id": "raw-sid",
        "hermes.session.hash": "sha256:0000000000000000",
        "hermes.turn.id": "turn-1",
        "task_id": "task-1",
        "api_request_id": "req-1",
        "tool_call_id": "call-1",
        "prompt_id": "prompt-1",
        "error.message": "secret prose",
        "hermes.tool.is_mcp": True,
    })
    assert labels == {"gen_ai.provider.name": "openai", "hermes.tool.is_mcp": True}


def test_resource_deployment_attrs_preserved_but_dropped_on_spans() -> None:
    config_mod = _load_plugin_module("config")
    san = _load_plugin_module("sanitize")
    cfg = config_mod.load_otel_config(
        _FakeCtx(),
        env={
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
            "OTEL_RESOURCE_ATTRIBUTES": "service.namespace=him,deployment.environment.name=live,host.name=worker-a",
            "OTEL_EXPORTER_OTLP_HEADERS": "authorization=Bearer supersecret-hdr-token",
        },
    )
    assert cfg.resource_attributes["deployment.environment.name"] == "live"
    assert cfg.resource_attributes["service.namespace"] == "him"
    assert cfg.resource_attributes["host.name"] == "worker-a"
    assert "deployment.environment.name" not in san.sanitize_attributes({"deployment.environment.name": "live"})
    # P8: headers are excluded from repr(cfg)
    assert "supersecret-hdr-token" not in repr(cfg)


def test_sanitize_error_type_ignores_none_and_rejects_nonfinite_floats() -> None:
    san = _load_plugin_module("sanitize")
    assert san.sanitize_error_type("none", "CancelledError") == "CancelledError"
    assert san.sanitize_error_type("None", None) == "error"
    assert san.sanitize_error_type("  NONE ", "none") == "error"
    # P6: NaN and Inf dropped from attribute sanitization
    cleaned = san.sanitize_attributes({
        "hermes.nan": float("nan"),
        "hermes.inf": float("inf"),
        "hermes.ninf": float("-inf"),
        "hermes.ok": 1.25,
    })
    assert cleaned == {"hermes.ok": 1.25}
