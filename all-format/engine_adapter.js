/**
 * Unified Battle Engine Adapter for GitHub Pages (`pages/battle.html`).
 *
 * Provides a single 16-operation `EngineAdapter` interface backed by:
 *   1. `RustWasmAdapter` (default): Rust `dm-wasm` (`WasmBattleEnv`) + zero-copy
 *      linear-memory `JsNpzPpoModel` (`./npz_mlp.js`) + instant pure-JS `catalog.json`
 *      card search / deck parsing. Zero Pyodide download!
 *   2. `PyodideAdapter` (lazy fallback): Downloads Pyodide & NumPy ONLY when
 *      explicitly selected, when `./wasm/dm_wasm.js` is not yet built/available,
 *      or when replaying a legacy Python-format kifu action sequence.
 */

export const ENGINE_OPERATIONS = Object.freeze([
  "listDecks",
  "newGame",
  "newCustomGame",
  "getHotseatState",
  "stepAction",
  "undoStep",
  "loadPpoModelBytes",
  "aiStep",
  "getActionHistory",
  "searchCards",
  "getPresetDeckCards",
  "parseDeckText",
  "injectCard",
  "setManualManaPlayers",
  "loadReplay",
  "seekReplay",
]);

export const DEFAULT_PYODIDE_URL =
  "https://cdn.jsdelivr.net/pyodide/v0.26.2/full/pyodide.js";

const CIV_BITS = [
  [1, "光"],
  [2, "水"],
  [4, "闇"],
  [8, "火"],
  [16, "自然"],
];

/**
 * Format a 5-bit civilization mask (L=1, W=2, D=4, F=8, N=16) identically to
 * Python `format_civs(civs, True)` (e.g. `28` -> `"闇/火/自然"`, `0` -> `"無色"`).
 *
 * @param {number} mask
 * @returns {string}
 */
export function formatCivsBitmask(mask) {
  const m = Number(mask || 0);
  const parts = [];
  for (const [bit, label] of CIV_BITS) {
    if ((m & bit) !== 0) parts.push(label);
  }
  return parts.length ? parts.join("/") : "無色";
}

/**
 * Parse a `OPT:<idx>` action key (or bare non-negative integer) into an option index.
 * Returns `null` if the key is not an `OPT:<idx>` key.
 *
 * @param {string|number} actionKey
 * @returns {number|null}
 */
export function parseOptionActionKey(actionKey) {
  if (typeof actionKey === "number" && Number.isInteger(actionKey) && actionKey >= 0) {
    return actionKey;
  }
  const s = String(actionKey ?? "").trim();
  const m = /^OPT:(\d+)$/.exec(s);
  if (m) return parseInt(m[1], 10);
  if (/^\d+$/.test(s)) return parseInt(s, 10);
  return null;
}

/**
 * Return true if an action sequence uses legacy Python action strings
 * (e.g. `CHARGE:0`, `PLAY:1`, `PASS`) rather than Rust `OPT:<idx>` keys.
 *
 * @param {Array<string|number>} actions
 * @returns {boolean}
 */
export function isLegacyPythonReplayActions(actions) {
  if (!Array.isArray(actions) || actions.length === 0) return false;
  return actions.some((a) => parseOptionActionKey(a) === null);
}

function obsVersionRank(v) {
  const m = /^v(\d+)/i.exec(String(v || ""));
  return m ? parseInt(m[1], 10) : 0;
}

function normalizeCardType(rawType) {
  const s = String(rawType || "").toUpperCase();
  if (s === "CREATURE") return "CREATURE";
  if (s === "SPELL") return "SPELL";
  if (s === "TAMASEED") return "TAMASEED";
  if (s === "FIELD" || s === "D2FIELD") return "FIELD";
  return s || "CREATURE";
}

function stripCardKeyPrefix(key) {
  const s = String(key || "").trim();
  const idx = s.indexOf(":");
  return idx >= 0 ? s.slice(idx + 1) : s;
}

/**
 * Pure-JS `catalog.json` index providing 0ms card search, preset deck lookup,
 * decklist text parsing, and custom-deck expansion without Pyodide or WASM calls.
 */
export class CatalogIndex {
  /**
   * @param {object} catalog - Parsed `catalog.json` object
   */
  constructor(catalog, externalDecks = null) {
    this.raw = catalog || { cards: [], decks: [] };
    this.cards = Array.isArray(this.raw.cards) ? this.raw.cards : [];
    const extList = Array.isArray(externalDecks)
      ? externalDecks
      : externalDecks && Array.isArray(externalDecks.decks)
      ? externalDecks.decks
      : null;
    this.decks = extList ? extList : Array.isArray(this.raw.decks) ? this.raw.decks : [];

    this.byCardId = new Map();
    this.byDefId = new Map();
    this.byName = new Map();
    this.decksById = new Map();
    this.uniqueCards = [];

    const seenCanonical = new Set();
    const seenNames = new Set();

    for (const c of this.cards) {
      if (!c || typeof c !== "object") continue;
      if (c.card_id) this.byCardId.set(String(c.card_id), c);
      if (typeof c.def_id === "number") this.byDefId.set(c.def_id, c);

      const trimmedName = String(c.name || "").trim();
      const isCanonical =
        typeof c.canonical_def_id !== "number" || c.canonical_def_id === c.def_id;
      if (trimmedName) {
        if (!this.byName.has(trimmedName) || isCanonical) {
          this.byName.set(trimmedName, c);
        }
      }

      const dedupKey =
        typeof c.canonical_def_id === "number" ? c.canonical_def_id : c.card_id;
      if (!seenCanonical.has(dedupKey) && (!trimmedName || !seenNames.has(trimmedName))) {
        seenCanonical.add(dedupKey);
        if (trimmedName) seenNames.add(trimmedName);
        this.uniqueCards.push(c);
      }
    }

    for (const d of this.decks) {
      if (d && d.deck_id) {
        this.decksById.set(String(d.deck_id), d);
      }
    }
  }

  /** @returns {Array<{id: string, name: string, archetype: string}>} */
  listDecks() {
    return this.decks.map((d) => {
      const item = {
        id: String(d.deck_id),
        name: String(d.name || d.deck_id),
        archetype: String(d.archetype || ""),
      };
      if (d.format) item.format = String(d.format);
      if (typeof d.hyperspatial_count === "number") item.hyperspatial_count = d.hyperspatial_count;
      if (typeof d.super_gr_count === "number") item.super_gr_count = d.super_gr_count;
      if (d.special && d.special !== "none") item.special = String(d.special);
      return item;
    });
  }

  /**
   * Resolve a card key (`"cat:<card_id>"`, `"2b:<card_id>"`, bare `card_id`, or numeric `def_id`).
   * @param {string|number} cardKey
   * @returns {object|null}
   */
  resolveCard(cardKey) {
    if (typeof cardKey === "number" && this.byDefId.has(cardKey)) {
      return this.byDefId.get(cardKey);
    }
    const bare = stripCardKeyPrefix(cardKey);
    if (this.byCardId.has(bare)) return this.byCardId.get(bare);
    if (/^\d+$/.test(bare)) {
      const asNum = parseInt(bare, 10);
      if (this.byDefId.has(asNum)) return this.byDefId.get(asNum);
    }
    if (this.byName.has(bare)) return this.byName.get(bare);
    return null;
  }

