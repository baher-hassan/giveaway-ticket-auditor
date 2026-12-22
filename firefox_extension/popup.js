const els = {
  statusBadge: document.getElementById("statusBadge"),
  statusLabel: document.getElementById("statusLabel"),
  permBanner: document.getElementById("permBanner"),
  grantPermBtn: document.getElementById("grantPermBtn"),
  tabState: document.getElementById("tabState"),
  pendingCount: document.getElementById("pendingCount"),
  pausedJobs: document.getElementById("pausedJobs"),
  endpointUrl: document.getElementById("endpointUrl"),
  token: document.getElementById("token"),
  toggleTokenVis: document.getElementById("toggleTokenVis"),
  autoCloseTab: document.getElementById("autoCloseTab"),
  saveBtn: document.getElementById("saveBtn"),
  saveLabel: document.getElementById("saveLabel"),
  pauseBtn: document.getElementById("pauseBtn"),
  pauseIcon: document.getElementById("pauseIcon"),
  pauseLabel: document.getElementById("pauseLabel"),
  openCalcBtn: document.getElementById("openCalcBtn"),
  syncCatalogBtn: document.getElementById("syncCatalogBtn"),
  selfTestBtn: document.getElementById("selfTestBtn"),
  checkNowBtn: document.getElementById("checkNowBtn"),
  clearLogBtn: document.getElementById("clearLogBtn"),
  feedback: document.getElementById("feedback"),
  logList: document.getElementById("logList")
};

function setFeedback(text, kind = "") {
  els.feedback.textContent = text || "";
  els.feedback.className = `feedback ${kind}`.trim();
}

function setPauseIcon(paused) {
  if (!els.pauseIcon) return;
  if (paused) {
    els.pauseIcon.innerHTML = '<path d="M7 5.5 14.5 10 7 14.5Z" />';
  } else {
    els.pauseIcon.innerHTML = '<path d="M7.5 5.5v9" /><path d="M12.5 5.5v9" />';
  }
}

function renderState(state = {}, paused = false) {
  if (els.pauseLabel) {
    els.pauseLabel.textContent = paused ? "Resume" : "Pause";
  } else {
    els.pauseBtn.textContent = paused ? "Resume" : "Pause";
  }
  setPauseIcon(paused);

  els.tabState.textContent = state.tabOpen ? "Active" : "Idle";
  els.tabState.title = state.tabOpen
    ? "Background calculator tab is currently open"
    : "Background calculator tab is closed (0 RAM)";
  els.pendingCount.textContent = String(Number(state.pendingCount || 0));
  els.pausedJobs.textContent = String(Number(state.pricePendingJobs || 0));

  let label = "Offline";
  let badgeClass = "badge offline";
  if (paused) {
    label = "Paused";
    badgeClass = "badge paused";
  } else if (state.connected) {
    label = "WS Ready";
    badgeClass = "badge ready";
  }

  if (els.statusLabel) {
    els.statusLabel.textContent = label;
  } else {
    els.statusBadge.textContent = label;
  }
  els.statusBadge.className = badgeClass;
}

function renderLog(entries = []) {
  els.logList.innerHTML = "";
  if (!entries.length) {
    const li = document.createElement("li");
    li.className = "empty";
    li.textContent = "No lookups yet. Run Test Frost or Sync All to verify.";
    els.logList.appendChild(li);
    return;
  }

  for (const item of entries.slice(0, 12)) {
    const li = document.createElement("li");
    const nameSpan = document.createElement("span");
    nameSpan.className = "log-name";
    const prefix = item.isSelfTest ? "[Test] " : "";
    const matchedSuffix =
      item.matched_name && item.matched_name.toLowerCase() !== String(item.item || "").toLowerCase()
        ? ` → ${item.matched_name}`
        : "";
    nameSpan.textContent = `${prefix}${item.item} (${item.variant} ${item.potions})`;
    nameSpan.title = item.error
      ? `${nameSpan.textContent} — ${item.error}`
      : `${nameSpan.textContent}${matchedSuffix}`;

    const valSpan = document.createElement("span");
    if (item.isCatalogSync && item.status === "ok") {
      valSpan.className = "log-val";
      valSpan.textContent = `${Number(item.entries_upserted || 0).toLocaleString()} vals`;
    } else if (item.status === "ok") {
      valSpan.className = "log-val";
      valSpan.textContent = `${item.shark_value} Shark`;
      if (matchedSuffix) valSpan.title = `Matched:${matchedSuffix}`;
    } else if (item.status === "ambiguous") {
      valSpan.className = "log-val";
      valSpan.textContent = "Disambiguating…";
      valSpan.title = "Sent top Elvebredd candidates to VPS Gemini for context match";
    } else {
      valSpan.className = "log-err";
      valSpan.textContent = "Error";
      valSpan.title = item.error || "Lookup failed";
    }

    li.appendChild(nameSpan);
    li.appendChild(valSpan);
    els.logList.appendChild(li);
  }
}

