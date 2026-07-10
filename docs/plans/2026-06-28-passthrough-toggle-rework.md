# Passthrough Toggle Rework — Implementation Plan

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task.

**Goal:** Replace the current per-tier `passthrough`/`allowed_providers` flag with a single global `passthrough` toggle + per-provider allowlist. When enabled, any model from a ticked provider's full live catalog is routable and listed in `/v1/models`. Unticked providers expose nothing except their direct aliases.

**Architecture:** Move the passthrough state from `tiers.<name>` to a top-level `passthrough:` config block (`{enabled, providers: []}`). Routing resolves incoming model → provider by searching the live catalog cache of allowlisted providers (not the static `providers.models` map). `/v1/models` unions direct aliases + tier names + catalog entries from allowlisted providers when the toggle is ON.

**Tech Stack:** Python 3.14, FastAPI, httpx, PyYAML, vanilla JS dashboard.

---

## Current State (what's wrong)

| Location | Current behavior | Problem |
|---|---|---|
| `config.yaml:161-165` | `tiers.pooled.passthrough: true` + `allowed_providers: []` | Passthrough is a per-tier flag, not a global toggle |
| `app/engine.py:140-165` | On no tier match, searches `providers.*.models` keys (static config map) | Only matches models pre-registered in config — can't route arbitrary catalog models |
| `app/main.py:844-884` | Tier POST/PUT accept `passthrough` + `allowed_providers` fields | API surface is tier-scoped |
| `app/main.py:338-385` (`/v1/models`) | Lists direct aliases + tier names only | Never lists passthrough-eligible catalog models |
| `app/static/app.js:1096-1393` | Per-tier ⚡ PASSTHROUGH button + provider checkboxes | UI is tier-scoped |

## Target State

```yaml
# Top-level, NOT under tiers
passthrough:
  enabled: true
  providers:
    - openrouter
    - nvidia
```

- **Toggle ON** → incoming model string that isn't a tier/alias → search live catalog of `passthrough.providers` → route to first match. `/v1/models` includes those providers' full catalog.
- **Toggle OFF** → unknown models 404. `/v1/models` shows only aliases + tier names (current behavior).
- **Direct aliases always win** regardless of toggle (highest priority, unchanged).
- **Per-tier `passthrough`/`allowed_providers`** → removed. The `pooled` tier either becomes a normal tier or gets deleted by the user.

---

## Task 1: Add `passthrough` config helpers

**Objective:** New config functions to read the global passthrough block.

**Files:**
- Modify: `app/config.py`

**Step 1: Add helpers after `get_tier_config` (line 98)**

```python
def get_passthrough_config() -> dict[str, Any]:
    """Return the global passthrough config block.

    Shape: {"enabled": bool, "providers": list[str]}
    Missing → disabled with empty provider list.
    """
    cfg = get_config()
    pt = cfg.get("passthrough", {})
    if not isinstance(pt, dict):
        return {"enabled": False, "providers": []}
    return {
        "enabled": bool(pt.get("enabled", False)),
        "providers": list(pt.get("providers", []) or []),
    }


def is_passthrough_provider(provider_name: str) -> bool:
    """True if this provider is in the passthrough allowlist AND toggle is ON."""
    pt = get_passthrough_config()
    return pt["enabled"] and provider_name in pt["providers"]
```

**Step 2: Verify**

Run: `cd /home/rumoto/workspace/llm-router && python3 -c "from app.config import load_config, get_passthrough_config; load_config(); print(get_passthrough_config())"`
Expected: prints `{'enabled': False, 'providers': []}` (no passthrough block yet) or the current block.

**Step 3: Commit**

```bash
git add app/config.py
git commit -m "feat(config): add global passthrough config helpers"
```

---

## Task 2: Rewrite engine passthrough routing

**Objective:** Route unknown models via live catalog of allowlisted providers, not static config.

**Files:**
- Modify: `app/engine.py:140-165`

**Step 1: Replace the passthrough branch**

Old (lines 140-165): loops `config["providers"]`, checks `incoming_model in prov_cfg["models"]`.

