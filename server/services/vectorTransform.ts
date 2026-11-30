/**
 * Bit-identical TypeScript counterpart to pipeline/scripts/build_search_index.py's
 * centered block-128 orthogonal Fast Walsh-Hadamard Transform (Q = H_blk D_2 P H_blk D_1)
 * and 4x-unrolled int8 dot-product scoring with online mean/std accumulation.
 */

export const VEC_TRANSFORM_NAME = 'center_fwht128_v1';
export const DEFAULT_FWHT_SEED = 20260401;
export const DEFAULT_FWHT_BLOCK = 128;

export interface VectorTransformConfig {
  name: 'none' | 'center_fwht128_v1';
  seed: number;
  block: number;
  mean: Float32Array | null;
}

export interface FwhtParams {
  d1: Float32Array;
  perm: Int32Array;
  d2: Float32Array;
}

export interface ScoreResult {
  scores: Float32Array;
  best: number;
  mean: number;
  std: number;
  count: number;
}

/** Deterministic 32-bit unsigned SplitMix32 step (bit-identical to Python _splitmix32_next). */
export function splitmix32Next(state: number): [number, number] {
  const next = (state + 0x9e3779b9) >>> 0;
  let z = next;
  z = Math.imul(z ^ (z >>> 16), 0x85ebca6b) >>> 0;
  z = Math.imul(z ^ (z >>> 13), 0xc2b2ae35) >>> 0;
  z = (z ^ (z >>> 16)) >>> 0;
  return [next, z];
}

const paramsCache = new Map<string, FwhtParams>();

export function fwhtParams(dim: number, seed = DEFAULT_FWHT_SEED): FwhtParams {
  const key = `${dim}:${seed >>> 0}`;
  const cached = paramsCache.get(key);
  if (cached) return cached;

  let state = seed >>> 0;
  let r = 0;

  const d1 = new Float32Array(dim);
  for (let i = 0; i < dim; i++) {
    [state, r] = splitmix32Next(state);
    d1[i] = (r & 1) === 0 ? 1.0 : -1.0;
  }

  const perm = new Int32Array(dim);
  for (let i = 0; i < dim; i++) perm[i] = i;
  for (let i = dim - 1; i > 0; i--) {
    [state, r] = splitmix32Next(state);
    const j = r % (i + 1);
    const tmp = perm[i];
    perm[i] = perm[j];
    perm[j] = tmp;
  }

  const d2 = new Float32Array(dim);
  for (let i = 0; i < dim; i++) {
    [state, r] = splitmix32Next(state);
    d2[i] = (r & 1) === 0 ? 1.0 : -1.0;
  }

  const out: FwhtParams = { d1, perm, d2 };
  paramsCache.set(key, out);
  return out;
}

/** Normalized in-place block-wise Fast Walsh-Hadamard Transform (orthogonal, symmetric, involutory). */
export function fwhtBlockInPlace(v: Float32Array, block = DEFAULT_FWHT_BLOCK): void {
  const dim = v.length;
  if (block <= 0 || (block & (block - 1)) !== 0 || dim % block !== 0) {
    throw new Error(`dim=${dim} must be a multiple of power-of-two block=${block}`);
  }
  const scale = 1 / Math.sqrt(block);
  for (let base = 0; base < dim; base += block) {
    for (let h = 1; h < block; h <<= 1) {
      const step = h << 1;
      for (let i = base; i < base + block; i += step) {
        for (let j = i; j < i + h; j++) {
          const a = v[j];
          const b = v[j + h];
          v[j] = a + b;
          v[j + h] = a - b;
        }
      }
    }
    for (let i = base; i < base + block; i++) v[i] *= scale;
  }
}

