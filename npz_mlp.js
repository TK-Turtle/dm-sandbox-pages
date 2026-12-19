/**
 * Pure-JS zero-dependency `.npz` MaskablePPO MLP inference engine for browser & Node.js.
 *
 * Numerical parity target: `src/ai/numpy_ppo_inference.py` (`NumpyMaskablePPOAgent`).
 * Supports:
 *   - Pure-JS ZIP reader: STORED (method 0) and DEFLATE (method 8 via Web DecompressionStream
 *     'deflate-raw', with Node.js `node:zlib` fallback only if DecompressionStream is unavailable)
 *   - Pure-JS `.npy` v1/v2/v3 parser: `<f2` (IEEE 754 float16 -> float32), `<f4`, `<f8`,
 *     `<i4`, `<i8`, `|u1`, and Unicode/byte strings (`<U...` / `|S...`)
 *   - Asymmetric / standard MaskablePPO Actor MLP, LayerNorm (float64 mean/var, eps=1e-5),
 *     activations (`tanh`, `relu`, `sigmoid`, `silu`, `gelu`, `elu`, `leaky_relu`, `identity`),
 *     optional `belief_head`, optional `obs_value_head`
 *   - Strict action masking (`-1e8`), NaN/Inf-safe valid-only softmax, deterministic argmax,
 *     and temperature / top-k sampling
 */

export const MASK_NEG_INF = -1e8;

const OBS_DIM_TO_VERSION = new Map([
  [4190, 'v5'],
  [1925, 'v4b'],
  [1854, 'v4'],
  [1566, 'v3'],
  [1002, 'v3_ext'],
  [938, 'v2'],
  [690, 'v1'],
  [288, 'legacy_288'],
]);

const UTF8_DECODER = new TextDecoder('utf-8');
const LATIN1_DECODER = new TextDecoder('latin1');

// ---------------------------------------------------------------------------
// IEEE 754 binary16 (float16) -> float32 bit-exact decoder + lazy 64K LUT
// ---------------------------------------------------------------------------

const _f32Buf = new ArrayBuffer(4);
const _f32U32 = new Uint32Array(_f32Buf);
const _f32F32 = new Float32Array(_f32Buf);

/**
 * Decode a single IEEE 754 binary16 (uint16 bits) into a JS float32 number.
 * Handles normals, subnormals, +/-0, +/-Infinity, and NaN bit-exactly.
 * @param {number} h - 16-bit unsigned integer
 * @returns {number}
 */
export function float16ToFloat32(h) {
  const sign = (h & 0x8000) << 16;
  const exp = (h >> 10) & 0x1f;
  const frac = h & 0x03ff;
  let bits;
  if (exp === 0) {
    if (frac === 0) {
      bits = sign;
    } else {
      let m = frac;
      let e = -14;
      while ((m & 0x0400) === 0) {
        m <<= 1;
        e -= 1;
      }
      m &= 0x03ff;
      bits = sign | ((e + 127) << 23) | (m << 13);
    }
  } else if (exp === 0x1f) {
    bits = sign | 0x7f800000 | (frac << 13);
  } else {
    bits = sign | ((exp - 15 + 127) << 23) | (frac << 13);
  }
  _f32U32[0] = bits;
  return _f32F32[0];
}

let _f16Lut = null;
function getFloat16Lut() {
  if (_f16Lut === null) {
    const lut = new Float32Array(65536);
    for (let i = 0; i < 65536; i++) {
      lut[i] = float16ToFloat32(i);
    }
    _f16Lut = lut;
  }
  return _f16Lut;
}

// ---------------------------------------------------------------------------
// Pure-JS ZIP parser (STORED = 0, DEFLATE = 8)
// ---------------------------------------------------------------------------

function toUint8Array(input) {
  if (input instanceof Uint8Array) {
    return input;
  }
  if (input instanceof ArrayBuffer) {
    return new Uint8Array(input);
  }
  if (ArrayBuffer.isView(input)) {
    return new Uint8Array(input.buffer, input.byteOffset, input.byteLength);
  }
  throw new TypeError('Expected Uint8Array, ArrayBuffer, or ArrayBufferView.');
}

let _supportsDeflateRawStream = null;
function hasDeflateRawStream() {
  if (_supportsDeflateRawStream !== null) {
    return _supportsDeflateRawStream;
  }
  if (typeof DecompressionStream === 'undefined') {
    _supportsDeflateRawStream = false;
    return false;
  }
  try {
    new DecompressionStream('deflate-raw');
    _supportsDeflateRawStream = true;
  } catch {
    _supportsDeflateRawStream = false;
  }
  return _supportsDeflateRawStream;
}

