/**
 * Main-thread client managing the dedicated search Worker thread (ONNX inference + SharedArrayBuffer int8 scan).
 * Automatically locates `dist/searchWorker.cjs` (production bundle) or `server/services/searchWorker.ts` (tsx dev/test),
 * keeps the worker unref'd when idle so Node exits cleanly, and transparently falls back in-process if spawning fails.
 */
import fs from 'fs';
import path from 'path';
import { Worker } from 'worker_threads';
import { projectRoot } from './paths';
import {
  prepareQueryForIndex,
  scoreInt8Index,
  type ScoreResult,
  type VectorTransformConfig,
} from './vectorTransform';
import type { WorkerEmbeddingConfig, WorkerRequest } from './searchWorker';

interface PendingCall {
  resolve: (value: unknown) => void;
  reject: (err: Error) => void;
}

interface WorkerResponse {
  id: number;
  ok: boolean;
  error?: string;
  vec?: Float32Array;
  scores?: Float32Array;
  best?: number;
  mean?: number;
  std?: number;
  count?: number;
}

interface SyncedIndexPayload {
  generation: number;
  n: number;
  dim: number;
  vecs: Int8Array;
  scales: Float32Array;
  hasVec: Uint8Array;
  transform: VectorTransformConfig;
  shared: boolean;
}

let worker: Worker | null = null;
let workerFailed = false;
let nextId = 1;
const pending = new Map<number, PendingCall>();
let lastSynced: SyncedIndexPayload | null = null;

function resolveWorkerEntry(): { filename: string; execArgv?: string[] } | null {
  const entryDir = path.dirname(path.resolve(process.argv[1] || ''));
  const cjsCandidates = [
    path.join(entryDir, 'searchWorker.cjs'),
    path.join(projectRoot, 'dist', 'searchWorker.cjs'),
  ];
  const tsCandidates = [
    path.join(projectRoot, 'server', 'services', 'searchWorker.ts'),
    path.join(process.cwd(), 'server', 'services', 'searchWorker.ts'),
  ];

  const findCjs = (): { filename: string } | null => {
    const match = cjsCandidates.find(candidate => fs.existsSync(candidate));
    return match ? { filename: match } : null;
  };
  const findTs = (): { filename: string; execArgv: string[] } | null => {
    const match = tsCandidates.find(candidate => fs.existsSync(candidate));
    if (!match) return null;
    const hasTsx = process.execArgv.some(arg => arg.includes('tsx'));
    const execArgv = hasTsx ? [...process.execArgv] : [...process.execArgv, '--import', 'tsx'];
    return { filename: match, execArgv };
  };

  // Prefer the TypeScript source worker under tsx (dev/test) so a built dist/ never shadows local edits.
  const runningTs = process.execArgv.some(arg => arg.includes('tsx')) || /\.[cm]?ts$/.test(process.argv[1] || '');
  return runningTs ? (findTs() ?? findCjs()) : (findCjs() ?? findTs());
}

function sendIndexToWorker(w: Worker, idx: SyncedIndexPayload): void {
  const msg: WorkerRequest = {
    type: 'setIndex',
    generation: idx.generation,
    n: idx.n,
    dim: idx.dim,
    vecsBuf: idx.vecs.buffer as SharedArrayBuffer | ArrayBuffer,
    scalesBuf: idx.scales.buffer as SharedArrayBuffer | ArrayBuffer,
    hasVecBuf: idx.hasVec.buffer as SharedArrayBuffer | ArrayBuffer,
    transform: {
      name: idx.transform.name,
      seed: idx.transform.seed,
      block: idx.transform.block,
      mean: idx.transform.mean,
    },
  };
  w.postMessage(msg);
}

