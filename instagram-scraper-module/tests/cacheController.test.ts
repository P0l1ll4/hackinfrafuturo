import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { performance } from "node:perf_hooks";
import test from "node:test";
import {
  buildCacheKey,
  CacheController,
  DEFAULT_MODULE_ROOT,
  slugify,
} from "../orchestrator/cacheController.js";

const E2E_HARNESS = path.join(
  DEFAULT_MODULE_ROOT,
  "tests",
  "fixtures",
  "e2e_worker_runner.py"
);

async function makeTempWorkspace(): Promise<{ root: string; dataDir: string; counterFile: string }> {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), "ig-scraper-test-"));
  const dataDir = path.join(root, "data");
  const counterFile = path.join(root, "worker_calls.log");
  return { root, dataDir, counterFile };
}

async function readInvocationCount(counterFile: string): Promise<number> {
  try {
    const content = await fs.readFile(counterFile, "utf-8");
    return content.split("\n").filter((line) => line.trim().length > 0).length;
  } catch {
    return 0;
  }
}

async function readJsonLines(logPath: string): Promise<Array<Record<string, unknown>>> {
  const content = await fs.readFile(logPath, "utf-8");
  return content
    .split("\n")
    .filter((line) => line.trim().length > 0)
    .map((line) => JSON.parse(line) as Record<string, unknown>);
}

test("slugify y buildCacheKey coinciden con las reglas de normalización", () => {
  assert.equal(slugify("Viña del Mar"), "vina_del_mar");
  assert.equal(slugify("Santiago"), "santiago");
  assert.equal(buildCacheKey("veterinaria", "Santiago"), "veterinaria__santiago");
  assert.equal(
    buildCacheKey("Clínica Veterinaria", "Viña del Mar"),
    "clinica_veterinaria__vina_del_mar"
  );
});

