# Plan: scraper de reseñas de Google Maps

Dec 6, 2026 · @Norman

## Resumen

Este plan cubre el dominio 1 del proyecto: recolectar opiniones reales de Google Maps y resultados de Google Search sobre la competencia de cada pyme cliente (veterinarias, restaurantes, peluquerías u otros rubros). El resultado es una base histórica de 24 meses que se refresca cada 7 días, y que otro worker usa para generar sugerencias semanales de marketing.

- **Para qué:** entregar a cada cliente sugerencias semanales basadas en lo que valoran (y critican) los clientes de su competencia: mismo rubro, dentro de un radio cercano.
- **Alcance:** descubrir competidores, descargar reseñas de Maps (estrellas, texto, fecha y respuesta del dueño) y capturar resultados de Google Search.
- **Fuera de alcance:** los resúmenes y las sugerencias (otro worker), Instagram (dominio 2) y las consultas a modelos de IA (dominio 3). No se guarda el nombre de quien escribe la reseña.
- **Decisión central:** la captura corre por cola y a ritmo lento; las sugerencias leen solo la base. Con la base cargada, una sugerencia sale en minutos. Un cliente nuevo (cold start) espera entre horas y un par de días por su primer informe.
- **Riesgo asumido:** el scraping va contra los Términos de Servicio de Google, y ahora es parte de un servicio comercial. El diseño reduce el riesgo y aísla sus consecuencias, pero no lo elimina.

La crítica al final es parte del plan: con el propósito aclarado, varias debilidades desaparecen, pero aparecen otras.

## Veredicto del dominio 1

El dominio 1 es viable y debería ser la columna vertebral del proyecto, pero de sus cinco piezas solo tres valen lo que cuestan: el descubrimiento de competencia, el perfil de Maps y las reseñas. Google Search se justifica únicamente para medir posiciones en pocas palabras clave, y solo si la posición dentro de Maps no alcanza. Como fuente de contenido, Search no se justifica.

### Criterios de evaluación

Cada pieza se puntúa de 1 a 5 en ocho criterios, y 5 es siempre lo favorable: en riesgo y en costos, 5 significa riesgo o costo bajo. Los mismos criterios sirven después para evaluar Instagram (dominio 2) y las consultas a IA (dominio 3), y así comparar los tres dominios en la misma escala.

| Criterio | Pregunta que responde |
| --- | --- |
| Valor | ¿Qué sugerencia concreta de marketing permite hacer? |
| Cobertura | ¿Qué parte de las pymes del rubro tiene datos en esa fuente? |
| Calidad | ¿Qué tan confiable y comparable es el dato? |
| Riesgo | ¿Qué exposición legal o de Términos de Servicio implica? |
| Fragilidad | ¿Qué tan seguido se rompe sin aviso? |
| Construcción | ¿Cuánto trabajo cuesta construirla? |
| Costo por cliente | ¿Cuánto tráfico y mantenimiento agrega cada cliente activo? |
| Rapidez | ¿Qué tan rápido entrega datos para un cliente nuevo? |

### Puntaje por pieza

| Pieza | Valor | Cobertura | Calidad | Riesgo | Fragilidad | Construcción | Costo por cliente | Rapidez | Veredicto |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Perfil de Maps (fotos, horario, web, atributos, respuestas del dueño, ritmo de reseñas) | 5 | 5 | 4 | 3 | 3 | 5 | 5 | 5 | Agregar: el plan lo omitía |
| Reseñas de Maps (24 meses) | 5 | 3 | 4 | 2 | 2 | 2 | 3 | 2 | Mantener: es el núcleo y la parte cara |
| Descubrimiento de competencia | 4 | 5 | 3 | 3 | 3 | 5 | 5 | 5 | Mantener, corrigiendo la clasificación por rubro |
| Search: posición en 3 a 5 palabras clave | 4 | 4 | 3 | 2 | 2 | 3 | 3 | 4 | Condicional: solo si la posición en Maps no alcanza |
| Search: contenido de los resultados | 2 | 2 | 2 | 2 | 1 | 2 | 2 | 3 | Descartar |

Los puntajes son un juicio informado, no una medición. La Fase 0 y el piloto deberían corregir los de calidad, fragilidad y costo por cliente.

### Por qué cada veredicto

