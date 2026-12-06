import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import fs from "node:fs/promises";
import path from "node:path";
import { performance } from "node:perf_hooks";
import { fileURLToPath } from "node:url";
import { OrchestratorLogger } from "./logger.js";

export type CacheStatus = "ready" | "in_progress" | "failed";
export type PostType = "reel" | "carousel" | "image";
export type ScrapeMode = "both" | "posts" | "reels";

export interface CacheIndexEntry {
  pyme_type: string;
  city: string;
  status: CacheStatus;
  file_path: string;
  last_scraped_at: string | null;
  expires_at: string | null;
}

export type CacheIndex = Record<string, CacheIndexEntry>;

export interface PostMetrics {
  likes: number;
  comments: number;
  shares: number;
  views: number;
  comment_to_like_ratio: number;
  share_rate: number;
}

export interface NormalizedPost {
  source_actor: string;
  shortcode: string;
  url: string;
  type: PostType;
  published_at: string;
  caption: string;
  hashtags: string[];
  local_media_path: string;
  metrics: PostMetrics;
}

export interface NormalizedBusiness {
  ig_handle: string;
  name: string;
  followers_count: number;
  is_user_owned: boolean;
  posts: NormalizedPost[];
}

export interface DatasetMetadata {
  pyme_type: string;
  city: string;
  generated_at: string;
  total_businesses: number;
  total_posts: number;
}

export interface NormalizedDatasetV1 {
  schema_version: "1.0";
  metadata: DatasetMetadata;
  businesses: NormalizedBusiness[];
}

export interface ScrapeRequest {
  pymeType: string;
  city: string;
  mode?: ScrapeMode;
  waitForCompletion?: boolean;
}

export interface CacheReadyResponse {
  status: "ready";
  cacheHit: boolean;
  cacheKey: string;
  filePath: string;
  cacheEntry: CacheIndexEntry;
  data: NormalizedDatasetV1;
}

export interface CacheInProgressResponse {
  status: "in_progress";
  cacheHit: false;
  cacheKey: string;
  filePath: string;
  cacheEntry: CacheIndexEntry;
  message: string;
}

export type CacheAsideResponse = CacheReadyResponse | CacheInProgressResponse;

export interface WorkerInvocationPayload {
  pymeType: string;
  city: string;
  cacheKey: string;
  mode: ScrapeMode;
  dataDir: string;
  ttlDays: number;
  maxPostsPerProfile: number;
  discoverySearchLimit: number;
}

export type WorkerExecutor = (
  payload: WorkerInvocationPayload,
  waitForCompletion: boolean
) => Promise<void>;

export interface CacheControllerOptions {
  moduleRoot?: string;
  dataDir?: string;
  ttlDays?: number;
  maxPostsPerProfile?: number;
  discoverySearchLimit?: number;
  pythonBin?: string;
  workerArgsPrefix?: string[];
  lockTimeoutMs?: number;
  staleLockMs?: number;
  emitLogStderr?: boolean;
  nowProvider?: () => Date;
  workerExecutor?: WorkerExecutor;
}

const CURRENT_DIR = path.dirname(fileURLToPath(import.meta.url));
export const DEFAULT_MODULE_ROOT = path.resolve(CURRENT_DIR, "..");
const CACHE_INDEX_FILENAME = "cache_index.json";
const CACHE_LOCK_FILENAME = ".cache_index.lock";

/**
 * Carga variables desde `.env` sin sobreescribir variables ya presentes en `process.env`.
 */
export async function loadDotEnv(envFilePath: string): Promise<Record<string, string>> {
  const loaded: Record<string, string> = {};
  if (!existsSync(envFilePath)) {
    return loaded;
  }
  const content = await fs.readFile(envFilePath, "utf-8");
  for (const rawLine of content.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) {
      continue;
    }
    const eqIndex = line.indexOf("=");
    if (eqIndex <= 0) {
      continue;
    }
    const key = line.slice(0, eqIndex).trim();
    let value = line.slice(eqIndex + 1).trim();
    if (
      (value.startsWith('"') && value.endsWith('"')) ||
      (value.startsWith("'") && value.endsWith("'"))
    ) {
      value = value.slice(1, -1);
    }
    loaded[key] = value;
    if (process.env[key] === undefined) {
      process.env[key] = value;
    }
  }
  return loaded;
}

/**
 * Normaliza un texto a minúsculas, sin tildes y con guiones bajos.
 * Debe ser 100% consistente con `worker/normalizer.py:slugify`.
 */
