const CALCULATOR_URL = "https://elvebredd.com/adopt-me-calculator";
const CALCULATOR_URL_PATTERN = "https://elvebredd.com/adopt-me-calculator*";
const WATCHDOG_ALARM = "elvebredd-ws-watchdog";
const CLOSE_TAB_ALARM = "elvebredd-close-managed-tab";
const CLOSE_TAB_IDLE_MINUTES = 0.75; // ~45 seconds idle before auto-closing background tab
const CATALOG_VERSION_CHECK_INTERVAL_MS = 6 * 60 * 60 * 1000; // 6 hours
const CATALOG_VERSION_URL = "https://elvebredd.com/api/pets/get-version";
const EXT_VERSION = "2.4.0";
const MAX_BATCH_SIZE = 8;
const BACKOFF_MS = [1000, 2000, 5000, 15000, 30000];

const DEFAULT_SETTINGS = {
  endpointUrl: "http://127.0.0.1:8765",
  token: "",
  paused: false,
  autoCloseTab: true,
  clientId: ""
};

let ws = null;
let wsConnecting = false;
let reconnectAttempt = 0;
let reconnectTimer = null;
let isLookingUp = false;
let isSyncingCatalog = false;
let lastServerCatalogVersion = null;
let lastVersionCheckAt = 0;
let managedTabId = null;
const pendingJobQueue = [];

function enqueuePendingJobs(jobs) {
  if (!Array.isArray(jobs) || jobs.length === 0) return;
  for (const job of jobs) {
    if (!job || !job.item_key) continue;
    const existingIdx = pendingJobQueue.findIndex((q) => q.item_key === job.item_key);
    if (existingIdx >= 0) {
      pendingJobQueue[existingIdx] = { ...pendingJobQueue[existingIdx], ...job };
    } else {
      pendingJobQueue.push(job);
    }
  }
}

// --- Storage & Badge Helpers ---

async function readSyncBackup() {
  try {
    if (!browser.storage || !browser.storage.sync) return {};
    return (await browser.storage.sync.get(["endpointUrl", "token", "autoCloseTab", "clientId"])) || {};
  } catch (_) {
    return {};
  }
}

async function writeSyncBackup(patch) {
  try {
    if (!browser.storage || !browser.storage.sync) return;
    await browser.storage.sync.set(patch);
  } catch (_) {}
}

async function getSettings() {
  const stored = await browser.storage.local.get([
    "endpointUrl",
    "token",
    "paused",
    "autoCloseTab",
    "clientId"
  ]);

  let endpointUrl = String(stored.endpointUrl || "").trim();
  let token = String(stored.token || "").trim();
  let autoCloseTab = stored.autoCloseTab;
  let clientId = String(stored.clientId || "").trim();

  // Auto-restore from browser.storage.sync backup if storage.local was cleared by Firefox
  if (!token || !endpointUrl) {
    const synced = await readSyncBackup();
    const recoverPatch = {};
    if (!endpointUrl && typeof synced.endpointUrl === "string" && synced.endpointUrl.trim()) {
      endpointUrl = synced.endpointUrl.trim();
      recoverPatch.endpointUrl = endpointUrl;
    }
    if (!token && typeof synced.token === "string" && synced.token.trim()) {
      token = synced.token.trim();
      recoverPatch.token = token;
    }
    if (autoCloseTab === undefined && typeof synced.autoCloseTab === "boolean") {
      autoCloseTab = synced.autoCloseTab;
      recoverPatch.autoCloseTab = autoCloseTab;
    }
    if (!clientId && typeof synced.clientId === "string" && synced.clientId.trim()) {
      clientId = synced.clientId.trim();
      recoverPatch.clientId = clientId;
    }
    if (Object.keys(recoverPatch).length > 0) {
      await browser.storage.local.set(recoverPatch);
    }
  }

  if (!clientId) {
    clientId = `firefox-ext-${Math.random().toString(36).slice(2, 10)}`;
    await browser.storage.local.set({ clientId });
    if (token && endpointUrl) {
      await writeSyncBackup({ clientId });
    }
  }

  return {
    endpointUrl: (endpointUrl || DEFAULT_SETTINGS.endpointUrl).trim().replace(/\/+$/, ""),
    token,
    paused: Boolean(stored.paused),
    autoCloseTab: autoCloseTab !== false,
    clientId
  };
}