- **Perfil de Maps: la falla más grande del plan era no incluirlo.** Para una pyme, las sugerencias más accionables suelen ser básicas: subir fotos, completar el horario, elegir bien la categoría, responder reseñas. Esos datos vienen en la misma pasada de gosom, sin cuenta y sin tráfico extra. Con poco costo, una comparación como "tus competidores tienen en promedio 80 fotos y tú 4" es directa de entender para el cliente.
- **Reseñas: son la voz real del cliente, pero en pymes son escasas.** Una veterinaria de barrio puede tener 30 reseñas en total y 5 en el último año. Por eso la ventana de 24 meses sí se justifica en pymes, y el análisis conviene hacerlo por temas sobre todo el grupo de competidores, no local por local. Es la pieza más cara y riesgosa, porque es la única que necesita cuenta con sesión.
- **Descubrimiento: la debilidad es la clasificación por rubro, no la técnica.** Las categorías de Maps son inconsistentes: una veterinaria puede figurar como "Veterinario", "Clínica veterinaria" u "Hospital de animales", y una tienda de mascotas puede colarse en la búsqueda. Hace falta una lista de categorías equivalentes por rubro. Un radio fijo también falla: en el centro de Viña 1 km trae 15 competidores y en una comuna rural, ninguno. Conviene ampliar el radio hasta juntar N competidores, con un máximo.
- **Search como medición de posición: útil, pero puede sobrar.** Saber quién aparece primero cuando alguien busca "veterinaria en Viña del Mar" es justo lo que vende el marketing de visibilidad. Pero el orden en que Maps devuelve los resultados de esa búsqueda ya se captura gratis en el descubrimiento. Primero hay que medir con Maps, y agregar Search solo si esa señal no basta.
- **Search como contenido: no se justifica.** Los resultados orgánicos suelen ser directorios y blogs. Aprovecharlos obliga a scrapear también esos sitios, en la fuente más frágil y sin alternativa oficial.

### Riesgos que el veredicto no resuelve

- **Dependencia de una cuenta en un servicio pagado.** Sigue siendo el riesgo principal (ver la crítica del plan).
- **El texto de las reseñas también contiene datos personales.** Aunque no se guarde el autor, muchas reseñas nombran personas ("la doctora Paula fue un amor"). Conviene enmascarar nombres propios antes de pasar el texto al agente de sugerencias, pensando en la Ley 21.719, que rige desde el 15 de octubre de 2027.
- **Reseñas falsas.** Un competidor con reseñas compradas distorsiona tanto el análisis como las sugerencias. Rachas inusuales (muchas reseñas de 5 estrellas en pocos días) deberían marcarse antes del análisis.

### Cómo usar esto para contrastar con los dominios 2 y 3

La tabla de puntajes se puede repetir con las piezas de Instagram y de las IA. En el dominio 3, conviene evaluar por separado dos usos: la IA como fuente de datos (probablemente con baja calidad, porque sin datos reales inventa competidores y opiniones) y la IA como medición de visibilidad, es decir, si un asistente recomienda o no a la pyme cuando alguien le pregunta. El segundo uso puede valer bastante más que el primero.

## Arquitectura

Son tres colectores (gosom, serp-worker y reviews-worker), una base PostgreSQL y dos piezas de control (planificador y alertas), todo en un solo equipo con una salida de red dedicada. El agente de sugerencias nunca le habla a Google: solo lee la base.

&#91;embedded content: arquitectura · 5 contenedores y 1 salida de red\]

El worker de reseñas va destacado porque concentra el riesgo: usa una cuenta con sesión y mueve el mayor volumen.

| Componente | Qué hace | Por qué este y no otro |
| --- | --- | --- |
| Módem 4G/5G con chip prepago | Salida a internet solo para el scraping | Las IPs móviles se comparten entre muchos usuarios (CGNAT), así que Google es más cuidadoso para bloquearlas. Además aísla tu IP de casa y tus cuentas personales. |
| Mini PC dedicado (16 GB de RAM) | Corre todos los contenedores | Ahora hay dos navegadores (Search y Maps), y cada uno usa de 1 a 2 GB. Un VPS sale con IP de datacenter, que es lo primero que Google marca. |
| gosom/google-maps-scraper | Encuentra la competencia alrededor del cliente y trae rating y total de reseñas | Ya resuelve la búsqueda en Maps y el parseo. Licencia MIT. Corre al dar de alta un cliente y una vez al mes. |
| serp-worker (Python + Playwright) | Captura resultados de Google Search por consulta | Desde enero de 2025 Search exige JavaScript, así que un cliente HTTP simple ya no sirve. Va sin sesión para no exponer la cuenta de Maps. |
| reviews-worker (Python + Playwright) | Backfill de 24 meses y deltas semanales de reseñas | gosom trae como máximo unas 300 reseñas por local y no hace deltas. El perfil persistente evita automatizar el login, y capturar `listugcposts` evita depender de las clases CSS. |
| PostgreSQL | Base histórica y cola de trabajos | Con `SELECT … FOR UPDATE SKIP LOCKED` sirve de cola con prioridades sin agregar Redis. `UPSERT` por `review_id` absorbe las reseñas editadas. |
| Planificador semanal | Encola cada día los locales con TTL vencido | Reparte los clientes entre los días de la semana para que el tráfico sea parejo. |
| FastAPI | Lectura para el agente y refresco manual | Separa el consumo de la captura. El refresco manual pasa por la misma cola, no salta el ritmo. |
| Alertas (bot de Telegram) | Avisa y detiene los workers | Google casi nunca bloquea con un error explícito. Sin un fusible, el worker seguiría golpeando mientras está marcado. |