test("E2E automático Top 3: Cache Miss (+30d), Cache Hit ($0), Schema v1.0, imágenes y logs", async () => {
  const { root, dataDir, counterFile } = await makeTempWorkspace();
  const prevCounterEnv = process.env.TEST_CALL_COUNTER_FILE;
  process.env.TEST_CALL_COUNTER_FILE = counterFile;

  try {
    const controller = new CacheController({
      moduleRoot: root,
      dataDir,
      ttlDays: 30,
      maxPostsPerProfile: 10,
      emitLogStderr: false,
      pythonBin: path.join(DEFAULT_MODULE_ROOT, ".venv", "bin", "python"),
      workerArgsPrefix: [E2E_HARNESS],
    });

    // 1. Cache Miss inicial automático (sin handles manuales)
    const missResult = await controller.getOrScrapeDataset({
      pymeType: "veterinaria",
      city: "Santiago",
    });

    assert.equal(missResult.status, "ready");
    assert.equal(missResult.cacheHit, false);
    assert.equal(missResult.cacheKey, "veterinaria__santiago");
    assert.equal(missResult.filePath, "data/datasets/veterinaria__santiago.json");
    assert.equal(await readInvocationCount(counterFile), 1);

    // Verificar ranking estricto Top 3 ordenado por seguidores descendente
    assert.equal(missResult.data.metadata.total_businesses, 3);
    assert.deepEqual(
      missResult.data.businesses.map((b) => b.ig_handle),
      ["vet_top1", "vet_top2", "vet_top3"]
    );
    assert.deepEqual(
      missResult.data.businesses.map((b) => b.followers_count),
      [31000, 18200, 7500]
    );

    // Verificar cache_index.json con expires_at a +30 días
    const index = await controller.readCacheIndex();
    const indexEntry = index["veterinaria__santiago"];
    assert.ok(indexEntry);
    assert.equal(indexEntry.status, "ready");
    assert.ok(indexEntry.last_scraped_at);
    assert.ok(indexEntry.expires_at);
    const diffMs =
      new Date(indexEntry.expires_at).getTime() -
      new Date(indexEntry.last_scraped_at).getTime();
    assert.equal(diffMs, 30 * 24 * 60 * 60 * 1000);

    // Verificar esquema v1.0, métricas sin null e imágenes locales JPEG válidas
    assert.equal(missResult.data.schema_version, "1.0");
    assert.equal(missResult.data.metadata.total_posts, 2);

    for (const business of missResult.data.businesses) {
      for (const post of business.posts) {
        assert.ok(["reel", "carousel", "image"].includes(post.type));
        for (const [metricKey, metricVal] of Object.entries(post.metrics)) {
          assert.notEqual(metricVal, null, `metrics.${metricKey} no debe ser null`);
          assert.equal(typeof metricVal, "number");
        }

        const absImgPath = path.join(root, post.local_media_path);
        const imgBytes = await fs.readFile(absImgPath);
        assert.equal(imgBytes[0], 0xff);
        assert.equal(imgBytes[1], 0xd8);
        assert.equal(imgBytes[imgBytes.length - 2], 0xff);
        assert.equal(imgBytes[imgBytes.length - 1], 0xd9);
      }
    }

    // 2. Cache Hit inmediato ($0 Apify)
    const startMs = performance.now();
    const hitResult = await controller.getOrScrapeDataset({
      pymeType: "veterinaria",
      city: "Santiago",
    });
    const elapsedMs = performance.now() - startMs;

    assert.equal(hitResult.status, "ready");
    assert.equal(hitResult.cacheHit, true);
    assert.equal(await readInvocationCount(counterFile), 1);
    assert.deepEqual(hitResult.data, missResult.data);
    assert.ok(elapsedMs < 500, `Cache Hit debería ser rápido, tardó ${elapsedMs.toFixed(1)}ms`);

    // 3. Verificar logs estructurados de orquestador y worker
    const orchestratorLogs = await readJsonLines(path.join(dataDir, "logs", "orchestrator.log"));
    const orchestratorEvents = orchestratorLogs.map((entry) => entry.event);
    assert.ok(orchestratorEvents.includes("cache_miss_worker_triggered"));
    assert.ok(orchestratorEvents.includes("cache_miss_completed"));
    assert.ok(orchestratorEvents.includes("cache_hit"));

    const workerLogs = await readJsonLines(path.join(dataDir, "logs", "worker.log"));
    const workerEvents = workerLogs.map((entry) => entry.event);
    assert.ok(workerEvents.includes("discovery_completed"));
    assert.ok(workerEvents.includes("worker_completed"));

    // 4. Expiración TTL (+31 días) vuelve a disparar Cache Miss
    const futureNow = new Date(Date.now() + 31 * 24 * 60 * 60 * 1000);
    const expiredController = new CacheController({
      moduleRoot: root,
      dataDir,
      ttlDays: 30,
      emitLogStderr: false,
      pythonBin: path.join(DEFAULT_MODULE_ROOT, ".venv", "bin", "python"),
      workerArgsPrefix: [E2E_HARNESS],
      nowProvider: () => futureNow,
    });
    const refreshedResult = await expiredController.getOrScrapeDataset({
      pymeType: "veterinaria",
      city: "Santiago",
    });
    assert.equal(refreshedResult.status, "ready");
    assert.equal(refreshedResult.cacheHit, false);
    assert.equal(await readInvocationCount(counterFile), 2);
  } finally {
    if (prevCounterEnv === undefined) {
      delete process.env.TEST_CALL_COUNTER_FILE;
    } else {
      process.env.TEST_CALL_COUNTER_FILE = prevCounterEnv;
    }
    await fs.rm(root, { recursive: true, force: true });
  }
});