async function getRuntimeState() {
  const stored = await browser.storage.local.get("runtimeState");
  return stored.runtimeState || {};
}

async function getLastVersionCheckAt() {
  if (lastVersionCheckAt > 0) return lastVersionCheckAt;
  try {
    const stored = await browser.storage.local.get("lastVersionCheckAt");
    const ts = Number(stored.lastVersionCheckAt || 0);
    if (Number.isFinite(ts) && ts > 0) {
      lastVersionCheckAt = ts;
    }
  } catch (_) {}
  return lastVersionCheckAt;
}

async function setLastVersionCheckAt(ts = Date.now()) {
  lastVersionCheckAt = ts;
  try {
    await browser.storage.local.set({ lastVersionCheckAt: ts });
  } catch (_) {}
}

async function shouldCheckCatalogVersion(now = Date.now()) {
  const last = await getLastVersionCheckAt();
  return now - last >= CATALOG_VERSION_CHECK_INTERVAL_MS;
}

async function saveRuntimeState(patch) {
  const current = await getRuntimeState();
  const next = { ...current, ...patch, updatedAt: new Date().toISOString() };
  await browser.storage.local.set({ runtimeState: next });
  await updateBadge(next);
  await notifyCalculatorTabs(next);
  return next;
}

async function appendLog(entries) {
  if (!Array.isArray(entries) || entries.length === 0) return;
  const stored = await browser.storage.local.get("recentLog");
  const existing = Array.isArray(stored.recentLog) ? stored.recentLog : [];
  const stamped = entries.map((e) => ({ ...e, at: new Date().toISOString() }));
  await browser.storage.local.set({ recentLog: [...stamped.reverse(), ...existing].slice(0, 25) });
}

async function updateBadge(state) {
  try {
    if (isLookingUp || isSyncingCatalog) {
      await browser.action.setBadgeBackgroundColor({ color: "#0284c7" });
      await browser.action.setBadgeText({ text: "..." });
      return;
    }
    if (state.paused) {
      await browser.action.setBadgeBackgroundColor({ color: "#ca8a04" });
      await browser.action.setBadgeText({ text: "II" });
      return;
    }
    if (!state.configured) {
      await browser.action.setBadgeText({ text: "" });
      return;
    }
    if (!state.connected) {
      await browser.action.setBadgeBackgroundColor({ color: "#dc2626" });
      await browser.action.setBadgeText({ text: "!" });
      return;
    }
    const pending = Number(state.pendingCount || 0);
    if (pending > 0) {
      await browser.action.setBadgeBackgroundColor({ color: "#ea580c" });
      await browser.action.setBadgeText({ text: String(Math.min(pending, 99)) });
      return;
    }
    await browser.action.setBadgeText({ text: "" });
  } catch (_) {}
}

// --- HTTP Fallback Helper ---

async function apiFetch(settings, path, { method = "GET", body = null, timeoutMs = 8000 } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const headers = { Authorization: `Bearer ${settings.token}` };
    const init = { method, headers, signal: controller.signal };
    if (body !== null) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    const resp = await fetch(`${settings.endpointUrl}${path}`, init);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const err = new Error(data.error || `HTTP ${resp.status}`);
      err.status = resp.status;
      throw err;
    }
    return data;
  } finally {
    clearTimeout(timer);
  }
}

// --- On-Demand Background Tab Manager ---

async function findCalculatorTabs() {
  return browser.tabs.query({ url: CALCULATOR_URL_PATTERN });
}