async function checkHostPermissions() {
  try {
    const hasElvebredd = await browser.permissions.contains({
      origins: ["https://elvebredd.com/*"]
    });
    els.permBanner.classList.toggle("hidden", hasElvebredd);
  } catch (_) {
    els.permBanner.classList.add("hidden");
  }
}

async function hydrate() {
  els.endpointUrl.disabled = true;
  els.token.disabled = true;
  els.saveBtn.disabled = true;
  try {
    await checkHostPermissions();
    const stored = await browser.storage.local.get([
      "endpointUrl",
      "token",
      "paused",
      "autoCloseTab",
      "runtimeState",
      "recentLog"
    ]);

    let endpointUrl = String(stored.endpointUrl || "").trim();
    let token = String(stored.token || "").trim();
    let autoCloseTab = stored.autoCloseTab;

    // Auto-restore from browser.storage.sync backup if storage.local was cleared
    if (!token || !endpointUrl) {
      try {
        if (browser.storage && browser.storage.sync) {
          const synced = await browser.storage.sync.get(["endpointUrl", "token", "autoCloseTab", "clientId"]);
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
          if (typeof synced.clientId === "string" && synced.clientId.trim()) {
            recoverPatch.clientId = synced.clientId.trim();
          }
          if (Object.keys(recoverPatch).length > 0) {
            await browser.storage.local.set(recoverPatch);
          }
        }
      } catch (_) {}
    }

    els.endpointUrl.value = endpointUrl || "http://127.0.0.1:8765";
    els.token.value = token;
    els.autoCloseTab.checked = autoCloseTab !== false;

    renderState(stored.runtimeState || {}, Boolean(stored.paused));
    renderLog(Array.isArray(stored.recentLog) ? stored.recentLog : []);

    if (stored.runtimeState && stored.runtimeState.error) {
      setFeedback(stored.runtimeState.error, "err");
    }
  } finally {
    els.endpointUrl.disabled = false;
    els.token.disabled = false;
    els.saveBtn.disabled = false;
  }
}

els.grantPermBtn.addEventListener("click", async () => {
  try {
    const origins = ["https://elvebredd.com/*", "http://*/*", "https://*/*"];
    const granted = await browser.permissions.request({ origins });
    if (granted) {
      els.permBanner.classList.add("hidden");
      setFeedback("Permissions granted.", "ok");
    }
  } catch (err) {
    setFeedback(err instanceof Error ? err.message : String(err), "err");
  }
});

els.toggleTokenVis.addEventListener("click", () => {
  const showing = els.token.type === "text";
  const nextShowing = !showing;
  els.token.type = nextShowing ? "text" : "password";
  els.toggleTokenVis.textContent = nextShowing ? "Hide" : "Show";
  els.toggleTokenVis.setAttribute("aria-pressed", String(nextShowing));
  els.toggleTokenVis.setAttribute(
    "aria-label",
    nextShowing ? "Hide bearer token" : "Show bearer token"
  );
});