  /**
   * Format a catalog card entry into the UI card item DTO used by `battle.html`.
   * @param {object} c
   */
  toCardItem(c) {
    return {
      key: `cat:${c.card_id}`,
      source: "cat",
      card_id: String(c.card_id),
      def_id: Number(c.def_id),
      name: String(c.name || c.card_id),
      card_type: normalizeCardType(c.card_type),
      cost: Number(c.cost ?? 0),
      power: Number(c.power ?? 0),
      civs: formatCivsBitmask(c.civs),
      text: String(c.text || ""),
    };
  }

  /**
   * Search catalog cards by name, card_id, spell_side_name, or text.
   * @param {string} [query=""]
   * @param {number} [limit=40]
   */
  searchCards(query = "", limit = 40) {
    const q = String(query || "").trim().toLowerCase();
    const maxItems = Math.max(1, Number(limit) || 40);
    const out = [];
    for (const c of this.uniqueCards) {
      if (q) {
        const hayName = String(c.name || "").toLowerCase();
        const hayId = String(c.card_id || "").toLowerCase();
        const haySpell = String(c.spell_side_name || "").toLowerCase();
        const hayText = String(c.text || "").toLowerCase();
        if (
          !hayName.includes(q) &&
          !hayId.includes(q) &&
          !haySpell.includes(q) &&
          !hayText.includes(q)
        ) {
          continue;
        }
      }
      out.push(this.toCardItem(c));
      if (out.length >= maxItems) break;
    }
    return out;
  }

  /**
   * Return preset deck card entries `{ key, name, count, cost, civs }[]`.
   * @param {string} deckId
   */
  getPresetDeckCards(deckId) {
    const dv = this.decksById.get(String(deckId || ""));
    if (!dv) {
      return { error: `デッキが見つかりません: ${deckId}` };
    }
    const entries = Array.isArray(dv.entries)
      ? dv.entries
      : Array.isArray(dv.main_deck)
      ? dv.main_deck
      : [];
    const items = [];
    for (const entry of entries) {
      const card =
        (typeof entry.def_id === "number" ? this.byDefId.get(entry.def_id) : null) ||
        this.byCardId.get(String(entry.card_id || ""));
      if (!card) continue;
      items.push({
        key: `cat:${card.card_id}`,
        name: String(card.name || card.card_id),
        count: Number(entry.count || 0),
        cost: Number(card.cost ?? 0),
        civs: formatCivsBitmask(card.civs),
      });
    }
    return items;
  }

  /**
   * Parse deck list text (`4 カード名`, `カード名 x4`, `カード名 4枚`) into `{ items, unmatched }`.
   * Mirrors `pages/py_bridge.py::parse_deck_text_json`.
   * @param {string} rawText
   */
  parseDeckText(rawText) {
    const counts = new Map();
    const meta = new Map();
    const unmatched = [];

    for (const rawLine of String(rawText || "").split(/\r?\n/)) {
      const line = rawLine.trim();
      if (!line || line.startsWith("#") || line.startsWith("//")) continue;

      let cnt = 1;
      let namePart = line;
      const mHead = /^(\d+)\s*[x×*]?\s+(.+)$/i.exec(line);
      const mTail = /^(.+?)\s*[x×*]\s*(\d+)$/i.exec(line);
      const mTail2 = /^(.+?)\s+(\d+)枚?$/.exec(line);

      if (mHead) {
        cnt = parseInt(mHead[1], 10);
        namePart = mHead[2].trim();
      } else if (mTail) {
        namePart = mTail[1].trim();
        cnt = parseInt(mTail[2], 10);
      } else if (mTail2) {
        namePart = mTail2[1].trim();
        cnt = parseInt(mTail2[2], 10);
      }

      namePart = namePart.replace(/^[《「]+|[》」]+$/g, "").trim();
      let hit = this.byName.get(namePart) || null;
      if (!hit && namePart) {
        for (const [nm, card] of this.byName.entries()) {
          if (nm.includes(namePart)) {
            hit = card;
            break;
          }
        }
      }
      if (!hit) {
        unmatched.push(line);
        continue;
      }

      const key = `cat:${hit.card_id}`;
      const clampedAdd = Math.max(1, Math.min(4, Number.isFinite(cnt) ? cnt : 1));
      counts.set(key, Math.min(4, (counts.get(key) || 0) + clampedAdd));
      meta.set(key, hit);
    }

    const items = [];
    for (const [key, count] of counts.entries()) {
      const card = meta.get(key);
      items.push({
        key,
        name: String(card.name || card.card_id),
        count,
        cost: Number(card.cost ?? 0),
        civs: formatCivsBitmask(card.civs),
      });
    }
    return { items, unmatched };
  }

  /**
   * Expand a preset `deck_id` string or `[{ key, count }]` list into an array of `def_id`s.
   * @param {string|Array<{key?: string, card_id?: string, def_id?: number, count: number}>} spec
   * @returns {number[]}
   */
  expandDeckSpecToDefIds(spec) {
    if (typeof spec === "string") {
      const dv = this.decksById.get(spec);
      if (!dv) throw new Error(`デッキが見つかりません: ${spec}`);
      const ids = [];
      for (const entry of dv.entries || []) {
        const card =
          (typeof entry.def_id === "number" ? this.byDefId.get(entry.def_id) : null) ||
          this.byCardId.get(String(entry.card_id || ""));
        if (!card) throw new Error(`カードが見つかりません: ${entry.card_id}`);
        const n = Math.max(0, Number(entry.count || 0));
        for (let i = 0; i < n; i++) ids.push(Number(card.def_id));
      }
      return ids;
    }
    if (Array.isArray(spec)) {
      const ids = [];
      for (const item of spec) {
        const key = item.def_id ?? item.key ?? item.card_id;
        const card = this.resolveCard(key);
        if (!card) throw new Error(`カードが見つかりません: ${key}`);
        const n = Math.max(0, Number(item.count || 0));
        for (let i = 0; i < n; i++) ids.push(Number(card.def_id));
      }
      return ids;
    }
    throw new Error("不正なデッキ指定形式です");
  }
}

/**
 * Base interface for battle engine adapters (16 unified operations).
 */
export class EngineAdapter {
  constructor(engineId, engineLabel) {
    this.engineId = engineId;
    this.engineLabel = engineLabel;
    this.ready = false;
  }

  isReady() {
    return Boolean(this.ready);
  }

  async init(_onProgress) {
    throw new Error("Not implemented: init");
  }

  dispose() {
    this.ready = false;
  }

  listDecks() {
    throw new Error("Not implemented: listDecks");
  }

  async newGame(_p0Deck, _p1Deck, _seed, _scenario, _revealShields, _firstPlayer) {
    throw new Error("Not implemented: newGame");
  }

