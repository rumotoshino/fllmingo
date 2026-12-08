/* ===================================================================
   FLLMingo v10 - OmniRoute-Grade AI Gateway & Routing Console (app.js)
   Interactive SVG Time-Series, Filterable Request Explorer + Slide-Over
   Trace Drawer, Live Streaming Playground, Combo Strategies, 6-Tab
   Settings Workspace, and Ctrl+K Command Palette. Zero native popups.
   =================================================================== */

// --- Global State ---
let ws = null;
let _wsIntentionalClose = false;
let currentPage = 'status';
let currentSettingsTab = 'general';
let overviewPeriod = '24h';
let chartMode = 'tokens';
let _lastTimeseries = null;
let refreshInterval = null;
let catalogData = [];
let _providersCache = [];
let _tiersCache = {};
let _aliasesCache = [];
let _addModelTargetTier = '';
let _navInitialized = false;
let _delegationInitialized = false;
let _liveStreak = 0;
let _routerLifetimeTokens = 0;
let _routerTodayRequests = 0;

// Logs Explorer state
let _logsPage = 1;
let _logsStatusClass = '';
let _logsRetriedOnly = false;
let _logsDebounceTimer = null;
let _logsCurrentRows = [];
let _drawerActiveId = null;
let _drawerCurrentRecord = null;

// Playground state
let _pgMessages = [];
let _pgAbortCtrl = null;

// Command Palette state
let _cmdkItems = [];
let _cmdkSelectedIdx = 0;

// --- Toast & In-DOM Confirm Dialog ---
function uiToast(message, kind = 'ok', ttlMs = 3400) {
    const stack = document.getElementById('toastStack');
    if (!stack) return;
    const item = document.createElement('div');
    item.className = kind === 'error' ? 'toast-item error' : kind === 'warn' ? 'toast-item warn' : 'toast-item';
    item.textContent = String(message || '');
    stack.appendChild(item);
    setTimeout(() => { if (item.parentNode) item.remove(); }, ttlMs);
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

// --- Modal & Secret Helpers ---
function openModal(id) {
    const el = document.getElementById(id);
    if (el) el.style.display = 'flex';
}

function closeModal(id) {
    if (id === 'confirmModal') { _resolveConfirm(false); return; }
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

function copyTextToClipboard(text, label = 'Copied to clipboard') {
    const val = String(text || '');
    if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(val).then(() => uiToast(label)).catch(() => _fallbackCopy(val, label));
    } else {
        _fallbackCopy(val, label);
    }
}

function _fallbackCopy(val, label) {
    const ta = document.createElement('textarea');
    ta.value = val;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); uiToast(label); } catch (_) { uiToast('Copy blocked by browser', 'warn'); }
    ta.remove();
}

function copyBaseEndpoint() {
    const url = `${location.origin}/v1`;
    copyTextToClipboard(url, `Copied API endpoint: ${url}`);
}

// --- Progression & Standing ---
const ROUTER_RANKS = [
    'Fellow',
    'Archivist',
    'Lector',
    'Provost',
    'Chancellor',
    'Grand Patron',
    'Laureate',
];

function toRoman(num) {
    const n = Math.max(1, Math.min(3999, Math.floor(Number(num) || 1)));
    const map = [
        [1000, 'M'], [900, 'CM'], [500, 'D'], [400, 'CD'],
        [100, 'C'], [90, 'XC'], [50, 'L'], [40, 'XL'],
        [10, 'X'], [9, 'IX'], [5, 'V'], [4, 'IV'], [1, 'I'],
    ];
    let rem = n, out = '';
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
    while (level < 99 && totalXp >= Math.floor(500 * Math.pow(level, 1.55))) level++;
    const prevFloor = level === 1 ? 0 : Math.floor(500 * Math.pow(level - 1, 1.55));
    const nextCeil = Math.floor(500 * Math.pow(level, 1.55));
    const pct = Math.min(100, Math.max(0, Math.round(((totalXp - prevFloor) / Math.max(1, nextCeil - prevFloor)) * 100)));
    const rankIdx = Math.min(ROUTER_RANKS.length - 1, Math.floor((level - 1) / 3));
    return { level, roman: toRoman(level), title: ROUTER_RANKS[rankIdx], totalXp, nextCeil, pct };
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
    if (sbXp) sbXp.textContent = `${formatTokens(prog.totalXp)} XP`;
    if (sbNext) sbNext.textContent = `Next ${formatTokens(prog.nextCeil)}`;
    if (tbLvl) tbLvl.textContent = `ORD. ${prog.roman}`;
    if (tbTitle) tbTitle.textContent = prog.title;
}

// --- Collapsible Left Rail ---
const RAIL_COLLAPSE_KEY = 'fllmingo-rail-collapsed';

function initRailCollapse() {
    const shell = document.getElementById('appShell');
    if (!shell) return;
    try {
        if (localStorage.getItem(RAIL_COLLAPSE_KEY) === '1') {
            shell.classList.add('rail-collapsed');
        }
    } catch (_) {}
}

function toggleRailCollapse() {
    const shell = document.getElementById('appShell');
    if (!shell) return;
    const collapsed = shell.classList.toggle('rail-collapsed');
    try { localStorage.setItem(RAIL_COLLAPSE_KEY, collapsed ? '1' : '0'); } catch (_) {}
}

// --- Ctrl+K / Cmd+K Command Palette ---
function openCommandPalette() {
    openModal('cmdkModal');
    const input = document.getElementById('cmdkInput');
    if (input) {
        input.value = '';
        input.focus();
    }
    _cmdkSelectedIdx = 0;
    renderCommandPalette();
}

function _buildCommandCatalog() {
    const cmds = [
        { label: 'Go to Overview & Time-Series', cat: 'Page', run: () => switchPage('status') },
        { label: 'Go to Request Explorer (Logs)', cat: 'Page', run: () => switchPage('logs') },
        { label: 'Go to Model Analytics & Rankings', cat: 'Page', run: () => switchPage('leaderboard') },
        { label: 'Go to Upstream Providers', cat: 'Page', run: () => switchPage('providers') },
        { label: 'Go to Routing Combos & Aliases', cat: 'Page', run: () => switchPage('tiers') },
        { label: 'Go to Live Model Catalog', cat: 'Page', run: () => switchPage('catalog') },
        { label: 'Open Model Playground Studio', cat: 'Studio', run: () => switchPage('playground') },
        { label: 'Settings: General & Theme', cat: 'Settings', run: () => { switchPage('settings'); switchSettingsTab('general'); } },
        { label: 'Settings: Client API Keys', cat: 'Settings', run: () => { switchPage('settings'); switchSettingsTab('keys'); } },
        { label: 'Settings: Routing, Cipher & Harness', cat: 'Settings', run: () => { switchPage('settings'); switchSettingsTab('routing'); } },
        { label: 'Settings: Resilience, Rate Limits & Budgets', cat: 'Settings', run: () => { switchPage('settings'); switchSettingsTab('resilience'); } },
        { label: 'Settings: Alerts & Webhooks', cat: 'Settings', run: () => { switchPage('settings'); switchSettingsTab('webhooks'); } },
        { label: 'Settings: Raw Config YAML & Backups', cat: 'Settings', run: () => { switchPage('settings'); switchSettingsTab('config'); } },
        { label: 'Action: Issue New Client API Key', cat: 'Action', run: () => { switchPage('settings'); switchSettingsTab('keys'); showGenerateKeyModal(); } },
        { label: 'Action: Add New Upstream Provider', cat: 'Action', run: () => { switchPage('providers'); showAddProvider(); } },
        { label: 'Action: Create Routing Combo', cat: 'Action', run: () => { switchPage('tiers'); showAddTierModal(); } },
        { label: 'Action: Sync Live Model Catalog', cat: 'Action', run: () => { switchPage('catalog'); refreshCatalog(); } },
        { label: 'Action: Test All Upstream Providers', cat: 'Action', run: () => { switchPage('providers'); testAllProviders(); } },
        { label: 'Action: Cycle Color Theme', cat: 'Action', run: () => toggleTheme() },
        { label: 'Action: Copy Gateway /v1 Base URL', cat: 'Action', run: () => copyBaseEndpoint() },
    ];
    for (const tname of Object.keys(_tiersCache || {})) {
        cmds.push({
            label: `Test Combo "${tname}" in Playground`,
            cat: 'Combo',
            run: () => openTargetInPlayground(tname),
        });
    }
    for (const p of (_providersCache || [])) {
        cmds.push({
            label: `Filter Request Logs by Provider "${p.name}"`,
            cat: 'Provider',
            run: () => {
                switchPage('logs');
                const sel = document.getElementById('logsProviderFilter');
                if (sel) { sel.value = p.name; resetAndLoadLogs(); }
            },
        });
    }
    return cmds;
}

function renderCommandPalette() {
    const q = (document.getElementById('cmdkInput')?.value || '').trim().toLowerCase();
    const all = _buildCommandCatalog();
    _cmdkItems = q
        ? all.filter(c => c.label.toLowerCase().includes(q) || c.cat.toLowerCase().includes(q))
        : all.slice(0, 14);
    if (_cmdkSelectedIdx >= _cmdkItems.length) _cmdkSelectedIdx = 0;

    const list = document.getElementById('cmdkList');
    if (!list) return;
    if (!_cmdkItems.length) {
        list.innerHTML = '<div class="panel-pad muted">No matching commands</div>';
        return;
    }
    list.innerHTML = _cmdkItems.map((item, i) => `
        <button type="button" class="cmdk-item ${i === _cmdkSelectedIdx ? 'active' : ''}" data-cmdk-idx="${i}">
            <span>${escapeHtml(item.label)}</span>
            <span class="cmdk-item-cat">${escapeHtml(item.cat)}</span>
        </button>
    `).join('');
}

function _executeCmdkIndex(idx) {
    const item = _cmdkItems[idx];
    if (!item) return;
    closeModal('cmdkModal');
    item.run();
}

// --- Auth & Password Setup ---
const TOKEN_KEY = 'fllmingo-dashboard-token';

function getDashboardToken() {
    try { return localStorage.getItem(TOKEN_KEY) || sessionStorage.getItem(TOKEN_KEY) || ''; }
    catch (_) { return ''; }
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
    if (input) { input.value = ''; input.focus(); }
}

function hideLogin() {
    document.getElementById('loginOverlay').style.display = 'none';
    document.getElementById('app').style.display = '';
}

async function handleLogin() {
    const input = document.getElementById('loginToken');
    const err = document.getElementById('loginError');
    const token = input.value.trim();
    if (!token) { err.textContent = 'Token is required'; return; }
    try {
        const res = await fetch('/api/status', { headers: { 'X-Dashboard-Token': token } });
        if (res.status === 401) { err.textContent = 'Access denied: invalid token'; input.select(); return; }
        if (!res.ok) { err.textContent = 'Server error: ' + res.status; return; }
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
    } catch (_) {
        err.textContent = 'Connection failed';
    }
}

async function handleFirstRun() {
    const newPw = document.getElementById('firstRunNew').value.trim();
    const confirmPw = document.getElementById('firstRunConfirm').value.trim();
    const err = document.getElementById('firstRunError');
    if (newPw.length < 6) { err.textContent = 'Password must be at least 6 characters'; return; }
    if (newPw !== confirmPw) { err.textContent = 'Passwords do not match'; return; }
    try {
        const res = await fetch('/api/settings/password', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Dashboard-Token': getDashboardToken() },
            body: JSON.stringify({ current: getDashboardToken(), new: newPw }),
        });
        if (!res.ok) {
            const d = await res.json();
            err.textContent = 'Error: ' + (d.detail || res.status);
            return;
        }
        setDashboardToken(newPw);
        document.getElementById('firstRunOverlay').style.display = 'none';
        hideLogin();
        initApp();
    } catch (_) {
        err.textContent = 'Connection failed';
    }
}

async function changePassword() {
    const current = document.getElementById('settingsCurrent').value.trim();
    const newPw = document.getElementById('settingsNew').value.trim();
    const confirmPw = document.getElementById('settingsConfirm').value.trim();
    const status = document.getElementById('passwordStatus');
    if (newPw.length < 6) { status.innerHTML = '<span class="text-red">Password must be 6+ characters</span>'; return; }
    if (newPw !== confirmPw) { status.innerHTML = '<span class="text-red">Passwords do not match</span>'; return; }
    try {
        const res = await fetch('/api/settings/password', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Dashboard-Token': getDashboardToken() },
            body: JSON.stringify({ current, new: newPw }),
        });
        if (!res.ok) {
            const d = await res.json();
            status.innerHTML = '<span class="text-red">Error: ' + escapeHtml(d.detail || res.status) + '</span>';
            return;
        }
        status.innerHTML = '<span class="text-green">Password updated. Reloading...</span>';
        setTimeout(() => { setDashboardToken(newPw); location.reload(); }, 1400);
    } catch (_) {
        status.innerHTML = '<span class="text-red">Connection failed</span>';
    }
}

// --- API Helper ---
async function api(path, opts = {}) {
    const headers = { 'Content-Type': 'application/json', ...opts.headers };
    const dashToken = getDashboardToken();
    if (dashToken) headers['X-Dashboard-Token'] = dashToken;
    const res = await fetch(path, { headers, ...opts });
    if (res.status === 401) {
        showLogin('Session expired - please sign in again');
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

// --- Theme System ---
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
    if (toggleIcon) toggleIcon.setAttribute('href', theme === 'light' ? '#sprite-sun' : '#sprite-moon');
    if (toggleBtn) {
        const labels = {
            dark: 'Obsidian Gold',
            light: 'Stockholm Light',
            vscode: 'Library Walnut',
            amoled: 'Pure Onyx',
            solarized: 'Prussian Slate',
            nord: 'Nordic Frost',
        };
        toggleBtn.title = `Theme: ${labels[theme]} (click to cycle)`;
    }
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) {
        const canvas = getComputedStyle(document.documentElement).getPropertyValue('--bg').trim();
        if (canvas) meta.setAttribute('content', canvas);
    }
    return theme;
}

function selectTheme(name) { applyTheme(name, true); }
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