els.saveBtn.addEventListener("click", async () => {
  const endpointUrl = els.endpointUrl.value.trim();
  const token = els.token.value.trim();
  if (!endpointUrl || !token) {
    setFeedback("Enter both Bridge Endpoint URL and Bearer Token.", "err");
    return;
  }
  els.saveBtn.disabled = true;
  setFeedback("Connecting WebSocket…");
  try {
    const resp = await browser.runtime.sendMessage({
      type: "SAVE_SETTINGS",
      endpointUrl,
      token,
      autoCloseTab: els.autoCloseTab.checked
    });
    const st = (resp && resp.state) || {};
    renderState(st, Boolean(st.paused));
    if (st.connected) {
      setFeedback("Connected. Background auto-tab is ready.", "ok");
    } else {
      setFeedback(st.error || "Could not connect to VPS bridge. Check URL and token.", "err");
    }
  } catch (err) {
    setFeedback(err instanceof Error ? err.message : String(err), "err");
  } finally {
    els.saveBtn.disabled = false;
  }
});

els.pauseBtn.addEventListener("click", async () => {
  const resp = await browser.runtime.sendMessage({ type: "TOGGLE_PAUSE" });
  if (!resp) return;
  renderState(resp.state || {}, Boolean(resp.paused));
  setFeedback(resp.paused ? "Bridge paused." : "Bridge resumed.", "ok");
});

els.openCalcBtn.addEventListener("click", () => {
  browser.runtime.sendMessage({ type: "OPEN_CALCULATOR" });
});

els.syncCatalogBtn.addEventListener("click", async () => {
  els.syncCatalogBtn.disabled = true;
  setFeedback("Reading full Elvebredd catalog from IndexedDB…");
  try {
    const resp = await browser.runtime.sendMessage({ type: "SYNC_CATALOG" });
    const stored = await browser.storage.local.get(["recentLog", "runtimeState"]);
    renderLog(Array.isArray(stored.recentLog) ? stored.recentLog : []);
    if (resp && resp.ok) {
      const ver = resp.version ? `v${resp.version}` : "latest";
      const items = Number(resp.items_received || 0).toLocaleString();
      const vals = Number(resp.entries_upserted || 0).toLocaleString();
      setFeedback(`Synced ${ver}: ${items} items (${vals} values).`, "ok");
    } else {
      setFeedback((resp && resp.error) || "Catalog sync failed. Try opening Elvebredd first.", "err");
    }
  } catch (err) {
    setFeedback(err instanceof Error ? err.message : String(err), "err");
  } finally {
    els.syncCatalogBtn.disabled = false;
  }
});

els.checkNowBtn.addEventListener("click", async () => {
  els.checkNowBtn.disabled = true;
  setFeedback("Syncing with VPS…");
  try {
    const resp = await browser.runtime.sendMessage({ type: "CHECK_NOW" });
    const st = (resp && resp.state) || {};
    renderState(st, Boolean(st.paused));
    const stored = await browser.storage.local.get("recentLog");
    renderLog(Array.isArray(stored.recentLog) ? stored.recentLog : []);
    setFeedback(
      st.connected ? `Synced (${st.pendingCount || 0} pending pets).` : st.error || "Bridge offline. Check your connection and try again.",
      st.connected ? "ok" : "err"
    );
  } finally {
    els.checkNowBtn.disabled = false;
  }
});

els.selfTestBtn.addEventListener("click", async () => {
  els.selfTestBtn.disabled = true;
  setFeedback("Running Frost Dragon (Normal FR) in background tab…");
  try {
    const resp = await browser.runtime.sendMessage({ type: "RUN_SELF_TEST" });
    const stored = await browser.storage.local.get("recentLog");
    renderLog(Array.isArray(stored.recentLog) ? stored.recentLog : []);
    if (resp && resp.ok && resp.result) {
      setFeedback(`Passed: Frost Dragon FR = ${resp.result.shark_value} Shark (auto-closes in 45s).`, "ok");
    } else {
      setFeedback((resp && resp.error) || "Self-test failed. Check host permissions and try again.", "err");
    }
  } catch (err) {
    setFeedback(err instanceof Error ? err.message : String(err), "err");
  } finally {
    els.selfTestBtn.disabled = false;
  }
});

els.clearLogBtn.addEventListener("click", async () => {
  await browser.storage.local.set({ recentLog: [] });
  renderLog([]);
});

hydrate();
