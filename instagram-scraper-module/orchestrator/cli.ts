import { CacheController, type ScrapeMode } from "./cacheController.js";

function parseArgs(argv: string[]): {
  pymeType: string;
  city: string;
  mode: ScrapeMode;
  waitForCompletion: boolean;
} {
  let pymeType = "";
  let city = "";
  let mode: ScrapeMode = "both";
  let waitForCompletion = true;

  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--handles") {
      throw new Error(
        "El parámetro --handles fue deshabilitado: el módulo funciona únicamente en modo automático (descubrimiento local Top 3 por seguidores)."
      );
    } else if (arg === "--pyme-type" && argv[i + 1]) {
      pymeType = argv[++i];
    } else if (arg === "--city" && argv[i + 1]) {
      city = argv[++i];
    } else if (arg === "--mode" && argv[i + 1]) {
      const candidate = argv[++i];
      if (candidate !== "both" && candidate !== "posts" && candidate !== "reels") {
        throw new Error(`Modo inválido: ${candidate}. Usa both | posts | reels.`);
      }
      mode = candidate;
    } else if (arg === "--async") {
      waitForCompletion = false;
    }
  }

  if (!pymeType || !city) {
    throw new Error(
      "Uso: npm run orchestrate -- --pyme-type <rubro> --city <ciudad> [--mode both|posts|reels] [--async]"
    );
  }

  return { pymeType, city, mode, waitForCompletion };
}

async function main(): Promise<void> {
  const parsed = parseArgs(process.argv.slice(2));
  const controller = new CacheController();
  const result = await controller.getOrScrapeDataset(parsed);
  process.stdout.write(`${JSON.stringify(result, null, 2)}\n`);
}

main().catch((err) => {
  process.stderr.write(`${err instanceof Error ? err.message : String(err)}\n`);
  process.exit(1);
});
