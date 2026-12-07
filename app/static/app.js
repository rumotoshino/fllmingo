/* ===================================================================
   FLLMingo v9 "TACTICAL ARCADE" - Control Plane Frontend (app.js)
   Zero native dialogs, 100% delegated row handlers, live XP & Shield HUD
   =================================================================== */

// --- State ---
let ws = null;
let _wsIntentionalClose = false;
let currentPage = 'status';
let refreshInterval = null;
let catalogData = [];
let _addModelTargetTier = '';
let usagePeriod = '7d';
let _navInitialized = false;
let _delegationInitialized = false;
let _liveStreak = 0;
let _routerLifetimeTokens = 0;
let _routerTodayRequests = 0;

// --- Non-blocking Toast & In-DOM Confirm Dialog ---
function uiToast(message, kind = 'ok', ttlMs = 3600) {
    const stack = document.getElementById('toastStack');
    if (!stack) return;
    const item = document.createElement('div');
    const cls = kind === 'error' ? 'toast-item error' : kind === 'warn' ? 'toast-item warn' : 'toast-item';
    item.className = cls;
    item.textContent = String(message || '');
    stack.appendChild(item);
    setTimeout(() => {
        if (item.parentNode) item.remove();
    }, ttlMs);
}

let _confirmResolver = null;

function _resolveConfirm(answer) {
    const modal = document.getElementById('confirmModal');
    if (modal) modal.style.display = 'none';
    if (_confirmResolver) {
        const fn = _confirmResolver;
        _confirmResolver = null;
        fn(Boolean(answer));
    }
}

function uiConfirm(message, title = 'Confirm Action', danger = true) {
    return new Promise((resolve) => {
        if (_confirmResolver) _confirmResolver(false);
        _confirmResolver = resolve;
        const modal = document.getElementById('confirmModal');
        const titleEl = document.getElementById('confirmModalTitle');
        const msgEl = document.getElementById('confirmModalMsg');
        const okBtn = document.getElementById('confirmModalOk');
        const cancelBtn = document.getElementById('confirmModalCancel');
        const closeBtn = document.getElementById('confirmModalClose');
        if (!modal || !okBtn || !cancelBtn) {
            _confirmResolver = null;
            resolve(true);
            return;
        }
        if (titleEl) titleEl.textContent = title;
        if (msgEl) msgEl.textContent = message;
        okBtn.className = danger ? 'term-btn btn-danger-solid' : 'term-btn';
        okBtn.onclick = () => _resolveConfirm(true);
        cancelBtn.onclick = () => _resolveConfirm(false);
        if (closeBtn) closeBtn.onclick = () => _resolveConfirm(false);
        modal.style.display = 'flex';
        okBtn.focus();
    });
}

// --- Modal & Secret Reveal Helpers ---
function openModal(id) {
    const el = document.getElementById(id);
    if (el) el.style.display = 'flex';
}

function closeModal(id) {
    if (id === 'confirmModal') {
        _resolveConfirm(false);
        return;
    }
    const el = document.getElementById(id);
    if (el) el.style.display = 'none';
}

function toggleSecretInput(inputId, btn) {
    const input = document.getElementById(inputId);
    if (!input) return;
    const reveal = input.type === 'password';
    input.type = reveal ? 'text' : 'password';
    if (btn) {
        const useEl = btn.querySelector('use');
        if (useEl) useEl.setAttribute('href', reveal ? '#sprite-eye-off' : '#sprite-eye');
        btn.setAttribute('aria-label', reveal ? 'Hide secret' : 'Show secret');
    }
}

// --- Noble Academy Progression & Charter Concord ---
const ROUTER_RANKS = [
    'Fellow',
    'Archivist',
    'Lector',
    'Provost',
    'Chancellor',
    'Grand Patron',
    'Nobel Laureate',
];

function toRoman(num) {
    const n = Math.max(1, Math.min(3999, Math.floor(Number(num) || 1)));
    const map = [
        [1000, 'M'], [900, 'CM'], [500, 'D'], [400, 'CD'],
        [100, 'C'], [90, 'XC'], [50, 'L'], [40, 'XL'],
        [10, 'X'], [9, 'IX'], [5, 'V'], [4, 'IV'], [1, 'I'],
    ];
    let rem = n;
    let out = '';
    for (const [val, sym] of map) {
        while (rem >= val) { out += sym; rem -= val; }
    }
    return out;
}

function computeRouterProgression(tokens, requests) {
    const safeTok = Math.max(0, Number(tokens) || 0);
    const safeReq = Math.max(0, Number(requests) || 0);
    const totalXp = Math.floor(safeTok / 250) + (safeReq * 5);

    let level = 1;
    while (level < 99 && totalXp >= Math.floor(500 * Math.pow(level, 1.55))) {
        level++;
    }
    const prevFloor = level === 1 ? 0 : Math.floor(500 * Math.pow(level - 1, 1.55));
    const nextCeil = Math.floor(500 * Math.pow(level, 1.55));
    const span = Math.max(1, nextCeil - prevFloor);
    const pct = Math.min(100, Math.max(0, Math.round(((totalXp - prevFloor) / span) * 100)));
    const rankIdx = Math.min(ROUTER_RANKS.length - 1, Math.floor((level - 1) / 3));
    return {
        level,
        roman: toRoman(level),
        title: ROUTER_RANKS[rankIdx],
        totalXp,
        nextCeil,
        pct,
    };
}

function renderRouterXpWidgets() {
    const prog = computeRouterProgression(_routerLifetimeTokens, _routerTodayRequests);
    const sbLvl = document.getElementById('sidebarLevel');
    const sbTitle = document.getElementById('routerRankTitle');
    const sbFill = document.getElementById('routerXpFill');
    const sbXp = document.getElementById('routerXpLabel');
    const sbNext = document.getElementById('routerNextXpLabel');
    const tbLvl = document.getElementById('topbarLevel');
    const tbTitle = document.getElementById('topbarRankTitle');

    if (sbLvl) sbLvl.textContent = `ORD. ${prog.roman}`;
    if (sbTitle) sbTitle.textContent = prog.title;
    if (sbFill) sbFill.style.width = `${prog.pct}%`;
    if (sbXp) sbXp.textContent = `${formatTokens(prog.totalXp)} Merit`;
    if (sbNext) sbNext.textContent = `Threshold ${formatTokens(prog.nextCeil)}`;
    if (tbLvl) tbLvl.textContent = `ORD. ${prog.roman}`;
    if (tbTitle) tbTitle.textContent = prog.title;
}

// --- First-time password setup ---
async function handleFirstRun() {
    const newPw = document.getElementById('firstRunNew').value.trim();
    const confirmPw = document.getElementById('firstRunConfirm').value.trim();
    const err = document.getElementById('firstRunError');
    if (newPw.length < 6) { err.textContent = '> password must be 6+ characters'; return; }
    if (newPw !== confirmPw) { err.textContent = '> passwords do not match'; return; }
    try {
        const res = await fetch('/api/settings/password', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Dashboard-Token': getDashboardToken(),
            },
            body: JSON.stringify({ current: getDashboardToken(), new: newPw }),
        });
        if (!res.ok) {
            const d = await res.json();
            err.textContent = '> error: ' + (d.detail || res.status);
            return;
        }
        setDashboardToken(newPw);
        document.getElementById('firstRunOverlay').style.display = 'none';
        hideLogin();
        initApp();
    } catch (e) {
        err.textContent = '> connection failed';
    }
}

// --- Settings: change password ---
async function changePassword() {
    const current = document.getElementById('settingsCurrent').value.trim();
    const newPw = document.getElementById('settingsNew').value.trim();
    const confirmPw = document.getElementById('settingsConfirm').value.trim();
    const status = document.getElementById('passwordStatus');
    if (newPw.length < 6) { status.innerHTML = '<span class="text-red">> password must be 6+ characters</span>'; return; }
    if (newPw !== confirmPw) { status.innerHTML = '<span class="text-red">> passwords do not match</span>'; return; }
    try {
        const res = await fetch('/api/settings/password', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Dashboard-Token': getDashboardToken(),
            },
            body: JSON.stringify({ current, new: newPw }),
        });
        if (!res.ok) {
            const d = await res.json();
            status.innerHTML = '<span class="text-red">> error: ' + escapeHtml(d.detail || res.status) + '</span>';
            return;
        }
        status.innerHTML = '<span class="text-green">> password updated. Reloading session...</span>';
        setTimeout(() => {
            setDashboardToken(newPw);
            location.reload();
        }, 1600);
    } catch (e) {
        status.innerHTML = '<span class="text-red">> connection failed</span>';
    }
}

// --- Settings: Integrations (rate limit + webhook) ---
async function loadIntegrations() {
    try {
        const data = await api('/api/settings/integrations');
        document.getElementById('rateLimitEnabled').checked = Boolean(data.rate_limit?.enabled);
        document.getElementById('rateLimitRpm').value = data.rate_limit?.requests_per_minute ?? 60;
        document.getElementById('rateLimitPer').value = data.rate_limit?.per || 'ip';
        document.getElementById('webhookEnabled').checked = Boolean(data.webhook?.enabled);
        document.getElementById('webhookType').value = data.webhook?.type || 'discord';
        const hint = document.getElementById('webhookUrlHint');
        if (data.webhook?.url_set) {
            hint.textContent = 'Configured (' + (data.webhook.url_preview || '***') + ') - leave blank to keep current URL';
            document.getElementById('webhookUrl').placeholder = '(unchanged - paste new URL to replace)';
        } else {
            hint.textContent = 'No webhook URL configured yet';
        }
    } catch (e) { console.error('Load integrations failed:', e); }
}

async function saveRateLimit() {
    const status = document.getElementById('rateLimitStatus');
    try {
        await api('/api/settings/integrations', {
            method: 'PUT',
            body: JSON.stringify({
                rate_limit: {
                    enabled: document.getElementById('rateLimitEnabled').checked,
                    requests_per_minute: parseInt(document.getElementById('rateLimitRpm').value, 10) || 60,
                    per: document.getElementById('rateLimitPer').value,
                },
            }),
        });
        status.innerHTML = '<span class="text-green">Rate limit saved</span>';
        setTimeout(() => { status.textContent = ''; }, 3000);
    } catch (e) {
        status.innerHTML = '<span class="text-red">Error: ' + escapeHtml(e.message) + '</span>';
    }
}

async function saveWebhook() {
    const status = document.getElementById('webhookStatus');
    try {
        const body = {
            webhook: {
                enabled: document.getElementById('webhookEnabled').checked,
                type: document.getElementById('webhookType').value,
            },
        };
        const url = document.getElementById('webhookUrl').value.trim();
        if (url) body.webhook.url = url;
        await api('/api/settings/integrations', { method: 'PUT', body: JSON.stringify(body) });
        status.innerHTML = '<span class="text-green">Webhook saved</span>';
        document.getElementById('webhookUrl').value = '';
        await loadIntegrations();
        setTimeout(() => { status.textContent = ''; }, 3000);
    } catch (e) {
        status.innerHTML = '<span class="text-red">Error: ' + escapeHtml(e.message) + '</span>';
    }
}

async function testWebhook() {
    const status = document.getElementById('webhookStatus');
    status.innerHTML = '<span class="muted">Sending test payload...</span>';
    try {
        await api('/api/webhook/test', { method: 'POST' });
        status.innerHTML = '<span class="text-green">Test webhook dispatched</span>';
    } catch (e) {
        status.innerHTML = '<span class="text-red">Error: ' + escapeHtml(e.message) + '</span>';
    }
}

// --- Settings: Passthrough ---
async function loadPassthroughSettings() {
    try {
        const [pt, cfg] = await Promise.all([api('/api/settings/passthrough'), api('/api/config')]);
        const providers = Object.keys(cfg.providers || {});
        const allowed = new Set(pt.providers || []);
        const container = document.getElementById('passthroughSettings');
        if (!container) return;
        container.innerHTML = `
            <div class="form-row">
                <label class="check-label">
                    <input type="checkbox" id="passthroughEnabled" ${pt.enabled ? 'checked' : ''} />
                    <span>Expose ticked providers' full catalog in /v1/models</span>
                </label>
            </div>
            <div class="passthrough-grid">
                ${providers.map(pn => `
                    <label class="passthrough-chip">
                        <input type="checkbox" class="passthrough-prov" value="${escapeHtml(pn)}" ${allowed.has(pn) ? 'checked' : ''} ${!pt.enabled ? 'disabled' : ''} />
                        <span>${escapeHtml(pn)}</span>
                    </label>`).join('')}
            </div>
            <div class="form-actions">
                <button class="term-btn" type="button" onclick="savePassthrough()">Save Passthrough</button>
            </div>
        `;
        const toggle = document.getElementById('passthroughEnabled');
        if (toggle) {
            toggle.addEventListener('change', () => {
                document.querySelectorAll('.passthrough-prov').forEach(cb => { cb.disabled = !toggle.checked; });
            });
        }
    } catch (e) { console.error('Passthrough load failed:', e); }
}