export function slugify(value: string): string {
  const trimmed = value.trim().toLowerCase();
  const withoutAccents = trimmed
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "");
  const slug = withoutAccents.replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
  if (!slug) {
    throw new Error(`No se pudo generar un slug válido para: ${JSON.stringify(value)}`);
  }
  return slug;
}

/**
 * Genera la llave de caché determinista `{pyme_type}__{city}`.
 */
export function buildCacheKey(pymeType: string, city: string): string {
  return `${slugify(pymeType)}__${slugify(city)}`;
}

function toRelativePosixPath(targetPath: string, baseDir: string): string {
  const resolvedTarget = path.resolve(targetPath);
  const resolvedBase = path.resolve(baseDir);
  const rel = path.relative(resolvedBase, resolvedTarget);
  if (rel && !rel.startsWith("..") && !path.isAbsolute(rel)) {
    return rel.split(path.sep).join("/");
  }
  return resolvedTarget.split(path.sep).join("/");
}

async function sleep(ms: number): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, ms));
}

async function atomicWriteJson(targetPath: string, payload: unknown): Promise<void> {
  await fs.mkdir(path.dirname(targetPath), { recursive: true });
  const tmpPath = `${targetPath}.tmp`;
  const serialized = `${JSON.stringify(payload, null, 2)}\n`;
  let fileHandle: fs.FileHandle | null = null;

  try {
    fileHandle = await fs.open(tmpPath, "w", 0o644);
    await fileHandle.writeFile(serialized, "utf-8");
    await fileHandle.sync();
    await fileHandle.close();
    fileHandle = null;
    await fs.rename(tmpPath, targetPath);
  } catch (error) {
    if (fileHandle) {
      await fileHandle.close().catch(() => {});
    }
    await fs.unlink(tmpPath).catch(() => {});
    throw error;
  }
}

export class CacheController {
  private readonly moduleRoot: string;
  private readonly explicitDataDir?: string;
  private readonly explicitTtlDays?: number;
  private readonly explicitMaxPosts?: number;
  private readonly explicitDiscoverySearchLimit?: number;
  private readonly explicitPythonBin?: string;
  private readonly workerArgsPrefix: string[];
  private readonly lockTimeoutMs: number;
  private readonly staleLockMs: number;
  private readonly emitLogStderr: boolean;
  private readonly nowProvider: () => Date;
  private readonly workerExecutor?: WorkerExecutor;
  private envLoaded = false;

  constructor(options: CacheControllerOptions = {}) {
    this.moduleRoot = path.resolve(options.moduleRoot ?? DEFAULT_MODULE_ROOT);
    this.explicitDataDir = options.dataDir;
    this.explicitTtlDays = options.ttlDays;
    this.explicitMaxPosts = options.maxPostsPerProfile;
    this.explicitDiscoverySearchLimit = options.discoverySearchLimit;
    this.explicitPythonBin = options.pythonBin;
    this.workerArgsPrefix = options.workerArgsPrefix ?? ["-m", "worker.main"];
    this.lockTimeoutMs = options.lockTimeoutMs ?? 10_000;
    this.staleLockMs = options.staleLockMs ?? 30_000;
    this.emitLogStderr = options.emitLogStderr ?? true;
    this.nowProvider = options.nowProvider ?? (() => new Date());
    this.workerExecutor = options.workerExecutor;
  }

  private async ensureEnvLoaded(): Promise<void> {
    if (this.envLoaded) {
      return;
    }
    await loadDotEnv(path.join(this.moduleRoot, ".env"));
    this.envLoaded = true;
  }

  public getDataDir(): string {
    const raw = this.explicitDataDir ?? process.env.DATA_DIR ?? "./data";
    return path.isAbsolute(raw) ? raw : path.resolve(this.moduleRoot, raw);
  }

  public getTtlDays(): number {
    if (this.explicitTtlDays !== undefined) {
      return this.explicitTtlDays;
    }
    const parsed = Number.parseInt(process.env.CACHE_TTL_DAYS ?? "30", 10);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : 30;
  }

  public getMaxPostsPerProfile(): number {
    if (this.explicitMaxPosts !== undefined) {
      return this.explicitMaxPosts;
    }
    const parsed = Number.parseInt(process.env.MAX_POSTS_PER_PROFILE ?? "10", 10);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : 10;
  }

  public getDiscoverySearchLimit(): number {
    if (this.explicitDiscoverySearchLimit !== undefined) {
      return this.explicitDiscoverySearchLimit;
    }
    const parsed = Number.parseInt(process.env.DISCOVERY_SEARCH_LIMIT ?? "15", 10);
    return Number.isFinite(parsed) && parsed >= 3 ? parsed : 15;
  }

