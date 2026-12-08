"""Async SQLite database for request logging, true telemetry, cost tracking, and health.

v10 upgrades:
  - WAL journal mode + busy_timeout=5000 for lock-free concurrent reads/writes
  - Non-destructive idempotent schema migration (cached_tokens, reasoning_tokens,
    tokens_estimated, api_key_prefix, attempt_trace, ttft_ms)
  - 100% index-range timestamp predicates (zero date-function full-table scans!)
  - True per-provider request/token/cost/latency stats from requests (cures probe inflation)
  - Bucketed time-series analytics, per-provider p50/p95/p99 latency, and filtered log explorer
"""

from __future__ import annotations

import os
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite

_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "router.db"
_DB: aiosqlite.Connection | None = None
_LATENCY_RING: deque = deque(maxlen=10_000)

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL DEFAULT (datetime('now')),
    request_id TEXT,
    incoming_model TEXT,
    resolved_provider TEXT,
    resolved_model TEXT,
    tier TEXT,
    status_code INTEGER,
    latency_ms INTEGER,
    ttft_ms INTEGER,
    prompt_tokens INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    cached_tokens INTEGER DEFAULT 0,
    reasoning_tokens INTEGER DEFAULT 0,
    tokens_estimated INTEGER DEFAULT 0,
    cost REAL DEFAULT 0,
    error TEXT,
    request_body TEXT,
    response_excerpt TEXT,
    retried INTEGER DEFAULT 0,
    stripped_params TEXT,
    api_key_prefix TEXT,
    attempt_trace TEXT
);

