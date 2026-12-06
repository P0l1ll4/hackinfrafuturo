# Instagram Scraper Module (Automático Top 3 + JSON v1.0 + Cache-Aside 30 días)

Módulo desacoplado sin dependencias de base de datos que funciona **únicamente en modo automático**: a partir de `(pyme_type, city)` descubre cuentas públicas locales de Instagram en Apify, selecciona estrictamente el **Top 3 con más seguidores**, extrae sus publicaciones/reels, descarga miniaturas localmente, normaliza al esquema `v1.0`, aplica caché en disco con TTL de 30 días y guarda logs estructurados en `data/logs/`.

## Estructura

```text
instagram-scraper-module/
├── .env                          # Credenciales locales (APIFY_API_TOKEN)
├── data/
│   ├── cache_index.json          # Índice TTL 30 días + control de concurrencia
│   ├── datasets/                 # JSON normalizados v1.0 ({pyme_type}__{city}.json)
│   ├── media/                    # Imágenes locales ({cacheKey}/{ig_handle}/{shortcode}.jpg)
│   └── logs/                     # Logs estructurados JSONL
│       ├── orchestrator.log      # Eventos del orquestador TypeScript
│       ├── worker.log            # Eventos del pipeline ETL Python
│       └── errors.log            # Consolidado de WARNING y ERROR con trazas
├── orchestrator/
│   ├── cacheController.ts        # Orquestador Cache-Aside (TypeScript)
│   ├── logger.ts                 # Logger estructurado JSONL (TypeScript)
│   └── cli.ts                    # Interfaz CLI (solo --pyme-type y --city)
├── worker/
│   ├── main.py                   # Pipeline ETL automático Top 3 (Python 3.11+)
│   ├── apify_client_wrapper.py   # Descubrimiento Top 3 + Posts/Reels en Apify
│   ├── media_downloader.py       # Descarga atómica local de miniaturas
│   ├── normalizer.py             # Transformación estricta a JSON v1.0
│   ├── file_storage.py           # Lectura/escritura atómica y lock de cache_index
│   └── logger.py                 # Logger rotativo JSONL (Python)
└── tests/
    ├── test_worker.py            # Pruebas unitarias/integración del worker Python
    └── cacheController.test.ts   # Pruebas E2E Cache-Aside TypeScript + Python
```

## Configuración

1. Configura tu token real en `.env`:
   ```env
   APIFY_API_TOKEN=apify_api_xxxxxxxxxxxxxxxx
   DATA_DIR=./data
   CACHE_TTL_DAYS=30
   TOP_COMPETITORS=3
   DISCOVERY_SEARCH_LIMIT=15
   MAX_POSTS_PER_PROFILE=10
   LOG_LEVEL=INFO
   ```
2. Instala dependencias (si aún no están instaladas):
   ```bash
   uv sync
   npm install
   ```

## Uso (100% Automático — Top 3)

### Desde el Orquestador Cache-Aside (TypeScript / CLI)

```bash
npm run orchestrate -- --pyme-type veterinaria --city Santiago
```

### Desde código TypeScript

```ts
import { getOrScrapeDataset } from "./orchestrator/cacheController.js";

const result = await getOrScrapeDataset({
  pymeType: "veterinaria",
  city: "Santiago",
});
```

### Ejecución directa del Worker Python

```bash
.venv/bin/python -m worker.main --pyme-type veterinaria --city Santiago
```

## Logs y diagnóstico de errores

Todos los eventos se guardan en formato JSON Lines (`.log` con 1 objeto JSON por línea) dentro de `data/logs/`:
- `data/logs/orchestrator.log`: decisiones de caché (`cache_hit`, `cache_miss_worker_triggered`, `cache_in_progress_blocked`, `cache_miss_completed`).
- `data/logs/worker.log`: descubrimiento Top 3 (`discovery_started`, `discovery_profile_enrichment_started`, `discovery_completed`), llamadas a actores de Apify y escritura de datasets.
- `data/logs/errors.log`: consolidado de `WARNING` y `ERROR` de ambos componentes incluyendo tipo de error, mensaje, contexto y `traceback`/`stack`.

## Validación y Pruebas

```bash
npm test
```
