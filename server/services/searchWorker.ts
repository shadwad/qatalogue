/**
 * Dedicated Node worker_threads worker isolating CPU-heavy ONNX query embedding inference
 * and full-corpus int8 dot-product scoring (over zero-copy SharedArrayBuffer views) from
 * the main Express HTTP event loop.
 */
import path from 'path';
import { parentPort } from 'worker_threads';
import {
  prepareQueryForIndex,
  scoreInt8Index,
  type VectorTransformConfig,
} from './vectorTransform';

type Extractor = (texts: string[], opts: Record<string, unknown>) => Promise<{ data: Float32Array; dims: number[] }>;

export interface WorkerEmbeddingConfig {
  model: string;
  revision: string;
  dtype: string;
  pooling: 'cls' | 'mean';
  maxLength: number;
  dim: number;
  queryPrefix: string;
  cacheDir: string;
  projectRoot: string;
}

export interface WorkerTransformPayload {
  name: 'none' | 'center_fwht128_v1';
  seed: number;
  block: number;
  mean: Float32Array | null;
}

export type WorkerRequest =
  | {
      type: 'setIndex';
      generation: number;
      n: number;
      dim: number;
      vecsBuf: SharedArrayBuffer | ArrayBuffer;
      scalesBuf: SharedArrayBuffer | ArrayBuffer;
      hasVecBuf: SharedArrayBuffer | ArrayBuffer;
      transform: WorkerTransformPayload;
    }
  | { type: 'warmEmbedder'; id: number; config: WorkerEmbeddingConfig }
  | { type: 'embed'; id: number; text: string; config: WorkerEmbeddingConfig }
  | { type: 'score'; id: number; generation: number; queryVec: Float32Array };

interface SharedIndexState {
  generation: number;
  n: number;
  dim: number;
  vecs: Int8Array;
  scales: Float32Array;
  hasVec: Uint8Array;
  transform: VectorTransformConfig;
}

let indexState: SharedIndexState | null = null;
let extractorPromise: Promise<Extractor> | null = null;
let loadedKey = '';

function loadExtractor(config: WorkerEmbeddingConfig): Promise<Extractor> {
  const key = `${config.model}@${config.revision}:${config.dtype}`;
  if (extractorPromise && loadedKey === key) return extractorPromise;
  loadedKey = key;
  extractorPromise = (async () => {
    const { pipeline, env } = await import('@huggingface/transformers');
    env.cacheDir = path.resolve(config.projectRoot, config.cacheDir);
    env.allowLocalModels = false;
    const ex = await pipeline('feature-extraction', config.model, {
      revision: config.revision,
      dtype: config.dtype as NonNullable<Parameters<typeof pipeline>[2]>['dtype'],
    });
    return ex as unknown as Extractor;
  })();
  extractorPromise.catch(() => { extractorPromise = null; });
  return extractorPromise;
}

const port = parentPort;
if (port) {
  port.on('message', async (msg: WorkerRequest) => {
    try {
      if (msg.type === 'setIndex') {
        indexState = {
          generation: msg.generation,
          n: msg.n,
          dim: msg.dim,
          vecs: new Int8Array(msg.vecsBuf, 0, msg.n * msg.dim),
          scales: new Float32Array(msg.scalesBuf, 0, msg.n),
          hasVec: new Uint8Array(msg.hasVecBuf, 0, msg.n),
          transform: {
            name: msg.transform.name,
            seed: msg.transform.seed,
            block: msg.transform.block,
            mean: msg.transform.mean ? Float32Array.from(msg.transform.mean) : null,
          },
        };
        return;
      }

      if (msg.type === 'warmEmbedder') {
        await loadExtractor(msg.config);
        port.postMessage({ id: msg.id, ok: true });
        return;
      }

      if (msg.type === 'embed') {
        const ex = await loadExtractor(msg.config);
        const out = await ex([msg.config.queryPrefix + msg.text], {
          pooling: msg.config.pooling,
          normalize: true,
          truncation: true,
          max_length: msg.config.maxLength,
        });
        const vec = Float32Array.from(out.data);
        if (vec.length !== msg.config.dim) {
          throw new Error(`Query embedder returned dim ${vec.length}, config says ${msg.config.dim}`);
        }
        port.postMessage({ id: msg.id, ok: true, vec }, [vec.buffer]);
        return;
      }

      if (msg.type === 'score') {
        if (!indexState || indexState.generation !== msg.generation) {
          throw new Error('Search worker index generation mismatch');
        }
        const { rotatedQuery, meanDot } = prepareQueryForIndex(msg.queryVec, indexState.transform);
        const result = scoreInt8Index(
          indexState.vecs,
          indexState.scales,
          indexState.hasVec,
          indexState.n,
          indexState.dim,
          rotatedQuery,
          meanDot,
        );
        port.postMessage(
          {
            id: msg.id,
            ok: true,
            scores: result.scores,
            best: result.best,
            mean: result.mean,
            std: result.std,
            count: result.count,
          },
          [result.scores.buffer],
        );
      }
    } catch (error) {
      const id = 'id' in msg ? msg.id : undefined;
      if (id !== undefined) {
        port.postMessage({ id, ok: false, error: error instanceof Error ? error.message : String(error) });
      }
    }
  });
}