async function waitForContentReady(tabId, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const tab = await browser.tabs.get(tabId);
      if (tab.status === "complete") {
        try {
          const pong = await browser.tabs.sendMessage(tabId, { type: "PING_CONTENT" });
          if (pong && pong.ok) return tab;
        } catch (_) {
          // Content script still injecting
        }
      }
    } catch (_) {
      throw new Error("Calculator tab was closed before lookup completed.");
    }
    await new Promise((resolve) => setTimeout(resolve, 180));
  }
  throw new Error("Timed out waiting for Elvebredd calculator tab to load.");
}

async function notifyCalculatorTabs(state) {
  try {
    const tabs = await findCalculatorTabs();
    for (const tab of tabs) {
      if (!tab.id) continue;
      browser.tabs
        .sendMessage(tab.id, {
          type: "BRIDGE_STATE_UPDATE",
          connected: Boolean(state.connected),
          paused: Boolean(state.paused),
          pendingCount: Number(state.pendingCount || 0),
          error: state.error || null
        })
        .catch(() => {});
    }
  } catch (_) {}
}

async function ensureCalculatorTabForLookup() {
  // Prefer an already-open calculator tab (never take closing ownership of user tabs,
  // and skip crowded user tabs with >=9 offer slots filled so we don't disturb their trade!)
  const existing = await findCalculatorTabs();
  for (const tab of existing) {
    if (!tab.id) continue;
    const isManaged = tab.id === managedTabId;
    try {
      const pong = await browser.tabs.sendMessage(tab.id, { type: "PING_CONTENT" });
      if (pong && pong.ok) {
        if (!isManaged && Number(pong.offerSlotsUsed || 0) >= 9) {
          continue;
        }
        return { tabId: tab.id, isManaged };
      }
    } catch (_) {
      // Tab exists but isn't ready yet — wait for it below
      const ready = await waitForContentReady(tab.id, 10000).catch(() => null);
      if (ready && ready.id) {
        const pongAfter = await browser.tabs
          .sendMessage(ready.id, { type: "PING_CONTENT" })
          .catch(() => null);
        if (!isManaged && pongAfter && Number(pongAfter.offerSlotsUsed || 0) >= 9) {
          continue;
        }
        return { tabId: ready.id, isManaged };
      }
    }
  }

  // Open a silent non-active background tab on demand (0 idle RAM!)
  const created = await browser.tabs.create({
    url: CALCULATOR_URL,
    active: false
  });
  managedTabId = created.id;
  await waitForContentReady(managedTabId, 20000);
  sendWsState();
  return { tabId: managedTabId, isManaged: true };
}

function scheduleManagedTabClose(settings) {
  browser.alarms.clear(CLOSE_TAB_ALARM).catch(() => {});
  if (settings.autoCloseTab && managedTabId !== null) {
    browser.alarms.create(CLOSE_TAB_ALARM, { delayInMinutes: CLOSE_TAB_IDLE_MINUTES });
  }
}

async function maybeCloseManagedTab() {
  if (isLookingUp || isSyncingCatalog || managedTabId === null) return;
  const settings = await getSettings();
  if (!settings.autoCloseTab) return;

  try {
    const tab = await browser.tabs.get(managedTabId);
    // Never close the tab if the user switched focus onto it
    if (tab && !tab.active) {
      const idToClose = managedTabId;
      managedTabId = null;
      await browser.tabs.remove(idToClose);
      sendWsState();
      await saveRuntimeState({ tabOpen: false });
    }
  } catch (_) {
    managedTabId = null;
  }
}

// --- WebSocket Instant-Push Client ---

function buildWsUrl(settings) {
  const wsBase = settings.endpointUrl.replace(/^http/i, "ws");
  const params = new URLSearchParams({
    token: settings.token,
    client_id: settings.clientId,
    paused: settings.paused ? "1" : "0",
    version: EXT_VERSION
  });
  return `${wsBase}/api/ws?${params.toString()}`;
}

function sendWsJson(payload) {
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify(payload));
    return true;
  }
  return false;
}

async function sendWsState() {
  const settings = await getSettings();
  const tabs = await findCalculatorTabs().catch(() => []);
  sendWsJson({
    type: "state",
    client_id: settings.clientId,
    paused: settings.paused,
    tab_open: tabs.length > 0,
    version: EXT_VERSION
  });
}