  async newCustomGame(_p0Spec, _p1Spec, _seed, _revealShields, _firstPlayer) {
    throw new Error("Not implemented: newCustomGame");
  }

  getHotseatState(_revealShields) {
    throw new Error("Not implemented: getHotseatState");
  }

  async stepAction(_actionKey, _revealShields) {
    throw new Error("Not implemented: stepAction");
  }

  undoStep(_revealShields) {
    throw new Error("Not implemented: undoStep");
  }

  async loadPpoModelBytes(_modelId, _bytes) {
    throw new Error("Not implemented: loadPpoModelBytes");
  }

  async aiStep(_aiType, _modelId, _deterministic, _temperature, _revealShields) {
    throw new Error("Not implemented: aiStep");
  }

  getActionHistory() {
    throw new Error("Not implemented: getActionHistory");
  }

  searchCards(_query, _limit) {
    throw new Error("Not implemented: searchCards");
  }

  getPresetDeckCards(_deckId) {
    throw new Error("Not implemented: getPresetDeckCards");
  }

  parseDeckText(_rawText) {
    throw new Error("Not implemented: parseDeckText");
  }

  injectCard(_playerId, _zone, _cardKey, _revealShields) {
    throw new Error("Not implemented: injectCard");
  }

  setManualManaPlayers(_players) {
    throw new Error("Not implemented: setManualManaPlayers");
  }

  async loadReplay(_p0Deck, _p1Deck, _seed, _firstPlayer, _actions, _revealShields) {
    throw new Error("Not implemented: loadReplay");
  }

  seekReplay(_stepIdx, _revealShields) {
    throw new Error("Not implemented: seekReplay");
  }
}

/**
 * Fast heuristic action selector for `weighted` / `rule` AI modes in Rust WASM
 * without requiring Pyodide.
 */
function selectHeuristicOption(legalActions, mode, seedNum) {
  if (!Array.isArray(legalActions) || legalActions.length === 0) {
    return { optionIdx: 0, action: "OPT:0", label: "パス", topActions: [] };
  }
  const kindScore = {
    ATTACK_PLAYER: 92,
    ATTACK: 85,
    PLAY: 80,
    SUMMON: 80,
    CAST: 78,
    PLAY_CREATURE: 80,
    PLAY_SPELL: 76,
    EVO: 82,
    DDD: 84,
    REV_CHANGE: 86,
    CHARGE: 70,
    MANA_CHARGE: 70,
    BLOCK: 60,
    CHOICE: 55,
    CHOOSE: 55,
    SELECT: 55,
    PASS: 15,
    END_TURN: 10,
  };

  let rng = (Number(seedNum || 1) >>> 0) || 1;
  const nextRand = () => {
    rng = (Math.imul(rng, 1664525) + 1013904223) >>> 0;
    return rng / 0xffffffff;
  };

  const scored = legalActions.map((act, idx) => {
    const kind = String(act.kind || "").toUpperCase();
    const base = kindScore[kind] ?? 40;
    const jitter = mode === "weighted" ? nextRand() * 12 : 0;
    const optIdx = parseOptionActionKey(act.action);
    return {
      optionIdx: optIdx !== null ? optIdx : idx,
      action: String(act.action ?? `OPT:${idx}`),
      label: String(act.label || act.action || `OPT:${idx}`),
      prob: null,
      score: Math.round((base + jitter) * 10) / 10,
      reason: mode === "weighted" ? "rust-heuristic-weighted" : "rust-heuristic-rule",
    };
  });

  scored.sort((a, b) => b.score - a.score);
  return {
    optionIdx: scored[0].optionIdx,
    action: scored[0].action,
    label: scored[0].label,
    topActions: scored.slice(0, 5),
  };
}

/**
 * Rust WASM Engine Adapter (`WasmBattleEnv` + `JsNpzPpoModel` + `CatalogIndex`).
 */
export class RustWasmAdapter extends EngineAdapter {
  /**
   * @param {object} [options]
   * @param {string} [options.wasmJsUrl="./wasm/dm_wasm.js"]
   * @param {string} [options.wasmBgUrl="./wasm/dm_wasm_bg.wasm"]
   * @param {string} [options.catalogUrl="./data/catalog.json"]
   * @param {string} [options.cardFeaturesUrl="./data/card_features_48.json"]
   * @param {string} [options.npzMlpUrl="./npz_mlp.js"]
   * @param {Function} [options.wasmModuleLoader] - Optional async () => wasmModule (for tests)
   * @param {Function} [options.npzModuleLoader] - Optional async () => npzModule (for tests)
   * @param {Function} [options.fetchFn] - Optional custom fetch (for tests)
   * @param {Function} [options.onLegacyReplayFallback] - Optional async () => PyodideAdapter
   */
  constructor(options = {}) {
    super("rust", "Rust (WASM)");
    this._wasmJsUrl = options.wasmJsUrl || "./wasm/dm_wasm.js";
    this._wasmBgUrl = options.wasmBgUrl || "./wasm/dm_wasm_bg.wasm";
    this._catalogUrl = options.catalogUrl || "./data/catalog.json";
    this._allFormatDecksUrl = options.allFormatDecksUrl || null;
    this._cardTextsUrl = options.cardTextsUrl || null;
    this._cardFeaturesUrl = options.cardFeaturesUrl || "./data/card_features_48.json";
    this._npzMlpUrl = options.npzMlpUrl || "./npz_mlp.js";
    this._wasmModuleLoader = options.wasmModuleLoader || null;
    this._npzModuleLoader = options.npzModuleLoader || null;
    this._fetchFn = options.fetchFn || (typeof fetch === "function" ? fetch.bind(globalThis) : null);
    this._onLegacyReplayFallback = options.onLegacyReplayFallback || null;

    this._wasmExports = null;
    this._wasmMemory = null;
    this._env = null;
    this._catalog = null;
    this._npzModule = null;
    this._ppoModels = new Map();
    this._manualManaPlayers = [0];
    this._actionHistory = [];
    this._replayStates = [];
    this._replayMeta = [];
    this._replayTurnSteps = [0];
    this._replayConfig = null;
  }

  async _fetchText(url) {
    if (!this._fetchFn) {
      throw new Error(`fetch is unavailable while loading ${url}`);
    }
    const resp = await this._fetchFn(url);
    if (!resp || !resp.ok) {
      const status = resp ? resp.status : "network_error";
      throw new Error(`Failed to fetch ${url} (${status})`);
    }
    return await resp.text();
  }

  async _loadNpzModule() {
    if (this._npzModule) return this._npzModule;
    if (this._npzModuleLoader) {
      this._npzModule = await this._npzModuleLoader();
    } else {
      this._npzModule = await import(this._npzMlpUrl);
    }
    if (!this._npzModule || typeof this._npzModule.JsNpzPpoModel !== "function") {
      throw new Error("npz_mlp.js does not export JsNpzPpoModel");
    }
    return this._npzModule;
  }

