# AaronFit 2.0 — Auditoría de Datos y Arquitectura Gemini Coach (Fase E0)

Fecha de auditoría: `2026-12-03`  
Entorno auditado: código actual en `main` (`d86bf5e`) + datos reales de producción verificados mediante `GET /api/data/health` y `GET /api/dashboard/summary`.

---

## 1. Arquitectura actual de integración Gemini

La integración actual con Gemini (`google-genai`, modelo `gemini-2.5-flash`) está dividida en **dos capas coexistentes** con niveles muy distintos de rigor y trazabilidad:

### A. Capa analítica moderna (`ai_coach.py` + `analytics_engine.py` + `wellness_engine.py`)
1. **`GET /api/analytics/ai-interpretation`** (`main.py:3549`)
   - Construye el snapshot mediante `analytics_engine.build_ai_ready_analytics_snapshot(acts, summaries, hr_streams)`.
   - Llama a `ai_coach.generate_analytics_interpretation(snapshot, use_cache=not refresh)`.
   - Valida salida JSON con Pydantic (`AnalyticsInterpretationResponse`), sanitiza claves prohibidas (`sanitize_snapshot_for_gemini`) y tiene fallback determinista (`_deterministic_fallback_interpretation`).
   - Caché en memoria (`_AI_CACHE`, TTL 300 s) + BD (`app_settings.analytics_ai_cache_v1`, TTL 3600 s).
2. **`GET /api/activity/{external_id}/analysis`** (`main.py:3322`)
   - Llama a `ai_coach.generate_session_deep_interpretation(analysis)` sobre el resumen de una sesión individual (`SessionDeepInterpretationResponse`).
   - **Problema**: no tiene caché persistente por actividad.
3. **`GET /api/wellness/readiness?include_ai=true`** (`main.py:3831`, helper `_compute_wellness_payload` en `L3779`)
   - Construye `wellness_engine.build_ai_wellness_snapshot(...)`.
   - Llama a `ai_coach.generate_wellness_and_readiness_interpretation(snapshot, question=question)` (`WellnessCoachResponse`).
   - Caché en memoria (`_WELLNESS_AI_CACHE`) + BD (`app_settings.wellness_ai_cache_v1`, TTL 1800 s), desactivada cuando hay `question`.

### B. Capa legacy en `main.py` (fuera de `ai_coach.py`)
1. **`GET /recomendacion-hoy`** (`main.py:1606`)
   - Usa `get_wko5_metrics()` (Intervals.icu; devuelve `0.0` si falta `INTERVALS_API_KEY`), `generar_analisis_plan_b()`, `get_wiki_context()` y `garmin_client.get_garmin_wellness()` en vivo.
   - **Problema**: caché solo en variable global en memoria (`cached_recommendation_data`), que se pierde en cada cold start de Vercel.
2. **`POST /generar-entrenamiento`** (`main.py:1686`)
   - Genera sesiones directamente con Gemini sin pasar por `ai_coach.py` ni el snapshot unificado de carga/eficiencia/bienestar.
3. **`GET /rutina-hoy`** (`main.py:1894`)
   - Endpoint legacy con `Function Calling` (`obtener_clima_actual` + `obtener_ruta_visual`) que incluso contempla `'Yoga'` en su prompt (incompatible con el perfil real de Aarón en `AGENTS.md`).

---

## 2. Datos que recibe actualmente Gemini

### En `/api/analytics/ai-interpretation` (`build_ai_ready_analytics_snapshot`)
- `generated_at`, `reference_date`, `data_scope` (`activities_analyzed`, `daily_summaries_days`).
- `comparisons`: `week`, `month`, `months_3`, `months_6`, `months_12`.
  - **Carencia**: no incluye bloque específico de **últimas 6 semanas vs 6 semanas anteriores** (`weeks_6`), pese a que `compute_aerobic_efficiency` ya trabaja en ventanas de 42 días.
- `aerobic_efficiency`: `status`, ventana reciente 42d vs base 42d, `ef_change_pct`, `conclusion`.
- `training_load`: `source`, `is_official_garmin_metric`, `sample_quality`, `active_days`, `latest` (`ctl`, `atl`, `tsb`).
- `hr_zones_distribution`: distribución agregada de zonas FC a partir de hasta 200 streams cacheados.
- `metric_catalog`: diccionario estático completo enviado en **cada** petición.
- **Ausente en este snapshot**: perfil y objetivos (`carrera_objetivo`, `training_goals`), distribución explícita de deportes en las ventanas recientes, evolución desglosada de ritmo y FC por periodo, y bloque de sueño/bienestar.

