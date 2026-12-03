# AARONFIT 2.0 — FASE 6: DISEÑO DEL ENTRENADOR ADAPTATIVO (ADAPTIVE COACH)

Fecha de diseño: `2026-12-03`  
Base auditada: commit local `8d7040904c33b3f45fc04fb5efeb1684a28751f5` (103 tests: 101 superados, 2 omitidos por ausencia de `DATABASE_URL`).  
Estado de Garmin: `AARONFIT_GARMIN_READONLY=1` (solo lectura, cero escrituras).

---

## 1. Auditoría del Estado Actual

### 1.1 Mapa de métricas y fuentes actuales

| Métrica / Dato | Fuente | Método de cálculo | Periodo temporal | Calidad / Cantidad de muestras | Limitaciones y condición de `no disponible` |
|---|---|---|---|---|---|
| **CTL, ATL, TSB y Carga Diaria** | `daily_summaries` (reconstruida desde `activities` Garmin) | `analytics_engine.compute_training_load_ewma()` (Banister EWMA: CTL 42d, ATL 7d, TSB = CTL - ATL; semilla 0.0 sin semilla artificial) | Warmup desde `min(output_start, earliest_dt)` hasta `today` (`output_days=90`) | `sample_quality` en ventana fija reciente de **42 días**: `high` (`>=15` días activos y `>=28` confirmados), `medium` (`>=6` días activos), `insufficient` (`<6` días activos) | Si `daily_summaries` está vacío o `sample_quality == "insufficient"`, `carga_y_recuperacion.disponible = false` y `ctl/atl/tsb/day_tss = null` (nunca `0.0`). `is_official_garmin_metric = false`. |
| **Comparativa 6 semanas vs 6 previas** | `activities` (`start_date`, `sport_type`, `distance_km`, `duration_min`, `avg_hr`, `elevation_gain`) | `analytics_engine.build_standard_comparisons()` → `weeks_6` (`compare_periods()`) | `[today-41 .. today]` vs `[today-83 .. today-42]` | `sample_quality`: `"reliable"` si ambas ventanas tienen `>= 1` actividad; si no `"insufficient"` | Si `activities_count == 0`, `distance_km`, `duration_min` y `deltas` son `null`. |
| **Eficiencia Aeróbica (EF)** | `activities` (solo `sport_type == "Carrera"`) | `analytics_engine.compute_aerobic_efficiency()` (`EF = speed_m_per_min / avg_hr`) | 42d recientes vs 42d base previos | Requiere `>= 3` carreras por ventana (`>= 3 km`, `>= 15 min`, `90 <= avg_hr <= 210`, `150 <= pace_sec <= 720`, `elev/km <= 25 m/km`) y `abs(hr_diff) <= 10` ppm | Si `< 3` carreras en alguna ventana: `status = "insufficient_sample"`. Si `abs(hr_diff) > 10`: `comparable = false` (conclusión inconclusa). |
| **Ritmo y Frecuencia Cardíaca** | `activities` | Media ponderada por duración (`avg_hr`) y ritmo medio (`duration*60 / distance`) en `summarize_activities_period()` | `week`, `weeks_6`, `months_3`, `months_12` | Requiere `35 <= avg_hr <= 230` y `distance_km > 0.2` en Carrera | Sin `athlete_threshold_pace` validado (`umbral_ritmo_sec_per_km = null`), no existen zonas de ritmo validadas. |
| **Distribución de deportes** | `activities` | `_sport_distribution_from_period()` + `compute_hr_zone_distribution(streams)` | `weeks_6` y `months_12` | En producción: `502` actividades, pero solo `22` con `activity_streams` | Zonas FC (`hr_zones_distribution`) sesgadas a sesiones recientes con stream; si no hay streams suficientes → `status = "insufficient_sample"`. |
| **Sueño, Bienestar y Readiness** | `daily_wellness` + `daily_checkins` | `wellness_engine.compute_readiness()` (pilares: descanso, recuperación autonómica, carga, check-in subjetivo; 7d vs 28d) | Hoy + baselines 7d y 28d | En producción: `20` días wellness (`18` sueño, `20` RHR, **`0` HRV**) | Si no hay wellness ni check-in, `sueno_y_bienestar = null`. `hrv_ms` ausente siempre es `null` (nunca `0`). |
| **Objetivos, Disponibilidad y Memoria** | `app_settings` (`carrera_objetivo`, `training_goals`) + `coach_memory` + `coach_interactions` | `database.build_coach_memory_snapshot()` | Vigentes según `fecha >= today` | Versionado atómico (`memory_version`, `memory_hash`) | Objetivos caducados se excluyen. Recomendaciones previas (`valid_until`) nunca son hechos confirmados. |

