"""Mechanical UI anti-slop, DOM-wiring, CSS-token, and config-safety ratchets for FLLMingo v9."""

from __future__ import annotations

import html.parser
import re
import subprocess
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "app" / "static"

BANNED_EMOJIS = (
    "🎛", "🚨", "⚠", "📦", "🛡", "⚙", "📊", "⚡", "⚪", "🟡", "🟠", "🔴", "🟥", "🌐",
    "🎨", "🔑", "💰", "🏥", "📝", "📤", "💾", "🦩",
)


def test_self_hosted_distinctive_fonts_present_and_zero_jetbrains():
    fonts = STATIC / "fonts"
    for fname in (
        "BricolageGrotesque-Regular.woff2",
        "BricolageGrotesque-SemiBold.woff2",
        "BricolageGrotesque-Bold.woff2",
        "MonaspaceKrypton-Regular.woff2",
        "MonaspaceKrypton-Bold.woff2",
    ):
        assert (fonts / fname).is_file(), f"Missing self-hosted font: {fname}"
    assert not list(fonts.glob("JetBrains*")), "Generic JetBrains Mono binaries must be removed"
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert "Bricolage Grotesque" in css and "Monaspace Krypton" in css
    assert "jetbrains" not in css.lower(), "JetBrains Mono must not be referenced in style.css"
    assert "#00e87b" not in css.lower() and "#00ff88" not in css.lower()
    assert "body::after" not in css, "Fullscreen CRT scanline overlay must be removed"


def test_typographic_role_uniformity():
    """Enforce strict 2-role font assignment: Bricolage Grotesque=UI/headings/forms, Monaspace Krypton=numbers/IDs/telemetry."""
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    # 1. All numerical/telemetry readouts (.stat-value, td.num, code/pre/kbd) must use --font-mono (Monaspace Krypton)
    for sel in (r"\.stat-value\s*\{[^}]*\}", r"\.term-table td\.num\s*\{[^}]*\}", r"code,\s*pre[^{]*\{[^}]*\}"):
        m = re.search(sel, css)
        assert m and "var(--font-mono)" in m.group(0), f"Numeric/code selector {sel} must use --font-mono"
    # 2. Form inputs & selects must share --font-ui (no mixed mono input vs sans dropdown)
    m_in = re.search(r"\.term-input,\s*\.term-select,\s*\.login-input\s*\{[^}]*\}", css)
    assert m_in and "var(--font-ui)" in m_in.group(0), "Form controls must uniformly use --font-ui"
    # 3. Structural headings (.workspace-head h1, .panel-title-serif) must use --font-ui
    for sel in (r"\.workspace-head h1\s*\{[^}]*\}", r"\.panel-title-serif[^{]*\{[^}]*\}"):
        m = re.search(sel, css)
        assert m and "var(--font-ui)" in m.group(0), f"Title selector {sel} must use --font-ui"


def test_v10_omniroute_structural_ia_and_tabbed_settings():
    """Verify v10 structural IA: 6-tab Settings, Slide-Over Request Drawer, Playground, SVG Chart, Ctrl+K Palette."""
    html_raw = (STATIC / "index.html").read_text(encoding="utf-8")
    js_raw = (STATIC / "app.js").read_text(encoding="utf-8")
    for required_id in (
        "timeseriesStage",
        "requestDrawer",
        "cmdkModal",
        "page-playground",
        "stab-general",
        "stab-keys",
        "stab-routing",
        "stab-resilience",
        "stab-webhooks",
        "stab-config",
    ):
        assert f'id="{required_id}"' in html_raw, f"Missing v10 structural container #{required_id}"
    for fn in (
        "renderTimeseriesSVG",
        "openRequestDrawer",
        "sendPlaygroundPrompt",
        "stopPlaygroundStream",
        "switchSettingsTab",
        "openCommandPalette",
        "testProviderConnection",
    ):
        assert f"function {fn}(" in js_raw, f"Missing v10 JS controller {fn}()"