// --- Global Event Delegation & Keyboard Shortcuts ---
function initGlobalDelegation() {
    if (_delegationInitialized) return;
    _delegationInitialized = true;

    document.addEventListener('click', (e) => {
        if (e.target && e.target.classList && e.target.classList.contains('modal-overlay')) {
            if (e.target.id === 'confirmModal') _resolveConfirm(false);
            else e.target.style.display = 'none';
            return;
        }

        // Close Playground model combobox popover when clicking outside it
        const pgCombo = document.getElementById('pgModelCombobox');
        const pgDrop = document.getElementById('pgModelDropdown');
        if (pgDrop && pgDrop.style.display !== 'none' && pgCombo && !pgCombo.contains(e.target)) {
            pgDrop.style.display = 'none';
        }

        const pgFilterBtn = e.target.closest('[data-pg-filter]');
        if (pgFilterBtn) {
            e.stopPropagation();
            _pgSourceFilter = pgFilterBtn.dataset.pgFilter || 'all';
            renderPgModelDropdown();
            return;
        }

        const pgOptBtn = e.target.closest('[data-pg-opt]');
        if (pgOptBtn) {
            e.stopPropagation();
            selectPgModelTarget(pgOptBtn.dataset.pgOpt);
            return;
        }

        const cmdkBtn = e.target.closest('[data-cmdk-idx]');
        if (cmdkBtn) {
            _executeCmdkIndex(Number(cmdkBtn.dataset.cmdkIdx));
            return;
        }

        const btn = e.target.closest('[data-action]');
        if (btn) {
            e.stopPropagation();
            const action = btn.dataset.action;
            const name = btn.dataset.name || '';
            const id = btn.dataset.id || '';
            if (action === 'edit-provider') editProvider(name);
            else if (action === 'delete-provider') deleteProvider(name);
            else if (action === 'reset-provider') unquarantineProvider(name);
            else if (action === 'test-provider') testProviderConnection(name, btn);
            else if (action === 'edit-alias') editAlias(name);
            else if (action === 'delete-alias') deleteAlias(name);
            else if (action === 'copy-alias') copyTextToClipboard(name, `Copied alias "${name}"`);
            else if (action === 'try-model') openTargetInPlayground(name);
            else if (action === 'edit-template') editTemplate(name);
            else if (action === 'delete-template') deleteTemplate(name);
            else if (action === 'renew-key') renewKey(Number(id));
            else if (action === 'revoke-key') revokeKey(Number(id));
            return;
        }

        const inspectNode = e.target.closest('[data-inspect-id]');
        if (inspectNode) {
            const reqId = Number(inspectNode.dataset.inspectId);
            if (reqId > 0) openRequestDrawer(reqId);
            return;
        }

        const catRow = e.target.closest('tr.cat-row[data-detail]');
        if (catRow) toggleCatalogDetail(catRow.dataset.detail);
    });

    window.addEventListener('keydown', (e) => {
        // Login enter
        const loginOv = document.getElementById('loginOverlay');
        if (e.key === 'Enter' && loginOv && loginOv.style.display !== 'none') {
            handleLogin();
            return;
        }

        // Ctrl+K / Cmd+K opens Command Palette
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
            if (document.getElementById('app')?.style.display !== 'none') {
                e.preventDefault();
                openCommandPalette();
                return;
            }
        }

        // Playground Ctrl+Enter send
        if ((e.ctrlKey || e.metaKey) && e.key === 'Enter' && document.activeElement?.id === 'pgInput') {
            e.preventDefault();
            sendPlaygroundPrompt();
            return;
        }

        // Command Palette keyboard navigation
        const cmdkOv = document.getElementById('cmdkModal');
        if (cmdkOv && cmdkOv.style.display && cmdkOv.style.display !== 'none') {
            if (e.key === 'ArrowDown') {
                e.preventDefault();
                _cmdkSelectedIdx = (_cmdkSelectedIdx + 1) % Math.max(1, _cmdkItems.length);
                renderCommandPalette();
                return;
            }
            if (e.key === 'ArrowUp') {
                e.preventDefault();
                _cmdkSelectedIdx = (_cmdkSelectedIdx - 1 + Math.max(1, _cmdkItems.length)) % Math.max(1, _cmdkItems.length);
                renderCommandPalette();
                return;
            }
            if (e.key === 'Enter') {
                e.preventDefault();
                _executeCmdkIndex(_cmdkSelectedIdx);
                return;
            }
        }

        if (e.key === 'Escape') {
            const modals = Array.from(document.querySelectorAll('.modal-overlay'))
                .filter(m => m.style.display && m.style.display !== 'none');
            if (modals.length) {
                const top = modals[modals.length - 1];
                if (top.id === 'confirmModal') _resolveConfirm(false);
                else top.style.display = 'none';
                return;
            }
            if (document.getElementById('requestDrawer')?.classList.contains('open')) {
                closeRequestDrawer();
                return;
            }
            closeSidebar();
        }
    });

    window.addEventListener('resize', () => {
        if (window.innerWidth > 768) closeSidebar();
    });
}

// --- Boot & Init ---
function runBootSequence() {
    const screen = document.getElementById('bootScreen');
    const text = document.getElementById('bootText');
    if (!screen || !text) return;
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches || getDashboardToken()) {
        screen.classList.add('hidden');
        return;
    }
    const div = document.createElement('div');
    div.className = 'boot-line show';
    div.textContent = 'fllmingo // loading gateway console';
    text.appendChild(div);
    setTimeout(() => screen.classList.add('hidden'), 200);
}

function initApp() {
    initTheme();
    initRailCollapse();
    initNav();
    initGlobalDelegation();
    const epEl = document.getElementById('endpointBaseText');
    if (epEl) epEl.textContent = `${location.host}/v1`;
    connectWS();
    loadLogoVersion();
    loadOverviewAll();
    if (refreshInterval) clearInterval(refreshInterval);
    refreshInterval = setInterval(() => {
        if (currentPage === 'status') loadOverviewAll(true);
    }, 6000);
}

document.addEventListener('DOMContentLoaded', () => {
    initTheme();
    initGlobalDelegation();
    runBootSequence();
    const existingToken = getDashboardToken();
    if (existingToken) {
        fetch('/api/status', { headers: { 'X-Dashboard-Token': existingToken } })
            .then(res => {
                if (res.ok) { hideLogin(); initApp(); }
                else { clearDashboardToken(); showLogin(); }
            })
            .catch(() => showLogin());
    } else {
        showLogin();
    }
});

// --- Navigation & 6-Tab Settings Switcher ---
function initNav() {
    if (_navInitialized) return;
    _navInitialized = true;
    document.querySelectorAll('.nav-tab, .bn-tab').forEach(btn => {
        if (!btn.dataset.page) return;
        btn.addEventListener('click', () => switchPage(btn.dataset.page));
    });
}

function closeSidebar() {
    document.getElementById('sidebar')?.classList.remove('open');
    document.getElementById('sidebarBackdrop')?.classList.remove('show');
}

function toggleSidebar() {
    const sb = document.getElementById('sidebar');
    const bd = document.getElementById('sidebarBackdrop');
    if (!sb) return;
    const isOpen = sb.classList.toggle('open');
    if (bd) bd.classList.toggle('show', isOpen);
}

function switchPage(page) {
    if (!page) return;
    // Backwards-compat redirects for legacy page names
    if (page === 'config') {
        switchPage('settings');
        switchSettingsTab('config');
        return;
    }
    if (page === 'inspect') {
        switchPage('logs');
        return;
    }

    currentPage = page;
    document.querySelectorAll('.nav-tab, .bn-tab').forEach(t => {
        if (!t.dataset.page) return;
        t.classList.toggle('active', t.dataset.page === page);
    });
    document.querySelectorAll('.page').forEach(p => {
        p.classList.toggle('active', p.id === `page-${page}`);
    });
    closeSidebar();
    window.scrollTo(0, 0);

    switch (page) {
        case 'status': loadOverviewAll(); rehydrateLiveFeed(); break;
        case 'providers': loadProviders(); break;
        case 'tiers': loadTiers(); loadAliases(); break;
        case 'logs': loadLogs(); break;
        case 'catalog': loadCatalog(); break;
        case 'leaderboard': loadLeaderboard(); break;
        case 'playground': populatePlaygroundTargets(); break;
        case 'settings': loadSettingsTabData(currentSettingsTab); break;
    }
}

function switchSettingsTab(tab) {
    currentSettingsTab = tab;
    document.querySelectorAll('.settings-nav-btn').forEach(b => {
        b.classList.toggle('active', b.dataset.stab === tab);
    });
    document.querySelectorAll('.settings-pane').forEach(p => {
        p.classList.toggle('active', p.id === `stab-${tab}`);
    });
    loadSettingsTabData(tab);
}

function loadSettingsTabData(tab) {
    if (tab === 'general') { loadStatus(); }
    else if (tab === 'keys') { loadApiKeys(); }
    else if (tab === 'routing') {
        loadContentFilterBypass();
        loadUserAgentSettings();
        loadPassthroughSettings();
        loadTemplates();
    } else if (tab === 'resilience') {
        loadCircuitBreaker();
        loadHealthProbe();
        loadIntegrations();
        loadBudget();
        loadLatency();
    } else if (tab === 'webhooks') {
        loadIntegrations();
    } else if (tab === 'config') {
        loadConfig();
    }
}

// --- WebSocket Live Traffic Feed ---
function connectWS() {
    if (ws) {
        try { _wsIntentionalClose = true; ws.close(); } catch (_) {}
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
        try { handleWSMessage(JSON.parse(e.data)); } catch (_) {}
    };
    ws.onclose = () => {
        if (_wsIntentionalClose) return;
        const dot = document.getElementById('statusDot');
        const txt = document.getElementById('statusText');
        if (dot) dot.className = 'status-dot error';
        if (txt) txt.textContent = 'RECONNECTING';
        setTimeout(() => { if (!_wsIntentionalClose && getDashboardToken()) connectWS(); }, 3000);
    };
    ws.onerror = () => { try { ws.close(); } catch (_) {} };
}

const _liveBuffer = [];
const _LIVE_BUFFER_MAX = 100;

function handleWSMessage(msg) {
    const { type, data } = msg;
    let cls = '', text = '', rowId = null;

    switch (type) {
        case 'status':
            if (data.phase === 'attempt') text = `-> ${data.model} via ${data.provider} (#${data.attempt})`;
            else if (data.phase === 'failed') { text = `[ERR] ${data.provider} ${data.status}: ${data.error}`; cls = 'fail'; _liveStreak = 0; }
            else if (data.phase === 'retry_strip') { text = `[RETRY] stripped ${(data.stripped || []).join(', ')}`; cls = 'retry'; }
            else if (data.phase === 'skip') { text = `[SKIP] ${data.provider} quarantined`; cls = 'fail'; }
            else return;
            break;
        case 'done':
            _liveStreak += 1;
            rowId = data.id || null;
            text = `[200] ${data.model} via ${data.provider} (${data.latency_ms}ms)`;
            if (data.prompt_tokens || data.completion_tokens) {
                text += ` [${formatTokens(data.prompt_tokens || 0)}/${formatTokens(data.completion_tokens || 0)}${data.tokens_estimated ? '~' : ''}]`;
            }
            if (typeof data.cost === 'number' && data.cost > 0) text += ` $${data.cost.toFixed(4)}`;
            cls = 'success';
            if (currentPage === 'status') loadOverviewAll(true);
            break;
        case 'error':
            _liveStreak = 0;
            rowId = data.id || null;
            text = `[FAIL] ${data.message || data.detail || 'upstream failure'}`;
            cls = 'fail';
            break;
        default:
            return;
    }

    const streakEl = document.getElementById('hudStreak');
    if (streakEl) streakEl.textContent = String(_liveStreak);

    const now = new Date().toLocaleTimeString('en-US', { hour12: false });
    const lineText = `${now} ${text}`;
    _liveBuffer.push({ text: lineText, cls, rowId });
    if (_liveBuffer.length > _LIVE_BUFFER_MAX) _liveBuffer.shift();

    const stream = document.getElementById('liveStream');
    if (!stream) return;
    if (stream.children.length === 1 && stream.firstChild.classList?.contains('muted')) stream.innerHTML = '';
    const line = document.createElement('div');
    line.className = `log-line ${cls}`;
    if (rowId) {
        line.dataset.inspectId = String(rowId);
        line.title = `Click to inspect request #${rowId}`;
    }
    line.textContent = lineText;
    if (stream.children.length >= _LIVE_BUFFER_MAX) stream.removeChild(stream.firstChild);
    stream.appendChild(line);
    stream.scrollTop = stream.scrollHeight;
}

function rehydrateLiveFeed() {
    const stream = document.getElementById('liveStream');
    if (!stream) return;
    stream.innerHTML = '';
    if (!_liveBuffer.length) {
        stream.innerHTML = '<div class="log-line muted">Awaiting routed requests...</div>';
        return;
    }
    for (const { text, cls, rowId } of _liveBuffer) {
        const line = document.createElement('div');
        line.className = `log-line ${cls}`;
        if (rowId) line.dataset.inspectId = String(rowId);
        line.textContent = text;
        stream.appendChild(line);
    }
    stream.scrollTop = stream.scrollHeight;
}

// --- Overview Analytics & Interactive SVG Time-Series Chart ---
function setOverviewPeriod(period) {
    overviewPeriod = period;
    document.querySelectorAll('#overviewPeriodBar .seg-btn').forEach(b => {
        b.classList.toggle('active', b.dataset.period === period);
    });
    loadOverviewAll();
}

function setChartMode(mode) {
    chartMode = mode;
    document.querySelectorAll('#chartModeBar .seg-btn').forEach(b => {
        b.classList.toggle('active', b.dataset.cmode === mode);
    });
    if (_lastTimeseries) renderTimeseriesSVG(_lastTimeseries);
}

async function loadOverviewAll(silent = false) {
    await Promise.all([
        loadStatus(),
        loadTimeseries(),
        loadUsage(),
    ]);
}

