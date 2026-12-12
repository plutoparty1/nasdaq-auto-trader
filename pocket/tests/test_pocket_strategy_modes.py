"""Pocket web toggles for ETF core mode and the Phase 1 guard."""
from __future__ import annotations

import http.client
import json
import threading
from dataclasses import dataclass
from pathlib import Path

from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.config_settings import TradingSettings
from nasdaq_auto_trader.config_storage import load_or_create_settings, save_settings
from nasdaq_auto_trader.pocket_live import LiveWebService
from nasdaq_auto_trader.pocket_policy import PocketSettings
from nasdaq_auto_trader.pocket_schedule import RecurringOperation
from nasdaq_auto_trader.strategy_config import StrategyConfig
from nasdaq_auto_trader.strategy_modes import apply_strategy_modes, save_strategy_modes
from nasdaq_auto_trader.web import PocketHTTPServer


@dataclass(frozen=True)
class _Runtime:
    app_dir: Path
    settings: TradingSettings
    config: AppConfig


class _Gate:
    def __init__(self):
        self.calls = []

    def set_submission_enabled(self, value):
        self.calls.append(value)


class _Factory:
    def __init__(self, runtime):
        self.runtime = runtime


def _connected(tmp_path: Path, *, running: bool = False, etf: bool = False, phase1: bool = False):
    app = tmp_path / "app"
    app.mkdir()
    save_settings(TradingSettings(
        ticker="AAPL", order_qty=2, max_position_qty=2, etf_core_mode_enabled=etf, phase1_guard_enabled=phase1,
    ), app / "trading_config.json")
    (app / "pocket-policy.json").write_text(
        json.dumps(PocketSettings().trading_terms()), encoding="utf-8")
    runtime = _Runtime(app, TradingSettings(ticker="QQQ"), AppConfig(strategy=StrategyConfig(
        etf_core_mode_enabled=etf, phase1_guard_enabled=phase1,
    )))
    gate = _Gate()
    controller = type("Controller", (), {})()
    controller.state = "running" if running else "paused"
    controller.trading_settings = TradingSettings()
    controller.config = AppConfig()
    controller.base_config = AppConfig()
    controller.last_results = []
    web = LiveWebService(tmp_path / "state")
    web.service = type("Service", (), {
        "status": lambda self: {"status": "paused", "submission_enabled": False,
                                "entries_enabled": False, "entry_blockers": []},
    })()
    web.service.runtime = runtime
    web.service.factory = _Factory(runtime)
    web.service.gate = gate
    web.service.controller = controller
    web.schedule = RecurringOperation(tmp_path / "consent.json", object())
    web.schedule.arm({"account": "isolated"})
    return web, gate


def test_defaults_are_off_and_round_trip(tmp_path: Path):
    path = tmp_path / "trading_config.json"
    save_settings(TradingSettings(ticker="MSFT"), path)
    updated, changed = save_strategy_modes(path, {
        "etf_core_mode_enabled": True,
        "phase1_guard_enabled": False,
    })
    assert changed is True
    loaded = load_or_create_settings(path)
    assert loaded.ticker == "MSFT"
    assert loaded.etf_core_mode_enabled is True
    assert loaded.phase1_guard_enabled is False
    assert TradingSettings().etf_core_mode_enabled is False
    assert TradingSettings().phase1_guard_enabled is False
    same, changed_again = save_strategy_modes(path, {"etf_core_mode_enabled": True})
    assert changed_again is False
    assert same.etf_core_mode_enabled is True


def test_apply_replaces_frozen_runtime_flags():
    runtime = _Runtime(Path("."), TradingSettings(), AppConfig())
    updated = apply_strategy_modes(runtime, TradingSettings(etf_core_mode_enabled=True, phase1_guard_enabled=True))
    assert updated is not runtime
    assert updated.config.strategy.etf_core_mode_enabled is True
    assert updated.config.strategy.phase1_guard_enabled is True
    assert runtime.config.strategy.etf_core_mode_enabled is False


def test_disconnected_status_stays_off(tmp_path: Path):
    web = LiveWebService(tmp_path)
    modes = web.strategy_modes()
    assert modes["connected"] is False
    assert modes["etf_core_mode_enabled"] is False
    assert modes["phase1_guard_enabled"] is False
    assert modes["active_etf_core_mode"] is False
    assert modes["active_phase1_guard"] is False
    assert modes["persisted"] is False
    assert modes["reapproval_required"] is True
    assert web.status()["strategy_modes"]["storage"] == "trading_config.json"
    try:
        web.configure_strategy_modes({"etf_core_mode_enabled": True})
    except ValueError as exc:
        assert "trading_config.json" in str(exc)
    else:
        raise AssertionError("disconnected toggle must be rejected")