### 1.2 Problemas detectados en el código existente (documentados sin modificar)
1. **Planificación semanal rígida (`main.py:2465`, `_construir_plan_semanal`)**:
   - Calcula el volumen semanal con `(km_carrera_14d / 2.0) * 1.07` (progresión fija del `+7%`) sin consultar `sample_quality`, `ATL/CTL/TSB`, eficiencia aeróbica, `readiness` ni `coach_memory` (disponibilidad semanal real).
2. **Desconexión entre objetivos de `app_settings` y `coach_memory`**:
   - `goal_run_km`, `goal_bike_km`, `goal_strength_sessions` y `training_plan_type` viven en claves sueltas de `app_settings`, sin sincronización con `coach_memory.confirmed_profile` / `active_goals`.
3. **Etiqueta en `wellness_engine.py:766-767`**:
   - `compute_readiness()` califica `-10.0 <= tsb <= 15.0` como `"Equilibrio de carga deportiva favorable"` aunque `ATL > CTL` (a diferencia de `ai_coach.py`, donde ya se corrigió).
4. **Ausencia de trazabilidad de cambios de plan**:
   - `locked_weekly_plan` se sobrescribe entero (`force_rebuild=True`) sin registro de propuestas, regla disparadora, explicación ni aceptación del atleta.

---

## 2. Arquitectura Propuesta (Dos Niveles Separados)

El sistema adaptativo separa estrictamente **decisión normativa (determinista)** de **explicación contextual (Gemini)** y exige **aprobación explícita del atleta** antes de mutar el plan semanal:

```mermaid
flowchart LR
    DB[(PostgreSQL / SQLite\nGarmin Read-Only + Memoria)] --> ENG[analytics_engine.py\n& wellness_engine.py]
    ENG --> CTX[GeminiCoachContextV1]
    CTX --> DET[Nivel 1: adaptive_rules.py\nMotor Determinista]
    DET -->|AdaptiveDecision\nlimites + regla + confianza| GEM[Nivel 2: adaptive_coach.py\nGemini Explicador]
    DET --> PROP[adaptive_plan.py\nPropuesta Semanal Trazable]
    GEM -->|Explicación + Alternativas\nsin saltar límites| PROP
    PROP --> HIST[(adaptive_proposals\npropuesta / aceptada / rechazada / aplicada)]
    HIST -->|Solo tras aceptación\ndel atleta| PLAN[Plan Semanal\nlocked_weekly_plan]
```

### Módulos propuestos (NO crear todavía)
1. **`adaptive_rules.py`**: Reglas deportivas deterministas versionadas (`RULES_VERSION = "adaptive_rules_v1"`), evaluación de señales convergentes, cálculo de `AdaptiveDecision` y salvaguardas de bloqueo. Cero llamadas a Gemini ni a BD.
2. **`adaptive_coach.py`**: Conecta `GeminiCoachContextV1` + `AdaptiveDecision` con Gemini (`ai_coach.py`) para generar la explicación contextual (`AdaptiveExplanation`), alternativas dentro de los límites permitidos y fallback determinista si Gemini no responde.
3. **`adaptive_plan.py`**: Traduce una `AdaptiveDecision` en un diff concreto sobre `locked_weekly_plan` (qué día/sesión cambia, antes vs después, sin superar topes de seguridad).
4. **`adaptive_history.py`** (o extensión de `database.py`): Persistencia idempotente de `adaptive_proposals` y `adaptive_proposal_events` en PostgreSQL y SQLite.

---

## 3. Modelo de Decisión y Reglas Deterministas

