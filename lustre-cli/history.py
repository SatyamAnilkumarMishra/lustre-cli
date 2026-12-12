"""SQLite-backed command and benchmark run history for lustre-cli."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HISTORY_DB_PATH = Path("/var/lib/lustre-cli/history.db")
FALLBACK_HISTORY_DB_PATH = Path("~/.lustre-cli/history.db").expanduser()


def get_history_db() -> Path:
    try:
        HISTORY_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        return HISTORY_DB_PATH
    except OSError:
        FALLBACK_HISTORY_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        return FALLBACK_HISTORY_DB_PATH


def _connect() -> sqlite3.Connection:
    db_path = get_history_db()
    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS command_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            command TEXT NOT NULL,
            dry_run INTEGER NOT NULL,
            exit_code INTEGER NOT NULL,
            duration_ms INTEGER NOT NULL,
            error_message TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS benchmark_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            job TEXT NOT NULL,
            stripe_count INTEGER NOT NULL,
            throughput_mbps REAL NOT NULL,
            iops REAL NOT NULL,
            latency_ms REAL NOT NULL,
            tool TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def record_command_run(
    command: str,
    dry_run: bool,
    exit_code: int,
    duration_ms: int,
    error_message: str | None = None,
) -> None:
    """Persist a CLI command execution record to SQLite."""
    ts = datetime.now(timezone.utc).isoformat()
    try:
        with closing(_connect()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO command_runs (timestamp, command, dry_run, exit_code, duration_ms, error_message)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (ts, command, int(dry_run), exit_code, duration_ms, error_message),
                )
    except Exception:
        pass


def record_benchmark_results(results: list[dict[str, Any]]) -> None:
    """Persist benchmark rows to SQLite."""
    if not results:
        return
    ts = datetime.now(timezone.utc).isoformat()
    try:
        with closing(_connect()) as conn:
            with conn:
                conn.executemany(
                    """
                    INSERT INTO benchmark_runs (timestamp, job, stripe_count, throughput_mbps, iops, latency_ms, tool)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            ts,
                            str(r.get("job", "unknown")),
                            int(r.get("stripe_count", 1)),
                            float(r.get("throughput_mbps", 0) or 0),
                            float(r.get("iops", 0) or 0),
                            float(r.get("latency_ms", 0) or 0),
                            str(r.get("tool", "unknown")),
                        )
                        for r in results
                    ],
                )
    except Exception:
        pass


def get_recent_runs(limit: int = 20) -> list[dict[str, Any]]:
    try:
        with closing(_connect()) as conn:
            rows = conn.execute(
                "SELECT id, timestamp, command, dry_run, exit_code, duration_ms, error_message "
                "FROM command_runs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception:
        return []


def get_recent_benchmarks(limit: int = 20) -> list[dict[str, Any]]:
    try:
        with closing(_connect()) as conn:
            rows = conn.execute(
                "SELECT id, timestamp, job, stripe_count, throughput_mbps, iops, latency_ms, tool "
                "FROM benchmark_runs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception:
        return []


def cmd_history(limit: int = 20, as_json: bool = False) -> None:
    runs = get_recent_runs(limit)
    benchmarks = get_recent_benchmarks(limit)

    if as_json:
        print(json.dumps({"command_runs": runs, "benchmark_runs": benchmarks}, indent=2))
        return

    print("====================================================")
    print("               LUSTRE-CLI RUN HISTORY               ")
    print("====================================================")
    print("\n[Recent Commands]")
    if not runs:
        print("  No command runs recorded yet.")
    else:
        for r in runs:
            mode = " [DRY-RUN]" if r["dry_run"] else ""
            print(f"  #{r['id']} {r['timestamp']} | {r['command']}{mode} | exit={r['exit_code']} ({r['duration_ms']}ms)")

    print("\n[Recent Benchmarks]")
    if not benchmarks:
        print("  No benchmark runs recorded yet.")
    else:
        for b in benchmarks:
            print(
                f"  #{b['id']} {b['timestamp']} | {b['job']} (stripes={b['stripe_count']}, "
                f"tool={b['tool']}): {b['throughput_mbps']} MB/s, {b['iops']} IOPS"
            )
    print("====================================================")