  async init(onProgress = () => {}) {
    if (this.ready && this._env) return;

    onProgress(15, "Rust (WASM) エンジンを読み込み中...");
    let wasmMod;
    if (this._wasmModuleLoader) {
      wasmMod = await this._wasmModuleLoader();
    } else {
      wasmMod = await import(this._wasmJsUrl);
    }

    if (!wasmMod || typeof wasmMod.WasmBattleEnv !== "function") {
      throw new Error("WASM module missing WasmBattleEnv export");
    }

    if (typeof wasmMod.default === "function") {
      this._wasmExports = await wasmMod.default(this._wasmBgUrl);
    } else if (typeof wasmMod.init === "function") {
      this._wasmExports = await wasmMod.init(this._wasmBgUrl);
    } else {
      this._wasmExports = wasmMod;
    }

    this._wasmMemory =
      (this._wasmExports && this._wasmExports.memory) ||
      wasmMod.memory ||
      null;

    onProgress(
      45,
      this._allFormatDecksUrl
        ? "All-Format カタログ・デッキデータを取得中..."
        : "catalog.json と 48次元カード特徴量を取得中..."
    );
    const [catalogText, featuresText, allFormatDecksText, cardTextsRaw] = await Promise.all([
      this._fetchText(this._catalogUrl),
      this._allFormatDecksUrl
        ? Promise.resolve(null)
        : this._fetchText(this._cardFeaturesUrl).catch(() => null),
      this._allFormatDecksUrl ? this._fetchText(this._allFormatDecksUrl) : Promise.resolve(null),
      this._cardTextsUrl ? this._fetchText(this._cardTextsUrl).catch(() => null) : Promise.resolve(null),
    ]);

    const catalogObj = JSON.parse(catalogText);
    if (cardTextsRaw) {
      try {
        const textMap = JSON.parse(cardTextsRaw);
        if (textMap && typeof textMap === "object" && Array.isArray(catalogObj.cards)) {
          const spMap =
            textMap._spell_side_texts && typeof textMap._spell_side_texts === "object"
              ? textMap._spell_side_texts
              : null;
          for (const c of catalogObj.cards) {
            const key = String(c.def_id);
            if (Object.prototype.hasOwnProperty.call(textMap, key)) {
              const t = textMap[key];
              if (typeof t === "string" && t) c.text = t;
            }
            if (spMap && Object.prototype.hasOwnProperty.call(spMap, key)) {
              const st = spMap[key];
              if (typeof st === "string" && st) c.spell_side_text = st;
            }
          }
        }
      } catch (_e) {}
    }
    const allFormatDecksObj = allFormatDecksText ? JSON.parse(allFormatDecksText) : null;
    this._catalog = new CatalogIndex(catalogObj, allFormatDecksObj);

    onProgress(75, "WasmBattleEnv を初期化中...");
    const EnvClass = wasmMod.WasmBattleEnv;
    if (allFormatDecksText) {
      if (typeof EnvClass.new_from_all_format_json_with_belief === "function") {
        this._env = EnvClass.new_from_all_format_json_with_belief(catalogText, allFormatDecksText);
      } else if (typeof EnvClass.new_from_all_format_json === "function") {
        this._env = EnvClass.new_from_all_format_json(catalogText, allFormatDecksText);
      } else {
        throw new Error("WASM module missing new_from_all_format_json export");
      }
    } else if (typeof EnvClass.new_from_catalog_json_with_belief === "function") {
      this._env = EnvClass.new_from_catalog_json_with_belief(catalogText);
    } else if (typeof EnvClass.new_from_catalog_json === "function") {
      this._env = EnvClass.new_from_catalog_json(catalogText);
    } else {
      this._env = new EnvClass(catalogText);
    }

    if (!this._wasmMemory && this._env && this._env.memory) {
      this._wasmMemory = this._env.memory;
    }

    if (featuresText && typeof this._env.set_legacy_card_features_json === "function") {
      try {
        this._env.set_legacy_card_features_json(featuresText);
      } catch (_err) {
        // Fallback: if Rust expects bare 2D array instead of wrapper object
        const parsed = JSON.parse(featuresText);
        if (parsed && Array.isArray(parsed.features)) {
          this._env.set_legacy_card_features_json(JSON.stringify(parsed.features));
        } else {
          throw _err;
        }
      }
    }

    this.ready = true;
    onProgress(95, "Rust (WASM) エンジン準備完了！");
  }

  dispose() {
    if (this._env && typeof this._env.free === "function") {
      try {
        this._env.free();
      } catch (_) {}
    }
    this._env = null;
    this._ppoModels.clear();
    this._actionHistory = [];
    this._replayStates = [];
    this._replayMeta = [];
    this.ready = false;
  }

  _requireEnv() {
    if (!this._env) {
      throw new Error("Rust WASM engine is not initialized");
    }
    return this._env;
  }

  listDecks() {
    return this._catalog ? this._catalog.listDecks() : [];
  }

  searchCards(query = "", limit = 40) {
    return this._catalog ? this._catalog.searchCards(query, limit) : [];
  }

  getPresetDeckCards(deckId) {
    return this._catalog
      ? this._catalog.getPresetDeckCards(deckId)
      : { error: "カタログが読み込まれていません" };
  }

  parseDeckText(rawText) {
    return this._catalog
      ? this._catalog.parseDeckText(rawText)
      : { items: [], unmatched: [] };
  }

  setManualManaPlayers(players) {
    const arr = Array.isArray(players)
      ? players.map((x) => Number(x)).filter((x) => Number.isInteger(x))
      : [];
    this._manualManaPlayers = arr;
    if (this._env && typeof this._env.set_manual_mana_players_json === "function") {
      this._env.set_manual_mana_players_json(JSON.stringify(arr));
    }
    return { ok: true, manual_mana_players: [...arr].sort((a, b) => a - b) };
  }

  _attachCardText(card, skipFaceDown = false) {
    if (!card || typeof card !== "object" || (skipFaceDown && card.face_down === true) || !this._catalog) return;
    const rec =
      (typeof card.def_id === "number" && this._catalog.byDefId.get(card.def_id)) ||
      (card.card_id && this._catalog.byCardId.get(String(card.card_id))) ||
      (card.name && this._catalog.byName.get(String(card.name).trim())) ||
      null;
    if (!rec) return;
    if (!card.text && rec.text) {
      card.text = String(rec.text);
    }
    if (!card.spell_side_text && rec.spell_side_text) {
      card.spell_side_text = String(rec.spell_side_text);
    }
  }