CREATE TABLE IF NOT EXISTS provider_health (
    provider TEXT PRIMARY KEY,
    status TEXT DEFAULT 'healthy',
    consecutive_failures INTEGER DEFAULT 0,
    last_failure TEXT,
    last_success TEXT,
    quarantined_until TEXT,
    total_requests INTEGER DEFAULT 0,
    total_failures INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS api_key_usage (
    key_prefix TEXT PRIMARY KEY,
    usage_count INTEGER DEFAULT 0,
    last_used_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_requests_ts ON requests(timestamp);
CREATE INDEX IF NOT EXISTS idx_requests_provider ON requests(resolved_provider);
CREATE INDEX IF NOT EXISTS idx_requests_status ON requests(status_code);
CREATE INDEX IF NOT EXISTS idx_key_usage ON api_key_usage(key_prefix);
"""

_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("ttft_ms", "INTEGER"),
    ("cached_tokens", "INTEGER DEFAULT 0"),
    ("reasoning_tokens", "INTEGER DEFAULT 0"),
    ("tokens_estimated", "INTEGER DEFAULT 0"),
    ("api_key_prefix", "TEXT"),
    ("attempt_trace", "TEXT"),
)

# Lightweight columns for list/table queries (avoids reading 5-8KB request_body overflow pages)
_SUMMARY_COLS = (
    "id, timestamp, request_id, incoming_model, resolved_provider, resolved_model, "
    "tier, status_code, latency_ms, ttft_ms, prompt_tokens, completion_tokens, "
    "cached_tokens, reasoning_tokens, tokens_estimated, cost, error, retried, "
    "stripped_params, api_key_prefix"
)


def _ensure_dir():
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)


def _period_where_clause(period: str) -> tuple[str, tuple[Any, ...]]:
    """Index-friendly timestamp range predicate (Gate G1: never wraps timestamp in SQL fn)."""
    p = (period or "all").lower()
    if p == "today":
        return ("timestamp >= datetime('now', 'start of day')", ())
    if p == "24h":
        return ("timestamp >= datetime('now', '-24 hours')", ())
    if p == "7d":
        return ("timestamp >= datetime('now', '-7 days')", ())
    if p == "30d":
        return ("timestamp >= datetime('now', '-30 days')", ())
    if p == "month":
        return ("timestamp >= datetime('now', 'start of month')", ())
    return ("1=1", ())


def _percentile(sorted_vals: list[int], pct: int) -> int:
    if not sorted_vals:
        return 0
    idx = int(round((pct / 100.0) * (len(sorted_vals) - 1)))
    return int(sorted_vals[max(0, min(idx, len(sorted_vals) - 1))])


async def get_db() -> aiosqlite.Connection:
    """Return shared SQLite connection with WAL mode and non-destructive v10 migrations."""
    global _DB
    if _DB is None:
        _ensure_dir()
        _DB = await aiosqlite.connect(_DB_PATH)
        _DB.row_factory = aiosqlite.Row
        await _DB.execute("PRAGMA journal_mode=WAL")
        await _DB.execute("PRAGMA synchronous=NORMAL")
        await _DB.execute("PRAGMA temp_store=MEMORY")
        await _DB.execute("PRAGMA busy_timeout=5000")
        await _DB.executescript(SCHEMA)

        # Idempotent column migration for existing databases
        cur = await _DB.execute("PRAGMA table_info(requests)")
        existing_cols = {row[1] for row in await cur.fetchall()}
        for col_name, col_def in _MIGRATION_COLUMNS:
            if col_name not in existing_cols:
                await _DB.execute(f"ALTER TABLE requests ADD COLUMN {col_name} {col_def}")
        await _DB.execute(
            "CREATE INDEX IF NOT EXISTS idx_requests_key_ts ON requests(api_key_prefix, timestamp)"
        )
        await _DB.execute(
            "CREATE INDEX IF NOT EXISTS idx_requests_req_id ON requests(request_id)"
        )
        await _DB.commit()
    return _DB


async def init_db():
    await get_db()


async def log_request(
    *,
    request_id: str | None = None,
    incoming_model: str = "",
    resolved_provider: str = "",
    resolved_model: str = "",
    tier: str = "",
    status_code: int = 0,
    latency_ms: int = 0,
    ttft_ms: int | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cached_tokens: int = 0,
    reasoning_tokens: int = 0,
    tokens_estimated: bool = False,
    cost: float = 0.0,
    error: str | None = None,
    request_body: str | None = None,
    response_excerpt: str | None = None,
    retried: bool = False,
    stripped_params: str | None = None,
    api_key_prefix: str | None = None,
    attempt_trace: str | None = None,
) -> int:
    conn = await get_db()
    cursor = await conn.execute(
        """INSERT INTO requests
           (request_id, incoming_model, resolved_provider, resolved_model,
            tier, status_code, latency_ms, ttft_ms, prompt_tokens, completion_tokens,
            cached_tokens, reasoning_tokens, tokens_estimated, cost, error,
            request_body, response_excerpt, retried, stripped_params,
            api_key_prefix, attempt_trace)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            request_id,
            incoming_model,
            resolved_provider,
            resolved_model,
            tier,
            status_code,
            latency_ms,
            ttft_ms,
            int(prompt_tokens or 0),
            int(completion_tokens or 0),
            int(cached_tokens or 0),
            int(reasoning_tokens or 0),
            1 if tokens_estimated else 0,
            float(cost or 0.0),
            error[:1000] if error else None,
            request_body[:8500] if request_body else None,
            response_excerpt[:2000] if response_excerpt else None,
            1 if retried else 0,
            stripped_params,
            api_key_prefix,
            attempt_trace[:4000] if attempt_trace else None,
        ),
    )
    await conn.commit()
    if latency_ms and 200 <= status_code < 300:
        _LATENCY_RING.append(latency_ms)
    return int(cursor.lastrowid or 0)


async def get_recent_requests(limit: int = 50) -> list[dict[str, Any]]:
    conn = await get_db()
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute(
        f"SELECT {_SUMMARY_COLS} FROM requests ORDER BY timestamp DESC, id DESC LIMIT ?", (limit,)
    )
    rows = await cursor.fetchall()
    return [dict(r) for r in rows]