async function loadStatus() {
    try {
        const data = await api(`/api/status?period=${encodeURIComponent(overviewPeriod)}`);
        const st = data.stats || {};
        const totalReq = Number(st.total || 0);
        const errors = Number(st.errors || 0);
        const errRate = Number(st.error_rate || 0);
        const okRate = Number(st.success_rate ?? (totalReq > 0 ? (100 - errRate) : 100));
        _routerTodayRequests = totalReq;

        const reqEl = document.getElementById('statRequests');
        if (reqEl) reqEl.textContent = formatNumber(totalReq);

        const okBadge = document.getElementById('kpiSuccessBadge');
        if (okBadge) {
            okBadge.textContent = `${okRate.toFixed(1)}% OK`;
            okBadge.className = `kpi-pill ${errRate > 5 ? 'warn' : ''}`;
        }
        const reqSub = document.getElementById('kpiRequestsSub');
        if (reqSub) reqSub.textContent = `${formatNumber(errors)} fault${errors === 1 ? '' : 's'} · ${formatNumber(st.retried_requests || 0)} retried`;

        const pt = Number(st.prompt_tokens || 0);
        const ct = Number(st.completion_tokens || 0);
        const tokEl = document.getElementById('statTokens');
        if (tokEl) tokEl.textContent = formatTokens(pt + ct);

        const upEl = document.getElementById('usagePrompt');
        const ucEl = document.getElementById('usageCompletion');
        const utEl = document.getElementById('usageTokens');
        if (upEl) upEl.textContent = formatTokens(pt);
        if (ucEl) ucEl.textContent = formatTokens(ct);
        if (utEl) utEl.textContent = formatNumber(pt + ct);

        const estBadge = document.getElementById('kpiEstBadge');
        if (estBadge) {
            const estCnt = Number(st.estimated_requests || 0);
            const cachedTok = Number(st.cached_tokens || 0);
            if (cachedTok > 0) estBadge.textContent = `${formatTokens(cachedTok)} cached`;
            else if (estCnt > 0) estBadge.textContent = `${estCnt} ~est`;
            else estBadge.textContent = 'metered';
        }

        const costVal = Number(st.total_cost || 0);
        const costEl = document.getElementById('statCost');
        if (costEl) costEl.textContent = `$${costVal < 1 && costVal > 0 ? costVal.toFixed(4) : costVal.toFixed(2)}`;

        const latEl = document.getElementById('statLatency');
        if (latEl) latEl.textContent = st.avg_latency_ms ? `${formatNumber(st.avg_latency_ms)}ms` : '-';

        const errEl = document.getElementById('statErrors');
        if (errEl) errEl.textContent = `${errRate}%`;

        // Health Pips & Upstream Gateways Matrix
        const providers = Array.isArray(data.providers) ? data.providers : [];
        const healthyCount = providers.filter(p => p.status === 'healthy').length;
        const degradedCount = providers.length - healthyCount;
        const shieldPct = Math.max(0, Math.min(100, (100 - errRate) - (providers.length ? (degradedCount / providers.length) * 18 : 0)));

        const shieldEl = document.getElementById('shieldScore');
        if (shieldEl) shieldEl.textContent = `${shieldPct.toFixed(1)}% score`;
        const healthyEl = document.getElementById('hudHealthyCount');
        if (healthyEl) healthyEl.textContent = `${healthyCount}/${providers.length} up`;
        const summaryTag = document.getElementById('healthSummaryTag');
        if (summaryTag) summaryTag.textContent = `${healthyCount} of ${providers.length} circuits healthy (${overviewPeriod.toUpperCase()})`;

        const pipsWrap = document.getElementById('heroHearts');
        if (pipsWrap) {
            const filled = Math.max(1, Math.round((shieldPct / 100) * 5));
            const tone = shieldPct < 75 ? 'crit' : (degradedCount > 0 || shieldPct < 95) ? 'warn' : '';
            pipsWrap.innerHTML = Array.from({ length: 5 }, (_, i) => `<span class="pip ${i < filled ? tone : 'empty'}"></span>`).join('');
        }

        const tbody = document.getElementById('healthBody');
        if (tbody) {
            if (!providers.length) {
                tbody.innerHTML = '<tr><td colspan="7" class="muted">No providers configured yet</td></tr>';
            } else {
                tbody.innerHTML = providers.map(p => {
                    const bc = p.status === 'healthy' ? 'badge-online' : p.status === 'quarantined' ? 'badge-offline' : 'badge-degraded';
                    const reqs = Number(p.total_requests || 0);
                    const fails = Number(p.total_failures || 0);
                    const hp = reqs > 0 ? Math.max(0, Math.round(((reqs - fails) / reqs) * 100)) : 100;
                    const hpTone = hp < 60 ? 'crit' : hp < 88 ? 'warn' : '';
                    return `<tr>
                        <td><code>${escapeHtml(p.provider)}</code></td>
                        <td><span class="badge ${bc}">${escapeHtml(p.status)}</span></td>
                        <td class="num">${formatNumber(reqs)}</td>
                        <td class="num ${fails > 0 ? 'text-amber' : ''}">${formatNumber(fails)}</td>
                        <td class="num">${formatTokens(p.total_tokens || 0)}</td>
                        <td class="num">${p.avg_latency_ms ? p.avg_latency_ms + 'ms' : '-'}</td>
                        <td class="num">
                            <span class="mini-hp-wrap">
                                <span class="mini-hp-track"><span class="mini-hp-fill ${hpTone}" style="width:${hp}%"></span></span>
                                <span class="mini-hp-pct">${hp}%</span>
                            </span>
                        </td>
                    </tr>`;
                }).join('');
            }
        }

        // Active Combos Mini-Grid
        _tiersCache = data.tiers_meta || {};
        const combosGrid = document.getElementById('combosOverviewGrid');
        if (combosGrid) {
            const entries = Object.entries(_tiersCache);
            if (!entries.length) {
                combosGrid.innerHTML = '<div class="muted">No routing combos defined yet.</div>';
            } else {
                combosGrid.innerHTML = entries.map(([tname, tmeta]) => {
                    const mods = tmeta.models || [];
                    const chain = mods.length
                        ? mods.map(m => `${m.provider}/${m.model}`).join(' -> ')
                        : 'Empty combo';
                    const strat = (tmeta.strategy || 'fallback').replace('_', ' ');
                    return `<div class="combo-mini-card">
                        <div class="combo-mini-top">
                            <span class="combo-mini-name">${escapeHtml(tname)}</span>
                            <span class="strategy-tag">${escapeHtml(strat)}</span>
                        </div>
                        <div class="combo-mini-chain" title="${escapeHtml(chain)}">${escapeHtml(chain)}</div>
                        <div style="display:flex;justify-content:space-between;align-items:center;margin-top:2px">
                            <span class="muted" style="font-size:11px">${mods.length} model${mods.length === 1 ? '' : 's'}</span>
                            <button type="button" class="term-btn-sm" data-action="try-model" data-name="${escapeHtml(tname)}">Test</button>
                        </div>
                    </div>`;
                }).join('');
            }
        }

        // DB & Dynamic Pricing Diagnostics
        if (data.db) {
            const jEl = document.getElementById('diagJournal');
            const sEl = document.getElementById('diagDbSize');
            const rEl = document.getElementById('diagTotalRows');
            if (jEl) jEl.textContent = String(data.db.journal_mode || 'wal').toUpperCase();
            if (sEl) sEl.textContent = `${data.db.size_mb} MB`;
            if (rEl) rEl.textContent = formatNumber(data.db.total_requests || 0);
        }
        if (data.pricing) {
            const cnt = Number(data.pricing.synced_models || 0);
            const pDiag = document.getElementById('diagPricingSync');
            const cSub = document.getElementById('kpiCostSub');
            if (pDiag) pDiag.textContent = cnt > 0 ? `OpenRouter (${cnt} models)` : 'Reference Fallback';
            if (cSub && cnt > 0) cSub.textContent = `OpenRouter dynamic (${cnt} tariffs + cache)`;
        }

        renderRouterXpWidgets();
    } catch (e) {
        console.error('Status load failed:', e);
    }
}

async function refreshOpenRouterTariffs() {
    try {
        uiToast('Syncing live tariffs from OpenRouter...');
        const st = await api('/api/pricing/refresh', { method: 'POST' });
        uiToast(`Synced ${st.synced_models || 0} OpenRouter model tariffs`);
        loadStatus();
    } catch (e) {
        uiToast(`OpenRouter sync failed: ${e.message}`, 'error');
    }
}

async function loadTimeseries() {
    try {
        const data = await api(`/api/stats/timeseries?period=${encodeURIComponent(overviewPeriod)}`);
        _lastTimeseries = data;
        const sub = document.getElementById('chartGranularitySub');
        if (sub) {
            if (data.granularity === 'hour') sub.textContent = `${data.buckets?.length || 24} hourly buckets (UTC)`;
            else if (data.granularity === 'month') sub.textContent = `${data.buckets?.length || 0} monthly buckets`;
            else sub.textContent = `${data.buckets?.length || 0} daily buckets`;
        }
        renderTimeseriesSVG(data);
    } catch (e) {
        console.error('Timeseries load failed:', e);
    }
}

function renderTimeseriesSVG(data) {
    const stage = document.getElementById('timeseriesStage');
    const tooltip = document.getElementById('chartTooltip');
    if (!stage) return;
    const buckets = data?.buckets || [];
    if (!buckets.length) {
        stage.innerHTML = '<div class="chart-empty muted">No time-series buckets in this window</div>';
        return;
    }

    const W = Math.max(330, Math.round((stage.clientWidth || 920) - 32));
    const H = 178, PAD_L = 46, PAD_R = 10, PAD_T = 10, PAD_B = 26;
    const plotW = W - PAD_L - PAD_R;
    const plotH = H - PAD_T - PAD_B;

    const vals = buckets.map(b => {
        if (chartMode === 'requests') return { a: Number(b.requests || 0) - Number(b.errors || 0), b: Number(b.errors || 0), total: Number(b.requests || 0) };
        if (chartMode === 'cost') return { a: Number(b.cost || 0), b: 0, total: Number(b.cost || 0) };
        return { a: Number(b.prompt_tokens || 0), b: Number(b.completion_tokens || 0), total: Number(b.total_tokens || 0) };
    });
    const maxVal = Math.max(1e-6, ...vals.map(v => v.total));
    const colW = plotW / buckets.length;
    const barW = Math.max(4, Math.min(26, colW * 0.62));

    const fmtAxis = (v) => {
        if (chartMode === 'cost') return `$${v >= 1 ? v.toFixed(1) : v.toFixed(3)}`;
        return formatTokens(Math.round(v));
    };

    const gridLines = [0, 0.5, 1].map(frac => {
        const y = PAD_T + plotH * (1 - frac);
        const label = fmtAxis(maxVal * frac);
        return `<line class="ts-grid-line" x1="${PAD_L}" y1="${y.toFixed(1)}" x2="${W - PAD_R}" y2="${y.toFixed(1)}"></line>
                <text class="ts-axis-label" x="${PAD_L - 6}" y="${(y + 3).toFixed(1)}" text-anchor="end">${escapeHtml(label)}</text>`;
    }).join('');

    const stepLabel = W < 500
        ? Math.max(1, Math.ceil(buckets.length / 4))
        : Math.max(1, Math.ceil(buckets.length / 8));
    const barsSvg = buckets.map((b, i) => {
        const v = vals[i];
        const xCenter = PAD_L + i * colW + colW / 2;
        const bx = xCenter - barW / 2;
        const hA = Math.max(0, (v.a / maxVal) * plotH);
        const hB = Math.max(0, (v.b / maxVal) * plotH);
        const yA = PAD_T + plotH - hA;
        const yB = yA - hB;
        const secCls = chartMode === 'requests' ? 'ts-bar-err' : 'ts-bar-secondary';
        const xLabel = (i % stepLabel === 0)
            ? `<text class="ts-axis-label" x="${xCenter.toFixed(1)}" y="${H - 6}" text-anchor="middle">${escapeHtml(b.label)}</text>`
            : '';
        return `<g>
            ${hA > 0 ? `<rect class="ts-bar-primary" x="${bx.toFixed(1)}" y="${yA.toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(1.5, hA).toFixed(1)}" rx="2"></rect>` : ''}
            ${hB > 0 ? `<rect class="${secCls}" x="${bx.toFixed(1)}" y="${yB.toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(1.5, hB).toFixed(1)}" rx="2"></rect>` : ''}
            <rect class="ts-hit-col" data-bidx="${i}" x="${(PAD_L + i * colW).toFixed(1)}" y="${PAD_T}" width="${colW.toFixed(1)}" height="${plotH}"></rect>
            ${xLabel}
        </g>`;
    }).join('');

    stage.innerHTML = `<svg class="ts-svg" viewBox="0 0 ${W} ${H}">${gridLines}${barsSvg}</svg>`;

    stage.querySelectorAll('.ts-hit-col').forEach(col => {
        col.addEventListener('mouseenter', () => {
            const b = buckets[Number(col.dataset.bidx)];
            if (!b || !tooltip) return;
            const prettyTs = /^\d{4}-\d{2}-\d{2} \d{2}$/.test(String(b.key || ''))
                ? `${b.key}:00 UTC`
                : String(b.key || '');
            const errs = Number(b.errors || 0);
            tooltip.style.display = 'block';
            tooltip.innerHTML = `<div><b>${escapeHtml(prettyTs)}</b></div>
                <div>Requests: ${formatNumber(b.requests)} (${errs} fault${errs === 1 ? '' : 's'})</div>
                <div>Tokens: ${formatTokens(b.prompt_tokens)} in / ${formatTokens(b.completion_tokens)} out</div>
                <div>Spend: $${Number(b.cost || 0).toFixed(4)} · Avg ${b.avg_latency_ms}ms</div>`;
        });
    });
    stage.addEventListener('mouseleave', () => {
        if (tooltip) tooltip.style.display = 'none';
    });
}

async function loadUsage() {
    try {
        const data = await api('/api/stats/tokens');
        const allTime = data.periods?.all || { total: 0 };
        _routerLifetimeTokens = Number(allTime.total || 0);
        renderRouterXpWidgets();
    } catch (_) {}
}

// --- Request Explorer 2.0 & Slide-Over Trace Drawer ---
function debouncedLoadLogs() {
    if (_logsDebounceTimer) clearTimeout(_logsDebounceTimer);
    _logsDebounceTimer = setTimeout(() => {
        _logsPage = 1;
        loadLogs();
    }, 220);
}

function setLogsStatusFilter(val) {
    if (val === 'retried') {
        _logsStatusClass = '';
        _logsRetriedOnly = true;
    } else {
        _logsStatusClass = val;
        _logsRetriedOnly = false;
    }
    document.querySelectorAll('#logsStatusBar .seg-btn').forEach(b => {
        b.classList.toggle('active', b.dataset.sclass === val);
    });
    _logsPage = 1;
    loadLogs();
}

