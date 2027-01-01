// ============================================================
// 100% DECENTRALIZED ARBITRAGE TERMINAL JAVASCRIPT
// Uniswap V2 & SushiSwap V2 Web3 Engine Interface
// ============================================================

// Suppress noisy internal browser extension EventEmitter & Tracking Prevention notices
(function() {
    const filterTerms = [
        "MaxListenersExceededWarning",
        "ObjectMultiplex",
        "Tracking Prevention",
        "app-init-liveness",
        "background-liveness"
    ];
    const shouldFilter = function(item) {
        if (!item) return false;
        const s = typeof item === "string" ? item : (item.message || (typeof item.toString === "function" ? item.toString() : ""));
        return filterTerms.some(function(term) { return s.indexOf(term) !== -1; });
    };
    const origWarn = console.warn;
    const origError = console.error;
    console.warn = function() {
        for (let i = 0; i < arguments.length; i++) {
            if (shouldFilter(arguments[i])) return;
        }
        return origWarn.apply(console, arguments);
    };
    console.error = function() {
        for (let i = 0; i < arguments.length; i++) {
            if (shouldFilter(arguments[i])) return;
        }
        return origError.apply(console, arguments);
    };
})();

// Unified server-synced UTC/local timestamp helper
const AppTime = {
    serverOffsetMs: 0,
    syncFromPayload(payload) {
        if (!payload || typeof payload !== "object") return;
        const rawMs = payload.server_timestamp_ms ?? (payload.data && payload.data.timestamp) ?? payload.timestamp;
        if (rawMs !== undefined && rawMs !== null && Number.isFinite(Number(rawMs))) {
            let ms = Number(rawMs);
            if (ms > 0 && ms < 1e12) ms *= 1000;
            if (ms > 1e12) {
                this.serverOffsetMs = ms - Date.now();
                return;
            }
        }
        if (payload.server_time_utc) {
            const parsed = Date.parse(String(payload.server_time_utc));
            if (Number.isFinite(parsed)) {
                this.serverOffsetMs = parsed - Date.now();
            }
        }
    },
    now() {
        return new Date(Date.now() + (this.serverOffsetMs || 0));
    },
    parse(ts) {
        if (ts === null || ts === undefined || ts === "") return null;
        if (ts instanceof Date) return Number.isNaN(ts.getTime()) ? null : ts;
        if (typeof ts === "number" || /^\d+(\.\d+)?$/.test(String(ts).trim())) {
            let ms = Number(ts);
            if (!Number.isFinite(ms) || ms <= 0) return null;
            if (ms < 1e12) ms *= 1000;
            return new Date(ms);
        }
        let s = String(ts).trim();
        if (/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(\.\d+)?$/.test(s)) {
            s = s.replace(" ", "T") + "Z";
        }
        const ms = Date.parse(s);
        return Number.isFinite(ms) ? new Date(ms) : null;
    },
    formatTime(ts) {
        const d = ts === undefined ? this.now() : this.parse(ts);
        if (!d) return "--:--:--";
        try {
            return new Intl.DateTimeFormat(undefined, {
                hour: "2-digit",
                minute: "2-digit",
                second: "2-digit",
                hour12: false,
            }).format(d);
        } catch (e) {
            return d.toISOString().slice(11, 19);
        }
    },
    formatTimeIST(ts) {
        const d = ts === undefined ? this.now() : this.parse(ts);
        if (!d) return "--:--:--";
        try {
            const parts = new Intl.DateTimeFormat("en-GB", {
                timeZone: "Asia/Kolkata",
                hour: "2-digit",
                minute: "2-digit",
                second: "2-digit",
                hourCycle: "h23",
            }).formatToParts(d);
            const map = {};
            parts.forEach(p => { map[p.type] = p.value; });
            if (map.hour && map.minute && map.second) {
                return `${map.hour}:${map.minute}:${map.second}`;
            }
        } catch (_e) {}
        // Deterministic UTC+5:30 fallback
        const ist = new Date(d.getTime() + (330 * 60 * 1000));
        return ist.toISOString().slice(11, 19);
    },
    formatDateTime(ts) {
        const d = ts === undefined ? this.now() : this.parse(ts);
        if (!d) return "--";
        try {
            return new Intl.DateTimeFormat("sv-SE", {
                year: "numeric",
                month: "2-digit",
                day: "2-digit",
                hour: "2-digit",
                minute: "2-digit",
                second: "2-digit",
                hour12: false,
            }).format(d);
        } catch (e) {
            return d.toISOString().slice(0, 19).replace("T", " ");
        }
    }
};

// Safe Storage wrapper resilient to browser Tracking Prevention & strict cookie policies
const safeStorage = {
    _memory: {},
    getItem(key) {
        try {
            if (typeof window !== "undefined" && window.localStorage) {
                return window.localStorage.getItem(key);
            }
        } catch (e) {
            // Storage access blocked by browser Tracking Prevention
        }
        return this._memory[key] || null;
    },
    setItem(key, value) {
        try {
            if (typeof window !== "undefined" && window.localStorage) {
                window.localStorage.setItem(key, value);
                return;
            }
        } catch (e) {
            // Storage access blocked by browser Tracking Prevention
        }
        this._memory[key] = String(value);
    },
    removeItem(key) {
        try {
            if (typeof window !== "undefined" && window.localStorage) {
                window.localStorage.removeItem(key);
                return;
            }
        } catch (e) {
            // Storage access blocked by browser Tracking Prevention
        }
        delete this._memory[key];
    }
};

// User Session & CSRF State
let currentCsrfToken = "";
let currentAuthUser = null;

function getCsrfToken() {
    return currentCsrfToken;
}

function setCsrfToken(token) {
    currentCsrfToken = token || "";
}

async function fetchPreAuthCsrf() {
    try {
        const res = await fetch("/api/auth/csrf", { cache: "no-store" });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.csrf_token) {
            setCsrfToken(data.csrf_token);
            return data.csrf_token;
        }
    } catch (_) {}
    return "";
}

async function checkCurrentUserSession() {
    try {
        const res = await fetch("/api/auth/me");
        if (res.ok) {
            const data = await res.json();
            if (data.success && data.user) {
                currentAuthUser = data.user;
                if (data.csrf_token) {
                    setCsrfToken(data.csrf_token);
                }
                updateAuthHeaderUI();
                return currentAuthUser;
            }
        }
    } catch (_) {}
    currentAuthUser = null;
    updateAuthHeaderUI();
    return null;
}

function updateAuthHeaderUI() {
    const loginBtn = document.getElementById("btnHeaderLogin");
    const userPill = document.getElementById("headerUserPill");
    const usernameEl = document.getElementById("headerUsername");
    const sidebarCard = document.getElementById("sidebarAccountCard");
    const sbAvatar = document.getElementById("sidebarAvatarInitial");
    const sbUser = document.getElementById("sidebarUsername");
    const sbDropAvatar = document.getElementById("sidebarDropdownAvatar");
    const sbDropUid = document.getElementById("sidebarDropdownUserId");

    if (currentAuthUser) {
        document.body.classList.remove("auth-locked");
        const uname = String(currentAuthUser.username || "User");
        const initial = uname.trim().charAt(0).toUpperCase() || "U";
        const rawUid = currentAuthUser.id ?? currentAuthUser.user_id;
        const uidVal = (rawUid != null && rawUid !== "") ? String(rawUid) : "--";
        if (loginBtn) loginBtn.style.display = "none";
        if (userPill) userPill.style.display = sidebarCard ? "none" : "inline-flex";
        if (usernameEl) usernameEl.textContent = uname;
        if (sidebarCard) sidebarCard.style.display = "block";
        if (sbAvatar) sbAvatar.textContent = initial;
        if (sbUser) sbUser.textContent = uname;
        if (sbDropAvatar) sbDropAvatar.textContent = initial;
        if (sbDropUid) sbDropUid.textContent = `ID: ${uidVal}`;
        closeAuthModal();
    } else {
        document.body.classList.add("auth-locked");
        if (loginBtn) loginBtn.style.display = "inline-flex";
        if (userPill) userPill.style.display = "none";
        if (sidebarCard) sidebarCard.style.display = "none";
        if (sbUser) sbUser.textContent = "User";
        if (sbDropUid) sbDropUid.textContent = "ID: --";
        closeSidebarProfileDropdown();
        showAuthModal("login");
    }
}

function toggleSidebarProfileDropdown(event) {
    if (event) event.stopPropagation();
    const dd = document.getElementById("sidebarProfileDropdown");
    const sidebar = document.getElementById("appSidebar");
    if (!dd) return;
    const isOpen = dd.style.display === "block";
    dd.style.display = isOpen ? "none" : "block";
    if (sidebar) sidebar.classList.toggle("profile-open", !isOpen);
}

function closeSidebarProfileDropdown() {
    const dd = document.getElementById("sidebarProfileDropdown");
    const sidebar = document.getElementById("appSidebar");
    if (dd) dd.style.display = "none";
    if (sidebar) sidebar.classList.remove("profile-open");
}

if (typeof document !== "undefined") {
    document.addEventListener("click", (e) => {
        const card = document.getElementById("sidebarAccountCard");
        if (card && !card.contains(e.target)) {
            closeSidebarProfileDropdown();
        }
    });
    document.addEventListener("keydown", (e) => {
        if (e.key === "Escape") {
            closeSidebarProfileDropdown();
        }
    });
}

let authMode = "login";
function showAuthModal(mode) {
    authMode = mode || "login";
    switchAuthTab(authMode);
    const modal = document.getElementById("authModal");
    if (modal) modal.style.display = "flex";
}

function closeAuthModal() {
    if (!currentAuthUser) return;
    const modal = document.getElementById("authModal");
    if (modal) modal.style.display = "none";
    const alertEl = document.getElementById("authAlert");
    if (alertEl) alertEl.style.display = "none";
}

function toggleAuthPasswordVisibility() {
    const pwdInput = document.getElementById("authPassword");
    if (!pwdInput) return;
    const isHidden = pwdInput.type === "password";
    pwdInput.type = isHidden ? "text" : "password";
}

let _robotWelcomeTimer = null;
let _robotWelcomeFadeTimer = null;
function showRobotWelcome(username) {
    const overlay = document.getElementById("robotWelcomeOverlay");
    const titleEl = document.getElementById("robotWelcomeTitle");
    if (!overlay) return;
    if (titleEl) {
        const cleanName = String(username || "Operator").trim() || "Operator";
        titleEl.textContent = `Welcome, ${cleanName}!`;
    }
    if (_robotWelcomeTimer) clearTimeout(_robotWelcomeTimer);
    if (_robotWelcomeFadeTimer) clearTimeout(_robotWelcomeFadeTimer);
    overlay.classList.remove("is-leaving");
    overlay.style.display = "flex";
    _robotWelcomeTimer = setTimeout(() => {
        dismissRobotWelcome();
    }, 2500);
}

function dismissRobotWelcome() {
    const overlay = document.getElementById("robotWelcomeOverlay");
    if (!overlay || overlay.style.display === "none") return;
    if (_robotWelcomeTimer) {
        clearTimeout(_robotWelcomeTimer);
        _robotWelcomeTimer = null;
    }
    overlay.classList.add("is-leaving");
    if (_robotWelcomeFadeTimer) clearTimeout(_robotWelcomeFadeTimer);
    _robotWelcomeFadeTimer = setTimeout(() => {
        overlay.style.display = "none";
        overlay.classList.remove("is-leaving");
    }, 380);
}

function handleAltLoginPlaceholder(provider) {
    const alertEl = document.getElementById("authAlert");
    if (alertEl) {
        alertEl.style.display = "block";
        alertEl.className = "auth-alert auth-alert-info";
        alertEl.textContent = `${provider} sign-in is coming soon (not configured yet). Please sign in with your Username and Password.`;
    }
    if (typeof showToast === "function") {
        showToast(`${provider} login is coming soon.`, "info");
    }
}

function switchAuthTab(mode) {
    authMode = mode;
    const tabLogin = document.getElementById("authTabLogin");
    const tabReg = document.getElementById("authTabRegister");
    const titleEl = document.getElementById("authModalTitle");
    const emailGrp = document.getElementById("authEmailGroup");
    const submitBtnText = document.getElementById("authSubmitBtnText");
    const submitBtn = document.getElementById("authSubmitBtn");
    const alertEl = document.getElementById("authAlert");
    if (alertEl) alertEl.style.display = "none";

    if (mode === "login") {
        if (tabLogin) tabLogin.classList.add("active");
        if (tabReg) tabReg.classList.remove("active");
        if (titleEl) titleEl.textContent = "GET STARTED";
        if (emailGrp) emailGrp.style.display = "none";
        if (submitBtnText) submitBtnText.textContent = "Sign In";
        else if (submitBtn) submitBtn.textContent = "Sign In";
    } else {
        if (tabReg) tabReg.classList.add("active");
        if (tabLogin) tabLogin.classList.remove("active");
        if (titleEl) titleEl.textContent = "CREATE ACCOUNT";
        if (emailGrp) emailGrp.style.display = "block";
        if (submitBtnText) submitBtnText.textContent = "Register";
        else if (submitBtn) submitBtn.textContent = "Register";
    }
}

async function handleAuthSubmit(e) {
    if (e) e.preventDefault();
    const alertEl = document.getElementById("authAlert");
    const usernameInput = document.getElementById("authUsername");
    const emailInput = document.getElementById("authEmail");
    const passwordInput = document.getElementById("authPassword");
    const submitBtn = document.getElementById("authSubmitBtn");
    const submitBtnText = document.getElementById("authSubmitBtnText");

    const username = usernameInput ? usernameInput.value.trim() : "";
    const email = emailInput ? emailInput.value.trim() : "";
    const password = passwordInput ? passwordInput.value : "";

    if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.classList.add("loading");
    }
    if (submitBtnText) {
        submitBtnText.textContent = authMode === "login" ? "Signing in..." : "Registering...";
    }

    // Pre-auth endpoints require a nonce:sig pre-auth CSRF token
    if (!currentCsrfToken || currentCsrfToken.indexOf(":") === -1) {
        await fetchPreAuthCsrf();
    }

    const endpoint = authMode === "login" ? "/api/auth/login" : "/api/auth/register";
    const payload = authMode === "login"
        ? { username, password }
        : (email ? { username, email, password } : { username, password });

    try {
        let res = null;
        let data = {};
        for (let attempt = 0; attempt < 2; attempt++) {
            if (!currentCsrfToken || currentCsrfToken.indexOf(":") === -1) {
                await fetchPreAuthCsrf();
            }
            res = await fetch(endpoint, {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRF-Token": currentCsrfToken
                },
                body: JSON.stringify(payload),
                _skip403Toast: attempt === 0
            });
            data = await res.json().catch(() => ({}));
            if (res.status === 403 && attempt === 0) {
                const msgLower = String(data.message || "").toLowerCase();
                if (!msgLower || msgLower.includes("csrf")) {
                    setCsrfToken("");
                    await fetchPreAuthCsrf();
                    continue;
                }
            }
            break;
        }
        if (res && res.ok && data.success) {
            if (data.csrf_token) {
                setCsrfToken(data.csrf_token);
            }
            if (authMode === "login") {
                currentAuthUser = data.user;
                updateAuthHeaderUI();
                closeAuthModal();
                showRobotWelcome(currentAuthUser.username);
                if (typeof showToast === "function") showToast("Welcome back, " + currentAuthUser.username, "success");
                if (metamaskAccount && typeof _syncWalletConnectToBackend === "function") {
                    await _syncWalletConnectToBackend(metamaskAccount, currentSelectedChainId);
                }
                if (typeof loadSettings === "function") await loadSettings();
                if (typeof restoreMetaMaskSession === "function") restoreMetaMaskSession(true);
                if (typeof fetchMarketData === "function") fetchMarketData();
                startPolling();
                if (typeof loadTrades === "function") loadTrades();
            } else {
                await fetchPreAuthCsrf();
                if (typeof showToast === "function") showToast("Registration successful! Please login.", "success");
                switchAuthTab("login");
                if (alertEl) {
                    alertEl.style.display = "block";
                    alertEl.className = "auth-alert auth-alert-success";
                    alertEl.textContent = "Registration successful! Sign in with your new account.";
                }
            }
        } else {
            if (res && res.status === 403) {
                await fetchPreAuthCsrf();
            }
            if (alertEl) {
                alertEl.style.display = "block";
                alertEl.className = "auth-alert auth-alert-error";
                alertEl.textContent = data.message || "Authentication failed.";
            }
        }
    } catch (err) {
        if (alertEl) {
            alertEl.style.display = "block";
            alertEl.className = "auth-alert auth-alert-error";
            alertEl.textContent = "Network error during authentication.";
        }
    } finally {
        if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.classList.remove("loading");
        }
        if (submitBtnText) {
            submitBtnText.textContent = authMode === "login" ? "Sign In" : "Register";
        }
    }
}

async function handleUserLogout() {
    try {
        await fetch("/api/auth/logout", {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "X-CSRF-Token": currentCsrfToken
            }
        });
    } catch (_) {}
    currentAuthUser = null;
    currentCsrfToken = "";
    updateAuthHeaderUI();
    await fetchPreAuthCsrf();
    if (typeof showToast === "function") showToast("Logged out successfully.", "info");
    showAuthModal("login");
}

async function handleUserLogoutAll() {
    try {
        await fetch("/api/auth/logout_all", {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "X-CSRF-Token": currentCsrfToken
            }
        });
    } catch (_) {}
    currentAuthUser = null;
    currentCsrfToken = "";
    updateAuthHeaderUI();
    await fetchPreAuthCsrf();
    if (typeof showToast === "function") showToast("All active sessions revoked.", "info");
    showAuthModal("login");
}

// Intercept window.fetch to attach CSRF tokens to state-changing requests and credentials: include
(function() {
    const _originalFetch = window.fetch;
    window.fetch = async function(resource, init) {
        init = init || {};
        init.credentials = init.credentials || "include";

        let url = "";
        let method = (init.method || "GET").toUpperCase();
        if (typeof resource === "string") {
            url = resource;
        } else if (resource && resource.url) {
            url = resource.url;
            method = (resource.method || method).toUpperCase();
        }

        if (url && (url.startsWith("/api/") || url.includes("/api/"))) {
            if (["POST", "PUT", "DELETE", "PATCH"].includes(method)) {
                const csrf = getCsrfToken();
                if (csrf) {
                    if (!init.headers) {
                        init.headers = {};
                    }
                    if (typeof Headers !== "undefined" && init.headers instanceof Headers) {
                        if (!init.headers.has("X-CSRF-Token")) {
                            init.headers.set("X-CSRF-Token", csrf);
                        }
                    } else if (typeof init.headers === "object") {
                        if (!init.headers["X-CSRF-Token"] && !init.headers["x-csrf-token"]) {
                            init.headers["X-CSRF-Token"] = csrf;
                        }
                    }
                }
            }
        }

        const response = await _originalFetch.call(this, resource, init);

        if (response.status === 401 && url.includes("/api/") && !url.includes("/api/auth/me") && !url.includes("/api/auth/csrf") && !url.includes("/api/auth/login") && !url.includes("/api/auth/register")) {
            currentAuthUser = null;
            setCsrfToken("");
            updateAuthHeaderUI();
            fetchPreAuthCsrf();
            const authModalEl = document.getElementById("authModal");
            const isAuthModalOpen = authModalEl && authModalEl.style.display === "flex";
            if (!isAuthModalOpen) {
                if (typeof showToast === "function") {
                    showToast("Authentication required. Please sign in.", "warning");
                }
                showAuthModal("login");
            }
        } else if (response.status === 403 && url.includes("/api/") && !init._skip403Toast) {
            try {
                const clone = response.clone();
                const errData = await clone.json().catch(() => null);
                if (errData && errData.message && typeof showToast === "function") {
                    showToast(`Forbidden (403): ${errData.message}`, "error");
                }
            } catch (_) {}
        } else if (response.status === 429 && url.includes("/api/")) {
            if (typeof showToast === "function") {
                showToast("Rate limit exceeded. Please wait before retrying.", "warning");
            }
        }

        return response;
    };
})();

// ============================================================
// CENTRALIZED MULTI-CHAIN SPECIFICATIONS & TOKEN REGISTRY
// Single Source of Truth for Global Selected-Chain State
// ============================================================

const SUPPORTED_CHAINS = {
    8453: {
        id: 8453,
        name: "Base L2 Mainnet",
        short: "Base L2",
        currency: "ETH",
        isTestnet: false,
        decimals: 18,
        explorer: "https://basescan.org",
        hex: "0x2105",
        rpcUrls: ["https://mainnet.base.org", "https://base-rpc.publicnode.com"],
        nativeCurrency: { name: "Ether", symbol: "ETH", decimals: 18 },
        defaultPair: "WETH/USDC",
        pairs: ["WETH/USDC", "WETH/USDT", "WETH/DAI"]
    },
    84532: {
        id: 84532,
        name: "Base Sepolia Testnet",
        short: "Base Sepolia",
        currency: "ETH",
        isTestnet: true,
        decimals: 18,
        explorer: "https://sepolia.basescan.org",
        hex: "0x14a34",
        rpcUrls: ["https://sepolia.base.org", "https://base-sepolia-rpc.publicnode.com"],
        nativeCurrency: { name: "Sepolia Ether", symbol: "ETH", decimals: 18 },
        defaultPair: "WETH/USDC",
        pairs: ["WETH/USDC", "WETH/USDT"]
    },
    137: {
        id: 137,
        name: "Polygon PoS",
        short: "Polygon",
        currency: "POL",
        isTestnet: false,
        decimals: 18,
        explorer: "https://polygonscan.com",
        hex: "0x89",
        rpcUrls: ["https://polygon-bor-rpc.publicnode.com", "https://polygon-rpc.com"],
        nativeCurrency: { name: "POL", symbol: "POL", decimals: 18 },
        defaultPair: "WETH/USDT",
        pairs: ["WETH/USDC", "WETH/USDT", "USDC/USDT"],
        dexes: ["Uniswap_V2", "SushiSwap_V2", "PancakeSwap_V2", "Swapr_V2", "ZyberSwap_V2", "Arbswap_V2", "ArbiDex_V2", "Elk_V2", "OreoSwap_V2", "DeltaSwap_V2"]
    },
    42161: {
        id: 42161,
        name: "Arbitrum One",
        short: "Arbitrum",
        currency: "ETH",
        isTestnet: false,
        decimals: 18,
        explorer: "https://arbiscan.io",
        hex: "0xa4b1",
        rpcUrls: ["https://arb1.arbitrum.io/rpc", "https://arbitrum-one-rpc.publicnode.com"],
        nativeCurrency: { name: "Ether", symbol: "ETH", decimals: 18 },
        defaultPair: "WETH/USDT",
        pairs: ["WETH/USDC", "WETH/USDT", "USDC/USDT", "ARB/USDC", "GMX/USDC", "PENDLE/USDC"],
        dexes: ["Uniswap_V2", "SushiSwap_V2", "PancakeSwap_V2", "PancakeSwap_V3", "Uniswap_V3", "Camelot_V3", "Swapr_V2", "ZyberSwap_V2", "Arbswap_V2", "ArbiDex_V2", "Elk_V2", "OreoSwap_V2", "DeltaSwap_V2"]
    },
    1: {
        id: 1,
        name: "Ethereum Mainnet",
        short: "Ethereum",
        currency: "ETH",
        isTestnet: false,
        decimals: 18,
        explorer: "https://etherscan.io",
        hex: "0x1",
        rpcUrls: ["https://eth.llamarpc.com"],
        nativeCurrency: { name: "Ether", symbol: "ETH", decimals: 18 },
        defaultPair: "WETH/USDT",
        pairs: ["WETH/USDT", "WETH/USDC", "WETH/DAI"]
    },
    11155111: {
        id: 11155111,
        name: "Sepolia Testnet",
        short: "SepoliaETH",
        currency: "SepoliaETH",
        isTestnet: true,
        decimals: 18,
        explorer: "https://sepolia.etherscan.io",
        hex: "0xaa36a7",
        rpcUrls: ["https://ethereum-sepolia-rpc.publicnode.com", "https://rpc.sepolia.org"],
        nativeCurrency: { name: "Sepolia Ether", symbol: "ETH", decimals: 18 },
        defaultPair: "WETH/USDC",
        pairs: ["WETH/USDC", "WETH/USDT"]
    }
};

const CLIENT_TOKEN_ADDRESSES = {
    8453: { // Base L2
        USDC: { address: "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", decimals: 6 },
        USDbC: { address: "0xd9aAEc86B65D86f6A7B5B1b0c42FFA531710b6CA", decimals: 6 },
        USDT: { address: "0xfde4C96c8593536E31F229EA8f37b2ADa2699bb2", decimals: 6 },
        DAI: { address: "0x50c5725949A6F0c72E6C4a641F24049A917DB0Cb", decimals: 18 },
        WETH: { address: "0x4200000000000000000000000000000000000006", decimals: 18 }
    },
    1: { // Ethereum Mainnet
        USDT: { address: "0xdAC17F958D2ee523a2206206994597C13D831ec7", decimals: 6 },
        USDC: { address: "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", decimals: 6 },
        DAI: { address: "0x6B175474E89094C44Da98b954EedeAC495271d0F", decimals: 18 },
        WBTC: { address: "0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599", decimals: 8 },
        WETH: { address: "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2", decimals: 18 }
    },
    42161: { // Arbitrum One
        USDC: { address: "0xaf88d065e77c8cC2239327C5EDb3A432268e5831", decimals: 6 },
        USDT: { address: "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9", decimals: 6 },
        WETH: { address: "0x82aF49447D8a07e3bd95BD0d56f35241523fBab1", decimals: 18 },
        ARB: { address: "0x912CE59144191C1204E64559FE8253a0e49E6548", decimals: 18 },
        GMX: { address: "0xfc5A1A6EB076a2C7aD06eD22C90d7E710E35ad0a", decimals: 18 },
        PENDLE: { address: "0x0c880f6761F1af8d9Aa9C466984b80DAb9a8c9e8", decimals: 18 }
    },
    137: { // Polygon PoS
        USDT: { address: "0xc2132D05D31c914a87C6611C10748AEb04B58e8F", decimals: 6 },
        USDC: { address: "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359", decimals: 6 },
        WETH: { address: "0x7ceB23fD6bC0adD59E62ac25578270cFf1b9f619", decimals: 18 }
    },
    11155111: { // Sepolia Testnet
        USDC: { address: "0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238", decimals: 6 },
        USDT: { address: "0xd077A400968890Eacc75cdc901F0356c943e4fDb", decimals: 6 },
        WETH: { address: "0x7b79995e5f793A07Bc00c21412e50Ecae098E7f9", decimals: 18 }
    },
    84532: { // Base Sepolia Testnet
        USDC: { address: "0x036CbD53842c5426634e7929541eC2318f3dCF7e", decimals: 6 },
        USDT: { address: "0x0a1E4fF477FF2099307c87c06Eb73CBeec0678Eb", decimals: 6 },
        WETH: { address: "0x4200000000000000000000000000000000000006", decimals: 18 }
    }
};

const CLIENT_ROUTER_ADDRESSES = {
    8453: { // Base L2
        Uniswap_V2: "0x4752ba5DBc23f44D87826276BF6Fd6b1C372aD24",
        SushiSwap_V2: "0x6BDED42c6DA8FBf0d2bA55B2fa120C5e0c8D7891"
    },
    1: { // Ethereum
        Uniswap_V2: "0x7a250d5630B4cF539739dF2C5dAcb4c659F2488D",
        SushiSwap_V2: "0xd9e1cE17f2641f24aE83637ab66a2cca9C378B9F"
    },
    42161: { // Arbitrum One
        Uniswap_V2: "0x4752ba5DBc23f44D87826276BF6Fd6b1C372aD24",
        SushiSwap_V2: "0x1b02dA8Cb0d097eB8D57A175b88c7D8b47997506",
        PancakeSwap_V2: "0x8cFe327CEc66d1C090Dd72bd0FF11d690C33a2Eb",
        PancakeSwap_V3: "0x1b81D678ffb9C0263b24A97847620C99d213eB14",
        Uniswap_V3: "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45",
        Camelot_V3: "0x1F721E2E82F6676FCE4eA07A5958cF098D339e18",
        Swapr_V2: "0x530476d5583724A89c8841eB6Da76E7Af4C0F17E",
        ZyberSwap_V2: "0x16e71B13fE6079B4312063F7E81F76d165Ad32Ad",
        Arbswap_V2: "0xD01319f4b65b79124549dE409D36F25e04B3e551",
        ArbiDex_V2: "0x7238FB45146BD8FcB2c463Dc119A53494be57Aac",
        Elk_V2: "0x0A2e5A3Dc2f74E5Bfaf0Bf90685A5A899f379Cb0",
        OreoSwap_V2: "0x38eEd6a71A4ddA9d7f776946e3cfa4ec43781AE6",
        DeltaSwap_V2: "0x5FbE219e88f6c6F214Ce6f5B1fcAa0294F31aE1b"
    },
    137: { // Polygon PoS
        Uniswap_V2: "0xa5E0829CaCEd8fFDD4De3c43696c57F7D7A678ff",
        QuickSwap: "0xa5E0829CaCEd8fFDD4De3c43696c57F7D7A678ff",
        SushiSwap_V2: "0x1b02dA8Cb0d097eB8D57A175b88c7D8b47997506"
    },
    11155111: { // Sepolia Testnet
        Uniswap_V2: "0xC532a74256D3Db42D0Bf7a0400fEFDbad7694008",
        SushiSwap_V2: "0xeaBcE3E74EF41FB40024a21Cc2ee2F5dDc615791"
    },
    84532: { // Base Sepolia Testnet
        Uniswap_V2: "0x1662c4ca803b6d5D42C85D552318B7625038923d"
    }
};

const CLIENT_FACTORY_ADDRESSES = {
    8453: {
        Uniswap_V2: "0x8909Dc15e40173Ff4699343b6eB8132c65e18eC6",
        SushiSwap_V2: "0x71524B4f93c58fcbF659783284E38825f0622859"
    },
    1: {
        Uniswap_V2: "0x5C69bEe701ef814a2B6a3EDD4B1652CB9cc5aA6f",
        SushiSwap_V2: "0xC0AEe478e3658e2610c5F7A4A2E1777cE9e4f2Ac"
    },
    42161: {
        Uniswap_V2: "0xf1D7CC64Fb4452F05c498126312eBE29f30Fbcf9",
        SushiSwap_V2: "0xc35DADB65012eC5796536bD9864eD8773aBc74C4",
        PancakeSwap_V2: "0x02a84c1b3BBD7401a5f7fa98a384EBC70bB5749E",
        Swapr_V2: "0x359F20Ad0F42D75a5077e65F30274cABe6f4F01a",
        ZyberSwap_V2: "0xaC2ee06A14c52570Ef3B9812Ed240BCe359772e7",
        Arbswap_V2: "0xd394E9CC20f43d2651293756F8D320668E850F1b",
        ArbiDex_V2: "0x1C6E968f2E6c9DEC61DB874E28589fd5CE3E1f2c",
        Elk_V2: "0xA59B2044EAFD15ee4deF138D410d764c9023E1F0",
        OreoSwap_V2: "0x20fAfD2B0Ba599416D75Eb54f48cda9812964f46",
        DeltaSwap_V2: "0xCb85E1222f715a81b8edaeB73b28182fa37cffA8"
    },
    137: {
        Uniswap_V2: "0x5757371414417b8C6CAad45bAeF941aBc7d3Ab32",
        SushiSwap_V2: "0xc35DADB65012eC5796536bD9864eD8773aBc74C4"
    },
    11155111: {
        Uniswap_V2: "0x7E0987E5b3a30e3f2828572Bb659A548460a3003",
        SushiSwap_V2: "0x734583f62Bb6ACe3c9bA9bd5A53143CA2Ce8C55A"
    },
    84532: {
        Uniswap_V2: "0xF62c03E08ada871A0bEb309762E260a7a6a880E6"
    }
};

const CLIENT_FACTORY_V2_ABI = [
    "function getPair(address tokenA, address tokenB) external view returns (address pair)"
];

let currentTab = "dashboard";
const savedCustomAmt = parseFloat(safeStorage.getItem("customTradeAmount"));
let selectedTradeAmount = !isNaN(savedCustomAmt) && savedCustomAmt > 0 ? savedCustomAmt : 5;
let latestMarketData = null;
let liveChart = null;
const MAX_SPREAD_HISTORY = 60;
const LIVE_SPREADS_POLL_INTERVAL_MS = 3000;
let _liveSpreadChartMode = "AUTO";
let _selectedLiveSpreadChartPair = "ARB/USDC";
let _latestLiveSpreadBestPair = "";
let _latestLiveSpreadsRows = [];
const _liveSpreadHistoryByPair = {};
const _liveSpreadThresholdByPair = {};

let currentChainEpoch = 0;
let currentPairEpoch = 0;
let currentSettingsVersion = 0;
const _pollAbortControllers = {
    market: null,
    liveSpreads: null,
    spreadLogs: null,
    multiPair: null,
    status: null,
    settings: null,
    unifiedQuote: null,
};
const _lastRenderedDomHtml = new WeakMap();
let _lastChartRenderSignature = "";
let _lastMarketPollAt = 0;

function _setDomHtmlIfChanged(el, html) {
    if (!el) return false;
    const nextHtml = String(html == null ? "" : html);
    if (_lastRenderedDomHtml.get(el) === nextHtml && el.innerHTML !== "") {
        return false;
    }
    el.innerHTML = nextHtml;
    _lastRenderedDomHtml.set(el, nextHtml);
    return true;
}

function _abortPollController(key) {
    const prev = _pollAbortControllers[key];
    if (prev) {
        try { prev.abort(); } catch (_e) {}
        _pollAbortControllers[key] = null;
    }
}

function _newPollController(key) {
    _abortPollController(key);
    const ctrl = (typeof AbortController !== "undefined") ? new AbortController() : null;
    _pollAbortControllers[key] = ctrl;
    return ctrl;
}

function bumpSettingsVersion(_reason = "") {
    currentSettingsVersion += 1;
    Object.keys(_pollAbortControllers).forEach(_abortPollController);
    return currentSettingsVersion;
}
let currentSelectedChainId = parseInt(safeStorage.getItem("userSelectedChainId") || "42161", 10);
if (isNaN(currentSelectedChainId) || !SUPPORTED_CHAINS[currentSelectedChainId]) currentSelectedChainId = 42161;
let currentSelectedSymbol = safeStorage.getItem("userSelectedSymbol") || "";
let currentPairMode = safeStorage.getItem("userPairMode") || (currentSelectedChainId === 42161 ? "auto" : "manual");
let currentSelectedRoute = (() => {
    try {
        const raw = safeStorage.getItem("userSelectedRoute");
        const parsed = raw ? JSON.parse(raw) : null;
        return (parsed && parsed.buy_dex && parsed.sell_dex) ? parsed : null;
    } catch (e) {
        return null;
    }
})();
let _urlSyncPendingSwitch = null;

function persistSelectedRouteToStorage(routeObj) {
    if (routeObj && routeObj.buy_dex && routeObj.sell_dex) {
        currentSelectedRoute = {
            token_pair: routeObj.token_pair || currentSelectedSymbol || "",
            buy_dex: routeObj.buy_dex,
            sell_dex: routeObj.sell_dex,
        };
        safeStorage.setItem("userSelectedRoute", JSON.stringify(currentSelectedRoute));
    } else {
        currentSelectedRoute = null;
        safeStorage.removeItem("userSelectedRoute");
    }
}

function getRouteSyncUrl(tabName) {
    const basePath = tabName === "dashboard" ? "/" : "/" + tabName;
    if (tabName !== "dashboard" && tabName !== "arbitrage") return basePath;
    const qs = new URLSearchParams();
    if (currentPairMode === "manual" && currentSelectedSymbol) {
        qs.set("pair", currentSelectedSymbol);
        if (currentSelectedRoute && currentSelectedRoute.buy_dex && currentSelectedRoute.sell_dex &&
            (!currentSelectedRoute.token_pair || currentSelectedRoute.token_pair === currentSelectedSymbol)) {
            qs.set("buy_dex", currentSelectedRoute.buy_dex);
            qs.set("sell_dex", currentSelectedRoute.sell_dex);
        }
    }
    const qStr = qs.toString();
    return qStr ? `${basePath}?${qStr}` : basePath;
}

function syncUrlWithActiveRoute(replaceOnly = true) {
    try {
        const nextUrl = getRouteSyncUrl(currentTab);
        if (replaceOnly) {
            window.history.replaceState({}, "", nextUrl);
        } else {
            window.history.pushState({}, "", nextUrl);
        }
    } catch (e) { /* Ignore in sandboxed contexts */ }
}

function restoreRouteAndConfigFromUrlAndStorage() {
    try {
        const qp = new URLSearchParams(window.location.search || "");
        const urlChain = parseInt(qp.get("chain_id") || "", 10);
        if (!isNaN(urlChain) && SUPPORTED_CHAINS[urlChain]) {
            currentSelectedChainId = urlChain;
            safeStorage.setItem("userSelectedChainId", String(urlChain));
        }
        const urlAmt = parseFloat(qp.get("amount") || qp.get("trade_amount") || "");
        if (!isNaN(urlAmt) && urlAmt > 0) {
            selectedTradeAmount = urlAmt;
            safeStorage.setItem("customTradeAmount", String(urlAmt));
        }
        const urlPair = String(qp.get("pair") || qp.get("symbol") || "").trim();
        const urlBuy = String(qp.get("buy_dex") || "").trim();
        const urlSell = String(qp.get("sell_dex") || "").trim();
        if (urlPair) {
            if (urlPair.toUpperCase() === "AUTO") {
                currentPairMode = "auto";
                safeStorage.setItem("userPairMode", "auto");
                persistSelectedRouteToStorage(null);
                _urlSyncPendingSwitch = { symbol: "AUTO", pair_mode: "auto", buy_dex: "", sell_dex: "" };
            } else {
                currentPairMode = "manual";
                currentSelectedSymbol = urlPair;
                safeStorage.setItem("userPairMode", "manual");
                safeStorage.setItem("userSelectedSymbol", urlPair);
                if (urlBuy && urlSell) {
                    persistSelectedRouteToStorage({ token_pair: urlPair, buy_dex: urlBuy, sell_dex: urlSell });
                } else {
                    persistSelectedRouteToStorage(null);
                }
                _urlSyncPendingSwitch = {
                    symbol: urlPair,
                    pair_mode: "manual",
                    buy_dex: urlBuy,
                    sell_dex: urlSell,
                };
            }
        }
    } catch (e) { /* Ignore malformed query params */ }
}

function populatePairSelectors(chainId, activeSym, pairMode) {
    const info = SUPPORTED_CHAINS[Number(chainId)] || SUPPORTED_CHAINS[42161] || SUPPORTED_CHAINS[8453];
    const pairs = Array.isArray(info.pairs) && info.pairs.length ? info.pairs : ["WETH/USDC", "WETH/USDT"];
    const sel = document.getElementById("headerPairSelect");
    if (!sel) return;
    const optsHtml = ['<option value="AUTO">⚡ Auto-Best (Live)</option>']
        .concat(pairs.map(p => `<option value="${p}">${p}</option>`))
        .join("");
    if (sel.innerHTML !== optsHtml) {
        sel.innerHTML = optsHtml;
    }
    const resolvedMode = pairMode || (Number(chainId) === 42161 ? "auto" : "manual");
    const targetVal = resolvedMode === "auto"
        ? "AUTO"
        : (pairs.includes(activeSym) ? activeSym : (info.defaultPair || pairs[0]));
    if (sel.value !== targetVal) {
        sel.value = targetVal;
    }
}

function getSelectedChain() {
    return SUPPORTED_CHAINS[currentSelectedChainId] || SUPPORTED_CHAINS[8453];
}

const DEX_COLOR_PALETTE = {
    Uniswap_V2: { border: "#00f2fe", bg: "rgba(0, 242, 254, 0.08)", gradient: "linear-gradient(90deg, #00f2fe, #0ea5e9)" },
    SushiSwap_V2: { border: "#00f59b", bg: "rgba(0, 245, 155, 0.08)", gradient: "linear-gradient(90deg, #00f59b, #10b981)" },
    PancakeSwap_V2: { border: "#facc15", bg: "rgba(250, 204, 21, 0.08)", gradient: "linear-gradient(90deg, #facc15, #eab308)" },
    PancakeSwap_V3: { border: "#f59e0b", bg: "rgba(245, 158, 11, 0.08)", gradient: "linear-gradient(90deg, #f59e0b, #d97706)" },
    Uniswap_V3: { border: "#ec4899", bg: "rgba(236, 72, 153, 0.08)", gradient: "linear-gradient(90deg, #ec4899, #be185d)" },
    Camelot_V3: { border: "#fb923c", bg: "rgba(251, 146, 60, 0.08)", gradient: "linear-gradient(90deg, #f97316, #ea580c)" },
    Swapr_V2: { border: "#c084fc", bg: "rgba(192, 132, 252, 0.08)", gradient: "linear-gradient(90deg, #c084fc, #9333ea)" },
    ZyberSwap_V2: { border: "#fb7185", bg: "rgba(251, 113, 133, 0.08)", gradient: "linear-gradient(90deg, #fb7185, #e11d48)" },
    Arbswap_V2: { border: "#38bdf8", bg: "rgba(56, 189, 248, 0.08)", gradient: "linear-gradient(90deg, #38bdf8, #2563eb)" },
    ArbiDex_V2: { border: "#fb923c", bg: "rgba(251, 146, 60, 0.08)", gradient: "linear-gradient(90deg, #fb923c, #ea580c)" },
    Elk_V2: { border: "#34d399", bg: "rgba(52, 211, 153, 0.08)", gradient: "linear-gradient(90deg, #34d399, #059669)" },
    OreoSwap_V2: { border: "#f472b6", bg: "rgba(244, 114, 182, 0.08)", gradient: "linear-gradient(90deg, #f472b6, #db2777)" },
    DeltaSwap_V2: { border: "#a3e635", bg: "rgba(163, 230, 53, 0.08)", gradient: "linear-gradient(90deg, #a3e635, #65a30d)" },
};
const FALLBACK_DEX_COLORS = [
    { border: "#00f2fe", bg: "rgba(0, 242, 254, 0.08)", gradient: "linear-gradient(90deg, #00f2fe, #0ea5e9)" },
    { border: "#00f59b", bg: "rgba(0, 245, 155, 0.08)", gradient: "linear-gradient(90deg, #00f59b, #10b981)" },
    { border: "#facc15", bg: "rgba(250, 204, 21, 0.08)", gradient: "linear-gradient(90deg, #facc15, #eab308)" },
    { border: "#c084fc", bg: "rgba(192, 132, 252, 0.08)", gradient: "linear-gradient(90deg, #c084fc, #9333ea)" },
    { border: "#fb7185", bg: "rgba(251, 113, 133, 0.08)", gradient: "linear-gradient(90deg, #fb7185, #e11d48)" },
    { border: "#38bdf8", bg: "rgba(56, 189, 248, 0.08)", gradient: "linear-gradient(90deg, #38bdf8, #2563eb)" },
    { border: "#fb923c", bg: "rgba(251, 146, 60, 0.08)", gradient: "linear-gradient(90deg, #fb923c, #ea580c)" },
    { border: "#34d399", bg: "rgba(52, 211, 153, 0.08)", gradient: "linear-gradient(90deg, #34d399, #059669)" },
    { border: "#f472b6", bg: "rgba(244, 114, 182, 0.08)", gradient: "linear-gradient(90deg, #f472b6, #db2777)" },
    { border: "#a3e635", bg: "rgba(163, 230, 53, 0.08)", gradient: "linear-gradient(90deg, #a3e635, #65a30d)" },
];
let lastChartPairKey = "";

function getDexStyle(dexName, idx = 0) {
    return DEX_COLOR_PALETTE[dexName] || FALLBACK_DEX_COLORS[idx % FALLBACK_DEX_COLORS.length];
}

function getChainDexOrder(chainId, extraKeys = []) {
    const info = SUPPORTED_CHAINS[Number(chainId)] || {};
    const routers = CLIENT_ROUTER_ADDRESSES[Number(chainId)] || {};
    const base = Array.isArray(info.dexes) && info.dexes.length ? info.dexes : Object.keys(routers);
    const merged = [...base];
    (extraKeys || []).forEach(k => {
        if (k && !merged.includes(k)) merged.push(k);
    });
    return merged;
}

function buildOrderedDexEntries(payload, data) {
    const prices = data?.prices || {};
    const reserves = data?.reserves || {};
    const dexPricesMap = payload?.dex_prices || data?.dex_prices || {};
    const keys = getChainDexOrder(
        currentSelectedChainId,
        [...Object.keys(dexPricesMap), ...Object.keys(prices), ...Object.keys(reserves)]
    );
    return keys
        .filter(dex => dexPricesMap[dex] || prices[dex] !== undefined || reserves[dex])
        .map(dex => {
            const dp = dexPricesMap[dex] || {};
            const r = reserves[dex] || {};
            const spot = Number(dp.spot_price !== undefined ? dp.spot_price : (prices[dex] || 0));
            const status = dp.status || (spot > 0 ? "ACTIVE" : "NO_POOL");
            return {
                dex,
                label: dp.label || dex.replace(/_/g, " "),
                status,
                available_pair: dp.available_pair || "",
                spot_price: spot,
                base_reserve: Number(dp.base_reserve !== undefined ? dp.base_reserve : (r.base_reserve || 0)),
                quote_reserve: Number(dp.quote_reserve !== undefined ? dp.quote_reserve : (r.quote_reserve || 0)),
                pool_address: dp.pool_address || r.pool_address || "",
                pool_liquidity: Number(dp.pool_liquidity !== undefined ? dp.pool_liquidity : (r.pool_liquidity || 0)),
                pool_base_reserve: Number(dp.pool_base_reserve !== undefined ? dp.pool_base_reserve : (r.pool_base_reserve || 0)),
                pool_quote_reserve: Number(dp.pool_quote_reserve !== undefined ? dp.pool_quote_reserve : (r.pool_quote_reserve || 0)),
                pool_tvl_usd: Number(dp.pool_tvl_usd !== undefined ? dp.pool_tvl_usd : (r.pool_tvl_usd || 0)),
                source: dp.source || r.source || "rpc",
                is_v3: Boolean(dp.is_v3 || dex.includes("_V3")),
                fee_pct: dp.fee_pct !== undefined ? Number(dp.fee_pct) : 0.30,
                fee_tier_bps: dp.fee_tier_bps !== undefined ? Number(dp.fee_tier_bps) : 3000,
                is_dynamic_fee: Boolean(dp.is_dynamic_fee || r.is_dynamic_fee || dex === "Camelot_V3"),
                fee_label: dp.fee_label || r.fee_label || "",
                na_reason: dp.na_reason || "",
                status_label: dp.status_label || status,
                execution_status: dp.execution_status || "EXECUTABLE",
                v3_adapter_configured: dp.v3_adapter_configured !== undefined ? Boolean(dp.v3_adapter_configured) : !dex.includes("_V3"),
            };
        });
}

function populateDexSelectors(chainId, dexEntries = [], buyDex = "", sellDex = "") {
    const buySel = document.getElementById("buyDexSelect");
    const sellSel = document.getElementById("sellDexSelect");
    if (!buySel || !sellSel) return;
    const entries = dexEntries.length
        ? dexEntries
        : getChainDexOrder(chainId).map(d => ({ dex: d, label: d.replace(/_/g, " "), status: "ACTIVE", available_pair: "" }));
    const fmtOpt = (e) => {
        const suffix = e.status === "ALT_PAIR" && e.available_pair
            ? ` (Alt: ${e.available_pair})`
            : (e.status === "NO_POOL" ? ` (${e.na_reason || "No pool"})` : "");
        return `<option value="${e.dex}">${e.label}${suffix}</option>`;
    };
    const buyHtml = ['<option value="">AUTO (Best Buy)</option>'].concat(entries.map(fmtOpt)).join("");
    const sellHtml = ['<option value="">AUTO (Best Sell)</option>'].concat(entries.map(fmtOpt)).join("");
    if (buySel.innerHTML !== buyHtml) buySel.innerHTML = buyHtml;
    if (sellSel.innerHTML !== sellHtml) sellSel.innerHTML = sellHtml;
    if (buySel.value !== (buyDex || "")) buySel.value = buyDex || "";
    if (sellSel.value !== (sellDex || "")) sellSel.value = sellDex || "";
}

function onDexRouteSelectChange() {
    const buyDex = (document.getElementById("buyDexSelect")?.value || "").trim();
    const sellDex = (document.getElementById("sellDexSelect")?.value || "").trim();
    const activePair = (currentPairMode === "auto"
        ? (latestMarketData?.best_route?.token_pair || currentSelectedSymbol)
        : currentSelectedSymbol) || getSelectedChain().defaultPair || "WETH/USDT";

    if (buyDex && sellDex && buyDex === sellDex) {
        showToast("Buy DEX and Sell DEX must be different exchanges.", "warning");
        return;
    }
    if (!buyDex && !sellDex) {
        quickSwitchPair(currentPairMode === "auto" ? "AUTO" : activePair, "", "");
        return;
    }
    if (buyDex && sellDex) {
        selectOpportunity(activePair, buyDex, sellDex);
    }
}

function invalidateAndResetChainUI(newChainId) {
    const chainIdNum = Number(newChainId);
    if (!SUPPORTED_CHAINS[chainIdNum]) return;

    currentChainEpoch++;
    currentPairEpoch++;
    currentSelectedChainId = chainIdNum;
    safeStorage.setItem("userSelectedChainId", chainIdNum);
    latestMarketData = null;

    const chainInfo = SUPPORTED_CHAINS[chainIdNum];
    const shortUpper = (chainInfo.short || chainInfo.name).toUpperCase();
    currentPairMode = (chainIdNum === 42161) ? "auto" : "manual";
    currentSelectedSymbol = chainInfo.defaultPair || (chainIdNum === 8453 || chainIdNum === 84532 ? "WETH/USDC" : "WETH/USDT");
    persistSelectedRouteToStorage(null);
    safeStorage.setItem("userPairMode", currentPairMode);
    safeStorage.setItem("userSelectedSymbol", currentSelectedSymbol);
    syncUrlWithActiveRoute(true);
    populatePairSelectors(chainIdNum, currentSelectedSymbol, currentPairMode);
    const topOppListEl = document.getElementById("topOpportunitiesList");
    if (topOppListEl) {
        topOppListEl.innerHTML = `<div style="font-size:11px; color:var(--text-muted);">Scanning ${chainInfo.name} opportunities...</div>`;
    }

    // 1. Invalidate live ticker prices & gas
    const tickerContainer = document.getElementById("dynamicDexTickers");
    const sym = chainInfo.defaultPair || (chainIdNum === 8453 || chainIdNum === 84532 ? "WETH/USDC" : "WETH/USDT");
    if (tickerContainer) {
        const dexNames = getChainDexOrder(chainIdNum);
        tickerContainer.innerHTML = dexNames.map((d, i) => {
            const st = getDexStyle(d, i);
            const idAttr = d === "Uniswap_V2" ? ' id="tickerUniswap"' : (d === "SushiSwap_V2" ? ' id="tickerSushiSwap"' : "");
            const lblAttr = d === "Uniswap_V2" ? ' id="tickerUniLabel"' : (d === "SushiSwap_V2" ? ' id="tickerSushiLabel"' : "");
            return `<div class="ticker-item"><span class="ticker-name"${lblAttr} style="color:${st.border};">${d.replace(/_/g, " ")} ${sym}</span><span class="ticker-val"${idAttr}>--</span></div>`;
        }).join("");
    }
    setText("tickerSpread", "Switching network...");
    setText("tickerGasPrice", "--");

    // 2. Invalidate Pools tab & Comparison matrix
    const poolsGrid = document.getElementById("dynamicPoolsGrid");
    if (poolsGrid) {
        poolsGrid.innerHTML = `<div style="color:var(--text-muted); font-size:12px; padding:15px;">Loading pools on ${chainInfo.name}...</div>`;
    }
    const matrixBody = document.getElementById("dexComparisonTableBody");
    if (matrixBody) {
        matrixBody.innerHTML = `<tr><td colspan="6" style="text-align:center; color:var(--text-muted); padding:20px;">Switching to ${chainInfo.name}...</td></tr>`;
    }
    const depthSummary = document.getElementById("depthRatioSummary");
    if (depthSummary) depthSummary.innerText = "Scanning pools...";
    populateDexSelectors(chainIdNum, [], "", "");

    // 3. Clear Live Spread chart history cleanly for new chain
    Object.keys(_liveSpreadHistoryByPair).forEach(k => delete _liveSpreadHistoryByPair[k]);
    if (liveChart) {
        liveChart.data.labels = [];
        liveChart.data.datasets = [];
        liveChart.update("none");
    }

    // 4. Invalidate Best DEX Route panel
    setText("oppBuyDex", "Scanning...");
    setText("oppBuyPrice", "$0.00");
    setText("oppSellDex", "Scanning...");
    setText("oppSellPrice", "$0.00");
    setText("oppSpread", "$0.00 (0.00%)");
    setText("oppNetProfit", "$0.00");
    setText("oppImpact", "0.00%");
    setText("oppGas", "$0.00");
    setText("flowInputToken", sym.split("/")[1] || "USDT");
    setText("flowOutputToken", sym.split("/")[1] || "USDT");
    setText("flowBridgeAsset", `${sym.split("/")[0] || "WETH"} BRIDGE`);
    setText("flowOutputProfit", "+$0.00 (+0.00%)");
    const oppBadge = document.getElementById("oppBadge");
    if (oppBadge) {
        oppBadge.innerText = "SCANNING";
        oppBadge.className = "badge badge-yellow";
    }
    const oppDiagReason = document.getElementById("oppDiagReason");
    if (oppDiagReason) {
        oppDiagReason.innerText = `Scanning liquidity pools on ${chainInfo.name}...`;
        oppDiagReason.style.color = "var(--text-secondary)";
    }
    const oppDiagBadge = document.getElementById("oppDiagBadge");
    if (oppDiagBadge) {
        oppDiagBadge.innerText = "SWITCHING";
        oppDiagBadge.className = "badge badge-blue";
    }
    const bestRouteTimestamp = document.getElementById("bestRouteTimestamp");
    if (bestRouteTimestamp) bestRouteTimestamp.innerText = "";

    // 5. Invalidate Multi-Pair Heatmap grid
    const grid = document.getElementById("multiPairGrid");
    if (grid) {
        grid.innerHTML = `<div id="multiPairPlaceholder" style="color:var(--text-muted); font-size:12px; padding:15px;">Scanning ${chainInfo.name} pairs...</div>`;
    }

    // 6. Invalidate wallet balances
    clientWalletBalances = { eth: 0, weth: 0, usdt: 0, usdc: 0, usdbc: 0, usdc_e: 0, updated: 0 };
    setText("kpiBalance", "--");
    setText("balETH", "--");
    setText("balETHusd", "--");
    setText("balWETH", "--");
    setText("balWETHusd", "--");
    setText("wrapCardEthBal", "--");
    setText("wrapCardWethBal", "--");
    setText("balUSDT", "--");
    setText("balUSDC", "--");
    refreshWethAllowanceBadge(chainIdNum);

    // Invalidate KPI Engine Status immediately
    setText("kpiStatus", "SWITCHING");
    setText("kpiStatusSub", `Switching to ${chainInfo.name}...`);
    const kpiStatusResetEl = document.getElementById("kpiStatus");
    if (kpiStatusResetEl) kpiStatusResetEl.className = "value text-blue";

    // 7. Update all prominent visual badges, labels, and modal pipeline steps
    setText("globalNetworkText", `NETWORK: ${shortUpper}`);
    setText("heatmapChainLabel", `(${chainInfo.short || chainInfo.name})`);
    setText("bestRouteChainBadge", shortUpper);
    setText("bestRouteChainName", chainInfo.name);
    setText("networkSpeedLabel", `${chainInfo.short} Speed`);
    setText("stepPill4Name", chainInfo.short || chainInfo.name);
    setText("execModalSub", `Invoking ${chainInfo.name} Smart Router via Web3 RPC`);

    if (chainIdNum === 137) {
        setText("networkSpeedVal", "⚡ ~2.1s Block");
        setText("networkFeeLabel", "Avg POL Fee");
        setText("networkFeeVal", "< 0.01 POL");
        setText("balUSDCsub", "Polygon Secondary Liquidity");
        setText("balUSDTsub", "Polygon Primary Liquidity");
    } else if (chainIdNum === 42161) {
        setText("networkSpeedVal", "⚡ ~0.25s Block");
        setText("networkFeeLabel", "Avg Nitro Fee");
        setText("networkFeeVal", "< $0.01");
        setText("balUSDCsub", "Arbitrum Primary Liquidity");
        setText("balUSDTsub", "Arbitrum Active Inventory");
    } else if (chainIdNum === 1) {
        setText("networkSpeedVal", "⚡ ~12.0s Block");
        setText("networkFeeLabel", "Avg Gas Fee");
        setText("networkFeeVal", "~$1.50");
        setText("balUSDCsub", "Ethereum Primary Liquidity");
        setText("balUSDTsub", "Ethereum Active Inventory");
    } else if (chainIdNum === 11155111) {
        setText("networkSpeedVal", "⚡ ~12.0s Block");
        setText("networkFeeLabel", "Sepolia Faucet");
        setText("networkFeeVal", "Free (0.00)");
        setText("balUSDCsub", "Sepolia Test Token");
        setText("balUSDTsub", "Sepolia Primary Liquidity");
    } else if (chainIdNum === 84532) {
        setText("networkSpeedVal", "⚡ ~2.0s Block");
        setText("networkFeeLabel", "Avg Testnet Fee");
        setText("networkFeeVal", "Free (0.00)");
        setText("balUSDCsub", "Base Sepolia Primary");
        setText("balUSDTsub", "Base Sepolia Secondary");
    } else {
        setText("networkSpeedVal", "⚡ ~2.0s Block");
        setText("networkFeeLabel", "Avg L2 Fee");
        setText("networkFeeVal", "< $0.001");
        setText("balUSDCsub", "Base L2 Primary Liquidity");
        setText("balUSDTsub", "Active Arbitrage Inventory");
    }

    // 8. Update network selector cards & dropdowns
    if (typeof updateNetworkCardsVisual === "function") {
        updateNetworkCardsVisual(chainIdNum);
    }

    // 9. Cancel any in-progress transaction modal
    if (typeof closeExecModal === "function") {
        closeExecModal();
    }

    // 10. Revalidate MetaMask wallet reconciliation
    if (metamaskAccount && typeof updateWalletUIConnected === "function") {
        updateWalletUIConnected(metamaskAccount, metamaskChainId);
    }
}

// Token Flow Display Helpers (Buy -> Bridge -> Sell -> Profit Token)
function getPairTokens(pairStr) {
    const raw = String(pairStr || (typeof currentSelectedSymbol !== "undefined" ? currentSelectedSymbol : "") || "WETH/USDC").trim();
    if (raw.includes("/")) {
        const parts = raw.split("/");
        return { base: (parts[0] || "WETH").trim(), quote: (parts[1] || "USDC").trim() };
    }
    return { base: "WETH", quote: "USDC" };
}

function formatTokenFlow(pairStr, compact = false) {
    const { base, quote } = getPairTokens(pairStr);
    return compact
        ? `Buy: ${quote}→${base} | Sell: ${base}→${quote} | Profit: ${quote}`
        : `${quote} → ${base} → ${quote}`;
}

function formatSignedNetWithToken(netVal, pairStr, decimals = 4) {
    const num = Number(netVal || 0);
    const sign = num >= 0 ? "+" : "-";
    const { quote } = getPairTokens(pairStr);
    return `${sign}$${Math.abs(num).toFixed(decimals)} ${quote}`;
}

function updateAtomicRoutePreviewBoxes(routeObj, pairStr) {
    const effectivePair = pairStr || routeObj?.token_pair || routeObj?.pair || (typeof currentSelectedSymbol !== "undefined" ? currentSelectedSymbol : "") || "WETH/USDC";
    const { base, quote } = getPairTokens(effectivePair);
    const buyDex = String(routeObj?.buy_dex || "Uniswap_V3").replace(/_/g, " ");
    const sellDex = String(routeObj?.sell_dex || "Camelot_V3").replace(/_/g, " ");
    const netVal = routeObj?.net_profit_usdt;
    const profitTop = (netVal !== undefined && netVal !== null && Number.isFinite(Number(netVal)))
        ? `${Number(netVal) >= 0 ? "+" : "-"}$${Math.abs(Number(netVal)).toFixed(4)} ${quote}`
        : `+${quote}`;

    const sets = [
        ["authFlowBuyToken", quote],
        ["authFlowBuySub", `Buy Leg • ${buyDex}`],
        ["authFlowBridgeToken", base],
        ["authFlowBridgeSub", `Bridge • ${sellDex}`],
        ["authFlowProfitToken", quote],
        ["authFlowProfitSub", `Sell • ${sellDex}`],
        ["dashFlowBuyToken", quote],
        ["dashFlowBuySub", `Buy Leg • ${buyDex}`],
        ["dashFlowBridgeToken", base],
        ["dashFlowBridgeSub", `Bridge • ${sellDex}`],
        ["dashFlowProfitToken", profitTop],
    ];
    sets.forEach(([id, val]) => {
        const el = document.getElementById(id);
        if (el && el.textContent !== val) el.textContent = val;
    });

    const isNeg = (netVal !== undefined && netVal !== null && Number.isFinite(Number(netVal)) && Number(netVal) < 0);
    const dashBox = document.getElementById("dashFlowProfitBox");
    if (dashBox) dashBox.classList.toggle("is-negative", isNeg);
}

// Web Audio API State & Synthesizer (Subtle Trading-Terminal Alerts)
let terminalAudioCtx = null;
let terminalSoundEnabled = safeStorage.getItem("terminalSoundEnabled") !== "false";
let lastChimedRoute = "";
let lastChimeTime = 0;
const POSITIVE_ALERT_COOLDOWN_MS = 12000;

function initTerminalAudio() {
    updateAudioButtonUI();
    const unlockAudio = () => {
        if (!terminalAudioCtx) {
            try {
                const AudioContextClass = window.AudioContext || window.webkitAudioContext;
                if (AudioContextClass) terminalAudioCtx = new AudioContextClass();
            } catch (e) {}
        }
        if (terminalAudioCtx && terminalAudioCtx.state === "suspended") {
            terminalAudioCtx.resume().catch(() => {});
        }
    };
    window.addEventListener("pointerdown", unlockAudio, { once: true });
    window.addEventListener("keydown", unlockAudio, { once: true });
    window.addEventListener("click", unlockAudio, { once: true });
}

function playPositiveSpreadChime(routeKey = "") {
    if (!terminalSoundEnabled) return;
    const nowMs = Date.now();
    if (nowMs - lastChimeTime < POSITIVE_ALERT_COOLDOWN_MS) return;
    lastChimeTime = nowMs;
    if (routeKey) lastChimedRoute = routeKey;
    playTerminalSound("profitable");
}

function toggleTerminalAudio() {
    terminalSoundEnabled = !terminalSoundEnabled;
    safeStorage.setItem("terminalSoundEnabled", terminalSoundEnabled ? "true" : "false");
    updateAudioButtonUI();
    if (terminalSoundEnabled) {
        playTerminalSound("test");
        showToast("🔊 Audio Alerts Enabled", "info");
    } else {
        showToast("🔇 Audio Alerts Muted", "info");
    }
}

function updateAudioButtonUI() {
    const btn = document.getElementById("btnSoundToggle");
    if (btn) {
        if (terminalSoundEnabled) {
            btn.innerHTML = `<span style="font-size:12px;">🔊</span> <span id="soundToggleLabel" style="font-size:11px; font-weight:700;">Sound ON</span>`;
            btn.className = "sound-toggle-pill sound-active";
            btn.setAttribute("aria-pressed", "true");
        } else {
            btn.innerHTML = `<span style="font-size:12px;">🔇</span> <span id="soundToggleLabel" style="font-size:11px; font-weight:700;">Muted</span>`;
            btn.className = "sound-toggle-pill sound-muted";
            btn.setAttribute("aria-pressed", "false");
        }
    }
}

function _playTone(ctx, { freq, endFreq = null, type = "sine", startOffset = 0, duration = 0.16, peakGain = 0.04 }) {
    const t0 = ctx.currentTime + startOffset;
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = type;
    osc.frequency.setValueAtTime(freq, t0);
    if (endFreq && endFreq !== freq) {
        osc.frequency.exponentialRampToValueAtTime(endFreq, t0 + duration);
    }
    gain.gain.setValueAtTime(0.0001, t0);
    gain.gain.linearRampToValueAtTime(peakGain, t0 + 0.015);
    gain.gain.exponentialRampToValueAtTime(0.0001, t0 + duration);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start(t0);
    osc.stop(t0 + duration + 0.01);
}

function playTerminalSound(type) {
    if (!terminalSoundEnabled) return;
    try {
        const AudioContextClass = window.AudioContext || window.webkitAudioContext;
        if (!AudioContextClass) return;
        if (!terminalAudioCtx) {
            terminalAudioCtx = new AudioContextClass();
        }
        if (terminalAudioCtx.state === "suspended") {
            terminalAudioCtx.resume().catch(() => {});
        }
        if (type === "opp" || type === "profitable") {
            // Soft, clean two-note ascending chime (C5 -> E5)
            _playTone(terminalAudioCtx, { freq: 523.25, type: "sine", startOffset: 0.00, duration: 0.14, peakGain: 0.038 });
            _playTone(terminalAudioCtx, { freq: 659.25, type: "sine", startOffset: 0.11, duration: 0.22, peakGain: 0.042 });
        } else if (type === "trade_success") {
            // Crisp harmonic confirmation chord (C5 -> E5 -> G5)
            _playTone(terminalAudioCtx, { freq: 523.25, type: "sine", startOffset: 0.00, duration: 0.16, peakGain: 0.042 });
            _playTone(terminalAudioCtx, { freq: 659.25, type: "sine", startOffset: 0.07, duration: 0.20, peakGain: 0.045 });
            _playTone(terminalAudioCtx, { freq: 783.99, type: "triangle", startOffset: 0.14, duration: 0.30, peakGain: 0.038 });
        } else if (type === "alert" || type === "error") {
            // Subtle low muted tone (short, non-harsh)
            _playTone(terminalAudioCtx, { freq: 220.0, endFreq: 174.61, type: "triangle", startOffset: 0.00, duration: 0.18, peakGain: 0.04 });
        } else {
            // Soft mute-toggle confirmation ping
            _playTone(terminalAudioCtx, { freq: 659.25, type: "sine", startOffset: 0.00, duration: 0.11, peakGain: 0.032 });
        }
    } catch (e) {
        console.warn("WebAudio synthesis notice:", e);
    }
}

// ============================================================
// INITIALIZATION
// ============================================================

function resolveEffectiveTheme(pref) {
    const p = String(pref || "default").toLowerCase();
    if (p === "light" || p === "dark") return p;
    try {
        if (window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches) {
            return "light";
        }
    } catch (_) {}
    return "dark";
}

function syncThemeButtonsUI(pref) {
    const activePref = String(pref || document.documentElement.dataset.themePref || "default").toLowerCase();
    document.querySelectorAll(".theme-seg-btn[data-theme-option]").forEach((btn) => {
        const opt = String(btn.getAttribute("data-theme-option") || "").toLowerCase();
        btn.classList.toggle("active", opt === activePref);
    });
}

function getChartThemeColors() {
    const isLight = (document.documentElement.dataset.theme === "light");
    return isLight
        ? {
            legend: "#334155",
            tickX: "#475569",
            tickY: "#334155",
            grid: "rgba(15, 23, 42, 0.08)",
            border: "rgba(15, 23, 42, 0.16)",
        }
        : {
            legend: "#cbd5e1",
            tickX: "#64748b",
            tickY: "#94a3b8",
            grid: "rgba(56, 189, 248, 0.06)",
            border: "rgba(56, 189, 248, 0.15)",
        };
}

function applyChartTheme() {
    if (!liveChart || !liveChart.options) return;
    const tc = getChartThemeColors();
    if (liveChart.options.plugins?.legend?.labels) {
        liveChart.options.plugins.legend.labels.color = tc.legend;
    }
    if (liveChart.options.scales?.x) {
        if (liveChart.options.scales.x.grid) {
            liveChart.options.scales.x.grid.color = tc.grid;
            liveChart.options.scales.x.grid.borderColor = tc.border;
        }
        if (liveChart.options.scales.x.ticks) liveChart.options.scales.x.ticks.color = tc.tickX;
    }
    if (liveChart.options.scales?.y) {
        if (liveChart.options.scales.y.grid) {
            liveChart.options.scales.y.grid.color = tc.grid;
            liveChart.options.scales.y.grid.borderColor = tc.border;
        }
        if (liveChart.options.scales.y.ticks) liveChart.options.scales.y.ticks.color = tc.tickY;
    }
    try { liveChart.update("none"); } catch (_) {}
}

function setAppTheme(pref, persist = true) {
    const normalized = (pref === "light" || pref === "dark") ? pref : "default";
    const resolved = resolveEffectiveTheme(normalized);
    document.documentElement.dataset.themePref = normalized;
    document.documentElement.dataset.theme = resolved;
    if (persist) {
        safeStorage.setItem("arbipulse_theme", normalized);
    }
    syncThemeButtonsUI(normalized);
    applyChartTheme();
}

(function initThemeSwitcher() {
    const saved = safeStorage.getItem("arbipulse_theme") || document.documentElement.dataset.themePref || "default";
    setAppTheme(saved, false);
    try {
        if (window.matchMedia) {
            const mq = window.matchMedia("(prefers-color-scheme: dark)");
            const onSysChange = () => {
                const curPref = safeStorage.getItem("arbipulse_theme") || document.documentElement.dataset.themePref || "default";
                if (curPref === "default") {
                    setAppTheme("default", false);
                }
            };
            if (typeof mq.addEventListener === "function") {
                mq.addEventListener("change", onSysChange);
            } else if (typeof mq.addListener === "function") {
                mq.addListener(onSysChange);
            }
        }
    } catch (_) {}
})();

document.addEventListener("DOMContentLoaded", () => {
    syncThemeButtonsUI(safeStorage.getItem("arbipulse_theme") || document.documentElement.dataset.themePref || "default");
    restoreRouteAndConfigFromUrlAndStorage();
    initChart();
    initTerminalAudio();
    handleInitialRoute();
    startClock();
    setValue("headerChainSelect", currentSelectedChainId);
    populatePairSelectors(currentSelectedChainId, currentSelectedSymbol, currentPairMode);
    populateDexSelectors(
        currentSelectedChainId,
        [],
        currentSelectedRoute?.buy_dex || "",
        currentSelectedRoute?.sell_dex || ""
    );

    // Synchronize custom trade input, slippage, and auto-trade from persisted localStorage
    const customInp = document.getElementById("customTradeInput");
    if (customInp) {
        if (!isNaN(selectedTradeAmount) && selectedTradeAmount > 0) {
            customInp.value = selectedTradeAmount;
        } else if (parseFloat(customInp.value) > 0) {
            selectedTradeAmount = parseFloat(customInp.value);
        }
    }
    const savedSlip = parseFloat(safeStorage.getItem("userSlippagePct"));
    if (!isNaN(savedSlip) && savedSlip > 0) {
        const cfgSlip = document.getElementById("cfgSlippage");
        if (cfgSlip) cfgSlip.value = savedSlip;
        const lbl = document.getElementById("dashSlippageLabel");
        if (lbl) lbl.innerText = `${savedSlip}% ${savedSlip <= 0.5 ? "(Safe)" : "(Aggressive)"}`;
    }
    const savedAuto = safeStorage.getItem("userAutoTrade");
    if (savedAuto !== null) {
        const hdrAuto = document.getElementById("headerAutoTradeToggle");
        if (hdrAuto) hdrAuto.checked = (savedAuto === "true");
    }
    if (typeof fetchUnifiedArbitrageQuote === "function") {
        fetchUnifiedArbitrageQuote(true);
    }
    if (typeof fetchLiveSpreads === "function") {
        fetchLiveSpreads(true);
    }

    initMetaMask();

    fetchPreAuthCsrf()
        .then(() => checkCurrentUserSession())
        .then(async (user) => {
            if (user) {
                if (_urlSyncPendingSwitch) {
                    try {
                        await fetch("/api/pair/switch", {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({
                                symbol: _urlSyncPendingSwitch.symbol,
                                pair_mode: _urlSyncPendingSwitch.pair_mode,
                                chain_id: currentSelectedChainId,
                                buy_dex: _urlSyncPendingSwitch.buy_dex || "",
                                sell_dex: _urlSyncPendingSwitch.sell_dex || "",
                            }),
                        });
                    } catch (e) { /* non-fatal */ }
                    _urlSyncPendingSwitch = null;
                }
                if (typeof loadSettings === "function") await loadSettings();
                if (typeof restoreMetaMaskSession === "function") restoreMetaMaskSession(true);
                if (typeof fetchMarketData === "function") fetchMarketData(true);
                if (typeof fetchMultiPairData === "function") fetchMultiPairData(true);
                if (typeof fetchLiveSpreads === "function") fetchLiveSpreads(true);
                if (typeof fetchUnifiedArbitrageQuote === "function") fetchUnifiedArbitrageQuote(true);
                startPolling();
                loadTrades();
            } else {
                showAuthModal("login");
            }
        });
});

// Close wallet dropdown when clicking anywhere outside
document.addEventListener("click", (e) => {
    const container = document.getElementById("headerWalletContainer");
    const menu = document.getElementById("walletDropdownMenu");
    if (menu && menu.style.display !== "none" && container && !container.contains(e.target)) {
        menu.style.display = "none";
    }
});

function handleInitialRoute() {
    const path = window.location.pathname.replace("/", "") || "dashboard";
    const validTabs = ["dashboard", "prices", "arbitrage", "trades", "spread-logs", "settings"];
    const target = validTabs.includes(path) ? path : "dashboard";
    switchTab(null, target);
}

function openMobileSidebar() {
    const sb = document.getElementById("appSidebar");
    const bd = document.getElementById("mobileSidebarBackdrop");
    if (sb) sb.classList.add("mobile-open");
    if (bd) bd.classList.add("active");
    if (document.body) document.body.style.overflow = "hidden";
}

function closeMobileSidebar() {
    const sb = document.getElementById("appSidebar");
    const bd = document.getElementById("mobileSidebarBackdrop");
    if (sb) sb.classList.remove("mobile-open");
    if (bd) bd.classList.remove("active");
    if (document.body) document.body.style.overflow = "";
}

function toggleMobileSidebar() {
    const sb = document.getElementById("appSidebar");
    if (sb && sb.classList.contains("mobile-open")) {
        closeMobileSidebar();
    } else {
        openMobileSidebar();
    }
}

function onMobileWalletBadgeClick() {
    if (metamaskAccount) {
        if (typeof toggleWalletDropdown === "function") toggleWalletDropdown();
    } else if (typeof connectMetaMask === "function") {
        connectMetaMask();
    }
}

function switchTab(event, tabName) {
    if (event) event.preventDefault();
    closeMobileSidebar();
    currentTab = tabName;

    // Update URL without page reload while preserving synced pair/route state
    try {
        window.history.pushState({}, "", getRouteSyncUrl(tabName));
    } catch (e) {
        const newPath = tabName === "dashboard" ? "/" : "/" + tabName;
        window.history.pushState({}, "", newPath);
    }

    // Update nav links
    document.querySelectorAll(".sidebar nav a").forEach(el => el.classList.remove("active"));
    const activeNav = document.getElementById("nav-" + tabName);
    if (activeNav) activeNav.classList.add("active");

    // Update tab contents
    document.querySelectorAll(".tab-content").forEach(el => el.classList.remove("active"));
    const activeContent = document.getElementById("tab-" + tabName);
    if (activeContent) activeContent.classList.add("active");

    // Update header titles
    const titles = {
        dashboard: { title: "ArbiPulse — Arbitrum L2 Terminal", sub: "100% Decentralized On-Chain Arbitrage Monitor (Multi-DEX Real-Time Scanner)" },
        prices: { title: "DEX Pools & Liquidity Reserves", sub: "Live On-Chain Constant-Product Pool Reserves via Web3 JSON-RPC" },
        arbitrage: { title: "DEX-to-DEX Atomic Execution", sub: "Atomic Multi-Hop Arbitrage Execution via DexArbitrage.sol" },
        trades: { title: "Trade History", sub: "Immutable Execution History, Transaction Hashes, and Gas Receipts" },
        "spread-logs": { title: "24/7 Max Spread Logs", sub: "Rolling 86,400 One-Second Peak Spread Snapshots Across Arbitrum V3 Pairs" },
        settings: { title: "Web3 & Protocol Settings", sub: "Blockchain JSON-RPC Endpoints, Non-Custodial Wallet, and Execution Controls" },
    };
    if (titles[tabName]) {
        const pageTitleEl = document.getElementById("pageTitle");
        if (pageTitleEl) pageTitleEl.innerText = titles[tabName].title;
        const pageSubEl = document.getElementById("pageSubtitle");
        if (pageSubEl) pageSubEl.innerText = titles[tabName].sub;
    }

    if (tabName === "arbitrage") {
        if (typeof fetchUnifiedArbitrageQuote === "function") fetchUnifiedArbitrageQuote(true);
        if (typeof fetchMarketData === "function") fetchMarketData(true);
    }
    if (tabName === "dashboard" || tabName === "prices") {
        if (typeof fetchMultiPairData === "function") fetchMultiPairData(true);
    }
    if (tabName === "dashboard" && typeof fetchLiveSpreads === "function") {
        fetchLiveSpreads(true);
    }
    if (tabName === "trades") {
        loadTrades();
        loadExecutionLogs();
    }
    if (tabName === "spread-logs" && typeof startSpreadLogsPolling === "function") {
        startSpreadLogsPolling();
    } else if (typeof stopSpreadLogsPolling === "function") {
        stopSpreadLogsPolling();
    }
    if (tabName === "settings") {
        loadSettings();
    } else if (typeof maskAllSettingsFields === "function") {
        maskAllSettingsFields();
    }
}

function startClock() {
    function updateTime() {
        const el = document.getElementById("time");
        if (el) el.innerText = AppTime.formatTime();
    }
    fetch("/api/health", { cache: "no-store" })
        .then(r => r.json())
        .then(j => { AppTime.syncFromPayload(j); updateTime(); })
        .catch(() => {});
    updateTime();
    setInterval(updateTime, 1000);
}

// ============================================================
// CHART.JS INITIALIZATION (SINGLE LIVE SPREAD TREND CHART)
// ============================================================

const LIVE_SPREAD_PROFIT_TARGET_PCT = 0.33;
let _userMinProfitUsdt = 0.0003;
let _userMinNetProfitPct = 0.003;
let _latestLiveMinProfitUsdt = null;

function computeRequiredNetProfitUsdt(tradeAmount, minProfitAbs = null, minProfitPct = null) {
    const amt = Math.max(0.0, Number(tradeAmount ?? (typeof selectedTradeAmount !== "undefined" ? selectedTradeAmount : 5.0)) || 0.0);
    const absFloor = Math.max(0.0003, Number(minProfitAbs ?? _userMinProfitUsdt ?? 0.0003) || 0.0003);
    const pctMargin = Math.max(0.0, Number(minProfitPct ?? _userMinNetProfitPct ?? 0.003) || 0.0);
    return Number(Math.max(absFloor, amt * (pctMargin / 100.0)).toFixed(6));
}

function getLiveSpreadThresholdPct(pairKey) {
    const pk = String(pairKey || "").trim();
    if (pk && Number(_liveSpreadThresholdByPair[pk]) > 0) {
        return Number(_liveSpreadThresholdByPair[pk]);
    }
    if (pk && Array.isArray(_latestLiveSpreadsRows)) {
        const matchRow = _latestLiveSpreadsRows.find(r => String(r.pair || "").trim() === pk);
        if (matchRow && Number(matchRow.break_even_pct) > 0) {
            const val = Number(matchRow.break_even_pct);
            _liveSpreadThresholdByPair[pk] = val;
            return val;
        }
    }
    const br = latestMarketData && latestMarketData.best_route;
    if (br && (!pk || br.token_pair === pk || latestMarketData.token_pair === pk)) {
        if (Number(br.break_even_pct) > 0) {
            return Number(br.break_even_pct);
        }
        const amtIn = Number(br.amount_in || selectedTradeAmount || 5.0);
        const gasCost = Number(br.gas_cost_usdt || 0);
        const dexFees = Number(br.dex_fees_usdt || 0);
        if (amtIn > 0 && (gasCost > 0 || dexFees > 0)) {
            const liveMin = computeRequiredNetProfitUsdt(amtIn);
            return Number((((dexFees + gasCost + liveMin) / amtIn) * 100.0).toFixed(4));
        }
    }
    return LIVE_SPREAD_PROFIT_TARGET_PCT;
}

function updateLiveSpreadChartThresholdLabel(pairKey) {
    const thPct = getLiveSpreadThresholdPct(pairKey);
    const lbl = document.getElementById("liveSpreadChartThresholdLabel");
    if (lbl) {
        lbl.innerText = `${thPct.toFixed(4)}%`;
    }
    return thPct;
}

function onLiveSpreadChartPairChange(pairVal) {
    const rawVal = String(pairVal || "AUTO").trim() || "AUTO";
    if (rawVal.toUpperCase() === "AUTO") {
        _liveSpreadChartMode = "AUTO";
        _selectedLiveSpreadChartPair = _latestLiveSpreadBestPair || currentSelectedSymbol || "ARB/USDC";
        quickSwitchPair("AUTO");
    } else {
        _liveSpreadChartMode = rawVal;
        _selectedLiveSpreadChartPair = rawVal;
        quickSwitchPair(rawVal);
    }
    syncActivePairIndicators();
    renderLiveSpreadsTable();
    renderLiveSpreadChart();
    const pts = _liveSpreadHistoryByPair[_selectedLiveSpreadChartPair] || [];
    if ((!pts.length || !(_liveSpreadThresholdByPair[_selectedLiveSpreadChartPair] > 0)) && typeof fetchLiveSpreads === "function") {
        fetchLiveSpreads(true);
    }
}

function syncActivePairIndicators() {
    const isAutoGlobal = (currentPairMode === "auto");
    const activePair = isAutoGlobal
        ? (_latestLiveSpreadBestPair || currentSelectedSymbol || "ARB/USDC")
        : (currentSelectedSymbol || _latestLiveSpreadBestPair || "ARB/USDC");
    const chartPair = (_liveSpreadChartMode === "AUTO")
        ? (_latestLiveSpreadBestPair || activePair)
        : _liveSpreadChartPairSafe();

    function _liveSpreadChartPairSafe() {
        return _selectedLiveSpreadChartPair || activePair;
    }

    const chartSel = document.getElementById("liveSpreadChartPairSelect");
    if (chartSel) {
        const targetChartSelVal = (_liveSpreadChartMode === "AUTO") ? "AUTO" : chartPair;
        if (chartSel.value !== targetChartSelVal) {
            const hasOpt = Array.from(chartSel.options || []).some(o => o.value === targetChartSelVal);
            if (hasOpt) chartSel.value = targetChartSelVal;
        }
    }

    const chartBadgeEl = document.getElementById("liveSpreadChartPairBadge");
    if (chartBadgeEl) {
        chartBadgeEl.innerText = (_liveSpreadChartMode === "AUTO")
            ? `Auto-Best Active: ${chartPair}`
            : `Locked: ${chartPair}`;
        chartBadgeEl.className = "badge " + (_liveSpreadChartMode === "AUTO" ? "badge-green" : "badge-blue");
    }
    updateLiveSpreadChartThresholdLabel(chartPair);

    const activeRow = (_latestLiveSpreadsRows || []).find(r => r.pair === activePair);
    const dashBadge = document.getElementById("dashActivePairBadge");
    if (dashBadge) {
        dashBadge.innerText = isAutoGlobal ? `AUTO-BEST: ${activePair}` : `ACTIVE: ${activePair}`;
        dashBadge.className = "badge " + (isAutoGlobal ? "badge-green" : "badge-blue");
    }
    const dashRouteLbl = document.getElementById("dashActiveRouteLabel");
    if (dashRouteLbl) {
        const routeTxt = (activeRow && activeRow.route && activeRow.route !== "N/A")
            ? `${activeRow.route} (${formatTokenFlow(activePair, false)} | Net: ${formatSignedNetWithToken(activeRow.net_profit_usdt || 0, activePair, 4)})`
            : (currentSelectedRoute && currentSelectedRoute.buy_dex && currentSelectedRoute.sell_dex
                ? `${currentSelectedRoute.buy_dex} -> ${currentSelectedRoute.sell_dex} (${formatTokenFlow(activePair, false)})`
                : `Scanning best Arbitrum V3 route (${formatTokenFlow(activePair, false)})...`);
        dashRouteLbl.innerText = `Synced active pair (${activePair}): ${routeTxt}`;
    }
}

function initChart() {
    const canvas = document.getElementById("liveSpreadChart");
    if (!canvas || typeof Chart === "undefined") return;
    if (liveChart) {
        try { liveChart.destroy(); } catch (_e) {}
        liveChart = null;
    }

    const ctx2d = canvas.getContext ? canvas.getContext("2d") : null;
    let fillGrad = "rgba(56, 189, 248, 0.16)";
    if (ctx2d && typeof ctx2d.createLinearGradient === "function") {
        fillGrad = ctx2d.createLinearGradient(0, 0, 0, 220);
        fillGrad.addColorStop(0, "rgba(56, 189, 248, 0.30)");
        fillGrad.addColorStop(1, "rgba(56, 189, 248, 0.0)");
    }

    const initialChartPair = (_liveSpreadChartMode === "AUTO")
        ? (_latestLiveSpreadBestPair || _selectedLiveSpreadChartPair || currentSelectedSymbol || "ARB/USDC")
        : (_selectedLiveSpreadChartPair || "ARB/USDC");
    const initialThresholdPct = getLiveSpreadThresholdPct(initialChartPair);

    liveChart = new Chart(canvas, {
        type: "line",
        data: {
            labels: [],
            datasets: [
                {
                    label: "Live Spread %",
                    borderColor: "#38bdf8",
                    backgroundColor: fillGrad,
                    borderWidth: 2,
                    pointRadius: 2.5,
                    pointHoverRadius: 5,
                    pointBackgroundColor: "#38bdf8",
                    fill: true,
                    tension: 0.32,
                    data: []
                },
                {
                    label: `Profit Target Threshold (${initialThresholdPct.toFixed(2)}%)`,
                    borderColor: "#10b981",
                    backgroundColor: "transparent",
                    borderWidth: 1.5,
                    borderDash: [6, 4],
                    pointRadius: 0,
                    pointHoverRadius: 0,
                    fill: false,
                    tension: 0,
                    data: []
                }
            ]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            animation: false,
            interaction: {
                mode: "index",
                intersect: false
            },
            plugins: {
                legend: {
                    display: true,
                    position: "top",
                    labels: {
                        color: getChartThemeColors().legend,
                        font: { family: "'Plus Jakarta Sans', sans-serif", size: 11, weight: "600" },
                        boxWidth: 12,
                        boxHeight: 12,
                        usePointStyle: true
                    }
                },
                tooltip: {
                    backgroundColor: "rgba(8, 15, 28, 0.96)",
                    borderColor: "rgba(56, 189, 248, 0.35)",
                    borderWidth: 1,
                    titleColor: "#f8fafc",
                    bodyColor: "#cbd5e1",
                    titleFont: { family: "'JetBrains Mono', monospace", size: 11, weight: "700" },
                    bodyFont: { family: "'JetBrains Mono', monospace", size: 11 },
                    padding: 10,
                    cornerRadius: 8,
                    filter: (item) => item.datasetIndex === 0,
                    callbacks: {
                        title: (items) => {
                            if (!items || !items.length) return "";
                            const rawLbl = String(items[0].label || "--:--:--");
                            return rawLbl.endsWith("IST") ? rawLbl : `${rawLbl} IST`;
                        },
                        label: (item) => {
                            const pts = _liveSpreadHistoryByPair[_selectedLiveSpreadChartPair] || [];
                            const pt = pts[item.dataIndex];
                            const activeThreshold = getLiveSpreadThresholdPct(_selectedLiveSpreadChartPair);
                            if (!pt) {
                                return [
                                    `Spread %: ${Number(item.parsed.y || 0).toFixed(4)}%`,
                                    `Threshold %: ${activeThreshold.toFixed(4)}%`
                                ];
                            }
                            const spSign = pt.spread_pct >= 0 ? "+" : "";
                            const thPct = (Number(pt.break_even_pct) > 0) ? Number(pt.break_even_pct) : activeThreshold;
                            const netSign = pt.net_profit_usdt >= 0 ? "+" : "-";
                            return [
                                `Route: ${pt.route}`,
                                `Spread %: ${spSign}${pt.spread_pct.toFixed(4)}%`,
                                `Threshold %: ${thPct.toFixed(4)}%`,
                                `Est. Net: ${netSign}$${Math.abs(pt.net_profit_usdt).toFixed(4)}`
                            ];
                        }
                    }
                }
            },
            scales: {
                x: {
                    grid: { color: getChartThemeColors().grid, borderColor: getChartThemeColors().border },
                    ticks: {
                        color: getChartThemeColors().tickX,
                        font: { family: "'JetBrains Mono', monospace", size: 10 },
                        maxRotation: 0,
                        autoSkip: true,
                        maxTicksLimit: 8
                    }
                },
                y: {
                    grid: { color: getChartThemeColors().grid, borderColor: getChartThemeColors().border },
                    ticks: {
                        color: getChartThemeColors().tickY,
                        font: { family: "'JetBrains Mono', monospace", size: 10 },
                        callback: (v) => `${Number(v).toFixed(2)}%`
                    }
                }
            }
        }
    });
}

function renderLiveSpreadChart() {
    if (!liveChart) {
        initChart();
        if (!liveChart) return;
    }
    const pairKey = (_liveSpreadChartMode === "AUTO")
        ? (_latestLiveSpreadBestPair || _selectedLiveSpreadChartPair || currentSelectedSymbol || "ARB/USDC")
        : (_selectedLiveSpreadChartPair || "ARB/USDC");
    _selectedLiveSpreadChartPair = pairKey;
    syncActivePairIndicators();
    const thresholdPct = updateLiveSpreadChartThresholdLabel(pairKey);
    const pts = _liveSpreadHistoryByPair[pairKey] || [];
    const lastPt = pts.length ? pts[pts.length - 1] : null;
    const chartSig = `${pairKey}|${thresholdPct.toFixed(4)}|${pts.length}|${lastPt ? lastPt.time : ""}|${lastPt ? lastPt.spread_pct : ""}|${lastPt ? lastPt.break_even_pct : ""}`;
    if (_lastChartRenderSignature === chartSig && liveChart.data && Array.isArray(liveChart.data.labels) && liveChart.data.labels.length === pts.length) {
        return;
    }
    _lastChartRenderSignature = chartSig;
    const labels = pts.map(p => p.time);
    liveChart.data.labels = labels;
    liveChart.data.datasets[0].label = `${pairKey} Live Spread %`;
    liveChart.data.datasets[0].data = pts.map(p => p.spread_pct);
    liveChart.data.datasets[1].label = `Profit Target Threshold (${thresholdPct.toFixed(2)}%)`;
    liveChart.data.datasets[1].data = labels.map(() => thresholdPct);

    const vals = pts.map(p => p.spread_pct).concat([thresholdPct]);
    const minV = Math.min(0, ...vals);
    const maxV = Math.max(0.20, thresholdPct * 1.15, ...vals);
    const pad = Math.max(0.04, (maxV - minV) * 0.15);
    liveChart.options.scales.y.min = Number(Math.max(-0.5, minV - (minV < 0 ? pad : 0)).toFixed(3));
    liveChart.options.scales.y.max = Number((maxV + pad).toFixed(3));
    liveChart.update("none");
}

function updateChart(_prices, _sym = "") {
    /* Deprecated raw price chart: liveSpreadChart displays single-source spread trend. */
}

// ============================================================
// MARKET DATA POLLING & UI UPDATE
// ============================================================

let _marketPollingTimer = null;
let _multiPairPollingTimer = null;
let _liveSpreadsPollingTimer = null;
let _liveSpreadsAgeTimer = null;
let _liveSpreadsLastUpdatedMs = 0;
let _liveSpreadsUpdatedIst = "";
let isFetchingLiveSpreads = false;
let _pendingForcedLiveSpreadsRefresh = false;
let _hideIlliquidPools = true;
let _userMinPoolLiquidityUsd = 5000.0;
const MARKET_POLL_INTERVAL_MS = 3000;
function updateEstNetColumnHeaders(tradeAmt) {
    const numAmt = Number(tradeAmt);
    const amtLabel = (Number.isFinite(numAmt) && numAmt > 0)
        ? (Math.abs(numAmt - Math.round(numAmt)) < 1e-6 ? `$${Math.round(numAmt)}` : `$${numAmt.toFixed(2)}`)
        : "$5";
    const text = `Est. Net (${amtLabel})`;
    const dashHdr = document.getElementById("liveSpreadsNetColHeader");
    if (dashHdr && dashHdr.innerText !== text) dashHdr.innerText = text;
    const logsHdr = document.getElementById("spreadLogsNetColHeader");
    if (logsHdr && logsHdr.innerText !== text) logsHdr.innerText = text;
}
function toggleHideIlliquidPools(checked) {
    _hideIlliquidPools = Boolean(checked);
    safeStorage.setItem("hideIlliquidPools", _hideIlliquidPools ? "1" : "0");
    renderLiveSpreadsTable();
}
function updateLiveSpreadsAgeLabel() {
    const el = document.getElementById("liveSpreadsUpdatedAgo");
    if (!el) return;
    if (!_liveSpreadsLastUpdatedMs) {
        el.innerText = "Updated --s ago";
        return;
    }
    const secs = Math.max(0, Math.floor((Date.now() - _liveSpreadsLastUpdatedMs) / 1000));
    el.innerText = _liveSpreadsUpdatedIst ? `Updated ${_liveSpreadsUpdatedIst} (${secs}s ago)` : `Updated ${secs}s ago`;
}
function isLiquidLiveSpreadRow(r) {
    if (!r || !r.pair) return false;
    const pUpper = String(r.pair).trim().toUpperCase();
    if (!pUpper || pUpper === "WARMING_UP") return false;
    const stUp = String(r.status || "").toUpperCase();
    const rtStr = String(r.route || "");
    const isNoV3 = Boolean(r.no_v3_route) || rtStr === "NO V3 ROUTE";
    const gmxNoLiquidV3 = (r.pair === "GMX/USDC") && (isNoV3 || Boolean(r.is_v2_excluded) || Boolean(r.is_illiquid) || stUp === "ILLIQUID" || rtStr.includes("_V2") || rtStr === "N/A");
    return !(r.is_illiquid === true || stUp === "ILLIQUID" || isNoV3 || gmxNoLiquidV3);
}

function renderLiveSpreadsTable() {
    const tbody = document.getElementById("liveSpreadsTableBody");
    if (!tbody) return;
    const rows = _latestLiveSpreadsRows || [];
    if (rows.length === 0) {
        _setDomHtmlIfChanged(tbody, '<tr><td colspan="7" style="padding:14px 12px; text-align:center; color:var(--text-muted);">No Arbitrum spread quotes available.</td></tr>');
        return;
    }
    const chkEl = document.getElementById("chkHideIlliquidPools");
    const hideIlliquid = chkEl ? Boolean(chkEl.checked) : _hideIlliquidPools;
    const visibleRows = hideIlliquid
        ? rows.filter(isLiquidLiveSpreadRow)
        : rows;
    if (visibleRows.length === 0) {
        _setDomHtmlIfChanged(tbody, `<tr><td colspan="7" style="padding:14px 12px; text-align:center; color:var(--text-muted);">All scanned pools are currently below the $${Number(_userMinPoolLiquidityUsd || 5000).toLocaleString("en-US")} liquidity minimum (uncheck "Hide Illiquid Pools" to inspect).</td></tr>`);
        return;
    }
    const highlightedPair = (currentPairMode === "auto")
        ? (_latestLiveSpreadBestPair || currentSelectedSymbol)
        : currentSelectedSymbol;
    const rowsHtml = visibleRows.map(row => {
        const pairEsc = String(row.pair || "").replace(/</g, "&lt;");
        const routeEsc = String(row.route || "N/A").replace(/</g, "&lt;");
        const buyP = Number(row.buy_price || 0);
        const sellP = Number(row.sell_price || 0);
        const pDec = Number(row.price_decimals || ((buyP > 0 && buyP < 10) || pairEsc === "USDC/USDT" ? 4 : 2));
        const buyPStr = buyP > 0 ? `$${buyP.toLocaleString("en-US", { minimumFractionDigits: pDec, maximumFractionDigits: pDec })}` : "--";
        const sellPStr = sellP > 0 ? `$${sellP.toLocaleString("en-US", { minimumFractionDigits: pDec, maximumFractionDigits: pDec })}` : "--";
        const spreadNum = Number(row.spread_pct || 0);
        const netNum = Number(row.net_profit_usdt || 0);
        const beNum = Number(row.break_even_pct || 0);
        const gapNum = (row.spread_gap_pct !== undefined && row.spread_gap_pct !== null)
            ? Number(row.spread_gap_pct)
            : (spreadNum - beNum);
        const statusStr = String(row.status || "WAITING");
        const liveMinProfit = Number((_latestLiveMinProfitUsdt && _latestLiveMinProfitUsdt > 0) ? _latestLiveMinProfitUsdt : computeRequiredNetProfitUsdt(selectedTradeAmount || 5.0));
        const isIlliquid = Boolean(row.is_illiquid) || statusStr === "ILLIQUID" || (spreadNum >= beNum && netNum <= 0);
        const buyLiq = row.buy_pool_liquidity_usd;
        const sellLiq = row.sell_pool_liquidity_usd;
        const liqHint = (buyLiq !== null && buyLiq !== undefined && sellLiq !== null && sellLiq !== undefined)
            ? ` • Pool TVL: $${Number(buyLiq).toLocaleString("en-US", { maximumFractionDigits: 0 })} / $${Number(sellLiq).toLocaleString("en-US", { maximumFractionDigits: 0 })}`
            : "";
        const displayStatus = isIlliquid ? "ILLIQUID" : statusStr;
        const isGreen = !isIlliquid && statusStr === "EXECUTE READY" && spreadNum >= beNum && netNum >= liveMinProfit;
        const isAmber = !isGreen && (isIlliquid || statusStr === "NEAR" || (netNum > -0.05 && gapNum >= -0.10));
        const spreadColor = isGreen ? "#10b981" : (isAmber ? "#f59e0b" : "#94a3b8");
        const gapColor = isIlliquid ? "#f59e0b" : (gapNum >= 0 ? "#10b981" : (gapNum >= -0.10 ? "#f59e0b" : "#64748b"));
        const isNoV3 = Boolean(row.no_v3_route) || routeEsc === "NO V3 ROUTE" || routeEsc === "N/A";
        const netColor = (isNoV3 || isIlliquid || row.unrealistic_spread_guard)
            ? "var(--text-muted)"
            : (netNum >= liveMinProfit ? "#10b981" : (netNum > 0 ? "#34d399" : "#f87171"));
        const badgeStyle = isGreen
            ? "background:rgba(16,185,129,0.18); color:#10b981; border:1px solid rgba(16,185,129,0.45);"
            : (isAmber
                ? "background:rgba(245,158,11,0.18); color:#f59e0b; border:1px solid rgba(245,158,11,0.45);"
                : "background:rgba(148,163,184,0.12); color:#94a3b8; border:1px solid rgba(148,163,184,0.28);");
        const netFormatted = (isNoV3 || row.unrealistic_spread_guard) ? "—" : formatSignedNetWithToken(netNum, pairEsc, 4);
        const spreadFormatted = `${spreadNum >= 0 ? "+" : ""}${spreadNum.toFixed(4)}%`;
        const reqFormatted = `${beNum.toFixed(4)}%`;
        const gapFormatted = `${gapNum >= 0 ? "+" : ""}${gapNum.toFixed(4)}%`;

        const isHighlighted = (pairEsc === highlightedPair);
        const rowStyle = isHighlighted
            ? "cursor:pointer; background:rgba(56,189,248,0.08); box-shadow:inset 3px 0 0 #38bdf8;"
            : "cursor:pointer;";
        const bestRowPill = (currentPairMode === "auto" && pairEsc === _latestLiveSpreadBestPair)
            ? ' <span class="badge badge-green" style="font-size:9px; margin-left:6px; padding:1px 6px;">AUTO-BEST</span>'
            : (isHighlighted ? ' <span class="badge badge-blue" style="font-size:9px; margin-left:6px; padding:1px 6px;">ACTIVE</span>' : "");
        const tokenFlowTxt = formatTokenFlow(pairEsc, false);

        return `<tr onclick="quickSwitchPair('${pairEsc}')" style="${rowStyle}" title="Click to lock active pair to ${pairEsc} (${formatTokenFlow(pairEsc, true)} | Required: ${reqFormatted}, Gap: ${gapFormatted}${liqHint})">
            <td style="font-weight:700; font-family:var(--font-mono); color:#f8fafc;">
                <div>${pairEsc}${bestRowPill}</div>
                <div style="font-size:10px; font-weight:500; color:#64748b; margin-top:2px;">${tokenFlowTxt}</div>
            </td>
            <td style="font-family:var(--font-mono); color:#94a3b8; font-size:11px;">${routeEsc}</td>
            <td class="num" style="font-family:var(--font-mono); color:#cbd5e1; line-height:1.35;">
                <div><span style="color:#64748b; font-size:10px;">B:</span> ${buyPStr}</div>
                <div><span style="color:#64748b; font-size:10px;">S:</span> ${sellPStr}</div>
            </td>
            <td class="num" style="font-weight:700; font-family:var(--font-mono); color:${spreadColor};">${spreadFormatted}</td>
            <td class="num" style="font-family:var(--font-mono); line-height:1.35;">
                <div style="font-weight:700; color:#cbd5e1;">${reqFormatted}</div>
                <div style="font-size:10px; color:${gapColor};">Gap ${gapFormatted}</div>
            </td>
            <td class="num" style="font-weight:700; font-family:var(--font-mono); color:${netColor};">${netFormatted}</td>
            <td class="num"><span style="display:inline-block; padding:2px 8px; border-radius:4px; font-size:10px; font-weight:700; font-family:var(--font-mono); ${badgeStyle}">${displayStatus}</span></td>
        </tr>`;
    }).join("");
    _setDomHtmlIfChanged(tbody, rowsHtml);
    const bestLiveRow = visibleRows.find(r => r.pair === highlightedPair) || visibleRows[0];
    if (bestLiveRow) updateAtomicRoutePreviewBoxes(bestLiveRow, bestLiveRow.pair);
    const positiveLiveRow = visibleRows.find(r => !r.is_illiquid && !r.unrealistic_spread_guard && Number(r.net_profit_usdt || 0) > 0);
    if (positiveLiveRow) {
        playPositiveSpreadChime(`${positiveLiveRow.pair}:${positiveLiveRow.route}`);
    }
}

function selectBestPairByNetProfit(rows) {
    if (!Array.isArray(rows) || rows.length === 0) return "";
    const eligible = rows.filter(r => {
        const st = String(r.status || "").toUpperCase();
        const rt = String(r.route || "").toUpperCase();
        return !r.no_v3_route
            && !r.unrealistic_spread_guard
            && !r.is_illiquid
            && !r.is_v2_excluded
            && st !== "ILLIQUID"
            && rt !== "N/A"
            && rt !== "NO V3 ROUTE";
    });
    const nonEmpty = rows.filter(r => {
        const rt = String(r.route || "").toUpperCase();
        return !r.no_v3_route && rt !== "N/A" && rt !== "NO V3 ROUTE";
    });
    const candidates = eligible.length > 0 ? eligible : (nonEmpty.length > 0 ? nonEmpty : rows);
    let winner = candidates[0];
    for (let i = 1; i < candidates.length; i++) {
        const c = candidates[i];
        const wExecReady = (String(winner.status || "").toUpperCase() === "EXECUTE READY") ? 1 : 0;
        const cExecReady = (String(c.status || "").toUpperCase() === "EXECUTE READY") ? 1 : 0;
        if (cExecReady !== wExecReady) {
            if (cExecReady > wExecReady) winner = c;
            continue;
        }
        const wExec = (String(winner.execution_status || "EXECUTABLE") === "EXECUTABLE") ? 1 : 0;
        const cExec = (String(c.execution_status || "EXECUTABLE") === "EXECUTABLE") ? 1 : 0;
        if (cExec !== wExec) {
            if (cExec > wExec) winner = c;
            continue;
        }
        const wNet = Number(winner.net_profit_usdt ?? -999999);
        const cNet = Number(c.net_profit_usdt ?? -999999);
        if (cNet !== wNet) {
            if (cNet > wNet) winner = c;
            continue;
        }
        if (Number(c.spread_pct || 0) > Number(winner.spread_pct || 0)) {
            winner = c;
        }
    }
    return String(winner?.pair || "").trim();
}

async function fetchLiveSpreads(force = false) {
    const tbody = document.getElementById("liveSpreadsTableBody");
    if (!tbody) return;
    if (isFetchingLiveSpreads && !force) {
        return;
    }
    isFetchingLiveSpreads = true;
    _pendingForcedLiveSpreadsRefresh = false;
    const thisSettingsVersion = currentSettingsVersion;
    const controller = _newPollController("liveSpreads");
    const renderErrorRow = (msg) => {
        const safeMsg = String(msg || "Unable to load live spreads").replace(/</g, "&lt;");
        _setDomHtmlIfChanged(tbody, `<tr><td colspan="7" style="padding:12px; text-align:center; color:#f59e0b; font-family:var(--font-mono); font-size:11px;">⚠️ ${safeMsg}</td></tr>`);
        const ageEl = document.getElementById("liveSpreadsUpdatedAgo");
        if (ageEl) ageEl.innerText = "Error (retrying...)";
    };
    try {
        const reqAmt = Math.max(0.01, Number(selectedTradeAmount || 5.0));
        const res = await fetch(`/api/live-spreads?chain_id=42161&amount=${encodeURIComponent(reqAmt.toFixed(2))}`, {
            credentials: "same-origin",
            cache: "no-store",
            signal: controller ? controller.signal : undefined,
        });
        if (thisSettingsVersion !== currentSettingsVersion) return;
        let data = null;
        try {
            data = await res.json();
        } catch (_jsonErr) {
            data = null;
        }
        if (thisSettingsVersion !== currentSettingsVersion) return;
        if (!res.ok) {
            const errMsg = (data && data.message) ? data.message : (res.status === 401 ? "Session authentication required (sign in to view user-scoped spreads)" : `HTTP ${res.status}`);
            renderErrorRow(errMsg);
            return;
        }
        if (!data || !data.success || !Array.isArray(data.rows)) {
            renderErrorRow((data && data.message) ? data.message : "Invalid /api/live-spreads payload");
            return;
        }
        _liveSpreadsLastUpdatedMs = Date.now();
        const rawIst = String(data.updated_at_ist || "").trim();
        const istTimeMatch = rawIst.match(/(\d{2}:\d{2}:\d{2})/);
        _liveSpreadsUpdatedIst = istTimeMatch
            ? `${istTimeMatch[1]} IST`
            : ((typeof AppTime !== "undefined" && AppTime.formatTimeIST) ? `${AppTime.formatTimeIST()} IST` : "");
        updateLiveSpreadsAgeLabel();
        updateEstNetColumnHeaders(data.trade_amount !== undefined ? data.trade_amount : selectedTradeAmount);
        _latestLiveSpreadsRows = data.rows;
        updateSpreadLogsLivePeakCards();
        if (data.live_min_net_profit_usdt !== undefined && Number(data.live_min_net_profit_usdt) > 0) {
            _latestLiveMinProfitUsdt = Number(data.live_min_net_profit_usdt);
        }
        if (data.min_pool_liquidity_usd !== undefined && Number.isFinite(Number(data.min_pool_liquidity_usd))) {
            _userMinPoolLiquidityUsd = Number(data.min_pool_liquidity_usd);
        }
        const bestPair = selectBestPairByNetProfit(data.rows) || String(data.best_pair || (data.rows[0] && data.rows[0].pair) || "").trim();
        const prevBestPair = _latestLiveSpreadBestPair;
        if (bestPair) {
            _latestLiveSpreadBestPair = bestPair;
        }

        const nowLabel = (typeof AppTime !== "undefined" && AppTime.formatTimeIST)
            ? AppTime.formatTimeIST()
            : ((typeof AppTime !== "undefined" && AppTime.formatTime) ? AppTime.formatTime() : new Date().toLocaleTimeString());
        data.rows.forEach(row => {
            const pk = String(row.pair || "").trim();
            if (!pk) return;
            const bePct = Number(row.break_even_pct || 0);
            if (bePct > 0) {
                _liveSpreadThresholdByPair[pk] = bePct;
            }
            if (!_liveSpreadHistoryByPair[pk]) _liveSpreadHistoryByPair[pk] = [];
            const buf = _liveSpreadHistoryByPair[pk];
            const pt = {
                time: nowLabel,
                route: String(row.route || "N/A"),
                spread_pct: Number(row.spread_pct || 0),
                break_even_pct: bePct,
                net_profit_usdt: Number(row.net_profit_usdt || 0),
            };
            const lastPt = buf.length ? buf[buf.length - 1] : null;
            if (lastPt && lastPt.time === nowLabel) {
                buf[buf.length - 1] = pt;
            } else {
                buf.push(pt);
                if (buf.length > MAX_SPREAD_HISTORY) {
                    buf.shift();
                }
            }
        });

        if (currentPairMode === "auto" && bestPair) {
            const bestRow = data.best_route || data.rows.find(r => r.pair === bestPair);
            const routeChanged = Boolean(
                bestRow && bestRow.buy_dex && bestRow.sell_dex && (
                    !currentSelectedRoute ||
                    currentSelectedRoute.token_pair !== bestPair ||
                    currentSelectedRoute.buy_dex !== bestRow.buy_dex ||
                    currentSelectedRoute.sell_dex !== bestRow.sell_dex
                )
            );
            const switched = (currentSelectedSymbol !== bestPair) || (prevBestPair && prevBestPair !== bestPair);
            currentSelectedSymbol = bestPair;
            safeStorage.setItem("userSelectedSymbol", bestPair);
            if (routeChanged) {
                persistSelectedRouteToStorage({
                    token_pair: bestPair,
                    buy_dex: bestRow.buy_dex,
                    sell_dex: bestRow.sell_dex,
                });
                populateDexSelectors(currentSelectedChainId, [], bestRow.buy_dex, bestRow.sell_dex);
            }
            if (switched || !prevBestPair) {
                populatePairSelectors(currentSelectedChainId, bestPair, "auto");
            }
            if (_liveSpreadChartMode === "AUTO") {
                _selectedLiveSpreadChartPair = bestPair;
            }
            if (switched && typeof fetchUnifiedArbitrageQuote === "function" && !isFetchingUnifiedQuote) {
                fetchUnifiedArbitrageQuote(false);
            }
            if (switched && currentAuthUser && typeof fetchMarketData === "function" && !isFetchingMarket) {
                fetchMarketData(false);
            }
        }

        syncActivePairIndicators();
        renderLiveSpreadsTable();
        renderLiveSpreadChart();
    } catch (e) {
        if (e && e.name === "AbortError") return;
        renderErrorRow(`Network error loading spreads: ${(e && e.message) ? e.message : "Request failed"}`);
    } finally {
        if (_pollAbortControllers.liveSpreads === controller) {
            _pollAbortControllers.liveSpreads = null;
            isFetchingLiveSpreads = false;
            if (_pendingForcedLiveSpreadsRefresh) {
                _pendingForcedLiveSpreadsRefresh = false;
                setTimeout(() => fetchLiveSpreads(false), 0);
            }
        }
    }
}
function startPolling() {
    if (currentAuthUser) {
        fetchMarketData();
        if (typeof fetchMultiPairData === "function") fetchMultiPairData();
    }
    if (typeof fetchLiveSpreads === "function") fetchLiveSpreads();
    if (typeof fetchAutoTradeStatus === "function") fetchAutoTradeStatus();
    if (!_marketPollingTimer) {
        _marketPollingTimer = setInterval(() => {
            if (typeof document !== "undefined" && document.hidden) return;
            if (currentAuthUser && !isFetchingMarket) {
                const nowMs = Date.now();
                const minGapMs = (currentTab === "dashboard" || currentTab === "spread-logs") ? 2200 : 750;
                if (nowMs - _lastMarketPollAt >= minGapMs) {
                    fetchMarketData();
                }
            }
        }, MARKET_POLL_INTERVAL_MS);
    }
    if (!_multiPairPollingTimer) {
        _multiPairPollingTimer = setInterval(() => {
            if (typeof document !== "undefined" && document.hidden) return;
            if (currentAuthUser && !isFetchingMultiPair && typeof fetchMultiPairData === "function") {
                fetchMultiPairData();
            }
        }, 5000);
    }
    if (!_liveSpreadsPollingTimer) {
        _liveSpreadsPollingTimer = setInterval(() => {
            if (typeof document !== "undefined" && document.hidden) return;
            if (!isFetchingLiveSpreads && (currentTab === "dashboard" || currentTab === "spread-logs") && typeof fetchLiveSpreads === "function") {
                fetchLiveSpreads();
            }
        }, LIVE_SPREADS_POLL_INTERVAL_MS);
    }
    if (!window._arbiPulseVisibilityBound && typeof document !== "undefined") {
        window._arbiPulseVisibilityBound = true;
        document.addEventListener("visibilitychange", () => {
            if (!document.hidden) {
                if ((currentTab === "dashboard" || currentTab === "spread-logs") && typeof fetchLiveSpreads === "function" && !isFetchingLiveSpreads) {
                    fetchLiveSpreads(false);
                }
                if (currentTab === "spread-logs" && typeof fetchSpreadLogs === "function" && !_isFetchingSpreadLogs) {
                    fetchSpreadLogs(false);
                }
            }
        });
    }
    if (!_liveSpreadsAgeTimer) {
        _liveSpreadsAgeTimer = setInterval(updateLiveSpreadsAgeLabel, 1000);
    }
}

// ============================================================
// 24/7 MAX SPREAD LOGS TAB (86,400 ROLLING SNAPSHOTS)
// ============================================================
const _SPREAD_LOGS_PAGE_SIZE = 100;
let _spreadLogsOffset = 0;
let _spreadLogsPair = "ALL";
let _spreadLogsDate = "ALL";
let _spreadLogsPeaksOnly = false;
let _spreadLogsPositiveOnly = false;
let _spreadLogsTotalFiltered = 0;
let _spreadLogsPollingTimer = null;
let _isFetchingSpreadLogs = false;
let _lastSpreadLogsData = null;

function startSpreadLogsPolling() {
    fetchSpreadLogs(true);
    if (!_spreadLogsPollingTimer) {
        _spreadLogsPollingTimer = setInterval(() => {
            if (typeof document !== "undefined" && document.hidden) return;
            if (currentTab === "spread-logs" && !_isFetchingSpreadLogs) {
                fetchSpreadLogs(false);
            }
        }, 2000);
    }
}

function stopSpreadLogsPolling() {
    if (_spreadLogsPollingTimer) {
        clearInterval(_spreadLogsPollingTimer);
        _spreadLogsPollingTimer = null;
    }
}

function formatSignedSpreadPct(val, decimals = 4) {
    const n = Number(val);
    if (!Number.isFinite(n)) return "--";
    if (n > 0) return `+${n.toFixed(decimals)}%`;
    if (n < 0) return `-${Math.abs(n).toFixed(decimals)}%`;
    return `${(0).toFixed(decimals)}%`;
}

function updateSpreadLogsLivePeakCards() {
    const peakSpreadEl = document.getElementById("spreadLogsPeakSpread");
    const peakPairEl = document.getElementById("spreadLogsPeakPair");
    if (!peakSpreadEl && !peakPairEl) return;

    const rows = Array.isArray(_latestLiveSpreadsRows) ? _latestLiveSpreadsRows : [];
    const activePair = String(_spreadLogsPair || "ALL").trim().toUpperCase();
    let bestRow = null;
    let bestSpread = -Infinity;
    let bestNet = -Infinity;

    rows.forEach(item => {
        if (!isLiquidLiveSpreadRow(item)) return;
        const pUpper = String(item.pair).trim().toUpperCase();
        if (activePair !== "ALL" && pUpper !== activePair) return;
        const sp = Number(item.spread_pct);
        if (!Number.isFinite(sp)) return;
        const net = Number(item.net_profit_usdt !== undefined ? item.net_profit_usdt : -999);
        if (sp > bestSpread || (sp === bestSpread && net > bestNet)) {
            bestSpread = sp;
            bestNet = net;
            bestRow = item;
        }
    });

    if (bestRow) {
        setText("spreadLogsPeakSpread", formatSignedSpreadPct(bestSpread));
        if (peakSpreadEl) {
            peakSpreadEl.style.color = bestSpread >= 0.33 ? "#10b981" : (bestSpread >= 0.20 ? "#f59e0b" : "var(--text-primary)");
        }
        setText("spreadLogsPeakPair", String(bestRow.pair));
    } else {
        setText("spreadLogsPeakSpread", "--");
        if (peakSpreadEl) peakSpreadEl.style.color = "var(--text-muted)";
        setText("spreadLogsPeakPair", "--");
    }
}

function onSpreadLogsPairChange(pairVal) {
    _spreadLogsPair = String(pairVal || "ALL").trim() || "ALL";
    _spreadLogsOffset = 0;
    updateSpreadLogsLivePeakCards();
    fetchSpreadLogs(true);
}

function selectSpreadLogsDate(dateVal) {
    const nextDate = String(dateVal || "ALL").trim() || "ALL";
    _spreadLogsDate = (_spreadLogsDate === nextDate && nextDate !== "ALL") ? "ALL" : nextDate;
    _spreadLogsOffset = 0;
    if (_lastSpreadLogsData) {
        renderSpreadLogsDailyBar(_lastSpreadLogsData);
    }
    fetchSpreadLogs(true);
}

function toggleSpreadLogsPeaksOnly() {
    _spreadLogsPeaksOnly = !_spreadLogsPeaksOnly;
    _spreadLogsOffset = 0;
    const btn = document.getElementById("btnTogglePeaksOnly");
    if (btn) {
        btn.classList.toggle("active", _spreadLogsPeaksOnly);
        btn.innerText = _spreadLogsPeaksOnly ? "🔥 Peaks Only: ON" : "🔥 Peaks Only";
    }
    if (_lastSpreadLogsData) {
        renderSpreadLogsSummaryAndRows(_lastSpreadLogsData);
    }
    fetchSpreadLogs(true);
}

function toggleSpreadLogsPositiveOnly() {
    _spreadLogsPositiveOnly = !_spreadLogsPositiveOnly;
    _spreadLogsOffset = 0;
    const btn = document.getElementById("btnTogglePositiveNetOnly");
    if (btn) {
        btn.classList.toggle("active", _spreadLogsPositiveOnly);
        btn.innerText = _spreadLogsPositiveOnly ? "💰 Positive Net Only: ON" : "💰 Positive Net Only";
    }
    if (_lastSpreadLogsData) {
        renderSpreadLogsSummaryAndRows(_lastSpreadLogsData);
    }
    fetchSpreadLogs(true);
}

function prevSpreadLogsPage() {
    if (_spreadLogsOffset <= 0) return;
    _spreadLogsOffset = Math.max(0, _spreadLogsOffset - _SPREAD_LOGS_PAGE_SIZE);
    fetchSpreadLogs(true);
}

function nextSpreadLogsPage() {
    if (_spreadLogsOffset + _SPREAD_LOGS_PAGE_SIZE >= _spreadLogsTotalFiltered) return;
    _spreadLogsOffset += _SPREAD_LOGS_PAGE_SIZE;
    fetchSpreadLogs(true);
}

function downloadSpreadLogsCsv(specificDate = null) {
    const pairParam = encodeURIComponent(_spreadLogsPair || "ALL");
    const targetDate = String(specificDate || _spreadLogsDate || "all").trim() || "all";
    const dateParam = encodeURIComponent(targetDate.toLowerCase() === "all" ? "all" : targetDate);
    const posParam = _spreadLogsPositiveOnly ? "&positive_only=true" : "";
    const peaksParam = _spreadLogsPeaksOnly ? "&peaks_only=true" : "";
    const url = `/api/spread-logs/export.csv?date=${dateParam}&pair=${pairParam}${posParam}${peaksParam}`;
    const link = document.createElement("a");
    link.href = url;
    link.download = (targetDate && targetDate.toLowerCase() !== "all")
        ? `arbipulse_spread_logs_${targetDate}.csv`
        : "arbipulse_spread_logs_all_5d.csv";
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
}

function renderSpreadLogsDailyBar(data) {
    const bar = document.getElementById("spreadLogs5DayBar");
    if (!bar) return;
    const buckets = Array.isArray(data.daily_buckets) ? data.daily_buckets : [];
    let bestBucket = null;
    buckets.forEach(b => {
        const pk = Number(b.peak_spread_pct || 0);
        const pair = String(b.peak_pair || "");
        if (pair && pair.toUpperCase() !== "WARMING_UP" && pair !== "--") {
            if (!bestBucket || pk > Number(bestBucket.peak_spread_pct || 0)) {
                bestBucket = b;
            }
        }
    });
    const allPeak = bestBucket ? Number(bestBucket.peak_spread_pct || 0) : Number(data.peak_spread_pct || 0);
    const allPeakPair = bestBucket
        ? String(bestBucket.peak_pair).replace(/</g, "&lt;")
        : (data.peak_pair && String(data.peak_pair).toUpperCase() !== "WARMING_UP" ? String(data.peak_pair).replace(/</g, "&lt;") : "");
    const allPeakStr = formatSignedSpreadPct(allPeak);
    const allPeakLabel = allPeakPair ? `${allPeakStr} · ${allPeakPair}` : allPeakStr;
    const allPeakReq = (bestBucket && bestBucket.peak_required_spread_pct !== undefined && bestBucket.peak_required_spread_pct !== null)
        ? Number(bestBucket.peak_required_spread_pct)
        : null;
    const allNeedLabel = (allPeakReq !== null && allPeakReq > 0) ? `Need: ${allPeakReq.toFixed(4)}%` : "Need: —";
    const totalPos5d = buckets.reduce((acc, b) => acc + Number(b.positive_count || 0), 0);
    const bestPos5d = buckets.reduce((acc, b) => Math.max(acc, Number(b.best_positive_net_usdt || 0)), 0);
    const allPosLabel = totalPos5d > 0
        ? `<span style="color:#10b981; font-weight:700;">${totalPos5d.toLocaleString("en-US")} +net${bestPos5d > 0 ? ` (+$${bestPos5d.toFixed(4)})` : ""}</span>`
        : '<span style="color:#64748b;">0 +net</span>';
    const isAllActive = (!_spreadLogsDate || _spreadLogsDate.toUpperCase() === "ALL");

    const allCard = `
        <div class="day-bucket-card${isAllActive ? " active" : ""}" onclick="selectSpreadLogsDate('ALL')">
            <div class="day-bucket-top">
                <span class="day-bucket-date">All ${buckets.length || 5} Days</span>
                <span class="badge badge-blue" style="font-size:9px; padding:1px 6px;">5D</span>
            </div>
            <div class="day-bucket-meta" style="font-variant-numeric:tabular-nums;">
                <strong style="color:${allPeak >= 0.33 ? "#10b981" : "#fbbf24"};">${allPeakLabel}</strong>
            </div>
            <div style="font-size:10px; font-family:var(--font-mono); font-variant-numeric:tabular-nums; color:var(--text-muted); margin-bottom:2px;">${allNeedLabel}</div>
            <div style="font-size:10px; font-family:var(--font-mono); font-variant-numeric:tabular-nums; margin-bottom:2px;">${allPosLabel}</div>
            <button type="button" class="day-csv-btn" onclick="event.stopPropagation(); downloadSpreadLogsCsv('all')">⬇️ CSV</button>
        </div>
    `;

    const dayCards = buckets.map(b => {
        const dStr = String(b.ist_date || "").replace(/</g, "&lt;");
        const pk = Number(b.peak_spread_pct || 0);
        const pkReq = (b.peak_required_spread_pct !== undefined && b.peak_required_spread_pct !== null)
            ? Number(b.peak_required_spread_pct)
            : null;
        const needLabel = (pkReq !== null && pkReq > 0) ? `Need: ${pkReq.toFixed(4)}%` : "Need: —";
        const posCnt = Number(b.positive_count || 0);
        const bestPosNet = Number(b.best_positive_net_usdt || 0);
        const rawPair = String(b.peak_pair || "").trim();
        const pkPair = (rawPair && rawPair.toUpperCase() !== "WARMING_UP" && rawPair !== "--")
            ? rawPair.replace(/</g, "&lt;")
            : "";
        const pkStr = formatSignedSpreadPct(pk);
        const peakLabel = pkPair ? `${pkStr} · ${pkPair}` : pkStr;
        const isActive = _spreadLogsDate === b.ist_date;
        const todayBadge = b.is_today ? '<span class="day-today-badge">TODAY</span>' : "";
        const posLabel = posCnt > 0
            ? `<span style="color:#10b981; font-weight:700;">${posCnt.toLocaleString("en-US")} +net${bestPosNet > 0 ? ` (+$${bestPosNet.toFixed(4)})` : ""}</span>`
            : '<span style="color:#64748b;">0 +net</span>';
        return `
            <div class="day-bucket-card${isActive ? " active" : ""}" onclick="selectSpreadLogsDate('${dStr}')" title="Filter table to ${dStr}">
                <div class="day-bucket-top">
                    <span class="day-bucket-date">${dStr}</span>
                    ${todayBadge}
                </div>
                <div class="day-bucket-meta" style="font-variant-numeric:tabular-nums;">
                    <strong style="color:${pk >= 0.33 ? "#10b981" : "#fbbf24"};">${peakLabel}</strong>
                </div>
                <div style="font-size:10px; font-family:var(--font-mono); font-variant-numeric:tabular-nums; color:var(--text-muted); margin-bottom:2px;">${needLabel}</div>
                <div style="font-size:10px; font-family:var(--font-mono); font-variant-numeric:tabular-nums; margin-bottom:2px;">${posLabel}</div>
                <button type="button" class="day-csv-btn" onclick="event.stopPropagation(); downloadSpreadLogsCsv('${dStr}')">⬇️ CSV</button>
            </div>
        `;
    }).join("");

    _setDomHtmlIfChanged(bar, allCard + dayCards);
}

function isSpreadLogPeakOrThresholdRow(item) {
    const maxSp = Number(item.max_spread_pct || 0);
    const reqSp = Number(item.required_spread_pct || 0);
    const estNet = Number(item.est_net_usdt || 0);
    return (reqSp > 0 && maxSp >= reqSp) || estNet > 0;
}

function renderSpreadLogsSummaryAndRows(data) {
    _lastSpreadLogsData = data;
    renderSpreadLogsDailyBar(data);
    const peakSpreadEl = document.getElementById("spreadLogsPeakSpread");
    const chipSpreadEl = document.getElementById("spreadLogsChipSpread");
    const pageInfoEl = document.getElementById("spreadLogsPageInfo");
    const prevBtn = document.getElementById("spreadLogsPrevBtn");
    const nextBtn = document.getElementById("spreadLogsNextBtn");
    const tbody = document.getElementById("spreadLogsTableBody");

    const totalCount = Number(data.total_permanent_records !== undefined ? data.total_permanent_records : (data.total_count || 0));
    const todayCount = Number(data.today_count !== undefined ? data.today_count : totalCount);
    const maxRows = Number(data.max_rows || 86400);
    const filteredCount = Number(data.filtered_count || 0);
    _spreadLogsTotalFiltered = filteredCount;

    setText("spreadLogsCountBadge", `${todayCount.toLocaleString("en-US")} / ${maxRows.toLocaleString("en-US")}`);
    updateEstNetColumnHeaders(data.trade_amount !== undefined ? data.trade_amount : selectedTradeAmount);

    const rawLogs = Array.isArray(data.logs) ? data.logs.filter(item => item && String(item.pair || "").toUpperCase() !== "WARMING_UP") : [];
    let bestLoadedIdx = -1;
    let bestLoadedNet = -Infinity;
    let bestLoadedSpread = -Infinity;
    rawLogs.forEach((item, idx) => {
        const net = Number(item.est_net_usdt !== undefined ? item.est_net_usdt : -999);
        const sp = Number(item.max_spread_pct || 0);
        if (net > bestLoadedNet || (net === bestLoadedNet && sp > bestLoadedSpread)) {
            bestLoadedNet = net;
            bestLoadedSpread = sp;
            bestLoadedIdx = idx;
        }
    });
    const bestLoadedRow = bestLoadedIdx >= 0 ? rawLogs[bestLoadedIdx] : null;

    const rawPeakPair = String(data.peak_pair || "").trim();
    const isWarmingPeak = !rawPeakPair || rawPeakPair === "--" || rawPeakPair.toUpperCase() === "WARMING_UP";
    const peakSpread = isWarmingPeak
        ? Number(bestLoadedRow ? bestLoadedRow.max_spread_pct : 0)
        : Number(data.peak_spread_pct !== undefined ? data.peak_spread_pct : (bestLoadedRow ? bestLoadedRow.max_spread_pct : 0));
    const peakPairStr = isWarmingPeak ? String(bestLoadedRow ? bestLoadedRow.pair : "--") : rawPeakPair;
    const peakBuy = isWarmingPeak ? String(bestLoadedRow ? bestLoadedRow.buy_dex : "") : String(data.peak_buy_dex || (bestLoadedRow ? bestLoadedRow.buy_dex : "") || "");
    const peakSell = isWarmingPeak ? String(bestLoadedRow ? bestLoadedRow.sell_dex : "") : String(data.peak_sell_dex || (bestLoadedRow ? bestLoadedRow.sell_dex : "") || "");
    const peakRouteStr = (peakBuy && peakSell && peakBuy.toUpperCase() !== "WARMING_UP")
        ? `${peakBuy} -> ${peakSell}`
        : "--";
    const peakTimeStr = isWarmingPeak
        ? String(bestLoadedRow ? (bestLoadedRow.timestamp_ist || bestLoadedRow.timestamp_utc) : "--")
        : String(data.peak_timestamp_ist || (bestLoadedRow ? (bestLoadedRow.timestamp_ist || bestLoadedRow.timestamp_utc) : "") || "--");

    const hasPeak = peakPairStr !== "--" && peakPairStr.toUpperCase() !== "WARMING_UP";
    updateSpreadLogsLivePeakCards();
    setText("spreadLogsChipPair", hasPeak ? peakPairStr : "—");
    setText("spreadLogsChipSpread", hasPeak ? formatSignedSpreadPct(peakSpread) : "—");
    if (chipSpreadEl) {
        chipSpreadEl.style.color = !hasPeak ? "var(--text-muted)" : (peakSpread >= 0.33 ? "#10b981" : "#fbbf24");
    }
    setText(
        "spreadLogsChipRoute",
        (peakRouteStr !== "--" && hasPeak) ? `${peakRouteStr} • ${formatTokenFlow(peakPairStr, true)}` : peakRouteStr
    );
    setText("spreadLogsChipTime", peakTimeStr);

    let logs = (_spreadLogsPeaksOnly && data.peaks_only !== true)
        ? rawLogs.filter((item, idx) => idx === bestLoadedIdx || isSpreadLogPeakOrThresholdRow(item))
        : rawLogs;
    if (_spreadLogsPositiveOnly) {
        logs = logs.filter(item => Number(item.est_net_usdt || 0) > 0);
    }

    let displayPeakIdx = -1;
    let displayPeakNet = -Infinity;
    let displayPeakSpread = -Infinity;
    logs.forEach((item, idx) => {
        if (!item || item.pair === "WARMING_UP") return;
        const net = Number(item.est_net_usdt !== undefined ? item.est_net_usdt : -999);
        const sp = Number(item.max_spread_pct || 0);
        if (net > displayPeakNet || (net === displayPeakNet && sp > displayPeakSpread)) {
            displayPeakNet = net;
            displayPeakSpread = sp;
            displayPeakIdx = idx;
        }
    });

    if (logs.length === 0 && filteredCount > 0 && _spreadLogsOffset > 0) {
        _spreadLogsOffset = 0;
        fetchSpreadLogs(true);
        return;
    }

    const backendMatchedPeaks = (!_spreadLogsPeaksOnly || data.peaks_only === true);
    const backendMatchedPositive = (!_spreadLogsPositiveOnly || data.positive_only === true);
    const effectiveTotal = (backendMatchedPeaks && backendMatchedPositive && (logs.length > 0 || _spreadLogsOffset > 0))
        ? filteredCount
        : logs.length;
    const startIdx = logs.length > 0 ? (_spreadLogsOffset + 1) : 0;
    const endIdx = _spreadLogsOffset + logs.length;
    if (pageInfoEl) {
        const filterLabel = (_spreadLogsPositiveOnly && _spreadLogsPeaksOnly)
            ? "profitable peak entries"
            : (_spreadLogsPositiveOnly
                ? "positive-net entries"
                : (_spreadLogsPeaksOnly ? "peak entries" : "entries"));
        pageInfoEl.innerText = `Showing ${startIdx}–${endIdx} of ${effectiveTotal.toLocaleString("en-US")} ${filterLabel}`;
    }
    if (prevBtn) prevBtn.disabled = (_spreadLogsOffset <= 0);
    if (nextBtn) nextBtn.disabled = ((_spreadLogsOffset + logs.length) >= effectiveTotal);

    if (!tbody) return;
    if (logs.length === 0) {
        const emptyMsg = _spreadLogsPositiveOnly
            ? "No positive-net ($0+) opportunities recorded for this selection yet."
            : "No spread log snapshots recorded yet. Collector samples every 1 second.";
        _setDomHtmlIfChanged(tbody, `<tr><td colspan="8" style="text-align:center; color:var(--text-muted); padding:20px;">${emptyMsg}</td></tr>`);
        return;
    }

    const logsHtml = logs.map((item, idx) => {
        const tsEsc = String(item.timestamp_ist || item.timestamp_utc || "--").replace(/</g, "&lt;");
        const pairEsc = String(item.pair || "--").replace(/</g, "&lt;");
        const buyDex = String(item.buy_dex || "").replace(/</g, "&lt;");
        const sellDex = String(item.sell_dex || "").replace(/</g, "&lt;");
        const routeStr = (buyDex && sellDex) ? `${buyDex} -> ${sellDex}` : "N/A";
        const buyP = Number(item.buy_price || 0);
        const sellP = Number(item.sell_price || 0);
        const pDec = ((buyP > 0 && buyP < 10) || pairEsc === "USDC/USDT") ? 4 : 2;
        const buyPStr = buyP > 0 ? `$${buyP.toLocaleString("en-US", { minimumFractionDigits: pDec, maximumFractionDigits: pDec })}` : "--";
        const sellPStr = sellP > 0 ? `$${sellP.toLocaleString("en-US", { minimumFractionDigits: pDec, maximumFractionDigits: pDec })}` : "--";
        const maxSp = Number(item.max_spread_pct || 0);
        const reqSp = Number(item.required_spread_pct || 0);
        const estNet = Number(item.est_net_usdt || 0);
        const isHighestRow = (idx === displayPeakIdx && pairEsc !== "WARMING_UP");
        const isThresholdRow = isSpreadLogPeakOrThresholdRow(item);
        const isPeakHighlighted = isHighestRow || isThresholdRow;
        const rowClass = isHighestRow
            ? ' class="peak-spread-row is-top-peak"'
            : (isPeakHighlighted ? ' class="peak-spread-row"' : "");
        const peakBadgeHtml = isHighestRow ? ' <span class="peak-badge">PEAK</span>' : "";

        const reqNetLog = computeRequiredNetProfitUsdt(item.trade_amount || selectedTradeAmount || 5.0);
        const isLogGreen = maxSp >= reqSp && estNet >= reqNetLog;
        const isLogAmber = !isLogGreen && ((maxSp >= reqSp && estNet <= 0) || (estNet > -0.05 && (maxSp - reqSp) >= -0.10));
        const spColor = isHighestRow ? "#fbbf24" : (isLogGreen ? "#10b981" : (isLogAmber ? "#f59e0b" : "#94a3b8"));
        const netColor = estNet >= reqNetLog ? "#10b981" : (estNet > 0 ? "#34d399" : "#f87171");
        const flowText = formatTokenFlow(pairEsc, false);
        const netTokenStr = formatSignedNetWithToken(estNet, pairEsc, 4);
        return `<tr${rowClass} title="${formatTokenFlow(pairEsc, true)}">
            <td style="font-family:var(--font-mono); font-size:11px; color:#94a3b8;">${tsEsc}</td>
            <td style="font-family:var(--font-mono); font-weight:700; color:#f8fafc;">${pairEsc}${peakBadgeHtml}</td>
            <td style="font-family:var(--font-mono); font-size:11px; color:#94a3b8;">
                <div>${routeStr}</div>
                <div style="font-size:10px; color:#64748b; margin-top:2px;">${flowText}</div>
            </td>
            <td class="num" style="font-family:var(--font-mono); color:#cbd5e1;">${buyPStr}</td>
            <td class="num" style="font-family:var(--font-mono); color:#cbd5e1;">${sellPStr}</td>
            <td class="num peak-spread-val" style="font-family:var(--font-mono); font-weight:700; color:${spColor};">${maxSp >= 0 ? "+" : ""}${maxSp.toFixed(4)}%</td>
            <td class="num" style="font-family:var(--font-mono); color:#cbd5e1;">${reqSp.toFixed(4)}%</td>
            <td class="num" style="font-family:var(--font-mono); font-weight:700; color:${netColor};">${netTokenStr}</td>
        </tr>`;
    }).join("");
    _setDomHtmlIfChanged(tbody, logsHtml);
}

async function fetchSpreadLogs(force = false) {
    const tbody = document.getElementById("spreadLogsTableBody");
    if (!tbody) return;
    if (_isFetchingSpreadLogs && !force) return;
    _isFetchingSpreadLogs = true;
    const controller = _newPollController("spreadLogs");
    try {
        const url = `/api/spread-logs?limit=${_SPREAD_LOGS_PAGE_SIZE}&offset=${_spreadLogsOffset}&pair=${encodeURIComponent(_spreadLogsPair)}&date=${encodeURIComponent(_spreadLogsDate)}&peaks_only=${_spreadLogsPeaksOnly ? "true" : "false"}&positive_only=${_spreadLogsPositiveOnly ? "true" : "false"}`;
        const res = await fetch(url, {
            credentials: "same-origin",
            cache: "no-store",
            signal: controller ? controller.signal : undefined,
        });
        const data = await res.json();
        if (!res.ok || !data || !data.success) {
            const msg = (data && data.message) ? String(data.message).replace(/</g, "&lt;") : `HTTP ${res.status}`;
            _setDomHtmlIfChanged(tbody, `<tr><td colspan="8" style="text-align:center; color:#f59e0b; padding:16px; font-family:var(--font-mono); font-size:11px;">⚠️ ${msg}</td></tr>`);
            return;
        }
        renderSpreadLogsSummaryAndRows(data);
    } catch (err) {
        if (err && err.name === "AbortError") return;
        const msg = (err && err.message) ? String(err.message).replace(/</g, "&lt;") : "Request failed";
        _setDomHtmlIfChanged(tbody, `<tr><td colspan="8" style="text-align:center; color:#f59e0b; padding:16px; font-family:var(--font-mono); font-size:11px;">⚠️ ${msg}</td></tr>`);
    } finally {
        if (_pollAbortControllers.spreadLogs === controller) {
            _pollAbortControllers.spreadLogs = null;
            _isFetchingSpreadLogs = false;
        }
    }
}

// ============================================================
// AUTO-EXECUTE ENGINE — Immediate execution on profitable opportunity
// Runs on every market data update in LIVE/TESTNET mode
// ============================================================

let _autoExecLock = false;         // Prevent concurrent executions
let _autoExecCooldownUntil = 0;   // Timestamp: don't try again until this time
const AUTO_EXEC_COOLDOWN_MS = 15000; // 15s between auto-executions

async function maybeAutoExecute(marketPayload) {
    // Guard 1: Lock — only one execution at a time
    if (_autoExecLock) return;

    // Guard 2: Cooldown
    if (Date.now() < _autoExecCooldownUntil) return;

    // Guard 3: Settings check — auto_trade must be enabled
    const settings = marketPayload.settings || {};
    const autoTradeOn = Boolean(settings.auto_trade);
    if (!autoTradeOn) return;

    // Guard 4: Mode must be LIVE or TESTNET
    const mode = (settings.trading_mode || marketPayload.trading_mode || "MOCK").toUpperCase();
    if (mode !== "LIVE" && mode !== "TESTNET") return;

    // Guard 5: MetaMask wallet must be connected
    if (!metamaskAccount) return;

    // Guard 6: Emergency stop must be off
    const emergencyOn = Boolean(settings.emergency_stop || marketPayload.summary?.emergency_stop);
    if (emergencyOn) return;

    // Guard 7: Best route must be executable and profitable (net_profit_usdt > 0) based on latest scan
    const best = marketPayload.data?.best_route || marketPayload.best_route;
    if (!best || best.execution_status === "QUOTE_ONLY") return;
    const latestNet = Number(best.net_profit_usdt || 0);
    if (latestNet <= 0) return;

    // --- All guards passed — opportunity detected! ---
    console.log(
        `[AUTO-EXEC] Profitable opportunity detected: net=$${latestNet.toFixed(6)} ${getActiveQuoteCurrency(best)} ` +
        `(${best.buy_dex} → ${best.sell_dex}). Triggering immediate execution...`
    );

    _autoExecLock = true;
    try {
        await executeAutoOpportunity(best);
    } catch (err) {
        console.warn("[AUTO-EXEC] Execution error:", err);
    } finally {
        _autoExecLock = false;
        _autoExecCooldownUntil = Date.now() + AUTO_EXEC_COOLDOWN_MS;
    }
}

window._latestPendingSignatureRoute = null;

function buildRouteFromPendingPayload(pending) {
    const fallbackBest = latestMarketData?.best_route || latestMarketData?.data?.best_route || {};
    if (!pending || typeof pending !== "object") return fallbackBest;
    if (pending.buy_dex && pending.sell_dex) {
        return {
            ...fallbackBest,
            ...pending,
            token_pair: pending.token_pair || pending.symbol || fallbackBest.token_pair || currentSelectedSymbol,
            amount_in: Number(pending.amount_in || pending.trade_amount || selectedTradeAmount || fallbackBest.amount_in || 5.0),
        };
    }
    const routeTxt = String(pending.route || "");
    const arrowParts = routeTxt.split(/->|➔/);
    const buyRaw = arrowParts[0] ? arrowParts[0].trim() : (fallbackBest.buy_dex || "");
    let sellRaw = arrowParts[1] ? arrowParts[1].trim() : (fallbackBest.sell_dex || "");
    let pairMatch = routeTxt.match(/\(([^)]+)\)\s*$/);
    if (pairMatch) {
        sellRaw = sellRaw.replace(pairMatch[0], "").trim();
    }
    return {
        ...fallbackBest,
        buy_dex: buyRaw || fallbackBest.buy_dex,
        sell_dex: sellRaw || fallbackBest.sell_dex,
        token_pair: (pairMatch && pairMatch[1]) || pending.token_pair || pending.symbol || fallbackBest.token_pair || currentSelectedSymbol,
        amount_in: Number(pending.amount_in || pending.trade_amount || selectedTradeAmount || fallbackBest.amount_in || 5.0),
        chain_id: Number(pending.chain_id || fallbackBest.chain_id || currentSelectedChainId),
    };
}

async function signPendingRouteInMetaMask(pending = null) {
    const target = buildRouteFromPendingPayload(pending || window._latestPendingSignatureRoute);
    const amt = Number(target?.amount_in || selectedTradeAmount || 5.0);
    return executeMetaMaskOnChainTrade({
        freshRoute: target,
        tradeAmount: amt,
    });
}

async function signPendingRouteFromEl(btnEl) {
    try {
        const raw = btnEl?.getAttribute("data-pending");
        const parsed = raw ? JSON.parse(decodeURIComponent(raw)) : null;
        await signPendingRouteInMetaMask(parsed);
    } catch (err) {
        await signPendingRouteInMetaMask(null);
    }
}

async function executeAutoOpportunity(bestRoute) {
    const customInp = document.getElementById("customTradeInput");
    if (customInp && parseFloat(customInp.value) > 0) {
        selectedTradeAmount = parseFloat(customInp.value);
    }
    const tradeAmt = selectedTradeAmount || Number(bestRoute.amount_in || 10.0);
    window._latestPendingSignatureRoute = buildRouteFromPendingPayload(bestRoute);

    // Step 1: Show status in UI with direct MetaMask sign button (user gesture opens popup reliably)
    showToast(
        `⚡ Auto-Exec: ${bestRoute.buy_dex?.replace("_", " ")} → ${bestRoute.sell_dex?.replace("_", " ")} | Net +$${Number(bestRoute.net_profit_usdt || 0).toFixed(4)}`,
        "success",
        {
            label: "🦊 Sign in MetaMask",
            onClick: () => signPendingRouteInMetaMask(bestRoute),
        }
    );

    // Step 2: IMMEDIATE pre-execution fresh quote + profit recheck from backend
    let freshCheck;
    try {
        const verifyRes = await fetch("/api/trade/verify-profit", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                trade_amount: tradeAmt,
                symbol: bestRoute.token_pair || (currentPairMode === "manual" ? currentSelectedSymbol : ""),
                buy_dex: bestRoute.buy_dex || "",
                sell_dex: bestRoute.sell_dex || "",
                wallet_address: metamaskAccount,
                chain_id: currentSelectedChainId,
            })
        });
        freshCheck = await verifyRes.json();
    } catch (err) {
        console.warn("[AUTO-EXEC] Failed to get fresh profit check:", err);
        return;
    }

    // Step 3: Recheck — still profitable after fresh quote?
    if (!freshCheck.is_profitable || Number(freshCheck.net_profit_usdt || 0) <= 0) {
        console.log(`[AUTO-EXEC] SKIPPED after recheck: ${freshCheck.skip_reason || "INSUFFICIENT_PROFIT"}`);
        showToast(`Auto-Exec skipped: ${freshCheck.skip_reason || "Opportunity disappeared before execution"}`, "warning");
        return;
    }

    const freshNet = Number(freshCheck.net_profit_usdt);
    window._latestPendingSignatureRoute = buildRouteFromPendingPayload(freshCheck);
    console.log(`[AUTO-EXEC] Fresh profit confirmed: net=$${freshNet.toFixed(6)} ${getActiveQuoteCurrency()}. Signing via MetaMask...`);

    showToast(
        `🦊 Ready to Sign: ${freshCheck.buy_dex?.replace("_", " ")} → ${freshCheck.sell_dex?.replace("_", " ")} | Net +$${freshNet.toFixed(4)}`,
        "metamask",
        {
            label: "🦊 Sign in MetaMask",
            onClick: () => signPendingRouteInMetaMask(freshCheck),
        }
    );

    // Step 4: Route to MetaMask non-custodial execution (no server private key)
    // This uses the existing executeMetaMaskOnChainTrade which handles:
    //   - approve token if needed
    //   - swapExactTokensForTokens on buy DEX
    //   - swapExactTokensForTokens on sell DEX
    //   - wait for tx confirmation
    //   - record only on success
    try {
        await executeMetaMaskOnChainTrade({
            autoExec: true,
            tradeAmount: tradeAmt,
            freshRoute: freshCheck,
        });
    } catch (err) {
        if (err && err.code === 4001) {
            showToast("Auto-Exec: MetaMask signature rejected by user.", "warning");
        } else {
            console.warn("[AUTO-EXEC] MetaMask execution failed:", err);
        }
    }
}

let isFetchingMarket = false;
async function fetchMarketData(force = false) {
    if (isFetchingMarket && !force) return;
    isFetchingMarket = true;
    _lastMarketPollAt = Date.now();
    const thisEpoch = currentChainEpoch;
    const thisPairEpoch = currentPairEpoch;
    const thisSettingsVersion = currentSettingsVersion;
    const controller = _newPollController("market");
    const thisChainId = currentSelectedChainId;
    const thisPairMode = currentPairMode;
    const thisSymbol = currentSelectedSymbol;
    const t0 = performance.now();
    try {
        const customInp = document.getElementById("customTradeInput");
        if (customInp && parseFloat(customInp.value) > 0) {
            selectedTradeAmount = parseFloat(customInp.value);
        }
        const params = new URLSearchParams();
        if (selectedTradeAmount) params.append("amount", selectedTradeAmount);
        if (metamaskAccount) params.append("address", metamaskAccount);
        // Always pass user's explicitly selected network ID & pair/mode & pinned route
        params.append("chain_id", thisChainId);
        if (thisPairMode === "auto") {
            params.append("symbol", "AUTO");
        } else if (thisSymbol) {
            params.append("symbol", thisSymbol);
            if (currentSelectedRoute && currentSelectedRoute.buy_dex && currentSelectedRoute.sell_dex &&
                (!currentSelectedRoute.token_pair || currentSelectedRoute.token_pair === thisSymbol)) {
                params.append("buy_dex", currentSelectedRoute.buy_dex);
                params.append("sell_dex", currentSelectedRoute.sell_dex);
            }
        }

        const qs = params.toString();
        const url = `/api/market?${qs}`;
        const res = await fetch(url, {
            cache: "no-store",
            signal: controller ? controller.signal : undefined,
        });
        const json = await res.json();
        if (thisSettingsVersion !== currentSettingsVersion) {
            return;
        }
        AppTime.syncFromPayload(json);

        // Strict Race Condition & Epoch Guard:
        if (
            thisEpoch !== currentChainEpoch ||
            thisChainId !== currentSelectedChainId ||
            thisPairEpoch !== currentPairEpoch ||
            thisSettingsVersion !== currentSettingsVersion
        ) {
            return;
        }
        if (!json.success || !json.data) {
            const rpcBadge = document.getElementById("rpcStatusText");
            if (rpcBadge) rpcBadge.innerText = "RPC Unavailable / Polling Error";
            if (latestMarketData && Date.now() - (latestMarketData._lastSuccessTs || 0) > 30000) {
                latestMarketData.arbitrage_available = false;
                updateDashboardUI({ success: false, data: { arbitrage_available: false, best_route: null } });
            }
            return;
        }

        // Verify response belongs to currentSelectedChainId
        const respChainId = Number(json.data.chain_id || json.settings?.chain_id || json.wallet?.chain_id || thisChainId);
        if (respChainId !== currentSelectedChainId) {
            return;
        }

        const elapsed = Math.round(performance.now() - t0);
        const scanMsRaw = json.mc3_ms != null
            ? Number(json.mc3_ms)
            : (json.scan_ms != null ? Number(json.scan_ms) : (json.data?.scan_ms != null ? Number(json.data.scan_ms) : null));
        const scanMs = (scanMsRaw !== null && Number.isFinite(scanMsRaw)) ? Math.round(scanMsRaw) : elapsed;
        if (window._scanLatencyChainId !== respChainId) {
            window._scanLatencyChainId = respChainId;
            window._scanLatencyHistory = [];
        }
        if (!Array.isArray(window._scanLatencyHistory)) {
            window._scanLatencyHistory = [];
        }
        window._scanLatencyHistory.push(scanMs);
        if (window._scanLatencyHistory.length > 5) {
            window._scanLatencyHistory.shift();
        }
        const sortedLat = [...window._scanLatencyHistory].sort((a, b) => a - b);
        const displayScanMs = sortedLat.length >= 3
            ? sortedLat[Math.floor(sortedLat.length / 2)]
            : scanMs;
        const badge = document.getElementById("latencyBadge");
        if (badge) {
            badge.innerText = `⚡ ${displayScanMs}ms`;
            badge.style.color = displayScanMs < 500 ? "#22c55e" : (displayScanMs < 1000 ? "#38bdf8" : "#f59e0b");
            badge.title = `Scan: ${scanMs}ms (median ${displayScanMs}ms) | API RTT: ${elapsed}ms${json.multicall3_used ? " | Multicall3" : ""}`;
        }
        const scanBadge = document.getElementById("scanLatencyBadge");
        if (scanBadge) {
            scanBadge.innerText = `scan: ${displayScanMs}ms${json.multicall3_used ? " MC3" : ""}`;
            scanBadge.style.color = displayScanMs < 500 ? "#22c55e" : (displayScanMs < 1000 ? "#38bdf8" : "#f59e0b");
            scanBadge.title = `Latest MC3/Scan: ${scanMs}ms | Rolling median: ${displayScanMs}ms | API RTT: ${elapsed}ms`;
        }

        latestMarketData = {
            ...json.data,
            data: json.data,
            market: json.data,
            wallet: json.wallet || {},
            summary: json.summary || {},
            settings: json.settings || {},
            trading_mode: json.summary?.trading_mode || json.settings?.trading_mode || "MOCK",
            has_private_key: Boolean(json.settings?.has_private_key),
            chain_id: respChainId,
            best_route: json.data?.best_route || null,
            _lastSuccessTs: Date.now()
        };
        if (json.wallet && !json.wallet.rpc_error) {
            _recordKnownFundedWallet(json.wallet.eth, json.wallet.total_stable_usdt);
        }
        updateDashboardUI(json);
        const chartSym = json.data?.best_route?.token_pair || json.symbol || currentSelectedSymbol || "";
        updateChart(json.data.prices, chartSym);

        // Periodically refresh client-side Web3 balances via MetaMask
        if (metamaskAccount && typeof fetchClientWalletBalances === "function") {
            if (!clientWalletBalances.updated || Date.now() - clientWalletBalances.updated > 4000) {
                fetchClientWalletBalances(metamaskAccount, currentSelectedChainId);
            }
        }

        // AUTO-EXECUTE: Immediately trigger trade if profitable and auto_trade is on in LIVE/TESTNET
        maybeAutoExecute(json);

    } catch (err) {
        if (err && err.name === "AbortError") return;
        console.warn("[DEX Polling Error]:", err);
        const rpcBadge = document.getElementById("rpcStatusText");
        if (rpcBadge) rpcBadge.innerText = "RPC Unavailable / Polling Error";
        if (latestMarketData && Date.now() - (latestMarketData._lastSuccessTs || 0) > 30000) {
            latestMarketData.arbitrage_available = false;
            updateDashboardUI({ success: false, data: { arbitrage_available: false, best_route: null } });
        }
    } finally {
        if (_pollAbortControllers.market === controller) {
            _pollAbortControllers.market = null;
            isFetchingMarket = false;
        }
    }
}


function updateDashboardUI(payload) {
    const data = payload.data;
    const wallet = payload.wallet || {};
    const summary = payload.summary || {};
    const settings = payload.settings || {};
    const best = data.best_route || {};
    const prices = data.prices || {};
    const reserves = data.reserves || {};

    // 1. Ticker bar (Dynamic Multi-DEX)
    const activeChainId = currentSelectedChainId;
    const effectivePairMode = payload.pair_mode || settings.pair_mode || currentPairMode;
    const sym = best.token_pair || data.token_pair || payload.symbol || settings.symbol || (activeChainId === 8453 ? "WETH/USDC" : "WETH/USDT");
    const configuredSym = payload.configured_symbol || settings.symbol || sym;
    if (effectivePairMode === "auto" && best && best.token_pair && best.buy_dex && best.sell_dex) {
        currentSelectedSymbol = best.token_pair;
        safeStorage.setItem("userSelectedSymbol", best.token_pair);
        persistSelectedRouteToStorage({
            token_pair: best.token_pair,
            buy_dex: best.buy_dex,
            sell_dex: best.sell_dex,
        });
        if (!_latestLiveSpreadBestPair) {
            _latestLiveSpreadBestPair = best.token_pair;
        }
    }
    populatePairSelectors(activeChainId, configuredSym, effectivePairMode);
    if (typeof syncActivePairIndicators === "function") syncActivePairIndicators();
    if (typeof renderLiveSpreadsTable === "function" && (_latestLiveSpreadsRows || []).length > 0) renderLiveSpreadsTable();

    const orderedDexes = buildOrderedDexEntries(payload, data);
    const samplePrice = orderedDexes.length ? orderedDexes[0].spot_price : 0;
    const tickerDec = ((samplePrice > 0 && samplePrice < 10) || sym === "USDC/USDT" || sym === "USDC.e/USDT") ? 4 : 2;

    const tickerContainer = document.getElementById("dynamicDexTickers");
    if (tickerContainer && orderedDexes.length > 0) {
        tickerContainer.innerHTML = orderedDexes.map((d, idx) => {
            const st = getDexStyle(d.dex, idx);
            const isAlt = d.status === "ALT_PAIR";
            const isNoPool = d.status === "NO_POOL";
            const isBuy = !isAlt && !isNoPool && best.buy_dex === d.dex;
            const isSell = !isAlt && !isNoPool && best.sell_dex === d.dex;
            const pairLbl = isAlt && d.available_pair ? d.available_pair : sym;
            const dec = ((d.spot_price > 0 && d.spot_price < 10) || pairLbl === "USDC/USDT" || pairLbl === "USDC.e/USDT") ? 4 : 2;
            const feeBadge = d.is_v3
                ? ` <span style='font-size:9px; color:#f59e0b;'>(${(d.is_dynamic_fee || d.dex === "Camelot_V3") ? "V3 DYNAMIC" : Number(d.fee_pct || 0.05).toFixed(2) + "%"}${d.execution_status === "QUOTE_ONLY" ? " QO" : ""})</span>`
                : "";
            const tag = isBuy
                ? " <span style='font-size:9px; color:#38bdf8;'>(BUY)</span>"
                : (isSell ? " <span style='font-size:9px; color:#22c55e;'>(SELL)</span>" : (isAlt ? " <span style='font-size:9px; color:#c084fc;'>(ALT)</span>" : ""));
            const clickAttr = isAlt && d.available_pair
                ? ` onclick="quickSwitchPair('${d.available_pair}')" title="Click to switch to ${d.available_pair}" style="cursor:pointer;"`
                : "";
            const naLabel = d.na_reason || "N/A";
            const valText = d.spot_price > 0 ? `$${d.spot_price.toFixed(dec)}` : (isNoPool ? naLabel : "--");
            const idAttr = d.dex === "Uniswap_V2" ? ' id="tickerUniswap"' : (d.dex === "SushiSwap_V2" ? ' id="tickerSushiSwap"' : "");
            const lblAttr = d.dex === "Uniswap_V2" ? ' id="tickerUniLabel"' : (d.dex === "SushiSwap_V2" ? ' id="tickerSushiLabel"' : "");
            return `
                <div class="ticker-item"${clickAttr}>
                    <span class="ticker-name"${lblAttr} style="color:${st.border};">${d.label} ${pairLbl}${feeBadge}${tag}</span>
                    <span class="ticker-val"${idAttr}>${valText}</span>
                </div>
            `;
        }).join("");
    }
    populateDexSelectors(
        activeChainId,
        orderedDexes,
        (effectivePairMode === "auto" ? (best.buy_dex || "") : (currentSelectedRoute?.buy_dex || settings.preferred_buy_dex || best.buy_dex || "")),
        (effectivePairMode === "auto" ? (best.sell_dex || "") : (currentSelectedRoute?.sell_dex || settings.preferred_sell_dex || best.sell_dex || ""))
    );

    if (best.spread_usdt !== undefined) {
        const sign = best.spread_usdt >= 0 ? "+" : "";
        setText("tickerSpread", `${sign}$${Number(best.spread_usdt).toFixed(tickerDec)} (${sign}${Number(best.spread_pct || 0).toFixed(2)}%)`);
    }
    if (data.gas_price_gwei !== undefined) {
        const gwei = Number(data.gas_price_gwei);
        const gweiStr = gwei < 0.1 ? gwei.toFixed(3) : gwei.toFixed(1);
        setText("tickerGasPrice", `${gweiStr} Gwei`);
    }
    setText("rpcStatusText", `Live RPC Synced (${AppTime.formatTime()})`);

    // Synchronize Header Chain Select, Settings Select, and Network Cards strictly with currentSelectedChainId
    const chainSelect = document.getElementById("headerChainSelect");
    if (chainSelect && chainSelect.value != currentSelectedChainId) {
        chainSelect.value = currentSelectedChainId;
    }
    const cfgChain = document.getElementById("cfgChainId");
    if (cfgChain && cfgChain.value != currentSelectedChainId) {
        cfgChain.value = currentSelectedChainId;
    }
    if (typeof updateNetworkCardsVisual === "function") {
        updateNetworkCardsVisual(currentSelectedChainId);
    }
    const currentActiveChain = SUPPORTED_CHAINS[currentSelectedChainId] || SUPPORTED_CHAINS[8453];
    setText("stepPill4Name", currentActiveChain.short || currentActiveChain.name);
    setText("execModalSub", `Invoking ${currentActiveChain.name} Smart Router via Web3 RPC`);
    setText("networkSpeedLabel", `${currentActiveChain.short} Speed`);

    // 2. Mode & Auto-trade badges
    const modeSelect = document.getElementById("headerTradingModeSelect");
    if (modeSelect && settings.trading_mode) {
        modeSelect.value = settings.trading_mode;
        if (settings.trading_mode === "LIVE") {
            modeSelect.style.background = "#dc2626";
            modeSelect.style.boxShadow = "0 0 10px rgba(220, 38, 38, 0.5)";
        } else if (settings.trading_mode === "TESTNET") {
            modeSelect.style.background = "#d97706";
            modeSelect.style.boxShadow = "none";
        } else {
            modeSelect.style.background = "#0ea5e9";
            modeSelect.style.boxShadow = "none";
        }
    }
    const modeBadge = document.getElementById("headerTradingModeBadge");
    if (modeBadge) {
        modeBadge.innerText = `${settings.trading_mode} ${settings.trading_mode === "MOCK" ? "(SAFE)" : ""}`;
        modeBadge.className = "badge " + (settings.trading_mode === "LIVE" ? "badge-red" : "badge-green");
    }

    const autoToggle = document.getElementById("headerAutoTradeToggle");
    if (autoToggle) autoToggle.checked = Boolean(settings.auto_trade);
    if (settings.min_profit !== undefined && Number.isFinite(Number(settings.min_profit))) {
        _userMinProfitUsdt = Number(settings.min_profit);
    }
    if (settings.min_net_profit_pct !== undefined && Number.isFinite(Number(settings.min_net_profit_pct))) {
        _userMinNetProfitPct = Number(settings.min_net_profit_pct);
    }

    if (settings.emergency_stop !== undefined) {
        updateEmergencyStopUI(Boolean(settings.emergency_stop));
    }

    // 3. KPI stats
    const isConnected = Boolean(metamaskAccount) || (Boolean(wallet.is_connected) && Boolean(wallet.wallet_address));
    const activeAddress = metamaskAccount || wallet.wallet_address || "";

    const ethPrice = Number(summary.eth_price_usdt || 3000);
    const dispEth = (wallet.eth !== undefined && Number(wallet.eth) > 0) ? Number(wallet.eth) : Number(clientWalletBalances.eth || 0);
    const dispWeth = (wallet.weth !== undefined && Number(wallet.weth) > 0) ? Number(wallet.weth) : Number(clientWalletBalances.weth || 0);
    const dispUsdt = (wallet.usdt !== undefined && Number(wallet.usdt) > 0) ? Number(wallet.usdt) : Number(clientWalletBalances.usdt || 0);
    const clientUsdcSum = Number(clientWalletBalances.usdc || 0) + Number(clientWalletBalances.usdbc || 0) + Number(clientWalletBalances.usdc_e || 0);
    const dispUsdc = (wallet.usdc !== undefined && Number(wallet.usdc) > 0) ? Number(wallet.usdc) : clientUsdcSum;

    const totalStable = dispUsdt + dispUsdc;
    const totalEthEq = (dispEth + dispWeth) * ethPrice;
    const computedBal = totalStable + totalEthEq;
    const totalBal = computedBal > 0 ? computedBal : Number(summary.balance || 0);

    const totalProf = Number(summary.total_profit || 0);
    const totalTrades = Number(summary.total_trades || 0);
    const isEmergency = Boolean(settings.emergency_stop);

    const hasSummary = Boolean(payload && (payload.success || payload.summary || payload.data));
    setText("kpiBalance", hasSummary ? `$${totalBal.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}` : "—");
    setText("kpiProfit", hasSummary ? `${totalProf >= 0 ? "+" : "-"}$${Math.abs(totalProf).toFixed(4)}` : "—");
    const kpiProfEl = document.getElementById("kpiProfit");
    if (kpiProfEl) {
        kpiProfEl.style.color = (!hasSummary || totalProf === 0)
            ? "var(--text-muted)"
            : (totalProf > 0 ? "var(--profit-color)" : "var(--loss-color)");
    }
    setText("kpiTrades", hasSummary ? totalTrades : "—");

    const winRate = Number(summary.win_rate != null ? summary.win_rate : 0);
    const roiVal = Number(summary.roi || 0);
    const gasSpent = Number(summary.total_gas_spent || 0);
    const treasAlloc = Number(summary.treasury_buckets?.total_allocated || (totalProf > 0 ? totalProf : 0));

    setText("kpiWinRate", (hasSummary && totalTrades > 0) ? `${winRate.toFixed(1)}%` : "—");
    const kpiWinEl = document.getElementById("kpiWinRate");
    if (kpiWinEl) {
        kpiWinEl.style.color = (hasSummary && totalTrades > 0) ? "var(--profit-color)" : "var(--text-muted)";
    }
    setText("kpiRoi", hasSummary ? `${roiVal >= 0 ? "+" : ""}${roiVal.toFixed(2)}%` : "—");
    setText("kpiGasSpent", hasSummary ? `$${gasSpent.toFixed(4)}` : "—");
    setText("kpiTreasuryAllocated", hasSummary ? `$${treasAlloc.toFixed(4)}` : "—");

    const bestOppObjPre = payload.data?.best_route || payload.best_route || null;
    const activeDiagQuoteSym = getActiveQuoteCurrency(bestOppObjPre || { token_pair: payload.symbol });
    let engineStatusText = formatStatusWithQuoteCurrency(payload.execution_status || "SCANNING POOLS", activeDiagQuoteSym);
    let statusTitle = engineStatusText;
    let statusSubtitle = "Scanning Liquidity Pools";

    if (isEmergency) {
        statusTitle = "HALTED (EMERGENCY STOP)";
        statusSubtitle = "Kill Switch ON — Toggle OFF in header to unlock trading.";
    } else if (!isConnected && settings.trading_mode === "LIVE") {
        statusTitle = "DISCONNECTED";
        statusSubtitle = "Connect Web3 wallet for LIVE execution.";
    } else if (engineStatusText.includes("INSUFFICIENT BALANCE")) {
        statusTitle = "INSUFFICIENT BALANCE";
        statusSubtitle = engineStatusText.replace(/INSUFFICIENT BALANCE(\s*[-:]\s*|\s*)/i, "").trim() || "Wallet funds insufficient for trade notional or gas.";
    } else if (/^TRADE SKIPPED/i.test(engineStatusText)) {
        statusTitle = "TRADE SKIPPED";
        statusSubtitle = engineStatusText.replace(/^TRADE SKIPPED(\s*[-:]\s*|\s*)/i, "").trim();
    } else if (/^TRADE FAILED/i.test(engineStatusText)) {
        statusTitle = "TRADE FAILED";
        statusSubtitle = engineStatusText.replace(/^TRADE FAILED(\s*[-:]\s*|\s*)/i, "").trim();
    } else if (/^STANDBY/i.test(engineStatusText)) {
        statusTitle = "STANDBY";
        statusSubtitle = engineStatusText.replace(/^STANDBY(\s*[-:]\s*|\s*)/i, "").trim() || "Engine in standby mode";
    } else if (/^BLOCKED/i.test(engineStatusText)) {
        statusTitle = "BLOCKED";
        statusSubtitle = engineStatusText.replace(/^BLOCKED(\s*[-:]\s*|\s*)/i, "").trim() || "Execution blocked";
    } else if (/^PENDING_SIGNATURE/i.test(engineStatusText)) {
        statusTitle = "PENDING SIGNATURE";
        statusSubtitle = engineStatusText.replace(/^PENDING_SIGNATURE(\s*[-:]\s*|\s*)/i, "").trim() || "Profitable route ready; MetaMask signature required.";
    } else if (/^AUTO-TRADING/i.test(engineStatusText)) {
        statusTitle = "AUTO-TRADING";
        statusSubtitle = engineStatusText.replace(/^AUTO-TRADING(\s*[-:]\s*|\s*)/i, "").trim() || "Autonomous Scanning Active";
    } else if (/^READY/i.test(engineStatusText)) {
        statusTitle = "READY";
        statusSubtitle = engineStatusText.replace(/^READY(\s*[-:]\s*|\s*)/i, "").trim() || "Ready for execution";
    } else if (/^ACTIVE/i.test(engineStatusText)) {
        statusTitle = "ACTIVE";
        statusSubtitle = engineStatusText.replace(/^ACTIVE(\s*[-:]\s*|\s*)/i, "").trim() || "Scanning Liquidity Pools";
    } else if (engineStatusText.startsWith("ATOMIC TRADE FILLED")) {
        statusTitle = "ATOMIC TRADE SUCCESSFUL";
        statusSubtitle = "Atomic Arbitrage Executed On-Chain";
    }

    // Header Auto-Trade Badge - never show fake ACTIVE status if engine is in STANDBY/BLOCKED
    const autoBadge = document.getElementById("headerAutoTradeBadge");
    if (autoBadge) {
        if (isEmergency) {
            autoBadge.innerText = "KILL SWITCH ON";
            autoBadge.className = "badge badge-red";
            autoBadge.title = "Kill Switch ON — Toggle OFF in header to unlock trading.";
        } else if (statusTitle.includes("BLOCKED") || statusTitle.includes("HALTED")) {
            autoBadge.innerText = "BLOCKED";
            autoBadge.className = "badge badge-red";
            autoBadge.title = statusSubtitle || "";
        } else if (!settings.auto_trade) {
            autoBadge.innerText = "STANDBY";
            autoBadge.className = "badge badge-red";
        } else if (statusTitle.includes("PENDING")) {
            autoBadge.innerText = "PENDING SIGN";
            autoBadge.className = "badge badge-yellow";
        } else if (statusTitle.includes("STANDBY") || statusTitle.includes("DISCONNECTED")) {
            autoBadge.innerText = "STANDBY";
            autoBadge.className = "badge badge-yellow";
        } else {
            autoBadge.innerText = "ACTIVE";
            autoBadge.className = "badge badge-green";
        }
    }
    updateAutoTradeHeaderReason(payload.auto_trade_status || {
        auto_trade_enabled: Boolean(settings.auto_trade),
        emergency_stop: isEmergency,
        status_code: isEmergency ? "EMERGENCY_STOP_ACTIVE" : statusTitle,
        reason: isEmergency ? "Kill Switch ON — Toggle OFF to unlock" : (payload.last_skip_reason || statusSubtitle || ""),
        execution_status: engineStatusText,
    });

    const kpiStatusEl = document.getElementById("kpiStatus");
    if (kpiStatusEl) {
        kpiStatusEl.innerText = statusTitle;
        if (statusTitle.includes("HALTED") || statusTitle.includes("FAILED") || statusTitle.includes("INSUFFICIENT BALANCE") || statusTitle.includes("BLOCKED")) {
            kpiStatusEl.className = "value text-loss";
        } else if (statusTitle.includes("SKIPPED") || statusTitle.includes("STANDBY") || statusTitle.includes("DISCONNECTED")) {
            kpiStatusEl.className = "value text-yellow";
        } else if (statusTitle.includes("SUCCESSFUL") || statusTitle.includes("FILLED")) {
            kpiStatusEl.className = "value text-profit";
        } else {
            kpiStatusEl.className = "value text-blue";
        }
    }
    const kpiStatusSubEl = document.getElementById("kpiStatusSub");
    if (kpiStatusSubEl) {
        kpiStatusSubEl.innerText = statusSubtitle;
        kpiStatusSubEl.title = statusSubtitle;
    }

    // Live Execution Diagnostics strip on Best Opportunity card
    const oppDiagBox = document.getElementById("oppExecutionDiag");
    const oppDiagBadge = document.getElementById("oppDiagBadge");
    const oppDiagReason = document.getElementById("oppDiagReason");
    const diagSignBtn = document.getElementById("btnDiagSignMetaMask");
    const bestOppObj = payload.data?.best_route || payload.best_route || null;
    const isPendingSig = Boolean(
        statusTitle.includes("PENDING SIGNATURE")
        || /^PENDING_SIGNATURE/i.test(engineStatusText)
        || payload.last_execution_result?.status === "PENDING_SIGNATURE"
    );
    if (isPendingSig) {
        window._latestPendingSignatureRoute = buildRouteFromPendingPayload(payload.last_execution_result || bestOppObj);
    }
    if (diagSignBtn) {
        diagSignBtn.style.display = (isPendingSig && !isEmergency) ? "inline-flex" : "none";
    }
    if (oppDiagBox && oppDiagBadge && oppDiagReason) {
        oppDiagBox.style.display = "block";
        const rawLastReason = payload.last_skip_reason || (payload.last_execution_result && payload.last_execution_result.skip_reason) || "";
        const lastReason = formatStatusWithQuoteCurrency(rawLastReason, activeDiagQuoteSym);
        if (statusTitle.includes("INSUFFICIENT BALANCE")) {
            oppDiagBadge.className = "badge badge-red";
            oppDiagBadge.innerText = "INSUFFICIENT BALANCE";
            oppDiagReason.innerText = lastReason || statusSubtitle;
            oppDiagReason.style.color = "var(--loss-color)";
        } else if (bestOppObj && bestOppObj.profitability_status === "UNREALISTIC_SPREAD_GUARD") {
            oppDiagBadge.className = "badge badge-red";
            oppDiagBadge.innerText = "SPREAD GUARD";
            oppDiagReason.innerText = bestOppObj.skip_reason || "Spread exceeded safety cap on blue-chip pair.";
            oppDiagReason.style.color = "var(--loss-color)";
        } else if (isPendingSig) {
            oppDiagBadge.className = "badge badge-yellow";
            oppDiagBadge.innerText = "PENDING SIGNATURE";
            const pendRoute = window._latestPendingSignatureRoute || {};
            const pendDesc = pendRoute.buy_dex && pendRoute.sell_dex
                ? `Auto-Exec Ready: ${pendRoute.buy_dex.replace("_", " ")} → ${pendRoute.sell_dex.replace("_", " ")} (+$${Number(payload.last_execution_result?.net_profit || pendRoute.net_profit_usdt || 0).toFixed(4)}). Click 'Sign in MetaMask'.`
                : statusSubtitle;
            oppDiagReason.innerText = pendDesc;
            oppDiagReason.style.color = "#f59e0b";
            if (!settings.has_private_key && settings.auto_trade && !isEmergency) {
                showToast(
                    `🦊 Auto-Exec: ${pendRoute.buy_dex?.replace("_", " ") || "DEX"} → ${pendRoute.sell_dex?.replace("_", " ") || "DEX"} | Sign to execute`,
                    "metamask",
                    {
                        label: "🦊 Sign in MetaMask",
                        onClick: () => signPendingRouteInMetaMask(pendRoute),
                    }
                );
            }
        } else if (statusTitle.includes("SKIPPED")) {
            oppDiagBadge.className = "badge badge-yellow";
            oppDiagBadge.innerText = "TRADE SKIPPED";
            oppDiagReason.innerText = lastReason || statusSubtitle;
            oppDiagReason.style.color = "#f59e0b";
        } else if (statusTitle.includes("STANDBY")) {
            oppDiagBadge.className = "badge badge-yellow";
            oppDiagBadge.innerText = "STANDBY";
            oppDiagReason.innerText = statusSubtitle;
            oppDiagReason.style.color = "var(--text-secondary)";
        } else if (statusTitle.includes("SUCCESSFUL") || statusTitle.includes("FILLED")) {
            oppDiagBadge.className = "badge badge-green";
            oppDiagBadge.innerText = "ATOMIC TRADE SUCCESSFUL";
            oppDiagReason.innerText = "Atomic arbitrage successfully executed on-chain.";
            oppDiagReason.style.color = "var(--profit-color)";
        } else if (statusTitle.includes("FAILED")) {
            oppDiagBadge.className = "badge badge-red";
            oppDiagBadge.innerText = "FAILED";
            oppDiagReason.innerText = statusSubtitle;
            oppDiagReason.style.color = "var(--loss-color)";
        } else {
            oppDiagBadge.className = "badge badge-blue";
            oppDiagBadge.innerText = "ACTIVE";
            oppDiagReason.innerText = "Scanning decentralized liquidity pools for profitable spreads...";
            oppDiagReason.style.color = "var(--text-secondary)";
        }
    }

    // 4. Wallet balances
    const walletBadge = document.getElementById("walletAddressBadge");
    if (walletBadge) {
        if (isConnected && activeAddress) {
            const shortAddr = activeAddress.slice(0, 6) + "..." + activeAddress.slice(-4);
            const sourceLabel = (wallet.source === "on-chain-rpc" && wallet.wallet_address) ? "On-Chain" : "Web3";
            walletBadge.innerText = `${shortAddr} (${sourceLabel})`;
            walletBadge.className = "badge badge-green";
        } else {
            walletBadge.innerText = "Wallet Disconnected";
            walletBadge.className = "badge badge-yellow";
        }
    }
    const targetChainInfo = SUPPORTED_CHAINS[activeChainId] || SUPPORTED_CHAINS[8453];
    const nativeSym = targetChainInfo.currency || (targetChainInfo.nativeCurrency ? targetChainInfo.nativeCurrency.symbol : "ETH");
    const [baseSym, quoteSym] = (sym && sym.includes("/")) ? sym.split("/") : ["WETH", getPreferredWalletQuoteSymbol()];

    setText("balETH", `${dispEth.toFixed(4)} ${nativeSym}`);
    setText("balETHusd", `≈ $${(dispEth * ethPrice).toFixed(2)} ${quoteSym}`);
    setText("balWETH", `${dispWeth.toFixed(4)} ${baseSym}`);
    setText("balWETHusd", `≈ $${(dispWeth * ethPrice).toFixed(2)} ${quoteSym}`);
    setText("wrapCardEthBal", `${dispEth.toFixed(4)} ${nativeSym}`);
    setText("wrapCardWethBal", `${dispWeth.toFixed(4)} WETH`);
    setText("balUSDT", `$${dispUsdt.toLocaleString("en-US", { minimumFractionDigits: 2 })} USDT`);
    setText("balUSDC", `$${dispUsdc.toLocaleString("en-US", { minimumFractionDigits: 2 })} USDC`);
    setText("balETHBadge", nativeSym);

    // 5. Best Opportunity card & Multi-Hop Flow Diagram
    if (best.buy_dex) {
        const oppPair = best.token_pair || sym;
        const [oppBase, oppQuote] = (oppPair && oppPair.includes("/")) ? oppPair.split("/") : [baseSym, quoteSym];
        const priceDec = (Number(best.buy_price || 0) < 10 && Number(best.sell_price || 0) < 10) ? 4 : 2;
        setText("oppBuyDex", `${best.buy_dex.replace("_", " ")} (${oppQuote}→${oppBase})`);
        setText("oppBuyPrice", `$${Number(best.buy_price || 0).toFixed(priceDec)}`);
        setText("oppSellDex", `${best.sell_dex.replace("_", " ")} (${oppBase}→${oppQuote})`);
        setText("oppSellPrice", `$${Number(best.sell_price || 0).toFixed(priceDec)}`);
        updateAtomicRoutePreviewBoxes(best, oppPair);
        const spreadSign = best.spread_usdt >= 0 ? "+" : "";
        setText("oppSpread", `${spreadSign}$${Number(best.spread_usdt || 0).toFixed(priceDec)} (${spreadSign}${Number(best.spread_pct || 0).toFixed(2)}%)`);
        setText("oppImpact", `${Number(best.max_price_impact_pct || 0).toFixed(2)}%`);
        setText("oppGas", `$${Number(best.gas_cost_usdt || 0).toFixed(4)} ${oppQuote}`);
        
        const oppNetProfSign = (best.net_profit_usdt || 0) >= 0 ? "+" : "";
        setText("oppNetProfit", `${oppNetProfSign}$${Number(best.net_profit_usdt || 0).toFixed(4)} ${oppQuote} (${oppNetProfSign}${Number(best.net_profit_percent || 0).toFixed(2)}%)`);
        const oppNetProfEl = document.getElementById("oppNetProfit");
        if (oppNetProfEl) {
            oppNetProfEl.style.color = (best.net_profit_usdt || 0) >= 0 ? "var(--profit-color)" : "var(--loss-color)";
        }

        // Multi-Hop Flow Nodes
        setText("flowInputToken", oppQuote);
        setText("flowOutputToken", oppQuote);
        setText("flowBridgeAsset", `${oppBase} BRIDGE`);
        setText("flowInputAmount", `$${Number(best.amount_in || selectedTradeAmount).toFixed(2)} ${oppQuote}`);
        setText("flowImpactSub", `Impact: ${Number(best.max_price_impact_pct || 0.01).toFixed(2)}%`);
        setText("flowOutputProfit", `${oppNetProfSign}$${Math.abs(Number(best.net_profit_usdt || 0)).toFixed(4)} ${oppQuote} (${oppNetProfSign}${Number(best.net_profit_percent || 0).toFixed(2)}%)`);

        const oppBadge = document.getElementById("oppBadge");
        if (oppBadge) {
            oppBadge.innerText = best.is_profitable ? "PROFITABLE" : "LOW PROFIT";
            oppBadge.className = "badge " + (best.is_profitable ? "badge-green" : "badge-yellow");
        }

        // Update Best Route dynamic chain badge and timestamp
        setText("bestRouteChainBadge", (targetChainInfo.short || targetChainInfo.name).toUpperCase());
        setText("bestRouteChainName", `${targetChainInfo.name} • ${oppPair}`);
        const bestRouteTimestamp = document.getElementById("bestRouteTimestamp");
        if (bestRouteTimestamp) {
            const rawTs = data.timestamp_utc || data.timestamp || payload.server_time_utc || payload.timestamp;
            bestRouteTimestamp.innerText = `Updated ${AppTime.formatTime(rawTs)}`;
        }

        // Web Audio chime for new profitable opportunities (12s anti-spam cooldown)
        const currentRouteKey = `${oppPair}:${best.buy_dex}->${best.sell_dex}`;
        if (best.is_profitable && Number(best.net_profit_usdt || 0) > 0) {
            playPositiveSpreadChime(currentRouteKey);
        }
    }

    renderTopOpportunitiesList(
        payload.top_opportunities || data.top_opportunities || [],
        effectivePairMode,
        sym,
        best
    );

    const bestIsQuoteOnly = Boolean(best && best.execution_status === "QUOTE_ONLY");
    ["btnExecuteManual", "btnExecuteSimTab", "btnMetaMaskDirect"].forEach(btnId => {
        const el = document.getElementById(btnId);
        if (!el) return;
        el.disabled = bestIsQuoteOnly;
        el.style.opacity = bestIsQuoteOnly ? "0.45" : "1";
        el.style.cursor = bestIsQuoteOnly ? "not-allowed" : "pointer";
        el.title = bestIsQuoteOnly ? "Deploy V3 Adapter in Settings to execute V3 routes" : "";
    });

    // 6. Dynamic Multi-DEX Pool Cards, Comparison Matrix & Multi-Segment Liquidity Depth Ratio Gauge
    const activeChainInfo = SUPPORTED_CHAINS[activeChainId] || { short: "Base L2" };
    const activeOnlyDexes = orderedDexes.filter(d => d.status === "ACTIVE" && d.spot_price > 0);
    const positiveSpots = activeOnlyDexes.map(d => d.spot_price);
    const minSpot = positiveSpots.length ? Math.min(...positiveSpots) : 0;

    const poolsGrid = document.getElementById("dynamicPoolsGrid");
    if (poolsGrid && orderedDexes.length > 0) {
        poolsGrid.innerHTML = orderedDexes.map((d, idx) => {
            const st = getDexStyle(d.dex, idx);
            const isAlt = d.status === "ALT_PAIR";
            const isNoPool = d.status === "NO_POOL";
            const dispPair = (isAlt && d.available_pair) ? d.available_pair : sym;
            const [dBase, dQuote] = dispPair.includes("/") ? dispPair.split("/") : [baseSym, quoteSym];
            const dDec = ((d.spot_price > 0 && d.spot_price < 10) || dispPair === "USDC/USDT" || dispPair === "USDC.e/USDT") ? 4 : 2;
            const isBuy = !isAlt && !isNoPool && best.buy_dex === d.dex;
            const isSell = !isAlt && !isNoPool && best.sell_dex === d.dex;
            const roleBadge = isBuy
                ? '<span class="badge badge-blue" style="font-size:10px; margin-left:4px;">BEST BUY</span>'
                : (isSell ? '<span class="badge badge-green" style="font-size:10px; margin-left:4px;">BEST SELL</span>' : "");
            const dispBaseRes = (d.is_v3 && d.pool_base_reserve > 0) ? d.pool_base_reserve : d.base_reserve;
            const dispQuoteRes = (d.is_v3 && d.pool_quote_reserve > 0) ? d.pool_quote_reserve : d.quote_reserve;
            const isDyn = Boolean(d.is_dynamic_fee || d.fee_label === "V3 DYNAMIC" || d.dex === "Camelot_V3");
            const v3ProtoTxt = isDyn ? "V3 DYNAMIC" : `V3 ${Number(d.fee_pct || 0.05).toFixed(2)}%`;
            const v3Tooltip = isDyn ? ` title="Algebra Dynamic Fee (${Number(d.fee_pct || 0.01).toFixed(2)}%)"` : "";
            const noPoolLabel = d.na_reason || "NO POOL";
            const noPoolCls = d.na_reason ? "badge-gray" : "badge-red";
            const qoBadge = d.is_v3 && d.execution_status === "QUOTE_ONLY"
                ? `<span class="badge badge-yellow" style="font-size:9px; margin-left:4px;" title="V3 Quoter active (${Number(d.fee_pct || 0.05).toFixed(2)}% tier); configure V3ToV2RouterAdapter for atomic execution">QUOTE_ONLY (${v3ProtoTxt})</span>`
                : (d.is_v3 ? `<span class="badge badge-blue" style="font-size:9px; margin-left:4px;"${v3Tooltip}>${v3ProtoTxt}</span>` : "");
            const srcBadge = isAlt
                ? `<span class="badge" style="background:rgba(192,132,252,0.2); color:#c084fc; font-size:10px; cursor:pointer;" onclick="quickSwitchPair('${d.available_pair}')">ALT: ${d.available_pair} ➔</span>`
                : (isNoPool
                    ? `<span class="badge ${noPoolCls}" style="font-size:10px;">${noPoolLabel}</span>`
                    : (d.source === "on-chain-rpc"
                        ? '<span class="badge badge-green">ON-CHAIN RPC</span>'
                        : '<span class="badge badge-yellow">MOCK SIMULATED</span>'));
            return `
                <div class="pool-card" style="border-top:2px solid ${st.border}; ${isNoPool ? 'opacity:0.6;' : ''}">
                    <div class="pool-card-header">
                        <h3 style="color:${st.border};">${d.label} <span style="font-size:12px; font-weight:normal; color:var(--text-muted);">(${activeChainInfo.short})</span>${roleBadge}${qoBadge}</h3>
                        ${srcBadge}
                    </div>
                    <div class="pool-spot-price">${d.spot_price > 0 ? "$" + d.spot_price.toFixed(dDec) : "--"}</div>
                    <div class="pool-stats-list">
                        <div class="pool-stat-row">
                            <span class="pool-stat-label">${isAlt ? 'Available Pair:' : 'Active Pair:'}</span>
                            <strong class="pool-stat-val">${isNoPool ? '--' : dispPair}</strong>
                        </div>
                        <div class="pool-stat-row">
                            <span class="pool-stat-label">Base Reserve (${dBase}):</span>
                            <strong class="pool-stat-val">${dispBaseRes.toLocaleString("en-US", { maximumFractionDigits: 2 })} ${dBase}</strong>
                        </div>
                        <div class="pool-stat-row">
                            <span class="pool-stat-label">Quote Reserve (${dQuote}):</span>
                            <strong class="pool-stat-val">$${dispQuoteRes.toLocaleString("en-US", { maximumFractionDigits: 0 })} ${dQuote}</strong>
                        </div>
                    </div>
                </div>
            `;
        }).join("");
    }

    setText("dexMatrixPairBadge", sym);
    setText("dexMatrixCount", `${activeOnlyDexes.length}/${orderedDexes.length} Active • ${orderedDexes.length} Configured`);
    const matrixBody = document.getElementById("dexComparisonTableBody");
    if (matrixBody && orderedDexes.length > 0) {
        const matrixHtml = orderedDexes.map((d, idx) => {
            const st = getDexStyle(d.dex, idx);
            const isAlt = d.status === "ALT_PAIR";
            const isNoPool = d.status === "NO_POOL";
            const dispPair = (isAlt && d.available_pair) ? d.available_pair : sym;
            const [dBase, dQuote] = dispPair.includes("/") ? dispPair.split("/") : [baseSym, quoteSym];
            const isBuy = !isAlt && !isNoPool && best.buy_dex === d.dex;
            const isSell = !isAlt && !isNoPool && best.sell_dex === d.dex;
            const dispBaseRes = (d.is_v3 && d.pool_base_reserve > 0) ? d.pool_base_reserve : d.base_reserve;
            const dispQuoteRes = (d.is_v3 && d.pool_quote_reserve > 0) ? d.pool_quote_reserve : d.quote_reserve;
            const isDyn = Boolean(d.is_dynamic_fee || d.fee_label === "V3 DYNAMIC" || d.dex === "Camelot_V3");
            const v3ProtoTxt = isDyn ? "V3 DYNAMIC" : `V3 ${Number(d.fee_pct || 0.05).toFixed(2)}%`;
            const v3Tooltip = isDyn ? ` title="Algebra Dynamic Fee (${Number(d.fee_pct || 0.01).toFixed(2)}%)"` : "";
            const noPoolLabel = d.na_reason || "NO POOL";
            const roleTag = isBuy
                ? ' <span class="pool-pill pool-pill-buy">BUY</span>'
                : (isSell ? ' <span class="pool-pill pool-pill-sell">SELL</span>' : "");
            const altSwitchTag = (isAlt && d.available_pair)
                ? ` <button type="button" class="pool-pill pool-pill-muted" onclick="quickSwitchPair('${d.available_pair}')" style="cursor:pointer;">${d.available_pair}</button>`
                : "";
            const protoCell = isNoPool && d.na_reason
                ? `<span class="pool-pill pool-pill-muted">V2 (Unavail)</span>`
                : (d.is_v3
                    ? `<span class="pool-pill ${isDyn ? "pool-pill-warn" : "pool-pill-proto"}"${v3Tooltip}>${v3ProtoTxt}${d.execution_status === "QUOTE_ONLY" ? " (QO)" : ""}</span>`
                    : `<span class="pool-pill pool-pill-muted">V2 ${Number(d.fee_pct !== undefined ? d.fee_pct : 0.30).toFixed(2)}%</span>`);
            const srcBadgeCls = isNoPool ? (d.na_reason ? "pool-pill-muted" : "pool-pill-err") : (d.source === "on-chain-rpc" ? "pool-pill-rpc" : "pool-pill-warn");
            const srcTxt = isNoPool ? noPoolLabel : (d.source === "on-chain-rpc" ? "RPC" : "MOCK");
            return `
                <tr${isNoPool ? ' style="opacity:0.55;"' : ''}>
                    <td><span class="reserves-dex-cell"><span class="depth-dot" style="background:${st.border};"></span><strong class="reserves-dex-name">${d.label}</strong>${roleTag}${altSwitchTag}</span></td>
                    <td class="num reserves-num">${isNoPool ? "--" : `${dispBaseRes.toLocaleString("en-US", { maximumFractionDigits: 2 })} ${dBase}`}</td>
                    <td class="num reserves-num">${isNoPool ? "--" : `$${dispQuoteRes.toLocaleString("en-US", { maximumFractionDigits: 0 })} ${dQuote}`}</td>
                    <td>${protoCell}</td>
                    <td class="num"><span class="pool-pill ${srcBadgeCls}">${srcTxt}</span></td>
                </tr>
            `;
        }).join("");
        _setDomHtmlIfChanged(matrixBody, matrixHtml);
    }

    // Live Multi-DEX Pool Depth Ratio Gauge (scoped to pools active on current sym)
    const depthDexes = activeOnlyDexes.length > 0 ? activeOnlyDexes : orderedDexes;
    const getDepthQuoteVal = (d) => {
        if (d.is_v3 && d.pool_tvl_usd > 0) return Number(d.pool_tvl_usd);
        if (d.is_v3 && d.pool_quote_reserve > 0) return Number(d.pool_quote_reserve);
        return Math.max(0, Number(d.quote_reserve || 0));
    };
    const totalPoolDepth = depthDexes.reduce((acc, d) => acc + Math.max(0, getDepthQuoteVal(d)), 0);
    const depthBarContainer = document.getElementById("depthBarContainer");
    const depthLabelsGrid = document.getElementById("depthLabelsGrid");

    if (depthDexes.length > 0 && depthBarContainer && depthLabelsGrid) {
        const shares = depthDexes.map(d =>
            totalPoolDepth > 0 ? (Math.max(0, getDepthQuoteVal(d)) / totalPoolDepth) * 100.0 : (100.0 / depthDexes.length)
        );
        const barHtml = depthDexes.map((d, idx) => {
            const st = getDexStyle(d.dex, idx);
            const pct = shares[idx];
            return `<div style="width:${pct.toFixed(1)}%; background:${st.border}; transition:width 0.5s ease;" title="${d.label} Pool Depth (${pct.toFixed(1)}%)"></div>`;
        }).join("");
        _setDomHtmlIfChanged(depthBarContainer, barHtml);

        const legendHtml = depthDexes.map((d, idx) => {
            const st = getDexStyle(d.dex, idx);
            const pct = Math.round(shares[idx]);
            const qDisp = getDepthQuoteVal(d);
            return `<span class="depth-legend-item"><span class="depth-dot" style="background:${st.border};"></span><span class="depth-dex-name">${d.label}</span><span class="depth-dex-val">$${qDisp.toLocaleString("en-US", { maximumFractionDigits: 0 })} (${pct}%)</span></span>`;
        }).join("");
        _setDomHtmlIfChanged(depthLabelsGrid, legendHtml);

        setText("depthRatioSummary", `$${totalPoolDepth.toLocaleString("en-US", { maximumFractionDigits: 0 })} Total`);
    }

    // 7. Arbitrage tab breakdown — keep synced with active best_route or latest unified /api/arbitrage/quote
    if (best && best.buy_dex && effectivePairMode === "manual") {
        if (!currentSelectedRoute || !currentSelectedRoute.buy_dex || !currentSelectedRoute.sell_dex) {
            persistSelectedRouteToStorage({
                token_pair: best.token_pair || sym,
                buy_dex: best.buy_dex,
                sell_dex: best.sell_dex,
            });
        }
    }
    const customInp = document.getElementById("customTradeInput");
    if (customInp && parseFloat(customInp.value) > 0) {
        selectedTradeAmount = parseFloat(customInp.value);
    }
    const tradeAmtDisplay = selectedTradeAmount || best?.amount_in || 5.0;
    renderExecutionPlanFromRoute(best && best.buy_dex ? best : null, tradeAmtDisplay, payload);
}

function getPreferredWalletQuoteSymbol() {
    const usdc = Number((clientWalletBalances && clientWalletBalances.usdc) || (latestMarketData?.wallet?.usdc) || 0);
    const usdt = Number((clientWalletBalances && clientWalletBalances.usdt) || (latestMarketData?.wallet?.usdt) || 0);
    if (usdc > 0 && usdt <= 0) return "USDC";
    if (usdt > 0 && usdc <= 0) return "USDT";
    if (usdc > 0 && usdt > 0) return usdc >= usdt ? "USDC" : "USDT";
    return "USD";
}

function getActiveQuoteCurrency(routeObj) {
    const explicitTok = String(routeObj?.funding_token || routeObj?.quote_symbol || "").trim().toUpperCase();
    if (explicitTok && explicitTok !== "AUTO") {
        return explicitTok;
    }
    const pairStr = String(
        routeObj?.token_pair
        || routeObj?.pair
        || (currentPairMode === "manual" ? currentSelectedSymbol : "")
        || latestMarketData?.symbol
        || ""
    );
    if (pairStr.includes("/")) {
        return pairStr.split("/")[1].trim() || getPreferredWalletQuoteSymbol();
    }
    return getPreferredWalletQuoteSymbol();
}

function formatStatusWithQuoteCurrency(text, quoteSym) {
    const raw = String(text || "");
    const q = String(quoteSym || "").trim();
    if (!raw || !q) return raw;
    return raw
        .replace(/(\bNet:\s*[-+]?\$[0-9.]+\s*)(?:USDT|USDC|USD)\b/gi, `$1${q}`)
        .replace(/(\bbelow minimum\s*\(\s*\$[0-9.]+\s*)(?:USDT|USDC|USD)(\s*\))/gi, `$1${q}$2`)
        .replace(/(\bNet\s*[-+]?\$[0-9.]+\s*<\s*Min\s*\$[0-9.]+\s*)(?:USDT|USDC|USD)\b/gi, `$1${q}`)
        .replace(/(\bNet\s*[-+]?\$[0-9.]+\s*)(?:USDT|USDC|USD)(\s+is below threshold\s*\(\s*\$[0-9.]+\s*)(?:USDT|USDC|USD)(\s*\))/gi, `$1${q}$2${q}$3`);
}

function formatDexProtocolFeesLabel(buyFeePct, sellFeePct, isV3Route = false) {
    const b = Number(buyFeePct);
    const s = Number(sellFeePct);
    if (!Number.isFinite(b) || !Number.isFinite(s)) return "DEX Protocol Fees (0.30% × 2):";
    const fmt = (v) => (v < 0.1 ? v.toFixed(2) : v.toFixed(2));
    const v3Tag = isV3Route ? " V3" : "";
    if (Math.abs(b - s) < 0.0001) {
        return `DEX Protocol Fees (${fmt(b)}% × 2${v3Tag}):`;
    }
    return `DEX Protocol Fees (${fmt(b)}% + ${fmt(s)}%${v3Tag}):`;
}

let _latestExecutionPlanState = null;

function getActiveSlippagePct() {
    const activeSlipBtn = document.querySelector(".slippage-btn.active");
    if (activeSlipBtn) {
        const parsedBtn = parseFloat(String(activeSlipBtn.innerText || "").replace("%", ""));
        if (Number.isFinite(parsedBtn) && parsedBtn > 0) return parsedBtn;
    }
    const cfgVal = parseFloat(document.getElementById("cfgSlippage")?.value || "");
    if (Number.isFinite(cfgVal) && cfgVal > 0) return cfgVal;
    const stored = parseFloat(safeStorage.getItem("userSlippagePct") || "");
    if (Number.isFinite(stored) && stored > 0) return stored;
    return 0.5;
}

function renderExecutionPlanFromRoute(bestRoute, targetAmount, marketMeta = null) {
    const amt = Number(targetAmount || bestRoute?.amount_in || selectedTradeAmount || 5.0);
    const quoteSym = getActiveQuoteCurrency(bestRoute);
    const isStale = Boolean(
        !marketMeta?.is_unified_quote
        && latestMarketData
        && latestMarketData._lastSuccessTs
        && (Date.now() - latestMarketData._lastSuccessTs > 30000)
    );
    const availFlag = marketMeta?.arbitrage_available !== undefined ? marketMeta.arbitrage_available : latestMarketData?.arbitrage_available;

    setText("arbAmountIn", `$${amt.toFixed(4)} ${quoteSym}`);
    setText("customTradeNotionalToken", quoteSym);

    const netHighlightBox = document.getElementById("arbNetHighlightBox");
    const netProfEl = document.getElementById("arbNetProfit");
    const swapDiffEl = document.getElementById("arbSwapDiff");
    const gapEl = document.getElementById("arbGapToProfit");

    if (!bestRoute || !bestRoute.buy_dex || !bestRoute.sell_dex || availFlag === false || isStale) {
        _latestExecutionPlanState = null;
        setText("arbPlanTypeTag", "(Live Preview Only)");
        setText("arbRouteText", isStale ? "Quote stale (re-fetching...)" : "Scanning best route...");
        setText("arbSwapGivesLabel", "After DEX Fee $0.0000");
        setText("arbAmountOut", "—");
        setText("arbSwapDiff", "—");
        if (swapDiffEl) swapDiffEl.style.color = "var(--text-muted)";
        setText("arbGasCost", "—");
        setText("arbGapToProfit", "—");
        if (gapEl) gapEl.style.color = "var(--text-muted)";
        setText("arbNetExecLabel", "If Executed Now:");
        setText("arbNetProfit", isStale ? "Quote stale" : "—");
        if (netProfEl) netProfEl.style.color = "var(--text-muted)";
        if (netHighlightBox) {
            netHighlightBox.classList.remove("is-loss");
            netHighlightBox.classList.add("is-neutral");
        }
        const planBadge = document.getElementById("arbPlanBadge");
        if (planBadge) {
            const nextB = isStale ? "QUOTE STALE" : "STANDBY";
            if (planBadge.textContent !== nextB) planBadge.textContent = nextB;
            planBadge.className = "badge badge-yellow";
        }
        return;
    }

    const activePair = bestRoute.token_pair || bestRoute.pair || currentSelectedSymbol || "";
    const pairPrefix = activePair ? `${activePair} • ` : "";
    setText("arbRouteText", `${pairPrefix}${bestRoute.buy_dex.replace("_", " ")} ➔ ${bestRoute.sell_dex.replace("_", " ")} (${formatTokenFlow(activePair || quoteSym, false)})`);
    setText("arbPlanTypeTag", "(Live Preview Only)");

    const buyFeePct = Number(bestRoute.buy_fee_pct !== undefined ? bestRoute.buy_fee_pct : 0.30);
    const sellFeePct = Number(bestRoute.sell_fee_pct !== undefined ? bestRoute.sell_fee_pct : 0.30);
    const feeTotalRatio = (buyFeePct + sellFeePct) / 100.0;
    const isExact = Boolean(bestRoute.amount_in && Math.abs(Number(bestRoute.amount_in) - amt) <= 0.001 && bestRoute.gross_return_usdt !== undefined && bestRoute.net_profit_usdt !== undefined);

    let grossOut, gasCost, netProf, netPct, dexFeesVal;
    if (isExact) {
        grossOut = Number(bestRoute.gross_return_usdt);
        gasCost = Number(bestRoute.gas_cost_usdt ?? 0.012);
        netProf = Number(bestRoute.net_profit_usdt);
        netPct = Number(bestRoute.net_profit_percent ?? ((netProf / amt) * 100.0));
        dexFeesVal = Number(bestRoute.dex_fees_usdt !== undefined ? bestRoute.dex_fees_usdt : (amt * feeTotalRatio));
    } else {
        const baseAmt = Number(bestRoute.amount_in || amt);
        const spreadPct = Number(bestRoute.spread_pct || 0.0);
        const netSpreadRatio = (spreadPct / 100.0) - feeTotalRatio;
        grossOut = amt * (1.0 + netSpreadRatio);
        gasCost = Number(bestRoute.gas_cost_usdt !== undefined ? bestRoute.gas_cost_usdt : (baseAmt > 0 ? Math.min(0.25, Math.max(0.0001, amt * 0.0005)) : 0.012));
        netProf = (grossOut - amt) - gasCost;
        netPct = (netProf / amt) * 100.0;
        dexFeesVal = amt * feeTotalRatio;
    }

    const swapDiff = grossOut - amt;
    const reqMinNet = Number(bestRoute.required_net_profit_usdt || marketMeta?.required_net_profit_usdt || computeRequiredNetProfitUsdt(amt));
    const gapNeeded = netProf - reqMinNet;

    setText("arbSwapGivesLabel", `After DEX Fee $${dexFeesVal.toFixed(4)}`);
    setText("arbAmountOut", `$${grossOut.toFixed(4)} ${quoteSym}`);
    setText("arbSwapDiff", `${swapDiff >= 0 ? "+" : "-"}$${Math.abs(swapDiff).toFixed(4)} ${quoteSym}`);
    if (swapDiffEl) {
        swapDiffEl.style.color = swapDiff > 0 ? "var(--profit-color)" : (swapDiff < 0 ? "var(--loss-color)" : "var(--text-muted)");
    }
    setText("arbGasCost", `-$${Math.abs(gasCost).toFixed(4)} ${quoteSym}`);
    setText("arbMinNetLabel", `(Min Net: $${reqMinNet.toFixed(4)} ${quoteSym})`);

    if (netProf >= reqMinNet) {
        setText("arbGapToProfit", "Target Reached");
        if (gapEl) gapEl.style.color = "var(--profit-color)";
    } else {
        setText("arbGapToProfit", `-$${Math.abs(gapNeeded).toFixed(4)} ${quoteSym} needed`);
        if (gapEl) gapEl.style.color = "var(--loss-color)";
    }

    const netSign = netProf >= 0 ? "+" : "-";
    const pctSign = netPct >= 0 ? "+" : "-";
    setText("arbNetProfit", `${netSign}$${Math.abs(netProf).toFixed(4)} ${quoteSym} (${pctSign}${Math.abs(netPct).toFixed(2)}%)`);
    if (netProf > 0) {
        setText("arbNetExecLabel", "If Executed Now (Est. Profit):");
        if (netProfEl) netProfEl.style.color = "var(--profit-color)";
        if (netHighlightBox) {
            netHighlightBox.classList.remove("is-loss", "is-neutral");
        }
    } else if (netProf < 0) {
        setText("arbNetExecLabel", "If Executed Now (Preview Loss):");
        if (netProfEl) netProfEl.style.color = "var(--loss-color)";
        if (netHighlightBox) {
            netHighlightBox.classList.remove("is-neutral");
            netHighlightBox.classList.add("is-loss");
        }
    } else {
        setText("arbNetExecLabel", "If Executed Now:");
        if (netProfEl) netProfEl.style.color = "var(--text-muted)";
        if (netHighlightBox) {
            netHighlightBox.classList.remove("is-loss");
            netHighlightBox.classList.add("is-neutral");
        }
    }

    const activeSlipPct = Number(bestRoute?.slippage_pct ?? getActiveSlippagePct() ?? 0.5);
    const slippageBufferUsdt = Number((grossOut * (activeSlipPct / 100.0)).toFixed(6));
    const displayedPair = activePair || currentSelectedSymbol || "WETH/USDT";
    const displayedRouteLabel = `${displayedPair} • ${bestRoute.buy_dex.replace("_", " ")} ➔ ${bestRoute.sell_dex.replace("_", " ")}`;
    _latestExecutionPlanState = {
        pair: displayedPair,
        buy_dex: String(bestRoute.buy_dex || ""),
        sell_dex: String(bestRoute.sell_dex || ""),
        amount_usdt: amt,
        gross_return_usdt: grossOut,
        gross_profit_usdt: swapDiff,
        gas_cost_usdt: gasCost,
        dex_fees_usdt: dexFeesVal,
        slippage_pct: activeSlipPct,
        slippage_buffer_usdt: slippageBufferUsdt,
        net_profit_usdt: netProf,
        net_profit_percent: netPct,
        quote_sym: quoteSym,
        route_label: displayedRouteLabel,
        best_route: { ...bestRoute, amount_in: amt, gross_return_usdt: grossOut, gas_cost_usdt: gasCost, net_profit_usdt: netProf, slippage_pct: activeSlipPct },
    };

    const planBadge = document.getElementById("arbPlanBadge");
    if (planBadge) {
        if (bestRoute.execution_status === "QUOTE_ONLY") {
            if (planBadge.textContent !== "QUOTE_ONLY") planBadge.textContent = "QUOTE_ONLY";
            planBadge.className = "badge badge-yellow";
        } else {
            const nextBadge = netProf >= reqMinNet ? "OPTIMAL ROUTE" : `STANDBY (< $${reqMinNet.toFixed(4)})`;
            if (planBadge.textContent !== nextBadge) planBadge.textContent = nextBadge;
            planBadge.className = "badge " + (netProf >= reqMinNet ? "badge-green" : "badge-yellow");
        }
    }
}

let isFetchingUnifiedQuote = false;
async function fetchUnifiedArbitrageQuote(force = false) {
    if (isFetchingUnifiedQuote && !force) return null;
    isFetchingUnifiedQuote = true;
    const thisEpoch = currentChainEpoch;
    const thisPairEpoch = currentPairEpoch;
    const thisSettingsVersion = currentSettingsVersion;
    const controller = _newPollController("unifiedQuote");
    const thisChainId = currentSelectedChainId;
    try {
        const params = new URLSearchParams();
        params.set("chain_id", String(thisChainId));
        params.set("amount", String(selectedTradeAmount || 5.0));
        if (currentPairMode === "auto") {
            params.set("symbol", "AUTO");
        } else if (currentSelectedSymbol) {
            params.set("symbol", currentSelectedSymbol);
            if (currentSelectedRoute && currentSelectedRoute.buy_dex && currentSelectedRoute.sell_dex &&
                (!currentSelectedRoute.token_pair || currentSelectedRoute.token_pair === currentSelectedSymbol)) {
                params.set("buy_dex", currentSelectedRoute.buy_dex);
                params.set("sell_dex", currentSelectedRoute.sell_dex);
            }
        }
        const res = await fetch(`/api/arbitrage/quote?${params.toString()}`, {
            cache: "no-store",
            signal: controller ? controller.signal : undefined,
        });
        const q = await res.json();
        if (thisEpoch !== currentChainEpoch || thisChainId !== currentSelectedChainId || thisPairEpoch !== currentPairEpoch || thisSettingsVersion !== currentSettingsVersion) {
            return null;
        }
        if (!q || !q.success || !q.best_route) return null;
        latestMarketData = latestMarketData || {};
        latestMarketData.best_route = q.best_route;
        latestMarketData.token_pair = q.pair || q.symbol || currentSelectedSymbol;
        latestMarketData.trading_mode = q.trading_mode || latestMarketData.trading_mode;
        latestMarketData._lastSuccessTs = Date.now();
        const qPairKey = String(q.pair || q.symbol || currentSelectedSymbol || "").trim();
        const qBreakEven = Number(q.break_even_pct || q.required_spread_pct || q.best_route.break_even_pct || 0);
        if (qPairKey && qBreakEven > 0) {
            _liveSpreadThresholdByPair[qPairKey] = qBreakEven;
            if (qPairKey === _selectedLiveSpreadChartPair || (_liveSpreadChartMode === "AUTO" && qPairKey === _latestLiveSpreadBestPair)) {
                renderLiveSpreadChart();
            }
        }
        if (q.min_net_profit_pct !== undefined && Number.isFinite(Number(q.min_net_profit_pct))) {
            _userMinNetProfitPct = Number(q.min_net_profit_pct);
        }
        renderExecutionPlanFromRoute(q.best_route, q.trade_amount || selectedTradeAmount, {
            is_unified_quote: true,
            arbitrage_available: true,
            trading_mode: q.trading_mode,
            required_net_profit_usdt: q.required_net_profit_usdt,
        });
        return q;
    } catch (e) {
        if (e && e.name === "AbortError") return null;
        return null;
    } finally {
        if (_pollAbortControllers.unifiedQuote === controller) {
            _pollAbortControllers.unifiedQuote = null;
            isFetchingUnifiedQuote = false;
        }
    }
}

function setText(id, text) {
    const el = document.getElementById(id);
    const next = String(text ?? "");
    if (el && el.textContent !== next) {
        el.textContent = next;
    }
}

// ============================================================
// SIMULATION & ATOMIC EXECUTION ACTIONS
// ============================================================

function getExecutionPlanProvenance(bestRoute, targetAmount, isStale) {
    if (isStale) {
        return "(Quote Stale)";
    }
    const currentMode = (latestMarketData && latestMarketData.trading_mode) || (bestRoute && bestRoute.trading_mode) || "MOCK";
    if (!bestRoute || !bestRoute.buy_dex || latestMarketData?.arbitrage_available === false) {
        return "(Quote Unavailable)";
    }
    const isExact = Boolean(
        bestRoute.amount_in &&
        Math.abs(bestRoute.amount_in - targetAmount) <= 0.001 &&
        bestRoute.gross_return_usdt !== undefined &&
        bestRoute.net_profit_usdt !== undefined
    );
    const isRealOnChain = (bestRoute.source === "on-chain-rpc" || bestRoute.source === "rpc");

    // Strictly enforce: ONLY fresh, exact quotes in LIVE mode with confirmed on-chain RPC reserves
    if (currentMode === "LIVE" && isRealOnChain && isExact) {
        return "(Verified On-Chain Quote)";
    }
    // Any MOCK mode quote or simulated fallback pool is truthfully marked as a MOCK simulation
    if (currentMode === "MOCK" || bestRoute.source === "simulated-pool" || bestRoute.is_simulated) {
        return "(Simulation Quote — MOCK)";
    }
    // Scaling or non-matching amount in LIVE mode:
    return "(Illustrative Estimate)";
}

function updateExecutionPlanForAmount(amount) {
    if (!amount || amount <= 0) return;
    const isStale = Boolean(latestMarketData && latestMarketData._lastSuccessTs && (Date.now() - latestMarketData._lastSuccessTs > 30000));
    const bestRoute = !isStale && latestMarketData && latestMarketData.best_route;
    renderExecutionPlanFromRoute(bestRoute && bestRoute.buy_dex ? bestRoute : null, amount, latestMarketData);
}

let _settingsSyncTimer = null;
function persistUserSettingsPatch(patch, debounceMs = 250, onSynced = null) {
    const syncVer = bumpSettingsVersion("settings_patch");
    if (!currentAuthUser || !patch || typeof patch !== "object") {
        if (typeof onSynced === "function") onSynced(syncVer, null);
        return;
    }
    const send = () => {
        fetch("/api/settings", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(patch),
        })
            .then(res => res.json().catch(() => null))
            .then(json => {
                if (syncVer !== currentSettingsVersion) return;
                if (json && json.success && json.settings) {
                    if (json.settings.trade_amount && Number(json.settings.trade_amount) > 0) {
                        selectedTradeAmount = Number(json.settings.trade_amount);
                        safeStorage.setItem("customTradeAmount", String(selectedTradeAmount));
                    }
                }
                if (typeof onSynced === "function") onSynced(syncVer, json);
            })
            .catch(() => {
                if (syncVer === currentSettingsVersion && typeof onSynced === "function") {
                    onSynced(syncVer, null);
                }
            });
    };
    if (debounceMs <= 0) {
        if (_settingsSyncTimer) {
            clearTimeout(_settingsSyncTimer);
            _settingsSyncTimer = null;
        }
        send();
        return;
    }
    if (_settingsSyncTimer) clearTimeout(_settingsSyncTimer);
    _settingsSyncTimer = setTimeout(send, debounceMs);
}

function _refreshQuotesAfterSettingsSync() {
    fetchUnifiedArbitrageQuote(true);
    if (typeof fetchLiveSpreads === "function") fetchLiveSpreads(true);
    fetchMarketData(true);
    if (typeof fetchMultiPairData === "function") fetchMultiPairData(true);
    if (typeof fetchAutoTradeStatus === "function") fetchAutoTradeStatus();
}

function selectTradeSize(amount) {
    selectedTradeAmount = amount;
    safeStorage.setItem("customTradeAmount", amount);
    document.querySelectorAll(".size-btn").forEach(btn => {
        const btnVal = parseFloat(btn.innerText.replace("$", ""));
        btn.classList.toggle("active", Math.abs(btnVal - amount) < 0.0001);
    });
    document.querySelectorAll(".size-pct-pill, .btn-max-safe").forEach(btn => {
        btn.classList.remove("active");
    });
    const quoteSym = getActiveQuoteCurrency(latestMarketData?.best_route);
    const inp = document.getElementById("customTradeInput");
    if (inp) inp.value = amount;
    const cfgAmt = document.getElementById("cfgTradeAmount");
    if (cfgAmt) cfgAmt.value = amount;
    const dashLbl = document.getElementById("dashSizingLabel");
    if (dashLbl) dashLbl.innerText = `$${Number(amount).toFixed(2)} ${quoteSym}`;
    updateExecutionPlanForAmount(amount);
    persistUserSettingsPatch({ trade_amount: Number(amount) }, 150, _refreshQuotesAfterSettingsSync);
}

function selectMaxSafeSize() {
    let available = 0;
    if (clientWalletBalances && (clientWalletBalances.usdt > 0 || clientWalletBalances.usdc > 0)) {
        available = clientWalletBalances.usdt + clientWalletBalances.usdc;
    } else if (latestMarketData && latestMarketData.wallet) {
        available = Number(latestMarketData.wallet.total_stable_usdt || 0);
    }
    const quoteSym = getActiveQuoteCurrency(latestMarketData?.best_route);
    if (available <= 0.0) {
        showToast(`Wallet has $0.00 ${quoteSym}. Deposit funds or connect MetaMask.`, "warning");
        return;
    }
    const safeAmt = Math.floor(available * 0.95 * 10000) / 10000;
    selectedTradeAmount = Math.max(0.0001, safeAmt);
    safeStorage.setItem("customTradeAmount", selectedTradeAmount);
    document.querySelectorAll(".size-btn").forEach(btn => {
        btn.classList.toggle("active", btn.classList.contains("btn-max-safe"));
    });
    const inp = document.getElementById("customTradeInput");
    if (inp) inp.value = selectedTradeAmount.toFixed(4);
    const cfgAmt = document.getElementById("cfgTradeAmount");
    if (cfgAmt) cfgAmt.value = selectedTradeAmount.toFixed(4);
    const dashLbl = document.getElementById("dashSizingLabel");
    if (dashLbl) dashLbl.innerText = `$${selectedTradeAmount.toFixed(4)} ${quoteSym}`;
    updateExecutionPlanForAmount(selectedTradeAmount);
    persistUserSettingsPatch({ trade_amount: selectedTradeAmount }, 150, _refreshQuotesAfterSettingsSync);
    playTerminalSound("test");
    showToast(`Set trade size to max safe balance (95%): $${selectedTradeAmount.toFixed(4)} ${quoteSym}`, "success");
}

function selectSizingPercentage(pct) {
    let available = 0;
    if (clientWalletBalances && (clientWalletBalances.usdt > 0 || clientWalletBalances.usdc > 0)) {
        available = clientWalletBalances.usdt + clientWalletBalances.usdc;
    } else if (latestMarketData && latestMarketData.wallet) {
        available = Number(latestMarketData.wallet.total_stable_usdt || 0);
    }
    const quoteSym = getActiveQuoteCurrency(latestMarketData?.best_route);
    if (available <= 0.0) {
        showToast(`Wallet has $0.00 ${quoteSym}. Deposit funds or connect MetaMask.`, "warning");
        return;
    }
    const factor = Math.min(1.0, pct / 100.0);
    const amt = Math.floor(available * factor * 10000) / 10000;
    selectedTradeAmount = Math.max(0.0001, amt);
    safeStorage.setItem("customTradeAmount", selectedTradeAmount);

    document.querySelectorAll(".size-btn").forEach(btn => btn.classList.remove("active"));
    const activePill = document.getElementById(`pctBtn${pct}`);
    if (activePill) activePill.classList.add("active");

    const inp = document.getElementById("customTradeInput");
    if (inp) inp.value = selectedTradeAmount.toFixed(4);
    const cfgAmt = document.getElementById("cfgTradeAmount");
    if (cfgAmt) cfgAmt.value = selectedTradeAmount.toFixed(4);
    const dashLbl = document.getElementById("dashSizingLabel");
    if (dashLbl) dashLbl.innerText = `$${selectedTradeAmount.toFixed(4)} ${quoteSym} (${pct}%)`;
    updateExecutionPlanForAmount(selectedTradeAmount);
    persistUserSettingsPatch({ trade_amount: selectedTradeAmount }, 150, _refreshQuotesAfterSettingsSync);
    playTerminalSound("test");
    showToast(`Set trade size to ${pct}%: $${selectedTradeAmount.toFixed(4)} ${quoteSym}`, "success");
}

let customAmountDebounceTimer = null;
function onCustomAmountChange() {
    const inp = document.getElementById("customTradeInput");
    if (inp) {
        const val = parseFloat(inp.value) || 0;
        if (val > 0) {
            selectedTradeAmount = val;
            safeStorage.setItem("customTradeAmount", val);
            const cfgAmt = document.getElementById("cfgTradeAmount");
            if (cfgAmt) cfgAmt.value = val;
        }
        document.querySelectorAll(".size-btn").forEach(btn => {
            const btnVal = parseFloat(btn.innerText.replace("$", ""));
            btn.classList.toggle("active", Math.abs(btnVal - val) < 0.0001);
        });
        const quoteSym = getActiveQuoteCurrency(latestMarketData?.best_route);
        const dashLbl = document.getElementById("dashSizingLabel");
        if (dashLbl) dashLbl.innerText = `$${val.toFixed(2)} ${quoteSym}`;
        bumpSettingsVersion("custom_trade_amount");
        updateExecutionPlanForAmount(val || selectedTradeAmount);
        if (customAmountDebounceTimer) clearTimeout(customAmountDebounceTimer);
        customAmountDebounceTimer = setTimeout(() => {
            if (val > 0) {
                persistUserSettingsPatch({ trade_amount: val }, 0, _refreshQuotesAfterSettingsSync);
            } else {
                _refreshQuotesAfterSettingsSync();
            }
        }, 250);
    }
}

async function simulateCurrentTrade() {
    showExecModal("Simulating Atomic DEX Arbitrage", "Simulating on-chain transaction via Web3 RPC...");
    try {
        const activeBest = latestMarketData?.best_route || latestMarketData?.data?.best_route || {};
        const tradeSym = currentPairMode === "auto"
            ? (activeBest.token_pair || "AUTO")
            : (currentSelectedSymbol || activeBest.token_pair || "");
        const res = await fetch("/api/trade/simulate", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                trade_amount: selectedTradeAmount,
                chain_id: currentSelectedChainId,
                symbol: tradeSym,
                buy_dex: currentSelectedRoute?.buy_dex || activeBest.buy_dex || "",
                sell_dex: currentSelectedRoute?.sell_dex || activeBest.sell_dex || "",
            })
        });
        const json = await res.json();
        const body = document.getElementById("execModalBody");
        if (body) {
            const simQ = String(json.funding_token || json.quote_symbol || getActiveQuoteCurrency() || "USD").trim();
            body.innerHTML = `
                <div style="color:${json.success ? "var(--profit-color)" : "var(--loss-color)"}; font-weight:700; margin-bottom:10px;">
                    ${json.status}: ${json.message}
                </div>
                <div>Simulated Gas Units: ${json.simulated_gas_used || 250000}</div>
                <div>Gross Return: $${(json.gross_return || 0).toFixed(4)} ${simQ}</div>
                <div>Expected Net Profit: $${(json.expected_net_profit || 0).toFixed(4)} ${simQ}</div>
                <div style="margin-top:8px; color:var(--text-muted); font-size:11px;">
                    Verification status: Guaranteed atomic revert on-chain if return is below threshold.
                </div>
            `;
        }
    } catch (err) {
        showToast("Simulation error: " + err, "error");
    }
}

async function executeCurrentTrade() {
    const headerMode = document.getElementById("headerTradingModeSelect")?.value;
    const isLiveMode = (headerMode === "LIVE") || (latestMarketData && (latestMarketData.trading_mode === "LIVE" || (latestMarketData.settings && latestMarketData.settings.trading_mode === "LIVE")));
    const hasServerSigner = latestMarketData && Boolean(latestMarketData.has_private_key);
    const forceExecute = Boolean(document.getElementById("chkBypassProfitGuard")?.checked);
    const customInp = document.getElementById("customTradeInput");
    if (customInp && parseFloat(customInp.value) > 0) {
        selectedTradeAmount = parseFloat(customInp.value);
    }
    const targetChainId = currentSelectedChainId || 42161;
    const slippagePct = getActiveSlippagePct();
    let tradeAmtToSend = Number(selectedTradeAmount || 5.0);
    if (latestMarketData && latestMarketData.wallet) {
        const avail = Number(latestMarketData.wallet.total_stable_usdt || 0);
        if (avail > 0 && (!tradeAmtToSend || tradeAmtToSend > avail)) {
            tradeAmtToSend = Math.max(0.0001, Math.floor(avail * 0.95 * 10000) / 10000);
        }
    }

    const explicitBuyDex = (document.getElementById("buyDexSelect")?.value || "").trim();
    const explicitSellDex = (document.getElementById("sellDexSelect")?.value || "").trim();
    const activePlan = _latestExecutionPlanState;
    let bestRoute = (activePlan && activePlan.best_route)
        ? activePlan.best_route
        : (latestMarketData?.best_route || latestMarketData?.data?.best_route);

    const planPair = activePlan?.pair || bestRoute?.token_pair || (currentPairMode === "auto" ? _latestLiveSpreadBestPair : currentSelectedSymbol) || "";
    const desiredBuyDex = explicitBuyDex || currentSelectedRoute?.buy_dex || bestRoute?.buy_dex || "";
    const desiredSellDex = explicitSellDex || currentSelectedRoute?.sell_dex || bestRoute?.sell_dex || "";
    const needsFreshUnifiedQuote = !bestRoute
        || Math.abs(Number(bestRoute.amount_in || 0) - tradeAmtToSend) > 0.001
        || (desiredBuyDex && bestRoute.buy_dex !== desiredBuyDex)
        || (desiredSellDex && bestRoute.sell_dex !== desiredSellDex)
        || (currentPairMode === "manual" && currentSelectedSymbol && bestRoute.token_pair && bestRoute.token_pair !== currentSelectedSymbol);

    if (needsFreshUnifiedQuote) {
        showToast("Syncing exact Execution Plan quote...", "info");
        try {
            const qParams = new URLSearchParams();
            qParams.set("chain_id", String(targetChainId));
            qParams.set("amount", String(tradeAmtToSend));
            if (currentPairMode === "auto" && !explicitBuyDex && !explicitSellDex) {
                qParams.set("symbol", planPair || "AUTO");
            } else if (planPair) {
                qParams.set("symbol", planPair);
            }
            if (desiredBuyDex && desiredSellDex) {
                qParams.set("buy_dex", desiredBuyDex);
                qParams.set("sell_dex", desiredSellDex);
            }
            const qRes = await fetch(`/api/arbitrage/quote?${qParams.toString()}`, { cache: "no-store" });
            const qJson = await qRes.json();
            if (qJson && qJson.success && qJson.best_route) {
                latestMarketData = latestMarketData || {};
                latestMarketData.best_route = qJson.best_route;
                latestMarketData.trading_mode = qJson.trading_mode || latestMarketData.trading_mode;
                latestMarketData._lastSuccessTs = Date.now();
                renderExecutionPlanFromRoute(qJson.best_route, qJson.trade_amount || tradeAmtToSend, {
                    is_unified_quote: true,
                    arbitrage_available: true,
                    trading_mode: qJson.trading_mode,
                });
                bestRoute = _latestExecutionPlanState?.best_route || qJson.best_route;
            }
        } catch (e) {
            console.warn("[ExecuteTrade] Unified quote sync error:", e);
        }
    }

    if (!bestRoute) {
        showToast("No executable DEX route found. Please check network connection or liquidity pools.", "warning");
        return;
    }

    const evalState = _latestExecutionPlanState || {};
    const evalNetProfit = Number(evalState.net_profit_usdt ?? bestRoute.net_profit_usdt ?? 0);
    const evalGrossOut = Number(evalState.gross_return_usdt ?? bestRoute.gross_return_usdt ?? tradeAmtToSend);
    const evalGasCost = Number(evalState.gas_cost_usdt ?? bestRoute.gas_cost_usdt ?? 0);
    const evalSlipBuffer = Number(evalState.slippage_buffer_usdt ?? (evalGrossOut * (slippagePct / 100.0)));
    const evalPair = evalState.pair || bestRoute.token_pair || (currentPairMode === "manual" ? currentSelectedSymbol : "") || "";
    const evalBuyDex = explicitBuyDex || evalState.buy_dex || bestRoute.buy_dex || "";
    const evalSellDex = explicitSellDex || evalState.sell_dex || bestRoute.sell_dex || "";
    const evalRouteStr = `${evalPair ? `${evalPair} • ` : ""}${evalBuyDex.replace("_", " ")} ➔ ${evalSellDex.replace("_", " ")}`;

    // Strict pre-check: Never submit if expected net profit <= 0 unless user explicitly checks Bypass Profit Guard
    if (!forceExecute && evalNetProfit <= 0) {
        const netLoss = Math.abs(evalNetProfit);
        const isTestnet = (targetChainId === 11155111 || targetChainId === 84532);
        const advice = isTestnet
            ? "On testnet, pools have shallow liquidity. Reduce Trade Amount or switch to MOCK mode."
            : "Current market spread does not cover DEX fees and gas. Enable \"Bypass Profit Guard (Test Live Execution)\" only for intentional live test swaps.";

        showExecModal("Execution Guard: Capital Protected", "Verifying profitability against on-chain pool depth...");
        const qSymEval = getActiveQuoteCurrency(bestRoute);
        renderExecutionResult({
            success: false,
            status: "TRADE SKIPPED",
            quote_symbol: qSymEval,
            route: evalRouteStr,
            buy_dex: evalBuyDex,
            sell_dex: evalSellDex,
            amount_in: tradeAmtToSend,
            gross_return_usdt: evalGrossOut,
            gas_cost_usdt: evalGasCost,
            slippage_buffer_usdt: evalSlipBuffer,
            slippage_pct: slippagePct,
            net_profit_usdt: evalNetProfit,
            message: `Trade aborted: Expected net profit is -$${netLoss.toFixed(4)} ${qSymEval} after gas and DEX fees.`,
            skip_reason: `Negative Net Profit (-$${netLoss.toFixed(4)} ${qSymEval}). ${advice}`
        });
        showToast(`Cannot execute trade: Expected net profit is -$${netLoss.toFixed(4)} ${qSymEval}. Must be > 0.`, "warning");
        return;
    }

    // In LIVE mode without server private key, route to MetaMask non-custodial signing
    const selectedOrBestRoute = {
        ...bestRoute,
        token_pair: evalPair || bestRoute.token_pair,
        buy_dex: evalBuyDex || bestRoute.buy_dex,
        sell_dex: evalSellDex || bestRoute.sell_dex,
        amount_in: tradeAmtToSend,
        slippage_pct: slippagePct,
        force_execute: forceExecute,
    };
    if (isLiveMode && !hasServerSigner) {
        showToast("Routing to MetaMask for secure non-custodial signing...", "info");
        await executeMetaMaskOnChainTrade({ freshRoute: selectedOrBestRoute, forceExecute });
        return;
    }

    // In LIVE mode with server private key, prompt explicit confirmation modal before broadcast
    if (isLiveMode && hasServerSigner) {
        const targetChainInfo = SUPPORTED_CHAINS[targetChainId] || { name: `Chain ${targetChainId}`, short: "ETH" };
        const ethPrice = Number(latestMarketData?.summary?.eth_price_usdt || 3000);
        const gasPriceGwei = Number(latestMarketData?.gas_price_gwei || 0.01);
        const estGasUnits = 250000;
        const estGasNative = (estGasUnits * gasPriceGwei * 1e-9);
        const estGasUsd = evalGasCost > 0 ? evalGasCost : (estGasNative * ethPrice);
        const nativeSym = targetChainInfo.short || "ETH";
        const gasStr = `~${estGasNative.toFixed(6)} ${nativeSym} (~$${estGasUsd < 0.01 ? estGasUsd.toFixed(4) : estGasUsd.toFixed(3)} ${getActiveQuoteCurrency(selectedOrBestRoute)})`;
        const priceImpactVal = parseFloat(bestRoute?.max_price_impact_pct || bestRoute?.price_impact_pct || 0.05);

        try {
            await new Promise((resolve, reject) => {
                showLiveTradeConfirmModal({
                    networkName: `${targetChainInfo.name} (Chain ID ${targetChainId})`,
                    inputStr: `${tradeAmtToSend.toFixed(4)} ${getActiveQuoteCurrency(selectedOrBestRoute)}`,
                    outputStr: `$${evalGrossOut.toFixed(4)} ${getActiveQuoteCurrency(selectedOrBestRoute)}`,
                    gasStr: gasStr,
                    slippageStr: `${slippagePct.toFixed(2)}%`,
                    priceImpactStr: `${priceImpactVal < 0.01 ? '< 0.01' : priceImpactVal.toFixed(2)}%`,
                    recipientStr: "Autonomous Server Wallet (Smart Router Contract)"
                }, () => resolve(), () => reject(new Error("LIVE_CONFIRMATION_CANCELLED")));
            });
        } catch (confirmErr) {
            showToast("Live trade execution cancelled.", "info");
            return;
        }
    }

    showExecModal(
        forceExecute ? "Executing Live Test Swap (Guard Bypassed)" : "Executing Atomic DEX Arbitrage",
        "Submitting transaction to DEX Arbitrage Smart Contract..."
    );
    try {
        const tradeSymbol = evalPair || (currentPairMode === "auto" ? "AUTO" : currentSelectedSymbol) || "";
        const res = await fetch("/api/arbitrage/execute", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                pair: tradeSymbol,
                symbol: tradeSymbol,
                buy_dex: evalBuyDex,
                sell_dex: evalSellDex,
                amount_usdt: tradeAmtToSend,
                trade_amount: tradeAmtToSend,
                slippage_pct: slippagePct,
                chain_id: targetChainId,
                force_execute: forceExecute,
                wallet_address: metamaskAccount,
            })
        });
        const json = await res.json();

        // If server reports LIVE_SIGNER_REQUIRED or prepared an UNSIGNED_TX_READY payload, execute via MetaMask
        if (json.status === "UNSIGNED_TX_READY" && json.unsigned_tx) {
            showToast("Unsigned atomic transaction ready. Please confirm in MetaMask...", "info");
            await submitUnsignedArbitrageTxViaMetaMask(json.unsigned_tx, {
                route: json.route || selectedOrBestRoute,
                amount_in: tradeAmtToSend
            });
            return;
        }
        if (json.status === "LIVE_SIGNER_REQUIRED") {
            showToast("Server has no private key. Forwarding to MetaMask for on-chain signature...", "info");
            await executeMetaMaskOnChainTrade({ freshRoute: selectedOrBestRoute, forceExecute });
            return;
        }

        renderExecutionResult(json);
        fetchMarketData();
        fetchUnifiedArbitrageQuote(true);
        loadTrades();
        loadExecutionLogs();
    } catch (err) {
        showToast("Execution error: " + err, "error");
    }
}

function setModalStep(stepNumber, state = "active") {
    const stepper = document.getElementById("execModalStepper");
    if (stepper) stepper.style.display = "flex";
    for (let i = 1; i <= 5; i++) {
        const pill = document.getElementById(`stepPill${i}`);
        if (!pill) continue;
        if (i < stepNumber) {
            pill.className = "step-pill completed";
        } else if (i === stepNumber) {
            pill.className = `step-pill ${state}`;
        } else {
            pill.className = "step-pill";
        }
    }
}

function renderExecutionResult(json) {
    const body = document.getElementById("execModalBody");
    if (!body) return;
    const isSuccess = Boolean(json.success);
    const isInsufficient = (json.status === "INSUFFICIENT BALANCE") || 
                           (json.skip_reason && json.skip_reason.includes("INSUFFICIENT BALANCE")) || 
                           (json.message && json.message.includes("INSUFFICIENT BALANCE"));
    
    if (isSuccess) {
        playTerminalSound("trade_success");
        setModalStep(5, "completed");
    } else {
        playTerminalSound("alert");
        const currentActivePill = document.querySelector(".step-pill.active") || document.getElementById("stepPill1");
        if (currentActivePill) {
            currentActivePill.className = "step-pill failed";
        }
    }

    const isSkipped = json.status === "TRADE SKIPPED";
    const statusColor = isSuccess ? "var(--profit-color)" : (isInsufficient ? "var(--loss-color)" : (isSkipped ? "#f59e0b" : "var(--loss-color)"));
    const activeCid = (latestMarketData && latestMarketData.chain_id) ? Number(latestMarketData.chain_id) : currentSelectedChainId;
    const activeChainConfig = SUPPORTED_CHAINS[activeCid] || SUPPORTED_CHAINS[8453];
    const explorerBase = activeChainConfig.explorer ? `${activeChainConfig.explorer}/tx/` : "https://basescan.org/tx/";
    const chainShort = (activeChainConfig.short || activeChainConfig.name).toUpperCase();
    const explorerName = activeChainConfig.name.includes("Polygon") ? "PolygonScan" : (activeChainConfig.name.includes("Arbitrum") ? "Arbiscan" : (activeChainConfig.name.includes("Sepolia") && !activeChainConfig.name.includes("Base") ? "Etherscan (Sepolia)" : (activeChainConfig.name.includes("Base Sepolia") ? "BaseScan (Sepolia)" : (activeChainConfig.name.includes("Ethereum") ? "Etherscan" : "BaseScan"))));

    const titleText = isSuccess ? "Atomic Trade Verified On-Chain" : (isInsufficient ? "INSUFFICIENT BALANCE" : (json.status || "Trade Result"));

    let rawMsg = json.message || json.skip_reason || "";
    let cleanMsg = rawMsg
        .replace(/^INSUFFICIENT BALANCE:\s*/gi, "")
        .replace(/^SKIP:\s*/gi, "")
        .replace(/^Execution skipped:\s*/gi, "")
        .replace(/^INSUFFICIENT BALANCE:\s*/gi, "")
        .replace(/^SKIP:\s*/gi, "")
        .trim();

    body.innerHTML = `
        <div style="color:${statusColor}; font-weight:700; margin-bottom:10px; font-size:14px; display:flex; align-items:center; gap:6px;">
            <span>${isSuccess ? '✅' : (isInsufficient ? '⚠️' : '❌')}</span>
            <span>${titleText}</span>
        </div>
        <div style="margin-bottom:12px; font-size:13px; color:var(--text-bright); line-height:1.5;">
            ${cleanMsg || rawMsg}
        </div>
        ${json.skip_reason ? `
            <div style="background:${isInsufficient ? "rgba(239,68,68,0.1)" : "rgba(245,158,11,0.1)"}; border:1px solid ${isInsufficient ? "rgba(239,68,68,0.3)" : "rgba(245,158,11,0.3)"}; padding:8px 12px; border-radius:6px; margin-bottom:10px; font-size:12px; color:${isInsufficient ? "var(--loss-color)" : "#f59e0b"}; word-break:break-word;">
                <strong>${isInsufficient ? "Balance Guard:" : "Diagnostic / Skip Reason:"}</strong> ${cleanMsg}
            </div>
        ` : ""}
        ${(json.gross_return_usdt !== undefined || json.gas_cost_usdt !== undefined || json.slippage_buffer_usdt !== undefined || json.route) ? (() => {
            const resQuoteSym = String(json.funding_token || json.quote_symbol || getActiveQuoteCurrency(json) || "USD").trim();
            return `
            <div style="margin-top:8px; margin-bottom:10px; padding:10px 12px; background:rgba(30,41,59,0.55); border-radius:6px; border:1px solid rgba(148,163,184,0.18); font-size:11.5px;">
                <div style="font-size:10px; font-weight:700; color:var(--text-muted); text-transform:uppercase; letter-spacing:0.5px; margin-bottom:6px;">Profit Breakdown</div>
                <div style="display:flex; justify-content:space-between; margin-bottom:3px;">
                    <span style="color:var(--text-muted);">Route</span>
                    <span style="font-weight:700; color:var(--text-bright); font-family:var(--font-mono);">${String(json.route || (json.buy_dex && json.sell_dex ? `${json.buy_dex} ➔ ${json.sell_dex}` : "--")).replace(/</g, "&lt;")}</span>
                </div>
                <div style="display:flex; justify-content:space-between; margin-bottom:3px;">
                    <span style="color:var(--text-muted);">Gross Output</span>
                    <span style="font-family:var(--font-mono); font-weight:600; color:#f8fafc;">$${Number(json.gross_return_usdt ?? json.amount_in ?? 0).toFixed(4)} ${resQuoteSym}</span>
                </div>
                <div style="display:flex; justify-content:space-between; margin-bottom:3px;">
                    <span style="color:var(--text-muted);">Estimated Gas</span>
                    <span style="font-family:var(--font-mono); font-weight:600; color:#f59e0b;">-$${Math.abs(Number(json.gas_cost_usdt || 0)).toFixed(4)} ${resQuoteSym}</span>
                </div>
                <div style="display:flex; justify-content:space-between; margin-bottom:3px;">
                    <span style="color:var(--text-muted);">Slippage Buffer (${Number(json.slippage_pct ?? 0.5).toFixed(2)}% max)</span>
                    <span style="font-family:var(--font-mono); font-weight:600; color:#94a3b8;">$${Number(json.slippage_buffer_usdt ?? 0).toFixed(4)} ${resQuoteSym}</span>
                </div>
                <div style="display:flex; justify-content:space-between; padding-top:4px; border-top:1px solid rgba(148,163,184,0.15);">
                    <span style="color:var(--text-muted); font-weight:700;">Net Profit</span>
                    <span style="font-family:var(--font-mono); font-weight:700; color:${Number(json.net_profit_usdt || 0) > 0 ? "var(--profit-color)" : "var(--loss-color)"};">${Number(json.net_profit_usdt || 0) >= 0 ? "+" : "-"}$${Math.abs(Number(json.net_profit_usdt || 0)).toFixed(4)} ${resQuoteSym}</span>
                </div>
            </div>
        `;
        })() : ""}
        ${json.tx_hash ? `
            <div style="background:rgba(15,23,42,0.8); border:1px solid rgba(56,189,248,0.25); border-radius:6px; padding:10px; margin-top:8px; font-size:11px;">
                <div style="color:var(--text-muted); margin-bottom:4px; font-weight:700;">${chainShort} TRANSACTION RECEIPT</div>
                <div style="word-break:break-all; font-family:var(--font-mono); margin-bottom:8px;">
                    <a href="${explorerBase}${json.tx_hash}" target="_blank" style="color:var(--accent-cyan); text-decoration:none; display:inline-flex; align-items:center; gap:4px;">
                        <span>🔗</span> <span>${json.tx_hash}</span>
                    </a>
                </div>
                <div style="display:flex; gap:8px;">
                    <button class="btn btn-secondary" style="padding:4px 8px; font-size:10px;" onclick="navigator.clipboard.writeText('${json.tx_hash}'); showToast('Tx Hash copied to clipboard!', 'success');">📋 Copy Hash</button>
                    <a href="${explorerBase}${json.tx_hash}" target="_blank" class="btn btn-secondary" style="padding:4px 8px; font-size:10px; text-decoration:none; display:inline-flex; align-items:center; gap:4px;">🔍 View on ${explorerName}</a>
                </div>
            </div>
        ` : ""}
        ${json.trade ? `
            <div style="margin-top:10px; padding:8px 12px; background:rgba(30,41,59,0.5); border-radius:6px; border:1px solid rgba(148,163,184,0.15); font-size:12px;">
                <div style="display:flex; justify-content:space-between; margin-bottom:3px;">
                    <span style="color:var(--text-muted);">Route</span>
                    <span style="font-weight:700; color:var(--text-bright);">${json.trade.buy_dex} ➔ ${json.trade.sell_dex}</span>
                </div>
                <div style="display:flex; justify-content:space-between; margin-bottom:3px;">
                    <span style="color:var(--text-muted);">Trade Notional</span>
                    <span style="font-family:var(--font-mono); font-weight:600;">$${Number(json.trade.amount_in).toFixed(2)}</span>
                </div>
                <div style="display:flex; justify-content:space-between;">
                    <span style="color:var(--text-muted);">Verified Net PnL</span>
                    <span style="font-family:var(--font-mono); font-weight:700; color:var(--profit-color);">+$${Number(json.trade.net_profit || 0).toFixed(4)} ${String(json.funding_token || json.quote_symbol || getActiveQuoteCurrency(json) || "USD").trim()}</span>
                </div>
            </div>
        ` : ""}
        ${isInsufficient ? `
            <div style="margin-top:14px; text-align:center;">
                <button class="btn btn-primary" style="width:100%; padding:10px; font-weight:700; justify-content:center; background:linear-gradient(135deg, #00f2fe 0%, #4facfe 100%); color:#000; font-size:13px;" onclick="switchToMockAndExecute()">
                    ⚡ Switch to MOCK Mode & Execute Trade Now
                </button>
                <div style="font-size:11px; color:var(--text-muted); margin-top:6px;">Executes risk-free trade simulation with real DEX pool math & zero real funds required.</div>
            </div>
        ` : ""}
    `;
}

async function switchToMockAndExecute() {
    closeExecModal();
    showToast("Switching to MOCK simulation mode...", "info");
    try {
        await fetch("/api/settings", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ trading_mode: "MOCK" })
        });
        if (latestMarketData) latestMarketData.trading_mode = "MOCK";
        showToast("Switched to MOCK mode! Executing trade now...", "success");
        setTimeout(() => executeCurrentTrade(), 400);
    } catch (e) {
        showToast("Error switching mode: " + e, "error");
    }
}

function showExecModal(title, msg, stepNumber = 0) {
    const modal = document.getElementById("execModalOverlay");
    setText("execModalTitle", title);

    const activeChainId = currentSelectedChainId || 8453;
    const chainInfo = SUPPORTED_CHAINS[activeChainId] || SUPPORTED_CHAINS[8453];
    const chainShort = chainInfo.short || chainInfo.name;

    setText("execModalSub", `Invoking ${chainInfo.name} Smart Router via Web3 RPC`);
    setText("stepPill4Name", chainShort);

    const body = document.getElementById("execModalBody");
    if (body) {
        body.innerHTML = `
            <div style="display:flex; align-items:center; gap:8px; margin-bottom:8px;">
                <span class="pulse-dot"></span>
                <span style="color:var(--accent-cyan); font-weight:700;">${title}</span>
            </div>
            <div style="color:var(--text-bright); line-height:1.5;">${msg}</div>
        `;
    }
    if (stepNumber > 0) {
        setModalStep(stepNumber, "active");
    }
    if (modal) modal.style.display = "flex";
}

function closeExecModal() {
    const modal = document.getElementById("execModalOverlay");
    if (modal) modal.style.display = "none";
}

// ============================================================
// EXPLICIT LIVE-MODE WARNING & PRE-EXECUTION CONFIRMATION
// ============================================================

let pendingLiveConfirmResolve = null;
let pendingLiveConfirmReject = null;

function showLiveTradeConfirmModal(params, onProceed, onCancel) {
    pendingLiveConfirmResolve = onProceed;
    pendingLiveConfirmReject = onCancel;

    setText("liveConfirmNetwork", params.networkName || "--");
    setText("liveConfirmInput", params.inputStr || "--");
    setText("liveConfirmOutput", params.outputStr || "--");
    setText("liveConfirmGas", params.gasStr || "--");
    setText("liveConfirmSlippage", params.slippageStr || "0.5%");
    setText("liveConfirmImpact", params.priceImpactStr || "< 0.10%");
    setText("liveConfirmRecipient", params.recipientStr || "--");

    const chk = document.getElementById("liveConfirmCheckbox");
    if (chk) chk.checked = false;

    const btn = document.getElementById("btnLiveConfirmSubmit");
    if (btn) {
        btn.style.opacity = "0.5";
        btn.style.pointerEvents = "none";
    }

    const overlay = document.getElementById("liveTradeConfirmModalOverlay");
    if (overlay) overlay.style.display = "flex";
}

function closeLiveConfirmModal() {
    const overlay = document.getElementById("liveTradeConfirmModalOverlay");
    if (overlay) overlay.style.display = "none";
    if (typeof pendingLiveConfirmReject === "function") {
        const rejectFn = pendingLiveConfirmReject;
        pendingLiveConfirmReject = null;
        pendingLiveConfirmResolve = null;
        rejectFn();
    }
}

function onLiveCheckboxToggle(checkbox) {
    const btn = document.getElementById("btnLiveConfirmSubmit");
    if (!btn) return;
    if (checkbox && checkbox.checked) {
        btn.style.opacity = "1";
        btn.style.pointerEvents = "auto";
    } else {
        btn.style.opacity = "0.5";
        btn.style.pointerEvents = "none";
    }
}

function onLiveConfirmProceed() {
    const overlay = document.getElementById("liveTradeConfirmModalOverlay");
    if (overlay) overlay.style.display = "none";
    if (typeof pendingLiveConfirmResolve === "function") {
        const resolveFn = pendingLiveConfirmResolve;
        pendingLiveConfirmResolve = null;
        pendingLiveConfirmReject = null;
        resolveFn();
    }
}

// ============================================================
// AUTO TRADE & EMERGENCY STOP
// ============================================================

let _lastKnownFundedWallet = { eth: 0, stable: 0, ts: 0 };

function _recordKnownFundedWallet(ethVal, stableVal) {
    const e = Number(ethVal || 0);
    const s = Number(stableVal || 0);
    if (e >= 0.0001 || s > 0) {
        _lastKnownFundedWallet = {
            eth: e > 0 ? e : _lastKnownFundedWallet.eth,
            stable: s > 0 ? s : _lastKnownFundedWallet.stable,
            ts: Date.now(),
        };
    }
}

function updateAutoTradeHeaderReason(autoStatus) {
    const reasonEl = document.getElementById("headerAutoTradeReason");
    const autoBadge = document.getElementById("headerAutoTradeBadge");
    if (!reasonEl) return;
    if (!autoStatus || typeof autoStatus !== "object") {
        reasonEl.style.display = "none";
        reasonEl.innerText = "";
        return;
    }
    let code = String(autoStatus.status_code || "").trim();
    let rawReason = String(autoStatus.reason || autoStatus.last_skip_reason || "").trim();
    if (autoStatus.wallet_eth_balance !== null || autoStatus.wallet_stable_balance !== null) {
        if (Number(autoStatus.wallet_eth_balance || 0) >= 0.0001 && Number(autoStatus.wallet_stable_balance || 0) > 0) {
            _recordKnownFundedWallet(autoStatus.wallet_eth_balance, autoStatus.wallet_stable_balance);
        }
    }
    const mmHasKnownFunds = (clientWalletBalances && Number(clientWalletBalances.eth || 0) >= 0.0005 && (Date.now() - Number(clientWalletBalances.updated || 0) < 60000));
    const recentKnownFunds = ((Date.now() - _lastKnownFundedWallet.ts) < 60000 && _lastKnownFundedWallet.eth >= 0.0005) || mmHasKnownFunds;
    const isTransientZeroFlash = (
        code === "INSUFFICIENT_WALLET_BALANCE"
        && recentKnownFunds
        && (Boolean(autoStatus.stale_balance) || Number(autoStatus.wallet_eth_balance || 0) <= 0 || rawReason.includes("0.000000"))
    );
    if (isTransientZeroFlash) {
        code = "RPC_RETRY";
        rawReason = "Refreshing wallet balance (cached gas funds active)";
    }
    if (autoStatus.min_net_profit_pct !== undefined && Number.isFinite(Number(autoStatus.min_net_profit_pct))) {
        _userMinNetProfitPct = Number(autoStatus.min_net_profit_pct);
    }
    const minThresh = Number(
        autoStatus.min_profit_threshold && Number(autoStatus.min_profit_threshold) > 0
            ? autoStatus.min_profit_threshold
            : computeRequiredNetProfitUsdt(autoStatus.effective_trade_amount || selectedTradeAmount || 5.0)
    );
    const isEmergActive = Boolean(autoStatus.emergency_stop)
        || code === "EMERGENCY_STOP_ACTIVE"
        || String(code).includes("EMERGENCY STOP")
        || String(code).includes("HALTED");
    if (!isEmergActive && !autoStatus.auto_trade_enabled && (!code || code === "STANDBY")) {
        reasonEl.style.display = "none";
        reasonEl.innerText = "";
        reasonEl.title = "";
        return;
    }
    if (autoBadge) {
        if (code === "EXECUTING") {
            autoBadge.innerText = "EXECUTING";
            autoBadge.className = "badge badge-green";
        } else if (code === "RPC_RETRY") {
            autoBadge.innerText = "SYNCING";
            autoBadge.className = "badge badge-yellow";
        } else if (isEmergActive) {
            autoBadge.innerText = "KILL SWITCH ON";
            autoBadge.className = "badge badge-red";
            autoBadge.title = "Kill Switch ON — Toggle OFF in header to unlock trading.";
        } else if (code === "INSUFFICIENT_WALLET_BALANCE") {
            autoBadge.innerText = "NO FUNDS";
            autoBadge.className = "badge badge-red";
        } else if (code === "BELOW_MIN_PROFIT_THRESHOLD" || code === "NO_PROFITABLE_SPREAD" || code === "NOT_ARMED" || code === "ILLIQUID_POOL" || code === "LOW_FEE_V3_ONLY_FILTER") {
            autoBadge.innerText = "STANDBY";
            autoBadge.className = "badge badge-yellow";
        } else if (code === "FILLED" || code === "ACTIVE") {
            autoBadge.innerText = "ACTIVE";
            autoBadge.className = "badge badge-green";
        }
    }
    const hdrQuoteSym = String(
        (autoStatus.symbol && String(autoStatus.symbol).includes("/") ? getActiveQuoteCurrency({ token_pair: autoStatus.symbol }) : "")
        || autoStatus.quote_symbol
        || getActiveQuoteCurrency({ token_pair: currentSelectedSymbol })
        || "USD"
    );
    const minTag = `Min Net: $${minThresh.toFixed(4)} ${hdrQuoteSym}`;
    const formattedRawReason = isEmergActive
        ? "Kill Switch ON — Toggle OFF to unlock"
        : formatStatusWithQuoteCurrency(rawReason, hdrQuoteSym);
    const baseTxt = formattedRawReason || code;
    const displayTxt = isEmergActive
        ? formattedRawReason
        : (baseTxt ? (baseTxt.includes("Min ") ? baseTxt : `${baseTxt} · ${minTag}`) : minTag);
    if (displayTxt) {
        reasonEl.innerText = displayTxt;
        reasonEl.title = isEmergActive
            ? "New accounts start fail-closed with Kill Switch ON. Click STOP ACTIVE in the header to turn it OFF and unlock trading."
            : (formattedRawReason ? `${code}: ${formattedRawReason} (${minTag})` : `${code} (${minTag})`);
        reasonEl.style.display = "inline-block";
        reasonEl.style.color = (code === "INSUFFICIENT_WALLET_BALANCE" || isEmergActive)
            ? "#f87171"
            : ((code === "EXECUTING" || code === "FILLED" || code === "ACTIVE") ? "#34d399" : "#fbbf24");
    } else {
        reasonEl.style.display = "none";
        reasonEl.innerText = "";
    }
}

let isFetchingStatus = false;
async function fetchAutoTradeStatus(force = false) {
    if (isFetchingStatus && !force) return;
    isFetchingStatus = true;
    const thisSettingsVersion = currentSettingsVersion;
    const controller = _newPollController("status");
    try {
        const res = await fetch(`/api/status?chain_id=${encodeURIComponent(currentSelectedChainId || 42161)}`, {
            credentials: "same-origin",
            cache: "no-store",
            signal: controller ? controller.signal : undefined,
        });
        const json = await res.json();
        if (thisSettingsVersion !== currentSettingsVersion) return;
        if (json && json.success) {
            updateAutoTradeHeaderReason(json);
        }
    } catch (e) {
        if (e && e.name === "AbortError") return;
        /* non-fatal status poll */
    } finally {
        if (_pollAbortControllers.status === controller) {
            _pollAbortControllers.status = null;
            isFetchingStatus = false;
        }
    }
}

async function quickToggleAutoTrade(enabled) {
    const toggleEl = document.getElementById("headerAutoTradeToggle");
    bumpSettingsVersion("auto_trade_toggle");
    try {
        const res = await fetch("/api/auto-trade", {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled: Boolean(enabled) })
        });
        if (res.status === 401) {
            if (toggleEl) toggleEl.checked = !enabled;
            safeStorage.setItem("userAutoTrade", String(!enabled));
            showToast("Sign in required to persist Auto-Trade on server.", "warning");
            if (typeof showAuthModal === "function") showAuthModal("login");
            return;
        }
        const json = await res.json();
        AppTime.syncFromPayload(json);
        if (json.success) {
            safeStorage.setItem("userAutoTrade", String(Boolean(json.auto_trade)));
            if (json.auto_trade_status) updateAutoTradeHeaderReason(json.auto_trade_status);
            showToast(`Auto Trade ${enabled ? "Activated" : "Deactivated"}`, enabled ? "success" : "info");
            if (typeof fetchMarketData === "function") fetchMarketData(true);
            fetchAutoTradeStatus();
            if (enabled) {
                setTimeout(() => {
                    fetchAutoTradeStatus();
                    if (typeof fetchMarketData === "function") fetchMarketData();
                    if (typeof loadTrades === "function") loadTrades();
                    if (typeof loadExecutionLogs === "function") loadExecutionLogs();
                }, 1500);
            }
        } else {
            if (toggleEl) toggleEl.checked = !enabled;
            showToast(json.message || "Failed to update Auto Trade.", "warning");
        }
    } catch (err) {
        if (toggleEl) toggleEl.checked = !enabled;
        showToast("Error updating Auto Trade: " + err, "error");
    }
}

async function triggerEmergencyStop() {
    try {
        const res = await fetch("/api/emergency-stop", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({})
        });
        const contentType = res.headers.get("content-type") || "";
        let json;
        if (contentType.includes("application/json")) {
            json = await res.json();
        } else {
            const rawText = await res.text();
            throw new Error(rawText.slice(0, 100));
        }
        if (!res.ok || !json.success) {
            showToast(json.message || "Failed to toggle emergency stop.", "error");
            return;
        }
        updateEmergencyStopUI(Boolean(json.emergency_stop));
        showToast(json.message, json.emergency_stop ? "error" : "success");
        fetchMarketData();
    } catch (err) {
        showToast("Error toggling emergency stop: " + (err.message || err), "error");
    }
}

async function quickSwitchMode(newMode) {
    try {
        const res = await fetch("/api/settings", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                trading_mode: newMode
            })
        });
        const json = await res.json();
        if (json.success) {
            const isLive = (newMode === "LIVE");
            const isTestnet = (newMode === "TESTNET");
            // If switching to TESTNET and currently on a Mainnet chain, align chain to Sepolia
            if (isTestnet) {
                const currentChain = SUPPORTED_CHAINS[currentSelectedChainId];
                if (!currentChain || !currentChain.isTestnet) {
                    await selectNetwork(11155111);
                }
            } else if (isLive) {
                const currentChain = SUPPORTED_CHAINS[currentSelectedChainId];
                if (currentChain && currentChain.isTestnet) {
                    await selectNetwork(8453);
                }
            }

            showToast(`Trading Mode switched to ${newMode}`, isLive ? "warning" : "info");
            fetchMarketData();
            if (typeof loadSettings === "function") loadSettings();
        } else {
            showToast(json.message || "Failed to switch mode", "error");
        }
    } catch (err) {
        showToast("Error switching mode: " + (err.message || err), "error");
    }
}

function updateEmergencyStopUI(isActive) {
    const btn = document.getElementById("headerEmergencyStopBtn");
    const icon = document.getElementById("emergencyStopIcon");
    const txt = document.getElementById("emergencyStopText");
    if (!btn) return;

    if (isActive) {
        btn.style.background = "#ef4444";
        btn.style.color = "#ffffff";
        btn.style.borderColor = "#dc2626";
        btn.style.boxShadow = "0 0 12px rgba(239, 68, 68, 0.6)";
        btn.title = "Kill Switch ON — Click to turn OFF and unlock trading";
        if (icon) icon.innerText = "🛑";
        if (txt) txt.innerText = "STOP ACTIVE (Click to Resume)";
    } else {
        btn.style.background = "rgba(30, 41, 59, 0.7)";
        btn.style.color = "var(--text-secondary)";
        btn.style.borderColor = "var(--border)";
        btn.style.boxShadow = "none";
        btn.title = "Kill Switch OFF — Click to activate emergency stop";
        if (icon) icon.innerText = "🛡️";
        if (txt) txt.innerText = "Kill Switch (Normal)";
    }
}

// ============================================================
// SETTINGS
// ============================================================

const SETTINGS_REVEAL_FIELDS = {
    rpc_url: {
        inputId: "cfgRpcUrl",
        revealBtnId: "btnRevealRpcUrl",
        copyBtnId: "btnCopyRpcUrl",
        hideBtnId: "btnHideRpcUrl",
        timerId: "revealTimerRpcUrl",
        label: "Web3 JSON-RPC Endpoint URL",
        emptyPlaceholder: "https://arb1.arbitrum.io/rpc",
    },
    wallet_address: {
        inputId: "cfgWalletAddress",
        revealBtnId: "btnRevealWalletAddress",
        copyBtnId: "btnCopyWalletAddress",
        hideBtnId: "btnHideWalletAddress",
        timerId: "revealTimerWalletAddress",
        label: "Non-Custodial Wallet Address",
        emptyPlaceholder: "0x... (Leave empty in MOCK mode)",
    },
    contract_address: {
        inputId: "cfgContractAddress",
        revealBtnId: "btnRevealContractAddress",
        copyBtnId: "btnCopyContractAddress",
        hideBtnId: "btnHideContractAddress",
        timerId: "revealTimerContractAddress",
        label: "Arbitrage Smart Contract Address",
        emptyPlaceholder: "0x... (DexArbitrage.sol deployed address)",
    },
    uniswap_v3_adapter_address: {
        inputId: "cfgUniswapV3AdapterAddress",
        revealBtnId: "btnRevealUniswapV3AdapterAddress",
        copyBtnId: "btnCopyUniswapV3AdapterAddress",
        hideBtnId: "btnHideUniswapV3AdapterAddress",
        timerId: "revealTimerUniswapV3AdapterAddress",
        label: "Uniswap V3 Adapter Address",
        emptyPlaceholder: "0x... (Uniswap V3 Adapter address)",
    },
    pancakeswap_v3_adapter_address: {
        inputId: "cfgPancakeV3AdapterAddress",
        revealBtnId: "btnRevealPancakeV3AdapterAddress",
        copyBtnId: "btnCopyPancakeV3AdapterAddress",
        hideBtnId: "btnHidePancakeV3AdapterAddress",
        timerId: "revealTimerPancakeV3AdapterAddress",
        label: "PancakeSwap V3 Adapter Address",
        emptyPlaceholder: "0x... (PancakeSwap V3 Adapter address)",
    },
};

const _revealedSettingsTimers = {};
let _pendingRevealField = null;

function _clearFieldRevealTimer(field) {
    const st = _revealedSettingsTimers[field];
    if (!st) return;
    if (st.timeout) clearTimeout(st.timeout);
    if (st.interval) clearInterval(st.interval);
    delete _revealedSettingsTimers[field];
}

function maskSettingsField(field, hasValueOverride) {
    const cfg = SETTINGS_REVEAL_FIELDS[field];
    if (!cfg) return;
    _clearFieldRevealTimer(field);

    const input = document.getElementById(cfg.inputId);
    const revealBtn = document.getElementById(cfg.revealBtnId);
    const copyBtn = document.getElementById(cfg.copyBtnId);
    const hideBtn = document.getElementById(cfg.hideBtnId);
    const timerEl = document.getElementById(cfg.timerId);

    const hasVal = hasValueOverride !== undefined
        ? Boolean(hasValueOverride)
        : (input ? input.dataset.hasValue === "1" : false);

    if (input) {
        input.dataset.hasValue = hasVal ? "1" : "0";
        if (hasVal) {
            input.value = "••••••••••••••••";
            input.readOnly = true;
            input.dataset.masked = "1";
            input.placeholder = "••••••••••••••••";
        } else {
            input.value = "";
            input.readOnly = false;
            input.dataset.masked = "0";
            input.placeholder = cfg.emptyPlaceholder;
        }
    }
    if (revealBtn) revealBtn.style.display = hasVal ? "inline-flex" : "none";
    if (copyBtn) copyBtn.style.display = "none";
    if (hideBtn) hideBtn.style.display = "none";
    if (timerEl) {
        timerEl.style.display = "none";
        timerEl.innerText = "30s";
    }
}

function maskAllSettingsFields() {
    Object.keys(SETTINGS_REVEAL_FIELDS).forEach(f => maskSettingsField(f));
    if (typeof closeSettingsRevealModal === "function") closeSettingsRevealModal();
}

function openSettingsRevealModal(field) {
    const cfg = SETTINGS_REVEAL_FIELDS[field];
    if (!cfg) return;
    _pendingRevealField = field;
    const overlay = document.getElementById("settingsRevealModalOverlay");
    const labelEl = document.getElementById("revealModalFieldLabel");
    const pwdEl = document.getElementById("revealPasswordInput");
    const errEl = document.getElementById("revealPasswordError");
    if (labelEl) labelEl.innerText = `Enter your login password to reveal "${cfg.label}" for 30 seconds.`;
    if (pwdEl) {
        pwdEl.type = "password";
        pwdEl.value = "";
    }
    if (errEl) {
        errEl.style.display = "none";
        errEl.innerText = "";
    }
    if (overlay) {
        overlay.style.display = "flex";
        setTimeout(() => { if (pwdEl) pwdEl.focus(); }, 30);
    }
}

function closeSettingsRevealModal() {
    _pendingRevealField = null;
    const overlay = document.getElementById("settingsRevealModalOverlay");
    const pwdEl = document.getElementById("revealPasswordInput");
    const errEl = document.getElementById("revealPasswordError");
    if (pwdEl) {
        pwdEl.value = "";
        pwdEl.type = "password";
    }
    if (errEl) {
        errEl.style.display = "none";
        errEl.innerText = "";
    }
    if (overlay) overlay.style.display = "none";
}

function toggleRevealPasswordEye() {
    const pwdEl = document.getElementById("revealPasswordInput");
    if (!pwdEl) return;
    pwdEl.type = pwdEl.type === "password" ? "text" : "password";
}

async function submitSettingsReveal(event) {
    if (event) event.preventDefault();
    const field = _pendingRevealField;
    const cfg = SETTINGS_REVEAL_FIELDS[field];
    if (!field || !cfg) return;

    const pwdEl = document.getElementById("revealPasswordInput");
    const errEl = document.getElementById("revealPasswordError");
    const submitBtn = document.getElementById("btnSubmitSettingsReveal");
    const password = pwdEl ? String(pwdEl.value || "") : "";
    if (!password) {
        if (errEl) {
            errEl.innerText = "Please enter your login password.";
            errEl.style.display = "block";
        }
        return;
    }

    if (submitBtn) submitBtn.disabled = true;
    try {
        const res = await fetch("/api/settings/reveal", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ field, password }),
        });
        const json = await res.json().catch(() => null);
        if (!res.ok || !json || !json.success) {
            if (errEl) {
                errEl.innerText = (json && json.message) ? json.message : "Invalid password.";
                errEl.style.display = "block";
            }
            return;
        }

        const revealedVal = String(json.value || "");
        closeSettingsRevealModal();
        _clearFieldRevealTimer(field);

        const input = document.getElementById(cfg.inputId);
        const revealBtn = document.getElementById(cfg.revealBtnId);
        const copyBtn = document.getElementById(cfg.copyBtnId);
        const hideBtn = document.getElementById(cfg.hideBtnId);
        const timerEl = document.getElementById(cfg.timerId);

        if (input) {
            input.value = revealedVal;
            input.readOnly = false;
            input.dataset.masked = "0";
            input.dataset.hasValue = revealedVal ? "1" : "0";
        }
        if (revealBtn) revealBtn.style.display = "none";
        if (copyBtn) copyBtn.style.display = "inline-flex";
        if (hideBtn) hideBtn.style.display = "inline-flex";

        let remaining = 30;
        if (timerEl) {
            timerEl.innerText = `${remaining}s`;
            timerEl.style.display = "inline-flex";
        }
        const interval = setInterval(() => {
            remaining -= 1;
            if (timerEl && remaining > 0) timerEl.innerText = `${remaining}s`;
        }, 1000);
        const timeout = setTimeout(() => {
            maskSettingsField(field, true);
        }, 30000);
        _revealedSettingsTimers[field] = { interval, timeout };
    } catch (e) {
        if (errEl) {
            errEl.innerText = "Verification request failed. Try again.";
            errEl.style.display = "block";
        }
    } finally {
        if (submitBtn) submitBtn.disabled = false;
    }
}

async function copyRevealedSettingField(field) {
    const cfg = SETTINGS_REVEAL_FIELDS[field];
    if (!cfg) return;
    const input = document.getElementById(cfg.inputId);
    if (!input || input.dataset.masked === "1" || !input.value) return;
    try {
        await navigator.clipboard.writeText(input.value);
        showToast(`Copied ${cfg.label} to clipboard`, "success");
    } catch (e) {
        showToast("Clipboard copy failed", "error");
    }
}

async function loadSettings() {
    const thisSettingsVersion = currentSettingsVersion;
    const controller = _newPollController("settings");
    try {
        const res = await fetch("/api/settings", {
            cache: "no-store",
            signal: controller ? controller.signal : undefined,
        });
        const json = await res.json();
        if (thisSettingsVersion !== currentSettingsVersion) return;
        if (!json.success || !json.settings) return;
        const s = json.settings;

        setValue("cfgChainId", s.chain_id);
        setValue("headerChainSelect", s.chain_id);
        setValue("cfgTradingMode", s.trading_mode);
        maskSettingsField("rpc_url", Boolean(s.rpc_url && String(s.rpc_url).trim() !== ""));
        maskSettingsField("wallet_address", Boolean(s.wallet_address && String(s.wallet_address).trim() !== ""));
        maskSettingsField("contract_address", Boolean(s.contract_address && String(s.contract_address).trim() !== ""));
        maskSettingsField("uniswap_v3_adapter_address", Boolean(s.uniswap_v3_adapter_address && String(s.uniswap_v3_adapter_address).trim() !== ""));
        maskSettingsField("pancakeswap_v3_adapter_address", Boolean(s.pancakeswap_v3_adapter_address && String(s.pancakeswap_v3_adapter_address).trim() !== ""));
        setValue("cfgTradeAmount", s.trade_amount);
        setValue("cfgMinProfit", s.min_profit);
        const effMinPct = s.min_net_profit_pct !== undefined ? s.min_net_profit_pct : 0.003;
        setValue("cfgMinNetProfitPct", effMinPct);
        const effMinLiq = s.min_pool_liquidity_usd !== undefined ? s.min_pool_liquidity_usd : 5000;
        setValue("cfgMinPoolLiquidity", effMinLiq);
        const v3OnlyEl = document.getElementById("cfgLowFeeV3Only");
        if (v3OnlyEl) {
            v3OnlyEl.checked = s.low_fee_v3_only !== undefined ? Boolean(s.low_fee_v3_only) : true;
        }
        if (Number.isFinite(Number(effMinLiq))) {
            _userMinPoolLiquidityUsd = Number(effMinLiq);
        }
        if (s.min_profit !== undefined && Number.isFinite(Number(s.min_profit))) {
            _userMinProfitUsdt = Number(s.min_profit);
        }
        if (Number.isFinite(Number(effMinPct))) {
            _userMinNetProfitPct = Number(effMinPct);
        }
        setValue("cfgSlippage", s.slippage_pct);
        setValue("cfgPriceImpact", s.max_price_impact_pct);
        setValue("cfgGasCeiling", s.max_gas_price_gwei);
        setValue("cfgMaxTradeAmount", s.max_trade_amount);
        setValue("cfgMaxDailyLoss", s.max_daily_loss);

        const pkInput = document.getElementById("cfgPrivateKey");
        const pkStatus = document.getElementById("cfgPrivateKeyStatus");
        if (s.has_private_key) {
            if (pkInput) {
                pkInput.value = "••••••••••••••••";
                pkInput.readOnly = true;
                pkInput.placeholder = "•••••••••••••••• (Active in Server Memory / .env)";
            }
            if (pkStatus) {
                pkStatus.textContent = "✓ Server private key is active (loaded from .env or session memory; never stored in SQLite).";
                pkStatus.style.color = "var(--profit-color)";
            }
        } else {
            if (pkInput) {
                pkInput.value = "";
                pkInput.readOnly = false;
                pkInput.placeholder = "0x... (Optional: Only if running autonomous background bot on server)";
            }
            if (pkStatus) {
                pkStatus.textContent = "Preferred: set PRIVATE_KEY in .env. If left blank, trades execute non-custodially via MetaMask.";
                pkStatus.style.color = "var(--text-muted)";
            }
        }

        if (s.chain_id && SUPPORTED_CHAINS[Number(s.chain_id)]) {
            currentSelectedChainId = Number(s.chain_id);
            safeStorage.setItem("userSelectedChainId", String(currentSelectedChainId));
        }
        const serverCid = Number(currentSelectedChainId || s.chain_id || 42161);
        const serverPairMode = s.pair_mode || (serverCid === 42161 ? "auto" : "manual");
        if (s.symbol) {
            currentSelectedSymbol = s.symbol;
            safeStorage.setItem("userSelectedSymbol", s.symbol);
        }
        currentPairMode = serverPairMode;
        safeStorage.setItem("userPairMode", serverPairMode);
        if (s.preferred_buy_dex && s.preferred_sell_dex) {
            persistSelectedRouteToStorage({
                token_pair: s.symbol || "",
                buy_dex: s.preferred_buy_dex,
                sell_dex: s.preferred_sell_dex,
            });
        } else {
            persistSelectedRouteToStorage(null);
        }
        if (s.trade_amount && Number(s.trade_amount) > 0) {
            selectedTradeAmount = Number(s.trade_amount);
            safeStorage.setItem("customTradeAmount", String(selectedTradeAmount));
            const customInp = document.getElementById("customTradeInput");
            if (customInp) customInp.value = selectedTradeAmount;
        }
        if (s.slippage_pct !== undefined && Number(s.slippage_pct) > 0) {
            const sp = Number(s.slippage_pct);
            safeStorage.setItem("userSlippagePct", String(sp));
            const slipLbl = document.getElementById("dashSlippageLabel");
            if (slipLbl) slipLbl.innerText = `${sp}% ${sp <= 0.5 ? "(Safe)" : "(Aggressive)"}`;
        }
        if (s.auto_trade !== undefined) {
            const autoFlag = Boolean(s.auto_trade);
            safeStorage.setItem("userAutoTrade", String(autoFlag));
            const hdrAuto = document.getElementById("headerAutoTradeToggle");
            if (hdrAuto) hdrAuto.checked = autoFlag;
        }
        populatePairSelectors(serverCid, currentSelectedSymbol, currentPairMode);
        populateDexSelectors(
            serverCid,
            [],
            currentSelectedRoute?.buy_dex || "",
            currentSelectedRoute?.sell_dex || ""
        );
        syncUrlWithActiveRoute(true);

        if (s.wallet_address && s.wallet_address.startsWith("0x") && s.wallet_address.length === 42 && !metamaskAccount) {
            const chainHex = "0x" + Number(currentSelectedChainId || s.chain_id || 42161).toString(16);
            updateWalletUIConnected(s.wallet_address, chainHex);
            if (typeof restoreMetaMaskSession === "function") {
                restoreMetaMaskSession(true);
            }
        }

        if (s.emergency_stop !== undefined && typeof updateEmergencyStopUI === "function") {
            updateEmergencyStopUI(Boolean(s.emergency_stop));
        }

        updateApiTokenUI();
        updateLiveArmedUI(Boolean(s.live_trading_armed), s.trading_mode, Boolean(s.emergency_stop));
    } catch (err) {
        if (err && err.name === "AbortError") return;
        console.warn("Settings load error:", err);
    } finally {
        if (_pollAbortControllers.settings === controller) {
            _pollAbortControllers.settings = null;
        }
    }
}

function updateLiveArmedUI(isArmed, mode, emergencyStop) {
    const armedBadge = document.getElementById("liveArmedStatusBadge");
    const dashArmBadge = document.getElementById("dashLiveArmBadge");
    const armBtn = document.getElementById("btnArmLiveTrading");
    const disarmBtn = document.getElementById("btnDisarmLiveTrading");
    const confirmBox = document.getElementById("chkConfirmLiveArm");
    const statusText = document.getElementById("liveArmedStatusText");

    [armedBadge, dashArmBadge].forEach(el => {
        if (!el) return;
        if (isArmed) {
            el.innerText = "ARMED (LIVE)";
            el.className = "badge badge-red";
            el.style.background = "#dc2626";
            el.style.color = "#ffffff";
        } else {
            el.innerText = "DISARMED";
            el.className = "badge badge-gray";
            el.style.background = "rgba(100, 116, 139, 0.2)";
            el.style.color = "#94a3b8";
        }
    });

    if (statusText) {
        if (isArmed) {
            statusText.innerHTML = '<span style="color:#ef4444; font-weight:700;">ARMED: Live trading enabled.</span>';
        } else {
            statusText.innerHTML = '<span style="color:#94a3b8;">DISARMED: Live trades are blocked until explicitly armed with confirmation.</span>';
        }
    }

    if (armBtn) armBtn.style.display = isArmed ? "none" : "inline-flex";
    if (disarmBtn) disarmBtn.style.display = isArmed ? "inline-flex" : "none";
    if (confirmBox && !isArmed) confirmBox.checked = false;
}

async function armLiveTrading() {
    const chk = document.getElementById("chkConfirmLiveArm");
    if (!chk || !chk.checked) {
        showToast("Confirmation required: check 'I confirm that I want to arm live trading' before arming.", "warning");
        return;
    }

    try {
        const res = await fetch("/api/trade/arm", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                arm: true,
                confirm_live: true
            })
        });
        const json = await res.json();
        if (json.success && json.live_trading_armed) {
            showToast("Live trading armed.", "info");
            updateLiveArmedUI(true);
            if (typeof loadSettings === "function") loadSettings();
        } else {
            showToast(json.message || "Failed to arm live trading", "error");
        }
    } catch (err) {
        showToast("Error arming live trading: " + (err.message || err), "error");
    }
}

async function disarmLiveTrading() {
    try {
        const res = await fetch("/api/trade/arm", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                arm: false
            })
        });
        const json = await res.json();
        if (json.success) {
            showToast("Live trading safely disarmed.", "success");
            updateLiveArmedUI(false);
            if (typeof loadSettings === "function") loadSettings();
        } else {
            showToast(json.message || "Failed to disarm live trading", "error");
        }
    } catch (err) {
        showToast("Error disarming live trading: " + (err.message || err), "error");
    }
}

function updateApiTokenUI() {
    const statusEl = document.getElementById("cfgApiTokenStatus");
    if (statusEl) {
        if (currentAuthUser) {
            statusEl.innerHTML = `<span style="color:var(--profit-color);">✓ Signed in as <b>${currentAuthUser.username}</b> (User ID: ${currentAuthUser.id ?? currentAuthUser.user_id})</span>`;
            loadPlatformApiKeys();
        } else {
            statusEl.innerHTML = '<span style="color:#f59e0b;">⚠ Not signed in. <a href="javascript:showAuthModal(\'login\')" style="color:#38bdf8;">Sign in</a> to manage your Platform API keys.</span>';
            const listEl = document.getElementById("platformApiKeysList");
            if (listEl) listEl.innerHTML = "Sign in to view your API keys.";
        }
    }
}

async function loadPlatformApiKeys() {
    const listEl = document.getElementById("platformApiKeysList");
    if (!listEl || !currentAuthUser) return;
    try {
        const res = await fetch("/api/developer/keys");
        const json = await res.json();
        AppTime.syncFromPayload(json);
        if (!res.ok || !json.success) {
            listEl.innerHTML = `<span style="color:#f59e0b;">${json.message || "Unable to load API keys."}</span>`;
            return;
        }
        const keys = json.keys || [];
        if (keys.length === 0) {
            listEl.innerHTML = '<span style="color:var(--text-muted);">No API keys generated yet. Click "+ Generate Key" above.</span>';
            return;
        }
        listEl.innerHTML = keys.map(k => {
            const isRevoked = Boolean(k.revoked_at);
            const createdTxt = AppTime.formatDateTime(k.created_at);
            const usedTxt = k.last_used_at ? AppTime.formatDateTime(k.last_used_at) : "Never";
            return `
                <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; padding:6px 8px; border-bottom:1px solid rgba(148,163,184,0.12); ${isRevoked ? 'opacity:0.55;' : ''}">
                    <div>
                        <strong style="color:var(--text-bright);">${k.label}</strong>
                        <code style="margin-left:6px; color:#38bdf8;">${k.key_prefix}...</code>
                        <span class="badge ${k.scopes && k.scopes.includes('trade') ? 'badge-blue' : 'badge-yellow'}" style="font-size:9px; margin-left:6px;">${k.scopes}</span>
                        <div style="font-size:10px; color:var(--text-muted); margin-top:2px;">Created: ${createdTxt} • Last used: ${usedTxt}</div>
                    </div>
                    <div>
                        ${isRevoked
                            ? '<span class="badge badge-red" style="font-size:9px;">REVOKED</span>'
                            : `<button type="button" class="btn btn-secondary" onclick="revokePlatformApiKey(${k.id})" style="padding:3px 8px; font-size:10px; border-color:rgba(239,68,68,0.4); color:#f87171;">Revoke</button>`
                        }
                    </div>
                </div>
            `;
        }).join("");
    } catch (err) {
        listEl.innerHTML = `<span style="color:#f87171;">Error loading API keys.</span>`;
    }
}

async function generatePlatformApiKey() {
    if (!currentAuthUser) {
        showAuthModal("login");
        return;
    }
    const label = (document.getElementById("apiKeyLabel")?.value || "").trim() || "Default API Key";
    const scopes = document.getElementById("apiKeyScopes")?.value || "read,trade";
    try {
        const res = await fetch("/api/developer/keys", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ label, scopes })
        });
        const json = await res.json();
        AppTime.syncFromPayload(json);
        if (!res.ok || !json.success || !json.key) {
            if (typeof showToast === "function") showToast(json.message || "Failed to generate API key.", "error");
            return;
        }
        const banner = document.getElementById("newApiKeyBanner");
        const valEl = document.getElementById("newApiKeyValue");
        if (banner && valEl) {
            valEl.innerText = json.key.api_key || "";
            banner.style.display = "block";
        }
        if (document.getElementById("apiKeyLabel")) document.getElementById("apiKeyLabel").value = "";
        if (typeof showToast === "function") showToast("Platform API key created.", "success");
        await loadPlatformApiKeys();
    } catch (err) {
        if (typeof showToast === "function") showToast("Error generating API key: " + err, "error");
    }
}

async function copyNewApiKey() {
    const txt = (document.getElementById("newApiKeyValue")?.innerText || "").trim();
    if (!txt) return;
    try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(txt);
            if (typeof showToast === "function") showToast("API key copied to clipboard.", "success");
        }
    } catch (err) {
        if (typeof showToast === "function") showToast("Copy failed; please copy the highlighted key manually.", "warning");
    }
}

async function revokePlatformApiKey(keyId) {
    try {
        const res = await fetch(`/api/developer/keys/${encodeURIComponent(keyId)}`, { method: "DELETE" });
        const json = await res.json();
        AppTime.syncFromPayload(json);
        if (res.ok && json.success) {
            if (typeof showToast === "function") showToast("API key revoked.", "info");
            await loadPlatformApiKeys();
        } else {
            if (typeof showToast === "function") showToast(json.message || "Revoke failed.", "error");
        }
    } catch (err) {
        if (typeof showToast === "function") showToast("Error revoking API key: " + err, "error");
    }
}

function setValue(id, val) {
    const el = document.getElementById(id);
    if (el && val !== undefined && val !== null) el.value = val;
}

async function saveSettings(event) {
    if (event) event.preventDefault();
    const gasCeilingEl = document.getElementById("cfgGasCeiling");
    const gasCeilingVal = parseFloat(gasCeilingEl?.value);
    if (!Number.isFinite(gasCeilingVal) || gasCeilingVal <= 0) {
        showToast("Max Gas Price Ceiling must be greater than 0 Gwei (e.g. 0.5 or 2).", "error");
        if (gasCeilingEl) gasCeilingEl.focus();
        return;
    }

    const slippageValRaw = parseFloat(document.getElementById("cfgSlippage")?.value ?? "");
    const priceImpactValRaw = parseFloat(document.getElementById("cfgPriceImpact")?.value ?? "");
    const tradeAmountValRaw = parseFloat(document.getElementById("cfgTradeAmount")?.value ?? "");
    const minProfitValRaw = parseFloat(document.getElementById("cfgMinProfit")?.value ?? "");
    const rpcEl = document.getElementById("cfgRpcUrl");
    const walletEl = document.getElementById("cfgWalletAddress");
    const contractEl = document.getElementById("cfgContractAddress");
    const uniAdapterEl = document.getElementById("cfgUniswapV3AdapterAddress");
    const cakeAdapterEl = document.getElementById("cfgPancakeV3AdapterAddress");

    const cfgWalletAddrVal = (walletEl && walletEl.dataset.masked !== "1") ? (walletEl.value || "").trim() : "";
    const hasActiveWallet = Boolean(metamaskAccount || latestMarketData?.wallet?.wallet_address);
    const payload = {
        chain_id: parseInt(document.getElementById("cfgChainId")?.value || String(currentSelectedChainId || 42161), 10),
        trading_mode: document.getElementById("cfgTradingMode")?.value || "MOCK",
        ...(rpcEl && rpcEl.dataset.masked !== "1" ? { rpc_url: rpcEl.value || "" } : {}),
        ...(walletEl && walletEl.dataset.masked !== "1" && (cfgWalletAddrVal || !hasActiveWallet) ? { wallet_address: cfgWalletAddrVal } : {}),
        ...(contractEl && contractEl.dataset.masked !== "1" ? { contract_address: contractEl.value || "" } : {}),
        ...(uniAdapterEl && uniAdapterEl.dataset.masked !== "1" ? { uniswap_v3_adapter_address: (uniAdapterEl.value || "").trim() } : {}),
        ...(cakeAdapterEl && cakeAdapterEl.dataset.masked !== "1" ? { pancakeswap_v3_adapter_address: (cakeAdapterEl.value || "").trim() } : {}),
        trade_amount: Number.isFinite(tradeAmountValRaw) ? tradeAmountValRaw : Number(selectedTradeAmount || 5.0),
        min_profit: Number.isFinite(minProfitValRaw) ? minProfitValRaw : Number(_userMinProfitUsdt || 0.0003),
        min_net_profit_pct: (() => {
            const el = document.getElementById("cfgMinNetProfitPct");
            const v = el ? parseFloat(el.value) : _userMinNetProfitPct;
            return Number.isFinite(v) && v >= 0 ? v : 0.003;
        })(),
        min_pool_liquidity_usd: (() => {
            const el = document.getElementById("cfgMinPoolLiquidity");
            const v = el ? parseFloat(el.value) : _userMinPoolLiquidityUsd;
            return Number.isFinite(v) && v >= 0 ? v : 5000;
        })(),
        low_fee_v3_only: (() => {
            const el = document.getElementById("cfgLowFeeV3Only");
            return el ? Boolean(el.checked) : true;
        })(),
        slippage_pct: Number.isFinite(slippageValRaw) ? slippageValRaw : Number(getActiveSlippagePct() || 0.5),
        max_price_impact_pct: Number.isFinite(priceImpactValRaw) ? priceImpactValRaw : 2.0,
        max_gas_price_gwei: gasCeilingVal,
    };
    const maxTradeEl = document.getElementById("cfgMaxTradeAmount");
    if (maxTradeEl && parseFloat(maxTradeEl.value) > 0) {
        payload.max_trade_amount = parseFloat(maxTradeEl.value);
    }
    const maxLossEl = document.getElementById("cfgMaxDailyLoss");
    if (maxLossEl && parseFloat(maxLossEl.value) > 0) {
        payload.max_daily_loss = parseFloat(maxLossEl.value);
    }

    const pkEl = document.getElementById("cfgPrivateKey");
    const pkVal = pkEl ? pkEl.value : undefined;
    if (pkEl && !pkEl.readOnly && pkVal !== undefined && pkVal.trim() !== "") {
        payload.private_key = pkVal.trim();
    }

    try {
        const saveSettingsVer = bumpSettingsVersion("save_settings");
        const res = await fetch("/api/settings", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        });
        const json = await res.json().catch(() => null);
        if (json && json.success) {
            const s = (json?.settings && typeof json.settings === "object") ? json.settings : (json || payload);
            if (saveSettingsVer === currentSettingsVersion) {
                if (s?.trade_amount !== undefined && Number(s.trade_amount) > 0) {
                    selectedTradeAmount = Number(s.trade_amount);
                    safeStorage.setItem("customTradeAmount", String(selectedTradeAmount));
                    const customInp = document.getElementById("customTradeInput");
                    if (customInp) customInp.value = selectedTradeAmount;
                    const cfgAmt = document.getElementById("cfgTradeAmount");
                    if (cfgAmt) cfgAmt.value = selectedTradeAmount;
                    const dashLbl = document.getElementById("dashSizingLabel");
                    if (dashLbl) {
                        const qSym = getActiveQuoteCurrency(latestMarketData?.best_route);
                        dashLbl.innerText = `$${selectedTradeAmount.toFixed(2)} ${qSym}`;
                    }
                    document.querySelectorAll(".size-btn").forEach(btn => {
                        const btnVal = parseFloat(btn.innerText.replace("$", ""));
                        btn.classList.toggle("active", Math.abs(btnVal - selectedTradeAmount) < 0.0001);
                    });
                }
                const savedSlip = Number(s?.slippage_pct ?? payload?.slippage_pct);
                if (Number.isFinite(savedSlip) && savedSlip > 0) {
                    safeStorage.setItem("userSlippagePct", String(savedSlip));
                    const slipLbl = document.getElementById("dashSlippageLabel");
                    if (slipLbl) slipLbl.innerText = `${savedSlip}% ${savedSlip <= 0.5 ? "(Safe)" : "(Aggressive)"}`;
                }
                if (s?.min_profit !== undefined && Number.isFinite(Number(s.min_profit))) {
                    _userMinProfitUsdt = Number(s.min_profit);
                }
                if (s?.min_net_profit_pct !== undefined && Number.isFinite(Number(s.min_net_profit_pct))) {
                    _userMinNetProfitPct = Number(s.min_net_profit_pct);
                }
                if (s?.min_pool_liquidity_usd !== undefined && Number.isFinite(Number(s.min_pool_liquidity_usd))) {
                    _userMinPoolLiquidityUsd = Number(s.min_pool_liquidity_usd);
                }
                updateExecutionPlanForAmount(selectedTradeAmount);
            }
            showToast("DEX settings saved successfully!", "success");
            const pkField = document.getElementById("cfgPrivateKey");
            if (pkField) pkField.value = "";
            if (typeof loadSettings === "function") await loadSettings();
            _refreshQuotesAfterSettingsSync();
        } else {
            showToast("Error: " + (json?.message || `HTTP ${res.status}`), "error");
        }
    } catch (err) {
        showToast("Settings save error: " + err, "error");
    }
}

async function clearPrivateKey() {
    try {
        const res = await fetch("/api/settings", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ private_key: "" })
        });
        const json = await res.json();
        if (json.success) {
            showToast("Private key cleared from server memory and database scrubbed.", "success");
            const pkInput = document.getElementById("cfgPrivateKey");
            if (pkInput) {
                pkInput.value = "";
                pkInput.placeholder = "0x... (Optional: Only if running autonomous background bot on server)";
            }
            if (typeof loadSettings === "function") loadSettings();
        } else {
            showToast(json.message || "Failed to clear private key", "error");
        }
    } catch (err) {
        showToast("Error clearing private key: " + err, "error");
    }
}

async function testRpcEndpoint() {
    const msg = document.getElementById("rpcTestMsg");
    if (msg) {
        msg.style.display = "block";
        msg.style.color = "var(--text-muted)";
        msg.innerText = "Connecting to blockchain RPC...";
    }
    try {
        const res = await fetch("/api/rpc-status");
        const json = await res.json();
        if (json.success && json.connected) {
            if (msg) {
                msg.style.color = "var(--profit-color)";
                msg.innerText = `✓ Connected! Block Height: #${json.block_number.toLocaleString()} | Gas: ${json.gas_price_gwei} Gwei`;
            }
        } else {
            if (msg) {
                msg.style.color = "var(--loss-color)";
                msg.innerText = "✗ RPC Connection failed. Check endpoint URL.";
            }
        }
    } catch (err) {
        if (msg) {
            msg.style.color = "var(--loss-color)";
            msg.innerText = "✗ Error: " + err;
        }
    }
}

// ============================================================
// TRADES AUDIT LOG
// ============================================================

let currentTradeFilter = "LIVE";

function setTradeFilter(mode) {
    currentTradeFilter = mode;
    const btnLive = document.getElementById("filterBtnLive");
    const btnSim = document.getElementById("filterBtnSim");
    const btnAll = document.getElementById("filterBtnAll");

    if (btnLive) {
        btnLive.style.background = mode === "LIVE" ? "#dc2626" : "transparent";
        btnLive.style.color = mode === "LIVE" ? "#fff" : "#94a3b8";
    }
    if (btnSim) {
        btnSim.style.background = mode === "SIMULATION" ? "#8b5cf6" : "transparent";
        btnSim.style.color = mode === "SIMULATION" ? "#fff" : "#94a3b8";
    }
    if (btnAll) {
        btnAll.style.background = mode === "ALL" ? "#3b82f6" : "transparent";
        btnAll.style.color = mode === "ALL" ? "#fff" : "#94a3b8";
    }
    loadTrades();
}

async function loadTrades() {
    const tbody = document.getElementById("tradesTableBody");
    if (!tbody) return;

    const tradesTable = document.getElementById("tradesTable");
    if (tradesTable) {
        tradesTable.classList.toggle("hide-mode-col", currentTradeFilter === "LIVE");
    }

    try {
        const filterParam = currentTradeFilter ? `?mode=${currentTradeFilter}` : "";
        const res = await fetch(`/api/trades${filterParam}`);
        const json = await res.json();
        AppTime.syncFromPayload(json);
        const trades = json.trades || [];

        if (trades.length === 0) {
            const emptyMsg = currentTradeFilter === "LIVE"
                ? "No live trades yet."
                : (currentTradeFilter === "SIMULATION"
                    ? "No simulation trades recorded."
                    : "No trade history recorded yet.");
            const colSpan = currentTradeFilter === "LIVE" ? 10 : 11;
            _setDomHtmlIfChanged(tbody, `<tr><td colspan="${colSpan}" style="text-align:center; color:var(--text-muted); padding:30px;">${emptyMsg}</td></tr>`);
            return;
        }

        const tradesHtml = trades.map(t => {
            const shortHash = (t.tx_hash || "").slice(0, 10) + "...";
            const isLive = t.mode === "LIVE";
            const hashLink = isLive
                ? `<a href="https://etherscan.io/tx/${t.tx_hash}" target="_blank" style="color:var(--action-color); text-decoration:underline;">${shortHash}</a>`
                : `<span style="color:#a78bfa; font-family:var(--font-mono);">${shortHash}</span>`;
            const badgeClass = isLive ? "badge-red" : "badge-blue";
            const modeLabel = isLive ? "LIVE" : (t.mode || "SIMULATION");
            const netProf = Number(t.net_profit || 0);
            const profSign = netProf >= 0 ? "+" : "";

            const amtIn = Number(t.amount_in || t.initial_capital || 0);
            const roiVal = t.roi != null ? Number(t.roi) : (amtIn > 0 ? (netProf / amtIn * 100) : 0);
            const roiSign = roiVal >= 0 ? "+" : "";

            const isTradePendingSig = String(t.status || "").toUpperCase() === "PENDING_SIGNATURE";
            const tradeSignData = encodeURIComponent(JSON.stringify({
                buy_dex: t.buy_dex,
                sell_dex: t.sell_dex,
                token_pair: t.token_pair || "WETH/USDT",
                amount_in: amtIn,
                chain_id: t.chain_id || currentSelectedChainId,
            }));
            const tradeStatusCell = `<span class="badge ${t.status === "CONFIRMED" ? "badge-green" : (t.status === "UNPROFITABLE" ? "badge-red" : "badge-yellow")}">${t.status}</span>${isTradePendingSig ? ` <button type="button" class="btn btn-sign-metamask" data-pending="${tradeSignData}" onclick="signPendingRouteFromEl(this)" style="margin-left:6px; padding:3px 8px; font-size:10px; background:#f97316; color:#fff; font-weight:700; border:none; border-radius:4px; cursor:pointer;">🦊 Sign in MetaMask</button>` : ""}`;

            const tradePairStr = t.token_pair || "WETH/USDT";
            const tradeQuoteSym = getPairTokens(tradePairStr).quote;
            const grossVal = Number(t.gross_profit || 0);
            const grossColor = grossVal > 0 ? "var(--profit-color)" : "var(--text-muted)";
            return `
                <tr>
                    <td style="font-family:var(--font-mono); font-size:11px;">${hashLink}</td>
                    <td class="trades-mode-col"><span class="badge ${badgeClass}">${modeLabel}</span></td>
                    <td style="font-weight:600;">
                        <div>${(t.buy_dex || "").replace("_", " ")} ➔ ${(t.sell_dex || "").replace("_", " ")}</div>
                        <div style="font-size:10px; color:var(--text-muted); font-weight:500;">${formatTokenFlow(tradePairStr, false)}</div>
                    </td>
                    <td>${tradePairStr}</td>
                    <td class="num">$${Number(t.amount_in || 0).toFixed(2)} ${tradeQuoteSym}</td>
                    <td class="num" style="color:${grossColor};">${grossVal > 0 ? "+" : ""}$${grossVal.toFixed(4)} ${tradeQuoteSym}</td>
                    <td class="num" style="color:var(--text-muted);">$${Number(t.gas_cost_usdt || 0).toFixed(4)} ${tradeQuoteSym}</td>
                    <td class="num" style="font-weight:700; color:${netProf > 0 ? "var(--profit-color)" : (netProf < 0 ? "var(--loss-color)" : "var(--text-muted)")};">${formatSignedNetWithToken(netProf, tradePairStr, 4)}</td>
                    <td class="num" style="font-weight:700; color:${roiVal > 0 ? "var(--profit-color)" : (roiVal < 0 ? "var(--loss-color)" : "var(--text-muted)")};">${roiSign}${roiVal.toFixed(2)}%</td>
                    <td>${tradeStatusCell}</td>
                    <td style="font-size:11px; color:var(--text-muted);">${AppTime.formatDateTime(t.created_at)}</td>
                </tr>
            `;
        }).join("");
        _setDomHtmlIfChanged(tbody, tradesHtml);

        loadExecutionLogs();
    } catch (err) {
        console.warn("Trades load error:", err);
    }
}

async function loadExecutionLogs() {
    const tbody = document.getElementById("execLogsTableBody");
    if (!tbody) return;

    try {
        const res = await fetch("/api/execution-logs");
        const json = await res.json();
        AppTime.syncFromPayload(json);
        const logs = json.logs || [];

        if (logs.length === 0) {
            _setDomHtmlIfChanged(tbody, `<tr><td colspan="7" style="text-align:center; color:var(--text-muted); padding:20px;">No execution events logged yet.</td></tr>`);
            return;
        }

        const execHtml = logs.map(l => {
            const isFilled = l.status === "FILLED";
            const isPending = l.status === "PENDING_SIGNATURE" || l.event_type === "PENDING_SIGNATURE";
            const isSkipped = l.status === "SKIPPED" || isPending;
            const badgeClass = isFilled ? "badge-green" : (isSkipped ? "badge-yellow" : "badge-red");
            const netProf = Number(l.net_profit || 0);
            const profSign = netProf >= 0 ? "+" : "";
            const logSignData = encodeURIComponent(JSON.stringify({
                route: l.route || "",
                amount_in: Number(l.amount_in || selectedTradeAmount || 5.0),
                chain_id: currentSelectedChainId,
            }));
            const signBtnHtml = isPending
                ? ` <button type="button" class="btn btn-sign-metamask" data-pending="${logSignData}" onclick="signPendingRouteFromEl(this)" style="margin-left:8px; padding:4px 10px; font-size:11px; background:#f97316; color:#fff; font-weight:700; border:none; border-radius:4px; cursor:pointer; vertical-align:middle;">🦊 Sign in MetaMask</button>`
                : "";

            return `
                <tr>
                    <td style="font-size:11px; color:var(--text-muted); font-family:var(--font-mono); white-space:nowrap;">${AppTime.formatDateTime(l.timestamp)}</td>
                    <td><span class="badge ${badgeClass}">${l.event_type}</span></td>
                    <td style="font-weight:600; white-space:nowrap;">${l.route || "-"}</td>
                    <td style="font-family:var(--font-mono); white-space:nowrap;">$${Number(l.amount_in || 0).toFixed(2)}</td>
                    <td style="font-family:var(--font-mono); font-weight:700; white-space:nowrap; color:${netProf >= 0 ? "var(--profit-color)" : "var(--loss-color)"};">${profSign}$${netProf.toFixed(4)}</td>
                    <td><span class="badge ${badgeClass}">${l.status}</span></td>
                    <td style="font-family:var(--font-mono); font-size:11px;">
                        <span style="background:${isSkipped ? 'rgba(245, 158, 11, 0.15)' : 'rgba(148, 163, 184, 0.1)'}; border:1px solid ${isSkipped ? 'rgba(245, 158, 11, 0.4)' : 'rgba(148, 163, 184, 0.2)'}; padding:3px 8px; border-radius:4px; color:${isSkipped ? '#f59e0b' : 'var(--text-bright)'}; display:inline-block; line-height:1.4; word-break:break-word;">
                            ${l.reason || "-"}
                        </span>${signBtnHtml}
                    </td>
                </tr>
            `;
        }).join("");
        _setDomHtmlIfChanged(tbody, execHtml);
    } catch (err) {
        console.warn("Execution logs load error:", err);
    }
}

async function clearTradeHistory() {
    if (!confirm("Are you sure you want to clear all DEX trade history?")) return;
    try {
        await fetch("/api/trades/clear", { method: "POST" });
        showToast("Trade history cleared.", "info");
        loadTrades();
    } catch (err) {
        showToast("Clear error: " + err, "error");
    }
}

// ============================================================
// TOAST NOTIFICATIONS
// ============================================================

const _recentToastCache = new Map();

function showToast(message, type = "info", actionOpts = null) {
    const container = document.getElementById("toastContainer");
    if (!container) return;

    // Deduplicate identical toasts within a cooldown window (3.5s normal, 12s action toast)
    const now = Date.now();
    const dedupMs = actionOpts ? 12000 : 3500;
    const cacheKey = actionOpts?.label ? `${message}::${actionOpts.label}` : message;
    const lastSeen = _recentToastCache.get(cacheKey) || 0;
    if (now - lastSeen < dedupMs) {
        return;
    }
    _recentToastCache.set(cacheKey, now);

    // Limit maximum stacked toasts to 3
    while (container.children.length >= 3) {
        container.removeChild(container.firstChild);
    }

    const icons = {
        success: "✅",
        error: "❌",
        warning: "⚠️",
        info: "ℹ️",
        metamask: "🦊"
    };
    const icon = icons[type] || "ℹ️";
    const borderColor = type === "error" ? "var(--loss-color, #ef4444)" : (type === "success" ? "var(--profit-color, #22c55e)" : (type === "warning" ? "#f59e0b" : (type === "metamask" ? "#f97316" : "var(--action-color, #3b82f6)")));

    const toast = document.createElement("div");
    toast.style.cssText = `
        background: var(--bg-card-elevated);
        border-left: 4px solid ${borderColor};
        border-top: 1px solid var(--border-color);
        border-right: 1px solid var(--border-color);
        border-bottom: 1px solid var(--border-color);
        color: var(--text-bright);
        padding: 12px 18px;
        border-radius: 8px;
        font-size: 13px;
        font-weight: 600;
        display: flex;
        align-items: center;
        gap: 10px;
        box-shadow: 0 10px 25px rgba(0,0,0,0.6);
        pointer-events: auto;
        opacity: 0;
        transform: translateY(-10px);
        transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
        z-index: 999999;
    `;
    const iconSpan = document.createElement("span");
    iconSpan.style.fontSize = "16px";
    iconSpan.textContent = icon;
    const msgSpan = document.createElement("span");
    msgSpan.textContent = message;
    toast.appendChild(iconSpan);
    toast.appendChild(msgSpan);

    if (actionOpts && typeof actionOpts.onClick === "function") {
        const actionBtn = document.createElement("button");
        actionBtn.type = "button";
        actionBtn.className = "btn btn-toast-action";
        actionBtn.textContent = actionOpts.label || "🦊 Sign in MetaMask";
        actionBtn.style.cssText = "margin-left:8px; padding:5px 10px; font-size:11px; background:#f97316; color:#fff; font-weight:700; border:none; border-radius:6px; cursor:pointer; white-space:nowrap;";
        actionBtn.addEventListener("click", (ev) => {
            ev.stopPropagation();
            try {
                actionOpts.onClick();
            } finally {
                if (toast.parentNode) toast.remove();
            }
        });
        toast.appendChild(actionBtn);
    }

    container.appendChild(toast);

    setTimeout(() => {
        toast.style.opacity = "1";
        toast.style.transform = "translateY(0)";
    }, 20);

    setTimeout(() => {
        toast.style.opacity = "0";
        toast.style.transform = "translateY(-8px)";
        setTimeout(() => {
            if (toast.parentNode) toast.remove();
        }, 300);
    }, actionOpts ? 10500 : 4500);
}

// ============================================================
// METAMASK WEB3 WALLET INTEGRATION (EIP-1193 & ETHERS.JS)
// ============================================================

let metamaskAccount = null;
let metamaskChainId = null;
let metamaskProvider = null;
let metamaskSigner = null;
let dexContractAddress = "";
let dexContractABI = null;
let dexArbitrageContract = null;

function updateNetworkCardsVisual(activeChainId) {
    const chainIdNum = Number(activeChainId);

    const chainMap = [
        { id: 8453, cardId: "netCardBase", badgeId: "badgeNetBase", setCardId: "settingsNetCardBase", setBadgeId: "settingsBadgeNetBase", menuCardId: "menuNetCardBase", menuBadgeId: "menuBadgeBase" },
        { id: 84532, cardId: "netCardBaseSepolia", badgeId: "badgeNetBaseSepolia", setCardId: "settingsNetCardBaseSepolia", setBadgeId: "settingsBadgeNetBaseSepolia", menuCardId: "menuNetCardBaseSepolia", menuBadgeId: "menuBadgeBaseSepolia" },
        { id: 137, cardId: "netCardPolygon", badgeId: "badgeNetPolygon", setCardId: "settingsNetCardPolygon", setBadgeId: "settingsBadgeNetPolygon", menuCardId: "menuNetCardPolygon", menuBadgeId: "menuBadgePolygon" },
        { id: 42161, cardId: "netCardArbitrum", badgeId: "badgeNetArbitrum", setCardId: "settingsNetCardArbitrum", setBadgeId: "settingsBadgeNetArbitrum", menuCardId: "menuNetCardArbitrum", menuBadgeId: "menuBadgeArbitrum" },
        { id: 1, cardId: "netCardEthereum", badgeId: "badgeNetEthereum", setCardId: "settingsNetCardEthereum", setBadgeId: "settingsBadgeNetEthereum", menuCardId: "menuNetCardEthereum", menuBadgeId: "menuBadgeEthereum" },
        { id: 11155111, cardId: "netCardSepolia", badgeId: "badgeNetSepolia", setCardId: "settingsNetCardSepolia", setBadgeId: "settingsBadgeNetSepolia", menuCardId: "menuNetCardSepolia", menuBadgeId: "menuBadgeSepolia" }
    ];

    chainMap.forEach(chain => {
        const isActive = (chainIdNum === chain.id);

        // 1. Dashboard Cards
        const card = document.getElementById(chain.cardId);
        const badge = document.getElementById(chain.badgeId);
        if (card) {
            card.classList.toggle("active", isActive);
            if (badge) {
                badge.innerText = isActive ? "ACTIVE" : "SELECT";
                badge.className = "net-status-badge" + (isActive ? " badge-active" : "");
            }
        }

        // 2. Settings Tab Cards
        const setCard = document.getElementById(chain.setCardId);
        const setBadge = document.getElementById(chain.setBadgeId);
        if (setCard) {
            setCard.classList.toggle("active", isActive);
            if (setBadge) {
                setBadge.innerText = isActive ? "ACTIVE" : "SELECT";
                setBadge.className = "net-status-badge" + (isActive ? " badge-active" : "");
            }
        }

        // 3. Dropdown Quick Switch Cards
        const menuCard = document.getElementById(chain.menuCardId);
        const menuBadge = document.getElementById(chain.menuBadgeId);
        if (menuCard) {
            menuCard.classList.toggle("active", isActive);
            if (menuBadge) {
                menuBadge.innerText = isActive ? "ACTIVE" : "SWITCH";
            }
        }
    });

    // 4. Synchronize Header & Settings Select Dropdowns
    const chainSelect = document.getElementById("headerChainSelect");
    if (chainSelect && chainSelect.value != activeChainId) chainSelect.value = activeChainId;
    const cfgChain = document.getElementById("cfgChainId");
    if (cfgChain && cfgChain.value != activeChainId) cfgChain.value = activeChainId;

    // 5. Update global UI labels
    const activeInfo = SUPPORTED_CHAINS[chainIdNum] || { name: `Chain ${chainIdNum}`, short: `ID ${chainIdNum}` };
    const shortUpper = (activeInfo.short || activeInfo.name).toUpperCase();
    setText("globalNetworkText", `NETWORK: ${shortUpper}`);
    setText("heatmapChainLabel", `(${activeInfo.short || activeInfo.name})`);
    setText("bestRouteChainBadge", shortUpper);
    setText("bestRouteChainName", activeInfo.name);
    setText("uniChainLabel", `(${activeInfo.short || activeInfo.name})`);
    setText("sushiChainLabel", `(${activeInfo.short || activeInfo.name})`);
    setText("networkSpeedLabel", `${activeInfo.short} Speed`);
}

async function selectNetwork(chainId, event) {
    if (event) {
        if (typeof event.stopPropagation === "function") event.stopPropagation();
        if (typeof event.preventDefault === "function") event.preventDefault();
    }
    const id = Number(chainId);
    if (!SUPPORTED_CHAINS[id]) return;

    // 1. Immediately invalidate and clear stale data from previous chain
    invalidateAndResetChainUI(id);
    const thisEpoch = currentChainEpoch;

    // 2. If MetaMask is connected, check & prompt network alignment
    if (metamaskAccount) {
        try {
            const currentMmCid = metamaskChainId ? parseInt(metamaskChainId, 16) : null;
            if (currentMmCid !== id) {
                await requestSwitchNetwork(id);
            }
        } catch (switchErr) {
            console.warn("[MetaMask switch warning]:", switchErr);
        }
    }

    // 3. Update backend active blockchain configuration
    try {
        const res = await fetch("/api/chain/switch", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ chain_id: id })
        });
        const json = await res.json();
        if (thisEpoch !== currentChainEpoch) return; // Superseded by rapid switch!

        if (json.success) {
            showToast(`Selected Network: ${json.chain.label}`, "success");
            setValue("headerChainSelect", id);
            setValue("cfgChainId", id);
            if (json.symbol) {
                currentSelectedSymbol = json.symbol;
                safeStorage.setItem("userSelectedSymbol", json.symbol);
            }
            if (json.pair_mode) {
                currentPairMode = json.pair_mode;
                safeStorage.setItem("userPairMode", json.pair_mode);
            }
            currentSelectedRoute = null;
            populatePairSelectors(id, currentSelectedSymbol, currentPairMode);
            if (json.chain.rpc_url) setValue("cfgRpcUrl", json.chain.rpc_url);
            if (json.contract_address !== undefined) {
                setValue("cfgContractAddress", json.contract_address || "");
                dexContractAddress = json.contract_address || "";
                currentContractChainId = id;
            }
            if (typeof loadSettings === "function") loadSettings();
        } else {
            showToast(json.message || "Failed to switch chain", "error");
        }
    } catch (err) {
        console.error("Backend chain switch error:", err);
    }

    // 4. Fetch fresh data for newly selected chain
    fetchMarketData();
    fetchMultiPairData();
    if (metamaskAccount && typeof fetchClientWalletBalances === "function") {
        fetchClientWalletBalances(metamaskAccount, id);
    }
}

async function quickSwitchChain(chainId) {
    return selectNetwork(chainId);
}

function getMetaMaskProvider() {
    if (typeof window.ethereum === "undefined") return null;
    try {
        if (typeof window.ethereum.setMaxListeners === "function") {
            window.ethereum.setMaxListeners(100);
        }
    } catch (e) {}

    if (window.ethereum.providers && window.ethereum.providers.length) {
        window.ethereum.providers.forEach(p => {
            try {
                if (p && typeof p.setMaxListeners === "function") p.setMaxListeners(100);
            } catch (e) {}
        });
        const found = window.ethereum.providers.find(p => p.isMetaMask && !p.isBraveWallet);
        if (found) return found;
        const mm = window.ethereum.providers.find(p => p.isMetaMask);
        if (mm) return mm;
        return window.ethereum.providers[0];
    }
    return window.ethereum;
}

const CLIENT_ERC20_ABI = [
    "function allowance(address owner, address spender) view returns (uint256)",
    "function approve(address spender, uint256 amount) returns (bool)",
    "function balanceOf(address owner) view returns (uint256)",
    "function decimals() view returns (uint8)",
    "function symbol() view returns (string)"
];

const CLIENT_WETH_ABI = [
    "function deposit() payable",
    "function withdraw(uint256 wad)",
    "function balanceOf(address owner) view returns (uint256)",
    "function allowance(address owner, address spender) view returns (uint256)",
    "function approve(address spender, uint256 amount) returns (bool)"
];

const MIN_ETH_GAS_RESERVE = 0.0015;

function resolveChainWethAddress(chainId) {
    const tokens = CLIENT_TOKEN_ADDRESSES[Number(chainId)] || {};
    return (tokens.WETH && tokens.WETH.address) ? tokens.WETH.address : "";
}

async function resolveActiveArbitrageContract(chainId) {
    const targetCid = Number(chainId || currentSelectedChainId);
    if (dexContractAddress && Number(currentContractChainId) === targetCid) {
        return dexContractAddress;
    }
    try {
        const res = await fetch(`/api/contract?chain_id=${encodeURIComponent(targetCid)}`);
        const data = await res.json();
        if (data && data.contract_address) {
            dexContractAddress = data.contract_address;
            dexContractABI = data.abi || dexContractABI;
            currentContractChainId = data.chain_id || targetCid;
            return dexContractAddress;
        }
    } catch (e) {
        console.warn("[WETH Contract Resolve Warning]:", e);
    }
    return dexContractAddress || "";
}

async function refreshWethAllowanceBadge(chainId) {
    const badge = document.getElementById("wethAllowanceBadge");
    const btn = document.getElementById("btnPreApproveTokens");
    const _setApprovalState = (isApproved, labelText, btnText) => {
        if (badge) {
            badge.innerText = labelText;
            badge.className = isApproved ? "badge badge-green" : "badge badge-red";
        }
        if (btn) {
            btn.innerText = btnText || (isApproved ? "Tokens Approved" : "Approve Tokens");
            btn.style.borderColor = isApproved ? "rgba(34,197,94,0.5)" : "rgba(239,68,68,0.55)";
            btn.style.color = isApproved ? "#22c55e" : "#ef4444";
            btn.style.background = isApproved ? "rgba(34,197,94,0.1)" : "rgba(239,68,68,0.1)";
        }
    };
    if (!badge && !btn) return;
    const targetCid = Number(chainId || currentSelectedChainId);
    if (!metamaskAccount) {
        if (badge) {
            badge.innerText = "Allowance: Connect Wallet";
            badge.className = "badge badge-yellow";
        }
        if (btn) {
            btn.innerText = "Approve Tokens";
            btn.style.borderColor = "";
            btn.style.color = "";
            btn.style.background = "";
        }
        return;
    }
    const provider = getMetaMaskProvider();
    const wethAddr = resolveChainWethAddress(targetCid);
    const arbAddr = await resolveActiveArbitrageContract(targetCid);
    if (!provider || !wethAddr) {
        _setApprovalState(false, "Network N/A", "Approve Tokens");
        return;
    }
    if (!arbAddr || !arbAddr.startsWith("0x") || arbAddr.length !== 42 || /^0x0+$/.test(arbAddr)) {
        _setApprovalState(false, "Contract Unset", "Approve Tokens");
        return;
    }
    try {
        const cleanOwner = metamaskAccount.toLowerCase().replace("0x", "").padStart(64, "0");
        const cleanSpender = arbAddr.toLowerCase().replace("0x", "").padStart(64, "0");
        const data = "0xdd62ed3e" + cleanOwner + cleanSpender;

        const tokensMap = CLIENT_TOKEN_ADDRESSES[targetCid] || {};
        const usdcAddr = tokensMap.USDC?.address || "";
        const usdtAddr = tokensMap.USDT?.address || "";

        const _readAllowance = async (tokAddr) => {
            if (!tokAddr) return 0n;
            const hexRes = await provider.request({
                method: "eth_call",
                params: [{ to: tokAddr, data }, "latest"]
            });
            return (hexRes && hexRes !== "0x") ? BigInt(hexRes) : 0n;
        };

        const [wethAllowance, usdcAllowance, usdtAllowance] = await Promise.all([
            _readAllowance(wethAddr),
            _readAllowance(usdcAddr),
            _readAllowance(usdtAddr),
        ]);
        const hasStableApproved = (usdcAllowance > 0n || usdtAllowance > 0n);

        if (hasStableApproved || wethAllowance > 0n) {
            _setApprovalState(true, "Tokens Approved", "Tokens Approved");
        } else {
            _setApprovalState(false, "Approval Required", "Approve Tokens");
        }
    } catch (e) {
        _setApprovalState(false, "Approval Required", "Approve Tokens");
    }
}

async function wrapEthToWeth() {
    const provider = getMetaMaskProvider();
    if (!provider) {
        showMetaMaskModal();
        return;
    }
    if (!metamaskAccount) {
        showToast("Connect MetaMask before wrapping ETH -> WETH.", "warning");
        await connectMetaMask();
        return;
    }
    const amtInput = document.getElementById("wrapEthAmountInput");
    const amt = parseFloat(amtInput?.value || "0");
    if (!Number.isFinite(amt) || amt <= 0) {
        showToast("Enter a positive ETH amount to wrap.", "warning");
        return;
    }
    try {
        const chainIdHex = metamaskChainId || (await provider.request({ method: "eth_chainId" }));
        const chainIdNum = parseInt(chainIdHex, 16);
        const targetChainId = Number(currentSelectedChainId);
        if (chainIdNum !== targetChainId) {
            await requestSwitchNetwork(targetChainId);
            return;
        }
        const wethAddr = resolveChainWethAddress(targetChainId);
        if (!wethAddr) {
            showToast(`WETH contract not configured on Chain ID ${targetChainId}.`, "error");
            return;
        }
        const rawEthHex = await provider.request({ method: "eth_getBalance", params: [metamaskAccount, "latest"] });
        const nativeEthBal = (rawEthHex && rawEthHex !== "0x") ? Number(ethers.formatEther(BigInt(rawEthHex))) : Number(clientWalletBalances.eth || 0);
        if (nativeEthBal - amt < MIN_ETH_GAS_RESERVE) {
            const maxWrap = Math.max(0, nativeEthBal - MIN_ETH_GAS_RESERVE);
            showToast(`Gas reserve guard: keep at least ${MIN_ETH_GAS_RESERVE} ETH for gas. Max safe wrap: ${maxWrap.toFixed(4)} ETH.`, "warning");
            return;
        }
        const activeSigner = await getOrRefreshSigner(targetChainId);
        const wethContract = new ethers.Contract(wethAddr, CLIENT_WETH_ABI, activeSigner);
        const weiVal = ethers.parseEther(amt.toFixed(18));
        showToast(`Confirm Wrap ${amt.toFixed(4)} ETH -> WETH in MetaMask...`, "info");
        const tx = await wethContract.deposit({ value: weiVal });
        showToast(`Wrapping submitted (${tx.hash.slice(0, 10)}...). Waiting confirmation...`, "info");
        await tx.wait(1);
        showToast(`Successfully wrapped ${amt.toFixed(4)} ETH into WETH!`, "success");
        await fetchClientWalletBalances(metamaskAccount, targetChainId);
    } catch (err) {
        if (err.code === "ACTION_REJECTED" || err.code === 4001) {
            showToast("Wrap ETH transaction rejected in MetaMask.", "warning");
        } else {
            showToast(`Wrap ETH error: ${err.message || err}`, "error");
        }
    }
}

async function unwrapWethToEth() {
    const provider = getMetaMaskProvider();
    if (!provider) {
        showMetaMaskModal();
        return;
    }
    if (!metamaskAccount) {
        showToast("Connect MetaMask before unwrapping WETH -> ETH.", "warning");
        await connectMetaMask();
        return;
    }
    const amtInput = document.getElementById("wrapEthAmountInput");
    const amt = parseFloat(amtInput?.value || "0");
    if (!Number.isFinite(amt) || amt <= 0) {
        showToast("Enter a positive WETH amount to unwrap.", "warning");
        return;
    }
    try {
        const chainIdHex = metamaskChainId || (await provider.request({ method: "eth_chainId" }));
        const chainIdNum = parseInt(chainIdHex, 16);
        const targetChainId = Number(currentSelectedChainId);
        if (chainIdNum !== targetChainId) {
            await requestSwitchNetwork(targetChainId);
            return;
        }
        const wethAddr = resolveChainWethAddress(targetChainId);
        if (!wethAddr) {
            showToast(`WETH contract not configured on Chain ID ${targetChainId}.`, "error");
            return;
        }
        const activeSigner = await getOrRefreshSigner(targetChainId);
        const wethContract = new ethers.Contract(wethAddr, CLIENT_WETH_ABI, activeSigner);
        const wad = ethers.parseEther(amt.toFixed(18));
        const wethBal = await wethContract.balanceOf(metamaskAccount);
        if (wethBal < wad) {
            showToast(`Insufficient WETH balance (${Number(ethers.formatEther(wethBal)).toFixed(4)} WETH available).`, "warning");
            return;
        }
        showToast(`Confirm Unwrap ${amt.toFixed(4)} WETH -> ETH in MetaMask...`, "info");
        const tx = await wethContract.withdraw(wad);
        showToast(`Unwrapping submitted (${tx.hash.slice(0, 10)}...). Waiting confirmation...`, "info");
        await tx.wait(1);
        showToast(`Successfully unwrapped ${amt.toFixed(4)} WETH to ETH!`, "success");
        await fetchClientWalletBalances(metamaskAccount, targetChainId);
    } catch (err) {
        if (err.code === "ACTION_REJECTED" || err.code === 4001) {
            showToast("Unwrap WETH transaction rejected in MetaMask.", "warning");
        } else {
            showToast(`Unwrap WETH error: ${err.message || err}`, "error");
        }
    }
}

const CLIENT_ROUTER_V2_ABI = [
    "function swapExactTokensForTokens(uint amountIn, uint amountOutMin, address[] calldata path, address to, uint deadline) returns (uint[] memory amounts)",
    "function swapExactETHForTokens(uint amountOutMin, address[] calldata path, address to, uint deadline) payable returns (uint[] memory amounts)",
    "function swapExactTokensForETH(uint amountIn, uint amountOutMin, address[] calldata path, address to, uint deadline) returns (uint[] memory amounts)",
    "function getAmountsOut(uint amountIn, address[] calldata path) view returns (uint[] memory amounts)"
];

const CLIENT_DEX_ARBITRAGE_ABI = [
    "function executeArbitrage((address routerBuy, address routerSell, address tokenIn, address tokenOut, uint256 amountIn, uint256 minAmountOutLeg1, uint256 minProfit, uint256 deadline) params) external returns (uint256 netProfit)",
    "function executeArbitrageV3((address routerBuy, address routerSell, address quoterBuy, address quoterSell, address tokenIn, address tokenOut, uint256 amountIn, uint256 minAmountOutLeg1, uint256 minProfit, uint256 deadline, uint8 buyRouterType, uint8 sellRouterType, uint24 buyFee, uint24 sellFee) params) external returns (uint256 netProfit)",
    "function simulateArbitrage((address routerBuy, address routerSell, address tokenIn, address tokenOut, uint256 amountIn, uint256 minAmountOutLeg1, uint256 minProfit, uint256 deadline) params) external view returns (bool profitable, uint256 expectedProfit, uint256 leg1Output, uint256 leg2Output)",
    "function simulateArbitrageV3((address routerBuy, address routerSell, address quoterBuy, address quoterSell, address tokenIn, address tokenOut, uint256 amountIn, uint256 minAmountOutLeg1, uint256 minProfit, uint256 deadline, uint8 buyRouterType, uint8 sellRouterType, uint24 buyFee, uint24 sellFee) params) external view returns (bool profitable, uint256 expectedProfit, uint256 leg1Output, uint256 leg2Output)",
    "function supportsV3() external pure returns (bool)",
    "event ArbitrageExecuted(address indexed caller, address indexed routerBuy, address indexed routerSell, address tokenIn, address tokenOut, uint256 amountIn, uint256 finalBalance, uint256 netProfit, uint256 timestamp)"
];

const CLIENT_V3_QUOTERS = {
    42161: {
        Uniswap_V3: "0x61fFE014bA17989E743c5F6cB21bF9697530B21e",
        PancakeSwap_V3: "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997",
        Camelot_V3: "0x0Fc73040b26E9bC8514fA028D998E73A254Fa76E",
    },
};

function resolveClientRouterType(dexName, routeObj = null) {
    const low = String(dexName || "").toLowerCase();
    if (!low.includes("v3")) return 0;
    const buyMatch = routeObj && routeObj.buy_dex === dexName && routeObj.buy_router_type !== undefined;
    const sellMatch = routeObj && routeObj.sell_dex === dexName && routeObj.sell_router_type !== undefined;
    if (buyMatch) return Number(routeObj.buy_router_type);
    if (sellMatch) return Number(routeObj.sell_router_type);
    if (low.includes("camelot")) return 3;
    if (low.includes("pancake")) return 2;
    return 1;
}

async function preApproveTokens() {
    const provider = getMetaMaskProvider();
    if (!provider) {
        showMetaMaskModal();
        return;
    }
    if (!metamaskAccount) {
        showToast("Please connect your MetaMask wallet first!", "warning");
        await connectMetaMask();
        return;
    }

    try {
        if (!metamaskSigner) {
            await initEthersProviderAndSigner();
        }

        const chainIdHex = metamaskChainId || (await provider.request({ method: "eth_chainId" }));
        const chainIdNum = parseInt(chainIdHex, 16);
        const targetChainId = currentSelectedChainId;

        if (chainIdNum !== targetChainId) {
            const targetInfo = SUPPORTED_CHAINS[targetChainId] || { short: `Chain ${targetChainId}` };
            showToast(`MetaMask is on a different network. Switching to ${targetInfo.short}...`, "warning");
            await requestSwitchNetwork(targetChainId);
            return;
        }

        if (!SUPPORTED_CHAINS[chainIdNum]) {
            showToast(`Current network (Chain ID: ${chainIdNum}) is not supported. Please switch to a supported network.`, "error");
            return;
        }
        const tokens = CLIENT_TOKEN_ADDRESSES[chainIdNum];
        const routers = CLIENT_ROUTER_ADDRESSES[chainIdNum];

        if (!tokens || !routers) {
            showToast(`No router or token definitions found for Chain ID ${chainIdNum}.`, "error");
            return;
        }

        let tokenObj = tokens.USDC || tokens.USDT;
        const activePair = (currentPairMode === "manual" ? currentSelectedSymbol : "") || latestMarketData?.symbol || "";
        const activeQuote = activePair.includes("/") ? activePair.split("/")[1] : "";
        const usdcBalAppr = Number(clientWalletBalances.usdc || 0);
        const usdtBalAppr = Number(clientWalletBalances.usdt || 0);
        if (activeQuote === "USDT" && tokens.USDT && usdtBalAppr > 0) {
            tokenObj = tokens.USDT;
        } else if (activeQuote === "USDC" && tokens.USDC && usdcBalAppr > 0) {
            tokenObj = tokens.USDC;
        } else if (usdcBalAppr > 0 && tokens.USDC && usdcBalAppr >= usdtBalAppr) {
            tokenObj = tokens.USDC;
        } else if (usdtBalAppr > 0 && tokens.USDT) {
            tokenObj = tokens.USDT;
        } else if (chainIdNum === 11155111) {
            tokenObj = tokens.USDT || tokens.USDC;
        }
        if (!tokenObj) {
            showToast("No stablecoin found to approve.", "error");
            return;
        }

        const routerName = currentSelectedRoute?.buy_dex || latestMarketData?.best_route?.buy_dex || "Uniswap_V2";
        const routerAddress = routers[routerName] || routers.Uniswap_V2 || Object.values(routers)[0];
        const arbContractAddr = await resolveActiveArbitrageContract(chainIdNum);
        const spenderAddress = (arbContractAddr && arbContractAddr.startsWith("0x") && arbContractAddr.length === 42 && !/^0x0+$/.test(arbContractAddr))
            ? arbContractAddr
            : routerAddress;
        const activeSigner = await getOrRefreshSigner(chainIdNum);
        const tokenContract = new ethers.Contract(tokenObj.address, CLIENT_ERC20_ABI, activeSigner);

        showToast(`Checking allowance for ${tokenObj.symbol || 'USDC'}...`, "info");
        const currentAllowance = await tokenContract.allowance(metamaskAccount, spenderAddress);

        if (currentAllowance > ethers.parseUnits("1000", tokenObj.decimals)) {
            showToast(`${tokenObj.symbol || 'Token'} already approved!`, "success");
            await refreshWethAllowanceBadge(chainIdNum);
            return;
        }

        showToast(`Please confirm ${tokenObj.symbol || 'Token'} Approval in MetaMask...`, "info");
        const tx = await tokenContract.approve(spenderAddress, ethers.MaxUint256);
        showToast(`Approval submitted! Hash: ${tx.hash.slice(0, 10)}... Waiting for confirmation...`, "info");
        await tx.wait(1);
        showToast(`${tokenObj.symbol || 'Token'} approved for trading!`, "success");
        await refreshWethAllowanceBadge(chainIdNum);
    } catch (err) {
        if (err.code === "ACTION_REJECTED" || err.code === 4001 || (err.message && err.message.toLowerCase().includes("rejected"))) {
            showToast("Approval signature rejected in MetaMask.", "warning");
        } else {
            showToast(`Approval error: ${err.message || err}`, "error");
        }
    }
}

let clientWalletBalances = {
    eth: 0,
    weth: 0,
    usdt: 0,
    usdc: 0,
    usdbc: 0,
    usdc_e: 0,
    updated: 0
};

const _lastGoodClientWalletBalances = {};
const _CLIENT_BAL_STALE_TTL_MS = 60000;

async function _mmProviderRequestWithRetry(provider, reqArgs, retries = 1) {
    let lastErr = null;
    for (let i = 0; i <= retries; i++) {
        try {
            return await provider.request(reqArgs);
        } catch (err) {
            lastErr = err;
            if (i < retries) {
                await new Promise(r => setTimeout(r, 150));
            }
        }
    }
    throw lastErr;
}

async function fetchClientWalletBalances(account, chainIdNum) {
    const provider = getMetaMaskProvider();
    if (!provider || !account) return;

    // Always read from MetaMask's ACTUAL current chain — not the UI-selected chain.
    // This fixes Sepolia ETH showing 0 when MetaMask is on Sepolia but bot UI shows Base.
    let actualMmChainId = Number(chainIdNum || currentSelectedChainId);
    try {
        const hex = await provider.request({ method: "eth_chainId" });
        if (hex) actualMmChainId = parseInt(hex, 16);
    } catch (e) {}

    // If MetaMask is not on any supported chain, show disconnected
    if (!SUPPORTED_CHAINS[actualMmChainId]) {
        clientWalletBalances = { eth: 0, weth: 0, usdt: 0, usdc: 0, usdbc: 0, usdc_e: 0, updated: Date.now(), stale: false };
        setText("balETH", "--");
        setText("balETHusd", "--");
        setText("balWETH", "--");
        setText("balWETHusd", "--");
        setText("balUSDT", "--");
        setText("balUSDC", "--");
        setText("kpiBalance", "--");
        return;
    }

    const balCacheKey = `${String(account).toLowerCase()}_${actualMmChainId}`;
    const prevGoodEntry = _lastGoodClientWalletBalances[balCacheKey];
    const hasFreshStaleFallback = Boolean(prevGoodEntry && (Date.now() - prevGoodEntry.ts) <= _CLIENT_BAL_STALE_TTL_MS);
    const nextBal = hasFreshStaleFallback
        ? { ...prevGoodEntry.balances, updated: prevGoodEntry.ts, stale: false }
        : { eth: 0, weth: 0, usdt: 0, usdc: 0, usdbc: 0, usdc_e: 0, updated: Date.now(), stale: false };
    let anyLegFailed = false;
    let anyLegSucceeded = false;

    try {
        // 1. Native ETH / SepoliaETH / POL balance via eth_getBalance (with retry, preserving last-known-good on transient failure)
        const ethPromise = _mmProviderRequestWithRetry(provider, {
            method: "eth_getBalance",
            params: [account, "latest"]
        }, 1).then(hexBal => {
            if (hexBal && hexBal !== "0x") {
                nextBal.eth = parseInt(hexBal, 16) / 1e18;
                anyLegSucceeded = true;
            } else {
                anyLegFailed = true;
            }
        }).catch(e => {
            anyLegFailed = true;
            console.warn("[ETH balance error — preserving last-known-good]:", e);
        });

        // 2. Token balances via ERC20 balanceOf eth_call (in parallel with retry)
        const tokens = CLIENT_TOKEN_ADDRESSES[actualMmChainId];
        let tokenPromises = [];
        if (tokens) {
            const cleanAddr = account.toLowerCase().replace("0x", "").padStart(64, "0");
            const balanceOfData = "0x70a08231" + cleanAddr;

            tokenPromises = Object.entries(tokens).map(async ([sym, info]) => {
                if (!info || !info.address) return;
                try {
                    const hexRes = await _mmProviderRequestWithRetry(provider, {
                        method: "eth_call",
                        params: [{ to: info.address, data: balanceOfData }, "latest"]
                    }, 1);
                    if (hexRes && hexRes !== "0x") {
                        const rawVal = BigInt(hexRes);
                        const dec = (typeof info.decimals === "number" && info.decimals >= 0 && info.decimals <= 36) ? info.decimals : 18;
                        const divisor = 10n ** BigInt(dec);
                        const whole = rawVal / divisor;
                        const rem = rawVal % divisor;
                        const val = Number(whole) + (Number(rem) / Number(divisor));
                        if (sym === "USDC") nextBal.usdc = val;
                        else if (sym === "USDbC") nextBal.usdbc = val;
                        else if (sym === "USDC.e") nextBal.usdc_e = val;
                        else if (sym === "USDT") nextBal.usdt = val;
                        else if (sym === "WETH") nextBal.weth = val;
                        anyLegSucceeded = true;
                    } else {
                        anyLegFailed = true;
                    }
                } catch (tokErr) {
                    anyLegFailed = true;
                    console.warn(`[Balance fetch error for ${sym} on chain ${actualMmChainId} — preserving cached]:`, tokErr);
                }
            });
        }

        await Promise.all([ethPromise, ...tokenPromises]);
        if (anyLegSucceeded || !hasFreshStaleFallback) {
            nextBal.stale = anyLegFailed;
            nextBal.updated = Date.now();
            clientWalletBalances = nextBal;
            if (!anyLegFailed && anyLegSucceeded) {
                _lastGoodClientWalletBalances[balCacheKey] = {
                    ts: nextBal.updated,
                    balances: { ...nextBal },
                };
            }
            _recordKnownFundedWallet(nextBal.eth, Number(nextBal.usdc || 0) + Number(nextBal.usdt || 0) + Number(nextBal.usdbc || 0));
        } else {
            clientWalletBalances = { ...prevGoodEntry.balances, updated: prevGoodEntry.ts, stale: true };
        }
        // Render final balances using MetaMask's actual chain labels
        renderClientWalletBalances(actualMmChainId);
        refreshWethAllowanceBadge(actualMmChainId);
    } catch (err) {
        console.warn("[Client Web3 Balance fetch error]:", err);
    }
}


function renderClientWalletBalances(chainId) {
    if (!metamaskAccount) return;
    // Use passed chainId (MetaMask actual) or fallback to currentSelectedChainId
    const activeChain = Number(chainId || currentSelectedChainId);
    const ethPrice = latestMarketData && latestMarketData.summary && latestMarketData.summary.eth_price_usdt ? Number(latestMarketData.summary.eth_price_usdt) : 3000;
    const chainConfig = SUPPORTED_CHAINS[activeChain] || { short: "ETH", currency: "ETH", nativeCurrency: { symbol: "ETH" } };
    const nativeSym = chainConfig.currency || (chainConfig.nativeCurrency ? chainConfig.nativeCurrency.symbol : "ETH");
    const walletSnippetEl = document.getElementById("sidebarWalletSnippet");
    if (walletSnippetEl) {
        walletSnippetEl.textContent = metamaskAccount ? `${metamaskAccount.slice(0, 6)}...${metamaskAccount.slice(-4)}` : "--";
    }
    const quoteSym = getActiveQuoteCurrency();


    setText("balETH", `${Number(clientWalletBalances.eth || 0).toFixed(4)} ${nativeSym}`);
    setText("balETHusd", `≈ $${(Number(clientWalletBalances.eth || 0) * ethPrice).toFixed(2)} ${quoteSym}`);
    setText("balWETH", `${Number(clientWalletBalances.weth || 0).toFixed(4)} WETH`);
    setText("balWETHusd", `≈ $${(Number(clientWalletBalances.weth || 0) * ethPrice).toFixed(2)} ${quoteSym}`);
    setText("wrapCardEthBal", `${Number(clientWalletBalances.eth || 0).toFixed(4)} ${nativeSym}`);
    setText("wrapCardWethBal", `${Number(clientWalletBalances.weth || 0).toFixed(4)} WETH`);
    setText("balUSDT", `$${Number(clientWalletBalances.usdt || 0).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 4 })} USDT`);

    const effectiveUsdc = activeChain === 42161
        ? Number(clientWalletBalances.usdc || 0)
        : (Number(clientWalletBalances.usdc || 0) + Number(clientWalletBalances.usdbc || 0) + Number(clientWalletBalances.usdc_e || 0));
    const usdcLabel = activeChain === 42161
        ? "USDC"
        : ((clientWalletBalances.usdbc > 0 && (clientWalletBalances.usdc || 0) === 0)
            ? "USDbC"
            : ((clientWalletBalances.usdc_e > 0 && (clientWalletBalances.usdc || 0) === 0) ? "USDC.e" : "USDC"));
    setText("balUSDC", `$${Number(effectiveUsdc).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 4 })} ${usdcLabel}`);

    const totalStable = (clientWalletBalances.usdt || 0) + effectiveUsdc;
    const totalEthEquity = ((clientWalletBalances.eth || 0) + (clientWalletBalances.weth || 0)) * ethPrice;
    const totalEquity = totalStable + totalEthEquity;
    setText("kpiBalance", `$${totalEquity.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`);
    setText("balETHBadge", nativeSym);
}

let metaMaskListenersAttached = false;

function initMetaMask() {
    const provider = getMetaMaskProvider();
    if (!provider) {
        window.addEventListener("ethereum#initialized", () => {
            initMetaMask();
        }, { once: true });
        console.log("[MetaMask]: Provider not yet detected in browser window.");
        return;
    }

    // Prevent EventEmitter memory leak warnings in MetaMask contentscript
    if (typeof provider.setMaxListeners === "function") {
        try {
            provider.setMaxListeners(50);
        } catch (e) {}
    }

    // Register standard EIP-1193 listeners safely without accumulating duplicates
    if (!metaMaskListenersAttached) {
        try {
            if (typeof provider.removeListener === "function") {
                provider.removeListener("accountsChanged", handleAccountsChanged);
                provider.removeListener("chainChanged", handleChainChanged);
                provider.removeListener("disconnect", handleMetaMaskDisconnect);
            }
            provider.on("accountsChanged", handleAccountsChanged);
            provider.on("chainChanged", handleChainChanged);
            provider.on("disconnect", handleMetaMaskDisconnect);
            metaMaskListenersAttached = true;
        } catch (listenerErr) {
            console.warn("[MetaMask]: Listener registration warning:", listenerErr);
        }
    }

    // Silent session restoration via eth_accounts (never calls eth_requestAccounts)
    restoreMetaMaskSession(true);
    if (!window._mmFocusSyncAttached) {
        window._mmFocusSyncAttached = true;
        const _syncOnFocus = () => {
            if (document.visibilityState !== "hidden") {
                restoreMetaMaskSession(true);
            }
        };
        window.addEventListener("focus", _syncOnFocus);
        document.addEventListener("visibilitychange", _syncOnFocus);
    }
}

async function restoreMetaMaskSession(forceCheck = false) {
    const provider = getMetaMaskProvider();
    if (!provider) return;
    const wasConnected = safeStorage.getItem("metamask_connected") === "true";
    if (!wasConnected && !forceCheck) return;

    try {
        const accounts = await provider.request({ method: "eth_accounts" });
        if (accounts && accounts.length > 0) {
            if (!metamaskAccount || metamaskAccount.toLowerCase() !== accounts[0].toLowerCase()) {
                await handleAccountsChanged(accounts, false);
            } else {
                const chainHex = await provider.request({ method: "eth_chainId" }).catch(() => metamaskChainId);
                if (chainHex) metamaskChainId = chainHex;
                updateWalletUIConnected(metamaskAccount, metamaskChainId);
            }
        } else if (wasConnected) {
            safeStorage.removeItem("metamask_connected");
        }
    } catch (err) {
        console.warn("[MetaMask]: Session restore failed:", err);
    }
}

async function connectMetaMask() {
    const provider = getMetaMaskProvider();
    if (!provider) {
        showMetaMaskModal();
        return;
    }

    try {
        showToast("Connecting to MetaMask...", "info");
        let accounts = [];
        try {
            accounts = await provider.request({ method: "eth_requestAccounts" });
        } catch (reqErr) {
            if (reqErr.code === 4001) {
                showToast("Connection cancelled in MetaMask.", "warning");
                return;
            }
            if (reqErr.code === -32002) {
                showToast("MetaMask request already pending! Open your MetaMask extension to approve.", "warning");
                return;
            }
            throw reqErr;
        }

        if (!accounts || accounts.length === 0) {
            showToast("No account authorized in MetaMask.", "warning");
            return;
        }

        safeStorage.setItem("metamask_connected", "true");
        await handleAccountsChanged(accounts, true);
    } catch (err) {
        console.warn("[MetaMask connect error]:", err);
        showToast(`MetaMask error: ${err.message || err}`, "error");
    }
}

function handleUnsupportedChain(chainId) {
    console.warn(`[Unsupported Network]: Connected to chain ID ${chainId}`);
    const supportedList = Object.entries(SUPPORTED_CHAINS).map(([id, info]) => `${info.short} (${id})`).join(", ");
    showToast(`Unsupported Network (Chain ID: ${chainId}). Supported networks: ${supportedList}`, "error");

    // Clear network cards active highlight since current connected network is not supported
    document.querySelectorAll(".network-card, .dropdown-net-card").forEach(el => el.classList.remove("active"));
    document.querySelectorAll(".net-status-badge").forEach(el => {
        el.innerText = "SELECT";
        el.classList.remove("badge-active");
    });

    // Update wallet badges to alert user
    const dot = document.getElementById("walletNetworkIndicator");
    if (dot) {
        dot.className = "network-dot dot-red";
        dot.title = `Unsupported Network! Connected to Chain ID ${chainId}. Please switch to a supported network.`;
    }
    const netText = document.getElementById("menuNetworkText");
    if (netText) netText.innerText = `Unsupported (ID: ${chainId})`;
    const netDot = document.getElementById("menuNetworkDot");
    if (netDot) netDot.className = "network-dot dot-red";
    const netBadge = document.getElementById("menuNetworkBadge");
    if (netBadge) netBadge.className = "network-name-badge wrong-network";
    const portBadge = document.getElementById("walletAddressBadge");
    if (portBadge && metamaskAccount) {
        const shortAddr = metamaskAccount.slice(0, 6) + "..." + metamaskAccount.slice(-4);
        portBadge.innerText = `${shortAddr} (Unsupported Chain: ${chainId})`;
        portBadge.className = "badge badge-red";
    }
}

async function _syncWalletConnectToBackend(address, chainId) {
    if (!address || !currentAuthUser) return false;
    try {
        const res = await fetch("/api/wallet/connect", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                address,
                chain_id: Number(chainId || currentSelectedChainId || 42161)
            })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.success) {
            const errMsg = data?.message || `Wallet bind rejected (HTTP ${res.status}). Check login session or ALLOWED_ORIGINS.`;
            console.warn("[MetaMask Sync Failed]:", res.status, errMsg);
            if (typeof showToast === "function") {
                showToast(errMsg, "error");
            }
            return false;
        }
        if (data.wallet) {
            const bw = data.wallet;
            if ((clientWalletBalances.eth || 0) === 0 && Number(bw.eth || 0) > 0) clientWalletBalances.eth = Number(bw.eth);
            if ((clientWalletBalances.weth || 0) === 0 && Number(bw.weth || 0) > 0) clientWalletBalances.weth = Number(bw.weth);
            if ((clientWalletBalances.usdt || 0) === 0 && Number(bw.usdt || 0) > 0) clientWalletBalances.usdt = Number(bw.usdt);
            if ((clientWalletBalances.usdc || 0) === 0 && Number(bw.usdc || 0) > 0) clientWalletBalances.usdc = Number(bw.usdc);
            if (typeof renderClientWalletBalances === "function") {
                renderClientWalletBalances(bw.chain_id || chainId);
            }
        }
        if (typeof fetchMarketData === "function") {
            fetchMarketData();
        }
        return true;
    } catch (err) {
        console.warn("[MetaMask Sync Error]:", err);
        if (typeof showToast === "function") {
            showToast(`Wallet sync error: ${err?.message || err}`, "error");
        }
        return false;
    }
}

async function handleAccountsChanged(accounts, notifyUser = true) {
    if (!accounts || accounts.length === 0) {
        disconnectMetaMask();
        return;
    }

    metamaskAccount = accounts[0];
    safeStorage.setItem("metamask_connected", "true");

    try {
        const provider = getMetaMaskProvider();
        metamaskChainId = provider ? await provider.request({ method: "eth_chainId" }) : null;
    } catch (e) {
        metamaskChainId = null;
    }

    let activeCid = metamaskChainId ? parseInt(metamaskChainId, 16) : currentSelectedChainId;

    // Auto-detect MetaMask chain and switch bot configuration if supported
    if (metamaskChainId) {
        const mmCid = parseInt(metamaskChainId, 16);
        if (SUPPORTED_CHAINS[mmCid]) {
            activeCid = mmCid;
            currentSelectedChainId = mmCid;
            safeStorage.setItem("userSelectedChainId", mmCid);
            updateNetworkCardsVisual(mmCid);
        } else {
            handleUnsupportedChain(mmCid);
        }
    }

    // 1. IMMEDIATE OPTIMISTIC UI UPDATE - Instant feedback for user!
    updateWalletUIConnected(metamaskAccount, metamaskChainId);

    if (notifyUser) {
        const short = metamaskAccount.slice(0, 6) + "..." + metamaskAccount.slice(-4);
        const chainName = SUPPORTED_CHAINS[activeCid]?.short || `Chain ${activeCid}`;
        if (activeCid && activeCid !== 42161) {
            showToast(`MetaMask Connected: ${short} on ${chainName} — switch to Arbitrum One (42161) for live trading.`, "warning");
        } else {
            showToast(`MetaMask Connected: ${short} on ${chainName}`, "success");
        }
    }

    // 2. Direct, parallel client balance fetch immediately from MetaMask
    if (typeof fetchClientWalletBalances === "function") {
        fetchClientWalletBalances(metamaskAccount, activeCid);
    }

    // 3. Non-blocking initialization of signer and contract in background
    initEthersProviderAndSigner().catch(e => console.warn("[Signer init warn]:", e));
    initContractInstance(false).catch(e => console.warn("[Contract init warn]:", e));

    // 4. Asynchronous backend synchronization ONLY when authenticated (no unauthenticated 401s while logged out)
    if (!currentAuthUser) return;

    if (metamaskChainId && SUPPORTED_CHAINS[parseInt(metamaskChainId, 16)] && Number(currentSelectedChainId) !== Number(activeCid)) {
        fetch("/api/chain/switch", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ chain_id: activeCid })
        }).catch(err => console.warn("[MetaMask auto-switch error]:", err));
    }

    _syncWalletConnectToBackend(metamaskAccount, activeCid);
}

async function handleChainChanged(chainIdHex) {
    metamaskChainId = chainIdHex;
    const newChainId = parseInt(chainIdHex, 16);
    console.log("[MetaMask]: Chain changed to:", newChainId, chainIdHex);
    await initEthersProviderAndSigner();

    // Preserve metamaskAccount! Network switching must not lose wallet connection
    if (metamaskAccount) {
        updateWalletUIConnected(metamaskAccount, chainIdHex);
    }

    // Synchronize network cards and backend config if chain is supported
    if (SUPPORTED_CHAINS[newChainId]) {
        invalidateAndResetChainUI(newChainId);
        try {
            const res = await fetch("/api/chain/switch", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ chain_id: newChainId })
            });
            const data = await res.json();
            if (data.success) {
                showToast(`Switched bot to ${SUPPORTED_CHAINS[newChainId].name}`, "info");
            }
        } catch (e) {
            console.warn("[Chain sync to backend error]:", e);
        }
        await initContractInstance(true);
        if (newChainId !== 42161) {
            showToast(`Connected to ${SUPPORTED_CHAINS[newChainId].short} (Chain ${newChainId}) — switch to Arbitrum One (42161) for live Arbitrum trading.`, "warning");
        }
        if (metamaskAccount && typeof fetchClientWalletBalances === "function") {
            fetchClientWalletBalances(metamaskAccount, newChainId);
        }
        fetchMarketData();
        fetchMultiPairData();
    } else {
        handleUnsupportedChain(newChainId);
    }
}

async function handleMetaMaskDisconnect(error) {
    console.log("[MetaMask]: Provider disconnect event:", error);
    const provider = getMetaMaskProvider();
    if (provider) {
        try {
            const accounts = await provider.request({ method: "eth_accounts" });
            if (accounts && accounts.length > 0) {
                console.log("[MetaMask]: Ignoring transient disconnect while account remains authorized:", accounts[0]);
                const chainHex = await provider.request({ method: "eth_chainId" }).catch(() => metamaskChainId);
                if (chainHex) metamaskChainId = chainHex;
                updateWalletUIConnected(accounts[0], metamaskChainId);
                return;
            }
        } catch (e) {
            // Fall through only if provider confirms no accounts or is unavailable
        }
    }
    disconnectMetaMask();
}

async function disconnectMetaMask(event) {
    if (event) event.stopPropagation();
    metamaskAccount = null;
    metamaskChainId = null;
    metamaskSigner = null;
    dexArbitrageContract = null;
    safeStorage.removeItem("metamask_connected");
    clientWalletBalances = { eth: 0, weth: 0, usdt: 0, usdc: 0, updated: 0 };

    closeWalletDropdown();
    updateWalletUIDisconnected();

    try {
        await fetch("/api/wallet/disconnect", { method: "POST" });
        showToast("MetaMask wallet disconnected.", "info");
        fetchMarketData();
    } catch (err) {
        console.warn("[Disconnect error]:", err);
    }
}

/**
 * Obtains and verifies a fresh, transaction-capable ethers.Signer from MetaMask.
 * Uses BrowserProvider(provider, "any") to handle dynamic network changes.
 * Throws a descriptive error if the transaction runner is missing or read-only.
 */
async function getOrRefreshSigner(requiredChainId = null) {
    const rawProvider = getMetaMaskProvider();
    if (!rawProvider) {
        throw new Error("No Web3 wallet provider detected. Please install or enable MetaMask.");
    }

    // 1. Verify or prompt account authorization
    let accounts = [];
    try {
        accounts = await rawProvider.request({ method: "eth_accounts" });
    } catch (e) {
        accounts = [];
    }

    if (!accounts || accounts.length === 0) {
        try {
            accounts = await rawProvider.request({ method: "eth_requestAccounts" });
        } catch (reqErr) {
            if (reqErr.code === 4001 || (reqErr.message && reqErr.message.toLowerCase().includes("rejected"))) {
                throw new Error("MetaMask account connection was rejected by the user.");
            }
            throw reqErr;
        }
    }

    if (!accounts || accounts.length === 0) {
        throw new Error("No authorized accounts in MetaMask. Please connect and unlock your wallet.");
    }

    metamaskAccount = accounts[0];

    // 2. Network alignment verification
    const currentChainHex = await rawProvider.request({ method: "eth_chainId" });
    const currentChainId = parseInt(currentChainHex, 16);
    metamaskChainId = currentChainHex;

    if (requiredChainId && currentChainId !== Number(requiredChainId)) {
        throw new Error(`Wallet is connected to Chain ID ${currentChainId}, but active trade requires Chain ID ${requiredChainId}. Please switch network in MetaMask.`);
    }

    // 3. Ensure ethers library is present
    if (typeof ethers === "undefined") {
        throw new Error("ethers.js library is not available in the browser window.");
    }

    // 4. Construct fresh BrowserProvider with 'any' network to handle dynamic network changes
    if (ethers.BrowserProvider) {
        metamaskProvider = new ethers.BrowserProvider(rawProvider, "any");
        metamaskSigner = await metamaskProvider.getSigner(metamaskAccount);
    } else if (ethers.providers && ethers.providers.Web3Provider) {
        metamaskProvider = new ethers.providers.Web3Provider(rawProvider, "any");
        metamaskSigner = metamaskProvider.getSigner(metamaskAccount);
    } else {
        throw new Error("Incompatible ethers.js version: BrowserProvider and Web3Provider missing.");
    }

    // 5. Strict Transaction Runner Capability Check
    if (!metamaskSigner) {
        throw new Error("Failed to obtain transaction signer from MetaMask provider.");
    }

    if (typeof metamaskSigner.sendTransaction !== "function") {
        throw new Error("contract runner does not support sending transactions: obtained runner is read-only. Please reconnect MetaMask.");
    }

    return metamaskSigner;
}

async function initEthersProviderAndSigner() {
    const provider = getMetaMaskProvider();
    if (!provider) return;

    try {
        if (typeof ethers !== "undefined") {
            if (ethers.BrowserProvider) {
                metamaskProvider = new ethers.BrowserProvider(provider, "any");
                if (metamaskAccount) {
                    metamaskSigner = await metamaskProvider.getSigner(metamaskAccount);
                } else {
                    const accounts = await provider.request({ method: "eth_accounts" });
                    if (accounts && accounts.length > 0) {
                        metamaskAccount = accounts[0];
                        metamaskSigner = await metamaskProvider.getSigner(metamaskAccount);
                    }
                }
            } else if (ethers.providers && ethers.providers.Web3Provider) {
                metamaskProvider = new ethers.providers.Web3Provider(provider, "any");
                metamaskSigner = metamaskProvider.getSigner();
            }
            await initContractInstance();
        }
    } catch (err) {
        console.warn("[Ethers Signer Initialization]:", err);
    }
}

let currentContractChainId = null;

async function initContractInstance(forceReload = false) {
    if (!metamaskProvider) return;
    try {
        if (forceReload || !dexContractABI || !dexContractAddress || currentContractChainId !== currentSelectedChainId) {
            const res = await fetch(`/api/contract?chain_id=${encodeURIComponent(currentSelectedChainId || 42161)}`);
            const data = await res.json();
            if (data.success) {
                dexContractAddress = data.contract_address;
                dexContractABI = data.abi;
                currentContractChainId = data.chain_id;
            }
        }
        if (dexContractAddress && dexContractABI && typeof ethers !== "undefined") {
            // Read-only contract via provider
            const readContract = new ethers.Contract(dexContractAddress, dexContractABI, metamaskProvider);
            try {
                const paused = await readContract.isPaused();
                console.log(`[Contract Read on Chain ${currentContractChainId}]: isPaused =`, paused);
            } catch (e) {}

            // Signer contract for on-chain execution ONLY if signer is transaction-capable
            if (metamaskSigner && typeof metamaskSigner.sendTransaction === "function") {
                dexArbitrageContract = new ethers.Contract(dexContractAddress, dexContractABI, metamaskSigner);
            } else {
                dexArbitrageContract = null;
            }
        }
    } catch (e) {
        console.warn("[Contract instance init]:", e);
    }
}

function updateWalletUIConnected(address, chainIdHex) {
    if (!address) return;
    const shortAddr = address.slice(0, 6) + "..." + address.slice(-4);
    const targetChainId = currentSelectedChainId;
    const currentChainId = chainIdHex ? parseInt(chainIdHex, 16) : targetChainId;
    const isSupported = Boolean(SUPPORTED_CHAINS[currentChainId]);
    const isCorrectChain = isSupported && (currentChainId === targetChainId);

    // Header buttons
    const btnConnect = document.getElementById("btnConnectWallet");
    const walletPill = document.getElementById("headerWalletPill");
    const addrText = document.getElementById("headerWalletAddress");
    const dot = document.getElementById("walletNetworkIndicator");

    if (btnConnect) btnConnect.style.display = "none";
    if (walletPill) walletPill.style.display = "inline-flex";
    if (addrText) addrText.innerText = shortAddr;
    setText("mobileWalletText", shortAddr);
    const mDot = document.getElementById("mobileWalletDot");
    if (mDot) mDot.className = "network-dot " + (isCorrectChain ? "dot-green" : "dot-red");

    // Network status styling
    const targetChainInfo = SUPPORTED_CHAINS[targetChainId] || { name: `Chain ${targetChainId}`, short: `Chain ${targetChainId}`, explorer: "https://etherscan.io" };
    const currentChainInfo = SUPPORTED_CHAINS[currentChainId] || { name: `Unsupported Chain (${currentChainId})`, short: `ID ${currentChainId}`, explorer: "https://etherscan.io" };

    if (dot) {
        dot.className = "network-dot " + (isCorrectChain ? "dot-green" : "dot-red");
        dot.title = isCorrectChain ? `Connected to ${targetChainInfo.name}` : (!isSupported ? `Unsupported Network (${currentChainId})` : `Wrong Network! Connected to ${currentChainInfo.name}. Click to switch to ${targetChainInfo.name}`);
    }

    // Dropdown details
    setText("menuFullAddress", address);
    const netBadge = document.getElementById("menuNetworkBadge");
    const netText = document.getElementById("menuNetworkText");
    const netDot = document.getElementById("menuNetworkDot");
    const btnSwitch = document.getElementById("btnSwitchNetwork");
    const btnExplorer = document.getElementById("btnViewExplorer");

    if (netText) netText.innerText = isCorrectChain ? targetChainInfo.name : (!isSupported ? `Unsupported Chain (${currentChainId})` : `Wrong Network (${currentChainInfo.short})`);
    if (netDot) netDot.className = "network-dot " + (isCorrectChain ? "dot-green" : "dot-red");
    if (netBadge) {
        netBadge.className = "network-name-badge " + (isCorrectChain ? "" : "wrong-network");
    }
    if (btnSwitch) {
        btnSwitch.style.display = isCorrectChain ? "none" : "flex";
        btnSwitch.onclick = (e) => requestSwitchNetwork(targetChainId, e);
        btnSwitch.innerHTML = `<span>🔄</span> <span>Switch to ${targetChainInfo.short}</span>`;
    }
    if (btnExplorer) {
        btnExplorer.href = `${currentChainInfo.explorer}/address/${address}`;
    }

    // Synchronize network cards visual state
    if (isSupported && typeof updateNetworkCardsVisual === "function") {
        updateNetworkCardsVisual(targetChainId);
    }

    // Portfolio panel badge & connect button
    const portBadge = document.getElementById("walletAddressBadge");
    if (portBadge) {
        if (isCorrectChain) {
            portBadge.innerText = `${shortAddr} (${targetChainInfo.short})`;
            portBadge.className = "badge badge-green";
        } else if (!isSupported) {
            portBadge.innerText = `${shortAddr} (Unsupported Chain: ${currentChainId})`;
            portBadge.className = "badge badge-red";
        } else {
            portBadge.innerText = `${shortAddr} (Wrong Network: ${currentChainInfo.short})`;
            portBadge.className = "badge badge-red";
        }
    }
    const portConnectBtn = document.getElementById("btnPortfolioConnect");
    if (portConnectBtn) {
        portConnectBtn.innerText = "Disconnect";
        portConnectBtn.className = "btn btn-secondary";
        portConnectBtn.onclick = disconnectMetaMask;
    }
}

function updateWalletUIDisconnected() {
    const btnConnect = document.getElementById("btnConnectWallet");
    const walletPill = document.getElementById("headerWalletPill");
    const menu = document.getElementById("walletDropdownMenu");

    if (btnConnect) btnConnect.style.display = "inline-flex";
    if (walletPill) walletPill.style.display = "none";
    if (menu) menu.style.display = "none";
    setText("mobileWalletText", "Connect");
    const mDot = document.getElementById("mobileWalletDot");
    if (mDot) mDot.className = "network-dot dot-yellow";

    const portBadge = document.getElementById("walletAddressBadge");
    if (portBadge) {
        portBadge.innerText = "Wallet Disconnected";
        portBadge.className = "badge badge-yellow";
    }
    const portConnectBtn = document.getElementById("btnPortfolioConnect");
    if (portConnectBtn) {
        portConnectBtn.innerText = "🦊 Connect";
        portConnectBtn.className = "btn btn-secondary";
        portConnectBtn.onclick = connectMetaMask;
    }

    setText("balETH", "0.0000 ETH");
    setText("balETHusd", "≈ $0.00 USD");
    setText("balWETH", "0.0000 WETH");
    setText("balWETHusd", "≈ $0.00 USD");
    setText("balUSDT", "$0.00 USDT");
    setText("balUSDC", "$0.00 USDC");
    setText("kpiBalance", "$0.00");
}

async function requestSwitchNetwork(targetChainOrEvent) {
    let targetChainId;
    if (typeof targetChainOrEvent === "number" || typeof targetChainOrEvent === "string") {
        targetChainId = Number(targetChainOrEvent);
    } else {
        if (targetChainOrEvent && typeof targetChainOrEvent.stopPropagation === "function") {
            targetChainOrEvent.stopPropagation();
        }
        targetChainId = Number(latestMarketData && latestMarketData.chain_id ? latestMarketData.chain_id : (latestMarketData && latestMarketData.settings && latestMarketData.settings.chain_id ? latestMarketData.settings.chain_id : 8453));
    }
    const provider = getMetaMaskProvider();
    if (!provider) return;

    const chainConfig = SUPPORTED_CHAINS[targetChainId] || { hex: "0x" + targetChainId.toString(16), name: `Chain ${targetChainId}` };
    const targetHex = chainConfig.hex || ("0x" + targetChainId.toString(16));

    try {
        await provider.request({
            method: "wallet_switchEthereumChain",
            params: [{ chainId: targetHex }]
        });
        showToast(`Switched network to ${chainConfig.short || chainConfig.name}!`, "success");
    } catch (switchError) {
        if (switchError.code === 4902 || switchError.data?.originalError?.code === 4902) {
            try {
                await provider.request({
                    method: "wallet_addEthereumChain",
                    params: [{
                        chainId: targetHex,
                        chainName: chainConfig.name,
                        nativeCurrency: chainConfig.nativeCurrency || { name: "Ether", symbol: "ETH", decimals: 18 },
                        rpcUrls: chainConfig.rpcUrls || [],
                        blockExplorerUrls: chainConfig.explorer ? [chainConfig.explorer] : []
                    }]
                });
                showToast(`Added and switched to ${chainConfig.short || chainConfig.name}!`, "success");
            } catch (addError) {
                showToast(`Failed to add network to MetaMask: ${addError.message}`, "error");
            }
        } else if (switchError.code === 4001) {
            showToast("Network switch cancelled by user.", "info");
        } else {
            showToast(`Failed to switch network: ${switchError.message}`, "error");
        }
    }
}

function toggleWalletDropdown(event) {
    if (event) event.stopPropagation();
    const menu = document.getElementById("walletDropdownMenu");
    if (!menu) return;
    const isShown = menu.style.display === "flex";
    menu.style.display = isShown ? "none" : "flex";
}

function closeWalletDropdown() {
    const menu = document.getElementById("walletDropdownMenu");
    if (menu) menu.style.display = "none";
}

async function copyWalletAddress(event) {
    if (event) event.stopPropagation();
    if (!metamaskAccount) return;

    try {
        await navigator.clipboard.writeText(metamaskAccount);
        showToast("Address copied to clipboard!", "success");
    } catch (e) {
        showToast("Copied address: " + metamaskAccount.slice(0, 10) + "...", "info");
    }
}

function showMetaMaskModal() {
    const el = document.getElementById("metamaskModalOverlay");
    if (el) el.style.display = "flex";
}

function closeMetaMaskModal() {
    const el = document.getElementById("metamaskModalOverlay");
    if (el) el.style.display = "none";
}



// ============================================================
// ADVANCED FEATURE 2: MULTI-PAIR OPPORTUNITY SCANNER
// ============================================================

let isFetchingMultiPair = false;
async function fetchMultiPairData(force = false) {
    if (isFetchingMultiPair && !force) return;
    const grid = document.getElementById("multiPairGrid");
    if (!grid) return;
    if (!force && currentTab !== "pools" && currentTab !== "dashboard") return;

    isFetchingMultiPair = true;
    const thisEpoch = currentChainEpoch;
    const thisPairEpoch = currentPairEpoch;
    const thisChainId = currentSelectedChainId;
    const controller = _newPollController("multiPair");

    try {
        const res = await fetch(`/api/market/all-pairs?chain_id=${thisChainId}&trade_amount=${encodeURIComponent(selectedTradeAmount || 5.0)}`, {
            credentials: "same-origin",
            cache: "no-store",
            signal: controller ? controller.signal : undefined,
        });
        const data = await res.json();

        // Strict Race Condition & Epoch Guard:
        if (
            thisEpoch !== currentChainEpoch ||
            thisChainId !== currentSelectedChainId ||
            thisPairEpoch !== currentPairEpoch
        ) {
            return;
        }
        if (!data.success || !data.pairs) return;

        // Verify response belongs to currentSelectedChainId
        const respChainId = Number(data.chain_id || thisChainId);
        if (respChainId !== currentSelectedChainId) {
            return;
        }

        const chainInfo = SUPPORTED_CHAINS[thisChainId] || { name: `Chain ${thisChainId}`, short: "DEX" };
        setText("heatmapChainLabel", `(${chainInfo.short})`);

        if (data.pairs.length === 0) {
            _setDomHtmlIfChanged(grid, `<div id="multiPairPlaceholder" style="color:var(--text-muted); font-size:12px; padding:15px;">No active pools found for ${chainInfo.name}.</div>`);
            return;
        }

        if (currentPairMode === "auto" && data.best_pair && data.best_pair.pair && data.best_pair.buy_dex && data.best_pair.sell_dex) {
            const liveWin = latestMarketData?.best_route;
            const winPair = (liveWin && liveWin.token_pair) ? liveWin.token_pair : data.best_pair.pair;
            const winBuy = (liveWin && liveWin.buy_dex) ? liveWin.buy_dex : data.best_pair.buy_dex;
            const winSell = (liveWin && liveWin.sell_dex) ? liveWin.sell_dex : data.best_pair.sell_dex;
            const multiRouteChanged = (currentSelectedSymbol !== winPair) ||
                !currentSelectedRoute ||
                currentSelectedRoute.buy_dex !== winBuy ||
                currentSelectedRoute.sell_dex !== winSell;
            currentSelectedSymbol = winPair;
            safeStorage.setItem("userSelectedSymbol", winPair);
            if (multiRouteChanged) {
                persistSelectedRouteToStorage({ token_pair: winPair, buy_dex: winBuy, sell_dex: winSell });
                populateDexSelectors(thisChainId, [], winBuy, winSell);
            }
        }

        const autoWinningPair = latestMarketData?.best_route?.token_pair || data.best_pair?.pair || data.active_symbol || "";
        const cardsHtml = data.pairs.map(p => {
            const cardId = "pair_card_" + p.pair.replace("/", "_");
            const isBest = currentPairMode === "auto"
                ? (autoWinningPair ? p.pair === autoWinningPair : Boolean(data.best_pair && data.best_pair.pair === p.pair))
                : Boolean(data.best_pair && data.best_pair.pair === p.pair);
            const spreadSign = p.spread_val >= 0 ? "+" : "";
            const pDec = (Number(p.buy_price || 0) < 10 && Number(p.sell_price || 0) < 10) || p.pair === "USDC/USDT" || p.pair === "USDC.e/USDT" ? 4 : 2;
            const isSelectedActive = currentPairMode === "manual"
                ? (currentSelectedSymbol === p.pair)
                : Boolean(isBest || (autoWinningPair ? p.pair === autoWinningPair : p.is_active));
            const borderColor = isSelectedActive ? "var(--action-color)" : (isBest ? "var(--profit-color)" : "var(--border)");
            const badgeHtml = isSelectedActive
                ? `<span class="badge badge-blue" style="position:absolute; top:8px; right:8px; font-size:10px;">${currentPairMode === "auto" ? "AUTO ACTIVE" : "ACTIVE PAIR"}</span>`
                : (isBest ? '<span class="badge badge-green" style="position:absolute; top:8px; right:8px; font-size:10px;">TOP NET</span>' : '');

            const hasNetP = p.net_profit_usdt !== undefined && p.net_profit_usdt !== null;
            const netPVal = Number(p.net_profit_usdt || 0);
            const netSign = netPVal >= 0 ? "+" : "";
            const feeTagStr = (p.buy_fee_pct !== undefined && p.sell_fee_pct !== undefined)
                ? `${Number(p.buy_fee_pct).toFixed(2)}%/${Number(p.sell_fee_pct).toFixed(2)}% fee`
                : "";
            const cardMinNet = computeRequiredNetProfitUsdt(p.trade_amount || selectedTradeAmount || 5);
            const netLineHtml = hasNetP
                ? `<div style="font-size:11px; color:${netPVal >= cardMinNet ? "var(--profit-color)" : "var(--text-secondary)"}; font-family:var(--font-mono); margin-bottom:4px;">Est. Net ($${Number(p.trade_amount || selectedTradeAmount || 5).toFixed(2)}): ${netSign}$${netPVal.toFixed(4)} ${feeTagStr ? `· ${feeTagStr}` : ""}</div>`
                : "";

            return `<div id="${cardId}" class="dex-wallet-item" onclick="quickSwitchPair('${p.pair}', '${p.buy_dex || ""}', '${p.sell_dex || ""}')" style="position:relative; cursor:pointer; min-height:146px; border-color:${borderColor};">
                ${badgeHtml}
                <div style="display:flex; align-items:center; gap:6px;">
                    <span class="token-name" style="font-size:14px; font-weight:700; color:var(--text-bright);">${p.pair}</span>
                    <span style="font-size:10px; color:var(--text-muted); background:rgba(255,255,255,0.06); padding:1px 5px; border-radius:4px;">${chainInfo.short}</span>
                </div>
                <div style="margin: 8px 0 4px 0;">
                    <div style="font-size:11px; color:var(--text-muted);">Buy: ${p.buy_dex.replace("_", " ")} ($${Number(p.buy_price || 0).toFixed(pDec)})</div>
                    <div style="font-size:11px; color:var(--text-muted);">Sell: ${p.sell_dex.replace("_", " ")} ($${Number(p.sell_price || 0).toFixed(pDec)})</div>
                </div>
                <h3 style="font-size:15px; color:${p.spread_val >= 0 ? "var(--profit-color)" : "var(--loss-color)"}; margin-bottom:2px; font-variant-numeric:tabular-nums;">
                    ${spreadSign}$${Number(p.spread_val || 0).toFixed(pDec)} (${spreadSign}${Number(p.spread_pct || 0).toFixed(2)}%)
                </h3>
                ${netLineHtml}
                <div style="display:flex; gap:6px; margin-top:6px;">
                    <button type="button" class="btn btn-secondary" style="flex:1; font-size:11px; padding:4px;">
                        ${isSelectedActive ? "Active (" + p.pair + ")" : "Switch to " + p.pair}
                    </button>
                    <button type="button" class="btn btn-primary" onclick="event.stopPropagation(); openPairInArbitrageTab('${p.pair}', '${p.buy_dex || ""}', '${p.sell_dex || ""}')" style="font-size:10px; padding:4px 8px;" title="Open ${p.pair} (${p.buy_dex} -> ${p.sell_dex}) in /arbitrage Execution Plan">
                        Plan ➔
                    </button>
                </div>
            </div>`;
        }).join("");
        _setDomHtmlIfChanged(grid, cardsHtml);
    } catch (err) {
        if (err && err.name === "AbortError") return;
        console.warn("[Multi-Pair Fetch Error]:", err);
    } finally {
        if (_pollAbortControllers.multiPair === controller) {
            _pollAbortControllers.multiPair = null;
            isFetchingMultiPair = false;
        }
    }
}

function renderTopOpportunitiesList(opps, pairMode, activeSym, bestRoute) {
    const listEl = document.getElementById("topOpportunitiesList");
    const badgeEl = document.getElementById("topOppModeBadge");
    if (badgeEl) {
        if (pairMode === "auto") {
            const activeBestLabel = (bestRoute && bestRoute.token_pair) || activeSym || "";
            badgeEl.innerText = activeBestLabel ? `AUTO BEST: ${activeBestLabel}` : "AUTO BEST";
            badgeEl.className = "badge badge-green";
        } else {
            badgeEl.innerText = `PINNED: ${activeSym}`;
            badgeEl.className = "badge badge-blue";
        }
    }
    if (!listEl) return;
    if (!Array.isArray(opps) || opps.length === 0) {
        _setDomHtmlIfChanged(listEl, `<div style="font-size:11px; color:var(--text-muted);">No ranked DEX routes available yet.</div>`);
        return;
    }
    const oppsHtml = opps.slice(0, 10).map((opp, idx) => {
        const isTri = Boolean(opp.is_triangular || opp.route_type === "TRIANGULAR");
        const pair = opp.token_pair || activeSym;
        const buyDex = opp.buy_dex || "";
        const midDex = opp.mid_dex || "";
        const sellDex = opp.sell_dex || "";
        const netP = Number(opp.net_profit_usdt || 0);
        const spreadPct = Number(opp.spread_pct || 0);
        const isCurrent = Boolean(
            !isTri &&
            bestRoute &&
            bestRoute.token_pair === pair &&
            bestRoute.buy_dex === buyDex &&
            bestRoute.sell_dex === sellDex
        );
        const isQuoteOnly = opp.execution_status === "QUOTE_ONLY";
        const profColor = (netP > 0 && !isQuoteOnly && !opp.is_illiquid && !opp.unrealistic_spread_guard) ? "var(--profit-color)" : "var(--text-muted)";
        const borderStyle = isCurrent ? "1px solid #38bdf8" : (isQuoteOnly ? "1px solid rgba(245,158,11,0.35)" : (isTri ? "1px solid rgba(192,132,252,0.35)" : "1px solid rgba(148,163,184,0.18)"));
        const bgStyle = isCurrent ? "rgba(56,189,248,0.12)" : (isTri ? "rgba(192,132,252,0.08)" : "rgba(30,41,59,0.5)");
        const targetPair = isTri ? (opp.underlying_pair || "WETH/USDT") : pair;
        const routeLabel = isTri
            ? `${opp.path || pair} (${buyDex.replace("_", " ")} → ${midDex.replace("_", " ")} → ${sellDex.replace("_", " ")})`
            : `${buyDex.replace("_", " ")} → ${sellDex.replace("_", " ")} (${formatTokenFlow(pair, false)})`;
        const typeTag = isTri
            ? `<span class="badge" style="background:rgba(192,132,252,0.2); color:#c084fc; font-size:9px; padding:1px 4px;">3-HOP</span>`
            : "";
        const qoTag = isQuoteOnly
            ? `<span class="badge badge-yellow" style="font-size:9px; padding:1px 4px;" title="Deploy V3 Adapter in Settings to execute V3 routes">QUOTE_ONLY</span>`
            : "";
        const recAmt = Number(opp.recommended_amount_usdt || opp.optimal_trade_amount || 0);
        const recChip = recAmt > 0
            ? `<span style="color:#38bdf8; font-size:10px; background:rgba(56,189,248,0.12); padding:1px 5px; border-radius:4px;">Rec $${recAmt.toFixed(2)}</span>`
            : "";
        const execBtnHtml = isQuoteOnly
            ? `<button type="button" disabled title="Deploy V3 Adapter in Settings to execute V3 routes" onclick="event.stopPropagation();" style="padding:2px 6px; font-size:10px; border-radius:4px; background:#334155; color:#94a3b8; border:1px solid #475569; opacity:0.55; cursor:not-allowed;">Execute</button>`
            : `<button type="button" onclick="event.stopPropagation(); executeOpportunityRow('${targetPair}', '${isTri ? '' : buyDex}', '${isTri ? '' : sellDex}')" style="padding:2px 6px; font-size:10px; border-radius:4px; background:rgba(34,197,94,0.2); color:#22c55e; border:1px solid rgba(34,197,94,0.45); cursor:pointer;">Execute</button>`;
        const rowTitleAttr = isQuoteOnly ? ` title="Deploy V3 Adapter in Settings to execute V3 routes"` : "";
        return `
            <div onclick="selectOpportunity('${targetPair}', '${isTri ? '' : buyDex}', '${isTri ? '' : sellDex}')"${rowTitleAttr}
                 style="display:flex; justify-content:space-between; align-items:center; gap:8px; padding:6px 8px; border-radius:5px; border:${borderStyle}; background:${bgStyle}; cursor:pointer; font-size:11px; ${isQuoteOnly ? 'opacity:0.72;' : ''}">
                <div style="display:flex; align-items:center; gap:6px; min-width:0;">
                    <span style="color:var(--text-muted); font-weight:700;">#${idx + 1}</span>
                    ${typeTag}
                    ${qoTag}
                    <strong style="color:var(--text-bright); flex-shrink:0;">${pair}</strong>
                    <span style="color:var(--accent-cyan); white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${routeLabel}</span>
                </div>
                <div style="display:flex; align-items:center; gap:6px; flex-shrink:0; font-family:var(--font-mono);">
                    ${recChip}
                    <span style="color:${profColor}; font-weight:700;">${formatSignedNetWithToken(netP, pair, 4)}</span>
                    <span style="color:var(--text-muted); font-size:10px;">(${spreadPct >= 0 ? "+" : ""}${spreadPct.toFixed(2)}%)</span>
                    ${execBtnHtml}
                </div>
            </div>
        `;
    }).join("");
    _setDomHtmlIfChanged(listEl, oppsHtml);
}

async function selectOpportunity(pair, buyDex, sellDex) {
    return quickSwitchPair(pair, buyDex, sellDex);
}

async function executeOpportunityRow(pair, buyDex, sellDex) {
    await selectOpportunity(pair, buyDex, sellDex);
    await executeCurrentTrade();
}

async function openPairInArbitrageTab(pair, buyDex = "", sellDex = "") {
    await quickSwitchPair(pair, buyDex, sellDex);
    switchTab(null, "arbitrage");
}

async function quickSwitchPair(pair, buyDex = "", sellDex = "") {
    const rawPair = String(pair || "").trim();
    if (!rawPair) return;
    currentPairEpoch++;
    bumpSettingsVersion("pair_switch");
    const thisPairEpoch = currentPairEpoch;
    const isAuto = rawPair.toUpperCase() === "AUTO";

    if (isAuto) {
        currentPairMode = "auto";
        _liveSpreadChartMode = "AUTO";
        _selectedLiveSpreadChartPair = _latestLiveSpreadBestPair || currentSelectedSymbol || "ARB/USDC";
        persistSelectedRouteToStorage(null);
        safeStorage.setItem("userPairMode", "auto");
        populatePairSelectors(currentSelectedChainId, currentSelectedSymbol, "auto");
        syncActivePairIndicators();
        renderLiveSpreadsTable();
        renderLiveSpreadChart();
        syncUrlWithActiveRoute(false);
        showToast("Switching to AUTO best-spread multi-pair scanner...", "info");
    } else {
        currentPairMode = "manual";
        currentSelectedSymbol = rawPair;
        _liveSpreadChartMode = rawPair;
        _selectedLiveSpreadChartPair = rawPair;
        persistSelectedRouteToStorage((buyDex && sellDex) ? { token_pair: rawPair, buy_dex: buyDex, sell_dex: sellDex } : null);
        safeStorage.setItem("userPairMode", "manual");
        safeStorage.setItem("userSelectedSymbol", rawPair);
        populatePairSelectors(currentSelectedChainId, rawPair, "manual");
        populateDexSelectors(currentSelectedChainId, [], buyDex || "", sellDex || "");
        syncActivePairIndicators();
        renderLiveSpreadsTable();
        renderLiveSpreadChart();
        const curChartPts = _liveSpreadHistoryByPair[_selectedLiveSpreadChartPair] || [];
        if ((!curChartPts.length || !(_liveSpreadThresholdByPair[_selectedLiveSpreadChartPair] > 0)) && typeof fetchLiveSpreads === "function") {
            fetchLiveSpreads(true);
        }
        syncUrlWithActiveRoute(false);
        showToast(`Switching trading pair to ${rawPair}${buyDex && sellDex ? ` (${buyDex.replace("_", " ")} → ${sellDex.replace("_", " ")})` : ""}...`, "info");
    }

    if (!currentAuthUser) {
        fetchUnifiedArbitrageQuote(true);
        if (typeof fetchLiveSpreads === "function") fetchLiveSpreads(true);
        return;
    }

    try {
        const res = await fetch("/api/pair/switch", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                symbol: isAuto ? "AUTO" : rawPair,
                pair_mode: isAuto ? "auto" : "manual",
                chain_id: currentSelectedChainId,
                buy_dex: isAuto ? "" : (buyDex || ""),
                sell_dex: isAuto ? "" : (sellDex || ""),
            })
        });
        const data = await res.json();
        if (thisPairEpoch !== currentPairEpoch) return;
        if (data.success) {
            if (!isAuto && data.symbol) {
                currentSelectedSymbol = data.symbol;
                safeStorage.setItem("userSelectedSymbol", data.symbol);
                if (data.preferred_buy_dex && data.preferred_sell_dex) {
                    persistSelectedRouteToStorage({
                        token_pair: data.symbol,
                        buy_dex: data.preferred_buy_dex,
                        sell_dex: data.preferred_sell_dex,
                    });
                }
            }
            syncUrlWithActiveRoute(true);
            showToast(data.message || `Trading pair updated`, "success");
            fetchUnifiedArbitrageQuote(true);
            fetchMarketData(true);
            fetchMultiPairData(true);
        } else {
            showToast(data.message || "Failed to switch pair", "error");
        }
    } catch (e) {
        showToast("Error switching pair: " + e, "error");
    }
}

// ============================================================
// ADVANCED FEATURE 3: 1-CLICK DIRECT METAMASK ON-CHAIN SWAP
// ============================================================

function selectSlippagePreset(val, event) {
    if (event) event.stopPropagation();
    document.querySelectorAll(".slippage-btn").forEach(b => b.classList.remove("active"));
    if (event && event.currentTarget) event.currentTarget.classList.add("active");
    const cfgSlippage = document.getElementById("cfgSlippage");
    if (cfgSlippage) cfgSlippage.value = val;
    const label = document.getElementById("dashSlippageLabel");
    if (label) label.innerText = `${val}% ${val <= 0.5 ? '(Safe)' : '(Aggressive)'}`;
    safeStorage.setItem("userSlippagePct", String(val));
    persistUserSettingsPatch({ slippage_pct: Number(val) }, 100);
    if (_latestExecutionPlanState && _latestExecutionPlanState.best_route) {
        _latestExecutionPlanState.best_route.slippage_pct = Number(val);
        renderExecutionPlanFromRoute(_latestExecutionPlanState.best_route, _latestExecutionPlanState.amount_usdt, { is_unified_quote: true });
    }
    showToast(`Slippage tolerance set to ${val}%`, "info");
}

async function executeMockPipelineTrade(route, targetChainInfo) {
    const tradeAmt = selectedTradeAmount || 5.0;
    const chainName = targetChainInfo?.name || "Base L2";
    showExecModal("Simulation Pipeline: 1/5", `Verifying simulated wallet balance on ${chainName}...`, 1);
    await new Promise(r => setTimeout(r, 450));

    showExecModal("Simulation Pipeline: 2/5", `Approving DEX Router allowance for ${route.buy_dex || "Uniswap_V2"}...`, 2);
    await new Promise(r => setTimeout(r, 500));

    showExecModal("Simulation Pipeline: 3/5", `Executing DEX Swap: ${route.buy_dex || "Uniswap_V2"} ➔ ${route.sell_dex || "SushiSwap_V2"}...`, 3);
    await new Promise(r => setTimeout(r, 550));

    showExecModal("Simulation Pipeline: 4/5", `Mining transaction receipt on ${chainName}...`, 4);
    await new Promise(r => setTimeout(r, 450));

    try {
        const res = await fetch("/api/trade", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                trade_amount: tradeAmt,
                wallet_address: metamaskAccount || "0x9cB6b2C1205A16Ba947b783Ed99569234DeCfCc0",
                chain_id: currentSelectedChainId,
                symbol: route?.token_pair || (currentPairMode === "auto" ? "AUTO" : currentSelectedSymbol),
                buy_dex: route?.buy_dex || currentSelectedRoute?.buy_dex || "",
                sell_dex: route?.sell_dex || currentSelectedRoute?.sell_dex || "",
            })
        });
        const json = await res.json();
        renderExecutionResult(json);
        fetchMarketData();
        loadTrades();
        loadExecutionLogs();
    } catch (err) {
        showToast("Execution error: " + err, "error");
    }
}

function toChecksumAddress(addr) {
    const raw = String(addr || "").trim();
    if (!raw || !/^0x[a-fA-F0-9]{40}$/.test(raw)) return raw;
    if (typeof ethers !== "undefined" && typeof ethers.getAddress === "function") {
        try {
            return ethers.getAddress(raw.toLowerCase());
        } catch (_e) {}
    }
    return raw;
}

async function executeMetaMaskOnChainTrade(options = {}) {
    // Guard 1: Emergency Stop Check
    if (latestMarketData && latestMarketData.summary && latestMarketData.summary.emergency_stop) {
        showToast("Emergency Stop is ACTIVE! All trading and blockchain transactions are blocked.", "error");
        renderExecutionResult({
            success: false,
            status: "BLOCKED_EMERGENCY_STOP",
            message: "Emergency Stop is active; execution blocked."
        });
        return;
    }

    // Guard 2: Wallet Connection Check
    if (!metamaskAccount) {
        showToast("Please connect your MetaMask wallet first.", "warning");
        showMetaMaskModal();
        return;
    }

    // Guard 3: Network Synchronization & Unsupported Chain Check
    const targetChainId = currentSelectedChainId;
    const currentChainId = metamaskChainId ? parseInt(metamaskChainId, 16) : null;

    if (currentChainId && !SUPPORTED_CHAINS[currentChainId]) {
        renderExecutionResult({
            success: false,
            status: "UNSUPPORTED_CHAIN",
            message: `Unsupported blockchain network (Chain ID: ${currentChainId}). Please switch MetaMask to a supported network (Base L2, Base Sepolia, Sepolia, Arbitrum, Polygon, Ethereum) before trading.`
        });
        showToast(`Unsupported network (Chain ID: ${currentChainId}). Trade execution blocked.`, "error");
        return;
    }

    const targetChainInfo = SUPPORTED_CHAINS[targetChainId];
    if (!targetChainInfo) {
        renderExecutionResult({
            success: false,
            status: "UNSUPPORTED_CHAIN",
            message: `Selected chain ID ${targetChainId} is not supported.`
        });
        return;
    }

    if (currentChainId !== targetChainId) {
        const currentChainInfo = SUPPORTED_CHAINS[currentChainId] || { short: `Chain ${currentChainId}` };
        showToast(`MetaMask is on ${currentChainInfo.short}. Please switch to ${targetChainInfo.short} before executing trade.`, "error");
        await requestSwitchNetwork(targetChainId);
        return;
    }

    let bestRoute = options?.freshRoute || latestMarketData?.best_route || latestMarketData?.data?.best_route;
    if (!latestMarketData || !bestRoute) {
        showToast("Fetching live DEX liquidity quote...", "info");
        const customInp = document.getElementById("customTradeInput");
        const amt = (customInp && parseFloat(customInp.value) > 0) ? parseFloat(customInp.value) : (selectedTradeAmount || 10.0);
        try {
            const res = await fetch(`/api/market?amount=${amt}&chain_id=${targetChainId}${metamaskAccount ? `&address=${metamaskAccount}` : ''}`);
            const json = await res.json();
            if (json.success && json.data) {
                latestMarketData = {
                    ...json.data,
                    data: json.data,
                    market: json.data,
                    wallet: json.wallet || {},
                    summary: json.summary || {},
                    settings: json.settings || {},
                    trading_mode: json.summary?.trading_mode || json.settings?.trading_mode || "LIVE",
                    has_private_key: Boolean(json.settings?.has_private_key),
                    chain_id: targetChainId,
                    best_route: json.data?.best_route || null
                };
                updateDashboardUI(json);
                bestRoute = json.data?.best_route;
            }
        } catch (e) {
            console.warn("[MetaMask Trade] Quote fetch error:", e);
        }
    }

    if (!bestRoute) {
        showToast("No active DEX liquidity route found. Please check RPC node or try another pair.", "warning");
        return;
    }

    const route = bestRoute;

    const isMock = latestMarketData && (latestMarketData.trading_mode === "MOCK" || (latestMarketData.settings && latestMarketData.settings.trading_mode === "MOCK"));
    if (isMock && targetChainId !== 11155111) {
        await executeMockPipelineTrade(route, targetChainInfo);
        return;
    }

    // Step 1: Wallet & Gas Check
    showExecModal("MetaMask Direct On-Chain Execution", `Checking wallet balances on ${targetChainInfo.name}...`, 1);

    try {
        // Obtain and verify fresh, transaction-capable wallet signer for target chain
        const activeSigner = await getOrRefreshSigner(targetChainId);
        if (!activeSigner || typeof activeSigner.sendTransaction !== "function") {
            throw new Error("contract runner does not support sending transactions: active signer lacks sendTransaction.");
        }

        // Native gas coin balance check (ETH / SepoliaETH / POL >= 0.0001)
        const nativeSym = targetChainInfo.short || "ETH";
        let nativeBal = Number(clientWalletBalances.eth || 0);
        if (nativeBal < 0.0001 && metamaskAccount) {
            await fetchClientWalletBalances(metamaskAccount, targetChainId);
            nativeBal = Number(clientWalletBalances.eth || 0);
        }
        if (nativeBal < 0.0001) {
            renderExecutionResult({
                success: false,
                status: "INSUFFICIENT_GAS",
                message: `Your connected wallet has ${nativeBal.toFixed(6)} ${nativeSym}. You need at least 0.0001 ${nativeSym} for network gas fees.`
            });
            return;
        }

        const tokens = CLIENT_TOKEN_ADDRESSES[targetChainId];
        const routers = CLIENT_ROUTER_ADDRESSES[targetChainId];

        if (!tokens || !routers) {
            renderExecutionResult({
                success: false,
                status: "CONFIGURATION_ERROR",
                message: `No token or router contracts registered for ${targetChainInfo.name}.`
            });
            return;
        }

        const routerAddresses = Object.values(routers).filter(a => typeof a === 'string' && a.length === 42);
        const uniqueRouters = new Set(routerAddresses.map(a => a.toLowerCase()));
        if (uniqueRouters.size < 2) {
            renderExecutionResult({
                success: false,
                status: "ARBITRAGE_UNAVAILABLE",
                message: "Arbitrage unavailable: fewer than two valid DEX routers configured."
            });
            showToast("Arbitrage unavailable: fewer than two valid DEX routers configured.", "warning");
            return;
        }

        // Select quote & base tokens from active route pair (supports WETH/USDC, WETH/USDT, USDC/USDT)
        const activeRoutePair = route.token_pair || (currentPairMode === "manual" ? currentSelectedSymbol : "") || latestMarketData?.symbol || "";
        const [routeBaseSym, routeQuoteSym] = (activeRoutePair && activeRoutePair.includes("/"))
            ? activeRoutePair.split("/")
            : ["WETH", ""];
        let tokenInMeta = null;
        let availStable = 0;
        let tokenSymbol = getPreferredWalletQuoteSymbol();

        const usdcBalMm = Number(clientWalletBalances.usdc || 0);
        const usdtBalMm = Number(clientWalletBalances.usdt || 0);
        if (routeQuoteSym && tokens[routeQuoteSym]) {
            tokenInMeta = tokens[routeQuoteSym];
            tokenSymbol = routeQuoteSym;
            if (routeQuoteSym === "USDC") {
                if (usdcBalMm <= 0 && usdtBalMm > 0 && tokens.USDT) {
                    tokenInMeta = tokens.USDT;
                    tokenSymbol = "USDT";
                    availStable = usdtBalMm;
                } else {
                    availStable = usdcBalMm;
                }
            } else if (routeQuoteSym === "USDbC") {
                availStable = Number(clientWalletBalances.usdbc || 0);
            } else if (routeQuoteSym === "USDC.e") {
                availStable = Number(clientWalletBalances.usdc_e || 0);
            } else if (routeQuoteSym === "USDT") {
                if (usdtBalMm <= 0 && usdcBalMm > 0 && tokens.USDC) {
                    tokenInMeta = tokens.USDC;
                    tokenSymbol = "USDC";
                    availStable = usdcBalMm;
                } else {
                    availStable = usdtBalMm;
                }
            } else if (routeQuoteSym === "WETH" && (tokens.USDC || tokens.USDT)) {
                if (usdcBalMm >= usdtBalMm && usdcBalMm > 0 && tokens.USDC) {
                    tokenInMeta = tokens.USDC;
                    tokenSymbol = "USDC";
                    availStable = usdcBalMm;
                } else if (usdtBalMm > 0 && tokens.USDT) {
                    tokenInMeta = tokens.USDT;
                    tokenSymbol = "USDT";
                    availStable = usdtBalMm;
                } else {
                    availStable = usdcBalMm + usdtBalMm;
                }
            } else {
                availStable = Number(clientWalletBalances[routeQuoteSym.toLowerCase()] || 0);
            }
        } else if (targetChainId === 8453 || targetChainId === 84532) {
            if ((clientWalletBalances.usdc || 0) > 0 && tokens.USDC) {
                tokenInMeta = tokens.USDC;
                availStable = clientWalletBalances.usdc;
                tokenSymbol = "USDC";
            } else if ((clientWalletBalances.usdbc || 0) > 0 && tokens.USDbC) {
                tokenInMeta = tokens.USDbC;
                availStable = clientWalletBalances.usdbc;
                tokenSymbol = "USDbC";
            } else if ((clientWalletBalances.usdt || 0) > 0 && tokens.USDT) {
                tokenInMeta = tokens.USDT;
                availStable = clientWalletBalances.usdt;
                tokenSymbol = "USDT";
            } else {
                tokenInMeta = tokens.USDC || tokens.USDbC || tokens.USDT;
                availStable = 0;
                tokenSymbol = "USDC";
            }
        } else if (targetChainId === 11155111) {
            const activePair = latestMarketData?.symbol || "WETH/USDC";
            const quoteSymbol = activePair.split("/")[1] || "USDC";
            if (quoteSymbol === "USDC" && tokens.USDC) {
                tokenInMeta = tokens.USDC;
                availStable = Number(clientWalletBalances.usdc || 0);
                tokenSymbol = "USDC";
            } else if (quoteSymbol === "USDT" && tokens.USDT) {
                tokenInMeta = tokens.USDT;
                availStable = Number(clientWalletBalances.usdt || 0);
                tokenSymbol = "USDT";
            } else if ((clientWalletBalances.usdc || 0) > 0 && tokens.USDC) {
                tokenInMeta = tokens.USDC;
                availStable = Number(clientWalletBalances.usdc || 0);
                tokenSymbol = "USDC";
            } else if ((clientWalletBalances.usdt || 0) > 0 && tokens.USDT) {
                tokenInMeta = tokens.USDT;
                availStable = Number(clientWalletBalances.usdt || 0);
                tokenSymbol = "USDT";
            } else {
                tokenInMeta = tokens.USDC || tokens.USDT;
                availStable = Number(clientWalletBalances.usdc || 0) + Number(clientWalletBalances.usdt || 0);
                tokenSymbol = tokenInMeta === tokens.USDC ? "USDC" : "USDT";
            }
        } else {
            if ((clientWalletBalances.usdt || 0) > 0 && tokens.USDT) {
                tokenInMeta = tokens.USDT;
                availStable = clientWalletBalances.usdt;
                tokenSymbol = "USDT";
            } else if ((clientWalletBalances.usdc || 0) > 0 && tokens.USDC) {
                tokenInMeta = tokens.USDC;
                availStable = clientWalletBalances.usdc;
                tokenSymbol = "USDC";
            } else {
                tokenInMeta = tokens.USDT || tokens.USDC;
                availStable = (clientWalletBalances.usdt || 0) + (clientWalletBalances.usdc || 0);
                tokenSymbol = tokens.USDT ? "USDT" : "USDC";
            }
        }

        const tokenOutMeta = (routeBaseSym && tokens[routeBaseSym]) ? tokens[routeBaseSym] : tokens.WETH;
        if (!tokenInMeta || !tokenOutMeta) {
            renderExecutionResult({
                success: false,
                status: "CONFIGURATION_ERROR",
                message: `Target trading pair tokens are not defined for ${targetChainInfo.name}.`
            });
            return;
        }

        // Dynamic trade amount calculation based on safe balance
        const customInp = document.getElementById("customTradeInput");
        if (customInp && parseFloat(customInp.value) > 0) {
            selectedTradeAmount = parseFloat(customInp.value);
        }
        let tradeAmt = options?.tradeAmount || selectedTradeAmount || 10.0;
        if (availStable > 0 && tradeAmt > availStable) {
            tradeAmt = Math.max(0.0001, Math.floor(availStable * 0.95 * 10000) / 10000);
        }

        if ((usdcBalMm <= 0 && usdtBalMm <= 0) || availStable <= 0 || tradeAmt <= 0) {
            renderExecutionResult({
                success: false,
                status: "INSUFFICIENT_BALANCE",
                message: `Connected wallet ${metamaskAccount.slice(0, 6)}...${metamaskAccount.slice(-4)} has $${usdcBalMm.toFixed(4)} USDC and $${usdtBalMm.toFixed(4)} USDT on ${targetChainInfo.name}. Fund your wallet with USDC or USDT to execute on-chain swaps (0 WETH required).`
            });
            return;
        }
        const ethGasBal = Number(clientWalletBalances.eth || 0);
        if (ethGasBal < MIN_ETH_GAS_RESERVE) {
            renderExecutionResult({
                success: false,
                status: "INSUFFICIENT_GAS_BALANCE",
                message: `Connected wallet has ${ethGasBal.toFixed(6)} native ETH; at least ${MIN_ETH_GAS_RESERVE} ETH is required for Arbitrum gas.`
            });
            return;
        }

        // ============================================================
        // MANDATORY PRE-SIGNING RECALCULATION & NET PROFIT GATE
        // NEVER submit or sign a trade unless recalculated netProfit > 0 AFTER gas, DEX fees and slippage!
        // ============================================================
        const forceExecMm = Boolean(options?.forceExecute || document.getElementById("chkBypassProfitGuard")?.checked);
        const activeSlipMm = Number(route.slippage_pct ?? getActiveSlippagePct() ?? 0.5);
        showExecModal("Verifying Net Profitability", `Recalculating fresh quote, gas, fees and slippage on ${targetChainInfo.name}...`, 1);
        let verifyProfitData;
        try {
            const verifyProfitRes = await fetch("/api/trade/verify-profit", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    trade_amount: tradeAmt,
                    amount_usdt: tradeAmt,
                    chain_id: targetChainId,
                    wallet_address: metamaskAccount,
                    pair: activeRoutePair || (currentPairMode === "manual" ? currentSelectedSymbol : ""),
                    symbol: activeRoutePair || (currentPairMode === "manual" ? currentSelectedSymbol : ""),
                    buy_dex: route.buy_dex || currentSelectedRoute?.buy_dex || "",
                    sell_dex: route.sell_dex || currentSelectedRoute?.sell_dex || "",
                    slippage_pct: activeSlipMm,
                    force_execute: forceExecMm,
                })
            });
            verifyProfitData = await verifyProfitRes.json();
        } catch (vpErr) {
            renderExecutionResult({
                success: false,
                status: "VERIFICATION_FAILED",
                message: `Pre-flight profitability check failed: ${vpErr.message || vpErr}. Aborted before transaction submission.`
            });
            return;
        }

        if (!forceExecMm && (!verifyProfitData || !verifyProfitData.is_profitable || Number(verifyProfitData.net_profit_usdt || 0) <= 0)) {
            const netVal = Number(verifyProfitData?.net_profit_usdt || 0);
            const vpQuote = String(verifyProfitData?.funding_token || verifyProfitData?.quote_symbol || tokenSymbol || "USD").trim();
            const lossStr = netVal <= 0 ? `-$${Math.abs(netVal).toFixed(4)} ${vpQuote}` : `$${netVal.toFixed(4)} ${vpQuote}`;
            const reason = verifyProfitData?.skip_reason || `Expected net profit is negative (${lossStr}) after ${Number(verifyProfitData?.gas_cost_usdt || 0).toFixed(4)} ${vpQuote} gas and fees.`;
            renderExecutionResult({
                success: false,
                status: "INSUFFICIENT_PROFIT",
                quote_symbol: vpQuote,
                route: verifyProfitData?.route || `${activeRoutePair || ""} • ${route.buy_dex || ""} ➔ ${route.sell_dex || ""}`,
                amount_in: tradeAmt,
                gross_return_usdt: Number(verifyProfitData?.gross_return_usdt ?? (tradeAmt + Number(verifyProfitData?.gross_profit_usdt || 0))),
                gas_cost_usdt: Number(verifyProfitData?.gas_cost_usdt || 0),
                slippage_buffer_usdt: Number(verifyProfitData?.slippage_buffer_usdt || 0),
                slippage_pct: Number(verifyProfitData?.slippage_pct ?? activeSlipMm),
                net_profit_usdt: netVal,
                message: `Trade aborted: ${reason}`
            });
            showToast(`Trade aborted: Net profit <= 0 (${reason})`, "warning");
            return;
        }

        // Update route with freshly recalculated verified values
        route.gross_profit_usdt = verifyProfitData.gross_profit_usdt;
        route.net_profit_usdt = verifyProfitData.net_profit_usdt;
        route.gas_cost_usdt = verifyProfitData.gas_cost_usdt;
        route.slippage_cost_usdt = verifyProfitData.slippage_cost_usdt;
        route.buy_dex = verifyProfitData.buy_dex || route.buy_dex;
        route.sell_dex = verifyProfitData.sell_dex || route.sell_dex;
        route.buy_price = verifyProfitData.buy_price || route.buy_price;
        route.sell_price = verifyProfitData.sell_price || route.sell_price;

        const parsedAmountIn = ethers.parseUnits(tradeAmt.toFixed(tokenInMeta.decimals), tokenInMeta.decimals);
        const routerName = route.buy_dex || "Uniswap_V2";
        const routerAddress = routers[routerName] || Object.values(routers)[0];

        // Close initial check modal before presenting explicit review if manual
        if (!options?.autoExec) {
            closeExecModal();

            // Calculate trade preview metrics for live confirmation review
            const ethPrice = Number(latestMarketData?.summary?.eth_price_usdt || 3000);
            const gasPriceGwei = Number(latestMarketData?.gas_price_gwei || 0.01);
            const estGasUnits = 250000;
            const estGasNative = (estGasUnits * gasPriceGwei * 1e-9);
            const estGasUsd = estGasNative * ethPrice;
            const gasStr = `~${estGasNative.toFixed(6)} ${nativeSym} (~$${estGasUsd < 0.01 ? '<0.01' : estGasUsd.toFixed(3)} ${tokenSymbol || "USD"})`;

            let estOutStr = "--";
            const buyPrice = Number(route.buy_price || 0);
            if (buyPrice > 0) {
                const estUnits = tradeAmt / buyPrice;
                estOutStr = `~${estUnits.toFixed(6)} WETH`;
            } else {
                const estUnits = tradeAmt / (ethPrice || 3000);
                estOutStr = `~${estUnits.toFixed(6)} WETH`;
            }

            const slippageVal = parseFloat(document.getElementById("cfgSlippage")?.value || "0.5");
            const priceImpactVal = parseFloat(route.price_impact_pct || 0.05);

            // Explicit Live-Mode Warning: Require explicit user confirmation before initiating manual wallet transaction
            try {
                await new Promise((resolve, reject) => {
                    showLiveTradeConfirmModal({
                        networkName: `${targetChainInfo.name} (Chain ID ${targetChainId})`,
                        inputStr: `${tradeAmt.toFixed(4)} ${tokenSymbol}`,
                        outputStr: estOutStr,
                        gasStr: gasStr,
                        slippageStr: `${slippageVal.toFixed(1)}%`,
                        priceImpactStr: `${priceImpactVal < 0.01 ? '< 0.01' : priceImpactVal.toFixed(2)}%`,
                        recipientStr: `${metamaskAccount} (Your Connected Wallet)`
                    }, () => resolve(), () => reject(new Error("LIVE_CONFIRMATION_CANCELLED")));
                });
            } catch (confirmErr) {
                showToast("Live trade review cancelled by user.", "info");
                return;
            }
        }

        // Step 2: Atomic DexArbitrage contract validation
        if (!dexContractAddress || currentContractChainId !== targetChainId) {
            try {
                const cRes = await fetch(`/api/contract?chain_id=${encodeURIComponent(targetChainId)}`);
                const cData = await cRes.json();
                if (cData && cData.contract_address) {
                    dexContractAddress = cData.contract_address;
                    dexContractABI = cData.abi;
                    currentContractChainId = cData.chain_id;
                }
            } catch (cErr) {
                console.warn("[MetaMask Trade] Contract query warning:", cErr);
            }
        }

        const arbContractAddr = toChecksumAddress(dexContractAddress || "");
        const isArbContractConfigured = Boolean(
            arbContractAddr &&
            arbContractAddr.startsWith("0x") &&
            arbContractAddr.length === 42 &&
            !arbContractAddr.includes("...") &&
            arbContractAddr.toLowerCase() !== "0x0000000000000000000000000000000000000000"
        );

        if (!isArbContractConfigured) {
            renderExecutionResult({
                success: false,
                status: "REQUIRES_DEPLOYED_CONTRACT",
                message: `Atomic DEX arbitrage requires a verified DexArbitrage smart contract deployed on ${targetChainInfo.name}. Direct single-leg router swaps are blocked to protect your capital and prevent unhedged exposure.`
            });
            showToast(`DexArbitrage contract not configured on ${targetChainInfo.name}.`, "warning");
            return;
        }

        const buyDexName = route.buy_dex || "Uniswap_V2";
        const sellDexName = route.sell_dex || "SushiSwap_V2";
        if (route.execution_status === "QUOTE_ONLY") {
            renderExecutionResult({
                success: false,
                status: "V3_ADAPTER_REQUIRED",
                message: `Selected route (${buyDexName} -> ${sellDexName}) is QUOTE_ONLY until a V3ToV2RouterAdapter address is configured for ${targetChainInfo.name}.`
            });
            showToast("V3 route is QUOTE_ONLY until V3ToV2RouterAdapter is configured.", "warning");
            return;
        }
        const routerBuyAddress = toChecksumAddress(routers[buyDexName] || routerAddress);
        const routerSellAddress = toChecksumAddress(routers[sellDexName]);

        const buyRouterType = resolveClientRouterType(buyDexName, route);
        const sellRouterType = resolveClientRouterType(sellDexName, route);
        const isV3Exec = buyRouterType !== 0 || sellRouterType !== 0;
        const zeroAddr = "0x0000000000000000000000000000000000000000";
        const quoterMap = CLIENT_V3_QUOTERS[targetChainId] || {};
        const quoterBuyAddress = toChecksumAddress(buyRouterType !== 0 ? (quoterMap[buyDexName] || zeroAddr) : zeroAddr);
        const quoterSellAddress = toChecksumAddress(sellRouterType !== 0 ? (quoterMap[sellDexName] || zeroAddr) : zeroAddr);
        const tokenInAddr = toChecksumAddress(tokenInMeta.address);
        const tokenOutAddr = toChecksumAddress(tokenOutMeta.address);
        const ownerAddr = toChecksumAddress(metamaskAccount);
        const buyFeeTier = Number(route.buy_fee_tier_bps || (buyRouterType === 1 || buyRouterType === 2 ? 500 : 0));
        const sellFeeTier = Number(route.sell_fee_tier_bps || (sellRouterType === 1 || sellRouterType === 2 ? 500 : 0));

        if (!routerBuyAddress || !routerSellAddress || (routerBuyAddress.toLowerCase() === routerSellAddress.toLowerCase() && buyRouterType === sellRouterType && buyFeeTier === sellFeeTier)) {
            renderExecutionResult({
                success: false,
                status: "ARBITRAGE_UNAVAILABLE",
                message: "Arbitrage unavailable: fewer than two distinct valid DEX routers configured."
            });
            showToast("Arbitrage unavailable: invalid router configuration.", "warning");
            return;
        }

        const contractAbi = (dexContractABI && Array.isArray(dexContractABI) && dexContractABI.length > 0) ? dexContractABI : CLIENT_DEX_ARBITRAGE_ABI;
        const arbContract = new ethers.Contract(arbContractAddr, contractAbi, activeSigner);
        if (!arbContract.runner || typeof arbContract.runner.sendTransaction !== "function") {
            throw new Error("Contract runner does not support sending transactions. Wallet transaction aborted.");
        }

        const deadline = Math.floor(Date.now() / 1000) + 1200; // 20 min
        const minProfitMargin = Number(verifyProfitData?.net_profit_usdt || 0.01);
        const minProfitRaw = ethers.parseUnits(Math.max(0.0001, minProfitMargin).toFixed(tokenInMeta.decimals), tokenInMeta.decimals);

        // Fetch fresh Leg 1 quote from V2 router or compute from live V3 Quoter estimate
        const slippageVal = parseFloat(document.getElementById("cfgSlippage")?.value || "0.5");
        const slippageBps = BigInt(Math.max(1, Math.min(5000, Math.round(slippageVal * 100)))); // default 50 bps (0.5%)

        let expectedLeg1Out = 0n;
        if (buyRouterType === 0) {
            try {
                const routerBuyContract = new ethers.Contract(routerBuyAddress, CLIENT_ROUTER_V2_ABI, activeSigner);
                const amountsOut = await routerBuyContract.getAmountsOut(parsedAmountIn, [tokenInAddr, tokenOutAddr]);
                expectedLeg1Out = amountsOut[1];
            } catch (quoteErr) {
                console.warn("[MetaMask Trade] getAmountsOut quote failed, using route estimation:", quoteErr);
                const estOutNum = (tradeAmt / (Number(route.buy_price) || 3000));
                expectedLeg1Out = ethers.parseUnits(estOutNum.toFixed(tokenOutMeta.decimals), tokenOutMeta.decimals);
            }
        } else {
            const estOutNum = (tradeAmt / (Number(route.buy_price) || 3000));
            expectedLeg1Out = ethers.parseUnits(estOutNum.toFixed(tokenOutMeta.decimals), tokenOutMeta.decimals);
        }

        if (expectedLeg1Out <= 0n) {
            renderExecutionResult({
                success: false,
                status: "ZERO_QUOTE",
                message: "Failed to obtain valid DEX quote for Leg 1. Execution halted to protect capital."
            });
            showToast("Failed to fetch fresh DEX quote.", "error");
            return;
        }

        // Apply slippage tolerance (e.g. 99.5% of expected output for 0.5% slippage)
        const minAmountOutLeg1 = (expectedLeg1Out * (10000n - slippageBps)) / 10000n;

        const arbParamsV2 = [
            routerBuyAddress,
            routerSellAddress,
            tokenInAddr,
            tokenOutAddr,
            parsedAmountIn,
            minAmountOutLeg1,
            minProfitRaw,
            deadline
        ];
        const arbParamsV3 = [
            routerBuyAddress,
            routerSellAddress,
            quoterBuyAddress,
            quoterSellAddress,
            tokenInAddr,
            tokenOutAddr,
            parsedAmountIn,
            minAmountOutLeg1,
            minProfitRaw,
            deadline,
            buyRouterType,
            sellRouterType,
            buyFeeTier,
            sellFeeTier
        ];
        const execFnSig = isV3Exec
            ? "executeArbitrageV3"
            : "executeArbitrage((address,address,address,address,uint256,uint256,uint256,uint256))";
        const execParams = isV3Exec ? arbParamsV3 : arbParamsV2;

        // Step 3: Verify and request ERC-20 token approval for DexArbitrage contract (NEVER direct to router)
        showExecModal("Verifying Token Allowance", `Checking ${tokenSymbol} allowance for DexArbitrage contract...`, 2);
        const tokenContract = new ethers.Contract(tokenInAddr, CLIENT_ERC20_ABI, activeSigner);
        const currentAllowance = await tokenContract.allowance(ownerAddr, arbContractAddr);

        if (currentAllowance < parsedAmountIn) {
            showExecModal("Approving Token Spending", `Please confirm Token Approval for DexArbitrage contract in MetaMask...`, 2);
            showToast(`Please approve ${tokenSymbol} spending in MetaMask...`, "info");
            const approveTx = await tokenContract.approve(arbContractAddr, ethers.MaxUint256);
            showExecModal("Confirming Approval", `Approval submitted (${approveTx.hash.slice(0, 10)}...). Waiting for block confirmation...`, 2);
            const appReceipt = await approveTx.wait(1);
            if (!appReceipt || (appReceipt.status !== 1 && appReceipt.status !== "0x1")) {
                renderExecutionResult({
                    success: false,
                    status: "APPROVAL_REVERTED",
                    message: `Token approval transaction reverted on ${targetChainInfo.name}. Arbitrage aborted.`
                });
                showToast("Token approval reverted on-chain.", "error");
                return;
            }
            showToast("Token approval confirmed on-chain!", "success");
            await fetchClientWalletBalances(metamaskAccount, targetChainId);
        }

        // Step 4: Pre-flight Simulation & Gas Estimation via DexArbitrage contract
        showExecModal("Simulating Atomic Arbitrage", `Simulating atomic ${buyDexName} -> ${sellDexName} swap on ${targetChainInfo.name}...`, 3);
        let safeGasLimit = 520000n;
        try {
            const targetFn = arbContract[execFnSig] || arbContract.executeArbitrage;
            const estimatedGas = await targetFn.estimateGas(execParams);
            safeGasLimit = (estimatedGas * 130n) / 100n;
        } catch (simErr) {
            console.error("[MetaMask Trade] Atomic simulation failed:", simErr);
            const errMsg = simErr.reason || simErr.data?.message || simErr.shortMessage || simErr.message || "Atomic transaction would revert on-chain";
            renderExecutionResult({
                success: false,
                status: "SIMULATION_FAILED",
                message: `Atomic arbitrage pre-flight simulation failed: ${errMsg}`
            });
            showToast(`Simulation failed: ${errMsg}`, "error");
            return;
        }

        // Step 5: Broadcast atomic arbitrage transaction via MetaMask
        showExecModal("Executing Atomic Arbitrage", `Submitting atomic trade of $${tradeAmt.toFixed(4)} ${tokenSymbol} (${buyDexName} -> ${sellDexName})... Confirm in MetaMask.`, 3);
        showToast("Please confirm Atomic Arbitrage transaction in MetaMask...", "info");

        const sendFn = arbContract[execFnSig] || arbContract.executeArbitrage;
        const txResponse = await sendFn(
            execParams,
            { gasLimit: safeGasLimit }
        );

        // Step 6: Block Mining Receipt
        showExecModal("Mining Transaction", `Arbitrage broadcasted! Hash: ${txResponse.hash.slice(0, 10)}... Waiting for block receipt...`, 4);
        showToast(`Transaction Broadcasted: ${txResponse.hash.slice(0, 10)}...`, "info");
        const receipt = await txResponse.wait(1);

        if (!receipt || (receipt.status !== 1 && receipt.status !== "0x1")) {
            renderExecutionResult({
                success: false,
                status: "TRANSACTION_REVERTED",
                message: `Transaction ${txResponse.hash} reverted on-chain. Capital was preserved, but gas was consumed. No trade was recorded.`
            });
            showToast("Transaction reverted on-chain. Capital preserved.", "error");
            return;
        }

        // Step 7: Verify and record live trade on backend
        showExecModal("Verifying On-Chain Receipt", "Verifying block receipt & updating live audit log...", 5);
        const confirmRes = await fetch("/api/trade/confirm-live", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                tx_hash: txResponse.hash,
                chain_id: targetChainId,
                buy_dex: routerName,
                sell_dex: route.sell_dex || routerName,
                token_pair: `${tokenSymbol}/WETH`,
                amount_in: tradeAmt,
                expected_profit: route.net_profit_usdt || 0.0,
                gross_profit: route.gross_profit_usdt || 0.0
            })
        });
        const confirmData = await confirmRes.json();

        if (confirmData.success) {
            renderExecutionResult({
                success: true,
                status: "TRANSACTION_CONFIRMED",
                quote_symbol: tokenSymbol,
                message: `Trade verified on-chain! Net PnL: +$${Number(confirmData.trade.net_profit || 0).toFixed(4)} ${tokenSymbol}`,
                tx_hash: txResponse.hash,
                trade: confirmData.trade
            });
            showToast("Live trade verified and committed to database!", "success");
        } else {
            renderExecutionResult({
                success: false,
                status: "RECEIPT_VERIFICATION_FAILED",
                message: confirmData.message || `Receipt verification returned an issue on ${targetChainInfo.name}`,
                tx_hash: txResponse.hash
            });
        }

        await fetchClientWalletBalances(metamaskAccount, targetChainId);
        fetchMarketData();
        loadTrades();
        loadExecutionLogs();
    } catch (err) {
        if (err && err.message === "LIVE_CONFIRMATION_CANCELLED") {
            return;
        }
        let userMsg = err?.message || String(err);
        let errStatus = "TRANSACTION_FAILED";

        if (err.code === "ACTION_REJECTED" || err.code === 4001 || (err.message && err.message.toLowerCase().includes("user rejected")) || (err.message && err.message.toLowerCase().includes("rejected"))) {
            showToast("Transaction signature rejected by user in MetaMask.", "warning");
            closeExecModal();
            return;
        } else if (err.code === "UNSUPPORTED_OPERATION" || (err.message && err.message.includes("contract runner does not support sending transactions"))) {
            errStatus = "TRANSACTION_RUNNER_ERROR";
            userMsg = "Transaction Runner Error: Wallet signer is not available or disconnected. Please reconnect MetaMask and try again.";
            showToast(userMsg, "error");
        } else if (err.code === "INSUFFICIENT_FUNDS" || (err.message && err.message.toLowerCase().includes("insufficient funds"))) {
            errStatus = "INSUFFICIENT_FUNDS";
            userMsg = "Your connected wallet does not have enough native ETH to cover the blockchain network gas fee.";
        } else if (err.code === "CALL_EXCEPTION" || (err.message && err.message.toLowerCase().includes("execution reverted"))) {
            errStatus = "TRANSACTION_REVERTED";
            if (err.message && err.message.includes("INSUFFICIENT_OUTPUT_AMOUNT")) {
                userMsg = "Swap reverted: Price moved beyond your slippage tolerance. Try increasing slippage slightly.";
            } else if (err.message && err.message.includes("EXPIRED")) {
                userMsg = "Swap deadline expired before the transaction was confirmed.";
            } else {
                userMsg = "DEX Smart Router reverted the transaction to guarantee fund safety against slippage.";
            }
        } else if (err.code === "NETWORK_ERROR" || (err.message && err.message.toLowerCase().includes("network error"))) {
            errStatus = "NETWORK_ERROR";
            userMsg = "Network RPC error. Check your internet connection or switch RPC endpoint in Settings.";
        } else if (err.code === -32002) {
            showToast("MetaMask request already pending. Open your MetaMask extension to approve.", "warning");
            closeExecModal();
            return;
        }

        renderExecutionResult({
            success: false,
            status: errStatus,
            message: userMsg
        });
    }
}


// ============================================================
// ADVANCED FEATURE 5: AUDIT LOG CSV & JSON EXPORT
// ============================================================

function exportTradeHistory(format = "csv") {
    showToast(`Preparing ${format.toUpperCase()} export...`, "info");
    const currentFilter = document.querySelector("#tab-trades .btn[style*='background:#dc2626']") ? "LIVE" : "ALL";
    window.location.href = `/api/trades/export?format=${format}&mode=${currentFilter}`;
}


// ============================================================
// TREASURY VAULT & PROFIT WITHDRAWAL SYSTEM
// ============================================================

let treasuryWithdrawableAmount = 0.0;

async function showTreasuryModal() {
    const modal = document.getElementById("treasuryModalOverlay");
    if (!modal) {
        console.error("[Treasury] treasuryModalOverlay element not found in DOM");
        return;
    }
    modal.style.display = "flex";
    modal.style.zIndex = "999999";

    const amtInput = document.getElementById("treasuryAmountInput");
    if (amtInput && (!amtInput.value || parseFloat(amtInput.value) <= 0)) {
        amtInput.value = "";
    }

    const recipientInput = document.getElementById("treasuryRecipientInput");
    if (recipientInput && !recipientInput.value && metamaskAccount) {
        recipientInput.value = metamaskAccount;
    }

    try {
        await refreshTreasuryStatus();
    } catch (err) {
        console.warn("[Treasury] Error refreshing status on open:", err);
    }
}

function closeTreasuryModal() {
    const modal = document.getElementById("treasuryModalOverlay");
    if (modal) modal.style.display = "none";
}

window.showTreasuryModal = showTreasuryModal;
window.closeTreasuryModal = closeTreasuryModal;

function useOwnerWalletForTreasury() {
    const recipientInput = document.getElementById("treasuryRecipientInput");
    if (recipientInput && window._treasuryOwnerAddress) {
        recipientInput.value = window._treasuryOwnerAddress;
        showToast("Recipient set to bot owner wallet address.", "info");
    } else {
        refreshTreasuryStatus().then(() => {
            if (recipientInput && window._treasuryOwnerAddress) {
                recipientInput.value = window._treasuryOwnerAddress;
                showToast("Recipient set to bot owner wallet address.", "info");
            }
        });
    }
}
window.useOwnerWalletForTreasury = useOwnerWalletForTreasury;
window.useConnectedWalletForTreasury = useOwnerWalletForTreasury;

function setTreasuryPercent(pct) {
    const amtInput = document.getElementById("treasuryAmountInput");
    if (!amtInput) return;
    const available = Math.max(0, Number(treasuryWithdrawableAmount || 0));
    if (available <= 0) {
        amtInput.value = "0";
        return;
    }
    const ratio = Math.max(0, Math.min(1.0, Number(pct || 0)));
    let calcAmt = Math.floor(available * ratio * 10000) / 10000;
    if (ratio >= 1.0) {
        calcAmt = Math.min(calcAmt, available);
    }
    amtInput.value = calcAmt > 0 ? calcAmt.toFixed(4) : "0";
}

async function refreshTreasuryStatus() {
    try {
        const currentMode = document.getElementById("headerTradingModeSelect")?.value || (latestMarketData?.trading_mode) || "";
        const url = currentMode ? `/api/treasury/status?mode=${encodeURIComponent(currentMode)}` : "/api/treasury/status";
        const res = await fetch(url);
        const json = await res.json();
        AppTime.syncFromPayload(json);
        if (json.success) {
            treasuryWithdrawableAmount = Number(json.withdrawable_profit_usdt || 0);
            setText("treasuryTotalProfit", `$${Number(json.total_profit_usdt || 0).toFixed(4)}`);
            setText("treasuryTotalWithdrawn", `$${Number(json.total_withdrawn_usdt || 0).toFixed(4)}`);
            setText("treasuryWithdrawable", `$${treasuryWithdrawableAmount.toFixed(4)}`);

            const onChainBal = Number(json.on_chain_balance || 0);
            setText("treasuryOnChainBal", `$${onChainBal.toFixed(4)}`);

            const destAddr = json.withdrawable_destination || json.treasury_address || "";
            window._treasuryOwnerAddress = destAddr;
            const shortDest = destAddr ? `${destAddr.slice(0, 6)}...${destAddr.slice(-4)}` : "--";
            setText("treasuryOwnerAddressDisplay", destAddr ? shortDest : "--");
            const destNote = document.getElementById("treasuryDestinationNote");
            if (destNote) {
                destNote.innerText = destAddr
                    ? `Funds are sent to the bot owner wallet (${shortDest})`
                    : "Funds are sent to the bot owner wallet";
            }

            if (json.buckets) {
                setText("treasuryTradingCapital", `$${Number(json.buckets.trading_capital || 0).toFixed(4)}`);
                setText("treasuryReserve", `$${Number(json.buckets.reserve || 0).toFixed(4)}`);
                setText("treasuryRevenue", `$${Number(json.buckets.revenue || 0).toFixed(4)}`);
                const totAlloc = Number(json.buckets.total_allocated || 0);
                const badge = document.getElementById("treasuryTotalAllocatedBadge");
                if (badge) {
                    badge.innerText = `Allocated: $${totAlloc.toFixed(4)}`;
                }
            } else {
                const totProf = Number(json.total_profit_usdt || 0);
                setText("treasuryTradingCapital", `$${(totProf * 0.6).toFixed(4)}`);
                setText("treasuryReserve", `$${(totProf * 0.2).toFixed(4)}`);
                setText("treasuryRevenue", `$${(totProf * 0.2).toFixed(4)}`);
            }

            // Prevent previous withdrawal amount from being reused automatically
            const amtInput = document.getElementById("treasuryAmountInput");
            if (amtInput && parseFloat(amtInput.value || "0") > treasuryWithdrawableAmount && treasuryWithdrawableAmount >= 0) {
                if (treasuryWithdrawableAmount <= 0) {
                    amtInput.value = "";
                }
            }

            const recipientInput = document.getElementById("treasuryRecipientInput");
            if (recipientInput && !recipientInput.value) {
                recipientInput.value = destAddr || metamaskAccount || "";
            }

            const targetChainId = currentSelectedChainId || json.chain_id || 42161;
            const chainInfo = (typeof SUPPORTED_CHAINS !== "undefined" && SUPPORTED_CHAINS[targetChainId]) ? SUPPORTED_CHAINS[targetChainId] : { explorer: "https://arbiscan.io" };

            const container = document.getElementById("treasuryHistoryContainer");
            if (container) {
                const list = json.recent_withdrawals || [];
                if (list.length === 0) {
                    container.innerHTML = `<div style="padding:12px; color:var(--text-muted); text-align:center;">No profit withdrawals recorded yet.</div>`;
                } else {
                    container.innerHTML = list.map(w => {
                        const shortRecip = w.recipient_address ? `${w.recipient_address.slice(0, 6)}...${w.recipient_address.slice(-4)}` : "Wallet";
                        const shortTx = w.tx_hash ? `${w.tx_hash.slice(0, 10)}...` : "--";
                        const explorerLink = w.explorer_tx_url || (w.tx_hash ? `${chainInfo.explorer}/tx/${w.tx_hash}` : "");
                        const isSim = (w.mode === "MOCK" || w.status === "SIMULATED");
                        let badgeClass = "badge-green";
                        if (isSim) {
                            badgeClass = "badge-blue";
                        } else if (w.status === "FAILED") {
                            badgeClass = "badge-red";
                        } else if (w.status === "PENDING") {
                            badgeClass = "badge-yellow";
                        }
                        const statusLabel = isSim ? "SIMULATED" : (w.status || "CONFIRMED");
                        const txLink = (w.tx_hash && !w.tx_hash.startsWith("0xtreasury_"))
                            ? `<a href="${explorerLink}" target="_blank" style="color:var(--accent-cyan); text-decoration:none;">${shortTx} 🔗</a>`
                            : `<span style="color:var(--text-muted); font-size:10px;">${isSim ? "SIMULATED" : "--"}</span>`;
                        const dateStr = w.created_at ? AppTime.formatTime(w.created_at) : "";
                        return `
                            <div style="display:flex; justify-content:space-between; align-items:center; padding:8px 12px; border-bottom:1px solid rgba(255,255,255,0.05);">
                                <div>
                                    <span style="color:var(--text-bright); font-weight:700;">$${Math.abs(Number(w.amount || 0)).toFixed(4)} ${w.token || getPreferredWalletQuoteSymbol()}</span>
                                    <span style="color:var(--text-muted); font-size:10px; margin-left:6px;">➔ ${shortRecip}</span>
                                </div>
                                <div style="display:flex; align-items:center; gap:8px;">
                                    ${txLink}
                                    <span class="badge ${badgeClass}" style="font-size:9px;">${statusLabel}</span>
                                    <span style="color:var(--text-muted); font-size:10px;">${dateStr}</span>
                                </div>
                            </div>
                        `;
                    }).join("");
                }
            }

            const btnContract = document.getElementById("btnContractWithdraw");
            if (btnContract) {
                btnContract.style.display = json.contract_address ? "inline-flex" : "none";
            }
        }
    } catch (e) {
        console.warn("[Treasury] Error refreshing status:", e);
    }
}

async function executeTreasuryWithdraw() {
    const amtInput = document.getElementById("treasuryAmountInput");
    const tokenSelect = document.getElementById("treasuryTokenSelect");
    const recipientInput = document.getElementById("treasuryRecipientInput");
    const btn = document.getElementById("btnExecuteTreasuryWithdraw");

    const amount = parseFloat(amtInput?.value || "0");
    const token = tokenSelect?.value || "USDT";
    let recipient = (recipientInput?.value || "").trim();

    if (!recipient && window._treasuryOwnerAddress) {
        recipient = window._treasuryOwnerAddress;
        if (recipientInput) recipientInput.value = recipient;
    } else if (!recipient && metamaskAccount) {
        recipient = metamaskAccount;
        if (recipientInput) recipientInput.value = recipient;
    }

    if (!recipient || !recipient.startsWith("0x") || recipient.length !== 42) {
        showToast("Please enter a valid 0x Web3 recipient address.", "error");
        return;
    }

    if (isNaN(amount) || amount <= 0) {
        showToast("Please enter a withdrawal amount greater than 0.", "warning");
        return;
    }

    if (amount > treasuryWithdrawableAmount && treasuryWithdrawableAmount > 0) {
        showToast(`Amount exceeds withdrawable profit ($${treasuryWithdrawableAmount.toFixed(4)} USD).`, "warning");
        return;
    }

    if (btn) {
        btn.disabled = true;
        btn.innerText = "⏳ Processing Withdrawal...";
    }

    try {
        const currentMode = document.getElementById("headerTradingModeSelect")?.value || (latestMarketData?.trading_mode) || "MOCK";
        const res = await fetch("/api/treasury/withdraw", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                amount: amount,
                token: token,
                recipient_address: recipient,
                chain_id: currentSelectedChainId,
                mode: currentMode
            })
        });
        const json = await res.json();
        if (json.success) {
            // Reset the withdrawal amount field ONLY AFTER confirmed success
            if (amtInput) {
                amtInput.value = "";
            }
            showToast(`Profit withdrawal of $${amount.toFixed(4)} ${token} confirmed!`, "success");
            playTerminalSound("profitable");
            await refreshTreasuryStatus();
            fetchMarketData();
            loadTrades();
        } else {
            showToast(json.message || "Withdrawal failed.", "error");
        }
    } catch (e) {
        showToast("Withdrawal error: " + (e.message || e), "error");
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerText = "💸 Withdraw Profit to Wallet";
        }
    }
}

async function executeContractDirectWithdraw() {
    const tokenSelect = document.getElementById("treasuryTokenSelect");
    const amtInput = document.getElementById("treasuryAmountInput");
    const recipientInput = document.getElementById("treasuryRecipientInput");
    const token = tokenSelect?.value || "USDT";
    const amount = parseFloat(amtInput?.value || "0");
    const recipient = (recipientInput?.value || metamaskAccount || "").trim();

    if (!metamaskAccount) {
        showToast("Please connect your MetaMask wallet first.", "warning");
        showMetaMaskModal();
        return;
    }

    const targetChainId = currentSelectedChainId;
    const tokens = CLIENT_TOKEN_ADDRESSES[targetChainId] || {};
    const chainInfo = SUPPORTED_CHAINS[targetChainId] || { name: "Current Network" };

    showToast(`Preparing direct smart contract withdrawal on ${chainInfo.name}...`, "info");
    try {
        const activeSigner = await getOrRefreshSigner(targetChainId);
        if (!activeSigner) throw new Error("Wallet signer is not available.");

        await executeTreasuryWithdraw();
    } catch (err) {
        showToast("Contract direct withdrawal error: " + (err.message || err), "error");
    }
}

async function submitUnsignedArbitrageTxViaMetaMask(unsignedTx, meta = {}) {
    if (!metamaskAccount) {
        showToast("Please connect your MetaMask wallet first.", "warning");
        showMetaMaskModal();
        return;
    }
    const provider = getMetaMaskProvider();
    if (!provider) {
        showToast("MetaMask provider not detected.", "error");
        return;
    }
    const targetChainId = Number(unsignedTx.chainId || currentSelectedChainId);
    const currentMmCid = metamaskChainId ? parseInt(metamaskChainId, 16) : null;
    if (currentMmCid !== targetChainId) {
        const switched = await requestSwitchNetwork(targetChainId);
        if (!switched) return;
    }

    const txReq = {
        from: metamaskAccount,
        to: unsignedTx.to,
        data: unsignedTx.data,
        value: unsignedTx.value || "0x0",
    };
    if (unsignedTx.gas) txReq.gas = unsignedTx.gas;

    showExecModal("Awaiting MetaMask Signature", `Sign atomic arbitrage on Chain ID ${targetChainId}...`, 3);
    const txHash = await provider.request({
        method: "eth_sendTransaction",
        params: [txReq]
    });

    showExecModal("Mining Atomic Transaction", `Tx ${txHash.slice(0, 10)}... broadcasted. Waiting for confirmation...`, 4);
    let receipt = null;
    if (metamaskProvider && typeof metamaskProvider.waitForTransaction === "function") {
        receipt = await metamaskProvider.waitForTransaction(txHash, 1);
    } else {
        for (let i = 0; i < 60; i++) {
            receipt = await provider.request({ method: "eth_getTransactionReceipt", params: [txHash] });
            if (receipt) break;
            await new Promise(r => setTimeout(r, 1500));
        }
    }
    if (!receipt || (receipt.status !== 1 && receipt.status !== "0x1")) {
        renderExecutionResult({
            success: false,
            status: "TRANSACTION_REVERTED",
            message: `Transaction ${txHash} reverted on-chain. Capital preserved.`
        });
        return;
    }

    const route = meta.route || {};
    const confirmRes = await fetch("/api/trade/confirm-live", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
            tx_hash: txHash,
            chain_id: targetChainId,
            buy_dex: route.buy_dex || "Uniswap_V2",
            sell_dex: route.sell_dex || "SushiSwap_V2",
            token_pair: route.token_pair || (latestMarketData?.symbol || "WETH/USDT"),
            amount_in: Number(meta.amount_in || route.amount_in || selectedTradeAmount || 5.0),
            expected_profit: Number(unsignedTx.expected_profit_usd || 0.0)
        })
    });
    const confirmData = await confirmRes.json();
    renderExecutionResult(confirmData);
    fetchMarketData();
    loadTrades();
    loadExecutionLogs();
}

async function deployContractWithMetaMask() {
    if (!metamaskAccount) {
        showToast("Please connect your MetaMask wallet first.", "warning");
        showMetaMaskModal();
        return;
    }
    const targetChainId = Number(document.getElementById("cfgChainId")?.value || currentSelectedChainId || 42161);
    const chainInfo = SUPPORTED_CHAINS[targetChainId] || { name: `Chain ${targetChainId}`, short: `ID ${targetChainId}` };
    const statusEl = document.getElementById("cfgDeployContractStatus");
    const btn = document.getElementById("btnDeployContractMetaMask");

    if (btn) {
        btn.disabled = true;
        btn.innerText = "Deploying...";
    }
    if (statusEl) {
        statusEl.textContent = `Fetching compiled DexArbitrage artifact for ${chainInfo.name}...`;
        statusEl.style.color = "var(--text-secondary)";
    }

    try {
        const currentMmCid = metamaskChainId ? parseInt(metamaskChainId, 16) : null;
        if (currentMmCid !== targetChainId) {
            const switched = await requestSwitchNetwork(targetChainId);
            if (!switched) throw new Error(`Please switch MetaMask to ${chainInfo.name}.`);
        }

        const artRes = await fetch("/api/contract/artifact");
        const art = await artRes.json();
        if (!artRes.ok || !art.success || !art.abi || !art.bytecode) {
            throw new Error(art.message || "Failed to load compiled DexArbitrage artifact.");
        }

        const signer = await getOrRefreshSigner(targetChainId);
        showToast(`Confirm DexArbitrage deployment on ${chainInfo.name} in MetaMask...`, "info");
        if (statusEl) statusEl.textContent = "Awaiting MetaMask deployment signature...";

        const factory = new ethers.ContractFactory(art.abi, art.bytecode, signer);
        const contract = await factory.deploy();
        if (statusEl) statusEl.textContent = "Deployment submitted. Waiting for block confirmation...";
        await contract.waitForDeployment();
        const deployedAddr = await contract.getAddress();

        setValue("cfgContractAddress", deployedAddr);
        dexContractAddress = deployedAddr;
        currentContractChainId = targetChainId;

        await fetch("/api/settings", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                chain_id: targetChainId,
                contract_address: deployedAddr
            })
        });
        await initContractInstance(true);
        if (statusEl) {
            statusEl.textContent = `Deployed on ${chainInfo.name}: ${deployedAddr}`;
            statusEl.style.color = "var(--profit-color)";
        }
        showToast(`DexArbitrage deployed on ${chainInfo.short}: ${deployedAddr.slice(0, 8)}...`, "success");
    } catch (err) {
        const msg = err?.shortMessage || err?.reason || err?.message || String(err);
        if (statusEl) {
            statusEl.textContent = `Deploy failed: ${msg}`;
            statusEl.style.color = "var(--loss-color)";
        }
        showToast(`Contract deploy failed: ${msg}`, "error");
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerText = "Deploy Contract (MetaMask)";
        }
    }
}

async function deployV3AdapterWithMetaMask(protocolName) {
    if (!metamaskAccount) {
        showToast("Please connect your MetaMask wallet first.", "warning");
        showMetaMaskModal();
        return;
    }
    const isUni = protocolName === "Uniswap_V3";
    const inputId = isUni ? "cfgUniswapV3AdapterAddress" : "cfgPancakeV3AdapterAddress";
    const statusId = isUni ? "cfgUniswapV3AdapterStatus" : "cfgPancakeV3AdapterStatus";
    const btnId = isUni ? "btnDeployUniswapV3Adapter" : "btnDeployPancakeV3Adapter";
    const settingKey = isUni ? "uniswap_v3_adapter_address" : "pancakeswap_v3_adapter_address";
    const targetChainId = Number(document.getElementById("cfgChainId")?.value || currentSelectedChainId || 42161);
    const chainInfo = SUPPORTED_CHAINS[targetChainId] || { name: `Chain ${targetChainId}`, short: `ID ${targetChainId}` };
    const statusEl = document.getElementById(statusId);
    const btn = document.getElementById(btnId);

    if (btn) {
        btn.disabled = true;
        btn.innerText = "Deploying...";
    }
    if (statusEl) {
        statusEl.textContent = `Fetching compiled V3ToV2RouterAdapter artifact for ${protocolName}...`;
        statusEl.style.color = "var(--text-secondary)";
    }

    try {
        const currentMmCid = metamaskChainId ? parseInt(metamaskChainId, 16) : null;
        if (currentMmCid !== targetChainId) {
            const switched = await requestSwitchNetwork(targetChainId);
            if (!switched) throw new Error(`Please switch MetaMask to ${chainInfo.name}.`);
        }

        const artRes = await fetch(`/api/contract/v3-adapter-artifact?chain_id=${encodeURIComponent(targetChainId)}`);
        const art = await artRes.json();
        if (!artRes.ok || !art.success || !art.abi || !art.bytecode) {
            throw new Error(art.message || "Failed to load V3ToV2RouterAdapter artifact.");
        }

        const preset = (art.constructor_presets && art.constructor_presets[protocolName]) || (
            isUni
                ? { v3Router: "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45", quoterV2: "0x61fFE014bA17989E743c5F6cB21bF9697530B21e", isSwapRouter02: true }
                : { v3Router: "0x1b81D678ffb9C0263b24A97847620C99d213eB14", quoterV2: "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997", isSwapRouter02: false }
        );

        const signer = await getOrRefreshSigner(targetChainId);
        showToast(`Confirm ${protocolName} V3ToV2RouterAdapter deploy on ${chainInfo.short} in MetaMask...`, "info");
        if (statusEl) statusEl.textContent = "Awaiting MetaMask deployment signature...";

        const factory = new ethers.ContractFactory(art.abi, art.bytecode, signer);
        const deployed = await factory.deploy(preset.v3Router, preset.quoterV2, Boolean(preset.isSwapRouter02));
        if (statusEl) statusEl.textContent = "Deployment submitted. Waiting for block confirmation...";
        await deployed.waitForDeployment();
        const deployedAddr = await deployed.getAddress();

        setValue(inputId, deployedAddr);
        await fetch("/api/settings", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                chain_id: targetChainId,
                [settingKey]: deployedAddr,
            })
        });
        if (statusEl) {
            statusEl.textContent = `Deployed on ${chainInfo.name}: ${deployedAddr}`;
            statusEl.style.color = "var(--profit-color)";
        }
        showToast(`${protocolName} adapter deployed: ${deployedAddr.slice(0, 8)}...`, "success");
        if (typeof loadSettings === "function") loadSettings();
        fetchMarketData();
    } catch (err) {
        const msg = err?.shortMessage || err?.reason || err?.message || String(err);
        if (statusEl) {
            statusEl.textContent = `Deploy failed: ${msg}`;
            statusEl.style.color = "var(--loss-color)";
        }
        showToast(`V3 Adapter deploy failed: ${msg}`, "error");
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerText = "Deploy via MetaMask";
        }
    }
}