New: import `get_passthrough_config`, search the **catalog cache** for the incoming model among allowlisted providers. Fall back to static `providers.models` map only if catalog is empty (cold start).

```python
# ── at top of engine.py, update imports ──
from .config import get_config, resolve_tier, resolve_direct_alias, get_provider_config, get_passthrough_config
```

```python
# ── replace the passthrough else-branch (lines 139-165) ──
        else:
            # Passthrough — model is not a tier name or alias
            tier_name = "passthrough"
            pt = get_passthrough_config()
            if not pt["enabled"]:
                yield ("error", {"code": 404, "message": f"No tier or alias matched '{incoming_model}', and passthrough is disabled"})
                return

            allowed = set(pt["providers"])
            candidates = []

            # 1. Try live catalog cache (has all models the provider actually serves)
            #    Imported lazily to avoid circular import with main.py
            from .main import _catalog_cache
            catalog = _catalog_cache.get("data", [])
            for m in catalog:
                if m["id"] == incoming_model and m["provider"] in allowed:
                    candidates.append({"provider": m["provider"], "model": incoming_model})

            # 2. Cold-start fallback: catalog empty → check static config models map
            if not candidates:
                for prov_name, prov_cfg in config.get("providers", {}).items():
                    if prov_name not in allowed:
                        continue
                    models = prov_cfg.get("models", {})
                    if incoming_model in models or "*" in models:
                        candidates.append({"provider": prov_name, "model": incoming_model})

            if not candidates:
                yield ("error", {"code": 404, "message": f"Model '{incoming_model}' not found in passthrough providers: {sorted(allowed)}"})
                return
            yield ("status", {"phase": "resolved", "tier": "passthrough", "candidates": len(candidates)})
```

**Step 2: Verify**

Run: `cd /home/rumoto/workspace/llm-router && python3 -c "from app.engine import route_request; print('import ok')"`
Expected: `import ok`

**Step 3: Commit**

```bash
git add app/engine.py
git commit -m "feat(engine): route passthrough via live catalog of allowlisted providers"
```

---

## Task 3: Expose passthrough in `/v1/models`

**Objective:** When toggle ON, list all catalog models from allowlisted providers alongside aliases + tiers.

**Files:**
- Modify: `app/main.py:338-385` (`list_models`)

**Step 1: Add passthrough section after the tier-names block (before `return`)**

```python
    # 3. Passthrough models — full catalog of allowlisted providers
    from .config import get_passthrough_config
    pt = get_passthrough_config()
    if pt["enabled"] and _catalog_cache["data"]:
        allowed = set(pt["providers"])
        for m in _catalog_cache["data"]:
            if m["provider"] not in allowed:
                continue
            mid = m["id"]
            if mid in seen_ids:
                continue
            seen_ids.add(mid)
            models_list.append({
                "id": mid,
                "object": "model",
                "owned_by": m.get("owned_by", m["provider"]),
                "fllmingo_passthrough": True,
                "fllmingo_provider": m["provider"],
            })
```

**Step 2: Verify**

Run: `cd /home/rumoto/workspace/llm-router && python3 -c "from app.main import list_models; print('ok')"`
Expected: `ok`

**Step 3: Commit**

```bash
git add app/main.py
git commit -m "feat(api): /v1/models lists passthrough catalog models when enabled"
```

---

## Task 4: Add passthrough settings API

**Objective:** CRUD endpoints for the global toggle + provider allowlist. Remove tier-level passthrough API fields.

**Files:**
- Modify: `app/main.py`

**Step 1: Add GET + PUT endpoints** (after circuit-breaker `PUT` endpoint, line 288)

```python
# ═══════════════════════════════════════════════════════════════════
#  Passthrough toggle + provider allowlist
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/settings/passthrough")
async def api_get_passthrough():
    """Return current passthrough config."""
    from .config import get_passthrough_config
    return get_passthrough_config()


@app.put("/api/settings/passthrough")
async def api_update_passthrough(request: Request):
    """Update passthrough toggle + provider allowlist.

    Body: {"enabled": bool, "providers": ["openrouter", "nvidia"]}
    """
    from .config import get_config
    body = await request.json()
    cfg = get_config()
    cfg["passthrough"] = {
        "enabled": bool(body.get("enabled", False)),
        "providers": list(body.get("providers", []) or []),
    }
    _save_config_yaml(cfg)
    return {"status": "ok"}
```