async function savePassthrough() {
    const toggle = document.getElementById('passthroughEnabled');
    const enabled = toggle ? toggle.checked : false;
    const providers = [...document.querySelectorAll('.passthrough-prov:checked')].map(cb => cb.value);
    try {
        await api('/api/settings/passthrough', {
            method: 'PUT',
            body: JSON.stringify({ enabled, providers }),
        });
        uiToast('Passthrough settings saved');
        loadPassthroughSettings();
    } catch (e) {
        uiToast(`Passthrough update failed: ${e.message}`, 'error');
    }
}

// --- Settings: User-Agent Harness ---
let _uaPresets = {};
let _headerProfiles = {};

async function loadUserAgentSettings() {
    try {
        const data = await api('/api/settings/user-agent');
        _uaPresets = data.presets || {};
        _headerProfiles = data.header_profiles || {};
        const sel = document.getElementById('uaPreset');
        if (sel) sel.value = data.mode || 'fllmingo';
        const customInput = document.getElementById('uaCustomValue');
        if (customInput) customInput.value = data.custom_value || '';
        onUaPresetChange();
    } catch (e) {
        console.error('Failed to load User-Agent settings:', e);
    }
}

function onUaPresetChange() {
    const sel = document.getElementById('uaPreset');
    const customRow = document.getElementById('uaCustomRow');
    if (!sel) return;
    const mode = sel.value;
    if (customRow) customRow.style.display = (mode === 'custom') ? 'block' : 'none';
    updateUaPreview();
}

function updateUaPreview() {
    const sel = document.getElementById('uaPreset');
    const customInput = document.getElementById('uaCustomValue');
    const preview = document.getElementById('uaActivePreview');
    if (!sel || !preview) return;

    const mode = sel.value;
    let headers = { 'Content-Type': 'application/json' };

    if (mode === 'passthrough') {
        preview.textContent = '[Passthrough mode: forwards incoming client User-Agent header]';
        return;
    } else if (mode === 'custom') {
        const val = customInput ? (customInput.value.trim() || 'FLLMingo/1.0 (LLM-Router)') : 'FLLMingo/1.0 (LLM-Router)';
        headers['User-Agent'] = val;
    } else if (_headerProfiles[mode]) {
        headers = { ...headers, ..._headerProfiles[mode] };
    } else if (_uaPresets[mode]) {
        headers['User-Agent'] = _uaPresets[mode];
    } else {
        headers['User-Agent'] = 'FLLMingo/1.0 (LLM-Router)';
    }

    const lines = Object.entries(headers).map(([k, v]) => `${k}: ${v}`);
    preview.textContent = lines.join('\n');
}

async function saveUserAgentSettings() {
    const sel = document.getElementById('uaPreset');
    const customInput = document.getElementById('uaCustomValue');
    const status = document.getElementById('uaStatus');
    if (!sel) return;

    const mode = sel.value;
    const custom_value = customInput ? customInput.value.trim() : '';

    try {
        if (status) status.innerHTML = '<span class="muted">Saving...</span>';
        await api('/api/settings/user-agent', {
            method: 'PUT',
            body: JSON.stringify({ mode, custom_value }),
        });
        if (status) status.innerHTML = '<span class="text-green">Saved User-Agent harness</span>';
        setTimeout(() => { if (status) status.innerHTML = ''; }, 3000);
        loadUserAgentSettings();
    } catch (e) {
        if (status) status.innerHTML = `<span class="text-red">Error: ${escapeHtml(e.message)}</span>`;
    }
}

// --- Settings: Budget (populates all 5 fields unconditionally) ---
async function loadBudget() {
    try {
        const data = await api('/api/budget/status');
        document.getElementById('budgetEnabled').checked = Boolean(data.enabled);
        document.getElementById('budgetDaily').value = data.daily?.limit ?? 0;
        document.getElementById('budgetMonthly').value = data.monthly?.limit ?? 0;
        document.getElementById('budgetAlertAt').value = data.alert_at_percent ?? 80;
        document.getElementById('budgetAutoPause').checked = (data.auto_pause === true);

        const dUsed = Number(data.daily?.used || 0);
        const dLim = Number(data.daily?.limit || 0);
        const mUsed = Number(data.monthly?.used || 0);
        const mLim = Number(data.monthly?.limit || 0);
        const dailyPct = dLim > 0 ? (dUsed / dLim * 100).toFixed(1) : '0.0';
        const monthlyPct = mLim > 0 ? (mUsed / mLim * 100).toFixed(1) : '0.0';
        document.getElementById('budgetUsage').innerHTML = `
            <div class="muted">Daily: $${dUsed.toFixed(2)} / $${dLim.toFixed(2)} (${dailyPct}%)</div>
            <div class="muted">Monthly: $${mUsed.toFixed(2)} / $${mLim.toFixed(2)} (${monthlyPct}%)</div>
        `;
    } catch (e) { console.error('Budget load failed:', e); }
}

async function saveBudget() {
    const status = document.getElementById('budgetStatus');
    try {
        await api('/api/budget', {
            method: 'PUT',
            body: JSON.stringify({
                enabled: document.getElementById('budgetEnabled').checked,
                daily_limit: parseFloat(document.getElementById('budgetDaily').value) || 0,
                monthly_limit: parseFloat(document.getElementById('budgetMonthly').value) || 0,
                alert_at_percent: parseInt(document.getElementById('budgetAlertAt').value, 10) || 80,
                auto_pause: document.getElementById('budgetAutoPause').checked,
            }),
        });
        status.innerHTML = '<span class="text-green">Budget saved</span>';
        await loadBudget();
        setTimeout(() => { status.textContent = ''; }, 3000);
    } catch (e) {
        status.innerHTML = '<span class="text-red">Error: ' + escapeHtml(e.message) + '</span>';
    }
}

// --- Settings: Health Probes (uses dedicated /api/settings/health-probe) ---
async function loadHealthProbe() {
    try {
        const hp = await api('/api/settings/health-probe');
        const en = document.getElementById('probeEnabled');
        const iv = document.getElementById('probeInterval');
        if (en) en.checked = Boolean(hp.enabled);
        if (iv) iv.value = hp.interval_seconds || 300;
    } catch (e) { console.error('Health probe load failed:', e); }
}

async function saveHealthProbe() {
    const status = document.getElementById('probeStatus');
    try {
        await api('/api/settings/health-probe', {
            method: 'PUT',
            body: JSON.stringify({
                enabled: document.getElementById('probeEnabled').checked,
                interval_seconds: Math.max(60, parseInt(document.getElementById('probeInterval').value, 10) || 300),
            }),
        });
        status.innerHTML = '<span class="text-green">Health probe saved</span>';
        setTimeout(() => { status.textContent = ''; }, 3000);
    } catch (e) {
        status.innerHTML = '<span class="text-red">Error: ' + escapeHtml(e.message) + '</span>';
    }
}

