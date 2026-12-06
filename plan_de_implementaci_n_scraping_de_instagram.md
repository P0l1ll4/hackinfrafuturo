# Plan de Implementación: Módulo de Scraping de Instagram (JSON Normalizado + Cache-Aside 30 días)

## Objetivo del Módulo

Construir un sistema **modular, desacoplado y sin dependencias de base de datos** que extraiga publicaciones y métricas clave de cuentas de Instagram de competidores locales (vía Apify), **normalice todos los resultados en un formato JSON único (`v1.0`)**, y los persista localmente en disco junto con sus imágenes.

Para evitar el gasto innecesario de créditos de Apify, el módulo implementa un patrón **Cache-Aside con un TTL de 30 días** controlado mediante un índice JSON por combinación de `(pyme_type, city)`. Si un rubro y ciudad ya fueron consultados dentro de los últimos 30 días, el sistema lee directamente el archivo JSON local con **costo $0**.

> **Contexto futuro:** Los datos iniciales del usuario (`pyme_type`, `city`, `@handle`) llegarán más adelante desde la *landing page*, y estos archivos JSON normalizados servirán como fuente directa para poblar la base de datos unificada del proyecto cuando se defina.

---

## Arquitectura Modular y Lenguajes Recomendados

| Módulo | Lenguaje / Tecnología | Responsabilidad |
| :--- | :--- | :--- |
| **1. Persistencia y Caché** | **Sistema de Archivos (JSON + Imágenes)** | Almacenar el índice de caché (`cache_index.json`), los datasets normalizados por `(pyme_type, city)` y las miniaturas descargadas. |
| **2. Orquestador Cache-Aside** | **TypeScript (Node.js)** | Recibir la consulta (`pyme_type`, `city`), leer `cache_index.json` para verificar el TTL de 30 días y decidir si retorna el JSON local (*Cache Hit*) o dispara el worker (*Cache Miss*). |
| **3. Worker de Scraping y ETL** | **Python 3.11+** | Conectar con `apify-client`, descargar imágenes localmente, normalizar el JSON a esquema `v1.0` y escribir los archivos de forma atómica. |

### Estructura de Carpetas Sugerida

```text
instagram-scraper-module/
├── .env                                  # Credenciales (APIFY_API_TOKEN ya disponible)
├── data/                                 # Almacenamiento local (ignorado en git si pesa mucho)
│   ├── cache_index.json                  # Control de TTL de 30 días y locks de concurrencia
│   ├── datasets/                         # JSON normalizados listos para consumir o migrar a BD
│   │   └── veterinaria__santiago.json    # Formato: {pyme_type}__{city}.json (slugificado)
│   └── media/                            # Imágenes permanentes descargadas de Instagram
│       └── veterinaria__santiago/
│           └── {ig_handle}/
│               └── {shortcode}.jpg
├── orchestrator/                         # Capa API / Cache-Aside (TypeScript)
│   └── cacheController.ts                # Verifica TTL de 30 días y lee/dispara el worker
└── worker/                               # Pipeline ETL de Scraping (Python)
    ├── main.py                           # Punto de entrada del worker
    ├── apify_client_wrapper.py           # Llamadas a Apify (Posts y Reels)
    ├── media_downloader.py               # Descarga local de imágenes/miniaturas
    ├── normalizer.py                     # Transformación estricta a JSON v1.0
    └── file_storage.py                   # Lectura/escritura atómica de JSON y cache_index
```

---

## Fase 1: Configuración Inicial (`.env`)

Crear el archivo `.env` en la raíz del módulo:

```env
# Apify (ingresar token ya obtenido)
APIFY_API_TOKEN=tu_token_aqui

# Rutas locales de almacenamiento
DATA_DIR=./data

# Reglas de Caché y Scraping
CACHE_TTL_DAYS=30
MAX_POSTS_PER_PROFILE=10
```

---

## Fase 2: Estructura de los Archivos JSON

### 2.1 Índice de Caché (`data/cache_index.json`)
Controla qué combinaciones de `(pyme_type, city)` ya fueron scrapeadas, cuándo vencen (TTL 30 días) y evita ejecuciones duplicadas simultáneas.

```json
{
  "veterinaria__santiago": {
    "pyme_type": "veterinaria",
    "city": "santiago",
    "status": "ready",
    "file_path": "data/datasets/veterinaria__santiago.json",
    "last_scraped_at": "2026-12-06T03:00:00Z",
    "expires_at": "2027-01-05T03:00:00Z"
  }
}
```
*Valores permitidos para `status`: `"ready"` | `"in_progress"` | `"failed"`.*

### 2.2 Dataset Normalizado (`data/datasets/{pyme_type}__{city}.json`)
**Regla estricta:** Nunca guardar el JSON crudo de Apify. Todos los resultados (vengan del scraper de posts o del scraper de reels) deben transformarse a este esquema único `v1.0`:

```json
{
  "schema_version": "1.0",
  "metadata": {
    "pyme_type": "veterinaria",
    "city": "santiago",
    "generated_at": "2026-12-06T03:00:00Z",
    "total_businesses": 15,
    "total_posts": 150
  },
  "businesses": [
    {
      "ig_handle": "vet_ejemplo",
      "name": "Clínica Veterinaria Ejemplo",
      "is_user_owned": false,
      "posts": [
        {
          "source_actor": "apify/instagram-reel-scraper",
          "shortcode": "C9xYz123AbC",
          "url": "https://www.instagram.com/p/C9xYz123AbC/",
          "type": "reel",
          "published_at": "2026-12-01T15:30:00Z",
          "caption": "Texto limpio del post...",
          "hashtags": ["veterinaria", "santiago"],
          "local_media_path": "data/media/veterinaria__santiago/vet_ejemplo/C9xYz123AbC.jpg",
          "metrics": {
            "likes": 450,
            "comments": 32,
            "shares": 115,
            "views": 8200,
            "comment_to_like_ratio": 0.0711,
            "share_rate": 0.0140
          }
        }
      ]
    }
  ]
}
```

### Reglas del Normalizador (`worker/normalizer.py`)
1. **Slugificación de llaves:** Normalizar `pyme_type` y `city` a minúsculas, sin tildes y con guiones bajos (ej. `"Viña del Mar"` -> `"vina_del_mar"`) para generar llaves consistentes.
2. **Tipos de post:** Mapear tipos de Instagram (`Video`, `Sidecar`, `GraphImage`, `Clips`) estrictamente a `"reel"`, `"carousel"` o `"image"`.
3. **Métricas seguras:** Convertir cualquier métrica `null`/`None` a `0`.
4. **Fechas:** Estandarizar todas las fechas a **ISO-8601 UTC**.
5. **Ratios precalculados:** Calcular `comment_to_like_ratio` y `share_rate` protegiendo siempre divisiones por cero (`0.0`).

---

## Fase 3: Flujo de Ejecución (Cache-Aside + ETL)

### Paso 1: Verificación de Caché (`orchestrator/cacheController.ts`)
Cuando el sistema solicita datos para `(pyme_type, city)` + lista de `@handles`:
1. Generar la llave `cacheKey = "${slug(pyme_type)}__${slug(city)}"`.
2. Leer `data/cache_index.json` (si no existe, inicializarlo como `{}`).
3. **Caso A — Cache Hit:** Existe `cacheKey` con `status === "ready"` y `new Date(expires_at) > new Date()`.
   - Leer y retornar directamente el archivo JSON en `file_path`. **Fin del flujo ($0 gasto en Apify).**
4. **Caso B — En progreso:** Existe `cacheKey` con `status === "in_progress"`.
   - No disparar otro scraping; devolver estado de espera para evitar duplicar créditos.
5. **Caso C — Cache Miss (no existe o venció el TTL de 30 días):**
   - Actualizar `cache_index.json` marcando `status = "in_progress"`.
   - Invocar el worker de Python (`worker/main.py`) pasando `pyme_type`, `city` y los `@handles`.

### Paso 2: Extracción en Apify (`worker/apify_client_wrapper.py`)
1. Ejecutar `apify/instagram-scraper` (posts generales) y/o `apify/instagram-reel-scraper` (para obtener `sharesCount` y `viewsCount`).
2. **Regla de ahorro:** `resultsLimit: 10` por perfil y **no extraer comentarios** (solo el contador `commentsCount`).

### Paso 3: Descarga Local de Imágenes (`worker/media_downloader.py`)
1. Descargar la miniatura/imagen temporal (`displayUrl`) de cada post (ya que las URLs de Instagram expiran en horas/días).
2. Guardar en `data/media/{cacheKey}/{ig_handle}/{shortcode}.jpg`.
3. Retornar la ruta local relativa (`local_media_path`).

### Paso 4: Normalización y Escritura Atómica (`worker/normalizer.py` + `worker/file_storage.py`)
1. Pasar cada ítem por `normalizer.py` adjuntando `local_media_path`.
2. **Escritura atómica:** Escribir primero en un archivo temporal (`{cacheKey}.json.tmp`) y luego renombrarlo a `data/datasets/{cacheKey}.json` para evitar archivos corruptos si el proceso se interrumpe.
3. Actualizar `data/cache_index.json`:
   - `status = "ready"`
   - `last_scraped_at = NOW()`
   - `expires_at = NOW() + 30 days`
4. *(En caso de error crítico)*: Actualizar `status = "failed"` en `cache_index.json` para permitir reintentos.

---

## Fase 4: Checklist de Validación

- [ ] **Cache Miss inicial:** Ejecutar consulta para `("veterinaria", "Santiago")`, verificar que se dispara Apify, se crea `data/datasets/veterinaria__santiago.json` y `cache_index.json` fija `expires_at` a +30 días.
- [ ] **Cache Hit inmediato:** Repetir la misma consulta y confirmar que lee el archivo JSON local en milisegundos sin consumir créditos en Apify.
- [ ] **Protección contra concurrencia:** Verificar que si `status === "in_progress"`, una segunda llamada no inicia otro scraping.
- [ ] **Normalización estricta:** Confirmar que todos los posts en el JSON cumplen el esquema `v1.0` sin campos `null` en `metrics`.
- [ ] **Imágenes locales:** Confirmar que las rutas en `local_media_path` existen en `data/media/` y se abren correctamente.