function resetAndLoadLogs() {
    _logsPage = 1;
    loadLogs();
}

function logsPrevPage() { if (_logsPage > 1) { _logsPage--; loadLogs(); } }
function logsNextPage() { _logsPage++; loadLogs(); }

async function loadLogs() {
    try {
        // Populate provider filter dropdown if empty
        const provSel = document.getElementById('logsProviderFilter');
        if (provSel && provSel.options.length <= 1) {
            try {
                const provs = await api('/api/providers');
                _providersCache = provs;
                const prev = provSel.value;
                provSel.innerHTML = '<option value="">All Providers</option>' +
                    provs.map(p => `<option value="${escapeHtml(p.name)}"${p.name === prev ? ' selected' : ''}>${escapeHtml(p.name)}</option>`).join('');
            } catch (_) {}
        }

        const limit = parseInt(document.getElementById('logsPageSize')?.value || '50', 10);
        const offset = (_logsPage - 1) * limit;
        const provider = provSel?.value || '';
        const period = document.getElementById('logsPeriodFilter')?.value || '7d';
        const search = document.getElementById('logsSearch')?.value.trim() || '';

        const qs = new URLSearchParams({
            paged: '1',
            limit: String(limit),
            offset: String(offset),
            period,
        });
        if (provider) qs.set('provider', provider);
        if (_logsStatusClass) qs.set('status_class', _logsStatusClass);
        if (_logsRetriedOnly) qs.set('retried', '1');
        if (search) qs.set('search', search);

        const res = await api(`/api/requests?${qs.toString()}`);
        const rows = res.items || [];
        _logsCurrentRows = rows;
        const sum = res.summary || {};
        const total = Number(res.total || 0);
        const totalPages = Math.max(1, Math.ceil(total / limit));
        if (_logsPage > totalPages) _logsPage = totalPages;

        const stEl = document.getElementById('logsSumTotal');
        const tkEl = document.getElementById('logsSumTokens');
        const csEl = document.getElementById('logsSumCost');
        const ltEl = document.getElementById('logsSumLatency');
        if (stEl) stEl.textContent = `${formatNumber(total)} (${sum.errors || 0} faults)`;
        if (tkEl) tkEl.textContent = `${formatTokens(sum.total_tokens || 0)} (${formatTokens(sum.prompt_tokens || 0)} in / ${formatTokens(sum.completion_tokens || 0)} out)`;
        if (csEl) csEl.textContent = `$${Number(sum.total_cost || 0).toFixed(4)}`;
        if (ltEl) ltEl.textContent = sum.avg_latency_ms ? `${sum.avg_latency_ms}ms` : '-';

        const pgInfo = document.getElementById('logsPageInfo');
        const prevBtn = document.getElementById('logsPrevBtn');
        const nextBtn = document.getElementById('logsNextBtn');
        if (pgInfo) pgInfo.textContent = `Page ${_logsPage} of ${totalPages} (${formatNumber(total)} total)`;
        if (prevBtn) prevBtn.disabled = _logsPage <= 1;
        if (nextBtn) nextBtn.disabled = _logsPage >= totalPages;

        const tbody = document.getElementById('logsBody');
        if (!rows.length) {
            tbody.innerHTML = '<tr><td colspan="8" class="muted">No requests match the active filters</td></tr>';
            return;
        }

        tbody.innerHTML = rows.map(r => {
            const ts = r.timestamp ? r.timestamp.replace('T', ' ').slice(5, 19) : '-';
            const codeNum = Number(r.status_code || 0);
            const sc = codeNum >= 200 && codeNum < 300 ? 'badge-200' : codeNum < 500 ? 'badge-400' : 'badge-500';
            const resolvedMod = r.resolved_model || r.incoming_model || '-';
            const provName = r.resolved_provider || 'unrouted';
            const pt = Number(r.prompt_tokens || 0);
            const ct = Number(r.completion_tokens || 0);

            const flags = [];
            if (r.tokens_estimated) flags.push('<span class="flag-chip est" title="Estimated via subword BPE tokenizer">~est</span>');
            if (r.cached_tokens > 0) flags.push(`<span class="flag-chip cache" title="Prompt cache hit">${formatTokens(r.cached_tokens)} cache</span>`);
            if (r.retried) flags.push('<span class="flag-chip">retry</span>');
            if (r.stripped_params && r.stripped_params.includes('obfuscate')) flags.push('<span class="flag-chip">cipher</span>');
            if (r.stripped_params && r.stripped_params.includes('tool_shim')) flags.push('<span class="flag-chip">shim</span>');

            const latStr = r.latency_ms != null
                ? (r.ttft_ms && r.ttft_ms < r.latency_ms ? `${r.ttft_ms}ms / ${r.latency_ms}ms` : `${r.latency_ms}ms`)
                : '-';

            return `<tr class="clickable ${r.id === _drawerActiveId ? 'selected-row' : ''}" data-inspect-id="${Number(r.id)}">
                <td class="muted"><code>#${Number(r.id)}</code></td>
                <td><code>${escapeHtml(ts)}</code></td>
                <td>
                    <div class="route-cell">
                        <span class="route-primary">${escapeHtml(provName)}/${escapeHtml(resolvedMod)}</span>
                        <span class="route-secondary">in: ${escapeHtml(r.incoming_model || '-')} · ${escapeHtml(r.tier || '-')}</span>
                    </div>
                </td>
                <td><span class="badge ${sc}">${escapeHtml(r.status_code || '-')}</span></td>
                <td class="num">${formatTokens(pt)} / ${formatTokens(ct)}</td>
                <td class="num">${r.cost ? '$' + Number(r.cost).toFixed(4) : '-'}</td>
                <td class="num">${escapeHtml(latStr)}</td>
                <td>${flags.join('') || '<span class="muted">-</span>'}</td>
            </tr>`;
        }).join('');
    } catch (e) {
        console.error('Logs load failed:', e);
    }
}

async function openRequestDrawer(reqId) {
    _drawerActiveId = Number(reqId);
    document.querySelectorAll('#logsBody tr').forEach(tr => {
        tr.classList.toggle('selected-row', Number(tr.dataset.inspectId) === _drawerActiveId);
    });

    const drawer = document.getElementById('requestDrawer');
    const backdrop = document.getElementById('requestDrawerBackdrop');
    if (drawer) drawer.classList.add('open');
    if (backdrop) backdrop.classList.add('open');

    try {
        const d = await api(`/api/requests/${encodeURIComponent(reqId)}`);
        _drawerCurrentRecord = d;
        _renderDrawerContents(d);
    } catch (e) {
        uiToast(`Could not load request #${reqId}: ${e.message}`, 'error');
    }
}

function closeRequestDrawer() {
    _drawerActiveId = null;
    document.getElementById('requestDrawer')?.classList.remove('open');
    document.getElementById('requestDrawerBackdrop')?.classList.remove('open');
    document.querySelectorAll('#logsBody tr.selected-row').forEach(tr => tr.classList.remove('selected-row'));
}

function stepRequestDrawer(delta) {
    if (!_logsCurrentRows.length || _drawerActiveId == null) return;
    const idx = _logsCurrentRows.findIndex(r => Number(r.id) === _drawerActiveId);
    if (idx === -1) return;
    const nextRow = _logsCurrentRows[idx + delta];
    if (nextRow) openRequestDrawer(nextRow.id);
}

function switchDrawerTab(tab) {
    document.querySelectorAll('.drawer-tab').forEach(b => b.classList.toggle('active', b.dataset.dtab === tab));
    document.querySelectorAll('.drawer-pane').forEach(p => p.classList.toggle('active', p.id === `dtab-${tab}`));
}

function _renderDrawerContents(d) {
    document.getElementById('drawerReqId').textContent = `#${d.id}`;
    const codeNum = Number(d.status_code || 0);
    const badge = document.getElementById('drawerStatusBadge');
    badge.textContent = String(d.status_code || '-');
    badge.className = `badge ${codeNum >= 200 && codeNum < 300 ? 'badge-200' : codeNum < 500 ? 'badge-400' : 'badge-500'}`;
    document.getElementById('drawerTimestamp').textContent = d.timestamp || '';

    const pt = Number(d.prompt_tokens || 0);
    const ct = Number(d.completion_tokens || 0);
    const genWindowS = Math.max(0.05, ((Number(d.latency_ms || 0) - Number(d.ttft_ms || 0)) / 1000));
    const tokPerSec = (ct > 0 && d.latency_ms > (d.ttft_ms || 0)) ? `${(ct / genWindowS).toFixed(1)} tok/s` : '-';

    document.getElementById('drawerSummaryStrip').innerHTML = `
        <div class="drawer-metric"><span>Prompt / Out</span><b>${formatNumber(pt)} / ${formatNumber(ct)}${d.tokens_estimated ? ' ~' : ''}</b></div>
        <div class="drawer-metric"><span>TTFT / Total</span><b>${d.ttft_ms != null ? d.ttft_ms + 'ms' : '-'} / ${d.latency_ms || 0}ms</b></div>
        <div class="drawer-metric"><span>Throughput</span><b>${tokPerSec}</b></div>
        <div class="drawer-metric"><span>Equiv Cost</span><b>$${Number(d.cost || 0).toFixed(6)}</b></div>
    `;

    // 1. Conversation Pane
    const convEl = document.getElementById('dtab-conversation');
    let parsedSnap = null;
    if (d.request_body) {
        try { parsedSnap = JSON.parse(d.request_body); } catch (_) {}
    }

    const cards = [];
    if (d.error) {
        cards.push(`<div class="turn-card" style="border-color:var(--red)"><div class="turn-role" style="color:var(--red)">Upstream Fault</div><div class="turn-body">${escapeHtml(d.error)}</div></div>`);
    }
    if (parsedSnap && Array.isArray(parsedSnap.messages)) {
        for (const m of parsedSnap.messages) {
            const role = m.role || 'user';
            let body = m.content || '';
            if (Array.isArray(m.tool_calls) && m.tool_calls.length) {
                const tstr = m.tool_calls.map(tc => `-> ${tc.name}(${tc.arguments || ''})`).join('\n');
                body = body ? `${body}\n\n${tstr}` : tstr;
            }
            cards.push(`<div class="turn-card">
                <div class="turn-role">${escapeHtml(role)}</div>
                <div class="turn-body">${escapeHtml(body || '(empty)')}</div>
            </div>`);
        }
    } else if (d.request_body) {
        cards.push(`<div class="turn-card"><div class="turn-role">Raw Request Excerpt (Legacy Truncated Row)</div><div class="turn-body">${escapeHtml(d.request_body)}</div></div>`);
    }

    if (d.response_excerpt) {
        cards.push(`<div class="turn-card assistant-out">
            <div class="turn-role">Assistant Response (${escapeHtml(d.resolved_provider || '?')}/${escapeHtml(d.resolved_model || '?')})</div>
            <div class="turn-body">${escapeHtml(d.response_excerpt)}</div>
        </div>`);
    } else {
        cards.push('<div class="muted" style="font-size:12px;padding:6px 2px">No response excerpt captured on this historical record.</div>');
    }
    convEl.innerHTML = cards.join('');

    const rates = d.pricing_rates || {};
    const rateSummary = (rates.input_per_1m != null && rates.output_per_1m != null)
        ? `$${rates.input_per_1m} / $${rates.output_per_1m} per 1M${rates.cache_read_per_1m != null ? ' · cache $' + rates.cache_read_per_1m + '/1M' : ''}`
        : '';
    const tariffLine = d.pricing_source
        ? `${d.pricing_source}${rateSummary ? ' (' + rateSummary + ')' : ''}`
        : '-';

    // 2. Telemetry & Trace Pane
    let traceHtml = `<dl class="trace-kv-grid">
        <dt>Request UUID</dt><dd>${escapeHtml(d.request_id || '-')}</dd>
        <dt>Incoming Model</dt><dd>${escapeHtml(d.incoming_model || '-')}</dd>
        <dt>Resolved Route</dt><dd>${escapeHtml(d.resolved_provider || '-')} / ${escapeHtml(d.resolved_model || '-')}</dd>
        <dt>Combo / Tier</dt><dd>${escapeHtml(d.tier || '-')}</dd>
        <dt>API Key Prefix</dt><dd>${escapeHtml(d.api_key_prefix || 'master / open')}</dd>
        <dt>Token Accounting</dt><dd>${formatNumber(pt)} prompt + ${formatNumber(ct)} completion (${d.tokens_estimated ? 'BPE estimated' : 'upstream exact'})</dd>
        <dt>Cached / Reasoning</dt><dd>${formatNumber(d.cached_tokens || 0)} cached · ${formatNumber(d.reasoning_tokens || 0)} reasoning</dd>
        <dt>Pricing Tariff</dt><dd>${escapeHtml(tariffLine)}</dd>
        <dt>Middleware Transforms</dt><dd>${escapeHtml(d.stripped_params || 'none')}</dd>
    </dl>`;

    if (d.attempt_trace) {
        try {
            const hops = JSON.parse(d.attempt_trace);
            if (Array.isArray(hops) && hops.length) {
                traceHtml += `<div style="margin-top:16px"><div class="turn-role">Failover Attempt Waterfall</div>` +
                    hops.map((h, idx) => `<div class="turn-card"><div class="turn-body">#${idx + 1} ${escapeHtml(h.provider)}/${escapeHtml(h.model)} -> ${h.skipped ? 'SKIPPED (quarantined)' : 'HTTP ' + escapeHtml(h.status) + ': ' + escapeHtml(h.error || '')}</div></div>`).join('') +
                    `</div>`;
            }
        } catch (_) {}
    }
    document.getElementById('dtab-trace').innerHTML = traceHtml;

    // 3. Raw JSON Pane
    document.getElementById('inspectContent').textContent = JSON.stringify({
        id: d.id,
        timestamp: d.timestamp,
        request_id: d.request_id,
        incoming_model: d.incoming_model,
        resolved_provider: d.resolved_provider,
        resolved_model: d.resolved_model,
        tier: d.tier,
        status_code: d.status_code,
        ttft_ms: d.ttft_ms,
        latency_ms: d.latency_ms,
        prompt_tokens: pt,
        completion_tokens: ct,
        cached_tokens: d.cached_tokens,
        reasoning_tokens: d.reasoning_tokens,
        tokens_estimated: Boolean(d.tokens_estimated),
        cost: d.cost,
        request_snapshot: parsedSnap || d.request_body,
        response_excerpt: d.response_excerpt,
    }, null, 2);
}