// --- Settings: Backup / Restore ---
async function downloadBackup() {
    const status = document.getElementById('backupStatus');
    try {
        const res = await fetch('/api/backup', {
            headers: { 'X-Dashboard-Token': getDashboardToken() },
        });
        if (!res.ok) throw new Error('Backup failed: ' + res.status);
        const data = await res.json();
        const blob = new Blob([data.config], { type: 'text/yaml' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `fllmingo-backup-${data.timestamp}.yaml`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
        status.innerHTML = '<span class="text-green">Backup downloaded</span>';
        setTimeout(() => { status.textContent = ''; }, 3000);
    } catch (e) {
        status.innerHTML = '<span class="text-red">Error: ' + escapeHtml(e.message) + '</span>';
    }
}

async function restoreBackup(event) {
    const status = document.getElementById('backupStatus');
    const file = event.target.files && event.target.files[0];
    if (!file) return;
    try {
        const ok = await uiConfirm(
            `Restore router configuration from "${file.name}"? Current config will be overwritten.`,
            'Restore Configuration',
            true
        );
        if (!ok) return;
        const text = await file.text();
        await api('/api/restore', {
            method: 'POST',
            body: JSON.stringify({ config: text }),
        });
        status.innerHTML = '<span class="text-green">Config restored and hot-reloaded</span>';
        uiToast('Configuration restored');
        setTimeout(() => { if (status) status.textContent = ''; }, 5000);
    } catch (e) {
        status.innerHTML = '<span class="text-red">Error: ' + escapeHtml(e.message) + '</span>';
        setTimeout(() => { if (status) status.textContent = ''; }, 5000);
    } finally {
        event.target.value = '';
    }
}

// --- Settings: Export Logs ---
async function exportLogs() {
    const format = document.getElementById('exportFormat').value;
    const days = parseInt(document.getElementById('exportDays').value, 10) || 7;
    try {
        const res = await fetch(`/api/export/logs?format=${format}&days=${days}`, {
            headers: { 'X-Dashboard-Token': getDashboardToken() },
        });
        if (!res.ok) throw new Error('Export failed: ' + res.status);
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `fllmingo-logs.${format}`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
        uiToast(`Exported ${days}d logs as ${format.toUpperCase()}`);
    } catch (e) {
        uiToast('Export failed: ' + e.message, 'error');
    }
}

// --- Settings: Latency Stats ---
async function loadLatency() {
    try {
        const period = document.getElementById('latencyPeriod')?.value || '7d';
        const data = await api(`/api/stats/latency?period=${period}`);
        const tbody = document.getElementById('latencyBody');
        if (!data.providers || !data.providers.length) {
            tbody.innerHTML = '<tr><td colspan="6" class="muted">No latency samples for this window</td></tr>';
            return;
        }
        tbody.innerHTML = data.providers.map(p => `
            <tr>
                <td><code>${escapeHtml(p.provider)}</code></td>
                <td class="num">${formatNumber(p.count)}</td>
                <td class="num">${p.p50}ms</td>
                <td class="num ${p.p95 > 5000 ? 'text-amber' : ''}">${p.p95}ms</td>
                <td class="num ${p.p99 > 10000 ? 'text-red' : ''}">${p.p99}ms</td>
                <td class="num muted">${p.avg}ms</td>
            </tr>
        `).join('');
    } catch (e) {
        console.error('Latency load failed:', e);
        const tb = document.getElementById('latencyBody');
        if (tb) tb.innerHTML = '<tr><td colspan="6" class="text-red">Failed to load: ' + escapeHtml(e.message || e) + '</td></tr>';
    }
}

// --- Settings: Prompt Templates (delegated actions) ---
let _editingTemplate = null;

async function loadTemplates() {
    try {
        const templates = await api('/api/templates');
        const tbody = document.getElementById('templatesBody');
        if (!templates.length) {
            tbody.innerHTML = '<tr><td colspan="4" class="muted">No system templates configured</td></tr>';
            return;
        }
        tbody.innerHTML = templates.map(t => `
            <tr>
                <td class="text-cyan"><code>${escapeHtml(t.name)}</code></td>
                <td class="muted">${escapeHtml(t.description || '-')}</td>
                <td><code>${escapeHtml(t.model || '-')}</code></td>
                <td class="num">
                    <button class="term-btn-sm" type="button" data-action="edit-template" data-name="${escapeHtml(t.name)}">Edit</button>
                    <button class="term-btn-sm btn-danger" type="button" data-action="delete-template" data-name="${escapeHtml(t.name)}">Delete</button>
                </td>
            </tr>
        `).join('');
    } catch (e) {
        console.error('Templates load failed:', e);
        const tb = document.getElementById('templatesBody');
        if (tb) tb.innerHTML = '<tr><td colspan="4" class="text-red">Failed to load: ' + escapeHtml(e.message || e) + '</td></tr>';
    }
}

function showCreateTemplate() {
    _editingTemplate = null;
    document.getElementById('templateModalTitle').textContent = 'New Template';
    document.getElementById('tplName').value = '';
    document.getElementById('tplName').disabled = false;
    document.getElementById('tplDesc').value = '';
    document.getElementById('tplSystem').value = '';
    document.getElementById('tplModel').value = '';
    document.getElementById('tplTemp').value = '';
    document.getElementById('tplMaxTokens').value = '';
    openModal('templateModal');
}

async function editTemplate(name) {
    try {
        const templates = await api('/api/templates');
        const t = templates.find(x => x.name === name);
        if (!t) return;
        _editingTemplate = name;
        document.getElementById('templateModalTitle').textContent = `Edit Template: ${name}`;
        document.getElementById('tplName').value = t.name;
        document.getElementById('tplName').disabled = true;
        document.getElementById('tplDesc').value = t.description || '';
        document.getElementById('tplSystem').value = t.system_prompt || '';
        document.getElementById('tplModel').value = t.model || '';
        document.getElementById('tplTemp').value = t.temperature ?? '';
        document.getElementById('tplMaxTokens').value = t.max_tokens ?? '';
        openModal('templateModal');
    } catch (e) {
        uiToast('Failed to load template: ' + e.message, 'error');
    }
}

async function saveTemplate() {
    const name = document.getElementById('tplName').value.trim();
    if (!name) { uiToast('Template name is required', 'warn'); return; }
    const body = {
        name,
        description: document.getElementById('tplDesc').value,
        system_prompt: document.getElementById('tplSystem').value,
        model: document.getElementById('tplModel').value,
    };
    const t = document.getElementById('tplTemp').value;
    if (t !== '') body.temperature = parseFloat(t);
    const mt = document.getElementById('tplMaxTokens').value;
    if (mt !== '') body.max_tokens = parseInt(mt, 10);
    try {
        if (_editingTemplate) {
            await api(`/api/templates/${encodeURIComponent(_editingTemplate)}`, {
                method: 'PUT',
                body: JSON.stringify(body),
            });
        } else {
            await api('/api/templates', { method: 'POST', body: JSON.stringify(body) });
        }
        closeModal('templateModal');
        uiToast('Template saved');
        loadTemplates();
    } catch (e) {
        uiToast('Save failed: ' + e.message, 'error');
    }
}

async function deleteTemplate(name) {
    const ok = await uiConfirm(`Delete prompt template "${name}"?`, 'Delete Template', true);
    if (!ok) return;
    try {
        await api(`/api/templates/${encodeURIComponent(name)}`, { method: 'DELETE' });
        uiToast(`Deleted template "${name}"`);
        loadTemplates();
    } catch (e) {
        uiToast('Delete failed: ' + e.message, 'error');
    }
}

// --- Theme System (preserves inline SVG icon & updates --bg theme-color) ---
const FLLMINGO_THEMES = ['dark', 'light', 'vscode', 'amoled', 'solarized', 'nord'];
const FLLMINGO_THEME_KEY = 'fllmingo-theme';

function applyTheme(name, persist = true) {
    const theme = FLLMINGO_THEMES.includes(name) ? name : 'dark';
    document.documentElement.setAttribute('data-theme', theme);
    if (persist) {
        try { localStorage.setItem(FLLMINGO_THEME_KEY, theme); } catch (_) {}
    }

    document.querySelectorAll('.theme-card').forEach(card => {
        const selected = card.dataset.themeVal === theme;
        card.classList.toggle('active', selected);
        card.setAttribute('aria-pressed', selected ? 'true' : 'false');
    });

    const toggleBtn = document.getElementById('themeToggle');
    const toggleIcon = document.getElementById('themeToggleIcon');
    if (toggleIcon) {
        toggleIcon.setAttribute('href', theme === 'light' ? '#sprite-sun' : '#sprite-moon');
    }
    if (toggleBtn) {
        const labels = {
            dark: 'Royal Basalte',
            light: 'Stockholm Vellum',
            vscode: 'Library Walnut',
            amoled: 'Obsidian Gold',
            solarized: 'Prussian Archive',
            nord: 'Nordic Chancery',
        };
        toggleBtn.title = `Folio: ${labels[theme]} (click to cycle)`;
        toggleBtn.setAttribute('aria-label', `Current folio ${labels[theme]}; switch palette`);
    }

    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) {
        const canvas = getComputedStyle(document.documentElement).getPropertyValue('--bg').trim();
        if (canvas) meta.setAttribute('content', canvas);
    }

    window.dispatchEvent(new CustomEvent('fllmingo:themechange', { detail: { theme } }));
    return theme;
}

function selectTheme(name) {
    applyTheme(name, true);
}

function initTheme() {
    let saved = 'dark';
    try { saved = localStorage.getItem(FLLMINGO_THEME_KEY) || 'dark'; } catch (_) {}
    applyTheme(saved, false);
}

function toggleTheme() {
    const current = document.documentElement.getAttribute('data-theme') || 'dark';
    const index = FLLMINGO_THEMES.indexOf(current);
    applyTheme(FLLMINGO_THEMES[(index + 1) % FLLMINGO_THEMES.length], true);
}

// --- Public Model Aliases (delegated actions) ---
let _editingAlias = null;

async function loadAliases() {
    try {
        const aliases = await api('/api/aliases');
        const tbody = document.getElementById('aliasesBody');
        if (!aliases.length) {
            tbody.innerHTML = '<tr><td colspan="6" class="muted">No aliases configured yet. Click + New Alias to pin a direct model route.</td></tr>';
            return;
        }
        tbody.innerHTML = aliases.map(a => `
            <tr>
                <td class="text-cyan"><code>${escapeHtml(a.name)}</code></td>
                <td><code>${escapeHtml(a.provider || '?')}/${escapeHtml(a.model || '?')}</code></td>
                <td class="num">${a.max_retries ?? 2}</td>
                <td>${escapeHtml(a.display_name || a.name)}</td>
                <td class="muted">${escapeHtml(a.description || '-')}</td>
                <td class="num">
                    <button class="term-btn-sm" type="button" data-action="edit-alias" data-name="${escapeHtml(a.name)}">Edit</button>
                    <button class="term-btn-sm btn-danger" type="button" data-action="delete-alias" data-name="${escapeHtml(a.name)}">Delete</button>
                </td>
            </tr>
        `).join('');
    } catch (e) {
        console.error('Aliases load failed:', e);
        const tb = document.getElementById('aliasesBody');
        if (tb) tb.innerHTML = '<tr><td colspan="6" class="text-red">Failed to load: ' + escapeHtml(e.message || e) + '</td></tr>';
    }
}

async function _populateAliasProviderDropdown(currentProvider) {
    const sel = document.getElementById('aliasProvider');
    if (!sel) return;
    try {
        const provs = await api('/api/providers');
        const names = provs.map(p => p.name);
        sel.innerHTML = '<option value="">-- select provider --</option>' +
            names.map(n => `<option value="${escapeHtml(n)}"${n === currentProvider ? ' selected' : ''}>${escapeHtml(n)}</option>`).join('');
    } catch (e) {
        sel.innerHTML = '<option value="">(failed to load providers)</option>';
    }
}

async function populateAliasModelDropdown() {
    const prov = document.getElementById('aliasProvider').value;
    const dl = document.getElementById('aliasModelOptions');
    if (!prov || !dl) { if (dl) dl.innerHTML = ''; return; }
    if (!catalogData || !catalogData.length) {
        try { catalogData = await api('/api/catalog'); } catch (_) {}
    }
    const models = (catalogData || []).filter(m => m.provider === prov).map(m => m.id);
    dl.innerHTML = models.map(id => `<option value="${escapeHtml(id)}"></option>`).join('');
}

async function showCreateAlias() {
    _editingAlias = null;
    document.getElementById('aliasModalTitle').textContent = 'New Alias';
    document.getElementById('aliasName').value = '';
    document.getElementById('aliasName').disabled = false;
    document.getElementById('aliasDisplay').value = '';
    document.getElementById('aliasOwnedBy').value = '';
    document.getElementById('aliasDescription').value = '';
    document.getElementById('aliasModel').value = '';
    document.getElementById('aliasMaxRetries').value = 2;
    document.getElementById('aliasStatus').textContent = '';
    await _populateAliasProviderDropdown('');
    openModal('aliasModal');
}

async function editAlias(name) {
    try {
        const aliases = await api('/api/aliases');
        const a = aliases.find(x => x.name === name);
        if (!a) { uiToast('Alias not found', 'error'); return; }
        _editingAlias = name;
        document.getElementById('aliasModalTitle').textContent = `Edit Alias: ${name}`;
        document.getElementById('aliasName').value = a.name;
        document.getElementById('aliasName').disabled = false;
        document.getElementById('aliasDisplay').value = a.display_name || '';
        document.getElementById('aliasOwnedBy').value = a.owned_by || '';
        document.getElementById('aliasDescription').value = a.description || '';
        document.getElementById('aliasStatus').textContent = '';
        await _populateAliasProviderDropdown(a.provider || '');
        document.getElementById('aliasModel').value = a.model || '';
        document.getElementById('aliasMaxRetries').value = a.max_retries ?? 2;
        await populateAliasModelDropdown();
        openModal('aliasModal');
    } catch (e) {
        uiToast('Failed to load alias: ' + e.message, 'error');
    }
}

async function saveAlias() {
    const name = document.getElementById('aliasName').value.trim();
    const status = document.getElementById('aliasStatus');
    if (!name) { status.innerHTML = '<span class="text-red">Alias public name is required</span>'; return; }

    const provider = document.getElementById('aliasProvider').value;
    const model = document.getElementById('aliasModel').value.trim();
    const maxRetries = parseInt(document.getElementById('aliasMaxRetries').value, 10);
    if (!provider) { status.innerHTML = '<span class="text-red">Provider is required</span>'; return; }
    if (!model) { status.innerHTML = '<span class="text-red">Upstream model ID is required</span>'; return; }

    const body = {
        provider,
        model,
        max_retries: Number.isFinite(maxRetries) ? maxRetries : 2,
        display_name: document.getElementById('aliasDisplay').value.trim(),
        owned_by: document.getElementById('aliasOwnedBy').value.trim() || 'fllmingo',
        description: document.getElementById('aliasDescription').value.trim(),
    };

    try {
        if (_editingAlias) {
            if (name !== _editingAlias) body.rename = name;
            await api(`/api/aliases/${encodeURIComponent(_editingAlias)}`, {
                method: 'PUT',
                body: JSON.stringify(body),
            });
        } else {
            body.name = name;
            await api('/api/aliases', { method: 'POST', body: JSON.stringify(body) });
        }
        closeModal('aliasModal');
        uiToast('Alias saved');
        loadAliases();
    } catch (e) {
        status.innerHTML = '<span class="text-red">' + escapeHtml(e.message) + '</span>';
    }
}

async function deleteAlias(name) {
    const ok = await uiConfirm(
        `Delete alias "${name}"? Clients requesting "${name}" will receive 404 responses.`,
        'Delete Public Alias',
        true
    );
    if (!ok) return;
    try {
        await api(`/api/aliases/${encodeURIComponent(name)}`, { method: 'DELETE' });
        uiToast(`Deleted alias "${name}"`);
        loadAliases();
    } catch (e) {
        uiToast('Delete failed: ' + e.message, 'error');
    }
}

// --- Fast Tactical Boot Fade (240ms, skipped when already signed in or reduced-motion) ---
function runBootSequence() {
    const screen = document.getElementById('bootScreen');
    const text = document.getElementById('bootText');
    if (!screen || !text) return;
    const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (reduce || getDashboardToken()) {
        screen.classList.add('hidden');
        return;
    }
    const div = document.createElement('div');
    div.className = 'boot-line show';
    div.textContent = 'fllmingo // initializing control plane';
    text.appendChild(div);
    setTimeout(() => screen.classList.add('hidden'), 240);
}

// --- Delegated Click Listeners & Global Modal Keyboard/Backdrop Dismissal ---
function initGlobalDelegation() {
    if (_delegationInitialized) return;
    _delegationInitialized = true;

    document.addEventListener('click', (e) => {
        // 1. Click outside modal box on .modal-overlay closes modal
        if (e.target && e.target.classList && e.target.classList.contains('modal-overlay')) {
            if (e.target.id === 'confirmModal') {
                _resolveConfirm(false);
            } else {
                e.target.style.display = 'none';
            }
            return;
        }

        // 2. Delegated data-action buttons
        const btn = e.target.closest('[data-action]');
        if (btn) {
            const action = btn.dataset.action;
            const name = btn.dataset.name || '';
            const id = btn.dataset.id || '';
            if (action === 'edit-provider') editProvider(name);
            else if (action === 'delete-provider') deleteProvider(name);
            else if (action === 'reset-provider') unquarantineProvider(name);
            else if (action === 'edit-alias') editAlias(name);
            else if (action === 'delete-alias') deleteAlias(name);
            else if (action === 'edit-template') editTemplate(name);
            else if (action === 'delete-template') deleteTemplate(name);
            else if (action === 'renew-key') renewKey(Number(id));
            else if (action === 'revoke-key') revokeKey(Number(id));
            return;
        }

        // 3. Request Logs row click -> Inspector
        const logRow = e.target.closest('tr[data-inspect-id]');
        if (logRow) {
            inspectRequest(Number(logRow.dataset.inspectId));
            return;
        }

        // 4. Catalog row click -> Expand detail
        const catRow = e.target.closest('tr.cat-row[data-detail]');
        if (catRow) {
            toggleCatalogDetail(catRow.dataset.detail);
        }
    });

    // Escape closes topmost open modal or mobile drawer
    window.addEventListener('keydown', (e) => {
        if (e.key !== 'Escape') return;
        const modals = Array.from(document.querySelectorAll('.modal-overlay'))
            .filter(m => m.style.display && m.style.display !== 'none');
        if (modals.length) {
            const top = modals[modals.length - 1];
            if (top.id === 'confirmModal') _resolveConfirm(false);
            else top.style.display = 'none';
            return;
        }
        closeSidebar();
    });

    // Unified 768px mobile drawer breakpoint
    window.addEventListener('resize', () => {
        if (window.innerWidth > 768) closeSidebar();
    });
}

// --- Idempotent Init ---
function initApp() {
    initTheme();
    initNav();
    initGlobalDelegation();
    connectWS();
    loadLogoVersion();
    loadStatus();
    loadUsage();
    if (refreshInterval) clearInterval(refreshInterval);
    refreshInterval = setInterval(() => {
        loadStatus();
        loadUsage();
    }, 5000);
}

document.addEventListener('DOMContentLoaded', () => {
    initTheme();
    initGlobalDelegation();
    runBootSequence();

    const existingToken = getDashboardToken();
    if (existingToken) {
        fetch('/api/status', { headers: { 'X-Dashboard-Token': existingToken } })
            .then(res => {
                if (res.ok) {
                    hideLogin();
                    initApp();
                } else {
                    clearDashboardToken();
                    showLogin();
                }
            })
            .catch(() => showLogin());
    } else {
        showLogin();
    }
});

// --- Navigation (idempotent listener attachment) ---
function initNav() {
    if (_navInitialized) return;
    _navInitialized = true;
    document.querySelectorAll('.nav-tab, .bn-tab').forEach(btn => {
        if (!btn.dataset.page) return;
        btn.addEventListener('click', () => switchPage(btn.dataset.page));
    });
}

function closeSidebar() {
    const sb = document.getElementById('sidebar');
    const bd = document.getElementById('sidebarBackdrop');
    if (sb) sb.classList.remove('open');
    if (bd) bd.classList.remove('show');
}

function toggleSidebar() {
    const sb = document.getElementById('sidebar');
    const bd = document.getElementById('sidebarBackdrop');
    if (!sb) return;
    const isOpen = sb.classList.toggle('open');
    if (bd) bd.classList.toggle('show', isOpen);
}

function burstActiveNav(page) {
    const active = document.querySelector(`.sidebar-item[data-page="${page}"]`);
    if (!active) return;
    active.classList.remove('nav-burst');
    void active.offsetWidth;
    active.classList.add('nav-burst');
    setTimeout(() => active.classList.remove('nav-burst'), 380);
}

function switchPage(page) {
    if (!page) return;
    currentPage = page;
    document.querySelectorAll('.nav-tab, .bn-tab').forEach(t => {
        if (!t.dataset.page) return;
        t.classList.toggle('active', t.dataset.page === page);
    });
    document.querySelectorAll('.page').forEach(p => {
        p.classList.toggle('active', p.id === `page-${page}`);
    });
    burstActiveNav(page);
    closeSidebar();

    switch (page) {
        case 'status': loadStatus(); loadUsage(); rehydrateLiveFeed(); break;
        case 'providers': loadProviders(); break;
        case 'tiers': loadTiers(); loadAliases(); break;
        case 'logs': loadLogs(); break;
        case 'catalog': loadCatalog(); break;
        case 'leaderboard': loadLeaderboard(); break;
        case 'config': loadConfig(); break;
        case 'settings':
            loadApiKeys();
            loadIntegrations();
            loadUserAgentSettings();
            loadPassthroughSettings();
            loadBudget();
            loadLatency();
            loadTemplates();
            loadHealthProbe();
            loadCircuitBreaker();
            loadContentFilterBypass();
            break;
    }
}

// --- WebSocket Live Routing Feed ---
function connectWS() {
    if (ws) {
        try {
            _wsIntentionalClose = true;
            ws.close();
        } catch (_) {}
        ws = null;
    }
    _wsIntentionalClose = false;
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    ws = new WebSocket(`${proto}//${location.host}/ws`);
    ws.onopen = () => {
        const dot = document.getElementById('statusDot');
        const txt = document.getElementById('statusText');
        if (dot) dot.className = 'status-dot online';
        if (txt) txt.textContent = 'ONLINE';
    };
    ws.onmessage = (e) => {
        try { handleWSMessage(JSON.parse(e.data)); } catch (err) { console.warn('Bad WS payload:', err); }
    };
    ws.onclose = () => {
        if (_wsIntentionalClose) return;
        const dot = document.getElementById('statusDot');
        const txt = document.getElementById('statusText');
        if (dot) dot.className = 'status-dot error';
        if (txt) txt.textContent = 'RECONNECTING';
        setTimeout(() => {
            if (!_wsIntentionalClose && getDashboardToken()) connectWS();
        }, 3000);
    };
    ws.onerror = () => { try { ws.close(); } catch (_) {} };
}

const _liveBuffer = [];
const _LIVE_BUFFER_MAX = 100;

function handleWSMessage(msg) {
    const { type, data } = msg;
    let cls = '', text = '';

    switch (type) {
        case 'status':
            if (data.phase === 'attempt') {
                text = `-> routing ${data.model} via ${data.provider} (#${data.attempt})`;
            } else if (data.phase === 'failed') {
                text = `[ERR] ${data.provider} ${data.status}: ${data.error}`;
                cls = 'fail';
                _liveStreak = 0;
            } else if (data.phase === 'retry_strip') {
                text = `[RETRY] stripped: ${(data.stripped || []).join(', ')}`;
                cls = 'retry';
            } else if (data.phase === 'skip') {
                text = `[SKIP] ${data.provider} quarantined`;
                cls = 'fail';
            } else {
                return;
            }
            break;
        case 'done':
            _liveStreak += 1;
            text = `[OK] ${data.model} via ${data.provider} (${data.latency_ms}ms)`;
            if (typeof data.cost === 'number') text += ` $${data.cost.toFixed(4)}`;
            if (typeof data.completion_tokens === 'number' && data.completion_tokens > 0) {
                text += ` [${data.completion_tokens} tok]`;
            }
            if (data.retried) text += ' [RETRIED]';
            cls = 'success';
            try { loadStatus(); } catch (_) {}
            try { loadUsage(); } catch (_) {}
            break;
        case 'error':
            _liveStreak = 0;
            text = `[FAIL] ${data.message || data.detail || 'unknown'}`;
            cls = 'fail';
            break;
        default:
            return;
    }

    const streakEl = document.getElementById('hudStreak');
    if (streakEl) streakEl.textContent = String(_liveStreak);

    const now = new Date().toLocaleTimeString('en-US', { hour12: false });
    const lineText = `${now} ${text}`;
    _liveBuffer.push({ text: lineText, cls });
    if (_liveBuffer.length > _LIVE_BUFFER_MAX) _liveBuffer.shift();

    const stream = document.getElementById('liveStream');
    if (!stream) return;
    if (stream.children.length === 1 && stream.firstChild.classList?.contains('muted')) {
        stream.innerHTML = '';
    }
    const line = document.createElement('div');
    line.className = `log-line ${cls} log-line-enter`;
    line.textContent = lineText;
    if (stream.children.length >= _LIVE_BUFFER_MAX) stream.removeChild(stream.firstChild);
    stream.appendChild(line);
    setTimeout(() => line.classList.remove('log-line-enter'), 260);
    stream.scrollTop = stream.scrollHeight;
}

function rehydrateLiveFeed() {
    const stream = document.getElementById('liveStream');
    if (!stream) return;
    stream.innerHTML = '';
    if (!_liveBuffer.length) {
        const empty = document.createElement('div');
        empty.className = 'log-line muted';
        empty.textContent = '$ awaiting routed traffic...';
        stream.appendChild(empty);
        return;
    }
    for (const { text, cls } of _liveBuffer) {
        const line = document.createElement('div');
        line.className = `log-line ${cls}`;
        line.textContent = text;
        stream.appendChild(line);
    }
    stream.scrollTop = stream.scrollHeight;
}

// --- Auth: Login Flow ---
const TOKEN_KEY = 'fllmingo-dashboard-token';

function getDashboardToken() {
    try {
        return localStorage.getItem(TOKEN_KEY) || sessionStorage.getItem(TOKEN_KEY) || '';
    } catch (_) {
        return '';
    }
}

function setDashboardToken(token, remember) {
    clearDashboardToken();
    try {
        if (remember) localStorage.setItem(TOKEN_KEY, token);
        else sessionStorage.setItem(TOKEN_KEY, token);
    } catch (_) {}
}

function clearDashboardToken() {
    try {
        localStorage.removeItem(TOKEN_KEY);
        sessionStorage.removeItem(TOKEN_KEY);
        localStorage.removeItem('llm-router-dashboard-token');
        sessionStorage.removeItem('llm-router-dashboard-token');
    } catch (_) {}
}

function logout() {
    clearDashboardToken();
    location.reload();
}

function showLogin(message) {
    document.getElementById('loginOverlay').style.display = 'flex';
    document.getElementById('app').style.display = 'none';
    const err = document.getElementById('loginError');
    if (err) err.textContent = message || '';
    const input = document.getElementById('loginToken');
    if (input) {
        input.value = '';
        input.focus();
    }
}

function hideLogin() {
    document.getElementById('loginOverlay').style.display = 'none';
    document.getElementById('app').style.display = '';
}

async function handleLogin() {
    const input = document.getElementById('loginToken');
    const err = document.getElementById('loginError');
    const token = input.value.trim();
    if (!token) {
        err.textContent = '> token required';
        return;
    }
    try {
        const res = await fetch('/api/status', {
            headers: { 'X-Dashboard-Token': token },
        });
        if (res.status === 401) {
            err.textContent = '> access denied: invalid token';
            input.select();
            return;
        }
        if (!res.ok) {
            err.textContent = '> server error: ' + res.status;
            return;
        }
        const remember = document.getElementById('loginRemember')?.checked || false;
        setDashboardToken(token, remember);
        try {
            const sr = await fetch('/api/auth/status');
            const sd = await sr.json();
            if (sd.needs_password_change) {
                document.getElementById('loginOverlay').style.display = 'none';
                document.getElementById('firstRunOverlay').style.display = 'flex';
                document.getElementById('firstRunNew').focus();
                return;
            }
        } catch (_) {}
        hideLogin();
        initApp();
    } catch (e) {
        err.textContent = '> connection failed';
    }
}

document.addEventListener('keydown', (e) => {
    const overlay = document.getElementById('loginOverlay');
    if (e.key === 'Enter' && overlay && overlay.style.display !== 'none') {
        handleLogin();
    }
});

// --- API Helper ---
async function api(path, opts = {}) {
    const headers = { 'Content-Type': 'application/json', ...opts.headers };
    const dashToken = getDashboardToken();
    if (dashToken) headers['X-Dashboard-Token'] = dashToken;
    const res = await fetch(path, { headers, ...opts });
    if (res.status === 401) {
        showLogin('Session expired - please authenticate again');
        throw new Error('Authentication required');
    }
    if (!res.ok) {
        let detail = `${res.status} ${res.statusText}`;
        try {
            const errJson = await res.json();
            if (errJson && errJson.detail) detail = String(errJson.detail);
        } catch (_) {}
        throw new Error(detail);
    }
    return res.json();
}

// --- UI Motion Helper ---
function setStatText(id, value) {
    const el = document.getElementById(id);
    if (!el) return;
    const text = String(value);
    if (el.textContent !== text) {
        el.textContent = text;
        el.classList.remove('stat-tick');
        void el.offsetWidth;
        el.classList.add('stat-tick');
    }
}

// --- Status Page + Tactical Shield HUD ---
async function loadStatus() {
    try {
        const data = await api('/api/status');
        const totalReq = Number(data.stats?.total || 0);
        const errRate = Number(data.stats?.error_rate || 0);
        _routerTodayRequests = totalReq;

        setStatText('statRequests', totalReq.toLocaleString());
        setStatText('statCost', `$${Number(data.stats?.total_cost || 0).toFixed(2)}`);

        const errEl = document.getElementById('statErrors');
        setStatText('statErrors', `${errRate}%`);
        if (errEl) {
            errEl.className = `stat-value ${errRate > 5 ? 'red' : errRate > 2 ? 'amber' : ''}`;
        }

        const tokens = Number(data.stats?.prompt_tokens || 0) + Number(data.stats?.completion_tokens || 0);
        setStatText('statTokens', formatTokens(tokens));

        // 5-Segment Shield Integrity HUD (blends request success + active provider health)
        const providers = Array.isArray(data.providers) ? data.providers : [];
        const healthyCount = providers.filter(p => p.status === 'healthy').length;
        const degradedCount = providers.length - healthyCount;
        const reqIntegrity = Math.max(0, Math.min(100, 100 - errRate));
        const provPenalty = providers.length > 0 ? (degradedCount / providers.length) * 18 : 0;
        const shieldPct = Math.max(0, Math.min(100, reqIntegrity - provPenalty));

        const shieldScoreEl = document.getElementById('shieldScore');
        if (shieldScoreEl) {
            shieldScoreEl.textContent = `${shieldPct.toFixed(1)}%`;
            shieldScoreEl.style.color = shieldPct < 75 ? 'var(--red)' : degradedCount > 0 ? 'var(--amber)' : 'var(--green)';
        }

        const pipsWrap = document.getElementById('heroHearts');
        if (pipsWrap) {
            const filled = Math.max(1, Math.round((shieldPct / 100) * 5));
            const pipTone = shieldPct < 75 ? 'crit' : (degradedCount > 0 || shieldPct < 95) ? 'warn' : '';
            pipsWrap.innerHTML = Array.from({ length: 5 }, (_, i) =>
                `<span class="pip ${i < filled ? pipTone : 'empty'}"></span>`
            ).join('');
        }

        const healthyEl = document.getElementById('hudHealthyCount');
        if (healthyEl) healthyEl.textContent = `${healthyCount}/${providers.length}`;
        const summaryTag = document.getElementById('healthSummaryTag');
        if (summaryTag) summaryTag.textContent = `${healthyCount} of ${providers.length} healthy`;

        renderRouterXpWidgets();

        const tbody = document.getElementById('healthBody');
        if (!providers.length) {
            tbody.innerHTML = '<tr><td colspan="6" class="muted">No provider telemetry yet</td></tr>';
        } else {
            tbody.innerHTML = providers.map(p => {
                const bc = p.status === 'healthy' ? 'badge-online' : p.status === 'quarantined' ? 'badge-offline' : 'badge-degraded';
                const reqs = Number(p.total_requests || 0);
                const fails = Number(p.total_failures || 0);
                const hp = reqs > 0 ? Math.max(0, Math.round(((reqs - fails) / reqs) * 100)) : 100;
                const hpTone = hp < 60 ? 'crit' : hp < 88 ? 'warn' : '';
                return `<tr>
                    <td><code>${escapeHtml(p.provider)}</code></td>
                    <td><span class="badge ${bc}">${escapeHtml(p.status).toUpperCase()}</span></td>
                    <td class="num">${formatNumber(reqs)}</td>
                    <td class="num ${fails > 0 ? 'text-amber' : ''}">${formatNumber(fails)}</td>
                    <td class="num">
                        <span class="mini-hp-wrap">
                            <span class="mini-hp-track"><span class="mini-hp-fill ${hpTone}" style="width:${hp}%"></span></span>
                            <span class="mini-hp-pct">${hp}%</span>
                        </span>
                    </td>
                    <td class="num muted">${p.last_failure ? new Date(p.last_failure).toLocaleTimeString('en-US', { hour12: false }) : '-'}</td>
                </tr>`;
            }).join('');
        }
    } catch (e) { console.error('Status load failed:', e); }
}

// --- Providers Page (Clean truncated endpoint, 6-stat grid, padded HP bar, delegated buttons) ---
let _editingProvider = null;

async function loadProviders() {
    try {
        const providers = await api('/api/providers');
        const container = document.getElementById('providersList');

        if (!providers.length) {
            container.innerHTML = '<div class="panel panel-pad muted">No providers configured. Click + Add Provider to connect an upstream gateway.</div>';
            return;
        }

        container.innerHTML = providers.map(p => {
            const statusBadge = p.status === 'healthy' ? 'badge-online'
                : p.status === 'quarantined' ? 'badge-offline' : 'badge-degraded';
            const statusLabel = (p.status || 'unknown').toUpperCase();
            const resetBtn = (p.status === 'quarantined' || p.status === 'degraded' || p.total_failures > 0)
                ? `<button class="term-btn-sm btn-success" type="button" data-action="reset-provider" data-name="${escapeHtml(p.name)}">Reset</button>`
                : '';
            const total = Number(p.total_requests || 0);
            const fails = Number(p.total_failures || 0);
            const hp = total > 0 ? Math.max(0, Math.round(((total - fails) / total) * 100)) : 100;
            const hpClass = hp < 50 ? 'crit' : hp < 85 ? 'warn' : '';

            return `<div class="provider-card">
                <div class="provider-card-header">
                    <span class="provider-card-name" title="${escapeHtml(p.name)}">${escapeHtml(p.name)}</span>
                    <span class="badge ${statusBadge}">${statusLabel}</span>
                </div>
                <div class="provider-endpoint-box" title="${escapeHtml(p.endpoint)}">${escapeHtml(p.endpoint)}</div>
                <div class="provider-card-details">
                    <div class="prov-stat"><span class="provider-detail-label">Protocol</span><span class="provider-detail-value">${escapeHtml(p.type)}</span></div>
                    <div class="prov-stat"><span class="provider-detail-label">Secret</span><span class="provider-detail-value">${escapeHtml(p.key_masked || '-')}</span></div>
                    <div class="prov-stat"><span class="provider-detail-label">Models</span><span class="provider-detail-value">${formatNumber(p.model_count || 0)}</span></div>
                    <div class="prov-stat"><span class="provider-detail-label">Timeout</span><span class="provider-detail-value">${p.timeout}s / ${p.max_retries}r</span></div>
                    <div class="prov-stat"><span class="provider-detail-label">Requests</span><span class="provider-detail-value">${formatNumber(total)}</span></div>
                    <div class="prov-stat"><span class="provider-detail-label">Failures</span><span class="provider-detail-value ${fails > 0 ? 'text-amber' : ''}">${formatNumber(fails)}</span></div>
                </div>
                <div class="provider-hp">
                    <div class="provider-hp-top">
                        <span class="provider-hp-label">FIDELITY ${hp}/100</span>
                        <span class="provider-hp-meta">${total > 0 ? ((total - fails) / total * 100).toFixed(1) + '% concord' : 'Unblemished'}</span>
                    </div>
                    <div class="provider-hp-bar"><div class="provider-hp-fill ${hpClass}" style="width:${hp}%"></div></div>
                </div>
                <div class="provider-card-actions">
                    ${resetBtn}
                    <button class="term-btn-sm" type="button" data-action="edit-provider" data-name="${escapeHtml(p.name)}">Edit</button>
                    <button class="term-btn-sm btn-danger" type="button" data-action="delete-provider" data-name="${escapeHtml(p.name)}">Delete</button>
                </div>
            </div>`;
        }).join('');
    } catch (e) { console.error('Providers load failed:', e); }
}

function showAddProvider() {
    _editingProvider = null;
    document.getElementById('providerModalTitle').textContent = 'Add Provider';
    document.getElementById('provName').value = '';
    document.getElementById('provName').disabled = false;
    document.getElementById('provEndpoint').value = '';
    document.getElementById('provKey').value = '';
    document.getElementById('provKey').placeholder = 'sk-... (stored in .env)';
    document.getElementById('provType').value = 'openai';
    document.getElementById('provTimeout').value = '60';
    document.getElementById('provRetries').value = '2';
    openModal('providerModal');
}

async function editProvider(name) {
    try {
        _editingProvider = name;
        const providers = await api('/api/providers');
        const p = providers.find(x => x.name === name);
        if (!p) return;

        document.getElementById('providerModalTitle').textContent = `Edit Provider: ${name}`;
        document.getElementById('provName').value = name;
        document.getElementById('provName').disabled = false;
        document.getElementById('provEndpoint').value = p.endpoint;
        document.getElementById('provKey').value = '';
        document.getElementById('provKey').placeholder = p.key_masked || 'Enter new key to rotate...';
        document.getElementById('provType').value = p.type;
        document.getElementById('provTimeout').value = p.timeout;
        document.getElementById('provRetries').value = p.max_retries;
        openModal('providerModal');
    } catch (e) {
        uiToast('Failed to load provider: ' + e.message, 'error');
    }
}

function closeProviderModal() {
    closeModal('providerModal');
    _editingProvider = null;
}

async function saveProvider() {
    const name = document.getElementById('provName').value.trim();
    const endpoint = document.getElementById('provEndpoint').value.trim();
    const key = document.getElementById('provKey').value.trim();
    const type = document.getElementById('provType').value;
    const timeout = parseInt(document.getElementById('provTimeout').value, 10) || 60;
    const retries = parseInt(document.getElementById('provRetries').value, 10);

    if (!name) { uiToast('Provider name is required', 'warn'); return; }
    if (!endpoint) { uiToast('Endpoint URL is required', 'warn'); return; }

    const body = {
        name,
        endpoint,
        type,
        timeout,
        max_retries: Number.isFinite(retries) ? retries : 2,
    };
    if (key) body.key = key;

    try {
        if (_editingProvider) {
            await api(`/api/providers/${encodeURIComponent(_editingProvider)}`, {
                method: 'PUT',
                body: JSON.stringify(body),
            });
        } else {
            await api(`/api/providers/${encodeURIComponent(name)}`, {
                method: 'POST',
                body: JSON.stringify(body),
            });
        }
        closeProviderModal();
        uiToast(`Saved provider "${name}"`);
        loadProviders();
    } catch (e) {
        uiToast(`Error: ${e.message}`, 'error');
    }
}

async function deleteProvider(name) {
    const ok = await uiConfirm(
        `Delete provider "${name}"? It will also be removed from any fallback tiers.`,
        'Delete Provider',
        true
    );
    if (!ok) return;
    try {
        const result = await api(`/api/providers/${encodeURIComponent(name)}`, { method: 'DELETE' });
        if (result.tier_refs_removed?.length) {
            uiToast(`Deleted "${name}" (removed from: ${result.tier_refs_removed.join(', ')})`);
        } else {
            uiToast(`Deleted provider "${name}"`);
        }
        loadProviders();
    } catch (e) {
        uiToast(`Error: ${e.message}`, 'error');
    }
}

async function unquarantineProvider(name) {
    try {
        const res = await api('/api/quarantine/reset', {
            method: 'POST',
            body: JSON.stringify({ provider: name }),
        });
        uiToast(res.message || `Reset quarantine for ${name}`);
        loadProviders();
        loadStatus();
    } catch (e) {
        uiToast(`Failed to reset quarantine: ${e.message}`, 'error');
    }
}

// --- Tiers CRUD + Pointer Drag-and-Drop ---
async function loadTiers() {
    try {
        const tiers = await api('/api/tiers');
        const cfg = await api('/api/config');
        const aliases = cfg.routing?.aliases || {};
        const container = document.getElementById('tiersContainer');
        container.innerHTML = '';

        const tierAliases = {};
        for (const [a, t] of Object.entries(aliases)) {
            (tierAliases[t] ??= []).push(a);
        }

        for (const [name, tier] of Object.entries(tiers)) {
            const models = (tier.models || []).map((m, i) => `
                <div class="tier-model" data-index="${i}" data-tier="${escapeHtml(name)}">
                    <span class="drag-handle" title="Drag to reorder">::</span>
                    <span class="priority">#${i + 1}</span>
                    <span class="model-name">${escapeHtml(m.model)}</span>
                    <span class="tier-model-right">
                        <span class="provider">via ${escapeHtml(m.provider)}</span>
                        <button class="remove-btn" type="button" data-tier="${escapeHtml(name)}" data-index="${i}" title="Remove">x</button>
                    </span>
                </div>`).join('');

            const aliasStr = tierAliases[name] ? ` <span class="muted">(${escapeHtml(tierAliases[name].join(', '))})</span>` : '';
            const card = document.createElement('div');
            card.className = 'tier-card';
            card.dataset.tierName = name;
            card.innerHTML = `
                <div class="tier-header">
                    <div><span class="tier-name-editable" data-tier="${escapeHtml(name)}" title="Click to rename">${escapeHtml(name).toUpperCase()}</span>${aliasStr}</div>
                    <div class="tier-header-actions">
                        <button class="term-btn-sm" type="button" data-add="${escapeHtml(name)}">+ Model</button>
                        <button class="term-btn-sm btn-danger" type="button" data-delete="${escapeHtml(name)}">Delete</button>
                    </div>
                </div>
                ${models || '<div class="tier-model muted">No models assigned yet - click + Model</div>'}`;
            container.appendChild(card);
        }

        initTierDelegation();
    } catch (e) { console.error('Tiers load failed:', e); }
}

function initTierDelegation() {
    const c = document.getElementById('tiersContainer');
    if (!c) return;
    if (c._clickHandler) c.removeEventListener('click', c._clickHandler);
    if (c._pointerHandler) c.removeEventListener('pointerdown', c._pointerHandler);

    const clickHandler = async (e) => {
        const addBtn = e.target.closest('button[data-add]');
        if (addBtn) { _addModelTargetTier = addBtn.dataset.add; showAddModelModal(_addModelTargetTier); return; }
        const deleteBtn = e.target.closest('button[data-delete]');
        if (deleteBtn) { await deleteTier(deleteBtn.dataset.delete); return; }
        const removeBtn = e.target.closest('button.remove-btn');
        if (removeBtn) { await removeModelFromTier(removeBtn.dataset.tier, parseInt(removeBtn.dataset.index, 10)); return; }
        const nameSpan = e.target.closest('.tier-name-editable');
        if (nameSpan) { startTierRename(nameSpan); }
    };
    c._clickHandler = clickHandler;
    c.addEventListener('click', clickHandler);
    c._pointerHandler = startTierDrag;
    c.addEventListener('pointerdown', startTierDrag);
}

let _tierDrag = null;

function startTierDrag(e) {
    const handle = e.target.closest('.drag-handle');
    if (!handle) return;
    const row = handle.closest('.tier-model');
    if (!row) return;
    e.preventDefault();

    const tier = row.dataset.tier;
    const index = parseInt(row.dataset.index, 10);
    const rect = row.getBoundingClientRect();
    const offsetY = e.clientY - rect.top;

    const clone = row.cloneNode(true);
    clone.classList.add('drag-clone');
    clone.style.width = rect.width + 'px';
    clone.style.left = rect.left + 'px';
    clone.style.top = rect.top + 'px';
    document.body.appendChild(clone);

    row.classList.add('dragging');
    _tierDrag = {
        sourceRow: row,
        sourceTier: tier,
        sourceIndex: index,
        clone,
        offsetY,
        targetTier: tier,
        targetIndex: index,
        handle,
    };

    try { handle.setPointerCapture(e.pointerId); } catch (_) {}
    handle.addEventListener('pointermove', onTierDragMove);
    handle.addEventListener('pointerup', onTierDragEnd);
    handle.addEventListener('pointercancel', onTierDragEnd);
}

function onTierDragMove(e) {
    if (!_tierDrag) return;
    e.preventDefault();
    _tierDrag.clone.style.top = (e.clientY - _tierDrag.offsetY) + 'px';
    _tierDrag.clone.style.left = _tierDrag.sourceRow.getBoundingClientRect().left + 'px';

    _tierDrag.clone.style.pointerEvents = 'none';
    const el = document.elementFromPoint(e.clientX, e.clientY);
    _tierDrag.clone.style.pointerEvents = '';
    if (!el) return;
    const overCard = el.closest('.tier-card');
    if (!overCard) return;

    document.querySelectorAll('.drop-above, .drop-below').forEach(n => {
        n.classList.remove('drop-above', 'drop-below');
    });

    _tierDrag.targetTier = overCard.dataset.tierName;
    const rows = Array.from(overCard.querySelectorAll('.tier-model[data-index]'))
        .filter(r => r !== _tierDrag.sourceRow);
    if (rows.length === 0) {
        _tierDrag.targetIndex = 0;
    } else {
        let inserted = false;
        for (const r of rows) {
            const rect = r.getBoundingClientRect();
            if (e.clientY < rect.top + rect.height / 2) {
                r.classList.add('drop-above');
                _tierDrag.targetIndex = parseInt(r.dataset.index, 10);
                inserted = true;
                break;
            }
        }
        if (!inserted) {
            const last = rows[rows.length - 1];
            last.classList.add('drop-below');
            _tierDrag.targetIndex = parseInt(last.dataset.index, 10) + 1;
        }
    }
}

async function onTierDragEnd() {
    if (!_tierDrag) return;
    const drag = _tierDrag;
    _tierDrag = null;

    drag.sourceRow.classList.remove('dragging');
    drag.clone.remove();
    document.querySelectorAll('.drop-above, .drop-below').forEach(n => {
        n.classList.remove('drop-above', 'drop-below');
    });
    if (drag.handle) {
        drag.handle.removeEventListener('pointermove', onTierDragMove);
        drag.handle.removeEventListener('pointerup', onTierDragEnd);
        drag.handle.removeEventListener('pointercancel', onTierDragEnd);
    }

    if (drag.sourceTier === drag.targetTier && drag.sourceIndex === drag.targetIndex) return;

    try {
        await api(`/api/tiers/${encodeURIComponent(drag.sourceTier)}/models/move`, {
            method: 'POST',
            body: JSON.stringify({
                source_tier: drag.sourceTier,
                source_index: drag.sourceIndex,
                target_tier: drag.targetTier,
                target_index: drag.targetIndex,
            }),
        });
        loadTiers();
    } catch (e) {
        uiToast('Reorder failed: ' + e.message, 'error');
        loadTiers();
    }
}

async function deleteTier(name) {
    const ok = await uiConfirm(`Delete tier "${name}"?`, 'Delete Fallback Tier', true);
    if (!ok) return;
    try {
        await api(`/api/tiers/${encodeURIComponent(name)}`, { method: 'DELETE' });
        uiToast(`Deleted tier "${name}"`);
        loadTiers();
    } catch (e) {
        uiToast(`Failed: ${e.message}`, 'error');
    }
}

function startTierRename(nameSpan) {
    const oldName = nameSpan.dataset.tier;
    const input = document.createElement('input');
    input.type = 'text';
    input.value = oldName;
    input.className = 'term-input tier-rename-input';
    nameSpan.replaceWith(input);
    input.focus();
    input.select();

    let finished = false;
    const finish = async () => {
        if (finished) return;
        finished = true;
        const newName = input.value.trim().toLowerCase();
        input.replaceWith(nameSpan);
        if (!newName || newName === oldName) return;
        try {
            await api(`/api/tiers/${encodeURIComponent(oldName)}`, {
                method: 'PUT',
                body: JSON.stringify({ name: newName }),
            });
            uiToast(`Renamed tier to "${newName}"`);
            loadTiers();
        } catch (e) {
            uiToast(`Rename failed: ${e.message}`, 'error');
        }
    };

    input.addEventListener('blur', finish);
    input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); input.blur(); }
        if (e.key === 'Escape') { input.value = oldName; input.blur(); }
    });
}