### En `/api/wellness/readiness` (`build_ai_wellness_snapshot`)
- Última noche + medias 7d/28d (`garmin_real`, `baselines`, `readiness`, `subjetivo_usuario`).
- **Desconexión**: el análisis de rendimiento (`/api/analytics/ai-interpretation`) y el de bienestar (`/api/wellness/readiness`) viven en endpoints y cachés separados; Gemini no tiene una vista unificada para responder preguntas cruzadas de entrenamiento + recuperación + objetivo.

---

## 3. Datos reales disponibles en PostgreSQL (Producción)

Verificado en producción mediante `GET /api/data/health` (`db_backend: "postgresql"`):

| Tabla | Cobertura real observada | Observaciones |
|---|---|---|
| `activities` | **502** actividades (`2024-04-06` a `2026-12-01`) | **450** con FC, **22** con `polyline`, **22** con streams |
| `activity_streams` | **22** registros | Solo ~4.4% de actividades tiene telemetría segundo a segundo |
| `daily_summaries` | Serie diaria completa hasta `2026-12-03` | Alimenta Banister EWMA: CTL `41.1`, ATL `34.1`, TSB `+7.0` |
| `daily_wellness` | **20** días (`18` completos, `2` parciales) | **18** con sueño, **20** con RHR, **0 con HRV** |
| `daily_checkins` | Check-ins subjetivos por fecha | Energía, estrés, dolor muscular y sueño percibido |
| `personal_records` | **6** registros | Récords oficiales/detectados |
| `gear` | **2** registros | Equipamiento registrado |
| `segments` | **0** registros | Sin segmentos guardados |
| `garmin_workout_sync` | **3** registros | Estado idempotente de sincronización Garmin |
| `app_settings` | Clave-valor JSON | `carrera_objetivo`, `training_goals`, `locked_weekly_plan`, `garmin_athlete_profile`, `athlete_threshold_pace`, cachés IA |

### Datos ausentes, incompletos o de baja fiabilidad
1. **HRV (`with_hrv: 0`)**: no hay datos reales de variabilidad cardíaca en producción. Debe viajar como `null` y declararse explícitamente como limitación, nunca como `0`.
2. **Streams (`22 / 502`)**: el 95.6% del histórico solo dispone de métricas agregadas de resumen, no de series segundo a segundo.
3. **Ventana corta de bienestar (`20` días)**: insuficiente para correlaciones estacionales a largo plazo.
4. **Distribución de FC por zonas (`hr_streams` limitado a 22 actividades con stream)**: sesgada hacia sesiones recientes con stream disponible.

---

## 4. Duplicidad de cálculos entre backend y Gemini

- **Capa moderna (`ai_coach.py`)**: no duplica cálculos; consume únicamente cifras precalculadas por `analytics_engine.py` y `wellness_engine.py`.
- **Capa legacy (`main.py`)**: **sí presenta duplicidad/divergencia** en `/recomendacion-hoy`:
  - `get_wko5_metrics()` consulta Intervals.icu (o devuelve `0.0` si no hay `INTERVALS_API_KEY`), mientras `analytics_engine.compute_training_load_ewma()` calcula `CTL/ATL/TSB` sobre `daily_summaries` reales de Garmin (`41.1 / 34.1 / +7.0`).
  - `generar_analisis_plan_b()` calcula volúmenes semanales de forma paralela a `analytics_engine`.

---

## 5. Almacenamiento actual de contexto y conversaciones

- **No existe memoria persistente ni historial de conversaciones del Coach** en PostgreSQL/SQLite.
- `database.py` tiene 11 tablas operativas (`activities`, `activity_streams`, `personal_records`, `segments`, `segment_efforts`, `gear`, `app_settings`, `daily_summaries`, `daily_wellness`, `daily_checkins`, `garmin_workout_sync`), pero **ninguna tabla para contexto deportivo del Coach, decisiones previas, recomendaciones emitidas o hilos de conversación**.
- El único estado persistido entre peticiones serverless son las entradas `analytics_ai_cache_v1` y `wellness_ai_cache_v1` dentro de `app_settings`.

---

## 6. Rendimiento y tamaño del payload enviado a Gemini