  _enrichHotseatState(state) {
    if (!state || typeof state !== "object" || !this._catalog) return state;
    if (Array.isArray(state.players)) {
      for (const p of state.players) {
        if (!p || typeof p !== "object") continue;
        for (const listKey of ["hand", "mana_zone", "shields", "graveyard", "abyss_zone"]) {
          const arr = p[listKey];
          if (Array.isArray(arr)) {
            const skipFd = listKey === "mana_zone";
            for (const c of arr) this._attachCardText(c, skipFd);
          }
        }
        if (Array.isArray(p.battle_zone)) {
          for (const st of p.battle_zone) {
            this._attachCardText(st);
            if (st && Array.isArray(st.under_card_details)) {
              for (const u of st.under_card_details) this._attachCardText(u);
            }
          }
        }
        const ext = p.external_zones;
        if (ext && typeof ext === "object") {
          for (const k of ["hyperspatial", "super_gr_in_bz", "super_gr_deck"]) {
            if (Array.isArray(ext[k])) {
              for (const c of ext[k]) this._attachCardText(c);
            }
          }
        }
      }
    }
    if (state.pending_choice && Array.isArray(state.pending_choice.candidates)) {
      for (const cand of state.pending_choice.candidates) {
        if (cand && cand.card) this._attachCardText(cand.card);
      }
    }
    return state;
  }

  getHotseatState(revealShields = true) {
    const env = this._requireEnv();
    return this._enrichHotseatState(JSON.parse(env.hotseat_state_json(Boolean(revealShields))));
  }

  async newGame(
    p0Deck = "area26_deari_redzone",
    p1Deck = "area26_golgy_oger",
    seed = 42,
    scenario = "normal",
    revealShields = true,
    firstPlayer = 0
  ) {
    const env = this._requireEnv();
    const seedBig = BigInt(Math.max(0, Math.trunc(Number(seed) || 0)));
    const fp = Number(firstPlayer) === 1 ? 1 : 0;

    if (scenario && scenario !== "normal" && typeof env.reset_scenario === "function") {
      env.reset_scenario(String(scenario), String(p0Deck), String(p1Deck), seedBig, fp);
    } else {
      env.reset(String(p0Deck), String(p1Deck), seedBig, fp);
    }
    this._actionHistory = [];
    this._replayStates = [];
    this._replayMeta = [];
    return this.getHotseatState(revealShields);
  }

  async newCustomGame(p0Spec, p1Spec, seed = 42, revealShields = true, firstPlayer = 0) {
    const env = this._requireEnv();
    if (!this._catalog) {
      return { error: "カタログが読み込まれていません" };
    }
    let p0DefIds;
    let p1DefIds;
    try {
      const s0 = typeof p0Spec === "string" && p0Spec.trim().startsWith("[")
        ? JSON.parse(p0Spec)
        : p0Spec;
      const s1 = typeof p1Spec === "string" && p1Spec.trim().startsWith("[")
        ? JSON.parse(p1Spec)
        : p1Spec;
      p0DefIds = this._catalog.expandDeckSpecToDefIds(s0);
      p1DefIds = this._catalog.expandDeckSpecToDefIds(s1);
    } catch (err) {
      return { error: String(err.message || err) };
    }

    if (p0DefIds.length !== 40) {
      return { error: `P1のデッキは40枚にしてください（現在 ${p0DefIds.length}枚）` };
    }
    if (p1DefIds.length !== 40) {
      return { error: `P2のデッキは40枚にしてください（現在 ${p1DefIds.length}枚）` };
    }

    const seedBig = BigInt(Math.max(0, Math.trunc(Number(seed) || 0)));
    const fp = Number(firstPlayer) === 1 ? 1 : 0;

    if (typeof env.reset_custom_decks !== "function") {
      return { error: "現在のWASMビルドはカスタムデッキ対戦に対応していません" };
    }
    try {
      env.reset_custom_decks(Uint16Array.from(p0DefIds), Uint16Array.from(p1DefIds), seedBig, fp);
    } catch (_err) {
      // Fallback if WasmBattleEnv::reset_custom_decks expects JSON strings
      env.reset_custom_decks(JSON.stringify(p0DefIds), JSON.stringify(p1DefIds), seedBig, fp);
    }
    this._actionHistory = [];
    return this.getHotseatState(revealShields);
  }

  async stepAction(actionKey, revealShields = true) {
    const env = this._requireEnv();
    let optionIdx = parseOptionActionKey(actionKey);

    if (optionIdx === null) {
      // Fallback: match actionKey against current legal_actions
      const cur = this.getHotseatState(revealShields);
      const legal = Array.isArray(cur.legal_actions) ? cur.legal_actions : [];
      const idx = legal.findIndex((a) => String(a.action) === String(actionKey));
      if (idx >= 0) {
        const parsed = parseOptionActionKey(legal[idx].option_idx ?? legal[idx].action);
        optionIdx = parsed !== null ? parsed : idx;
      }
    }

    if (optionIdx === null || !Number.isInteger(optionIdx) || optionIdx < 0) {
      return { error: `不正なアクションキーです: ${actionKey}` };
    }

    try {
      env.step_option(optionIdx);
      this._actionHistory.push(`OPT:${optionIdx}`);
    } catch (err) {
      return { error: String(err?.message || err) };
    }
    return this.getHotseatState(revealShields);
  }

  undoStep(revealShields = true) {
    const env = this._requireEnv();
    if (typeof env.undo_step === "function") {
      env.undo_step();
      if (this._actionHistory.length > 0) this._actionHistory.pop();
    }
    return this.getHotseatState(revealShields);
  }

  injectCard(playerId, zone, cardKey, revealShields = true) {
    const env = this._requireEnv();
    const card = this._catalog ? this._catalog.resolveCard(cardKey) : null;
    if (!card) {
      return { error: `カードが見つかりません: ${cardKey}` };
    }
    if (typeof env.inject_card !== "function") {
      return { error: "現在のWASMビルドはカード追加に対応していません" };
    }
    try {
      env.inject_card(Number(playerId), String(zone), Number(card.def_id));
    } catch (_err) {
      // Fallback if inject_card accepts card_id string instead of numeric def_id
      env.inject_card(Number(playerId), String(zone), String(card.card_id));
    }
    return this.getHotseatState(revealShields);
  }

  getActionHistory() {
    if (this._env && typeof this._env.action_history_json === "function") {
      try {
        const parsed = JSON.parse(this._env.action_history_json());
        if (Array.isArray(parsed)) return parsed;
      } catch (_) {}
    }
    return [...this._actionHistory];
  }

  async loadPpoModelBytes(modelId, bytes) {
    try {
      const { JsNpzPpoModel } = await this._loadNpzModule();
      const u8 = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
      const model = await JsNpzPpoModel.fromNpzBytes(u8);
      const info = typeof model.info === "function" ? model.info() : {};
      const key = String(modelId || info.model_id || "default");
      this._ppoModels.set(key, model);
      return {
        ok: true,
        ...info,
        model_id: key,
        size_bytes: u8.byteLength,
      };
    } catch (err) {
      return { ok: false, error: String(err?.message || err) };
    }
  }

  _resolvePpoModel(modelId, currentState) {
    const req = String(modelId || "").trim();
    if (req && req !== "auto" && this._ppoModels.has(req)) {
      return [req, this._ppoModels.get(req)];
    }
    if (this._ppoModels.size === 0) return [null, null];

    const dp = Number(currentState?.decision_player ?? 0);
    const deckId = String(currentState?.players?.[dp]?.deck_id || "");
    const entries = [...this._ppoModels.entries()];

    const matching = entries.filter(([k, m]) => {
      const info = typeof m.info === "function" ? m.info() : {};
      return k === deckId || info.deck_id === deckId;
    });
    const pool = matching.length ? matching : entries;
    pool.sort((a, b) => {
      const ia = typeof a[1].info === "function" ? a[1].info() : {};
      const ib = typeof b[1].info === "function" ? b[1].info() : {};
      return obsVersionRank(ib.obs_version) - obsVersionRank(ia.obs_version);
    });
    return pool[0];
  }