**Step 2: Remove tier-level passthrough fields from POST/PUT tier endpoints**

In `api_create_tier` (line ~844), delete:
```python
    # Passthrough tier: allows any model from allowed_providers
    if body.get("passthrough"):
        tier_obj["passthrough"] = True
        tier_obj["allowed_providers"] = body.get("allowed_providers", [])
```

In `api_update_tier` (lines ~877-884), delete:
```python
    # Passthrough fields
    if "passthrough" in body:
        if body["passthrough"]:
            target["passthrough"] = True
            target["allowed_providers"] = body.get("allowed_providers", [])
        else:
            target.pop("passthrough", None)
            target.pop("allowed_providers", None)
```

**Step 3: Commit**

```bash
git add app/main.py
git commit -m "feat(api): global passthrough settings endpoints; remove tier-level passthrough"
```

---

## Task 5: Migrate config.yaml — remove tier passthrough, add global block

**Objective:** Move existing `tiers.pooled.passthrough` to top-level `passthrough:` block.

**Files:**
- Modify: `config.yaml`
- Modify: `config.example.yaml`

**Step 1: Edit config.yaml**

Remove from `tiers.pooled` (lines 166-167):
```yaml
    passthrough: true
    allowed_providers: []
```

Add at top level (after `routing:` block or after `tiers:`):
```yaml
passthrough:
  enabled: false
  providers: []
```

**Step 2: Same for config.example.yaml** — add the `passthrough:` block with `enabled: false, providers: []`.

**Step 3: Verify**

Run: `cd /home/rumoto/workspace/llm-router && python3 -c "from app.config import load_config, get_passthrough_config; load_config(); print(get_passthrough_config())"`
Expected: `{'enabled': False, 'providers': []}`

**Step 4: Commit**

```bash
git add config.yaml config.example.yaml
git commit -m "config: migrate passthrough from per-tier to global block"
```

---

## Task 6: Rework dashboard UI — global passthrough panel

**Objective:** Replace per-tier ⚡ PASSTHROUGH button with a global Settings panel.

**Files:**
- Modify: `app/static/app.js` (remove `togglePassthrough`, `updatePassthroughProviders`, per-tier passthrough rendering)
- Modify: `app/static/index.html` (add passthrough panel in Settings tab)

**Step 1: Remove per-tier passthrough JS**

Delete from `app/static/app.js`:
- Lines 1100-1101 (`isPassthrough`, `allowedProviders` vars in `loadTiers`)
- Lines 1116-1134 (`passthroughBadge`, `passthroughBody` blocks)
- Line 1140 (`card.dataset.isPassthrough`)
- Line 1145-1146 (passthrough button in card header — keep `[+ MODEL]` and `[DELETE]`)
- Line 1150 (use `${models || '...'}` instead of `${passthroughBody}`)
- Lines 1167-1168, 1175-1176, 1181-1186 (passthrough checkbox + toggle handlers in `initTierDelegation`)
- Lines 1368-1393 (`togglePassthrough`, `updatePassthroughProviders` functions)

**Step 2: Simplify `loadTiers`**

The tier card body becomes just:
```javascript
const models = (tier.models || []).map((m, i) => `...`).join('');
// ... card.innerHTML uses ${models || '<div class="tier-model muted">No models</div>'}
```

**Step 3: Add passthrough panel render function**