async function inflateRaw(compressedBytes) {
  if (hasDeflateRawStream()) {
    const ds = new DecompressionStream('deflate-raw');
    const writer = ds.writable.getWriter();
    const reader = ds.readable.getReader();

    // Write and close concurrently with reading to avoid backpressure deadlock.
    const writePromise = writer.write(compressedBytes).then(() => writer.close());
    const chunks = [];
    let totalLen = 0;
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      chunks.push(value);
      totalLen += value.byteLength;
    }
    await writePromise;

    const out = new Uint8Array(totalLen);
    let offset = 0;
    for (const chunk of chunks) {
      out.set(chunk, offset);
      offset += chunk.byteLength;
    }
    return out;
  }

  // Fallback for Node.js environments lacking DecompressionStream('deflate-raw') (e.g. Node 18).
  const zlib = await import('node:zlib');
  const buf = zlib.inflateRawSync(compressedBytes);
  return new Uint8Array(buf.buffer, buf.byteOffset, buf.byteLength);
}

/**
 * Parse a ZIP archive into a Map<filename, Uint8Array>.
 * Supports STORED (method 0) and DEFLATE (method 8).
 * @param {Uint8Array|ArrayBuffer|ArrayBufferView} zipInput
 * @returns {Promise<Map<string, Uint8Array>>}
 */
export async function parseZip(zipInput) {
  const bytes = toUint8Array(zipInput);
  const len = bytes.byteLength;
  if (len < 22) {
    throw new Error('Invalid ZIP archive: file too small.');
  }
  const view = new DataView(bytes.buffer, bytes.byteOffset, len);

  // Locate End of Central Directory (EOCD) record: signature 0x06054b50
  const minEocdPos = Math.max(0, len - 22 - 65535);
  let eocdPos = -1;
  for (let pos = len - 22; pos >= minEocdPos; pos--) {
    if (view.getUint32(pos, true) === 0x06054b50) {
      const commentLen = view.getUint16(pos + 20, true);
      if (pos + 22 + commentLen === len) {
        eocdPos = pos;
        break;
      }
    }
  }
  if (eocdPos < 0) {
    throw new Error('Invalid ZIP archive: End of Central Directory not found.');
  }

  const totalEntries = view.getUint16(eocdPos + 10, true);
  const cdOffset = view.getUint32(eocdPos + 16, true);

  const tasks = [];
  let p = cdOffset;
  for (let i = 0; i < totalEntries; i++) {
    if (p + 46 > len || view.getUint32(p, true) !== 0x02014b50) {
      throw new Error(`Invalid ZIP central directory entry at offset ${p}.`);
    }
    const method = view.getUint16(p + 10, true);
    const compressedSize = view.getUint32(p + 20, true);
    const uncompressedSize = view.getUint32(p + 24, true);
    const nameLen = view.getUint16(p + 28, true);
    const extraLen = view.getUint16(p + 30, true);
    const commentLen = view.getUint16(p + 32, true);
    const localHeaderOffset = view.getUint32(p + 42, true);

    const name = UTF8_DECODER.decode(bytes.subarray(p + 46, p + 46 + nameLen));
    p += 46 + nameLen + extraLen + commentLen;

    if (localHeaderOffset + 30 > len || view.getUint32(localHeaderOffset, true) !== 0x04034b50) {
      throw new Error(`Invalid ZIP local header for '${name}' at offset ${localHeaderOffset}.`);
    }
    const lhNameLen = view.getUint16(localHeaderOffset + 26, true);
    const lhExtraLen = view.getUint16(localHeaderOffset + 28, true);
    const dataStart = localHeaderOffset + 30 + lhNameLen + lhExtraLen;
    const dataEnd = dataStart + compressedSize;
    if (dataEnd > len) {
      throw new Error(`Truncated ZIP entry '${name}'.`);
    }

    const compressedSlice = bytes.subarray(dataStart, dataEnd);
    if (method === 0) {
      tasks.push(Promise.resolve([name, compressedSlice.slice()]));
    } else if (method === 8) {
      tasks.push(
        inflateRaw(compressedSlice).then((decompressed) => {
          if (uncompressedSize !== 0xffffffff && decompressed.byteLength !== uncompressedSize) {
            throw new Error(
              `ZIP size mismatch for '${name}': expected ${uncompressedSize}, got ${decompressed.byteLength}.`,
            );
          }
          return [name, decompressed];
        }),
      );
    } else {
      throw new Error(`Unsupported ZIP compression method ${method} for '${name}'.`);
    }
  }

  const entries = await Promise.all(tasks);
  return new Map(entries);
}