function clearReconnectTimer() {
  if (reconnectTimer !== null) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
}

function scheduleReconnect() {
  clearReconnectTimer();
  const delay = BACKOFF_MS[Math.min(reconnectAttempt, BACKOFF_MS.length - 1)];
  reconnectAttempt += 1;
  reconnectTimer = setTimeout(() => {
    connectWebSocket({ force: false });
  }, delay);
}

function disconnectWebSocket() {
  clearReconnectTimer();
  if (ws) {
    try {
      ws.onclose = null;
      ws.close();
    } catch (_) {}
    ws = null;
  }
  wsConnecting = false;
}

async function connectWebSocket({ force = false } = {}) {
  const settings = await getSettings();
  if (!settings.endpointUrl || !settings.token) {
    disconnectWebSocket();
    return saveRuntimeState({
      configured: false,
      connected: false,
      tabOpen: (await findCalculatorTabs()).length > 0,
      paused: settings.paused,
      pendingCount: 0,
      pricePendingJobs: 0,
      error: "Set bridge URL & token in popup"
    });
  }

  if (force) {
    disconnectWebSocket();
    reconnectAttempt = 0;
  }

  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
    await sendWsState();
    return getRuntimeState();
  }
  if (wsConnecting) return getRuntimeState();

  wsConnecting = true;
  const url = buildWsUrl(settings);

  return new Promise((resolve) => {
    let resolved = false;
    const done = (st) => {
      if (!resolved) {
        resolved = true;
        resolve(st);
      }
    };

    try {
      const socket = new WebSocket(url);
      ws = socket;

      const connectTimeout = setTimeout(() => {
        if (socket.readyState === WebSocket.CONNECTING) {
          socket.close();
        }
      }, 6000);

      socket.onopen = async () => {
        clearTimeout(connectTimeout);
        wsConnecting = false;
        reconnectAttempt = 0;
        const tabs = await findCalculatorTabs().catch(() => []);
        const st = await saveRuntimeState({
          configured: true,
          connected: true,
          tabOpen: tabs.length > 0,
          paused: settings.paused,
          error: null
        });
        await sendWsState();
        done(st);
      };

      socket.onmessage = async (event) => {
        let msg;
        try {
          msg = JSON.parse(event.data);
        } catch (_) {
          return;
        }
        if (!msg || typeof msg !== "object") return;

        if (msg.type === "hello" || msg.type === "pong") {
          const serverCatVer = msg.catalog_version ? String(msg.catalog_version) : null;
          lastServerCatalogVersion = serverCatVer;
          const tabs = await findCalculatorTabs().catch(() => []);
          await saveRuntimeState({
            configured: true,
            connected: true,
            tabOpen: tabs.length > 0,
            paused: (await getSettings()).paused,
            pendingCount: Number(msg.pending_count || 0),
            pricePendingJobs: Number(msg.price_pending_jobs || 0),
            catalogVersion: serverCatVer,
            catalogKey: msg.catalog_key || null,
            catalogCount: msg.catalog_count !== undefined ? msg.catalog_count : null,
            error: null
          });
          if (msg.type === "hello") {
            const cur = await getSettings();
            if (!cur.paused && (await shouldCheckCatalogVersion())) {
              syncCatalogToServer({ force: false }).catch(() => {});
            }
          }
        } else if (msg.type === "jobs" && Array.isArray(msg.jobs) && msg.jobs.length > 0) {
          await handlePushedJobs(msg.jobs);
        } else if (msg.type === "ack") {
          await saveRuntimeState({
            pendingCount: Math.max(0, Number((await getRuntimeState()).pendingCount || 0) - Number(msg.resolved || 0))
          });
        }
      };

      socket.onerror = () => {
        // onclose fires immediately afterward and handles backoff + state
      };

      socket.onclose = async (ev) => {
        clearTimeout(connectTimeout);
        wsConnecting = false;
        if (ws === socket) ws = null;
        const tabs = await findCalculatorTabs().catch(() => []);
        const errText =
          ev && ev.code === 1006
            ? "Cannot reach VPS bridge"
            : ev && ev.reason
              ? ev.reason
              : "WebSocket disconnected";
        const st = await saveRuntimeState({
          configured: true,
          connected: false,
          tabOpen: tabs.length > 0,
          paused: (await getSettings()).paused,
          error: errText
        });
        scheduleReconnect();
        done(st);
      };
    } catch (err) {
      wsConnecting = false;
      ws = null;
      saveRuntimeState({
        configured: true,
        connected: false,
        error: err instanceof Error ? err.message : String(err)
      }).then((st) => {
        scheduleReconnect();
        done(st);
      });
    }
  });
}