```javascript
// ─── Settings: Passthrough ───
async function loadPassthroughSettings() {
    try {
        const [pt, cfg] = await Promise.all([api('/api/settings/passthrough'), api('/api/config')]);
        const providers = Object.keys(cfg.providers || {});
        const allowed = new Set(pt.providers || []);
        const container = document.getElementById('passthroughSettings');
        if (!container) return;
        container.innerHTML = `
            <div class="setting-row" style="margin-bottom:12px">
                <label style="display:inline-flex;align-items:center;gap:8px;cursor:pointer">
                    <input type="checkbox" id="passthroughEnabled" ${pt.enabled ? 'checked' : ''} />
                    <strong>Enable passthrough</strong>
                </label>
                <div class="muted" style="font-size:11px;margin-top:4px">
                    When ON, any model from ticked providers' full catalog is routable + listed in /v1/models.
                    Unticked providers expose only their direct aliases.
                </div>
            </div>
            <div style="display:flex;flex-wrap:wrap;gap:8px">
                ${providers.map(pn => `
                    <label style="display:inline-flex;align-items:center;gap:4px;font-size:12px;cursor:pointer">
                        <input type="checkbox" class="passthrough-prov" value="${escapeHtml(pn)}" ${allowed.has(pn) ? 'checked' : ''} ${!pt.enabled ? 'disabled' : ''} />
                        ${escapeHtml(pn)}
                    </label>`).join('')}
            </div>
            <button class="term-btn-sm" style="margin-top:10px" onclick="savePassthrough()">[SAVE]</button>
        `;
        // Enable/disable provider checkboxes based on toggle
        const toggle = document.getElementById('passthroughEnabled');
        toggle.addEventListener('change', () => {
            document.querySelectorAll('.passthrough-prov').forEach(cb => cb.disabled = !toggle.checked);
        });
    } catch (e) { console.error('Passthrough load failed:', e); }
}

async function savePassthrough() {
    const enabled = document.getElementById('passthroughEnabled').checked;
    const providers = [...document.querySelectorAll('.passthrough-prov:checked')].map(cb => cb.value);
    try {
        await api('/api/settings/passthrough', {
            method: 'PUT',
            body: JSON.stringify({ enabled, providers }),
        });
        loadPassthroughSettings();
    } catch (e) { alert(`Failed: ${e.message}`); }
}
```

**Step 4: Add panel to index.html Settings tab**

```html
<div id="passthroughSettings" class="settings-section">
    <h3>⚡ PASSTHROUGH</h3>
    <div class="muted">Loading...</div>
</div>
```

**Step 5: Call `loadPassthroughSettings()`** in the Settings tab init function (where `loadIntegrations()` is called).

**Step 6: Verify**

Manual: open dashboard → Settings → Passthrough panel renders, toggle works, save persists.

**Step 7: Commit**

```bash
git add app/static/app.js app/static/index.html
git commit -m "feat(ui): global passthrough settings panel; remove per-tier passthrough UI"
```

---

## Task 7: Update CHANGELOG + README

**Files:**
- Modify: `CHANGELOG.md`
- Modify: `README.md` (passthrough feature row if listed)

**Step 1: Add CHANGELOG entry**

```markdown
## [1.3.0b6] - 2026-06-28

### Changed
- **Passthrough reworked**: moved from per-tier flag to global toggle + provider allowlist.
  When enabled, any model from ticked providers' live catalog is routable and listed in
  `/v1/models`. Unticked providers expose only direct aliases. Tier-level `passthrough`/
  `allowed_providers` fields removed.

### Migration
- Remove `passthrough`/`allowed_providers` from any tier in config.yaml
- Add top-level `passthrough: {enabled: false, providers: []}` block
```

**Step 2: Commit**

```bash
git add CHANGELOG.md README.md
git commit -m "docs: passthrough rework changelog"
```

---

## Verification Checklist

- [ ] `passthrough.enabled: false` → unknown model → 404 (same as before)
- [ ] `passthrough.enabled: true, providers: [openrouter]` → unknown model that exists in openrouter catalog → routes successfully
- [ ] `/v1/models` with toggle ON → includes full openrouter catalog
- [ ] `/v1/models` with toggle OFF → only aliases + tier names
- [ ] Direct alias still routes even if provider not in allowlist
- [ ] Dashboard Settings panel saves + reloads correctly
- [ ] No `passthrough`/`allowed_providers` keys remain under any tier