test("Protección contra concurrencia: llamadas simultáneas y estado in_progress no duplican scraping", async () => {
  const { root, dataDir, counterFile } = await makeTempWorkspace();
  const prevCounterEnv = process.env.TEST_CALL_COUNTER_FILE;
  const prevDelayEnv = process.env.TEST_WORKER_DELAY_MS;
  process.env.TEST_CALL_COUNTER_FILE = counterFile;
  process.env.TEST_WORKER_DELAY_MS = "400";

  try {
    const controller = new CacheController({
      moduleRoot: root,
      dataDir,
      ttlDays: 30,
      emitLogStderr: false,
      pythonBin: path.join(DEFAULT_MODULE_ROOT, ".venv", "bin", "python"),
      workerArgsPrefix: [E2E_HARNESS],
    });

    const [first, second] = await Promise.all([
      controller.getOrScrapeDataset({ pymeType: "veterinaria", city: "Santiago" }),
      controller.getOrScrapeDataset({ pymeType: "veterinaria", city: "Santiago" }),
    ]);

    const statuses = [first.status, second.status].sort();
    assert.deepEqual(statuses, ["in_progress", "ready"]);
    assert.equal(await readInvocationCount(counterFile), 1);

    // Confirmar log WARNING en errors.log por bloqueo de concurrencia
    const errorLogs = await readJsonLines(path.join(dataDir, "logs", "errors.log"));
    assert.ok(
      errorLogs.some(
        (entry) =>
          entry.event === "cache_in_progress_blocked" && entry.level === "WARNING"
      )
    );
  } finally {
    if (prevCounterEnv === undefined) {
      delete process.env.TEST_CALL_COUNTER_FILE;
    } else {
      process.env.TEST_CALL_COUNTER_FILE = prevCounterEnv;
    }
    if (prevDelayEnv === undefined) {
      delete process.env.TEST_WORKER_DELAY_MS;
    } else {
      process.env.TEST_WORKER_DELAY_MS = prevDelayEnv;
    }
    await fs.rm(root, { recursive: true, force: true });
  }
});

test("Error crítico registra en data/logs/errors.log, marca status=failed y permite reintento", async () => {
  const { root, dataDir, counterFile } = await makeTempWorkspace();
  const prevCounterEnv = process.env.TEST_CALL_COUNTER_FILE;
  const prevFailEnv = process.env.TEST_WORKER_FAIL;
  process.env.TEST_CALL_COUNTER_FILE = counterFile;
  process.env.TEST_WORKER_FAIL = "1";

  try {
    const controller = new CacheController({
      moduleRoot: root,
      dataDir,
      ttlDays: 30,
      emitLogStderr: false,
      pythonBin: path.join(DEFAULT_MODULE_ROOT, ".venv", "bin", "python"),
      workerArgsPrefix: [E2E_HARNESS],
    });

    await assert.rejects(
      () =>
        controller.getOrScrapeDataset({
          pymeType: "veterinaria",
          city: "Santiago",
        }),
      /El worker Python terminó con código 1/
    );

    const failedIndex = await controller.readCacheIndex();
    assert.equal(failedIndex["veterinaria__santiago"]?.status, "failed");

    const errorLogs = await readJsonLines(path.join(dataDir, "logs", "errors.log"));
    assert.ok(errorLogs.some((entry) => entry.event === "worker_execution_failed"));
    assert.ok(errorLogs.some((entry) => entry.event === "worker_failed"));

    // Reintento tras recuperación
    process.env.TEST_WORKER_FAIL = "0";
    const retryResult = await controller.getOrScrapeDataset({
      pymeType: "veterinaria",
      city: "Santiago",
    });
    assert.equal(retryResult.status, "ready");
    assert.equal(retryResult.cacheHit, false);
    assert.equal(await readInvocationCount(counterFile), 2);
  } finally {
    if (prevCounterEnv === undefined) {
      delete process.env.TEST_CALL_COUNTER_FILE;
    } else {
      process.env.TEST_CALL_COUNTER_FILE = prevCounterEnv;
    }
    if (prevFailEnv === undefined) {
      delete process.env.TEST_WORKER_FAIL;
    } else {
      process.env.TEST_WORKER_FAIL = prevFailEnv;
    }
    await fs.rm(root, { recursive: true, force: true });
  }
});
