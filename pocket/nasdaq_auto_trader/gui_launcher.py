"""Packaged entrypoint. The desktop window has been removed.

Diagnostics and dotenv loading stay here so the pocket web app, production
runtime, and offline checks do not depend on Tkinter. With no arguments this
starts the pocket web app when that module is installed.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from nasdaq_auto_trader.env_file import read_dotenv
from nasdaq_auto_trader.quant_data.resources import application_data_root


CLI_LAUNCH_ERRORS = (ImportError, KeyError, OSError, RuntimeError, ValueError)

DESKTOP_GUI_REMOVED = (
    "데스크톱 GUI는 제거되었습니다. 포켓 웹앱을 사용하세요: "
    "python -m nasdaq_auto_trader.web"
)


def _app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def _show_error(message: str) -> None:
    """Stderr only. Diagnostic callers assert this dialog hook is not used."""

    print(message, file=sys.stderr)


def _read_dotenv(path: Path) -> dict[str, str]:
    return read_dotenv(path)


def _load_exe_env(app_dir: Path) -> list[Path]:
    loaded_paths: list[Path] = []
    candidates = [
        application_data_root() / ".env",
        app_dir / ".env",
        app_dir.parent / ".env",
    ]
    for path in dict.fromkeys(candidates):
        values = _read_dotenv(path)
        if not values:
            continue
        for key, value in values.items():
            os.environ.setdefault(key, value)
        loaded_paths.append(path)
    return loaded_paths


def _start_web_app() -> int:
    try:
        from nasdaq_auto_trader.web import main as web_main
    except ImportError:
        _show_error(DESKTOP_GUI_REMOVED)
        return 2
    return web_main()


def run(arguments: list[str] | None = None) -> int:
    app_dir = _app_dir()
    os.chdir(app_dir)
    if str(app_dir) not in sys.path:
        sys.path.insert(0, str(app_dir))
    argv = list(sys.argv[1:] if len(sys.argv) > 1 else []) if arguments is None else list(arguments)
    if not argv:
        return _start_web_app()
    from nasdaq_auto_trader.frozen_diagnostic import (
        DiagnosticUsageError,
        parse_diagnostic_request,
        run_frozen_diagnostic,
    )

    try:
        diagnostic = parse_diagnostic_request(argv)
    except DiagnosticUsageError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if diagnostic is not None:
        try:
            return run_frozen_diagnostic(
                diagnostic.output_path,
                diagnostic.fixture_root,
            )
        except DiagnosticUsageError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        except CLI_LAUNCH_ERRORS as exc:
            print(str(exc), file=sys.stderr)
            return 1

    if "gui" in argv:
        _show_error(DESKTOP_GUI_REMOVED)
        return 2

    _load_exe_env(app_dir)
    from nasdaq_auto_trader.cli import main as cli_main

    try:
        return cli_main(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    except CLI_LAUNCH_ERRORS as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(run())