  async aiStep(
    aiType = "ppo",
    modelId = "",
    deterministic = true,
    temperature = 0.0,
    revealShields = true
  ) {
    const env = this._requireEnv();
    const curState = this.getHotseatState(revealShields);
    if (curState.phase === "GAME_OVER") {
      return curState;
    }

    const dp = Number(curState.decision_player ?? 0);
    const mode = String(aiType || "ppo").trim().toLowerCase();
    const legalActions = Array.isArray(curState.legal_actions) ? curState.legal_actions : [];

    if (mode === "ppo") {
      const [resolvedId, model] = this._resolvePpoModel(modelId, curState);
      if (!model) {
        return { error: `PPOモデル(${modelId || "auto"})が読み込まれていません` };
      }

      const info = typeof model.info === "function" ? model.info() : {};
      const obsDim = Number(info.obs_dim || 0);
      const obsVersion = String(info.obs_version || "v4");

      if (typeof env.encode_legacy_obs !== "function") {
        return { error: "現在のWASMビルドはレガシーPPO観測エンコーダに対応していません" };
      }

      // Encode directly into WASM linear memory (zero-copy)
      const encodedLen = env.encode_legacy_obs(obsVersion, obsDim);
      const memBuffer = this._wasmMemory ? this._wasmMemory.buffer : null;
      if (!memBuffer) {
        return { error: "WASM linear memory 参照が取得できません" };
      }

      const obsPtr = Number(env.legacy_obs_ptr());
      const effectiveObsLen =
        Number.isInteger(encodedLen) && encodedLen > 0
          ? encodedLen
          : (typeof env.legacy_obs_len === "function" ? Number(env.legacy_obs_len()) : obsDim);
      const maskPtr = Number(env.legacy_mask_ptr());
      const maskLen = Number(env.legacy_mask_len());

      const obsView = new Float32Array(memBuffer, obsPtr, effectiveObsLen);
      const maskView = new Uint8Array(memBuffer, maskPtr, maskLen);

      const safeTemp = Number.isFinite(Number(temperature)) ? Math.max(0, Number(temperature)) : 0;
      const useDet = Boolean(deterministic) || safeTemp <= 0;
      const ev = model.evaluate(obsView, maskView, {
        deterministic: useDet,
        temperature: safeTemp > 0 ? safeTemp : 1.0,
        topK: 5,
      });

      const legacyActionIdx = Number(ev.action ?? ev.action_idx ?? 0);
      const resolvedOpt = Number(env.resolve_legacy_action(legacyActionIdx));
      const optionIdx =
        Number.isInteger(resolvedOpt) && resolvedOpt >= 0 ? resolvedOpt : 0;

      const labelForOpt = (opt) => {
        const key = `OPT:${opt}`;
        const hit = legalActions.find((a) => String(a.action) === key) || legalActions[opt];
        return hit ? String(hit.label || hit.action) : key;
      };

      const rawTop = Array.isArray(ev.top_actions) ? ev.top_actions : [];
      const topActions = rawTop.slice(0, 5).map((item) => {
        const legacyIdx = Number(item.action ?? item.action_idx ?? 0);
        const mappedOpt = Number(env.resolve_legacy_action(legacyIdx));
        const safeOpt = Number.isInteger(mappedOpt) && mappedOpt >= 0 ? mappedOpt : 0;
        return {
          action: `OPT:${safeOpt}`,
          label: item.label || labelForOpt(safeOpt),
          prob: typeof item.prob === "number" ? item.prob : null,
          score: typeof item.score === "number" ? item.score : null,
        };
      });

      try {
        env.step_option(optionIdx);
        this._actionHistory.push(`OPT:${optionIdx}`);
      } catch (err) {
        return { error: String(err?.message || err) };
      }

      const nextState = this.getHotseatState(revealShields);
      nextState.ai_decision = {
        ai_type: "ppo",
        model_id: resolvedId,
        player_id: dp,
        action: `OPT:${optionIdx}`,
        label: labelForOpt(optionIdx),
        top_actions: topActions,
        obs_value: typeof ev.obs_value === "number" ? ev.obs_value : (typeof ev.value === "number" ? ev.value : null),
        win_prob: typeof ev.win_prob === "number" ? ev.win_prob : null,
        belief_summary: ev.belief_summary || null,
        obs_version: obsVersion,
      };
      return nextState;
    }

    if (mode === "weighted" || mode === "rule") {
      const pick = selectHeuristicOption(
        legalActions,
        mode,
        Number(curState.global_turn || 1) * 31 + dp
      );
      try {
        env.step_option(pick.optionIdx);
        this._actionHistory.push(`OPT:${pick.optionIdx}`);
      } catch (err) {
        return { error: String(err?.message || err) };
      }
      const nextState = this.getHotseatState(revealShields);
      nextState.ai_decision = {
        ai_type: mode,
        model_id: mode,
        player_id: dp,
        action: pick.action,
        label: pick.label,
        top_actions: pick.topActions,
        obs_value: null,
        win_prob: null,
        belief_summary: null,
        obs_version: null,
      };
      return nextState;
    }

    return { error: `未対応のAIタイプです: ${aiType}` };
  }

