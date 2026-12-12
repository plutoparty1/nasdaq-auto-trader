"""Credential dotenv loading stays available after the desktop window is removed."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from nasdaq_auto_trader.gui_launcher import _load_exe_env


def test_launcher_source_has_no_tkinter():
    source = Path(_load_exe_env.__code__.co_filename).read_text(encoding="utf-8")
    assert "tkinter" not in source
    assert "read_dotenv" in source


def test_exe_launcher_loads_env_next_to_dist_or_parent_without_overriding():
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        dist = root / "dist"
        dist.mkdir()
        (root / ".env").write_text(
            "KIS_APP_KEY=from-parent\nKIS_ACCOUNT_NO=12345678\nIGNORED_KEY=x\n",
            encoding="utf-8",
        )
        with patch.dict(
            os.environ,
            {"KIS_APP_KEY": "already-set", "LOCALAPPDATA": str(root / "private-appdata")},
            clear=True,
        ):
            loaded = _load_exe_env(dist)
            assert os.environ["KIS_APP_KEY"] == "already-set"
            assert os.environ["KIS_ACCOUNT_NO"] == "12345678"
            assert loaded == [root / ".env"]
            assert "IGNORED_KEY" not in os.environ


def test_exe_launcher_prefers_private_app_data_env():
    original_account = os.environ.get("KIS_ACCOUNT_NO")
    try:
        os.environ.pop("KIS_ACCOUNT_NO", None)
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            app_data = root / "AppData" / "Local"
            private_dir = app_data / "NasdaqAutoTrader"
            private_dir.mkdir(parents=True)
            private_env = private_dir / ".env"
            private_env.write_text("KIS_ACCOUNT_NO=87654321\n", encoding="utf-8")
            app_dir = root / "dist" / "NasdaqAutoTrader"
            app_dir.mkdir(parents=True)
            with patch.dict(os.environ, {"LOCALAPPDATA": str(app_data)}, clear=False):
                loaded = _load_exe_env(app_dir)
                assert loaded == [private_env]
                assert os.environ["KIS_ACCOUNT_NO"] == "87654321"
    finally:
        if original_account is None:
            os.environ.pop("KIS_ACCOUNT_NO", None)
        else:
            os.environ["KIS_ACCOUNT_NO"] = original_account