async function removeModelFromTier(tierName, index) {
    try {
        const tiers = await api('/api/tiers');
        const tier = tiers[tierName];
        if (!tier) return;
        tier.models.splice(index, 1);
        await api(`/api/tiers/${encodeURIComponent(tierName)}`, {
            method: 'PUT',
            body: JSON.stringify({ models: tier.models }),
        });
        loadTiers();
    } catch (e) {
        uiToast(`Failed: ${e.message}`, 'error');
    }
}

function showAddTierModal() {
    document.getElementById('newTierName').value = '';
    openModal('addTierModal');
}

async function createTier() {
    const name = document.getElementById('newTierName').value.trim().toLowerCase();
    if (!name) { uiToast('Enter a tier slug', 'warn'); return; }
    try {
        await api(`/api/tiers/${encodeURIComponent(name)}`, {
            method: 'POST',
            body: JSON.stringify({ models: [], strategy: 'fallback' }),
        });
        closeModal('addTierModal');
        uiToast(`Created tier "${name}"`);
        loadTiers();
    } catch (e) {
        uiToast(`Failed: ${e.message}`, 'error');
    }
}

// --- Add Model to Tier Modal (clears stale addModelCustom input!) ---
async function showAddModelModal(tierName) {
    _addModelTargetTier = tierName;
    document.getElementById('addModelTierName').textContent = tierName.toUpperCase();
    const customInput = document.getElementById('addModelCustom');
    if (customInput) customInput.value = '';

    if (!catalogData.length) {
        try { catalogData = await api('/api/catalog'); } catch (_) {}
    }

    const provSelect = document.getElementById('addModelProvider');
    const providers = await api('/api/providers').then(ps => ps.map(p => p.name));
    provSelect.innerHTML = '<option value="">-- select --</option>' +
        providers.map(p => `<option value="${escapeHtml(p)}">${escapeHtml(p)}</option>`).join('');

    const modelSelect = document.getElementById('addModelSelect');
    modelSelect.innerHTML = '<option value="">-- select provider first --</option>';
    modelSelect.onchange = () => {
        if (modelSelect.value && customInput) customInput.value = '';
    };
    openModal('addModelModal');
}

