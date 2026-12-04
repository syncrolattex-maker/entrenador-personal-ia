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

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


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
    low_sleep = (sleep_hours is not None and float(sleep_hours) < 6.0)
    subj_fatigue = (
        (energy is not None and int(energy) <= 2)
        or (soreness is not None and int(soreness) >= 4)
        or (general is not None and int(general) <= 2)
    )
    recovery_alert = (r_estado == "precaucion") or low_sleep or subj_fatigue

    ef_pct = eff.get("ef_change_pct") if sq.efficiency == "comparable" else None
    dist_pct_6w = deltas6.get("distance_pct") if comp6.get("sample_quality") == "reliable" else None

    perfil = ctx.get("perfil_y_objetivos") or {}
    race_goal = perfil.get("carrera_objetivo") if isinstance(perfil.get("carrera_objetivo"), dict) else None
    obj_sem = perfil.get("objetivos_semanales") if isinstance(perfil.get("objetivos_semanales"), dict) else {}
    goal_evidences: List[str] = []
    try:
        goal_run_km = float(obj_sem.get("goal_run_km") or 0.0)
        dist_6w = w6.get("distance_km")
        if goal_run_km > 0 and dist_6w is not None:
            avg_weekly_km = round(float(dist_6w) / 6.0, 1)
            diff_pct = round(((avg_weekly_km - goal_run_km) / goal_run_km) * 100.0, 1)
            goal_evidences.append(
                f"Objetivo semanal carrera={goal_run_km:.1f} km vs media 6s={avg_weekly_km:.1f} km ({diff_pct:+.1f}%)."
            )
    except Exception:
        pass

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
            evidences=evs,
            limitations=limitations,
            signal_quality=sq,
            recommended_volume_delta_pct=-25.0 if severe else -15.0,
        )

    # ------------------------------------------------------------------
    # R3: FATIGUE CAUTION (Accumulated fatigue or performance drop with load)
    # ------------------------------------------------------------------
    perf_drop_with_load = (dist_pct_6w is not None and float(dist_pct_6w) > 20.0 and ef_pct is not None and float(ef_pct) <= -2.5)
    moderate_overload = (atl_f > ctl_f and tsb_f < -10.0)
    if moderate_overload or perf_drop_with_load or r_estado == "precaucion":
        action = "REDUCE_VOLUME" if (perf_drop_with_load or tsb_f < -12.0) else "REDUCE_INTENSITY"
        signal_count = int(bool(moderate_overload)) + int(bool(perf_drop_with_load)) + int(r_estado == "precaucion")
        r3_conf: ConfidenceLevel = conf if signal_count >= 2 else ("media" if conf == "alta" else conf)
        r3_lims = list(limitations)
        if signal_count < 2:
            r3_lims.append("Señal única de precaución sin convergencia múltiple: confianza limitada a media.")
        evs = [f"CTL={ctl_f}, ATL={atl_f}, TSB={tsb_f}."]
        if ef_pct is not None:
            evs.append(f"Eficiencia aeróbica 6s: {ef_pct}%.")
        if dist_pct_6w is not None:
            evs.append(f"Variación volumen 6s: {dist_pct_6w}%.")
        if r_estado:
            evs.append(f"Readiness: {r_estado}.")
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
                "Señales de fatiga acumulada o descenso de eficiencia respecto al volumen reciente.",
                "Conviene reducir intensidad/volumen antes de acumular más carga.",
            ],
            evidences=evs + goal_evidences,
            limitations=r3_lims,
            signal_quality=sq,
            recommended_volume_delta_pct=-15.0 if action == "REDUCE_VOLUME" else 0.0,
        )

    # ------------------------------------------------------------------
    # R4: DELOAD CYCLE (3+ consecutive build weeks with valid load, or unfavorable readiness)
    # Unknown readiness NEVER triggers a deload on its own.
    # ------------------------------------------------------------------
    deload_by_build_weeks = int(consecutive_build_weeks) >= 3 and (
        readiness_class != "favorable" or atl_f > ctl_f or int(consecutive_build_weeks) >= 4
    )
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
            evidences=evs,
            limitations=r4_lims,
            signal_quality=sq,
            recommended_volume_delta_pct=proposed_cut,
        )

    # ------------------------------------------------------------------
    # R7: RACE TAPER (Active target race within 0..10 days)
    # ------------------------------------------------------------------
    if race_goal and race_goal.get("activo") and race_goal.get("fecha"):
        try:
            race_dt = date.fromisoformat(str(race_goal["fecha"])[:10])
            ref_dt = date.fromisoformat(ref_date)
            days_to_race = (race_dt - ref_dt).days
            if 0 <= days_to_race <= 10:
                taper_cut = -20.0 if days_to_race <= 5 else -15.0
                race_name = str(race_goal.get("nombre") or "Carrera objetivo").strip()
                return AdaptiveDecision(
                    rules_version=RULES_VERSION,
                    reference_date=ref_date,
                    triggered_rule_id="R7_RACE_TAPER",
                    allowed_action="REDUCE_VOLUME",
                    bounds=ActionBounds(
                        max_volume_delta_pct=-10.0,
                        min_volume_delta_pct=-30.0,
                        allow_high_intensity=(days_to_race > 5 and not require_rpe_only),
                        require_rpe_only=require_rpe_only,
                        max_quality_sessions_per_week=0 if days_to_race <= 5 else 1,
                    ),
                    abstained=False,
                    abstention_reason=None,
                    confidence=conf,
                    reasons=[
                        f"Aproximación a carrera objetivo ({race_name} en {days_to_race} días): activar fase de descarga pre-competición (taper).",
                        f"Se propone reducir volumen {abs(taper_cut):.0f}% para llegar fresco sin perder chispa.",
                    ],
                    evidences=[
                        f"Carrera objetivo '{race_name}' programada en {days_to_race} días ({race_dt.isoformat()}).",
                        f"CTL={ctl_f}, ATL={atl_f}, TSB={tsb_f}.",
                    ] + goal_evidences,
                    limitations=limitations,
                    signal_quality=sq,
                    recommended_volume_delta_pct=taper_cut,
                )
        except Exception:
            pass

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
    can_increase = (
        sq.load == "high"
        and tsb_f >= -5.0
        and atl_f <= ctl_f * 1.05
        and sq.efficiency == "comparable"
        and ef_pct is not None
        and float(ef_pct) >= 2.5
        and (dist_pct_6w is None or float(dist_pct_6w) <= 15.0)
        and sq.wellness != "unavailable"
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
        reasons=[
            "Carga y continuidad estables; mantener la planificación actual sin forzar incrementos de volumen.",
        ],
        evidences=[
            f"CTL={ctl_f}, ATL={atl_f}, TSB={tsb_f} (sample_quality={sq.load}).",
        ] + goal_evidences,
        limitations=limitations,
        signal_quality=sq,
        recommended_volume_delta_pct=0.0,
    )