### 3.1 Acciones permitidas del motor determinista
- `ABSTAIN_INSUFFICIENT_DATA` (solicitar más información; no adaptar).
- `HOLD_PLAN` (mantener planificación actual).
- `INCREASE_VOLUME_MODERATE` (incremento controlado `+5%` a `+8%`, nunca `> +10%`).
- `REDUCE_VOLUME` (recorte `-15%` a `-30%`).
- `REDUCE_INTENSITY` (mantener volumen suave, eliminar/bajar sesiones de calidad).
- `SWAP_HARD_TO_EASY` (sustituir una sesión exigente por rodaje suave por esfuerzo o bici Z1-Z2).
- `RECOMMEND_REST` (sustituir sesión planificada por descanso/movilidad suave).

### 3.2 Reglas deportivas (convergencia de señales, nunca una métrica aislada)

| Regla ID | Condición convergente (requiere datos válidos) | Acción determinista | Límite / Salvaguarda |
|---|---|---|---|
| `R0_DATA_GATE` | `carga.disponible == false` OR `sample_quality == "insufficient"` OR `weeks_6.activities_count == 0` | `ABSTAIN_INSUFFICIENT_DATA` | Prohibido adaptar volumen/intensidad sin base fiable. |
| `R1_PAIN_OR_ILLNESS` | `checkin.physical_discomfort` presente OR usuario reporta dolor/enfermedad/lesión | `ABSTAIN_INSUFFICIENT_DATA` o `RECOMMEND_REST` | **Bloqueo absoluto** de adaptación automática; sin diagnóstico médico; sugiere descanso y consulta profesional si persiste. |
| `R2_ACUTE_OVERLOAD` | (`ATL > CTL` AND `TSB < -15`) AND (`readiness.estado == "precaucion"` OR `checkin.fatigue >= 4` OR `sleep < 6.0h`) | `SWAP_HARD_TO_EASY` o `RECOMMEND_REST` | Exige >= 2 señales convergentes; si solo hay `TSB < -15` sin wellness, pasa a `R3_FATIGUE_CAUTION`. |
| `R3_FATIGUE_CAUTION` | (`TSB < -10` AND `ATL > CTL`) OR (`weeks_6.deltas.distance_pct > 20` AND `ef_change_pct < -2.5` con `comparable=true`) | `REDUCE_INTENSITY` o `REDUCE_VOLUME` (`-15%` a `-25%`) | Evita acumular calidad sobre fatiga o descenso sostenido de eficiencia. |
| `R4_DELOAD_CYCLE` | 3–4 semanas consecutivas de subida de volumen + (`ATL > CTL` o `readiness != "favorable"`) | `REDUCE_VOLUME` (`-20%` descarga estratégica) | Respeta progresión sostenible (regla de proyecto). |
| `R5_CONTROLLED_PROGRESSION` | `sample_quality in ("medium","high")` AND `TSB >= -8` AND (`ATL <= CTL * 1.1`) AND (`readiness != "precaucion"`) AND (`ef_change_pct >= -2.5` o `insufficient_sample`) AND `weeks_6` sin salto `> +10%` | `INCREASE_VOLUME_MODERATE` (`+5%` a `+8%`) o `HOLD_PLAN` | Tope estricto `+10%` semanal; no añade intensidad específica sin umbral validado. |
| `R6_LOW_CONTINUITY` | `weeks_6.activities_count` bajo pero `sample_quality != "insufficient"` o brecha reciente `>= 5` días sin entrenar | `HOLD_PLAN` o `SWAP_HARD_TO_EASY` | Prioriza consistencia aeróbica suave antes de reintroducir series. |

---

## 4. Contrato entre Motor Determinista y Gemini

### Entrada a Gemini (`AdaptiveCoachInputV1`)
- `context_v1`: `GeminiCoachContextV1` (ya sanitizado y sin `0` falsos).
- `deterministic_decision`:
  - `rules_version`: `"adaptive_rules_v1"`
  - `triggered_rule_id`: ej. `"R3_FATIGUE_CAUTION"`
  - `allowed_action`: ej. `"SWAP_HARD_TO_EASY"`
  - `bounds`: `{ "max_volume_delta_pct": 0, "allow_high_intensity": false, "require_rpe_only": true }`
  - `evidences`: lista exacta de cifras/fechas usadas por el motor.
  - `confidence`: `"alta" | "media" | "baja"` + motivos.
  - `abstained`: `bool` + motivo si `true`.