function filterModelsByProvider() {
    const prov = document.getElementById('addModelProvider').value;
    const select = document.getElementById('addModelSelect');
    if (!prov) {
        select.innerHTML = '<option value="">-- select provider first --</option>';
        return;
    }
    const models = catalogData.filter(m => m.provider === prov);
    select.innerHTML = '<option value="">-- select --</option>' +
        models.map(m => `<option value="${escapeHtml(m.id)}">${escapeHtml(m.id)}${m.in_tier ? ' *' : ''}</option>`).join('');
}

async function addModelToTier() {
    const provider = document.getElementById('addModelProvider').value;
    const customVal = document.getElementById('addModelCustom')?.value.trim();
    const model = customVal || document.getElementById('addModelSelect').value;
    if (!provider || !model) { uiToast('Select both a provider and model', 'warn'); return; }

    try {
        const tiers = await api('/api/tiers');
        const tier = tiers[_addModelTargetTier];
        if (!tier) { uiToast('Target tier not found', 'error'); return; }
        tier.models.push({ provider, model });
        await api(`/api/tiers/${encodeURIComponent(_addModelTargetTier)}`, {
            method: 'PUT',
            body: JSON.stringify({ models: tier.models }),
        });
        closeModal('addModelModal');
        uiToast(`Added ${model} to ${_addModelTargetTier}`);
        loadTiers();
    } catch (e) {
        uiToast(`Failed: ${e.message}`, 'error');
    }
}

