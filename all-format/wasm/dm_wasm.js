/* @ts-self-types="./dm_wasm.d.ts" */

/**
 * Browser-facing `wasm-bindgen` duel & zero-copy neural inference handle.
 */
export class WasmBattleEnv {
    static __wrap(ptr) {
        const obj = Object.create(WasmBattleEnv.prototype);
        obj.__wbg_ptr = ptr;
        WasmBattleEnvFinalization.register(obj, obj.__wbg_ptr, obj);
        return obj;
    }
    __destroy_into_raw() {
        const ptr = this.__wbg_ptr;
        this.__wbg_ptr = 0;
        WasmBattleEnvFinalization.unregister(this);
        return ptr;
    }
    free() {
        const ptr = this.__destroy_into_raw();
        wasm.__wbg_wasmbattleenv_free(ptr, 0);
    }
    /**
     * Return recorded action history as a JSON array of strings.
     * @returns {string}
     */
    action_history_json() {
        let deferred1_0;
        let deferred1_1;
        try {
            const ret = wasm.wasmbattleenv_action_history_json(this.__wbg_ptr);
            deferred1_0 = ret[0];
            deferred1_1 = ret[1];
            return getStringFromWasm0(ret[0], ret[1]);
        } finally {
            wasm.__wbindgen_free(deferred1_0, deferred1_1, 1);
        }
    }
    /**
     * @returns {number}
     */
    belief_extra_dim() {
        const ret = wasm.wasmbattleenv_belief_extra_dim(this.__wbg_ptr);
        return ret >>> 0;
    }
    /**
     * @returns {number}
     */
    belief_extra_ptr() {
        const ret = wasm.wasmbattleenv_belief_extra_ptr(this.__wbg_ptr);
        return ret >>> 0;
    }
    /**
     * Return available catalog decks (`deck_id`, `name`, `archetype`) as JSON.
     * @returns {string}
     */
    deck_names_json() {
        let deferred2_0;
        let deferred2_1;
        try {
            const ret = wasm.wasmbattleenv_deck_names_json(this.__wbg_ptr);
            var ptr1 = ret[0];
            var len1 = ret[1];
            if (ret[3]) {
                ptr1 = 0; len1 = 0;
                throw takeFromExternrefTable0(ret[2]);
            }
            deferred2_0 = ptr1;
            deferred2_1 = len1;
            return getStringFromWasm0(ptr1, len1);
        } finally {
            wasm.__wbindgen_free(deferred2_0, deferred2_1, 1);
        }
    }
    /**
     * Re-encode the current observation into the fixed linear-memory buffer (zero allocation).
     */
    encode_current_obs() {
        const ret = wasm.wasmbattleenv_encode_current_obs(this.__wbg_ptr);
        if (ret[1]) {
            throw takeFromExternrefTable0(ret[0]);
        }
    }
    /**
     * Encode the active player's observation into legacy v4 (`1854d`/`76a`) or v5 (`4190d`/`80a`)
     * linear memory buffers, returning the float length.
     * @param {string} obs_version
     * @param {number | null} [obs_dim]
     * @returns {number}
     */
    encode_legacy_obs(obs_version, obs_dim) {
        const val2 = +(isLikeNone(obs_dim) ? Number.MAX_SAFE_INTEGER : (obs_dim) >>> 0);
        const ptr0 = passStringToWasm0(obs_version, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len0 = WASM_VECTOR_LEN;
        const ret = wasm.wasmbattleenv_encode_legacy_obs(this.__wbg_ptr, ptr0, len0, val2);
        if (ret[2]) {
            throw takeFromExternrefTable0(ret[1]);
        }
        return ret[0] >>> 0;
    }
    /**
     * @returns {number}
     */
    static external_obs_dim() {
        const ret = wasm.wasmbattleenv_external_obs_dim();
        return ret >>> 0;
    }
    /**
     * @returns {number}
     */
    external_obs_ptr() {
        const ret = wasm.wasmbattleenv_external_obs_ptr(this.__wbg_ptr);
        return ret >>> 0;
    }
    /**
     * @returns {number}
     */
    static global_dim() {
        const ret = wasm.wasmbattleenv_global_dim();
        return ret >>> 0;
    }
    /**
     * @returns {number}
     */
    static global_id_slots() {
        const ret = wasm.wasmbattleenv_global_id_slots();
        return ret >>> 0;
    }
    /**
     * @returns {number}
     */
    global_ids_ptr() {
        const ret = wasm.wasmbattleenv_global_ids_ptr(this.__wbg_ptr);
        return ret >>> 0;
    }
    /**
     * @returns {number}
     */
    global_ptr() {
        const ret = wasm.wasmbattleenv_global_ptr(this.__wbg_ptr);
        return ret >>> 0;
    }
    /**
     * Return the full Hotseat / Sandbox UI state JSON matching `pages/battle.html`.
     * @param {boolean} reveal_shields
     * @returns {string}
     */
    hotseat_state_json(reveal_shields) {
        let deferred2_0;
        let deferred2_1;
        try {
            const ret = wasm.wasmbattleenv_hotseat_state_json(this.__wbg_ptr, reveal_shields);
            var ptr1 = ret[0];
            var len1 = ret[1];
            if (ret[3]) {
                ptr1 = 0; len1 = 0;
                throw takeFromExternrefTable0(ret[2]);
            }
            deferred2_0 = ptr1;
            deferred2_1 = len1;
            return getStringFromWasm0(ptr1, len1);
        } finally {
            wasm.__wbindgen_free(deferred2_0, deferred2_1, 1);
        }
    }
    /**
     * Inject a card by `def_id` into a player's zone (`hand`, `mana`, `battle_zone`, `shields`, `graveyard`, `deck_top`).
     * @param {number} player_id
     * @param {string} zone
     * @param {number} def_id
     */
    inject_card(player_id, zone, def_id) {
        const val2 = +player_id;
        const val3 = +def_id;
        const ptr0 = passStringToWasm0(zone, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len0 = WASM_VECTOR_LEN;
        const ret = wasm.wasmbattleenv_inject_card(this.__wbg_ptr, val2, ptr0, len0, val3);
        if (ret[1]) {
            throw takeFromExternrefTable0(ret[0]);
        }
    }
    /**
     * @returns {number}
     */
    legacy_mask_len() {
        const ret = wasm.wasmbattleenv_legacy_mask_len(this.__wbg_ptr);
        return ret >>> 0;
    }
    /**
     * @returns {number}
     */
    legacy_mask_ptr() {
        const ret = wasm.wasmbattleenv_legacy_mask_ptr(this.__wbg_ptr);
        return ret >>> 0;
    }
    /**
     * @returns {number}
     */
    legacy_obs_len() {
        const ret = wasm.wasmbattleenv_legacy_obs_len(this.__wbg_ptr);
        return ret >>> 0;
    }
    /**
     * @returns {number}
     */
    legacy_obs_ptr() {
        const ret = wasm.wasmbattleenv_legacy_obs_ptr(this.__wbg_ptr);
        return ret >>> 0;
    }
    /**
     * Return the current legal actions (aligned with `option_idx`) as JSON.
     * @returns {string}
     */
    legal_actions_json() {
        let deferred2_0;
        let deferred2_1;
        try {
            const ret = wasm.wasmbattleenv_legal_actions_json(this.__wbg_ptr);
            var ptr1 = ret[0];
            var len1 = ret[1];
            if (ret[3]) {
                ptr1 = 0; len1 = 0;
                throw takeFromExternrefTable0(ret[2]);
            }
            deferred2_0 = ptr1;
            deferred2_1 = len1;
            return getStringFromWasm0(ptr1, len1);
        } finally {
            wasm.__wbindgen_free(deferred2_0, deferred2_1, 1);
        }
    }
    /**
     * @returns {number}
     */
    static max_tokens() {
        const ret = wasm.wasmbattleenv_max_tokens();
        return ret >>> 0;
    }
    /**
     * Construct an All-Format (Original & Advance) WASM battle environment.
     * @param {string} catalog_json
     * @param {string} decks_json
     * @returns {WasmBattleEnv}
     */
    static new_from_all_format_json(catalog_json, decks_json) {
        let ptr0, len0, ptr1, len1;
        try {
            ptr0 = passStringToWasm0(catalog_json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            len0 = WASM_VECTOR_LEN;
            ptr1 = passStringToWasm0(decks_json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            len1 = WASM_VECTOR_LEN;
        } catch (e) {
            if (ptr1) { wasm.__wbindgen_free(ptr1, len1 * 1, 1); }
            if (ptr0) { wasm.__wbindgen_free(ptr0, len0 * 1, 1); }
            throw e;
        }
        const ret = wasm.wasmbattleenv_new_from_all_format_json(ptr0, len0, ptr1, len1);
        if (ret[2]) {
            throw takeFromExternrefTable0(ret[1]);
        }
        return WasmBattleEnv.__wrap(ret[0]);
    }
    /**
     * Construct an All-Format WASM battle environment with the Dirichlet belief plugin enabled.
     * @param {string} catalog_json
     * @param {string} decks_json
     * @returns {WasmBattleEnv}
     */
    static new_from_all_format_json_with_belief(catalog_json, decks_json) {
        let ptr0, len0, ptr1, len1;
        try {
            ptr0 = passStringToWasm0(catalog_json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            len0 = WASM_VECTOR_LEN;
            ptr1 = passStringToWasm0(decks_json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            len1 = WASM_VECTOR_LEN;
        } catch (e) {
            if (ptr1) { wasm.__wbindgen_free(ptr1, len1 * 1, 1); }
            if (ptr0) { wasm.__wbindgen_free(ptr0, len0 * 1, 1); }
            throw e;
        }
        const ret = wasm.wasmbattleenv_new_from_all_format_json_with_belief(ptr0, len0, ptr1, len1);
        if (ret[2]) {
            throw takeFromExternrefTable0(ret[1]);
        }
        return WasmBattleEnv.__wrap(ret[0]);
    }
    /**
     * Construct a new WASM battle environment from `catalog.json` text.
     * @param {string} catalog_json
     * @returns {WasmBattleEnv}
     */
    static new_from_catalog_json(catalog_json) {
        const ptr0 = passStringToWasm0(catalog_json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len0 = WASM_VECTOR_LEN;
        const ret = wasm.wasmbattleenv_new_from_catalog_json(ptr0, len0);
        if (ret[2]) {
            throw takeFromExternrefTable0(ret[1]);
        }
        return WasmBattleEnv.__wrap(ret[0]);
    }
    /**
     * Construct a new WASM battle environment with the 2-layer Dirichlet belief plugin enabled.
     * @param {string} catalog_json
     * @returns {WasmBattleEnv}
     */
    static new_from_catalog_json_with_belief(catalog_json) {
        const ptr0 = passStringToWasm0(catalog_json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len0 = WASM_VECTOR_LEN;
        const ret = wasm.wasmbattleenv_new_from_catalog_json_with_belief(ptr0, len0);
        if (ret[2]) {
            throw takeFromExternrefTable0(ret[1]);
        }
        return WasmBattleEnv.__wrap(ret[0]);
    }
    /**
     * @returns {number}
     */
    num_options() {
        const ret = wasm.wasmbattleenv_num_options(this.__wbg_ptr);
        return ret >>> 0;
    }
    /**
     * @returns {number}
     */
    num_tokens() {
        const ret = wasm.wasmbattleenv_num_tokens(this.__wbg_ptr);
        return ret >>> 0;
    }
    /**
     * @returns {number}
     */
    option_mask_ptr() {
        const ret = wasm.wasmbattleenv_option_mask_ptr(this.__wbg_ptr);
        return ret >>> 0;
    }
    /**
     * Return the current active player's strictly zero-leak public game state as JSON.
     * @returns {string}
     */
    public_state_json() {
        let deferred2_0;
        let deferred2_1;
        try {
            const ret = wasm.wasmbattleenv_public_state_json(this.__wbg_ptr);
            var ptr1 = ret[0];
            var len1 = ret[1];
            if (ret[3]) {
                ptr1 = 0; len1 = 0;
                throw takeFromExternrefTable0(ret[2]);
            }
            deferred2_0 = ptr1;
            deferred2_1 = len1;
            return getStringFromWasm0(ptr1, len1);
        } finally {
            wasm.__wbindgen_free(deferred2_0, deferred2_1, 1);
        }
    }
    /**
     * Return the strictly zero-leak public game state from `perspective` (`0` or `1`) as JSON.
     * @param {number} perspective
     * @returns {string}
     */
    public_state_json_for(perspective) {
        let deferred2_0;
        let deferred2_1;
        try {
            const ret = wasm.wasmbattleenv_public_state_json_for(this.__wbg_ptr, perspective);
            var ptr1 = ret[0];
            var len1 = ret[1];
            if (ret[3]) {
                ptr1 = 0; len1 = 0;
                throw takeFromExternrefTable0(ret[2]);
            }
            deferred2_0 = ptr1;
            deferred2_1 = len1;
            return getStringFromWasm0(ptr1, len1);
        } finally {
            wasm.__wbindgen_free(deferred2_0, deferred2_1, 1);
        }
    }
    /**
     * Reset the match with two named decks and a deterministic `seed`, encoding the initial
     * observation into linear memory.
     * @param {string} p0_deck_name
     * @param {string} p1_deck_name
     * @param {bigint} seed
     * @param {number | null} [first_player]
     */
    reset(p0_deck_name, p1_deck_name, seed, first_player) {
        const val3 = BigInt.asIntN(64, seed);
        const val4 = +(isLikeNone(first_player) ? 0xFFFFFF : first_player);
        let ptr0, len0, ptr1, len1;
        try {
            ptr0 = passStringToWasm0(p0_deck_name, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            len0 = WASM_VECTOR_LEN;
            ptr1 = passStringToWasm0(p1_deck_name, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            len1 = WASM_VECTOR_LEN;
        } catch (e) {
            if (ptr1) { wasm.__wbindgen_free(ptr1, len1 * 1, 1); }
            if (ptr0) { wasm.__wbindgen_free(ptr0, len0 * 1, 1); }
            throw e;
        }
        const ret = wasm.wasmbattleenv_reset(this.__wbg_ptr, ptr0, len0, ptr1, len1, val3, val4);
        if (ret[1]) {
            throw takeFromExternrefTable0(ret[0]);
        }
    }
    /**
     * Reset the match with two custom 40-card `def_id` JSON arrays and a deterministic `seed`.
     * @param {string} p0_def_ids_json
     * @param {string} p1_def_ids_json
     * @param {bigint} seed
     * @param {number | null} [first_player]
     */
    reset_custom_decks(p0_def_ids_json, p1_def_ids_json, seed, first_player) {
        const val3 = BigInt.asIntN(64, seed);
        const val4 = +(isLikeNone(first_player) ? 0xFFFFFF : first_player);
        let ptr0, len0, ptr1, len1;
        try {
            ptr0 = passStringToWasm0(p0_def_ids_json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            len0 = WASM_VECTOR_LEN;
            ptr1 = passStringToWasm0(p1_def_ids_json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            len1 = WASM_VECTOR_LEN;
        } catch (e) {
            if (ptr1) { wasm.__wbindgen_free(ptr1, len1 * 1, 1); }
            if (ptr0) { wasm.__wbindgen_free(ptr0, len0 * 1, 1); }
            throw e;
        }
        const ret = wasm.wasmbattleenv_reset_custom_decks(this.__wbg_ptr, ptr0, len0, ptr1, len1, val3, val4);
        if (ret[1]) {
            throw takeFromExternrefTable0(ret[0]);
        }
    }
    /**
     * @param {number} action_id
     * @returns {number}
     */
    resolve_legacy_action(action_id) {
        const ret = wasm.wasmbattleenv_resolve_legacy_action(this.__wbg_ptr, action_id);
        return ret;
    }
    /**
     * Load build-time baked 48-dim card features JSON for legacy v4/v5 PPO models.
     * @param {string} json
     * @returns {number}
     */
    set_legacy_card_features_json(json) {
        const ptr0 = passStringToWasm0(json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len0 = WASM_VECTOR_LEN;
        const ret = wasm.wasmbattleenv_set_legacy_card_features_json(this.__wbg_ptr, ptr0, len0);
        if (ret[2]) {
            throw takeFromExternrefTable0(ret[1]);
        }
        return ret[0] >>> 0;
    }
    /**
     * Step the match by `option_idx` (`0..num_options`) and return a JSON step summary.
     * @param {number} option_idx
     * @returns {string}
     */
    step_option(option_idx) {
        let deferred2_0;
        let deferred2_1;
        try {
            const ret = wasm.wasmbattleenv_step_option(this.__wbg_ptr, option_idx);
            var ptr1 = ret[0];
            var len1 = ret[1];
            if (ret[3]) {
                ptr1 = 0; len1 = 0;
                throw takeFromExternrefTable0(ret[2]);
            }
            deferred2_0 = ptr1;
            deferred2_1 = len1;
            return getStringFromWasm0(ptr1, len1);
        } finally {
            wasm.__wbindgen_free(deferred2_0, deferred2_1, 1);
        }
    }
    /**
     * @returns {number}
     */
    static token_feat_dim() {
        const ret = wasm.wasmbattleenv_token_feat_dim();
        return ret >>> 0;
    }
    /**
     * @returns {number}
     */
    static token_id_slots() {
        const ret = wasm.wasmbattleenv_token_id_slots();
        return ret >>> 0;
    }
    /**
     * @returns {number}
     */
    token_ids_ptr() {
        const ret = wasm.wasmbattleenv_token_ids_ptr(this.__wbg_ptr);
        return ret >>> 0;
    }
    /**
     * @returns {number}
     */
    token_mask_ptr() {
        const ret = wasm.wasmbattleenv_token_mask_ptr(this.__wbg_ptr);
        return ret >>> 0;
    }
    /**
     * @returns {number}
     */
    tokens_ptr() {
        const ret = wasm.wasmbattleenv_tokens_ptr(this.__wbg_ptr);
        return ret >>> 0;
    }
    /**
     * Undo the most recent step or sandbox card injection.
     * @returns {boolean}
     */
    undo_step() {
        const ret = wasm.wasmbattleenv_undo_step(this.__wbg_ptr);
        if (ret[2]) {
            throw takeFromExternrefTable0(ret[1]);
        }
        return ret[0] !== 0;
    }
}
if (Symbol.dispose) WasmBattleEnv.prototype[Symbol.dispose] = WasmBattleEnv.prototype.free;
function __wbg_get_imports() {
    const import0 = {
        __proto__: null,
        __wbg___wbindgen_throw_4c88d8bf264fd984: function(arg0, arg1) {
            throw new Error(getStringFromWasm0(arg0, arg1));
        },
        __wbindgen_generic_0000000000000001: function(arg0, arg1) {
            // Cast intrinsic for `Ref(String) -> Externref`.
            const ret = getStringFromWasm0(arg0, arg1);
            return ret;
        },
        __wbindgen_init_externref_table: function() {
            const table = wasm.__wbindgen_externrefs;
            table.set(0, undefined);
            table.set(1024, undefined);
            table.set(1025, null);
            table.set(1026, true);
            table.set(1027, false);
        },
    };
    return {
        __proto__: null,
        "./dm_wasm_bg.js": import0,
    };
}

const WasmBattleEnvFinalization = (typeof FinalizationRegistry === 'undefined')
    ? { register: () => {}, unregister: () => {} }
    : new FinalizationRegistry(ptr => wasm.__wbg_wasmbattleenv_free(ptr, 1));

function getStringFromWasm0(ptr, len) {
    ptr = ptr >>> 0;
    return decodeText(getUint8ArrayMemory0().subarray(ptr, ptr + len));
}

let cachedUint8ArrayMemory0 = null;
function getUint8ArrayMemory0() {
    if (cachedUint8ArrayMemory0 === null || cachedUint8ArrayMemory0.byteLength === 0) {
        cachedUint8ArrayMemory0 = new Uint8Array(wasm.memory.buffer);
    }
    return cachedUint8ArrayMemory0;
}

function isLikeNone(x) {
    return x === undefined || x === null;
}

function passStringToWasm0(arg, malloc, realloc) {
    if (realloc === undefined) {
        const buf = cachedTextEncoder.encode(arg);
        const ptr = malloc(buf.length, 1) >>> 0;
        getUint8ArrayMemory0().subarray(ptr, ptr + buf.length).set(buf);
        WASM_VECTOR_LEN = buf.length;
        return ptr;
    }

    let len = arg.length;
    let ptr = malloc(len, 1) >>> 0;

    const mem = getUint8ArrayMemory0();

    let offset = 0;

    for (; offset < len; offset++) {
        const code = arg.charCodeAt(offset);
        if (code > 0x7F) break;
        mem[ptr + offset] = code;
    }
    if (offset !== len) {
        if (offset !== 0) {
            arg = arg.slice(offset);
        }
        ptr = realloc(ptr, len, len = offset + arg.length * 3, 1) >>> 0;
        const view = getUint8ArrayMemory0().subarray(ptr + offset, ptr + len);
        const ret = cachedTextEncoder.encodeInto(arg, view);

        offset += ret.written;
        ptr = realloc(ptr, len, offset, 1) >>> 0;
    }

    WASM_VECTOR_LEN = offset;
    return ptr;
}

function takeFromExternrefTable0(idx) {
    const value = wasm.__wbindgen_externrefs.get(idx);
    wasm.__externref_table_dealloc(idx);
    return value;
}

let cachedTextDecoder = new TextDecoder('utf-8', { ignoreBOM: true });
cachedTextDecoder.decode();
const MAX_SAFARI_DECODE_BYTES = 2146435072;
let numBytesDecoded = 0;
function decodeText(bytes) {
    numBytesDecoded += bytes.length;
    if (numBytesDecoded >= MAX_SAFARI_DECODE_BYTES) {
        cachedTextDecoder = new TextDecoder('utf-8', { ignoreBOM: true });
        cachedTextDecoder.decode();
        numBytesDecoded = bytes.length;
    }
    return cachedTextDecoder.decode(bytes);
}

const cachedTextEncoder = new TextEncoder();

if (!('encodeInto' in cachedTextEncoder)) {
    cachedTextEncoder.encodeInto = function (arg, view) {
        const buf = cachedTextEncoder.encode(arg);
        view.set(buf);
        return {
            read: arg.length,
            written: buf.length
        };
    };
}

let WASM_VECTOR_LEN = 0;

let wasmModule, wasmInstance, wasm;
function __wbg_finalize_init(instance, module) {
    wasmInstance = instance;
    wasm = instance.exports;
    wasmModule = module;
    cachedUint8ArrayMemory0 = null;
    wasm.__wbindgen_start();
    return wasm;
}

async function __wbg_load(module, imports) {
    if (typeof Response === 'function' && module instanceof Response) {
        if (!module.ok) {
            throw new Error(`failed to fetch Wasm: ${module.status} ${module.statusText} fetching '${module.url}'`);
        }

        if (typeof WebAssembly.instantiateStreaming === 'function') {
            try {
                return await WebAssembly.instantiateStreaming(module, imports);
            } catch (e) {
                const validResponse = expectedResponseType(module.type);

                if (validResponse && module.headers.get('Content-Type') !== 'application/wasm') {
                    console.warn("`WebAssembly.instantiateStreaming` failed because your server does not serve Wasm with `application/wasm` MIME type. Falling back to `WebAssembly.instantiate` which is slower. Original error:\n", e);

                } else { throw e; }
            }
        }

        const bytes = await module.arrayBuffer();
        return await WebAssembly.instantiate(bytes, imports);
    } else {
        const instance = await WebAssembly.instantiate(module, imports);

        if (instance instanceof WebAssembly.Instance) {
            return { instance, module };
        } else {
            return instance;
        }
    }

    function expectedResponseType(type) {
        switch (type) {
            case 'basic': case 'cors': case 'default': return true;
        }
        return false;
    }
}

function initSync(module) {
    if (wasm !== undefined) return wasm;


    if (module !== undefined) {
        if (Object.getPrototypeOf(module) === Object.prototype) {
            ({module} = module)
        } else {
            console.warn('using deprecated parameters for `initSync()`; pass a single object instead')
        }
    }

    const imports = __wbg_get_imports();
    if (!(module instanceof WebAssembly.Module)) {
        module = new WebAssembly.Module(module);
    }
    const instance = new WebAssembly.Instance(module, imports);
    return __wbg_finalize_init(instance, module);
}

let __wbg_init_promise;
async function __wbg_init(module_or_path) {
    if (wasm !== undefined) return wasm;
    if (__wbg_init_promise === undefined) {
        __wbg_init_promise = __wbg_init_once(module_or_path);
        __wbg_init_promise.catch(() => { __wbg_init_promise = undefined; });
    }
    return __wbg_init_promise;
}

async function __wbg_init_once(module_or_path) {

    if (module_or_path !== undefined) {
        if (Object.getPrototypeOf(module_or_path) === Object.prototype) {
            ({module_or_path} = module_or_path)
        } else {
            console.warn('using deprecated parameters for the initialization function; pass a single object instead')
        }
    }

    if (module_or_path === undefined) {
        module_or_path = new URL('dm_wasm_bg.wasm', import.meta.url);
    }
    const imports = __wbg_get_imports();

    if (typeof module_or_path === 'string' || (typeof Request === 'function' && module_or_path instanceof Request) || (typeof URL === 'function' && module_or_path instanceof URL)) {
        module_or_path = fetch(module_or_path);
    }

    const { instance, module } = await __wbg_load(await module_or_path, imports);

    return __wbg_finalize_init(instance, module);
}

export { initSync, __wbg_init as default };
