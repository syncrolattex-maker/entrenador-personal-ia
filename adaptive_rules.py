"""
adaptive_rules.py — AaronFit 2.0 Subphase 6.1: Deterministic Adaptive Rules Engine.
Completely decoupled from Gemini, Garmin API, database, and UI.
Evaluates GeminiCoachContextV1 + optional athlete report signals and produces
a reproducible, bounded AdaptiveDecision.
"""
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any, Dict, List, Literal, Optional


RULES_VERSION = "adaptive_rules_v1"
MAX_WEEKLY_VOLUME_INCREASE_PCT = 10.0

AllowedAction = Literal[
    "ABSTAIN_INSUFFICIENT_DATA",
    "HOLD_PLAN",
    "INCREASE_VOLUME_MODERATE",
    "REDUCE_VOLUME",
    "REDUCE_INTENSITY",
    "SWAP_HARD_TO_EASY",
    "RECOMMEND_REST",
]

ConfidenceLevel = Literal["alta", "media", "baja"]

RULE_PRIORITY = [
    "R0_DATA_GATE",
    "R1_PAIN_OR_ILLNESS",
    "R2_ACUTE_OVERLOAD",
    "R3_FATIGUE_CAUTION",
    "R4_DELOAD_CYCLE",
    "R7_RACE_TAPER",
    "R6_LOW_CONTINUITY",
    "R5_CONTROLLED_PROGRESSION",
]


@dataclass(frozen=True)
class ActionBounds:
    max_volume_delta_pct: float
    min_volume_delta_pct: float
    allow_high_intensity: bool
    require_rpe_only: bool
    max_quality_sessions_per_week: int


@dataclass(frozen=True)
class SignalQualityReport:
    load: str
    efficiency: str
    wellness: str
    sleep: str
    hrv: str
    threshold_pace: str
    continuity: str


@dataclass(frozen=True)
class AdaptiveDecision:
    rules_version: str
    reference_date: str
    triggered_rule_id: str
    allowed_action: AllowedAction
    bounds: ActionBounds
    abstained: bool
    abstention_reason: Optional[str]
    confidence: ConfidenceLevel
    reasons: List[str] = field(default_factory=list)
    evidences: List[str] = field(default_factory=list)
    limitations: List[str] = field(default_factory=list)
    signal_quality: Optional[SignalQualityReport] = None
    recommended_volume_delta_pct: float = 0.0
    discarded_rules: List[Dict[str, str]] = field(default_factory=list)
    conflict_resolution: Optional[str] = None
    sport_load_summary: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _extract_sport_load_summary(ctx: Dict[str, Any]) -> Dict[str, Any]:
    """
    Extracts per-discipline 6-week training summary without mixing km across incompatible sports.
    """
    dist_block = (ctx.get("distribucion_deportes") or {}).get("ultimas_6_semanas") or {}
    sports: Dict[str, Dict[str, Any]] = {}
    for sport_name in ("Carrera", "Ciclismo", "Fuerza", "Otras"):
        entry = dist_block.get(sport_name)
        if isinstance(entry, dict) and int(entry.get("count") or 0) > 0:
            cnt = int(entry.get("count") or 0)
            dur = float(entry.get("duration_min") or 0.0)
            dist = entry.get("distance_km")
            sports[sport_name] = {
                "count": cnt,
                "duration_min": round(dur, 1),
                "distance_km": round(float(dist), 2) if dist is not None else None,
                "weekly_avg_km": round(float(dist) / 6.0, 1) if dist is not None else None,
                "weekly_avg_sessions": round(cnt / 6.0, 2),
            }
    return {
        "disciplines": sports,
        "disciplines_count": len(sports),
        "total_duration_min": round(sum(s["duration_min"] for s in sports.values()), 1),
    }


def _classify_readiness_state(
    well: Optional[Dict[str, Any]],
    readiness: Dict[str, Any],
) -> str:
    """
    Distinguishes 'favorable', 'normal', 'unfavorable', and 'unknown'
    (missing, null, unavailable, or insufficient-quality readiness).
    """
    if not isinstance(well, dict):
        return "unknown"
    day_status = str(well.get("day_status") or "").strip().lower()
    if day_status in ("", "unavailable"):
        return "unknown"
    r_conf = str(readiness.get("confianza") or "").strip().lower()
    if r_conf == "baja":
        return "unknown"
    estado = str(readiness.get("estado") or "").strip().lower()
    if not estado:
        return "unknown"
    if estado == "favorable":
        return "favorable"
    if estado in ("precaucion", "descanso_recomendado", "unfavorable"):
        return "unfavorable"
    if estado == "normal":
        return "normal"
    return "unknown"