## Datos y política de refresco

La base guarda 24 meses de reseñas por local y refresca cada local cuando su TTL de 7 días vence, o antes si alguien lo pide manualmente.

| Tabla | Clave | Contenido |
| --- | --- | --- |
| `clients` | `client_id` | `place_id` de la pyme cliente, rubro, radio en metros, día de refresco asignado |
| `client_competitors` | `(client_id, place_id)` | Distancia en metros, activo o no |
| `places` | `place_id` | Nombre, coordenadas, categorías, rating, total de reseñas, cantidad de fotos, horario, sitio web, atributos, posición en la búsqueda de Maps, `last_synced_at` |
| `reviews` | `review_id` | `place_id`, estrellas, texto, idioma, fecha de publicación y de edición, respuesta del dueño y su fecha, `first_seen_at`, `last_seen_at`. Sin autor. |
| `serp_results` | `(query_id, captured_at, position)` | Tipo de resultado (orgánico, local, preguntas relacionadas), URL, título, snippet, ubicación usada |
| `jobs` | `id` | Tipo, payload, prioridad, `run_after`, intentos, estado |

1. **Ventana de 24 meses.** El backfill baja hasta 24 meses atrás y se borra lo que sale de la ventana. El agente puede usar solo los últimos 12 si le basta. Borrar lo viejo también es minimizar datos personales.
2. **TTL por local, no por cliente.** Si dos clientes comparten un competidor, se descarga una sola vez. En zonas con varios clientes, esto ahorra bastante tráfico.
3. **Refresco programado.** Cada cliente tiene un día asignado, y ese día el planificador encola sus locales con TTL vencido. Así no se concentra todo el tráfico el lunes.
4. **Refresco manual.** `POST /refresh?cliente=…` encola con prioridad alta, pero respeta un mínimo de 24 horas por local. Sin ese límite, el botón manual se vuelve la forma más rápida de quemar la cuenta.
5. **Delta.** Si el total de reseñas no cambió, se salta el local. Si cambió, se ordena por "Más recientes", se corta tras N reseñas conocidas seguidas y se guarda con `UPSERT`.
6. **Respuesta del dueño.** Se guarda porque es una señal directa de marketing: qué competidores responden, qué tan rápido y en qué tono.

## Plan por fases

El orden pone primero lo que puede matar el proyecto: si una validación de la Fase 0 falla, esa fuente no se construye. Las duraciones son estimaciones para una persona a tiempo parcial, en total unas 9 a 11 semanas hasta el piloto.

0. **Validar las dos extracciones a mano (1 a 2 semanas).**
   - Qué: crear la cuenta dedicada y, con scripts mínimos de Playwright, capturar `listugcposts` de 3 pymes de Viña del Mar de rubros distintos (por ejemplo, una veterinaria, un restaurante y una peluquería) y 10 búsquedas de Google Search desde el módem 4G.
   - Criterio de salida (Maps): recuperar al menos el 95% de las reseñas con texto de los últimos 24 meses, comparado con una revisión a mano.
   - Criterio de salida (Search): las 10 búsquedas devuelven resultados completos, sin CAPTCHA, y la ubicación usada se puede fijar (por ejemplo, que "veterinaria Viña del Mar" muestre resultados locales de Viña).
   - Por qué primero: son los dos supuestos más frágiles. Si Search no pasa, se saca del alcance y Maps sigue solo.