/** Apply deterministic orthogonal rotation Q = H_blk D_2 P H_blk D_1 to a query vector in O(d log block). */
export function orthogonalRotate(
  x: Float32Array,
  seed = DEFAULT_FWHT_SEED,
  block = DEFAULT_FWHT_BLOCK,
): Float32Array {
  const dim = x.length;
  const { d1, perm, d2 } = fwhtParams(dim, seed);
  const y = new Float32Array(dim);
  for (let i = 0; i < dim; i++) y[i] = x[i] * d1[i];
  fwhtBlockInPlace(y, block);
  const permuted = new Float32Array(dim);
  for (let i = 0; i < dim; i++) permuted[i] = y[perm[i]] * d2[i];
  fwhtBlockInPlace(permuted, block);
  return permuted;
}

export function parseVectorTransform(meta: Record<string, string>, dim: number): VectorTransformConfig {
  if (meta.vec_transform !== VEC_TRANSFORM_NAME || !meta.vec_mean) {
    return { name: 'none', seed: DEFAULT_FWHT_SEED, block: DEFAULT_FWHT_BLOCK, mean: null };
  }
  const seed = Number.isInteger(Number(meta.vec_fwht_seed)) ? Number(meta.vec_fwht_seed) : DEFAULT_FWHT_SEED;
  const block = Number.isInteger(Number(meta.vec_fwht_block)) ? Number(meta.vec_fwht_block) : DEFAULT_FWHT_BLOCK;
  const buf = Buffer.from(meta.vec_mean, 'base64');
  if (buf.byteLength !== dim * 4 || block <= 0 || (block & (block - 1)) !== 0 || dim % block !== 0) {
    return { name: 'none', seed: DEFAULT_FWHT_SEED, block: DEFAULT_FWHT_BLOCK, mean: null };
  }
  const mean = new Float32Array(dim);
  for (let i = 0; i < dim; i++) mean[i] = buf.readFloatLE(i * 4);
  return { name: VEC_TRANSFORM_NAME, seed, block, mean };
}

export function prepareQueryForIndex(
  q: Float32Array,
  transform: VectorTransformConfig,
): { rotatedQuery: Float32Array; meanDot: number } {
  if (transform.name === VEC_TRANSFORM_NAME && transform.mean && transform.mean.length === q.length) {
    let meanDot = 0;
    const mu = transform.mean;
    for (let i = 0; i < q.length; i++) meanDot += q[i] * mu[i];
    return {
      rotatedQuery: orthogonalRotate(q, transform.seed, transform.block),
      meanDot,
    };
  }
  return { rotatedQuery: q, meanDot: 0 };
}

/**
 * 4x-unrolled int8 dot product over the full paper index with online Welford/moment mean & std
 * in the exact same loop (2 extra scalar FLOPs per paper, zero extra passes).
 */
export function scoreInt8Index(
  vecs: Int8Array,
  scales: Float32Array,
  hasVec: Uint8Array,
  n: number,
  dim: number,
  rotatedQuery: Float32Array,
  meanDot: number,
): ScoreResult {
  const scores = new Float32Array(n).fill(-1);
  let best = -Infinity;
  let sum = 0;
  let sumSq = 0;
  let count = 0;
  const dim4 = dim & ~3;

  for (let i = 0; i < n; i++) {
    if (!hasVec[i]) continue;
    let d0 = 0, d1 = 0, d2 = 0, d3 = 0;
    const o = i * dim;
    let j = 0;
    for (; j < dim4; j += 4) {
      d0 += rotatedQuery[j] * vecs[o + j];
      d1 += rotatedQuery[j + 1] * vecs[o + j + 1];
      d2 += rotatedQuery[j + 2] * vecs[o + j + 2];
      d3 += rotatedQuery[j + 3] * vecs[o + j + 3];
    }
    let d = d0 + d1 + d2 + d3;
    for (; j < dim; j++) d += rotatedQuery[j] * vecs[o + j];
    const s = meanDot + d * scales[i];
    scores[i] = s;
    if (s > best) best = s;
    sum += s;
    sumSq += s * s;
    count++;
  }

  if (count === 0) {
    return { scores, best: -1, mean: 0, std: 0, count: 0 };
  }
  const mean = sum / count;
  const variance = Math.max(0, sumSq / count - mean * mean);
  return { scores, best, mean, std: Math.sqrt(variance), count };
}