  async loadReplay(p0Deck, p1Deck, seed, firstPlayer, actions, revealShields = true) {
    const actionList = typeof actions === "string" ? JSON.parse(actions) : Array.from(actions || []);

    // Legacy Python kifu format (non-OPT:<idx> action keys) requires Pyodide fallback
    if (isLegacyPythonReplayActions(actionList)) {
      if (typeof this._onLegacyReplayFallback === "function") {
        const pyAdapter = await this._onLegacyReplayFallback();
        return await pyAdapter.loadReplay(
          p0Deck,
          p1Deck,
          seed,
          firstPlayer,
          actionList,
          revealShields
        );
      }
      return {
        error: "レガシーPython形式の棋譜リプレイには Python (Pyodide) エンジンが必要です",
        requires_pyodide: true,
      };
    }

    const env = this._requireEnv();
    const seedBig = BigInt(Math.max(0, Math.trunc(Number(seed) || 0)));
    const fp = Number(firstPlayer) === 1 ? 1 : 0;
    env.reset(String(p0Deck), String(p1Deck), seedBig, fp);

    const st0 = this.getHotseatState(revealShields);
    const states = [st0];
    const meta = [
      {
        step: 0,
        gturn: Number(st0.global_turn || 1),
        phase: String(st0.phase || ""),
        dp: Number(st0.decision_player || 0),
        action: "START",
        label: "対戦開始",
        last_log:
          Array.isArray(st0.event_log) && st0.event_log.length
            ? st0.event_log[st0.event_log.length - 1]
            : "対戦開始",
      },
    ];
    const turnSteps = [0];
    let lastGt = Number(st0.global_turn || 1);

    for (let i = 0; i < actionList.length; i++) {
      const prev = states[states.length - 1];
      if (prev.phase === "GAME_OVER") break;
      const optIdx = parseOptionActionKey(actionList[i]);
      const legal = Array.isArray(prev.legal_actions) ? prev.legal_actions : [];
      const hit = legal.find((a) => String(a.action) === `OPT:${optIdx}`) || legal[optIdx];
      const label = hit ? String(hit.label || hit.action) : `OPT:${optIdx}`;
      const logBefore = Array.isArray(prev.event_log) ? prev.event_log.length : 0;

      try {
        env.step_option(optIdx);
      } catch (err) {
        return { error: `リプレイ再生エラー (step ${i + 1}, action=${actionList[i]}): ${err?.message || err}` };
      }

      const stNext = this.getHotseatState(revealShields);
      states.push(stNext);
      const newLogs = Array.isArray(stNext.event_log) ? stNext.event_log.slice(logBefore) : [];
      const gtNow = Number(stNext.global_turn || lastGt);
      if (gtNow !== lastGt) {
        turnSteps.push(i + 1);
        lastGt = gtNow;
      }
      meta.push({
        step: i + 1,
        gturn: gtNow,
        phase: String(prev.phase || ""),
        dp: Number(prev.decision_player || 0),
        action: `OPT:${optIdx}`,
        label,
        last_log: newLogs.length ? newLogs[newLogs.length - 1] : label,
      });
    }

    this._replayStates = states;
    this._replayMeta = meta;
    this._replayTurnSteps = turnSteps;
    this._replayConfig = { p0Deck, p1Deck, seed: seedBig, fp, actions: actionList };
    this._actionHistory = [];

    // Reset live env back to step 0 so takeover from step 0 works seamlessly
    env.reset(String(p0Deck), String(p1Deck), seedBig, fp);

    return {
      state: states[0],
      current_step: 0,
      total_steps: states.length - 1,
      meta,
      turn_steps: turnSteps,
    };
  }

  seekReplay(stepIdx, revealShields = true) {
    if (!this._replayStates.length) {
      return { error: "リプレイが読み込まれていません" };
    }
    const idx = Math.max(0, Math.min(Number(stepIdx) || 0, this._replayStates.length - 1));
    // Re-sync live WASM env to `idx` so "この局面から操作" takeover works accurately
    if (this._replayConfig && this._env) {
      const { p0Deck, p1Deck, seed, fp, actions } = this._replayConfig;
      this._env.reset(String(p0Deck), String(p1Deck), seed, fp);
      const applied = [];
      for (let i = 0; i < idx && i < actions.length; i++) {
        const optIdx = parseOptionActionKey(actions[i]);
        if (optIdx !== null) {
          this._env.step_option(optIdx);
          applied.push(`OPT:${optIdx}`);
        }
      }
      this._actionHistory = applied;
      return {
        state: this.getHotseatState(revealShields),
        current_step: idx,
        total_steps: this._replayStates.length - 1,
        step_meta: this._replayMeta[idx],
      };
    }

    return {
      state: this._replayStates[idx],
      current_step: idx,
      total_steps: this._replayStates.length - 1,
      step_meta: this._replayMeta[idx],
    };
  }
}

/**
 * Lazy-loaded Python (Pyodide) Engine Adapter wrapping existing `py_bridge.py` calls.
 * Downloads Pyodide & NumPy ONLY when `init()` is explicitly invoked.
 */
export class PyodideAdapter extends EngineAdapter {
  /**
   * @param {object} [options]
   * @param {string} [options.pyodideUrl]
   * @param {string[]} [options.engineFiles]
   * @param {Function} [options.loadPyodideFn] - Optional override (for tests)
   * @param {Function} [options.fetchFn] - Optional override (for tests)
   * @param {object} [options.pyodideInstance] - Optional pre-initialized Pyodide instance (for tests)
   */
  constructor(options = {}) {
    super("pyodide", "Python (Pyodide)");
    this._pyodideUrl = options.pyodideUrl || DEFAULT_PYODIDE_URL;
    this._engineFiles = Array.isArray(options.engineFiles) ? options.engineFiles : [];
    this._loadPyodideFn = options.loadPyodideFn || null;
    this._fetchFn = options.fetchFn || (typeof fetch === "function" ? fetch.bind(globalThis) : null);
    this._pyodide = options.pyodideInstance || null;
    if (this._pyodide) {
      this.ready = true;
    }
  }

  async _ensurePyodideScriptLoaded() {
    if (typeof this._loadPyodideFn === "function") return this._loadPyodideFn;
    if (typeof globalThis.loadPyodide === "function") return globalThis.loadPyodide;
    if (typeof document === "undefined") {
      throw new Error("Pyodide cannot be loaded without a DOM or loadPyodideFn");
    }

    await new Promise((resolve, reject) => {
      const existing = document.querySelector(`script[src="${this._pyodideUrl}"]`);
      if (existing && typeof globalThis.loadPyodide === "function") {
        resolve();
        return;
      }
      const script = document.createElement("script");
      script.src = this._pyodideUrl;
      script.async = true;
      script.onload = () => resolve();
      script.onerror = () => reject(new Error(`Failed to load ${this._pyodideUrl}`));
      document.head.appendChild(script);
    });

    if (typeof globalThis.loadPyodide !== "function") {
      throw new Error("loadPyodide global missing after script load");
    }
    return globalThis.loadPyodide;
  }