1. **Base de datos y API sin scraping (1 semana).**
   - Qué: `docker-compose.yml` con Postgres y FastAPI, las tablas de la sección de datos y un endpoint que entrega reseñas y resultados por cliente usando datos de prueba.
   - Criterio de salida: el agente de sugerencias (del otro equipo) puede leer datos de prueba con el contrato definitivo.
   - Por qué ahora: fija el contrato con el agente antes de que el scraper lo condicione.
2. **Alta de cliente y descubrimiento de competencia (1 semana).**
   - Qué: dado el `place_id` del cliente, gosom busca el mismo rubro en el radio definido y llena `client_competitors`.
   - Criterio de salida: la lista coincide con lo que una persona encontraría en Maps alrededor del cliente.
3. **Worker de reseñas con fusible (2 a 3 semanas).**
   - Qué: backfill de 24 meses, cola con prioridades, ritmo lento, detección de bloqueos silenciosos y alertas.
   - Criterio de salida: dos semanas seguidas sin CAPTCHA ni sesión caída, con el backfill completo de un cliente de prueba.
   - Por qué las alertas van aquí: sin fusible, el primer bloqueo silencioso deja datos incompletos sin que nadie lo note.
4. **Worker de Google Search (1 a 2 semanas).**
   - Qué: un conjunto fijo de consultas por cliente (definido con el equipo de sugerencias), capturadas cada semana con ubicación fija.
   - Criterio de salida: el agente usa al menos un dato de Search en sus sugerencias. Si no lo usa, este worker sobra.
5. **Planificador, refresco manual y delta (1 semana).**
   - Qué: TTL de 7 días por local, días asignados por cliente, refresco manual con mínimo de 24 horas y corte por N reseñas conocidas seguidas.
   - Criterio de salida: un refresco semanal de un cliente usa menos del 10% de las requests de su backfill.
6. **Piloto con 1 a 3 clientes reales (4 semanas).**
   - Qué: ciclo semanal completo con clientes reales, midiendo incidentes y capacidad.
   - Criterio de salida: cuatro entregas semanales a tiempo, y un número medido de cuántos clientes soporta una cuenta.

## Crítica del plan

Con el propósito aclarado, el diseño encaja mejor: 24 meses de histórico y un TTL semanal son razonables para sugerencias semanales. Lo que queda débil es que un servicio pagado depende de una cuenta bot, que Google Search es más frágil que Maps y que el tráfico ahora crece con cada cliente activo.

### Fallas de fondo

- **Un servicio comercial depende de una cuenta que viola los Términos de Servicio.** Si Google suspende la cuenta, no se pueden cumplir las entregas semanales a clientes que pagan, y una cuenta nueva tarda semanas en estar lista. Esto ya no es un riesgo técnico: es un riesgo comercial, y necesita un plan de contingencia (ver la última sección).
- **Google Search es la fuente más frágil, más que Maps.** Desde enero de 2025 exige JavaScript para mostrar resultados, lo que rompió a muchos scrapers. Hay reportes de que Google no solo bloquea: a veces devuelve resultados alterados que parecen normales. Tampoco hay alternativa oficial, porque la Custom Search JSON API no acepta clientes nuevos y deja de funcionar el 1 de enero de 2027.
- **No está claro qué aporta Search que no aporte Maps.** El bloque local de Search repite lo que ya trae Maps. Los resultados orgánicos suelen ser directorios y blogs, y aprovecharlos implicaría scrapear también esos sitios, lo que agranda el alcance. Antes de construir el serp-worker hay que definir qué consultas se hacen y qué sugerencia alimenta cada una.
- **El TTL semanal hace que el tráfico crezca con cada cliente activo.** Es justo lo que queríamos evitar al principio. Con un local cada 3 a 5 minutos durante unas 14 horas al día, una cuenta da para unas 1.200 a 1.900 visitas a la semana. Con unos 20 competidores por cliente y algo de solapamiento, eso es del orden de 40 a 60 clientes activos. Es una estimación; el número real sale del piloto.
- **El primer informe de un cliente nuevo es lento.** El backfill de 24 meses de 20 competidores puede tomar uno o dos días. El equipo comercial tiene que saberlo antes de prometer plazos.
- **Se depende de un endpoint interno no documentado.** `listugcposts` devuelve arrays posicionales sin nombres de campo. Si Google lo cambia, el parser no falla: pone datos en el campo equivocado sin avisar.

### Fallas técnicas

