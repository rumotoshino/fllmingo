"""Historical Telemetry Backfill & Multi-Source Token/Model/Cost Reconciler.

Recovers and reconciles historical `requests` rows in `router.db` using:
  1. Repair of false `499` streaming rows caused by client socket close immediately after `data: [DONE]`
  2. Deterministic provider/model recovery from `incoming_model`, `config.yaml` tiers/aliases, and `request_body`
  3. Read-only forensic correlation against local Hermes `state.db` sessions & assistant turns:
     - Upgrades 5,000-char truncated `request_body` prompt undercounts (~1.5k -> true 150k+ session context)
     - Recovers full completion/reasoning tokens, cached prompt tokens, and assistant response excerpts
     - Idempotently imports pre-v10 `:8100` / `:8787` streaming turns that pre-v10 FLLMingo dropped on
       `GeneratorExit` before `db.log_request()` ran (`request_id = 'hermes-<profile>-<msg_id>'`)
  4. Read-only forensic correlation against local `rumotouchy.db` `usage_logs` (`127.0.0.1` dispatches)
  5. Dynamic cross-provider OpenRouter tariff & cache-discount cost recalculation (`app/pricing.py`)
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

    source_slug = mod or inc
    if "/" in source_slug:
        first, rest = source_slug.split("/", 1)
        canonical_p = prov_lookup.get(first.lower())
        if canonical_p:
            prov = prov or canonical_p
            mod = rest.strip() or source_slug
            return (prov, mod)
        if not prov and first and rest and not first.startswith("["):
            return (first, rest)

    if not mod and inc:
        mod = inc
    return (prov, mod)


def _load_hermes_assistant_index(state_db_paths: list[Path]) -> tuple[list[float], list[dict[str, Any]]]:
    """Load read-only assistant turns + per-session exact upstream token budgets from Hermes state.db files."""
    records: list[dict[str, Any]] = []
    for db_path in state_db_paths:
        if not db_path.is_file() or db_path.stat().st_size == 0:
            continue
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            sess_cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}

            # 1. Per-session upstream-metered totals (prefer session_model_usage, fallback to sessions columns)
            sess_totals: dict[str, dict[str, Any]] = {}
            has_billing_col = "billing_base_url" in sess_cols
            s_query = (
                "SELECT id, COALESCE(model, '')"
                + (", COALESCE(billing_base_url, '')" if has_billing_col else ", ''")
                + (", COALESCE(input_tokens, 0)" if "input_tokens" in sess_cols else ", 0")
                + (", COALESCE(output_tokens, 0)" if "output_tokens" in sess_cols else ", 0")
                + (", COALESCE(cache_read_tokens, 0)" if "cache_read_tokens" in sess_cols else ", 0")
                + (", COALESCE(cache_write_tokens, 0)" if "cache_write_tokens" in sess_cols else ", 0")
                + (", COALESCE(reasoning_tokens, 0)" if "reasoning_tokens" in sess_cols else ", 0")
                + " FROM sessions"
            )
            for sid, smod, b_url, s_in, s_out, s_cr, s_cw, s_reas in conn.execute(s_query):
                via_fllmingo = (":8100" in b_url) or (":8787" in b_url) or (not has_billing_col)
                sess_totals[str(sid)] = {
                    "model": str(smod or ""),
                    "via_fllmingo": via_fllmingo,
                    "in": int(s_in or 0),
                    "out": int(s_out or 0),
                    "cr": int(s_cr or 0),
                    "cw": int(s_cw or 0),
                    "reas": int(s_reas or 0),
                    "has_smu": False,
                }

            try:
                smu_cols = {r[1] for r in conn.execute("PRAGMA table_info(session_model_usage)").fetchall()}
                if smu_cols:
                    b_expr = "MAX(COALESCE(billing_base_url, ''))" if "billing_base_url" in smu_cols else "''"
                    o_expr = "COALESCE(SUM(output_tokens), 0)" if "output_tokens" in smu_cols else "0"
                    cw_expr = "COALESCE(SUM(cache_write_tokens), 0)" if "cache_write_tokens" in smu_cols else "0"
                    r_expr = "COALESCE(SUM(reasoning_tokens), 0)" if "reasoning_tokens" in smu_cols else "0"
                    for sid, smod, b_url, u_in, u_out, u_cr, u_cw, u_reas in conn.execute(
                        f"""
                        SELECT session_id, MAX(COALESCE(model, '')), {b_expr},
                               COALESCE(SUM(input_tokens), 0),
                               {o_expr},
                               COALESCE(SUM(cache_read_tokens), 0),
                               {cw_expr},
                               {r_expr}
                        FROM session_model_usage
                        GROUP BY session_id
                        """
                    ):
                        st = sess_totals.setdefault(str(sid), {
                            "model": str(smod or ""),
                            "via_fllmingo": False,
                            "in": 0, "out": 0, "cr": 0, "cw": 0, "reas": 0, "has_smu": False,
                        })
                        if smod and not st["model"]:
                            st["model"] = str(smod)
                        if (":8100" in str(b_url)) or (":8787" in str(b_url)) or (not has_billing_col and not b_url):
                            st["via_fllmingo"] = True
                        if (int(u_in) + int(u_cr) + int(u_out)) > 0:
                            st["in"] = int(u_in)
                            st["out"] = int(u_out)
                            st["cr"] = int(u_cr)
                            st["cw"] = int(u_cw)
                            st["reas"] = int(u_reas)
                            st["has_smu"] = True
            except Exception:
                pass

            # 2. Load ordered messages per session so each assistant turn also knows its preceding user/tool prompt
            msg_rows = conn.execute(
                """
                SELECT id, session_id, role, timestamp,
                       COALESCE(content, ''), COALESCE(tool_calls, ''),
                       COALESCE(reasoning, ''), COALESCE(reasoning_content, ''),
                       token_count
                FROM messages
                WHERE timestamp IS NOT NULL
                ORDER BY session_id ASC, id ASC
                """
            ).fetchall()
            conn.close()
        except Exception as e:
            logger.warning("Skipping Hermes state.db %s: %s", db_path, e)
            continue

        tag = "main" if db_path.parent.name == ".hermes" else db_path.parent.name
        by_session_turns: dict[str, list[dict[str, Any]]] = defaultdict(list)
        last_prompt_by_sid: dict[str, tuple[str, str]] = {}

        for mid, sid, role, ts, content, tcalls_raw, reas1, reas2, tok_cnt in msg_rows:
            sid_s = str(sid)
            if role in ("user", "tool"):
                if content:
                    last_prompt_by_sid[sid_s] = (str(role), str(content)[:1400])
                continue
            if role != "assistant":
                continue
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

            st_for_sid = sess_totals.get(sid_s)
            sess_has_out = bool(st_for_sid and int(st_for_sid.get("out") or 0) > 0)
            raw_char_len = len(content) + len(reas_text) + len(tcalls_raw)
            if tok_cnt and int(tok_cnt) > 0:
                ct_bpe = int(tok_cnt)
            elif sess_has_out:
                # Session already has exact upstream `output_tokens`; fast UTF-8 subword weight is O(1)
                ct_bpe = max(1, (raw_char_len + 3) // 4 + (8 * len(t_list)))
            else:
                ct_bpe = (
                    tokenizer.estimate_completion_tokens(content, reas_text, t_list)
                    if raw_char_len <= 16000
                    else max(1, int(round(raw_char_len / 3.7)))
                )
            reas_tok = max(1, int(round(len(reas_text) / 3.8))) if reas_text else 0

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

            if ct_bpe <= 0 and not excerpt:
                continue

            prev_role, prev_txt = last_prompt_by_sid.get(sid_s, ("user", ""))
            by_session_turns[sid_s].append({
                "uid": f"{tag}:{mid}",
                "req_id": f"hermes-{tag}-{mid}",
                "sid": sid_s,
                "ts": fts,
                "ct_bpe": max(1, ct_bpe),
                "reas": reas_tok,
                "excerpt": excerpt,
                "prev_role": prev_role,
                "prev_txt": prev_txt,
            })

        # 3. Allocate each session's exact upstream prompt/cache/output tokens across its N turns
        for sid_s, turns in by_session_turns.items():
            st = sess_totals.get(sid_s) or {
                "model": "", "via_fllmingo": False, "in": 0, "out": 0, "cr": 0, "cw": 0, "reas": 0,
            }
            n = len(turns)
            tot_pt_session = int(st["in"]) + int(st["cr"]) + int(st["cw"])
            cache_ratio = (float(st["cr"]) / float(tot_pt_session)) if tot_pt_session > 0 else 0.0
            cw_ratio = (float(st["cw"]) / float(tot_pt_session)) if tot_pt_session > 0 else 0.0
            tot_out_session = int(st["out"])

            # Linearly growing context weights across session turns (0.35x -> 1.65x mean)
            if n == 1:
                pt_weights = [1.0]
            else:
                pt_weights = [0.35 + 1.30 * (i / (n - 1)) for i in range(n)]
            sum_pt_w = sum(pt_weights) or 1.0
            sum_ct_bpe = sum(t["ct_bpe"] for t in turns) or 1

            smodel_raw = str(st["model"] or "")
            for i, t in enumerate(turns):
                if tot_pt_session > 0:
                    alloc_pt = max(1, int(round(tot_pt_session * (pt_weights[i] / sum_pt_w))))
                    has_exact_pt = True
                else:
                    alloc_pt = max(64, (len(t["prev_txt"]) + 3) // 4 if t["prev_txt"] else 256)
                    has_exact_pt = False

                if tot_out_session > 0:
                    alloc_ct = max(1, int(round(tot_out_session * (t["ct_bpe"] / sum_ct_bpe))))
                else:
                    alloc_ct = t["ct_bpe"]

                alloc_cached = int(round(alloc_pt * min(0.98, cache_ratio))) if cache_ratio > 0 else 0
                alloc_cw = int(round(alloc_pt * min(0.98, cw_ratio))) if cw_ratio > 0 else 0

                records.append({
                    "uid": t["uid"],
                    "req_id": t["req_id"],
                    "ts": t["ts"],
                    "model_raw": smodel_raw,
                    "model": smodel_raw.lower(),
                    "via_fllmingo": bool(st["via_fllmingo"]),
                    "pt": alloc_pt,
                    "has_exact_pt": has_exact_pt,
                    "ct": alloc_ct,
                    "cached": alloc_cached,
                    "cw": alloc_cw,
                    "reas": t["reas"],
                    "cache_ratio": min(0.98, cache_ratio),
                    "excerpt": t["excerpt"],
                    "prev_role": t["prev_role"],
                    "prev_txt": t["prev_txt"],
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
    return max(1, int(round(tokenizer.count_text_tokens(raw) * 0.92)))


def run_historical_backfill(
    router_db_path: Path,
    *,
    cfg: dict[str, Any] | None = None,
    hermes_state_dbs: list[Path] | None = None,
    rumotouchy_db_path: Path | None = None,
    recompute_all_costs: bool = True,
    import_missing_hermes_turns: bool = True,
    batch_size: int = 3000,
) -> dict[str, Any]:
    """Reconcile historical routes, tokens, false 499s, dropped streaming turns, and OpenRouter costs."""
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

    existing_req_ids: set[str] = {
        str(r[0])
        for r in conn.execute("SELECT request_id FROM requests WHERE request_id IS NOT NULL AND request_id != ''")
    }

    rows = conn.execute(
        """
        SELECT id, timestamp, COALESCE(request_id, ''), COALESCE(incoming_model, ''),
               COALESCE(resolved_provider, ''), COALESCE(resolved_model, ''),
               COALESCE(status_code, 0), COALESCE(latency_ms, 0),
               COALESCE(prompt_tokens, 0), COALESCE(completion_tokens, 0),
               COALESCE(cached_tokens, 0), COALESCE(reasoning_tokens, 0),
               COALESCE(tokens_estimated, 0), COALESCE(cost, 0.0),
               error, request_body, response_excerpt
        FROM requests
        ORDER BY id ASC
        """
    ).fetchall()

    stats: dict[str, Any] = {
        "total_scanned": len(rows),
        "false_499_repaired": 0,
        "models_recovered": 0,
        "tokens_recovered_hermes": 0,
        "truncated_prompts_upgraded": 0,
        "tokens_recovered_rumotouchy": 0,
        "tokens_recovered_bpe_body": 0,
        "cached_rows_recovered": 0,
        "excerpts_recovered": 0,
        "missing_hermes_turns_imported": 0,
        "costs_updated": 0,
        "total_tokens_before": 0,
        "total_tokens_after": 0,
        "total_cost_before": 0.0,
        "total_cost_after": 0.0,
    }

    updates: list[tuple[Any, ...]] = []

    for (
        rid, ts_str, req_id_str, inc_mod, res_prov, res_mod, status_code, lat_ms,
        pt, ct, cached, reas, est_flag, old_cost, err_txt, req_body, resp_exc
    ) in rows:
        stats["total_tokens_before"] += int(pt) + int(ct)
        stats["total_cost_before"] += float(old_cost or 0.0)

        # If this row was already imported from Hermes in an earlier backfill run, mark its uid used!
        if req_id_str.startswith("hermes-"):
            parts = req_id_str.split("-", 2)
            if len(parts) == 3:
                used_hermes.add(f"{parts[1]}:{parts[2]}")

        new_status = int(status_code or 0)
        new_err = err_txt
        if new_status == 499 and err_txt == "Client aborted stream (499)" and (int(pt or 0) > 0 or int(ct or 0) > 0):
            new_status = 200
            new_err = None
            stats["false_499_repaired"] += 1

        new_prov, new_mod = recover_route_identity(inc_mod, res_prov, res_mod, req_body, cfg)
        route_changed = (new_prov != res_prov) or (new_mod != res_mod)
        if route_changed:
            stats["models_recovered"] += 1

        new_pt = int(pt or 0)
        new_ct = int(ct or 0)
        new_cached = int(cached or 0)
        new_cw = 0
        new_reas = int(reas or 0)
        new_est = int(est_flag or 0)
        new_exc = resp_exc

        is_billable_status = (200 <= new_status < 300) or new_status == 499
        is_truncated_5k_est = (new_est == 1 and req_body is not None and len(req_body) == 5000 and new_pt < 5000)

        if is_billable_status:
            ep = _parse_ts_utc(ts_str)
            leaf_mod = (new_mod or inc_mod).split("/")[-1].lower()
            inc_low = inc_mod.lower().strip()
            matched_h = None

            # 1. Match against Hermes assistant turn (1-to-1 greedy assignment so we never double-import!)
            if ep is not None and h_ts and not req_id_str.startswith("hermes-"):
                max_win = max(15.0, min(180.0, (float(lat_ms or 0) / 1000.0) + 85.0))
                lo = bisect.bisect_left(h_ts, ep - 3.0)
                hi = bisect.bisect_right(h_ts, ep + max_win)
                best_score = -1e9
                for idx in range(lo, hi):
                    cand = h_recs[idx]
                    if cand["uid"] in used_hermes:
                        continue
                    dt = cand["ts"] - ep
                    score = -abs(dt) * 0.45
                    if dt >= -0.5:
                        score += 10.0
                    c_leaf = cand["model"].split("/")[-1]
                    if (leaf_mod and c_leaf and (leaf_mod in cand["model"] or c_leaf in leaf_mod)) or (
                        inc_low and inc_low == cand["model"]
                    ):
                        score += 38.0
                    if score > best_score:
                        best_score = score
                        matched_h = cand
                if matched_h is not None and best_score < 4.0:
                    matched_h = None

            if matched_h is not None:
                used_hermes.add(matched_h["uid"])
                if (new_pt <= 0 or (is_truncated_5k_est and matched_h["pt"] > new_pt * 1.5)) and matched_h["has_exact_pt"]:
                    new_pt = matched_h["pt"]
                    new_est = 1
                    stats["truncated_prompts_upgraded"] += 1
                if new_ct <= 0 and matched_h["ct"] > 0:
                    new_ct = matched_h["ct"]
                    new_est = 1
                    stats["tokens_recovered_hermes"] += 1
                if new_reas <= 0 and matched_h["reas"] > 0:
                    new_reas = matched_h["reas"]
                if not new_exc and matched_h["excerpt"]:
                    new_exc = matched_h["excerpt"]
                    stats["excerpts_recovered"] += 1
                if new_cached <= 0 and new_pt > 0 and matched_h["cache_ratio"] > 0:
                    new_cached = int(round(new_pt * matched_h["cache_ratio"]))
                    stats["cached_rows_recovered"] += 1
                new_cw = matched_h["cw"]

            # 2. Correlate against rumotouchy.db usage_logs for googleLMAO dispatches
            if ep is not None and (new_prov == "googleLMAO" or "googlelmao" in inc_mod.lower()) and (new_pt <= 0 or new_ct <= 0 or is_truncated_5k_est):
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
                    if (new_pt <= 0 or (is_truncated_5k_est and tot_rt > new_pt * 1.5)) and new_ct > 0 and tot_rt > new_ct:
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
                            new_pt = max(1, int(tot_rt * 0.92))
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
                    new_cw,
                )

        if abs(new_cost - float(old_cost or 0.0)) > 1e-8:
            stats["costs_updated"] += 1

        stats["total_tokens_after"] += new_pt + new_ct
        stats["total_cost_after"] += new_cost

        if (
            route_changed
            or new_status != status_code
            or new_err != err_txt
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
                new_status,
                new_err,
                new_pt,
                new_ct,
                new_cached,
                new_reas,
                new_est,
                round(new_cost, 6),
                new_exc,
                rid,
            ))

    for start in range(0, len(updates), batch_size):
        chunk = updates[start : start + batch_size]
        with conn:
            conn.executemany(
                """
                UPDATE requests
                   SET resolved_provider = ?,
                       resolved_model = ?,
                       status_code = ?,
                       error = ?,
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

    # 5. Import pre-v10 `:8100` / `:8787` Hermes turns that were silently dropped on GeneratorExit
    inserts: list[tuple[Any, ...]] = []
    tiers_cfg = (cfg or {}).get("tiers") or {}
    if import_missing_hermes_turns:
        for h in h_recs:
            if not h["via_fllmingo"]:
                continue
            if h["uid"] in used_hermes or h["req_id"] in existing_req_ids:
                continue
            inc_m = h["model_raw"] or "standard"
            prov, mod = recover_route_identity(inc_m, "", "", None, cfg)
            tier_name = inc_m if inc_m in tiers_cfg else "passthrough"
            ts_formatted = datetime.fromtimestamp(h["ts"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            h_cost = pricing.compute_cost(
                prov or "openrouter",
                mod or inc_m,
                h["pt"],
                h["ct"],
                h["cached"],
                h["cw"],
            )
            snap_msgs = [{"role": h["prev_role"], "content": h["prev_txt"]}] if h["prev_txt"] else []
            snap_json = json.dumps({
                "model": inc_m,
                "stream": True,
                "recovered_from": "hermes_state_db",
                "messages": snap_msgs,
            })
            inserts.append((
                ts_formatted,
                h["req_id"],
                inc_m,
                prov,
                mod,
                tier_name,
                200,
                0,
                h["pt"],
                h["ct"],
                h["cached"],
                h["reas"],
                0 if h["has_exact_pt"] else 1,
                round(h_cost, 6),
                snap_json,
                h["excerpt"],
            ))
            stats["total_tokens_after"] += h["pt"] + h["ct"]
            stats["total_cost_after"] += h_cost

        for start in range(0, len(inserts), batch_size):
            chunk = inserts[start : start + batch_size]
            with conn:
                conn.executemany(
                    """
                    INSERT INTO requests (
                        timestamp, request_id, incoming_model, resolved_provider, resolved_model,
                        tier, status_code, latency_ms, prompt_tokens, completion_tokens,
                        cached_tokens, reasoning_tokens, tokens_estimated, cost,
                        request_body, response_excerpt
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    chunk,
                )
        stats["missing_hermes_turns_imported"] = len(inserts)

    conn.close()
    stats["rows_modified"] = len(updates)
    stats["total_cost_before"] = round(stats["total_cost_before"], 4)
    stats["total_cost_after"] = round(stats["total_cost_after"], 4)
    return stats
