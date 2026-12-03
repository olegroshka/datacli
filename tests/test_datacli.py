from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("cmd2")  # datacli needs cmd2 + rich

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS = _REPO_ROOT
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import datacli  # type: ignore  # noqa: E402


def test_eodhd_plugin_command_map() -> None:
    plugin = datacli.EodhdPlugin()
    # /fetch maps to the eodhd CLI `refresh` subcommand; args pass through.
    assert plugin.build_argv("fetch", ["--fast", "--run"]) == [
        "refresh",
        "--fast",
        "--run",
    ]
    assert plugin.build_argv("status", []) == ["status"]
    assert plugin.build_argv("qc", ["--lane", "us_common"]) == [
        "qc",
        "--lane",
        "us_common",
    ]
    assert plugin.build_argv("lanes", []) == ["lanes"]


def test_eodhd_plugin_command_names() -> None:
    names = datacli.EodhdPlugin().command_names()
    assert set(names) == {
        "status",
        "fetch",
        "refresh",  # alias: shell `fetch` == CLI `refresh`, both accepted
        "qc",
        "lanes",
        "probe",
        "config",
        "describe",
        "find",
        "rows",
        "coverage",
        "sql",
        "schema",
        "reindex",
        "bars",
        "universe",
    }


def test_sources_registry() -> None:
    assert "eodhd" in datacli.SOURCES
    # macro is a first-class, operational source (peer of eodhd), not load-only.
    assert "macro" in datacli.SOURCES
    assert "macro" not in datacli.LOAD_ONLY
    # yahoo is a load-only adapter (operational plugin deferred).
    assert "yahoo" not in datacli.SOURCES
    assert "yahoo" in datacli.LOAD_ONLY


def test_macro_plugin_is_a_source() -> None:
    plugin = datacli.SOURCES["macro"]
    # the macro source exposes exactly its three verbs
    assert plugin.command_names() == ["status", "list", "fetch"]
    # and is enterable like any other source
    assert "macro" in _completions(
        datacli.DataCli().complete_source("m", "source m", 7, 8)
    )


def test_list_is_a_source_scoped_command() -> None:
    app = datacli.DataCli()
    # `list` dispatches to the current source; macro provides it, eodhd does not
    assert hasattr(app, "do_list")
    assert "list" in datacli.SOURCES["macro"].command_names()
    assert "list" not in datacli.EodhdPlugin().command_names()


def test_clear_command_exists_and_runs() -> None:
    app = datacli.DataCli()
    assert hasattr(app, "do_clear")
    app.do_clear("")  # must not raise off a TTY


def test_exit_command_signals_stop() -> None:
    app = datacli.DataCli()
    assert hasattr(app, "do_exit")
    assert app.do_exit("") is True  # returning True ends the cmd2 loop


def _completions(comps: object) -> set[str]:
    return {item.text for item in comps}  # type: ignore[attr-defined]


def test_slash_is_optional_for_execution_and_completion() -> None:
    app = datacli.DataCli()
    # the '/' shortcut resolves both forms to the same command
    assert app.statement_parser.parse("/qc us_common").command == "qc"
    assert app.statement_parser.parse("qc us_common").command == "qc"


def test_complete_qc_lane_then_dataset() -> None:
    app = datacli.DataCli()
    # first positional -> lanes (prefix filtered)
    assert _completions(app.complete_qc("us_", "qc us_", 3, 6)) == {
        "us_common",
        "us_etf",
        "us_extended",
    }
    # second positional -> datasets
    assert _completions(app.complete_qc("di", "qc us_common di", 13, 15)) == {
        "dividends"
    }


def test_complete_routes_through_slash() -> None:
    app = datacli.DataCli()
    # '/qc us_<tab>' must reach the qc completer via the '/' shortcut
    assert _completions(app.complete("us_", "/qc us_", 4, 7)) == {
        "us_common",
        "us_etf",
        "us_extended",
    }


def test_complete_status_rows_config_source() -> None:
    app = datacli.DataCli()
    assert "uk_eu" in _completions(app.complete_status("uk", "status uk", 7, 9))
    assert _completions(app.complete_rows("f", "rows VAR.OL f", 12, 13)) == {
        "fundamentals"
    }
    assert _completions(app.complete_config("s", "config s", 7, 8)) == {"set", "show"}
    assert "eodhd" in _completions(app.complete_source("e", "source e", 7, 8))


def test_complete_schedule_covers_operations_options_and_allowlist() -> None:
    from scheduler.cli import SCHEDULE_OPERATIONS

    app = datacli.DataCli()
    line = "schedule "
    top = _completions(app.complete_schedule("", line, len(line), len(line)))
    assert set(SCHEDULE_OPERATIONS) <= top
    assert {"--repo-root", "--config", "--profile-id", "--json"} <= top

    line = "schedule r"
    assert _completions(app.complete_schedule("r", line, 9, 10)) == {
        "reconcile",
        "resume",
        "run",
    }
    line = "schedule add demo -- eodhd r"
    start = line.rfind(" ") + 1
    assert _completions(app.complete_schedule("r", line, start, len(line))) == {
        "readjust",
        "refresh",
        "reindex",
    }
    line = "schedule step a"
    start = line.rfind(" ") + 1
    assert _completions(app.complete_schedule("a", line, start, len(line))) == {"add"}

    line = "schedule add demo --w"
    start = line.rfind(" ") + 1
    assert _completions(app.complete_schedule("--w", line, start, len(line))) == {
        "--wake",
        "--weekly",
    }

    line = "/schedule r"
    start = line.rfind(" ") + 1
    assert _completions(app.complete("r", line, start, len(line))) == {
        "reconcile",
        "resume",
        "run",
    }


def test_interactive_schedule_help_points_to_full_contextual_help() -> None:
    help_text = datacli.DataCli.do_schedule.__doc__ or ""
    assert "schedule OPERATION --help" in help_text
    assert "Tab completion covers every" in help_text


def test_argv_parses_string_and_arg_list() -> None:
    assert datacli.DataCli._argv("--fast --run") == ["--fast", "--run"]

    class _Stmt:
        arg_list = ["--lane", "us_etf"]

    assert datacli.DataCli._argv(_Stmt()) == ["--lane", "us_etf"]


def test_finra_plugin_is_a_source() -> None:
    # finra is a first-class, operational source (peer of eodhd and macro)
    assert "finra" in datacli.SOURCES
    assert "finra" not in datacli.LOAD_ONLY
    plugin = datacli.SOURCES["finra"]
    assert plugin.command_names() == [
        "list",
        "status",
        "fetch",
        "refresh",
        "qc",
        "probe",
    ]
    assert "finra" in _completions(
        datacli.DataCli().complete_source("f", "source f", 7, 8)
    )
    # the global shortcut exists next to `macro`
    assert hasattr(datacli.DataCli, "do_finra")
