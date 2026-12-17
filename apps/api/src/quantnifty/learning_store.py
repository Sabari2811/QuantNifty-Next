from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

SCHEMA_VERSION = "adaptive-learning-event-v1"
IST = ZoneInfo("Asia/Kolkata")


class MemoryStore:
    """In-process event store used by replays so they never touch real records."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.locks: dict[str, str] = {}


_MEMORY_STORE: ContextVar[MemoryStore | None] = ContextVar("quantnifty_memory_store", default=None)


@contextmanager
def isolated_store():
    """Route every read and write in this thread/context to a fresh MemoryStore.

    Used by the paper-rules replay so it can run the real LivePaperManager
    without reading or writing the live journal, locks or kill switch. Context
    variables are per thread, so a background live poller is unaffected.
    """
    store = MemoryStore()
    token = _MEMORY_STORE.set(store)
    try:
        yield store
    finally:
        _MEMORY_STORE.reset(token)


def _memory_events(kind: str, day: str | None = None) -> list[dict[str, Any]] | None:
    store = _MEMORY_STORE.get()
    if store is None:
        return None
    return [e for e in store.events if e.get("kind") == kind and (not day or str(e.get("day") or "") == day)]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def trading_day(timestamp: str | None) -> str | None:
    if not timestamp:
        return None
    try:
        return datetime.fromisoformat(str(timestamp).replace("Z", "+00:00")).astimezone(IST).date().isoformat()
    except ValueError:
        return None


def _root() -> Path:
    return Path(os.getenv("QUANTNIFTY_LEARNING_ROOT", "/tmp/quantnifty-learning"))


def _database_url() -> str:
    return (os.getenv("QUANTNIFTY_DATABASE_URL") or os.getenv("DATABASE_URL") or "").strip()


def _sqlite_path() -> str:
    """Local single-file durable store (used by the Streamlit app)."""
    return (os.getenv("QUANTNIFTY_SQLITE_PATH") or "").strip()


_SQLITE_LOCK = threading.RLock()
_SQLITE_CONNECTIONS: dict[str, sqlite3.Connection] = {}
_PG_READY = False


def _sqlite() -> sqlite3.Connection | None:
    path = _sqlite_path()
    if not path:
        return None
    with _SQLITE_LOCK:
        conn = _SQLITE_CONNECTIONS.get(path)
        if conn is None:
            Path(path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(Path(path).expanduser()), check_same_thread=False, timeout=30)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE IF NOT EXISTS quantnifty_learning_events (event_id TEXT PRIMARY KEY, kind TEXT NOT NULL, day TEXT, timestamp TEXT, payload TEXT NOT NULL, stored_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
            conn.execute("CREATE INDEX IF NOT EXISTS ix_quantnifty_events_kind_day ON quantnifty_learning_events(kind, day, timestamp)")
            conn.execute("CREATE TABLE IF NOT EXISTS quantnifty_paper_trade_locks (day TEXT PRIMARY KEY, trade_id TEXT NOT NULL, acquired_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
            conn.commit()
            _SQLITE_CONNECTIONS[path] = conn
        return conn


def _sqlite_append(event: dict[str, Any]) -> dict[str, Any] | None:
    conn = _sqlite()
    if conn is None:
        return None
    with _SQLITE_LOCK:
        conn.execute("INSERT OR IGNORE INTO quantnifty_learning_events(event_id,kind,day,timestamp,payload) VALUES (?,?,?,?,?)", (event["event_id"], event["kind"], event.get("day"), event.get("timestamp"), _json(event)))
        conn.commit()
    return event


def _sqlite_events(kind: str, day: str | None = None) -> list[dict[str, Any]] | None:
    conn = _sqlite()
    if conn is None:
        return None
    with _SQLITE_LOCK:
        if day:
            rows = conn.execute("SELECT payload FROM quantnifty_learning_events WHERE kind=? AND day=? ORDER BY timestamp, rowid", (kind, day)).fetchall()
        else:
            rows = conn.execute("SELECT payload FROM quantnifty_learning_events WHERE kind=? ORDER BY timestamp, rowid", (kind,)).fetchall()
    out = []
    for (payload,) in rows:
        try:
            value = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            out.append(value)
    return out


def _sqlite_claim_lock(day: str, trade_id: str) -> bool | None:
    conn = _sqlite()
    if conn is None:
        return None
    with _SQLITE_LOCK:
        cur = conn.execute("INSERT OR IGNORE INTO quantnifty_paper_trade_locks(day,trade_id) VALUES (?,?)", (day, trade_id))
        conn.commit()
        return cur.rowcount == 1


def _sqlite_release_lock(day: str, trade_id: str | None = None) -> bool | None:
    conn = _sqlite()
    if conn is None:
        return None
    with _SQLITE_LOCK:
        if trade_id is None:
            cur = conn.execute("DELETE FROM quantnifty_paper_trade_locks WHERE day=?", (day,))
        else:
            cur = conn.execute("DELETE FROM quantnifty_paper_trade_locks WHERE day=? AND trade_id=?", (day, trade_id))
        conn.commit()
        return cur.rowcount > 0


def _sqlite_lock_holder(day: str) -> str | None:
    conn = _sqlite()
    if conn is None:
        return None
    with _SQLITE_LOCK:
        row = conn.execute("SELECT trade_id FROM quantnifty_paper_trade_locks WHERE day=?", (day,)).fetchone()
    return str(row[0]) if row else None


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, default=str)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            try:
                value = json.loads(line)
                if isinstance(value, dict):
                    rows.append(value)
            except json.JSONDecodeError:
                continue
    return rows


def _pg_connection():
    url = _database_url()
    if not url:
        return None
    try:
        import psycopg
        return psycopg.connect(url, connect_timeout=5, sslmode="require")
    except Exception:
        return None


def _ensure_pg(conn) -> None:
    global _PG_READY
    if _PG_READY:
        return
    with conn.cursor() as cur:
        cur.execute("CREATE TABLE IF NOT EXISTS quantnifty_learning_events (event_id TEXT PRIMARY KEY, kind TEXT NOT NULL, day TEXT, timestamp TEXT, payload JSONB NOT NULL, stored_at TIMESTAMPTZ NOT NULL DEFAULT NOW())")
        cur.execute("CREATE TABLE IF NOT EXISTS quantnifty_paper_trade_locks (day TEXT PRIMARY KEY, trade_id TEXT NOT NULL, acquired_at TIMESTAMPTZ NOT NULL DEFAULT NOW())")
    conn.commit()
    _PG_READY = True


def _pg_append(event: dict[str, Any]) -> dict[str, Any] | None:
    conn = _pg_connection()
    if conn is None:
        return None
    try:
        _ensure_pg(conn)
        with conn.cursor() as cur:
            cur.execute("INSERT INTO quantnifty_learning_events(event_id,kind,day,timestamp,payload) VALUES (%s,%s,%s,%s,%s::jsonb) ON CONFLICT (event_id) DO NOTHING", (event["event_id"], event["kind"], event.get("day"), event.get("timestamp"), _json(event)))
        conn.commit()
        return event
    except Exception:
        conn.rollback()
        return None
    finally:
        conn.close()


def _pg_events(kind: str, day: str | None = None) -> list[dict[str, Any]] | None:
    conn = _pg_connection()
    if conn is None:
        return None
    try:
        _ensure_pg(conn)
        with conn.cursor() as cur:
            if day:
                cur.execute("SELECT payload FROM quantnifty_learning_events WHERE kind=%s AND day=%s ORDER BY timestamp", (kind, day))
            else:
                cur.execute("SELECT payload FROM quantnifty_learning_events WHERE kind=%s ORDER BY timestamp", (kind,))
            return [row[0] for row in cur.fetchall() if isinstance(row[0], dict)]
    except Exception:
        return None
    finally:
        conn.close()


def claim_paper_trade_lock(day: str, trade_id: str) -> bool:
    """Atomically reserve the single paper-trade slot for an IST day.

    PostgreSQL is authoritative in production. The filesystem fallback uses an
    exclusive lock file so two local processes cannot acquire the slot together.
    """
    store = _MEMORY_STORE.get()
    if store is not None:
        day = str(day or "").strip(); trade_id = str(trade_id or "").strip()
        if not day or not trade_id or day in store.locks:
            return False
        store.locks[day] = trade_id
        return True
    day = str(day or "").strip(); trade_id = str(trade_id or "").strip()
    if not day or not trade_id:
        return False
    conn = _pg_connection()
    if conn is not None:
        try:
            _ensure_pg(conn)
            with conn.cursor() as cur:
                cur.execute("INSERT INTO quantnifty_paper_trade_locks(day,trade_id) VALUES (%s,%s) ON CONFLICT (day) DO NOTHING RETURNING trade_id", (day, trade_id))
                row = cur.fetchone()
            conn.commit()
            return bool(row and str(row[0]) == trade_id)
        except Exception:
            conn.rollback()
        finally:
            conn.close()
    claimed = _sqlite_claim_lock(day, trade_id)
    if claimed is not None:
        return claimed
    root = _root(); root.mkdir(parents=True, exist_ok=True); path = root / f"paper_trade_lock_{day}.json"
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(_json({"day": day, "trade_id": trade_id, "acquired_at": _utc_now()}))
        return True
    except FileExistsError:
        return False


def release_paper_trade_lock(day: str, trade_id: str) -> bool:
    store = _MEMORY_STORE.get()
    if store is not None:
        if store.locks.get(str(day or "").strip()) == str(trade_id or "").strip():
            del store.locks[str(day).strip()]
            return True
        return False
    day = str(day or "").strip(); trade_id = str(trade_id or "").strip()
    if not day or not trade_id:
        return False
    conn = _pg_connection()
    if conn is not None:
        try:
            _ensure_pg(conn)
            with conn.cursor() as cur:
                cur.execute("DELETE FROM quantnifty_paper_trade_locks WHERE day=%s AND trade_id=%s", (day, trade_id))
                changed = cur.rowcount > 0
            conn.commit()
            return changed
        except Exception:
            conn.rollback()
        finally:
            conn.close()
    released = _sqlite_release_lock(day, trade_id)
    if released is not None:
        return released
    path = _root() / f"paper_trade_lock_{day}.json"
    try:
        if not path.exists():
            return False
        payload = json.loads(path.read_text(encoding="utf-8"))
        if str(payload.get("trade_id") or "") != trade_id:
            return False
        path.unlink()
        return True
    except (OSError, json.JSONDecodeError):
        return False


def reconcile_paper_trade_lock(day: str, open_trade_ids: set[str]) -> None:
    """Remove a stale lock when no matching OPEN trade remains."""
    store = _MEMORY_STORE.get()
    if store is not None:
        holder = store.locks.get(str(day or "").strip())
        if holder is not None and holder not in open_trade_ids:
            del store.locks[str(day).strip()]
        return
    day = str(day or "").strip()
    conn = _pg_connection()
    if conn is not None:
        try:
            _ensure_pg(conn)
            with conn.cursor() as cur:
                cur.execute("SELECT trade_id FROM quantnifty_paper_trade_locks WHERE day=%s", (day,))
                row = cur.fetchone()
                if row and str(row[0]) not in open_trade_ids:
                    cur.execute("DELETE FROM quantnifty_paper_trade_locks WHERE day=%s", (day,))
            conn.commit()
        except Exception:
            conn.rollback()
        finally:
            conn.close()
        return
    if _sqlite() is not None:
        holder = _sqlite_lock_holder(day)
        if holder is not None and holder not in open_trade_ids:
            _sqlite_release_lock(day)
        return
    path = _root() / f"paper_trade_lock_{day}.json"
    try:
        if not path.exists():
            return
        payload = json.loads(path.read_text(encoding="utf-8"))
        if str(payload.get("trade_id") or "") not in open_trade_ids:
            path.unlink()
    except (OSError, json.JSONDecodeError):
        return


def _append(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    timestamp = payload.get("timestamp") or _utc_now()
    identity = payload.get("trade_id") or payload.get("decision_id") or payload.get("snapshot_id") or ""
    lifecycle = payload.get("lifecycle") or payload.get("status") or ""
    event_id = f"{kind}:{identity}:{lifecycle}:{timestamp}" if identity else f"{kind}:{timestamp}"
    event = {"schema_version": SCHEMA_VERSION, "event_id": event_id, "kind": kind, "stored_at": _utc_now(), **payload}
    store = _MEMORY_STORE.get()
    if store is not None:
        store.events.append(event)
        return event
    if _pg_append(event) is not None:
        return event
    if _sqlite_append(event) is not None:
        return event
    root = _root(); root.mkdir(parents=True, exist_ok=True)
    path = root / f"{kind}.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(_json(event) + "\n")
    return event


def record_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    timestamp = snapshot.get("timestamp")
    return _append("snapshots", {"timestamp": timestamp, "day": trading_day(timestamp), "snapshot": snapshot})


def record_decision(snapshot: dict[str, Any], decision: dict[str, Any]) -> dict[str, Any]:
    timestamp = snapshot.get("timestamp")
    return _append("decisions", {"timestamp": timestamp, "day": trading_day(timestamp), "strategy": decision.get("strategy"), "decision": decision})


def record_outcome(outcome: dict[str, Any]) -> dict[str, Any]:
    timestamp = outcome.get("timestamp") or outcome.get("exit_timestamp") or outcome.get("entry_timestamp")
    day = outcome.get("day") or trading_day(outcome.get("entry_timestamp") or timestamp)
    return _append("outcomes", {**outcome, "timestamp": timestamp, "day": day, "outcome": outcome})


def record_range_outcome(trade: dict[str, Any]) -> dict[str, Any]:
    """Range-day hedged paper trades (expiry-day iron condor). Kept apart from
    ``outcomes`` so they never count toward the directional caps or locks."""
    timestamp = trade.get("exit_timestamp") or trade.get("entry_timestamp")
    return _append("range_outcomes", {"timestamp": timestamp, "day": trade.get("day") or trading_day(timestamp), "trade_id": trade.get("trade_id"), "lifecycle": trade.get("lifecycle"), "trade": trade})


def record_research(research: dict[str, Any]) -> dict[str, Any]:
    return _append("research", {"timestamp": research.get("timestamp"), "day": research.get("day"), "research": research})


def record_control(control: dict[str, Any]) -> dict[str, Any]:
    timestamp = control.get("timestamp") or _utc_now()
    day = control.get("day") or trading_day(timestamp)
    return _append("paper_controls", {**control, "timestamp": timestamp, "day": day})


def load_snapshots(day: str | None = None) -> list[dict[str, Any]]:
    events = _memory_events("snapshots", day)
    if events is None:
        events = _pg_events("snapshots", day)
    if events is None:
        events = _sqlite_events("snapshots", day)
    if events is None:
        events = _read_jsonl(_root() / "snapshots.jsonl")
        if day:
            events = [e for e in events if str(e.get("day") or "") == day]
    values = [e.get("snapshot") for e in events if isinstance(e.get("snapshot"), dict)]
    return sorted(values, key=lambda v: str(v.get("timestamp") or ""))


def load_events(kind: str, day: str | None = None) -> list[dict[str, Any]]:
    events = _memory_events(kind, day)
    if events is None:
        events = _pg_events(kind, day)
    if events is None:
        events = _sqlite_events(kind, day)
    if events is None:
        events = _read_jsonl(_root() / f"{kind}.jsonl")
        if day:
            events = [e for e in events if str(e.get("day") or "") == day]
    return events


def learning_status() -> dict[str, Any]:
    if _database_url():
        conn = _pg_connection()
        if conn is not None:
            try:
                _ensure_pg(conn)
                with conn.cursor() as cur:
                    cur.execute("SELECT kind, COUNT(*) FROM quantnifty_learning_events GROUP BY kind")
                    counts = {str(k): int(v) for k, v in cur.fetchall()}
                return {"configured": True, "durability": "POSTGRESQL", "database_available": True, "snapshots": counts.get("snapshots", 0), "decisions": counts.get("decisions", 0), "outcomes": counts.get("outcomes", 0), "research_runs": counts.get("research", 0)}
            finally:
                conn.close()
        return {"configured": True, "durability": "POSTGRESQL_CONFIGURED_UNAVAILABLE", "database_available": False, "warning": "Configured database could not be reached; filesystem fallback is active."}
    sqlite_conn = _sqlite()
    if sqlite_conn is not None:
        with _SQLITE_LOCK:
            counts = {str(k): int(v) for k, v in sqlite_conn.execute("SELECT kind, COUNT(*) FROM quantnifty_learning_events GROUP BY kind").fetchall()}
        return {"configured": True, "durability": "SQLITE", "path": _sqlite_path(), "database_available": True, "snapshots": counts.get("snapshots", 0), "decisions": counts.get("decisions", 0), "outcomes": counts.get("outcomes", 0), "research_runs": counts.get("research", 0), "controls": counts.get("paper_controls", 0)}
    root = _root()
    return {"configured": True, "root": str(root), "exists": root.exists(), "snapshots": len(_read_jsonl(root / "snapshots.jsonl")), "decisions": len(_read_jsonl(root / "decisions.jsonl")), "outcomes": len(_read_jsonl(root / "outcomes.jsonl")), "research_runs": len(_read_jsonl(root / "research.jsonl")), "durability": "FILESYSTEM_ONLY", "warning": "Configure QUANTNIFTY_DATABASE_URL or DATABASE_URL for durable production storage."}


def stored_days(kind: str = "snapshots") -> list[str]:
    """IST trading days that have stored events of ``kind``, newest first."""
    conn = _sqlite()
    if conn is not None and not _database_url():
        with _SQLITE_LOCK:
            rows = conn.execute("SELECT DISTINCT day FROM quantnifty_learning_events WHERE kind=? AND day IS NOT NULL ORDER BY day DESC", (kind,)).fetchall()
        return [str(r[0]) for r in rows]
    days = {str(e.get("day")) for e in load_events(kind) if e.get("day")}
    return sorted(days, reverse=True)