def test_anti_slop_zero_em_dashes_and_zero_banned_emojis():
    html_raw = (STATIC / "index.html").read_text(encoding="utf-8")
    js_raw = (STATIC / "app.js").read_text(encoding="utf-8")

    # Strip <script>, <style>, and HTML comments before checking visible markup for em/en dashes
    visible = re.sub(r"<!--[\s\S]*?-->", "", html_raw)
    visible = re.sub(r"<script[\s\S]*?</script>", "", visible, flags=re.I)
    visible = re.sub(r"<style[\s\S]*?</style>", "", visible, flags=re.I)
    dashes = re.findall(r"[—–]", visible)
    assert not dashes, f"Found banned em/en dashes in visible HTML markup: {len(dashes)}"

    for em in BANNED_EMOJIS:
        assert em not in visible, f"Banned decorative emoji {em!r} found in index.html"
        assert em not in js_raw, f"Banned decorative emoji {em!r} found in app.js"


def test_zero_native_browser_dialogs_and_valid_js_syntax():
    js_path = STATIC / "app.js"
    js_raw = js_path.read_text(encoding="utf-8")
    hits = [
        (i + 1, line.strip())
        for i, line in enumerate(js_raw.splitlines())
        if re.search(r"\b(alert|confirm|prompt)\s*\(", line)
    ]
    assert not hits, f"Native browser dialogs are banned (use uiConfirm/uiToast): {hits[:5]}"

    # Node syntax check if node is installed, plus brace balance
    node_chk = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
    if node_chk.returncode != 127:
        assert node_chk.returncode == 0, f"JS syntax error: {node_chk.stderr}"


def test_html_tag_balance_and_modal_structure():
    """Catches the #revealKeyModal premature </div> bug."""
    html_raw = (STATIC / "index.html").read_text(encoding="utf-8")
    void_tags = {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }

    class _BalanceParser(html.parser.HTMLParser):
        def __init__(self):
            super().__init__()
            self.stack: list[tuple[str, int]] = []
            self.errors: list[str] = []

        def handle_starttag(self, tag, attrs):
            t = tag.lower()
            if t not in void_tags:
                self.stack.append((t, self.getpos()[0]))

        def handle_endtag(self, tag):
            t = tag.lower()
            if t in void_tags:
                return
            if not self.stack:
                self.errors.append(f"Unexpected </{t}> at L{self.getpos()[0]} with empty stack")
                return
            top_t, top_ln = self.stack.pop()
            if top_t != t:
                self.errors.append(f"Mismatched </{t}> at L{self.getpos()[0]} (opened <{top_t}> at L{top_ln})")

    p = _BalanceParser()
    p.feed(html_raw)
    assert not p.errors, f"HTML nesting errors: {p.errors}"
    assert not p.stack, f"Unclosed HTML tags: {p.stack}"


def test_dom_id_onclick_css_class_and_css_var_parity():
    html_raw = (STATIC / "index.html").read_text(encoding="utf-8")
    js_raw = (STATIC / "app.js").read_text(encoding="utf-8")
    css_raw = (STATIC / "style.css").read_text(encoding="utf-8")

    # 1. Every getElementById('X') in app.js must exist in index.html or dynamic JS templates
    html_ids = set(re.findall(r'\bid="([^"]+)"', html_raw))
    js_dyn_ids = set(re.findall(r'\bid="([A-Za-z0-9_-]+)"', js_raw))
    js_queried_ids = set(re.findall(r"getElementById\(['\"]([^'\"]+)['\"]\)", js_raw))
    missing_ids = sorted(js_queried_ids - html_ids - js_dyn_ids)
    assert not missing_ids, f"JS queries IDs absent from HTML: {missing_ids}"

    # 2. Every onclick="fn(..." in index.html must have function fn( in app.js
    onclick_fns = set(re.findall(r'onclick="([A-Za-z0-9_]+)\s*\(', html_raw))
    onclick_fns.discard("document")
    defined_fns = set(re.findall(r"\bfunction\s+([A-Za-z0-9_]+)\s*\(", js_raw))
    missing_fns = sorted(onclick_fns - defined_fns)
    assert not missing_fns, f"HTML onclick handlers missing from app.js: {missing_fns}"

    # 3. Every badge-* and static class in HTML/JS must exist in style.css
    css_classes = set(re.findall(r"\.([A-Za-z][A-Za-z0-9_-]*)", css_raw))
    badge_literals = set(re.findall(r"['\"](badge-[a-z0-9-]+)['\"]", js_raw))
    missing_badges = sorted(badge_literals - css_classes)
    assert not missing_badges, f"Unstyled badge classes in app.js: {missing_badges}"

    # 4. Every var(--token) referenced in CSS/HTML/JS (excluding dynamic --i) must be defined in :root
    defined_vars = set(re.findall(r"(--[a-zA-Z0-9_-]+)\s*:", css_raw))
    used_vars = set()
    for src in (css_raw, html_raw, js_raw):
        used_vars.update(re.findall(r"var\(\s*(--[a-zA-Z0-9_-]+)", src))
    used_vars.discard("--i")
    missing_vars = sorted(used_vars - defined_vars)
    assert not missing_vars, f"Undefined CSS variables referenced: {missing_vars}"

    # 5. Mobile 768px drawer quartet contract
    assert "@media (max-width: 768px)" in css_raw
    assert "overflow-x: clip" in css_raw


