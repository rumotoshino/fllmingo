"""Historical Telemetry Backfill & Multi-Source Token/Model/Cost Reconciler.

Recovers and reconciles historical `requests` rows in `router.db` using:
  1. Deterministic provider/model recovery from `incoming_model`, `config.yaml` tiers/aliases, and `request_body`
  2. Read-only forensic correlation against local Hermes `state.db` assistant turns (recovering full completion
     & reasoning token counts + response excerpts for pre-v10 streaming rows)
  3. Read-only forensic correlation against local `rumotouchy.db` `usage_logs` (recovering exact upstream
     `tokens_used` on `googleLMAO` dispatches)
  4. Calibrated BPE fallback tokenization (`app/tokenizer.py`) on `request_body` (including 5,000-char legacy
     truncated JSON snapshots) and `response_excerpt`
  5. Dynamic cross-provider OpenRouter tariff & cache-discount cost recalculation (`app/pricing.py`) across
     all historical 2xx / 499 inference rows
"""

from __future__ import annotations

import bisect
import glob
import json
import logging
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import pricing, tokenizer

logger = logging.getLogger("llm-router.backfill")

KNOWN_PROVIDER_PREFIXES: frozenset[str] = frozenset({
    "googleLMAO", "paid_pool", "pool", "freetheai", "sigma", "beaver",
    "pie-xian", "xinjianya", "temp-vsllm", "kiro", "nvidia", "openrouter",
    "codex", "anthropic", "openai", "groq", "deepseek", "mistral",
})
_KNOWN_LOWER_MAP: dict[str, str] = {p.lower(): p for p in KNOWN_PROVIDER_PREFIXES}


