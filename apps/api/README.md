# HackInfraFuturo API (`apps/api`)

Backend unificado en **Python 3.12+**, **FastAPI**, **Pydantic v2** y **`uv`** que agrupa los módulos de dominio (**GEO** e **Instagram**) y los expone bajo una capa estandarizada de **Agent Tools** lista para ser consumida por el agente de IA.

## Estructura estandarizada

```text
apps/api/
├── .env.example                      # Configuración unificada (IA, GEO, Apify/Instagram, Logs)
├── pyproject.toml                    # Dependencias, Ruff y Pytest
├── data/                             # Persistencia local (ignorada en git)
│   ├── geo/                          # Colecciones JSON normalizadas de GEO
│   ├── instagram/                    # Cache-Aside 30 días (cache_index.json, datasets/, media/)
│   └── logs/                         # Logs estructurados JSONL (app.log y errors.log)
├── src/app/
│   ├── main.py                       # App FastAPI + lifespan (logs y recuperación de tareas)
│   ├── core/
│   │   ├── config.py                 # Settings unificados (pydantic-settings)
│   │   └── logging.py                # Logger JSONL rotativo compartido
│   ├── api/v1/router.py              # Registra /geo, /instagram y /tools
│   ├── modules/
│   │   ├── geo/                      # Módulo de análisis GEO (visibilidad en IA + auditoría web)
│   │   └── instagram/                # Módulo de scraping automático Top 3 + Cache-Aside 30 días
│   └── agents/
│       └── tools/                    # Capa estándar de tools para el agente de IA
│           ├── base.py               # Contrato AgentTool / ToolDefinition / ToolResult
│           ├── geo_tool.py           # Tools: geo_analyze_brand y geo_audit_website
│           ├── instagram_tool.py     # Tool: instagram_scrape_top_competitors
│           ├── registry.py           # ToolRegistry (JSON Schema + formato OpenAI/Velum)
│           └── routes.py             # Endpoints /api/v1/tools
└── tests/
    ├── test_geo.py                   # Pruebas del módulo GEO
    ├── test_instagram.py             # Pruebas del módulo Instagram (Top 3, Cache-Aside, API, logs)
    └── test_agent_tools.py           # Pruebas del registro y ejecución estándar de Agent Tools
```

## Configuración y ejecución

```bash
cd apps/api
cp .env.example .env
# Completar claves reales en .env (INKLING_API_KEY, TAVILY_API_KEY, APIFY_API_TOKEN, etc.)
uv sync
```

### Levantar el servidor API

```bash
cd apps/api
uv run uvicorn app.main:app --reload
```

Endpoints principales:
- `GET /health`
- `GET/POST /api/v1/geo/...` — Módulo GEO (marcas, preguntas, rondas, fuentes, auditoría, informe).
- `POST /api/v1/instagram/scrape` — Scraping automático Top 3 con caché local de 30 días.
- `GET /api/v1/instagram/cache` y `GET /api/v1/instagram/datasets/{cache_key}`
- `GET /api/v1/tools`, `GET /api/v1/tools/openai`, `POST /api/v1/tools/{tool_name}/invoke`

### Ejecutar Instagram por CLI (modo automático Top 3)

```bash
cd apps/api
uv run python -m app.modules.instagram.cli --pyme-type veterinaria --city Santiago
```

### Uso desde el futuro Agente de IA

```python
from app.agents.tools import get_tool_registry

registry = get_tool_registry()
openai_tools = registry.to_openai_tools()  # listo para OpenAI / Velum function calling

result = await registry.invoke(
    "instagram_scrape_top_competitors",
    {"pyme_type": "veterinaria", "city": "Santiago"},
)
```

## Validación y calidad

```bash
cd apps/api
uv run ruff check src tests
uv run pytest -v
```