function copyDrawerCurl() {
    if (!_drawerCurrentRecord) return;
    const d = _drawerCurrentRecord;
    let msgs = [{ role: 'user', content: 'Hello' }];
    try {
        const snap = JSON.parse(d.request_body || '{}');
        if (Array.isArray(snap.messages) && snap.messages.length) {
            msgs = snap.messages.filter(m => m.role !== 'meta').map(m => ({ role: m.role, content: m.content || '' }));
        }
    } catch (_) {}
    const payload = JSON.stringify({ model: d.incoming_model || d.resolved_model, messages: msgs, stream: true });
    const curl = `curl ${location.origin}/v1/chat/completions \\\n  -H "Authorization: Bearer $FLLMINGO_API_KEY" \\\n  -H "Content-Type: application/json" \\\n  -d '${payload.replace(/'/g, "'\\''")}'`;
    copyTextToClipboard(curl, 'Copied cURL command');
}

function replayDrawerInPlayground() {
    if (!_drawerCurrentRecord) return;
    const d = _drawerCurrentRecord;
    const target = d.incoming_model || (d.resolved_provider && d.resolved_model ? `${d.resolved_provider}/${d.resolved_model}` : '');
    let lastUser = '';
    try {
        const snap = JSON.parse(d.request_body || '{}');
        const uMsgs = (snap.messages || []).filter(m => m.role === 'user' && m.content);
        if (uMsgs.length) lastUser = uMsgs[uMsgs.length - 1].content;
    } catch (_) {}
    closeRequestDrawer();
    openTargetInPlayground(target, lastUser);
}

// --- Providers Management & Live Connectivity Test ---
let _editingProvider = null;

async function loadProviders() {
    try {
        const providers = await api('/api/providers');
        _providersCache = providers;
        _renderProviderCards(providers);
    } catch (e) {
        console.error('Providers load failed:', e);
    }
}

function filterProviderCards() {
    const q = (document.getElementById('providerSearchInput')?.value || '').trim().toLowerCase();
    const filtered = q
        ? _providersCache.filter(p => p.name.toLowerCase().includes(q) || (p.endpoint || '').toLowerCase().includes(q))
        : _providersCache;
    _renderProviderCards(filtered);
}

function _renderProviderCards(providers) {
    const container = document.getElementById('providersList');
    if (!container) return;
    if (!providers.length) {
        container.innerHTML = '<div class="panel panel-pad muted">No matching providers. Click + Add Provider to connect an upstream gateway.</div>';
        return;
    }
    container.innerHTML = providers.map(p => {
        const statusBadge = p.status === 'healthy' ? 'badge-online' : p.status === 'quarantined' ? 'badge-offline' : 'badge-degraded';
        const statusLabel = (p.status || 'healthy').toUpperCase();
        const resetBtn = (p.status === 'quarantined' || p.status === 'degraded' || p.total_failures > 0)
            ? `<button class="term-btn-sm btn-success" type="button" data-action="reset-provider" data-name="${escapeHtml(p.name)}">Reset</button>`
            : '';
        const total = Number(p.total_requests || 0);
        const fails = Number(p.total_failures || 0);
        const hp = total > 0 ? Math.max(0, Math.round(((total - fails) / total) * 100)) : 100;
        const hpClass = hp < 50 ? 'crit' : hp < 85 ? 'warn' : '';
        const initials = p.name.replace(/[^A-Za-z0-9]/g, '').slice(0, 2).toUpperCase() || 'UP';

        return `<div class="provider-card" data-prov-card="${escapeHtml(p.name)}">
            <div class="provider-card-header">
                <div class="provider-ident">
                    <span class="provider-avatar">${escapeHtml(initials)}</span>
                    <span class="provider-card-name" title="${escapeHtml(p.name)}">${escapeHtml(p.name)}</span>
                </div>
                <span class="badge ${statusBadge}">${statusLabel}</span>
            </div>
            <div class="provider-endpoint-box" title="${escapeHtml(p.endpoint)}">${escapeHtml(p.endpoint)}</div>
            <div class="provider-card-details">
                <div class="prov-stat"><span class="provider-detail-label">Protocol</span><span class="provider-detail-value">${escapeHtml(p.type)}</span></div>
                <div class="prov-stat"><span class="provider-detail-label">Credential</span><span class="provider-detail-value">${escapeHtml(p.key_masked || 'none')}</span></div>
                <div class="prov-stat"><span class="provider-detail-label">Models</span><span class="provider-detail-value">${formatNumber(p.model_count || 0)}</span></div>
                <div class="prov-stat"><span class="provider-detail-label">Requests</span><span class="provider-detail-value">${formatNumber(total)}</span></div>
                <div class="prov-stat"><span class="provider-detail-label">Tokens</span><span class="provider-detail-value">${formatTokens(p.total_tokens || 0)}</span></div>
                <div class="prov-stat"><span class="provider-detail-label">Avg Latency</span><span class="provider-detail-value">${p.avg_latency_ms ? p.avg_latency_ms + 'ms' : '-'}</span></div>
            </div>
            <div class="provider-hp">
                <div class="provider-hp-top">
                    <span class="provider-hp-label">RELIABILITY ${hp}%</span>
                    <span class="provider-hp-meta">${fails} fault${fails === 1 ? '' : 's'} · ${p.timeout}s/${p.max_retries}r</span>
                </div>
                <div class="provider-hp-bar"><div class="provider-hp-fill ${hpClass}" style="width:${hp}%"></div></div>
            </div>
            <div class="provider-test-result muted" id="provTest-${escapeHtml(p.name)}"></div>
            <div class="provider-card-actions">
                <button class="term-btn-sm" type="button" data-action="test-provider" data-name="${escapeHtml(p.name)}">Test Ping</button>
                <div class="provider-card-actions-right">
                    ${resetBtn}
                    <button class="term-btn-sm" type="button" data-action="edit-provider" data-name="${escapeHtml(p.name)}">Edit</button>
                    <button class="term-btn-sm btn-danger" type="button" data-action="delete-provider" data-name="${escapeHtml(p.name)}">Delete</button>
                </div>
            </div>
        </div>`;
    }).join('');
}

async function testProviderConnection(name, btn) {
    const out = document.getElementById(`provTest-${name}`);
    if (btn) btn.disabled = true;
    if (out) out.innerHTML = '<span class="muted">Pinging /models...</span>';
    try {
        const res = await api(`/api/providers/${encodeURIComponent(name)}/test`, { method: 'POST' });
        if (res.status === 'ok') {
            if (out) out.innerHTML = `<span class="text-green">200 OK · ${res.latency_ms}ms · ${res.models_found} models</span>`;
        } else {
            if (out) out.innerHTML = `<span class="text-red">HTTP ${res.http_status || 'ERR'} (${res.latency_ms}ms): ${escapeHtml((res.detail || '').slice(0, 60))}</span>`;
        }
    } catch (e) {
        if (out) out.innerHTML = `<span class="text-red">Failed: ${escapeHtml(e.message)}</span>`;
    } finally {
        if (btn) btn.disabled = false;
    }
}

async function testAllProviders() {
    const cards = Array.from(document.querySelectorAll('[data-action="test-provider"]'));
    uiToast(`Testing ${cards.length} upstreams...`);
    await Promise.all(cards.map(btn => testProviderConnection(btn.dataset.name, btn)));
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
        const providers = _providersCache.length ? _providersCache : await api('/api/providers');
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
    if (!name || !endpoint) { uiToast('Provider slug and endpoint URL are required', 'warn'); return; }

    const body = { name, endpoint, type, timeout, max_retries: Number.isFinite(retries) ? retries : 2 };
    if (key) body.key = key;
    try {
        if (_editingProvider) {
            await api(`/api/providers/${encodeURIComponent(_editingProvider)}`, { method: 'PUT', body: JSON.stringify(body) });
        } else {
            await api(`/api/providers/${encodeURIComponent(name)}`, { method: 'POST', body: JSON.stringify(body) });
        }
        closeProviderModal();
        uiToast(`Saved provider "${name}"`);
        loadProviders();
    } catch (e) {
        uiToast(`Error: ${e.message}`, 'error');
    }
}

async function deleteProvider(name) {
    const ok = await uiConfirm(`Delete provider "${name}"? It will also be removed from any routing combos.`, 'Delete Provider', true);
    if (!ok) return;
    try {
        await api(`/api/providers/${encodeURIComponent(name)}`, { method: 'DELETE' });
        uiToast(`Deleted provider "${name}"`);
        loadProviders();
    } catch (e) {
        uiToast(`Error: ${e.message}`, 'error');
    }
}

async function unquarantineProvider(name) {
    try {
        const res = await api('/api/quarantine/reset', { method: 'POST', body: JSON.stringify({ provider: name }) });
        uiToast(res.message || `Reset circuit for ${name}`);
        loadProviders();
        loadStatus();
    } catch (e) {
        uiToast(`Failed to reset: ${e.message}`, 'error');
    }
}

// --- OmniRoute Combos (Tiers) + Strategy Selector + Drag-and-Drop ---
const COMBO_STRATEGIES = [
    ['fallback', 'Fallback Priority'],
    ['round_robin', 'Round-Robin'],
    ['least_latency', 'Least Latency'],
    ['cost_optimized', 'Cost Optimized'],
    ['random', 'Random'],
];

async function loadTiers() {
    try {
        const [tiers, cfg] = await Promise.all([api('/api/tiers'), api('/api/config')]);
        _tiersCache = tiers;
        const aliases = cfg.routing?.aliases || {};
        const container = document.getElementById('tiersContainer');
        container.innerHTML = '';

        const tierAliases = {};
        for (const [a, t] of Object.entries(aliases)) {
            if (typeof t === 'string') (tierAliases[t] ??= []).push(a);
            else if (t && t.tier) (tierAliases[t.tier] ??= []).push(a);
        }

        for (const [name, tier] of Object.entries(tiers)) {
            const curStrat = (tier.strategy || 'fallback').toLowerCase().replace('-', '_');
            const stratOpts = COMBO_STRATEGIES.map(([val, label]) =>
                `<option value="${val}"${val === curStrat ? ' selected' : ''}>${label}</option>`
            ).join('');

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

            const aliasStr = tierAliases[name] ? ` <span class="muted" style="font-size:11.5px">(${escapeHtml(tierAliases[name].join(', '))})</span>` : '';
            const card = document.createElement('div');
            card.className = 'tier-card';
            card.dataset.tierName = name;
            card.innerHTML = `
                <div class="tier-header">
                    <div>
                        <span class="tier-name-editable" data-tier="${escapeHtml(name)}" title="Click to rename">${escapeHtml(name)}</span>${aliasStr}
                    </div>
                    <div class="tier-header-actions">
                        <select class="term-select tier-strategy-select" data-strat-tier="${escapeHtml(name)}" aria-label="Routing strategy">
                            ${stratOpts}
                        </select>
                        <button class="term-btn-sm" type="button" data-action="try-model" data-name="${escapeHtml(name)}">Try</button>
                        <button class="term-btn-sm btn-gold-outline" type="button" data-add="${escapeHtml(name)}">+ Model</button>
                        <button class="term-btn-sm btn-danger" type="button" data-delete="${escapeHtml(name)}">Delete</button>
                    </div>
                </div>
                ${models || '<div class="tier-model muted">No models chained yet - click + Model</div>'}`;
            container.appendChild(card);
        }

        initTierDelegation();
    } catch (e) {
        console.error('Combos load failed:', e);
    }
}