  private resolvePythonBinary(): string {
    if (this.explicitPythonBin) {
      return this.explicitPythonBin;
    }
    if (process.env.PYTHON_BIN) {
      return process.env.PYTHON_BIN;
    }
    const localVenvPython = path.join(this.moduleRoot, ".venv", "bin", "python");
    if (existsSync(localVenvPython)) {
      return localVenvPython;
    }
    return "python3";
  }

  private getCacheIndexPath(dataDir: string): string {
    return path.join(dataDir, CACHE_INDEX_FILENAME);
  }

  private getDatasetAbsolutePath(filePath: string): string {
    return path.isAbsolute(filePath)
      ? filePath
      : path.resolve(this.moduleRoot, filePath);
  }

  private async ensureDataDirectories(dataDir: string): Promise<void> {
    await fs.mkdir(dataDir, { recursive: true });
    await fs.mkdir(path.join(dataDir, "datasets"), { recursive: true });
    await fs.mkdir(path.join(dataDir, "media"), { recursive: true });
    await fs.mkdir(path.join(dataDir, "logs"), { recursive: true });
  }

  private async withCacheIndexLock<T>(dataDir: string, fn: () => Promise<T>): Promise<T> {
    await this.ensureDataDirectories(dataDir);
    const lockPath = path.join(dataDir, CACHE_LOCK_FILENAME);
    const deadline = Date.now() + this.lockTimeoutMs;

    while (true) {
      try {
        const handle = await fs.open(lockPath, "wx", 0o600);
        try {
          await handle.writeFile(`${process.pid}\n`, "utf-8");
        } finally {
          await handle.close();
        }
        break;
      } catch (err) {
        const code = (err as NodeJS.ErrnoException).code;
        if (code !== "EEXIST") {
          throw err;
        }
        try {
          const stats = await fs.stat(lockPath);
          if (Date.now() - stats.mtimeMs > this.staleLockMs) {
            await fs.unlink(lockPath).catch(() => {});
            continue;
          }
        } catch {
          continue;
        }
        if (Date.now() >= deadline) {
          throw new Error(
            `No se pudo adquirir el lock de cache_index en ${this.lockTimeoutMs}ms: ${lockPath}`
          );
        }
        await sleep(50);
      }
    }

    try {
      return await fn();
    } finally {
      await fs.unlink(lockPath).catch(() => {});
    }
  }