// ---------------------------------------------------------------------------
// Pure-JS `.npy` v1/v2/v3 parser
// ---------------------------------------------------------------------------

function decodeUcs4String(view, byteOffset, codePointCount, littleEndian) {
  let end = codePointCount;
  while (end > 0 && view.getUint32(byteOffset + (end - 1) * 4, littleEndian) === 0) {
    end -= 1;
  }
  if (end === 0) return '';
  const parts = [];
  const CHUNK = 1024;
  const codePoints = new Array(Math.min(CHUNK, end));
  for (let i = 0; i < end; i += CHUNK) {
    const n = Math.min(CHUNK, end - i);
    codePoints.length = n;
    for (let j = 0; j < n; j++) {
      codePoints[j] = view.getUint32(byteOffset + (i + j) * 4, littleEndian);
    }
    parts.push(String.fromCodePoint(...codePoints));
  }
  return parts.join('');
}

function decodeByteString(bytes, offset, length) {
  let end = length;
  while (end > 0 && bytes[offset + end - 1] === 0) {
    end -= 1;
  }
  if (end === 0) return '';
  return UTF8_DECODER.decode(bytes.subarray(offset, offset + end));
}

function transpose2D(data, rows, cols) {
  const Ctor = data.constructor;
  const out = new Ctor(rows * cols);
  for (let r = 0; r < rows; r++) {
    for (let c = 0; c < cols; c++) {
      out[r * cols + c] = data[c * rows + r];
    }
  }
  return out;
}

/**
 * Parse a NumPy `.npy` (v1.0, v2.0, v3.0) binary buffer.
 * @param {Uint8Array|ArrayBuffer|ArrayBufferView} npyInput
 * @returns {{ dtype: string, shape: number[], fortranOrder: boolean, data: TypedArray|string|string[] }}
 */