function ensureWorker(): Worker | null {
  if (workerFailed || process.env.DISABLE_SEARCH_WORKER === '1') return null;
  if (worker) return worker;
  const spec = resolveWorkerEntry();
  if (!spec) {
    workerFailed = true;
    return null;
  }
  try {
    const w = new Worker(spec.filename, spec.execArgv ? { execArgv: spec.execArgv } : undefined);
    w.unref();
    w.on('message', (msg: WorkerResponse) => {
      const call = pending.get(msg.id);
      if (!call) return;
      pending.delete(msg.id);
      if (pending.size === 0) w.unref();
      if (msg.ok) call.resolve(msg);
      else call.reject(new Error(msg.error || 'Search worker call failed'));
    });
    w.on('error', err => {
      console.warn('Search worker error; falling back in-process:', err.message);
      worker = null;
      workerFailed = true;
      for (const call of pending.values()) call.reject(err);
      pending.clear();
    });
    w.on('exit', code => {
      if (worker === w) worker = null;
      if (pending.size > 0) {
        const err = new Error(`Search worker exited with code ${code}`);
        for (const call of pending.values()) call.reject(err);
        pending.clear();
      }
    });
    worker = w;
    if (lastSynced) sendIndexToWorker(w, lastSynced);
    return w;
  } catch (error) {
    console.warn('Failed to start search worker; using in-process fallback:', error instanceof Error ? error.message : error);
    workerFailed = true;
    return null;
  }
}

function rpc(w: Worker, msg: WorkerRequest): Promise<WorkerResponse> {
  const id = 'id' in msg ? msg.id : 0;
  return new Promise((resolve, reject) => {
    pending.set(id, {
      resolve: v => resolve(v as WorkerResponse),
      reject,
    });
    w.ref();
    try {
      w.postMessage(msg);
    } catch (error) {
      pending.delete(id);
      if (pending.size === 0) w.unref();
      reject(error instanceof Error ? error : new Error(String(error)));
    }
  });
}

export function isSearchWorkerActive(): boolean {
  return worker !== null && !workerFailed;
}

export function syncSearchWorkerIndex(payload: SyncedIndexPayload): void {
  if (lastSynced && payload.generation < lastSynced.generation) return;
  lastSynced = payload;
  if (worker) sendIndexToWorker(worker, payload);
}

export async function workerEmbedQuery(text: string, config: WorkerEmbeddingConfig): Promise<Float32Array | null> {
  const w = ensureWorker();
  if (!w) return null;
  const id = nextId++;
  const res = await rpc(w, { type: 'embed', id, text, config });
  return res.vec ?? null;
}

export async function workerWarmEmbedder(config: WorkerEmbeddingConfig): Promise<boolean> {
  const w = ensureWorker();
  if (!w) return false;
  const id = nextId++;
  await rpc(w, { type: 'warmEmbedder', id, config });
  return true;
}

export async function workerScoreIndex(
  payload: SyncedIndexPayload,
  queryVec: Float32Array,
): Promise<ScoreResult> {
  const staleGeneration = lastSynced !== null && payload.generation < lastSynced.generation;
  const w = payload.shared && !staleGeneration ? ensureWorker() : null;
  if (w) {
    if (!lastSynced || payload.generation > lastSynced.generation || lastSynced !== payload) {
      lastSynced = payload;
      sendIndexToWorker(w, payload);
    }
    try {
      const id = nextId++;
      const res = await rpc(w, { type: 'score', id, generation: payload.generation, queryVec });
      if (res.scores) {
        return {
          scores: res.scores,
          best: res.best ?? -1,
          mean: res.mean ?? 0,
          std: res.std ?? 0,
          count: res.count ?? 0,
        };
      }
    } catch {
      // Fall back transparently to synchronous scoring if worker exited mid-call.
    }
  }
  const { rotatedQuery, meanDot } = prepareQueryForIndex(queryVec, payload.transform);
  return scoreInt8Index(payload.vecs, payload.scales, payload.hasVec, payload.n, payload.dim, rotatedQuery, meanDot);
}

export function syncedSearchWorkerGeneration(): number | null {
  return lastSynced?.generation ?? null;
}

export async function shutdownSearchWorker(): Promise<void> {
  const w = worker;
  worker = null;
  lastSynced = null;
  for (const call of pending.values()) call.reject(new Error('Search worker shutting down'));
  pending.clear();
  if (w) await w.terminate();
}