// --- Job Execution ---

async function handlePushedJobs(jobs) {
  enqueuePendingJobs(jobs);
  const settings = await getSettings();
  if (settings.paused || isLookingUp || pendingJobQueue.length === 0) return;

  isLookingUp = true;
  await browser.alarms.clear(CLOSE_TAB_ALARM).catch(() => {});
  await updateBadge(await getRuntimeState());

  try {
    while (pendingJobQueue.length > 0) {
      const curSettings = await getSettings();
      if (curSettings.paused) break;

      const batch = pendingJobQueue.splice(0, MAX_BATCH_SIZE);
      const { tabId, isManaged } = await ensureCalculatorTabForLookup();
      await saveRuntimeState({ tabOpen: true });

      const tabResp = await browser.tabs.sendMessage(tabId, {
        type: "RUN_LOOKUPS",
        jobs: batch,
        isManagedTab: isManaged
      });
      const results = tabResp && Array.isArray(tabResp.results) ? tabResp.results : [];
      if (results.length > 0) {
        const sentOverWs = sendWsJson({
          type: "results",
          client_id: curSettings.clientId,
          results
        });
        if (!sentOverWs) {
          await apiFetch(curSettings, "/api/jobs/result", {
            method: "POST",
            body: { client_id: curSettings.clientId, results }
          });
        }
        await appendLog(results);
      }
    }
  } catch (err) {
    console.warn("[Elvebredd Firefox Bridge] Lookup error:", err);
  } finally {
    isLookingUp = false;
    await updateBadge(await getRuntimeState());
    scheduleManagedTabClose(await getSettings());
  }
}

async function checkNowAndClaim() {
  const settings = await getSettings();
  if (!settings.endpointUrl || !settings.token) {
    return connectWebSocket({ force: true });
  }
  await connectWebSocket({ force: !(ws && ws.readyState === WebSocket.OPEN) });
  try {
    const statusResp = await apiFetch(settings, "/api/status");
    if (statusResp.catalog_version) {
      lastServerCatalogVersion = String(statusResp.catalog_version);
    }
    const tabs = await findCalculatorTabs().catch(() => []);
    const st = await saveRuntimeState({
      configured: true,
      connected: true,
      tabOpen: tabs.length > 0,
      paused: settings.paused,
      pendingCount: Number(statusResp.pending_price_count || 0),
      pricePendingJobs: Number(statusResp.price_pending_jobs || 0),
      catalogVersion: statusResp.catalog_version || null,
      catalogKey: statusResp.catalog_key || null,
      catalogCount: statusResp.catalog_count !== undefined ? statusResp.catalog_count : null,
      error: null
    });
    if (!settings.paused && st.pendingCount > 0 && !isLookingUp) {
      const claimed = await apiFetch(settings, "/api/jobs/claim", {
        method: "POST",
        body: { client_id: settings.clientId, limit: 8, paused: false, version: EXT_VERSION }
      });
      if (Array.isArray(claimed.jobs) && claimed.jobs.length > 0) {
        await handlePushedJobs(claimed.jobs);
      }
    }
    return st;
  } catch (err) {
    const msg =
      err && err.status === 401
        ? "Invalid token (401)"
        : err && err.name === "AbortError"
          ? "Connection timed out"
          : "Cannot reach VPS bridge";
    return saveRuntimeState({
      configured: true,
      connected: false,
      error: msg
    });
  }
}