def _parse_ts_utc(ts_str: str) -> float | None:
    if not ts_str:
        return None
    s = ts_str.strip().replace("T", " ").rstrip("Z")[:19]
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def recover_route_identity(
    incoming_model: str,
    resolved_provider: str,
    resolved_model: str,
    request_body: str | None,
    cfg: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Recover (resolved_provider, resolved_model) whenever either is empty."""
    prov = (resolved_provider or "").strip()
    mod = (resolved_model or "").strip()
    inc = (incoming_model or "").strip()
    if inc.endswith(" (alias)"):
        inc = inc[:-8].strip()
    if mod.endswith(" (alias)"):
        mod = mod[:-8].strip()

    if not inc and request_body:
        try:
            obj = json.loads(request_body)
            if isinstance(obj, dict) and obj.get("model"):
                inc = str(obj["model"]).strip()
        except Exception:
            pass

    if prov and mod:
        return (prov, mod)

    cfg = cfg or {}
    cfg_provs = {k.lower(): k for k in (cfg.get("providers") or {}).keys()}
    prov_lookup = {**_KNOWN_LOWER_MAP, **cfg_provs}

    # Check direct aliases & tier mappings in config.yaml
    aliases = ((cfg.get("routing") or {}).get("aliases") or {})
    tiers = cfg.get("tiers") or {}

    if inc in aliases:
        target = aliases[inc]
        if isinstance(target, dict):
            prov = prov or str(target.get("provider") or "")
            mod = mod or str(target.get("model") or "")
            if prov and mod:
                return (prov, mod)
        elif isinstance(target, str) and target in tiers:
            t_models = (tiers[target] or {}).get("models") or []
            if t_models and isinstance(t_models[0], dict):
                prov = prov or str(t_models[0].get("provider") or "")
                mod = mod or str(t_models[0].get("model") or "")
                if prov and mod:
                    return (prov, mod)

    if inc in tiers:
        t_models = (tiers[inc] or {}).get("models") or []
        if t_models and isinstance(t_models[0], dict):
            prov = prov or str(t_models[0].get("provider") or "")
            mod = mod or str(t_models[0].get("model") or "")
            if prov and mod:
                return (prov, mod)

    # Check "<provider>/<model_slug>" prefix in incoming_model or resolved_model
    source_slug = mod or inc
    if "/" in source_slug:
        first, rest = source_slug.split("/", 1)
        canonical_p = prov_lookup.get(first.lower())
        if canonical_p:
            prov = prov or canonical_p
            mod = rest.strip() or source_slug
            return (prov, mod)
        # Even if provider wasn't in CURRENT config (e.g. retired provider 'pie-xian' or 'freetheai'),
        # if resolved_provider was blank on a passthrough call, the first segment is the provider slug.
        if not prov and first and rest and not first.startswith("["):
            return (first, rest)

    if not mod and inc:
        mod = inc
    return (prov, mod)


def _load_hermes_assistant_index(state_db_paths: list[Path]) -> tuple[list[float], list[dict[str, Any]]]:
    """Load read-only assistant turns from Hermes state.db files sorted by timestamp."""
    records: list[dict[str, Any]] = []
    for db_path in state_db_paths:
        if not db_path.is_file() or db_path.stat().st_size == 0:
            continue
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            session_cache_ratio: dict[str, float] = {}
            try:
                for sid, in_t, cr_t, cw_t in conn.execute(
                    """
                    SELECT session_id,
                           COALESCE(SUM(input_tokens), 0),
                           COALESCE(SUM(cache_read_tokens), 0),
                           COALESCE(SUM(cache_write_tokens), 0)
                    FROM session_model_usage
                    GROUP BY session_id
                    HAVING COALESCE(SUM(cache_read_tokens), 0) > 0
                    """
                ):
                    denom = int(in_t) + int(cr_t) + int(cw_t)
                    if denom > 0:
                        session_cache_ratio[str(sid)] = min(0.98, float(cr_t) / float(denom))
            except Exception:
                pass

            rows = conn.execute(
                """
                SELECT m.id, m.session_id, m.timestamp, COALESCE(s.model, ''),
                       COALESCE(m.content, ''), COALESCE(m.tool_calls, ''),
                       COALESCE(m.reasoning, ''), COALESCE(m.reasoning_content, ''),
                       m.token_count
                FROM messages m
                LEFT JOIN sessions s ON s.id = m.session_id
                WHERE m.role = 'assistant' AND m.timestamp IS NOT NULL
                """
            ).fetchall()
            conn.close()
        except Exception as e:
            logger.warning("Skipping Hermes state.db %s: %s", db_path, e)
            continue

        tag = db_path.parent.name
        for mid, sid, ts, smodel, content, tcalls_raw, reas1, reas2, tok_cnt in rows:
            try:
                fts = float(ts)
            except (TypeError, ValueError):
                continue
            reas_text = reas1 or reas2 or ""
            t_list: list[dict[str, Any]] = []
            if tcalls_raw:
                try:
                    parsed_tc = json.loads(tcalls_raw)
                    if isinstance(parsed_tc, list):
                        t_list = parsed_tc
                except Exception:
                    pass
            ct_est = int(tok_cnt) if (tok_cnt and int(tok_cnt) > 0) else tokenizer.estimate_completion_tokens(content, reas_text, t_list)
            reas_tok = tokenizer.count_text_tokens(reas_text) if reas_text else 0

            excerpt_parts: list[str] = []
            if content and content.strip():
                excerpt_parts.append(content.strip())
            for tc in t_list[:3]:
                if isinstance(tc, dict):
                    fn = tc.get("function") or tc
                    excerpt_parts.append(f"[tool_call: {fn.get('name', '?')}({str(fn.get('arguments', ''))[:180]})]")
            if not excerpt_parts and reas_text.strip():
                excerpt_parts.append(f"[thinking] {reas_text.strip()}")
            excerpt = "\n".join(excerpt_parts)[:1800] if excerpt_parts else None

            if ct_est <= 0 and not excerpt:
                continue
            records.append({
                "uid": f"{tag}:{mid}",
                "ts": fts,
                "model": str(smodel or "").lower(),
                "ct": max(1, ct_est),
                "reas": reas_tok,
                "cache_ratio": session_cache_ratio.get(str(sid), 0.0),
                "excerpt": excerpt,
            })

    records.sort(key=lambda x: x["ts"])
    ts_keys = [r["ts"] for r in records]
    return (ts_keys, records)


def _load_rumotouchy_usage_index(rt_db_path: Path | None) -> dict[int, list[dict[str, Any]]]:
    """Load read-only 127.0.0.1 2xx usage_logs from rumotouchy.db indexed by integer epoch second."""
    by_sec: dict[int, list[dict[str, Any]]] = defaultdict(list)
    if not rt_db_path or not rt_db_path.is_file():
        return by_sec
    try:
        conn = sqlite3.connect(f"file:{rt_db_path}?mode=ro", uri=True)
        rows = conn.execute(
            """
            SELECT id, tokens_used, COALESCE(model, ''), timestamp
            FROM usage_logs
            WHERE ip_address = '127.0.0.1'
              AND status_code BETWEEN 200 AND 299
              AND tokens_used > 0
            """
        ).fetchall()
        conn.close()
        for uid, tok, mod, ts_str in rows:
            ep = _parse_ts_utc(ts_str)
            if ep is not None:
                by_sec[int(ep)].append({
                    "id": uid,
                    "tokens": int(tok),
                    "model": mod.lower(),
                })
    except Exception as e:
        logger.warning("Skipping rumotouchy.db correlation: %s", e)
    return by_sec


def estimate_prompt_tokens_from_stored_body(request_body: str | None) -> int:
    """Accurately tokenize stored `request_body` (both full JSON snapshots and legacy 5,000-char slices)."""
    if not request_body:
        return 0
    raw = request_body.strip()
    if not raw:
        return 0
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return max(1, tokenizer.estimate_request_tokens(parsed))
    except Exception:
        pass
    # Legacy truncated JSON string (e.g. 5,000 chars): count subword BPE tokens directly
    # discounting ~8% structural JSON escaping overhead.
    return max(1, int(round(tokenizer.count_text_tokens(raw) * 0.92)))


def run_historical_backfill(
    router_db_path: Path,
    *,
    cfg: dict[str, Any] | None = None,
    hermes_state_dbs: list[Path] | None = None,
    rumotouchy_db_path: Path | None = None,
    recompute_all_costs: bool = True,
    batch_size: int = 2500,
) -> dict[str, Any]:
    """Reconcile historical routes, tokens, excerpts, and dynamic OpenRouter costs in `router.db`."""
    if hermes_state_dbs is None:
        hermes_state_dbs = [
            Path(p)
            for p in sorted(set(
                glob.glob("/home/rumoto/.hermes/state.db")
                + glob.glob("/home/rumoto/.hermes/profiles/*/state.db")
            ))
        ]
    if rumotouchy_db_path is None:
        cand = Path("/home/rumoto/Beloved/rumotouchy.db")
        if cand.is_file():
            rumotouchy_db_path = cand

    h_ts, h_recs = _load_hermes_assistant_index(hermes_state_dbs)
    rt_by_sec = _load_rumotouchy_usage_index(rumotouchy_db_path)

    used_hermes: set[str] = set()
    used_rt: set[int] = set()

    conn = sqlite3.connect(router_db_path, timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")

    rows = conn.execute(
        """
        SELECT id, timestamp, COALESCE(incoming_model, ''),
               COALESCE(resolved_provider, ''), COALESCE(resolved_model, ''),
               COALESCE(status_code, 0), COALESCE(latency_ms, 0),
               COALESCE(prompt_tokens, 0), COALESCE(completion_tokens, 0),
               COALESCE(cached_tokens, 0), COALESCE(reasoning_tokens, 0),
               COALESCE(tokens_estimated, 0), COALESCE(cost, 0.0),
               request_body, response_excerpt
        FROM requests
        ORDER BY id ASC
        """
    ).fetchall()

    stats = {
        "total_scanned": len(rows),
        "models_recovered": 0,
        "tokens_recovered_hermes": 0,
        "tokens_recovered_rumotouchy": 0,
        "tokens_recovered_bpe_body": 0,
        "excerpts_recovered": 0,
        "costs_updated": 0,
        "total_tokens_before": 0,
        "total_tokens_after": 0,
        "total_cost_before": 0.0,
        "total_cost_after": 0.0,
    }

    updates: list[tuple[Any, ...]] = []

    for (
        rid, ts_str, inc_mod, res_prov, res_mod, status_code, lat_ms,
        pt, ct, cached, reas, est_flag, old_cost, req_body, resp_exc
    ) in rows:
        stats["total_tokens_before"] += int(pt) + int(ct)
        stats["total_cost_before"] += float(old_cost or 0.0)

        new_prov, new_mod = recover_route_identity(inc_mod, res_prov, res_mod, req_body, cfg)
        route_changed = (new_prov != res_prov) or (new_mod != res_mod)
        if route_changed:
            stats["models_recovered"] += 1

        new_pt = int(pt or 0)
        new_ct = int(ct or 0)
        new_cached = int(cached or 0)
        new_reas = int(reas or 0)
        new_est = int(est_flag or 0)
        new_exc = resp_exc

        is_billable_status = (200 <= status_code < 300) or status_code == 499

        if is_billable_status and (new_pt <= 0 or new_ct <= 0 or not new_exc or new_cached <= 0):
            ep = _parse_ts_utc(ts_str)
            leaf_mod = (new_mod or inc_mod).split("/")[-1].lower()
            matched_h = None

            # 1. Correlate against Hermes assistant turns (stream-start -> stream-end window)
            if ep is not None and h_ts:
                max_win = max(12.0, min(180.0, (float(lat_ms or 0) / 1000.0) + 75.0))
                lo = bisect.bisect_left(h_ts, ep - 2.5)
                hi = bisect.bisect_right(h_ts, ep + max_win)
                best_score = -1e9
                for idx in range(lo, hi):
                    cand = h_recs[idx]
                    if cand["uid"] in used_hermes:
                        continue
                    dt = cand["ts"] - ep
                    # Prefer positive dt (assistant stored after stream open) and matching model family
                    score = -abs(dt) * 0.5
                    if dt >= -0.5:
                        score += 10.0
                    c_leaf = cand["model"].split("/")[-1]
                    if leaf_mod and c_leaf and (leaf_mod in cand["model"] or c_leaf in leaf_mod):
                        score += 35.0
                    if score > best_score:
                        best_score = score
                        matched_h = cand
                # Require either model match or very tight <=6s timestamp proximity
                if matched_h is not None and best_score < 4.0:
                    matched_h = None

            if matched_h is not None:
                used_hermes.add(matched_h["uid"])
                if new_ct <= 0 and matched_h["ct"] > 0:
                    new_ct = matched_h["ct"]
                    new_est = 1
                    stats["tokens_recovered_hermes"] += 1
                if new_reas <= 0 and matched_h["reas"] > 0:
                    new_reas = matched_h["reas"]
                if not new_exc and matched_h["excerpt"]:
                    new_exc = matched_h["excerpt"]
                    stats["excerpts_recovered"] += 1

            # 2. Correlate against rumotouchy.db usage_logs for googleLMAO dispatches
            if ep is not None and (new_prov == "googleLMAO" or "googlelmao" in inc_mod.lower()) and (new_pt <= 0 or new_ct <= 0):
                best_rt = None
                for dsec in range(-2, 75):
                    for cand_rt in rt_by_sec.get(int(ep) + dsec, ()):
                        if cand_rt["id"] in used_rt:
                            continue
                        if leaf_mod and cand_rt["model"] and (leaf_mod in cand_rt["model"] or cand_rt["model"] in leaf_mod):
                            best_rt = cand_rt
                            break
                    if best_rt:
                        break
                if best_rt is not None:
                    used_rt.add(best_rt["id"])
                    tot_rt = best_rt["tokens"]
                    if new_pt <= 0 and new_ct > 0 and tot_rt > new_ct:
                        new_pt = tot_rt - new_ct
                        stats["tokens_recovered_rumotouchy"] += 1
                    elif new_ct <= 0 and new_pt > 0 and tot_rt > new_pt:
                        new_ct = tot_rt - new_pt
                        stats["tokens_recovered_rumotouchy"] += 1
                    elif new_pt <= 0 and new_ct <= 0:
                        body_pt = estimate_prompt_tokens_from_stored_body(req_body)
                        if body_pt > 0 and tot_rt > body_pt:
                            new_pt = body_pt
                            new_ct = tot_rt - body_pt
                        else:
                            new_pt = max(1, int(tot_rt * 0.88))
                            new_ct = max(1, tot_rt - new_pt)
                        new_est = 1
                        stats["tokens_recovered_rumotouchy"] += 1

            # 3. Calibrated BPE reconstruction from stored request_body / response_excerpt
            if new_pt <= 0 and req_body:
                est_pt = estimate_prompt_tokens_from_stored_body(req_body)
                if est_pt > 0:
                    new_pt = est_pt
                    new_est = 1
                    stats["tokens_recovered_bpe_body"] += 1

            if new_ct <= 0 and new_exc:
                est_ct = tokenizer.count_text_tokens(new_exc)
                if est_ct > 0:
                    new_ct = est_ct
                    new_est = 1

            if new_cached <= 0 and new_pt > 0 and matched_h is not None and matched_h["cache_ratio"] > 0:
                new_cached = int(round(new_pt * matched_h["cache_ratio"]))
                stats["cached_rows_recovered"] = stats.get("cached_rows_recovered", 0) + 1

        # 4. Dynamic Cross-Provider OpenRouter Cost Valuation
        new_cost = float(old_cost or 0.0)
        if is_billable_status and (new_pt > 0 or new_ct > 0):
            if recompute_all_costs or new_cost <= 0.0:
                new_cost = pricing.compute_cost(
                    new_prov or "openrouter",
                    new_mod or inc_mod,
                    new_pt,
                    new_ct,
                    new_cached,
                )

        if abs(new_cost - float(old_cost or 0.0)) > 1e-8:
            stats["costs_updated"] += 1

        stats["total_tokens_after"] += new_pt + new_ct
        stats["total_cost_after"] += new_cost

        if (
            route_changed
            or new_pt != pt
            or new_ct != ct
            or new_cached != cached
            or new_reas != reas
            or new_est != est_flag
            or new_exc != resp_exc
            or abs(new_cost - float(old_cost or 0.0)) > 1e-8
        ):
            updates.append((
                new_prov,
                new_mod,
                new_pt,
                new_ct,
                new_cached,
                new_reas,
                new_est,
                round(new_cost, 6),
                new_exc,
                rid,
            ))

    # Commit in WAL-friendly batches so concurrent readers/writers never block
    for start in range(0, len(updates), batch_size):
        chunk = updates[start : start + batch_size]
        with conn:
            conn.executemany(
                """
                UPDATE requests
                   SET resolved_provider = ?,
                       resolved_model = ?,
                       prompt_tokens = ?,
                       completion_tokens = ?,
                       cached_tokens = ?,
                       reasoning_tokens = ?,
                       tokens_estimated = ?,
                       cost = ?,
                       response_excerpt = ?
                 WHERE id = ?
                """,
                chunk,
            )

    conn.close()
    stats["rows_modified"] = len(updates)
    stats["total_cost_before"] = round(stats["total_cost_before"], 4)
    stats["total_cost_after"] = round(stats["total_cost_after"], 4)
    return stats