function initTierDelegation() {
    const c = document.getElementById('tiersContainer');
    if (!c) return;
    if (c._clickHandler) c.removeEventListener('click', c._clickHandler);
    if (c._changeHandler) c.removeEventListener('change', c._changeHandler);
    if (c._pointerHandler) c.removeEventListener('pointerdown', c._pointerHandler);

    const clickHandler = async (e) => {
        const addBtn = e.target.closest('button[data-add]');
        if (addBtn) { _addModelTargetTier = addBtn.dataset.add; showAddModelModal(_addModelTargetTier); return; }
        const deleteBtn = e.target.closest('button[data-delete]');
        if (deleteBtn) { await deleteTier(deleteBtn.dataset.delete); return; }
        const removeBtn = e.target.closest('button.remove-btn');
        if (removeBtn) { await removeModelFromTier(removeBtn.dataset.tier, parseInt(removeBtn.dataset.index, 10)); return; }
        const nameSpan = e.target.closest('.tier-name-editable');
        if (nameSpan) startTierRename(nameSpan);
    };
    const changeHandler = async (e) => {
        const sel = e.target.closest('select[data-strat-tier]');
        if (!sel) return;
        const tname = sel.dataset.stratTier;
        try {
            await api(`/api/tiers/${encodeURIComponent(tname)}`, {
                method: 'PUT',
                body: JSON.stringify({ strategy: sel.value }),
            });
            uiToast(`Updated "${tname}" strategy to ${sel.value}`);
        } catch (err) {
            uiToast(`Strategy update failed: ${err.message}`, 'error');
        }
    };
    c._clickHandler = clickHandler;
    c._changeHandler = changeHandler;
    c._pointerHandler = startTierDrag;
    c.addEventListener('click', clickHandler);
    c.addEventListener('change', changeHandler);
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
    const clone = row.cloneNode(true);
    clone.classList.add('drag-clone');
    clone.style.width = rect.width + 'px';
    clone.style.left = rect.left + 'px';
    clone.style.top = rect.top + 'px';
    document.body.appendChild(clone);
    row.classList.add('dragging');
    _tierDrag = { sourceRow: row, sourceTier: tier, sourceIndex: index, clone, offsetY: e.clientY - rect.top, targetTier: tier, targetIndex: index, handle };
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
    document.querySelectorAll('.drop-above, .drop-below').forEach(n => n.classList.remove('drop-above', 'drop-below'));
    _tierDrag.targetTier = overCard.dataset.tierName;
    const rows = Array.from(overCard.querySelectorAll('.tier-model[data-index]')).filter(r => r !== _tierDrag.sourceRow);
    if (!rows.length) { _tierDrag.targetIndex = 0; return; }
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

async function onTierDragEnd() {
    if (!_tierDrag) return;
    const drag = _tierDrag;
    _tierDrag = null;
    drag.sourceRow.classList.remove('dragging');
    drag.clone.remove();
    document.querySelectorAll('.drop-above, .drop-below').forEach(n => n.classList.remove('drop-above', 'drop-below'));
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
    const ok = await uiConfirm(`Delete routing combo "${name}"?`, 'Delete Combo', true);
    if (!ok) return;
    try {
        await api(`/api/tiers/${encodeURIComponent(name)}`, { method: 'DELETE' });
        uiToast(`Deleted combo "${name}"`);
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
            await api(`/api/tiers/${encodeURIComponent(oldName)}`, { method: 'PUT', body: JSON.stringify({ name: newName }) });
            uiToast(`Renamed combo to "${newName}"`);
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
        await api(`/api/tiers/${encodeURIComponent(tierName)}`, { method: 'PUT', body: JSON.stringify({ models: tier.models }) });
        loadTiers();
    } catch (e) {
        uiToast(`Failed: ${e.message}`, 'error');
    }
}

function showAddTierModal() {
    document.getElementById('newTierName').value = '';
    const st = document.getElementById('newTierStrategy');
    if (st) st.value = 'fallback';
    openModal('addTierModal');
}

async function createTier() {
    const name = document.getElementById('newTierName').value.trim().toLowerCase();
    const strategy = document.getElementById('newTierStrategy')?.value || 'fallback';
    if (!name) { uiToast('Enter a combo name', 'warn'); return; }
    try {
        await api(`/api/tiers/${encodeURIComponent(name)}`, {
            method: 'POST',
            body: JSON.stringify({ models: [], strategy }),
        });
        closeModal('addTierModal');
        uiToast(`Created combo "${name}"`);
        loadTiers();
    } catch (e) {
        uiToast(`Failed: ${e.message}`, 'error');
    }
}

async function showAddModelModal(tierName) {
    _addModelTargetTier = tierName;
    document.getElementById('addModelTierName').textContent = tierName;
    const customInput = document.getElementById('addModelCustom');
    if (customInput) customInput.value = '';
    const filterInput = document.getElementById('addModelFilter');
    if (filterInput) filterInput.value = '';
    if (!catalogData.length) {
        try { catalogData = await api('/api/catalog'); } catch (_) {}
    }
    const provSelect = document.getElementById('addModelProvider');
    const providers = await api('/api/providers').then(ps => ps.map(p => p.name));
    provSelect.innerHTML = '<option value="">Select provider</option>' +
        providers.map(p => `<option value="${escapeHtml(p)}">${escapeHtml(p)}</option>`).join('');
    const modelSelect = document.getElementById('addModelSelect');
    modelSelect.innerHTML = '<option value="">Select provider first</option>';
    modelSelect.onchange = () => { if (modelSelect.value && customInput) customInput.value = ''; };
    openModal('addModelModal');
}

function filterModelsByProvider() {
    const prov = document.getElementById('addModelProvider').value;
    const q = (document.getElementById('addModelFilter')?.value || '').trim().toLowerCase();
    const select = document.getElementById('addModelSelect');
    if (!prov) { select.innerHTML = '<option value="">Select provider first</option>'; return; }
    const models = catalogData.filter(m => m.provider === prov && (!q || String(m.id).toLowerCase().includes(q)));
    if (!models.length) {
        select.innerHTML = '<option value="">No models match filter</option>';
        return;
    }
    select.innerHTML = models.map(m => `<option value="${escapeHtml(m.id)}">${escapeHtml(m.id)}${m.in_tier ? ' *' : ''}</option>`).join('');
}

async function addModelToTier() {
    const provider = document.getElementById('addModelProvider').value;
    const customVal = document.getElementById('addModelCustom')?.value.trim();
    const model = customVal || document.getElementById('addModelSelect').value;
    if (!provider || !model) { uiToast('Select both a provider and model', 'warn'); return; }
    try {
        const tiers = await api('/api/tiers');
        const tier = tiers[_addModelTargetTier];
        if (!tier) return;
        tier.models.push({ provider, model });
        await api(`/api/tiers/${encodeURIComponent(_addModelTargetTier)}`, { method: 'PUT', body: JSON.stringify({ models: tier.models }) });
        closeModal('addModelModal');
        uiToast(`Added ${model} to ${_addModelTargetTier}`);
        loadTiers();
    } catch (e) {
        uiToast(`Failed: ${e.message}`, 'error');
    }
}

// --- Direct Model Aliases ---
let _editingAlias = null;

async function loadAliases() {
    try {
        const aliases = await api('/api/aliases');
        _aliasesCache = aliases;
        const tbody = document.getElementById('aliasesBody');
        if (!aliases.length) {
            tbody.innerHTML = '<tr><td colspan="6" class="muted">No direct aliases configured yet. Click + New Alias to pin a direct model route.</td></tr>';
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
                    <button class="term-btn-sm" type="button" data-action="try-model" data-name="${escapeHtml(a.name)}">Try</button>
                    <button class="term-btn-sm" type="button" data-action="copy-alias" data-name="${escapeHtml(a.name)}">Copy</button>
                    <button class="term-btn-sm" type="button" data-action="edit-alias" data-name="${escapeHtml(a.name)}">Edit</button>
                    <button class="term-btn-sm btn-danger" type="button" data-action="delete-alias" data-name="${escapeHtml(a.name)}">Delete</button>
                </td>
            </tr>
        `).join('');
    } catch (e) {
        console.error('Aliases load failed:', e);
    }
}

async function _populateAliasProviderDropdown(currentProvider) {
    const sel = document.getElementById('aliasProvider');
    if (!sel) return;
    try {
        const provs = await api('/api/providers');
        sel.innerHTML = '<option value="">Select provider</option>' +
            provs.map(p => `<option value="${escapeHtml(p.name)}"${p.name === currentProvider ? ' selected' : ''}>${escapeHtml(p.name)}</option>`).join('');
    } catch (_) {}
}

async function populateAliasModelDropdown() {
    const prov = document.getElementById('aliasProvider').value;
    const dl = document.getElementById('aliasModelOptions');
    if (!prov || !dl) { if (dl) dl.innerHTML = ''; return; }
    if (!catalogData.length) {
        try { catalogData = await api('/api/catalog'); } catch (_) {}
    }
    const models = catalogData.filter(m => m.provider === prov).map(m => m.id);
    dl.innerHTML = models.map(id => `<option value="${escapeHtml(id)}"></option>`).join('');
}

async function showCreateAlias() {
    _editingAlias = null;
    document.getElementById('aliasModalTitle').textContent = 'New Direct Alias';
    document.getElementById('aliasName').value = '';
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
        if (!a) return;
        _editingAlias = name;
        document.getElementById('aliasModalTitle').textContent = `Edit Alias: ${name}`;
        document.getElementById('aliasName').value = a.name;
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
    const provider = document.getElementById('aliasProvider').value;
    const model = document.getElementById('aliasModel').value.trim();
    const maxRetries = parseInt(document.getElementById('aliasMaxRetries').value, 10);
    if (!name || !provider || !model) {
        status.innerHTML = '<span class="text-red">Name, provider, and upstream model are required</span>';
        return;
    }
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
            await api(`/api/aliases/${encodeURIComponent(_editingAlias)}`, { method: 'PUT', body: JSON.stringify(body) });
        } else {
            body.name = name;
            await api('/api/aliases', { method: 'POST', body: JSON.stringify(body) });
        }
        closeModal('aliasModal');
        uiToast('Saved direct alias');
        loadAliases();
    } catch (e) {
        status.innerHTML = '<span class="text-red">' + escapeHtml(e.message) + '</span>';
    }
}

async function deleteAlias(name) {
    const ok = await uiConfirm(`Delete alias "${name}"?`, 'Delete Direct Alias', true);
    if (!ok) return;
    try {
        await api(`/api/aliases/${encodeURIComponent(name)}`, { method: 'DELETE' });
        uiToast(`Deleted alias "${name}"`);
        loadAliases();
    } catch (e) {
        uiToast('Delete failed: ' + e.message, 'error');
    }
}

// --- Model Playground Studio & Searchable Scrollable Combobox ---
let _pgAllItems = [];
let _pgFilteredOptions = [];
let _pgHighlightIdx = -1;
let _pgSourceFilter = 'all';
let _pgSearchTyping = false;

async function populatePlaygroundTargets(preselect = '') {
    const sel = document.getElementById('pgModelSelect');
    const inp = document.getElementById('pgCustomModel');
    const hint = document.getElementById('pgModelCountHint');
    try {
        const [tiers, aliases] = await Promise.all([api('/api/tiers'), api('/api/aliases')]);
        _tiersCache = tiers || {};
        _aliasesCache = aliases || [];
        if (!catalogData.length) {
            try { catalogData = await api('/api/catalog'); } catch (_) {}
        }

        const items = [];
        const tierNames = Object.keys(_tiersCache);
        for (const t of tierNames) {
            items.push({
                value: t,
                label: t,
                tag: `combo · ${_tiersCache[t].strategy || 'fallback'}`,
                group: 'Routing Combos',
                source: 'combos',
            });
        }
        for (const a of _aliasesCache) {
            items.push({
                value: a.name,
                label: a.name,
                tag: `${a.provider}/${a.model}`,
                group: 'Direct Aliases',
                source: 'aliases',
            });
        }
        const sortedCat = [...(catalogData || [])].sort((a, b) =>
            `${a.provider}/${a.id}`.localeCompare(`${b.provider}/${b.id}`)
        );
        for (const m of sortedCat) {
            const full = `${m.provider}/${m.id}`;
            items.push({
                value: full,
                label: full,
                tag: m.provider,
                group: 'Passthrough Models',
                source: `prov:${m.provider}`,
            });
        }
        _pgAllItems = items;
        if (hint) hint.textContent = `(${items.length} available)`;

        // Keep hidden <select id="pgModelSelect"> populated for backwards compatibility
        if (sel) {
            sel.innerHTML = items.slice(0, 250).map(it =>
                `<option value="${escapeHtml(it.value)}">${escapeHtml(it.label)}</option>`
            ).join('') || '<option value="">No models configured</option>';
        }

        const chosen = preselect || (inp?.value || '').trim() || sel?.value || tierNames[0] || (items[0]?.value || '');
        if (inp && chosen) inp.value = chosen;
        if (sel && chosen) sel.value = chosen;
        _pgSearchTyping = false;
        renderPgModelDropdown();
    } catch (e) {
        console.error('Playground targets load failed:', e);
    }
}

function openPgModelDropdown() {
    const drop = document.getElementById('pgModelDropdown');
    if (!drop) return;
    _pgSearchTyping = false;
    _pgHighlightIdx = -1;
    drop.style.display = 'flex';
    renderPgModelDropdown();
}

function closePgModelDropdown() {
    const drop = document.getElementById('pgModelDropdown');
    if (drop) drop.style.display = 'none';
}

function togglePgModelDropdown(e) {
    if (e) e.stopPropagation();
    const drop = document.getElementById('pgModelDropdown');
    if (!drop) return;
    if (drop.style.display !== 'none') {
        closePgModelDropdown();
    } else {
        openPgModelDropdown();
        document.getElementById('pgCustomModel')?.focus();
    }
}

function clearPgModelInput(e) {
    if (e) e.stopPropagation();
    const inp = document.getElementById('pgCustomModel');
    if (inp) {
        inp.value = '';
        inp.focus();
    }
    _pgSearchTyping = true;
    _pgSourceFilter = 'all';
    const drop = document.getElementById('pgModelDropdown');
    if (drop) drop.style.display = 'flex';
    renderPgModelDropdown();
}

function onPgModelSearchInput() {
    _pgSearchTyping = true;
    _pgHighlightIdx = 0;
    const drop = document.getElementById('pgModelDropdown');
    if (drop) drop.style.display = 'flex';
    renderPgModelDropdown();
}

function selectPgModelTarget(val) {
    const inp = document.getElementById('pgCustomModel');
    const sel = document.getElementById('pgModelSelect');
    if (inp) inp.value = val;
    if (sel) sel.value = val;
    _pgSearchTyping = false;
    closePgModelDropdown();
}

function onPgModelInputKeydown(e) {
    const drop = document.getElementById('pgModelDropdown');
    const isOpen = drop && drop.style.display !== 'none';
    if (e.key === 'ArrowDown') {
        e.preventDefault();
        if (!isOpen) { openPgModelDropdown(); return; }
        if (_pgFilteredOptions.length) {
            _pgHighlightIdx = (_pgHighlightIdx + 1) % _pgFilteredOptions.length;
            renderPgModelDropdown(true);
        }
    } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        if (!isOpen) { openPgModelDropdown(); return; }
        if (_pgFilteredOptions.length) {
            _pgHighlightIdx = (_pgHighlightIdx - 1 + _pgFilteredOptions.length) % _pgFilteredOptions.length;
            renderPgModelDropdown(true);
        }
    } else if (e.key === 'Enter' && isOpen) {
        e.preventDefault();
        if (_pgHighlightIdx >= 0 && _pgFilteredOptions[_pgHighlightIdx]) {
            selectPgModelTarget(_pgFilteredOptions[_pgHighlightIdx].value);
        } else {
            closePgModelDropdown();
        }
    } else if (e.key === 'Escape' && isOpen) {
        e.stopPropagation();
        closePgModelDropdown();
    }
}

function renderPgModelDropdown(scrollActive = false) {
    const pillsEl = document.getElementById('pgComboSourcePills');
    const listEl = document.getElementById('pgComboList');
    if (!pillsEl || !listEl) return;

    const providers = [...new Set((catalogData || []).map(m => m.provider))].sort();
    const pills = [
        { id: 'all', label: 'All' },
        { id: 'combos', label: 'Combos' },
        { id: 'aliases', label: 'Aliases' },
        ...providers.map(p => ({ id: `prov:${p}`, label: p })),
    ];
    pillsEl.innerHTML = pills.map(p =>
        `<button type="button" class="pg-filter-pill ${_pgSourceFilter === p.id ? 'active' : ''}" data-pg-filter="${escapeHtml(p.id)}">${escapeHtml(p.label)}</button>`
    ).join('');

    const rawQ = _pgSearchTyping ? (document.getElementById('pgCustomModel')?.value || '').trim().toLowerCase() : '';
    const tokens = rawQ ? rawQ.split(/\s+/).filter(Boolean) : [];
    const currentVal = (document.getElementById('pgCustomModel')?.value || '').trim();

    let matches = _pgAllItems.filter(it => {
        if (_pgSourceFilter !== 'all' && it.source !== _pgSourceFilter) return false;
        if (!tokens.length) return true;
        const hay = `${it.label} ${it.tag}`.toLowerCase();
        return tokens.every(tk => hay.includes(tk));
    });

    const totalMatched = matches.length;
    const capped = matches.slice(0, 350);
    _pgFilteredOptions = capped;

    if (!capped.length) {
        listEl.innerHTML = currentVal
            ? `<button type="button" class="pg-combo-opt active" data-pg-opt="${escapeHtml(currentVal)}">
                   <span class="pg-combo-opt-main">Use custom ID: ${escapeHtml(currentVal)}</span>
                   <span class="pg-combo-opt-tag">custom</span>
               </button>`
            : '<div class="muted" style="padding:10px;font-size:12px">No matching models</div>';
        return;
    }

    let html = '';
    let lastGroup = '';
    capped.forEach((it, idx) => {
        if (it.group !== lastGroup) {
            lastGroup = it.group;
            html += `<div class="pg-combo-group-head">${escapeHtml(it.group)}</div>`;
        }
        const isHi = idx === _pgHighlightIdx || (!_pgSearchTyping && it.value === currentVal);
        html += `<button type="button" class="pg-combo-opt ${isHi ? 'active' : ''}" data-pg-opt="${escapeHtml(it.value)}" data-pg-idx="${idx}">
            <span class="pg-combo-opt-main" title="${escapeHtml(it.label)}">${escapeHtml(it.label)}</span>
            <span class="pg-combo-opt-tag">${escapeHtml(it.tag)}</span>
        </button>`;
    });
    if (totalMatched > capped.length) {
        html += `<div class="muted" style="padding:8px 10px;font-size:11px">Showing ${capped.length} of ${totalMatched} matches - type more characters to narrow</div>`;
    }
    listEl.innerHTML = html;

    if (scrollActive && _pgHighlightIdx >= 0) {
        const activeNode = listEl.querySelector(`[data-pg-idx="${_pgHighlightIdx}"]`);
        if (activeNode) activeNode.scrollIntoView({ block: 'nearest' });
    }
}

function onPgModelSelectChange() {
    const sel = document.getElementById('pgModelSelect');
    const inp = document.getElementById('pgCustomModel');
    if (sel && inp && sel.value) inp.value = sel.value;
}

function openTargetInPlayground(targetModel, promptText = '') {
    switchPage('playground');
    populatePlaygroundTargets(targetModel);
    if (promptText) {
        const inp = document.getElementById('pgInput');
        if (inp) { inp.value = promptText; inp.focus(); }
    }
}

function clearPlayground() {
    stopPlaygroundStream();
    _pgMessages = [];
    const tr = document.getElementById('pgTranscript');
    if (tr) tr.innerHTML = '<div class="pg-empty muted">Session cleared. Send a test prompt below.</div>';
    ['pgMetaTarget', 'pgMetaTtft', 'pgMetaSpeed', 'pgMetaTokens', 'pgMetaCost'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.textContent = '-';
    });
}

function stopPlaygroundStream() {
    if (_pgAbortCtrl) {
        try { _pgAbortCtrl.abort(); } catch (_) {}
        _pgAbortCtrl = null;
    }
    const stopBtn = document.getElementById('pgStopBtn');
    const sendBtn = document.getElementById('pgSendBtn');
    if (stopBtn) stopBtn.style.display = 'none';
    if (sendBtn) sendBtn.disabled = false;
}

async function sendPlaygroundPrompt() {
    const inp = document.getElementById('pgInput');
    const prompt = (inp?.value || '').trim();
    if (!prompt) return;

    const customMod = document.getElementById('pgCustomModel')?.value.trim();
    const targetModel = customMod || document.getElementById('pgModelSelect')?.value || '';
    if (!targetModel) { uiToast('Select a target combo or model first', 'warn'); return; }

    inp.value = '';
    const tr = document.getElementById('pgTranscript');
    if (tr.querySelector('.pg-empty')) tr.innerHTML = '';

    _pgMessages.push({ role: 'user', content: prompt });
    const uDiv = document.createElement('div');
    uDiv.className = 'pg-msg user';
    uDiv.innerHTML = `<div class="pg-msg-role">User</div><div>${escapeHtml(prompt)}</div>`;
    tr.appendChild(uDiv);

    const aDiv = document.createElement('div');
    aDiv.className = 'pg-msg assistant';
    aDiv.innerHTML = `<div class="pg-msg-role" id="pgLiveRole">Assistant (${escapeHtml(targetModel)})</div><div class="pg-live-body">...</div>`;
    tr.appendChild(aDiv);
    const bodyNode = aDiv.querySelector('.pg-live-body');
    const roleNode = aDiv.querySelector('.pg-msg-role');
    tr.scrollTop = tr.scrollHeight;

    const sysPrompt = document.getElementById('pgSystemPrompt')?.value.trim() || '';
    const temp = parseFloat(document.getElementById('pgTemp')?.value || '0.7');
    const maxTok = parseInt(document.getElementById('pgMaxTokens')?.value || '2048', 10);
    const stream = document.getElementById('pgStreamToggle')?.checked !== false;

    const outMsgs = sysPrompt ? [{ role: 'system', content: sysPrompt }, ..._pgMessages] : [..._pgMessages];
    const payload = { model: targetModel, messages: outMsgs, temperature: temp, max_tokens: maxTok, stream };

    document.getElementById('pgMetaTarget').textContent = targetModel;
    document.getElementById('pgMetaTtft').textContent = '...';
    document.getElementById('pgMetaSpeed').textContent = '...';
    document.getElementById('pgMetaTokens').textContent = '...';
    document.getElementById('pgMetaCost').textContent = '...';

    const stopBtn = document.getElementById('pgStopBtn');
    const sendBtn = document.getElementById('pgSendBtn');
    if (stopBtn) stopBtn.style.display = 'inline-flex';
    if (sendBtn) sendBtn.disabled = true;

    _pgAbortCtrl = new AbortController();
    const t0 = performance.now();
    let firstTokenAt = null;
    let fullAssistantText = '';
    let fullReasoning = '';

    try {
        const res = await fetch('/api/playground/chat', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Dashboard-Token': getDashboardToken(),
            },
            body: JSON.stringify(payload),
            signal: _pgAbortCtrl.signal,
        });

        if (!res.ok) {
            const errTxt = await res.text();
            bodyNode.innerHTML = `<span class="text-red">HTTP ${res.status}: ${escapeHtml(errTxt)}</span>`;
            return;
        }

        if (!stream) {
            const data = await res.json();
            const msg = data.choices?.[0]?.message || {};
            fullAssistantText = msg.content || '';
            bodyNode.textContent = fullAssistantText || '(empty response)';
            const meta = data._fllmingo_meta || {};
            _applyPgMeta(meta, t0, firstTokenAt);
            _pgMessages.push({ role: 'assistant', content: fullAssistantText });
            return;
        }

        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buf = '';
        bodyNode.textContent = '';

        while (true) {
            const { value, done } = await reader.read();
            if (done) break;
            buf += decoder.decode(value, { stream: true }).replace(/\r\n/g, '\n');
            while (buf.includes('\n\n')) {
                const idx = buf.indexOf('\n\n');
                const block = buf.slice(0, idx);
                buf = buf.slice(idx + 2);
                for (const line of block.split('\n')) {
                    if (!line.startsWith('data:')) continue;
                    const raw = line.slice(5).trim();
                    if (!raw || raw === '[DONE]') continue;
                    let evt;
                    try { evt = JSON.parse(raw); } catch (_) { continue; }
                    if (evt._fllmingo_meta) {
                        const m = evt._fllmingo_meta;
                        if (m.phase === 'attempt' && m.provider) {
                            document.getElementById('pgMetaTarget').textContent = `${m.provider}/${m.model}`;
                            roleNode.textContent = `Assistant (${m.provider}/${m.model})`;
                        } else if (m.type === 'done') {
                            _applyPgMeta(m, t0, firstTokenAt);
                        }
                        continue;
                    }
                    if (evt.error) {
                        bodyNode.innerHTML = `<span class="text-red">Error: ${escapeHtml(evt.error.message || JSON.stringify(evt.error))}</span>`;
                        continue;
                    }
                    const delta = evt.choices?.[0]?.delta || {};
                    const rPiece = delta.reasoning_content || delta.reasoning || '';
                    const cPiece = delta.content || '';
                    if ((rPiece || cPiece) && firstTokenAt === null) {
                        firstTokenAt = performance.now();
                        document.getElementById('pgMetaTtft').textContent = `${Math.round(firstTokenAt - t0)}ms`;
                    }
                    if (rPiece) fullReasoning += rPiece;
                    if (cPiece) fullAssistantText += cPiece;
                    bodyNode.textContent = (fullReasoning && !fullAssistantText)
                        ? `[thinking]\n${fullReasoning}`
                        : fullAssistantText;
                    tr.scrollTop = tr.scrollHeight;
                }
            }
        }
        if (fullAssistantText) _pgMessages.push({ role: 'assistant', content: fullAssistantText });
    } catch (e) {
        if (e.name === 'AbortError') {
            bodyNode.textContent = (fullAssistantText || '') + '\n[Aborted by operator]';
        } else {
            bodyNode.innerHTML = `<span class="text-red">Stream failed: ${escapeHtml(e.message)}</span>`;
        }
    } finally {
        stopPlaygroundStream();
    }
}

function _applyPgMeta(meta, t0, firstTokenAt) {
    if (meta.provider && meta.model) {
        document.getElementById('pgMetaTarget').textContent = `${meta.provider}/${meta.model}`;
    }
    const ttft = meta.ttft_ms ?? (firstTokenAt ? Math.round(firstTokenAt - t0) : null);
    if (ttft != null) document.getElementById('pgMetaTtft').textContent = `${ttft}ms`;
    const pt = Number(meta.prompt_tokens || 0);
    const ct = Number(meta.completion_tokens || 0);
    document.getElementById('pgMetaTokens').textContent = `${formatNumber(pt)} in / ${formatNumber(ct)} out${meta.tokens_estimated ? ' ~' : ''}`;
    document.getElementById('pgMetaCost').textContent = `$${Number(meta.cost || 0).toFixed(5)}`;
    const totalMs = Number(meta.latency_ms || (performance.now() - t0));
    const genSec = Math.max(0.05, (totalMs - Number(ttft || 0)) / 1000);
    document.getElementById('pgMetaSpeed').textContent = ct > 0 ? `${(ct / genSec).toFixed(1)} tok/s` : `${Math.round(totalMs)}ms`;
}

// --- Model Analytics / Leaderboard ---
async function loadLeaderboard() {
    try {
        const sort = document.getElementById('leaderboardSort')?.value || 'requests';
        const period = document.getElementById('leaderboardPeriod')?.value || '7d';
        const dir = sort === 'latency' ? 'asc' : 'desc';
        const rows = await api(`/api/stats/leaderboard?sort=${encodeURIComponent(sort)}&period=${encodeURIComponent(period)}&dir=${dir}`);
        const tbody = document.getElementById('leaderboardBody');
        if (!rows.length) {
            tbody.innerHTML = '<tr><td colspan="8" class="muted">No model analytics recorded for this window</td></tr>';
            return;
        }
        const sumTok = Math.max(1, rows.reduce((acc, r) => acc + Number(r.total_tokens || 0), 0));
        const maxTok = Math.max(1, ...rows.map(r => Number(r.total_tokens || 0)));

        tbody.innerHTML = rows.map((row, idx) => {
            const rank = idx + 1;
            const rankCls = rank === 1 ? 'rank-chip rank-1' : rank === 2 ? 'rank-chip rank-2' : rank === 3 ? 'rank-chip rank-3' : 'rank-chip';
            const rowTok = Number(row.total_tokens || 0);
            const barPct = Math.round((rowTok / maxTok) * 100);
            const sharePct = ((rowTok / sumTok) * 100).toFixed(1);
            const okPct = Number(row.success_rate ?? 100);

            return `<tr>
                <td><span class="${rankCls}">${toRoman(rank)}</span></td>
                <td class="text-cyan"><code>${escapeHtml(row.model)}</code></td>
                <td><code>${escapeHtml(row.provider)}</code></td>
                <td class="num">${formatNumber(row.requests)}</td>
                <td class="num ${okPct < 90 ? 'text-amber' : 'text-green'}">${okPct.toFixed(1)}%</td>
                <td class="num">${row.avg_latency_ms ? row.avg_latency_ms + 'ms' : '-'}</td>
                <td class="num">$${Number(row.cost || 0).toFixed(4)}</td>
                <td class="num">
                    <div class="share-cell">
                        <span>${formatTokens(rowTok)} <span class="muted">(${sharePct}%)</span></span>
                        <span class="share-track"><span class="share-fill" style="width:${Math.max(4, barPct)}%"></span></span>
                    </div>
                </td>
            </tr>`;
        }).join('');
    } catch (e) {
        console.error('Leaderboard load failed:', e);
    }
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
        tbody.innerHTML = `<tr><td colspan="8" class="muted">${catalogData.length ? 'No matching models' : 'Click Sync Models to query providers'}</td></tr>`;
        if (paginationEl) paginationEl.style.display = 'none';
        return;
    }

    let pageRows = filtered;
    if (pageSize !== 'all') {
        const size = parseInt(pageSize, 10) || 50;
        const totalPages = Math.max(1, Math.ceil(filtered.length / size));
        if (_catalogPage > totalPages) _catalogPage = totalPages;
        if (_catalogPage < 1) _catalogPage = 1;
        pageRows = filtered.slice((_catalogPage - 1) * size, _catalogPage * size);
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
        const detailId = `cat-detail-${idx}`;
        const details = [];
        if (m.description) details.push(['Description', escapeHtml(m.description)]);
        if (m.owned_by) details.push(['Owned by', escapeHtml(m.owned_by)]);
        if (m.modality) details.push(['Modality', escapeHtml(m.modality)]);
        if (m.supported_parameters?.length) {
            details.push(['Supported params', m.supported_parameters.map(p => '<span class="param-pill">' + escapeHtml(p) + '</span>').join(' ')]);
        }
        const detailHtml = details.map(([k, v]) =>
            `<div class="catalog-detail-row"><span class="catalog-detail-label">${k}</span><span class="catalog-detail-value">${v}</span></div>`
        ).join('');
        const fullTarget = `${m.provider}/${m.id}`;

        return `<tr class="cat-row" data-detail="${detailId}">
            <td class="text-cyan"><code>${escapeHtml(m.id)}</code> <span class="expand-icon">+</span></td>
            <td><code>${escapeHtml(m.provider)}</code></td>
            <td class="num">${fmt(m.max_context_length)}</td>
            <td class="num">${fmt(m.max_output_tokens)}</td>
            <td class="num">${fmtCurrency(m.input_price)}</td>
            <td class="num">${fmtCurrency(m.output_price)}</td>
            <td>${m.in_tier ? '<span class="badge badge-online">COMBO</span>' : '<span class="muted">passthrough</span>'}</td>
            <td class="num"><button type="button" class="term-btn-sm" data-action="try-model" data-name="${escapeHtml(fullTarget)}">Try</button></td>
        </tr>
        <tr class="cat-detail-row" id="${detailId}" style="display:none">
            <td colspan="8"><div class="catalog-detail-panel">${detailHtml || '<span class="muted">No extended metadata</span>'}</div></td>
        </tr>`;
    }).join('');
}

function toggleCatalogDetail(id) {
    const row = document.getElementById(id);
    if (!row) return;
    const isOpen = row.style.display !== 'none';
    row.style.display = isOpen ? 'none' : 'table-row';
    const trigger = document.querySelector(`tr[data-detail="${id}"] .expand-icon`);
    if (trigger) trigger.textContent = isOpen ? '+' : '-';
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
        uiToast(`Synced ${catalogData.length} models`);
    } catch (e) {
        uiToast('Catalog sync failed: ' + e.message, 'error');
    }
}

// --- Settings Tabs: Integrations, Passthrough, User-Agent, Budget, Probes, Keys, Templates, Config ---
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
    status.innerHTML = '<span class="muted">Sending test alert...</span>';
    try {
        await api('/api/webhook/test', { method: 'POST' });
        status.innerHTML = '<span class="text-green">Test webhook dispatched</span>';
    } catch (e) {
        status.innerHTML = '<span class="text-red">Error: ' + escapeHtml(e.message) + '</span>';
    }
}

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
                    <span>Expose checked providers' full catalog in <code>/v1/models</code></span>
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
    const enabled = document.getElementById('passthroughEnabled')?.checked || false;
    const providers = [...document.querySelectorAll('.passthrough-prov:checked')].map(cb => cb.value);
    try {
        await api('/api/settings/passthrough', { method: 'PUT', body: JSON.stringify({ enabled, providers }) });
        uiToast('Passthrough settings saved');
        loadPassthroughSettings();
    } catch (e) {
        uiToast(`Passthrough update failed: ${e.message}`, 'error');
    }
}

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
    } catch (_) {}
}

function onUaPresetChange() {
    const sel = document.getElementById('uaPreset');
    const customRow = document.getElementById('uaCustomRow');
    if (!sel) return;
    if (customRow) customRow.style.display = (sel.value === 'custom') ? 'block' : 'none';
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
        headers['User-Agent'] = customInput?.value.trim() || 'FLLMingo/1.0 (LLM-Router)';
    } else if (_headerProfiles[mode]) {
        headers = { ...headers, ..._headerProfiles[mode] };
    } else if (_uaPresets[mode]) {
        headers['User-Agent'] = _uaPresets[mode];
    } else {
        headers['User-Agent'] = 'FLLMingo/1.0 (LLM-Router)';
    }
    preview.textContent = Object.entries(headers).map(([k, v]) => `${k}: ${v}`).join('\n');
}

async function saveUserAgentSettings() {
    const sel = document.getElementById('uaPreset');
    const customInput = document.getElementById('uaCustomValue');
    const status = document.getElementById('uaStatus');
    if (!sel) return;
    try {
        await api('/api/settings/user-agent', {
            method: 'PUT',
            body: JSON.stringify({ mode: sel.value, custom_value: customInput ? customInput.value.trim() : '' }),
        });
        if (status) status.innerHTML = '<span class="text-green">Saved fingerprint harness</span>';
        setTimeout(() => { if (status) status.innerHTML = ''; }, 3000);
    } catch (e) {
        if (status) status.innerHTML = `<span class="text-red">Error: ${escapeHtml(e.message)}</span>`;
    }
}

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
    } catch (_) {}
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

async function loadHealthProbe() {
    try {
        const hp = await api('/api/settings/health-probe');
        document.getElementById('probeEnabled').checked = Boolean(hp.enabled);
        document.getElementById('probeInterval').value = hp.interval_seconds || 300;
    } catch (_) {}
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
        status.innerHTML = '<span class="text-green">Health probes saved</span>';
        setTimeout(() => { status.textContent = ''; }, 3000);
    } catch (e) {
        status.innerHTML = '<span class="text-red">Error: ' + escapeHtml(e.message) + '</span>';
    }
}

async function loadCircuitBreaker() {
    try {
        const data = await api('/api/settings/circuit-breaker');
        document.getElementById('cbEnabled').checked = Boolean(data.enabled);
        document.getElementById('cbThreshold').value = data.failure_threshold ?? 3;
        document.getElementById('cbRecovery').value = data.recovery_timeout ?? 60;
    } catch (_) {}
}

async function saveCircuitBreaker() {
    try {
        await api('/api/settings/circuit-breaker', {
            method: 'PUT',
            body: JSON.stringify({
                enabled: document.getElementById('cbEnabled').checked,
                failure_threshold: parseInt(document.getElementById('cbThreshold').value, 10) || 3,
                recovery_timeout: parseInt(document.getElementById('cbRecovery').value, 10) || 60,
            }),
        });
        document.getElementById('cbStatus').innerHTML = '<span class="badge badge-online">SAVED</span>';
        setTimeout(() => { const el = document.getElementById('cbStatus'); if (el) el.innerHTML = ''; }, 3000);
    } catch (e) {
        document.getElementById('cbStatus').innerHTML = '<span class="badge badge-offline">ERROR: ' + escapeHtml(e.message) + '</span>';
    }
}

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
    } catch (_) {}
}

async function saveContentFilterBypass() {
    const providers = document.getElementById('cfbProviders').value.split(',').map(s => s.trim()).filter(Boolean);
    const extraWords = document.getElementById('cfbExtraWords').value.split(',').map(s => s.trim()).filter(Boolean);
    try {
        await api('/api/settings/content-filter-bypass', {
            method: 'PUT',
            body: JSON.stringify({
                enabled: document.getElementById('cfbEnabled').checked,
                mode: document.getElementById('cfbMode').value,
                target_providers: providers,
                extra_words: extraWords,
                code_safe: document.getElementById('cfbCodeSafe').checked,
                include_tool_messages: document.getElementById('cfbIncludeTools').checked,
                deobfuscate_response: document.getElementById('cfbDeobfuscate').checked,
            }),
        });
        document.getElementById('cfbStatus').innerHTML = '<span class="badge badge-online">SAVED</span>';
        setTimeout(() => { const el = document.getElementById('cfbStatus'); if (el) el.innerHTML = ''; }, 3000);
    } catch (e) {
        document.getElementById('cfbStatus').innerHTML = '<span class="badge badge-offline">ERROR: ' + escapeHtml(e.message) + '</span>';
    }
}

async function loadLatency() {
    try {
        const period = document.getElementById('latencyPeriod')?.value || '7d';
        const data = await api(`/api/stats/latency?period=${encodeURIComponent(period)}`);
        const tbody = document.getElementById('latencyBody');
        if (!data.providers || !data.providers.length) {
            tbody.innerHTML = '<tr><td colspan="7" class="muted">No latency samples for this window</td></tr>';
            return;
        }
        tbody.innerHTML = data.providers.map(p => `
            <tr>
                <td><code>${escapeHtml(p.provider)}</code></td>
                <td class="num">${formatNumber(p.count)}</td>
                <td class="num">${p.ttft_p50 != null ? p.ttft_p50 + 'ms' : '-'}</td>
                <td class="num">${p.p50}ms</td>
                <td class="num ${p.p95 > 5000 ? 'text-amber' : ''}">${p.p95}ms</td>
                <td class="num ${p.p99 > 10000 ? 'text-red' : ''}">${p.p99}ms</td>
                <td class="num muted">${p.avg}ms</td>
            </tr>
        `).join('');
    } catch (_) {}
}

let _editingTemplate = null;

async function loadTemplates() {
    try {
        const templates = await api('/api/templates');
        const tbody = document.getElementById('templatesBody');
        if (!templates.length) {
            tbody.innerHTML = '<tr><td colspan="4" class="muted">No system prompt templates configured</td></tr>';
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
    } catch (_) {}
}

function showCreateTemplate() {
    _editingTemplate = null;
    document.getElementById('templateModalTitle').textContent = 'New Prompt Template';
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
        if (_editingTemplate) await api(`/api/templates/${encodeURIComponent(_editingTemplate)}`, { method: 'PUT', body: JSON.stringify(body) });
        else await api('/api/templates', { method: 'POST', body: JSON.stringify(body) });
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

// --- Client API Keys ---
async function loadApiKeys() {
    try {
        const keys = await api('/api/keys');
        const tbody = document.getElementById('keysBody');
        if (!keys.length) {
            tbody.innerHTML = '<tr><td colspan="8" class="muted">No client API keys issued yet. Click + Issue API Key.</td></tr>';
            return;
        }
        tbody.innerHTML = keys.map(k => {
            const masked = escapeHtml(k.key_prefix || 'llm-') + '********';
            const expiry = k.expires_at ? new Date(k.expires_at).toLocaleDateString('en-US') : 'Never';
            const isExpiringSoon = k.expires_at && (new Date(k.expires_at).getTime() - Date.now() < 7 * 86400000);
            const used = Number(k.usage_count || 0);
            const qLimit = Number(k.quota_requests || 0);
            let quotaHtml = '<span class="muted">Unlimited</span>';
            if (qLimit > 0) {
                const pct = Math.min(100, Math.round((used / qLimit) * 100));
                quotaHtml = `<div class="quota-bar-wrap">
                    <span style="font-family:var(--font-mono);font-size:11px">${formatNumber(used)} / ${formatNumber(qLimit)} (${escapeHtml(k.quota_period || 'total')})</span>
                    <span class="quota-bar-track"><span class="quota-bar-fill" style="width:${pct}%"></span></span>
                </div>`;
            }
            const scopes = (k.allowed_tiers && k.allowed_tiers.length)
                ? k.allowed_tiers.map(t => `<span class="param-pill">${escapeHtml(t)}</span>`).join(' ')
                : '<span class="flag-chip">all</span>';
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
                <td>${quotaHtml}</td>
                <td class="num">${formatNumber(used)}</td>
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
        wrap.innerHTML = '<span class="muted">Loading combos...</span>';
        try {
            const tiers = await api('/api/tiers');
            const names = Object.keys(tiers);
            wrap.innerHTML = names.length
                ? names.map(n => `<label class="tier-check"><input type="checkbox" value="${escapeHtml(n)}" /> <span>${escapeHtml(n)}</span></label>`).join('')
                : '<span class="muted">No combos defined</span>';
        } catch (_) {
            wrap.innerHTML = '<span class="text-red">Failed to load combos</span>';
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
    const tiers = Array.from(document.querySelectorAll('#newKeyTiersWrap input[type="checkbox"]:checked')).map(c => c.value);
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
    copyTextToClipboard(input.value, 'Copied API key to clipboard');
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

// --- Config YAML & Snapshots ---
async function loadConfig() {
    try {
        const cfg = await api('/api/config');
        document.getElementById('configEditor').value = JSON.stringify(cfg, null, 2);
        const st = document.getElementById('configStatus');
        st.textContent = 'Configuration loaded (env-backed secrets preserved automatically on save)';
        st.className = 'panel-foot muted';
    } catch (e) {
        const st = document.getElementById('configStatus');
        st.textContent = `Error: ${e.message}`;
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
        st.textContent = 'Configuration saved and hot-reloaded';
        st.className = 'panel-foot text-green';
        uiToast('Configuration saved & reloaded');
    } catch (e) {
        st.textContent = `Error: ${e.message}`;
        st.className = 'panel-foot text-red';
    }
}

async function downloadBackup() {
    const status = document.getElementById('backupStatus');
    try {
        const res = await fetch('/api/backup', { headers: { 'X-Dashboard-Token': getDashboardToken() } });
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
        status.innerHTML = '<span class="text-green">Snapshot downloaded</span>';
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
        const ok = await uiConfirm(`Restore gateway configuration from "${file.name}"?`, 'Restore Snapshot', true);
        if (!ok) return;
        const text = await file.text();
        await api('/api/restore', { method: 'POST', body: JSON.stringify({ config: text }) });
        status.innerHTML = '<span class="text-green">Snapshot restored and hot-reloaded</span>';
        uiToast('Configuration restored');
    } catch (e) {
        status.innerHTML = '<span class="text-red">Error: ' + escapeHtml(e.message) + '</span>';
    } finally {
        event.target.value = '';
    }
}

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

// --- Formatting Helpers ---
function escapeHtml(text) {
    return String(text ?? '').replace(/[&<>"']/g, m => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[m]));
}

function formatNumber(n) {
    if (n == null) return '-';
    const num = Number(n);
    return Number.isFinite(num) ? num.toLocaleString() : String(n);
}

function formatTokens(n) {
    if (n == null) return '-';
    const num = Number(n);
    if (!Number.isFinite(num)) return String(n);
    if (num >= 1_000_000_000) return `${(num / 1_000_000_000).toFixed(2)}B`;
    if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(1)}M`;
    if (num >= 1_000) return `${(num / 1_000).toFixed(1)}K`;
    return num.toLocaleString();
}

async function loadLogoVersion() {
    try {
        const data = await api('/api/version');
        const ver = (data && data.version && data.version !== 'unknown') ? `v10 · ${data.version}` : 'v10';
        const el = document.getElementById('logoVersion');
        const sysVer = document.getElementById('sysInfoVersion');
        if (el) el.textContent = 'v10';
        if (sysVer) sysVer.textContent = `FLLMingo ${ver}`;
    } catch (_) {}
}