// --- IndexedDB Bulk Catalog Sync ---

async function fetchLiveCatalogVersion(timeoutMs = 5000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(CATALOG_VERSION_URL, {
      method: "GET",
      cache: "no-store",
      signal: controller.signal
    });
    if (!resp.ok) return null;
    const text = (await resp.text()).trim();
    return /^\d+$/.test(text) ? text : null;
  } catch (_) {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

async function syncCatalogToServer({ force = false, tabId = null, knownVersion = null } = {}) {
  const settings = await getSettings();
  if (!settings.endpointUrl || !settings.token) {
    return { ok: false, error: "Set bridge URL & token in popup first." };
  }
  if (!force && settings.paused) {
    return { ok: true, skipped: true, reason: "paused" };
  }
  if (isSyncingCatalog) {
    return { ok: false, error: "Catalog sync is already running." };
  }
  if (isLookingUp) {
    return { ok: false, error: "A lookup batch is currently running." };
  }

  // Fast 3-byte version check before touching any tab
  const liveVersion = knownVersion ? String(knownVersion) : await fetchLiveCatalogVersion();
  if (!force) {
    if (!knownVersion) {
      await setLastVersionCheckAt();
    }
    if (liveVersion && lastServerCatalogVersion && liveVersion === String(lastServerCatalogVersion)) {
      sendWsJson({
        type: "catalog_verified",
        client_id: settings.clientId,
        version: liveVersion
      });
      return { ok: true, skipped: true, version: liveVersion };
    }
    if (!liveVersion && !knownVersion && lastServerCatalogVersion) {
      return { ok: true, skipped: true, reason: "version_check_failed" };
    }
  }

  isSyncingCatalog = true;
  await browser.alarms.clear(CLOSE_TAB_ALARM).catch(() => {});
  await updateBadge(await getRuntimeState());

  try {
    let targetTabId = tabId;
    let targetIsManaged = Boolean(targetTabId && targetTabId === managedTabId);
    if (!targetTabId) {
      const target = await ensureCalculatorTabForLookup();
      targetTabId = target.tabId;
      targetIsManaged = target.isManaged;
      await saveRuntimeState({ tabOpen: true });
    }

    const readFromTab = async (tid) => {
      for (let attempt = 0; attempt < 2; attempt++) {
        const resp = await browser.tabs
          .sendMessage(tid, { type: "GET_CATALOG" })
          .catch(() => null);
        if (resp && resp.ok && Array.isArray(resp.items) && resp.items.length > 0) {
          return resp;
        }
        if (attempt === 0) {
          await new Promise((resolve) => setTimeout(resolve, 1500));
        }
      }
      return null;
    };

    let catalogResp = await readFromTab(targetTabId);

    // If an already-open tab still holds an older IndexedDB version than liveVersion,
    // refresh a managed tab or open a silent fresh tab (never reload a user's active tab!)
    if (
      liveVersion &&
      catalogResp &&
      catalogResp.version &&
      String(catalogResp.version) !== String(liveVersion)
    ) {
      if (targetIsManaged) {
        await browser.tabs.reload(targetTabId).catch(() => {});
        await waitForContentReady(targetTabId, 20000);
        const refreshed = await readFromTab(targetTabId);
        if (refreshed) catalogResp = refreshed;
      } else {
        const created = await browser.tabs.create({ url: CALCULATOR_URL, active: false });
        managedTabId = created.id;
        await waitForContentReady(managedTabId, 20000);
        const fresh = await readFromTab(managedTabId);
        if (fresh) catalogResp = fresh;
      }
    }

    if (!catalogResp || !catalogResp.ok || !Array.isArray(catalogResp.items) || catalogResp.items.length === 0) {
      return {
        ok: false,
        error: (catalogResp && catalogResp.error) || "Could not read Elvebredd IndexedDB catalog."
      };
    }

    const syncResp = await apiFetch(settings, "/api/catalog/sync", {
      method: "POST",
      timeoutMs: 30000,
      body: {
        client_id: settings.clientId,
        extension_version: EXT_VERSION,
        version: catalogResp.version,
        key: catalogResp.key,
        count: catalogResp.count,
        items: catalogResp.items
      }
    });

    const syncedVersion = syncResp.version ? String(syncResp.version) : catalogResp.version;
    lastServerCatalogVersion = syncedVersion;
    await setLastVersionCheckAt();

    await saveRuntimeState({
      connected: true,
      catalogVersion: syncedVersion,
      catalogKey: syncResp.catalog_key || catalogResp.key || null,
      catalogCount: syncResp.items_received || catalogResp.items.length,
      catalogEntries: syncResp.entries_upserted || 0,
      catalogSyncedAt: syncResp.synced_at || new Date().toISOString(),
      error: null
    });
    await appendLog([
      {
        isCatalogSync: true,
        item: "Full Catalog Sync",
        variant: syncedVersion ? `v${syncedVersion}` : "all",
        potions: `${syncResp.items_received || catalogResp.items.length} items`,
        entries_upserted: syncResp.entries_upserted || 0,
        status: "ok"
      }
    ]);
    return { ok: true, ...syncResp };
  } catch (err) {
    const msg =
      err && err.status === 401
        ? "Invalid token (401)"
        : err instanceof Error
          ? err.message
          : String(err);
    return { ok: false, error: msg };
  } finally {
    isSyncingCatalog = false;
    await updateBadge(await getRuntimeState());
    scheduleManagedTabClose(await getSettings());
  }
}

// --- Self-Test (Frost Dragon Normal FR) ---

async function runSelfTestLookup() {
  if (isLookingUp) {
    return { ok: false, error: "A lookup is already running." };
  }
  isLookingUp = true;
  await browser.alarms.clear(CLOSE_TAB_ALARM).catch(() => {});
  await updateBadge(await getRuntimeState());

  try {
    const { tabId } = await ensureCalculatorTabForLookup();
    await saveRuntimeState({ tabOpen: true });
    const resp = await browser.tabs.sendMessage(tabId, {
      type: "RUN_LOOKUPS",
      ignorePause: true,
      jobs: [
        {
          item_key: "frost_dragon|Normal|FR",
          item: "Frost Dragon",
          variant: "Normal",
          potions: "FR"
        }
      ]
    });
    const first = resp && Array.isArray(resp.results) ? resp.results[0] : null;
    if (!first || first.status !== "ok") {
      return {
        ok: false,
        error: (first && first.error) || (resp && resp.error) || "Self-test failed"
      };
    }
    await appendLog([{ ...first, isSelfTest: true }]);
    return { ok: true, result: first };
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) };
  } finally {
    isLookingUp = false;
    await updateBadge(await getRuntimeState());
    scheduleManagedTabClose(await getSettings());
  }
}

