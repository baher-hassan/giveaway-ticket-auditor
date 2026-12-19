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
    "rp": "Ride A Pet Potion Forever",
    "ride-a-pet-potion": "Ride A Pet Potion Forever",
    "ride a pet potion": "Ride A Pet Potion Forever",
    "fly pot": "Fly A Pet Potion Forever",
    "fly potion": "Fly A Pet Potion Forever",
    "f pot": "Fly A Pet Potion Forever",
    "f potion": "Fly A Pet Potion Forever",
    "fp": "Fly A Pet Potion Forever",
    "fly-a-pet-potion": "Fly A Pet Potion Forever",
    "fly a pet potion": "Fly A Pet Potion Forever",
    "age pot": "Age-Up Potion",
    "age up pot": "Age-Up Potion",
    "age up potion": "Age-Up Potion",
    "ssbd": "Strawberry Shortcake Bat Dragon",
    "ccbd": "Chocolate Chip Bat Dragon",
    "fbd": "Fairy Bat Dragon",
    "kanga": "Kangaroo",
    "uni": "Unicorn",
    "evil uni": "Evil Unicorn",
    "frost uni": "Frost Unicorn",
    "balloon uni": "Balloon Unicorn",
    "arctic rein": "Arctic Reindeer",
    "dalm": "Dalmatian",
    "hedgie": "Hedgehog",
    "flam": "Flamingo",
    "croc": "Crocodile",
    "ele": "Elephant",
    "pep penguin": "Peppermint Penguin",
    "peppermint": "Peppermint Penguin",
    "blazing": "Blazing Lion",
    "king monkey": "Monkey King",
    "shadow": "Shadow Dragon",
    "frost": "Frost Dragon",
    "bat drag": "Bat Dragon",
    "albino": "Albino Monkey",
    "turk": "Turkey",
    "turt": "Turtle",
    "classic trading stand": "Classic Trade Stand",
    "trading stand": "Classic Trade Stand",
    "trade stand": "Classic Trade Stand",
    "lemonade stand": "Lemonade Stand",
    "hotdog stand": "Hotdog Stand",
    "hot dog stand": "Hotdog Stand",
    "magic door": "Magic House Door"
  };

  const NON_PET_KEYWORDS = new Set([
    "stand", "potion", "pot", "egg", "car", "vehicle", "stroller", "toy", "wear",
    "hat", "wings", "door", "sticker", "box", "chest", "food", "grappler",
    "balloon", "plush", "leash", "rattle", "propeller", "scooter", "skateboard",
    "snowboard", "hoverboard", "bike", "bicycle", "motorcycle", "train", "plane",
    "helicopter", "boat", "carriage", "sleigh", "cape", "glasses", "crown",
    "collar", "shoes", "boots", "backpack", "bag", "bow", "scarf", "necklace",
    "certificate", "pass"
  ]);

  const STOPWORDS = new Set([
    "a", "an", "the", "of", "for", "and", "in", "on", "to", "with", "pet", "adopt", "me", "x"
  ]);

  const STEM_MAP = {
    trading: "trade",
    flying: "fly",
    riding: "ride",
    dancing: "dance",
    glowing: "glow",
    golden: "gold",
    flaming: "flame",
    blazing: "blaze",
    sparkling: "sparkle",
    frosted: "frost",
    iced: "ice",
    christmas: "xmas",
    halloween: "spooky",
    potions: "potion",
    stands: "stand",
    eggs: "egg",
    boxes: "box",
    wings: "wing",
    dragons: "dragon",
    unicorns: "unicorn",
    monkeys: "monkey",
    penguins: "penguin",
    bears: "bear",
    foxes: "fox",
    cats: "cat",
    dogs: "dog",
    bats: "bat",
    cows: "cow",
    turtles: "turtle",
    kangaroos: "kangaroo"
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

  function stripLeadingQty(str) {
    return String(str || "").trim().replace(/^\d+\s*x\s+/i, "");
  }

  function tokenize(str) {
    return (stripLeadingQty(str).toLowerCase().match(/[a-z0-9]+/g) || []);
  }

  function stemToken(tok) {
    const t = String(tok || "").toLowerCase().trim();
    if (!t) return "";
    if (STEM_MAP[t]) return STEM_MAP[t];
    if (t.length > 5 && t.endsWith("ing")) return t.slice(0, -3);
    if (t.length > 4 && t.endsWith("ies")) return `${t.slice(0, -3)}y`;
    if (t.length > 4 && t.endsWith("es") && !/(ses|xes|zes)$/.test(t)) return t.slice(0, -2);
    if (t.length > 3 && t.endsWith("s") && !t.endsWith("ss")) return t.slice(0, -1);
    return t;
  }

  function tokenizeStemmed(str) {
    return tokenize(str).map(stemToken).filter(Boolean);
  }

  function resolveAlias(rawName) {
    const cleaned = stripLeadingQty(rawName).toLowerCase();
    if (ALIASES[cleaned]) return ALIASES[cleaned];
    const slug = tokenize(rawName).join(" ");
    if (ALIASES[slug]) return ALIASES[slug];
    return null;
  }

  function canonicalQuery(rawName) {
    return resolveAlias(rawName) || stripLeadingQty(rawName);
  }

  function levenshtein(a, b) {
    if (a === b) return 0;
    if (!a.length) return b.length;
    if (!b.length) return a.length;
    let s1 = a;
    let s2 = b;
    if (s1.length < s2.length) {
      s1 = b;
      s2 = a;
    }
    let prev = Array.from({ length: s2.length + 1 }, (_, i) => i);
    for (let i = 1; i <= s1.length; i++) {
      const curr = [i];
      for (let j = 1; j <= s2.length; j++) {
        const cost = s1[i - 1] === s2[j - 1] ? 0 : 1;
        curr.push(Math.min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost));
      }
      prev = curr;
    }
    return prev[s2.length];
  }

  function charSimilarity(a, b) {
    const na = normalizeText(a);
    const nb = normalizeText(b);
    if (!na || !nb) return 0;
    if (na === nb) return 1;
    const maxLen = Math.max(na.length, nb.length);
    return Math.max(0, 1 - levenshtein(na, nb) / maxLen);
  }

  function tokenSimilarity(query, candidate) {
    const qToks = tokenizeStemmed(query).filter((t) => !STOPWORDS.has(t));
    const cToks = tokenizeStemmed(candidate).filter((t) => !STOPWORDS.has(t));
    if (!qToks.length || !cToks.length) return charSimilarity(query, candidate);

    let matchedQ = 0;
    const usedC = new Set();
    for (const qt of qToks) {
      let bestSim = 0;
      let bestIdx = -1;
      for (let idx = 0; idx < cToks.length; idx++) {
        if (usedC.has(idx)) continue;
        const ct = cToks[idx];
        let sim = 0;
        if (qt === ct) {
          sim = 1;
        } else if ((qt.length >= 4 && ct.startsWith(qt)) || (ct.length >= 4 && qt.startsWith(ct))) {
          sim = Math.max(Math.min(qt.length, ct.length) / Math.max(qt.length, ct.length), 0.85);
        } else {
          sim = charSimilarity(qt, ct);
        }
        if (sim > bestSim) {
          bestSim = sim;
          bestIdx = idx;
        }
      }
      if (bestIdx >= 0 && bestSim >= 0.72) {
        matchedQ += bestSim;
        usedC.add(bestIdx);
      }
    }

    const precision = matchedQ / cToks.length;
    const recall = matchedQ / qToks.length;
    if (precision + recall === 0) return 0;
    return (2 * precision * recall) / (precision + recall);
  }

  function queryPrefersPets(query) {
    const toks = [...tokenize(query), ...tokenizeStemmed(query)];
    return !toks.some((t) => NON_PET_KEYWORDS.has(t));
  }

  function buildSearchQueries(job, maxQueries = 6) {
    if (job && job.exact_target && String(job.exact_target).trim()) {
      return [String(job.exact_target).trim()];
    }
    const rawName = String((job && job.item) || "").trim();
    const hints = Array.isArray(job && job.search_hints) ? job.search_hints : [];
    const queries = [];
    const seen = new Set();
    const push = (q) => {
      const cleaned = stripLeadingQty(q).replace(/\s+/g, " ").trim();
      if (!cleaned || cleaned.length < 2) return;
      const key = cleaned.toLowerCase();
      if (!seen.has(key)) {
        seen.add(key);
        queries.push(cleaned);
      }
    };

    const alias = resolveAlias(rawName);
    if (alias) push(alias);
    push(rawName);
    for (const h of hints) {
      if (typeof h === "string") push(h);
    }

    const stemmed = tokenizeStemmed(rawName);
    if (stemmed.length) push(stemmed.join(" "));

    const contentStemmed = stemmed.filter((t) => !STOPWORDS.has(t));
    if (contentStemmed.length >= 3) {
      push(`${contentStemmed[contentStemmed.length - 2]} ${contentStemmed[contentStemmed.length - 1]}`);
      push(`${contentStemmed[0]} ${contentStemmed[contentStemmed.length - 1]}`);
      push(`${contentStemmed[0]} ${contentStemmed[1]}`);
    }

    const distinctive = Array.from(new Set(contentStemmed.filter((t) => t.length >= 4))).sort(
      (a, b) => b.length - a.length || contentStemmed.indexOf(a) - contentStemmed.indexOf(b)
    );
    for (const tok of distinctive) {
      push(tok);
    }

    return queries.slice(0, Math.max(1, maxQueries));
  }

  function scoreSingleCandidate(query, candidateName, dataType = "", searchHints = []) {
    const refs = [query, ...(Array.isArray(searchHints) ? searchHints : [])];
    const alias = resolveAlias(query);
    if (alias) refs.unshift(alias);

    const candLower = String(candidateName || "").trim().toLowerCase();
    const candCompact = normalizeText(candidateName);
    const candStemmed = tokenizeStemmed(candidateName).join(" ");

    let best = 0;
    for (const ref of refs) {
      const refClean = stripLeadingQty(ref);
      if (!refClean) continue;
      if (candLower === refClean.toLowerCase() || (candCompact && candCompact === normalizeText(refClean))) {
        best = 1.0;
        break;
      }
      const refStemmed = tokenizeStemmed(refClean).join(" ");
      if (refStemmed && refStemmed === candStemmed) {
        best = Math.max(best, 0.96);
        continue;
      }

      const tokSim = tokenSimilarity(refClean, candidateName);
      const chSim = charSimilarity(refClean, candidateName);
      let combined = 0.68 * tokSim + 0.32 * chSim;

      const refCompact = normalizeText(refClean);
      const initials = tokenize(candidateName).map((t) => t[0]).join("");
      if (refCompact.length >= 3 && refCompact === initials) {
        combined = Math.max(combined, 0.92);
      }
      best = Math.max(best, combined);
    }

    if (String(dataType || "").toLowerCase() === "pets" && queryPrefersPets(query) && best >= 0.4 && best < 0.99) {
      best = Math.min(0.99, best + 0.02);
    }
    return Math.round(Math.min(1, Math.max(0, best)) * 10000) / 10000;
  }

  function evaluateCandidates(query, rawCandidates, searchHints = [], exactTarget = null, topK = 12) {
    const deduped = new Map();
    const effectiveQuery = exactTarget || query;
    const preferPets = queryPrefersPets(effectiveQuery);

    for (const entry of rawCandidates) {
      const alt = String(entry.alt || entry.name || "").trim();
      if (!alt) continue;
      const dataType = String(entry.dataType || entry.data_type || "").trim().toLowerCase();
      const score = exactTarget
        ? scoreSingleCandidate(exactTarget, alt, dataType, [])
        : scoreSingleCandidate(query, alt, dataType, searchHints);
      const key = `${alt.toLowerCase()}|${dataType}`;
      const prev = deduped.get(key);
      if (!prev || score > prev.score) {
        deduped.set(key, {
          alt,
          dataType,
          score,
          queryUsed: entry.queryUsed || ""
        });
      }
    }

    const ranked = Array.from(deduped.values()).sort((a, b) => {
      if (b.score !== a.score) return b.score - a.score;
      const aPet = preferPets && a.dataType === "pets" ? 0 : 1;
      const bPet = preferPets && b.dataType === "pets" ? 0 : 1;
      if (aPet !== bPet) return aPet - bPet;
      if (a.alt.length !== b.alt.length) return a.alt.length - b.alt.length;
      return a.alt.toLowerCase().localeCompare(b.alt.toLowerCase());
    });

    if (!ranked.length) return { mode: "no_match", winner: null, candidates: [] };

    const top = ranked[0];
    const secondScore = ranked.length > 1 ? ranked[1].score : 0;
    const margin = Math.round((top.score - secondScore) * 10000) / 10000;

    if (top.score >= 0.999) {
      return { mode: "exact", winner: top, candidates: ranked.slice(0, topK) };
    }

    const qTokens = tokenize(effectiveQuery).filter((t) => !STOPWORDS.has(t));
    const isSpecific = qTokens.length >= 2 || (qTokens.length === 1 && qTokens[0].length >= 6);
    if (isSpecific && top.score >= 0.86 && (ranked.length === 1 || margin >= 0.12)) {
      return { mode: "high_fuzzy", winner: top, candidates: ranked.slice(0, topK) };
    }

    let plausible = ranked.filter((c) => c.score >= 0.42).slice(0, topK);
    if (!plausible.length) plausible = ranked.slice(0, topK);
    if (plausible.length) {
      return { mode: "ambiguous", winner: null, candidates: plausible };
    }
    return { mode: "no_match", winner: null, candidates: [] };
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

  function readVisibleTiles() {
    const grid = document.querySelector('div[role="grid"]') || document;
    const tiles = Array.from(grid.querySelectorAll("div.pet")).filter((t) => isVisible(t));
    const out = [];
    for (const tile of tiles) {
      const img = tile.querySelector("img[alt]");
      if (!img) continue;
      const alt = (img.getAttribute("alt") || "").trim();
      if (!alt) continue;
      const dataType = (tile.getAttribute("data-type") || "").trim().toLowerCase();
      out.push({ tile, alt, dataType });
    }
    return out;
  }

  function tileSnapshotKey(tiles) {
    return tiles
      .slice(0, 20)
      .map((t) => `${t.alt}|${t.dataType}`)
      .join(";;");
  }

  function findExactTileElement(altName, preferredDataType = "") {
    const targetLower = String(altName || "").trim().toLowerCase();
    const targetNorm = normalizeText(altName);
    const visible = readVisibleTiles();
    if (preferredDataType) {
      const exactTyped = visible.find(
        (t) => t.alt.toLowerCase() === targetLower && t.dataType === preferredDataType
      );
      if (exactTyped) return exactTyped;
    }
    return (
      visible.find((t) => t.alt.toLowerCase() === targetLower) ||
      visible.find((t) => normalizeText(t.alt) === targetNorm) ||
      null
    );
  }

  async function searchAndReadTiles(searchInput, queryText, gridRoot) {
    const prevKey = tileSnapshotKey(readVisibleTiles());
    setInputValue(searchInput, "");
    setInputValue(searchInput, queryText);

    await waitForDom(
      () => {
        const cur = readVisibleTiles();
        const curKey = tileSnapshotKey(cur);
        if (curKey !== prevKey) return true;
        return false;
      },
      950,
      gridRoot
    );
    await sleep(140);
    return readVisibleTiles();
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
        const queries = buildSearchQueries(job, 6);
        const searchHints = Array.isArray(job.search_hints) ? job.search_hints : [];
        const exactTarget = job.exact_target ? String(job.exact_target).trim() : null;
        renderPill(
          `Looking up ${exactTarget || job.item} (${job.variant} ${job.potions}) [${i + 1}/${jobs.length}]...`,
          "busy"
        );

        try {
          const beforeButtons = new Set(getOfferButtons());
          const beforeTotal = readYourOfferValue();

          await applyModifiers(job.variant, job.potions);

          const gridRoot = document.querySelector('div[role="grid"]') || document.body;
          const collected = [];
          let decision = { mode: "no_match", winner: null, candidates: [] };
          let lastQuery = "";

          for (const q of queries) {
            const visible = await searchAndReadTiles(searchInput, q, gridRoot);
            lastQuery = q;
            for (const t of visible) {
              collected.push({ alt: t.alt, dataType: t.dataType, queryUsed: q });
            }
            decision = evaluateCandidates(job.item, collected, searchHints, exactTarget, 12);
            if ((decision.mode === "exact" || decision.mode === "high_fuzzy") && decision.winner) {
              break;
            }
          }

          if (decision.mode === "ambiguous" && !exactTarget && decision.candidates.length > 0) {
            results.push({
              item_key: job.item_key,
              item: job.item,
              variant: job.variant,
              potions: job.potions,
              status: "ambiguous",
              candidates: decision.candidates.map((c) => ({
                name: c.alt,
                type: c.dataType,
                score: c.score
              }))
            });
            continue;
          }

          if (!decision.winner) {
            results.push({
              item_key: job.item_key,
              item: job.item,
              variant: job.variant,
              potions: job.potions,
              status: "error",
              error: `Item '${exactTarget || canonicalQuery(job.item)}' not found in Elvebredd search results`
            });
            continue;
          }

          const winner = decision.winner;
          let targetTile = findExactTileElement(winner.alt, winner.dataType);
          if (!targetTile && winner.queryUsed && winner.queryUsed !== lastQuery) {
            await searchAndReadTiles(searchInput, winner.queryUsed, gridRoot);
            targetTile = findExactTileElement(winner.alt, winner.dataType);
          }
          if (!targetTile) {
            await searchAndReadTiles(searchInput, winner.alt, gridRoot);
            targetTile = findExactTileElement(winner.alt, winner.dataType);
          }
          if (!targetTile) {
            results.push({
              item_key: job.item_key,
              item: job.item,
              variant: job.variant,
              potions: job.potions,
              status: "error",
              error: `Matched '${winner.alt}' but tile could not be located to click`
            });
            continue;
          }

          targetTile.tile.click();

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
              error: `Clicked '${winner.alt}' but calculator offer value did not update`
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
            matched_name: winner.alt,
            match_mode: exactTarget ? "gemini_high" : decision.mode,
            match_score: winner.score,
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