async def query_requests(
    *,
    limit: int = 50,
    offset: int = 0,
    provider: str = "",
    model: str = "",
    status_class: str = "",
    tier: str = "",
    retried: bool | None = None,
    search: str = "",
    period: str = "all",
) -> dict[str, Any]:
    """Server-side filtered & paginated request explorer (zero request_body blob reads)."""
    conn = await get_db()
    conn.row_factory = aiosqlite.Row

    clauses: list[str] = []
    params: list[Any] = []

    p_sql, p_args = _period_where_clause(period)
    if p_sql != "1=1":
        clauses.append(p_sql)
        params.extend(p_args)

    if provider:
        clauses.append("resolved_provider = ?")
        params.append(provider)
    if tier:
        clauses.append("tier = ?")
        params.append(tier)
    if model:
        clauses.append("(resolved_model LIKE ? OR incoming_model LIKE ?)")
        params.extend([f"%{model}%", f"%{model}%"])
    if status_class == "2xx":
        clauses.append("(status_code >= 200 AND status_code < 300)")
    elif status_class == "4xx":
        clauses.append("(status_code >= 400 AND status_code < 500)")
    elif status_class == "5xx":
        clauses.append("status_code >= 500")
    elif status_class == "err":
        clauses.append("status_code >= 400")
    if retried is True:
        clauses.append("retried = 1")

    if search:
        q = f"%{search.strip()}%"
        clauses.append(
            "(resolved_model LIKE ? OR incoming_model LIKE ? OR resolved_provider LIKE ? "
            "OR request_id LIKE ? OR COALESCE(error, '') LIKE ?)"
        )
        params.extend([q, q, q, q, q])

    where_sql = " AND ".join(clauses) if clauses else "1=1"
    safe_limit = max(1, min(int(limit or 50), 250))
    safe_offset = max(0, int(offset or 0))

    sum_cur = await conn.execute(
        f"""SELECT
                COUNT(*),
                COALESCE(SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(prompt_tokens), 0),
                COALESCE(SUM(completion_tokens), 0),
                COALESCE(SUM(cost), 0),
                COALESCE(AVG(CASE WHEN latency_ms > 0 THEN latency_ms END), 0)
            FROM requests WHERE {where_sql}""",
        params,
    )
    srow = await sum_cur.fetchone()
    total = int(srow[0] or 0)

    list_cur = await conn.execute(
        f"SELECT {_SUMMARY_COLS} FROM requests WHERE {where_sql} ORDER BY timestamp DESC, id DESC LIMIT ? OFFSET ?",
        [*params, safe_limit, safe_offset],
    )
    items = [dict(r) for r in await list_cur.fetchall()]

    return {
        "items": items,
        "total": total,
        "limit": safe_limit,
        "offset": safe_offset,
        "summary": {
            "total": total,
            "errors": int(srow[1] or 0),
            "prompt_tokens": int(srow[2] or 0),
            "completion_tokens": int(srow[3] or 0),
            "total_tokens": int(srow[2] or 0) + int(srow[3] or 0),
            "total_cost": round(float(srow[4] or 0.0), 4),
            "avg_latency_ms": int(round(float(srow[5] or 0.0))),
        },
    }


async def get_request_by_id(req_id: int) -> dict[str, Any] | None:
    conn = await get_db()
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute("SELECT * FROM requests WHERE id = ?", (req_id,))
    row = await cursor.fetchone()
    return dict(row) if row else None


async def get_daily_stats(period: str = "today") -> dict[str, Any]:
    """Aggregate KPI stats for the requested time window using index range scan."""
    conn = await get_db()
    where_sql, args = _period_where_clause(period)
    cursor = await conn.execute(
        f"""SELECT
                COUNT(*) as total,
                COALESCE(SUM(cost), 0) as total_cost,
                COALESCE(SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END), 0) as errors,
                COALESCE(SUM(prompt_tokens), 0) as prompt_tokens,
                COALESCE(SUM(completion_tokens), 0) as completion_tokens,
                COALESCE(SUM(cached_tokens), 0) as cached_tokens,
                COALESCE(SUM(reasoning_tokens), 0) as reasoning_tokens,
                COALESCE(SUM(CASE WHEN tokens_estimated = 1 THEN 1 ELSE 0 END), 0) as estimated_requests,
                COALESCE(SUM(CASE WHEN retried = 1 THEN 1 ELSE 0 END), 0) as retried_requests,
                COALESCE(AVG(CASE WHEN latency_ms > 0 AND status_code < 400 THEN latency_ms END), 0) as avg_latency_ms,
                COALESCE(AVG(CASE WHEN ttft_ms > 0 AND status_code < 400 THEN ttft_ms END), 0) as avg_ttft_ms
            FROM requests WHERE {where_sql}""",
        args,
    )
    row = await cursor.fetchone()
    total = int(row[0] or 0)
    errors = int(row[2] or 0)
    pt = int(row[3] or 0)
    ct = int(row[4] or 0)
    return {
        "period": period,
        "total": total,
        "total_cost": round(float(row[1] or 0.0), 4),
        "errors": errors,
        "error_rate": round((errors / total * 100.0), 1) if total else 0.0,
        "success_rate": round(((total - errors) / total * 100.0), 1) if total else 100.0,
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "total_tokens": pt + ct,
        "cached_tokens": int(row[5] or 0),
        "reasoning_tokens": int(row[6] or 0),
        "estimated_requests": int(row[7] or 0),
        "retried_requests": int(row[8] or 0),
        "avg_latency_ms": int(round(float(row[9] or 0.0))),
        "avg_ttft_ms": int(round(float(row[10] or 0.0))),
    }