// --- Lifecycle & Listeners ---

async function ensureWatchdog() {
  const existing = await browser.alarms.get(WATCHDOG_ALARM);
  if (!existing) {
    await browser.alarms.create(WATCHDOG_ALARM, { periodInMinutes: 1.0 });
  }
}

browser.runtime.onInstalled.addListener(async () => {
  await ensureWatchdog();
  await connectWebSocket({ force: true });
});

browser.runtime.onStartup.addListener(async () => {
  await ensureWatchdog();
  await connectWebSocket({ force: true });
});

browser.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === WATCHDOG_ALARM) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      sendWsJson({ type: "ping" });
      if (await shouldCheckCatalogVersion()) {
        syncCatalogToServer({ force: false }).catch(() => {});
      }
    } else {
      await connectWebSocket({ force: false });
    }
  } else if (alarm.name === CLOSE_TAB_ALARM) {
    await maybeCloseManagedTab();
  }
});

browser.tabs.onRemoved.addListener(async (tabId) => {
  if (tabId === managedTabId) {
    managedTabId = null;
  }
  const tabs = await findCalculatorTabs().catch(() => []);
  await saveRuntimeState({ tabOpen: tabs.length > 0 });
  sendWsState();
});

browser.runtime.onMessage.addListener((msg, sender) => {
  if (!msg || typeof msg !== "object") return undefined;

  if (msg.type === "GET_STATE") {
    return getRuntimeState();
  }

  if (msg.type === "TOGGLE_PAUSE") {
    return (async () => {
      const settings = await getSettings();
      const nextPaused = !settings.paused;
      await browser.storage.local.set({ paused: nextPaused });
      const st = await saveRuntimeState({ paused: nextPaused });
      await sendWsState();
      if (!nextPaused && pendingJobQueue.length > 0) {
        handlePushedJobs([]);
      }
      return { ok: true, paused: nextPaused, state: st };
    })();
  }

  if (msg.type === "LOOKUP_PROGRESS") {
    const itemKeys = Array.isArray(msg.item_keys) ? msg.item_keys.filter(Boolean) : [];
    if (itemKeys.length > 0) {
      getSettings()
        .then((s) =>
          sendWsJson({
            type: "progress",
            client_id: s.clientId,
            item_keys: itemKeys
          })
        )
        .catch(() => {});
    }
    return Promise.resolve({ ok: true });
  }

  if (msg.type === "SAVE_SETTINGS") {
    return (async () => {
      const incomingUrl =
        typeof msg.endpointUrl === "string" ? msg.endpointUrl.trim().replace(/\/+$/, "") : "";
      const incomingToken = typeof msg.token === "string" ? msg.token.trim() : "";

      // Never overwrite stored credentials with empty strings (e.g., pre-hydrate clicks)
      if (!incomingUrl || !incomingToken) {
        const cur = await getRuntimeState();
        return {
          ok: false,
          state: { ...cur, error: "Endpoint URL and token cannot be empty." }
        };
      }

      const existing = await getSettings();
      const patch = {
        endpointUrl: incomingUrl,
        token: incomingToken,
        clientId: existing.clientId
      };
      if (typeof msg.autoCloseTab === "boolean") {
        patch.autoCloseTab = msg.autoCloseTab;
      } else {
        patch.autoCloseTab = existing.autoCloseTab;
      }

      await browser.storage.local.set(patch);
      await writeSyncBackup(patch);
      await ensureWatchdog();
      const st = await checkNowAndClaim();
      return { ok: true, state: st };
    })();
  }

  if (msg.type === "CHECK_NOW") {
    return checkNowAndClaim().then((state) => ({ ok: true, state }));
  }

  if (msg.type === "OPEN_CALCULATOR") {
    return (async () => {
      const tabs = await findCalculatorTabs();
      if (tabs.length > 0 && tabs[0].id) {
        if (tabs[0].id === managedTabId) managedTabId = null; // user took ownership
        await browser.tabs.update(tabs[0].id, { active: true });
        if (tabs[0].windowId) {
          await browser.windows.update(tabs[0].windowId, { focused: true });
        }
      } else {
        await browser.tabs.create({ url: CALCULATOR_URL, active: true });
      }
      return { ok: true };
    })();
  }

  if (msg.type === "RUN_SELF_TEST") {
    return runSelfTestLookup();
  }

  if (msg.type === "SYNC_CATALOG") {
    return syncCatalogToServer({ force: true });
  }

  if (msg.type === "CATALOG_AVAILABLE") {
    const ver = msg.version ? String(msg.version) : null;
    if (ver && ws && ws.readyState === WebSocket.OPEN && ver !== lastServerCatalogVersion) {
      const senderTabId = sender && sender.tab && sender.tab.id ? sender.tab.id : null;
      syncCatalogToServer({ force: false, tabId: senderTabId, knownVersion: ver }).catch(() => {});
    }
    return Promise.resolve({ ok: true });
  }

  return undefined;
});

// Wake up immediately when Firefox loads the background script
ensureWatchdog().then(() => connectWebSocket({ force: false }));