### Salida validada de Gemini (`AdaptiveExplanationResponse`)
- `explicacion_clara`: explicación comprensible de por qué se propone (o se abstiene) el cambio, contextualizada al objetivo (`carrera_objetivo` / `active_goals`) y disponibilidad.
- `conflictos_detectados`: posibles conflictos (ej. objetivo cercano vs fatiga, falta de HRV/umbral).
- `alternativas_dentro_de_limites`: hasta 2 opciones compatibles con `bounds` (ej. sustituir series por rodaje RPE 3-4/10 o bici Z1-Z2).
- `incertidumbre_y_limitaciones`: declaración explícita de datos ausentes (`null`).
- **Regla inviolable**: Gemini **no puede** cambiar `allowed_action`, superar `bounds`, ni inventar ritmos/zonas si `require_rpe_only == true`.

---

## 5. Adaptación del Plan Semanal y Trazabilidad

```mermaid
stateDiagram-v2
    [*] --> propuesta: Evaluación determinista + explicación Gemini
    propuesta --> aceptada: Atleta acepta explícitamente
    propuesta --> rechazada: Atleta rechaza (opcional motivo)
    propuesta --> expirada: Cambio de semana o datos nuevos invalidan hash
    aceptada --> aplicada: Se actualiza locked_weekly_plan
```

Cada propuesta almacena:
- `proposal_id` (UUID), `athlete_id` (`"aaron"`), `week_start` (`YYYY-MM-DD`).
- `original_session_json` (qué entrenamiento se iba a realizar) y `proposed_session_json` (qué cambio se propone).
- `triggered_rule_id`, `rules_version`, `deterministic_decision_json`.
- `evidences_json`, `gemini_explanation_json`, `source_mode`, `confidence_level`.
- `source_data_hash` (invalida automáticamente propuestas obsoletas si entran nuevas actividades).
- `status`: `propuesta | aceptada | rechazada | aplicada | expirada`.
- `created_at`, `decided_at`, `applied_at`.

---

## 6. Seguridad y Salvaguardas Deportivas

1. **Tope de progresión**: bloqueo duro si la propuesta implica `> +10%` de volumen semanal respecto a la media de las últimas 2 semanas.
2. **Máximo de intensidad**: nunca programar `> 2` sesiones de calidad en una semana ni dos días seguidos de alta intensidad.
3. **Ausencia de wellness/HRV**: nunca asumir recuperación correcta cuando `sueno_y_bienestar == null` o `hrv_ms == null`; degrada `confidence` y prohíbe incrementar carga agresivamente.
4. **Dolor / lesión / enfermedad**: cualquier señal en `daily_checkins.physical_discomfort` o reportada por el usuario dispara `R1_PAIN_OR_ILLNESS`, impide adaptaciones al alza y bloquea la aplicación automática.
5. **Sin umbral validado**: `umbral_ritmo_sec_per_km == null` obliga a prescribir por esfuerzo percibido (`RPE`), nunca por ritmos estimados.
6. **Autenticación**: no exponer en producción endpoints de escritura (`POST /api/adaptive/evaluate`, `/accept`, `/reject`) hasta disponer de protección de acceso real en servidor.

---

## 7. Modelo de Datos y Endpoints Futuros (Solo Diseño)

### Tablas nuevas propuestas (compatibles SQLite + PostgreSQL, `schema_version_adaptive_v1`)
- **`adaptive_proposals`**: `id`, `proposal_uuid` (`UNIQUE`), `athlete_id`, `week_start`, `day_date`, `status`, `triggered_rule_id`, `rules_version`, `original_session_json`, `proposed_session_json`, `deterministic_decision_json`, `gemini_explanation_json`, `source_mode`, `confidence_level`, `source_data_hash`, `created_at`, `decided_at`, `applied_at`. Índice `(athlete_id, week_start, status)`.
- **`adaptive_proposal_events`**: log append-only (`id`, `proposal_uuid`, `athlete_id`, `event_type`, `actor`, `note`, `created_at`) para auditoría completa.