// --- Logs Page (100% HTML-escaped, styled status badges, right-aligned numerics) ---
async function loadLogs() {
    try {
        const rows = await api('/api/requests?limit=100');
        const tbody = document.getElementById('logsBody');
        if (!rows.length) {
            tbody.innerHTML = '<tr><td colspan="8" class="muted">No requests logged yet</td></tr>';
            return;
        }
        tbody.innerHTML = rows.map(r => {
            const ts = r.timestamp ? new Date(r.timestamp).toLocaleTimeString('en-US', { hour12: false }) : '-';
            const codeNum = Number(r.status_code || 0);
            const sc = codeNum > 0 && codeNum < 300 ? 'badge-200' : codeNum < 500 ? 'badge-400' : 'badge-500';
            const modelName = r.resolved_model || r.incoming_model || '-';
            const provName = r.resolved_provider || '-';
            return `<tr class="clickable" data-inspect-id="${Number(r.id)}">
                <td class="muted"><code>#${Number(r.id)}</code></td>
                <td><code>${escapeHtml(ts)}</code></td>
                <td class="text-cyan"><code>${escapeHtml(modelName)}</code></td>
                <td><code>${escapeHtml(provName)}</code></td>
                <td><span class="badge ${sc}">${escapeHtml(r.status_code || '-')}</span></td>
                <td class="num">${r.latency_ms != null ? Number(r.latency_ms) + 'ms' : '-'}</td>
                <td class="num">${r.cost ? '$' + Number(r.cost).toFixed(4) : '-'}</td>
                <td class="num">${r.retried ? 'yes' : '-'}</td>
            </tr>`;
        }).join('');
    } catch (e) { console.error('Logs load failed:', e); }
}