async def get_timeseries_stats(period: str = "24h") -> dict[str, Any]:
    """Return bucketed time-series metrics for Overview SVG charts."""
    conn = await get_db()
    now = datetime.now(timezone.utc)
    p = (period or "24h").lower()

    if p == "today":
        start_hour = now.replace(hour=0, minute=0, second=0, microsecond=0)
        hours_elapsed = max(1, int((now - start_hour).total_seconds() // 3600) + 1)
        start_str = start_hour.strftime("%Y-%m-%d %H:%M:%S")
        cur = await conn.execute(
            """SELECT
                   substr(timestamp, 1, 13) as bucket_key,
                   COUNT(*),
                   COALESCE(SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(prompt_tokens), 0),
                   COALESCE(SUM(completion_tokens), 0),
                   COALESCE(SUM(cost), 0),
                   COALESCE(AVG(CASE WHEN latency_ms > 0 THEN latency_ms END), 0)
               FROM requests
               WHERE timestamp >= ?
               GROUP BY bucket_key""",
            (start_str,),
        )
        by_key = {r[0]: r for r in await cur.fetchall()}
        buckets = []
        for i in range(hours_elapsed):
            dt = start_hour + timedelta(hours=i)
            bkey = dt.strftime("%Y-%m-%d %H")
            r = by_key.get(bkey)
            pt = int(r[3] or 0) if r else 0
            ct = int(r[4] or 0) if r else 0
            buckets.append({
                "key": bkey,
                "label": dt.strftime("%H:00"),
                "requests": int(r[1] or 0) if r else 0,
                "errors": int(r[2] or 0) if r else 0,
                "prompt_tokens": pt,
                "completion_tokens": ct,
                "total_tokens": pt + ct,
                "cost": round(float(r[5] or 0.0), 4) if r else 0.0,
                "avg_latency_ms": int(round(float(r[6] or 0.0))) if r else 0,
            })
        return {"period": p, "granularity": "hour", "buckets": buckets}

    if p == "24h":
        # 24 hourly buckets ending at current UTC hour
        start_hour = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=23)
        start_str = start_hour.strftime("%Y-%m-%d %H:%M:%S")
        cur = await conn.execute(
            """SELECT
                   substr(timestamp, 1, 13) as bucket_key,
                   COUNT(*),
                   COALESCE(SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(prompt_tokens), 0),
                   COALESCE(SUM(completion_tokens), 0),
                   COALESCE(SUM(cost), 0),
                   COALESCE(AVG(CASE WHEN latency_ms > 0 THEN latency_ms END), 0)
               FROM requests
               WHERE timestamp >= ?
               GROUP BY bucket_key""",
            (start_str,),
        )
        by_key = {r[0]: r for r in await cur.fetchall()}
        buckets = []
        for i in range(24):
            dt = start_hour + timedelta(hours=i)
            bkey = dt.strftime("%Y-%m-%d %H")
            r = by_key.get(bkey)
            pt = int(r[3] or 0) if r else 0
            ct = int(r[4] or 0) if r else 0
            buckets.append({
                "key": bkey,
                "label": dt.strftime("%H:00"),
                "requests": int(r[1] or 0) if r else 0,
                "errors": int(r[2] or 0) if r else 0,
                "prompt_tokens": pt,
                "completion_tokens": ct,
                "total_tokens": pt + ct,
                "cost": round(float(r[5] or 0.0), 4) if r else 0.0,
                "avg_latency_ms": int(round(float(r[6] or 0.0))) if r else 0,
            })
        return {"period": p, "granularity": "hour", "buckets": buckets}

    if p == "all":
        cur = await conn.execute(
            """SELECT
                   substr(timestamp, 1, 7) as bucket_key,
                   COUNT(*),
                   COALESCE(SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(prompt_tokens), 0),
                   COALESCE(SUM(completion_tokens), 0),
                   COALESCE(SUM(cost), 0),
                   COALESCE(AVG(CASE WHEN latency_ms > 0 THEN latency_ms END), 0)
               FROM requests
               WHERE timestamp != ''
               GROUP BY bucket_key
               ORDER BY bucket_key ASC"""
        )
        buckets = []
        for r in await cur.fetchall():
            bkey = str(r[0] or "")
            if len(bkey) < 7:
                continue
            pt = int(r[3] or 0)
            ct = int(r[4] or 0)
            buckets.append({
                "key": bkey,
                "label": bkey,
                "requests": int(r[1] or 0),
                "errors": int(r[2] or 0),
                "prompt_tokens": pt,
                "completion_tokens": ct,
                "total_tokens": pt + ct,
                "cost": round(float(r[5] or 0.0), 4),
                "avg_latency_ms": int(round(float(r[6] or 0.0))),
            })
        return {"period": p, "granularity": "month", "buckets": buckets}

    days = 30 if p == "30d" else 7
    start_day = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    start_str = start_day.strftime("%Y-%m-%d %H:%M:%S")
    cur = await conn.execute(
        """SELECT
               substr(timestamp, 1, 10) as bucket_key,
               COUNT(*),
               COALESCE(SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END), 0),
               COALESCE(SUM(prompt_tokens), 0),
               COALESCE(SUM(completion_tokens), 0),
               COALESCE(SUM(cost), 0),
               COALESCE(AVG(CASE WHEN latency_ms > 0 THEN latency_ms END), 0)
           FROM requests
           WHERE timestamp >= ?
           GROUP BY bucket_key""",
        (start_str,),
    )
    by_key = {r[0]: r for r in await cur.fetchall()}
    buckets = []
    for i in range(days):
        dt = start_day + timedelta(days=i)
        bkey = dt.strftime("%Y-%m-%d")
        r = by_key.get(bkey)
        pt = int(r[3] or 0) if r else 0
        ct = int(r[4] or 0) if r else 0
        buckets.append({
            "key": bkey,
            "label": dt.strftime("%b %d"),
            "requests": int(r[1] or 0) if r else 0,
            "errors": int(r[2] or 0) if r else 0,
            "prompt_tokens": pt,
            "completion_tokens": ct,
            "total_tokens": pt + ct,
            "cost": round(float(r[5] or 0.0), 4) if r else 0.0,
            "avg_latency_ms": int(round(float(r[6] or 0.0))) if r else 0,
        })
    return {"period": p, "granularity": "day", "buckets": buckets}


async def get_provider_stats(period: str = "all") -> list[dict[str, Any]]:
    """Per-provider circuit state joined with TRUE inference counts from `requests`."""
    from .config import get_config

    cfg = get_config()
    _cb = cfg.get("circuit_breaker", {})
    _recovery = int(_cb.get("recovery_timeout", 60))

    conn = await get_db()
    conn.row_factory = aiosqlite.Row

    # Self-heal stale degraded & expired quarantine rows
    await conn.execute(
        """UPDATE provider_health
              SET status='healthy', consecutive_failures=0, quarantined_until=NULL
            WHERE status='degraded'
              AND (last_failure IS NULL OR datetime(last_failure) < datetime('now', '-' || ? || ' seconds'))""",
        (_recovery,),
    )
    await conn.execute(
        """UPDATE provider_health
              SET status='healthy', consecutive_failures=0, quarantined_until=NULL
            WHERE status='quarantined'
              AND quarantined_until IS NOT NULL
              AND datetime(quarantined_until) < datetime('now')"""
    )
    await conn.commit()

    cfg_providers = list(cfg.get("providers", {}).keys())
    h_cur = await conn.execute(
        """SELECT provider, status, consecutive_failures,
                  last_failure, last_success, quarantined_until
           FROM provider_health"""
    )
    health_map = {r["provider"]: dict(r) for r in await h_cur.fetchall()}

    where_sql, args = _period_where_clause(period)
    r_cur = await conn.execute(
        f"""SELECT
                resolved_provider,
                COUNT(*) as req_cnt,
                COALESCE(SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END), 0) as err_cnt,
                COALESCE(SUM(prompt_tokens), 0) as pt,
                COALESCE(SUM(completion_tokens), 0) as ct,
                COALESCE(SUM(cost), 0) as cost_sum,
                COALESCE(AVG(CASE WHEN latency_ms > 0 AND status_code < 400 THEN latency_ms END), 0) as avg_lat
            FROM requests
            WHERE {where_sql} AND resolved_provider != ''
            GROUP BY resolved_provider""",
        args,
    )
    req_map = {r[0]: r for r in await r_cur.fetchall()}

    result: list[dict[str, Any]] = []
    for pname in cfg_providers:
        h = health_map.get(pname, {})
        rm = req_map.get(pname)
        reqs = int(rm[1] or 0) if rm else 0
        fails = int(rm[2] or 0) if rm else 0
        pt = int(rm[3] or 0) if rm else 0
        ct = int(rm[4] or 0) if rm else 0
        result.append({
            "provider": pname,
            "status": h.get("status", "healthy"),
            "consecutive_failures": int(h.get("consecutive_failures") or 0),
            "last_failure": h.get("last_failure"),
            "last_success": h.get("last_success"),
            "quarantined_until": h.get("quarantined_until"),
            "total_requests": reqs,
            "total_failures": fails,
            "prompt_tokens": pt,
            "completion_tokens": ct,
            "total_tokens": pt + ct,
            "total_cost": round(float(rm[5] or 0.0), 4) if rm else 0.0,
            "avg_latency_ms": int(round(float(rm[6] or 0.0))) if rm else 0,
        })
    return result


async def update_provider_health(
    provider: str,
    success: bool,
    error: str = "",
    *,
    count_request: bool = True,
):
    """Update circuit-breaker state. Background health probes pass count_request=False!"""
    now = datetime.now(timezone.utc).isoformat()
    from .config import get_config

    _cfg = get_config()
    _cb = _cfg.get("circuit_breaker", {})
    _enabled = _cb.get("enabled", True)
    _threshold = int(_cb.get("failure_threshold", 3))
    _recovery = int(_cb.get("recovery_timeout", 60))
    inc = 1 if count_request else 0
    conn = await get_db()

    if success:
        await conn.execute(
            """INSERT INTO provider_health (provider, status, consecutive_failures,
                last_success, total_requests, total_failures, quarantined_until)
               VALUES (?, 'healthy', 0, ?, ?, 0, NULL)
               ON CONFLICT(provider) DO UPDATE SET
                status='healthy',
                consecutive_failures=0,
                quarantined_until=NULL,
                last_success=excluded.last_success,
                total_requests=provider_health.total_requests + ?""",
            (provider, now, inc, inc),
        )
    else:
        await conn.execute(
            """INSERT INTO provider_health (provider, status, consecutive_failures,
                last_failure, total_requests, total_failures)
               VALUES (?, 'degraded', 1, ?, ?, ?)
               ON CONFLICT(provider) DO UPDATE SET
                consecutive_failures=provider_health.consecutive_failures + 1,
                last_failure=excluded.last_failure,
                total_requests=provider_health.total_requests + ?,
                total_failures=provider_health.total_failures + ?,
                status=CASE WHEN ? AND provider_health.consecutive_failures + 1 >= ?
                    THEN 'quarantined' ELSE 'degraded' END,
                quarantined_until=CASE WHEN ? AND provider_health.consecutive_failures + 1 >= ?
                    THEN datetime('now', '+' || ? || ' seconds') ELSE NULL END""",
            (
                provider,
                now,
                inc,
                inc,
                inc,
                inc,
                1 if _enabled else 0,
                _threshold,
                1 if _enabled else 0,
                _threshold,
                _recovery,
            ),
        )
    await conn.commit()


async def cleanup_provider_health(provider: str):
    conn = await get_db()
    await conn.execute("DELETE FROM provider_health WHERE provider = ?", (provider,))
    await conn.commit()


async def reset_provider_quarantine(provider: str | None = None):
    conn = await get_db()
    if provider:
        await conn.execute(
            "UPDATE provider_health SET status='healthy', consecutive_failures=0, quarantined_until=NULL WHERE provider=?",
            (provider,),
        )
    else:
        await conn.execute(
            "UPDATE provider_health SET status='healthy', consecutive_failures=0, quarantined_until=NULL"
        )
    await conn.commit()


async def get_token_stats() -> dict[str, Any]:
    """Token usage aggregated by time periods using index range seeks."""
    conn = await get_db()
    result: dict[str, Any] = {"periods": {}}
    for label in ("today", "24h", "7d", "30d", "all"):
        where_sql, args = _period_where_clause(label)
        cursor = await conn.execute(
            f"""SELECT
                    COALESCE(SUM(prompt_tokens), 0),
                    COALESCE(SUM(completion_tokens), 0),
                    COALESCE(SUM(cached_tokens), 0),
                    COALESCE(SUM(reasoning_tokens), 0),
                    COALESCE(SUM(cost), 0),
                    COUNT(*)
                FROM requests WHERE {where_sql}""",
            args,
        )
        row = await cursor.fetchone()
        prompt, completion = int(row[0] or 0), int(row[1] or 0)
        result["periods"][label] = {
            "prompt": prompt,
            "completion": completion,
            "total": prompt + completion,
            "cached": int(row[2] or 0),
            "reasoning": int(row[3] or 0),
            "cost": round(float(row[4] or 0.0), 4),
            "requests": int(row[5] or 0),
        }
    all_p = result["periods"]["all"]
    result["total_prompt"] = all_p["prompt"]
    result["total_completion"] = all_p["completion"]
    result["total_all"] = all_p["total"]
    return result


async def get_leaderboard(
    sort: str = "requests",
    period: str = "all",
    direction: str = "desc",
) -> list[dict[str, Any]]:
    """Model ranking by requests, tokens, cost, or latency with volume tie-breaking."""
    where_sql, args = _period_where_clause(period)
    sort_col_map = {
        "requests": "req_count",
        "prompt_tokens": "sum_prompt",
        "completion_tokens": "sum_completion",
        "total_tokens": "sum_total",
        "cost": "sum_cost",
        "latency": "avg_lat",
    }
    sort_col = sort_col_map.get(sort, "req_count")
    dir_sql = "ASC" if direction == "asc" else "DESC"

    conn = await get_db()
    cursor = await conn.execute(
        f"""SELECT
                resolved_model,
                resolved_provider,
                COUNT(*) as req_count,
                COALESCE(SUM(prompt_tokens), 0) as sum_prompt,
                COALESCE(SUM(completion_tokens), 0) as sum_completion,
                COALESCE(SUM(prompt_tokens), 0) + COALESCE(SUM(completion_tokens), 0) as sum_total,
                COALESCE(SUM(cost), 0) as sum_cost,
                COALESCE(AVG(CASE WHEN latency_ms > 0 AND status_code < 400 THEN latency_ms END), 0) as avg_lat,
                COALESCE(SUM(CASE WHEN status_code < 400 THEN 1 ELSE 0 END), 0) as ok_count
            FROM requests
            WHERE {where_sql}
              AND resolved_model != ''
            GROUP BY resolved_model, resolved_provider
            ORDER BY {sort_col} {dir_sql}, sum_total DESC""",
        args,
    )
    rows = await cursor.fetchall()
    result = []
    for rank, row in enumerate(rows, 1):
        reqs = int(row[2] or 0)
        ok_cnt = int(row[8] or 0)
        result.append({
            "rank": rank,
            "model": row[0],
            "provider": row[1],
            "requests": reqs,
            "prompt_tokens": int(row[3] or 0),
            "completion_tokens": int(row[4] or 0),
            "total_tokens": int(row[5] or 0),
            "cost": round(float(row[6] or 0.0), 4),
            "avg_latency_ms": int(round(float(row[7] or 0.0))),
            "success_rate": round((ok_cnt / reqs * 100.0), 1) if reqs else 100.0,
        })
    return result


async def is_quarantined(provider: str, threshold: int = 3) -> bool:
    from .config import get_config

    _cb = get_config().get("circuit_breaker", {})
    if not _cb.get("enabled", True):
        return False
    conn = await get_db()
    cursor = await conn.execute(
        "SELECT quarantined_until FROM provider_health WHERE provider = ?",
        (provider,),
    )
    row = await cursor.fetchone()
    if row and row[0]:
        try:
            qu = datetime.fromisoformat(row[0])
            if qu.tzinfo is None:
                qu = qu.replace(tzinfo=timezone.utc)
            return datetime.now(timezone.utc) < qu
        except (ValueError, TypeError):
            return False
    return False


async def get_monthly_cost() -> float:
    """Sum of costs from the start of the current month using index range scan."""
    conn = await get_db()
    where_sql, args = _period_where_clause("month")
    cursor = await conn.execute(
        f"SELECT COALESCE(SUM(cost), 0) FROM requests WHERE {where_sql}",
        args,
    )
    row = await cursor.fetchone()
    return round(float(row[0] or 0.0), 4)


async def get_latency_stats(period: str = "7d") -> dict[str, Any]:
    """True per-provider p50/p95/p99/mean latency & TTFT percentiles from SQLite."""
    conn = await get_db()
    where_sql, args = _period_where_clause(period)
    cursor = await conn.execute(
        f"""SELECT resolved_provider, latency_ms, ttft_ms
            FROM requests
            WHERE {where_sql}
              AND resolved_provider != ''
              AND status_code >= 200 AND status_code < 300
              AND latency_ms > 0
            ORDER BY timestamp DESC, id DESC
            LIMIT 25000""",
        args,
    )
    by_prov: dict[str, list[int]] = defaultdict(list)
    ttft_by_prov: dict[str, list[int]] = defaultdict(list)
    for prov, lat, ttft in await cursor.fetchall():
        by_prov[prov].append(int(lat))
        if ttft and int(ttft) > 0:
            ttft_by_prov[prov].append(int(ttft))

    providers_out: list[dict[str, Any]] = []
    for prov in sorted(by_prov.keys()):
        vals = sorted(by_prov[prov])
        tvals = sorted(ttft_by_prov.get(prov, []))
        providers_out.append({
            "provider": prov,
            "count": len(vals),
            "p50": _percentile(vals, 50),
            "p95": _percentile(vals, 95),
            "p99": _percentile(vals, 99),
            "min": vals[0],
            "max": vals[-1],
            "avg": int(round(sum(vals) / len(vals))),
            "ttft_p50": _percentile(tvals, 50) if tvals else None,
        })
    providers_out.sort(key=lambda x: x["count"], reverse=True)
    return {"period": period, "providers": providers_out}


async def export_logs(days: int = 7) -> list[dict[str, Any]]:
    conn = await get_db()
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute(
        f"SELECT {_SUMMARY_COLS} FROM requests WHERE timestamp >= datetime('now', ?) ORDER BY timestamp DESC, id DESC",
        (f"-{int(days)} days",),
    )
    rows = await cursor.fetchall()
    return [dict(r) for r in rows]


async def increment_key_usage(key_prefix: str):
    now = datetime.now(timezone.utc).isoformat()
    conn = await get_db()
    await conn.execute(
        """INSERT INTO api_key_usage (key_prefix, usage_count, last_used_at)
           VALUES (?, 1, ?)
           ON CONFLICT(key_prefix) DO UPDATE SET
            usage_count=api_key_usage.usage_count + 1,
            last_used_at=excluded.last_used_at""",
        (key_prefix, now),
    )
    await conn.commit()


async def get_key_usage(key_prefix: str) -> int:
    conn = await get_db()
    cursor = await conn.execute(
        "SELECT usage_count FROM api_key_usage WHERE key_prefix = ?",
        (key_prefix,),
    )
    row = await cursor.fetchone()
    return int(row[0]) if row else 0


async def get_api_key_window_usage(key_prefix: str, quota_period: str | None) -> int:
    """Count real inference requests for an API key inside its quota_period window."""
    if not key_prefix:
        return 0
    conn = await get_db()
    p = (quota_period or "").lower()
    if p == "day":
        w_sql = "timestamp >= datetime('now', 'start of day')"
    elif p == "week":
        w_sql = "timestamp >= datetime('now', '-7 days')"
    elif p == "month":
        w_sql = "timestamp >= datetime('now', 'start of month')"
    else:
        cur = await conn.execute(
            "SELECT COUNT(*) FROM requests WHERE api_key_prefix = ?",
            (key_prefix,),
        )
        row = await cur.fetchone()
        db_cnt = int(row[0] or 0)
        return db_cnt if db_cnt > 0 else await get_key_usage(key_prefix)

    cur = await conn.execute(
        f"SELECT COUNT(*) FROM requests WHERE api_key_prefix = ? AND {w_sql}",
        (key_prefix,),
    )
    row = await cur.fetchone()
    return int(row[0] or 0)


async def get_db_diagnostics() -> dict[str, Any]:
    """Return SQLite storage size, WAL mode, and total row counts for Settings -> General."""
    conn = await get_db()
    cur = await conn.execute("SELECT COUNT(*), MIN(timestamp), MAX(timestamp) FROM requests")
    row = await cur.fetchone()
    j_cur = await conn.execute("PRAGMA journal_mode")
    j_mode = (await j_cur.fetchone())[0]
    size_bytes = os.path.getsize(_DB_PATH) if _DB_PATH.exists() else 0
    return {
        "db_path": str(_DB_PATH),
        "size_mb": round(size_bytes / (1024 * 1024), 2),
        "journal_mode": str(j_mode),
        "total_requests": int(row[0] or 0),
        "oldest_request": row[1],
        "newest_request": row[2],
    }