### Endpoints futuros propuestos (NO implementar todavía)
- `GET /api/adaptive/status`: estado del motor, `rules_version`, última evaluación y si existen datos suficientes o bloqueo activo.
- `POST /api/adaptive/evaluate`: ejecuta evaluación determinista + explicación Gemini y crea propuesta en estado `propuesta` (idempotente por `source_data_hash`). Requiere auth real + rate limiting.
- `GET /api/adaptive/proposals`: lista propuestas de la semana actual e historial reciente (filtrado por `athlete_id` servidor).
- `GET /api/adaptive/proposals/{id}`: detalle completo con sesión original, propuesta, regla, evidencias y explicación.
- `POST /api/adaptive/proposals/{id}/accept`: valida vigencia (`source_data_hash` / semana), pasa a `aceptada` y aplica cambio local a `locked_weekly_plan` (sin escribir en Garmin mientras `AARONFIT_GARMIN_READONLY=1`). Requiere auth + protección CSRF.
- `POST /api/adaptive/proposals/{id}/reject`: marca `rechazada` con motivo opcional para retroalimentar memoria sin convertirlo en hecho médico.

---

## 8. Plan de Implementación por Subfases

| Subfase | Alcance | Archivos previstos | Dependencias | Riesgos y Criterios de Aceptación |
|---|---|---|---|---|
| **6.1** | Motor determinista y reglas | `adaptive_rules.py`, `tests/test_adaptive_rules.py` | `analytics_engine.py`, `wellness_engine.py` | Riesgo: umbrales demasiado sensibles. Criterio: 100% cobertura de `R0..R6`, `null` nunca tratado como `0`, abstención ante dolor/datos insuficientes. |
| **6.2** | Generación de propuestas y persistencia | `adaptive_plan.py`, `adaptive_history.py`, `database.py`, `tests/test_adaptive_proposals.py` | 6.1, `schema_version_adaptive_v1` | Riesgo: carreras en `locked_weekly_plan`. Criterio: migración atómica SQLite/PG, trazabilidad completa, idempotencia por hash. |
| **6.3** | Explicación con Gemini Coach | `adaptive_coach.py`, `ai_coach.py`, `tests/test_adaptive_coach.py` | 6.1, 6.2 | Riesgo: alucinación de ritmos. Criterio: Gemini nunca altera `allowed_action` ni `bounds`; fallback determinista operativo. |
| **6.4** | UI de propuestas (aceptar/rechazar) | `static/index.html`, `static/app.js`, `static/style.css`, `tests/test_adaptive_ui.py` | 6.3 + **control de acceso** | Riesgo: mutación sin auth. Criterio: diff visual claro antes/después en diseño Stride, responsive, 0 edición sin auth. |
| **6.5** | Aplicación controlada al calendario local | `main.py`, `adaptive_plan.py` | 6.4 | Criterio: solo aplica tras `accept`, registra evento en `adaptive_proposal_events`, cero escrituras Garmin. |
| **6.6** | Validación de sincronización Garmin | `garmin_client.py` (solo bajo autorización expresa) | 6.5 + desbloqueo explícito | **Bloqueado** mientras `AARONFIT_GARMIN_READONLY=1`. Requiere autorización expresa del usuario. |

---

## 9. Riesgos y Criterios de Aceptación Globales
- **Riesgo de seguridad principal**: sin autenticación de sesión en AaronFit, los endpoints mutantes (`/evaluate`, `/accept`, `/reject`) no deben exponerse en producción pública.
- **Riesgo de calidad de datos**: baja cobertura de streams (`22/502`) y ausencia de HRV (`0` registros) en producción limitan la precisión autonómica; el motor debe operar con `confidence` degradada (`media`/`baja`) y no forzar progresiones.
- **Criterio de aceptación**: ninguna adaptación se aplica automáticamente; toda propuesta muestra regla, evidencias reales, confianza, limitaciones y explicación trazable, manteniendo intacto `AARONFIT_GARMIN_READONLY=1`.