export function parseNpy(npyInput) {
  const bytes = toUint8Array(npyInput);
  if (
    bytes.byteLength < 10 ||
    bytes[0] !== 0x93 ||
    bytes[1] !== 0x4e ||
    bytes[2] !== 0x55 ||
    bytes[3] !== 0x4d ||
    bytes[4] !== 0x50 ||
    bytes[5] !== 0x59
  ) {
    throw new Error('Invalid .npy file: missing \\x93NUMPY magic header.');
  }

  const major = bytes[6];
  const minor = bytes[7];
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);

  let headerLen;
  let headerStart;
  if (major === 1) {
    headerLen = view.getUint16(8, true);
    headerStart = 10;
  } else if (major === 2 || major === 3) {
    if (bytes.byteLength < 12) {
      throw new Error('Invalid .npy v2/v3 file: truncated header length.');
    }
    headerLen = view.getUint32(8, true);
    headerStart = 12;
  } else {
    throw new Error(`Unsupported .npy version: ${major}.${minor}`);
  }

  const dataOffset = headerStart + headerLen;
  if (dataOffset > bytes.byteLength) {
    throw new Error('Invalid .npy file: header exceeds buffer length.');
  }

  const headerBytes = bytes.subarray(headerStart, dataOffset);
  const headerStr = major >= 3 ? UTF8_DECODER.decode(headerBytes) : LATIN1_DECODER.decode(headerBytes);

  const descrMatch = headerStr.match(/['"]descr['"]\s*:\s*['"]([^'"]+)['"]/);
  const fortranMatch = headerStr.match(/['"]fortran_order['"]\s*:\s*(True|False)/);
  const shapeMatch = headerStr.match(/['"]shape['"]\s*:\s*\(([^)]*)\)/);
  if (!descrMatch || !fortranMatch || !shapeMatch) {
    throw new Error(`Invalid .npy header dictionary: ${headerStr}`);
  }

  const dtype = descrMatch[1];
  const fortranOrder = fortranMatch[1] === 'True';
  const shapeTokens = shapeMatch[1]
    .split(',')
    .map((s) => s.trim())
    .filter((s) => s.length > 0);
  const shape = shapeTokens.map((s) => {
    const n = Number.parseInt(s, 10);
    if (!Number.isFinite(n) || n < 0) {
      throw new Error(`Invalid .npy shape token: ${s}`);
    }
    return n;
  });

  const numElements = shape.reduce((acc, dim) => acc * dim, 1);

  const dtypeMatch = dtype.match(/^([<>|=])([a-zA-Z])(\d+)$/);
  if (!dtypeMatch) {
    throw new Error(`Unsupported .npy dtype: ${dtype}`);
  }
  const endian = dtypeMatch[1];
  const kind = dtypeMatch[2];
  const itemSize = Number.parseInt(dtypeMatch[3], 10);
  const littleEndian = endian !== '>';

  let data;
  if (kind === 'f' && itemSize === 2) {
    const lut = getFloat16Lut();
    const out = new Float32Array(numElements);
    if (littleEndian && (bytes.byteOffset + dataOffset) % 2 === 0) {
      const u16 = new Uint16Array(bytes.buffer, bytes.byteOffset + dataOffset, numElements);
      for (let i = 0; i < numElements; i++) {
        out[i] = lut[u16[i]];
      }
    } else {
      for (let i = 0; i < numElements; i++) {
        out[i] = lut[view.getUint16(dataOffset + i * 2, littleEndian)];
      }
    }
    data = out;
  } else if (kind === 'f' && itemSize === 4) {
    if (littleEndian && (bytes.byteOffset + dataOffset) % 4 === 0) {
      data = new Float32Array(bytes.buffer, bytes.byteOffset + dataOffset, numElements).slice();
    } else {
      data = new Float32Array(numElements);
      for (let i = 0; i < numElements; i++) {
        data[i] = view.getFloat32(dataOffset + i * 4, littleEndian);
      }
    }
  } else if (kind === 'f' && itemSize === 8) {
    if (littleEndian && (bytes.byteOffset + dataOffset) % 8 === 0) {
      data = new Float64Array(bytes.buffer, bytes.byteOffset + dataOffset, numElements).slice();
    } else {
      data = new Float64Array(numElements);
      for (let i = 0; i < numElements; i++) {
        data[i] = view.getFloat64(dataOffset + i * 8, littleEndian);
      }
    }
  } else if (kind === 'i' && itemSize === 4) {
    if (littleEndian && (bytes.byteOffset + dataOffset) % 4 === 0) {
      data = new Int32Array(bytes.buffer, bytes.byteOffset + dataOffset, numElements).slice();
    } else {
      data = new Int32Array(numElements);
      for (let i = 0; i < numElements; i++) {
        data[i] = view.getInt32(dataOffset + i * 4, littleEndian);
      }
    }
  } else if (kind === 'i' && itemSize === 8) {
    if (littleEndian && (bytes.byteOffset + dataOffset) % 8 === 0) {
      data = new BigInt64Array(bytes.buffer, bytes.byteOffset + dataOffset, numElements).slice();
    } else {
      data = new BigInt64Array(numElements);
      for (let i = 0; i < numElements; i++) {
        data[i] = view.getBigInt64(dataOffset + i * 8, littleEndian);
      }
    }
  } else if ((kind === 'u' || kind === 'b') && itemSize === 1) {
    data = bytes.subarray(dataOffset, dataOffset + numElements).slice();
  } else if (kind === 'i' && itemSize === 1) {
    data = new Int8Array(bytes.buffer, bytes.byteOffset + dataOffset, numElements).slice();
  } else if (kind === 'U') {
    const stride = itemSize * 4;
    if (shape.length === 0) {
      data = decodeUcs4String(view, dataOffset, itemSize, littleEndian);
    } else {
      data = new Array(numElements);
      for (let i = 0; i < numElements; i++) {
        data[i] = decodeUcs4String(view, dataOffset + i * stride, itemSize, littleEndian);
      }
    }
  } else if (kind === 'S') {
    if (shape.length === 0) {
      data = decodeByteString(bytes, dataOffset, itemSize);
    } else {
      data = new Array(numElements);
      for (let i = 0; i < numElements; i++) {
        data[i] = decodeByteString(bytes, dataOffset + i * itemSize, itemSize);
      }
    }
  } else {
    throw new Error(`Unsupported .npy dtype: ${dtype}`);
  }

  if (fortranOrder && shape.length > 1) {
    if (shape.length === 2 && ArrayBuffer.isView(data)) {
      data = transpose2D(data, shape[0], shape[1]);
    } else {
      throw new Error(`Unsupported Fortran-order array with shape (${shape.join(', ')}).`);
    }
  }

  return { dtype, shape, fortranOrder, data };
}

// ---------------------------------------------------------------------------
// Neural Network Layer Ops (matching src/ai/numpy_ppo_inference.py)
// ---------------------------------------------------------------------------

function toFloat32Array(arr) {
  if (arr instanceof Float32Array) return arr;
  if (ArrayBuffer.isView(arr)) {
    const out = new Float32Array(arr.length);
    for (let i = 0; i < arr.length; i++) {
      out[i] = Number(arr[i]);
    }
    return out;
  }
  throw new TypeError('Expected numeric TypedArray for layer parameter.');
}

function clamp(v, lo, hi) {
  return v < lo ? lo : v > hi ? hi : v;
}

function applyActivation(x, name) {
  const n = x.length;
  if (name === 'identity') {
    return x;
  }
  const out = new Float32Array(n);
  if (name === 'tanh') {
    for (let i = 0; i < n; i++) {
      out[i] = Math.tanh(x[i]);
    }
    return out;
  }
  if (name === 'relu') {
    for (let i = 0; i < n; i++) {
      const v = x[i];
      out[i] = v > 0 ? v : 0;
    }
    return out;
  }
  if (name === 'sigmoid') {
    for (let i = 0; i < n; i++) {
      const c = clamp(x[i], -60.0, 60.0);
      out[i] = 1.0 / (1.0 + Math.exp(-c));
    }
    return out;
  }
  if (name === 'silu') {
    for (let i = 0; i < n; i++) {
      const v = x[i];
      const c = clamp(v, -60.0, 60.0);
      out[i] = v / (1.0 + Math.exp(-c));
    }
    return out;
  }
  if (name === 'gelu') {
    const k = Math.sqrt(2.0 / Math.PI);
    for (let i = 0; i < n; i++) {
      const v = x[i];
      out[i] = 0.5 * v * (1.0 + Math.tanh(k * (v + 0.044715 * v * v * v)));
    }
    return out;
  }
  if (name === 'elu') {
    for (let i = 0; i < n; i++) {
      const v = x[i];
      out[i] = v > 0.0 ? v : Math.expm1(Math.min(v, 0.0));
    }
    return out;
  }
  if (name === 'leaky_relu') {
    for (let i = 0; i < n; i++) {
      const v = x[i];
      out[i] = v > 0.0 ? v : 0.01 * v;
    }
    return out;
  }
  throw new Error(`Unsupported activation in JsNpzPpoModel: '${name}'`);
}

function runLinear(x, op) {
  const { weight, bias, inFeatures, outFeatures } = op;
  const out = new Float32Array(outFeatures);
  for (let o = 0; o < outFeatures; o++) {
    let acc = bias !== null ? bias[o] : 0.0;
    const rowOff = o * inFeatures;
    for (let i = 0; i < inFeatures; i++) {
      acc += x[i] * weight[rowOff + i];
    }
    out[o] = acc;
  }
  return out;
}

function runLayerNorm(x, op) {
  const { weight, bias, eps } = op;
  const d = x.length;
  // Float64 mean and variance matching `np.asarray(x, dtype=np.float64)` in numpy_ppo_inference.py
  let sum = 0.0;
  for (let i = 0; i < d; i++) {
    sum += x[i];
  }
  const mean = sum / d;

  let varSum = 0.0;
  for (let i = 0; i < d; i++) {
    const diff = x[i] - mean;
    varSum += diff * diff;
  }
  const variance = Math.max(varSum / d, 0.0);
  const invStd = 1.0 / Math.sqrt(variance + eps);

  const out = new Float32Array(d);
  for (let i = 0; i < d; i++) {
    let v = Math.fround((x[i] - mean) * invStd);
    if (weight !== null) {
      v = Math.fround(v * weight[i]);
    }
    if (bias !== null) {
      v = Math.fround(v + bias[i]);
    }
    out[i] = v;
  }
  return out;
}

function compileLayerOps(layersMeta, arrays) {
  if (!layersMeta || layersMeta.length === 0) {
    return [];
  }
  const ops = [];
  for (const spec of layersMeta) {
    const ltype = spec.type;
    if (ltype === 'linear') {
      const wEntry = arrays.get(spec.weight);
      if (!wEntry) {
        throw new Error(`Missing weight tensor '${spec.weight}' in .npz archive.`);
      }
      if (wEntry.shape.length !== 2) {
        throw new Error(`Expected 2D weight tensor for '${spec.weight}', got shape (${wEntry.shape.join(', ')}).`);
      }
      const weight = toFloat32Array(wEntry.data);
      const bKey = spec.bias || '';
      const bias = bKey ? toFloat32Array(arrays.get(bKey).data) : null;
      ops.push({
        type: 'linear',
        weight,
        bias,
        outFeatures: wEntry.shape[0],
        inFeatures: wEntry.shape[1],
      });
    } else if (ltype === 'layernorm') {
      const wKey = spec.weight || '';
      const bKey = spec.bias || '';
      const weight = wKey ? toFloat32Array(arrays.get(wKey).data) : null;
      const bias = bKey ? toFloat32Array(arrays.get(bKey).data) : null;
      const eps = spec.eps !== undefined ? Number(spec.eps) : 1e-5;
      ops.push({
        type: 'layernorm',
        weight,
        bias,
        eps,
      });
    } else if (ltype === 'activation') {
      ops.push({
        type: 'activation',
        name: String(spec.name),
      });
    } else {
      throw new Error(`Unsupported layer type in .npz metadata: '${ltype}'`);
    }
  }
  return ops;
}

function runOps(x, ops) {
  let cur = x;
  for (const op of ops) {
    if (op.type === 'linear') {
      cur = runLinear(cur, op);
    } else if (op.type === 'layernorm') {
      cur = runLayerNorm(cur, op);
    } else if (op.type === 'activation') {
      cur = applyActivation(cur, op.name);
    }
  }
  return cur;
}

function sanitizeLogits(logits) {
  const n = logits.length;
  let allFinite = true;
  for (let i = 0; i < n; i++) {
    if (!Number.isFinite(logits[i])) {
      allFinite = false;
      break;
    }
  }
  if (allFinite) return logits;
  const out = new Float32Array(n);
  for (let i = 0; i < n; i++) {
    const v = logits[i];
    if (Number.isFinite(v)) {
      out[i] = v;
    } else if (Number.isNaN(v)) {
      out[i] = 0.0;
    } else {
      out[i] = v > 0 ? 50.0 : -50.0;
    }
  }
  return out;
}

// ---------------------------------------------------------------------------
// JsNpzPpoModel
// ---------------------------------------------------------------------------

export class JsNpzPpoModel {
  /**
   * @param {object} meta - Parsed `meta_json` object
   * @param {Map<string, {dtype: string, shape: number[], data: any}>} arrays - Parsed `.npy` tensors
   */
  constructor(meta, arrays) {
    this.meta = { ...meta };
    this._policyOps = compileLayerOps(meta.policy_layers, arrays);
    if (this._policyOps.length === 0) {
      throw new Error('Exported PPO .npz has empty policy_layers.');
    }

    const actMeta = meta.action_head;
    if (!actMeta || !actMeta.weight) {
      throw new Error('Exported PPO .npz is missing action_head.');
    }
    const actWEntry = arrays.get(actMeta.weight);
    if (!actWEntry || actWEntry.shape.length !== 2) {
      throw new Error(`Invalid action_head weight '${actMeta.weight}'.`);
    }
    const actBKey = actMeta.bias || '';
    this._actionHead = {
      type: 'linear',
      weight: toFloat32Array(actWEntry.data),
      bias: actBKey ? toFloat32Array(arrays.get(actBKey).data) : null,
      outFeatures: actWEntry.shape[0],
      inFeatures: actWEntry.shape[1],
    };

    this._beliefOps = compileLayerOps(meta.belief_head, arrays);
    this._obsValueOps = compileLayerOps(meta.obs_value_head, arrays);

    const firstLinear = this._policyOps.find((op) => op.type === 'linear');
    if (!firstLinear) {
      throw new Error('Exported PPO .npz has no linear layer in policy_layers.');
    }

    this.obsDim = firstLinear.inFeatures;
    this.nActions = this._actionHead.outFeatures;
    this.obsVersion = OBS_DIM_TO_VERSION.get(this.obsDim) ?? String(meta.obs_version ?? 'unknown');
    this.policyType = String(meta.policy_type ?? 'asymmetric');
    this.useLayerNorm = this._policyOps.some((op) => op.type === 'layernorm');
    this.hasBeliefHead = this._beliefOps.length > 0;
    this.hasObsValueHead = this._obsValueOps.length > 0;
    this.poolCardIds = Array.isArray(meta.pool_card_ids) ? [...meta.pool_card_ids] : null;
  }

  /**
   * Load a `JsNpzPpoModel` from raw `.npz` bytes (`Uint8Array` or `ArrayBuffer`).
   * @param {Uint8Array|ArrayBuffer|ArrayBufferView} npzBytes
   * @returns {Promise<JsNpzPpoModel>}
   */
  static async fromNpzBytes(npzBytes) {
    const zipEntries = await parseZip(npzBytes);
    const arrays = new Map();
    let meta = null;

    for (const [filename, rawBytes] of zipEntries.entries()) {
      if (!filename.endsWith('.npy')) continue;
      const key = filename.slice(0, -4);
      const parsed = parseNpy(rawBytes);
      if (key === 'meta_json') {
        const metaStr = Array.isArray(parsed.data) ? parsed.data[0] : String(parsed.data);
        meta = JSON.parse(metaStr);
      } else {
        arrays.set(key, parsed);
      }
    }

    if (!meta) {
      throw new Error("Invalid PPO .npz archive: missing 'meta_json'.");
    }
    return new JsNpzPpoModel(meta, arrays);
  }

  /**
   * Lightweight model architecture metadata for UI & diagnostics.
   */
  get info() {
    return {
      model_id: this.meta.model_id ?? '',
      deck_id: this.meta.deck_id ?? '',
      deck_name: this.meta.deck_name ?? '',
      policy_type: this.policyType,
      obs_dim: this.obsDim,
      obs_version: this.obsVersion,
      n_actions: this.nActions,
      use_layer_norm: this.useLayerNorm,
      has_belief_head: this.hasBeliefHead,
      has_obs_value_head: this.hasObsValueHead,
      pool_card_ids: this.poolCardIds ? [...this.poolCardIds] : null,
      dtype: this.meta.dtype ?? 'float16',
    };
  }

  _prepareObs(obsView) {
    if (!obsView || typeof obsView.length !== 'number') {
      throw new TypeError('Expected array-like observation vector.');
    }
    if (obsView.length < this.obsDim) {
      throw new Error(`Expected obs length >= ${this.obsDim}, got ${obsView.length}.`);
    }
    const out = new Float32Array(this.obsDim);
    for (let i = 0; i < this.obsDim; i++) {
      const v = Number(obsView[i]);
      if (Number.isFinite(v)) {
        out[i] = v;
      } else if (Number.isNaN(v)) {
        out[i] = 0.0;
      } else {
        out[i] = v > 0 ? 1.0 : 0.0;
      }
    }
    return out;
  }

  /**
   * Compute zero-leak Actor latent features strictly from `obsView[0..obsDim)`.
   * @param {Float32Array|number[]} obsView
   * @returns {Float32Array}
   */
  forwardLatent(obsView) {
    const x = this._prepareObs(obsView);
    return runOps(x, this._policyOps);
  }

  /**
   * Compute unmasked action logits from zero-leak `obsView`.
   * @param {Float32Array|number[]} obsView
   * @returns {Float32Array}
   */
  forwardLogits(obsView) {
    const latent = this.forwardLatent(obsView);
    return runLinear(latent, this._actionHead);
  }

  /**
   * Run full zero-leak inference and action selection.
   *
   * @param {Float32Array|number[]} obsView - Observation vector (length >= obs_dim)
   * @param {Uint8Array|boolean[]|number[]} maskView - Legal action mask (length === n_actions)
   * @param {object} [opts]
   * @param {boolean} [opts.deterministic=true] - Argmax if true, sample if false
   * @param {number} [opts.temperature=1.0] - Softmax temperature for sampling
   * @param {number} [opts.top_k=5] - Number of top actions to return in `top_actions`
   * @param {number} [opts.sample_top_k=0] - If > 0 during stochastic sampling, restrict to top-k legal actions
   * @param {() => number} [opts.rng=Math.random] - Uniform RNG in [0, 1) for sampling
   * @returns {{
   *   action_id: number,
   *   logits: Float32Array,
   *   probs: Float32Array,
   *   top_actions: Array<{action_id: number, prob: number, logit: number}>,
   *   obs_value: number | null,
   *   win_prob: number | null,
   *   belief_probs: Float32Array | null,
   * }}
   */
  evaluate(obsView, maskView, opts = {}) {
    if (!maskView || typeof maskView.length !== 'number') {
      throw new TypeError('Expected array-like action mask.');
    }
    if (maskView.length !== this.nActions) {
      throw new Error(`Expected action_mask length ${this.nActions}, got ${maskView.length}.`);
    }

    const validIds = [];
    for (let i = 0; i < this.nActions; i++) {
      if (maskView[i]) {
        validIds.push(i);
      }
    }
    if (validIds.length === 0) {
      throw new Error('action_mask has no valid actions.');
    }

    const latent = this.forwardLatent(obsView);
    const logits = sanitizeLogits(runLinear(latent, this._actionHead));

    // Optional obs_value_head & win_prob
    let obsValue = null;
    let winProb = null;
    if (this.hasObsValueHead) {
      const rawVal = runOps(latent, this._obsValueOps);
      const vNum = rawVal.length > 0 ? rawVal[0] : 0.0;
      obsValue = Number.isFinite(vNum) ? vNum : 0.0;
      winProb = clamp(0.5 * (obsValue + 1.0), 0.0, 1.0);
    }

    // Optional belief_head
    let beliefProbs = null;
    if (this.hasBeliefHead) {
      const rawBelief = runOps(latent, this._beliefOps);
      beliefProbs = new Float32Array(rawBelief.length);
      for (let i = 0; i < rawBelief.length; i++) {
        const v = rawBelief[i];
        if (!Number.isFinite(v)) {
          beliefProbs[i] = Number.isNaN(v) ? 0.0 : v > 0 ? 1.0 : 0.0;
        } else {
          beliefProbs[i] = clamp(v, 0.0, 1.0);
        }
      }
    }

    const deterministic = opts.deterministic ?? true;
    const rawTemp = opts.temperature !== undefined ? Number(opts.temperature) : 1.0;
    const tempIn = Number.isFinite(rawTemp) ? rawTemp : 1.0;
    const isDeterministic = Boolean(deterministic) || tempIn <= 0.0;
    const temp = isDeterministic ? 1.0 : Math.max(tempIn, 1e-6);

    // Valid-only numerically stable softmax in float64, cast to float32
    let maxValidScaled = -Infinity;
    const scaled = new Float64Array(validIds.length);
    for (let k = 0; k < validIds.length; k++) {
      const s = logits[validIds[k]] / temp;
      scaled[k] = s;
      if (s > maxValidScaled) maxValidScaled = s;
    }

    const exps = new Float64Array(validIds.length);
    let z = 0.0;
    for (let k = 0; k < validIds.length; k++) {
      const e = Math.exp(clamp(scaled[k] - maxValidScaled, -60.0, 0.0));
      exps[k] = e;
      z += e;
    }

    const probs = new Float32Array(this.nActions);
    if (z > 0.0 && Number.isFinite(z)) {
      for (let k = 0; k < validIds.length; k++) {
        probs[validIds[k]] = exps[k] / z;
      }
    } else {
      const uniform = 1.0 / validIds.length;
      for (let k = 0; k < validIds.length; k++) {
        probs[validIds[k]] = uniform;
      }
    }

    // Strict legal action selection (never selects an illegal action regardless of logits)
    let actionId;
    if (isDeterministic) {
      let bestId = validIds[0];
      let bestLogit = logits[bestId];
      for (let k = 1; k < validIds.length; k++) {
        const id = validIds[k];
        const l = logits[id];
        if (l > bestLogit) {
          bestLogit = l;
          bestId = id;
        }
      }
      actionId = bestId;
    } else {
      const sampleTopK = Math.floor(Number(opts.sample_top_k ?? opts.sampleTopK ?? 0));
      let candIds = validIds;
      if (Number.isFinite(sampleTopK) && sampleTopK > 0 && sampleTopK < validIds.length) {
        candIds = [...validIds]
          .sort((a, b) => probs[b] - probs[a] || a - b)
          .slice(0, sampleTopK);
      }

      let total = 0.0;
      const candProbs = new Float64Array(candIds.length);
      for (let k = 0; k < candIds.length; k++) {
        const p = probs[candIds[k]];
        candProbs[k] = p;
        total += p;
      }

      const rng = typeof opts.rng === 'function' ? opts.rng : Math.random;
      const u = clamp(Number(rng()), 0.0, 1.0 - Number.EPSILON);

      actionId = candIds[candIds.length - 1];
      if (total > 0.0 && Number.isFinite(total)) {
        let cdf = 0.0;
        for (let k = 0; k < candIds.length; k++) {
          cdf += candProbs[k] / total;
          if (u < cdf) {
            actionId = candIds[k];
            break;
          }
        }
      } else {
        const idx = Math.min(candIds.length - 1, Math.floor(u * candIds.length));
        actionId = candIds[idx];
      }
    }

    // Build top_actions strictly from legal actions
    const topKRaw = opts.top_k ?? opts.topK ?? 5;
    const topK = Math.max(1, Math.floor(Number.isFinite(Number(topKRaw)) ? Number(topKRaw) : 5));
    const ranked = [...validIds].sort((a, b) => {
      if (probs[b] !== probs[a]) return probs[b] - probs[a];
      if (a === actionId) return -1;
      if (b === actionId) return 1;
      return a - b;
    });
    const topActions = ranked.slice(0, topK).map((id) => ({
      action_id: id,
      prob: probs[id],
      logit: logits[id],
    }));

    return {
      action_id: actionId,
      logits,
      probs,
      top_actions: topActions,
      obs_value: obsValue,
      win_prob: winProb,
      belief_probs: beliefProbs,
    };
  }
}

export default JsNpzPpoModel;