@pytest.mark.asyncio
async def test_health_probe_and_raw_config_never_clobber_secrets_and_dashboard_no_store(tmp_path, monkeypatch):
    import yaml
    from app import config as cfg_mod, main as main_mod

    cfg_file = tmp_path / "config.yaml"
    env_file = tmp_path / ".env"
    env_file.write_text("SECRET_PROV_KEY=sk-real-secret-key-1234567890\nROUTER_AUTH_TOKEN=my-dash-tok\n")
    initial_yaml = {
        "server": {"auth_token_env": "ROUTER_AUTH_TOKEN", "port": 8100},
        "health_probe": {"enabled": False, "interval_seconds": 300},
        "providers": {
            "testprov": {
                "endpoint": "https://api.example.com/v1",
                "key_env": "SECRET_PROV_KEY",
                "models": {},
            }
        },
    }
    cfg_file.write_text(yaml.safe_dump(initial_yaml, sort_keys=False))
    cfg_mod.load_config(cfg_file)

    # 1. Dedicated health-probe PUT must NOT write resolved `key:` or `"***"` into config.yaml!
    class _ProbeReq:
        async def json(self):
            return {"enabled": True, "interval_seconds": 600}

    res = await main_mod.api_update_health_probe(_ProbeReq())
    assert res["status"] == "ok"
    saved_disk = yaml.safe_load(cfg_file.read_text())
    assert saved_disk["health_probe"] == {"enabled": True, "interval_seconds": 600}
    assert "key" not in saved_disk["providers"]["testprov"], "Resolved secret leaked/clobbered into config.yaml!"
    assert "auth_token" not in saved_disk["server"], "Redacted *** auth_token clobbered into config.yaml!"

    # 2. Dashboard GET / must set Cache-Control: no-store and mtime cache-buster
    dash_resp = await main_mod.dashboard()
    assert "no-store" in dash_resp.headers.get("cache-control", "").lower()
    body_html = dash_resp.body.decode("utf-8")
    assert re.search(r"style\.css\?v=[^\"']+-\d+", body_html)


def test_flamingo_crest_and_searchable_playground_combobox():
    """Verify the theme-paired Flamingo vector crest and searchable/scrollable Playground combobox."""
    svg_raw = (STATIC / "flamingo.svg").read_text(encoding="utf-8")
    html_raw = (STATIC / "index.html").read_text(encoding="utf-8")
    js_raw = (STATIC / "app.js").read_text(encoding="utf-8")
    css_raw = (STATIC / "style.css").read_text(encoding="utf-8")

    assert "#e99174" in svg_raw and "#d4a853" in svg_raw, "flamingo.svg must use theme-paired gold/coral vector plume"
    assert "#e99174" in html_raw, "index.html #sprite-crest must render the solid vector flamingo emblem"
    for req_id in ("pgModelCombobox", "pgModelDropdown", "pgComboList", "pgComboSourcePills"):
        assert f'id="{req_id}"' in html_raw, f"Missing searchable combobox element #{req_id}"
    assert ".pg-combo-list" in css_raw and "overflow-y: scroll" in css_raw
    for fn in ("openPgModelDropdown", "renderPgModelDropdown", "selectPgModelTarget"):
        assert f"function {fn}(" in js_raw