// --- Payload Inspector ---
function inspectRequest(id) {
    document.getElementById('inspectId').value = id;
    switchPage('inspect');
    loadInspect();
}

async function loadInspect() {
    const id = document.getElementById('inspectId').value;
    if (!id) return;
    const el = document.getElementById('inspectContent');
    try {
        const d = await api(`/api/requests/${encodeURIComponent(id)}`);
        let out = `=== REQUEST #${d.id} ===\n`;
        out += `  Timestamp   : ${d.timestamp}\n`;
        out += `  Incoming    : ${d.incoming_model}\n`;
        out += `  Resolved    : ${d.resolved_model} via ${d.resolved_provider}\n`;
        out += `  Tier        : ${d.tier}\n`;
        out += `  Status      : ${d.status_code}\n`;
        out += `  Latency     : ${d.latency_ms}ms\n`;
        out += `  Tokens      : ${d.prompt_tokens} in / ${d.completion_tokens} out\n`;
        out += `  Cost        : $${Number(d.cost || 0).toFixed(6)}\n`;
        out += `  Retried     : ${d.retried ? 'YES' : 'no'}\n`;
        if (d.stripped_params) out += `  Stripped    : ${d.stripped_params}\n`;
        if (d.error) out += `\n=== ERROR ===\n${d.error}\n`;
        if (d.request_body) {
            try { out += `\n=== REQUEST BODY ===\n${JSON.stringify(JSON.parse(d.request_body), null, 2)}\n`; }
            catch { out += `\n=== REQUEST BODY ===\n${d.request_body}\n`; }
        }
        if (d.response_excerpt) out += `\n=== RESPONSE ===\n${d.response_excerpt}\n`;
        el.textContent = out;
        el.className = 'inspect-pre';
    } catch (e) {
        el.textContent = `$ error: request #${id} not found`;
        el.className = 'inspect-pre text-red';
    }
}

// --- Usage + Gamified Leaderboard Podium ---
function setUsagePeriod(value) {
    usagePeriod = value;
    loadUsage();
}

async function loadUsage() {
    try {
        const data = await api('/api/stats/tokens');
        const periods = data.periods || {};
        const current = periods[usagePeriod] || { total: 0, prompt: 0, completion: 0 };
        const allTime = periods.all || periods['30d'] || current;
        _routerLifetimeTokens = Number(allTime.total || current.total || 0);
        renderRouterXpWidgets();

        document.getElementById('usageTokens').textContent = formatNumber(current.total || 0);
        document.getElementById('usagePrompt').textContent = formatNumber(current.prompt || 0);
        document.getElementById('usageCompletion').textContent = formatNumber(current.completion || 0);
    } catch (e) { console.error('Usage load failed:', e); }
}

async function loadLeaderboard() {
    try {
        const sort = document.getElementById('leaderboardSort')?.value || 'requests';
        const period = document.getElementById('leaderboardPeriod')?.value || usagePeriod;
        const rows = await api(`/api/stats/leaderboard?sort=${sort}&period=${period}&dir=desc`);
        const tbody = document.getElementById('leaderboardBody');
        if (!rows.length) {
            tbody.innerHTML = '<tr><td colspan="7" class="muted">No model arena usage recorded yet</td></tr>';
            return;
        }
        const sortedRows = [...rows].sort((a, b) => {
            if (sort === 'requests') {
                const diff = Number(b.requests || 0) - Number(a.requests || 0);
                if (diff !== 0) return diff;
            } else if (sort === 'cost') {
                const diff = Number(b.cost || 0) - Number(a.cost || 0);
                if (diff !== 0) return diff;
            }
            return Number(b.total_tokens || 0) - Number(a.total_tokens || 0);
        });
        const sumTok = Math.max(1, sortedRows.reduce((acc, r) => acc + Number(r.total_tokens || 0), 0));
        const maxTok = Math.max(1, ...sortedRows.map(r => Number(r.total_tokens || 0)));

        tbody.innerHTML = sortedRows.map((row, idx) => {
            const rank = idx + 1;
            const rankCls = rank === 1 ? 'rank-chip rank-1'
                : rank === 2 ? 'rank-chip rank-2'
                : rank === 3 ? 'rank-chip rank-3'
                : 'rank-chip';
            const rowTok = Number(row.total_tokens || 0);
            const barPct = Math.round((rowTok / maxTok) * 100);
            const sharePct = ((rowTok / sumTok) * 100).toFixed(1);

            return `<tr>
                <td><span class="${rankCls}">${toRoman(rank)}</span></td>
                <td class="text-cyan"><code>${escapeHtml(row.model)}</code></td>
                <td><code>${escapeHtml(row.provider)}</code></td>
                <td class="num">${formatNumber(row.requests)}</td>
                <td class="num text-green">${formatNumber(row.prompt_tokens)}</td>
                <td class="num text-amber">${formatNumber(row.completion_tokens)}</td>
                <td class="num">
                    <div class="share-cell">
                        <span>${formatNumber(rowTok)} <span class="muted">(${sharePct}%)</span></span>
                        <span class="share-track"><span class="share-fill" style="width:${Math.max(4, barPct)}%"></span></span>
                    </div>
                </td>
            </tr>`;
        }).join('');
    } catch (e) { console.error('Leaderboard load failed:', e); }
}

// --- Live Model Catalog ---
let _catalogPage = 1;

function renderCatalog() {
    const search = (document.getElementById('catalogSearch')?.value || '').toLowerCase();
    const providerFilter = document.getElementById('catalogProviderFilter')?.value || '';
    const sortMode = document.getElementById('catalogSort')?.value || 'az';
    const pageSize = document.getElementById('catalogPageSize')?.value || '50';
    const tbody = document.getElementById('catalogBody');
    const paginationEl = document.getElementById('catalogPagination');

    const providers = [...new Set((catalogData || []).map(m => m.provider))].sort();
    const provSelect = document.getElementById('catalogProviderFilter');
    if (provSelect) {
        const prevVal = provSelect.value;
        provSelect.innerHTML = '<option value="">All Providers</option>' +
            providers.map(p => `<option value="${escapeHtml(p)}"${p === prevVal ? ' selected' : ''}>${escapeHtml(p)}</option>`).join('');
    }

    const filtered = (catalogData || []).filter(m => {
        const matchesSearch = !search || [m.id, m.provider].some(v => String(v).toLowerCase().includes(search));
        const matchesProvider = !providerFilter || m.provider === providerFilter;
        return matchesSearch && matchesProvider;
    });
    if (sortMode === 'za') filtered.sort((a, b) => String(b.id).localeCompare(String(a.id)));
    else filtered.sort((a, b) => String(a.id).localeCompare(String(b.id)));

    if (!filtered.length) {
        tbody.innerHTML = `<tr><td colspan="7" class="muted">${catalogData.length ? 'No matching models' : 'Click Refresh Catalog to query providers'}</td></tr>`;
        if (paginationEl) paginationEl.style.display = 'none';
        return;
    }

    let pageRows = filtered;
    if (pageSize !== 'all') {
        const size = parseInt(pageSize, 10) || 50;
        const totalPages = Math.max(1, Math.ceil(filtered.length / size));
        if (_catalogPage > totalPages) _catalogPage = totalPages;
        if (_catalogPage < 1) _catalogPage = 1;
        const start = (_catalogPage - 1) * size;
        pageRows = filtered.slice(start, start + size);
        if (paginationEl) {
            paginationEl.style.display = 'flex';
            document.getElementById('catalogPageInfo').textContent = `Page ${_catalogPage} / ${totalPages} (${filtered.length} models)`;
            document.getElementById('catalogPrev').disabled = _catalogPage === 1;
            document.getElementById('catalogNext').disabled = _catalogPage === totalPages;
        }
    } else if (paginationEl) {
        paginationEl.style.display = 'none';
    }

    tbody.innerHTML = pageRows.map((m, idx) => {
        const fmt = (n) => n == null ? '-' : formatNumber(n);
        const fmtCurrency = (n) => n == null ? '-' : `$${Number(n).toFixed(4)}`;
        const rowId = `cat-row-${idx}`;
        const detailId = `cat-detail-${idx}`;
        const details = [];
        if (m.description) details.push(['Description', escapeHtml(m.description)]);
        if (m.owned_by) details.push(['Owned by', escapeHtml(m.owned_by)]);
        if (m.canonical_slug) details.push(['Canonical slug', '<code>' + escapeHtml(m.canonical_slug) + '</code>']);
        if (m.hugging_face_id) details.push(['HuggingFace ID', '<code>' + escapeHtml(m.hugging_face_id) + '</code>']);
        if (m.modality) details.push(['Modality', escapeHtml(m.modality)]);
        if (m.input_modalities?.length) details.push(['Input modalities', m.input_modalities.map(escapeHtml).join(', ')]);
        if (m.tokenizer) details.push(['Tokenizer', escapeHtml(m.tokenizer)]);
        if (m.instruct_type) details.push(['Instruct type', escapeHtml(m.instruct_type)]);
        if (m.supported_parameters?.length) {
            details.push(['Supported params', m.supported_parameters.map(p => '<span class="param-pill">' + escapeHtml(p) + '</span>').join(' ')]);
        }
        if (m.pricing_raw) {
            const pricingRows = Object.entries(m.pricing_raw)
                .map(([k, v]) => `<tr><td class="muted">${escapeHtml(k)}</td><td><code>${escapeHtml(String(v))}</code></td></tr>`)
                .join('');
            details.push(['Full pricing', `<table class="detail-mini-table">${pricingRows}</table>`]);
        }
        if (m.per_request_limits) {
            details.push(['Per-request limits', '<code>' + escapeHtml(JSON.stringify(m.per_request_limits)) + '</code>']);
        }
        if (m.created) {
            details.push(['Created', new Date(m.created * 1000).toLocaleDateString()]);
        }
        if (m.deprecated) details.push(['Deprecated', '<span class="text-amber">Deprecated</span>']);

        const detailHtml = details.map(([k, v]) =>
            `<div class="catalog-detail-row"><span class="catalog-detail-label">${k}</span><span class="catalog-detail-value">${v}</span></div>`
        ).join('');

        return `<tr class="cat-row" id="${rowId}" data-detail="${detailId}">
            <td class="text-cyan"><code>${escapeHtml(m.id)}</code> <span class="expand-icon">+</span></td>
            <td><code>${escapeHtml(m.provider)}</code></td>
            <td class="num">${fmt(m.max_context_length)}</td>
            <td class="num">${fmt(m.max_output_tokens)}</td>
            <td class="num">${fmtCurrency(m.input_price)}</td>
            <td class="num">${fmtCurrency(m.output_price)}</td>
            <td>${m.in_tier ? '<span class="badge badge-online">TIERED</span>' : '<span class="muted">-</span>'}</td>
        </tr>
        <tr class="cat-detail-row" id="${detailId}" style="display:none">
            <td colspan="7"><div class="catalog-detail-panel">${detailHtml || '<span class="muted">No extended metadata reported</span>'}</div></td>
        </tr>`;
    }).join('');
}