  async init(onProgress = () => {}) {
    if (this.ready && this._pyodide) return;

    onProgress(10, "Pyodide WebAssembly を読み込み中...");
    const loadPy = await this._ensurePyodideScriptLoaded();
    this._pyodide = await loadPy();

    onProgress(24, "NumPy (ブラウザ内PPO推論エンジン) を読み込み中...");
    await this._pyodide.loadPackage("numpy");

    onProgress(35, "実エンジン (src/battle) と659枚データを取得中...");
    const mkdirRecursive = (path) => {
      const parts = path.split("/").slice(0, -1);
      let cur = "";
      for (const p of parts) {
        cur = cur ? `${cur}/${p}` : p;
        try {
          this._pyodide.FS.mkdir(cur);
        } catch (_) {}
      }
    };

    let filesToLoad = this._engineFiles;
    if (this._fetchFn) {
      try {
        const mResp = await this._fetchFn(`./engine_files.json?v=${Date.now()}`, { cache: "no-store" });
        if (mResp.ok) {
          const manifest = await mResp.json();
          if (Array.isArray(manifest) && manifest.length > 0) {
            filesToLoad = manifest.includes("py_bridge.py")
              ? manifest
              : ["py_bridge.py", ...manifest];
          }
        }
      } catch (_) {}
    }

    for (let i = 0; i < filesToLoad.length; i++) {
      const f = filesToLoad[i];
      const resp = await this._fetchFn(`./${f}?v=${Date.now()}`, { cache: "no-store" });
      if (!resp.ok) throw new Error(`Failed to fetch ${f}: ${resp.status}`);
      const txt = await resp.text();
      mkdirRecursive(f);
      this._pyodide.FS.writeFile(f, txt, { encoding: "utf8" });
      onProgress(
        35 + Math.round(((i + 1) / filesToLoad.length) * 45),
        `読み込み中: ${f}`
      );
    }

    onProgress(88, "BattleEngine を初期化中...");
    await this._pyodide.runPythonAsync(`
import importlib, sys
sys.path.insert(0, ".")
importlib.invalidate_caches()
from py_bridge import (
    list_decks_json,
    search_cards_json,
    new_game_json,
    step_action_json,
    undo_step_json,
    inject_card_json,
    get_hotseat_state_json,
    get_preset_deck_cards_json,
    parse_deck_text_json,
    new_custom_game_json,
    load_ppo_model_bytes_json,
    load_ppo_model_file_json,
    list_loaded_ppo_models_json,
    inspect_ppo_eval_json,
    ai_step_json,
)
try:
    from py_bridge import set_manual_mana_players_json
except ImportError:
    pass
try:
    from py_bridge import load_replay_json, seek_replay_json, get_action_history_json
except ImportError:
    pass
`);

    this.ready = true;
    onProgress(98, "Python (Pyodide) エンジン準備完了！");
  }

  _callJson(fnName, ...args) {
    if (!this._pyodide) {
      throw new Error("Pyodide engine is not initialized");
    }
    const fn = this._pyodide.globals.get(fnName);
    if (typeof fn !== "function") {
      throw new Error(`Pyodide bridge function not found: ${fnName}`);
    }
    return JSON.parse(fn(...args));
  }

  listDecks() {
    return this._callJson("list_decks_json");
  }

  async newGame(p0Deck, p1Deck, seed, scenario, revealShields, firstPlayer) {
    return this._callJson(
      "new_game_json",
      p0Deck,
      p1Deck,
      seed,
      scenario,
      Boolean(revealShields),
      firstPlayer
    );
  }

  async newCustomGame(p0Spec, p1Spec, seed, revealShields, firstPlayer) {
    const s0 = typeof p0Spec === "string" ? p0Spec : JSON.stringify(p0Spec);
    const s1 = typeof p1Spec === "string" ? p1Spec : JSON.stringify(p1Spec);
    return this._callJson(
      "new_custom_game_json",
      s0,
      s1,
      seed,
      Boolean(revealShields),
      firstPlayer
    );
  }

  getHotseatState(revealShields = true) {
    return this._callJson("get_hotseat_state_json", Boolean(revealShields));
  }

  async stepAction(actionKey, revealShields = true) {
    return this._callJson("step_action_json", String(actionKey), Boolean(revealShields));
  }

  undoStep(revealShields = true) {
    return this._callJson("undo_step_json", Boolean(revealShields));
  }

  async loadPpoModelBytes(modelId, bytes) {
    return this._callJson("load_ppo_model_bytes_json", String(modelId), bytes);
  }

  async aiStep(aiType, modelId, deterministic, temperature, revealShields) {
    return this._callJson(
      "ai_step_json",
      String(aiType),
      String(modelId || ""),
      Boolean(deterministic),
      Number(temperature || 0),
      Boolean(revealShields)
    );
  }

  getActionHistory() {
    if (!this._pyodide) return [];
    const fn = this._pyodide.globals.get("get_action_history_json");
    if (typeof fn !== "function") return [];
    return JSON.parse(fn());
  }

  searchCards(query = "", limit = 40) {
    return this._callJson("search_cards_json", String(query || ""), Number(limit || 40));
  }

  getPresetDeckCards(deckId) {
    return this._callJson("get_preset_deck_cards_json", String(deckId || ""));
  }

  parseDeckText(rawText) {
    return this._callJson("parse_deck_text_json", String(rawText || ""));
  }

  injectCard(playerId, zone, cardKey, revealShields = true) {
    return this._callJson(
      "inject_card_json",
      Number(playerId),
      String(zone),
      String(cardKey),
      Boolean(revealShields)
    );
  }

  setManualManaPlayers(players) {
    if (!this._pyodide) return { ok: false, manual_mana_players: [] };
    const fn = this._pyodide.globals.get("set_manual_mana_players_json");
    if (typeof fn !== "function") return { ok: false, manual_mana_players: [] };
    const payload = typeof players === "string" ? players : JSON.stringify(players || []);
    return JSON.parse(fn(payload));
  }

  async loadReplay(p0Deck, p1Deck, seed, firstPlayer, actions, revealShields = true) {
    const actionsJson = typeof actions === "string" ? actions : JSON.stringify(actions || []);
    return this._callJson(
      "load_replay_json",
      String(p0Deck),
      String(p1Deck),
      Number(seed || 42),
      Number(firstPlayer || 0),
      actionsJson,
      Boolean(revealShields)
    );
  }

  seekReplay(stepIdx, revealShields = true) {
    return this._callJson("seek_replay_json", Number(stepIdx || 0), Boolean(revealShields));
  }
}

/**
 * Create and initialize an engine adapter, defaulting to `Rust (WASM)` and
 * automatically falling back to lazy-loaded `Python (Pyodide)` if WASM assets
 * are unavailable or fail to initialize.
 *
 * @param {object} [options]
 * @param {"rust"|"pyodide"} [options.preferredEngine="rust"]
 * @param {object} [options.rustOptions]
 * @param {object} [options.pyodideOptions]
 * @param {Function} [options.onProgress]
 * @returns {Promise<{adapter: EngineAdapter, activeEngine: "rust"|"pyodide", fellBackFromRust: boolean, fallbackReason: string|null}>}
 */
export async function createEngineAdapter(options = {}) {
  const preferred = options.preferredEngine === "pyodide" ? "pyodide" : "rust";
  const onProgress = options.onProgress || (() => {});

  if (preferred === "pyodide") {
    const pyAdapter = new PyodideAdapter(options.pyodideOptions || {});
    await pyAdapter.init(onProgress);
    return {
      adapter: pyAdapter,
      activeEngine: "pyodide",
      fellBackFromRust: false,
      fallbackReason: null,
    };
  }

  const rustAdapter = new RustWasmAdapter(options.rustOptions || {});
  try {
    await rustAdapter.init(onProgress);
    return {
      adapter: rustAdapter,
      activeEngine: "rust",
      fellBackFromRust: false,
      fallbackReason: null,
    };
  } catch (err) {
    const reason = String(err?.message || err || "WASM unavailable");
    onProgress(8, "WASM未配置のため Python (Pyodide) へ自動フォールバック中...");
    const pyAdapter = new PyodideAdapter(options.pyodideOptions || {});
    await pyAdapter.init(onProgress);
    return {
      adapter: pyAdapter,
      activeEngine: "pyodide",
      fellBackFromRust: true,
      fallbackReason: reason,
    };
  }
}