  private async readOrInitCacheIndexUnlocked(dataDir: string): Promise<CacheIndex> {
    const indexPath = this.getCacheIndexPath(dataDir);
    if (!existsSync(indexPath)) {
      await atomicWriteJson(indexPath, {});
      return {};
    }
    const content = (await fs.readFile(indexPath, "utf-8")).trim();
    if (!content) {
      await atomicWriteJson(indexPath, {});
      return {};
    }
    const parsed = JSON.parse(content) as unknown;
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      throw new Error(`cache_index.json corrupto en ${indexPath}`);
    }
    return parsed as CacheIndex;
  }

  public async readCacheIndex(): Promise<CacheIndex> {
    await this.ensureEnvLoaded();
    const dataDir = this.getDataDir();
    return this.withCacheIndexLock(dataDir, () =>
      this.readOrInitCacheIndexUnlocked(dataDir)
    );
  }

  private async markCacheStatus(
    dataDir: string,
    cacheKey: string,
    pymeType: string,
    city: string,
    status: CacheStatus
  ): Promise<CacheIndexEntry> {
    return this.withCacheIndexLock(dataDir, async () => {
      const index = await this.readOrInitCacheIndexUnlocked(dataDir);
      const previous = index[cacheKey];
      const relFilePath = toRelativePosixPath(
        path.join(dataDir, "datasets", `${cacheKey}.json`),
        this.moduleRoot
      );
      const entry: CacheIndexEntry = {
        pyme_type: slugify(pymeType),
        city: slugify(city),
        status,
        file_path: previous?.file_path ?? relFilePath,
        last_scraped_at: previous?.last_scraped_at ?? null,
        expires_at: previous?.expires_at ?? null,
      };
      index[cacheKey] = entry;
      await atomicWriteJson(this.getCacheIndexPath(dataDir), index);
      return entry;
    });
  }

  private async invokePythonWorker(
    payload: WorkerInvocationPayload,
    waitForCompletion: boolean
  ): Promise<void> {
    if (this.workerExecutor) {
      await this.workerExecutor(payload, waitForCompletion);
      return;
    }

    const pythonBin = this.resolvePythonBinary();
    const args = [
      ...this.workerArgsPrefix,
      "--pyme-type",
      payload.pymeType,
      "--city",
      payload.city,
      "--mode",
      payload.mode,
      "--data-dir",
      payload.dataDir,
      "--ttl-days",
      String(payload.ttlDays),
      "--max-posts",
      String(payload.maxPostsPerProfile),
      "--search-limit",
      String(payload.discoverySearchLimit),
    ];

    if (!waitForCompletion) {
      const child = spawn(pythonBin, args, {
        cwd: this.moduleRoot,
        detached: true,
        stdio: "ignore",
        env: { ...process.env },
      });
      child.unref();
      return;
    }

    await new Promise<void>((resolve, reject) => {
      const child = spawn(pythonBin, args, {
        cwd: this.moduleRoot,
        stdio: ["ignore", "pipe", "pipe"],
        env: { ...process.env },
      });

      let stderr = "";
      child.stderr.on("data", (chunk: Buffer) => {
        stderr += chunk.toString("utf-8");
      });

      child.on("error", (err) => {
        reject(new Error(`No se pudo iniciar el worker Python (${pythonBin}): ${err.message}`));
      });

      child.on("close", (code) => {
        if (code === 0) {
          resolve();
        } else {
          reject(
            new Error(
              `El worker Python terminó con código ${code ?? "null"}. Detalle: ${stderr.trim() || "sin salida de error"}`
            )
          );
        }
      });
    });
  }

  /**
   * Punto de entrada principal del patrón Cache-Aside automático (Top 3 por seguidores, TTL 30 días):
   * - Caso A (Cache Hit): `status === "ready"` y `expires_at > now` -> lee JSON local ($0 Apify).
   * - Caso B (En progreso): `status === "in_progress"` -> evita scraping duplicado.
   * - Caso C (Cache Miss): marca `in_progress` atómicamente e invoca el worker Python automático.
   */
  public async getOrScrapeDataset(request: ScrapeRequest): Promise<CacheAsideResponse> {
    await this.ensureEnvLoaded();

    const startedMs = performance.now();
    const dataDir = this.getDataDir();
    const ttlDays = this.getTtlDays();
    const maxPostsPerProfile = this.getMaxPostsPerProfile();
    const discoverySearchLimit = this.getDiscoverySearchLimit();
    const logger = new OrchestratorLogger(dataDir, { emitStderr: this.emitLogStderr });
    const cacheKey = buildCacheKey(request.pymeType, request.city);
    const mode: ScrapeMode = request.mode ?? "both";
    const waitForCompletion = request.waitForCompletion ?? true;

    type CacheDecision =
      | { kind: "hit"; entry: CacheIndexEntry; absFilePath: string }
      | { kind: "in_progress"; entry: CacheIndexEntry }
      | { kind: "miss"; entry: CacheIndexEntry };

    let decision: CacheDecision;
    try {
      decision = await this.withCacheIndexLock<CacheDecision>(dataDir, async () => {
        const index = await this.readOrInitCacheIndexUnlocked(dataDir);
        const existing = index[cacheKey];
        const now = this.nowProvider();

        // Caso A — Cache Hit: status === "ready", TTL vigente y archivo presente en disco.
        if (existing && existing.status === "ready" && existing.expires_at) {
          const expiresAt = new Date(existing.expires_at);
          const absFilePath = this.getDatasetAbsolutePath(existing.file_path);
          if (!Number.isNaN(expiresAt.getTime()) && expiresAt > now && existsSync(absFilePath)) {
            return { kind: "hit", entry: existing, absFilePath };
          }
        }

        // Caso B — En progreso: no disparar otro scraping para evitar duplicar créditos.
        if (existing && existing.status === "in_progress") {
          return { kind: "in_progress", entry: existing };
        }

        // Caso C — Cache Miss: marcar status = "in_progress" antes de soltar el lock.
        const relFilePath = toRelativePosixPath(
          path.join(dataDir, "datasets", `${cacheKey}.json`),
          this.moduleRoot
        );
        const inProgressEntry: CacheIndexEntry = {
          pyme_type: slugify(request.pymeType),
          city: slugify(request.city),
          status: "in_progress",
          file_path: relFilePath,
          last_scraped_at: existing?.last_scraped_at ?? null,
          expires_at: existing?.expires_at ?? null,
        };
        index[cacheKey] = inProgressEntry;
        await atomicWriteJson(this.getCacheIndexPath(dataDir), index);

        return { kind: "miss", entry: inProgressEntry };
      });
    } catch (error) {
      await logger.error(
        "cache_index_access_failed",
        `Error al consultar o actualizar cache_index.json para '${cacheKey}'`,
        error,
        { cacheKey, pymeType: request.pymeType, city: request.city }
      );
      throw error;
    }

    if (decision.kind === "hit") {
      const rawDataset = await fs.readFile(decision.absFilePath, "utf-8");
      const data = JSON.parse(rawDataset) as NormalizedDatasetV1;
      await logger.info("cache_hit", `Cache Hit para '${cacheKey}' ($0 Apify)`, {
        cacheKey,
        filePath: decision.entry.file_path,
        expiresAt: decision.entry.expires_at,
        durationMs: Math.round((performance.now() - startedMs) * 100) / 100,
      });
      return {
        status: "ready",
        cacheHit: true,
        cacheKey,
        filePath: decision.entry.file_path,
        cacheEntry: decision.entry,
        data,
      };
    }

    if (decision.kind === "in_progress") {
      await logger.warn(
        "cache_in_progress_blocked",
        `Consulta bloqueada porque '${cacheKey}' ya se encuentra en progreso.`,
        { cacheKey, filePath: decision.entry.file_path }
      );
      return {
        status: "in_progress",
        cacheHit: false,
        cacheKey,
        filePath: decision.entry.file_path,
        cacheEntry: decision.entry,
        message: `Scraping ya en progreso para '${cacheKey}'. Espera a que finalice para evitar duplicar créditos de Apify.`,
      };
    }

    const invocation: WorkerInvocationPayload = {
      pymeType: request.pymeType,
      city: request.city,
      cacheKey,
      mode,
      dataDir,
      ttlDays,
      maxPostsPerProfile,
      discoverySearchLimit,
    };

    await logger.info(
      "cache_miss_worker_triggered",
      `Cache Miss para '${cacheKey}'. Disparando worker automático Top 3.`,
      {
        cacheKey,
        mode,
        ttlDays,
        maxPostsPerProfile,
        discoverySearchLimit,
        waitForCompletion,
      }
    );

    try {
      await this.invokePythonWorker(invocation, waitForCompletion);
    } catch (error) {
      await logger.error(
        "worker_execution_failed",
        `Fallo en la ejecución del worker automático para '${cacheKey}'`,
        error,
        {
          cacheKey,
          durationMs: Math.round((performance.now() - startedMs) * 100) / 100,
        }
      );
      await this.markCacheStatus(
        dataDir,
        cacheKey,
        request.pymeType,
        request.city,
        "failed"
      ).catch(() => {});
      throw error;
    }

    if (!waitForCompletion) {
      return {
        status: "in_progress",
        cacheHit: false,
        cacheKey,
        filePath: decision.entry.file_path,
        cacheEntry: decision.entry,
        message: `Worker automático Top 3 disparado en segundo plano para '${cacheKey}'.`,
      };
    }

    const updatedIndex = await this.readCacheIndex();
    const updatedEntry = updatedIndex[cacheKey];
    if (!updatedEntry || updatedEntry.status !== "ready") {
      const stateError = new Error(
        `El worker finalizó pero '${cacheKey}' no quedó en estado 'ready' (estado actual: ${updatedEntry?.status ?? "desconocido"}).`
      );
      await logger.error(
        "worker_post_state_invalid",
        stateError.message,
        stateError,
        { cacheKey, actualStatus: updatedEntry?.status ?? null }
      );
      throw stateError;
    }

    const absDatasetPath = this.getDatasetAbsolutePath(updatedEntry.file_path);
    const datasetContent = await fs.readFile(absDatasetPath, "utf-8");
    const dataset = JSON.parse(datasetContent) as NormalizedDatasetV1;

    await logger.info(
      "cache_miss_completed",
      `Scraping automático Top 3 completado para '${cacheKey}'`,
      {
        cacheKey,
        filePath: updatedEntry.file_path,
        totalBusinesses: dataset.metadata.total_businesses,
        totalPosts: dataset.metadata.total_posts,
        durationMs: Math.round((performance.now() - startedMs) * 100) / 100,
      }
    );

    return {
      status: "ready",
      cacheHit: false,
      cacheKey,
      filePath: updatedEntry.file_path,
      cacheEntry: updatedEntry,
      data: dataset,
    };
  }
}

export async function getOrScrapeDataset(
  request: ScrapeRequest,
  options?: CacheControllerOptions
): Promise<CacheAsideResponse> {
  const controller = new CacheController(options);
  return controller.getOrScrapeDataset(request);
}