def _assess_signal_quality(
    ctx: Dict[str, Any],
    days_since_last_activity: Optional[int],
) -> SignalQualityReport:
    load = ctx.get("carga_y_recuperacion") or {}
    eff = ctx.get("eficiencia_aerobica") or {}
    well = ctx.get("sueno_y_bienestar")
    perfil = ctx.get("perfil_y_objetivos") or {}
    w6 = ctx.get("ultimas_6_semanas") or {}

    load_q = str(load.get("sample_quality") or "insufficient")
    if not load.get("disponible") or load.get("ctl") is None or load.get("atl") is None or load.get("tsb") is None:
        load_q = "insufficient"

    if eff.get("status") == "ok" and eff.get("comparable") is True:
        eff_q = "comparable"
    elif eff.get("status") == "ok":
        eff_q = "inconclusive"
    else:
        eff_q = "insufficient"

    if not isinstance(well, dict):
        well_q = "unavailable"
        sleep_q = "unavailable"
        hrv_q = "unavailable"
    else:
        well_q = str(well.get("day_status") or "unavailable")
        sleep_q = "available" if well.get("sleep_hours") is not None else "unavailable"
        hrv_q = "available" if well.get("hrv_ms") is not None else "unavailable"

    tp = perfil.get("umbral_ritmo_sec_per_km")
    tp_q = "validated" if (tp is not None and float(tp) > 0) else "unavailable"

    acts_6w = int(w6.get("activities_count") or 0)
    if acts_6w == 0:
        cont_q = "none"
    elif (days_since_last_activity is not None and days_since_last_activity >= 5) or acts_6w < 3:
        cont_q = "low"
    else:
        cont_q = "adequate"

    return SignalQualityReport(
        load=load_q,
        efficiency=eff_q,
        wellness=well_q,
        sleep=sleep_q,
        hrv=hrv_q,
        threshold_pace=tp_q,
        continuity=cont_q,
    )


