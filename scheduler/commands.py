"""Canonical allowlisted command registry and legacy CLI adapters."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Callable, Iterator, Mapping, Sequence

from .locks import LockManager, canonical_path, path_resource
from .model import (
    COMMAND_CONTRACT_VERSION,
    CommandResult,
    CommandSpec,
    ContractError,
    ResourceClaim,
    RuntimeBinding,
    digest_json,
)


class CommandValidationError(ContractError):
    pass


@dataclass(frozen=True)
class Finding:
    code: str
    message: str
    severity: str = "error"

    @property
    def fatal(self) -> bool:
        return self.severity == "error"


@dataclass(frozen=True)
class Capability:
    family: str
    verb: str
    classification: str
    mutation: bool
    network: bool
    requires_run: bool = False

    @property
    def identity(self) -> str:
        return f"{self.family} {self.verb}"


@dataclass(frozen=True)
class ValidationContext:
    repo_root: Path
    interpreter: Path
    config_path: Path | None
    environment: Mapping[str, str]

    @classmethod
    def current(
        cls,
        repo_root: Path | None = None,
        interpreter: Path | None = None,
        config_path: Path | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> "ValidationContext":
        repo = (repo_root or Path(__file__).resolve().parents[1]).resolve()
        config = config_path if config_path is not None else repo / "datacli.toml"
        return cls(
            repo_root=repo,
            interpreter=(interpreter or Path(sys.executable)).resolve(),
            config_path=config.resolve() if config else None,
            environment=dict(os.environ if environment is None else environment),
        )


@dataclass(frozen=True)
class ExecutionContext:
    validation: ValidationContext
    bindings: tuple[RuntimeBinding, ...]
    noninteractive: bool = True
    timeout_seconds: float | None = None

    def binding(self, name: str) -> RuntimeBinding:
        for binding in self.bindings:
            if binding.name == name:
                return binding
        raise KeyError(name)


@dataclass(frozen=True)
class ValidatedCommand:
    spec: CommandSpec
    bindings: tuple[RuntimeBinding, ...]


#: Lanes with daily prices and an event history: what `eodhd readjust` checks
#: (kept equal to eodhd/readjust.py eligible_lanes() by a test).
EODHD_READJUST_LANES = {"us_common", "uk_eu", "us_etf", "us_extended", "uk_eu_etf"}
EODHD_LANES = {
    "us_common",
    "uk_eu",
    "us_etf",
    "us_extended",
    "uk_domestic",
    "fr_domestic",
    "nl_domestic",
    "se_domestic",
    "no_domestic",
    "ie_domestic",
    "de_domestic",
    "index_ref",
    "uk_eu_etf",
    "uk_eu_index_ref",
    "news",
    "intraday",
}
EODHD_KINDS = {
    "prices",
    "dividends",
    "splits",
    "fundamentals",
    "news",
    "news_daily",
    "issuer_map",
    "news_issuer_daily",
    "bars_1m",
}

CAPABILITIES = (
    Capability("eodhd", "refresh", "CORE", True, True, True),
    Capability("eodhd", "reindex", "CORE", True, False),
    Capability("eodhd", "fix-prices", "OPTIONAL", True, True, True),
    Capability("eodhd", "readjust", "OPTIONAL", True, True, True),
    Capability("sync", "push", "CORE", True, True, True),
    Capability("eodhd", "status", "OPTIONAL", False, False),
    Capability("eodhd", "qc", "OPTIONAL", False, False),
    Capability("macro", "fetch", "OPTIONAL", True, True, True),
    Capability("macro", "status", "OPTIONAL", False, False),
    Capability("finra", "fetch", "OPTIONAL", True, True, True),
    Capability("finra", "status", "OPTIONAL", False, False),
    Capability("finra", "qc", "OPTIONAL", False, False),
    Capability("positioning", "build", "OPTIONAL", True, False, True),
    Capability("positioning", "status", "OPTIONAL", False, False),
    Capability("positioning", "qc", "OPTIONAL", False, False),
    Capability("sec", "fetch", "OPTIONAL", True, True, True),
    Capability("sec", "status", "OPTIONAL", False, False),
    Capability("sec", "qc", "OPTIONAL", False, False),
    Capability("borrow", "fetch", "OPTIONAL", True, True, True),
    Capability("borrow", "status", "OPTIONAL", False, False),
    Capability("borrow", "qc", "OPTIONAL", False, False),
    Capability("registers", "fetch", "OPTIONAL", True, True, True),
    Capability("registers", "status", "OPTIONAL", False, False),
    Capability("registers", "qc", "OPTIONAL", False, False),
    Capability("alpaca", "fetch", "OPTIONAL", True, True, True),
    Capability("alpaca", "status", "OPTIONAL", False, False),
    Capability("alpaca", "qc", "OPTIONAL", False, False),
    Capability("linkage", "build", "OPTIONAL", True, False, True),
    Capability("linkage", "status", "OPTIONAL", False, False),
    Capability("linkage", "qc", "OPTIONAL", False, False),
    Capability("sync", "status", "OPTIONAL", False, False),
)

FINRA_DATASETS = {"short_volume", "weekly_flow", "short_interest", "fails_to_deliver"}
POSITIONING_DATASETS: tuple[str, ...] = ("short_ladder", "long_ladder", "holdings_inputs")
BORROW_COUNTRIES: tuple[str, ...] = ("usa", "germany", "france", "dutch", "british", "swedish")
FINRA_TRANSPORTS = {"cdn", "api", "sec"}
SEC_DATASETS = {"form13f", "adv"}
LINKAGE_DATASETS: tuple[str, ...] = ("etf_betas", "auction_abnormal", "auction_cospike")


def _read_config(path: Path | None) -> dict:
    if path is None or not path.exists():
        return {}
    try:
        value = tomllib.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _fingerprint_file(path: Path | None) -> str | None:
    if path is None or not path.exists():
        return None
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _has_eodhd_credential(context: ValidationContext) -> bool:
    if context.environment.get("EODHD_API_KEY", "").strip():
        return True
    if os.name == "nt":
        try:
            import winreg  # type: ignore

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
                value, _ = winreg.QueryValueEx(key, "EODHD_API_KEY")
                if str(value).strip():
                    return True
        except OSError:
            pass
    for root in (context.repo_root, context.repo_root.parent):
        for relative in (
            Path("configs/local/eodhd_api_key.txt"),
            Path("local_cache/eodhd_api_key.txt"),
        ):
            path = root / relative
            try:
                if path.is_file() and path.stat().st_size > 0:
                    return True
            except OSError:
                pass
        path = root / ".env"
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                name, separator, value = line.strip().partition("=")
                if name == "EODHD_API_KEY" and separator and value.strip(" '\""):
                    return True
        except OSError:
            pass
    return False


def _macro_provider(argv: Sequence[str]) -> str:
    for index, token in enumerate(argv):
        if token.startswith("--provider="):
            return token.partition("=")[2]
        if token == "--provider" and index + 1 < len(argv):
            return argv[index + 1]
    return "all"


def _finra_option(argv: Sequence[str], option: str, default: str) -> str:
    for index, token in enumerate(argv):
        if token.startswith(f"{option}="):
            return token.partition("=")[2]
        if token == option and index + 1 < len(argv):
            return argv[index + 1]
    return default


def _finra_transport(argv: Sequence[str]) -> str:
    return _finra_option(argv, "--transport", "cdn")


def _finra_dataset(argv: Sequence[str]) -> str:
    return _finra_option(argv, "--dataset", "short_volume")


def _finra_credentials_finding(context: ValidationContext) -> "Finding | None":
    """A finding when the Query API transport has no usable credential pair."""
    try:
        from finra.auth import Credentials, CredentialsError
    except ImportError:  # pragma: no cover - the package ships with the repo
        return None
    try:
        credentials = Credentials.from_env(context.environment)
    except CredentialsError as exc:
        return Finding("finra_credentials_invalid", str(exc))
    if credentials is None:
        return Finding(
            "finra_credentials_missing",
            "FINRA_CLIENT_ID / FINRA_API_KEY are unavailable to the scheduled user",
        )
    return None


def _sibling_root(config: dict, section: str, eodhd_root: Path) -> tuple[Path, str]:
    """``[section].data_root`` from the config, else ``<eodhd root>/../<section>``."""
    values = config.get(section, {}) if isinstance(config.get(section), dict) else {}
    value = values.get("data_root")
    if value:
        return Path(str(value)).expanduser().resolve(), "config"
    return (eodhd_root.parent / section).resolve(), "derived"


def _binding(
    name: str,
    value: str | Path,
    source: str,
    *,
    resource_id: str | None = None,
    fingerprint: str | None = None,
) -> RuntimeBinding:
    rendered = str(Path(value).resolve()) if isinstance(value, Path) else str(value)
    return RuntimeBinding(
        name=name,
        resource_id=resource_id or path_resource(rendered),
        resolved_value=rendered,
        source=source,
        fingerprint=fingerprint,
    )


def _contains_path(parent: Path, child: Path) -> bool:
    try:
        return os.path.commonpath(
            [canonical_path(parent), canonical_path(child)]
        ) == canonical_path(parent)
    except ValueError:
        return False


def _parse_known_options(
    argv: Sequence[str],
    *,
    boolean: set[str],
    scalar: set[str],
    multi: set[str] | None = None,
) -> tuple[list[str], dict[str, list[str]]]:
    multi = multi or set()
    positionals: list[str] = []
    options: dict[str, list[str]] = {}
    i = 0
    consuming_multi: str | None = None
    while i < len(argv):
        token = argv[i]
        if consuming_multi and not token.startswith("-"):
            options.setdefault(consuming_multi, []).append(token)
            i += 1
            continue
        consuming_multi = None
        if not token.startswith("-"):
            positionals.append(token)
            i += 1
            continue
        name, equals, inline = token.partition("=")
        if name in boolean:
            if equals:
                raise CommandValidationError(f"{name} does not take a value")
            options[name] = []
            i += 1
            continue
        if name in scalar or name in multi:
            values: list[str]
            if equals:
                if not inline:
                    raise CommandValidationError(f"{name} needs a value")
                values = [inline]
                i += 1
            else:
                if i + 1 >= len(argv) or argv[i + 1].startswith("-"):
                    raise CommandValidationError(f"{name} needs a value")
                values = [argv[i + 1]]
                i += 2
            options.setdefault(name, []).extend(values)
            if name in multi:
                consuming_multi = name
            continue
        raise CommandValidationError(
            f"unsupported option for scheduled command: {name}"
        )
    return positionals, options


def _reject_secret_arguments(argv: Sequence[str]) -> None:
    patterns = (
        re.compile(
            r"(?i)(?:api[-_]?key|password|secret|access[-_]?token|refresh[-_]?token)="
        ),
        re.compile(r"(?i)^bearer\s+"),
        re.compile(r"(?i)[?&](?:signature|sig|token|key)=.+"),
    )
    secret_flags = {
        "--api-key",
        "--apikey",
        "--password",
        "--token",
        "--secret",
        "--client-secret",
    }
    for token in argv:
        name = token.partition("=")[0].casefold()
        if name in secret_flags or any(pattern.search(token) for pattern in patterns):
            raise CommandValidationError(
                "secrets are not valid scheduled-command arguments; use the existing credential store"
            )


class CommandRegistry:
    def __init__(self) -> None:
        self._capabilities = {(c.family, c.verb): c for c in CAPABILITIES}

    @property
    def contract_version(self) -> str:
        return COMMAND_CONTRACT_VERSION

    def list_capabilities(self) -> tuple[Capability, ...]:
        return CAPABILITIES

    def validate(
        self,
        family: str,
        verb: str,
        argv: Sequence[str],
        context: ValidationContext,
        *,
        allow_dry_run: bool = False,
    ) -> ValidatedCommand:
        capability = self._capabilities.get((family, verb))
        if capability is None:
            raise CommandValidationError(
                f"command is not admitted for scheduling: {family} {verb}"
            )
        literal = tuple(str(arg) for arg in argv)
        if any("\x00" in arg for arg in literal):
            raise CommandValidationError("command arguments cannot contain NUL")
        _reject_secret_arguments(literal)
        self._validate_arguments(capability, literal, allow_dry_run=allow_dry_run)
        bindings, resources = self._resolve(capability, context)
        spec = CommandSpec(
            family=family,
            verb=verb,
            argv=literal,
            contract_version=self.contract_version,
            resources=resources,
            mutation=capability.mutation,
            network=capability.network,
        )
        return ValidatedCommand(spec=spec, bindings=bindings)

    def _validate_arguments(
        self, capability: Capability, argv: tuple[str, ...], *, allow_dry_run: bool
    ) -> None:
        identity = capability.identity
        options: dict[str, list[str]]
        positionals: list[str]
        if identity == "eodhd refresh":
            positionals, options = _parse_known_options(
                argv,
                boolean={
                    "--run",
                    "--fast",
                    "--with-fundamentals",
                    "--no-universe",
                    "--keep-going",
                    "--full-refresh",
                },
                scalar={"--datasets", "--days", "--to", "--limit"},
                multi={"--tickers"},
            )
            unknown = set(positionals) - EODHD_LANES
            if unknown:
                raise CommandValidationError(
                    f"unknown EODHD lane: {sorted(unknown)[0]}"
                )
            if "--days" in options:
                try:
                    if int(options["--days"][-1]) <= 0:
                        raise ValueError
                except ValueError as exc:
                    raise CommandValidationError(
                        "--days must be a positive integer"
                    ) from exc
            if "--limit" in options:
                try:
                    if int(options["--limit"][-1]) <= 0:
                        raise ValueError
                except ValueError as exc:
                    raise CommandValidationError(
                        "--limit must be a positive integer"
                    ) from exc
            if "--datasets" in options:
                kinds = {
                    item.strip()
                    for item in options["--datasets"][-1].split(",")
                    if item.strip()
                }
                unknown_kinds = kinds - EODHD_KINDS
                if unknown_kinds:
                    raise CommandValidationError(
                        f"unknown EODHD dataset kind: {sorted(unknown_kinds)[0]}"
                    )
            if "--to" in options:
                try:
                    date.fromisoformat(options["--to"][-1])
                except ValueError as exc:
                    raise CommandValidationError("--to must be an ISO date") from exc
            if "--days" in options and "--fast" not in options:
                raise CommandValidationError("--days applies only with --fast")
            if "--fast" in options and any(
                option in options
                for option in (
                    "--full-refresh",
                    "--to",
                    "--limit",
                    "--tickers",
                    "--no-universe",
                )
            ):
                raise CommandValidationError(
                    "--fast cannot be combined with targeted refresh flags"
                )
        elif identity == "eodhd reindex":
            if argv:
                raise CommandValidationError("eodhd reindex takes no arguments")
            options = {}
        elif identity == "eodhd fix-prices":
            positionals, options = _parse_known_options(
                argv,
                boolean={"--run", "--all"},
                scalar={"--days", "--tickers", "--limit"},
            )
            if positionals:
                raise CommandValidationError("eodhd fix-prices takes flags only")
            if "--all" in options and ("--days" in options or "--tickers" in options):
                raise CommandValidationError(
                    "eodhd fix-prices takes one of --all, --days, --tickers"
                )
            for flag in ("--days", "--limit"):
                if flag in options:
                    try:
                        if int(options[flag][-1]) <= 0:
                            raise ValueError
                    except ValueError as exc:
                        raise CommandValidationError(
                            f"{flag} must be a positive integer"
                        ) from exc
        elif identity == "eodhd readjust":
            positionals, options = _parse_known_options(
                argv,
                boolean={"--run"},
                scalar={"--days", "--limit"},
            )
            unknown = set(positionals) - EODHD_READJUST_LANES
            if unknown:
                raise CommandValidationError(
                    f"EODHD lane without prices and events: {sorted(unknown)[0]}"
                )
            for flag in ("--days", "--limit"):
                if flag in options:
                    try:
                        if int(options[flag][-1]) <= 0:
                            raise ValueError
                    except ValueError as exc:
                        raise CommandValidationError(
                            f"{flag} must be a positive integer"
                        ) from exc
        elif identity == "eodhd status":
            positionals, options = _parse_known_options(
                argv,
                boolean={"--deep", "--json", "--no-discovery", "--no-color", "--color"},
                scalar={"--as-of", "--stale-days"},
            )
            if len(positionals) > 1 or (
                positionals and positionals[0] not in {*EODHD_LANES, "all"}
            ):
                raise CommandValidationError(
                    "eodhd status accepts at most one known lane"
                )
        elif identity == "eodhd qc":
            positionals, options = _parse_known_options(
                argv,
                boolean={"--all", "--json", "--deep", "--no-color", "--color"},
                scalar={
                    "--since",
                    "--as-of",
                    "--stale-days",
                    "--min-history-days-for-density",
                    "--min-recent-252-rows",
                    "--min-history-density",
                    "--min-recent-volume-window",
                    "--max-zero-volume-ratio",
                    "--max-flags-per-lane",
                },
            )
            if len(positionals) > 2:
                raise CommandValidationError(
                    "eodhd qc accepts lane and optional dataset"
                )
            if positionals and positionals[0] not in {*EODHD_LANES, "all"}:
                raise CommandValidationError(f"unknown EODHD lane: {positionals[0]}")
            if len(positionals) == 2 and positionals[1] not in {
                "prices",
                "dividends",
                "splits",
            }:
                raise CommandValidationError(f"unknown QC dataset: {positionals[1]}")
        elif identity == "macro fetch":
            positionals, options = _parse_known_options(
                argv,
                boolean={"--run", "--full"},
                scalar={"--provider"},
            )
            if positionals:
                raise CommandValidationError("macro fetch takes flags only")
            provider = options.get("--provider", ["all"])[-1]
            if provider not in {"fred", "eodhd", "all"}:
                raise CommandValidationError(
                    "macro provider must be fred, eodhd or all"
                )
        elif identity == "macro status":
            if argv:
                raise CommandValidationError("macro status takes no arguments")
            options = {}
        elif identity == "finra fetch":
            positionals, options = _parse_known_options(
                argv,
                boolean={"--run", "--full", "--retry-absent"},
                scalar={
                    "--dataset",
                    "--from",
                    "--to",
                    "--limit-days",
                    "--overlap-days",
                    "--transport",
                },
            )
            if positionals:
                raise CommandValidationError("finra fetch takes flags only")
            dataset = options.get("--dataset", ["short_volume"])[-1]
            if dataset not in FINRA_DATASETS:
                raise CommandValidationError(f"unknown FINRA dataset: {dataset}")
            transport = options.get("--transport", ["cdn"])[-1]
            if transport not in FINRA_TRANSPORTS:
                raise CommandValidationError("finra transport must be cdn, api or sec")
            for option in ("--from", "--to"):
                for value in options.get(option, []):
                    try:
                        date.fromisoformat(value)
                    except ValueError as exc:
                        raise CommandValidationError(
                            f"{option} must be an ISO date"
                        ) from exc
            for option in ("--limit-days", "--overlap-days"):
                for value in options.get(option, []):
                    if not value.isdigit():
                        raise CommandValidationError(
                            f"{option} must be a non-negative integer"
                        )
        elif identity == "finra status":
            positionals, options = _parse_known_options(
                argv, boolean={"--json"}, scalar=set()
            )
            if positionals:
                raise CommandValidationError("finra status takes flags only")
        elif identity == "finra qc":
            positionals, options = _parse_known_options(
                argv, boolean=set(), scalar={"--dataset"}
            )
            if positionals:
                raise CommandValidationError("finra qc takes flags only")
            dataset = options.get("--dataset", ["short_volume"])[-1]
            if dataset not in FINRA_DATASETS:
                raise CommandValidationError(f"unknown FINRA dataset: {dataset}")
        elif identity == "positioning build":
            positionals, options = _parse_known_options(
                argv, boolean={"--run"}, scalar={"--dataset"}
            )
            if positionals:
                raise CommandValidationError("positioning build takes flags only")
            dataset = options.get("--dataset", [POSITIONING_DATASETS[0]])[-1]
            if dataset not in POSITIONING_DATASETS:
                raise CommandValidationError(f"unknown positioning dataset: {dataset}")
        elif identity == "positioning status":
            positionals, options = _parse_known_options(
                argv, boolean={"--json"}, scalar=set()
            )
            if positionals:
                raise CommandValidationError("positioning status takes flags only")
        elif identity == "positioning qc":
            positionals, options = _parse_known_options(
                argv, boolean=set(), scalar={"--dataset"}
            )
            if positionals:
                raise CommandValidationError("positioning qc takes flags only")
            dataset = options.get("--dataset", [POSITIONING_DATASETS[0]])[-1]
            if dataset not in POSITIONING_DATASETS:
                raise CommandValidationError(f"unknown positioning dataset: {dataset}")
        elif identity == "sec fetch":
            positionals, options = _parse_known_options(
                argv, boolean={"--run", "--full"}, scalar={"--limit", "--dataset"}
            )
            if positionals:
                raise CommandValidationError("sec fetch takes flags only")
            dataset = options.get("--dataset", ["form13f"])[-1]
            if dataset not in SEC_DATASETS:
                raise CommandValidationError(f"unknown SEC dataset: {dataset}")
            for value in options.get("--limit", []):
                if not value.isdigit() or int(value) < 1:
                    raise CommandValidationError("--limit must be a positive integer")
        elif identity == "sec status":
            positionals, options = _parse_known_options(
                argv, boolean={"--json"}, scalar=set()
            )
            if positionals:
                raise CommandValidationError("sec status takes flags only")
        elif identity == "sec qc":
            if argv:
                raise CommandValidationError("sec qc takes no arguments")
            options = {}
        elif identity == "borrow fetch":
            positionals, options = _parse_known_options(
                argv, boolean={"--run"}, scalar={"--country"}
            )
            if positionals:
                raise CommandValidationError("borrow fetch takes flags only")
            country = options["--country"][-1] if options.get("--country") else None
            if country is not None and country != "all" and country not in BORROW_COUNTRIES:
                raise CommandValidationError(
                    f"borrow fetch --country must be one of {', '.join(BORROW_COUNTRIES)} or all"
                )
        elif identity == "borrow status":
            positionals, options = _parse_known_options(
                argv, boolean={"--json"}, scalar=set()
            )
            if positionals:
                raise CommandValidationError("borrow status takes flags only")
        elif identity == "borrow qc":
            if argv:
                raise CommandValidationError("borrow qc takes no arguments")
            options = {}
        elif identity == "registers fetch":
            positionals, options = _parse_known_options(
                argv,
                boolean={"--run", "--holdings", "--ansp", "--wayback", "--accept-withdrawals"},
                scalar={"--market", "--from-dir"},
            )
            if positionals:
                raise CommandValidationError("registers fetch takes flags only")
            if "--wayback" in options and "--ansp" not in options:
                raise CommandValidationError("registers fetch --wayback requires --ansp")
            if "--ansp" in options and ("--market" in options or "--holdings" in options):
                raise CommandValidationError("registers fetch --ansp takes neither --market nor --holdings")
            if "--accept-withdrawals" in options and ("--holdings" in options or "--ansp" in options):
                raise CommandValidationError("registers fetch --accept-withdrawals applies to the short registers only")
            if "--from-dir" in options and "--holdings" not in options:
                raise CommandValidationError("registers fetch --from-dir needs --holdings")
            markets = options.get("--market") or []
            market = markets[-1] if markets else None
            allowed = ("nl", "de") if "--holdings" in options else ("uk", "fr", "nl", "se", "no", "ie", "de")
            if market is not None and market not in allowed:
                raise CommandValidationError(f"registers fetch --market expects one of {', '.join(allowed)}")
        elif identity == "registers status":
            positionals, options = _parse_known_options(
                argv, boolean={"--json", "--holdings"}, scalar=set()
            )
            if positionals:
                raise CommandValidationError("registers status takes flags only")
        elif identity == "registers qc":
            if argv:
                raise CommandValidationError("registers qc takes no arguments")
            options = {}
        elif identity == "alpaca fetch":
            positionals, options = _parse_known_options(
                argv, boolean={"--run", "--full"}, scalar={"--tickers", "--to"}
            )
            if positionals:
                raise CommandValidationError("alpaca fetch takes flags only")
            if options.get("--to"):
                try:
                    date.fromisoformat(options["--to"][-1])
                except ValueError as exc:
                    raise CommandValidationError("alpaca fetch --to expects YYYY-MM-DD") from exc
        elif identity == "alpaca status":
            positionals, options = _parse_known_options(
                argv, boolean={"--json"}, scalar=set()
            )
            if positionals:
                raise CommandValidationError("alpaca status takes flags only")
        elif identity == "alpaca qc":
            positionals, options = _parse_known_options(
                argv, boolean={"--crosscheck"}, scalar=set()
            )
            if positionals:
                raise CommandValidationError("alpaca qc takes flags only")
        elif identity in {"linkage build", "linkage qc"}:
            boolean = {"--run", "--full"} if identity == "linkage build" else set()
            positionals, options = _parse_known_options(
                argv, boolean=boolean, scalar={"--dataset"}
            )
            if positionals:
                raise CommandValidationError(f"{identity} takes flags only")
            chosen = options["--dataset"][-1] if options.get("--dataset") else None
            if chosen is not None and chosen not in LINKAGE_DATASETS:
                raise CommandValidationError(
                    f"{identity} --dataset must be one of {', '.join(LINKAGE_DATASETS)}"
                )
        elif identity == "linkage status":
            positionals, options = _parse_known_options(
                argv, boolean={"--json"}, scalar=set()
            )
            if positionals:
                raise CommandValidationError("linkage status takes flags only")
        elif identity in {"sync push", "sync status"}:
            allowed_boolean = {"--with-caches"}
            if identity == "sync push":
                allowed_boolean |= {"--run", "--keep-going", "--fail-fast"}
            positionals, options = _parse_known_options(
                argv, boolean=allowed_boolean, scalar=set()
            )
            if positionals:
                raise CommandValidationError(f"{identity} takes flags only")
        else:  # pragma: no cover - registry table and validator are kept together
            raise CommandValidationError(f"no validator for {identity}")
        if capability.requires_run and "--run" not in options and not allow_dry_run:
            raise CommandValidationError(
                f"scheduled mutating command requires its own --run flag: {identity}"
            )

    def _resolve(
        self, capability: Capability, context: ValidationContext
    ) -> tuple[tuple[RuntimeBinding, ...], tuple[ResourceClaim, ...]]:
        config = _read_config(context.config_path)
        env_root = context.environment.get("EODHD_DATA_ROOT")
        configured_root = (
            config.get("eodhd", {}).get("data_root")
            if isinstance(config.get("eodhd"), dict)
            else None
        )
        if env_root:
            eodhd_root, root_source = Path(env_root), "env"
        elif configured_root:
            eodhd_root, root_source = Path(str(configured_root)), "config"
        else:
            eodhd_root, root_source = (
                context.repo_root.parent / "btest" / "data" / "raw" / "eodhd",
                "default",
            )
        eodhd_root = eodhd_root.expanduser().resolve()
        bindings: list[RuntimeBinding] = []
        claims: list[ResourceClaim] = []
        if context.config_path is not None:
            config_binding = _binding(
                "config_path",
                context.config_path,
                "profile",
                fingerprint=_fingerprint_file(context.config_path),
            )
            bindings.append(config_binding)
            claims.append(ResourceClaim(config_binding.resource_id, "shared"))

        identity = capability.identity
        if capability.family in {"eodhd", "sync"}:
            root_binding = _binding("eodhd_data_root", eodhd_root, root_source)
            bindings.append(root_binding)
            mode = (
                "exclusive"
                if identity
                in {
                    "eodhd refresh",
                    "eodhd reindex",
                    "eodhd fix-prices",
                    "eodhd readjust",
                }
                else "shared"
            )
            claims.append(ResourceClaim(root_binding.resource_id, mode))

        if capability.family == "macro":
            macro_section = (
                config.get("macro", {}) if isinstance(config.get("macro"), dict) else {}
            )
            macro_value = macro_section.get("data_root")
            macro_root = (
                Path(str(macro_value)).expanduser().resolve()
                if macro_value
                else (eodhd_root.parent / "macro").resolve()
            )
            macro_binding = _binding(
                "macro_data_root", macro_root, "config" if macro_value else "derived"
            )
            bindings.append(macro_binding)
            claims.append(
                ResourceClaim(
                    macro_binding.resource_id,
                    "exclusive" if capability.mutation else "shared",
                )
            )

        if capability.family == "finra":
            finra_root, finra_source = _sibling_root(config, "finra", eodhd_root)
            finra_binding = _binding("finra_data_root", finra_root, finra_source)
            bindings.append(finra_binding)
            claims.append(
                ResourceClaim(
                    finra_binding.resource_id,
                    "exclusive" if capability.mutation else "shared",
                )
            )

        if capability.family == "sec":
            sec_root, sec_source = _sibling_root(config, "sec", eodhd_root)
            sec_binding = _binding("sec_data_root", sec_root, sec_source)
            bindings.append(sec_binding)
            claims.append(
                ResourceClaim(
                    sec_binding.resource_id,
                    "exclusive" if capability.mutation else "shared",
                )
            )

        if capability.family == "borrow":
            borrow_root, borrow_source = _sibling_root(config, "borrow", eodhd_root)
            borrow_binding = _binding("borrow_data_root", borrow_root, borrow_source)
            bindings.append(borrow_binding)
            claims.append(
                ResourceClaim(
                    borrow_binding.resource_id,
                    "exclusive" if capability.mutation else "shared",
                )
            )

        if capability.family == "registers":
            registers_root, registers_source = _sibling_root(config, "registers", eodhd_root)
            registers_binding = _binding("registers_data_root", registers_root, registers_source)
            bindings.append(registers_binding)
            claims.append(
                ResourceClaim(
                    registers_binding.resource_id,
                    "exclusive" if capability.mutation else "shared",
                )
            )

        if capability.family == "alpaca":
            # reads the eodhd intraday universe and daily spans, owns its own root
            read_binding = _binding("eodhd_data_root", eodhd_root, root_source)
            bindings.append(read_binding)
            claims.append(ResourceClaim(read_binding.resource_id, "shared"))
            alpaca_binding = _binding(
                "alpaca_data_root", *_sibling_root(config, "alpaca", eodhd_root)
            )
            bindings.append(alpaca_binding)
            claims.append(
                ResourceClaim(
                    alpaca_binding.resource_id,
                    "exclusive" if capability.mutation else "shared",
                )
            )

        if capability.family == "linkage":
            # derived from the eodhd and alpaca roots: read both, own its own
            for name, path, source in (
                ("eodhd_data_root", eodhd_root, root_source),
                ("alpaca_data_root", *_sibling_root(config, "alpaca", eodhd_root)),
            ):
                read_binding = _binding(name, path, source)
                bindings.append(read_binding)
                claims.append(ResourceClaim(read_binding.resource_id, "shared"))
            linkage_binding = _binding(
                "linkage_data_root", *_sibling_root(config, "linkage", eodhd_root)
            )
            bindings.append(linkage_binding)
            claims.append(
                ResourceClaim(
                    linkage_binding.resource_id,
                    "exclusive" if capability.mutation else "shared",
                )
            )

        if capability.family == "positioning":
            # derived from the eodhd, finra and sec roots: read all three, own its own
            for name, path, source in (
                ("eodhd_data_root", eodhd_root, root_source),
                ("finra_data_root", *_sibling_root(config, "finra", eodhd_root)),
                ("sec_data_root", *_sibling_root(config, "sec", eodhd_root)),
            ):
                read_binding = _binding(name, path, source)
                bindings.append(read_binding)
                claims.append(ResourceClaim(read_binding.resource_id, "shared"))
            positioning_binding = _binding(
                "positioning_data_root",
                *_sibling_root(config, "positioning", eodhd_root),
            )
            bindings.append(positioning_binding)
            claims.append(
                ResourceClaim(
                    positioning_binding.resource_id,
                    "exclusive" if capability.mutation else "shared",
                )
            )

        if capability.family == "sync":
            sync = (
                config.get("sync", {}) if isinstance(config.get("sync"), dict) else {}
            )
            backend = str(sync.get("backend") or "gdrive")
            if backend not in {"gdrive", "local"}:
                raise CommandValidationError(f"unknown sync backend: {backend}")
            backend_binding = RuntimeBinding(
                name="sync_backend",
                resource_id=f"sync-backend:{backend}",
                resolved_value=backend,
                source="config" if sync.get("backend") else "default",
            )
            bindings.append(backend_binding)
            manifest = eodhd_root / ".sync" / f"{backend}.json"
            manifest_binding = _binding("sync_manifest", manifest, "derived")
            bindings.append(manifest_binding)
            claims.append(
                ResourceClaim(
                    manifest_binding.resource_id,
                    "exclusive" if capability.mutation else "shared",
                )
            )
            if backend == "local":
                if not sync.get("local_dest"):
                    raise CommandValidationError(
                        "local sync backend requires [sync] local_dest"
                    )
                target = Path(str(sync["local_dest"])).expanduser().resolve()
                if _contains_path(eodhd_root, target) or _contains_path(
                    target, eodhd_root
                ):
                    raise CommandValidationError(
                        "sync source and local destination must not contain one another"
                    )
                target_binding = _binding("sync_target", target, "config")
            else:
                remote = str(sync.get("remote_root") or "datacli/eodhd").strip("/")
                target_binding = RuntimeBinding(
                    name="sync_target",
                    resource_id=f"gdrive-target:{remote.casefold()}",
                    resolved_value=f"gdrive:/{remote}",
                    source="config" if sync.get("remote_root") else "default",
                )
                token_value = sync.get("gdrive_token")
                token_path = (
                    Path(str(token_value)).expanduser().resolve()
                    if token_value
                    else (Path.home() / ".datacli" / "tokens" / "gdrive.json").resolve()
                )
                token_binding = _binding(
                    "credential_cache",
                    token_path,
                    "config" if token_value else "default",
                )
                bindings.append(token_binding)
                claims.append(
                    ResourceClaim(
                        token_binding.resource_id,
                        "exclusive" if capability.mutation else "shared",
                    )
                )
            bindings.append(target_binding)
            claims.append(
                ResourceClaim(
                    target_binding.resource_id,
                    "exclusive" if capability.mutation else "shared",
                )
            )

        merged: dict[str, ResourceClaim] = {}
        for claim in claims:
            prior = merged.get(claim.resource_id)
            if prior is None or claim.mode == "exclusive":
                merged[claim.resource_id] = claim
        return tuple(bindings), tuple(
            sorted(merged.values(), key=lambda x: x.resource_id)
        )

    def resolve_workflow_bindings(
        self, commands: Sequence[CommandSpec], context: ValidationContext
    ) -> tuple[RuntimeBinding, ...]:
        merged: dict[str, RuntimeBinding] = {}
        for command in commands:
            validated = self.validate(
                command.family, command.verb, command.argv, context
            )
            if validated.spec.contract_version != command.contract_version:
                raise CommandValidationError("command contract version drift")
            for binding in validated.bindings:
                prior = merged.get(binding.name)
                if prior is not None and prior != binding:
                    raise CommandValidationError(
                        f"workflow resolves conflicting binding {binding.name}"
                    )
                merged[binding.name] = binding
        return tuple(sorted(merged.values(), key=lambda x: x.name))

    def preflight(
        self,
        command: CommandSpec,
        phase: str,
        context: ExecutionContext,
    ) -> tuple[Finding, ...]:
        if phase not in {"static", "readiness", "runtime"}:
            raise ValueError(f"unknown preflight phase: {phase}")
        findings: list[Finding] = []
        validation = context.validation
        if phase in {"readiness", "runtime"}:
            if not validation.repo_root.is_dir():
                findings.append(
                    Finding(
                        "missing_repo", f"repository is missing: {validation.repo_root}"
                    )
                )
            if not validation.interpreter.is_file():
                findings.append(
                    Finding(
                        "missing_interpreter",
                        f"interpreter is missing: {validation.interpreter}",
                    )
                )
            for binding in context.bindings:
                if binding.name in {
                    "eodhd_data_root",
                    "macro_data_root",
                    "finra_data_root",
                    "positioning_data_root",
                    "sec_data_root",
                }:
                    path = Path(binding.resolved_value)
                    if command.mutation:
                        parent = path if path.exists() else path.parent
                        if not parent.exists():
                            findings.append(
                                Finding(
                                    "missing_data_parent",
                                    f"data-root parent is missing: {parent}",
                                )
                            )
                    elif not path.exists():
                        findings.append(
                            Finding(
                                "missing_data_root", f"data root is missing: {path}"
                            )
                        )
            if command.family == "sync" and command.verb == "push":
                try:
                    backend = context.binding("sync_backend").resolved_value
                except KeyError:
                    backend = ""
                if backend == "gdrive":
                    token = Path(context.binding("credential_cache").resolved_value)
                    if not token.exists():
                        findings.append(
                            Finding(
                                "gdrive_login_required",
                                "Google Drive is not signed in; run `sync login` interactively",
                            )
                        )
            if command.family == "eodhd" and command.verb in {"refresh", "readjust"}:
                if not _has_eodhd_credential(validation):
                    findings.append(
                        Finding(
                            "eodhd_key_missing",
                            "EODHD credentials are unavailable to the scheduled user",
                        )
                    )
            if command.family == "macro" and command.verb == "fetch":
                provider = _macro_provider(command.argv)
                if (
                    provider in {"fred", "all"}
                    and not validation.environment.get("FRED_API_KEY", "").strip()
                ):
                    findings.append(
                        Finding(
                            "fred_key_missing",
                            "FRED_API_KEY is unavailable to the scheduled user",
                        )
                    )
                if provider in {"eodhd", "all"} and not _has_eodhd_credential(
                    validation
                ):
                    findings.append(
                        Finding(
                            "eodhd_key_missing",
                            "EODHD credentials are unavailable to the scheduled user",
                        )
                    )
            if (command.family, command.verb) in {
                ("alpaca", "fetch"),
                ("eodhd", "fix-prices"),
            }:
                from alpaca import auth as alpaca_auth

                # fix-prices also runs on Yahoo alone (eodhd/yahoo_ref.py), so
                # it needs the Alpaca keys only without yfinance.
                yahoo_referee = (
                    command.verb == "fix-prices"
                    and importlib.util.find_spec("yfinance") is not None
                )
                if not alpaca_auth.available(validation.environment) and not yahoo_referee:
                    findings.append(
                        Finding(
                            "alpaca_key_missing",
                            "APCA_API_KEY_ID / APCA_API_SECRET_KEY are unavailable to the scheduled user",
                        )
                    )
            if command.family == "sec" and command.verb == "fetch":
                from finra.sec import user_agent as sec_user_agent

                if not sec_user_agent():
                    findings.append(
                        Finding(
                            "sec_user_agent_missing",
                            "SEC_USER_AGENT (declared name and contact) is unavailable to the scheduled user",
                        )
                    )
            if command.family == "finra" and command.verb == "fetch":
                # the default transport reads FINRA's public files and needs no
                # credentials; only the Query API transport does
                if _finra_transport(command.argv) == "api":
                    finding = _finra_credentials_finding(validation)
                    if finding is not None:
                        findings.append(finding)
                if _finra_dataset(command.argv) == "fails_to_deliver":
                    from finra.sec import user_agent as sec_user_agent

                    if not sec_user_agent():
                        findings.append(
                            Finding(
                                "sec_user_agent_missing",
                                "SEC_USER_AGENT (declared name and contact) is unavailable to the scheduled user",
                            )
                        )
        return tuple(findings)

    def execute(self, command: CommandSpec, context: ExecutionContext) -> CommandResult:
        validation = context.validation
        env = dict(validation.environment)
        env.update(
            {
                "DATACLI_NONINTERACTIVE": "1" if context.noninteractive else "0",
                "DATACLI_LOCKS_HELD": "1",
                "NO_COLOR": "1",
            }
        )
        with contextlib.suppress(KeyError):
            env["EODHD_DATA_ROOT"] = context.binding("eodhd_data_root").resolved_value
        with contextlib.suppress(KeyError):
            env["DATACLI_MACRO_ROOT"] = context.binding(
                "macro_data_root"
            ).resolved_value
        with contextlib.suppress(KeyError):
            env["DATACLI_FINRA_ROOT"] = context.binding(
                "finra_data_root"
            ).resolved_value
        with contextlib.suppress(KeyError):
            env["DATACLI_SEC_ROOT"] = context.binding("sec_data_root").resolved_value
        with contextlib.suppress(KeyError):
            env["DATACLI_POSITIONING_ROOT"] = context.binding(
                "positioning_data_root"
            ).resolved_value
        with contextlib.suppress(KeyError):
            env["DATACLI_ALPACA_ROOT"] = context.binding("alpaca_data_root").resolved_value
        with contextlib.suppress(KeyError):
            env["DATACLI_LINKAGE_ROOT"] = context.binding("linkage_data_root").resolved_value
        if validation.config_path is not None:
            env["DATACLI_CONFIG_PATH"] = str(validation.config_path)

        if command.family == "eodhd":
            args = [
                str(validation.interpreter),
                "-m",
                "eodhd.cli",
                command.verb,
                *command.argv,
            ]
        elif command.family == "macro":
            args = [
                str(validation.interpreter),
                "-m",
                "macro.cli",
                command.verb,
                *command.argv,
            ]
        elif command.family == "finra":
            args = [
                str(validation.interpreter),
                "-m",
                "finra.cli",
                command.verb,
                *command.argv,
            ]
        elif command.family == "sec":
            args = [
                str(validation.interpreter),
                "-m",
                "sec.cli",
                command.verb,
                *command.argv,
            ]
        elif command.family == "positioning":
            args = [
                str(validation.interpreter),
                "-m",
                "positioning.cli",
                command.verb,
                *command.argv,
            ]
        elif command.family == "borrow":
            args = [
                str(validation.interpreter),
                "-m",
                "borrow.cli",
                command.verb,
                *command.argv,
            ]
        elif command.family == "registers":
            args = [
                str(validation.interpreter),
                "-m",
                "registers.cli",
                command.verb,
                *command.argv,
            ]
        elif command.family in {"alpaca", "linkage"}:
            args = [
                str(validation.interpreter),
                "-m",
                f"{command.family}.cli",
                command.verb,
                *command.argv,
            ]
        elif command.family == "sync":
            args = [
                str(validation.interpreter),
                "-m",
                "storage.cli",
                command.verb,
                *command.argv,
            ]
        else:  # pragma: no cover
            raise CommandValidationError(f"no adapter for family {command.family}")

        try:
            completed, tree_controlled = _run_process_tree(
                args,
                cwd=validation.repo_root,
                env=env,
                timeout=context.timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            tree_controlled = bool(getattr(exc, "tree_controlled", False))
            return CommandResult(
                outcome="timed_out" if tree_controlled else "failed",
                exit_code=None,
                failure_class=(
                    "timeout" if tree_controlled else "timeout_tree_unknown"
                ),
                effect="unknown" if command.mutation else "none",
                retry_guidance="inspect" if command.mutation else "safe",
                summary=(
                    "process tree timed out"
                    if tree_controlled
                    else "top-level process timed out; descendant state is unknown"
                ),
                stdout=_decode_timeout(exc.stdout),
                stderr=_decode_timeout(exc.stderr),
            )
        rc = completed.returncode
        if rc == 0:
            outcome = "succeeded"
            if (
                command.family == "sync"
                and command.verb == "push"
                and "Everything in sync." in completed.stdout
            ):
                outcome = "no_op"
            return CommandResult(
                outcome=outcome,
                exit_code=rc,
                effect=(
                    "none" if not command.mutation or outcome == "no_op" else "complete"
                ),
                retry_guidance="safe",
                stdout=completed.stdout,
                stderr=completed.stderr,
            )
        return CommandResult(
            outcome="failed",
            exit_code=rc,
            failure_class="command_exit",
            effect="partial" if command.mutation else "none",
            retry_guidance="inspect" if command.mutation else "safe",
            stdout=completed.stdout,
            stderr=completed.stderr,
            summary=f"command exited with {rc}",
        )


def _decode_timeout(value: str | bytes | None) -> str:
    if value is None:
        return ""
    return value.decode(errors="replace") if isinstance(value, bytes) else value


class _WindowsJob:
    def __init__(self) -> None:
        self.handle = None

    def assign(self, process_handle: int) -> bool:
        if os.name != "nt":
            return False
        import ctypes
        from ctypes import wintypes

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                (name, ctypes.c_uint64)
                for name in (
                    "ReadOperationCount",
                    "WriteOperationCount",
                    "OtherOperationCount",
                    "ReadTransferCount",
                    "WriteTransferCount",
                    "OtherTransferCount",
                )
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel = ctypes.windll.kernel32
        handle = kernel.CreateJobObjectW(None, None)
        if not handle:
            return False
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE
        ok = kernel.SetInformationJobObject(
            handle, 9, ctypes.byref(info), ctypes.sizeof(info)
        ) and kernel.AssignProcessToJobObject(handle, wintypes.HANDLE(process_handle))
        if not ok:
            kernel.CloseHandle(handle)
            return False
        self.handle = handle
        return True

    def terminate(self) -> bool:
        if self.handle is None:
            return False
        import ctypes

        return bool(ctypes.windll.kernel32.TerminateJobObject(self.handle, 3))

    def close(self) -> None:
        if self.handle is not None:
            import ctypes

            ctypes.windll.kernel32.CloseHandle(self.handle)
            self.handle = None


def _run_process_tree(
    args: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout: float | None,
) -> tuple[subprocess.CompletedProcess[str], bool]:
    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    process = subprocess.Popen(
        list(args),
        cwd=str(cwd),
        env=dict(env),
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
    )
    job = _WindowsJob()
    tree_controlled = bool(os.name == "nt" and job.assign(int(process._handle)))  # type: ignore[attr-defined]
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        if not job.terminate():
            process.kill()
        stdout, stderr = process.communicate()
        exc.stdout = stdout  # type: ignore[assignment]
        exc.stderr = stderr  # type: ignore[assignment]
        exc.tree_controlled = tree_controlled  # type: ignore[attr-defined]
        raise
    finally:
        job.close()
    return (
        subprocess.CompletedProcess(list(args), process.returncode, stdout, stderr),
        tree_controlled,
    )


_REGISTRY = CommandRegistry()


def default_registry() -> CommandRegistry:
    return _REGISTRY


def workflow_binding_fingerprint(bindings: Sequence[RuntimeBinding]) -> str:
    return digest_json({"bindings": [vars(binding) for binding in bindings]})


@contextlib.contextmanager
def direct_mutation_lock(
    family: str,
    verb: str,
    argv: Sequence[str],
    *,
    context: ValidationContext | None = None,
    lock_manager: LockManager | None = None,
) -> Iterator[None]:
    """Give legacy direct CLIs the same resource lock path as scheduled runs."""

    if os.environ.get("DATACLI_LOCKS_HELD") == "1":
        yield
        return
    capability = _REGISTRY._capabilities.get((family, verb))
    mutating_now = bool(
        capability
        and capability.mutation
        and (not capability.requires_run or "--run" in argv)
    )
    if not mutating_now:
        yield
        return
    try:
        validated = _REGISTRY.validate(
            family,
            verb,
            argv,
            context or ValidationContext.current(),
            allow_dry_run=True,
        )
    except CommandValidationError:
        # The owning CLI remains the presentation/parser authority for direct
        # calls. Invalid/help invocations cannot mutate and need no lock.
        yield
        return
    manager = lock_manager or LockManager()
    with manager.acquire_many(
        validated.spec.resources,
        owner={
            "pid": os.getpid(),
            "interface": "direct",
            "command": f"{family} {verb}",
        },
    ):
        yield


@contextlib.contextmanager
def config_write_lock(config_path: Path) -> Iterator[None]:
    if os.environ.get("DATACLI_LOCKS_HELD") == "1":
        yield
        return
    claim = ResourceClaim(path_resource(config_path), "exclusive")
    with LockManager().acquire_many(
        [claim],
        owner={"pid": os.getpid(), "interface": "direct", "command": "config write"},
    ):
        yield
