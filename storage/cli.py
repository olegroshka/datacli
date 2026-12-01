"""``sync`` — push the data root to personal cloud storage (backup, one-way).

Same culture as the eodhd CLI: everything is a dry-run plan until ``--run``.
``status`` and the plan never touch the network; auth (a browser OAuth pop on
first use) only happens for ``push --run``, ``reconcile`` and ``login``.

Usage:
    uv run python storage/cli.py <command> [options]

Commands:
    status     What would sync: local scan vs the push manifest (offline).
    push       Upload new/changed files (dry-run unless --run).
    reconcile  Rebuild the manifest from what the backend holds; find duplicates.
    login      Sign in to the configured backend / show the account.

Config lives in the git-ignored ``datacli.toml`` (see ``storage/backends.py``
for the [sync] keys) and is editable via ``config set sync-*``.

Roots: the eodhd data root is always synced; the sibling roots in
``SIBLING_ROOTS`` (``macro``, ``finra``, ``borrow``, ``registers``, and since
2026-12-01 ``sec``, ``positioning``, ``alpaca``, ``linkage``) are synced too
when they exist, each as its own unit with its own manifest and its own remote
folder next to ``remote_root`` (so ``datacli/eodhd`` is joined by
``datacli/macro``, ``datacli/finra``, ...; the ``local`` backend uses sibling
directories of ``local_dest`` the same way).

Push semantics (after the 2026-09-11 incident):

* An unreadable manifest fails the push loudly and is kept aside as
  ``<manifest>.corrupt-<stamp>``. It is never silently treated as empty.
* An empty/absent manifest against a backend that already holds files is
  rebuilt from the backend listing before anything is uploaded, so a lost
  manifest cannot produce a duplicated tree.
* Per-file uploads retry transient errors with exponential backoff, and the
  push continues past a file that still fails (``--fail-fast`` restores the
  old stop-at-first-failure behaviour). The exit code still reports failures.
* Uploads go metadata first, then newest-modified first.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_REPO_ROOT), str(_REPO_ROOT / "eodhd")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import _render  # type: ignore[import-not-found]  # noqa: E402
import config as cfg  # type: ignore[import-not-found]  # noqa: E402

from storage import engine  # noqa: E402
from storage.backends import (  # noqa: E402
    StorageBackend,
    SyncAuthError,
    SyncConfigError,
    make_backend,
)

PROG = "sync"
PLAN_ROWS_SHOWN = 40  # dry-run detail rows before "... and N more"
DEFAULT_ATTEMPTS = 5  # per-file upload attempts (1 + 4 retries)
DEFAULT_BACKOFF = 2.0  # seconds; doubles per retry, capped at MAX_BACKOFF
MAX_BACKOFF = 60.0
MANIFEST_SAVE_SECONDS = 5.0  # a parallel push saves the manifest every 5 s ...
MANIFEST_SAVE_FILES = 20  # ... or every 20 completed files (DD-001 section 2)
EXIT_MANIFEST_UNREADABLE = 2


def _scan_kwargs(with_caches: bool) -> dict:
    if not with_caches:
        return {}
    # keep .sync excluded always; caches opt in via --with-caches
    return {
        "exclude_dirs": frozenset({".sync"}),
        "include": (*engine.DEFAULT_INCLUDE, "*.gz"),
    }


def _context() -> tuple[Path, dict, Path]:
    """Resolve (data_root, [sync] settings, manifest_path) from config."""
    root, _source = cfg.eodhd_data_root()
    if not root.exists():
        raise SyncConfigError(
            f"data root does not exist: {root}\n  set it with: config set data-root <path>"
        )
    settings = cfg.section("sync")
    backend_name = str(settings.get("backend") or "gdrive")
    manifest_path = root / ".sync" / f"{backend_name}.json"
    return root, settings, manifest_path


@dataclass(frozen=True)
class SyncUnit:
    """One root synced on its own: its manifest, its settings, its remote folder."""

    name: str
    root: Path
    settings: dict
    manifest_path: Path


# source -> (module, function) giving its configured root; each is synced when its root exists
SIBLING_ROOTS = {
    "macro": ("macro.config", "macro_root"),
    "finra": ("finra.config", "finra_root"),
    "borrow": ("borrow.config", "borrow_root"),
    "registers": ("registers.config", "registers_root"),
    "sec": ("sec.config", "sec_root"),
    "positioning": ("positioning.config", "positioning_root"),
    "alpaca": ("alpaca.config", "alpaca_root"),
    "linkage": ("linkage.config", "linkage_root"),
}
SIBLING_SOURCES = tuple(SIBLING_ROOTS)


def _sibling_settings(settings: dict, name: str) -> dict:
    """The eodhd [sync] settings re-pointed at a sibling folder for ``name``."""
    out = dict(settings)
    remote = str(settings.get("remote_root") or "datacli/eodhd").strip("/")
    out["remote_root"] = str(PurePosixPath(remote).parent / name)
    if settings.get("local_dest"):
        out["local_dest"] = str(Path(str(settings["local_dest"])).parent / name)
    return out


def _sibling_root(name: str) -> Path | None:
    """The configured root of a sibling source, or ``None`` if it cannot be resolved."""
    if name not in SIBLING_ROOTS:
        return None
    module_name, function = SIBLING_ROOTS[name]
    try:
        import importlib

        return Path(getattr(importlib.import_module(module_name), function)())
    except Exception:  # an optional source must never break the backup
        return None


def _units() -> list[SyncUnit]:
    """The eodhd unit first, then every sibling source whose root exists."""
    root, settings, manifest_path = _context()
    backend_name = str(settings.get("backend") or "gdrive")
    units = [SyncUnit("eodhd", root, dict(settings), manifest_path)]
    for name in SIBLING_SOURCES:
        sibling = _sibling_root(name)
        if (
            sibling is None
            or not sibling.is_dir()
            or sibling.resolve() == root.resolve()
        ):
            continue
        units.append(
            SyncUnit(
                name,
                sibling,
                _sibling_settings(settings, name),
                sibling / ".sync" / f"{backend_name}.json",
            )
        )
    return units


def _local(root: Path, *, with_caches: bool) -> dict[str, engine.FileStat]:
    return engine.scan_local(root, **_scan_kwargs(with_caches))


def _plan(root: Path, manifest: dict, *, with_caches: bool) -> list[engine.PlanItem]:
    local = _local(root, with_caches=with_caches)
    return engine.build_plan(
        local, manifest, hasher=lambda rel: engine.md5_file(root / rel)
    )


def _interactive() -> bool:
    return os.environ.get("DATACLI_NONINTERACTIVE") != "1"


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
def _print_plan(
    console, plan: list[engine.PlanItem], backend: StorageBackend, *, run: bool
) -> None:
    from rich.text import Text

    summary = engine.summarize_plan(plan)
    mode = "RUN" if run else "DRY-RUN"
    title = Text("sync plan  ", style="bold")
    title.append(f"[{mode}]", style="bold red" if run else "yellow")
    title.append(f"  -> {backend.describe()}", style="dim")
    table = _render.minimal_table(title=title)
    table.add_column("#", justify="right", style="dim", no_wrap=True)
    table.add_column("action", no_wrap=True)
    table.add_column("file", no_wrap=True)
    table.add_column("size", justify="right", no_wrap=True)
    table.add_column("reason", style="dim", no_wrap=True)

    actionable = [
        p for p in plan if p.action in (engine.ACTION_UPLOAD, engine.ACTION_TOUCH)
    ]
    for i, item in enumerate(actionable[:PLAN_ROWS_SHOWN], 1):
        style = "green" if item.action == engine.ACTION_UPLOAD else "cyan"
        table.add_row(
            str(i),
            Text(item.action, style=style),
            item.relpath,
            engine.human_size(item.size),
            item.reason,
        )
    console.print(table)
    if len(actionable) > PLAN_ROWS_SHOWN:
        console.print(
            Text(f"  ... and {len(actionable) - PLAN_ROWS_SHOWN} more", style="dim")
        )
    console.print(
        Text(
            f"{summary['upload']} upload ({engine.human_size(summary['upload_bytes'])})"
            f"   {summary['touch']} touch   {summary['skip']} unchanged"
            f"   {summary['orphan']} orphan (kept remotely)",
            style="dim",
        )
    )


def _manifest_line(manifest_path: Path, manifest: dict) -> str:
    count = len(manifest.get("files", {}))
    if count == 0:
        state = "empty"
    elif count == 1:
        state = "1 entry"
    else:
        state = f"{count} entries"
    return f"manifest:  {manifest_path} ({state})"


EMPTY_MANIFEST_NOTE = (
    "manifest is empty: a real push first rebuilds it from the backend so "
    "existing remote files are updated, not duplicated."
)


# --------------------------------------------------------------------------- #
# manifest handling shared by the commands
# --------------------------------------------------------------------------- #
def _load_manifest_or_quarantine(manifest_path: Path, echo) -> dict | None:
    """Load the manifest; on corruption move it aside, explain, return None."""
    try:
        return engine.load_manifest(manifest_path)
    except engine.ManifestError as exc:
        moved = engine.quarantine_manifest(exc.path)
        echo(
            f"sync: {exc}\n"
            f"  kept aside as: {moved}\n"
            "  The next push rebuilds the manifest from the backend before "
            "uploading; to do it now, run: sync reconcile --run"
        )
        return None


def _rebuild_from_remote(
    root: Path,
    backend: StorageBackend,
    *,
    with_caches: bool,
) -> tuple[dict, engine.RebuildReport] | None:
    """Rebuild a manifest from the backend listing; None if unsupported."""
    remote = backend.list_remote()
    if remote is None:
        return None
    local = _local(root, with_caches=with_caches)
    return engine.rebuild_manifest(
        local, remote, hasher=lambda rel: engine.md5_file(root / rel)
    )


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
def cmd_status(argv: list[str]) -> int:
    """Offline view: what a push would do right now."""
    parser = argparse.ArgumentParser(
        prog=f"{PROG} status", description=cmd_status.__doc__
    )
    parser.add_argument(
        "--with-caches",
        action="store_true",
        help="Include the payload cache dirs (many small files).",
    )
    args = parser.parse_args(argv)

    console = _render.make_console()
    from rich.text import Text

    rc = 0
    any_uploads = False
    for unit in _units():
        backend = make_backend(unit.settings)
        console.print(Text(f"{unit.name} data root: {unit.root}", style="dim"))
        try:
            manifest = engine.load_manifest(unit.manifest_path)
        except engine.ManifestError as exc:
            console.print(Text(f"sync: {exc}", style="red"))
            console.print(
                Text(
                    "  fix with: sync reconcile --run   (rebuilds it from the backend)"
                )
            )
            rc = max(rc, EXIT_MANIFEST_UNREADABLE)
            continue
        console.print(Text(_manifest_line(unit.manifest_path, manifest), style="dim"))
        plan = _plan(unit.root, manifest, with_caches=args.with_caches)
        _print_plan(console, plan, backend, run=False)
        has_uploads = any(p.action == engine.ACTION_UPLOAD for p in plan)
        if has_uploads and not manifest.get("files"):
            console.print(Text(EMPTY_MANIFEST_NOTE, style="yellow"))
        any_uploads = any_uploads or has_uploads
    if any_uploads:
        console.print(Text("push with:  sync push --run", style="dim"))
    return rc


def _upload_with_retry(
    backend: StorageBackend,
    local: Path,
    relpath: str,
    prev_id: str | None,
    *,
    known_absent: bool = False,
    attempts: int,
    backoff: float,
    max_backoff: float,
    sleep: Callable[[float], None],
    echo,
) -> str:
    """``backend.upload`` with bounded exponential backoff on transient errors.

    ``known_absent`` (the push's listing did not contain the path) creates
    without a lookup, but only on the first attempt: a retry may follow a
    create whose answer was lost, so it looks the path up again.
    """
    for attempt in range(1, attempts + 1):
        try:
            if known_absent and attempt == 1:
                return backend.upload_new(local, relpath)
            return backend.upload(local, relpath, remote_id=prev_id)
        except Exception as exc:  # noqa: BLE001 - classified by the backend
            if attempt >= attempts or not backend.retryable(exc):
                raise
            wait = min(max_backoff, backoff * (2 ** (attempt - 1)))
            echo(
                f"    retry {attempt}/{attempts - 1} in {wait:.0f}s: "
                f"{type(exc).__name__}: {exc}"
            )
            sleep(wait)
    raise AssertionError("unreachable")  # pragma: no cover


def execute_push(
    root: Path,
    backend: StorageBackend,
    manifest_path: Path,
    *,
    run: bool,
    with_caches: bool = False,
    keep_going: bool = True,
    attempts: int = DEFAULT_ATTEMPTS,
    backoff: float = DEFAULT_BACKOFF,
    max_backoff: float = MAX_BACKOFF,
    sleep: Callable[[float], None] = time.sleep,
    echo=print,
) -> int:
    """Plan and (optionally) execute a push. Testable core behind ``cmd_push``.

    Uploads run on ``backend.max_workers`` threads (DD-001 section 2). The
    manifest is saved every ``MANIFEST_SAVE_FILES`` files or
    ``MANIFEST_SAVE_SECONDS`` (after every file with one worker), so an
    interrupted push resumes where it left off; a file uploaded but not yet
    recorded is found by the next push's listing and updated, not duplicated.
    """
    manifest = _load_manifest_or_quarantine(manifest_path, echo)
    if manifest is None:
        return EXIT_MANIFEST_UNREADABLE

    console = _render.make_console()
    signed_in = False
    listed = False  # the backend's tree was listed during this push
    if run and not manifest.get("files"):
        # Lost or first manifest: recover from the backend, never by re-creating.
        echo(f"signed in: {backend.ensure_auth(interactive=_interactive())}")
        signed_in = True
        rebuilt = _rebuild_from_remote(root, backend, with_caches=with_caches)
        listed = rebuilt is not None
        if rebuilt is not None:
            manifest, report = rebuilt
            if report.remote_paths:
                engine.save_manifest(manifest_path, manifest)
                echo(
                    "manifest was empty but the backend already holds files; "
                    f"rebuilt it from {backend.describe()}: {report.summary()}"
                )
                for relpath, kept, losers in report.duplicates[:PLAN_ROWS_SHOWN]:
                    echo(
                        f"    duplicate: {relpath}  kept={kept}  "
                        f"other={','.join(losers)}"
                    )
                if report.duplicates:
                    echo(
                        "    duplicates are never trashed automatically: "
                        "review with `sync reconcile` and use --trash-duplicates"
                    )
            else:
                echo("manifest is empty and the backend holds no files: first push")

    plan = _plan(root, manifest, with_caches=with_caches)
    _print_plan(console, plan, backend, run=run)

    todo = [p for p in plan if p.action in (engine.ACTION_UPLOAD, engine.ACTION_TOUCH)]
    if not todo:
        echo("Everything in sync.")
        return 0
    if not run:
        from rich.text import Text

        if not manifest.get("files"):
            console.print(Text(EMPTY_MANIFEST_NOTE, style="yellow"))
        console.print(Text("dry-run only — re-run with --run to upload.", style="dim"))
        return 0

    if not signed_in:
        echo(f"signed in: {backend.ensure_auth(interactive=_interactive())}")

    uploads = [p for p in todo if p.action == engine.ACTION_UPLOAD]
    failures: list[tuple[engine.PlanItem, Exception]] = []
    completed_uploads = 0
    done_bytes = 0
    entries = manifest.get("files", {})
    prev_ids = {p.relpath: entries.get(p.relpath, {}).get("remote_id") for p in uploads}
    # One listing per unit instead of a lookup per new file (DD-001 section 1):
    # a path the backend holds is updated, an absent one created directly.
    absent: set[str] = set()
    if listed:  # the rebuild just listed: what it left without an id is absent
        absent = {rel for rel, rid in prev_ids.items() if rid is None}
    elif any(v is None for v in prev_ids.values()):
        tree = backend.list_remote()
        if tree is not None:
            for item in uploads:
                if prev_ids[item.relpath] is not None:
                    continue
                copies = tree.get(item.relpath)
                if copies:
                    prev_ids[item.relpath] = engine.choose_remote(
                        copies, item.md5
                    ).remote_id
                else:
                    absent.add(item.relpath)

    def upload_one(item: engine.PlanItem) -> tuple[engine.FileStat, str, str]:
        local = root / item.relpath
        st = local.stat()
        stat = engine.FileStat(item.relpath, st.st_size, st.st_mtime_ns)
        md5 = item.md5 or engine.md5_file(local)
        remote_id = _upload_with_retry(
            backend,
            local,
            item.relpath,
            prev_ids[item.relpath],
            known_absent=item.relpath in absent,
            attempts=attempts,
            backoff=backoff,
            max_backoff=max_backoff,
            sleep=sleep,
            echo=echo,
        )
        return stat, md5, remote_id

    workers = max(1, min(int(getattr(backend, "max_workers", 1) or 1), len(uploads)))
    if workers > 1:
        echo(f"uploading {len(uploads)} file(s) with {workers} workers")
    # The manifest is the resume point. Rewriting and fsyncing it after every
    # file is slow once it holds thousands of entries, so with several workers
    # it is saved on a cadence and at the end. A file uploaded but not yet
    # recorded when a push dies is found by the next push's listing and
    # updated in place, so a lost save costs a re-upload, never a duplicate.
    last_save = time.monotonic()
    unsaved = 0
    stopping = False
    queue = iter(uploads)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        # At most ``workers`` uploads in flight, the next one queued as one
        # finishes: plan order is kept and --fail-fast starts nothing new.
        running: dict[Future, engine.PlanItem] = {}

        def top_up() -> None:
            while not stopping and len(running) < workers:
                nxt = next(queue, None)
                if nxt is None:
                    return
                running[pool.submit(upload_one, nxt)] = nxt

        top_up()
        while running:
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for fut in done:
                item = running.pop(fut)
                try:
                    stat, md5, remote_id = fut.result()
                except Exception as exc:  # noqa: BLE001 - per-file report
                    failures.append((item, exc))
                    echo(f"    {item.relpath} -> FAILED: {exc}")
                    if not keep_going and not stopping:
                        stopping = True
                        echo("Stopping (--fail-fast).")
                    continue
                engine.record_push(manifest, stat, md5=md5, remote_id=remote_id)
                done_bytes += item.size
                completed_uploads += 1
                echo(
                    f"[{completed_uploads}/{len(uploads)}] {item.relpath} "
                    f"({engine.human_size(item.size)})"
                )
                unsaved += 1
                if (
                    workers == 1
                    or unsaved >= MANIFEST_SAVE_FILES
                    or time.monotonic() - last_save >= MANIFEST_SAVE_SECONDS
                ):
                    engine.save_manifest(manifest_path, manifest)
                    last_save = time.monotonic()
                    unsaved = 0
            top_up()

    # metadata-only refreshes (content identical, mtime moved) — no upload needed
    for item in (p for p in todo if p.action == engine.ACTION_TOUCH):
        local = root / item.relpath
        stat = engine.FileStat(
            item.relpath, local.stat().st_size, local.stat().st_mtime_ns
        )
        prev = manifest.get("files", {}).get(item.relpath, {})
        engine.record_push(
            manifest,
            stat,
            md5=item.md5 or prev.get("md5", ""),
            remote_id=prev.get("remote_id", ""),
        )
    engine.save_manifest(manifest_path, manifest)

    echo(
        f"\nPush finished: {completed_uploads} uploaded "
        f"({engine.human_size(done_bytes)}), {len(failures)} failed, "
        f"{len(uploads) - completed_uploads - len(failures)} not run."
    )
    for item, exc in failures:
        echo(f"  FAILED: {item.relpath}: {exc}")
    return 1 if failures else 0


def cmd_push(argv: list[str]) -> int:
    """Upload new/changed files to the configured backend (dry-run unless --run)."""
    parser = argparse.ArgumentParser(prog=f"{PROG} push", description=cmd_push.__doc__)
    parser.add_argument(
        "--run", action="store_true", help="Actually upload (default: dry-run)."
    )
    parser.add_argument(
        "--with-caches",
        action="store_true",
        help="Include the payload cache dirs (many small files; slow on Drive).",
    )
    parser.add_argument(
        "--keep-going",
        action="store_true",
        help="Continue past per-file upload failures (the default; kept for scripts).",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="Stop at the first file that still fails after retries.",
    )
    args = parser.parse_args(argv)
    if args.keep_going and args.fail_fast:
        parser.error("--keep-going and --fail-fast are mutually exclusive")

    return push_units(
        _units(),
        run=args.run,
        with_caches=args.with_caches,
        keep_going=not args.fail_fast,
    )


NOOP_SENTINEL = "Everything in sync."  # the scheduler maps this stdout line to no_op


def push_units(
    units: list[SyncUnit],
    *,
    run: bool,
    with_caches: bool = False,
    keep_going: bool = True,
    echo=print,
) -> int:
    """``execute_push`` for every unit; the exit code is the worst of them.

    Each unit prints its own ``<name>: nothing to push`` when it is current;
    the bare :data:`NOOP_SENTINEL` line is printed once, only when *every*
    unit was current, because the scheduler reads that exact line as the
    no-op outcome and it must mean all roots, not one of them.
    """
    rc = 0
    all_noop = True
    for unit in units:
        backend = make_backend(unit.settings)
        echo(f"== {unit.name}: {unit.root} -> {backend.describe()}")
        noop = False

        def _echo(line: object, _unit: SyncUnit = unit) -> None:
            nonlocal noop
            if line == NOOP_SENTINEL:
                noop = True
                echo(f"{_unit.name}: nothing to push")
                return
            echo(line)

        code = execute_push(
            unit.root,
            backend,
            unit.manifest_path,
            run=run,
            with_caches=with_caches,
            keep_going=keep_going,
            echo=_echo,
        )
        rc = max(rc, code)
        all_noop = all_noop and noop and code == 0
    if all_noop and units:
        echo(NOOP_SENTINEL)
    return rc


def execute_reconcile(
    root: Path,
    backend: StorageBackend,
    manifest_path: Path,
    *,
    run: bool,
    trash_duplicates: bool = False,
    with_caches: bool = False,
    report_path: Path | None = None,
    echo=print,
) -> int:
    """List the backend, match it to local files, optionally rebuild the manifest.

    Read-only unless ``run`` (rewrites the manifest after backing it up) and
    ``trash_duplicates`` (soft-deletes every non-chosen copy, after listing).
    """
    echo(f"signed in: {backend.ensure_auth(interactive=_interactive())}")
    rebuilt = _rebuild_from_remote(root, backend, with_caches=with_caches)
    if rebuilt is None:
        echo(f"sync: {backend.describe()} cannot list its files; reconcile unsupported")
        return 2
    manifest, report = rebuilt
    echo(f"reconcile {backend.describe()}: {report.summary()}")
    for relpath, kept, losers in report.duplicates:
        echo(
            f"  duplicate: {relpath}\n      keep  {kept}\n      other "
            + ", ".join(losers)
        )

    if report_path is not None:
        payload = {
            "backend": backend.describe(),
            "summary": {
                "matched": report.matched,
                "differs": report.differs,
                "remote_only": report.remote_only,
                "local_only": report.local_only,
                "duplicates": len(report.duplicates),
            },
            "duplicates": [
                {"relpath": relpath, "keep": kept, "other": list(losers)}
                for relpath, kept, losers in report.duplicates
            ],
            "files": manifest["files"],
        }
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8"
        )
        echo(f"report written: {report_path}")

    if not run:
        tail = " and trash the duplicates." if trash_duplicates else "."
        echo(f"dry-run only — re-run with --run to rewrite the manifest{tail}")
        return 0

    backup = engine.backup_manifest(manifest_path)
    engine.save_manifest(manifest_path, manifest)
    kept = f"; previous copy kept as {backup}" if backup else ""
    echo(f"manifest rebuilt: {manifest_path} ({len(manifest['files'])} entries){kept}")
    if trash_duplicates:
        trashed = 0
        for relpath, _kept, losers in report.duplicates:
            for loser in losers:
                backend.trash(loser)
                trashed += 1
                echo(f"  trashed {loser}  ({relpath})")
        echo(f"{trashed} duplicate copy/copies moved to trash")
    return 0


def cmd_reconcile(argv: list[str]) -> int:
    """Rebuild the manifest from the backend's own listing; report duplicates."""
    parser = argparse.ArgumentParser(
        prog=f"{PROG} reconcile", description=cmd_reconcile.__doc__
    )
    parser.add_argument(
        "--run",
        action="store_true",
        help="Rewrite the manifest (a .bak copy is kept). Default: report only.",
    )
    parser.add_argument(
        "--trash-duplicates",
        action="store_true",
        help="With --run: move every non-chosen duplicate copy to the backend's trash.",
    )
    parser.add_argument(
        "--with-caches",
        action="store_true",
        help="Match the payload cache dirs too (only if they were ever pushed).",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Write the full reconcile result (per-path ids, duplicates) as JSON.",
    )
    args = parser.parse_args(argv)
    if args.trash_duplicates and not args.run:
        parser.error("--trash-duplicates needs --run")

    rc = 0
    units = _units()
    for unit in units:
        backend = make_backend(unit.settings)
        if len(units) > 1:
            print(f"== {unit.name}: {unit.root} -> {backend.describe()}")
        report_path = args.report
        if report_path is not None and unit.name != "eodhd":
            report_path = report_path.with_name(
                f"{report_path.stem}-{unit.name}{report_path.suffix}"
            )
        rc = max(
            rc,
            execute_reconcile(
                unit.root,
                backend,
                unit.manifest_path,
                run=args.run,
                trash_duplicates=args.trash_duplicates,
                with_caches=args.with_caches,
                report_path=report_path,
            ),
        )
    return rc


def cmd_login(argv: list[str]) -> int:
    """Sign in to the configured backend (browser flow if needed); show the account."""
    parser = argparse.ArgumentParser(
        prog=f"{PROG} login", description=cmd_login.__doc__
    )
    parser.parse_args(argv)
    _root, settings, _manifest = _context()
    backend = make_backend(settings)
    print(f"signed in: {backend.ensure_auth(interactive=True)}")
    return 0


# --------------------------------------------------------------------------- #
# dispatch
# --------------------------------------------------------------------------- #
def top_help() -> str:
    return (
        "sync - push the data root to personal cloud storage (one-way backup)\n\n"
        f"Usage:\n  {PROG} [status|push|reconcile|login] [options]\n\n"
        "Commands:\n"
        "  status     What would sync (offline; no auth needed)\n"
        "  push       Upload new/changed files (dry-run unless --run)\n"
        "  reconcile  Rebuild the manifest from the backend; list duplicate copies\n"
        "  login      Sign in to the configured backend / show the account\n\n"
        "Roots: the eodhd data root, plus the macro, finra, borrow, registers, sec,\n"
        "positioning, alpaca and linkage roots when present, each to its own folder\n"
        "next to remote_root (datacli/macro, datacli/finra, ...).\n\n"
        "Config (git-ignored datacli.toml, edit via `config set`):\n"
        "  sync-backend         gdrive | local\n"
        "  sync-remote-root     Drive folder path (default: datacli/eodhd)\n"
        "  sync-gdrive-secrets  path to your OAuth client JSON (GDRIVE_SETUP.md)\n"
        "  sync-local-dest      destination dir for the 'local' backend"
    )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("-h", "--help", "help"):
        print(top_help())
        return 0
    command, rest = (args[0], args[1:]) if args else ("status", [])
    handlers = {
        "status": cmd_status,
        "push": cmd_push,
        "reconcile": cmd_reconcile,
        "login": cmd_login,
    }
    if command not in handlers:
        print(f"unknown sync command: {command!r}\n\n{top_help()}", file=sys.stderr)
        return 2
    try:
        mutating_reconcile = command == "reconcile" and "--run" in rest
        if command == "push" or mutating_reconcile:
            from scheduler.commands import direct_mutation_lock

            # reconcile --run rewrites the same manifest a scheduled push owns,
            # so it takes the `sync push --run` resource locks.
            lock_argv = ["--run"] if mutating_reconcile else rest
            with direct_mutation_lock("sync", "push", lock_argv):
                return handlers[command](rest)
        return handlers[command](rest)
    except (SyncConfigError, SyncAuthError) as exc:
        from rich.text import Text

        _render.make_console().print(Text(f"sync: {exc}", style="red"))
        return 2


if __name__ == "__main__":
    sys.exit(main())