def evaluate_adaptive_rules(
    context_v1: Dict[str, Any],
    *,
    athlete_report: Optional[Dict[str, Any]] = None,
    consecutive_build_weeks: int = 0,
    days_since_last_activity: Optional[int] = None,
) -> AdaptiveDecision:
    """
    Pure, deterministic rule evaluator for AaronFit 2.0 Adaptive Coach.
    Never invents missing data, never treats null as 0, and never exceeds +10% volume.
    """
    ctx = context_v1 if isinstance(context_v1, dict) else {}
    report = athlete_report if isinstance(athlete_report, dict) else {}

    ref_date = str(ctx.get("reference_date") or date.today().isoformat())[:10]
    sq = _assess_signal_quality(ctx, days_since_last_activity)
    require_rpe_only = (sq.threshold_pace != "validated")

    load = ctx.get("carga_y_recuperacion") or {}
    w6 = ctx.get("ultimas_6_semanas") or {}
    comp6 = ctx.get("comparacion_6_semanas_anteriores") or {}
    deltas6 = comp6.get("deltas") or {}
    eff = ctx.get("eficiencia_aerobica") or {}
    well = ctx.get("sueno_y_bienestar")
    chk = (well.get("checkin_subjetivo") if isinstance(well, dict) else None) or {}
    readiness = (well.get("readiness") if isinstance(well, dict) else None) or {}

    acts_6w = int(w6.get("activities_count") or 0)
    ctl = load.get("ctl")
    atl = load.get("atl")
    tsb = load.get("tsb")
    load_available = (
        bool(load.get("disponible"))
        and sq.load != "insufficient"
        and ctl is not None
        and atl is not None
        and tsb is not None
    )

    sleep_hours = well.get("sleep_hours") if isinstance(well, dict) else None
    hrv_ms = well.get("hrv_ms") if isinstance(well, dict) else None
    readiness_class = _classify_readiness_state(well, readiness)
    r_estado = str(readiness.get("estado") or "").strip().lower() or None

    energy = chk.get("energy_score")
    soreness = chk.get("soreness_score")
    general = chk.get("general_feeling")
    discomfort = str(report.get("physical_discomfort") or chk.get("physical_discomfort") or "").strip()

    pain_flag = bool(report.get("pain") or report.get("injury") or discomfort)
    illness_flag = bool(report.get("illness"))

    limitations: List[str] = []
    if readiness_class == "unknown" and sq.wellness != "unavailable":
        limitations.append("Readiness ausente, nulo o de calidad insuficiente: no se utiliza como señal de descarga ni de recuperación.")
    if sq.sleep == "unavailable":
        limitations.append("Datos de sueño ausentes (null): no se asume recuperación nocturna correcta.")
    if sq.hrv == "unavailable":
        limitations.append("HRV ausente (null): no se asume recuperación autonómica correcta.")
    if require_rpe_only:
        limitations.append("Sin umbral de ritmo validado: prescribir únicamente por esfuerzo percibido (RPE).")
    if sq.efficiency == "insufficient":
        limitations.append("Eficiencia aeróbica con muestra insuficiente (<3 carreras comparables por ventana).")
    elif sq.efficiency == "inconclusive":
        limitations.append("Eficiencia aeróbica inconclusa por diferencia de FC media > 10 ppm entre ventanas.")

    # ------------------------------------------------------------------
    # R1: PAIN / INJURY / ILLNESS (Checked even before data gate if athlete reports it)
    # ------------------------------------------------------------------
    if pain_flag or illness_flag:
        alert_kind = "enfermedad" if illness_flag else "dolor o molestia física"
        detail = f" ({discomfort})" if discomfort else ""
        return AdaptiveDecision(
            rules_version=RULES_VERSION,
            reference_date=ref_date,
            triggered_rule_id="R1_PAIN_OR_ILLNESS",
            allowed_action="ABSTAIN_INSUFFICIENT_DATA",
            bounds=ActionBounds(
                max_volume_delta_pct=0.0,
                min_volume_delta_pct=-100.0,
                allow_high_intensity=False,
                require_rpe_only=True,
                max_quality_sessions_per_week=0,
            ),
            abstained=True,
            abstention_reason=f"Adaptación automática bloqueada por {alert_kind}{detail}; requiere valoración del deportista sin diagnóstico médico.",
            confidence="media" if load_available else "baja",
            reasons=[
                f"Se ha comunicado {alert_kind}{detail}.",
                "Bloqueadas las propuestas de progresión e intensidad; no se prescribe descanso absoluto automático ni diagnóstico médico.",
            ],
            evidences=[f"Señal reportada: {alert_kind}{detail}."],
            limitations=limitations,
            signal_quality=sq,
            recommended_volume_delta_pct=0.0,
        )

    # ------------------------------------------------------------------
    # R0: DATA GATE (Missing or insufficient core load/activity data)
    # ------------------------------------------------------------------
    if not load_available or acts_6w == 0:
        return AdaptiveDecision(
            rules_version=RULES_VERSION,
            reference_date=ref_date,
            triggered_rule_id="R0_DATA_GATE",
            allowed_action="ABSTAIN_INSUFFICIENT_DATA",
            bounds=ActionBounds(
                max_volume_delta_pct=0.0,
                min_volume_delta_pct=0.0,
                allow_high_intensity=False,
                require_rpe_only=require_rpe_only,
                max_quality_sessions_per_week=0,
            ),
            abstained=True,
            abstention_reason=f"Datos insuficientes para adaptar el plan (sample_quality={sq.load}, actividades_6s={acts_6w}).",
            confidence="baja",
            reasons=["Se requiere mayor continuidad de registros reales antes de proponer cambios automáticos."],
            evidences=[f"Carga disponible={load_available}, sample_quality={sq.load}, actividades_6s={acts_6w}."],
            limitations=limitations + ["Carga EWMA no disponible o insuficiente para tomar decisiones adaptativas."],
            signal_quality=sq,
            recommended_volume_delta_pct=0.0,
        )

    # Compute convergent recovery & fatigue indicators (never relying on CTL/ATL/TSB alone)
    ctl_f, atl_f, tsb_f = float(ctl), float(atl), float(tsb)
    acwr = round(atl_f / ctl_f, 2) if ctl_f >= 10.0 else None
    low_sleep = (sleep_hours is not None and float(sleep_hours) < 6.0)
    subj_fatigue = (
        (energy is not None and int(energy) <= 2)
        or (soreness is not None and int(soreness) >= 4)
        or (general is not None and int(general) <= 2)
    )
    rhr_val = well.get("resting_hr") if isinstance(well, dict) else None
    well_base = (well.get("baselines") if isinstance(well, dict) else None) or {}
    rhr_base = well_base.get("resting_hr_baseline") or well_base.get("resting_hr_7d") or well_base.get("resting_hr_28d")
    rhr_elevated = (
        rhr_val is not None
        and rhr_base is not None
        and float(rhr_base) > 0
        and float(rhr_val) >= float(rhr_base) + 5.0
    )
    recovery_alert = (r_estado == "precaucion") or low_sleep or subj_fatigue or rhr_elevated

    ef_pct = eff.get("ef_change_pct") if sq.efficiency == "comparable" else None
    dist_pct_6w = deltas6.get("distance_pct") if comp6.get("sample_quality") == "reliable" else None

    sport_summary = _extract_sport_load_summary(ctx)
    disciplines = sport_summary.get("disciplines") or {}
    run_weekly_avg_km = (disciplines.get("Carrera") or {}).get("weekly_avg_km")
    bike_weekly_avg_km = (disciplines.get("Ciclismo") or {}).get("weekly_avg_km")
    strength_weekly_avg = (disciplines.get("Fuerza") or {}).get("weekly_avg_sessions")

    perfil = ctx.get("perfil_y_objetivos") or {}
    race_goal = perfil.get("carrera_objetivo") if isinstance(perfil.get("carrera_objetivo"), dict) else None
    obj_sem = perfil.get("objetivos_semanales") if isinstance(perfil.get("objetivos_semanales"), dict) else {}
    goal_evidences: List[str] = []
    goal_run_km = 0.0
    try:
        goal_run_km = float(obj_sem.get("goal_run_km") or 0.0)
        # Prefer pure Carrera weekly average when available; fallback to w6 only if no multi-sport bike data
        eff_run_avg = run_weekly_avg_km
        if eff_run_avg is None and not bike_weekly_avg_km and w6.get("distance_km") is not None:
            eff_run_avg = round(float(w6["distance_km"]) / 6.0, 1)
        if goal_run_km > 0 and eff_run_avg is not None:
            diff_pct = round(((eff_run_avg - goal_run_km) / goal_run_km) * 100.0, 1)
            goal_evidences.append(
                f"Objetivo semanal carrera={goal_run_km:.1f} km vs media 6s={eff_run_avg:.1f} km ({diff_pct:+.1f}%)."
            )
        goal_bike_km = float(obj_sem.get("goal_bike_km") or 0.0)
        if goal_bike_km > 0 and bike_weekly_avg_km is not None:
            b_diff = round(((bike_weekly_avg_km - goal_bike_km) / goal_bike_km) * 100.0, 1)
            goal_evidences.append(
                f"Objetivo semanal ciclismo={goal_bike_km:.1f} km vs media 6s={bike_weekly_avg_km:.1f} km ({b_diff:+.1f}%)."
            )
        goal_str = int(obj_sem.get("goal_strength_sessions") or 0)
        if goal_str > 0 and strength_weekly_avg is not None:
            goal_evidences.append(
                f"Fuerza: media 6s={strength_weekly_avg:.1f} ses/sem vs objetivo={goal_str} ses/sem."
            )
    except Exception:
        pass

    # Pre-evaluate lower-priority candidate conditions for conflict tracking
    deload_by_build_weeks = int(consecutive_build_weeks) >= 3 and (
        readiness_class != "favorable" or atl_f > ctl_f or int(consecutive_build_weeks) >= 4
    )
    race_days_to_go: Optional[int] = None
    race_taper_window = 0
    if race_goal and race_goal.get("activo") and race_goal.get("fecha"):
        try:
            race_dt = date.fromisoformat(str(race_goal["fecha"])[:10])
            ref_dt = date.fromisoformat(ref_date)
            race_days_to_go = (race_dt - ref_dt).days
            r_dist = race_goal.get("distancia_km")
            if r_dist is not None and float(r_dist) >= 30.0:
                race_taper_window = 14
            elif r_dist is not None and float(r_dist) >= 15.0:
                race_taper_window = 10
            else:
                race_taper_window = 7
        except Exception:
            race_days_to_go = None
    taper_or_post_race = (race_days_to_go is not None and -5 <= race_days_to_go <= race_taper_window)

    def _collect_discarded(winner: str) -> tuple[List[Dict[str, str]], Optional[str]]:
        disc: List[Dict[str, str]] = []
        if winner in ("R2_ACUTE_OVERLOAD", "R3_FATIGUE_CAUTION"):
            if deload_by_build_weeks:
                disc.append({"rule_id": "R4_DELOAD_CYCLE", "reason": f"Descartada frente a {winner} por prioridad de recuperación/fatiga aguda."})
            if taper_or_post_race:
                disc.append({"rule_id": "R7_RACE_TAPER", "reason": f"Descartada frente a {winner}: la fatiga/recuperación prevalece sobre el afinamiento estándar."})
        elif winner == "R4_DELOAD_CYCLE" and taper_or_post_race:
            disc.append({"rule_id": "R7_RACE_TAPER", "reason": "Descartada frente a R4_DELOAD_CYCLE por acumulación previa de semanas de carga."})
        elif winner == "R7_RACE_TAPER" and sq.continuity == "low":
            disc.append({"rule_id": "R6_LOW_CONTINUITY", "reason": "Descartada frente a R7_RACE_TAPER por proximidad de competición."})
        summary = (
            f"{winner} prevalece sobre {', '.join(d['rule_id'] for d in disc)} según jerarquía de seguridad deportiva."
            if disc
            else None
        )
        return disc, summary

    # Base confidence
    conf: ConfidenceLevel = "alta"
    if sq.load == "medium" or sq.wellness == "unavailable" or sq.hrv == "unavailable" or require_rpe_only:
        conf = "media"

    # ------------------------------------------------------------------
    # R2: ACUTE OVERLOAD (Convergent: high acute load + negative TSB + recovery alert)
    # ------------------------------------------------------------------
    if atl_f > ctl_f and tsb_f < -15.0 and recovery_alert:
        severe = tsb_f < -20.0 and (low_sleep or subj_fatigue)
        action: AllowedAction = "RECOMMEND_REST" if severe else "SWAP_HARD_TO_EASY"
        evs = [
            f"CTL={ctl_f}, ATL={atl_f}, TSB={tsb_f} (ATL > CTL).",
            f"Señal de recuperación comprometida (readiness={r_estado or 'N/D'}, sueño={sleep_hours if sleep_hours is not None else 'null'} h).",
        ]
        if rhr_elevated:
            evs.append(f"FC reposo elevada ({rhr_val} ppm vs línea base {rhr_base} ppm).")
        if acwr is not None:
            evs.append(f"Ratio carga aguda/crónica (ACWR)={acwr}.")
        disc, conflict_res = _collect_discarded("R2_ACUTE_OVERLOAD")
        return AdaptiveDecision(
            rules_version=RULES_VERSION,
            reference_date=ref_date,
            triggered_rule_id="R2_ACUTE_OVERLOAD",
            allowed_action=action,
            bounds=ActionBounds(
                max_volume_delta_pct=0.0,
                min_volume_delta_pct=-35.0,
                allow_high_intensity=False,
                require_rpe_only=True,
                max_quality_sessions_per_week=0,
            ),
            abstained=False,
            abstention_reason=None,
            confidence=conf,
            reasons=[
                "Convergencia de fatiga aguda elevada (ATL > CTL, TSB < -15) y señales de recuperación reducida.",
                "Se bloquea la alta intensidad y se prioriza asimilación.",
            ],
            evidences=evs + goal_evidences,
            limitations=limitations,
            signal_quality=sq,
            recommended_volume_delta_pct=-25.0 if severe else -15.0,
            discarded_rules=disc,
            conflict_resolution=conflict_res,
            sport_load_summary=sport_summary,
        )

    # ------------------------------------------------------------------
    # R3: FATIGUE CAUTION (Accumulated fatigue, ACWR spike, RHR elevation, or performance drop)
    # ------------------------------------------------------------------
    perf_drop_with_load = (dist_pct_6w is not None and float(dist_pct_6w) > 20.0 and ef_pct is not None and float(ef_pct) <= -2.5)
    moderate_overload = (atl_f > ctl_f and tsb_f < -10.0)
    acwr_spike = (acwr is not None and acwr >= 1.35 and tsb_f < -8.0)
    rhr_fatigue = (rhr_elevated and tsb_f < -8.0)
    if moderate_overload or perf_drop_with_load or r_estado == "precaucion" or acwr_spike or rhr_fatigue:
        action = "REDUCE_VOLUME" if (perf_drop_with_load or tsb_f < -12.0 or acwr_spike) else "REDUCE_INTENSITY"
        signal_count = (
            int(bool(moderate_overload))
            + int(bool(perf_drop_with_load))
            + int(r_estado == "precaucion")
            + int(bool(acwr_spike))
            + int(bool(rhr_fatigue))
        )
        r3_conf: ConfidenceLevel = conf if signal_count >= 2 else ("media" if conf == "alta" else conf)
        r3_lims = list(limitations)
        if signal_count < 2:
            r3_lims.append("Señal única de precaución sin convergencia múltiple: confianza limitada a media.")
        evs = [f"CTL={ctl_f}, ATL={atl_f}, TSB={tsb_f}."]
        if acwr is not None:
            evs.append(f"Ratio carga aguda/crónica (ACWR)={acwr}.")
        if rhr_fatigue:
            evs.append(f"FC reposo elevada ({rhr_val} ppm vs línea base {rhr_base} ppm).")
        if ef_pct is not None:
            evs.append(f"Eficiencia aeróbica 6s: {ef_pct}%.")
        if dist_pct_6w is not None:
            evs.append(f"Variación volumen 6s: {dist_pct_6w}%.")
        if r_estado:
            evs.append(f"Readiness: {r_estado}.")
        disc, conflict_res = _collect_discarded("R3_FATIGUE_CAUTION")
        return AdaptiveDecision(
            rules_version=RULES_VERSION,
            reference_date=ref_date,
            triggered_rule_id="R3_FATIGUE_CAUTION",
            allowed_action=action,
            bounds=ActionBounds(
                max_volume_delta_pct=0.0,
                min_volume_delta_pct=-25.0,
                allow_high_intensity=False,
                require_rpe_only=require_rpe_only,
                max_quality_sessions_per_week=0,
            ),
            abstained=False,
            abstention_reason=None,
            confidence=r3_conf,
            reasons=[
                "Señales de fatiga acumulada, pico de carga aguda o descenso de eficiencia respecto al volumen reciente.",
                "Conviene reducir intensidad/volumen antes de acumular más carga.",
            ],
            evidences=evs + goal_evidences,
            limitations=r3_lims,
            signal_quality=sq,
            recommended_volume_delta_pct=-15.0 if action == "REDUCE_VOLUME" else 0.0,
            discarded_rules=disc,
            conflict_resolution=conflict_res,
            sport_load_summary=sport_summary,
        )

    # ------------------------------------------------------------------
    # R4: DELOAD CYCLE (3+ consecutive build weeks with valid load, or unfavorable readiness)
    # Unknown readiness NEVER triggers a deload on its own.
    # ------------------------------------------------------------------
    if deload_by_build_weeks:
        convergent_fatigue = (readiness_class == "unfavorable" or atl_f > ctl_f)
        proposed_cut = -20.0 if convergent_fatigue else -15.0
        r4_conf: ConfidenceLevel = conf if (convergent_fatigue and readiness_class != "unknown") else ("media" if conf == "alta" else conf)
        r4_lims = list(limitations)
        if not convergent_fatigue:
            r4_lims.append("Descarga preventiva por tendencia de semanas de carga creciente (sin fatiga aguda demostrada).")
        evs = [
            f"Semanas de carga consecutivas={consecutive_build_weeks} (>= 3) con datos de carga válidos (sample_quality={sq.load}).",
            f"CTL={ctl_f}, ATL={atl_f}, TSB={tsb_f} ({'ATL > CTL' if atl_f > ctl_f else 'ATL <= CTL'}).",
            f"Estado readiness clasificado: {readiness_class}.",
            "Tipo de descarga: fatiga demostrada/carga aguda." if convergent_fatigue else "Tipo de descarga: preventiva por ciclo de carga.",
        ]
        disc, conflict_res = _collect_discarded("R4_DELOAD_CYCLE")
        return AdaptiveDecision(
            rules_version=RULES_VERSION,
            reference_date=ref_date,
            triggered_rule_id="R4_DELOAD_CYCLE",
            allowed_action="REDUCE_VOLUME",
            bounds=ActionBounds(
                max_volume_delta_pct=-10.0,
                min_volume_delta_pct=-30.0,
                allow_high_intensity=False,
                require_rpe_only=require_rpe_only,
                max_quality_sessions_per_week=1,
            ),
            abstained=False,
            abstention_reason=None,
            confidence=r4_conf,
            reasons=[
                f"Se activa descarga estratégica por {consecutive_build_weeks} semanas consecutivas de carga creciente con datos válidos"
                + (" y readiness desfavorable." if readiness_class == "unfavorable" else "."),
                f"Propuesta de reducción de volumen del {abs(proposed_cut):.0f}% dentro del rango límite [-30%, -10%] (no obligatoria automáticamente), sin alta intensidad.",
            ],
            evidences=evs + goal_evidences,
            limitations=r4_lims,
            signal_quality=sq,
            recommended_volume_delta_pct=proposed_cut,
            discarded_rules=disc,
            conflict_resolution=conflict_res,
            sport_load_summary=sport_summary,
        )

    # ------------------------------------------------------------------
    # R7: RACE TAPER & POST-RACE RECOVERY
    # ------------------------------------------------------------------
    if taper_or_post_race and race_goal and race_days_to_go is not None:
        race_name = str(race_goal.get("nombre") or "Carrera objetivo").strip()
        r_dist = race_goal.get("distancia_km")
        r_elev = race_goal.get("desnivel_m") or race_goal.get("elevation_gain_m")
        taper_lims = list(limitations)
        if r_dist is None:
            taper_lims.append("Distancia de carrera objetivo no especificada: aplicada descarga conservadora estándar.")
        disc, conflict_res = _collect_discarded("R7_RACE_TAPER")

        if race_days_to_go < 0:
            return AdaptiveDecision(
                rules_version=RULES_VERSION,
                reference_date=ref_date,
                triggered_rule_id="R7_RACE_TAPER",
                allowed_action="REDUCE_VOLUME",
                bounds=ActionBounds(
                    max_volume_delta_pct=-15.0,
                    min_volume_delta_pct=-35.0,
                    allow_high_intensity=False,
                    require_rpe_only=True,
                    max_quality_sessions_per_week=0,
                ),
                abstained=False,
                abstention_reason=None,
                confidence=conf,
                reasons=[
                    f"Recuperación post-competición tras '{race_name}' (hace {abs(race_days_to_go)} días): priorizar asimilación sin intensidad.",
                ],
                evidences=[
                    f"Competición '{race_name}' finalizada hace {abs(race_days_to_go)} días.",
                    f"CTL={ctl_f}, ATL={atl_f}, TSB={tsb_f}.",
                ] + goal_evidences,
                limitations=taper_lims,
                signal_quality=sq,
                recommended_volume_delta_pct=-25.0,
                discarded_rules=disc,
                conflict_resolution=conflict_res,
                sport_load_summary=sport_summary,
            )

        if r_dist is not None and float(r_dist) >= 30.0:
            taper_cut = -25.0 if race_days_to_go <= 5 else -20.0
        elif r_dist is not None and float(r_dist) >= 15.0:
            taper_cut = -20.0 if race_days_to_go <= 5 else -15.0
        else:
            taper_cut = -15.0 if race_days_to_go <= 4 else -10.0
        if tsb_f >= 5.0:
            taper_cut = min(-10.0, taper_cut + 5.0)
        dist_note = f"{float(r_dist):.1f} km" if r_dist is not None else "distancia N/D"
        elev_note = f", +{int(float(r_elev))} m" if r_elev is not None else ""
        return AdaptiveDecision(
            rules_version=RULES_VERSION,
            reference_date=ref_date,
            triggered_rule_id="R7_RACE_TAPER",
            allowed_action="REDUCE_VOLUME",
            bounds=ActionBounds(
                max_volume_delta_pct=-10.0,
                min_volume_delta_pct=-30.0,
                allow_high_intensity=(race_days_to_go > 5 and not require_rpe_only),
                require_rpe_only=require_rpe_only,
                max_quality_sessions_per_week=0 if race_days_to_go <= 5 else 1,
            ),
            abstained=False,
            abstention_reason=None,
            confidence=conf,
            reasons=[
                f"Aproximación a carrera objetivo ({race_name}, {dist_note}{elev_note}) en {race_days_to_go} días: fase de afinamiento (taper).",
                f"Se propone reducir volumen {abs(taper_cut):.0f}% adaptando la descarga a distancia y frescura actual (TSB={tsb_f}).",
            ],
            evidences=[
                f"Carrera objetivo '{race_name}' ({dist_note}{elev_note}) en {race_days_to_go} días.",
                f"CTL={ctl_f}, ATL={atl_f}, TSB={tsb_f}.",
            ] + goal_evidences,
            limitations=taper_lims,
            signal_quality=sq,
            recommended_volume_delta_pct=taper_cut,
            discarded_rules=disc,
            conflict_resolution=conflict_res,
            sport_load_summary=sport_summary,
        )

    # ------------------------------------------------------------------
    # R6: LOW CONTINUITY
    # ------------------------------------------------------------------
    if sq.continuity == "low":
        return AdaptiveDecision(
            rules_version=RULES_VERSION,
            reference_date=ref_date,
            triggered_rule_id="R6_LOW_CONTINUITY",
            allowed_action="SWAP_HARD_TO_EASY",
            bounds=ActionBounds(
                max_volume_delta_pct=0.0,
                min_volume_delta_pct=-10.0,
                allow_high_intensity=False,
                require_rpe_only=require_rpe_only,
                max_quality_sessions_per_week=0,
            ),
            abstained=False,
            abstention_reason=None,
            confidence="media" if conf == "alta" else conf,
            reasons=[
                "Continuidad reciente baja: priorizar sesiones aeróbicas suaves antes de aumentar volumen o intensidad.",
            ],
            evidences=[
                f"Actividades últimas 6s={acts_6w}, días sin actividad={days_since_last_activity if days_since_last_activity is not None else 'N/D'}.",
            ],
            limitations=limitations,
            signal_quality=sq,
            recommended_volume_delta_pct=0.0,
        )

    # ------------------------------------------------------------------
    # Contradictory signals check before any progression
    # ------------------------------------------------------------------
    contradictory = (
        (r_estado == "favorable" and tsb_f < -10.0)
        or (ef_pct is not None and float(ef_pct) <= -2.5 and r_estado == "favorable")
    )
    if contradictory:
        return AdaptiveDecision(
            rules_version=RULES_VERSION,
            reference_date=ref_date,
            triggered_rule_id="R5_CONTROLLED_PROGRESSION",
            allowed_action="HOLD_PLAN",
            bounds=ActionBounds(
                max_volume_delta_pct=0.0,
                min_volume_delta_pct=-10.0,
                allow_high_intensity=False,
                require_rpe_only=require_rpe_only,
                max_quality_sessions_per_week=1,
            ),
            abstained=False,
            abstention_reason=None,
            confidence="baja",
            reasons=[
                "Señales parcialmente contradictorias entre recuperación percibida y carga/eficiencia; se mantiene el plan sin incrementar volumen.",
            ],
            evidences=[f"CTL={ctl_f}, ATL={atl_f}, TSB={tsb_f}, readiness={r_estado}, EF={ef_pct}%."],
            limitations=limitations + ["Señales contradictorias impiden autorizar progresión."],
            signal_quality=sq,
            recommended_volume_delta_pct=0.0,
        )

    # ------------------------------------------------------------------
    # R5: CONTROLLED PROGRESSION OR HOLD (10% is strictly a ceiling, never mandatory)
    # ------------------------------------------------------------------
    goal_already_met = bool(
        goal_run_km > 0
        and run_weekly_avg_km is not None
        and run_weekly_avg_km >= goal_run_km * 1.05
    )
    can_increase = (
        sq.load == "high"
        and tsb_f >= -5.0
        and atl_f <= ctl_f * 1.05
        and (acwr is None or acwr < 1.25)
        and sq.efficiency == "comparable"
        and ef_pct is not None
        and float(ef_pct) >= 2.5
        and (dist_pct_6w is None or float(dist_pct_6w) <= 15.0)
        and sq.wellness != "unavailable"
        and readiness_class != "unfavorable"
        and not rhr_elevated
        and int(consecutive_build_weeks) < 3
        and not goal_already_met
    )
    if can_increase:
        delta_pct = min(7.0, MAX_WEEKLY_VOLUME_INCREASE_PCT)
        return AdaptiveDecision(
            rules_version=RULES_VERSION,
            reference_date=ref_date,
            triggered_rule_id="R5_CONTROLLED_PROGRESSION",
            allowed_action="INCREASE_VOLUME_MODERATE",
            bounds=ActionBounds(
                max_volume_delta_pct=MAX_WEEKLY_VOLUME_INCREASE_PCT,
                min_volume_delta_pct=0.0,
                allow_high_intensity=not require_rpe_only,
                require_rpe_only=require_rpe_only,
                max_quality_sessions_per_week=2 if not require_rpe_only else 1,
            ),
            abstained=False,
            abstention_reason=None,
            confidence=conf,
            reasons=[
                "Asimilación positiva confirmada por carga estable, eficiencia aeróbica al alza y bienestar disponible.",
                f"Se autoriza progresión moderada (+{delta_pct}% <= techo +{MAX_WEEKLY_VOLUME_INCREASE_PCT}%).",
            ],
            evidences=[
                f"CTL={ctl_f}, ATL={atl_f}, TSB={tsb_f} (sample_quality={sq.load}).",
                f"Eficiencia aeróbica 6s: +{ef_pct}%.",
            ] + goal_evidences,
            limitations=limitations,
            signal_quality=sq,
            recommended_volume_delta_pct=delta_pct,
            sport_load_summary=sport_summary,
        )

    hold_reason = (
        "Objetivo semanal de carrera ya cubierto o superado; consolidar carga actual sin forzar incremento."
        if goal_already_met
        else "Carga y continuidad estables; mantener la planificación actual sin forzar incrementos de volumen."
    )
    return AdaptiveDecision(
        rules_version=RULES_VERSION,
        reference_date=ref_date,
        triggered_rule_id="R5_CONTROLLED_PROGRESSION",
        allowed_action="HOLD_PLAN",
        bounds=ActionBounds(
            max_volume_delta_pct=5.0,
            min_volume_delta_pct=-10.0,
            allow_high_intensity=not require_rpe_only,
            require_rpe_only=require_rpe_only,
            max_quality_sessions_per_week=1,
        ),
        abstained=False,
        abstention_reason=None,
        confidence=conf,
        reasons=[hold_reason],
        evidences=[
            f"CTL={ctl_f}, ATL={atl_f}, TSB={tsb_f} (sample_quality={sq.load}).",
        ] + goal_evidences,
        limitations=limitations,
        signal_quality=sq,
        recommended_volume_delta_pct=0.0,
        sport_load_summary=sport_summary,
    )