1. **`metric_catalog` redundante**: se serializa entero dentro del payload de usuario en `build_ai_ready_analytics_snapshot()`, consumiendo tokens repetidos en cada llamada.
2. **Clave de caché incompleta en `analytics_ai_cache_v1`**: depende solo de `reference_date`, `activities_analyzed`, `latest_load` y `ef_change_pct`; no invalida si cambian `carrera_objetivo`, `training_goals`, `daily_wellness` o `daily_checkins`.
3. **Timeouts en Vercel Serverless**: llamadas síncronas a Gemini (`15s`–`20s`) sin caché por hash completo de datos de origen pueden disparar latencia alta en cold starts si no hay hit en PostgreSQL.
4. **In-memory caches (`_AI_CACHE`, `cached_recommendation_data`)**: no son compartidas entre invocaciones serverless de Vercel; la persistencia real en PostgreSQL es indispensable.

---

## 7. Plan Técnico Propuesto (Fases 2 a 6 — Pendiente de aprobación)

Antes de modificar código, el plan controlado por fases pequeñas será:

1. **Fase 2 — Contrato de datos unificado (`analytics_engine.py` + `coach_context.py` o extensión de `ai_coach.py`)**:
   - Añadir comparativa explícita `weeks_6` (`últimas 6 semanas` vs `6 semanas anteriores`) en `analytics_engine.py` sin alterar fórmulas históricas existentes.
   - Definir el contrato estructurado `GeminiCoachContextV1` con:
     - Perfil y objetivos (`carrera_objetivo`, `training_goals`, equipamiento real).
     - Resumen de las últimas 6 semanas y comparación vs 6 semanas anteriores.
     - `CTL`, `ATL`, `TSB` (de `analytics_engine`, con `sample_quality` 42d).
     - Eficiencia aeróbica (`aerobic_efficiency`).
     - Evolución de ritmo y FC en carrera + distribución de deportes.
     - Carga y recuperación + sueño y bienestar (solo cuando existan datos; valores ausentes siempre como `null`, nunca `0`).
     - Metadatos de calidad, procedencia (`garmin_real`, `aaronfit_engine`, `checkin_subjetivo`) y fecha/ventana de cada métrica, eliminando `metric_catalog` redundante del prompt.
2. **Fase 3 — Gemini Coach v1 (`ai_coach.py` + endpoints `/api/coach/*`)**:
   - Esquema JSON estricto (`GeminiCoachV1Response`) separado en: `observaciones`, `evidencias`, `interpretacion`, `recomendacion_siguiente_entrenamiento`, `confianza` (`alta`/`media`/`baja` + motivo) y `limitaciones`.
   - Soportar análisis general, interpretación de tendencias/fatiga, recomendación del próximo entrenamiento (justificada con métricas y periodos concretos, sin adaptar todavía el plan semanal automáticamente) y preguntas libres sobre el historial (`POST /api/coach/ask` o `GET /api/coach/briefing`).
   - Fallback determinista 100% trazable si `GEMINI_API_KEY` no está disponible o falla.
3. **Fase 4 — Contexto persistente en PostgreSQL y SQLite (`database.py`)**:
   - Nuevas tablas compatibles con SQLite y PostgreSQL en `init_db()`:
     - `coach_memory` (objetivos, preferencias, disponibilidad, resumen histórico, evolución de indicadores).
     - `coach_interactions` (historial compacto de preguntas, recomendaciones emitidas, decisiones y evidencias citadas, con clave de caché por hash de origen).
   - Evitar depender de conversaciones completas crudas como único contexto.
4. **Fase 5 — Integración UI sin rediseño (`static/index.html`, `static/app.js`)**:
   - Integrar tarjeta/panel de **Gemini Coach v1** dentro del diseño Stride existente (en Análisis / Inicio), mostrando: resumen del entrenador, interpretación actual, recomendación principal, evidencias desplegables, confianza/limitaciones y caja de pregunta contextual con caché por hash de datos.
5. **Fase 6 — Suite de pruebas (`tests/test_gemini_coach_v1.py`)**:
   - Validar coherencia numérica exacta con `analytics_engine`, preservación de `null` (nunca `0`), prohibición de métricas inventadas, JSON válido, evidencias presentes, memoria persistente, sanitización de datos sensibles, caché por hash y compatibilidad SQLite/PostgreSQL.
