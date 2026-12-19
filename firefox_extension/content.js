(() => {
  if (window.__ELVEBREDD_FIREFOX_BRIDGE_LOADED__) {
    return;
  }
  window.__ELVEBREDD_FIREFOX_BRIDGE_LOADED__ = true;

  const ALIASES = {
    "ride pot": "Ride A Pet Potion Forever",
    "ride potion": "Ride A Pet Potion Forever",
    "r pot": "Ride A Pet Potion Forever",
    "r potion": "Ride A Pet Potion Forever",
    "ride-a-pet-potion": "Ride A Pet Potion Forever",
    "ride a pet potion": "Ride A Pet Potion Forever",
    "fly pot": "Fly A Pet Potion Forever",
    "fly potion": "Fly A Pet Potion Forever",
    "f pot": "Fly A Pet Potion Forever",
    "f potion": "Fly A Pet Potion Forever",
    "fly-a-pet-potion": "Fly A Pet Potion Forever",
    "fly a pet potion": "Fly A Pet Potion Forever"
  };

  const MAX_CHUNK_SIZE = 8;

  let isRunningBatch = false;
  let isPaused = false;
  let lastBridgeState = {
    connected: false,
    paused: false,
    pendingCount: 0,
    error: null
  };

  // --- Throttle-proof DOM Waiting (MutationObserver) ---

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function waitForDom(predicate, timeoutMs = 4000, root = null) {
    try {
      const immediate = predicate();
      if (immediate) return Promise.resolve(immediate);
    } catch (_) {}

    return new Promise((resolve) => {
      let settled = false;
      const finish = (value) => {
        if (settled) return;
        settled = true;
        observer.disconnect();
        clearTimeout(timer);
        resolve(value);
      };

      const observer = new MutationObserver(() => {
        try {
          const val = predicate();
          if (val) finish(val);
        } catch (_) {}
      });

      const target = root || document.body || document.documentElement;
      observer.observe(target, {
        childList: true,
        subtree: true,
        attributes: true,
        characterData: true
      });

      const timer = setTimeout(() => {
        try {
          finish(predicate() || null);
        } catch (_) {
          finish(null);
        }
      }, timeoutMs);
    });
  }

  function normalizeText(str) {
    return String(str || "")
      .toLowerCase()
      .replace(/[^a-z0-9]/g, "");
  }

  function canonicalQuery(rawName) {
    const cleaned = String(rawName || "").trim();
    return ALIASES[cleaned.toLowerCase()] || cleaned;
  }

  function isVisible(el) {
    if (!el || !el.isConnected) return false;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden" || style.opacity === "0") {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  function setInputValue(input, value) {
    const proto = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value");
    if (proto && typeof proto.set === "function") {
      proto.set.call(input, value);
    } else {
      input.value = value;
    }
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function parseNumericValue(raw) {
    if (raw === null || raw === undefined) return null;
    const cleaned = String(raw).trim().replace(/,/g, "");
    if (!/^\d+(?:\.\d+)?$/.test(cleaned)) return null;
    const num = Number(cleaned);
    return Number.isFinite(num) && num >= 0 ? num : null;
  }

  function readYourOfferValue() {
    const el = document.querySelector("#calculatorYourOfferValue");
    return el ? parseNumericValue(el.textContent) : null;
  }

  function getOfferButtons() {
    return Array.from(document.querySelectorAll("button[data-value][data-name]"));
  }

  // --- Verified Elvebredd DOM Controls ---

  async function ensureSharkMode() {
    const findShark = () =>
      document.querySelector('[role="group"][aria-label="Value type"] button[data-option-index="0"]') ||
      document.querySelector('button[data-option-index="0"]') ||
      Array.from(document.querySelectorAll("button")).find(
        (b) => (b.textContent || "").trim().toLowerCase() === "shark"
      );

    const sharkBtn = await waitForDom(findShark, 6000);
    if (!sharkBtn) {
      throw new Error("Could not locate Shark/Frost toggle on Elvebredd calculator.");
    }
    if (sharkBtn.getAttribute("aria-pressed") !== "true") {
      sharkBtn.click();
      await waitForDom(() => sharkBtn.getAttribute("aria-pressed") === "true", 2000, sharkBtn);
    }
  }

  function findAddPetsButton() {
    const icon = document.querySelector('[aria-label="Add Pets Button"]');
    if (icon) {
      const btn = icon.closest("button");
      if (btn && isVisible(btn)) return btn;
    }
    return (
      Array.from(document.querySelectorAll("button")).find(
        (b) =>
          isVisible(b) &&
          ((b.getAttribute("aria-label") || "").toLowerCase() === "add pets button" ||
            b.querySelector('[aria-label="Add Pets Button"]'))
      ) || null
    );
  }

  function findSearchInput() {
    const input = document.querySelector('input[type="search"][name="pets-menu-search"]');
    return input && isVisible(input) ? input : null;
  }

  async function openPetsModal() {
    let input = findSearchInput();
    if (input) return input;

    const addBtn = await waitForDom(() => findAddPetsButton(), 6000);
    if (!addBtn) {
      throw new Error("Could not find 'Add Pets Button' on Elvebredd calculator.");
    }
    addBtn.click();

    input = await waitForDom(() => findSearchInput(), 5000);
    if (!input) {
      throw new Error("Add Pets picker modal did not open.");
    }
    return input;
  }

  async function closePetsModal() {
    if (!findSearchInput()) return;
    const closeIcon = document.querySelector('[aria-label="Close PetsMenu"]');
    if (closeIcon) {
      const clickable = closeIcon.parentElement || closeIcon;
      clickable.click();
      const closed = await waitForDom(() => !findSearchInput(), 2000);
      if (closed) return;
      closeIcon.click();
      await waitForDom(() => !findSearchInput(), 1500);
    }
  }

  async function setAttributeToggle(attr, desired) {
    const el = document.querySelector(`div[data-attribute="${attr}"]`);
    if (!el || !isVisible(el)) return false;
    const isSelected = el.getAttribute("data-selected") === "true";
    if (isSelected !== desired) {
      el.click();
      await waitForDom(
        () => (el.getAttribute("data-selected") === "true") === desired,
        1500,
        el
      );
    }
    return true;
  }

  async function applyModifiers(variant, potions) {
    const normVar = String(variant || "Normal").trim().toUpperCase();
    const variantAttr =
      normVar === "N" || normVar === "NEON"
        ? "N"
        : normVar === "M" || normVar === "MEGA"
          ? "M"
          : "D";

    const normPot = String(potions || "NP").trim().toUpperCase();
    const wantF = normPot === "F" || normPot === "FR" || normPot === "RF";
    const wantR = normPot === "R" || normPot === "FR" || normPot === "RF";

    await setAttributeToggle(variantAttr, true);
    await setAttributeToggle("F", wantF);
    await setAttributeToggle("R", wantR);
  }

  function findBestMatchingTile(targetName) {
    const targetLower = targetName.trim().toLowerCase();
    const targetNorm = normalizeText(targetName);
    const grid = document.querySelector('div[role="grid"]') || document;
    const tiles = Array.from(grid.querySelectorAll("div.pet")).filter((t) => isVisible(t));

    const candidates = [];
    for (const tile of tiles) {
      const img = tile.querySelector("img[alt]");
      if (!img) continue;
      const alt = (img.getAttribute("alt") || "").trim();
      if (!alt) continue;
      const dataType = (tile.getAttribute("data-type") || "").trim().toLowerCase();
      candidates.push({
        tile,
        alt,
        altLower: alt.toLowerCase(),
        altNorm: normalizeText(alt),
        isPet: dataType === "pets"
      });
    }

    return (
      candidates.find((c) => c.altLower === targetLower && c.isPet) ||
      candidates.find((c) => c.altLower === targetLower) ||
      candidates.find((c) => c.altNorm === targetNorm && c.isPet) ||
      candidates.find((c) => c.altNorm === targetNorm) ||
      null
    );
  }

  // --- Single-Modal Batched Lookup Runner ---

  async function runChunkInOneModal(jobs, { ignorePause = false } = {}) {
    const results = [];
    const addedButtons = [];

    try {
      await ensureSharkMode();
      const searchInput = await openPetsModal();

      for (let i = 0; i < jobs.length; i++) {
        if (isPaused && !ignorePause) break;

        const job = jobs[i];
        const query = canonicalQuery(job.item);
        renderPill(
          `Looking up ${job.item} (${job.variant} ${job.potions}) [${i + 1}/${jobs.length}]...`,
          "busy"
        );

        try {
          const beforeButtons = new Set(getOfferButtons());
          const beforeTotal = readYourOfferValue();

          await applyModifiers(job.variant, job.potions);

          setInputValue(searchInput, "");
          setInputValue(searchInput, query);

          const gridRoot = document.querySelector('div[role="grid"]') || document.body;
          const match = await waitForDom(() => findBestMatchingTile(query), 3500, gridRoot);
          if (!match) {
            results.push({
              item_key: job.item_key,
              item: job.item,
              variant: job.variant,
              potions: job.potions,
              status: "error",
              error: `Item '${query}' not found in Elvebredd search results`
            });
            continue;
          }

          match.tile.click();

          const outcome = await waitForDom(() => {
            const newBtn = getOfferButtons().find((b) => !beforeButtons.has(b));
            const afterTotal = readYourOfferValue();
            if (newBtn) {
              return { newBtn, afterTotal };
            }
            if (beforeTotal !== null && afterTotal !== null && afterTotal !== beforeTotal) {
              return { newBtn: null, afterTotal };
            }
            return null;
          }, 3500);

          if (!outcome) {
            results.push({
              item_key: job.item_key,
              item: job.item,
              variant: job.variant,
              potions: job.potions,
              status: "error",
              error: `Clicked '${match.alt}' but calculator offer value did not update`
            });
            continue;
          }

          if (outcome.newBtn) {
            addedButtons.push(outcome.newBtn);
          }

          const tileAttrVal = outcome.newBtn
            ? parseNumericValue(outcome.newBtn.getAttribute("data-value"))
            : null;
          const settledTotal = readYourOfferValue();
          const delta =
            beforeTotal !== null && settledTotal !== null && settledTotal >= beforeTotal
              ? Math.round((settledTotal - beforeTotal) * 10000) / 10000
              : null;

          let sharkValue = null;
          if (tileAttrVal !== null) {
            sharkValue = tileAttrVal;
          } else if (delta !== null) {
            sharkValue = delta;
          } else if (outcome.afterTotal !== null && beforeTotal === 0) {
            sharkValue = outcome.afterTotal;
          }

          if (sharkValue === null) {
            results.push({
              item_key: job.item_key,
              item: job.item,
              variant: job.variant,
              potions: job.potions,
              status: "error",
              error: "Could not parse numeric Shark value from calculator"
            });
            continue;
          }

          results.push({
            item_key: job.item_key,
            item: job.item,
            variant: job.variant,
            potions: job.potions,
            shark_value: sharkValue,
            matched_name: match.alt,
            status: "ok"
          });

          if (i < jobs.length - 1) {
            await sleep(220);
          }
        } catch (err) {
          results.push({
            item_key: job.item_key,
            item: job.item,
            variant: job.variant,
            potions: job.potions,
            status: "error",
            error: err instanceof Error ? err.message : String(err)
          });
        }
      }
    } finally {
      try {
        await closePetsModal();
      } catch (_) {}

      // Cleanly remove all added items in reverse order so Your Offer resets back to 0
      for (let idx = addedButtons.length - 1; idx >= 0; idx--) {
        const btn = addedButtons[idx];
        if (btn && btn.isConnected) {
          try {
            btn.click();
          } catch (_) {}
        }
      }
      if (addedButtons.length > 0) {
        await waitForDom(() => addedButtons.every((b) => !b.isConnected), 2000);
      }
    }

    return results;
  }

  async function runLookupsBatched(jobs, { ignorePause = false } = {}) {
    const allResults = [];
    for (let offset = 0; offset < jobs.length; offset += MAX_CHUNK_SIZE) {
      if (isPaused && !ignorePause) break;
      const chunk = jobs.slice(offset, offset + MAX_CHUNK_SIZE);
      const chunkResults = await runChunkInOneModal(chunk, { ignorePause });
      allResults.push(...chunkResults);
    }
    return allResults;
  }

  // --- Minimal Shadow DOM Status Pill ---

  let pillDotEl = null;
  let pillLabelEl = null;
  let pillToggleBtn = null;

  function ensureStatusPill() {
    if (document.getElementById("elvebredd-bridge-pill-host")) return;
    const host = document.createElement("div");
    host.id = "elvebredd-bridge-pill-host";
    host.style.position = "fixed";
    host.style.right = "16px";
    host.style.bottom = "16px";
    host.style.zIndex = "2147483647";
    host.style.fontFamily = "system-ui, -apple-system, Segoe UI, sans-serif";

    const shadow = host.attachShadow({ mode: "open" });
    shadow.innerHTML = `
      <style>
        .pill {
          display: flex;
          align-items: center;
          gap: 8px;
          padding: 6px 11px;
          border-radius: 999px;
          background: rgba(15, 23, 42, 0.9);
          color: #f8fafc;
          border: 1px solid rgba(148, 163, 184, 0.35);
          box-shadow: 0 4px 16px rgba(0, 0, 0, 0.35);
          font-size: 12px;
          line-height: 1.2;
          user-select: none;
        }
        .dot {
          width: 8px;
          height: 8px;
          border-radius: 50%;
          background: #94a3b8;
          flex-shrink: 0;
        }
        .dot.ready { background: #34d399; }
        .dot.busy { background: #38bdf8; }
        .dot.paused { background: #fbbf24; }
        .dot.offline { background: #f87171; }
        .label {
          max-width: 240px;
          white-space: nowrap;
          overflow: hidden;
          text-overflow: ellipsis;
          font-weight: 500;
        }
        button {
          padding: 2px 8px;
          border-radius: 999px;
          border: 1px solid rgba(148, 163, 184, 0.35);
          background: rgba(51, 65, 85, 0.9);
          color: #e2e8f0;
          font-size: 11px;
          cursor: pointer;
        }
        button:hover { background: rgba(71, 85, 105, 0.95); }
      </style>
      <div class="pill">
        <span class="dot" id="dot"></span>
        <span class="label" id="label">Auditor Bridge: Connecting...</span>
        <button id="toggleBtn" type="button">Pause</button>
      </div>
    `;

    pillDotEl = shadow.getElementById("dot");
    pillLabelEl = shadow.getElementById("label");
    pillToggleBtn = shadow.getElementById("toggleBtn");

    pillToggleBtn.addEventListener("click", async () => {
      try {
        const resp = await browser.runtime.sendMessage({ type: "TOGGLE_PAUSE" });
        if (resp && typeof resp.paused === "boolean") {
          isPaused = resp.paused;
          renderPill();
        }
      } catch (_) {}
    });

    document.documentElement.appendChild(host);
  }

  function renderPill(overrideText = null, overrideMode = null) {
    ensureStatusPill();
    if (!pillDotEl || !pillLabelEl || !pillToggleBtn) return;

    pillToggleBtn.textContent = isPaused ? "Resume" : "Pause";

    if (overrideText) {
      pillDotEl.className = `dot ${overrideMode || "busy"}`;
      pillLabelEl.textContent = overrideText;
      return;
    }
    if (isPaused) {
      pillDotEl.className = "dot paused";
      pillLabelEl.textContent = "Auditor Bridge: Paused";
      return;
    }
    if (lastBridgeState.connected) {
      pillDotEl.className = "dot ready";
      const pending = Number(lastBridgeState.pendingCount || 0);
      pillLabelEl.textContent =
        pending > 0 ? `Auditor Bridge: WS (${pending} queued)` : "Auditor Bridge: WS Ready";
    } else {
      pillDotEl.className = "dot offline";
      pillLabelEl.textContent = lastBridgeState.error
        ? `Bridge: ${lastBridgeState.error}`
        : "Auditor Bridge: Offline";
    }
  }

  // --- Messaging with Firefox Background Script ---

  browser.runtime.onMessage.addListener((msg) => {
    if (!msg || typeof msg !== "object") return undefined;

    if (msg.type === "PING_CONTENT") {
      return Promise.resolve({ ok: true, busy: isRunningBatch, paused: isPaused });
    }

    if (msg.type === "BRIDGE_STATE_UPDATE") {
      lastBridgeState = {
        connected: Boolean(msg.connected),
        paused: Boolean(msg.paused),
        pendingCount: Number(msg.pendingCount || 0),
        error: msg.error || null
      };
      isPaused = Boolean(msg.paused);
      if (!isRunningBatch) renderPill();
      return Promise.resolve({ ok: true });
    }

    if (msg.type === "RUN_LOOKUPS") {
      if (isRunningBatch) {
        return Promise.resolve({ ok: false, error: "Lookup batch already running in this tab" });
      }
      const jobs = Array.isArray(msg.jobs) ? msg.jobs : [];
      isRunningBatch = true;
      return runLookupsBatched(jobs, { ignorePause: Boolean(msg.ignorePause) })
        .then((results) => ({ ok: true, results }))
        .catch((err) => ({
          ok: false,
          error: err instanceof Error ? err.message : String(err),
          results: []
        }))
        .finally(() => {
          isRunningBatch = false;
          renderPill();
        });
    }

    return undefined;
  });

  // Hydrate initial badge state once on load (zero polling intervals!)
  ensureStatusPill();
  browser.runtime
    .sendMessage({ type: "GET_STATE" })
    .then((state) => {
      if (state && typeof state === "object") {
        lastBridgeState = {
          connected: Boolean(state.connected),
          paused: Boolean(state.paused),
          pendingCount: Number(state.pendingCount || 0),
          error: state.error || null
        };
        isPaused = Boolean(state.paused);
      }
      renderPill();
    })
    .catch(() => renderPill());
})();
