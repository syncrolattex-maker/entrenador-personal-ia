from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import Response, FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import List, Literal, Optional, Any
import os
import re
import hmac
import json
import copy
import time
import base64
import httpx
import requests
from dotenv import load_dotenv
load_dotenv()

from google import genai
from google.genai import types
import auth
import adaptive_history
import adaptive_service
import garmin_client
import strava_client
import ingest_engine
import fit_encoder
import database
import analytics_engine
import ai_coach
import perf_monitor
import plan_config
import athlete_state

# ── ExerciseDB RapidAPI (AscendAPI) ──────────────────────────────────────────
EXERCISEDB_KEY  = os.getenv("EXERCISEDB_KEY", "")
EXERCISEDB_HOST = "edb-with-videos-and-images-by-ascendapi.p.rapidapi.com"
EXERCISEDB_BASE = f"https://{EXERCISEDB_HOST}/api/v1"
EXERCISEDB_HEADERS = {
    "x-rapidapi-key":  EXERCISEDB_KEY,
    "x-rapidapi-host": EXERCISEDB_HOST,
    "Content-Type":    "application/json",
}
# In-memory cache: { exercise_name_lower: {...details} } and { exercise_id: {...details} }
_edb_name_cache: dict = {}
_edb_id_cache:   dict = {}

app = FastAPI(title="Fitness PWA Backend")

_DASHBOARD_SUMMARY_CACHE: dict = {"expires_at": 0.0, "data": None}


def invalidate_dashboard_cache() -> None:
    _DASHBOARD_SUMMARY_CACHE["expires_at"] = 0.0
    _DASHBOARD_SUMMARY_CACHE["data"] = None


@app.middleware("http")
async def perf_and_db_session_middleware(request: Request, call_next):
    path = request.url.path
    # Skip static asset noise; instrument all API and data routes
    is_static = path.startswith(("/static/", "/fonts/", "/icons/")) or path.endswith(
        (".css", ".js", ".woff2", ".png", ".svg", ".ico", ".json")
    )
    if is_static and not path.startswith("/api/"):
        return await call_next(request)

    perf_monitor.start_request_perf(path, request.method)
    with database.db_session():
        response = await call_next(request)
    summary = perf_monitor.finish_request_perf(response.status_code)
    if summary:
        response.headers["X-Request-Id"] = summary["request_id"]
        response.headers["Server-Timing"] = perf_monitor.format_server_timing(summary)
        if path.startswith("/api/") or path in (
            "/estado-db",
            "/recomendacion-hoy",
            "/historial-actividades",
        ):
            perf_monitor.log_perf_summary(summary)
    return response

# Strict CORS policy with explicit origin allow-list
app.add_middleware(
    CORSMiddleware,
    allow_origins=auth.get_allowed_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-CSRF-Token", "Authorization"],
)


async def require_owner_session(
    request: Request,
    auth_athlete: str = Depends(auth.require_authenticated_athlete),
) -> str:
    """
    Enforces authenticated session + CSRF on unsafe methods and rejects client-supplied
    athlete_id spoofing attempts (query params or JSON body).
    """
    req_athlete = (request.query_params.get("athlete_id") or "").strip().lower()
    if req_athlete and req_athlete != auth_athlete.lower():
        raise HTTPException(
            status_code=403,
            detail="No autorizado: no puedes consultar ni modificar datos de otro atleta.",
        )
    if request.method.upper() in ("POST", "PUT", "PATCH") and "application/json" in (
        request.headers.get("content-type") or ""
    ).lower():
        try:
            raw_body = await request.body()
            if raw_body:
                parsed = json.loads(raw_body.decode("utf-8"))
                if isinstance(parsed, dict) and parsed.get("athlete_id") is not None:
                    body_athlete = str(parsed.get("athlete_id") or "").strip().lower()
                    if body_athlete and body_athlete != auth_athlete.lower():
                        raise HTTPException(
                            status_code=403,
                            detail="No autorizado: no puedes operar sobre otro atleta.",
                        )
        except HTTPException:
            raise
        except Exception:
            pass
    request.state.auth_user = auth_athlete
    return auth_athlete

from datetime import datetime, timedelta
yesterday_str = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")

# Simulated in-memory database with history support
db = {
    "dias_sin_entrenar": 1,
    "ultimo_entreno": "Carrera",
    "siguiente_bloque": "Fuerza",
    "historial_entrenamientos": [
        {
            "tipo": "Carrera",
            "completado": True,
            "duracion_minutos": 42.0,
            "frecuencia_cardiaca_media": 148,
            "calorias_activas": 380,
            "distancia_km": 6.5,
            "esfuerzo_subjetivo": "optimo",
            "fecha": yesterday_str
        }
    ]
}

# Server-side cache for daily recommendation
cached_recommendation_data = {
    "date": "",
    "data": None
}


# --- Pydantic Models for Webhook ---
class WebhookPayload(BaseModel):
    tipo: Literal["Fuerza", "Carrera"]
    completado: bool
    duracion_minutos: Optional[float] = None
    frecuencia_cardiaca_media: Optional[float] = None
    calorias_activas: Optional[float] = None
    distancia_km: Optional[float] = None
    esfuerzo_subjetivo: Optional[Literal["facil", "optimo", "agotador"]] = None

# --- Pydantic Model for completed guided session ---
class ActividadCompletadaPayload(BaseModel):
    tipo: Literal["Fuerza", "Carrera"]
    duracion_segundos: int
    esfuerzo_subjetivo: Optional[Literal["facil", "optimo", "agotador"]] = None
    frecuencia_cardiaca_media: Optional[float] = None
    calorias: Optional[float] = None
    distancia_km: Optional[float] = None
    series_completadas: Optional[int] = None
    ejercicios_completados: Optional[int] = None

# --- Pydantic Models for Structured Gemini Output ---
class Ejercicio(BaseModel):
    nombre: str
    series: int
    repeticiones: str
    descripcion: Optional[str] = None  # Brief execution tip for the user
    gif_url: Optional[str] = None
    video_url: Optional[str] = None     # Real mp4 from ExerciseDB
    exercise_id: Optional[str] = None  # ExerciseDB exerciseId for lazy detail fetch
    equipment: Optional[str] = None
    target_muscle: Optional[str] = None
    secondary_muscles: Optional[List[str]] = None
    instructions: Optional[List[str]] = None
    tips: Optional[str] = None

class FaseCarrera(BaseModel):
    name: str
    duration_seconds: int
    type: Literal["WARMUP", "WORK", "COOLDOWN"]

class RutinaResponse(BaseModel):
    tipo_sesion: Literal["Fuerza", "Carrera", "Yoga"]
    explicacion_tipo: str  # Why the AI selected Strength, Running or Yoga today
    ejercicios: Optional[List[Ejercicio]] = None
    phases: Optional[List[FaseCarrera]] = None
    mensaje_adaptacion: Optional[str] = None


class UltimoEntrenoDetalles(BaseModel):
    tipo: str
    nombre: str
    fecha: str
    duracion_minutos: float
    frecuencia_cardiaca_media: Optional[float] = None
    calorias_activas: Optional[float] = None
    distancia_km: Optional[float] = None
    descripcion: Optional[str] = None

class RecomendacionResponse(BaseModel):
    recomendacion: Literal["Fuerza", "Carrera", "Descanso"]
    razon: str
    explicacion_semanal: str
    ultimo_entreno_detalles: Optional[UltimoEntrenoDetalles] = None

class GeminiRecomendacionResponse(BaseModel):
    recomendacion: Literal["Fuerza", "Carrera", "Descanso"]
    razon: str
    explicacion_semanal: str



class GenerarEntrenamientoPayload(BaseModel):
    tipo: Literal["Fuerza", "Carrera", "Yoga"]
    modo_rescate: Optional[bool] = False


class SincronizarCarreraPayload(BaseModel):
    phases: List[FaseCarrera]



# --- Helpers ---

def _load_activities_history_window(days: int = 60, user_id: str = "aaron") -> List[dict]:
    """Consulta actividades por ventana de fechas (evita el recorte fijo de las últimas 30)."""
    from datetime import date, timedelta
    today = date.today()
    date_from = (today - timedelta(days=max(1, int(days)))).isoformat()
    date_to = today.isoformat()
    db_acts = database.get_activities_in_date_window(date_from, date_to, user_id=user_id)
    return [
        {
            "tipo": a["sport_type"],
            "raw_tipo": a.get("sport_type"),
            "nombre": a["name"],
            "fecha": (a.get("start_date") or "")[:10],
            "duracion_minutos": float(a.get("duration_min") or 0),
            "frecuencia_cardiaca_media": a.get("avg_hr"),
            "frecuencia_cardiaca_max": a.get("max_hr"),
            "calorias_activas": a.get("calories"),
            "distancia_km": a.get("distance_km"),
            "elevation_gain": float(a.get("elevation_gain") or 0.0),
            "elevation_loss": float(a.get("elevation_loss") or 0.0),
            "ritmo_medio": a.get("avg_pace_str"),
            "efecto_aerobico": a.get("aerobic_te"),
            "fuente": a.get("source") or "Garmin Connect",
        }
        for a in db_acts
    ]


async def get_intervals_history() -> List[dict]:
    """
    Reads the last 30 real activities directly from the local/PostgreSQL database (zero external API latency).
    Only falls back to Garmin Connect / Intervals.icu if the database is completely empty.
    Explicit Garmin syncing is handled by GET /api/garmin/sync.
    """
    db_acts = database.get_all_activities(limit=30, include_polyline=False)
    if db_acts:
        return [
            {
                "tipo": a["sport_type"],
                "raw_tipo": a.get("sport_type"),
                "nombre": a["name"],
                "fecha": (a.get("start_date") or "")[:10],
                "duracion_minutos": float(a.get("duration_min") or 0),
                "frecuencia_cardiaca_media": a.get("avg_hr"),
                "frecuencia_cardiaca_max": a.get("max_hr"),
                "calorias_activas": a.get("calories"),
                "distancia_km": a.get("distance_km"),
                "ritmo_medio": a.get("avg_pace_str"),
                "efecto_aerobico": a.get("aerobic_te"),
                "fuente": a.get("source") or "Garmin Connect",
            }
            for a in db_acts
        ]

    return []

    api_key = os.getenv("INTERVALS_API_KEY")
    athlete_id = os.getenv("INTERVALS_ATHLETE_ID", "").strip()
    
    if athlete_id.lower().startswith("i"):
        athlete_id = athlete_id[1:]
        
    if not api_key or api_key == "YOUR_INTERVALS_API_KEY":
        print("Warning: Intervals API key missing. Using local db.")
        return []
        
    from datetime import datetime, timedelta
    oldest = (datetime.now() - timedelta(days=14)).strftime("%Y-%m-%d")
    newest = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    
    # Using 0 as athlete ID accesses the authenticated athlete's data reliably
    target_id = "0"
    url = f"https://intervals.icu/api/v1/athlete/{target_id}/activities"
    auth = ("API_KEY", api_key)
    params = {"oldest": oldest, "newest": newest}
    
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(url, auth=auth, params=params, timeout=10.0)
            if response.status_code == 200:
                activities = response.json()
                history = []
                for act in activities:
                    t = act.get("type", "")
                    t_lower = t.lower()
                    
                    # Robust activity type mapping for Apple Watch / Strava / Garmin
                    if any(s in t_lower for s in ["strength", "weight", "gym", "fuerza", "fitness", "crossfit", "bodybuilding"]):
                        tipo_mapeado = "Fuerza"
                    elif any(r in t_lower for r in ["run", "carrera", "trote", "jogging", "treadmill"]):
                        tipo_mapeado = "Carrera"
                    elif any(w in t_lower for w in ["walk", "caminata", "hike", "paseo"]):
                        tipo_mapeado = "Caminata"
                    else:
                        tipo_mapeado = t
                        
                    history.append({
                        "tipo": tipo_mapeado,
                        "raw_tipo": t,
                        "nombre": act.get("name", "") or tipo_mapeado,
                        "fecha": act.get("start_date_local", "")[:10],
                        "duracion_minutos": round(act.get("moving_time", 0) / 60, 1),
                        "frecuencia_cardiaca_media": act.get("average_heartrate"),
                        "calorias_activas": act.get("calories"),
                        "distancia_km": round(act.get("distance", 0) / 1000, 2) if act.get("distance") else None,
                        "descripcion": act.get("description", "")
                    })
                return history
            else:
                print(f"Error fetching Intervals history: {response.status_code} - {response.text}")
                return []
    except Exception as e:
        print(f"Exception fetching Intervals history: {str(e)}")
        return []

async def get_wko5_metrics() -> dict:
    """
    Fetches WKO5 (Banister Impulse-Response Model) physiological metrics from Intervals.icu.
    When INTERVALS_API_KEY is absent or Intervals.icu is unreachable, falls back to
    AaronFit Engine EWMA over real Garmin daily_summaries, or returns None (never fake 0.0).
    """
    def _fallback_from_engine() -> dict:
        try:
            summaries = database.get_daily_summaries()
            if summaries:
                ewma = analytics_engine.compute_training_load_ewma(summaries, output_days=90)
                latest = ewma.get("latest") or {}
                if ewma.get("sample_quality") != "insufficient" or ewma.get("active_days", 0) > 0:
                    return {
                        "ctl_fitness": latest.get("ctl"),
                        "atl_fatiga": latest.get("atl"),
                        "tsb_forma": latest.get("tsb"),
                        "source": "aaronfit_engine_ewma",
                    }
        except Exception as eng_err:
            print(f"[WKO5] AaronFit Engine fallback error: {eng_err}")
        return {"ctl_fitness": None, "atl_fatiga": None, "tsb_forma": None, "source": "unavailable"}

    api_key = os.getenv("INTERVALS_API_KEY")
    if not api_key or api_key == "YOUR_INTERVALS_API_KEY":
        return _fallback_from_engine()

    from datetime import date
    today_str = date.today().isoformat()
    auth = ("API_KEY", api_key)
    params = {"oldest": today_str, "newest": today_str}

    # Primary endpoint per specification, fallback to wellness endpoint if 404
    endpoints = [
        "https://intervals.icu/api/v1/athlete/0/fitness",
        "https://intervals.icu/api/v1/athlete/0/wellness"
    ]

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            for url in endpoints:
                try:
                    response = await client.get(url, auth=auth, params=params)
                    if response.status_code == 200:
                        data = response.json()
                        item = None
                        if isinstance(data, list) and len(data) > 0:
                            item = data[0]
                        elif isinstance(data, dict):
                            item = data

                        if item and isinstance(item, dict):
                            ctl = float(item.get("ctl") or 0.0)
                            atl = float(item.get("atl") or 0.0)
                            tsb_raw = item.get("tsb")
                            if tsb_raw is not None:
                                tsb = float(tsb_raw)
                            else:
                                tsb = ctl - atl

                            return {
                                "ctl_fitness": round(ctl, 1),
                                "atl_fatiga": round(atl, 1),
                                "tsb_forma": round(tsb, 1)
                            }
                except Exception as ep_err:
                    print(f"[WKO5] Endpoint attempt error for {url}: {ep_err}")
    except Exception as e:
        print(f"[WKO5] Exception in get_wko5_metrics: {e}")

    return _fallback_from_engine()


async def calcular_estado_atleta(history: Optional[List[dict]] = None) -> dict:
    """
    Calculates current athlete state dynamically from real history (Single Source of Truth).
    Eliminates dependency on in-memory ephemeral state for Vercel serverless / cold starts.
    Returns:
    {
        "ultimo_entreno": str,
        "dias_sin_entrenar": int,
        "siguiente_bloque": str
    }
    """
    from datetime import datetime, date
    today_date = date.today()

    if history is None:
        history = await get_intervals_history()
    
    ultimo_entreno = "Carrera"
    dias_sin_entrenar = 1
    siguiente_bloque = "Fuerza"

    if history:
        # Filter for actual athletic training sessions (exclude active recovery walks/caminatas)
        sports_history = [
            act for act in history 
            if act.get("tipo") in ["Fuerza", "Carrera", "Yoga"] or act.get("raw_tipo") in ["Run", "WeightTraining", "Yoga"]
        ]
        
        # Sort history from newest to oldest by date
        sorted_history = sorted(sports_history if sports_history else history, key=lambda x: str(x.get("fecha", "")), reverse=True)
        if sorted_history:
            last_workout = sorted_history[0]
            ultimo_entreno = last_workout.get("tipo", "Carrera")
            
            # Parse last workout date
            fecha_str = str(last_workout.get("fecha", ""))[:10]
            try:
                last_date = datetime.strptime(fecha_str, "%Y-%m-%d").date()
                diff_days = (today_date - last_date).days
                dias_sin_entrenar = max(0, diff_days)
            except Exception as e:
                print(f"[calcular_estado_atleta] Date parse error for '{fecha_str}': {e}")

            # Define siguiente_bloque logic
            if ultimo_entreno == "Fuerza":
                siguiente_bloque = "Carrera"
            else:  # Carrera or Yoga
                siguiente_bloque = "Fuerza"

    return {
        "ultimo_entreno": ultimo_entreno,
        "dias_sin_entrenar": dias_sin_entrenar,
        "siguiente_bloque": siguiente_bloque
    }


def get_wiki_context() -> str:
    """
    Reads and aggregates the LLM Wiki viva markdown knowledge base (/wiki)
    so the AI Coach and workout generator possess durable athlete memory and context.
    """
    wiki_dir = os.path.join(os.path.dirname(__file__), "wiki")
    if not os.path.exists(wiki_dir):
        return ""

    context_parts = []
    # Prioritized order of core wiki knowledge files
    priority_files = [
        os.path.join(wiki_dir, "profile", "fisiologia_ciclo.md"),
        os.path.join(wiki_dir, "profile", "respuestas_estres.md"),
        os.path.join(wiki_dir, "training", "adaptaciones_rescate.md"),
        os.path.join(wiki_dir, "training", "biblioteca_ejercicios.md"),
        os.path.join(wiki_dir, "nutrition", "pautas_energia.md"),
        os.path.join(wiki_dir, "log.md")
    ]

    for fpath in priority_files:
        if os.path.isfile(fpath):
            try:
                rel_path = os.path.relpath(fpath, wiki_dir)
                with open(fpath, "r", encoding="utf-8-sig") as f:
                    content = f.read().strip()
                    if content:
                        context_parts.append(f"### [WIKI: {rel_path}]\n{content}")
            except Exception as e:
                print(f"[WIKI Context] Error reading {fpath}: {e}")

    if not context_parts:
        return ""

    return "=== BASE DE CONOCIMIENTO VIVA DE AARÓN (LLM WIKI) ===\n" + "\n\n".join(context_parts)



async def enviar_a_intervals(phases: List[FaseCarrera]):
    """
    Sends structured workout phases to Intervals.icu API.
    Formats a plain-text structured description that Watchletic and Intervals.icu parser parse seamlessly for Apple Watch.
    """
    api_key = os.getenv("INTERVALS_API_KEY")
    if not api_key or api_key == "YOUR_INTERVALS_API_KEY":
        print("Warning: INTERVALS_API_KEY is not configured. Skipping Intervals.icu sync.")
        return False

    from datetime import datetime
    today_date = datetime.now().strftime("%Y-%m-%dT08:00:00")
    
    headers = {
        "Content-Type": "application/json"
    }
    
    desc_lines = [
        "Entrenamiento de carrera estructurado generado por tu Entrenador IA.",
        "Sincronización automática para Apple Watch (Watchletic).",
        ""
    ]
    
    warmup_steps = []
    work_steps = []
    cooldown_steps = []
    
    for p in phases:
        if p.type == "WARMUP":
            warmup_steps.append(p)
        elif p.type == "COOLDOWN":
            cooldown_steps.append(p)
        else:
            work_steps.append(p)
            
    # Format each step strictly following Intervals.icu syntax: "- [duration] [name] [target]"
    if warmup_steps:
        desc_lines.append("Warmup")
        for p in warmup_steps:
            mins = p.duration_seconds // 60
            secs = p.duration_seconds % 60
            dur_str = f"{mins}m" if secs == 0 else f"{mins}m{secs}s" if mins > 0 else f"{secs}s"
            desc_lines.append(f"- {dur_str} {p.name} 55-65% HR")
        desc_lines.append("")
        
    if work_steps:
        desc_lines.append("Main Set")
        for p in work_steps:
            mins = p.duration_seconds // 60
            secs = p.duration_seconds % 60
            dur_str = f"{mins}m" if secs == 0 else f"{mins}m{secs}s" if mins > 0 else f"{secs}s"
            hr_range = "80-85% HR" if any(w in p.name.lower() for w in ["interval", "rápido", "fartlek", "serie", "cuesta"]) else "65-75% HR"
            desc_lines.append(f"- {dur_str} {p.name} {hr_range}")
        desc_lines.append("")
        
    if cooldown_steps:
        desc_lines.append("Cooldown")
        for p in cooldown_steps:
            mins = p.duration_seconds // 60
            secs = p.duration_seconds % 60
            dur_str = f"{mins}m" if secs == 0 else f"{mins}m{secs}s" if mins > 0 else f"{secs}s"
            desc_lines.append(f"- {dur_str} {p.name} 50-60% HR")
            
    payload = {
        "category": "WORKOUT",
        "type": "Run",
        "name": "Carrera IA Flow",
        "start_date_local": today_date,
        "description": "\n".join(desc_lines)
    }
    
    url = "https://intervals.icu/api/v1/athlete/0/events"
    auth = ("API_KEY", api_key)
    
    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                url,
                headers=headers,
                auth=auth,
                json=payload,
                timeout=10.0
            )
            if response.status_code in [200, 201]:
                print("Successfully synced workout with Intervals.icu API.")
                return True
            else:
                print(f"Intervals.icu API error: {response.status_code} - {response.text}")
                return False
    except Exception as e:
        print(f"Failed to connect to Intervals.icu: {str(e)}")
        return False

async def _edb_fetch_exercise_detail(exercise_id: str) -> dict:
    """Fetches full exercise detail (videoUrl, instructions, tips) from ExerciseDB by ID."""
    if exercise_id in _edb_id_cache:
        return _edb_id_cache[exercise_id]
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.get(
                f"{EXERCISEDB_BASE}/exercises/{exercise_id}",
                headers=EXERCISEDB_HEADERS
            )
            if r.status_code == 200:
                data = r.json().get("data", {})
                _edb_id_cache[exercise_id] = data
                return data
    except Exception as e:
        print(f"[EDB] detail fetch error for {exercise_id}: {e}")
    return {}


async def _edb_search_exercise(nombre: str) -> dict:
    """
    Searches ExerciseDB for a strength exercise matching the given name.
    Prioritizes DUMBBELL and BODY WEIGHT equipment (Aarón's gear: 5 kg dumbbells & bands).
    Returns a dict with: exercise_id, gif_url, video_url, target_muscle,
    secondary_muscles, instructions, tips.
    """
    key = nombre.lower().strip()
    if key in _edb_name_cache:
        return _edb_name_cache[key]

    # Extract meaningful search keywords from the Spanish name
    stop_words = {"con", "de", "la", "el", "en", "un", "una", "los", "las",
                  "del", "al", "por", "y", "a", "su", "sus", "mancuerna",
                  "pesas", "banda", "cinta", "cintas", "resistencia", "kg",
                  "5kg", "unilateral", "isométrica", "isometrica"}
    words = [w for w in key.split() if w not in stop_words and len(w) > 2]
    search_term = " ".join(words[:3]) if words else key

    result = {}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            # Try name-based search first
            r = await client.get(
                f"{EXERCISEDB_BASE}/exercises",
                params={"limit": 50, "search": search_term},
                headers=EXERCISEDB_HEADERS
            )
            candidates = []
            if r.status_code == 200:
                candidates = r.json().get("data", [])

            # If no search param, fallback: get by body weight / dumbbell pool
            if not candidates:
                r2 = await client.get(
                    f"{EXERCISEDB_BASE}/exercises",
                    params={"limit": 100, "equipment": "BODY WEIGHT"},
                    headers=EXERCISEDB_HEADERS
                )
                if r2.status_code == 200:
                    candidates = r2.json().get("data", [])

            if candidates:
                # Score by name similarity
                key_words = set(search_term.lower().split())
                best = None
                best_score = -1
                for ex in candidates:
                    ex_words = set((ex.get("name") or "").lower().split())
                    score = len(key_words & ex_words)
                    # Boost preferred equipment
                    eq_list = [e.upper() for e in (ex.get("equipments") or [])]
                    if "DUMBBELL" in eq_list or "BODY WEIGHT" in eq_list:
                        score += 1
                    if score > best_score:
                        best_score = score
                        best = ex

                if best:
                    ex_id = best.get("exerciseId", "")
                    # Fetch full detail for videoUrl and instructions
                    detail = await _edb_fetch_exercise_detail(ex_id) if ex_id else {}
                    muscles = best.get("targetMuscles") or []
                    secondary = best.get("secondaryMuscles") or []
                    result = {
                        "exercise_id":       ex_id,
                        "gif_url":           best.get("imageUrl") or detail.get("imageUrl"),
                        "video_url":         detail.get("videoUrl"),
                        "target_muscle":     ", ".join(muscles) if muscles else "FULL BODY",
                        "secondary_muscles": secondary,
                        "instructions":      detail.get("instructions") or [],
                        "tips":              (detail.get("exerciseTips") or [""])[0] if detail.get("exerciseTips") else None,
                    }
    except Exception as e:
        print(f"[EDB] search error for '{nombre}': {e}")

    _edb_name_cache[key] = result
    return result


async def enrich_routine_data(routine: Any) -> Any:
    """Enriches strength exercises with real ExerciseDB RapidAPI data (images, videos, instructions)."""
    if not routine:
        return routine

    routine_dict = routine if isinstance(routine, dict) else routine.dict()

    if routine_dict.get("tipo_sesion") == "Fuerza" and routine_dict.get("ejercicios"):
        enriched_list = []
        for ex in routine_dict["ejercicios"]:
            ex_item = ex if isinstance(ex, dict) else ex.dict() if hasattr(ex, "dict") else dict(ex)
            ex_name = ex_item.get("nombre", "")
            if ex_name:
                details = await _edb_search_exercise(ex_name)
                if details:
                    ex_item["exercise_id"]      = details.get("exercise_id")
                    ex_item["gif_url"]           = details.get("gif_url")
                    ex_item["video_url"]         = details.get("video_url")
                    ex_item["target_muscle"]     = details.get("target_muscle")
                    ex_item["secondary_muscles"] = details.get("secondary_muscles")
                    ex_item["instructions"]      = details.get("instructions")
                    ex_item["tips"]              = details.get("tips")
            enriched_list.append(ex_item)
        routine_dict["ejercicios"] = enriched_list

    return routine_dict


async def generar_rutina_mock(tipo: str, mensaje_warning: str = None, modo_rescate: bool = False) -> dict:
    """
    Generates a localized mock routine with dynamic daily rotation, fatigue adaptation, or rescue mode.
    Conforms to the RutinaResponse schema.
    """
    from datetime import datetime
    day_seed = datetime.now().timetuple().tm_yday
    
    if modo_rescate:
        explicacion = (
            "🔋 Modo Rescate (Día Gris): Sesión ultra-suave de movilidad y relajación de 10 minutos. "
            "Hoy lo único importante es mantener el hábito sin ninguna exigencia ni culpa. ¡Buen trabajo, Aarón!\n\n"
            "🥗 Consejo de nutrición post-entreno: Una infusión tibia de manzanilla o té verde junto con 1/2 tostada integral con aguacate o mantequilla de almendras (opción vegetal muy ligera de ~150 kcal) para reponer minerales y calmar el sistema nervioso."
        )
        ejercicios = [
            {"nombre": "Postura del Niño (Child's Pose)", "series": 1, "repeticiones": "3 min", "descripcion": "Arrodíllate suavemente en la esterilla, apoya la frente y relaja brazos a los lados. Respira profundo."},
            {"nombre": "Gato-Vaca Suave (Cat-Cow Stretch)", "series": 1, "repeticiones": "3 min", "descripcion": "En cuadrupedia, arquea y redondea la columna al ritmo de tu respiración suave sin forzar ningún rango."},
            {"nombre": "Postura del Cadáver (Corpse Pose)", "series": 1, "repeticiones": "4 min", "descripcion": "Túmbate boca arriba con palmas hacia el cielo. Suelta cualquier tensión muscular y asimila la calma."}
        ]
        return {
            "tipo_sesion": "Yoga",
            "explicacion_tipo": explicacion,
            "ejercicios": ejercicios,
            "mensaje_adaptacion": "Sesión de rescate de 10 min activada. Cero presión hoy.",
            "mensaje": mensaje_warning
        }

    is_fatigued = False
    last_workout = next((x for x in reversed(db["historial_entrenamientos"]) if x.get("completado")), None)
    if last_workout:
        if last_workout.get("esfuerzo_subjetivo") == "agotador" or (last_workout.get("frecuencia_cardiaca_media") or 0) > 170:
            is_fatigued = True

    explicacion = f"Sesión de {tipo} diseñada con periodización variada y retadora para Aarón."
    
    if tipo == "Fuerza":
        # 4 Diverse Full-Body Templates to guarantee complete daily variety
        fuerza_templates = [
            # Template A: Glúteo & Unilateral Focus
            [
                {"nombre": "Zancadas Búlgaras con Mancuernas (5 kg)", "series": 4, "repeticiones": "15 por pierna", "descripcion": "Un pie apoyado atrás. Bajada lenta en 3 segundos manteniendo el torso erguido."},
                {"nombre": "Peso Muerto Rumano a una pierna (5 kg)", "series": 4, "repeticiones": "15 por pierna", "descripcion": "Flexiona ligeramente la rodilla y lleva la cadera atrás apretando isquio y glúteo."},
                {"nombre": "Press Militar de Hombros con Banda", "series": 4, "repeticiones": "18", "descripcion": "Pisa la banda de resistencia y empuja fuerte arriba manteniendo el abdomen contraído."},
                {"nombre": "Remo Unilateral con Mancuerna de 5 kg", "series": 4, "repeticiones": "15 por brazo", "descripcion": "Espalda neutra, tracciona el codo hacia la cadera apretando la escápula."},
                {"nombre": "Core: Plancha Isométrica con toque de hombros", "series": 3, "repeticiones": "50 seg", "descripcion": "Plancha alta sin balancear la cadera, tocando alternativamente cada hombro."}
            ],
            # Template B: Empujes & Tracciones metabólicas
            [
                {"nombre": "Sentadilla Goblet Isométrica + Bote con 5 kg", "series": 4, "repeticiones": "20", "descripcion": "Sostén la mancuerna en el pecho, realiza 3 rebotes abajo y sube explosivo."},
                {"nombre": "Hip Thrust con Banda de Resistencia", "series": 4, "repeticiones": "20", "descripcion": "Espalda sobre sofá/banco, banda sobre rodillas. Empuja cadera apretando 2 seg arriba."},
                {"nombre": "Flexiones de Pecho con Pausa en Suelo", "series": 3, "repeticiones": "12-15", "descripcion": "Apoyo de rodillas o puntas. Pausa de 1 segundo abajo y empuje fuerte."},
                {"nombre": "Remo Horizontal en Bipedestación con Cintas", "series": 4, "repeticiones": "18", "descripcion": "Sostén la cinta tensa, tracciona codos hacia atrás sintiendo la parte media de la espalda."},
                {"nombre": "Core: Bicho Muerto (Deadbug) con Mancuerna", "series": 3, "repeticiones": "16 totales", "descripcion": "Boca arriba, extiende pierna y brazo contrario manteniendo la zona lumbar pegada al suelo."}
            ],
            # Template C: Resistencia Muscular y Piernas
            [
                {"nombre": "Zancadas Caminando con Pesas de 5 kg", "series": 4, "repeticiones": "16 totales", "descripcion": "Paso amplio buscando ángulo de 90º en ambas rodillas."},
                {"nombre": "Puente de Glúteo a una Pierna", "series": 3, "repeticiones": "15 por pierna", "descripcion": "Una pierna elevada, desclava la cadera del suelo apretando fuertemente el glúteo activo."},
                {"nombre": "Elevaciones Laterales + Press Frontal con 5 kg", "series": 4, "repeticiones": "15", "descripcion": "Trabajo de hombro y parte superior del tórax con tensión constante."},
                {"nombre": "Remo al Pecho con Cintas (Agarre Neutro)", "series": 4, "repeticiones": "18", "descripcion": "Codos pegados al cuerpo, junta escápulas al final de la trayectoria."},
                {"nombre": "Core: Plancha Lateral con Elevación de Cadera", "series": 3, "repeticiones": "40 seg por lado", "descripcion": "Codo apoyado bajo el hombro, eleva y baja cadera de forma controlada."}
            ],
            # Template D: Full-Body Escuadrón Métrico
            [
                {"nombre": "Sentadillas Sumo con Mancuerna de 5 kg", "series": 4, "repeticiones": "20", "descripcion": "Pies más abiertos que el ancho de hombros, puntas hacia afuera. Énfasis en aductores y glúteos."},
                {"nombre": "Zancadas Posteriores (Reverse Lunges) con 5 kg", "series": 4, "repeticiones": "14 por pierna", "descripcion": "Paso largo atrás bajando rodilla casi a rozar el suelo."},
                {"nombre": "Aperturas de Pecho en Suelo con Pesas (Floor Press)", "series": 4, "repeticiones": "16", "descripcion": "Tumbada en esterilla, empuja las pesas de 5 kg arriba juntándolas en el punto alto."},
                {"nombre": "Pulls de Espalda y Tríceps con Banda", "series": 4, "repeticiones": "18", "descripcion": "Brazos extendidos, abre la cinta hasta tocar el pecho alto."},
                {"nombre": "Core: Escaladores (Mountain Climbers) Controlados", "series": 3, "repeticiones": "45 seg", "descripcion": "En plancha alta, lleva rodillas al pecho sin perder la alineación."}
            ]
        ]
        
        template_index = day_seed % len(fuerza_templates)
        ejercicios = fuerza_templates[template_index]
        
        msg_adapt = None
        if is_fatigued:
            for ex in ejercicios:
                ex["series"] = max(2, ex["series"] - 1)
            msg_adapt = "Notamos cansancio acumulado. Bajamos volumen de series para favorecer la recuperación celular."

        routine_res = {
            "tipo_sesion": "Fuerza",
            "explicacion_tipo": explicacion,
            "ejercicios": ejercicios,
            "mensaje_adaptacion": msg_adapt,
            "mensaje": mensaje_warning
        }
        return await enrich_routine_data(routine_res)
    elif tipo == "Yoga":
        explicacion = "Sesión de Yoga y flexibilidad diseñada para liberar la tensión acumulada y mejorar el rango de movimiento."
        ejercicios = [
            {"nombre": "Postura del Árbol (Tree Pose)", "series": 2, "repeticiones": "1 min por pierna", "descripcion": "Apoya una planta del pie en el muslo interno de la pierna contraria, junta palmas en el pecho y busca equilibrio. Respira lento."},
            {"nombre": "Perro Boca Abajo (Downward-Facing Dog)", "series": 3, "repeticiones": "1 min", "descripcion": "Forma una V invertida con tu cuerpo. Estira la espalda y empuja los talones al suelo."},
            {"nombre": "Postura del Guerrero I (Warrior One)", "series": 3, "repeticiones": "1 min por lado", "descripcion": "Da un paso amplio atrás, flexiona la rodilla delantera a 90 grados y eleva tus brazos firmes."},
            {"nombre": "Postura del Niño (Child's Pose)", "series": 2, "repeticiones": "2 min", "descripcion": "Arrodíllate y apoya la frente en el suelo con los brazos relajados extendidos. Relaja los hombros."},
            {"nombre": "Postura de la Esfinge (Sphinx Pose)", "series": 3, "repeticiones": "1 min", "descripcion": "Tumbada boca abajo, apoya los antebrazos paralelos y eleva el pecho manteniendo hombros relajados y glúteos firmes."},
            {"nombre": "Postura del Cadáver (Corpse Pose)", "series": 1, "repeticiones": "3 min", "descripcion": "Túmbate boca arriba, relaja brazos y piernas, cierra los ojos y asimila la paz de la sesión."}
        ]
        return {
            "tipo_sesion": "Yoga",
            "explicacion_tipo": explicacion,
            "ejercicios": ejercicios,
            "mensaje_adaptacion": None,
            "mensaje": mensaje_warning
        }

    else:
        # Check how many quality running sessions she did this week (allow up to 2)
        quality_runs_7d = 0
        try:
            today_date = datetime.now().date()
            monday_date = today_date - timedelta(days=today_date.weekday())
            monday_str = monday_date.strftime("%Y-%m-%d")
            for item in db.get("historial_entrenamientos", []):
                if item.get("completado") and item.get("tipo") == "Carrera":
                    f_date = item.get("fecha", "")
                    if f_date >= monday_str:
                        n_lower = (item.get("nombre") or "").lower()
                        if any(q in n_lower for q in ["fartlek", "interval", "serie", "velocidad", "calidad"]):
                            quality_runs_7d += 1
        except Exception:
            pass

        carrera_templates = [
            # Template 1: Rodaje en Zona 2 con Rectas Progresivas
            [
                {"name": "Calentamiento: Trote suave y movilidad articular", "duration_seconds": 300, "type": "WARMUP"},
                {"name": "Rodaje Aeróbico Cómodo (Zona 2 conversacional)", "duration_seconds": 1800, "type": "WORK"},
                {"name": "5 Progresiones de 80 metros (15s rápido / 45s recuperar)", "duration_seconds": 300, "type": "WORK"},
                {"name": "Enfriamiento: Vuelta a la calma caminando", "duration_seconds": 300, "type": "COOLDOWN"}
            ],
            # Template 2: Fartlek Dinámico Piramidal (Sesión de Calidad)
            [
                {"name": "Calentamiento: Trote suave y técnica de carrera", "duration_seconds": 480, "type": "WARMUP"},
                {"name": "Fartlek Pirámide: 1m rápido / 1m suave", "duration_seconds": 120, "type": "WORK"},
                {"name": "Fartlek Pirámide: 2m rápido / 2m suave", "duration_seconds": 240, "type": "WORK"},
                {"name": "Fartlek Pirámide: 3m rápido / 3m suave", "duration_seconds": 360, "type": "WORK"},
                {"name": "Fartlek Pirámide: 2m rápido / 2m suave", "duration_seconds": 240, "type": "WORK"},
                {"name": "Fartlek Pirámide: 1m rápido / 1m suave", "duration_seconds": 120, "type": "WORK"},
                {"name": "Enfriamiento: Trote regenerativo y estiramientos", "duration_seconds": 300, "type": "COOLDOWN"}
            ],
            # Template 3: Rodamiento Progresivo (Control de ritmo)
            [
                {"name": "Calentamiento: Trote suave inicial", "duration_seconds": 300, "type": "WARMUP"},
                {"name": "Bloque A: Ritmo muy suave conversacional", "duration_seconds": 600, "type": "WORK"},
                {"name": "Bloque B: Incremento de ritmo (Zona 2 media)", "duration_seconds": 600, "type": "WORK"},
                {"name": "Bloque C: Ritmo alegre exigente (Zona 2 alta)", "duration_seconds": 600, "type": "WORK"},
                {"name": "Enfriamiento: Vuelta a la calma caminando", "duration_seconds": 300, "type": "COOLDOWN"}
            ],
            # Template 4: Intervalos de Potencia Aeróbica (Sesión de Calidad)
            [
                {"name": "Calentamiento: Trote progresivo + movilidad activa", "duration_seconds": 450, "type": "WARMUP"},
                {"name": "Intervalo 1: 90 seg ritmo rápido / 90 seg andar", "duration_seconds": 180, "type": "WORK"},
                {"name": "Intervalo 2: 90 seg ritmo rápido / 90 seg andar", "duration_seconds": 180, "type": "WORK"},
                {"name": "Intervalo 3: 90 seg ritmo rápido / 90 seg andar", "duration_seconds": 180, "type": "WORK"},
                {"name": "Intervalo 4: 90 seg ritmo rápido / 90 seg andar", "duration_seconds": 180, "type": "WORK"},
                {"name": "Intervalo 5: 90 seg ritmo rápido / 90 seg andar", "duration_seconds": 180, "type": "WORK"},
                {"name": "Intervalo 6: 90 seg ritmo rápido / 90 seg andar", "duration_seconds": 180, "type": "WORK"},
                {"name": "Enfriamiento: Vuelta a la calma de vuelta", "duration_seconds": 300, "type": "COOLDOWN"}
            ]
        ]
        
        phases = carrera_templates[day_seed % len(carrera_templates)]
        is_quality = len(phases) > 5  # Templates 2 and 4 are quality
        
        msg_adapt = None
        if is_fatigued or (is_quality and quality_runs_7d >= 2):
            phases = [
                {"name": "Calentamiento: Trote suave y movilidad", "duration_seconds": 300, "type": "WARMUP"},
                {"name": "Rodamiento Suave de Asimilación (Zona 2)", "duration_seconds": 1500, "type": "WORK"},
                {"name": "Enfriamiento: Vuelta a la calma caminando", "duration_seconds": 300, "type": "COOLDOWN"}
            ]
            msg_adapt = "Adaptación inteligente: Ajustado a Rodamiento de Recuperación por fatiga previa o por haber alcanzado el límite semanal de 2 sesiones de calidad."

        return {
            "tipo_sesion": "Carrera",
            "explicacion_tipo": explicacion,
            "phases": phases,
            "mensaje_adaptacion": msg_adapt,
            "enviado_al_reloj": False,
            "mensaje": mensaje_warning
        }




async def registrar_en_intervals(payload: ActividadCompletadaPayload) -> bool:
    """
    Registers a completed workout as a real activity in Intervals.icu.
    """
    api_key = os.getenv("INTERVALS_API_KEY")
    athlete_id = os.getenv("INTERVALS_ATHLETE_ID", "").strip()

    if athlete_id.lower().startswith("i"):
        athlete_id = athlete_id[1:]

    if (not api_key or api_key == "YOUR_INTERVALS_API_KEY" or
            not athlete_id or athlete_id == "YOUR_INTERVALS_ATHLETE_ID"):
        print("Warning: Intervals.icu credentials not configured. Skipping activity registration.")
        return False

    from datetime import datetime
    now_str = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")

    if payload.tipo == "Fuerza":
        activity_type = "WeightTraining"
        name = "💪 Fuerza — AaronFit AI"
    elif payload.tipo == "Yoga":
        activity_type = "Yoga"
        name = "🧘‍♂️ Yoga — AaronFit AI"
    else:
        activity_type = "Run"
        name = "🏃 Carrera — AaronFit AI"

    description_lines = ["Sesión generada y guiada por AaronFit — Entrenador Personal IA."]


    if payload.esfuerzo_subjetivo:
        emoji = {"facil": "😊", "optimo": "⚡", "agotador": "🥵"}.get(payload.esfuerzo_subjetivo, "")
        description_lines.append(f"Esfuerzo percibido: {emoji} {payload.esfuerzo_subjetivo.capitalize()}")
    if payload.series_completadas:
        description_lines.append(f"Series completadas: {payload.series_completadas}")
    if payload.ejercicios_completados:
        description_lines.append(f"Ejercicios completados: {payload.ejercicios_completados}")

    body = {
        "name": name,
        "type": activity_type,
        "start_date_local": now_str,
        "elapsed_time": payload.duracion_segundos,
        "moving_time": payload.duracion_segundos,
        "distance": int((payload.distancia_km or 0) * 1000),
        "description": "\n".join(description_lines),
    }
    if payload.calorias:
        body["calories"] = int(payload.calorias)
    if payload.frecuencia_cardiaca_media:
        body["average_heartrate"] = int(payload.frecuencia_cardiaca_media)

    url = f"https://intervals.icu/api/v1/athlete/0/activities/manual"
    auth = ("API_KEY", api_key)

    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                url,
                auth=auth,
                json=body,
                timeout=10.0
            )
            if response.status_code in [200, 201]:
                print(f"✅ Activity '{name}' registered in Intervals.icu.")
                return True
            else:
                print(f"Intervals.icu activity error: {response.status_code} - {response.text}")
                return False
    except Exception as e:
        print(f"Failed to register activity in Intervals.icu: {str(e)}")
        return False


# --- API Endpoints ---

@app.get("/estado-db", dependencies=[Depends(require_owner_session)])
async def get_estado_db():
    """
    Helper endpoint to check current athlete status dynamically calculated from Intervals.icu.
    Provides stateless Single Source of Truth for frontend PWA status banner on Vercel cold starts.
    """
    estado = await calcular_estado_atleta()
    history = await get_intervals_history()
    
    response = dict(estado)
    response["historial_entrenamientos"] = history
    return response

@app.post("/webhook-iphone", dependencies=[Depends(require_owner_session)])
def webhook_iphone(payload: WebhookPayload):
    """
    Endpoint for iOS shortcut webhook.
    Updates the simulated database and appends metrics to the history log.
    """
    global cached_recommendation_data
    cached_recommendation_data["date"] = ""
    cached_recommendation_data["data"] = None

    if payload.completado:

        db["dias_sin_entrenar"] = 0
        db["ultimo_entreno"] = payload.tipo
        db["siguiente_bloque"] = "Carrera" if payload.tipo == "Fuerza" else "Fuerza"
        
        from datetime import date
        db["historial_entrenamientos"].append({
            "tipo": payload.tipo,
            "completado": True,
            "duracion_minutos": payload.duracion_minutos,
            "frecuencia_cardiaca_media": payload.frecuencia_cardiaca_media,
            "calorias_activas": payload.calorias_activas,
            "distancia_km": payload.distancia_km,
            "esfuerzo_subjetivo": payload.esfuerzo_subjetivo,
            "fecha": date.today().isoformat()
        })
    else:
        from datetime import date
        db["dias_sin_entrenar"] += 1
        db["historial_entrenamientos"].append({
            "tipo": payload.tipo,
            "completado": False,
            "dias_sin_entrenar_acumulados": db["dias_sin_entrenar"],
            "fecha": date.today().isoformat()
        })
        
    return {"status": "ok", "msg": "Estado actualizado", "db": db}



@app.post("/registrar-actividad", dependencies=[Depends(require_owner_session)])
async def post_registrar_actividad(payload: ActividadCompletadaPayload):
    """
    Called by the PWA guided session on completion.
    Registers the activity in Intervals.icu and updates local DB history.
    """
    global cached_recommendation_data
    cached_recommendation_data["date"] = ""
    cached_recommendation_data["data"] = None

    db["dias_sin_entrenar"] = 0

    db["ultimo_entreno"] = payload.tipo
    db["siguiente_bloque"] = "Carrera" if payload.tipo == "Fuerza" else "Fuerza"

    from datetime import date
    db["historial_entrenamientos"].append({
        "tipo": payload.tipo,
        "completado": True,
        "duracion_minutos": round(payload.duracion_segundos / 60, 1),
        "frecuencia_cardiaca_media": payload.frecuencia_cardiaca_media,
        "calorias_activas": payload.calorias,
        "distancia_km": payload.distancia_km,
        "esfuerzo_subjetivo": payload.esfuerzo_subjetivo,
        "series_completadas": payload.series_completadas,
        "ejercicios_completados": payload.ejercicios_completados,
        "fecha": date.today().isoformat()
    })


    registrado = await registrar_en_intervals(payload)

    return {
        "status": "ok",
        "registrado_en_intervals": registrado,
        "db": db
    }

GYM_EXERCISE_CATALOG = [
    {
        "id": "ex_01",
        "nombre": "Zancadas Búlgaras con Mancuernas (5 kg)",
        "target_muscle": "Glúteos y Cuádriceps",
        "grupo": "Piernas",
        "equipamiento": "Mancuernas de 5 kg",
        "dificultad": "Exigente",
        "tempo": "3s Bajada • 1s Pausa • 1s Empuje",
        "animClass": "anim-lunge",
        "gif": "https://upload.wikimedia.org/wikipedia/commons/1/18/Lunges_1.gif",
        "paso_a_paso": "1. Apoya el empeine trasero sobre una silla o sofá.\n2. Sostén las mancuernas de 5 kg con brazos relajados a los lados.\n3. Desciende flexionando la rodilla delantera hasta 90º en 3 segundos.\n4. Empuja fuertemente con el talón delantero para retornar a la posición inicial."
    },
    {
        "id": "ex_02",
        "nombre": "Sentadilla Goblet con Mancuerna de 5 kg",
        "target_muscle": "Cuádriceps y Glúteo Mayor",
        "grupo": "Piernas",
        "equipamiento": "Mancuernas de 5 kg",
        "dificultad": "Intermedio",
        "tempo": "3s Bajada • 1s Pausa • 1s Subida",
        "animClass": "anim-squat",
        "gif": "https://upload.wikimedia.org/wikipedia/commons/8/82/Squats.gif",
        "paso_a_paso": "1. Sostén la pesita de 5 kg pegada al pecho con ambas manos.\n2. Coloca los pies al ancho de hombros, puntas ligeramente hacia afuera.\n3. Inicia la bajada llevando la cadera atrás y abajo manteniendo el torso erguido.\n4. Mantén la presión sobre los talones y sube apretando glúteos."
    },
    {
        "id": "ex_03",
        "nombre": "Peso Muerto Rumano a Una Pierna (5 kg)",
        "target_muscle": "Isquiotibiales y Glúteo Medio",
        "grupo": "Piernas",
        "equipamiento": "Mancuernas de 5 kg",
        "dificultad": "Exigente",
        "tempo": "3s Bajar • 1s Apretar Glúteo",
        "animClass": "anim-squat",
        "gif": "https://upload.wikimedia.org/wikipedia/commons/a/a2/Barbell_Deadlift.gif",
        "paso_a_paso": "1. Mantén una pierna apoyada con ligera flexión de rodilla.\n2. Lleva la otra pierna recta hacia atrás mientras inclinas el torso adelante.\n3. Sostén la pesa de 5kg rozando la espinilla hasta sentir la tensión en el isquio.\n4. Vuelve a la vertical contrayendo fuertemente el glúteo."
    },
    {
        "id": "ex_04",
        "nombre": "Hip Thrust con Banda de Resistencia",
        "target_muscle": "Glúteo Mayor y Core",
        "grupo": "Glúteos",
        "equipamiento": "Banda de resistencia",
        "dificultad": "Intermedio",
        "tempo": "2s Subida • 2s Pausa Arriba",
        "animClass": "anim-squat",
        "gif": "https://upload.wikimedia.org/wikipedia/commons/8/82/Squats.gif",
        "paso_a_paso": "1. Apoya las escápulas sobre el borde de una silla o sofá.\n2. Coloca la banda elástica justo sobre tus rodillas y pies apoyados firmes.\n3. Desciende la cadera y empuja explosivamente hacia el techo.\n4. Aprieta intensamente los glúteos 2 segundos en el punto más alto."
    },
    {
        "id": "ex_05",
        "nombre": "Press Militar de Hombros con Banda / 5kg",
        "target_muscle": "Deltoides y Tríceps",
        "grupo": "Hombros",
        "equipamiento": "Cintas / Mancuernas 5 kg",
        "dificultad": "Intermedio",
        "tempo": "1s Empuje • 3s Bajada Controlada",
        "animClass": "anim-press",
        "gif": "https://upload.wikimedia.org/wikipedia/commons/9/91/Shoulder_press.gif",
        "paso_a_paso": "1. De pie, pisa la cinta o sostiene las mancuernas a la altura de los hombros.\n2. Contrae el abdomen y los glúteos para bloquear la zona lumbar.\n3. Empuja verticalmente hacia arriba hasta extender los brazos.\n4. Baja de forma lenta y pausada sintiendo el trabajo en los hombros."
    },
    {
        "id": "ex_06",
        "nombre": "Remo Unilateral con Mancuerna de 5 kg",
        "target_muscle": "Dorsal Ancho y Escápulas",
        "grupo": "Espalda",
        "equipamiento": "Mancuernas de 5 kg",
        "dificultad": "Intermedio",
        "tempo": "1s Tirar • 1s Apretar Escápula",
        "animClass": "anim-row",
        "gif": "https://upload.wikimedia.org/wikipedia/commons/a/a0/Dumbbell_Row.gif",
        "paso_a_paso": "1. Inclina el torso adelante apoyando una mano sobre una mesa o rodilla.\n2. Sostén la mancuerna de 5 kg con el brazo extendido.\n3. Tracciona el codo rozando las costillas dirigiéndolo hacia la cadera.\n4. Aprieta la escápula atrás 1 segundo antes de descender."
    },
    {
        "id": "ex_07",
        "nombre": "Plancha Isométrica con Toque de Hombros",
        "target_muscle": "Abdomen, Transverso y Deltoides",
        "grupo": "Core",
        "equipamiento": "Peso corporal",
        "dificultad": "Intermedio",
        "tempo": "Tensión Isométrica 45-60s",
        "animClass": "anim-plank",
        "gif": "https://upload.wikimedia.org/wikipedia/commons/a/a6/Plank.gif",
        "paso_a_paso": "1. Colócate en posición de plancha alta sobre palmas y puntas de pies.\n2. Mantén la alineación perfecta de tobillos, pelvis y cabeza.\n3. Toca alternativamente con cada mano el hombro contrario sin oscilar la cadera.\n4. Mantén la respiración fluida y abdomen en máxima tensión."
    }
]

@app.get("/api/ejercicios-catalogo", dependencies=[Depends(require_owner_session)])
async def get_ejercicios_catalogo_endpoint():
    """
    Returns the complete Gym Exercise Catalog structured after Kaggle Gym Exercise Dataset.
    """
    return {"status": "ok", "ejercicios": GYM_EXERCISE_CATALOG}

@app.get("/api/rapidapi-exercises/{muscle}", dependencies=[Depends(require_owner_session)])
async def get_rapidapi_exercises(muscle: str):
    """
    Proxy endpoint to fetch exercise data directly from Gym and Home Exercises RapidAPI.
    Supports muscle groups: adductor, quadriceps, glutes, hamstrings, shoulders, back, chest, abs.
    Falls back gracefully to local catalog if unsubscribed or offline.
    """
    rapid_key = os.getenv("RAPIDAPI_KEY", "")
    rapid_host = os.getenv("RAPIDAPI_HOST", "gym-and-home-exercises.p.rapidapi.com")

    clean_muscle = muscle.lower().strip()
    url = f"https://{rapid_host}/{clean_muscle}.json"
    headers = {
        "x-rapidapi-host": rapid_host,
        "x-rapidapi-key": rapid_key
    }

    try:
        async with httpx.AsyncClient() as client:
            res = await client.get(url, headers=headers, timeout=5.0)
            if res.status_code == 200:
                data = res.json()
                return {"status": "ok", "source": "RapidAPI", "muscle": muscle, "data": data}
            else:
                print(f"[RapidAPI Proxy] Status {res.status_code}: {res.text[:150]}")
    except Exception as e:
        print(f"[RapidAPI Proxy Exception]: {e}")

    # Seamless fallback to Kaggle Catalog filtered by muscle group
    filtered = [ex for ex in GYM_EXERCISE_CATALOG if clean_muscle in ex["target_muscle"].lower() or clean_muscle in ex["grupo"].lower()]
    if not filtered:
        filtered = GYM_EXERCISE_CATALOG

    return {
        "status": "ok",
        "source": "LocalKaggleCatalog",
        "muscle": muscle,
        "data": filtered
    }

@app.get("/api/musclewiki/ejercicios", dependencies=[Depends(require_owner_session)])
@app.get("/api/musclewiki/{category}", dependencies=[Depends(require_owner_session)])
async def get_musclewiki_exercises(category: str = "all", categoria: str = None, lang: str = "es-es"):
    """
    Official MuscleWiki REST API Proxy & Exercise Library Endpoint.
    Handles both query param `categoria` and path param `category`.
    Returns full Kaggle/MuscleWiki catalog filtered by category or muscle.
    """
    cat_query = categoria or category or "all"
    clean_cat = cat_query.lower().strip()

    mw_key = os.getenv("MUSCLEWIKI_API_KEY", "")
    url = "https://api.musclewiki.com/exercises"
    headers = {"X-API-Key": mw_key}
    params = {"limit": 20, "lang": lang}
    if clean_cat not in ["all", "todos", "ejercicios"]:
        params["category"] = clean_cat

    try:
        print(f"[MuscleWiki Attempt] Connecting to {url} with key {mw_key[:6]}... category={clean_cat}")
        async with httpx.AsyncClient() as client:
            res = await client.get(url, headers=headers, params=params, timeout=5.0)
            print(f"[MuscleWiki Response] HTTP Status: {res.status_code}")
            if res.status_code == 200:
                data = res.json()
                exercises_list = data.get("results", data) if isinstance(data, dict) else data
                print(f"[MuscleWiki Live SUCCESS] Fetched {len(exercises_list)} exercises live from MuscleWiki API.")
                return {
                    "status": "ok",
                    "source": "MuscleWikiAPI",
                    "categoria": clean_cat,
                    "count": len(exercises_list),
                    "ejercicios": exercises_list,
                    "data": exercises_list
                }
            else:
                print(f"[MuscleWiki Blocked/Restricted] Status {res.status_code}: {res.text[:150]}")
    except Exception as e:
        print(f"[MuscleWiki Proxy Exception]: {e}")


    # Fallback to local GYM_EXERCISE_CATALOG
    if clean_cat in ["all", "todos", "ejercicios"]:
        filtered = GYM_EXERCISE_CATALOG
    else:
        filtered = [ex for ex in GYM_EXERCISE_CATALOG if clean_cat in ex["target_muscle"].lower() or clean_cat in ex["grupo"].lower() or clean_cat in ex["equipamiento"].lower()]
        if not filtered:
            filtered = GYM_EXERCISE_CATALOG

    return {
        "status": "ok",
        "source": "LocalKaggleCatalog",
        "categoria": clean_cat,
        "count": len(filtered),
        "ejercicios": filtered,
        "data": filtered
    }

@app.get("/api/yoga-poses", dependencies=[Depends(require_owner_session)])
async def get_yoga_poses():
    """
    Yoga API Proxy Endpoint.
    Proxies alexcumplido/yoga-api (Render Hosted version).
    Falls back to a solid local database of 5 essential yoga poses if offline/slow.
    """
    url = "https://yoga-api-nzy4.onrender.com/v1/poses"
    try:
        async with httpx.AsyncClient() as client:
            res = await client.get(url, timeout=5.0)
            if res.status_code == 200:
                data = res.json()
                return {"status": "ok", "source": "YogaAPI", "poses": data}
            else:
                print(f"[Yoga API Proxy] Status {res.status_code}: {res.text[:150]}")
    except Exception as e:
        print(f"[Yoga API Proxy Exception]: {e}")

    fallback_poses = [
        {
            "id": 41,
            "english_name": "Tree",
            "sanskrit_name": "Vksana",
            "translation_name": "vrksa = tree, asana = pose",
            "pose_description": "Balance on one leg, placing the sole of the opposite foot on your inner thigh. Bring hands together in front of your chest.",
            "pose_benefits": "Improves balance, focus, and strengthens ankle and leg muscles.",
            "url_svg": "https://upload.wikimedia.org/wikipedia/commons/3/3b/Vrkshasana.svg"
        },
        {
            "id": 15,
            "english_name": "Downward-Facing Dog",
            "sanskrit_name": "Parivtta Adho Mukha vnsana",
            "translation_name": "adho = downward, mukha = face, svana = dog, asana = pose",
            "pose_description": "On all fours, lift hips back and up to form an inverted V shape. Keep heels reaching down.",
            "pose_benefits": "Stretches shoulders, hamstrings, calves, and hands. Energizes the body.",
            "url_svg": "https://upload.wikimedia.org/wikipedia/commons/7/71/Adho_Mukha_Svanasana.svg"
        },
        {
            "id": 44,
            "english_name": "Warrior One",
            "sanskrit_name": "Vrabhadrsana I",
            "translation_name": "virabhadra = warrior, asana = pose",
            "pose_description": "Step one foot back, bend front knee to 90 degrees, and raise arms straight overhead.",
            "pose_benefits": "Strengthens shoulders, arms, legs, and back. Opens hips and chest.",
            "url_svg": "https://upload.wikimedia.org/wikipedia/commons/7/7a/Warrior_Pose_I.svg"
        },
        {
            "id": 10,
            "english_name": "Child's Pose",
            "sanskrit_name": "Balsana",
            "translation_name": "bala = child, asana = pose",
            "pose_description": "Kneel, sit back on your heels, fold forward, and rest your forehead on the floor with arms extended.",
            "pose_benefits": "Gently stretches hips, thighs, and ankles. Calms the mind and relieves fatigue.",
            "url_svg": "https://upload.wikimedia.org/wikipedia/commons/0/0a/Balasana_Yoga-Pose.svg"
        },
        {
            "id": 35,
            "english_name": "Sphinx",
            "sanskrit_name": "Slamba Bhujagsana",
            "translation_name": "salamba = supported, bhujanga = cobra, asana = pose",
            "pose_description": "Lie prone, place elbows under shoulders, forearms on the floor, and lift chest up gently.",
            "pose_benefits": "Strengthens spine, stretches chest, shoulders, and abdomen. Calms nervous system.",
            "url_svg": "https://upload.wikimedia.org/wikipedia/commons/b/b3/Bhujangasana_Yoga-Pose.svg"
        },
        {
            "id": 11,
            "english_name": "Corpse",
            "sanskrit_name": "avsana",
            "translation_name": "shava = corpse, asana = pose",
            "pose_description": "Lie flat on your back, legs spread slightly, arms relaxed at your sides with palms facing up. Focus on your breathing.",
            "pose_benefits": "Calms the brain, helps relieve stress and mild depression. Relaxes the body.",
            "url_svg": "https://upload.wikimedia.org/wikipedia/commons/6/6d/Savasana_Yoga-Pose.svg"
        }
    ]


    return {"status": "ok", "source": "OfflineFallback", "poses": fallback_poses}






@app.get("/historial-actividades", dependencies=[Depends(require_owner_session)])
async def get_historial_actividades_endpoint():
    """
    Returns real activity history from Intervals.icu immediately for display on Metrics tab.
    Falls back to local DB history if Intervals.icu API is not configured or returns empty.
    """
    history = await get_intervals_history()
    if history:
        return {"status": "ok", "historial": history}
        
    local_history = []
    for item in db.get("historial_entrenamientos", []):
        if item.get("completado"):
            local_history.append({
                "tipo": item.get("tipo", "Fuerza"),
                "raw_tipo": item.get("tipo", "Fuerza"),
                "nombre": f"Sesión de {item.get('tipo', 'Fuerza')}",
                "fecha": item.get("fecha", "Ayer"),
                "duracion_minutos": item.get("duracion_minutos", 42.0),
                "frecuencia_cardiaca_media": item.get("frecuencia_cardiaca_media"),
                "calorias_activas": item.get("calorias_activas"),
                "distancia_km": item.get("distancia_km"),
                "descripcion": "Registrado en el dispositivo"
            })
            
    return {"status": "ok", "historial": local_history}
async def generate_gemini_content_with_retry(client, contents, system_instruction, response_schema, temperature=0.7):

    """
    Calls Gemini API with automatic retry and model fallback on 503 UNAVAILABLE or 429 RESOURCE_EXHAUSTED.
    """
    import asyncio
    models_to_try = ["gemini-2.5-flash", "gemini-2.0-flash"]
    last_exception = None

    for model_name in models_to_try:
        for attempt in range(2):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        response_mime_type="application/json",
                        response_schema=response_schema,
                        temperature=temperature,
                    )
                )
                return json.loads(response.text)
            except Exception as e:
                last_exception = e
                print(f"[Gemini Retry] Model {model_name} attempt {attempt+1} failed: {e}")
                await asyncio.sleep(1.0)
    
    raise last_exception


async def generar_analisis_plan_b(real_history: List[dict], db: dict, wko5_data: Optional[dict] = None) -> dict:
    """
    Autonomous Athletic Diagnostic & Recommendation Engine (Plan B).
    Evaluates Verónica's real Intervals.icu history and WKO5 metrics according to sports science directives.
    """
    from datetime import datetime, date, timedelta

    if wko5_data is None:
        wko5_data = await get_wko5_metrics()

    estado_atleta = await calcular_estado_atleta()

    today_date = datetime.now().date()
    weekday = today_date.weekday()  # 0 = Monday, 1 = Tuesday, ..., 6 = Sunday
    weekday_names = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
    
    if not real_history:
        real_history = []
        for item in db.get("historial_entrenamientos", []):
            if item.get("completado"):
                f = item.get("fecha", "")
                if f == "Hoy":
                    f = date.today().isoformat()
                elif f == "Ayer":
                    f = (date.today() - timedelta(days=1)).isoformat()
                
                real_history.append({
                    "tipo": item.get("tipo", "Fuerza"),
                    "raw_tipo": item.get("tipo", "Fuerza"),
                    "nombre": f"Sesión de {item.get('tipo', 'Fuerza')}",
                    "fecha": f,
                    "duracion_minutos": item.get("duracion_minutos", 45.0),
                    "frecuencia_cardiaca_media": item.get("frecuencia_cardiaca_media"),
                    "calorias_activas": item.get("calorias_activas"),
                    "distancia_km": item.get("distancia_km"),
                    "esfuerzo_subjetivo": item.get("esfuerzo_subjetivo")
                })

    sports_history = [
        act for act in real_history 
        if act.get("tipo") in ["Fuerza", "Carrera", "Yoga"] or act.get("raw_tipo") in ["Run", "WeightTraining", "Yoga"]
    ]

    ultimo_detalles = None
    last_type = estado_atleta["ultimo_entreno"]
    days_inactive = estado_atleta["dias_sin_entrenar"]
    last_effort = ""
    last_hr = 0
    
    fuerza_count_7d = 0
    carrera_count_7d = 0
    yoga_count_7d = 0
    has_quality_run_7d = False

    history_to_eval = sports_history if sports_history else real_history

    if history_to_eval:
        sorted_history = sorted(history_to_eval, key=lambda x: x["fecha"], reverse=True)
        ultimo_detalles = sorted_history[0]
        last_type = ultimo_detalles.get("tipo", last_type)
        last_effort = (ultimo_detalles.get("esfuerzo_subjetivo") or "").lower()
        last_hr = ultimo_detalles.get("frecuencia_cardiaca_media") or 0
        
        monday_date = today_date - timedelta(days=weekday)
        monday_str = monday_date.strftime("%Y-%m-%d")
        
        try:
            last_date = datetime.strptime(ultimo_detalles["fecha"], "%Y-%m-%d").date()
            diff_days = (today_date - last_date).days
            days_inactive = max(0, diff_days)
        except Exception:
            pass

        # Sync in-memory db so local debugging reflects real history
        db["ultimo_entreno"]   = last_type
        db["siguiente_bloque"] = "Carrera" if last_type == "Fuerza" else "Fuerza"
        db["dias_sin_entrenar"] = days_inactive

        for act in sorted_history:
            act_date_str = act.get("fecha", "")
            if act_date_str >= monday_str:
                t = act.get("tipo", "")
                if t == "Fuerza":
                    fuerza_count_7d += 1
                elif t == "Carrera":
                    carrera_count_7d += 1
                    name_lower = (act.get("nombre") or "").lower()
                    if any(q in name_lower for q in ["fartlek", "interval", "serie", "velocidad", "calidad"]):
                        has_quality_run_7d = True
                elif t == "Yoga":
                    yoga_count_7d += 1

    # WKO5 Banister Telemetry
    tsb_val = wko5_data.get("tsb_forma")
    ctl_val = wko5_data.get("ctl_fitness")
    atl_val = wko5_data.get("atl_fatiga")

    # ── Intelligent Decision Tree for Aarón (43a, 1.83m, 93kg) ──
    rec_tipo = "Fuerza"
    razon = ""
    explicacion_semanal = f"Esta semana (Lunes-Domingo): {fuerza_count_7d}/3 Fuerza • {carrera_count_7d}/2 Carrera."

    # WKO5 High Fatigue Rule Override (TSB < -15)
    if tsb_val is not None and tsb_val < -15.0 and days_inactive <= 1:
        rec_tipo = "Descanso"
        razon = f"¡Hola Aarón! Según la telemetría (TSB = {tsb_val}, Fatiga ATL = {atl_val}), tus reservas de recuperación están comprometidas. Hoy toca descanso activo y asimilación para proteger tus articulaciones."

    # CASE 1: Trained TODAY (days_inactive == 0)
    elif days_inactive == 0:
        rec_tipo = "Descanso"
        if last_type == "Carrera":
            razon = "¡Objetivo cumplido hoy, Aarón! Ya has completado tu entrenamiento de Carrera. Para evitar sobrecargas articulares y asimilar el estímulo, el resto del día es de reposo y asimilación."
        elif last_type == "Fuerza":
            razon = "¡Excelente sesión hoy, Aarón! Tu bloque de Fuerza ya está completado. Toca reposo y nutrición para que la musculatura repare y supercompense."
        else:
            razon = "¡Buen entrenamiento hoy, Aarón! Tu cuerpo está en fase de asimilación física. Disfruta del descanso."

    # CASE 2: High Subjective Fatigue or High HR from last workout
    elif last_effort == "agotador" or (last_hr > 170 and days_inactive <= 1):
        rec_tipo = "Descanso"
        razon = "¡Hola Aarón! Detectamos que tu última sesión requirió un esfuerzo muy exigente (FC alta / esfuerzo máximo). Para evitar sobrecargas articulares y favorecer la supercompensación muscular, hoy te prescribo descanso o movilidad muy suave."

    # CASE 3: Trained YESTERDAY (days_inactive == 1)
    elif days_inactive == 1:
        if last_type == "Fuerza":
            rec_tipo = "Carrera"
            razon = "¡Hola Aarón! Tras el bloque de Fuerza de ayer, hoy alternamos con Carrera estilo Runna (Zona 2 o intervalos controlados según tu historial) para potenciar tu base aeróbica."
        elif last_type == "Carrera":
            rec_tipo = "Fuerza"
            razon = "¡Hola Aarón! Tras la sesión de Carrera de ayer, hoy cambiamos el estímulo hacia Fuerza estilo Strava con tus mancuernas de 5 kg y cintas elásticas para mantener densidad muscular y control articular."
        else: # Other activity (e.g. Ciclismo) yesterday
            if fuerza_count_7d <= carrera_count_7d:
                rec_tipo = "Fuerza"
                razon = "¡Hola Aarón! Tras tu sesión de ayer, hoy toca equilibrar con Fuerza estilo Strava de 45 minutos."
            else:
                rec_tipo = "Carrera"
                razon = "¡Hola Aarón! Tras tu sesión de ayer, hoy prescribimos un bloque de Carrera Aeróbica en Zona 2 guiado estilo Runna."

    # CASE 4: Inactive 2 or more days (days_inactive >= 2)
    else:
        if fuerza_count_7d < carrera_count_7d:
            rec_tipo = "Fuerza"
            razon = f"¡Hola Aarón! Llevas {days_inactive} días de reposo y esta semana necesitas compensar la carga de Fuerza. Hoy te prescribimos un entrenamiento de Fuerza estilo Strava (45-55 min) con pesas de 5 kg y cintas."
        elif carrera_count_7d < fuerza_count_7d:
            rec_tipo = "Carrera"
            razon = f"¡Hola Aarón! Llevas {days_inactive} días sin entrenar. Para reactivar tu sistema cardiovascular sin impacto excesivo, hoy te recomiendo Carrera Aeróbica en Zona 2."
        else:
            # Counts are tied -> Day-of-Week Schedule Rotation!
            if weekday in [0, 2, 4]:  # Mon, Wed, Fri
                rec_tipo = "Fuerza"
                razon = f"¡Hola Aarón! Feliz {weekday_names[weekday]}. Para mantener la masa muscular y el tono físico, hoy te recomendamos una sesión de Fuerza estilo Strava con pesas de 5 kg y cintas elásticas."
            elif weekday in [1, 3, 5]:  # Tue, Thu, Sat
                rec_tipo = "Carrera"
                razon = f"¡Hola Aarón! Feliz {weekday_names[weekday]}. Hoy toca trabajo cardiovascular: Carrera estructurada guiada estilo Runna."
            else:  # Sunday (6)
                rec_tipo = "Descanso"
                razon = "¡Hola Aarón! Es domingo, día de descarga articular y recuperación para empezar la semana al 100%."

    # Calculate dynamic readiness/load score (0-100%) incorporating WKO5 TSB Form
    weekly_total = fuerza_count_7d + carrera_count_7d + yoga_count_7d
    adherence_points = min(40.0, (weekly_total / 4.0) * 40.0)  # target is 4 workouts/wk

    recovery_points = 40.0
    if days_inactive == 0:
        recovery_points = 30.0
    elif days_inactive == 1:
        recovery_points = 40.0  # 1 day rest is optimal
    elif days_inactive == 2:
        recovery_points = 35.0
    elif days_inactive >= 3:
        recovery_points = max(15.0, 40.0 - (days_inactive - 2) * 5.0)

    # WKO5 TSB Form Adjustment on Readiness Score
    if tsb_val != 0.0 or ctl_val != 0.0:
        if tsb_val < -15.0:
            recovery_points = max(5.0, recovery_points - 18.0)
        elif -10.0 <= tsb_val <= 5.0:
            recovery_points = min(40.0, recovery_points + 5.0)
        elif tsb_val > 10.0:
            recovery_points = min(35.0, recovery_points)

    if last_effort == "agotador":
        recovery_points = max(10.0, recovery_points - 15.0)
    elif last_effort == "moderado":
        recovery_points = max(10.0, recovery_points - 5.0)

    balance_points = 20.0
    # Evaluate balance using actual real sports history first, falling back to db
    recent_sports = [x.get("tipo") for x in history_to_eval if x.get("tipo") in ["Fuerza", "Carrera", "Yoga"]][:3]
    if not recent_sports:
        recent_sports = [x.get("tipo") for x in reversed(db.get("historial_entrenamientos", [])) if x.get("completado")][:3]
    if len(recent_sports) >= 2 and len(set(recent_sports)) == 1:
        balance_points = 10.0

    readiness_score = int(adherence_points + recovery_points + balance_points)
    readiness_score = max(20, min(100, readiness_score))

    return {
        "recomendacion": rec_tipo,
        "razon": razon,
        "explicacion_semanal": explicacion_semanal,
        "ultimo_entreno_detalles": ultimo_detalles,
        "historial_real": real_history,
        "readiness_score": readiness_score,
        "wko5_metrics": wko5_data
    }


@app.get("/ejercicio-detalle/{exercise_id}", dependencies=[Depends(require_owner_session)])
async def get_ejercicio_detalle(exercise_id: str):
    """
    Returns full ExerciseDB detail for a given exerciseId:
    videoUrl, imageUrls, instructions, exerciseTips, variations, targetMuscles.
    Results are cached in memory to avoid redundant API calls.
    """
    try:
        detail = await _edb_fetch_exercise_detail(exercise_id)
        if detail:
            return {"status": "ok", "data": detail}
        return {"status": "error", "msg": "Ejercicio no encontrado en ExerciseDB."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/ejercicio-detalle/bodyparts", dependencies=[Depends(require_owner_session)])
async def get_ejercicio_bodyparts():
    """Returns the ExerciseDB body-part catalog with image URLs."""
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.get(f"{EXERCISEDB_BASE}/bodyparts", headers=EXERCISEDB_HEADERS)
            if r.status_code == 200:
                return r.json()
        return {"success": False, "data": []}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/recomendacion-hoy", dependencies=[Depends(require_owner_session)])
async def get_recomendacion_hoy():
    """
    Generates today's personalized recommendation for Aarón (43, 1.83m, 93kg)
    evaluating his actual activity history from Garmin Connect / Intervals.icu via Gemini AI or Plan B engine.
    """
    global cached_recommendation_data
    from datetime import date, datetime
    today_str = date.today().isoformat()
    if cached_recommendation_data["date"] == today_str and cached_recommendation_data["data"] is not None:
        print("[Cache Server] Returning cached recommendation for today.")
        return cached_recommendation_data["data"]

    try:
        real_history = await get_intervals_history()
        wko5_data = await get_wko5_metrics()
        estado_atleta = await calcular_estado_atleta()
        rec_data = await generar_analisis_plan_b(real_history, db, wko5_data=wko5_data)
        wiki_context = get_wiki_context()
        garmin_wellness = database.get_daily_wellness(today_str) or {}
        if not garmin_wellness:
            recent_w = database.get_daily_wellness_range(limit=3)
            if recent_w:
                garmin_wellness = recent_w[-1]

        # Try Gemini AI if API key is available
        api_key = os.getenv("GEMINI_API_KEY")
        if api_key:
            try:
                client = genai.Client(api_key=api_key)
                weekday_names = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
                weekday_str = weekday_names[datetime.now().weekday()]
                
                system_instruction = (
                    "Eres el Coach IA de **AaronFit**, entrenador personal de **Aarón** (43 años, 1.83m, 93kg, mancuernas de 5 kg y cintas elásticas).\n"
                    "Tu misión es analizar sus últimos entrenamientos reales de Garmin/Strava y explicarle la recomendación de hoy basándote en su estado fisiológico.\n"
                    f"{wiki_context}\n\n"
                    "TELEMETRÍA FISIOLÓGICA:\n"
                    f"- CTL (Fitness): {wko5_data.get('ctl_fitness')}\n"
                    f"- ATL (Fatiga): {wko5_data.get('atl_fatiga')}\n"
                    f"- TSB (Forma): {wko5_data.get('tsb_forma')}\n"
                    f"- Garmin Wellness hoy: {json.dumps(garmin_wellness, ensure_ascii=False)}\n\n"
                    "REGLA DE COHERENCIA ATLÉTICA:\n"
                    f"El motor de prescripción deportiva ha determinado que hoy le corresponde: '{rec_data['recomendacion']}'.\n"
                    f"Razón técnica: {rec_data['razon']}.\n"
                    "Mantén dicha disciplina ('recomendacion': '" + rec_data['recomendacion'] + "') para evitar contradicciones o cambios erráticos entre refrescos, "
                    "y redacta una razón ('razon') motivadora, técnica y profesional, dirigida a Aarón.\n"
                    "Devuelve también 'explicacion_semanal' resumiendo el volumen semanal."
                )
                
                last_type = estado_atleta["ultimo_entreno"]
                prompt = f"""
                Hoy es {weekday_str} ({today_str}).
                Días sin entrenar: {estado_atleta['dias_sin_entrenar']}.
                Último entrenamiento deportivo completado: {last_type}.
                Métricas WKO5: CTL={wko5_data.get('ctl_fitness')}, ATL={wko5_data.get('atl_fatiga')}, TSB={wko5_data.get('tsb_forma')}.
                Balance semanal: {rec_data.get('explicacion_semanal', '')}.
                
                Prescribe '{rec_data['recomendacion']}' y genera una razón inspiradora y cercana que tome en cuenta su evolución física.
                """
                
                ai_rec = await generate_gemini_content_with_retry(
                    client=client,
                    contents=prompt,
                    system_instruction=system_instruction,
                    response_schema=GeminiRecomendacionResponse,
                    temperature=0.3
                )
                if ai_rec and isinstance(ai_rec, dict) and ai_rec.get("recomendacion"):
                    rec_data["recomendacion"] = ai_rec["recomendacion"]
                    rec_data["razon"] = ai_rec["razon"]
                    if ai_rec.get("explicacion_semanal"):
                        rec_data["explicacion_semanal"] = ai_rec["explicacion_semanal"]
            except Exception as gem_err:
                print("Gemini recommendation fallback to Plan B:", gem_err)
        
        cached_recommendation_data["date"] = today_str
        cached_recommendation_data["data"] = rec_data
        return rec_data
    except Exception as e:
        print("Error in recommendation engine:", e)
        return await generar_analisis_plan_b([], db)


@app.post("/generar-entrenamiento", dependencies=[Depends(require_owner_session)])
async def post_generar_entrenamiento(payload: GenerarEntrenamientoPayload):
    """
    Generates a detailed workout routine (exercises for Strength, or phases for Running)
    adapted in volume and intensity based on Garmin/Strava history, WKO5 metrics, or modo_rescate for Aarón.
    """
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        mock_res = await generar_rutina_mock(payload.tipo, "Modo local offline.", modo_rescate=payload.modo_rescate)
        garmin_push = garmin_client.send_workout_to_garmin_watch(mock_res)
        mock_res["enviado_al_reloj"] = garmin_push.get("status") == "sent"
        mock_res["garmin_sync_status"] = garmin_push.get("status")
        mock_res["garmin_sync_msg"] = garmin_push.get("message")
        return mock_res
        
    try:
        real_history = await get_intervals_history()
        wko5_data = await get_wko5_metrics()
        estado_atleta = await calcular_estado_atleta()
        wiki_context = get_wiki_context()
        client = genai.Client(api_key=api_key)
        
        ctl_val = wko5_data.get("ctl_fitness", 0.0)
        atl_val = wko5_data.get("atl_fatiga", 0.0)
        tsb_val = wko5_data.get("tsb_forma", 0.0)

        system_instruction = (
            "Eres el Coach IA de **AaronFit**, la aplicación de entrenamiento personal exclusiva de **Aarón**, un atleta de 43 años "
            "que mide 1.83 m y pesa 93 kg.\n\n"
            "CONDICIÓN SUPREMA - MODO RESCATE (DÍA GRIS):\n"
            "Si el modo de rescate está activado (modo_rescate == True), IGNORA todas las reglas de intensidad y fatiga. Tu única tarea es generar una sesión ultra-suave y reconfortante de Yoga o Movilidad de máximo 10 minutos (2-3 ejercicios muy fáciles). El mensaje motivacional debe ser comprensivo, validando que lo importante hoy es mantener el hábito sin culpa.\n\n"
            "NUTRICIÓN DE RECUPERACIÓN AUTOMATIZADA POST-ENTRENO:\n"
            "Al final de la explicación del entrenamiento ('explicacion_tipo'), añade siempre un breve consejo de nutrición post-entreno adaptado a su gasto calórico (1.83m / 93kg), priorizando buena hidratación, electrolitos y proteína de calidad para recuperación muscular.\n\n"
            "TELEMETRÍA FISIOLÓGICA MODELO WKO5 (BANISTER):\n"
            f"- Carga Crónica (Fitness / CTL): {ctl_val}\n"
            f"- Carga Aguda (Fatiga / ATL): {atl_val}\n"
            f"- Equilibrio de Estrés (Forma / TSB): {tsb_val}\n\n"
            "DIRECTRICES DE PRESCRIPCIÓN FISIOLÓGICA SEGÚN TSB:\n"
            "1. Si TSB < -15 (Fatiga alta): Forzar sesión regenerativa obligatoria (Rodamiento Suave Z2 de 35 min o Yoga/Movilidad) para reducir riesgo de sobreentrenamiento/lesión articular.\n"
            "2. Si -10 <= TSB <= +5 (Zona óptima de asimilación): Autorizar sesiones exigentes de Fuerza estilo Strava o Intervalos/Calidad de Carrera estilo Runna.\n"
            "3. Si TSB > +10 (Desentrenamiento/frescura extrema): Incrementar el volumen e intensidad de la sesión para volver a estimular la subida del CTL (Fitness).\n\n"
            f"Tu tarea hoy es generar la sesión detallada para el tipo seleccionado: '{payload.tipo}'.\n\n"
            "INSTRUCCIONES DE MATERIALES Y ENFOQUE DE FUERZA (SISTEMA STRAVA STRENGTH):\n"
            "Aarón dispone de **bandas de resistencia (cintas elásticas)** y **mancuernas de 5 kg (pesas de 5 kg)**.\n"
            "Los entrenamientos de fuerza deben combinar empujes, tracciones, tren inferior y core, estructurados para registrarse con el Logger Strava (series, reps y peso).\n\n"
            "INSTRUCCIONES DE ESTRUCTURA Y VOLUMEN:\n"
            "Dirígete a él por su nombre ('Aarón') en las explicaciones y adaptaciones.\n"
            "1. Si el tipo es 'Fuerza':\n"
            "   - REGLA DE VARIEDAD Y DIVERSIFICACIÓN: NUNCA repitas la misma rutina o combinación exacta que la última sesión. Alterna entre enfoques de fuerza (Enfoque A: Predominio de cadera y glúteo con Peso muerto rumano unilateral y Hip thrust; Enfoque B: Cuádriceps y empujes con Sentadilla tempo y Press militar; Enfoque C: Tracciones y unilaterales con Zancadas y Remos con cinta).\n"
            "   - Genera una rutina intensa de 45 a 55 minutos de duración.\n"
            "   - Diseña entre 5 y 6 ejercicios exigentes, especificando 4 o 5 series de 15-22 repeticiones (el rango de repeticiones debe ser alto y con tempo controlado dada la carga de 5 kg y cintas).\n"
            "   - Incluye siempre un ejercicio de core estático o dinámico por tiempo (ej. Plancha isométrica, Bicho muerto, o Escaladores de 45-60 segundos).\n"
            "   - Rellena obligatoriamente una 'descripcion' corta y clara sobre la ejecución para cada ejercicio detallando el tempo (ej: 'bajada en 3 segundos') y el uso de las cintas o pesas de 5 kg.\n\n"
            "2. Si el tipo es 'Carrera':\n"
            "   - REGLA DE ORO DE CARRERA (PROTECCIÓN ARTICULAR 93KG): Se permiten hasta DOS (2) sesiones de calidad a la semana (últimos 7 días). Analiza el historial: si ya figuran DOS sesiones intensas en los últimos 7 días, DEBES generar obligatoriamente un Rodamiento Suave en Zona 2. Si hay menos de dos, diseña una sesión estructurada estilo Runna (Calentamiento, Intervalos/Fartlek/Tempo con fases claras y Enfriamiento).\n\n"
            "3. Si el tipo es 'Yoga':\n"
            "   - Genera una sesión de yoga y movilidad consciente de 20-30 minutos de duración.\n"
            "   - Selecciona entre 5 y 6 asanas/posturas de yoga fluidas (ej. Tadasana, Balasana, Adho Mukha Svanasana, Bhujangasana, Virabhadrasana).\n"
            "   - Define series (generalmente 1 o 2) y repeticiones expresadas en tiempo de mantenimiento estático (ej. '3 minutos' o '1 minuto por lado').\n"
            "   - Rellena una descripción detallando cómo respirar y mantener la alineación corporal durante la asana.\n\n"
            "INSTRUCCIÓN DE ADAPTACIÓN INTELIGENTE:\n"
            "Dosifica las cargas (menos series o ritmos más lentos) si el historial o WKO5 revela TSB < -15 o fatiga acumulada. De lo contrario, genera una sesión altamente retadora.\n\n"
            "Devuelve un JSON strictly compatible con RutinaResponse."
        )

        historial_str = ""
        if real_history:
            historial_str = "Historial de entrenamientos reales (últimos 10 días de Intervals.icu):\n"
            for log in real_history:
                dist_str = f", Distancia: {log['distancia_km']} km" if log['distancia_km'] else ""
                fc_str = f", FC Media: {log['frecuencia_cardiaca_media']} ppm" if log['frecuencia_cardiaca_media'] else ""
                historial_str += f"- Fecha {log['fecha']}: {log['tipo']} ({log['nombre']}). Duración: {log['duracion_minutos']} min{dist_str}{fc_str}\n"
        else:
            historial_str = "No hay historial reciente."

        prompt = f"""
        Tipo de entrenamiento solicitado: {payload.tipo}.
        Modo de rescate (Día Gris) activado: {payload.modo_rescate}.
        Días sin entrenar: {estado_atleta['dias_sin_entrenar']}.
        Último entrenamiento completado: {estado_atleta['ultimo_entreno']}.
        Telemetría WKO5 actual: Carga Crónica CTL (Fitness) = {ctl_val}, Carga Aguda ATL (Fatiga) = {atl_val}, Equilibrio de Estrés TSB (Forma) = {tsb_val}.
        {historial_str}

        {wiki_context}
        
        Genera la sesión adaptada y detallada de {payload.tipo} para Aarón ajustada a su nivel TSB actual, respetando los aprendizajes y directrices de su Wiki (o la sesión de rescate de 10 min si modo_rescate es True).
        """
        
        workout = await generate_gemini_content_with_retry(
            client=client,
            contents=prompt,
            system_instruction=system_instruction,
            response_schema=RutinaResponse,
            temperature=0.85
        )
        enriched = await enrich_routine_data(workout)
        garmin_push = garmin_client.send_workout_to_garmin_watch(enriched)
        enriched["enviado_al_reloj"] = garmin_push.get("status") == "sent"
        enriched["garmin_sync_status"] = garmin_push.get("status")
        enriched["garmin_sync_msg"] = garmin_push.get("message")
        return enriched
        
    except Exception as e:
        print("Gemini generation error:", e)
        fallback = await generar_rutina_mock(payload.tipo, "Modo de respaldo activo por alta demanda de red.", modo_rescate=payload.modo_rescate)
        garmin_push = garmin_client.send_workout_to_garmin_watch(fallback)
        fallback["enviado_al_reloj"] = garmin_push.get("status") == "sent"
        fallback["garmin_sync_status"] = garmin_push.get("status")
        fallback["garmin_sync_msg"] = garmin_push.get("message")
        return fallback


@app.post("/sincronizar-carrera", dependencies=[Depends(require_owner_session)])
async def post_sincronizar_carrera(payload: SincronizarCarreraPayload):
    """
    Explicitly triggered by the user to sync their generated Carrera workout to Intervals.icu
    so that it flows to Watchletic on the Apple Watch.
    """
    success = await enviar_a_intervals(payload.phases)
    return {
        "status": "ok" if success else "error",
        "msg": "Sincronizado correctamente con Apple Watch (Watchletic)" if success else "No se pudo sincronizar. Verifica las credenciales de Intervals.icu."
    }

def obtener_clima_actual(latitud: float, longitud: float) -> str:
    """
    Obtiene las condiciones climáticas actuales para una ubicación geográfica
    basándose en su latitud y longitud.

    Args:
        latitud: La latitud en grados decimales (ej. 40.4168).
        longitud: La longitud en grados decimales (ej. -3.7038).

    Returns:
        Un resumen que describe si llueve, hace calor extremo (>35°C) o si el clima es ideal para entrenar.
    """
    try:
        url = f"https://api.open-meteo.com/v1/forecast?latitude={latitud}&longitude={longitud}&current_weather=true"
        res = requests.get(url, timeout=5.0)
        if res.status_code == 200:
            data = res.json()
            current = data.get("current_weather", {})
            temp = current.get("temperature", 22.0)
            wcode = current.get("weathercode", 0)
            
            # Extreme heat check (>35 degrees Celsius)
            if temp > 35.0:
                return f"Calor extremo detectado: {temp}°C. Es peligroso correr al aire libre."
            
            # Rain weather codes check (drizzle, rain, snow, showers, thunderstorms)
            rain_codes = {51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82, 95, 96, 99}
            if wcode in rain_codes:
                return f"Lluvia detectada (código de clima {wcode}). El suelo está resbaladizo."
            
            return f"Clima ideal detectado: {temp}°C con código de clima {wcode}. Es seguro entrenar fuera."
        else:
            return "No se pudo obtener el clima (error de respuesta API). Asume clima ideal."
    except Exception as e:
        return f"Excepción al consultar clima: {e}. Asume clima ideal."

def obtener_ruta_visual(categoria: str) -> str:
    """
    Obtiene la ruta local del recurso multimedia (video demostrativo o imagen vectorial SVG)
    asociado a una categoría o postura específica.

    Args:
        categoria: El nombre del ejercicio, postura o grupo muscular (ej. 'sentadilla', 'árbol', 'guerrero').

    Returns:
        La ruta relativa del archivo en el servidor (ej. '/static/videos/sentadilla.mp4').
    """
    catalog = {
        "sentadilla": "/static/videos/sentadilla.mp4",
        "squat": "/static/videos/sentadilla.mp4",
        "arbol": "/static/yoga/arbol.svg",
        "tree": "/static/yoga/arbol.svg",
        "perro": "/static/yoga/perro.svg",
        "downward-dog": "/static/yoga/perro.svg",
        "guerrero": "/static/yoga/guerrero.svg",
        "warrior": "/static/yoga/guerrero.svg",
        "nino": "/static/yoga/nino.svg",
        "child": "/static/yoga/nino.svg",
        "esfinge": "/static/yoga/esfinge.svg",
        "sphinx": "/static/yoga/esfinge.svg",
        "cadaver": "/static/yoga/cadaver.svg",
        "corpse": "/static/yoga/cadaver.svg"
    }
    clean_cat = categoria.lower()
    for key, value in catalog.items():
        if key in clean_cat:
            return value
    return "/static/images/default.png"


# --- Pydantic models for RutinaHoy Response ---
class EjercicioRutina(BaseModel):
    nombre: str
    series: int
    repeticiones: str
    descripcion: str
    ruta_recurso: str

class RutinaHoyResponse(BaseModel):
    tipo_sesion: Literal["Carrera", "Yoga", "Fuerza"]
    mensaje_motivacional: str
    ejercicios: List[EjercicioRutina]


@app.get("/rutina-hoy", dependencies=[Depends(require_owner_session)])
async def get_rutina_hoy(
    lat: Optional[float] = 39.3739,
    lon: Optional[float] = -0.4439,
    city: Optional[str] = "Alcàsser (Valencia) España"
):
    """
    Genera y adapta la rutina para el día de hoy utilizando Function Calling de Gemini.
    Vigila el clima usando open-meteo API y asigna las rutas visuales de los ejercicios.
    Soporta geolocalización dinámica (lat, lon, city) enviada por el frontend del navegador.
    """
    bloque_hoy = "Carrera"
    
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        print("[Rutina Hoy] API Key missing. Returning fallback.")
        return {
            "tipo_sesion": "Carrera",
            "mensaje_motivacional": f"¡Hoy toca rodar en {city}! El clima es ideal, sal a disfrutar del entrenamiento.",
            "ejercicios": [
                {
                    "nombre": "Trote Suave Regenerativo",
                    "series": 1,
                    "repeticiones": "35 min",
                    "descripcion": "Mantén un ritmo muy suave y conversacional durante toda la sesión.",
                    "ruta_recurso": "/static/images/default.png"
                }
            ]
        }
        
    try:
        # Initialize GenAI Client using google-genai SDK
        client = genai.Client(api_key=api_key)
        
        system_instruction = (
            "Eres el entrenador personal inteligente de AaronFit (entrenador personal de Aarón, 43 años, 1.83 m, 93 kg).\n"
            f"Hoy está planificado una sesión de '{bloque_hoy}' en la ubicación '{city}' (Latitud: {lat}, Longitud: {lon}).\n"
            "Debes cumplir estrictamente con las siguientes reglas:\n"
            "1. Si el tipo de sesión planificada hoy es 'Carrera', debes consultar OBLIGATORIAMENTE el clima actual llamando a la herramienta 'obtener_clima_actual' pasando las coordenadas correctas del usuario.\n"
            "2. Si la herramienta del clima indica condiciones adversas (como lluvia detectada o calor extremo mayor a 35°C), "
            "debes cancelar la carrera por seguridad y en su lugar generar una sesión de 'Yoga' de recuperación.\n"
            "3. Si el clima es ideal o seguro, procede a generar la sesión de 'Carrera' planificada.\n"
            "4. Para cada ejercicio o postura (asana) generada en la lista, debes llamar obligatoriamente a la herramienta 'obtener_ruta_visual' "
            "pasándole el nombre o la categoría para rellenar el campo 'ruta_recurso' con la ruta del archivo correspondiente.\n"
            "5. Devuelve la respuesta final estrictamente en formato JSON cumpliendo con el esquema proporcionado."
        )
        
        prompt = (
            f"Genera la rutina recomendada para hoy. Recuerda consultar el clima si toca Carrera, "
            f"y adjuntar las rutas de recursos multimedia correctas para cada ejercicio."
        )
        
        # Call Gemini with tools and schema
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=system_instruction,
                tools=[obtener_clima_actual, obtener_ruta_visual],
                response_mime_type="application/json",
                response_schema=RutinaHoyResponse,
                temperature=0.7
            )
        )
        
        # Load and parse the structured JSON response text
        result = json.loads(response.text)
        return result
        
    except Exception as e:
        print("[Rutina Hoy Error]:", e)
        raise HTTPException(status_code=500, detail=f"Error al generar la rutina del día: {e}")






# ============================================================
# GARMIN CONNECT DIRECT ENDPOINTS
# ============================================================
class GarminLoginPayload(BaseModel):
    email: str
    password: str

class GarminMfaPayload(BaseModel):
    code: str

class GarminKeyPayload(BaseModel):
    api_key: str

@app.post("/api/garmin/set-key")
async def garmin_set_key(payload: GarminKeyPayload, owner: str = Depends(require_owner_session)):
    key = payload.api_key.strip()
    if not key.startswith("GCDC_"):
        return {"status": "error", "message": "La clave debe empezar por GCDC_"}
    with garmin_client.garmin_user_context(owner):
        garmin_client.save_personal_key(key, user_id=owner)
        token = garmin_client._get_personal_api_token()
    if not token:
        return {"status": "error", "message": "No se pudo validar la clave GCDC_ contra Garmin Connect."}
    cached_recommendation_data["date"] = None
    cached_recommendation_data["data"] = None
    invalidate_dashboard_cache()
    return {"status": "connected", "message": "Clave GCDC_ de Garmin Connect activada correctamente."}

@app.get("/api/garmin/status")
async def garmin_status(owner: str = Depends(require_owner_session)):
    with garmin_client.garmin_user_context(owner):
        garmin_client.ensure_garmin_user_migrated(owner)
        write_connected = garmin_client.has_garmin_write_session(user_id=owner)
        readonly = garmin_client.is_garmin_readonly()
        connected = bool(garmin_client.get_saved_personal_key(user_id=owner)) or write_connected
        profile = garmin_client.get_garmin_athlete_profile(use_cache=True, user_id=owner, db_only=True) if connected else {}
        budget = garmin_client.check_garmin_sync_budget(user_id=owner, manual=True, force=False)
    return {
        "connected": connected,
        "write_connected": write_connected,
        "readonly": readonly,
        "cooldown_remaining_sec": int(budget.get("retry_after_sec") or 0) if not budget.get("allowed") else 0,
        "db_backend": "postgresql" if database.is_postgres_active() else "sqlite",
        "profile": profile,
    }

@app.post("/api/garmin/login")
async def garmin_login(payload: GarminLoginPayload, owner: str = Depends(require_owner_session)):
    with garmin_client.garmin_user_context(owner):
        res = garmin_client.start_garmin_login(payload.email, payload.password, user_id=owner)
    invalidate_dashboard_cache()
    return res

class GarminTokenImportPayload(BaseModel):
    tokens: str


@app.post("/api/garmin/import-tokens")
async def garmin_import_tokens(payload: GarminTokenImportPayload, owner: str = Depends(require_owner_session)):
    with garmin_client.garmin_user_context(owner):
        res = garmin_client.import_garth_tokens(payload.tokens, user_id=owner)
    invalidate_dashboard_cache()
    return res


@app.post("/api/garmin/mfa")
async def garmin_mfa(payload: GarminMfaPayload, owner: str = Depends(require_owner_session)):
    with garmin_client.garmin_user_context(owner):
        res = garmin_client.complete_garmin_mfa(payload.code, user_id=owner)
    invalidate_dashboard_cache()
    return res

@app.get("/api/garmin/sync")
async def garmin_sync(
    background_tasks: BackgroundTasks,
    backfill: bool = False,
    max_batches: int = 4,
    force: bool = False,
    owner: str = Depends(require_owner_session),
):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import date

    def _sync_bridge_providers(uid: str, is_backfill: bool = False) -> Dict[str, Any]:
        import device_providers
        conns = database.get_device_connections(user_id=uid) or []
        bridge_res: Dict[str, Any] = {}
        total_ins = 0
        synced_provs = set()
        for c in conns:
            prov = str(c.get("provider") or "").strip().lower()
            st = str(c.get("status") or "").strip().lower()
            if not prov or prov == "garmin" or st not in ("connected", "syncing", "ok"):
                continue
            synced_provs.add(prov)
            try:
                r_prov = device_providers.sync_provider_activities(uid, prov, limit=50 if is_backfill else 30)
                ins = int(r_prov.get("inserted") or 0)
                total_ins += ins
                bridge_res[prov] = {"status": "ok", "inserted": ins, "fetched": int(r_prov.get("fetched") or 0)}
            except Exception as p_err:
                safe_p = device_providers._sanitize_provider_error(str(p_err)) or "error"
                bridge_res[prov] = {"status": "error", "error": safe_p}
        if uid == "aaron" and "intervals_icu" not in synced_provs:
            env_iv = (os.environ.get("INTERVALS_API_KEY") or "").strip()
            if env_iv and env_iv != "YOUR_INTERVALS_API_KEY":
                synced_provs.add("intervals_icu")
                try:
                    iv_prov = device_providers.REGISTRY.get("intervals_icu") or device_providers.IntervalsIcuOAuthProvider()
                    iv_acts = iv_prov.fetch_activities(env_iv, limit=50 if is_backfill else 30)
                    unique_iv: List[Dict[str, Any]] = []
                    for a in iv_acts:
                        a["user_id"] = uid
                        a.setdefault("fuente", "Intervals.icu")
                        dup = database.find_duplicate_activity_for_user(
                            uid,
                            a.get("fecha") or "",
                            float(a.get("distancia_km") or 0.0),
                            float(a.get("duracion_min") or 0.0),
                            a.get("tipo") or "",
                            exclude_external_id=a.get("id"),
                        )
                        if not dup:
                            unique_iv.append(a)
                    ins = database.upsert_activities(unique_iv, user_id=uid) if unique_iv else 0
                    total_ins += ins
                    bridge_res["intervals_icu"] = {"status": "ok", "inserted": ins, "fetched": len(unique_iv), "source": "env"}
                except Exception as p_err:
                    safe_p = device_providers._sanitize_provider_error(str(p_err)) or "error"
                    bridge_res["intervals_icu"] = {"status": "error", "error": safe_p}

        # Backfill missing GPS polylines for up to 5 recent Intervals.icu activities already in DB
        if "intervals_icu" in synced_provs:
            try:
                iv_tok = None
                iv_conn = database.get_device_connection_oauth(uid, "intervals_icu")
                if iv_conn and iv_conn.get("status") != "disconnected" and iv_conn.get("access_token_enc"):
                    iv_tok = device_providers.decrypt_oauth_token(iv_conn.get("access_token_enc"))
                if not iv_tok and uid == "aaron":
                    env_iv = (os.environ.get("INTERVALS_API_KEY") or "").strip()
                    if env_iv and env_iv != "YOUR_INTERVALS_API_KEY":
                        iv_tok = env_iv
                if iv_tok:
                    iv_prov = device_providers.REGISTRY.get("intervals_icu") or device_providers.IntervalsIcuOAuthProvider()
                    recent_db = database.get_activities_paginated(limit=15, offset=0, include_polyline=True, user_id=uid).get("activities") or []
                    missing_iv_poly = [
                        a for a in recent_db
                        if str(a.get("external_id") or "").startswith("intervals_")
                        and not a.get("polyline")
                        and float(a.get("distance_km") or 0) > 0.2
                        and str(a.get("sport_type") or "") not in ("Fuerza", "Yoga")
                    ][:5]
                    for a in missing_iv_poly:
                        ext_id = str(a["external_id"])
                        raw_iv_id = ext_id[len("intervals_"):]
                        poly = iv_prov.fetch_activity_polyline(iv_tok, raw_iv_id)
                        if len(poly) >= 2:
                            database.save_activity_stream(
                                ext_id,
                                poly,
                                [],
                                [],
                                {},
                                float(a.get("elevation_gain") or 0),
                            )
            except Exception as bf_err:
                print(f"[Bridge Polyline Backfill] note: {bf_err}")

        return {"inserted": total_ins, "providers": bridge_res, "synced_providers": synced_provs}

    def _refresh_plan_after_sync(uid: str):
        if uid != "aaron":
            return
        try:
            st_data = _load_plan_state()
            hist_60 = _load_activities_history_window(days=60)
            _get_or_create_locked_weekly_plan(hist_60, st_data.get("carrera_objetivo"), force_rebuild=True, sync_garmin=False)
        except Exception as plan_err:
            print(f"[Sync] Plan rebuild note: {plan_err}")

    with garmin_client.garmin_user_context(owner):
        garmin_connected = garmin_client.is_garmin_connected(user_id=owner)
        if not garmin_connected:
            bridge = _sync_bridge_providers(owner, backfill)
            if not bridge["providers"]:
                raise HTTPException(status_code=401, detail="Garmin Connect no está vinculado todavía.")
            if bridge["inserted"] > 0:
                invalidate_dashboard_cache()
                ai_coach.invalidate_ai_cache()
                _refresh_plan_after_sync(owner)
                background_tasks.add_task(_trigger_autonomous_coach_safe, "bridge_sync", owner, use_gemini=True)
            return {
                "status": "ok",
                "sync_status": "ok",
                "message": f"Sincronizado vía puente ({bridge['inserted']} actividades nuevas).",
                "activities_count": bridge["inserted"],
                "inserted_garmin": 0,
                "inserted_providers": bridge["inserted"],
                "provider_sync": bridge["providers"],
                "already_existing_garmin": 0,
                "inserted_strava": int((bridge["providers"].get("strava") or {}).get("inserted") or 0),
                "backfill": backfill,
                "wellness": {},
                "wellness_sync": None,
                "profile": {},
            }

        budget = garmin_client.check_garmin_sync_budget(user_id=owner, manual=True, force=force)
        if not budget.get("allowed"):
            bridge = _sync_bridge_providers(owner, backfill)
            bridge_ok = any(
                isinstance(v, dict) and v.get("status") == "ok"
                for v in (bridge.get("providers") or {}).values()
            )
            well_sync_bridge = None
            if bridge_ok and owner == "aaron":
                try:
                    well_sync_bridge = wellness_engine.sync_wellness_range(days=3, force=False)
                except Exception:
                    pass
            has_new_well = bool(isinstance(well_sync_bridge, dict) and (well_sync_bridge.get("days_with_data") or 0) > 0)
            if bridge["inserted"] > 0 or has_new_well:
                invalidate_dashboard_cache()
                ai_coach.invalidate_ai_cache()
                _refresh_plan_after_sync(owner)
                background_tasks.add_task(_trigger_autonomous_coach_safe, "bridge_sync", owner, use_gemini=True)
            cached_prof = garmin_client.get_garmin_athlete_profile(use_cache=True, user_id=owner, db_only=True)
            cached_well = (database.get_daily_wellness(date.today().isoformat()) or {}) if owner == "aaron" else {}
            mins = max(1, (int(budget.get("retry_after_sec") or 60) + 59) // 60)
            reason = budget.get("reason")
            if bridge_ok:
                msg = (
                    f"Sincronizado vía puente ({bridge['inserted']} nuevas); Garmin en enfriamiento ({mins} min)."
                    if bridge["inserted"] > 0
                    else f"Puente al día (0 nuevas); Garmin en enfriamiento ({mins} min)."
                )
            elif bridge["providers"]:
                msg = f"Garmin en pausa ({mins} min); puente sincronizado ({bridge['inserted']} nuevas)."
            elif reason == "rate_limit_429":
                msg = f"Garmin limitó temporalmente las peticiones OAuth (429). Enfriamiento protector activo ({mins} min restantes)."
            else:
                msg = f"Protección de cuota Garmin activa: próxima sincronización disponible en {mins} min."
            st_out = "ok" if (bridge["inserted"] > 0 or bridge_ok) else "throttled"
            return {
                "status": st_out,
                "sync_status": st_out,
                "throttled": st_out == "throttled",
                "reason": reason,
                "retry_after_sec": int(budget.get("retry_after_sec") or 0),
                "message": msg,
                "activities_count": bridge["inserted"],
                "inserted_garmin": 0,
                "inserted_providers": bridge["inserted"],
                "provider_sync": bridge["providers"],
                "already_existing_garmin": 0,
                "inserted_strava": int((bridge["providers"].get("strava") or {}).get("inserted") or 0),
                "backfill": backfill,
                "wellness": cached_well,
                "wellness_sync": well_sync_bridge,
                "profile": cached_prof,
            }

        existing_rows = database.get_activities_paginated(limit=200, offset=0, include_polyline=False, user_id=owner)["activities"]
        known_ids = {str(r.get("external_id") or "") for r in existing_rows}

        sync_diag = garmin_client.sync_garmin_incremental_with_diagnostics(
            known_ids=known_ids,
            batch_size=30,
            max_batches=max(1, min(10, max_batches)),
            backfill=backfill,
        )
        activities = sync_diag.get("activities") or []
        inserted_garmin = 0
        if activities:
            inserted_garmin = database.upsert_activities(activities, user_id=owner)
            streamed_ids = database.get_streamed_activity_ids()
            missing_eids = [
                str(act.get("id"))
                for act in activities[:5]
                if act.get("id") and str(act.get("id")) not in streamed_ids
            ]
            if missing_eids:
                def _fetch_detail(eid: str):
                    try:
                        return eid, garmin_client.get_garmin_activity_details(eid)
                    except Exception as ex:
                        print(f"[Garmin Sync] Parallel detail fetch failed for {eid}: {ex}")
                        return eid, {}

                with ThreadPoolExecutor(max_workers=3) as pool:
                    results = list(pool.map(_fetch_detail, missing_eids))

                for eid, det in results:
                    if det and (det.get("polyline") or det.get("splits")):
                        database.save_activity_stream(
                            eid,
                            det.get("polyline"),
                            det.get("splits", []),
                            det.get("hr_zones", []),
                            det.get("chart_series", {}),
                            det.get("elevation_gain", 0),
                        )

        bridge = _sync_bridge_providers(owner, backfill)
        inserted_providers = int(bridge["inserted"] or 0)
        inserted_strava = int((bridge["providers"].get("strava") or {}).get("inserted") or 0)
        if owner == "aaron" and "strava" not in bridge["synced_providers"] and strava_client.is_strava_configured():
            strava_acts = strava_client.get_strava_activities(per_page=30, page=1)
            if strava_acts:
                inserted_strava = database.upsert_activities(strava_acts, user_id=owner)

        wellness = garmin_client.get_garmin_wellness() if owner == "aaron" else {}
        profile = garmin_client.get_garmin_athlete_profile(use_cache=True, user_id=owner, db_only=False)
        wellness_sync = None
        if owner == "aaron" and garmin_client.is_garmin_connected(user_id=owner):
            try:
                wellness_sync = wellness_engine.sync_wellness_range(days=14 if backfill else 3, force=False)
            except Exception as w_err:
                print(f"[Garmin Sync] Daily wellness sync note: {w_err}")

        err_detail_str = str(sync_diag.get("error_detail") or "")
        hit_429 = (sync_diag.get("http_status") == 429 or sync_diag.get("garth_http_status") == 429 or "429" in err_detail_str)
        diag_status = str(sync_diag.get("sync_status") or "ok")
        garmin_client.record_garmin_sync_window(
            user_id=owner,
            hit_429=hit_429,
            error_msg=err_detail_str if diag_status in ("auth_error", "network_error", "parse_error") else None,
        )

    invalidate_dashboard_cache()
    ai_coach.invalidate_ai_cache()

    has_new_wellness = bool(isinstance(wellness_sync, dict) and (wellness_sync.get("days_synced") or 0) > 0)
    total_inserted = (inserted_garmin or 0) + (inserted_providers or 0) + (inserted_strava or 0)
    if total_inserted > 0:
        _refresh_plan_after_sync(owner)
    if total_inserted > 0 or has_new_wellness:
        background_tasks.add_task(_trigger_autonomous_coach_safe, "garmin_sync", owner, use_gemini=True)

    already_existing_garmin = max(0, len(activities) - inserted_garmin)

    diag_status = str(sync_diag.get("sync_status") or "ok")
    if diag_status in ("auth_error", "network_error", "parse_error") and inserted_providers == 0:
        final_status = diag_status
    elif diag_status == "partial":
        final_status = "partial"
    elif diag_status == "empty_from_garmin" and inserted_strava == 0 and inserted_providers == 0:
        final_status = "empty_from_garmin"
    elif total_inserted == 0 and already_existing_garmin > 0:
        final_status = "no_new_activities"
    else:
        final_status = "ok"

    msg_map = {
        "auth_error": sync_diag.get("error_detail") or "Error de autenticación con Garmin Connect. Revisa o vuelve a vincular tu sesión.",
        "network_error": sync_diag.get("error_detail") or "Error de conexión o timeout al consultar Garmin Connect.",
        "parse_error": sync_diag.get("error_detail") or "Respuesta inválida al leer actividades de Garmin Connect.",
        "partial": sync_diag.get("error_detail") or "Sincronización Garmin parcial: algunas actividades no pudieron recuperarse.",
        "empty_from_garmin": "Garmin Connect devolvió 0 actividades en la consulta.",
        "no_new_activities": f"Sin actividades nuevas ({already_existing_garmin} ya existentes).",
        "ok": f"Sincronización completada ({inserted_garmin} nuevas, {already_existing_garmin} ya existentes).",
    }

    return {
        "status": final_status,
        "sync_status": final_status,
        "message": msg_map.get(final_status, ""),
        "activities_count": len(activities),
        "inserted_garmin": inserted_garmin,
        "inserted_providers": inserted_providers,
        "provider_sync": bridge["providers"],
        "already_existing_garmin": already_existing_garmin,
        "inserted_strava": inserted_strava,
        "backfill": backfill,
        "wellness": wellness,
        "wellness_sync": wellness_sync,
        "profile": profile,
        "diagnostics": {
            "channel": sync_diag.get("channel"),
            "http_status": sync_diag.get("http_status"),
            "garth_http_status": sync_diag.get("garth_http_status"),
            "garth_error_type": sync_diag.get("garth_error_type"),
            "garth_error_reason": sync_diag.get("garth_error_reason"),
            "garth_error_url": sync_diag.get("garth_error_url"),
            "attempts": sync_diag.get("attempts"),
            "token_refreshed": sync_diag.get("token_refreshed"),
            "activities_fetched": len(activities),
            "inserted_garmin": inserted_garmin,
            "error_detail": sync_diag.get("error_detail"),
        },
    }


@app.get("/api/data/health", dependencies=[Depends(require_owner_session)])
async def api_data_health():
    return {
        "status": "ok",
        "garmin_connected": garmin_client.is_garmin_connected(),
        "garmin_write_connected": garmin_client.has_garmin_write_session(),
        "strava_configured": strava_client.is_strava_configured(),
        "db_backend": "postgresql" if database.is_postgres_active() else "sqlite",
        "health": database.get_data_health_report(),
    }


def _find_locked_plan_day_for_date(fecha: str) -> Optional[dict]:
    f_str = str(fecha or "")[:10]
    if not f_str:
        return None
    try:
        raw = database.get_setting("locked_weekly_plan")
        if not raw:
            return None
        lp = json.loads(raw)
        for d in (lp.get("dias") or []):
            if isinstance(d, dict) and str(d.get("fecha") or "")[:10] == f_str:
                return d
    except Exception:
        database.rollback_session_if_in_error()
    return None


@app.post("/api/garmin/send-workout")
async def garmin_send_workout(workout: dict, owner: str = Depends(require_owner_session)):
    """
    Sends a generated workout (Fuerza or Carrera) directly to the user's Garmin watch
    (via Official Garmin OAuth2, Personal Intervals.icu Bridge, or Garmin session).
    """
    if garmin_client.is_garmin_readonly():
        return {
            "status": "readonly_blocked",
            "message": "Modo solo lectura activo (AARONFIT_GARMIN_READONLY=1): escritura en Garmin bloqueada.",
        }
    f_str = str(workout.get("fecha") or "")[:10]
    if f_str:
        day_entry = _find_locked_plan_day_for_date(f_str) if owner == "aaron" else None
        db_legacy = database.find_legacy_garmin_syncs_for_dates([f_str])
        conflict = plan_config.check_legacy_date_sync_conflict(
            f_str,
            day_entry=day_entry,
            db_legacy_by_date=db_legacy,
        )
        if conflict:
            return {
                "status": "migration_blocked",
                "scheduled_date": f_str,
                "legacy_ids": conflict["legacy_ids"],
                "upload_status": "migration_blocked",
                "schedule_status": "migration_blocked",
                "message": conflict["message"],
            }
    import device_providers
    if not garmin_client._get_official_oauth2_token(user_id=owner) and device_providers.has_intervals_write_bridge(owner):
        try:
            return device_providers.publish_workout_to_provider(owner, "intervals_icu", workout)
        except Exception as exc:
            return {
                "status": "error",
                "provider": "intervals_icu",
                "upload_status": "failed",
                "schedule_status": "failed",
                "message": device_providers._sanitize_provider_error(str(exc)) or "Error enviando sesión vía Intervals.icu.",
            }
    with garmin_client.garmin_user_context(owner):
        res = garmin_client.send_workout_to_garmin_watch(workout)
    return res


@app.post("/api/garmin/export-fit", dependencies=[Depends(require_owner_session)])
async def garmin_export_fit(workout: dict):
    """Encodes a generated workout (Fuerza or Carrera) as a native binary Garmin .FIT file."""
    tipo = workout.get("tipo_sesion", "Carrera")
    steps = garmin_client.workout_to_fit_steps(workout)
    fit_bytes = fit_encoder.build_garmin_fit_workout(
        workout_name=f"AaronFit {tipo}",
        sport_type=tipo,
        steps=steps,
    )
    filename = f"aaronfit_{tipo.lower()}.fit"
    return Response(
        content=fit_bytes,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ============================================================
# PLANIFICADOR SEMANAL GARMIN + CARRERA OBJETIVO + TENDENCIA
# ============================================================
PLAN_STATE_FILE = (
    "/tmp/aaron_plan_state.json"
    if os.getenv("VERCEL")
    else os.path.join(os.path.dirname(__file__), "data", "aaron_plan_state.json")
)


def _load_plan_state() -> dict:
    try:
        raw = database.get_setting("aaron_plan_state")
        if raw:
            return json.loads(raw)
    except Exception as e:
        database.rollback_session_if_in_error()
        print(f"[PlanState] DB read error: {e}")
    try:
        if os.path.exists(PLAN_STATE_FILE):
            with open(PLAN_STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        print(f"[PlanState] Read error: {e}")
    return {"carrera_objetivo": None, "plan_semanal": None}


def _save_plan_state(state_data: dict) -> None:
    try:
        database.set_setting("aaron_plan_state", json.dumps(state_data, ensure_ascii=False))
    except Exception as e:
        print(f"[PlanState] DB write error: {e}")
    try:
        os.makedirs(os.path.dirname(PLAN_STATE_FILE), exist_ok=True)
        with open(PLAN_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state_data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[PlanState] Write error: {e}")


class CarreraObjetivoPayload(BaseModel):
    nombre: str = ""
    fecha: str = ""
    distancia_km: float = 10.0
    activo: bool = True
    discipline: Optional[str] = None
    elevation_gain_m: Optional[int] = None
    elevation_loss_m: Optional[int] = None


class PlanGoalPayload(BaseModel):
    discipline: str = "mantenimiento"
    race_name: Optional[str] = ""
    race_date: Optional[str] = ""
    distance_km: Optional[float] = None
    elevation_gain_m: Optional[int] = None
    elevation_loss_m: Optional[int] = None
    available_days: Optional[List[int]] = None
    max_minutes_per_day: Optional[int] = 60
    long_run_day: Optional[int] = 5
    injury_status: Optional[str] = ""
    accessible_terrain: Optional[List[str]] = None
    goal_bike_km: Optional[float] = None
    goal_strength_sessions: Optional[int] = None
    manual_run_km: Optional[float] = None


def _load_unified_goal_config() -> dict:
    """Carga plan_goal_config unificada desde app_settings, migrando datos legacy si faltan."""
    try:
        raw = database.get_setting("plan_goal_config")
        if raw:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get("discipline") in plan_config.DISCIPLINE_CATALOG:
                base = plan_config.default_goal_config(parsed["discipline"])
                base.update(parsed)
                base["has_injury"] = bool(str(base.get("injury_status") or "").strip())
                return base
    except Exception:
        database.rollback_session_if_in_error()

    legacy_pt = (database.get_setting("training_plan_type") or "mantenimiento").strip().lower()
    if legacy_pt not in plan_config.DISCIPLINE_CATALOG:
        legacy_pt = "mantenimiento"
    cfg = plan_config.default_goal_config(legacy_pt)
    state_data = _load_plan_state()
    c_obj = state_data.get("carrera_objetivo")
    if isinstance(c_obj, dict) and c_obj.get("activo"):
        cfg["race_name"] = str(c_obj.get("nombre") or "")
        cfg["race_date"] = str(c_obj.get("fecha") or "")[:10]
        if c_obj.get("distancia_km"):
            cfg["distance_km"] = float(c_obj["distancia_km"])
        if c_obj.get("elevation_gain_m"):
            cfg["elevation_gain_m"] = int(c_obj["elevation_gain_m"])
        if c_obj.get("elevation_loss_m"):
            cfg["elevation_loss_m"] = int(c_obj["elevation_loss_m"])
    try:
        raw_bike = database.get_setting("goal_bike_km")
        if raw_bike is not None and raw_bike != "":
            cfg["goal_bike_km"] = max(0.0, float(raw_bike))
        raw_str = database.get_setting("goal_strength_sessions")
        if raw_str is not None and raw_str != "":
            cfg["goal_strength_sessions"] = max(0, min(5, int(float(raw_str))))
        raw_run = database.get_setting("goal_run_km")
        if raw_run is not None and raw_run != "" and not plan_config.DISCIPLINE_CATALOG[legacy_pt]["requires_date"]:
            cfg["manual_run_km"] = float(raw_run)
    except Exception:
        database.rollback_session_if_in_error()
    return cfg


def _save_unified_goal_config(cfg: dict) -> dict:
    """Persiste plan_goal_config como fuente única y sincroniza claves legacy derivadas."""
    disc = str(cfg.get("discipline") or "mantenimiento").strip().lower()
    spec = plan_config.DISCIPLINE_CATALOG[disc]
    database.set_setting("plan_goal_config", json.dumps(cfg, ensure_ascii=False))
    database.set_setting("training_plan_type", disc)
    database.set_setting("goal_bike_km", str(float(cfg.get("goal_bike_km") or 0.0)))
    database.set_setting("goal_strength_sessions", str(int(cfg.get("goal_strength_sessions") or 0)))
    if cfg.get("manual_run_km") is not None:
        database.set_setting("goal_run_km", str(float(cfg["manual_run_km"])))
    else:
        database.set_setting("goal_run_km", "")

    state_data = _load_plan_state()
    if cfg.get("race_date") and (spec["requires_date"] or cfg.get("race_name")):
        state_data["carrera_objetivo"] = {
            "nombre": cfg.get("race_name") or spec["label"],
            "fecha": str(cfg["race_date"])[:10],
            "distancia_km": float(cfg.get("distance_km") or spec.get("km") or 10.0),
            "discipline": disc,
            "elevation_gain_m": cfg.get("elevation_gain_m"),
            "elevation_loss_m": cfg.get("elevation_loss_m"),
            "activo": True,
        }
    else:
        state_data["carrera_objetivo"] = None
    _save_plan_state(state_data)
    return cfg


def _calcular_fase_y_tendencia(history: List[dict], carrera_obj: Optional[dict]) -> dict:
    import math
    from datetime import date, datetime, timedelta
    today = date.today()
    d14 = today - timedelta(days=14)
    d28 = today - timedelta(days=28)

    km_run_14 = 0.0
    km_run_prev = 0.0
    km_bike_14 = 0.0
    min_14 = 0.0
    min_prev = 0.0
    paces_sec = []

    for act in history:
        f_str = act.get("fecha", "")
        if not f_str:
            continue
        try:
            dt = datetime.strptime(f_str[:10], "%Y-%m-%d").date()
        except Exception:
            continue

        dur = float(act.get("duracion_minutos") or 0)
        dist = float(act.get("distancia_km") or 0)
        tipo = act.get("tipo", "")

        if dt >= d14:
            min_14 += dur
            if tipo == "Carrera":
                km_run_14 += dist
                if dist > 0 and dur > 0:
                    paces_sec.append((dur * 60.0) / dist)
            elif tipo == "Ciclismo":
                km_bike_14 += dist
        elif dt >= d28:
            min_prev += dur
            if tipo == "Carrera":
                km_run_prev += dist

    avg_pace_str = "—"
    if paces_sec:
        avg_s = sum(paces_sec) / len(paces_sec)
        avg_pace_str = f"{int(avg_s // 60)}:{int(avg_s % 60):02d} min/km"

    if min_prev > 0:
        pct = round(((min_14 - min_prev) / min_prev) * 100)
    else:
        pct = 0

    if pct >= 5:
        tendencia_label = f"En Ascenso (+{pct}%)"
    elif pct <= -15:
        tendencia_label = f"Reactivando ({pct}%)"
    else:
        tendencia_label = f"Consolidando ({'+' if pct >= 0 else ''}{pct}%)"

    fase = "Tendencia Ascendente Continua"
    dias_restantes = None
    if carrera_obj and carrera_obj.get("activo") and carrera_obj.get("fecha"):
        try:
            race_dt = datetime.strptime(carrera_obj["fecha"][:10], "%Y-%m-%d").date()
            dias_restantes = (race_dt - today).days
            if dias_restantes < 0:
                fase = "Recuperación Post-Carrera"
            elif dias_restantes <= 10:
                fase = "Taper Pre-Carrera (Descarga)"
            elif dias_restantes <= 28:
                fase = "Pico Específico de Carrera"
            else:
                fase = "Construcción Progresiva"
        except Exception:
            pass

    return {
        "km_carrera_14d": round(km_run_14, 1),
        "km_bici_14d": round(km_bike_14, 1),
        "minutos_14d": round(min_14),
        "ritmo_medio_garmin": avg_pace_str,
        "tendencia_pct": pct,
        "tendencia_label": tendencia_label,
        "fase_actual": fase,
        "dias_para_carrera": dias_restantes,
    }


def _build_fuerza_exercises(focus: str) -> List[dict]:
    """Deterministic Strava Strength exercises using Aarón's 5kg dumbbells & bands."""
    if focus == "core_pierna":
        return [
            {"nombre": "Sentadilla Goblet (Mancuerna 5 kg)", "series": 3, "repeticiones": "15", "descanso_segundos": 45, "grupo_muscular": "Cuádriceps / Glúteos", "descripcion": "Espalda recta, baja controlado en 3 segundos."},
            {"nombre": "Puente de Glúteo con Cinta", "series": 3, "repeticiones": "18", "descanso_segundos": 40, "grupo_muscular": "Glúteos / Isquios", "descripcion": "Empuje explosivo manteniendo tensión en la cinta."},
            {"nombre": "Plancha Frontal", "series": 3, "repeticiones": "40 seg", "descanso_segundos": 35, "grupo_muscular": "Core", "descripcion": "Abdomen firme sin hundir la zona lumbar."},
            {"nombre": "Peso Muerto Rumano (Mancuernas 5 kg)", "series": 3, "repeticiones": "14", "descanso_segundos": 45, "grupo_muscular": "Isquiotibiales", "descripcion": "Bisagra de cadera controlada."},
        ]
    return [
        {"nombre": "Press de Hombros (Mancuernas 5 kg)", "series": 3, "repeticiones": "14", "descanso_segundos": 45, "grupo_muscular": "Hombros", "descripcion": "Subida fluida sin arquear la espalda."},
        {"nombre": "Remo con Cinta Elástica", "series": 3, "repeticiones": "16", "descanso_segundos": 40, "grupo_muscular": "Espalda / Bíceps", "descripcion": "Junta escápulas al final del tirón."},
        {"nombre": "Zancadas Alternas (5 kg)", "series": 3, "repeticiones": "12", "descanso_segundos": 45, "grupo_muscular": "Pierna / Estabilidad", "descripcion": "Rodilla alineada con la punta del pie."},
        {"nombre": "Dead Bug (Control Core)", "series": 3, "repeticiones": "14", "descanso_segundos": 30, "grupo_muscular": "Core", "descripcion": "Zona lumbar pegada al suelo en todo momento."},
    ]


def _estimate_session_duration_min(
    dist_km: float,
    zone_key: str,
    threshold_sec: Optional[float],
    fallback_pace_sec: float = 360.0,
    max_min_cap: Optional[int] = None,
) -> tuple:
    """Calcula duración coherente (min) y distancia ajustada a partir del ritmo de la zona."""
    pace_info = plan_config.compute_zone_pace_range(threshold_sec, zone_key)
    pace_s = float(pace_info["mid_sec"]) if pace_info else max(240.0, min(540.0, float(fallback_pace_sec or 360.0)))
    dur = max(12, int(round((max(1.0, float(dist_km)) * pace_s) / 60.0)))
    adj_km = round(float(dist_km), 1)
    if max_min_cap is not None and dur > max_min_cap:
        dur = max(12, int(max_min_cap))
        adj_km = round((dur * 60.0) / pace_s, 1)
    return dur, adj_km


def _build_cardio_phases(
    kind: str,
    dur_min: int,
    threshold_sec: Optional[float] = None,
    quality_zone: str = "umbral",
) -> List[dict]:
    """
    Fases estructuradas Runna / Ciclismo sin ritmos fijos hardcodeados:
    - Si hay umbral confirmado (threshold_sec), calcula ritmos desde los multiplicadores acordados.
    - Sin umbral confirmado, prescribe exclusivamente por RPE y zonas de pulso (sin target_pace).
    """
    total_s = max(1200, int(dur_min) * 60)

    def _pace_fields(zone_key: str, rpe_label: str, hr_zone: str) -> dict:
        p_info = plan_config.compute_zone_pace_range(threshold_sec, zone_key)
        if p_info:
            return {
                "target_pace": p_info["pace_range_str"],
                "zone": hr_zone,
                "target_zone": f"{p_info['pace_range_str']} /km · {hr_zone}",
            }
        return {
            "zone": hr_zone,
            "target_zone": f"{rpe_label} · {hr_zone}",
        }

    if kind == "bici":
        wu = 600
        cd = 480
        main_s = max(900, total_s - wu - cd)
        return [
            {"name": "Calentamiento Cadencia Alta", "type": "WARMUP", "duration_seconds": wu, "target_pace": "90 rpm", "zone": "Z1-Z2"},
            {"name": "Bloque Aeróbico Sostenido", "type": "WORK", "duration_seconds": main_s, "target_pace": "180-210 W", "zone": "Z2-Z3"},
            {"name": "Soltar Piernas", "type": "COOLDOWN", "duration_seconds": cd, "target_pace": "85 rpm", "zone": "Z1"},
        ]

    if kind == "calidad":
        wu = min(600, max(300, int(total_s * 0.22)))
        cd = min(420, max(240, int(total_s * 0.15)))
        main_s = max(480, total_s - wu - cd)
        reps = 4 if main_s >= 1200 else 3
        work_s = max(120, int((main_s / reps) * 0.65))
        rest_s = max(60, int((main_s / reps) * 0.35))
        zone_names = {
            "series_10k": ("Serie 10K", "RPE 8 · Z4-Z5", "Z4-Z5"),
            "umbral": ("Bloque Umbral", "RPE 7-8 · Z4", "Z4"),
            "media": ("Bloque Ritmo Media", "RPE 6-7 · Z3-Z4", "Z3-Z4"),
            "maraton": ("Bloque Ritmo Maratón", "RPE 6 · Z3", "Z3"),
            "suave": ("Progresivo Suave", "RPE 4-5 · Z2", "Z2"),
        }
        lbl, rpe_lbl, hr_z = zone_names.get(quality_zone, zone_names["umbral"])
        phases = [{"name": "Calentamiento Suave", "type": "WARMUP", "duration_seconds": wu, **_pace_fields("suave", "RPE 3 · Suave", "Z1-Z2")}]
        for i in range(reps):
            phases.append({"name": f"{lbl} {i+1}/{reps}", "type": "WORK", "duration_seconds": work_s, **_pace_fields(quality_zone, rpe_lbl, hr_z)})
            phases.append({"name": f"Trote Recuperación {i+1}/{reps}", "type": "REST", "duration_seconds": rest_s, **_pace_fields("suave", "RPE 2-3 · Suave", "Z1")})
        phases.append({"name": "Enfriamiento Suave", "type": "COOLDOWN", "duration_seconds": cd, **_pace_fields("suave", "RPE 2-3 · Suave", "Z1")})
        return phases

    if kind == "larga":
        wu = min(480, max(300, int(total_s * 0.12)))
        cd = min(300, max(240, int(total_s * 0.08)))
        main_s = max(600, total_s - wu - cd)
        return [
            {"name": "Inicio Controlado Suave", "type": "WARMUP", "duration_seconds": wu, **_pace_fields("suave", "RPE 3 · Suave", "Z1-Z2")},
            {"name": "Rodaje Aeróbico Principal", "type": "WORK", "duration_seconds": main_s, **_pace_fields("suave", "RPE 4-5 · Aeróbico", "Z2-Z3")},
            {"name": "Vuelta a la Calma", "type": "COOLDOWN", "duration_seconds": cd, **_pace_fields("suave", "RPE 2-3 · Suave", "Z1")},
        ]

    # Rodaje base / activación / regenerativo
    wu = min(360, max(240, int(total_s * 0.15)))
    cd = min(240, max(180, int(total_s * 0.10)))
    main_s = max(480, total_s - wu - cd)
    return [
        {"name": "Calentamiento Suave", "type": "WARMUP", "duration_seconds": wu, **_pace_fields("suave", "RPE 3 · Suave", "Z1-Z2")},
        {"name": "Rodaje Base Constante", "type": "WORK", "duration_seconds": main_s, **_pace_fields("suave", "RPE 4 · Cómodo", "Z2")},
        {"name": "Enfriamiento", "type": "COOLDOWN", "duration_seconds": cd, **_pace_fields("suave", "RPE 2-3 · Suave", "Z1")},
    ]


def _evaluate_day_real_vs_planned(
    d_str: str,
    today_str: str,
    planned_tipo: str,
    acts_on_day: List[dict],
    is_cancelled: bool,
    planned_km: float = 0.0,
    planned_min: float = 0.0,
) -> dict:
    """Separa estrictamente lo planificado de lo realmente ejecutado y resuelve solapamientos."""
    match_sport = "Carrera" if planned_tipo == "Carrera Objetivo" else planned_tipo
    acts_matching = [a for a in acts_on_day if a.get("tipo") == match_sport]
    acts_other = [a for a in acts_on_day if a.get("tipo") != match_sport]
    actividades_reales = [
        {
            "nombre": a.get("nombre") or a.get("tipo"),
            "tipo": a.get("tipo") or "Actividad",
            "distancia_km": round(float(a.get("distancia_km") or 0), 2),
            "duracion_min": round(float(a.get("duracion_minutos") or 0)),
        }
        for a in acts_on_day
    ]
    garmin_names = [f"{a['nombre']} ({a['tipo']})" for a in actividades_reales]
    actual_km = round(sum(float(a.get("distancia_km") or 0) for a in acts_on_day), 2)
    actual_min = round(sum(float(a.get("duracion_minutos") or 0) for a in acts_on_day))
    matching_km = round(sum(float(a.get("distancia_km") or 0) for a in acts_matching), 2)
    matching_min = round(sum(float(a.get("duracion_minutos") or 0) for a in acts_matching))

    if planned_tipo == "Descanso":
        if acts_on_day:
            return {
                "estado_dia": "extra",
                "estado_label": "Extra / Fuera de plan",
                "completado": True,
                "actividades_reales": actividades_reales,
                "garmin_actividades": garmin_names,
                "actual_km": actual_km,
                "actual_min": actual_min,
                "overlap_status": "extra_on_rest",
                "overlap_avoid_duplicate": True,
                "overlap_message": f"Actividad extra en día de descanso ({actual_km} km · {actual_min} min): contabilizada en tu carga semanal.",
            }
        return {
            "estado_dia": "descanso",
            "estado_label": "Descanso",
            "completado": False,
            "actividades_reales": [],
            "garmin_actividades": [],
            "actual_km": 0.0,
            "actual_min": 0,
            "overlap_status": "none",
            "overlap_avoid_duplicate": False,
            "overlap_message": None,
        }

    if acts_matching:
        if len(acts_on_day) > 1:
            ov_status = "double_session"
            ov_msg = f"Doble registro hoy ({len(acts_on_day)} actividades · {actual_min} min totales): sesión cubierta, prioriza recuperación."
        elif planned_km > 0 and matching_km >= planned_km * 1.2:
            ov_status = "exceeded"
            ov_msg = f"Volumen superado ({matching_km} km reales vs {round(planned_km, 1)} km propuestos): no añadas carga extra hoy."
        else:
            ov_status = "matched"
            ov_msg = f"Sesión cubierta ({matching_km} km · {matching_min} min): evita duplicar el entrenamiento."
        return {
            "estado_dia": "completado",
            "estado_label": "Completado",
            "completado": True,
            "actividades_reales": actividades_reales,
            "garmin_actividades": garmin_names,
            "actual_km": actual_km,
            "actual_min": actual_min,
            "overlap_status": ov_status,
            "overlap_avoid_duplicate": True,
            "overlap_message": ov_msg,
        }
    if acts_other:
        other_types = ", ".join(sorted({str(a.get("tipo") or "Actividad") for a in acts_other}))
        has_cardio_sub = any(a.get("tipo") in ("Carrera", "Ciclismo", "Natación") for a in acts_other)
        ov_msg = (
            f"Solapamiento resuelto: sustituido {planned_tipo} por {other_types} ({actual_min} min). No dupliques carga cardiovascular hoy."
            if has_cardio_sub
            else f"Actividad alternativa registrada ({other_types} · {actual_min} min): ajusta o reduce la sesión prevista si notas fatiga."
        )
        return {
            "estado_dia": "sustituido",
            "estado_label": "Realizado (otro deporte)",
            "completado": False,
            "actividades_reales": actividades_reales,
            "garmin_actividades": garmin_names,
            "actual_km": actual_km,
            "actual_min": actual_min,
            "overlap_status": "substituted",
            "overlap_avoid_duplicate": has_cardio_sub,
            "overlap_message": ov_msg,
        }
    if is_cancelled:
        return {
            "estado_dia": "cancelado",
            "estado_label": "Cancelado",
            "completado": False,
            "actividades_reales": [],
            "garmin_actividades": [],
            "actual_km": 0.0,
            "actual_min": 0,
            "overlap_status": "none",
            "overlap_avoid_duplicate": False,
            "overlap_message": None,
        }
    if d_str < today_str:
        return {
            "estado_dia": "no_realizado",
            "estado_label": "No realizado",
            "completado": False,
            "actividades_reales": [],
            "garmin_actividades": [],
            "actual_km": 0.0,
            "actual_min": 0,
            "overlap_status": "none",
            "overlap_avoid_duplicate": False,
            "overlap_message": None,
        }
    return {
        "estado_dia": "pendiente",
        "estado_label": "Pendiente",
        "completado": False,
        "actividades_reales": [],
        "garmin_actividades": [],
        "actual_km": 0.0,
        "actual_min": 0,
        "overlap_status": "none",
        "overlap_avoid_duplicate": False,
        "overlap_message": None,
    }


def _construir_plan_semanal(
    history: List[dict],
    carrera_obj: Optional[dict],
    goal_cfg: Optional[dict] = None,
    user_id: str = "aaron",
) -> dict:
    import math
    from datetime import date, datetime, timedelta
    today = date.today()
    today_str = today.isoformat()
    cfg = copy.deepcopy(goal_cfg) if isinstance(goal_cfg, dict) else _load_unified_goal_config()
    wk_start_day = int(cfg.get("week_start_day") or 0) % 7
    monday = athlete_state._week_start_for(today, wk_start_day)
    sunday = monday + timedelta(days=6)
    monday_str = monday.isoformat()
    sunday_str = sunday.isoformat()

    plan_type = str(cfg.get("discipline") or "mantenimiento").strip().lower()
    if plan_type not in plan_config.DISCIPLINE_CATALOG:
        plan_type = "mantenimiento"
    spec = plan_config.DISCIPLINE_CATALOG[plan_type]

    state_profile = athlete_state.compute_athlete_state(
        user_id=user_id,
        ref_date=today,
        goal_cfg=cfg,
    )

    effective_carrera = carrera_obj
    if cfg.get("race_date") and (not isinstance(effective_carrera, dict) or not effective_carrera.get("activo")):
        effective_carrera = {
            "nombre": cfg.get("race_name") or spec["label"],
            "fecha": str(cfg["race_date"])[:10],
            "distancia_km": float(cfg.get("distance_km") or spec.get("km") or 10.0),
            "discipline": plan_type,
            "elevation_gain_m": cfg.get("elevation_gain_m"),
            "elevation_loss_m": cfg.get("elevation_loss_m"),
            "activo": True,
        }
    metrics = _calcular_fase_y_tendencia(history, effective_carrera)

    # Fuente única de carga: exclusivamente actividades reales efectuadas en Lunes-Domingo
    completed_by_date: dict = {}
    week_run_km = 0.0
    week_bike_km = 0.0
    week_strength_sessions = 0
    week_elev_gain_m = 0.0
    for act in history:
        f_str = (act.get("fecha") or "")[:10]
        if f_str:
            completed_by_date.setdefault(f_str, []).append(act)
            if monday_str <= f_str <= sunday_str:
                tipo_a = act.get("tipo", "")
                if tipo_a == "Carrera":
                    week_run_km += float(act.get("distancia_km") or 0)
                    week_elev_gain_m += float(act.get("elevation_gain") or 0)
                elif tipo_a == "Ciclismo":
                    week_bike_km += float(act.get("distancia_km") or 0)
                elif tipo_a == "Fuerza":
                    week_strength_sessions += 1

    base_vol = state_profile.get("base_volumen") or {}
    avg_4w_km = float(base_vol.get("run_weekly_avg_4w_km") or 0.0)
    avg_8w_km = float(base_vol.get("run_weekly_avg_8w_km") or 0.0)
    recent_weekly = avg_4w_km if avg_4w_km > 0 else avg_8w_km
    fat_estado = str((state_profile.get("fatiga") or {}).get("estado") or "baja")

    thr_info = state_profile.get("threshold_pace") or {}
    threshold_confirmed = bool(thr_info.get("confirmed") and thr_info.get("confirmed_sec"))
    threshold_sec = float(thr_info["confirmed_sec"]) if threshold_confirmed else None

    # Ritmo real reciente (para estimar duración orientativa cuando no hay umbral confirmado; nunca prescribe ritmo)
    recent_paces = [
        (float(a["duracion_minutos"]) * 60.0) / float(a["distancia_km"])
        for a in history
        if a.get("tipo") == "Carrera" and float(a.get("distancia_km") or 0) >= 2.0 and float(a.get("duracion_minutos") or 0) >= 10.0
    ]
    fallback_pace_sec = (sum(recent_paces) / len(recent_paces)) if recent_paces else 360.0
    fallback_pace_sec = max(270.0, min(480.0, fallback_pace_sec))

    last_load_real = float(base_vol.get("last_load_week_km_real") or 0.0)
    load_avg_4w = float(base_vol.get("load_weeks_avg_4w_km") or recent_weekly or 0.0)
    prev_load_km = float(cfg["last_load_week_km"]) if cfg.get("last_load_week_km") else None

    cycle_info = plan_config.compute_cycle_phase_and_readiness_warnings(
        discipline=plan_type,
        today=today,
        race_date_str=(effective_carrera.get("fecha") if isinstance(effective_carrera, dict) else None),
        recent_weekly_km=(max(prev_load_km or 0.0, last_load_real) or recent_weekly),
        last_load_week_km=prev_load_km or last_load_real or None,
        consecutive_load_weeks=base_vol.get("consecutive_load_weeks"),
        fatigue_level=fat_estado,
        tsb=(state_profile.get("fatiga") or {}).get("tsb"),
        plan_start_date=cfg.get("plan_start_date"),
        is_first_week=(False if prev_load_km is not None else None),
    )
    phase = cycle_info["phase"]
    is_taper = bool(cycle_info["is_taper"])
    is_deload = bool(cycle_info["is_deload"])
    dias_carrera = cycle_info.get("days_to_race")
    metrics["fase_actual"] = cycle_info["phase_label"]
    metrics["dias_para_carrera"] = dias_carrera

    # Techo blando por disciplina: max(techo disciplina, 1.1 x media de carga) para no recortar corredores fuertes
    recent_longest_km = float(base_vol.get("ref_long_run_km_8w") or base_vol.get("longest_run_km_8w") or 0.0)
    recent_longest_min = float(base_vol.get("ref_long_run_min_8w") or base_vol.get("longest_run_min_8w") or 0.0)
    soft_ceilings = plan_config.get_soft_discipline_ceilings(
        plan_type, load_avg_4w_km=load_avg_4w, ref_long_km=recent_longest_km
    )
    max_wk_km = float(soft_ceilings["max_weekly_km"] or spec["max_weekly_km"])

    # Base de progresión = última semana de CARGA completa (del plan o historial real), nunca media deprimida por descargas
    anchor_km = max(prev_load_km or 0.0, last_load_real)
    if anchor_km <= 0:
        anchor_km = recent_weekly
    prev_ref_km = prev_load_km if prev_load_km is not None else (last_load_real if last_load_real > 0 else recent_weekly)

    data_confidence = str(state_profile.get("data_confidence") or state_profile.get("nivel_confianza") or "media")
    conf_details = state_profile.get("data_confidence_details") or {}
    trailing_zero_weeks = int(conf_details.get("trailing_zero_weeks") or base_vol.get("trailing_zero_weeks") or 0)
    last_garmin_sync_at = conf_details.get("last_garmin_sync_at")
    garmin_sync_days_ago = conf_details.get("garmin_sync_days_ago")
    typical_non_long_km = float(base_vol.get("typical_non_long_km") or 0.0)
    gap_conf = cfg.get("gap_confirmation")

    medical_case = plan_config.detect_medical_case(cfg.get("medical_condition"), cfg.get("injury_status"))
    sustained_peak_km = float(base_vol.get("sustained_peak_km") or 0.0)
    acwr_val = (state_profile.get("fatiga") or {}).get("acwr")
    manual_curr_wk = cfg.get("manual_current_weekly_km")
    manual_curr_long = cfg.get("manual_current_long_km")

    unconfirmed_gap = False
    confirmed_layoff_weeks = 0
    layoff_easy_only = False
    if manual_curr_wk is not None and float(manual_curr_wk) > 0:
        anchor_km = float(manual_curr_wk)
    elif 1 <= trailing_zero_weeks <= 2 and last_load_real > 0 and prev_load_km is None:
        if gap_conf == "stopped":
            confirmed_layoff_weeks = trailing_zero_weeks
            anchor_km = round(max(9.0, (sustained_peak_km or last_load_real) * plan_config.layoff_factor_for_weeks(trailing_zero_weeks)), 1)
            layoff_easy_only = True
        elif gap_conf == "unsynced":
            anchor_km = last_load_real
        else:
            unconfirmed_gap = True
            anchor_km = round(last_load_real * 0.9, 1)
    elif trailing_zero_weeks >= 3 and sustained_peak_km >= 15.0 and prev_load_km is None and gap_conf != "unsynced":
        confirmed_layoff_weeks = trailing_zero_weeks
        anchor_km = round(max(9.0, sustained_peak_km * plan_config.layoff_factor_for_weeks(trailing_zero_weeks)), 1)
        layoff_easy_only = True
    else:
        is_layoff_return = bool(
            sustained_peak_km >= 15.0
            and recent_weekly > 0
            and recent_weekly < (0.60 * sustained_peak_km)
            and prev_load_km is None
        )
        if is_layoff_return:
            anchor_km = recent_weekly
    if manual_curr_long is not None and float(manual_curr_long) > 0:
        recent_longest_km = float(manual_curr_long)

    reload_active = bool(
        not medical_case
        and not cfg.get("has_injury")
        and not str(cfg.get("injury_status") or "").strip()
        and fat_estado != "alta"
        and (acwr_val is None or float(acwr_val) < 1.35)
        and sustained_peak_km >= 15.0
        and anchor_km > 0
        and (
            layoff_easy_only
            or (anchor_km < (0.60 * sustained_peak_km) and round(anchor_km, 1) < round(0.70 * sustained_peak_km, 1))
        )
    )

    if not cfg.get("cycle_base_km") and anchor_km > 0:
        cfg["cycle_base_km"] = round(anchor_km, 1)
    cycle_base_km = float(cfg.get("cycle_base_km") or anchor_km or 0.0)
    low_10k_base = (plan_type == "10k" and cycle_base_km > 0.0 and cycle_base_km < 20.0)
    if low_10k_base:
        max_wk_km = min(max_wk_km, round(cycle_base_km * 1.8, 1))
    if reload_active:
        load_growth_factor = 1.12
    elif data_confidence == "baja":
        load_growth_factor = 1.05
    elif low_10k_base:
        load_growth_factor = 1.07
    else:
        load_growth_factor = 1.09

    _easy_p_info = plan_config.compute_zone_pace_range(None if bool(spec.get("is_mountain")) else threshold_sec, "suave")
    easy_pace_sec = float(_easy_p_info["mid_sec"]) if _easy_p_info else float(fallback_pace_sec or 360.0)
    _min_nl_km = max(
        3.0,
        round((20.0 * 60.0) / max(240.0, min(540.0, easy_pace_sec)), 1),
        round(0.6 * typical_non_long_km, 1),
    )
    avail_set_pre = {int(d) for d in (cfg.get("available_days") or [0, 1, 2, 3, 4, 5]) if 0 <= int(d) <= 6}
    if not avail_set_pre:
        avail_set_pre = {0, 1, 2, 3, 4, 5}
    prev_runs_count = cfg.get("last_load_runs_count")
    _est_long_for_step = float(cfg.get("last_load_long_km") or recent_longest_km or round(anchor_km * 0.38, 1))
    step_up_five = bool(
        not is_deload
        and phase not in ("post_carrera", "carrera")
        and fat_estado != "alta"
        and prev_runs_count == 4
        and len(avail_set_pre) >= 5
        and ((anchor_km - _est_long_for_step) / 4.0) >= _min_nl_km
        and not cfg.get("manual_run_km")
    )

    if medical_case:
        base_weekly_km = min(recent_weekly or 9.0, 9.0)
    elif cfg.get("manual_run_km"):
        base_weekly_km = min(max_wk_km, float(cfg["manual_run_km"]))
    elif unconfirmed_gap or layoff_easy_only:
        base_weekly_km = min(max_wk_km, round(anchor_km, 1))
    elif is_deload and anchor_km > 0:
        base_weekly_km = min(max_wk_km, anchor_km)
    elif anchor_km > 0:
        if fat_estado == "alta":
            base_weekly_km = min(max_wk_km, round(anchor_km * 0.85, 1))
        elif step_up_five:
            # No subir salidas (4->5) y volumen a la vez: mantener km esta semana
            base_weekly_km = min(max_wk_km, round(anchor_km, 1))
        else:
            base_weekly_km = min(max_wk_km, round(anchor_km * load_growth_factor, 1))
            if not reload_active and manual_curr_wk is None:
                if prev_load_km is not None and load_avg_4w > 0:
                    safety_ceil = round(load_avg_4w * 1.25, 1)
                    base_weekly_km = min(base_weekly_km, safety_ceil)
                elif prev_load_km is None and recent_weekly > 0:
                    safety_ceil = round(recent_weekly * 1.18, 1)
                    base_weekly_km = min(base_weekly_km, safety_ceil)
    else:
        base_weekly_km = min(max_wk_km, 9.0)

    if not is_deload and phase not in ("post_carrera", "carrera"):
        cfg["last_load_week_km"] = base_weekly_km

    deload_factor = 1.0
    if phase == "post_carrera":
        deload_factor = 0.55
    elif is_taper:
        deload_factor = 0.65 if (dias_carrera is not None and dias_carrera <= 7) else 0.80
    elif cycle_info["is_periodic_deload"]:
        deload_factor = 0.78
    effective_weekly_km = round(base_weekly_km * deload_factor, 1)

    warnings: List[str] = list(cycle_info.get("warnings") or [])
    for age_adv in plan_config.evaluate_age_and_sex_advisories(cfg.get("age"), cfg.get("sex")):
        if age_adv not in warnings:
            warnings.append(age_adv)
    if unconfirmed_gap:
        warnings.append(
            f"Hueco sin confirmar en las últimas {trailing_zero_weeks} semanas (0 km). "
            "Partimos de tu última carga real × 0,9 sin penalizarte: confirma si has parado ('He parado') "
            "o si no estaba sincronizado ('No estaba sincronizado') en 'Tu punto de partida'."
        )
    if garmin_sync_days_ago is not None and garmin_sync_days_ago > 7:
        warnings.append(
            f"Última sincronización de Garmin hace {garmin_sync_days_ago} días ({last_garmin_sync_at}): "
            "sincroniza tu reloj para mantener los datos al día."
        )
    if data_confidence == "baja" and not medical_case and not reload_active and not unconfirmed_gap:
        low_conf_msg = (
            "Confianza de datos baja: no extrapolamos progresión agresiva (máx. +5 %/sem). "
            "Puedes indicar tus km semanales y tirada larga actuales en 'Tu punto de partida'."
        )
        if low_conf_msg not in warnings:
            warnings.append(low_conf_msg)
    if reload_active:
        reload_msg = (
            f"Recarga acelerada controlada tras parón: tu pico sostenido previo fue {sustained_peak_km:.1f} km/sem; "
            f"subimos +13 %/sem hasta ~70 % ({round(0.70 * sustained_peak_km, 1):.1f} km/sem) antes de volver a +8–10 %/sem."
        )
        if reload_msg not in warnings:
            warnings.append(reload_msg)
    if manual_curr_wk is not None and recent_weekly > 0 and abs(float(manual_curr_wk) - recent_weekly) > (0.40 * recent_weekly):
        warnings.append(
            f"Tu valor manual ({float(manual_curr_wk):.1f} km/sem) difiere más de un 40 % de los datos reales ({recent_weekly:.1f} km/sem). Mandan tus datos manuales."
        )
    if manual_curr_long is not None and float(base_vol.get("ref_long_run_km_8w") or 0.0) > 0:
        real_l = float(base_vol["ref_long_run_km_8w"])
        if abs(float(manual_curr_long) - real_l) > (0.40 * real_l):
            warnings.append(
                f"Tu tirada larga manual ({float(manual_curr_long):.1f} km) difiere más de un 40 % de los datos reales ({real_l:.1f} km). Mandan tus datos manuales."
            )
    has_injury = bool(cfg.get("has_injury") or str(cfg.get("injury_status") or "").strip() or medical_case)
    if medical_case:
        effective_weekly_km = min(effective_weekly_km, 9.0)
        warnings.append(
            f"Caso médico detectado ({medical_case}): consulta con un médico especialista antes de entrenar. "
            "El algoritmo no prescribe progresión en estas situaciones."
        )
    elif has_injury:
        effective_weekly_km = round(effective_weekly_km * 0.80, 1)
        warnings.append(
            "Molestia o lesión activa registrada: se han suprimido series, cuestas y bajadas. Consulta a un profesional antes de retomar intensidad."
        )

    is_mountain = bool(spec.get("is_mountain"))
    mtn_plan = plan_config.compute_mountain_elevation_plan(
        discipline=plan_type,
        race_elev_gain_m=cfg.get("elevation_gain_m"),
        recent_elev_4w_avg_m=float(base_vol.get("elev_gain_weekly_avg_4w_m") or 0.0),
        recent_elev_8w_avg_m=float(base_vol.get("elev_gain_weekly_avg_8w_m") or 0.0),
        phase=phase,
        is_deload=is_deload,
        fatigue_level=fat_estado,
        has_injury=has_injury,
        no_running_base=bool(state_profile.get("no_running_base") or state_profile.get("no_history")),
        accessible_terrain=list(cfg.get("accessible_terrain") or ["monte", "cuestas"]),
        last_load_week_elev_m=cfg.get("last_load_week_elev_m"),
        real_elev_this_week_m=week_elev_gain_m,
        weeks_to_race=cycle_info.get("weeks_to_race"),
        taper_weeks=int(spec.get("taper_weeks") or 0),
        last_load_week_elev_real=float(base_vol.get("last_load_week_elev_m_real") or 0.0),
        deload_factor=deload_factor,
    )
    for mw in (mtn_plan.get("warnings") or []):
        if mw not in warnings:
            warnings.append(mw)
    _start_elev_for_roadmap = max(
        float(cfg.get("last_load_week_elev_m") or 0.0),
        float(base_vol.get("last_load_week_elev_m_real") or 0.0),
        float(base_vol.get("elev_gain_weekly_avg_4w_m") or 0.0),
    )
    if is_mountain and not is_deload and phase != "post_carrera" and mtn_plan.get("base_load_elev_m"):
        cfg["last_load_week_elev_m"] = mtn_plan["base_load_elev_m"]

    roadmap = plan_config.build_training_roadmap(
        discipline=plan_type,
        today=today,
        race_date_str=(effective_carrera.get("fecha") if isinstance(effective_carrera, dict) else None),
        start_load_km=(anchor_km if anchor_km > 0 else 9.0),
        start_long_km=recent_longest_km,
        load_avg_4w_km=load_avg_4w,
        start_elev_m=_start_elev_for_roadmap,
        race_elev_m=cfg.get("elevation_gain_m"),
        available_days=list(cfg.get("available_days") or [0, 1, 2, 3, 4, 5]),
        consecutive_load_weeks=int(base_vol.get("consecutive_load_weeks") or 0),
        fatigue_level=fat_estado,
        tsb=(state_profile.get("fatiga") or {}).get("tsb"),
        no_running_base=bool(state_profile.get("no_running_base") or state_profile.get("no_history")),
        has_injury=has_injury,
        easy_pace_sec=easy_pace_sec,
        data_confidence=data_confidence,
        medical_case=medical_case,
        sustained_peak_km=sustained_peak_km,
        acwr=acwr_val,
        typical_non_long_km=typical_non_long_km,
        unconfirmed_gap=(unconfirmed_gap or layoff_easy_only),
    )
    if roadmap.get("viability_warning") and roadmap["viability_warning"] not in warnings:
        warnings.append(roadmap["viability_warning"])

    goal_bike_km = float(cfg.get("goal_bike_km") if cfg.get("goal_bike_km") is not None else spec["default_bike_km"])
    goal_strength_sessions = int(cfg.get("goal_strength_sessions") if cfg.get("goal_strength_sessions") is not None else 2)

    max_long_cap = (
        float(soft_ceilings["max_long_km"])
        if soft_ceilings.get("max_long_km") is not None
        else round(max_wk_km * 0.45, 1)
    )
    prev_load_long_km = float(cfg.get("last_load_long_km") or 0.0)
    prev_load_long_min = float(cfg.get("last_load_long_min") or 0.0)

    # Regla: el +10 % semanal manda sobre el 45 %. Si la larga reciente ya supera el 45 %,
    # se relaja el límite al porcentaje real (máx. 60 %) y se avisa sin inflar el volumen semanal.
    effective_long_pct = 0.45
    if effective_weekly_km > 0 and recent_longest_km > 0:
        recent_long_share = recent_longest_km / effective_weekly_km
        if recent_long_share > 0.45:
            effective_long_pct = min(0.60, recent_long_share)
            if not is_deload and phase != "post_carrera" and not has_injury:
                warnings.append(
                    f"Tu tirada larga reciente ({recent_longest_km:.1f} km) supone el {round(recent_long_share * 100)}% "
                    f"del volumen semanal (>45 %): relajamos ese tope al {round(effective_long_pct * 100)}% (máx. 60 %) "
                    "para respetar el límite de +10 % semanal."
                )
    max_long_by_pct = round(effective_weekly_km * effective_long_pct, 1)

    if cycle_info["is_periodic_deload"] or (is_taper and (dias_carrera is None or dias_carrera > 7)):
        ref_long = prev_load_long_km if prev_load_long_km > 0 else max(recent_longest_km, round(base_weekly_km * 0.38, 1))
        target_deload_long = round(ref_long * 0.75, 1)
        floor_recent = round(recent_longest_km * 0.70, 1) if recent_longest_km > 0 else 0.0
        ceil_load = round(ref_long * 0.80, 1) if prev_load_long_km > 0 else max_long_cap
        larga_km = min(max_long_cap, max_long_by_pct, max(floor_recent, min(ceil_load, target_deload_long)))
    elif not is_deload and phase != "post_carrera" and not has_injury:
        anchor_long_km = max(prev_load_long_km, recent_longest_km)
        if anchor_long_km > 0:
            max_long_10pct = round(anchor_long_km * 1.10, 1)
            target_long = round(anchor_long_km * (0.90 if fat_estado == "alta" else 1.08), 1)
            larga_km = min(max_long_cap, max_long_by_pct, max_long_10pct, target_long)
        else:
            larga_km = min(max_long_cap, max_long_by_pct, round(effective_weekly_km * 0.38, 1))
        cfg["last_load_long_km"] = larga_km
    else:
        larga_km = min(max_long_cap, max_long_by_pct, round(effective_weekly_km * 0.38, 1))
    avail_set = {int(d) for d in (cfg.get("available_days") or [0, 1, 2, 3, 4, 5]) if 0 <= int(d) <= 6}
    if not avail_set:
        avail_set = {0, 1, 2, 3, 4, 5}
    long_day = int(cfg.get("long_run_day", 5))
    if long_day not in avail_set:
        long_day = max(avail_set)
    max_min_day = int(cfg.get("max_minutes_per_day") or 60)

    dist_info = plan_config.compute_run_session_distribution(
        effective_weekly_km,
        larga_km,
        len(avail_set),
        easy_pace_sec=easy_pace_sec,
        has_injury=has_injury,
        phase=phase,
        is_taper=is_taper,
        days_to_race=dias_carrera,
        plan_type=plan_type,
        allow_five_runs=(prev_runs_count is None or prev_runs_count >= 5 or step_up_five),
        typical_non_long_km=typical_non_long_km,
    )
    use_five_runs = bool(dist_info["use_five_runs"])
    use_four_runs = bool(dist_info["use_four_runs"])
    if not is_deload and phase not in ("post_carrera", "carrera") and not has_injury and plan_type != "ciclismo":
        cfg["last_load_runs_count"] = int(dist_info["runs_count"])
    calidad_km = float(dist_info["calidad_km"])
    rodaje_km = float(dist_info["rodaje_km"])
    rodaje2_km = float(dist_info["rodaje2_km"])
    rodaje3_km = float(dist_info["rodaje3_km"])
    bici_media_km = max(15.0, round(goal_bike_km * 0.45, 1)) if goal_bike_km > 0 else 0.0
    bici_larga_km = max(20.0, round(goal_bike_km * 0.55, 1)) if goal_bike_km > 0 else 0.0

    def _cap_dur(val: int) -> int:
        return max(20, min(max_min_day, int(val)))

    day_names = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
    plan_tag = spec["label"].replace("Plan ", "")

    # Asignación determinista por días disponibles (respetando long_run_day, descanso y lesión)
    other_days = [i for i in sorted(avail_set) if i != long_day]
    slot_by_day: dict = {}
    no_history_onboarding = bool(
        (state_profile.get("no_running_base") or state_profile.get("no_history"))
        and not cfg.get("manual_run_km")
        and plan_type != "ciclismo"
    )

    if no_history_onboarding:
        # Regla #3 y Corrección 4/5: Sin base de carrera -> no aplicar porcentajes sobre cero.
        # Empezar con 3 sesiones suaves de 20-30 min (caminar-correr), sin objetivo de D+,
        # con fases compatibles con el generador de eventos de Intervals.icu.
        effective_weekly_km = 9.0
        base_weekly_km = 9.0
        avail_sorted = sorted(avail_set)
        if len(avail_sorted) >= 3:
            step_idxs = [avail_sorted[0], avail_sorted[len(avail_sorted) // 2], avail_sorted[-1]]
        else:
            step_idxs = list(avail_sorted)
        for s_idx in step_idxs:
            dur_walk = min(25, max(20, max_min_day))
            slot_by_day[s_idx] = {
                "tipo": "Carrera",
                "titulo": "Inicio Suave Caminar-Correr (25 min)",
                "detalle": "Sin base reciente de carrera: alterna 2 min trote muy suave + 2 min caminar cómodo (sin D+ objetivo).",
                "opcional": False,
                "duracion_min": dur_walk,
                "distancia_km": 3.0,
                "zona_objetivo": "Z1–Z2 Suave (RPE 3-4)",
                "phases": [
                    {"name": "Caminar Activación", "type": "WARMUP", "duration_seconds": 300, "zone": "Z1", "target_zone": "RPE 2-3"},
                    {"name": "Bloque Caminar Correr Suave", "type": "WORK", "duration_seconds": max(600, (dur_walk - 10) * 60), "zone": "Z1-Z2", "target_zone": "RPE 3-4"},
                    {"name": "Vuelta a la Calma Caminando", "type": "COOLDOWN", "duration_seconds": 300, "zone": "Z1", "target_zone": "RPE 2"},
                ],
            }
        for q_msg in state_profile.get("onboarding_questions") or []:
            if q_msg not in warnings:
                warnings.append(q_msg)
    elif plan_type == "ciclismo":
        slot_by_day[long_day] = {
            "tipo": "Ciclismo",
            "titulo": f"Gran Fondo en Ruta ({bici_larga_km} km)",
            "detalle": "Salida larga de ciclismo en ruta con cadencia controlada.",
            "opcional": False,
            "duracion_min": 110,
            "distancia_km": bici_larga_km,
            "zona_objetivo": "Z2–Z3 Fondo",
            "phases": _build_cardio_phases("bici", 110),
        }
        if len(other_days) >= 1:
            d_med = _cap_dur(65)
            slot_by_day[other_days[0]] = {
                "tipo": "Ciclismo",
                "titulo": f"Fondo Aeróbico Bici ({bici_media_km} km)",
                "detalle": "Cadencia ágil 85–95 rpm en zona aeróbica.",
                "opcional": False,
                "duracion_min": d_med,
                "distancia_km": bici_media_km,
                "zona_objetivo": "Z2–Z3 Aeróbico",
                "phases": _build_cardio_phases("bici", d_med),
            }
        if len(other_days) >= 2:
            d_run, rodaje_adj_km = _estimate_session_duration_min(rodaje_km, "suave", threshold_sec, fallback_pace_sec, max_min_cap=max_min_day)
            slot_by_day[other_days[1]] = {
                "tipo": "Carrera",
                "titulo": f"Rodaje Complementario ({rodaje_adj_km} km)",
                "detalle": "Carrera suave para mantener base de carrera.",
                "opcional": False,
                "duracion_min": d_run,
                "distancia_km": rodaje_adj_km,
                "zona_objetivo": _zone_lbl("suave", "Z2 Base"),
                "phases": _build_cardio_phases("base", d_run, threshold_sec=threshold_sec),
            }
        str_left = goal_strength_sessions
        for idx_o in other_days[2:]:
            if str_left > 0:
                slot_by_day[idx_o] = {
                    "tipo": "Fuerza",
                    "titulo": "Fuerza Funcional (Opcional)",
                    "detalle": "25–30 min • Mancuernas 5 kg y cintas elásticas.",
                    "opcional": True,
                    "duracion_min": min(30, max_min_day),
                    "distancia_km": 0.0,
                    "zona_objetivo": "Fuerza Funcional",
                    "ejercicios": _build_fuerza_exercises("core_pierna" if str_left == 1 else "upper"),
                }
                str_left -= 1
    else:
        # En montaña se prescribe por tiempo, esfuerzo/pulso (RPE) y D+, nunca por ritmo
        session_thresh_sec = None if is_mountain else threshold_sec

        def _zone_lbl(zone_key: str, default_lbl: str) -> str:
            p_rng = plan_config.compute_zone_pace_range(session_thresh_sec, zone_key)
            return f"{p_rng['pace_range_str']} /km" if p_rng else f"{default_lbl} (RPE/Pulso)"

        long_cap = int(spec.get("max_long_min") or max(max_min_day, 150))
        if has_injury:
            long_cap_eff = 45
        elif phase == "post_carrera" or (is_taper and dias_carrera is not None and dias_carrera <= 7):
            long_cap_eff = 40
        elif is_deload:
            long_cap_eff = max(60, int(round(long_cap * 0.80)))
        else:
            long_cap_eff = long_cap
        long_dur, larga_adj_km = _estimate_session_duration_min(
            larga_km,
            "suave",
            session_thresh_sec,
            fallback_pace_sec,
            max_min_cap=long_cap_eff,
        )
        if not is_deload and phase != "post_carrera" and not has_injury and recent_longest_min > 0:
            min_floor_90 = int(math.ceil(recent_longest_min * 0.90))
            min_ceil_110 = int(math.floor(recent_longest_min * 1.10))
            if is_mountain:
                target_mtn_min = int(round(recent_longest_min * (0.90 if fat_estado == "alta" else 1.05)))
                long_dur = min(long_cap_eff, max(min(long_cap_eff, min_floor_90), min(min_ceil_110, max(long_dur, target_mtn_min))))
            else:
                long_dur = min(long_cap_eff, max(long_dur, min(long_cap_eff, min_floor_90)))
            cfg["last_load_long_min"] = long_dur
        elif (cycle_info["is_periodic_deload"] or (is_taper and (dias_carrera is None or dias_carrera > 7))) and (recent_longest_min > 0 or prev_load_long_min > 0):
            ref_min = prev_load_long_min if prev_load_long_min > 0 else recent_longest_min
            deload_min_target = int(round(ref_min * 0.75))
            deload_min_floor = int(round(recent_longest_min * 0.70)) if recent_longest_min > 0 else 0
            deload_min_ceil = int(round(ref_min * 0.80))
            if is_mountain:
                long_dur = min(long_cap_eff, max(deload_min_floor, min(deload_min_ceil, deload_min_target)))
        race_elev_target = int(mtn_plan.get("race_elev_gain_m") or cfg.get("elevation_gain_m") or 600)
        high_elev_trail = race_elev_target >= 1000
        if is_mountain:
            long_elev_m = int(mtn_plan.get("long_run_elev_m") or 0)
            if has_injury or phase == "post_carrera":
                long_title = f"Rodaje Suave Controlado ({long_dur} min)"
                long_detail = "Sin cambios bruscos ni bajadas exigentes por molestia o recuperación."
                long_elev_m = 0
            elif mtn_plan.get("has_outdoor_hills", True):
                if high_elev_trail:
                    long_title = f"Tirada Alta Montaña {plan_tag} ({long_dur} min · +{long_elev_m} m D+)"
                    long_detail = (
                        f"Subidas largas sostenidas con caminar rápido en pendiente fuerte (power-hiking) "
                        f"y bajada técnica prolongada · Pico carrera {race_elev_target} m D+."
                    )
                else:
                    long_title = f"Tirada Trail Corrible {plan_tag} ({long_dur} min · +{long_elev_m} m D+)"
                    long_detail = (
                        f"Terreno ondulado ágil con transiciones subida-llano y bajada fluida controlada · "
                        f"Pico carrera {race_elev_target} m D+."
                    )
            else:
                alt_lbl = (
                    "Cinta/Escaleras"
                    if mtn_plan.get("terrain_mode") == "cinta_escaleras"
                    else ("Escaleras" if mtn_plan.get("terrain_mode") == "escaleras" else "Cinta Inclinada")
                )
                long_title = f"Tirada D+ en {alt_lbl} ({long_dur} min · +{long_elev_m} m D+)"
                long_detail = (
                    "Bloques de subida continua con caminar rápido en pendiente. "
                    "Nota: este trabajo no sustituye el entrenamiento de bajada."
                )
            long_zone = (
                f"Z2–Z3 Esfuerzo / Pulso (RPE 5-6) · +{long_elev_m} m D+"
                if long_elev_m > 0
                else "Z1–Z2 Suave (RPE 3-4)"
            )
            slot_by_day[long_day] = {
                "tipo": "Carrera",
                "titulo": long_title,
                "detalle": long_detail,
                "opcional": False,
                "duracion_min": long_dur,
                "distancia_km": larga_adj_km,
                "desnivel_objetivo_m": long_elev_m,
                "zona_objetivo": long_zone,
                "phases": _build_cardio_phases("base" if (has_injury or phase == "post_carrera") else "larga", long_dur, threshold_sec=None),
            }
        else:
            slot_by_day[long_day] = {
                "tipo": "Carrera",
                "titulo": f"Rodaje Suave Controlado ({larga_adj_km} km)" if (has_injury or phase == "post_carrera") else f"Tirada Larga {plan_tag} ({larga_adj_km} km)",
                "detalle": (
                    "Sin cambios bruscos ni bajadas exigentes por molestia o recuperación."
                    if (has_injury or phase == "post_carrera")
                    else (
                        f"Resistencia aeróbica progresiva enfocada a {spec['label']} ({cycle_info['phase_label']})."
                        + (
                            f" ⚠️ Supone >45 % del volumen semanal ({round((larga_adj_km / effective_weekly_km) * 100)} %): se relaja ese tope para respetar el +10 % semanal."
                            if (effective_weekly_km > 0 and (larga_adj_km / effective_weekly_km) > 0.45)
                            else ""
                        )
                    )
                ),
                "opcional": False,
                "duracion_min": long_dur,
                "distancia_km": larga_adj_km,
                "desnivel_objetivo_m": 0,
                "zona_objetivo": _zone_lbl("suave", "Z1–Z2 Suave" if has_injury else "Z2–Z3 Fondo"),
                "phases": _build_cardio_phases("base" if (has_injury or phase == "post_carrera") else "larga", long_dur, threshold_sec=session_thresh_sec),
            }

        if len(other_days) >= 1 and calidad_km >= 3.0:
            # Respetar al menos 48h entre calidad y tirada larga cuando haya días disponibles
            spaced_days = [d_i for d_i in other_days if min(abs(d_i - long_day), 7 - abs(d_i - long_day)) >= 2]
            idx_q = spaced_days[-1] if spaced_days else (other_days[-1] if len(other_days) >= 2 else other_days[0])
            if has_injury or phase == "post_carrera" or fat_estado == "alta" or layoff_easy_only:
                q_km = round(calidad_km, 1) if layoff_easy_only else round(calidad_km * 0.85, 1)
                q_dur, q_adj_km = _estimate_session_duration_min(q_km, "suave", session_thresh_sec, fallback_pace_sec, max_min_cap=_cap_dur(50))
                slot_by_day[idx_q] = {
                    "tipo": "Carrera",
                    "titulo": f"Rodaje Suave Aeróbico ({q_dur} min)" if is_mountain else f"Rodaje Suave Aeróbico ({q_adj_km} km)",
                    "detalle": (
                        "Vuelta progresiva tras parón: todo a ritmo fácil."
                        if layoff_easy_only
                        else "Series y cuestas suprimidas por recuperación/molestia · Esfuerzo muy cómodo."
                    ),
                    "opcional": False,
                    "duracion_min": q_dur,
                    "distancia_km": q_adj_km,
                    "desnivel_objetivo_m": 0,
                    "zona_objetivo": _zone_lbl("suave", "Z1–Z2 Suave"),
                    "phases": _build_cardio_phases("base", q_dur, threshold_sec=session_thresh_sec),
                }
            elif is_deload:
                q_km = min(calidad_km, max(_min_nl_km, round(calidad_km * 0.80, 1))) if calidad_km >= _min_nl_km else round(calidad_km * 0.70, 1)
                q_dur, q_adj_km = _estimate_session_duration_min(q_km, "media", session_thresh_sec, fallback_pace_sec, max_min_cap=_cap_dur(35))
                if q_adj_km < 3.0 or q_dur < 20:
                    q_adj_km = max(3.0, round(_min_nl_km, 1)) if calidad_km >= 3.0 else round(calidad_km, 1)
                    q_dur, q_adj_km = _estimate_session_duration_min(q_adj_km, "suave", session_thresh_sec, fallback_pace_sec, max_min_cap=_cap_dur(35))
                mtn_deload_elev = int(mtn_plan.get("hill_session_elev_m") or 0) if is_mountain else 0
                slot_by_day[idx_q] = {
                    "tipo": "Carrera",
                    "titulo": (
                        f"Activación Montaña ({q_dur} min · +{mtn_deload_elev} m D+)"
                        if is_mountain
                        else (f"Activación Pre-Carrera ({q_adj_km} km)" if is_taper else f"Rodaje Descarga con Cambios ({q_adj_km} km)")
                    ),
                    "detalle": "Cambios cortos controlados para mantener chispa sin acumular fatiga.",
                    "opcional": False,
                    "duracion_min": q_dur,
                    "distancia_km": q_adj_km,
                    "desnivel_objetivo_m": mtn_deload_elev,
                    "zona_objetivo": (
                        f"Z3 Activación (RPE 5-6) · +{mtn_deload_elev} m D+"
                        if is_mountain and mtn_deload_elev > 0
                        else _zone_lbl("media", "Z3 Activación")
                    ),
                    "phases": _build_cardio_phases("calidad", q_dur, threshold_sec=session_thresh_sec, quality_zone="media"),
                }
            elif is_mountain:
                hill_elev_m = int(mtn_plan.get("hill_session_elev_m") or 0)
                q_zone = "umbral" if phase == "especifica" else "media"
                q_dur, q_adj_km = _estimate_session_duration_min(calidad_km, q_zone, None, fallback_pace_sec, max_min_cap=max_min_day)
                if mtn_plan.get("has_outdoor_hills", True):
                    if phase == "base":
                        if high_elev_trail:
                            q_title = f"Cuestas Sostenidas & Power-Hiking ({q_dur} min · +{hill_elev_m} m D+)"
                            q_detail = "Subidas continuas en pendiente media-fuerte alternando trote y caminar rápido + bajada controlada."
                        else:
                            q_title = f"Cuestas Cortas & Agilidad ({q_dur} min · +{hill_elev_m} m D+)"
                            q_detail = "Cuestas cortas explosivas (8–10 × 20–30 s) con bajada suave y transiciones rápidas al llano."
                    elif phase == "construccion":
                        if high_elev_trail:
                            q_title = f"Subidas Largas & Power-Hiking ({q_dur} min · +{hill_elev_m} m D+)"
                            q_detail = "Bloques largos de subida sostenida en Z3–Z4 (RPE/pulso) + técnica de bajada prolongada."
                        else:
                            q_title = f"Cambios en Terreno Ondulado ({q_dur} min · +{hill_elev_m} m D+)"
                            q_detail = "Repeticiones en cuestas corribles (Z3–Z4 por pulso/RPE) + bajadas fluidas."
                    else:
                        if high_elev_trail:
                            q_title = f"Simulación Alta Montaña & Bajada Técnica ({q_dur} min · +{hill_elev_m} m D+)"
                            q_detail = "Subidas largas en pendiente dura + caminar rápido en tramos >15 % + bloques de bajada técnica."
                        else:
                            q_title = f"Simulación Trail Corrible ({q_dur} min · +{hill_elev_m} m D+)"
                            q_detail = "Ritmo sostenido en subidas moderadas + transiciones rápidas en llano y bajada."
                else:
                    alt_lbl = (
                        "Cinta Inclinada / Escaleras"
                        if mtn_plan.get("terrain_mode") == "cinta_escaleras"
                        else ("Escaleras" if mtn_plan.get("terrain_mode") == "escaleras" else "Cinta Inclinada")
                    )
                    q_title = f"Desnivel en {alt_lbl} ({q_dur} min · +{hill_elev_m} m D+)"
                    q_detail = (
                        f"Intervalos de subida en {alt_lbl.lower()} (pendiente 8–12 %, caminar rápido si sube pulso) · "
                        "No sustituye el entrenamiento de bajada."
                    )
                slot_by_day[idx_q] = {
                    "tipo": "Carrera",
                    "titulo": q_title,
                    "detalle": q_detail,
                    "opcional": False,
                    "duracion_min": q_dur,
                    "distancia_km": q_adj_km,
                    "desnivel_objetivo_m": hill_elev_m,
                    "zona_objetivo": f"Z3–Z4 Esfuerzo / Pulso (RPE 7-8) · +{hill_elev_m} m D+",
                    "phases": _build_cardio_phases("calidad", q_dur, threshold_sec=None, quality_zone=q_zone),
                }
            else:
                # Calidad según disciplina, fase y puntos débiles
                if phase == "base":
                    q_zone = "suave" if state_profile.get("nivel") == "principiante" else "maraton"
                    q_title_prefix = "Progresivo Aeróbico"
                elif phase == "construccion":
                    q_zone = "series_10k" if "10k" in plan_type else ("media" if "21k" in plan_type else "maraton")
                    q_title_prefix = "Series 10K" if q_zone == "series_10k" else ("Ritmo Media" if q_zone == "media" else "Tempo Maratón")
                else:
                    # específica
                    q_zone = "series_10k" if "10k" in plan_type else ("umbral" if "21k" in plan_type else "maraton")
                    q_title_prefix = "Series Específicas 10K" if q_zone == "series_10k" else ("Bloques Umbral" if q_zone == "umbral" else "Bloques Ritmo Maratón")

                q_dur, q_adj_km = _estimate_session_duration_min(calidad_km, q_zone, session_thresh_sec, fallback_pace_sec, max_min_cap=max_min_day)
                if q_adj_km < 3.0 and (state_profile.get("nivel") == "principiante" or phase == "base" or recent_weekly < 18.0):
                    q_dur, q_adj_km = _estimate_session_duration_min(calidad_km, "suave", session_thresh_sec, fallback_pace_sec, max_min_cap=max_min_day)
                    slot_by_day[idx_q] = {
                        "tipo": "Carrera",
                        "titulo": f"Rodaje con Progresivos Cortos ({q_adj_km} km)",
                        "detalle": "Introducción a la intensidad: rodaje cómodo con 4–6 progresivos cortos de 15–20 s al final.",
                        "opcional": False,
                        "duracion_min": q_dur,
                        "distancia_km": q_adj_km,
                        "desnivel_objetivo_m": 0,
                        "zona_objetivo": _zone_lbl("suave", "Z2 Base + Progresivos"),
                        "phases": _build_cardio_phases("base", q_dur, threshold_sec=session_thresh_sec),
                    }
                else:
                    q_title_final = (
                        f"Introducción a la intensidad · {q_title_prefix} ({q_adj_km} km)"
                        if q_adj_km < 3.0
                        else f"{q_title_prefix} ({q_adj_km} km)"
                    )
                    q_detail_final = (
                        f"Introducción a la intensidad adaptada a {spec['label']} · Fase {cycle_info['phase_label']}."
                        if q_adj_km < 3.0
                        else f"Calidad adaptada a {spec['label']} · Fase {cycle_info['phase_label']}."
                    )
                    slot_by_day[idx_q] = {
                        "tipo": "Carrera",
                        "titulo": q_title_final,
                        "detalle": q_detail_final,
                        "opcional": False,
                        "duracion_min": q_dur,
                        "distancia_km": q_adj_km,
                        "desnivel_objetivo_m": 0,
                        "zona_objetivo": _zone_lbl(q_zone, "Z3–Z4 Calidad"),
                        "phases": _build_cardio_phases("calidad", q_dur, threshold_sec=session_thresh_sec, quality_zone=q_zone),
                    }

        remaining_other = [d_i for d_i in other_days if d_i not in slot_by_day]
        total_easy_elev = int(mtn_plan.get("easy_run_elev_m") or 0) if (is_mountain and not has_injury and phase != "post_carrera") else 0
        if use_five_runs and rodaje3_km >= 1.5:
            easy_elev_1 = total_easy_elev // 3
            easy_elev_2 = total_easy_elev // 3
            easy_elev_3 = max(0, total_easy_elev - easy_elev_1 - easy_elev_2)
        elif (use_four_runs or use_five_runs) and rodaje2_km >= 1.5:
            easy_elev_1 = total_easy_elev // 2
            easy_elev_2 = max(0, total_easy_elev - easy_elev_1)
            easy_elev_3 = 0
        else:
            easy_elev_1 = total_easy_elev
            easy_elev_2 = 0
            easy_elev_3 = 0
        if remaining_other and rodaje_km >= 1.5:
            idx_r = remaining_other[0]
            r_dur, r_adj_km = _estimate_session_duration_min(rodaje_km, "suave", session_thresh_sec, fallback_pace_sec, max_min_cap=max_min_day)
            easy_elev_m = easy_elev_1
            slot_by_day[idx_r] = {
                "tipo": "Carrera",
                "titulo": (
                    f"Rodaje Montaña Suave ({r_dur} min · +{easy_elev_m} m D+)"
                    if is_mountain and easy_elev_m > 0
                    else (f"Rodaje Suave ({r_dur} min)" if is_mountain else f"Rodaje Suave ({r_adj_km} km)")
                ),
                "detalle": "Construcción aeróbica continua en terreno ondulado cómodo." if is_mountain else "Construcción aeróbica continua en zona cómoda.",
                "opcional": False,
                "duracion_min": r_dur,
                "distancia_km": r_adj_km,
                "desnivel_objetivo_m": easy_elev_m,
                "zona_objetivo": (
                    f"Z2 Esfuerzo / Pulso (RPE 4-5) · +{easy_elev_m} m D+"
                    if is_mountain and easy_elev_m > 0
                    else _zone_lbl("suave", "Z2 Base")
                ),
                "phases": _build_cardio_phases("base", r_dur, threshold_sec=session_thresh_sec),
            }
            remaining_other = remaining_other[1:]

        if remaining_other and (use_four_runs or use_five_runs) and rodaje2_km >= 1.5:
            idx_r2 = remaining_other[0]
            r2_dur, r2_adj_km = _estimate_session_duration_min(rodaje2_km, "suave", session_thresh_sec, fallback_pace_sec, max_min_cap=max_min_day)
            slot_by_day[idx_r2] = {
                "tipo": "Carrera",
                "titulo": (
                    f"Rodaje Suave Regenerativo ({r2_dur} min · +{easy_elev_2} m D+)"
                    if is_mountain and easy_elev_2 > 0
                    else (f"Rodaje Suave Regenerativo ({r2_dur} min)" if is_mountain else f"Rodaje Suave Regenerativo ({r2_adj_km} km)")
                ),
                "detalle": "4.ª salida aeróbica para repartir el volumen semanal sin sobrecargar.",
                "opcional": False,
                "duracion_min": r2_dur,
                "distancia_km": r2_adj_km,
                "desnivel_objetivo_m": easy_elev_2,
                "zona_objetivo": (
                    f"Z1–Z2 Esfuerzo / Pulso (RPE 3-4) · +{easy_elev_2} m D+"
                    if is_mountain and easy_elev_2 > 0
                    else _zone_lbl("suave", "Z1–Z2 Base")
                ),
                "phases": _build_cardio_phases("base", r2_dur, threshold_sec=session_thresh_sec),
            }
            remaining_other = remaining_other[1:]

        if remaining_other and use_five_runs and rodaje3_km >= 1.5:
            idx_r3 = remaining_other[0]
            r3_dur, r3_adj_km = _estimate_session_duration_min(rodaje3_km, "suave", session_thresh_sec, fallback_pace_sec, max_min_cap=max_min_day)
            slot_by_day[idx_r3] = {
                "tipo": "Carrera",
                "titulo": (
                    f"Rodaje Suave Aeróbico ({r3_dur} min · +{easy_elev_3} m D+)"
                    if is_mountain and easy_elev_3 > 0
                    else (f"Rodaje Suave Aeróbico ({r3_dur} min)" if is_mountain else f"Rodaje Suave Aeróbico ({r3_adj_km} km)")
                ),
                "detalle": "5.ª salida suave para mantener frecuencia alta con impacto bajo por sesión.",
                "opcional": False,
                "duracion_min": r3_dur,
                "distancia_km": r3_adj_km,
                "desnivel_objetivo_m": easy_elev_3,
                "zona_objetivo": (
                    f"Z1–Z2 Esfuerzo / Pulso (RPE 3-4) · +{easy_elev_3} m D+"
                    if is_mountain and easy_elev_3 > 0
                    else _zone_lbl("suave", "Z1–Z2 Base")
                ),
                "phases": _build_cardio_phases("base", r3_dur, threshold_sec=session_thresh_sec),
            }
            remaining_other = remaining_other[1:]

        if remaining_other and goal_bike_km >= 15:
            idx_b = remaining_other[0]
            b_dur = _cap_dur(45)
            slot_by_day[idx_b] = {
                "tipo": "Ciclismo",
                "titulo": f"Rodaje Suave Bici ({round(goal_bike_km * 0.5, 1)} km)",
                "detalle": "Descarga articular en bici Z1–Z2.",
                "opcional": True,
                "duracion_min": b_dur,
                "distancia_km": round(goal_bike_km * 0.5, 1),
                "zona_objetivo": "Z1–Z2 Regenerativo",
                "phases": _build_cardio_phases("bici", b_dur),
            }
            remaining_other = remaining_other[1:]

        str_left = goal_strength_sessions
        for idx_s in remaining_other:
            if str_left <= 0:
                break
            focus = "core_pierna" if (is_mountain or str_left == 1) else "upper"
            slot_by_day[idx_s] = {
                "tipo": "Fuerza",
                "titulo": "Fuerza Pierna & Montaña (Opcional)" if (is_mountain and focus == "core_pierna") else ("Fuerza Core & Pierna (Opcional)" if focus == "core_pierna" else "Fuerza Express (Opcional)"),
                "detalle": "25–30 min • Mancuernas 5 kg y cintas elásticas (opcional).",
                "opcional": True,
                "duracion_min": min(30 if focus == "upper" else 25, max_min_day),
                "distancia_km": 0.0,
                "zona_objetivo": "Core & Fuerza" if focus == "core_pierna" else "Fuerza Funcional",
                "ejercicios": _build_fuerza_exercises(focus),
            }
            str_left -= 1

    try:
        uid_clean = str(user_id or "aaron").strip() or "aaron"
        cancelled_raw = database.get_setting(f"cancelled_plan_dates:{uid_clean}")
        if cancelled_raw is None and uid_clean == "aaron":
            cancelled_raw = database.get_setting("cancelled_plan_dates")
        cancelled_dates = set(json.loads(cancelled_raw)) if cancelled_raw else set()
    except Exception:
        database.rollback_session_if_in_error()
        cancelled_dates = set()

    dias = []
    for dia_idx in range(7):
        d_date = monday + timedelta(days=dia_idx)
        d_str = d_date.isoformat()
        item = slot_by_day.get(dia_idx) or {
            "tipo": "Descanso",
            "titulo": "Descanso / Movilidad",
            "detalle": "Asimilación de carga y recuperación.",
            "opcional": False,
            "duracion_min": 0,
            "distancia_km": 0.0,
            "zona_objetivo": "Recuperación",
        }
        acts_on_day = completed_by_date.get(d_str, [])
        is_race_day = bool(
            effective_carrera
            and effective_carrera.get("activo")
            and str(effective_carrera.get("fecha") or "")[:10] == d_str
        )
        planned_tipo = "Carrera Objetivo" if is_race_day else item["tipo"]
        is_cancelled = d_str in cancelled_dates
        ev = _evaluate_day_real_vs_planned(d_str, today_str, planned_tipo, acts_on_day, is_cancelled)

        entry = {
            "dia": day_names[dia_idx],
            "fecha": d_str,
            "es_hoy": d_date == today,
            "franja": "s1",
            "local_session_id": plan_config.build_weekly_session_id(d_str, "s1"),
            "tipo": planned_tipo,
            "titulo": f"{effective_carrera['nombre']} ({effective_carrera['distancia_km']} km)" if is_race_day else item["titulo"],
            "detalle": "¡Día de competición! Disfruta todo el trabajo acumulado." if is_race_day else item["detalle"],
            "opcional": False if is_race_day else item["opcional"],
            "duracion_min": item["duracion_min"],
            "distancia_km": float(effective_carrera["distancia_km"]) if is_race_day else item["distancia_km"],
            "desnivel_objetivo_m": int(effective_carrera.get("elevation_gain_m") or 0) if is_race_day else int(item.get("desnivel_objetivo_m") or 0),
            "zona_objetivo": "Competición" if is_race_day else item["zona_objetivo"],
            "completado": ev["completado"],
            "estado_dia": ev["estado_dia"],
            "estado_label": ev["estado_label"],
            "actividades_reales": ev["actividades_reales"],
            "cancelado": is_cancelled and not ev["completado"] and ev["estado_dia"] != "sustituido",
            "garmin_actividades": ev["garmin_actividades"],
        }
        if "phases" in item:
            entry["phases"] = item["phases"]
        if "ejercicios" in item:
            entry["ejercicios"] = item["ejercicios"]
        dias.append(entry)

    # Reconciliar suma exacta de km de carrera = objetivo_km_carrera (incluida semana de carrera)
    if plan_type != "ciclismo":
        run_entries = [e for e in dias if e.get("tipo") in ("Carrera", "Carrera Objetivo")]
        race_entries = [e for e in run_entries if e.get("tipo") == "Carrera Objetivo"]
        if race_entries:
            race_date_str = race_entries[0]["fecha"]
            race_km_sum = round(sum(float(e.get("distancia_km") or 0.0) for e in race_entries), 1)
            avail_for_other = round(max(0.0, effective_weekly_km - race_km_sum), 1)
            non_race_runs = [e for e in run_entries if e.get("tipo") != "Carrera Objetivo"]
            pre_runs = [e for e in non_race_runs if e["fecha"] < race_date_str]
            post_runs = [e for e in non_race_runs if e["fecha"] > race_date_str]

            def _convert_to_rest(entry: dict) -> None:
                entry["tipo"] = "Descanso"
                entry["titulo"] = "Descanso / Movilidad"
                entry["detalle"] = "Asimilación y recuperación en semana de competición."
                entry["duracion_min"] = 0
                entry["distancia_km"] = 0.0
                entry["desnivel_objetivo_m"] = 0
                entry["zona_objetivo"] = "Recuperación"
                entry.pop("phases", None)

            for pr_post in post_runs:
                _convert_to_rest(pr_post)

            # En semana de carrera: rodajes previos mínimo 3.0 km / 20 min (nunca ~1 km), o al menos 1 trote de activación 1-2 días antes
            max_pre = min(3, len(pre_runs), int(avail_for_other // 3.0)) if avail_for_other >= 3.0 else 0
            kept_pre = pre_runs[:max_pre]
            for dropped in pre_runs[max_pre:]:
                _convert_to_rest(dropped)

            if kept_pre:
                per_km = round(avail_for_other / len(kept_pre), 1)
                for idx_kp, kp in enumerate(kept_pre):
                    d_km = round(avail_for_other - sum(float(x["distancia_km"]) for x in kept_pre[:idx_kp]), 1) if idx_kp == len(kept_pre) - 1 else per_km
                    d_km = max(3.0, d_km)
                    d_min, _ = _estimate_session_duration_min(
                        d_km,
                        "media" if idx_kp == len(kept_pre) - 1 else "suave",
                        None if is_mountain else threshold_sec,
                        fallback_pace_sec,
                        max_min_cap=_cap_dur(45),
                    )
                    kp["distancia_km"] = d_km
                    kp["duracion_min"] = max(20, d_min)
                    kp["titulo"] = (
                        f"Activación Pre-Carrera ({kp['duracion_min']} min)" if is_mountain else f"Activación Pre-Carrera ({d_km} km)"
                    ) if idx_kp == len(kept_pre) - 1 else (
                        f"Rodaje Suave Pre-Carrera ({kp['duracion_min']} min)" if is_mountain else f"Rodaje Suave Pre-Carrera ({d_km} km)"
                    )
                    kp["desnivel_objetivo_m"] = 0
            else:
                # Permitir 1 trote de activación (20-30 min, >= 3.0 km) 1-2 días antes de la carrera fuera del presupuesto semanal
                race_dt = date.fromisoformat(race_date_str)
                act_candidates = [
                    e for e in dias
                    if e.get("tipo") == "Descanso" and 1 <= (race_dt - date.fromisoformat(e["fecha"])).days <= 2
                ]
                if act_candidates:
                    act_e = act_candidates[-1]
                    d_km = 3.2
                    d_min, _ = _estimate_session_duration_min(
                        d_km,
                        "suave",
                        None if is_mountain else threshold_sec,
                        fallback_pace_sec,
                        max_min_cap=30,
                    )
                    d_min = max(20, min(30, d_min))
                    act_e["tipo"] = "Carrera"
                    act_e["distancia_km"] = d_km
                    act_e["duracion_min"] = d_min
                    act_e["desnivel_objetivo_m"] = 0
                    act_e["titulo"] = f"Trote de Activación Pre-Carrera ({d_min} min)" if is_mountain else f"Trote de Activación Pre-Carrera ({d_km} km)"
                    act_e["detalle"] = "Trote suave de activación 1–2 días antes de la carrera con 4 rectas cortas sin fatiga."
                    act_e["zona_objetivo"] = "Z1–Z2 Activación (RPE 3-4)"
                    act_e["phases"] = _build_cardio_phases("base", d_min, threshold_sec=None if is_mountain else threshold_sec)

            run_entries = [e for e in dias if e.get("tipo") in ("Carrera", "Carrera Objetivo")]
            effective_weekly_km = round(sum(float(e.get("distancia_km") or 0.0) for e in run_entries), 1)
        elif run_entries:
            sum_run_km = round(sum(float(e.get("distancia_km") or 0.0) for e in run_entries), 1)
            if abs(sum_run_km - effective_weekly_km) >= 0.1:
                non_race_runs = [e for e in run_entries if e.get("tipo") != "Carrera Objetivo"]
                if non_race_runs:
                    diff_km = round(effective_weekly_km - sum_run_km, 1)
                    non_long = [e for e in non_race_runs if "Tirada" not in str(e.get("titulo") or "")]
                    target_e = non_long[0] if non_long else non_race_runs[-1]
                    cur_d = float(target_e.get("distancia_km") or 0.0)
                    if cur_d + diff_km >= 3.0:
                        new_d = round(cur_d + diff_km, 1)
                        target_e["distancia_km"] = new_d
                        if not is_mountain:
                            import re as _re_t
                            target_e["titulo"] = _re_t.sub(r"\(\s*\d+(?:\.\d+)?\s*km\s*\)", f"({new_d} km)", str(target_e.get("titulo") or ""))
                        new_dur, _ = _estimate_session_duration_min(
                            new_d,
                            "suave",
                            None if is_mountain else threshold_sec,
                            fallback_pace_sec,
                            max_min_cap=max_min_day,
                        )
                        target_e["duracion_min"] = new_dur
                effective_weekly_km = round(sum(float(e.get("distancia_km") or 0.0) for e in run_entries), 1)

    run_pct = min(100, round((week_run_km / effective_weekly_km) * 100)) if effective_weekly_km > 0 else 100
    bike_pct = min(100, round((week_bike_km / goal_bike_km) * 100)) if goal_bike_km > 0 else 100
    str_pct = min(100, round((week_strength_sessions / goal_strength_sessions) * 100)) if goal_strength_sessions > 0 else 100
    overall_pct = round((run_pct * 0.55) + (bike_pct * 0.25) + (str_pct * 0.20))
    if overall_pct >= 90:
        comp_label = "Objetivo semanal cumplido"
    elif overall_pct >= 50:
        comp_label = "En progreso hacia el objetivo"
    else:
        comp_label = "Semana iniciada · Pendiente de carga"

    delta_vs_prev = round(((effective_weekly_km - prev_ref_km) / prev_ref_km) * 100, 1) if prev_ref_km > 0 else 0.0
    if no_history_onboarding:
        change_txt = "Inicio conservador (3 × 25 min caminar-correr) por falta de base de carrera."
    elif cycle_info["is_taper"]:
        change_txt = f"Taper pre-carrera ({delta_vs_prev:+.1f}% sobre última carga de {base_weekly_km} km)."
    elif cycle_info["is_periodic_deload"]:
        change_txt = f"Descarga de ciclo cada 4 semanas ({delta_vs_prev:+.1f}% sobre {base_weekly_km} km)."
    elif phase == "post_carrera":
        change_txt = f"Recuperación post-carrera ({delta_vs_prev:+.1f}%)."
    elif fat_estado == "alta":
        change_txt = f"Reducción por fatiga alta ({delta_vs_prev:+.1f}% respecto a {prev_ref_km:.1f} km)."
    elif prev_ref_km > 0:
        change_txt = f"Progresión controlada ({delta_vs_prev:+.1f}% respecto a {prev_ref_km:.1f} km)."
    else:
        change_txt = "Semana base inicial."

    elev_target_out = 0 if no_history_onboarding else mtn_plan.get("weekly_elev_target_m")
    elev_pct_out = (
        min(100, round((week_elev_gain_m / elev_target_out) * 100))
        if (elev_target_out and elev_target_out > 0)
        else None
    )

    return {
        "semana_inicio": monday.isoformat(),
        "semana_fin": (monday + timedelta(days=6)).isoformat(),
        "plan_type": plan_type,
        "phase": phase,
        "phase_label": cycle_info["phase_label"],
        "locked": True,
        "base_objetivo_km_carrera": base_weekly_km,
        "objetivo_km_carrera": effective_weekly_km,
        "deload_applied": is_deload,
        "warnings": warnings,
        "athlete_state": state_profile,
        "transparency": {
            "forma_detectada": {
                "nivel": state_profile.get("nivel"),
                "nivel_confianza": state_profile.get("nivel_confianza"),
                "media_4w_km": avg_4w_km,
                "tirada_larga_8w_km": base_vol.get("longest_run_km_8w"),
                "fatiga": fat_estado,
                "readiness": (state_profile.get("fatiga") or {}).get("readiness_estado"),
                "umbral_confirmado": threshold_confirmed,
                "umbral_str": thr_info.get("confirmed_str"),
            },
            "fase": phase,
            "fase_label": cycle_info["phase_label"],
            "semanas_para_carrera": cycle_info["weeks_to_race"],
            "km_objetivo": effective_weekly_km,
            "km_base_carga": base_weekly_km,
            "km_referencia_anterior": round(prev_ref_km, 1),
            "delta_pct_vs_anterior": delta_vs_prev,
            "cambios_respecto_semana_anterior": change_txt,
            "preparacion_insuficiente": cycle_info["insufficient_prep"],
            "elevation_gain_target_m": elev_target_out,
            "pico_desnivel_objetivo_m": mtn_plan.get("peak_elev_target_m"),
            "desnivel_proyectado_m": mtn_plan.get("projected_peak_elev_m"),
            "reajuste_desnivel": mtn_plan.get("reajuste_desnivel"),
        },
        "elevation_gain_target_m": elev_target_out,
        "roadmap": roadmap,
        "starting_point": {
            "weekly_km": round(float(anchor_km), 1),
            "target_weekly_km": effective_weekly_km,
            "long_run_km": round(float(larga_km), 1) if plan_type != "ciclismo" else 0.0,
            "runs_per_week": len([d for d in dias if d.get("tipo") in ("Carrera", "Carrera Objetivo")]),
            "pace_str": athlete_state._fmt_pace_mmss(easy_pace_sec) or "6:00 /km",
            "history_weeks": int(base_vol.get("weeks_with_history_52w") or 0),
            "sustained_peak_km": sustained_peak_km,
            "data_confidence": data_confidence,
            "sources": (state_profile.get("data_confidence_details") or {}).get("sources") or ["Garmin Connect"],
            "manual_current_weekly_km": manual_curr_wk,
            "manual_current_long_km": manual_curr_long,
            "is_manual_override": bool(manual_curr_wk is not None or manual_curr_long is not None),
            "reload_active": reload_active,
            "unconfirmed_gap": unconfirmed_gap,
            "trailing_zero_weeks": trailing_zero_weeks,
            "gap_confirmation": gap_conf,
            "last_garmin_sync_at": last_garmin_sync_at,
            "garmin_sync_days_ago": garmin_sync_days_ago,
            "needs_manual_prompt": bool(data_confidence == "baja" or int(base_vol.get("weeks_with_history_52w") or 0) < 4),
        },
        "threshold_proposal": state_profile["threshold_pace"] if (state_profile.get("threshold_pace") or {}).get("needs_confirmation") else None,
        "goal_config": cfg,
        "goals": {
            "plan_type": plan_type,
            "discipline": plan_type,
            "base_run_km": base_weekly_km,
            "goal_run_km": effective_weekly_km,
            "goal_elevation_gain_m": elev_target_out,
            "deload_applied": is_deload,
            "goal_bike_km": goal_bike_km,
            "goal_strength_sessions": goal_strength_sessions,
        },
        "week_progress": {
            "run_km": round(week_run_km, 1),
            "bike_km": round(week_bike_km, 1),
            "strength_sessions": week_strength_sessions,
            "elev_gain_m": round(week_elev_gain_m),
        },
        "weekly_compliance": {
            "run_pct": run_pct,
            "bike_pct": bike_pct,
            "strength_pct": str_pct,
            "elev_pct": elev_pct_out,
            "overall_pct": overall_pct,
            "status_label": comp_label,
        },
        "metrics": metrics,
        "carrera_objetivo": effective_carrera,
        "dias": dias,
    }


def _refresh_locked_plan_progress(plan: dict, history: List[dict]) -> dict:
    """Actualiza únicamente la carga real efectuada y estados de cumplimiento sobre un plan semanal inamovible."""
    from datetime import date, timedelta
    today = date.today()
    today_str = today.isoformat()
    monday = today - timedelta(days=today.weekday())
    monday_str = plan.get("semana_inicio") or monday.isoformat()
    sunday_str = plan.get("semana_fin") or (monday + timedelta(days=6)).isoformat()

    try:
        raw_cancelled = database.get_setting("cancelled_plan_dates")
        cancelled_dates = set(json.loads(raw_cancelled)) if raw_cancelled else set()
    except Exception:
        database.rollback_session_if_in_error()
        cancelled_dates = set()

    completed_by_date: dict = {}
    week_run_km = 0.0
    week_bike_km = 0.0
    week_strength_sessions = 0
    week_elev_gain_m = 0.0
    week_total_min = 0.0
    for act in history:
        f_str = (act.get("fecha") or "")[:10]
        if f_str:
            completed_by_date.setdefault(f_str, []).append(act)
            if monday_str <= f_str <= sunday_str:
                tipo_a = act.get("tipo", "")
                week_total_min += float(act.get("duracion_minutos") or 0)
                if tipo_a == "Carrera":
                    week_run_km += float(act.get("distancia_km") or 0)
                    week_elev_gain_m += float(act.get("elevation_gain") or 0)
                elif tipo_a == "Ciclismo":
                    week_bike_km += float(act.get("distancia_km") or 0)
                elif tipo_a == "Fuerza":
                    week_strength_sessions += 1

    for entry in plan.get("dias", []):
        d_str = entry.get("fecha", "")
        entry["es_hoy"] = (d_str == today_str)
        is_cancelled = (d_str in cancelled_dates)
        planned_tipo = entry.get("tipo", "")
        acts_on_day = completed_by_date.get(d_str, [])
        ev = _evaluate_day_real_vs_planned(
            d_str,
            today_str,
            planned_tipo,
            acts_on_day,
            is_cancelled,
            planned_km=float(entry.get("distancia_km") or 0),
            planned_min=float(entry.get("duracion_min") or 0),
        )

        entry["completado"] = ev["completado"]
        entry["estado_dia"] = ev["estado_dia"]
        entry["estado_label"] = ev["estado_label"]
        entry["actividades_reales"] = ev["actividades_reales"]
        entry["cancelado"] = is_cancelled and not ev["completado"] and ev["estado_dia"] != "sustituido"
        entry["garmin_actividades"] = ev["garmin_actividades"]
        entry["actual_km"] = ev.get("actual_km", 0.0)
        entry["actual_min"] = ev.get("actual_min", 0)
        entry["overlap_status"] = ev.get("overlap_status", "none")
        entry["overlap_avoid_duplicate"] = bool(ev.get("overlap_avoid_duplicate"))
        entry["overlap_message"] = ev.get("overlap_message")

        # Migrar IDs antiguos weekly:{fecha}:{tipo} en días futuros/hoy no completados
        if d_str >= today_str and not ev["completado"] and entry.get("tipo") != "Descanso":
            franja = str(entry.get("franja") or "s1")
            canon_id, migrated = plan_config.normalize_weekly_session_id(entry.get("local_session_id"), d_str, franja)
            entry["franja"] = franja
            entry["local_session_id"] = canon_id
            if migrated:
                leg = list(entry.get("migrated_legacy_ids") or [])
                if migrated not in leg:
                    leg.append(migrated)
                entry["migrated_legacy_ids"] = leg

    raw_goals = plan.get("goals")
    goals = raw_goals if isinstance(raw_goals, dict) else {}
    base_weekly_km = float(goals.get("goal_run_km") or plan.get("objetivo_km_carrera") or 20.0)
    goal_bike_km = float(goals.get("goal_bike_km") or 35.0)
    goal_strength_sessions = int(float(goals.get("goal_strength_sessions") or 2))
    goal_elev_m = float(goals.get("goal_elevation_gain_m") or plan.get("elevation_gain_target_m") or 0)

    run_pct = min(100, round((week_run_km / base_weekly_km) * 100)) if base_weekly_km > 0 else 100
    bike_pct = min(100, round((week_bike_km / goal_bike_km) * 100)) if goal_bike_km > 0 else 100
    str_pct = min(100, round((week_strength_sessions / goal_strength_sessions) * 100)) if goal_strength_sessions > 0 else 100
    elev_pct = min(100, round((week_elev_gain_m / goal_elev_m) * 100)) if goal_elev_m > 0 else None
    overall_pct = round((run_pct * 0.55) + (bike_pct * 0.25) + (str_pct * 0.20))
    if overall_pct >= 90:
        comp_label = "Objetivo semanal cumplido"
    elif overall_pct >= 50:
        comp_label = "En progreso hacia el objetivo"
    else:
        comp_label = "Semana iniciada · Pendiente de carga"

    plan["week_progress"] = {
        "run_km": round(week_run_km, 1),
        "bike_km": round(week_bike_km, 1),
        "strength_sessions": week_strength_sessions,
        "elev_gain_m": round(week_elev_gain_m),
    }
    plan["weekly_compliance"] = {
        "run_pct": run_pct,
        "bike_pct": bike_pct,
        "strength_pct": str_pct,
        "elev_pct": elev_pct,
        "overall_pct": overall_pct,
        "status_label": comp_label,
    }
    overlap_alerts: List[str] = []
    today_entry = next((e for e in (plan.get("dias") or []) if e.get("es_hoy")), None)
    if today_entry and today_entry.get("overlap_message"):
        overlap_alerts.append(str(today_entry["overlap_message"]))
    pending_runs = [
        e for e in (plan.get("dias") or [])
        if str(e.get("fecha") or "") >= today_str
        and e.get("tipo") in ("Carrera", "Carrera Objetivo")
        and not e.get("completado")
        and not e.get("cancelado")
        and not e.get("overlap_avoid_duplicate")
    ]
    if base_weekly_km > 0 and week_run_km >= base_weekly_km * 0.95 and pending_runs:
        overlap_alerts.append(
            f"Ya acumulas {round(week_run_km, 1)} km de {round(base_weekly_km, 1)} km objetivo esta semana: pasa las sesiones pendientes a rodaje muy suave o descanso para evitar sobrecarga."
        )
    plan["overlap_alerts"] = overlap_alerts
    plan["locked"] = True
    return plan


def _sync_weekly_plan_sessions(plan: dict, delete_obsolete: bool = False) -> dict:
    """
    Sincroniza de forma idempotente las sesiones del plan semanal con Garmin Connect:
    1. Consulta la biblioteca y el calendario de Garmin una sola vez por lote.
    2. Reutiliza plantillas existentes (por fingerprint) y sesiones ya programadas.
    3. Con delete_obsolete=False (por defecto), simula la limpieza de IDs legacy; con True, borra/migra y reenvía.
    """
    summary = {
        "checked_count": 0,
        "already_exists_count": 0,
        "uploaded_count": 0,
        "updated_count": 0,
        "already_scheduled_count": 0,
        "scheduled_new_count": 0,
        "needs_review_count": 0,
        "migration_blocked_count": 0,
        "migration_blocked_dates": [],
        "delete_dry_run": not bool(delete_obsolete),
        "obsolete_delete_candidates": [],
        "deleted_count": 0,
        "deleted_events": [],
        "local_migrated_count": 0,
        "local_migrated_events": [],
        "errors_count": 0,
        "errors": [],
        "sessions": [],
    }
    write_ready = garmin_client.has_garmin_write_session()
    readonly = garmin_client.is_garmin_readonly()
    plan["garmin_readonly"] = readonly
    plan["garmin_write_ready"] = bool(write_ready and not readonly)
    if not write_ready or readonly:
        return {"plan": plan, "summary": summary, "needs_login": not write_ready, "readonly": readonly}

    dias = plan.get("dias") or []
    pending_days = [
        d for d in dias
        if d.get("tipo") != "Descanso" and not d.get("cancelado") and not d.get("completado")
    ]
    if not pending_days:
        return {"plan": plan, "summary": summary, "needs_login": False}

    adapter = garmin_client._get_active_write_adapter()
    if not adapter:
        return {"plan": plan, "summary": summary, "needs_login": True}

    dates = [str(d.get("fecha") or "")[:10] for d in pending_days if d.get("fecha")]
    try:
        library_cache = garmin_client.list_garmin_workouts_paginated(adapter)
        calendar_cache = (
            garmin_client.get_garmin_scheduled_workouts(adapter, min(dates), max(dates))
            if dates else []
        )
    except Exception as fetch_err:
        summary["errors_count"] = 1
        summary["errors"].append(f"No se pudo consultar Garmin Connect: {fetch_err}")
        return {"plan": plan, "summary": summary, "needs_login": False}

    acct = garmin_client._get_garmin_account_id()
    from datetime import date as _date_cls
    today_str = _date_cls.today().isoformat()
    db_legacy_rows = database.find_legacy_garmin_sync_rows_for_dates(dates, garmin_account_id=acct)
    cal_readable = garmin_client._is_valid_calendar_cache_schema(calendar_cache)
    obsolete_candidates = garmin_client.classify_garmin_cleanup(
        dias, today_str, db_legacy_rows, calendar_cache=calendar_cache, calendar_readable=cal_readable
    )
    summary["obsolete_delete_candidates"] = obsolete_candidates
    if not cal_readable and obsolete_candidates:
        summary["errors_count"] += 1
        summary["errors"].append(
            "El calendario devuelto por Garmin tiene un formato inesperado: estado desconocido, no se borra ni migra ningún registro."
        )

    if delete_obsolete and obsolete_candidates:
        migrated_ids: List[str] = []
        removed_sched_ids = set()
        for cand in obsolete_candidates:
            if cand.get("can_delete") is False or cand.get("status") == "desconocido":
                continue
            ext_sid = str(cand.get("external_id") or "").strip()
            if cand.get("local_only"):
                if ext_sid:
                    migrated_ids.append(ext_sid)
                summary["local_migrated_count"] += 1
                summary["local_migrated_events"].append(cand)
                continue
            sched_id = cand.get("schedule_id")
            try:
                if sched_id and garmin_client.delete_garmin_scheduled_workout(adapter, sched_id):
                    if ext_sid:
                        migrated_ids.append(ext_sid)
                    removed_sched_ids.add(str(sched_id))
                    summary["deleted_count"] += 1
                    summary["deleted_events"].append(cand)
            except Exception as del_err:
                # Si el borrado remoto falla, informamos y NO marcamos la fila como migrada ni dejamos la fecha sin sesión
                summary["errors_count"] += 1
                summary["errors"].append(f"No se pudo eliminar {ext_sid or sched_id} en Garmin: {del_err}")
        if migrated_ids:
            database.mark_legacy_garmin_syncs_migrated(migrated_ids, garmin_account_id=acct)
        if removed_sched_ids:
            calendar_cache = [
                it for it in calendar_cache
                if str(it.get("schedule_id") or "") not in removed_sched_ids
            ]

    db_legacy = database.find_legacy_garmin_syncs_for_dates(dates, garmin_account_id=acct)

    changed = False
    for d in pending_days:
        summary["checked_count"] += 1
        f_str = str(d.get("fecha") or "")[:10]
        franja = str(d.get("franja") or "s1")
        canon_sid, migrated = plan_config.normalize_weekly_session_id(d.get("local_session_id"), f_str, franja)
        d["franja"] = franja
        d["local_session_id"] = canon_sid
        if migrated:
            leg = list(d.get("migrated_legacy_ids") or [])
            if migrated not in leg:
                leg.append(migrated)
            d["migrated_legacy_ids"] = leg

        conflict = plan_config.check_legacy_date_sync_conflict(
            f_str,
            day_entry=d,
            db_legacy_by_date=db_legacy,
        )
        if conflict:
            summary["migration_blocked_count"] += 1
            if f_str not in summary["migration_blocked_dates"]:
                summary["migration_blocked_dates"].append(f_str)
            if d.get("garmin_sync_status") != "migration_blocked":
                changed = True
            d["garmin_sync_status"] = "migration_blocked"
            summary["sessions"].append({
                "fecha": f_str,
                "titulo": d.get("titulo"),
                "status": "migration_blocked",
                "upload_status": "migration_blocked",
                "schedule_status": "migration_blocked",
                "legacy_ids": conflict["legacy_ids"],
                "message": conflict["message"],
            })
            continue
        w_payload = {
            "local_session_id": canon_sid,
            "franja": franja,
            "tipo_sesion": d.get("tipo"),
            "fecha": f_str,
            "titulo": d.get("titulo"),
            "phases": d.get("phases", []),
            "ejercicios": d.get("ejercicios", []),
        }
        try:
            res = garmin_client.sync_workout_to_garmin_idempotent(
                w_payload,
                target_date=f_str,
                schedule=True,
                library_cache=library_cache,
                calendar_cache=calendar_cache,
            )
            up_st = res.get("upload_status")
            sc_st = res.get("schedule_status")
            if up_st == "already_exists":
                summary["already_exists_count"] += 1
            elif up_st == "uploaded":
                summary["uploaded_count"] += 1
            elif up_st == "updated":
                summary["updated_count"] += 1

            if sc_st == "already_scheduled":
                summary["already_scheduled_count"] += 1
            elif sc_st == "scheduled":
                summary["scheduled_new_count"] += 1

            if res.get("status") == "needs_review" or up_st == "needs_review" or sc_st == "needs_review":
                summary["needs_review_count"] += 1
            elif res.get("status") == "error":
                summary["errors_count"] += 1
                summary["errors"].append(f"{d.get('dia')} ({f_str}): {res.get('message', 'Error desconocido')}")

            if res.get("workout_id"):
                if d.get("garmin_workout_id") != res["workout_id"]:
                    changed = True
                d["garmin_workout_id"] = res["workout_id"]
            if res.get("schedule_id"):
                if d.get("garmin_schedule_id") != res["schedule_id"]:
                    changed = True
                d["garmin_schedule_id"] = res["schedule_id"]
            if sc_st in ("scheduled", "already_scheduled"):
                if not d.get("garmin_scheduled"):
                    changed = True
                d["garmin_scheduled"] = True
            if up_st and d.get("garmin_upload_status") != up_st:
                changed = True
            if sc_st and d.get("garmin_schedule_status") != sc_st:
                changed = True
            d["garmin_upload_status"] = up_st
            d["garmin_schedule_status"] = sc_st

            summary["sessions"].append({
                "fecha": f_str,
                "titulo": d.get("titulo"),
                "workout_id": res.get("workout_id"),
                "schedule_id": res.get("schedule_id"),
                "upload_status": up_st,
                "schedule_status": sc_st,
            })
        except Exception as e:
            summary["errors_count"] += 1
            summary["errors"].append(f"{d.get('dia')} ({f_str}): {e}")

    if changed:
        sync_fields_by_date = {
            str(d.get("fecha")): {
                k: d[k]
                for k in (
                    "garmin_workout_id",
                    "garmin_schedule_id",
                    "garmin_scheduled",
                    "garmin_upload_status",
                    "garmin_schedule_status",
                    "garmin_sync_status",
                )
                if k in d
            }
            for d in (plan.get("dias") or [])
            if isinstance(d, dict) and d.get("fecha")
        }

        def _merge_sync_fields(current_raw: Optional[str]) -> Optional[str]:
            if not current_raw:
                return json.dumps(plan, ensure_ascii=False)
            try:
                cur_plan = json.loads(current_raw)
            except Exception:
                return json.dumps(plan, ensure_ascii=False)
            if not isinstance(cur_plan, dict) or not isinstance(cur_plan.get("dias"), list):
                return json.dumps(plan, ensure_ascii=False)
            for day in cur_plan["dias"]:
                if isinstance(day, dict) and str(day.get("fecha")) in sync_fields_by_date:
                    day.update(sync_fields_by_date[str(day.get("fecha"))])
            return json.dumps(cur_plan, ensure_ascii=False)

        database.atomic_update_setting("locked_weekly_plan", _merge_sync_fields)
    return {"plan": plan, "summary": summary, "needs_login": False}


def _sync_weekly_plan_to_garmin_calendar(plan: dict) -> dict:
    """Programa automáticamente de forma idempotente en Garmin Connect las sesiones pendientes de la semana."""
    return _sync_weekly_plan_sessions(plan)["plan"]


def _merge_preserving_past_and_completed(
    prev_plan: Optional[dict],
    new_plan: dict,
    history: List[dict],
    today_str: str,
) -> dict:
    """
    Fallo 4 fix: al cambiar objetivo o reconstruir a mitad de semana, preserva intactos
    todos los días pasados (< today_str) y los completados/sustituidos/extra.
    """
    if (
        not isinstance(prev_plan, dict)
        or prev_plan.get("semana_inicio") != new_plan.get("semana_inicio")
        or not isinstance(prev_plan.get("dias"), list)
    ):
        return new_plan

    prev_refreshed = _refresh_locked_plan_progress(copy.deepcopy(prev_plan), history)
    prev_by_date = {
        str(d.get("fecha") or "")[:10]: d
        for d in (prev_refreshed.get("dias") or [])
        if isinstance(d, dict) and d.get("fecha")
    }

    already_did_long_run = any(
        (str(pd.get("fecha") or "")[:10] < today_str or bool(pd.get("completado")))
        and pd.get("tipo") in ("Carrera", "Carrera Objetivo")
        and (float(pd.get("distancia_km") or 0.0) >= 12.0 or float(pd.get("duracion_min") or 0.0) >= 65.0)
        for pd in prev_by_date.values()
    )

    merged_days = []
    for new_d in (new_plan.get("dias") or []):
        f_str = str(new_d.get("fecha") or "")[:10]
        prev_d = prev_by_date.get(f_str)
        if prev_d and (
            f_str < today_str
            or bool(prev_d.get("completado"))
            or prev_d.get("estado_dia") in ("completado", "sustituido", "extra")
        ):
            preserved = copy.deepcopy(prev_d)
            preserved["es_hoy"] = (f_str == today_str)
            merged_days.append(preserved)
            continue

        day_out = copy.deepcopy(new_d)
        if already_did_long_run and day_out.get("tipo") == "Carrera" and "tirada larga" in str(day_out.get("titulo") or "").lower():
            dur_sm = min(40, int(day_out.get("duracion_min") or 40))
            km_sm = min(8.0, round(float(day_out.get("distancia_km") or 8.0) * 0.65, 1))
            day_out["titulo"] = f"Rodaje Suave Z2 ({km_sm} km)"
            day_out["detalle"] = "Tirada larga ya realizada esta semana · Rodaje suave sin acumular carga."
            day_out["duracion_min"] = dur_sm
            day_out["distancia_km"] = km_sm
            day_out["zona_objetivo"] = "Z2 Base"
            day_out["phases"] = _build_cardio_phases("base", dur_sm)

        if prev_d:
            prev_sid = str(prev_d.get("local_session_id") or "").strip()
            leg = list(day_out.get("migrated_legacy_ids") or [])
            if plan_config.is_legacy_weekly_session_id(prev_sid) and prev_sid not in leg:
                leg.append(prev_sid)
            for old_l in (prev_d.get("migrated_legacy_ids") or []):
                if old_l not in leg:
                    leg.append(old_l)
            if leg:
                day_out["migrated_legacy_ids"] = leg
        merged_days.append(day_out)

    new_plan["dias"] = merged_days
    return _refresh_locked_plan_progress(new_plan, history)


def _get_or_create_locked_weekly_plan(
    history: List[dict],
    carrera_obj: Optional[dict],
    force_rebuild: bool = False,
    sync_garmin: bool = False,
) -> dict:
    """Devuelve el plan semanal de la semana actual (L-D); al reconstruir preserva pasado y completados."""
    from datetime import date, timedelta
    today = date.today()
    today_str = today.isoformat()
    monday_str = (today - timedelta(days=today.weekday())).isoformat()

    raw_locked = database.get_setting("locked_weekly_plan")
    prev_locked = None
    if raw_locked:
        try:
            cand = json.loads(raw_locked)
            if isinstance(cand, dict) and cand.get("semana_inicio") == monday_str and len(cand.get("dias", [])) == 7:
                prev_locked = cand
        except Exception:
            prev_locked = None

    if not force_rebuild and prev_locked is not None:
        refreshed = _refresh_locked_plan_progress(prev_locked, history)
        refreshed.setdefault("goal_config", _load_unified_goal_config())
        if sync_garmin:
            return _sync_weekly_plan_to_garmin_calendar(refreshed)
        import device_providers
        readonly = garmin_client.is_garmin_readonly()
        refreshed["garmin_readonly"] = readonly
        refreshed["garmin_write_ready"] = bool(
            (garmin_client.has_garmin_write_session() or device_providers.has_intervals_write_bridge("aaron"))
            and not readonly
        )
        return refreshed

    plan = _construir_plan_semanal(history, carrera_obj)
    if prev_locked is not None:
        plan = _merge_preserving_past_and_completed(prev_locked, plan, history, today_str)
    serialized_plan = json.dumps(plan, ensure_ascii=False)

    def _save_locked_plan(current_raw: Optional[str]) -> Optional[str]:
        if not force_rebuild and current_raw:
            try:
                cur_p = json.loads(current_raw)
                if cur_p.get("semana_inicio") == monday_str and len(cur_p.get("dias", [])) == 7:
                    return None
            except Exception:
                pass
        return serialized_plan

    final_raw = database.atomic_update_setting("locked_weekly_plan", _save_locked_plan)
    try:
        if final_raw:
            plan = json.loads(final_raw)
    except Exception:
        pass
    if sync_garmin:
        return _sync_weekly_plan_to_garmin_calendar(plan)
    import device_providers
    readonly = garmin_client.is_garmin_readonly()
    plan["garmin_readonly"] = readonly
    plan["garmin_write_ready"] = bool(
        (garmin_client.has_garmin_write_session() or device_providers.has_intervals_write_bridge("aaron"))
        and not readonly
    )
    return plan


class CancelPlanDayPayload(BaseModel):
    fecha: str
    cancel: bool = True


@app.post("/api/training/cancel-day", dependencies=[Depends(require_owner_session)])
async def post_cancel_plan_day(payload: CancelPlanDayPayload):
    f_str = payload.fecha.strip()[:10]

    def _update_cancelled_dates(current_raw: Optional[str]) -> str:
        try:
            dates = set(json.loads(current_raw)) if current_raw else set()
        except Exception:
            dates = set()
        if payload.cancel:
            dates.add(f_str)
        else:
            dates.discard(f_str)
        return json.dumps(sorted(dates))

    database.atomic_update_setting("cancelled_plan_dates", _update_cancelled_dates)

    def _apply_cancel_to_locked_plan(current_raw: Optional[str]) -> Optional[str]:
        if not current_raw:
            return None
        try:
            cur_p = json.loads(current_raw)
        except Exception:
            return None
        if not isinstance(cur_p, dict) or not isinstance(cur_p.get("dias"), list):
            return None
        changed_day = False
        for d in cur_p["dias"]:
            if isinstance(d, dict) and str(d.get("fecha") or "")[:10] == f_str:
                d["cancelado"] = bool(payload.cancel)
                changed_day = True
        return json.dumps(cur_p, ensure_ascii=False) if changed_day else None

    database.atomic_update_setting("locked_weekly_plan", _apply_cancel_to_locked_plan)
    state_data = _load_plan_state()
    history = await get_intervals_history()
    plan = _get_or_create_locked_weekly_plan(history, state_data.get("carrera_objetivo"), force_rebuild=False)
    invalidate_dashboard_cache()
    return {"status": "ok", "plan": plan}


class PlanReschedulePayload(BaseModel):
    source_date: str
    action: Literal["move", "skip"] = "move"
    target_date: Optional[str] = None


@app.post("/api/plan/reschedule", dependencies=[Depends(require_owner_session)])
async def reschedule_plan_day(payload: PlanReschedulePayload):
    from datetime import date
    import adaptive_plan

    reschedule_out: dict = {}
    error_holder: dict = {}

    def _apply_reschedule(current_raw: Optional[str]) -> Optional[str]:
        if not current_raw:
            error_holder["err"] = ("not_found", "No hay un plan semanal activo para reprogramar.")
            return None
        try:
            cur_p = json.loads(current_raw)
        except Exception:
            error_holder["err"] = ("bad_plan", "Plan semanal almacenado inválido.")
            return None
        try:
            out = adaptive_plan.reschedule_weekly_plan(
                cur_p,
                source_date=payload.source_date,
                action=payload.action,
                target_date=payload.target_date,
                today_str=date.today().isoformat(),
            )
            reschedule_out["plan"] = out["plan"]
            reschedule_out["summary"] = out["summary"]
            return json.dumps(out["plan"], ensure_ascii=False)
        except ValueError as exc:
            error_holder["err"] = ("invalid", str(exc))
            return None

    database.atomic_update_setting("locked_weekly_plan", _apply_reschedule)
    if "err" in error_holder:
        kind, msg = error_holder["err"]
        raise HTTPException(status_code=404 if kind == "not_found" else 400, detail=msg)
    invalidate_dashboard_cache()
    return {"status": "ok", "summary": reschedule_out.get("summary"), "plan": reschedule_out.get("plan")}


@app.post("/api/athlete/intake")
async def post_athlete_intake(
    payload: dict,
    athlete_id: str = Depends(auth.require_authenticated_athlete),
):
    uid = str(athlete_id or "aaron").strip() or "aaron"
    clean = {
        "habitual_km_sem": max(0.0, min(200.0, float(payload.get("habitual_km_sem") or 0.0))),
        "salidas_sem": max(0, min(7, int(float(payload.get("salidas_sem") or 0)))),
        "tirada_larga_reciente_km": max(0.0, min(60.0, float(payload.get("tirada_larga_reciente_km") or 0.0))),
        "mejor_marca_reciente": str(payload.get("mejor_marca_reciente") or "")[:80],
        "anos_corriendo": max(0.0, min(80.0, float(payload.get("anos_corriendo") or 0.0))),
        "lesiones": str(payload.get("lesiones") or "")[:160],
    }
    database.set_setting(f"athlete_intake:{uid}", json.dumps(clean, ensure_ascii=False))
    invalidate_dashboard_cache()
    return {"status": "ok", "user_id": uid, "intake": clean}


@app.post("/api/plan/starting-point", dependencies=[Depends(require_owner_session)])
async def post_plan_starting_point(payload: dict):
    prev_cfg = _load_unified_goal_config()
    merged = dict(prev_cfg)
    if "manual_current_weekly_km" in payload:
        merged["manual_current_weekly_km"] = payload.get("manual_current_weekly_km")
    if "manual_current_long_km" in payload:
        merged["manual_current_long_km"] = payload.get("manual_current_long_km")
    if "gap_confirmation" in payload:
        merged["gap_confirmation"] = payload.get("gap_confirmation")
    try:
        new_cfg = plan_config.validate_and_normalize_goal_config(merged, prev_config=prev_cfg)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    new_cfg["last_load_week_km"] = None
    new_cfg["last_load_long_km"] = None
    new_cfg["cycle_base_km"] = None
    _save_unified_goal_config(new_cfg)
    history = _load_activities_history_window(days=60)
    state_data = _load_plan_state()
    plan = _get_or_create_locked_weekly_plan(history, state_data.get("carrera_objetivo"), force_rebuild=True)
    state_data["plan_semanal"] = plan
    _save_plan_state(state_data)
    invalidate_dashboard_cache()
    return {"status": "ok", "goal": new_cfg, "plan": plan}


@app.get("/api/plan/goal", dependencies=[Depends(require_owner_session)])
async def get_unified_plan_goal():
    return {
        "status": "ok",
        "goal": _load_unified_goal_config(),
        "disciplines": plan_config.DISCIPLINE_CATALOG,
    }


@app.post("/api/plan/goal", dependencies=[Depends(require_owner_session)])
async def post_unified_plan_goal(payload: PlanGoalPayload, background_tasks: BackgroundTasks):
    prev_cfg = _load_unified_goal_config()
    raw_dict = payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()
    try:
        new_cfg = plan_config.validate_and_normalize_goal_config(raw_dict, prev_config=prev_cfg)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    _save_unified_goal_config(new_cfg)
    history = _load_activities_history_window(days=60)
    state_data = _load_plan_state()
    plan = _get_or_create_locked_weekly_plan(history, state_data.get("carrera_objetivo"), force_rebuild=True)
    state_data["plan_semanal"] = plan
    _save_plan_state(state_data)
    invalidate_dashboard_cache()
    background_tasks.add_task(_trigger_autonomous_coach_safe, "training_goals_updated", "aaron", use_gemini=True)
    return {"status": "ok", "goal": new_cfg, "plan": plan}


@app.get("/api/carrera-objetivo", dependencies=[Depends(require_owner_session)])
async def get_carrera_objetivo():
    state_data = _load_plan_state()
    history = _load_activities_history_window(days=60)
    carrera_obj = state_data.get("carrera_objetivo")
    metrics = _calcular_fase_y_tendencia(history, carrera_obj)
    return {
        "carrera_objetivo": carrera_obj,
        "goal_config": _load_unified_goal_config(),
        "metrics": metrics,
    }


@app.post("/api/carrera-objetivo", dependencies=[Depends(require_owner_session)])
async def post_carrera_objetivo(payload: CarreraObjetivoPayload, background_tasks: BackgroundTasks):
    prev_cfg = _load_unified_goal_config()
    if not payload.activo or not payload.fecha.strip():
        updated_cfg = copy.deepcopy(prev_cfg)
        if plan_config.DISCIPLINE_CATALOG.get(updated_cfg.get("discipline", ""), {}).get("requires_date"):
            updated_cfg = plan_config.default_goal_config("mantenimiento")
            updated_cfg["available_days"] = prev_cfg.get("available_days", [0, 1, 2, 3, 4, 5])
            updated_cfg["max_minutes_per_day"] = prev_cfg.get("max_minutes_per_day", 60)
            updated_cfg["long_run_day"] = prev_cfg.get("long_run_day", 5)
            updated_cfg["injury_status"] = prev_cfg.get("injury_status", "")
            updated_cfg["has_injury"] = prev_cfg.get("has_injury", False)
            updated_cfg["accessible_terrain"] = prev_cfg.get("accessible_terrain", ["cuestas"])
        updated_cfg["race_name"] = ""
        updated_cfg["race_date"] = ""
        updated_cfg["elevation_gain_m"] = None
        updated_cfg["elevation_loss_m"] = None
        _save_unified_goal_config(updated_cfg)
    else:
        disc = payload.discipline
        if not disc or disc not in plan_config.DISCIPLINE_CATALOG:
            prev_disc = prev_cfg.get("discipline")
            if prev_disc and plan_config.DISCIPLINE_CATALOG.get(prev_disc, {}).get("requires_date"):
                disc = prev_disc
            else:
                d_km = float(payload.distancia_km or 10.0)
                disc = "42k" if d_km >= 35.0 else ("21k" if d_km >= 18.0 else "10k")
        spec = plan_config.DISCIPLINE_CATALOG[disc]
        try:
            new_cfg = plan_config.validate_and_normalize_goal_config(
                {
                    "discipline": disc,
                    "race_name": payload.nombre.strip() or spec["label"],
                    "race_date": payload.fecha.strip()[:10],
                    "distance_km": payload.distancia_km,
                    "elevation_gain_m": payload.elevation_gain_m,
                    "elevation_loss_m": payload.elevation_loss_m,
                    "available_days": prev_cfg.get("available_days"),
                    "max_minutes_per_day": prev_cfg.get("max_minutes_per_day"),
                    "long_run_day": prev_cfg.get("long_run_day"),
                    "injury_status": prev_cfg.get("injury_status"),
                    "accessible_terrain": prev_cfg.get("accessible_terrain"),
                    "goal_bike_km": prev_cfg.get("goal_bike_km"),
                    "goal_strength_sessions": prev_cfg.get("goal_strength_sessions"),
                },
                prev_config=prev_cfg,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        _save_unified_goal_config(new_cfg)

    state_data = _load_plan_state()
    history = _load_activities_history_window(days=60)
    plan = _get_or_create_locked_weekly_plan(history, state_data.get("carrera_objetivo"), force_rebuild=True)
    state_data["plan_semanal"] = plan
    _save_plan_state(state_data)
    invalidate_dashboard_cache()
    background_tasks.add_task(_trigger_autonomous_coach_safe, "carrera_objetivo_updated", "aaron", use_gemini=True)
    return {"status": "ok", "carrera_objetivo": state_data["carrera_objetivo"], "plan": plan}


@app.get("/api/plan-semanal", dependencies=[Depends(require_owner_session)])
async def get_plan_semanal():
    state_data = _load_plan_state()
    history = _load_activities_history_window(days=60)
    plan = _get_or_create_locked_weekly_plan(history, state_data.get("carrera_objetivo"), force_rebuild=False, sync_garmin=False)
    return plan


@app.get("/api/training/sync-cleanup-preview")
async def get_sync_cleanup_preview(owner: str = Depends(require_owner_session)):
    """Simulación (dry-run) de eventos futuros creados por AaronFit que se eliminarían en remoto."""
    import device_providers
    from datetime import date, timedelta

    today = date.today()
    monday_str = (today - timedelta(days=today.weekday())).isoformat()
    raw_locked = database.get_setting("locked_weekly_plan")
    plan = None
    if raw_locked:
        try:
            lp = json.loads(raw_locked)
            if lp.get("semana_inicio") == monday_str and len(lp.get("dias", [])) == 7:
                plan = lp
        except Exception:
            plan = None
    if plan is None:
        state_data = _load_plan_state()
        history = await get_intervals_history()
        plan = _construir_plan_semanal(history, state_data.get("carrera_objetivo"))

    use_intervals_bridge = (not bool(garmin_client._get_official_oauth2_token(user_id=owner))) and device_providers.has_intervals_write_bridge(owner)
    if use_intervals_bridge:
        return device_providers.preview_intervals_cleanup(owner, plan)
    if garmin_client.has_garmin_write_session(user_id=owner):
        return garmin_client.preview_garmin_cleanup(plan, user_id=owner)
    return {
        "dry_run": True,
        "provider": "none",
        "candidates": [],
        "count": 0,
        "message": "No hay conexión Garmin ni puente Intervals.icu activo para este usuario.",
    }


@app.post("/api/training/sync-garmin-calendar")
async def post_sync_weekly_to_garmin(
    delete_obsolete: bool = False,
    owner: str = Depends(require_owner_session),
):
    import device_providers

    if garmin_client.is_garmin_readonly():
        return {
            "status": "readonly_blocked",
            "message": "Modo solo lectura activo (AARONFIT_GARMIN_READONLY=1): escritura en Garmin bloqueada.",
            "scheduled_count": 0,
            "sync_summary": {
                "checked_count": 0,
                "already_exists_count": 0,
                "uploaded_count": 0,
                "updated_count": 0,
                "already_scheduled_count": 0,
                "scheduled_new_count": 0,
                "needs_review_count": 0,
                "errors_count": 0,
            },
        }
    use_intervals_bridge = (not bool(garmin_client._get_official_oauth2_token(user_id=owner))) and device_providers.has_intervals_write_bridge(owner)
    if not use_intervals_bridge and not garmin_client.has_garmin_write_session(user_id=owner):
        return {
            "status": "needs_garmin_login",
            "message": "Para programar automáticamente en el calendario de Garmin Connect, conecta tu API Key personal de Intervals.icu o vincula Garmin en Perfil.",
            "scheduled_count": 0,
            "sync_summary": {
                "checked_count": 0,
                "already_exists_count": 0,
                "uploaded_count": 0,
                "updated_count": 0,
                "already_scheduled_count": 0,
                "scheduled_new_count": 0,
                "needs_review_count": 0,
                "errors_count": 0,
            },
        }
    state_data = _load_plan_state()
    history = await get_intervals_history()
    # Load/build plan without auto-syncing twice; run batch idempotent sync once
    from datetime import date, timedelta
    today = date.today()
    monday_str = (today - timedelta(days=today.weekday())).isoformat()
    raw_locked = database.get_setting("locked_weekly_plan")
    plan = None
    if raw_locked:
        try:
            lp = json.loads(raw_locked)
            if lp.get("semana_inicio") == monday_str and len(lp.get("dias", [])) == 7:
                plan = _refresh_locked_plan_progress(lp, history)
        except Exception:
            plan = None
    if plan is None:
        built_plan = _construir_plan_semanal(history, state_data.get("carrera_objetivo"))
        built_raw = json.dumps(built_plan, ensure_ascii=False)

        def _init_if_missing(current_raw: Optional[str]) -> Optional[str]:
            if current_raw:
                try:
                    cur_p = json.loads(current_raw)
                    if cur_p.get("semana_inicio") == monday_str and len(cur_p.get("dias", [])) == 7:
                        return None
                except Exception:
                    pass
            return built_raw

        saved_raw = database.atomic_update_setting("locked_weekly_plan", _init_if_missing)
        try:
            plan = _refresh_locked_plan_progress(json.loads(saved_raw), history)
        except Exception:
            plan = built_plan

    if use_intervals_bridge:
        result = device_providers.sync_weekly_plan_via_intervals(owner, plan, delete_obsolete=delete_obsolete)
    else:
        result = _sync_weekly_plan_sessions(plan, delete_obsolete=delete_obsolete)
    plan = result["plan"]
    sm = result["summary"]
    errors = sm["errors"]
    scheduled_count = sm["already_scheduled_count"] + sm["scheduled_new_count"]
    mig_blocked = int(sm.get("migration_blocked_count") or 0)
    cand_del = len(sm.get("obsolete_delete_candidates") or [])
    deleted_cnt = int(sm.get("deleted_count") or 0)
    local_mig_cnt = int(sm.get("local_migrated_count") or 0)

    summary_msg = (
        f"Comprobados: {sm['checked_count']} · "
        f"Ya existentes: {sm['already_exists_count']} · "
        f"Actualizados: {sm.get('updated_count', 0)} · "
        f"Nuevos subidos: {sm['uploaded_count']} · "
        f"Ya programados: {sm['already_scheduled_count']} · "
        f"Nuevas programaciones: {sm['scheduled_new_count']}"
    )
    if deleted_cnt > 0:
        summary_msg += f" · Obsoletos eliminados: {deleted_cnt}"
    if local_mig_cnt > 0:
        summary_msg += f" · Registros locales migrados: {local_mig_cnt}"
    elif cand_del > 0 and sm.get("delete_dry_run", True) and deleted_cnt == 0:
        summary_msg += f" · Candidatos a borrar (simulación): {cand_del}"
    if mig_blocked > 0:
        summary_msg += f" · Bloqueados (ID antiguo): {mig_blocked}"
    if sm["needs_review_count"] > 0:
        summary_msg += f" · Pendientes revisión: {sm['needs_review_count']}"
    if sm["errors_count"] > 0:
        summary_msg += f" · Errores: {sm['errors_count']}"

    if mig_blocked > 0 and scheduled_count == 0 and not errors:
        top_status = "migration_blocked"
    elif not errors and sm["needs_review_count"] == 0 and mig_blocked == 0:
        top_status = "ok"
    else:
        top_status = "partial"

    return {
        "status": top_status,
        "scheduled_count": scheduled_count,
        "sync_summary": sm,
        "errors": errors,
        "plan": plan,
        "message": summary_msg,
    }


class TrainingGoalsPayload(BaseModel):
    plan_type: str = "mantenimiento"
    goal_run_km: Optional[float] = None
    goal_bike_km: Optional[float] = None
    goal_strength_sessions: Optional[int] = None


@app.post("/api/training/goals", dependencies=[Depends(require_owner_session)])
async def post_training_goals(payload: TrainingGoalsPayload, background_tasks: BackgroundTasks):
    prev_cfg = _load_unified_goal_config()
    pt = payload.plan_type.strip().lower()
    if pt not in plan_config.DISCIPLINE_CATALOG:
        pt = "mantenimiento"
    spec = plan_config.DISCIPLINE_CATALOG[pt]
    same_disc = pt == prev_cfg.get("discipline")

    updated_cfg = copy.deepcopy(prev_cfg) if same_disc else plan_config.default_goal_config(pt)
    if not same_disc:
        updated_cfg["available_days"] = prev_cfg.get("available_days", [0, 1, 2, 3, 4, 5])
        updated_cfg["max_minutes_per_day"] = prev_cfg.get("max_minutes_per_day", 60)
        updated_cfg["long_run_day"] = prev_cfg.get("long_run_day", 5)
        updated_cfg["injury_status"] = prev_cfg.get("injury_status", "")
        updated_cfg["has_injury"] = prev_cfg.get("has_injury", False)
        updated_cfg["accessible_terrain"] = ["monte", "cuestas"] if spec["is_mountain"] else prev_cfg.get("accessible_terrain", ["cuestas"])
        updated_cfg["last_load_week_km"] = None
        # Fallo 1 fix: never carry manual_run_km across discipline changes
        updated_cfg["manual_run_km"] = None
    elif payload.goal_run_km is not None:
        val_run = float(payload.goal_run_km)
        updated_cfg["manual_run_km"] = round(min(float(spec["max_weekly_km"]), val_run), 1) if val_run > 0 else None

    if payload.goal_bike_km is not None:
        updated_cfg["goal_bike_km"] = max(0.0, float(payload.goal_bike_km))
    if payload.goal_strength_sessions is not None:
        updated_cfg["goal_strength_sessions"] = max(0, min(5, int(payload.goal_strength_sessions)))

    _save_unified_goal_config(updated_cfg)
    state_data = _load_plan_state()
    history = _load_activities_history_window(days=60)
    plan = _get_or_create_locked_weekly_plan(history, state_data.get("carrera_objetivo"), force_rebuild=True)
    invalidate_dashboard_cache()
    background_tasks.add_task(_trigger_autonomous_coach_safe, "training_goals_updated", "aaron", use_gemini=True)
    return {"status": "ok", "plan": plan}


# ============================================================
# FASE 1-4: ACTIVITIES FEED, DETAIL STREAMS, SUMMIT ANALYTICS & GEAR
# ============================================================
@app.get("/api/activities", dependencies=[Depends(require_owner_session)])
async def api_list_activities(
    limit: int = 20,
    offset: int = 0,
    sport_type: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    include_polyline: bool = True,
):
    safe_limit = max(1, min(50, limit))
    safe_offset = max(0, offset)
    page = database.get_activities_paginated(
        limit=safe_limit,
        offset=safe_offset,
        sport_type=sport_type,
        date_from=date_from,
        date_to=date_to,
        include_polyline=include_polyline,
    )
    acts = page["activities"]

    # Downsample polylines (1 of every 4 points) for fast feed rendering; full polyline is served by /api/activities/{id}
    for a in acts:
        poly = a.get("polyline")
        if isinstance(poly, list) and len(poly) > 8:
            sampled = poly[::4]
            if sampled[-1] != poly[-1]:
                sampled.append(poly[-1])
            a["polyline"] = sampled

    return {
        "status": "ok",
        "activities": acts,
        "total_count": page["total_count"],
        "has_more": page["has_more"],
        "limit": safe_limit,
        "offset": safe_offset,
    }


def _fmt_mmss(sec: float) -> str:
    s_int = max(0, int(round(sec)))
    return f"{s_int // 60}:{s_int % 60:02d}"


def _parse_pace_str_sec(pace_str: Optional[str], dist_km: float = 0.0, dur_min: float = 0.0) -> Optional[int]:
    if pace_str:
        m = re.search(r"(\d+):(\d{2})", str(pace_str))
        if m:
            return int(m.group(1)) * 60 + int(m.group(2))
    if dist_km and dist_km > 0.1 and dur_min and dur_min > 0.1:
        return round((dur_min * 60.0) / dist_km)
    return None


def _compute_pace_distribution(chart_series: dict, duration_min: float, threshold_sec: float = 285.0) -> dict:
    paces = chart_series.get("pace_sec") or []
    times = chart_series.get("time_sec") or []
    t_sec = max(150.0, float(threshold_sec or 285.0))

    # 6 Pace Zones relative to Threshold Pace (s/km): slower = higher sec/km
    z_defs = [
        ("Z1 Recuperación", f"> {_fmt_mmss(t_sec * 1.29)} /km", "#94A3B8", t_sec * 1.29, 99999.0),
        ("Z2 Resistencia", f"{_fmt_mmss(t_sec * 1.14)} – {_fmt_mmss(t_sec * 1.29)} /km", "#38BDF8", t_sec * 1.14, t_sec * 1.29),
        ("Z3 Tempo", f"{_fmt_mmss(t_sec * 1.06)} – {_fmt_mmss(t_sec * 1.14)} /km", "#22C55E", t_sec * 1.06, t_sec * 1.14),
        ("Z4 Umbral", f"{_fmt_mmss(t_sec * 0.97)} – {_fmt_mmss(t_sec * 1.06)} /km", "#F59E0B", t_sec * 0.97, t_sec * 1.06),
        ("Z5 VO2 Max", f"{_fmt_mmss(t_sec * 0.88)} – {_fmt_mmss(t_sec * 0.97)} /km", "#FC5200", t_sec * 0.88, t_sec * 0.97),
        ("Z6 Anaeróbico", f"< {_fmt_mmss(t_sec * 0.88)} /km", "#EF4444", 0.0, t_sec * 0.88),
    ]
    z_secs = [0.0] * 6

    valid_indices = [i for i, p in enumerate(paces) if p is not None and 120 <= float(p) <= 1200]
    if valid_indices:
        use_times = len(times) == len(paces) and any(t is not None for t in times)
        fallback_dt = max(1.0, (float(duration_min or 0) * 60.0) / len(valid_indices)) if duration_min else 5.0
        for pos, idx in enumerate(valid_indices):
            p_val = float(paces[idx])
            dt = fallback_dt
            if use_times:
                t_cur = times[idx]
                t_prev = times[valid_indices[pos - 1]] if pos > 0 else 0.0
                if t_cur is not None and t_prev is not None and float(t_cur) > float(t_prev):
                    dt = min(120.0, float(t_cur) - float(t_prev))
            for zi, (_, _, _, lo, hi) in enumerate(z_defs):
                if lo <= p_val < hi or (zi == 0 and p_val >= lo):
                    z_secs[zi] += dt
                    break

    total_sec = sum(z_secs) or 1.0
    zones = [
        {
            "zone": z_defs[i][0],
            "range_str": z_defs[i][1],
            "color": z_defs[i][2],
            "time_sec": round(z_secs[i]),
            "time_str": _fmt_mmss(z_secs[i]),
            "pct": round((z_secs[i] / total_sec) * 100) if sum(z_secs) > 0 else 0,
        }
        for i in range(6)
    ]
    return {
        "threshold_pace_sec": round(t_sec),
        "threshold_pace_str": f"{_fmt_mmss(t_sec)} /km",
        "zones": zones,
    }


def _enrich_hr_analysis(hr_zones: list, chart_series: dict, duration_min: float, avg_hr: Optional[int], max_hr: Optional[int]) -> dict:
    total_sec = max(60.0, float(duration_min or 0) * 60.0)
    zone_weights = [1.0, 1.8, 2.8, 4.0, 5.2]
    enriched_zones = []
    for i, z in enumerate(hr_zones or []):
        pct = float(z.get("pct") or 0)
        t_sec = round((pct / 100.0) * total_sec)
        w = zone_weights[i] if i < len(zone_weights) else 2.0
        trimp_pts = round((t_sec / 60.0) * w * 0.75, 1)
        item = dict(z)
        item["time_sec"] = t_sec
        item["time_str"] = _fmt_mmss(t_sec)
        item["trimp_points"] = trimp_pts
        enriched_zones.append(item)

    # Compute Cardiac Drift % (1st half vs 2nd half Efficiency Factor = speed / hr)
    paces = chart_series.get("pace_sec") or []
    hrs = chart_series.get("hr") or []
    pairs = [
        (1000.0 / float(p), float(h))
        for p, h in zip(paces, hrs)
        if p is not None and h is not None and 120 <= float(p) <= 1200 and float(h) > 40
    ]
    cardiac_drift_pct = None
    if len(pairs) >= 10:
        mid = len(pairs) // 2
        h1, h2 = pairs[:mid], pairs[mid:]
        ef1 = (sum(x[0] for x in h1) / len(h1)) / (sum(x[1] for x in h1) / len(h1))
        ef2 = (sum(x[0] for x in h2) / len(h2)) / (sum(x[1] for x in h2) / len(h2))
        if ef1 > 0:
            cardiac_drift_pct = round(((ef1 - ef2) / ef1) * 100.0, 1)

    return {
        "cardiac_drift_pct": cardiac_drift_pct,
        "avg_hr": avg_hr,
        "max_hr": max_hr,
        "zones": enriched_zones,
    }


def _find_matched_runs(current_act: dict) -> list:
    poly = current_act.get("polyline") or []
    dist = float(current_act.get("distance_km") or 0)
    if dist < 0.5 or len(poly) < 2:
        return []
    cur_start = poly[0]
    cur_end = poly[-1]
    cur_id = str(current_act.get("external_id"))
    cur_sport = current_act.get("sport_type")

    candidates = database.get_all_activities(limit=80, include_polyline=True)
    matched = []
    for c in candidates:
        if c.get("sport_type") != cur_sport:
            continue
        c_dist = float(c.get("distance_km") or 0)
        if not (0.93 * dist <= c_dist <= 1.07 * dist):
            continue
        c_poly = c.get("polyline") or []
        if len(c_poly) < 2:
            continue
        d_start = database.haversine_m(cur_start[0], cur_start[1], c_poly[0][0], c_poly[0][1])
        d_end = database.haversine_m(cur_end[0], cur_end[1], c_poly[-1][0], c_poly[-1][1])
        if d_start <= 200.0 and d_end <= 200.0:
            p_sec = _parse_pace_str_sec(c.get("avg_pace_str"), c_dist, float(c.get("duration_min") or 0))
            matched.append({
                "external_id": str(c.get("external_id")),
                "start_date": c.get("start_date") or "",
                "name": c.get("name") or "Carrera",
                "avg_pace_str": c.get("avg_pace_str") or (_fmt_mmss(p_sec) + " /km" if p_sec else "—"),
                "pace_sec": p_sec,
                "is_current": str(c.get("external_id")) == cur_id,
            })

    matched.sort(key=lambda x: x["start_date"])
    return matched


class ActivityFileImportPayload(BaseModel):
    filename: str
    content_base64: str
    source: Optional[str] = None


@app.get("/api/devices", dependencies=[Depends(require_owner_session)])
async def api_list_devices(request: Request):
    owner = getattr(request.state, "auth_user", "aaron") or "aaron"
    garmin_client.ensure_garmin_user_migrated(owner)
    saved = database.get_device_connections(owner)
    by_prov = {d["provider"]: d for d in saved}
    providers = [
        {
            "provider": "garmin",
            "label": "Garmin Connect",
            "connected": garmin_client.is_garmin_connected(user_id=owner) and by_prov.get("garmin", {}).get("status") != "disconnected",
            "mode": "readonly" if garmin_client.is_garmin_readonly() else "read_write",
        },
        {
            "provider": "strava",
            "label": "Strava",
            "connected": by_prov.get("strava", {}).get("status") == "connected",
            "mode": "read",
        },
        {
            "provider": "fit_tcx_gpx",
            "label": "Archivo Universal (.fit / .tcx / .gpx)",
            "connected": True,
            "mode": "import",
        },
    ]
    for prov, rec in by_prov.items():
        if prov not in ("garmin", "strava", "fit_tcx_gpx"):
            providers.append({
                "provider": prov,
                "label": rec.get("account_label") or prov.title(),
                "connected": rec.get("status") == "connected",
                "mode": "import",
            })
    return {"status": "ok", "user_id": owner, "devices": providers}


@app.get("/api/devices/providers")
async def api_list_device_providers(owner: str = Depends(require_owner_session)):
    import device_providers
    return {
        "status": "ok",
        "user_id": owner,
        "providers": device_providers.REGISTRY.get_user_provider_matrix(owner),
    }


@app.get("/api/devices/{provider}/authorize")
async def api_authorize_device_provider(
    provider: str,
    request: Request,
    redirect_uri: str = "",
    owner: str = Depends(require_owner_session),
):
    import device_providers
    prov = device_providers.REGISTRY.get(provider)
    if not prov:
        raise HTTPException(status_code=404, detail="Proveedor no soportado")
    if not prov.is_connectable() or not prov.is_configured():
        raise HTTPException(
            status_code=400,
            detail=f"{prov.display_name} pendiente de credenciales OAuth o aprobación del fabricante.",
        )
    cb = redirect_uri.strip() or str(request.url_for("api_oauth_device_callback", provider=prov.provider_id))
    try:
        auth_url = prov.get_authorize_url(user_id=owner, redirect_uri=cb)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=device_providers._sanitize_provider_error(str(exc)) or "Error OAuth")
    return {"status": "ok", "provider": prov.provider_id, "authorize_url": auth_url}


@app.delete("/api/devices/{provider}")
async def api_disconnect_device_provider(provider: str, owner: str = Depends(require_owner_session)):
    import device_providers
    pid = provider.strip().lower()
    prov = device_providers.REGISTRY.get(pid)
    raw = database.get_device_connection_oauth(owner, pid)
    revoked_upstream = False
    if raw and raw.get("access_token_enc") and prov:
        tok = device_providers.decrypt_oauth_token(raw.get("access_token_enc"))
        if tok:
            try:
                revoked_upstream = bool(prov.revoke_token(tok, raw.get("external_user_id")))
            except Exception:
                revoked_upstream = False
    if pid == "garmin":
        changed = garmin_client.disconnect_garmin_user(owner)
    else:
        changed = database.disconnect_device_connection(owner, pid)
    invalidate_dashboard_cache()
    return {"status": "ok", "provider": pid, "disconnected": changed, "revoked_upstream": revoked_upstream}


class DeviceManualTokenPayload(BaseModel):
    access_token: str
    refresh_token: Optional[str] = None
    account_label: Optional[str] = None
    external_user_id: Optional[str] = None


@app.post("/api/devices/{provider}/connect-token")
async def api_connect_device_manual_token(
    provider: str,
    payload: DeviceManualTokenPayload,
    owner: str = Depends(require_owner_session),
):
    import device_providers
    prov = device_providers.REGISTRY.get(provider)
    if not prov:
        raise HTTPException(status_code=404, detail="Proveedor no soportado")
    tok = (payload.access_token or "").strip()
    if len(tok) < 6:
        raise HTTPException(status_code=400, detail="Token de acceso inválido")
    if prov.provider_id == "intervals_icu":
        clean_tok = tok if tok.startswith("apikey:") else f"apikey:{tok}"
        try:
            verified = prov.on_connected(
                owner,
                clean_tok,
                {
                    "access_token": clean_tok,
                    "account_label": payload.account_label,
                    "external_user_id": payload.external_user_id,
                },
            )
        except Exception as exc:
            safe_err = device_providers._sanitize_provider_error(str(exc)) or "API Key de Intervals.icu inválida"
            raise HTTPException(status_code=400, detail=safe_err)
        res = database.upsert_device_connection_oauth(
            owner,
            prov.provider_id,
            status="connected",
            auth_type="api_key",
            account_label=verified.get("account_label") or prov.display_name,
            access_token_enc=device_providers.encrypt_oauth_token(clean_tok),
            refresh_token_enc=None,
            external_user_id=verified.get("external_user_id"),
            scopes=verified.get("scopes") or "ACTIVITY:READ WELLNESS:READ CALENDAR:WRITE",
            last_error=None,
        )
        invalidate_dashboard_cache()
        return {"status": "ok", "provider": prov.provider_id, "connection": res}
    res = database.upsert_device_connection_oauth(
        owner,
        prov.provider_id,
        status="connected",
        auth_type="manual_token",
        account_label=(payload.account_label or prov.display_name).strip(),
        access_token_enc=device_providers.encrypt_oauth_token(tok),
        refresh_token_enc=device_providers.encrypt_oauth_token(payload.refresh_token.strip()) if payload.refresh_token else None,
        external_user_id=(payload.external_user_id or "").strip() or None,
        last_error=None,
    )
    return {"status": "ok", "provider": prov.provider_id, "connection": res}


@app.get("/api/devices/{provider}/callback")
async def api_oauth_device_callback(
    provider: str,
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    format: str = "",
):
    import device_providers

    if error:
        parsed_err_state = device_providers.verify_oauth_state(state) if state else None
        safe_err = device_providers._sanitize_provider_error(error) or "access_denied"
        if parsed_err_state and parsed_err_state.get("provider") == provider.strip().lower():
            database.upsert_device_connection_oauth(
                parsed_err_state["user_id"],
                provider.strip().lower(),
                status="revoked" if "denied" in safe_err.lower() else "error",
                last_error=f"Autorización denegada: {safe_err}",
            )
        raise HTTPException(status_code=400, detail=f"Autorización denegada por {provider}: {safe_err}")
    parsed_state = device_providers.verify_oauth_state(state)
    if not parsed_state or parsed_state.get("provider") != provider.strip().lower():
        raise HTTPException(status_code=400, detail="Parámetro state OAuth inválido o caducado")
    prov = device_providers.REGISTRY.get(provider)
    if not prov:
        raise HTTPException(status_code=404, detail="Proveedor no soportado")
    if not code:
        raise HTTPException(status_code=400, detail="Código OAuth ausente")

    owner = parsed_state["user_id"]
    cb = str(request.url_for("api_oauth_device_callback", provider=prov.provider_id))
    try:
        tok = prov.exchange_code(code, cb, state=state)
        tok = prov.on_connected(owner, tok["access_token"], tok)
    except Exception as exc:
        safe_exc = device_providers._sanitize_provider_error(str(exc)) or "Error intercambiando código OAuth"
        database.upsert_device_connection_oauth(
            owner,
            prov.provider_id,
            status="error",
            last_error=safe_exc,
        )
        raise HTTPException(status_code=400, detail=safe_exc)

    database.upsert_device_connection_oauth(
        owner,
        prov.provider_id,
        status="connected",
        auth_type="oauth2",
        account_label=tok.get("account_label"),
        access_token_enc=device_providers.encrypt_oauth_token(tok.get("access_token")),
        refresh_token_enc=device_providers.encrypt_oauth_token(tok.get("refresh_token")),
        expires_at=tok.get("expires_at"),
        external_user_id=tok.get("external_user_id"),
        scopes=tok.get("scopes"),
        metadata=tok.get("metadata"),
        last_error=None,
    )
    if format.lower() == "json":
        return {"status": "ok", "provider": prov.provider_id, "user_id": owner, "connected": True}
    return RedirectResponse(url=f"/perfil?connected={prov.provider_id}", status_code=302)


@app.post("/api/devices/{provider}/sync")
async def api_sync_device_provider(
    provider: str,
    since: Optional[str] = None,
    limit: int = 30,
    owner: str = Depends(require_owner_session),
):
    import device_providers

    try:
        return device_providers.sync_provider_activities(owner, provider, since=since, limit=min(100, max(1, limit)))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        safe_exc = device_providers._sanitize_provider_error(str(exc)) or "Error de sincronización"
        raise HTTPException(status_code=502, detail=f"Error sincronizando {provider}: {safe_exc}")


@app.get("/api/webhooks/strava")
async def api_strava_webhook_verify(request: Request):
    params = request.query_params
    mode = params.get("hub.mode", "")
    token = params.get("hub.verify_token", "")
    challenge = params.get("hub.challenge", "")
    expected = os.getenv("STRAVA_WEBHOOK_VERIFY_TOKEN", "").strip()
    if mode != "subscribe" or not expected or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=403, detail="Verificación webhook Strava inválida")
    return {"hub.challenge": challenge}


@app.post("/api/webhooks/garmin/deregistration")
async def api_garmin_deregistration_webhook(request: Request):
    secret_cfg = os.getenv("AARONFIT_WEBHOOK_SECRET", "").strip()
    if secret_cfg:
        hdr = request.headers.get("X-Webhook-Secret", "")
        if not hmac.compare_digest(hdr, secret_cfg):
            raise HTTPException(status_code=403, detail="Webhook secret inválido")
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    items = payload.get("deregistrations") if isinstance(payload, dict) else []
    if not isinstance(items, list):
        items = []
    processed = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        ext_uid = item.get("userId")
        if not ext_uid:
            continue
        local_uid = database.find_user_by_external_provider_id("garmin", str(ext_uid), include_inactive=True)
        if local_uid:
            database.disconnect_device_connection(local_uid, "garmin")
            processed += 1
    return {"status": "ok", "event": "deregistration", "processed": processed}


@app.post("/api/webhooks/garmin/permissions")
async def api_garmin_permissions_webhook(request: Request):
    secret_cfg = os.getenv("AARONFIT_WEBHOOK_SECRET", "").strip()
    if secret_cfg:
        hdr = request.headers.get("X-Webhook-Secret", "")
        if not hmac.compare_digest(hdr, secret_cfg):
            raise HTTPException(status_code=403, detail="Webhook secret inválido")
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    items = []
    if isinstance(payload, dict):
        items = payload.get("userPermissionsChange") or payload.get("permissionsChanges") or []
    if not isinstance(items, list):
        items = []
    processed = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        ext_uid = item.get("userId")
        if not ext_uid:
            continue
        local_uid = database.find_user_by_external_provider_id("garmin", str(ext_uid), include_inactive=True)
        if not local_uid:
            continue
        existing = database.get_device_connection_oauth(local_uid, "garmin") or {}
        try:
            meta = json.loads(existing.get("metadata_json") or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except Exception:
            meta = {}
        perms = item.get("permissions") or []
        perm_str = " ".join(str(p) for p in perms if p) if isinstance(perms, list) else str(perms or "")
        if not perm_str.strip():
            database.upsert_device_connection_oauth(
                local_uid,
                "garmin",
                status="revoked",
                auth_type=str(existing.get("auth_type") or "oauth2"),
                scopes="",
                last_error="Permisos revocados en Garmin Connect",
                metadata=meta,
            )
        else:
            database.upsert_device_connection_oauth(
                local_uid,
                "garmin",
                status="connected",
                auth_type=str(existing.get("auth_type") or "oauth2"),
                scopes=perm_str,
                last_error=None,
                metadata=meta,
            )
        processed += 1
    return {"status": "ok", "event": "permissions", "processed": processed}


@app.post("/api/webhooks/{provider}")
async def api_provider_webhook_event(provider: str, request: Request):
    import device_providers

    secret_cfg = os.getenv("AARONFIT_WEBHOOK_SECRET", "").strip()
    if secret_cfg:
        hdr = request.headers.get("X-Webhook-Secret", "")
        if not hmac.compare_digest(hdr, secret_cfg):
            raise HTTPException(status_code=403, detail="Webhook secret inválido")

    prov = device_providers.REGISTRY.get(provider)
    if not prov:
        raise HTTPException(status_code=404, detail="Proveedor no soportado")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Payload JSON inválido")

    try:
        return device_providers.handle_provider_webhook(prov.provider_id, payload)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Error procesando webhook {provider}: {exc}")


@app.post("/api/devices/{provider}/push-workout")
async def api_push_workout_to_provider(
    provider: str,
    workout: dict,
    owner: str = Depends(require_owner_session),
):
    import device_providers

    try:
        return device_providers.publish_workout_to_provider(owner, provider, workout)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Error enviando entrenamiento a {provider}: {exc}")


@app.post("/api/workouts/export-ics")
async def api_export_workout_ics(
    workout: dict,
    owner: str = Depends(require_owner_session),
):
    import device_providers

    ics_text = device_providers.export_workout_ics(workout)
    return Response(
        content=ics_text,
        media_type="text/calendar",
        headers={"Content-Disposition": 'attachment; filename="aaronfit_workout.ics"'},
    )


class AthleteProfileUpdatePayload(BaseModel):
    age: Optional[int] = None
    weight_kg: Optional[float] = None
    height_cm: Optional[float] = None
    max_hr: Optional[int] = None
    resting_hr: Optional[int] = None
    threshold_pace_sec_km: Optional[float] = None
    ftp_w: Optional[float] = None
    weekly_days_target: Optional[int] = None
    equipment: Optional[List[str]] = None


@app.get("/api/athlete/profile", dependencies=[Depends(require_owner_session)])
async def api_get_athlete_profile(request: Request):
    owner = getattr(request.state, "auth_user", "aaron") or "aaron"
    prof = database.get_athlete_profile(owner)
    zones = analytics_engine.compute_user_training_zones(prof)
    return {"status": "ok", "profile": prof, "zones": zones}


@app.put("/api/athlete/profile", dependencies=[Depends(require_owner_session)])
async def api_update_athlete_profile(payload: AthleteProfileUpdatePayload, request: Request):
    owner = getattr(request.state, "auth_user", "aaron") or "aaron"
    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    prof = database.upsert_athlete_profile(owner, **updates)
    zones = analytics_engine.compute_user_training_zones(prof)
    invalidate_dashboard_cache()
    ai_coach.invalidate_ai_cache()
    return {"status": "ok", "profile": prof, "zones": zones}


@app.post("/api/activities/import-file", dependencies=[Depends(require_owner_session)])
async def api_import_activity_file(payload: ActivityFileImportPayload, request: Request):
    owner = getattr(request.state, "auth_user", "aaron") or "aaron"
    b64_txt = str(payload.content_base64 or "").strip()
    if "," in b64_txt and b64_txt.lower().startswith("data:"):
        b64_txt = b64_txt.split(",", 1)[1]
    try:
        raw_bytes = base64.b64decode(b64_txt, validate=True)
    except Exception:
        raise HTTPException(status_code=400, detail="Contenido base64 inválido.")
    if len(raw_bytes) > 15 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Archivo demasiado grande (máximo 15 MB).")

    try:
        parsed = ingest_engine.parse_activity_file(
            filename=payload.filename,
            data=raw_bytes,
            user_id=owner,
            source_override=payload.source,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    act = parsed["activity"]
    stream = parsed["stream"]
    inserted = database.upsert_activities([act], user_id=owner)
    if stream.get("polyline") or stream.get("splits") or stream.get("chart_series"):
        database.save_activity_stream(
            act["id"],
            stream.get("polyline"),
            stream.get("splits", []),
            stream.get("hr_zones", []),
            stream.get("chart_series", {}),
            stream.get("elevation_gain", 0),
        )
    database.upsert_device_connection(
        user_id=owner,
        provider=str(act.get("fuente") or "file_import").lower().replace(" ", "_"),
        status="connected",
        account_label=act.get("device_name"),
        metadata={"last_imported_file": payload.filename},
    )
    invalidate_dashboard_cache()
    ai_coach.invalidate_ai_cache()
    return {
        "status": "ok",
        "inserted": inserted,
        "already_existing": 1 if inserted == 0 else 0,
        "activity_id": act["id"],
        "sport": act["tipo"],
        "name": act["nombre"],
        "date": act["fecha"],
        "distance_km": act["distancia_km"],
        "duration_min": act["duracion_min"],
        "moving_duration_min": act.get("moving_duration_min"),
        "elapsed_duration_min": act.get("elapsed_duration_min"),
        "polyline_points": len(stream.get("polyline") or []),
        "chart_points": len((stream.get("chart_series") or {}).get("time_sec") or []),
    }


@app.post("/api/activities/{external_id}/recalculate-moving-time", dependencies=[Depends(require_owner_session)])
async def api_recalculate_moving_time(external_id: str, is_race: bool = False):
    detail = database.get_activity_detail(external_id)
    if not detail:
        raise HTTPException(status_code=404, detail="Actividad no encontrada")
    cs = detail.get("chart_series") or {}
    sport = detail.get("sport_type") or "Carrera"
    res = analytics_engine.compute_moving_time_from_series(cs, sport=sport, is_race=is_race)
    if not res:
        raise HTTPException(status_code=400, detail="La actividad no tiene serie temporal suficiente para recalcular Moving Time.")
    database.update_activity_moving_time(
        external_id=external_id,
        moving_duration_min=res["moving_duration_min"],
        elapsed_duration_min=res["elapsed_duration_min"],
        avg_pace_str=res.get("avg_moving_pace_str"),
    )
    invalidate_dashboard_cache()
    ai_coach.invalidate_ai_cache()
    return {"status": "ok", "external_id": external_id, **res}


@app.post("/api/activities/{external_id}/correct-elevation", dependencies=[Depends(require_owner_session)])
async def api_correct_activity_elevation(external_id: str, restore_device: bool = False):
    detail = database.get_activity_detail(external_id)
    if not detail:
        raise HTTPException(status_code=404, detail="Actividad no encontrada")
    cs = detail.get("chart_series") or {}
    if restore_device:
        orig_elevs = cs.get("device_elevation_m")
        if not orig_elevs:
            raise HTTPException(status_code=400, detail="No hay copia de altitud original del dispositivo.")
        metrics = analytics_engine.compute_elevation_metrics(orig_elevs)
        database.update_activity_elevation(
            external_id=external_id,
            elevation_gain=metrics["elevation_gain"],
            elevation_loss=metrics["elevation_loss"],
            elevation_source="device",
            elevations_m=orig_elevs,
        )
        invalidate_dashboard_cache()
        ai_coach.invalidate_ai_cache()
        return {"status": "ok", "external_id": external_id, "elevation_source": "device", **metrics}

    polyline = detail.get("polyline") or []
    if len(polyline) < 2:
        raise HTTPException(status_code=400, detail="La actividad no tiene ruta GPS suficiente para corregir altitud.")
    target_len = len(cs.get("elevation_m") or []) or len(polyline)
    corrected = ingest_engine.correct_elevation_with_dem(polyline, target_length=target_len)
    if not corrected:
        raise HTTPException(status_code=502, detail="No se pudo obtener elevación DEM en este momento.")
    database.update_activity_elevation(
        external_id=external_id,
        elevation_gain=corrected["elevation_gain"],
        elevation_loss=corrected["elevation_loss"],
        elevation_source="dem_corrected",
        elevations_m=corrected["elevations_m"],
    )
    invalidate_dashboard_cache()
    ai_coach.invalidate_ai_cache()
    return {
        "status": "ok",
        "external_id": external_id,
        "elevation_source": "dem_corrected",
        "elevation_gain": corrected["elevation_gain"],
        "elevation_loss": corrected["elevation_loss"],
        "min_elevation_m": corrected["min_elevation_m"],
        "max_elevation_m": corrected["max_elevation_m"],
        "sampled_points": corrected["sampled_points"],
    }


@app.get("/api/activities/{external_id}/intelligence", dependencies=[Depends(require_owner_session)])
async def api_activity_intelligence(external_id: str, request: Request, refresh: bool = False):
    from datetime import date, timedelta
    owner = getattr(request.state, "auth_user", "aaron") or "aaron"
    detail = database.get_activity_detail(external_id)
    if not detail:
        raise HTTPException(status_code=404, detail="Actividad no encontrada")

    cached_analysis = detail.get("analysis") if isinstance(detail.get("analysis"), dict) else {}
    if not refresh and isinstance(cached_analysis.get("athlete_intelligence"), dict):
        return {"status": "ok", "cached": True, "intelligence": cached_analysis["athlete_intelligence"]}

    act_date_str = str(detail.get("start_date") or "")[:10]
    try:
        act_dt = date.fromisoformat(act_date_str)
    except ValueError:
        act_dt = date.today()
    win_start = (act_dt - timedelta(days=30)).isoformat()
    history = database.get_activities_in_date_window(
        date_from=win_start,
        date_to=act_dt.isoformat(),
        sport_type=detail.get("sport_type"),
        user_id=detail.get("user_id") or owner,
    )
    ctx = analytics_engine.build_post_workout_intelligence(detail, history)
    intel = ai_coach.generate_post_workout_intelligence(ctx, use_gemini=True)
    database.save_activity_intelligence(external_id, intel)
    return {"status": "ok", "cached": False, "intelligence": intel}


@app.get("/api/activities/{external_id}", dependencies=[Depends(require_owner_session)])
async def api_activity_detail(external_id: str):
    detail = database.get_activity_detail(external_id)
    if not detail:
        raise HTTPException(status_code=404, detail="Actividad no encontrada")
    cs = detail.get("chart_series") or {}
    needs_stream_refresh = (
        (not detail.get("splits") and not detail.get("polyline"))
        or ("cadence" not in cs)
        or ("temp_c" not in cs)
    )
    if not detail.get("polyline") and str(external_id).startswith("intervals_"):
        try:
            import device_providers
            raw_iv_id = str(external_id)[len("intervals_"):]
            iv_token = None
            iv_conn = database.get_device_connection_oauth("aaron", "intervals_icu")
            if iv_conn and iv_conn.get("status") != "disconnected" and iv_conn.get("access_token_enc"):
                iv_token = device_providers.decrypt_oauth_token(iv_conn.get("access_token_enc"))
            if not iv_token:
                env_iv = (os.environ.get("INTERVALS_API_KEY") or "").strip()
                if env_iv and env_iv != "YOUR_INTERVALS_API_KEY":
                    iv_token = env_iv
            if iv_token and raw_iv_id:
                iv_prov = device_providers.REGISTRY.get("intervals_icu") or device_providers.IntervalsIcuOAuthProvider()
                iv_poly = iv_prov.fetch_activity_polyline(iv_token, raw_iv_id)
                if len(iv_poly) >= 2:
                    saved_iv = database.save_activity_stream(
                        external_id,
                        iv_poly,
                        detail.get("splits") or [],
                        detail.get("hr_zones") or [],
                        detail.get("chart_series") or {},
                        detail.get("elevation_gain") or 0,
                        laps=detail.get("laps") or None,
                    )
                    if saved_iv:
                        detail = saved_iv
        except Exception as iv_poly_exc:
            print(f"[Intervals Polyline] Detail fetch note for {external_id}: {iv_poly_exc}")
    elif needs_stream_refresh and garmin_client.is_garmin_connected():
        det = garmin_client.get_garmin_activity_details(external_id)
        if det.get("polyline") or det.get("splits"):
            saved_detail = database.save_activity_stream(
                external_id,
                det.get("polyline"),
                det.get("splits", []),
                det.get("hr_zones", []),
                det.get("chart_series", {}),
                det.get("elevation_gain", 0),
                laps=det.get("laps") or None,
            )
            if saved_detail:
                detail = saved_detail

    # 1. Enrich splits with GAP (Grade Adjusted Pace) & compute avg_gap_str
    splits = detail.get("splits") or []
    gap_secs = []
    for s in splits:
        if not s.get("gap_sec") and s.get("pace_sec"):
            km_len = float(s.get("km") or 1.0)
            dist_m = km_len * 1000.0 if s.get("is_partial") else 1000.0
            grade_pct = (float(s.get("elev_diff") or 0.0) / max(50.0, dist_m)) * 100.0
            g_sec = garmin_client.calculate_gap_sec(float(s["pace_sec"]), grade_pct)
            s["gap_sec"] = g_sec
            s["gap_str"] = f"{_fmt_mmss(g_sec)} /km" if g_sec else s.get("pace_str")
        if s.get("gap_sec"):
            gap_secs.append(float(s["gap_sec"]))
    if gap_secs:
        detail["avg_gap_str"] = f"{_fmt_mmss(sum(gap_secs) / len(gap_secs))} /km"
    else:
        detail["avg_gap_str"] = detail.get("avg_pace_str") or "—"

    # 2. Pace Distribution (Z1-Z6) calibrated by threshold_pace_sec
    thresh_raw = database.get_setting("threshold_pace_sec")
    threshold_sec = float(thresh_raw) if thresh_raw else 285.0
    detail["pace_distribution"] = _compute_pace_distribution(
        detail.get("chart_series") or {},
        float(detail.get("duration_min") or 0),
        threshold_sec=threshold_sec,
    )

    # 3. Extended HR Analysis (time_sec, time_str, trimp_points, cardiac_drift_pct)
    hr_analysis = _enrich_hr_analysis(
        detail.get("hr_zones") or [],
        detail.get("chart_series") or {},
        float(detail.get("duration_min") or 0),
        detail.get("avg_hr"),
        detail.get("max_hr"),
    )
    detail["hr_zones"] = hr_analysis["zones"]
    detail["hr_analysis"] = hr_analysis

    # 4. Matched Runs (same route ±7% dist, <200m start/end)
    detail["matched_runs"] = _find_matched_runs(detail)
    return detail


@app.get("/api/activity/{external_id}/analysis", dependencies=[Depends(require_owner_session)])
async def api_activity_deep_analysis(external_id: str, refresh: bool = False):
    """
    Paso 4: Deep interval & cycling analysis endpoint.
    Tries Garmin laps -> Strava laps -> stream segment detection, classifies session,
    computes type-specific metrics, and adds grounded Gemini AI interpretation.
    """
    detail = database.get_activity_detail(external_id)
    if not detail:
        raise HTTPException(status_code=404, detail="Actividad no encontrada")

    if not refresh and detail.get("analysis") and isinstance(detail["analysis"], dict) and detail["analysis"].get("tipo"):
        return detail["analysis"]

    cs = detail.get("chart_series") or {}
    laps = detail.get("laps") or []

    # 1. Try Garmin details/laps if missing high-res stream or laps
    if (not laps or "power_w" not in cs) and garmin_client.is_garmin_connected():
        det = garmin_client.get_garmin_activity_details(external_id, max_chart_size=1500)
        if det.get("polyline") or det.get("splits") or det.get("laps"):
            laps = det.get("laps") or laps
            cs = det.get("chart_series") or cs
            saved = database.save_activity_stream(
                external_id,
                det.get("polyline"),
                det.get("splits", []),
                det.get("hr_zones", []),
                cs,
                det.get("elevation_gain", 0),
                laps=laps if laps else None,
            )
            if saved:
                detail = saved

    # 2. Fallback to Strava laps if Garmin laps were unavailable
    if not laps and strava_client.is_strava_configured():
        strava_laps = strava_client.find_matching_strava_laps(
            detail.get("start_date", ""),
            detail.get("sport_type", "Carrera"),
            float(detail.get("distance_km") or 0),
        )
        if strava_laps:
            laps = strava_laps

    # 3. Check athlete FTP strictly from profile setting (None if unconfigured)
    ftp_raw = database.get_setting("ftp")
    athlete_ftp: Optional[float] = None
    if ftp_raw:
        try:
            val = float(ftp_raw)
            if val > 50:
                athlete_ftp = val
        except Exception:
            athlete_ftp = None

    analysis = analytics_engine.analyze_activity_deep(
        detail,
        laps=laps,
        stream=cs,
        planned_day=None,
        athlete_ftp=athlete_ftp,
    )
    analysis["ai_interpretation"] = ai_coach.generate_session_deep_interpretation(analysis)
    database.save_activity_analysis(external_id, analysis, laps=laps if laps else None)
    return analysis


class ThresholdPacePayload(BaseModel):
    threshold_pace_sec: int = 285


@app.get("/api/settings/threshold-pace", dependencies=[Depends(require_owner_session)])
async def get_threshold_pace():
    raw = database.get_setting("threshold_pace_sec")
    sec = int(float(raw)) if raw else 285
    return {"threshold_pace_sec": sec, "threshold_pace_str": f"{_fmt_mmss(sec)} /km"}


@app.post("/api/settings/threshold-pace", dependencies=[Depends(require_owner_session)])
async def set_threshold_pace(payload: ThresholdPacePayload):
    sec = max(150, min(600, int(payload.threshold_pace_sec)))
    database.set_setting("threshold_pace_sec", str(sec))
    return {"status": "ok", "threshold_pace_sec": sec, "threshold_pace_str": f"{_fmt_mmss(sec)} /km"}


class ActivityUpdatePayload(BaseModel):
    description: Optional[str] = None
    private_notes: Optional[str] = None
    gear_id: Optional[int] = None


@app.patch("/api/activities/{external_id}", dependencies=[Depends(require_owner_session)])
async def api_patch_activity(external_id: str, payload: ActivityUpdatePayload):
    updated = database.update_activity_metadata(
        external_id,
        description=payload.description,
        private_notes=payload.private_notes,
        gear_id=payload.gear_id,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Actividad no encontrada")
    return {"status": "ok", "activity": updated}


@app.get("/api/activities/{external_id}/gpx", dependencies=[Depends(require_owner_session)])
async def api_export_activity_gpx(external_id: str):
    from xml.sax.saxutils import escape
    detail = database.get_activity_detail(external_id)
    if not detail:
        raise HTTPException(status_code=404, detail="Actividad no encontrada")
    poly = detail.get("polyline") or []
    if not poly:
        raise HTTPException(status_code=400, detail="La actividad no tiene polilínea GPS")

    act_name = escape(str(detail.get("name") or "Actividad AaronFit"))
    sport = escape(str(detail.get("sport_type") or "running"))
    elevs = (detail.get("chart_series") or {}).get("elevation_m") or []
    valid_pts = [pt for pt in poly if isinstance(pt, (list, tuple)) and len(pt) >= 2]
    pts_lines = []
    for idx, pt in enumerate(valid_pts):
        lat, lon = float(pt[0]), float(pt[1])
        ele_tag = ""
        if elevs and len(valid_pts) > 1:
            e_idx = min(len(elevs) - 1, round(idx * (len(elevs) - 1) / (len(valid_pts) - 1)))
            if elevs[e_idx] is not None:
                ele_tag = f"<ele>{float(elevs[e_idx]):.1f}</ele>"
        pts_lines.append(f'      <trkpt lat="{lat:.6f}" lon="{lon:.6f}">{ele_tag}</trkpt>')
    pts_xml = "\n".join(pts_lines)
    gpx_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="AaronFit" xmlns="http://www.topografix.com/GPX/1/1">
  <metadata>
    <name>{act_name}</name>
  </metadata>
  <trk>
    <name>{act_name}</name>
    <type>{sport}</type>
    <trkseg>
{pts_xml}
    </trkseg>
  </trk>
</gpx>
"""
    return Response(
        content=gpx_xml.encode("utf-8"),
        media_type="application/gpx+xml",
        headers={"Content-Disposition": f'attachment; filename="aaronfit_{external_id}.gpx"'},
    )


@app.get("/api/analytics/summit", dependencies=[Depends(require_owner_session)])
async def api_summit_analytics():
    from datetime import date, timedelta
    today = date.today()
    start_84 = today - timedelta(days=83)
    start_warmup = (today - timedelta(days=180)).isoformat()

    # Read precomputed daily_summaries (full history for consistent EWMA CTL) + lightweight 90d activities
    summaries = database.get_daily_summaries()
    recent_acts = database.get_activities_for_analytics(days=90)

    daily_load: dict = {}
    for a in recent_acts:
        d_str = (a.get("start_date") or "")[:10]
        if not d_str:
            continue
        daily_load.setdefault(d_str, []).append({
            "sport_type": a.get("sport_type", "Carrera"),
            "km": float(a.get("distance_km") or 0),
            "min": float(a.get("duration_min") or 0),
            "name": a.get("name", ""),
            "relative_effort": a.get("relative_effort"),
        })

    training_log = []
    for i in range(84):
        d = start_84 + timedelta(days=i)
        ds = d.isoformat()
        entries = daily_load.get(ds, [])
        training_log.append({
            "date": ds,
            "weekday": d.weekday(),
            "entries": entries,
            "total_km": round(sum(e["km"] for e in entries), 1),
            "total_min": round(sum(e["min"] for e in entries)),
        })

    # 2. Fitness & Freshness 90-day curve via decoupled analytics_engine (zero artificial seed)
    ewma = analytics_engine.compute_training_load_ewma(summaries, ref_date=today, output_days=90)

    all_prs = database.get_personal_records()
    gps_prs = [p for p in all_prs if int(p.get("is_official") or 0) == 0]
    official_prs = [p for p in all_prs if int(p.get("is_official") or 0) == 1]
    return {
        "training_log": training_log,
        "fitness_curve": ewma["curve"],
        "load_meta": {
            "source": ewma["source"],
            "sample_quality": ewma["sample_quality"],
            "active_days": ewma["active_days"],
        },
        "personal_records": gps_prs,
        "official_records": official_prs,
    }


@app.get("/api/analytics/overview", dependencies=[Depends(require_owner_session)])
async def api_analytics_overview(days: int = 730):
    safe_days = max(30, min(1825, days))
    acts = database.get_activities_for_analytics(days=safe_days)
    summaries = database.get_daily_summaries()
    hr_streams = database.get_cached_hr_zones(limit=200)
    return analytics_engine.build_ai_ready_analytics_snapshot(acts, summaries, hr_streams)


@app.get("/api/analytics/efficiency", dependencies=[Depends(require_owner_session)])
async def api_analytics_efficiency(recent_days: int = 42, baseline_days: int = 42):
    acts = database.get_activities_for_analytics(days=recent_days + baseline_days + 30)
    return analytics_engine.compute_aerobic_efficiency(acts, recent_days=recent_days, baseline_days=baseline_days)


@app.get("/api/analytics/ai-interpretation", dependencies=[Depends(require_owner_session)])
async def api_analytics_ai_interpretation(days: int = 730, refresh: bool = False):
    if not garmin_client.is_garmin_connected():
        raise HTTPException(status_code=401, detail="Garmin Connect no está vinculado todavía.")
    safe_days = max(30, min(1825, days))
    acts = database.get_activities_for_analytics(days=safe_days)
    summaries = database.get_daily_summaries()
    hr_streams = database.get_cached_hr_zones(limit=200)
    snapshot = analytics_engine.build_ai_ready_analytics_snapshot(acts, summaries, hr_streams)
    interpretation = ai_coach.generate_analytics_interpretation(snapshot, use_cache=not refresh)
    return {
        "status": "ok",
        "interpretation": interpretation,
        "snapshot_scope": snapshot.get("data_scope"),
    }


class CoachAskPayload(BaseModel):
    question: str
    refresh: bool = False
    athlete_id: Optional[str] = None


class CoachMemoryUpdatePayload(BaseModel):
    athlete_id: Optional[str] = None
    confirmed_profile: Optional[dict] = None
    active_goals: Optional[list] = None
    pending_hypotheses: Optional[list] = None


class AuthLoginPayload(BaseModel):
    username: str
    password: str


@app.post("/api/auth/login")
async def api_auth_login(payload: AuthLoginPayload, request: Request):
    athlete_id = auth.verify_owner_credentials(payload.username, payload.password)
    if not athlete_id:
        raise HTTPException(status_code=401, detail="Credenciales incorrectas.")
    session_info = auth.create_session_token(athlete_id=athlete_id)
    resp = JSONResponse({"status": "ok", "athlete_id": athlete_id, "csrf_token": session_info["csrf_token"]})
    auth.set_session_cookies(resp, request, session_info)
    return resp


@app.post("/api/auth/logout")
async def api_auth_logout(request: Request):
    session_payload = auth.get_authenticated_session(request)
    auth.revoke_session_jti(str(session_payload.get("jti") or ""), int(session_payload.get("exp") or 0))
    resp = JSONResponse({"status": "ok"})
    auth.clear_session_cookies(resp, request)
    return resp


@app.get("/api/auth/session")
async def api_auth_session(request: Request):
    session_payload = auth.get_authenticated_session(request)
    return {
        "authenticated": True,
        "athlete_id": str(session_payload["sub"]),
        "csrf_token": str(session_payload["csrf"]),
    }


def _resolve_coach_athlete_id(
    requested_athlete_id: Optional[str] = None,
    authenticated_athlete_id: str = "aaron",
) -> str:
    """
    Derives athlete identity strictly from the authenticated session.
    Rejects any mismatched athlete_id parameter with HTTP 403 to prevent impersonation/IDOR.
    """
    auth_id = str(authenticated_athlete_id or "").strip()
    if not auth_id:
        raise HTTPException(status_code=401, detail="Autenticación requerida.")
    if requested_athlete_id is not None and str(requested_athlete_id).strip() not in ("", auth_id):
        raise HTTPException(
            status_code=403,
            detail="Acceso denegado: no se permite suplantar ni acceder a otro atleta.",
        )
    return auth_id


def _build_coach_context_v1_from_db(athlete_id: str = "aaron") -> dict:
    from datetime import date
    resolved_id = _resolve_coach_athlete_id(athlete_id, authenticated_athlete_id=athlete_id)
    acts = database.get_activities_for_analytics(days=730)
    summaries = database.get_daily_summaries()
    hr_streams = database.get_cached_hr_zones(limit=200)

    def _json_setting(key: str):
        raw = database.get_setting(key)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return None

    athlete_profile = _json_setting("garmin_athlete_profile")
    race_goal = _json_setting("carrera_objetivo")
    training_goals = _json_setting("training_goals")
    raw_tp = database.get_setting("athlete_threshold_pace")
    threshold_pace_sec = float(raw_tp) if raw_tp else None

    today_str = date.today().isoformat()
    try:
        wellness_payload = _compute_wellness_payload(today_str, include_ai=False)
    except Exception:
        wellness_payload = None

    coach_mem = database.build_coach_memory_snapshot(athlete_id=resolved_id, ref_date=today_str)

    return analytics_engine.build_gemini_coach_context_v1(
        acts,
        summaries,
        hr_streams,
        athlete_profile=athlete_profile,
        race_goal=race_goal,
        training_goals=training_goals,
        threshold_pace_sec=threshold_pace_sec,
        wellness_payload=wellness_payload,
        coach_memory=coach_mem,
    )


@app.get("/api/coach/context")
async def api_coach_context(
    athlete_id: Optional[str] = None,
    auth_athlete: str = Depends(auth.require_authenticated_athlete),
):
    resolved_id = _resolve_coach_athlete_id(athlete_id, authenticated_athlete_id=auth_athlete)
    if not garmin_client.is_garmin_connected():
        raise HTTPException(status_code=401, detail="Garmin Connect no está vinculado todavía.")
    ctx = _build_coach_context_v1_from_db(athlete_id=resolved_id)
    return {"status": "ok", "context": ai_coach.sanitize_snapshot_for_gemini(ctx)}


@app.get("/api/coach/briefing")
async def api_coach_briefing(
    refresh: bool = False,
    athlete_id: Optional[str] = None,
    auth_athlete: str = Depends(auth.require_authenticated_athlete),
):
    resolved_id = _resolve_coach_athlete_id(athlete_id, authenticated_athlete_id=auth_athlete)
    if not garmin_client.is_garmin_connected():
        raise HTTPException(status_code=401, detail="Garmin Connect no está vinculado todavía.")
    ctx = _build_coach_context_v1_from_db(athlete_id=resolved_id)
    coach_resp = ai_coach.generate_gemini_coach_v1(
        ctx,
        athlete_id=resolved_id,
        operation_type="briefing",
        use_cache=not refresh,
    )
    if not coach_resp.get("cache_hit"):
        database.record_coach_interaction(
            athlete_id=resolved_id,
            interaction_type="briefing",
            question_summary=None,
            recommendation=coach_resp.get("recomendacion_siguiente_entrenamiento"),
            evidences=coach_resp.get("evidencias"),
            source_mode=coach_resp.get("source_mode", "deterministic_fallback"),
            source_data_hash=ctx.get("source_data_hash", ""),
            confidence_level=(coach_resp.get("confianza") or {}).get("nivel"),
            valid_until=ctx.get("reference_date"),
        )
    return {
        "status": "ok",
        "coach": coach_resp,
        "context_summary": {
            "schema_version": ctx.get("schema_version"),
            "reference_date": ctx.get("reference_date"),
            "source_data_hash": ctx.get("source_data_hash"),
            "metadatos_metricas": ctx.get("metadatos_metricas"),
        },
    }


@app.post("/api/coach/ask")
async def api_coach_ask(
    payload: CoachAskPayload,
    auth_athlete: str = Depends(auth.require_authenticated_athlete),
):
    resolved_id = _resolve_coach_athlete_id(payload.athlete_id, authenticated_athlete_id=auth_athlete)
    if not garmin_client.is_garmin_connected():
        raise HTTPException(status_code=401, detail="Garmin Connect no está vinculado todavía.")
    q = (payload.question or "").strip()
    if not q:
        raise HTTPException(status_code=400, detail="La pregunta no puede estar vacía.")
    ctx = _build_coach_context_v1_from_db(athlete_id=resolved_id)
    coach_resp = ai_coach.generate_gemini_coach_v1(
        ctx,
        question=q,
        athlete_id=resolved_id,
        operation_type="ask",
        use_cache=not payload.refresh,
    )
    if not coach_resp.get("cache_hit"):
        database.record_coach_interaction(
            athlete_id=resolved_id,
            interaction_type="ask",
            question_summary=q,
            recommendation=coach_resp.get("recomendacion_siguiente_entrenamiento"),
            evidences=coach_resp.get("evidencias"),
            source_mode=coach_resp.get("source_mode", "deterministic_fallback"),
            source_data_hash=ctx.get("source_data_hash", ""),
            confidence_level=(coach_resp.get("confianza") or {}).get("nivel"),
            valid_until=ctx.get("reference_date"),
        )
    return {
        "status": "ok",
        "question": q,
        "coach": coach_resp,
        "context_summary": {
            "schema_version": ctx.get("schema_version"),
            "reference_date": ctx.get("reference_date"),
            "source_data_hash": ctx.get("source_data_hash"),
        },
    }


@app.get("/api/coach/memory")
async def api_get_coach_memory(
    athlete_id: Optional[str] = None,
    auth_athlete: str = Depends(auth.require_authenticated_athlete),
):
    resolved_id = _resolve_coach_athlete_id(athlete_id, authenticated_athlete_id=auth_athlete)
    snap = database.build_coach_memory_snapshot(athlete_id=resolved_id)
    return {"status": "ok", "memory": snap}


@app.post("/api/coach/memory")
async def api_upsert_coach_memory(
    payload: CoachMemoryUpdatePayload,
    auth_athlete: str = Depends(auth.require_authenticated_athlete),
):
    resolved_id = _resolve_coach_athlete_id(payload.athlete_id, authenticated_athlete_id=auth_athlete)
    try:
        updated = database.upsert_coach_memory(
            athlete_id=resolved_id,
            confirmed_profile=payload.confirmed_profile,
            active_goals=payload.active_goals,
            pending_hypotheses=payload.pending_hypotheses,
        )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    ai_coach.invalidate_ai_cache()
    return {"status": "ok", "memory": updated}


# ==============================================================================
# SUBFASE 6.6.2B / 6.6.2C — ADAPTIVE COACH API ENDPOINTS
# ==============================================================================

import uuid as _uuid_mod
from pydantic import ConfigDict

# Configurable cooldown (seconds) per authenticated athlete for POST /api/coach/adaptive/evaluate.
# Persisted in app_settings for best-effort sharing across Vercel instances + in-memory fast-path.
# Note: without an external atomic store (e.g. Redis), concurrent cold-start bursts on different
# Vercel instances still have a small best-effort window.
ADAPTIVE_EVALUATE_COOLDOWN_SEC = 10.0
ADAPTIVE_REJECT_REASON_MAX_LEN = 500
_ADAPTIVE_EVAL_RL_MEM: dict = {}


def _enforce_adaptive_evaluate_rate_limit(athlete_id: str) -> None:
    cooldown = float(ADAPTIVE_EVALUATE_COOLDOWN_SEC)
    if cooldown <= 0:
        return
    now = time.time()
    last_mem = float(_ADAPTIVE_EVAL_RL_MEM.get(athlete_id) or 0.0)
    if (now - last_mem) < cooldown:
        raise HTTPException(
            status_code=429,
            detail="Demasiadas solicitudes de evaluación adaptativa. Espera unos segundos antes de reintentar.",
        )
    rl_key = f"adaptive_eval_rl:{athlete_id}"
    try:
        raw_ts = database.get_setting(rl_key)
        if raw_ts:
            last_db = float(raw_ts)
            if (now - last_db) < cooldown:
                _ADAPTIVE_EVAL_RL_MEM[athlete_id] = last_db
                raise HTTPException(
                    status_code=429,
                    detail="Demasiadas solicitudes de evaluación adaptativa. Espera unos segundos antes de reintentar.",
                )
    except HTTPException:
        raise
    except Exception:
        pass
    _ADAPTIVE_EVAL_RL_MEM[athlete_id] = now
    try:
        database.set_setting(rl_key, str(now))
    except Exception:
        pass


def _validate_iso_date_str(raw_date: str, field_name: str = "week_start") -> str:
    from datetime import date as _date_cls
    val = str(raw_date or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", val):
        raise HTTPException(status_code=422, detail=f"Formato inválido para '{field_name}' (esperado YYYY-MM-DD).")
    try:
        _date_cls.fromisoformat(val)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Fecha inválida para '{field_name}'.")
    return val


def _validate_proposal_uuid(proposal_id: str) -> str:
    raw = str(proposal_id or "").strip()
    try:
        return str(_uuid_mod.UUID(raw))
    except ValueError:
        raise HTTPException(status_code=422, detail="El identificador 'proposal_id' debe ser un UUID válido.")


class AdaptiveEvaluatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    use_gemini: bool = True
    athlete_id: Optional[str] = None


class AdaptiveAcceptPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    athlete_id: Optional[str] = None


class AdaptiveRejectPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str
    athlete_id: Optional[str] = None


class AdaptiveApplyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: bool = False
    athlete_id: Optional[str] = None


def _summarize_proposal_for_api(prop: dict) -> dict:
    dec = prop.get("decision") or {}
    return {
        "proposal_id": prop.get("proposal_uuid"),
        "week_start": prop.get("week_start"),
        "status": prop.get("status"),
        "applicable": bool(prop.get("applicable")),
        "triggered_rule_id": prop.get("triggered_rule_id"),
        "allowed_action": dec.get("allowed_action"),
        "volume_delta_pct": float(prop.get("volume_delta_pct") or 0.0),
        "confidence_level": prop.get("confidence_level"),
        "source_data_hash": prop.get("source_data_hash"),
        "original_plan_hash": prop.get("original_plan_hash"),
        "rules_version": prop.get("rules_version"),
        "evidences": list(prop.get("evidences") or []),
        "limitations": list(prop.get("limitations") or []),
        "diffs": list(prop.get("diffs") or []),
        "explanation": prop.get("explanation"),
        "explanation_source_mode": prop.get("explanation_source_mode"),
        "created_at": prop.get("created_at"),
        "updated_at": prop.get("updated_at"),
    }


def _raise_http_for_adaptive_error(exc: Exception) -> None:
    if isinstance(exc, adaptive_history.AdaptiveProposalNotFoundError):
        raise HTTPException(status_code=404, detail="Propuesta adaptativa no encontrada.")
    if isinstance(exc, adaptive_history.AdaptiveProposalConflictError):
        raise HTTPException(status_code=409, detail="Conflicto de estado: la propuesta no admite esta transición.")
    if isinstance(exc, adaptive_history.AdaptiveProposalValidationError):
        msg_low = str(exc).lower()
        if any(tok in msg_low for tok in ("hash", "obsoleta", "cambiado", "vigencia")):
            raise HTTPException(status_code=409, detail="Conflicto de vigencia: el plan o contexto han cambiado.")
        raise HTTPException(status_code=422, detail="Datos o condiciones de la propuesta no válidos.")
    if isinstance(exc, adaptive_service.AdaptiveServiceStageError):
        raise HTTPException(status_code=503, detail="Servicio adaptativo temporalmente no disponible.")
    raise HTTPException(status_code=503, detail="Error interno en el servicio adaptativo.")


@app.post("/api/coach/adaptive/evaluate")
async def api_adaptive_evaluate(
    payload: Optional[AdaptiveEvaluatePayload] = None,
    auth_athlete: str = Depends(auth.require_authenticated_athlete),
):
    body = payload or AdaptiveEvaluatePayload()
    resolved_id = _resolve_coach_athlete_id(body.athlete_id, authenticated_athlete_id=auth_athlete)
    _enforce_adaptive_evaluate_rate_limit(resolved_id)
    try:
        res = adaptive_service.run_adaptive_coach_cycle(
            athlete_id=resolved_id,
            use_gemini=bool(body.use_gemini),
            use_cache=True,
        )
    except Exception as exc:
        _raise_http_for_adaptive_error(exc)

    return {
        "status": "ok",
        "service_status": res["service_status"],
        "source_mode": res["source_mode"],
        "persistence": res["persistence"],
        "recommendation": {
            "proposal_id": res["proposal_id"],
            "week_start": res["week_start"],
            "status": res["status"],
            "applicable": res["applicable"],
            "triggered_rule_id": res["triggered_rule_id"],
            "allowed_action": res["allowed_action"],
            "volume_delta_pct": res["volume_delta_pct"],
            "confidence_level": res["confidence_level"],
            "source_data_hash": res["source_data_hash"],
            "original_plan_hash": res["original_plan_hash"],
            "rules_version": res["rules_version"],
            "evidences": res["evidences"],
            "limitations": res["limitations"],
            "diffs": res["diffs"],
            "explanation": res["explanation"],
        },
    }


def _trigger_autonomous_coach_safe(
    trigger_source: str,
    athlete_id: str = "aaron",
    *,
    use_gemini: bool = True,
) -> None:
    try:
        res = adaptive_service.maybe_run_autonomous_coach(
            trigger_source,
            athlete_id=athlete_id,
            use_gemini=use_gemini,
        )
        print(
            f"[AutonomousCoach] source={trigger_source} status={res.get('status')} "
            f"rule={res.get('triggered_rule_id')} reason={res.get('reason', '')}"
        )
    except Exception as exc:
        print(f"[AutonomousCoach] Error no bloqueante ({trigger_source}): {exc}")


def _get_coach_eval_interval_hours() -> int:
    try:
        raw = os.getenv("AARONFIT_COACH_EVAL_INTERVAL_HOURS", "24").strip()
        return max(1, min(168, int(raw or 24)))
    except Exception:
        return 24


@app.get("/api/coach/adaptive/active")
async def api_adaptive_active(
    week_start: Optional[str] = None,
    include_history: bool = False,
    history_limit: int = 10,
    athlete_id: Optional[str] = None,
    auth_athlete: str = Depends(auth.require_authenticated_athlete),
):
    from datetime import date, timedelta
    resolved_id = _resolve_coach_athlete_id(athlete_id, authenticated_athlete_id=auth_athlete)
    if not week_start:
        today = date.today()
        w_start = (today - timedelta(days=today.weekday())).isoformat()
    else:
        w_start = _validate_iso_date_str(week_start, "week_start")

    active = adaptive_service.get_active_recommendation(athlete_id=resolved_id, week_start=w_start)
    coach_status = adaptive_service.get_autonomous_coach_status(
        athlete_id=resolved_id,
        week_start=w_start,
        eval_interval_hours=_get_coach_eval_interval_hours(),
    )

    history_items = []
    if include_history:
        lim = max(1, min(25, int(history_limit or 10)))
        rows = adaptive_history.list_adaptive_proposals(athlete_id=resolved_id, week_start=w_start, limit=lim)
        history_items = [_summarize_proposal_for_api(r) for r in rows]

    return {
        "status": "ok",
        "week_start": w_start,
        "active_recommendation": _summarize_proposal_for_api(active) if active else None,
        "coach_status": coach_status,
        "history": history_items,
    }


@app.api_route("/api/coach/adaptive/autonomous/cron", methods=["GET", "POST"])
async def api_adaptive_autonomous_cron(request: Request):
    import hmac
    cron_secret = os.getenv("CRON_SECRET", "").strip()
    if not cron_secret:
        raise HTTPException(status_code=503, detail="Cron autónomo no configurado.")

    auth_header = (request.headers.get("authorization") or "").strip()
    token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
    if not token or not hmac.compare_digest(token, cron_secret):
        raise HTTPException(status_code=401, detail="No autorizado para ejecutar el cron autónomo.")

    cron_enabled = os.getenv("AARONFIT_COACH_CRON_ENABLED", "0").strip().lower() in ("1", "true", "yes")
    if not cron_enabled:
        return {
            "status": "disabled",
            "reason": "AARONFIT_COACH_CRON_ENABLED!=1",
            "eval_interval_hours": _get_coach_eval_interval_hours(),
        }

    return adaptive_service.run_scheduled_autonomous_check(
        athlete_id="aaron",
        eval_interval_hours=_get_coach_eval_interval_hours(),
        use_gemini=True,
    )


_AUTONOMOUS_TRIGGER_RL_MEM: dict = {}


@app.post("/api/coach/adaptive/autonomous/trigger")
async def api_adaptive_autonomous_trigger(
    request: Request,
    trigger_source: str = "explicit_system_trigger",
    use_gemini: bool = False,
    athlete_id: Optional[str] = None,
    auth_athlete: str = Depends(auth.require_authenticated_athlete),
):
    resolved_id = _resolve_coach_athlete_id(athlete_id, authenticated_athlete_id=auth_athlete)
    now_ts = time.time()
    recent = [t for t in _AUTONOMOUS_TRIGGER_RL_MEM.get(resolved_id, []) if (now_ts - t) < 60.0]
    if len(recent) >= 15:
        raise HTTPException(status_code=429, detail="Demasiadas solicitudes de disparo autónomo.")
    recent.append(now_ts)
    _AUTONOMOUS_TRIGGER_RL_MEM[resolved_id] = recent
    res = adaptive_service.maybe_run_autonomous_coach(
        trigger_source,
        athlete_id=resolved_id,
        use_gemini=bool(use_gemini),
    )
    return {
        "status": "ok",
        "autonomous_run": res,
    }


@app.post("/api/coach/adaptive/proposals/{proposal_id}/accept")
async def api_adaptive_accept(
    proposal_id: str,
    payload: Optional[AdaptiveAcceptPayload] = None,
    auth_athlete: str = Depends(auth.require_authenticated_athlete),
):
    body = payload or AdaptiveAcceptPayload()
    resolved_id = _resolve_coach_athlete_id(body.athlete_id, authenticated_athlete_id=auth_athlete)
    pid = _validate_proposal_uuid(proposal_id)
    try:
        updated = adaptive_service.accept_proposal(pid, athlete_id=resolved_id)
    except Exception as exc:
        _raise_http_for_adaptive_error(exc)
    return {"status": "ok", "proposal": _summarize_proposal_for_api(updated)}


@app.post("/api/coach/adaptive/proposals/{proposal_id}/reject")
async def api_adaptive_reject(
    proposal_id: str,
    payload: AdaptiveRejectPayload,
    auth_athlete: str = Depends(auth.require_authenticated_athlete),
):
    resolved_id = _resolve_coach_athlete_id(payload.athlete_id, authenticated_athlete_id=auth_athlete)
    pid = _validate_proposal_uuid(proposal_id)
    clean_reason = re.sub(r"[\x00-\x1f\x7f]+", " ", (payload.reason or "")).strip()
    if not clean_reason:
        raise HTTPException(status_code=422, detail="El motivo de rechazo es obligatorio.")
    if len(clean_reason) > ADAPTIVE_REJECT_REASON_MAX_LEN:
        raise HTTPException(
            status_code=422,
            detail=f"El motivo de rechazo supera la longitud máxima ({ADAPTIVE_REJECT_REASON_MAX_LEN} caracteres).",
        )
    try:
        updated = adaptive_service.reject_proposal(pid, athlete_id=resolved_id, reason=clean_reason)
    except Exception as exc:
        _raise_http_for_adaptive_error(exc)
    return {"status": "ok", "proposal": _summarize_proposal_for_api(updated)}


@app.post("/api/coach/adaptive/proposals/{proposal_id}/apply")
async def api_adaptive_apply(
    proposal_id: str,
    payload: AdaptiveApplyPayload,
    auth_athlete: str = Depends(auth.require_authenticated_athlete),
):
    resolved_id = _resolve_coach_athlete_id(payload.athlete_id, authenticated_athlete_id=auth_athlete)
    pid = _validate_proposal_uuid(proposal_id)
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Se requiere confirmación explícita (confirm=true) para aplicar la propuesta.")
    try:
        applied = adaptive_service.apply_proposal(pid, athlete_id=resolved_id)
    except Exception as exc:
        _raise_http_for_adaptive_error(exc)
    return {
        "status": "ok",
        "applied": bool(applied.get("applied")),
        "changes_applied": int(applied.get("changes_applied") or 0),
        "proposal": _summarize_proposal_for_api(applied["proposal"]),
    }


@app.get("/api/analytics/compare", dependencies=[Depends(require_owner_session)])
async def api_analytics_compare(start_a: str, end_a: str, start_b: str, end_b: str, label: str = "Periodo personalizado"):
    acts = database.get_activities_for_analytics(days=1095)
    return analytics_engine.compare_periods(acts, start_a[:10], end_a[:10], start_b[:10], end_b[:10], label=label)


class GearCreatePayload(BaseModel):
    name: str
    gear_type: str = "shoes"
    brand: str = ""
    initial_km: float = 0.0
    alert_km: float = 650.0


@app.get("/api/gear", dependencies=[Depends(require_owner_session)])
async def api_get_gear():
    return {"gear": database.get_gear_list()}


@app.post("/api/gear", dependencies=[Depends(require_owner_session)])
async def api_add_gear(payload: GearCreatePayload):
    gear = database.add_or_update_gear(
        payload.name, payload.gear_type, payload.brand, payload.initial_km, payload.alert_km
    )
    invalidate_dashboard_cache()
    return {"status": "ok", "gear": gear}


class ActivityRpePayload(BaseModel):
    rpe: int


@app.post("/api/activities/{external_id}/rpe", dependencies=[Depends(require_owner_session)])
async def api_set_activity_rpe(external_id: str, payload: ActivityRpePayload):
    if payload.rpe < 1 or payload.rpe > 10:
        raise HTTPException(status_code=400, detail="RPE debe estar entre 1 y 10")
    res = database.update_activity_rpe(external_id, payload.rpe)
    if not res:
        raise HTTPException(status_code=404, detail="Actividad no encontrada")
    invalidate_dashboard_cache()
    return {"status": "ok", **res}


class OfficialPrPayload(BaseModel):
    category: str
    label: str
    best_value: str
    achieved_date: str = ""


@app.post("/api/personal-records/official", dependencies=[Depends(require_owner_session)])
async def api_upsert_official_pr(payload: OfficialPrPayload):
    records = database.upsert_official_pr(
        payload.category, payload.label, payload.best_value, payload.achieved_date
    )
    official = [p for p in records if int(p.get("is_official") or 0) == 1]
    return {"status": "ok", "official_records": official}


class SegmentCreatePayload(BaseModel):
    name: str
    sport_type: str = "Carrera"
    activity_id: Optional[str] = None
    start_lat: Optional[float] = None
    start_lon: Optional[float] = None
    end_lat: Optional[float] = None
    end_lon: Optional[float] = None
    distance_m: float = 0.0
    elevation_gain: float = 0.0


@app.get("/api/segments", dependencies=[Depends(require_owner_session)])
async def api_get_segments():
    return {"segments": database.get_segments_with_efforts()}


@app.post("/api/segments", dependencies=[Depends(require_owner_session)])
async def api_create_segment(payload: SegmentCreatePayload):
    s_lat, s_lon = payload.start_lat, payload.start_lon
    e_lat, e_lon = payload.end_lat, payload.end_lon
    dist_m = payload.distance_m
    elev = payload.elevation_gain
    sport = payload.sport_type

    if payload.activity_id and (s_lat is None or e_lat is None):
        act = database.get_activity_detail(payload.activity_id)
        if not act or not act.get("polyline") or len(act["polyline"]) < 2:
            raise HTTPException(status_code=400, detail="La actividad no tiene polilínea GPS")
        poly = act["polyline"]
        s_lat, s_lon = float(poly[0][0]), float(poly[0][1])
        e_lat, e_lon = float(poly[-1][0]), float(poly[-1][1])
        dist_m = dist_m or float(act.get("distance_km") or 0) * 1000.0
        elev = elev or float(act.get("elevation_gain") or 0)
        sport = act.get("sport_type") or sport

    if s_lat is None or s_lon is None or e_lat is None or e_lon is None:
        raise HTTPException(status_code=400, detail="Coordenadas de inicio y fin requeridas")

    database.create_segment(
        payload.name, sport, s_lat, s_lon, e_lat, e_lon, dist_m, elev
    )
    return {"status": "ok", "segments": database.get_segments_with_efforts()}


class SegmentFromActivityPayload(BaseModel):
    name: str
    activity_id: str
    start_idx: int
    end_idx: int


@app.post("/api/segments/from-activity", dependencies=[Depends(require_owner_session)])
async def api_create_segment_from_activity(payload: SegmentFromActivityPayload):
    if not payload.name or not payload.name.strip():
        raise HTTPException(status_code=400, detail="Nombre de segmento requerido")
    try:
        created = database.create_segment_from_activity(
            name=payload.name.strip(),
            activity_id=payload.activity_id,
            start_idx=payload.start_idx,
            end_idx=payload.end_idx,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "status": "ok",
        "segment": created,
        "segments": database.get_segments_with_efforts(),
    }


@app.get("/api/segments/{segment_id}/progression", dependencies=[Depends(require_owner_session)])
async def api_get_segment_progression(segment_id: int, ref_date: Optional[str] = None):
    prog = database.get_segment_progression(segment_id, ref_date=ref_date)
    if not prog:
        raise HTTPException(status_code=404, detail="Segmento no encontrado")
    return {"status": "ok", "progression": prog}


@app.get("/api/maps/heatmap", dependencies=[Depends(require_owner_session)])
async def api_get_personal_heatmap(
    sport_type: Optional[str] = None,
    days: Optional[int] = None,
    ref_date: Optional[str] = None,
):
    data = database.get_personal_heatmap_data(
        sport_type=sport_type,
        days=days,
        ref_date=ref_date,
    )
    return {"status": "ok", "heatmap": data}


class RouteFromActivityPayload(BaseModel):
    name: str
    activity_id: str
    apply_privacy: bool = True


class PrivacyZonePayload(BaseModel):
    label: str = "Casa"
    lat: float
    lon: float
    radius_m: float = 250.0


class TrainingGoalPayload(BaseModel):
    period: str = "weekly"
    sport_type: str = "all"
    target_km: float = 0.0
    target_sessions: int = 0
    label: str = ""


@app.get("/api/routes", dependencies=[Depends(require_owner_session)])
async def api_get_routes():
    return {"status": "ok", "routes": database.get_routes()}


@app.post("/api/routes/from-activity", dependencies=[Depends(require_owner_session)])
async def api_create_route_from_activity(payload: RouteFromActivityPayload):
    if not payload.name or not payload.name.strip():
        raise HTTPException(status_code=400, detail="Nombre de ruta requerido")
    try:
        res = database.create_route_from_activity(
            name=payload.name.strip(),
            activity_id=payload.activity_id,
            apply_privacy=payload.apply_privacy,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return res


@app.get("/api/routes/{route_id}/gpx", dependencies=[Depends(require_owner_session)])
async def api_export_route_gpx(route_id: int, apply_privacy: bool = True):
    res = database.get_route_gpx(route_id, apply_privacy=apply_privacy)
    if not res:
        raise HTTPException(status_code=404, detail="Ruta no encontrada")
    gpx_xml, filename = res
    return Response(
        content=gpx_xml,
        media_type="application/gpx+xml",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/privacy-zones", dependencies=[Depends(require_owner_session)])
async def api_get_privacy_zones():
    return {"status": "ok", "privacy_zones": database.get_privacy_zones()}


@app.post("/api/privacy-zones", dependencies=[Depends(require_owner_session)])
async def api_save_privacy_zone(payload: PrivacyZonePayload):
    return database.save_privacy_zone(
        label=payload.label,
        lat=payload.lat,
        lon=payload.lon,
        radius_m=payload.radius_m,
    )


@app.delete("/api/privacy-zones/{zone_id}", dependencies=[Depends(require_owner_session)])
async def api_delete_privacy_zone(zone_id: int):
    return database.delete_privacy_zone(zone_id)


@app.get("/api/goals", dependencies=[Depends(require_owner_session)])
async def api_get_goals():
    return {"status": "ok", "goals": database.get_training_goals()}


@app.post("/api/goals", dependencies=[Depends(require_owner_session)])
async def api_save_goal(payload: TrainingGoalPayload):
    if payload.target_km <= 0 and payload.target_sessions <= 0:
        raise HTTPException(status_code=400, detail="Define un objetivo de km o sesiones mayor que 0")
    return database.save_training_goal(
        period=payload.period,
        sport_type=payload.sport_type,
        target_km=payload.target_km,
        target_sessions=payload.target_sessions,
        label=payload.label,
    )


@app.get("/api/analytics/upward-trend", dependencies=[Depends(require_owner_session)])
async def api_get_upward_trend(ref_date: Optional[str] = None):
    report = database.get_upward_trend_report(ref_date=ref_date)
    return {"status": "ok", "trend": report}


@app.get("/api/gear/alerts", dependencies=[Depends(require_owner_session)])
async def api_get_gear_alerts():
    return {"status": "ok", "alerts": database.get_gear_wear_alerts()}


# ==========================================
# FASE 5: WELLNESS, DAILY ACTIVITY & READINESS API
# ==========================================
from typing import Any, Dict
import wellness_engine


class WellnessSyncPayload(BaseModel):
    days: int = 14
    end_date: Optional[str] = None
    force: bool = False


class DailyCheckinPayload(BaseModel):
    date: Optional[str] = None
    checkin_date: Optional[str] = None
    energy: Optional[int] = None
    sleep_quality: Optional[int] = None
    muscle_fatigue: Optional[int] = None
    perceived_stress: Optional[int] = None
    general_feeling: Optional[int] = None
    physical_discomfort: Optional[str] = None
    notes: Optional[str] = None


def _build_daily_wellness_context(
    target_date: Optional[str] = None,
    sync_if_missing: bool = False,
    include_ai: bool = False,
    question: Optional[str] = None,
) -> Dict[str, Any]:
    date_str = (target_date or datetime.now().strftime("%Y-%m-%d"))[:10]
    ref_dt = datetime.strptime(date_str, "%Y-%m-%d").date()
    row = database.get_daily_wellness(date_str)
    if (not row or row.get("day_status") in ("pending", "unavailable")) and sync_if_missing:
        try:
            wellness_engine.sync_wellness_range(days=1, force=True, ref_date=ref_dt)
            row = database.get_daily_wellness(date_str)
        except Exception as exc:
            print(f"[Wellness API] Sync on-demand error for {date_str}: {exc}")

    start_28d = (ref_dt - timedelta(days=28)).isoformat()
    history_rows = database.get_daily_wellness_range(start_28d, date_str)
    if not row:
        row = {
            "date": date_str,
            "source": "garmin",
            "day_status": "unavailable",
        }
    daily_summaries = []
    try:
        daily_summaries = database.get_daily_summaries(limit=35)
    except Exception:
        pass
    baselines = wellness_engine.compute_wellness_baselines_and_trends(
        history_rows,
        daily_summaries=daily_summaries,
        ref_date=ref_dt,
    )
    checkin = database.get_daily_checkin(date_str)

    # Contexto opcional de carga de entrenamiento y sesión planificada hoy
    training_ctx: Dict[str, Any] = {}
    planned_session: Optional[Dict[str, Any]] = None
    try:
        acts = database.get_activities(limit=180)
        if acts:
            pmc = analytics_engine.calculate_pmc(acts, days=30)
            if pmc and pmc.get("series"):
                latest_pmc = pmc["series"][-1]
                training_ctx = {
                    "ctl": latest_pmc.get("ctl"),
                    "atl": latest_pmc.get("atl"),
                    "tsb": latest_pmc.get("tsb"),
                }
        saved_plan = database.get_setting("current_weekly_plan")
        if saved_plan:
            plan_obj = json.loads(saved_plan) if isinstance(saved_plan, str) else saved_plan
            for day_item in (plan_obj.get("days") or []):
                if str(day_item.get("date", ""))[:10] == date_str:
                    planned_session = day_item
                    break
    except Exception:
        pass

    readiness = wellness_engine.evaluate_daily_readiness(
        today_wellness=row,
        trends=baselines,
        training_load_latest=training_ctx,
        checkin=checkin,
        planned_day=planned_session,
    )
    # Optional delta vs yesterday when both days have numeric score
    try:
        yday_str = (ref_dt - timedelta(days=1)).isoformat()
        yday_row = next((r for r in (history_rows or []) if str(r.get("date", ""))[:10] == yday_str), None)
        if yday_row and readiness.get("score") is not None:
            yday_r = wellness_engine.evaluate_daily_readiness(
                today_wellness=yday_row,
                trends=baselines,
                training_load_latest=training_ctx,
            )
            if yday_r.get("score") is not None:
                readiness["delta_vs_yesterday"] = int(readiness["score"]) - int(yday_r["score"])
    except Exception:
        pass

    # Fallback to most recent day with real metrics when today has none yet
    fallback_wellness: Optional[Dict[str, Any]] = None
    fallback_readiness: Optional[Dict[str, Any]] = None
    today_has_metrics = any(
        row.get(k) is not None
        for k in ("sleep_total_sec", "sleep_score", "hrv_last_night", "resting_hr", "body_battery_max", "body_battery_most_recent", "steps")
    )
    if not today_has_metrics and history_rows:
        for h_row in reversed(history_rows):
            if str(h_row.get("date", ""))[:10] == date_str:
                continue
            if any(
                h_row.get(k) is not None
                for k in ("sleep_total_sec", "sleep_score", "hrv_last_night", "resting_hr", "body_battery_max", "body_battery_most_recent")
            ):
                fallback_wellness = h_row
                fallback_readiness = wellness_engine.evaluate_daily_readiness(
                    today_wellness=h_row,
                    trends=baselines,
                    training_load_latest=training_ctx,
                )
                break

    snapshot = wellness_engine.build_ai_wellness_snapshot(
        today_wellness=row,
        trends=baselines,
        readiness=readiness,
        checkin=checkin,
    )
    result: Dict[str, Any] = {
        "status": "ok",
        "date": date_str,
        "day_status": row.get("day_status", "unavailable"),
        "wellness": row,
        "checkin": checkin,
        "baselines": baselines,
        "readiness": readiness,
        "fallback_wellness": fallback_wellness,
        "fallback_readiness": fallback_readiness,
        "snapshot": snapshot,
    }
    if include_ai:
        result["ai_interpretation"] = ai_coach.generate_wellness_and_readiness_interpretation(
            snapshot,
            question=question,
        )
    return result


@app.get("/api/wellness/today", dependencies=[Depends(require_owner_session)])
def api_get_wellness_today(
    date: Optional[str] = None,
    sync: bool = False,
    include_ai: bool = False,
):
    return _build_daily_wellness_context(
        target_date=date,
        sync_if_missing=sync,
        include_ai=include_ai,
    )


@app.get("/api/wellness/history", dependencies=[Depends(require_owner_session)])
def api_get_wellness_history(
    days: int = 28,
    end_date: Optional[str] = None,
    start_date: Optional[str] = None,
):
    bounded_days = max(1, min(int(days or 28), 90))
    end_str = (end_date or datetime.now().strftime("%Y-%m-%d"))[:10]
    end_dt = datetime.strptime(end_str, "%Y-%m-%d").date()
    if start_date:
        start_str = start_date[:10]
    else:
        start_str = (end_dt - timedelta(days=bounded_days - 1)).isoformat()

    rows = database.get_daily_wellness_range(start_str, end_str)
    checkins = database.get_daily_checkins_range(start_str, end_str)
    baselines = wellness_engine.compute_wellness_baselines_and_trends(
        rows,
        ref_date=end_dt,
    )
    return {
        "status": "ok",
        "start_date": start_str,
        "end_date": end_str,
        "days": bounded_days,
        "count": len(rows),
        "history": rows,
        "checkins": checkins,
        "baselines": baselines,
    }


@app.get("/api/wellness/readiness", dependencies=[Depends(require_owner_session)])
def api_get_wellness_readiness(
    date: Optional[str] = None,
    include_ai: bool = True,
    question: Optional[str] = None,
):
    ctx = _build_daily_wellness_context(
        target_date=date,
        sync_if_missing=False,
        include_ai=include_ai,
        question=question,
    )
    return {
        "status": "ok",
        "date": ctx["date"],
        "day_status": ctx["day_status"],
        "readiness": ctx["readiness"],
        "baselines": ctx["baselines"],
        "checkin": ctx["checkin"],
        "ai_interpretation": ctx.get("ai_interpretation"),
    }


@app.post("/api/wellness/sync", dependencies=[Depends(require_owner_session)])
def api_sync_wellness(background_tasks: BackgroundTasks, payload: Optional[WellnessSyncPayload] = None):
    req = payload or WellnessSyncPayload()
    bounded_days = max(1, min(int(req.days or 14), 90))
    ref_dt = (
        datetime.strptime(req.end_date[:10], "%Y-%m-%d").date()
        if req.end_date
        else None
    )
    summary = wellness_engine.sync_wellness_range(
        days=bounded_days,
        force=bool(req.force),
        ref_date=ref_dt,
    )
    invalidate_dashboard_cache()
    ai_coach.invalidate_ai_cache()
    if (isinstance(summary, dict) and (summary.get("days_synced") or 0) > 0) or req.force:
        background_tasks.add_task(_trigger_autonomous_coach_safe, "wellness_sync", "aaron", use_gemini=True)
    return {
        "status": "ok",
        "sync": summary,
    }


@app.get("/api/wellness/checkin", dependencies=[Depends(require_owner_session)])
def api_get_wellness_checkin(date: Optional[str] = None):
    date_str = (date or datetime.now().strftime("%Y-%m-%d"))[:10]
    checkin = database.get_daily_checkin(date_str)
    return {
        "status": "ok",
        "date": date_str,
        "checkin": checkin,
    }


@app.post("/api/wellness/checkin", dependencies=[Depends(require_owner_session)])
def api_save_wellness_checkin(payload: DailyCheckinPayload):
    date_str = (payload.date or payload.checkin_date or datetime.now().strftime("%Y-%m-%d"))[:10]
    saved = database.upsert_daily_checkin({
        "date": date_str,
        "energy": payload.energy,
        "sleep_quality": payload.sleep_quality,
        "muscle_fatigue": payload.muscle_fatigue,
        "perceived_stress": payload.perceived_stress,
        "general_feeling": payload.general_feeling,
        "physical_discomfort": payload.physical_discomfort,
        "notes": payload.notes,
    })
    ctx = _build_daily_wellness_context(
        target_date=date_str,
        sync_if_missing=False,
        include_ai=False,
    )
    invalidate_dashboard_cache()
    return {
        "status": "ok",
        "date": date_str,
        "checkin": saved,
        "readiness": ctx["readiness"],
    }


@app.get("/api/dashboard/summary")
async def api_dashboard_summary(refresh: bool = False, owner: str = Depends(require_owner_session)):
    """
    Phase 5.3: Consolidated Dashboard Summary endpoint.
    Reads strictly from DB (zero external Garmin/Gemini calls) reusing 1 single db_session() connection.
    Short 45s in-memory TTL cache invalidated on any sync/mutation (scoped to owner=='aaron').
    """
    from datetime import date, datetime as dt_cls, timezone as dt_tz

    now_ts = time.time()
    if owner == "aaron" and not refresh and _DASHBOARD_SUMMARY_CACHE["data"] and now_ts < _DASHBOARD_SUMMARY_CACHE["expires_at"]:
        perf_monitor.mark_cache_hit(True)
        cached = dict(_DASHBOARD_SUMMARY_CACHE["data"])
        cached["cache_hit"] = True
        return cached

    # 1. Garmin status (strictly DB-only cached profile, zero external calls)
    with garmin_client.garmin_user_context(owner):
        garmin_client.ensure_garmin_user_migrated(owner)
        write_connected = garmin_client.has_garmin_write_session(user_id=owner)
        connected = bool(garmin_client.get_saved_personal_key(user_id=owner)) or write_connected
        profile = garmin_client.get_garmin_athlete_profile(use_cache=True, user_id=owner, db_only=True) if connected else {}

    # 2. Recent activities (lightweight projection, isolated per user_id)
    db_acts = database.get_all_activities(limit=30, include_polyline=False, user_id=owner)
    history_items = [
        {
            "tipo": a["sport_type"],
            "raw_tipo": a.get("sport_type"),
            "nombre": a["name"],
            "fecha": (a.get("start_date") or "")[:10],
            "duracion_minutos": float(a.get("duration_min") or 0),
            "frecuencia_cardiaca_media": a.get("avg_hr"),
            "frecuencia_cardiaca_max": a.get("max_hr"),
            "calorias_activas": a.get("calories"),
            "distancia_km": a.get("distance_km"),
            "ritmo_medio": a.get("avg_pace_str"),
            "efecto_aerobico": a.get("aerobic_te"),
            "fuente": a.get("source") or "Garmin Connect",
        }
        for a in db_acts
    ]

    # 3. Athlete status + Weekly plan (DB only, ventana por fechas, sin depender de LIMIT 30)
    estado = await calcular_estado_atleta(history=history_items)
    state_data = _load_plan_state()
    plan_history = _load_activities_history_window(days=60, user_id=owner)
    weekly_plan = _get_or_create_locked_weekly_plan(
        plan_history,
        state_data.get("carrera_objetivo"),
        force_rebuild=False,
        sync_garmin=False,
    )

    # 4. Wellness today (DB only, sync=False)
    wellness_ctx = _build_daily_wellness_context(
        target_date=None,
        sync_if_missing=False,
        include_ai=False,
    )

    # 5. Lightweight Training Load + Aerobic Efficiency summary
    with perf_monitor.measure_stage("analytics_ms"):
        today_dt = date.today()
        acts_90 = database.get_activities_for_analytics(days=90)
        summaries = database.get_daily_summaries()
        ewma = analytics_engine.compute_training_load_ewma(summaries, ref_date=today_dt, output_days=14)
        eff = analytics_engine.compute_aerobic_efficiency(acts_90, recent_days=42, baseline_days=42)
        latest_load = (ewma.get("curve") or [{}])[-1] if ewma.get("curve") else {}

    # 6. Gear
    gear_list = database.get_gear_list()

    updated_at = dt_cls.now(dt_tz.utc).isoformat()
    payload = {
        "status": "ok",
        "cache_hit": False,
        "updated_at": updated_at,
        "garmin_status": {
            "connected": connected,
            "write_connected": write_connected,
            "readonly": garmin_client.is_garmin_readonly(),
            "profile": profile,
        },
        "estado_atleta": estado,
        "historial_entrenamientos": history_items,
        "weekly_plan": weekly_plan,
        "wellness_today": {
            "status": wellness_ctx["status"],
            "date": wellness_ctx["date"],
            "day_status": wellness_ctx["day_status"],
            "wellness": wellness_ctx["wellness"],
            "checkin": wellness_ctx["checkin"],
            "baselines": wellness_ctx["baselines"],
            "readiness": wellness_ctx["readiness"],
        },
        "training_load": {
            "latest": latest_load,
            "sample_quality": ewma.get("sample_quality"),
            "source": ewma.get("source"),
            "aerobic_efficiency": eff,
        },
        "gear": gear_list,
    }
    if owner == "aaron":
        _DASHBOARD_SUMMARY_CACHE["data"] = payload
        _DASHBOARD_SUMMARY_CACHE["expires_at"] = now_ts + 30.0
    return payload


# Create static folder if it doesn't exist
os.makedirs("static", exist_ok=True)


@app.get("/privacy")
@app.get("/privacidad")
async def serve_privacy_policy():
    return FileResponse(os.path.join("static", "privacy.html"))


@app.get("/inicio")
@app.get("/entrenamiento")
@app.get("/entrenamientos")
@app.get("/plan")
@app.get("/historial")
@app.get("/analisis")
@app.get("/perfil")
@app.get("/actividad/{external_id}")
async def serve_spa_routes(external_id: Optional[str] = None):
    return FileResponse(os.path.join("static", "index.html"))


# Mount static files to serve the PWA frontend
app.mount("/", StaticFiles(directory="static", html=True), name="static")

if __name__ == "__main__":
    import uvicorn
    # Run the server on port 8000
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)