function toggleCatalogDetail(id) {
    const row = document.getElementById(id);
    if (!row) return;
    const isOpen = row.style.display !== 'none';
    row.style.display = isOpen ? 'none' : 'table-row';
    const triggerRow = document.querySelector(`tr[data-detail="${id}"]`);
    if (triggerRow) {
        const icon = triggerRow.querySelector('.expand-icon');
        if (icon) icon.textContent = isOpen ? '+' : '-';
    }
}

function catalogPrevPage() { if (_catalogPage > 1) { _catalogPage--; renderCatalog(); } }
function catalogNextPage() { _catalogPage++; renderCatalog(); }
function changeCatalogPageSize() { _catalogPage = 1; renderCatalog(); }
function filterCatalog() { _catalogPage = 1; renderCatalog(); }
function loadCatalog() { return catalogData.length ? renderCatalog() : refreshCatalog(); }

async function refreshCatalog() {
    try {
        catalogData = await api('/api/catalog?refresh=true');
        renderCatalog();
        uiToast(`Loaded ${catalogData.length} models`);
    } catch (e) {
        console.error('Catalog refresh failed:', e);
        uiToast('Catalog refresh failed: ' + e.message, 'error');
    }
}

// --- Formatting & Escaping ---
function escapeHtml(text) {
    return String(text ?? '').replace(/[&<>"']/g, m => ({
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#39;',
    }[m]));
}

function formatNumber(n) {
    if (n == null) return '-';
    const num = Number(n);
    if (!Number.isFinite(num)) return String(n);
    return num.toLocaleString();
}

function formatTokens(n) {
    if (n == null) return '-';
    const num = Number(n);
    if (!Number.isFinite(num)) return String(n);
    if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(1)}m`;
    if (num >= 1_000) return `${(num / 1_000).toFixed(1)}k`;
    return num.toLocaleString();
}

async function loadLogoVersion() {
    try {
        const data = await api('/api/version');
        const ver = (data && data.version && data.version !== 'unknown') ? `Laureate ${data.version}` : 'Laureate';
        const el = document.getElementById('logoVersion');
        const sysVer = document.getElementById('sysInfoVersion');
        if (el) el.textContent = ver;
        if (sysVer) sysVer.textContent = `FLLMingo ${ver}`;
    } catch (_) {}
}

// --- Raw Config Editor (Secret-safe round-trip via PUT /api/config) ---
async function loadConfig() {
    try {
        const cfg = await api('/api/config');
        document.getElementById('configEditor').value = JSON.stringify(cfg, null, 2);
        const st = document.getElementById('configStatus');
        st.textContent = '$ config loaded (env-backed secrets preserved automatically on save)';
        st.className = 'panel-foot muted';
    } catch (e) {
        const st = document.getElementById('configStatus');
        st.textContent = `$ error: ${e.message}`;
        st.className = 'panel-foot text-red';
    }
}

async function saveConfig() {
    const st = document.getElementById('configStatus');
    try {
        await api('/api/config', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/x-yaml' },
            body: document.getElementById('configEditor').value,
        });
        st.textContent = '$ config saved and hot-reloaded';
        st.className = 'panel-foot text-green';
        uiToast('Configuration saved & reloaded');
    } catch (e) {
        st.textContent = `$ error: ${e.message}`;
        st.className = 'panel-foot text-red';
    }
}

// --- Client API Key Management (full width, zero button clipping, delegated actions) ---
async function loadApiKeys() {
    try {
        const keys = await api('/api/keys');
        const tbody = document.getElementById('keysBody');
        if (!keys.length) {
            tbody.innerHTML = '<tr><td colspan="8" class="muted">No client API keys issued yet. Click + Generate Key.</td></tr>';
            return;
        }
        tbody.innerHTML = keys.map(k => {
            const masked = escapeHtml(k.key_prefix || 'sk-') + '********';
            const expiry = k.expires_at ? new Date(k.expires_at).toLocaleDateString('en-US') : 'Never';
            const isExpiringSoon = k.expires_at && (new Date(k.expires_at).getTime() - Date.now() < 7 * 86400000);
            const quota = k.quota_requests ? `${formatNumber(k.quota_requests)} / ${escapeHtml(k.quota_period || '-')}` : 'Unlimited';
            const usage = formatNumber(k.usage_count || 0);
            const scopes = (k.allowed_tiers && k.allowed_tiers.length)
                ? k.allowed_tiers.map(t => `<span class="param-pill">${escapeHtml(t)}</span>`).join(' ')
                : '<span class="muted">all</span>';
            const statusBadge = !k.is_active
                ? '<span class="badge badge-offline">REVOKED</span>'
                : isExpiringSoon
                ? '<span class="badge badge-degraded">EXPIRING</span>'
                : '<span class="badge badge-online">ACTIVE</span>';
            return `<tr>
                <td>${escapeHtml(k.name)}</td>
                <td class="muted"><code>${masked}</code></td>
                <td>${scopes}</td>
                <td class="${isExpiringSoon ? 'text-amber' : ''}">${escapeHtml(expiry)}</td>
                <td>${quota}</td>
                <td class="num">${usage}</td>
                <td>${statusBadge}</td>
                <td class="num">
                    <button class="term-btn-sm" type="button" data-action="renew-key" data-id="${Number(k.id)}">Rotate</button>
                    <button class="term-btn-sm btn-danger" type="button" data-action="revoke-key" data-id="${Number(k.id)}">Revoke</button>
                </td>
            </tr>`;
        }).join('');
    } catch (e) { console.error('Keys load failed:', e); }
}

async function showGenerateKeyModal() {
    document.getElementById('newKeyName').value = '';
    document.getElementById('newKeyExpiry').value = '';
    document.getElementById('newKeyQuota').value = '';
    document.getElementById('newKeyPeriod').value = '';
    const wrap = document.getElementById('newKeyTiersWrap');
    if (wrap) {
        wrap.innerHTML = '<span class="muted">Loading tiers...</span>';
        try {
            const tiers = await api('/api/tiers');
            const names = Object.keys(tiers);
            wrap.innerHTML = names.length
                ? names.map(n => `<label class="tier-check"><input type="checkbox" value="${escapeHtml(n)}" /> <span>${escapeHtml(n)}</span></label>`).join('')
                : '<span class="muted">No tiers defined</span>';
        } catch (_) {
            wrap.innerHTML = '<span class="text-red">Failed to load tiers</span>';
        }
    }
    openModal('generateKeyModal');
}

async function generateKey() {
    const name = document.getElementById('newKeyName').value.trim();
    if (!name) { uiToast('Key label is required', 'warn'); return; }
    const body = { name };
    const expiry = document.getElementById('newKeyExpiry').value;
    if (expiry) body.expires_at = new Date(expiry).toISOString();
    const quota = parseInt(document.getElementById('newKeyQuota').value, 10);
    if (quota) body.quota_requests = quota;
    const period = document.getElementById('newKeyPeriod').value;
    if (period) body.quota_period = period;
    const checks = document.querySelectorAll('#newKeyTiersWrap input[type="checkbox"]:checked');
    const tiers = Array.from(checks).map(c => c.value);
    if (tiers.length) body.allowed_tiers = tiers;

    try {
        const result = await api('/api/keys', { method: 'POST', body: JSON.stringify(body) });
        closeModal('generateKeyModal');
        document.getElementById('revealedKey').value = result.key;
        document.getElementById('copyStatus').textContent = '';
        openModal('revealKeyModal');
        loadApiKeys();
    } catch (e) {
        uiToast(`Key generation failed: ${e.message}`, 'error');
    }
}

async function copyRevealedKey() {
    const input = document.getElementById('revealedKey');
    const status = document.getElementById('copyStatus');
    let success = false;
    try {
        if (navigator.clipboard && window.isSecureContext) {
            await navigator.clipboard.writeText(input.value);
            success = true;
        } else {
            input.select();
            success = document.execCommand('copy');
        }
    } catch (_) {
        try { input.select(); success = document.execCommand('copy'); } catch (_) {}
    }
    if (status) {
        status.innerHTML = success
            ? '<span class="text-green">Copied to clipboard</span>'
            : '<span class="text-red">Auto-copy blocked - select and copy manually</span>';
        setTimeout(() => { if (status) status.textContent = ''; }, 3000);
    }
    input.blur();
}

async function revokeKey(id) {
    const ok = await uiConfirm('Revoke this API key immediately? This cannot be undone.', 'Revoke API Key', true);
    if (!ok) return;
    try {
        await api(`/api/keys/${encodeURIComponent(id)}`, { method: 'DELETE' });
        uiToast('API key revoked');
        loadApiKeys();
    } catch (e) {
        uiToast(`Failed: ${e.message}`, 'error');
    }
}

async function renewKey(id) {
    const ok = await uiConfirm('Rotate this API key? The previous secret will stop working immediately.', 'Rotate API Key', true);
    if (!ok) return;
    try {
        const result = await api(`/api/keys/${encodeURIComponent(id)}/renew`, { method: 'POST' });
        document.getElementById('revealedKey').value = result.key;
        document.getElementById('copyStatus').textContent = '';
        openModal('revealKeyModal');
        loadApiKeys();
    } catch (e) {
        uiToast(`Rotation failed: ${e.message}`, 'error');
    }
}

// --- Bidirectional Text Transform (Content Filter Bypass) ---
async function loadContentFilterBypass() {
    try {
        const data = await api('/api/settings/content-filter-bypass');
        document.getElementById('cfbEnabled').checked = Boolean(data.enabled);
        document.getElementById('cfbMode').value = data.mode || 'symbol';
        document.getElementById('cfbProviders').value = (data.target_providers || []).join(', ');
        document.getElementById('cfbExtraWords').value = (data.extra_words || []).join(', ');
        document.getElementById('cfbCodeSafe').checked = (data.code_safe !== false);
        document.getElementById('cfbIncludeTools').checked = (data.include_tool_messages !== false);
        document.getElementById('cfbDeobfuscate').checked = (data.deobfuscate_response !== false);
    } catch (e) { console.error('cfb load', e); }
}

async function saveContentFilterBypass() {
    const providers = document.getElementById('cfbProviders').value
        .split(',').map(s => s.trim()).filter(Boolean);
    const extraWords = document.getElementById('cfbExtraWords').value
        .split(',').map(s => s.trim()).filter(Boolean);
    const payload = {
        enabled: document.getElementById('cfbEnabled').checked,
        mode: document.getElementById('cfbMode').value,
        target_providers: providers,
        extra_words: extraWords,
        code_safe: document.getElementById('cfbCodeSafe').checked,
        include_tool_messages: document.getElementById('cfbIncludeTools').checked,
        deobfuscate_response: document.getElementById('cfbDeobfuscate').checked,
    };
    try {
        await api('/api/settings/content-filter-bypass', { method: 'PUT', body: JSON.stringify(payload) });
        document.getElementById('cfbStatus').innerHTML = '<span class="badge badge-online">SAVED</span>';
        setTimeout(() => { const el = document.getElementById('cfbStatus'); if (el) el.innerHTML = ''; }, 3000);
    } catch (e) {
        document.getElementById('cfbStatus').innerHTML = '<span class="badge badge-offline">ERROR: ' + escapeHtml(e.message) + '</span>';
    }
}

// --- Circuit Breaker ---
async function loadCircuitBreaker() {
    try {
        const data = await api('/api/settings/circuit-breaker');
        document.getElementById('cbEnabled').checked = Boolean(data.enabled);
        document.getElementById('cbThreshold').value = data.failure_threshold ?? 3;
        document.getElementById('cbRecovery').value = data.recovery_timeout ?? 60;
    } catch (e) { console.error('cb load', e); }
}

async function saveCircuitBreaker() {
    const payload = {
        enabled: document.getElementById('cbEnabled').checked,
        failure_threshold: parseInt(document.getElementById('cbThreshold').value, 10) || 3,
        recovery_timeout: parseInt(document.getElementById('cbRecovery').value, 10) || 60,
    };
    try {
        await api('/api/settings/circuit-breaker', { method: 'PUT', body: JSON.stringify(payload) });
        document.getElementById('cbStatus').innerHTML = '<span class="badge badge-online">SAVED</span>';
        setTimeout(() => { const el = document.getElementById('cbStatus'); if (el) el.innerHTML = ''; }, 3000);
    } catch (e) {
        document.getElementById('cbStatus').innerHTML = '<span class="badge badge-offline">ERROR: ' + escapeHtml(e.message) + '</span>';
    }
}