def test_toggle_persists_updates_engine_and_revokes_live_approval(tmp_path: Path):
    web, gate = _connected(tmp_path)
    state = web.configure_strategy_modes({"etf_core_mode_enabled": True, "phase1_guard_enabled": True})
    loaded = load_or_create_settings(tmp_path / "app" / "trading_config.json")
    assert loaded.ticker == "AAPL"
    assert loaded.order_qty == 2
    assert loaded.max_position_qty == 2
    assert loaded.etf_core_mode_enabled is True
    assert loaded.phase1_guard_enabled is True
    assert web.service.runtime.config.strategy.etf_core_mode_enabled is True
    assert web.service.runtime.config.strategy.phase1_guard_enabled is True
    assert web.service.runtime.settings.etf_core_mode_enabled is True
    assert web.service.factory.runtime is web.service.runtime
    assert web.service.controller.trading_settings.etf_core_mode_enabled is True
    assert web.service.controller.config.strategy.phase1_guard_enabled is True
    assert web.service.controller.base_config.strategy.etf_core_mode_enabled is True
    assert gate.calls == [False]
    assert web.schedule.status()["enabled"] is False
    assert web.schedule.last_revoke_reason == "settings_changed"
    assert state["strategy_modes"]["active_etf_core_mode"] is True
    assert state["strategy_modes"]["active_phase1_guard"] is True
    assert "엔진" in state["strategy_modes"]["message"]
    assert state["on"] is False


def test_running_session_rejects_toggle_without_writing(tmp_path: Path):
    web, gate = _connected(tmp_path, running=True)
    before = (tmp_path / "app" / "trading_config.json").read_bytes()
    try:
        web.configure_strategy_modes({"phase1_guard_enabled": True})
    except ValueError as exc:
        assert "실거래를 끈 뒤" in str(exc)
    else:
        raise AssertionError("live session must reject strategy changes")
    assert (tmp_path / "app" / "trading_config.json").read_bytes() == before
    assert gate.calls == []
    assert web.schedule.status()["enabled"] is True
    assert web.service.runtime.config.strategy.phase1_guard_enabled is False


def test_unchanged_toggle_keeps_consent(tmp_path: Path):
    web, gate = _connected(tmp_path, etf=True)
    web.configure_strategy_modes({"etf_core_mode_enabled": True})
    assert gate.calls == []
    assert web.schedule.status()["enabled"] is True


def test_invalid_payloads_are_rejected(tmp_path: Path):
    web, _gate = _connected(tmp_path)
    for payload in ({}, {"budget_krw": 1}, {"etf_core_mode_enabled": "true"}, {"phase1_guard_enabled": 1}):
        try:
            web.configure_strategy_modes(payload)
        except ValueError:
            continue
        raise AssertionError(payload)


def test_http_get_post_and_rendered_labels(tmp_path: Path):
    web, _gate = _connected(tmp_path)
    server = PocketHTTPServer(("127.0.0.1", 0), web)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host = "127.0.0.1"
    port = server.server_address[1]

    def call(method, path, data=None, headers=None):
        connection = http.client.HTTPConnection(host, port)
        body = json.dumps(data).encode() if data is not None else None
        connection.request(method, path, body, headers or {})
        response = connection.getresponse()
        result = (response.status, response.read())
        connection.close()
        return result

    headers = {
        "Host": f"127.0.0.1:{port}",
        "Content-Type": "application/json",
        "X-Pocket-Token": server.token,
    }
    try:
        page = call("GET", "/")
        script = call("GET", "/app.js")
        styles = call("GET", "/styles.css")
        current = call("GET", "/api/strategy-modes")
        denied = call("POST", "/api/strategy-modes", {"etf_core_mode_enabled": True})
        invalid = call("POST", "/api/strategy-modes", {"etf_core_mode_enabled": "yes"}, headers)
        saved = call("POST", "/api/strategy-modes", {
            "etf_core_mode_enabled": True,
            "phase1_guard_enabled": False,
        }, headers)
    finally:
        server.shutdown()
        server.server_close()

    assert page[0] == 200 and b"app.js" in page[1]
    rendered = script[1].decode("utf-8")
    assert 'id="strategy-modes-form"' in rendered
    assert "ETF 코어 모드 (SPYM 저회전 보유)" in rendered
    assert "Phase 1 출혈 차단 필터" in rendered
    assert "/api/strategy-modes" in rendered
    assert b".mode-row" in styles[1]
    body = json.loads(current[1])
    assert current[0] == 200
    assert body["etf_core_mode_enabled"] is False
    assert body["phase1_guard_enabled"] is False
    assert body["active_etf_core_mode"] is False
    assert denied[0] == 403
    assert invalid[0] == 400
    stored = json.loads(saved[1])
    assert saved[0] == 200
    assert stored["strategy_modes"]["etf_core_mode_enabled"] is True
    assert stored["strategy_modes"]["phase1_guard_enabled"] is False
    assert stored["strategy_modes"]["active_etf_core_mode"] is True
    assert stored["strategy_modes"]["active_phase1_guard"] is False
    reloaded = load_or_create_settings(tmp_path / "app" / "trading_config.json")
    assert reloaded.etf_core_mode_enabled is True
    assert reloaded.phase1_guard_enabled is False
    assert reloaded.ticker == "AAPL"


def test_web_modules_do_not_import_tkinter():
    import os
    import subprocess
    import sys

    pocket = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(pocket)
    code = (
        "import sys\n"
        "import nasdaq_auto_trader.web\n"
        "import nasdaq_auto_trader.pocket_live\n"
        "import nasdaq_auto_trader.strategy_modes\n"
        "import nasdaq_auto_trader.gui_launcher\n"
        "assert 'tkinter' not in sys.modules\n"
        "source = open(nasdaq_auto_trader.gui_launcher.__file__, encoding='utf-8').read()\n"
        "assert 'tkinter' not in source\n"
    )
    completed = subprocess.run([sys.executable, "-c", code], cwd=pocket, env=env, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