- **Search depende de la ubicación.** Los resultados cambian según desde dónde se busca. Una IP móvil puede geolocalizarse en Santiago aunque el cliente esté en Viña, y entonces los resultados "locales" no son los del cliente. Hay que fijar la ubicación en la consulta y guardar cuál se usó.
- **Hay tres scrapers que mantener** (gosom, reviews-worker y serp-worker). Cuando Google cambie algo, puede romper varios a la vez por motivos distintos.
- **Detectar bloqueos silenciosos es difícil.** `total_resenas` incluye calificaciones sin texto, así que "bajé menos de lo esperado" puede ser un bloqueo o algo normal. Las alertas van a tener falsos positivos y falsos negativos.
- **Playwright con perfil persistente en Docker es delicado.** Hay que mantener la versión de Chrome, Xvfb y el perfil en un volumen. Una actualización de imagen puede invalidar la sesión.

### Sobre Apify

Apify es un mercado de scrapers que corren en sus servidores, con proxies y mantenimiento incluidos. Su scraper de reseñas de Maps hace lo mismo que el reviews-worker de este plan y cobra desde unos US$0,35 por cada 1.000 reseñas. Se descartó como fuente principal, pero sirve como respaldo puntual si la cuenta propia cae en medio de un ciclo semanal.

## Cambios recomendados, cuándo detenerse y decisiones abiertas

Antes del piloto haría cinco cambios, y definiría de antemano en qué punto se reduce el alcance.

### Cambios al plan

1. **Plan de contingencia para las entregas.** Si la cuenta cae, el informe de esa semana sale con los datos de la semana anterior, marcados como tales. Si la caída dura más de una semana, se usa un proveedor pagado como respaldo puntual.
2. **Una segunda cuenta preparada** con uso humano ocasional, sin automatizar, para reemplazar a la primera sin esperar semanas.
3. **Search como fuente opcional.** Se construye solo si pasa la Fase 0 y si el agente de sugerencias define qué usa de ella. Si no, el sistema funciona solo con Maps.
4. **Ubicación fija en cada búsqueda,** guardada junto al resultado, para que las capturas de distintas semanas sean comparables.
5. **Límite de clientes activos por cuenta,** definido con lo que mida el piloto. Pasado ese límite, se agrega otra cuenta con otra línea móvil, no más velocidad.

### Señales para detener o rediseñar

Los umbrales son una propuesta inicial; se ajustan con lo que muestre el piloto.

| Señal | Umbral | Acción |
| --- | --- | --- |
| Cuenta suspendida | 2 veces en 3 meses | Detener el reviews-worker y reevaluar el alcance |
| CAPTCHAs o sesión caída | Más de 1 por semana | Bajar el ritmo a la mitad y no sumar clientes |
| Búsquedas de Search bloqueadas o incompletas | Más del 10% en una semana | Pausar el serp-worker; el sistema sigue solo con Maps |
| Cambio de formato de `listugcposts` | Más de 1 arreglo al mes | Revisar si el costo de mantener el parser se justifica |
| Entregas semanales atrasadas | Más de 1 al mes | Reducir clientes activos por cuenta |
| Cobertura del backfill | Menos del 90% de las reseñas con texto | Tratar los datos como incompletos y no usarlos en sugerencias |

### Decisiones abiertas

- [ ] ¿Qué radio y cuántos competidores por cliente? Define casi todo el volumen.
- [ ] ¿Qué consultas de Google Search se hacen y qué sugerencia alimenta cada una?
- [ ] ¿Cuántos clientes activos se esperan el primer año?
- [ ] ¿24 meses de ventana, o bastan 12?
- [ ] ¿El contrato con los clientes menciona de dónde salen los datos?

### Fuentes

- [gosom/google-maps-scraper](https://github.com/gosom/google-maps-scraper) (MIT; límite de unas 300 reseñas con `-extra-reviews`)
- [SerpApi: Google Search exige JavaScript desde el 15 de enero de 2025](https://serpapi.com/blog/google-now-requires-javascript/)
- [Search Engine Roundtable: reportes de bloqueos y resultados alterados en Search](https://seroundtable.com/third-party-google-rank-tracking-broken-42272.html)
- [Google: Custom Search JSON API cerrada a clientes nuevos y discontinuada el 1 de enero de 2027](https://developers.google.com/custom-search/v1/overview)
- [Apify: Google Maps Reviews Scraper, precios](https://apify.com/compass/google-maps-reviews-scraper/pricing)
- [9to5Google: vista limitada de Maps para usuarios sin sesión, febrero de 2026](https://9to5google.com/2026/02/23/google-maps-limited-view-signed-out/)
- [Garrigues: Ley 21.855 posterga la Ley 21.719 al 15 de octubre de 2027](https://www.garrigues.com/node/16427)
