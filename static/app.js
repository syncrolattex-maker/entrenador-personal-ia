// Global Error Boundary for Mobile Debugging
window.addEventListener("error", (event) => {
  const bannerId = "js-error-debug-banner";
  if (document.getElementById(bannerId)) return;
  const banner = document.createElement("div");
  banner.id = bannerId;
  banner.style.position = "fixed";
  banner.style.top = "0";
  banner.style.left = "0";
  banner.style.width = "100%";
  banner.style.background = "#FEF2F2";
  banner.style.borderBottom = "2px solid #EF4444";
  banner.style.color = "#991B1B";
  banner.style.padding = "16px";
  banner.style.zIndex = "999999";
  banner.style.fontSize = "0.78rem";
  banner.style.fontFamily = "monospace";
  banner.style.lineHeight = "1.4";
  banner.innerHTML = `<strong>Error de JS detectado:</strong><br>${event.message}<br>en ${event.filename.split('/').pop()}:${event.lineno}:${event.colno}`;
  document.body.appendChild(banner);
});

// ============================================================
// SERVICE WORKER
// ============================================================
if ("serviceWorker" in navigator) {

  window.addEventListener("load", () => {
    navigator.serviceWorker
      .register("/sw.js")
      .then((reg) => console.log("[PWA] SW registered", reg.scope))
      .catch((err) => console.error("[PWA] SW error", err));
  });
}

// ============================================================
// AUTO-HEALING FOR CACHE MISMATCHES (PWA UPDATE)
// ============================================================
if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", checkCacheIntegrity);
} else {
  checkCacheIntegrity();
}

function checkCacheIntegrity() {
  if (!document.getElementById("dashboard-activities-feed")) {
    console.warn("[Cache] Detected old HTML cache. Cleaning PWA cache and reloading...");
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.getRegistrations().then((registrations) => {
        for (let r of registrations) r.unregister();
      });
    }
    caches.keys().then((names) => {
      for (let name of names) caches.delete(name);
    });
    localStorage.clear();
    setTimeout(() => {
      window.location.reload(true);
    }, 450);
  }
}

// ============================================================

// APP STATE
// ============================================================
let state = {
  db: {
    dias_sin_entrenar: 0,
    ultimo_entreno: "Ninguno",
    siguiente_bloque: "Fuerza",
    historial_entrenamientos: []
  },
  currentWorkout: null,
  wellnessToday: null,
  wellnessHistory: null,
  wellnessHistoryDays: 28,
  wellnessCheckin: null,
  wellnessLoading: false,
  garminConnected: null
};
let _latestWeeklyPlan = null;

// ============================================================
// DOM — Main UI
// ============================================================
const elStatusUltimo      = document.getElementById("status-ultimo");
const elStatusSiguiente   = document.getElementById("status-siguiente");
const elStatusDias        = document.getElementById("status-dias");
const elLoadingState      = document.getElementById("loading-state");
const elLoadingText       = document.getElementById("loading-text");
const elSelectionCard     = document.getElementById("selection-card");
const elRecTipoLabel      = document.getElementById("rec-tipo-label");
const elRecRazonText      = document.getElementById("rec-razon-text");
const elRecSemanalText    = document.getElementById("rec-semanal-text");
const elBtnSelectFuerza   = document.getElementById("btn-select-fuerza");
const elBtnSelectCarrera  = document.getElementById("btn-select-carrera");
const elBtnSelectYoga     = document.getElementById("btn-select-yoga");
const elBtnSelectDescanso = document.getElementById("btn-select-descanso");

const elWorkoutCard       = document.getElementById("workout-card");
const elWorkoutBadge      = document.getElementById("workout-badge");
const elWorkoutContent    = document.getElementById("workout-content");
const elWorkoutNote       = document.getElementById("workout-note");
const elWorkoutActions    = document.getElementById("workout-actions");
const elSuccessBanner     = document.getElementById("success-banner");
const elSuccessText       = document.getElementById("success-text");
const elOfflineNotif      = document.getElementById("offline-notification");
const elAdaptationBanner  = document.getElementById("adaptation-banner");
const elAdaptationText    = document.getElementById("adaptation-text");
const elDecisionBanner    = document.getElementById("decision-banner");
const elDecisionText      = document.getElementById("decision-text");

// Last Workout DOM
const elLastWorkoutBox    = document.getElementById("last-workout-box");
const elLastWorkoutIcon   = document.getElementById("last-workout-icon");
const elLastWorkoutTipo   = document.getElementById("last-workout-tipo");
const elLastWorkoutName   = document.getElementById("last-workout-name");
const elLastWorkoutDate   = document.getElementById("last-workout-date");
const elLastWorkoutStats  = document.getElementById("last-workout-stats");
const elLastWorkoutDesc   = document.getElementById("last-workout-desc");



// ============================================================
// DOM — Guided Session Overlay
// ============================================================
const elGuidedOverlay       = document.getElementById("guided-overlay");
const elGuidedClose         = document.getElementById("guided-close");
const elGuidedProgressFill  = document.getElementById("guided-progress-fill");
const elGuidedCounter       = document.getElementById("guided-counter");
const elGuidedPhaseLabel    = document.getElementById("guided-phase-label");
const elGuidedExName        = document.getElementById("guided-exercise-name");
const elGuidedSetCounter    = document.getElementById("guided-set-counter");
const elGuidedSetCurrent    = document.getElementById("guided-set-current");
const elGuidedSetTotal      = document.getElementById("guided-set-total");
const elGuidedReps          = document.getElementById("guided-reps");
const elGuidedTimerWrap     = document.getElementById("guided-timer-wrap");
const elGuidedTimerArc      = document.getElementById("guided-timer-arc");
const elGuidedTimerDisplay  = document.getElementById("guided-timer-display");
const elGuidedActionsFuerza = document.getElementById("guided-actions-fuerza");
const elGuidedActionsRest   = document.getElementById("guided-actions-rest");
const elGuidedActionsCarrera= document.getElementById("guided-actions-carrera");
const elGuidedActionsDone   = document.getElementById("guided-actions-done");
const elBtnSkipRest         = document.getElementById("btn-skip-rest");
const elBtnPauseCarrera     = document.getElementById("btn-pause-carrera");
const elBtnGuardarSesion    = document.getElementById("btn-guardar-sesion");
const elGuidedFeedbackBtns  = document.querySelectorAll(".guided-feedback-btn");

// ============================================================
// GUIDED SESSION STATE
// ============================================================
const REST_DURATION = 45; // Max 45 seconds between sets (customized for advanced level)

let guided = {
  tipo: "Fuerza",         // "Fuerza" | "Carrera"
  exercises: [],          // array of {nombre, series, repeticiones} or phases
  exIndex: 0,             // current exercise / phase index
  setIndex: 0,            // current set (Fuerza only)
  phase: "ready",         // "ready" | "working" | "resting" | "running" | "done"
  timerInterval: null,
  timerRemaining: 0,
  timerTotal: 0,
  startTime: null,        // Date when session started
  totalSeries: 0,         // accumulated completed sets
  paused: false,
  selectedFeedback: null
};

const CIRCUMFERENCE = 2 * Math.PI * 54; // r=54

// ============================================================
// AUTH & SESSION MANAGEMENT (Subfase 6.6.3A)
// ============================================================
var _aaronfitAuthState = {
  checked: false,
  authenticated: false,
  csrfToken: null,
  initialized: false,
  checking: false,
  loggingIn: false,
  loggingOut: false,
};

function getAaronFitCsrfToken() {
  if (_aaronfitAuthState.csrfToken) return _aaronfitAuthState.csrfToken;
  if (typeof document !== "undefined" && document.cookie) {
    const match = document.cookie.match(/(?:^|;\s*)aaronfit_csrf=([^;]+)/);
    if (match && match[1]) {
      return decodeURIComponent(match[1]);
    }
  }
  return "";
}

function _setAuthGateView(mode, message = "") {
  const gate = document.getElementById("auth-gate-screen");
  const checkingPanel = document.getElementById("auth-checking-panel");
  const loginCard = document.getElementById("auth-login-card");
  const retryPanel = document.getElementById("auth-retry-panel");
  const errBox = document.getElementById("auth-login-error");
  const retryMsg = document.getElementById("auth-retry-message");

  if (mode === "authenticated") {
    document.body.classList.remove("auth-locked");
    if (gate) gate.style.display = "none";
    if (errBox) {
      errBox.style.display = "none";
      errBox.textContent = "";
    }
    return;
  }

  document.body.classList.add("auth-locked");
  if (gate) gate.style.display = "flex";
  if (checkingPanel) checkingPanel.style.display = mode === "checking" ? "block" : "none";
  if (loginCard) loginCard.style.display = mode === "login" ? "block" : "none";
  if (retryPanel) retryPanel.style.display = mode === "retry" ? "block" : "none";

  if (mode === "login" && errBox) {
    if (message) {
      errBox.textContent = message;
      errBox.style.display = "block";
    } else {
      errBox.textContent = "";
      errBox.style.display = "none";
    }
  }
  if (mode === "retry" && retryMsg && message) {
    retryMsg.textContent = message;
  }
}

function handleUnauthorizedSession(reasonMessage = "Tu sesión ha caducado o no es válida. Inicia sesión de nuevo.") {
  if (!_aaronfitAuthState.authenticated && _aaronfitAuthState.checked) {
    return; // Avoid duplicate redirects / auth loops
  }
  _aaronfitAuthState.authenticated = false;
  _aaronfitAuthState.csrfToken = null;
  _aaronfitAuthState.checked = true;
  _setAuthGateView("login", reasonMessage);
}

async function aaronfitAuthFetch(url, options = {}) {
  const method = String(options.method || "GET").toUpperCase();
  const headers = Object.assign({}, options.headers || {});
  if (!["GET", "HEAD", "OPTIONS"].includes(method)) {
    const csrf = getAaronFitCsrfToken();
    if (csrf) headers["X-CSRF-Token"] = csrf;
  }
  const fetchOpts = Object.assign({}, options, {
    credentials: "include",
    headers,
  });
  const res = await fetch(url, fetchOpts);
  if (res && res.status === 401 && url !== "/api/auth/login" && url !== "/api/auth/session") {
    try {
      const check = await fetch("/api/auth/session", { credentials: "include" });
      if (check.status === 401) {
        handleUnauthorizedSession();
      }
    } catch (_) {
      // Network issue: do not force-logout blindly
    }
  }
  return res;
}

function _clearPrivateSessionDataOnLogout() {
  try {
    if (typeof localStorage !== "undefined") {
      localStorage.removeItem("cached_recommendation");
      localStorage.removeItem("cached_recommendation_date");
      localStorage.removeItem("cached_workout");
      localStorage.removeItem("cached_workout_date");
      for (let i = localStorage.length - 1; i >= 0; i -= 1) {
        const k = localStorage.key(i);
        if (k && k.startsWith("cached_activity_detail_")) {
          localStorage.removeItem(k);
        }
      }
    }
  } catch (_) {}

  if (typeof _coachV1RenderedOnce !== "undefined") _coachV1RenderedOnce = false;
  if (typeof _coachLastContext !== "undefined") _coachLastContext = null;
  if (typeof _summitLoadedOnce !== "undefined") _summitLoadedOnce = false;
  if (typeof _adaptiveCoachState !== "undefined" && _adaptiveCoachState) {
    _adaptiveCoachState.activeData = null;
    _adaptiveCoachState.contextData = null;
    _adaptiveCoachState.briefingData = null;
    _adaptiveCoachState.lastExplanation = null;
    _adaptiveCoachState.lastEvaluatedRecommendation = null;
    _adaptiveCoachState.lastServiceStatus = null;
    _adaptiveCoachState.lastSourceMode = null;
    _adaptiveCoachState.confirmApplyOpen = false;
    _adaptiveCoachState.rejectBoxOpen = false;
  }

  const clearIds = [
    "coach-v1-briefing",
    "activities-feed",
    "history-list",
    "dashboard-summary-cards",
    "adaptive-coach-body",
  ];
  clearIds.forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.innerHTML = "";
  });
  ["adaptive-coach-error", "adaptive-coach-feedback"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) {
      el.style.display = "none";
      el.textContent = "";
    }
  });
  const askResEl = document.getElementById("coach-ask-result");
  if (askResEl) {
    askResEl.style.display = "none";
    askResEl.innerHTML = "";
  }
  const recTipo = document.getElementById("rec-tipo-label");
  if (recTipo) recTipo.textContent = "—";
  const recRazon = document.getElementById("rec-razon-text");
  if (recRazon) recRazon.textContent = "";

  [
    "guided-overlay",
    "activity-detail-modal",
    "planned-workout-modal",
    "wellness-checkin-modal",
    "flyover-3d-modal",
  ].forEach((id) => {
    const modal = document.getElementById(id);
    if (modal) modal.style.display = "none";
  });
}

function bootstrapAuthenticatedApp() {
  const isFirstInit = !_aaronfitAuthState.initialized;
  _aaronfitAuthState.initialized = true;
  if (typeof loadDashboardSummary === "function") loadDashboardSummary(!isFirstInit);
  if (typeof initApp === "function") initApp();
  if (typeof loadActivitiesFeed === "function") loadActivitiesFeed();
  if (isFirstInit) {
    if (typeof initWellnessCheckinEvents === "function") initWellnessCheckinEvents();
    window.addEventListener("popstate", syncRouteFromLocation);
  }
  if (typeof syncRouteFromLocation === "function") syncRouteFromLocation();
}

async function checkAaronFitSession() {
  if (_aaronfitAuthState.checking) return;
  _aaronfitAuthState.checking = true;
  _setAuthGateView("checking");
  try {
    const res = await fetch("/api/auth/session", { credentials: "include" });
    if (res.status === 200) {
      const data = await res.json().catch(() => ({}));
      if (data && data.authenticated) {
        _aaronfitAuthState.checked = true;
        _aaronfitAuthState.authenticated = true;
        _aaronfitAuthState.csrfToken = data.csrf_token || getAaronFitCsrfToken() || null;
        _setAuthGateView("authenticated");
        bootstrapAuthenticatedApp();
        return;
      }
    }
    if (res.status === 401) {
      _aaronfitAuthState.checked = true;
      _aaronfitAuthState.authenticated = false;
      _aaronfitAuthState.csrfToken = null;
      _setAuthGateView("login", "");
      return;
    }
    _aaronfitAuthState.checked = true;
    _setAuthGateView("retry", "El servidor devolvió un error temporal al comprobar tu sesión. Inténtalo de nuevo.");
  } catch (_) {
    _aaronfitAuthState.checked = true;
    _setAuthGateView("retry", "No se pudo conectar con el servidor para verificar tu sesión.");
  } finally {
    _aaronfitAuthState.checking = false;
  }
}

async function submitAaronFitLogin(event) {
  if (event && event.preventDefault) event.preventDefault();
  if (_aaronfitAuthState.loggingIn) return;

  const userEl = document.getElementById("auth-login-username");
  const passEl = document.getElementById("auth-login-password");
  const btnEl = document.getElementById("auth-login-submit");
  const username = (userEl ? userEl.value : "").trim();
  const password = passEl ? passEl.value : "";

  if (!username || !password) {
    _setAuthGateView("login", "Introduce tu usuario y contraseña.");
    return;
  }

  _aaronfitAuthState.loggingIn = true;
  if (btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = "Accediendo...";
  }
  _setAuthGateView("login", "");

  try {
    const res = await fetch("/api/auth/login", {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    });
    if (res.status === 200) {
      const data = await res.json().catch(() => ({}));
      if (passEl) passEl.value = "";
      _aaronfitAuthState.checked = true;
      _aaronfitAuthState.authenticated = true;
      _aaronfitAuthState.csrfToken = data.csrf_token || getAaronFitCsrfToken() || null;
      _setAuthGateView("authenticated");
      bootstrapAuthenticatedApp();
      return;
    }
    if (res.status === 401) {
      _setAuthGateView("login", "Usuario o contraseña incorrectos.");
      return;
    }
    _setAuthGateView("login", "Error temporal del servidor al iniciar sesión. Inténtalo de nuevo.");
  } catch (_) {
    _setAuthGateView("login", "Error de red al iniciar sesión. Comprueba tu conexión.");
  } finally {
    _aaronfitAuthState.loggingIn = false;
    if (btnEl) {
      btnEl.disabled = false;
      btnEl.textContent = "Iniciar sesión";
    }
  }
}

async function logoutAaronFitSession() {
  if (_aaronfitAuthState.loggingOut) return;
  const logoutBtn = document.getElementById("btn-auth-logout");
  const errEl = document.getElementById("profile-logout-error");
  if (errEl) {
    errEl.style.display = "none";
    errEl.textContent = "";
  }
  _aaronfitAuthState.loggingOut = true;
  if (logoutBtn) {
    logoutBtn.disabled = true;
    logoutBtn.textContent = "Cerrando...";
  }
  try {
    const res = await fetch("/api/auth/logout", {
      method: "POST",
      credentials: "include",
      headers: { "X-CSRF-Token": getAaronFitCsrfToken() },
    });
    if (!res.ok) {
      if (errEl) {
        errEl.textContent = "No se pudo cerrar la sesión en el servidor. Inténtalo de nuevo.";
        errEl.style.display = "block";
      }
      return;
    }
    _aaronfitAuthState.authenticated = false;
    _aaronfitAuthState.csrfToken = null;
    _aaronfitAuthState.checked = true;
    _clearPrivateSessionDataOnLogout();
    _setAuthGateView("login", "Sesión cerrada correctamente.");
  } catch (_) {
    if (errEl) {
      errEl.textContent = "Error de conexión al cerrar sesión.";
      errEl.style.display = "block";
    }
  } finally {
    _aaronfitAuthState.loggingOut = false;
    if (logoutBtn) {
      logoutBtn.disabled = false;
      logoutBtn.textContent = "Cerrar sesión";
    }
  }
}

// ============================================================
// INIT
// ============================================================
let _summitLoadedOnce = false;

document.addEventListener("DOMContentLoaded", () => {
  checkAaronFitSession();

  // Selection events (safe null checks)
  if (elBtnSelectFuerza) elBtnSelectFuerza.addEventListener("click", () => iniciarGeneracionEntrenamiento("Fuerza"));
  if (elBtnSelectCarrera) elBtnSelectCarrera.addEventListener("click", () => iniciarGeneracionEntrenamiento("Carrera"));
  if (elBtnSelectDescanso) elBtnSelectDescanso.addEventListener("click", registrarDescansoHoy);

  const elBtnDiaGris = document.getElementById("btnDiaGris");
  if (elBtnDiaGris) {
    elBtnDiaGris.addEventListener("click", () => {
      switchTab("tab-dashboard");
      iniciarGeneracionEntrenamiento("Fuerza", true);
    });
  }


  // Online/offline status
  window.addEventListener("online",  updateOnlineStatus);
  window.addEventListener("offline", updateOnlineStatus);
  updateOnlineStatus();

  // Guided session close & feedback
  elGuidedClose.addEventListener("click", () => {
    if (confirm("¿Salir de la sesión? El progreso no se guardará.")) closeGuided();
  });
  elBtnSkipRest.addEventListener("click",     onSkipRest);
  elBtnPauseCarrera.addEventListener("click", onPauseCarrera);
  elBtnGuardarSesion.addEventListener("click", onGuardarSesion);


  elGuidedFeedbackBtns.forEach(btn => {
    btn.addEventListener("click", () => {
      elGuidedFeedbackBtns.forEach(b => b.classList.remove("active"));
      btn.classList.add("active");
      guided.selectedFeedback = btn.getAttribute("data-value");
      elBtnGuardarSesion.removeAttribute("disabled");
    });
  });
});

// ============================================================
// ONLINE STATUS
// ============================================================
function updateOnlineStatus() {
  elOfflineNotif.style.display = navigator.onLine ? "none" : "flex";
}

// ============================================================
// BOOT — FETCH RECOMMENDATION
// ============================================================
function renderStrideHomeHeader() {
  const now = new Date();
  const dateEl = document.getElementById("stride-today-date");
  const greetEl = document.getElementById("stride-greeting-title");
  if (dateEl) {
    const raw = now.toLocaleDateString("es-ES", { weekday: "long", day: "numeric", month: "long" });
    dateEl.textContent = raw.charAt(0).toUpperCase() + raw.slice(1);
  }
  if (greetEl) {
    const h = now.getHours();
    const salute = h < 13 ? "Buenos días" : h < 20 ? "Buenas tardes" : "Buenas noches";
    greetEl.textContent = `${salute}, Aarón`;
  }
}

async function loadDashboardSummary(force = false) {
  try {
    const res = await aaronfitAuthFetch(force ? "/api/dashboard/summary?refresh=true" : "/api/dashboard/summary");
    if (!res.ok) {
      // Fallback to individual endpoints if consolidated summary is unavailable
      checkGarminStatus();
      loadWeeklyPlanAndRaceGoal();
      loadGearList();
      loadWellnessToday(force);
      return;
    }
    const data = await res.json();
    if (data.garmin_status) {
      window._garminReadonlyMode = Boolean(data.garmin_status.readonly);
      updateGarminUI(
        data.garmin_status.connected,
        data.garmin_status.profile,
        data.garmin_status.write_connected,
        data.garmin_status.readonly
      );
    }
    if (data.estado_atleta) {
      state.db = data.estado_atleta;
      updateStatsBanner();
    }
    if (Array.isArray(data.historial_entrenamientos)) {
      state.history = data.historial_entrenamientos;
    }
    if (data.weekly_plan) {
      renderWeeklyPlan(data.weekly_plan);
    }
    if (data.updated_at) {
      window._dashboardUpdatedAt = data.updated_at;
    }
    if (data.wellness_today) {
      _wellnessCache.today = data.wellness_today;
      _wellnessCache.todayFetchedAt = Date.now();
      state.wellnessToday = data.wellness_today;
      renderWellnessTodayDashboard(data.wellness_today);
    }
    if (data.training_load) {
      renderHomeTrainingLoad(data.training_load, data.training_load.aerobic_efficiency);
    }
    if (Array.isArray(data.gear)) {
      renderGearListItems(data.gear);
    }
  } catch (err) {
    console.warn("[Dashboard] Consolidated summary failed, falling back:", err);
    checkGarminStatus();
    loadWeeklyPlanAndRaceGoal();
    loadGearList();
    loadWellnessToday(force);
  }
}

async function initApp() {
  if (window.lucide) lucide.createIcons();
  renderStrideHomeHeader();
  hideSuccessBanner();
  mostrarPantallaSeleccion();
  try {
    const uParams = new URLSearchParams(window.location.search || "");
    const connProv = uParams.get("connected");
    if (connProv) {
      showSuccessBanner(`✅ ${connProv.toUpperCase()} conectado correctamente.`);
      uParams.delete("connected");
      const cleanUrl = window.location.pathname + (uParams.toString() ? `?${uParams.toString()}` : "") + window.location.hash;
      window.history.replaceState({}, "", cleanUrl);
    }
  } catch (e) {}

  const elRecommendationBox = document.getElementById("recommendation-box");
  const elRecTipoLabel = document.getElementById("rec-tipo-label");
  const elRecRazonText = document.getElementById("rec-razon-text");
  const elPercent = document.getElementById("daily-goal-percent");
  const elRingArc = document.getElementById("daily-ring-arc");
  const elBtnComenzarHoy = document.getElementById("btn-comenzar-hoy");
  
  if (elRecommendationBox) {
    elRecommendationBox.classList.add("loading-pulse");
    if (elRecTipoLabel) elRecTipoLabel.textContent = "...";
    if (elRecRazonText) elRecRazonText.textContent = "Analizando tu historial con tu Coach IA...";
    if (elPercent) elPercent.innerHTML = `--<small>%</small>`;
    if (elRingArc) elRingArc.style.strokeDashoffset = 351.86; // empty ring while analyzing
    if (elBtnComenzarHoy) elBtnComenzarHoy.style.display = "none";
  }

  cargarPreferenciasGuardadas();
  loadThresholdPace();

  try {
    // 1. Clear cache if version changed (cache buster)
    const APP_VERSION = "v100";
    const cachedVersion = localStorage.getItem("cached_version");
    if (cachedVersion !== APP_VERSION) {
      localStorage.removeItem("cached_recommendation");
      localStorage.removeItem("cached_recommendation_date");
      localStorage.removeItem("cached_workout");
      localStorage.removeItem("cached_workout_date");
      localStorage.setItem("cached_version", APP_VERSION);
    }

    // 2. Read cached recommendation for today (instant render)
    const todayStr = new Date().toDateString();
    const cachedRec = localStorage.getItem("cached_recommendation");
    const cachedRecDate = localStorage.getItem("cached_recommendation_date");

    if (cachedRec && cachedRecDate === todayStr) {
      try {
        const recObj = JSON.parse(cachedRec);
        const rLower = (recObj.razon || "").toLowerCase();
        if (rLower.includes("interrupción") || rLower.includes("error") || rLower.includes("offline") || rLower.includes("desconectado")) {
          console.log("[Cache] Purging stale error recommendation from localStorage.");
          localStorage.removeItem("cached_recommendation");
          localStorage.removeItem("cached_recommendation_date");
        } else {
          console.log("[Cache] Serving today's recommendation from localStorage.");
          renderRecommendation(recObj);
          if (elRecommendationBox) elRecommendationBox.classList.remove("loading-pulse");
          return;
        }
      } catch(e) {
        localStorage.removeItem("cached_recommendation");
      }
    }

    // 3. Fetch recommendation in background (non-blocking for rest of dashboard)
    const recRes = await aaronfitAuthFetch("/recomendacion-hoy");
    if (recRes.ok) {
      const recommendation = await recRes.json();
      if (recommendation.historial_real) {
        state.history = recommendation.historial_real;
      }

      const rLower = (recommendation.razon || "").toLowerCase();
      if (recommendation.razon && !rLower.includes("error") && !rLower.includes("interrupción")) {
        localStorage.setItem("cached_recommendation", JSON.stringify(recommendation));
        localStorage.setItem("cached_recommendation_date", todayStr);
      }

      renderRecommendation(recommendation);
    } else {
      const day = new Date().getDay();
      let offRec = (day === 0) ? "Descanso" : (day % 2 === 0) ? "Carrera" : "Fuerza";
      renderRecommendation({
        recomendacion: offRec,
        razon: `¡Hola Aarón! Te recomendamos para hoy una sesión de ${offRec}.`,
        explicacion_semanal: "Planificación activa."
      });
    }

  } catch (err) {
    console.error("Fetch recommendation error:", err);
    const day = new Date().getDay(); // 0 = Sun, 1 = Mon, 2 = Tue, 3 = Wed, 4 = Thu, 5 = Fri, 6 = Sat
    let offlineRec = "Fuerza";
    let offlineRazon = "Hoy te recomendamos un bloque de Fuerza estilo Strava con mancuernas de 5kg y cintas.";
    if (day === 0) {
      offlineRec = "Descanso";
      offlineRazon = "Hoy domingo toca recuperación activa y asimilación muscular.";
    } else if (day === 2 || day === 4 || day === 6) {
      offlineRec = "Carrera";
      offlineRazon = "Hoy te recomendamos una sesión de Carrera Aeróbica continua en Zona 2.";
    }

    renderRecommendation({
      recomendacion: offlineRec,
      razon: `¡Hola Aarón! ${offlineRazon}`,
      explicacion_semanal: "Sesión adaptada."
    });

  } finally {
    if (elRecommendationBox) elRecommendationBox.classList.remove("loading-pulse");
  }
}


function updateStatsBanner() {
  if (!state.db) return;
  if (elStatusUltimo) elStatusUltimo.textContent    = state.db.ultimo_entreno || "Ninguno";
  if (elStatusSiguiente) elStatusSiguiente.textContent = state.db.siguiente_bloque || "-";
  const dias = state.db.dias_sin_entrenar || 0;
  if (elStatusDias) {
    elStatusDias.textContent = dias === 0 ? "¡Al día!" : `${dias} ${dias === 1 ? "día" : "días"}`;
    dias > 0 ? elStatusDias.classList.add("highlight") : elStatusDias.classList.remove("highlight");
  }
}

function showLoading(on, text = "Cargando...") {
  if (elLoadingState) elLoadingState.style.display = on ? "flex" : "none";
  if (elLoadingText) elLoadingText.textContent = text;
  if (on) {
    if (elSelectionCard) elSelectionCard.style.display = "none";
    if (elWorkoutCard) elWorkoutCard.style.display = "none";
  }
}

function showError(msg) {
  elWorkoutContent.innerHTML = `
    <div style="text-align:center;color:var(--text-secondary);padding:20px 0;">
      <i data-lucide="alert-triangle" style="width:48px;height:48px;margin-bottom:12px;opacity:0.5;"></i>
      <p style="font-weight:500;">${msg}</p>
    </div>`;
  elWorkoutNote.textContent = "";
  elAdaptationBanner.style.display = "none";
  elDecisionBanner.style.display = "none";
  lucide.createIcons();
}

function mostrarPantallaSeleccion() {
  if (elSelectionCard) elSelectionCard.style.display = "flex";
  if (elWorkoutCard) elWorkoutCard.style.display = "none";
  if (elLoadingState) elLoadingState.style.display = "none";
}

function renderRecommendation(rec) {
  if (elRecTipoLabel) {
    elRecTipoLabel.textContent = rec.recomendacion;
    if (rec.recomendacion === "Fuerza") {
      elRecTipoLabel.style.color = "var(--accent-fuerza)";
    } else if (rec.recomendacion === "Carrera") {
      elRecTipoLabel.style.color = "var(--accent-carrera)";
    } else {
      elRecTipoLabel.style.color = "var(--accent-success)";
    }
  }
  if (elRecRazonText) elRecRazonText.textContent = rec.razon;
  if (elRecSemanalText) elRecSemanalText.textContent = rec.explicacion_semanal || "";

  // Populate last workout context box right inside recommendation card
  const elLastContext = document.getElementById("rec-last-context");
  if (rec.ultimo_entreno_detalles && elLastContext) {
    const last = rec.ultimo_entreno_detalles;
    const mins = Math.round(last.duracion_minutos || 0);
    const hr = last.frecuencia_cardiaca_media ? ` • ❤️ ${Math.round(last.frecuencia_cardiaca_media)} ppm` : "";
    const km = last.distancia_km ? ` • 📏 ${last.distancia_km.toFixed(1)} km` : "";
    
    let dateLabel = last.fecha;
    try {
      const parts = last.fecha.split("-");
      if (parts.length === 3) {
        const d = new Date(parts[0], parts[1] - 1, parts[2]);
        dateLabel = d.toLocaleDateString("es-ES", { day: "numeric", month: "short" });
      }
    } catch(e) {}

    elLastContext.innerHTML = `⌚ <strong>Evaluando tu último registro:</strong> ${last.tipo} (${dateLabel}, ${mins} min${hr}${km})`;
    elLastContext.style.display = "block";
  } else if (elLastContext) {
    elLastContext.style.display = "none";
  }

  // Visually highlight the selection button prescribed by the AI
  const btnFuerza = document.getElementById("btn-select-fuerza");
  const btnCarrera = document.getElementById("btn-select-carrera");
  const btnYoga = document.getElementById("btn-select-yoga");
  const btnDescanso = document.getElementById("btn-select-descanso");
  
  [btnFuerza, btnCarrera, btnYoga, btnDescanso].forEach(btn => {
    if (btn) {
      btn.classList.remove("ai-recommended");
      const chip = btn.querySelector(".ai-recommended-chip");
      if (chip) chip.remove();
    }
  });

  let targetBtn = null;
  if (rec.recomendacion === "Fuerza") targetBtn = btnFuerza;
  else if (rec.recomendacion === "Carrera") targetBtn = btnCarrera;
  else if (rec.recomendacion === "Yoga") targetBtn = btnYoga;
  else if (rec.recomendacion === "Descanso") targetBtn = btnDescanso;

  if (targetBtn) {
    targetBtn.classList.add("ai-recommended");
    const textWrap = targetBtn.querySelector(".btn-text-wrap");
    if (textWrap) {
      const chip = document.createElement("div");
      chip.className = "ai-recommended-chip";
      chip.innerHTML = "✨ PRESCRIPCIÓN RECOMENDADA POR IA";
      textWrap.insertBefore(chip, textWrap.firstChild);
    }
  }

  // Adapt selection card header & direct button if already trained today
  const elSelectionTitle = document.getElementById("selection-card-title");
  const elBtnComenzarHoy = document.getElementById("btn-comenzar-hoy");
  const elBtnComenzarTexto = document.getElementById("btn-comenzar-hoy-texto");

  if (rec.recomendacion === "Descanso") {
    if (elSelectionTitle) elSelectionTitle.textContent = "✅ DÍA DE RECUPERACIÓN (OPCIONES ADICIONALES)";
    if (elBtnComenzarHoy) {
      elBtnComenzarHoy.style.display = "flex";
      if (elBtnComenzarTexto) elBtnComenzarTexto.textContent = "🔋 Rutina Suave de Movilidad (10 min)";
      elBtnComenzarHoy.className = "btn btn-primary";
      elBtnComenzarHoy.onclick = () => iniciarGeneracionEntrenamiento("Fuerza", true);
    }
  } else {
    if (elSelectionTitle) elSelectionTitle.textContent = "¿QUÉ VAS A ENTRENAR HOY?";
    if (elBtnComenzarHoy && rec.recomendacion) {
      elBtnComenzarHoy.style.display = "flex";
      if (rec.recomendacion === "Fuerza") {
        if (elBtnComenzarTexto) elBtnComenzarTexto.textContent = "⚡ Comenzar Fuerza (Strava)";
        elBtnComenzarHoy.className = "btn btn-primary";
        elBtnComenzarHoy.onclick = () => iniciarGeneracionEntrenamiento("Fuerza");
      } else if (rec.recomendacion === "Carrera") {
        if (elBtnComenzarTexto) elBtnComenzarTexto.textContent = "⚡ Comenzar Carrera (Runna)";
        elBtnComenzarHoy.className = "btn btn-primary";
        elBtnComenzarHoy.onclick = () => iniciarGeneracionEntrenamiento("Carrera");
      } else {
        if (elBtnComenzarTexto) elBtnComenzarTexto.textContent = "🔋 Rutina Suave de Movilidad (10 min)";
        elBtnComenzarHoy.className = "btn btn-primary";
        elBtnComenzarHoy.onclick = () => iniciarGeneracionEntrenamiento("Fuerza", true);
      }
    }
  }

  // Hero Card (#stride-hero-card) is populated deterministically by loadWeeklyPlan()
  // so it always reflects the active weekly plan without AI recommendation overrides.

  // Update dynamic readiness score (Weekly Load Balance Score)
  const elPercent = document.getElementById("daily-goal-percent");
  const elRingArc = document.getElementById("daily-ring-arc");
  const score = rec.readiness_score !== undefined ? rec.readiness_score : 80;
  if (elPercent) {
    elPercent.innerHTML = `${score}<small>%</small>`;
  }
  if (elRingArc) {
    const r = 56;
    const circumference = 2 * Math.PI * r;
    const offset = circumference - (score / 100) * circumference;
    if (window.AaronCharts && typeof window.AaronCharts.animateRing === "function") {
      window.AaronCharts.animateRing(elRingArc, offset, circumference);
    } else {
      elRingArc.style.strokeDasharray = circumference;
      elRingArc.style.strokeDashoffset = offset;
    }
  }


  // Render Last Completed Workout details
  if (rec.ultimo_entreno_detalles && elLastWorkoutBox) {
    const last = rec.ultimo_entreno_detalles;
    elLastWorkoutTipo.textContent = last.tipo;
    elLastWorkoutName.textContent = last.nombre || "Sesión de " + last.tipo;
    
    // Format Date
    let dateLabel = last.fecha;
    try {
      const parts = last.fecha.split("-");
      if (parts.length === 3) {
        const d = new Date(parts[0], parts[1] - 1, parts[2]);
        dateLabel = d.toLocaleDateString("es-ES", { day: "numeric", month: "short" });
      }
    } catch(e) {}
    elLastWorkoutDate.textContent = `(${dateLabel})`;
    
    // Set Icon & BG based on type
    if (last.tipo === "Fuerza") {
      elLastWorkoutIcon.textContent = "🏋️‍♂️";
      elLastWorkoutBox.style.backgroundColor = "var(--bg-fuerza)";
    } else {
      elLastWorkoutIcon.textContent = "🏃‍♀️";
      elLastWorkoutBox.style.backgroundColor = "var(--bg-carrera)";
    }
    
    // Build stats HTML
    let statsHtml = `<span>⏱️ ${Math.round(last.duracion_minutos)} min</span>`;
    if (last.frecuencia_cardiaca_media) {
      statsHtml += `<span>❤️ ${Math.round(last.frecuencia_cardiaca_media)} ppm</span>`;
    }
    if (last.distancia_km) {
      statsHtml += `<span>📏 ${last.distancia_km.toFixed(1)} km</span>`;
    }
    if (last.calorias_activas) {
      statsHtml += `<span>🔥 ${Math.round(last.calorias_activas)} kcal</span>`;
    }
    elLastWorkoutStats.innerHTML = statsHtml;
    
    // Description
    if (last.descripcion && last.descripcion.trim()) {
      elLastWorkoutDesc.innerHTML = last.descripcion.replace(/\n/g, "<br>");
      elLastWorkoutDesc.style.display = "block";
    } else {
      elLastWorkoutDesc.style.display = "none";
    }
    
    elLastWorkoutBox.style.display = "flex";
  } else if (elLastWorkoutBox) {
    elLastWorkoutBox.style.display = "none";
  }

  // Render dynamic real metrics tab with Intervals.icu history
  renderMetricsTab(rec.historial_real || [], rec.razon);

}

// ============================================================
// RENDER WORKOUT CARD
// ============================================================
function renderWorkout(workout) {

  if (elSelectionCard) elSelectionCard.style.display = "none";
  if (elWorkoutCard) elWorkoutCard.style.display = "flex";

  elWorkoutContent.innerHTML = "";
  elWorkoutNote.textContent = workout.mensaje || "";

  if (workout.mensaje_adaptacion) {
    elAdaptationText.textContent = workout.mensaje_adaptacion;
    elAdaptationBanner.style.display = "flex";
  } else {
    elAdaptationBanner.style.display = "none";
  }

  if (workout.explicacion_tipo) {
    elDecisionText.textContent = workout.explicacion_tipo;
    elDecisionBanner.style.display = "flex";
  } else {
    elDecisionBanner.style.display = "none";
  }

  const isFuerza = workout.tipo_sesion === "Fuerza";
  const isYoga = workout.tipo_sesion === "Yoga";

  if (isFuerza || isYoga) {
    window.currentRoutineExercises = workout.ejercicios;
    if (isYoga) {
      elWorkoutBadge.className = "badge yoga";
      elWorkoutBadge.textContent = "Yoga • Flexibilidad y Equilibrio";
    } else {
      elWorkoutBadge.className = "badge fuerza";
      elWorkoutBadge.textContent = "Fuerza • Cintas & Pesas 5kg";
    }

    let html = '<div class="exercise-list">';
    workout.ejercicios.forEach((ex, idx) => {
      const targetMuscle = ex.target_muscle || (isYoga ? "Alineación" : "Full Body");
      const equipment = ex.equipment || (isYoga ? "Esterilla / Yoga" : "Pesas 5kg / Cintas");
      const gifUrl = ex.gif_url || "";
      
      html += `
        <div class="exercise-item-enriched">
          <div class="exercise-thumb-wrapper" style="${isYoga ? 'background:#ffffff; padding:4px;' : ''}">
            ${gifUrl ? `<img src="${gifUrl}" alt="${ex.nombre}" loading="lazy" style="${isYoga ? 'object-fit:contain;' : ''}" onerror="this.parentElement.innerHTML='<span class=\'exercise-thumb-icon\'>🧘‍♀️</span>'" />` : `<span class="exercise-thumb-icon">🧘‍♀️</span>`}
          </div>

          <div class="exercise-info-content">
            <div class="exercise-title-row">
              <span class="exercise-name-text">${ex.nombre}</span>
              <span class="exercise-reps-pill">${ex.series}× ${ex.repeticiones}</span>
            </div>
            <div class="exercise-tags-row">
              <span class="ex-tag muscle">🎯 ${targetMuscle}</span>
              <span class="ex-tag equipment">🏋️ ${equipment}</span>
            </div>
            ${ex.descripcion ? `<span class="body-sm-muted" style="margin-top:2px;">${ex.descripcion}</span>` : ""}
            <button class="btn-video-demo-chip" onclick="openExerciseVideoModal(${idx})">
              <i data-lucide="play-circle" style="width:14px;height:14px;"></i> Ver Técnica
            </button>
          </div>
        </div>`;
    });
    html += "</div>";
    elWorkoutContent.innerHTML = html;


    elWorkoutActions.innerHTML = `
      <button id="btn-empezar-fuerza" class="btn btn-primary guided-action-btn ${isYoga ? 'yoga' : ''}">
        <i data-lucide="play" style="width: 20px; height: 20px;"></i>
        Comenzar Sesión Guiada
      </button>
      <button id="btn-send-garmin-fuerza" data-garmin-write-btn="true" class="btn btn-ghost" style="border: 1px solid rgba(0, 174, 239, 0.4); color: #00AEEF; font-weight: 700;${isGarminReadonlyActive() ? ' opacity:0.55; cursor:not-allowed;' : ''}" ${isGarminReadonlyActive() ? 'disabled aria-disabled="true" title="Garmin está en modo solo lectura. No se pueden enviar entrenamientos"' : ''} onclick="sendWorkoutToGarminWatch()">
        <i data-lucide="watch" style="width: 18px; height: 18px;"></i>
        ${workout.enviado_al_reloj ? '✅ Enviado a Garmin Connect' : '⌚ Enviar a Garmin Connect'}
      </button>
      <button id="btn-volver" class="btn btn-secondary">
        Atrás
      </button>
    `;

    document.getElementById("btn-empezar-fuerza").addEventListener("click", startGuidedSession);
    document.getElementById("btn-volver").addEventListener("click", mostrarPantallaSeleccion);

  } else {
    elWorkoutBadge.className = "badge carrera";
    elWorkoutBadge.textContent = "Carrera • Watch";

    let watchBadge = "";
    if (workout.enviado_al_reloj) {
      watchBadge = `
        <div style="background:rgba(0, 174, 239, 0.16);border:1px solid rgba(0, 174, 239, 0.4);color:#56CCF2;font-size:0.75rem;font-weight:700;padding:6px 12px;border-radius:8px;display:inline-flex;align-items:center;gap:6px;margin-bottom:12px;">
          <i data-lucide="check-circle" style="width:14px;height:14px;"></i>
          ENVIADO AUTOMÁTICAMENTE A GARMIN CONNECT
        </div>`;
    }

    let totalSeconds = 0;
    let stepsHtml = "";
    if (workout.phases && workout.phases.length > 0) {
      stepsHtml = '<div class="stride-steps-card">';
      workout.phases.forEach(p => {
        totalSeconds += Number(p.duration_seconds || 0);
        const m = Math.floor(p.duration_seconds / 60);
        const s = p.duration_seconds % 60;
        const isWork = p.type === "WORK" || /interval|tempo|serie|fartlek|velocidad|ritmo/i.test(p.name || "");
        stepsHtml += `
          <div class="stride-step-row">
            <span class="stride-step-bar ${isWork ? 'work' : ''}"></span>
            <div style="flex:1; min-width:0;">
              <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
                <strong style="font-size:0.9rem; color:var(--on-surface);">${p.name}</strong>
                ${isWork ? `<span class="stride-step-repeat-pill">CALIDAD / ZONA</span>` : ""}
              </div>
              <span class="body-xs">${p.type === "WARMUP" ? "Calentamiento suave" : p.type === "COOLDOWN" ? "Vuelta a la calma" : "Bloque principal Runna"}</span>
            </div>
            <strong class="tabular-num" style="font-size:0.88rem; color:var(--on-surface);">${m}:${String(s).padStart(2,"0")}</strong>
          </div>`;
      });
      stepsHtml += "</div>";
    }

    const totalMins = Math.max(1, Math.round(totalSeconds / 60));
    const estKm = (totalMins * 0.18).toFixed(1);

    elWorkoutContent.innerHTML = `
      <div class="stride-workout-detail-hero">
        <div style="display:flex; justify-content:space-between; align-items:center;">
          <span style="font-size:0.72rem; font-weight:700; letter-spacing:0.06em; color:rgba(255,255,255,0.72); display:inline-flex; align-items:center; gap:6px;">
            <span class="stride-dot-orange"></span> CARRERA RUNNA · HOY
          </span>
          ${watchBadge ? '<span style="font-size:0.7rem; color:#4ADE80; font-weight:700;">✓ Garmin</span>' : ''}
        </div>
        <div style="display:flex; align-items:baseline; gap:6px;">
          <span class="tabular-num" style="font-size:2.6rem; font-weight:800; line-height:1; letter-spacing:-0.04em;">${estKm}</span>
          <span style="font-size:1rem; font-weight:500; color:rgba(255,255,255,0.68);">km est.</span>
        </div>
        <div class="stride-detail-pills">
          <span class="stride-detail-pill tabular-num">${totalMins} min</span>
          <span class="stride-detail-pill">${workout.phases ? workout.phases.length : 0} fases</span>
          <span class="stride-detail-pill">Garmin FIT</span>
        </div>
        <svg viewBox="0 0 340 36" preserveAspectRatio="none" style="width:100%; height:32px;">
          <path d="M0 28 L45 28 C55 28 58 8 68 8 L120 8 C130 8 132 28 142 28 C152 28 154 8 164 8 L216 8 C226 8 228 28 238 28 C248 28 250 8 260 8 L295 8 C305 8 308 28 318 28 L340 28"
                fill="none" stroke="#FF5500" stroke-width="2.4" stroke-linecap="round"/>
        </svg>
      </div>
      <h3 class="stride-section-title" style="margin-top:6px;">Pasos del entrenamiento</h3>
      ${stepsHtml}`;

    elWorkoutActions.innerHTML = `
      <button id="btn-empezar-carrera" class="btn btn-primary stride-btn-dark guided-action-btn carrera">
        <i data-lucide="play" style="width: 18px; height: 18px;"></i>
        Comenzar Carrera (Runna)
      </button>
      <button id="btn-send-garmin-carrera" data-garmin-write-btn="true" class="btn btn-ghost" style="border-radius:9999px; font-weight: 700;${isGarminReadonlyActive() ? ' opacity:0.55; cursor:not-allowed;' : ''}" ${isGarminReadonlyActive() ? 'disabled aria-disabled="true" title="Garmin está en modo solo lectura. No se pueden enviar entrenamientos"' : ''} onclick="sendWorkoutToGarminWatch()">
        <i data-lucide="watch" style="width: 18px; height: 18px;"></i>
        ${workout.enviado_al_reloj ? '✅ Enviado a Garmin Connect' : '⌚ Enviar a Garmin Connect'}
      </button>
      <button id="btn-volver" class="btn btn-ghost" style="border-radius:9999px;">
        Atrás
      </button>
    `;

    const btnSyncWatch = document.getElementById("btn-sync-watch");
    if (btnSyncWatch) btnSyncWatch.addEventListener("click", sincronizarAppleWatch);
    document.getElementById("btn-empezar-carrera").addEventListener("click", startGuidedSession);
    document.getElementById("btn-volver").addEventListener("click", mostrarPantallaSeleccion);
  }

  lucide.createIcons();
}

// ============================================================
// WORKOUT GENERATION AND ACTIONS
// ============================================================
async function iniciarGeneracionEntrenamiento(tipo, modoRescate = false) {
  const loadingMsg = modoRescate ? "Preparando algo suave para ti..." : "La IA está diseñando tu entrenamiento...";
  showLoading(true, loadingMsg);
  try {
    const res = await aaronfitAuthFetch("/generar-entrenamiento", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tipo: tipo, modo_rescate: modoRescate })
    });
    if (res.ok) {
      let workout = await res.json();
      
      // If Yoga, enrich poses with vector graphics from alexcumplido/yoga-api
      if (tipo === "Yoga") {
        try {
          const yogaRes = await aaronfitAuthFetch("/api/yoga-poses");
          if (yogaRes.ok) {
            const yogaData = await yogaRes.json();
            const posesList = yogaData.poses || [];
            if (workout.ejercicios && posesList.length > 0) {
              workout.ejercicios.forEach(ex => {
                const exNameLower = ex.nombre.toLowerCase();
                const matchedPose = posesList.find(p => 
                  (p.english_name && exNameLower.includes(p.english_name.toLowerCase())) || 
                  (p.sanskrit_name && exNameLower.includes(p.sanskrit_name.toLowerCase())) ||
                  (p.sanskrit_name_adapted && exNameLower.includes(p.sanskrit_name_adapted.toLowerCase()))
                );
                if (matchedPose) {
                  ex.gif_url = matchedPose.url_svg || matchedPose.url_png;
                  ex.equipment = "Esterilla / Yoga";
                  ex.target_muscle = matchedPose.translation_name || "Alineación";
                  ex.tips = matchedPose.pose_benefits || "";
                }
              });
            }
          }
        } catch (yogaErr) {
          console.error("Error enriching yoga poses:", yogaErr);
        }
      }

      state.currentWorkout = workout;
      localStorage.setItem("cached_workout", JSON.stringify(state.currentWorkout));
      localStorage.setItem("cached_workout_date", new Date().toDateString());
      renderWorkout(state.currentWorkout);
    } else {
      if (modoRescate) {
        showError("Incluso la app está cansada hoy. ¡Tómate el día libre sin culpa!");
      } else {
        showError("No pudimos generar el entrenamiento de la IA.");
      }
    }

  } catch (err) {
    console.error("Generar entreno error:", err);
    if (modoRescate) {
      showError("Incluso la app está cansada hoy. ¡Tómate el día libre sin culpa!");
    } else {
      showError("Error de conexión al generar entrenamiento.");
    }
  } finally {
    showLoading(false);
  }
}

async function sincronizarAppleWatch() {
  const workout = state.currentWorkout;
  if (!workout || !workout.phases) return;
  
  showLoading(true, "Sincronizando con Apple Watch...");
  try {
    const res = await aaronfitAuthFetch("/sincronizar-carrera", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ phases: workout.phases })
    });
    if (res.ok) {
      const data = await res.json();
      alert(data.msg);
      // Mark as synchronized
      workout.enviado_al_reloj = true;
      localStorage.setItem("cached_workout", JSON.stringify(workout));
      renderWorkout(workout);
    } else {
      alert("Error de red al sincronizar con Watchletic.");
    }
  } catch (err) {
    console.error("Sync error:", err);
    alert("Error de conexión al sincronizar.");
  } finally {
    showLoading(false);
  }
}

function registrarDescansoHoy() {
  handleRest();
}

// ============================================================
// REST DAY
// ============================================================
async function handleRest() {
  showLoading(true);
  hideSuccessBanner();
  try {
    // Clear today's cache on rest so tomorrow is a fresh choice
    localStorage.removeItem("cached_workout");
    localStorage.removeItem("cached_workout_date");
    localStorage.removeItem("cached_recommendation");
    localStorage.removeItem("cached_recommendation_date");

    const res = await aaronfitAuthFetch("/webhook-iphone", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tipo: "Descanso", completado: true })
    });
    if (res.ok) {
      const data = await res.json();
      state.db = data.db;
      updateStatsBanner();
      showSuccessBanner(false);
      
      // Reload recommendation for the next day
      await initApp();
    } else {
      showError("No pudimos registrar tu descanso.");
    }
  } catch (err) {
    showError("Error de conexión.");
  } finally {
    showLoading(false);
  }
}


// ============================================================
// GUIDED SESSION — START (STRAVA & RUNNA INTEGRATION)
// ============================================================
let stravaState = {
  sessionVolume: 0,
  currentWeight: 40,
  currentReps: 12,
  workedMuscles: new Set()
};

let _runnaNeedleInterval = null;

function speakRunnaCoach(text) {
  if (_audioMuted) return;
  if (!("speechSynthesis" in window)) return;
  try {
    window.speechSynthesis.cancel();
    const u = new SpeechSynthesisUtterance(text);
    u.lang = "es-ES";
    u.rate = 1.05;
    u.pitch = 1.0;
    const voices = window.speechSynthesis.getVoices();
    const esV = voices.find(v => v.lang.startsWith("es"));
    if (esV) u.voice = esV;
    window.speechSynthesis.speak(u);
  } catch (e) {}

  const bubble = document.getElementById("runna-coach-speech");
  if (bubble) bubble.textContent = `"${text}"`;
}

const MUSCLE_MAP = {
  cuadriceps: ["sentadilla", "squat", "prensa", "zancada", "lunge", "extension", "pierna"],
  gluteos: ["sentadilla", "squat", "gluteo", "hip thrust", "puente", "zancada", "lunge", "peso muerto", "deadlift"],
  isquiotibiales: ["peso muerto", "deadlift", "femoral", "curl femoral", "isquio", "buenos dias"],
  pectoral: ["press banca", "bench press", "flexiones", "push up", "aperturas", "pecho"],
  espalda: ["remo", "row", "dominadas", "pull up", "dorsal", "jalon"],
  hombros: ["press militar", "overhead", "militar", "elevaciones", "deltoid", "hombro"],
  biceps: ["curl", "biceps", "dominadas supinas"],
  triceps: ["fondos", "dips", "press frances", "triceps", "extension triceps"],
  core: ["plancha", "plank", "abdominales", "crunch", "rueda", "pallof", "core"],
  gemelos: ["gemelos", "pantorrilla", "elevacion talon"],
  trapecio: ["encogimientos", "remo al cuello", "peso muerto"]
};

function identifyExerciseMuscles(name) {
  const n = (name || "").toLowerCase();
  const active = [];
  for (const [m, keys] of Object.entries(MUSCLE_MAP)) {
    if (keys.some(k => n.includes(k))) active.push(m);
  }
  return active.length > 0 ? active : ["cuadriceps", "core"];
}

function updateStravaHeatmap(exerciseName) {
  const active = identifyExerciseMuscles(exerciseName);
  active.forEach(m => stravaState.workedMuscles.add(m));

  document.querySelectorAll(".muscle-poly").forEach(el => {
    el.classList.remove("active-target", "secondary-target");
  });

  active.forEach((m, idx) => {
    document.querySelectorAll(`.muscle-poly[data-muscle="${m}"]`).forEach(el => {
      el.classList.add(idx === 0 ? "active-target" : "secondary-target");
    });
  });

  const txt = document.getElementById("strava-active-muscles-text");
  if (txt) {
    txt.textContent = active.map(m => m.charAt(0).toUpperCase() + m.slice(1)).join(", ");
  }
  const hm = document.querySelector(".strava-body-heatmap");
  if (hm && window.AaronCharts && typeof window.AaronCharts.animateMuscles === "function") {
    window.AaronCharts.animateMuscles(hm);
  }
}

function adjustWeight(delta) {
  stravaState.currentWeight = Math.max(0, Math.round((stravaState.currentWeight + delta) * 10) / 10);
  const input = document.getElementById("strava-weight-input");
  if (input) input.value = stravaState.currentWeight;
}

function adjustReps(delta) {
  stravaState.currentReps = Math.max(1, stravaState.currentReps + delta);
  const input = document.getElementById("strava-reps-input");
  if (input) input.value = stravaState.currentReps;
}

function onWeightChange(val) {
  stravaState.currentWeight = Math.max(0, parseFloat(val) || 0);
}

function onRepsChange(val) {
  stravaState.currentReps = Math.max(1, parseInt(val, 10) || 1);
}

function adjustRestTimer(deltaSeconds) {
  if (guided.timerRemaining !== undefined) {
    guided.timerRemaining = Math.max(5, guided.timerRemaining + deltaSeconds);
    guided.timerTotal = Math.max(guided.timerTotal, guided.timerRemaining);
    updateTimerUI(guided.timerRemaining, guided.timerTotal);
    playBeep(750, 0.08);
  }
}

function getPhasePaceTarget(phase) {
  const type = (phase.type || "").toUpperCase();
  const name = (phase.name || "").toLowerCase();
  if (type === "WARMUP" || name.includes("calentam")) return "5:30 - 5:50 /km";
  if (type === "COOLDOWN" || name.includes("enfria") || name.includes("calma")) return "5:50 - 6:20 /km";
  if (name.includes("recup") || name.includes("descanso") || type === "REST") return "6:00 - 6:30 /km";
  if (name.includes("tempo") || name.includes("ritmo")) return "4:35 - 4:45 /km";
  if (name.includes("sprint") || name.includes("intervalo") || name.includes("serie")) return "4:10 - 4:25 /km";
  return "4:30 - 4:45 /km";
}

function renderRunnaTimeline() {
  const container = document.getElementById("runna-timeline-steps");
  if (!container) return;
  container.innerHTML = "";

  guided.exercises.forEach((phase, idx) => {
    const chip = document.createElement("div");
    chip.className = `runna-step-chip ${idx === guided.exIndex ? "active" : ""} ${idx < guided.exIndex ? "completed" : ""}`;
    const durationMin = Math.round((phase.duration_seconds || 300) / 60);
    const targetPace = getPhasePaceTarget(phase);

    chip.innerHTML = `
      <span class="runna-step-chip-name">${idx + 1}. ${phase.name || "Bloque"}</span>
      <span class="runna-step-chip-target">${targetPace || (durationMin + " min")}</span>
    `;
    container.appendChild(chip);
  });

  const stepBadge = document.getElementById("runna-step-badge");
  if (stepBadge) {
    stepBadge.textContent = `Fase ${guided.exIndex + 1} de ${guided.exercises.length}`;
  }

  const activeChip = container.querySelector(".runna-step-chip.active");
  if (activeChip) {
    activeChip.scrollIntoView({ behavior: "smooth", inline: "center", block: "nearest" });
  }
}

function updateRunnaRunningDisplay(phase) {
  const targetPaceStr = getPhasePaceTarget(phase);
  const targetPaceEl = document.getElementById("runna-target-pace-val");
  if (targetPaceEl) targetPaceEl.textContent = targetPaceStr.replace("/km", "").trim();

  const avatarEl = document.getElementById("runna-avatar-canvas");
  const cadenceBadge = document.getElementById("runna-cadence-badge");
  const isSprint = targetPaceStr.includes("4:10") || targetPaceStr.includes("4:25");
  const isWarmup = targetPaceStr.includes("5:30") || targetPaceStr.includes("6:00");

  if (avatarEl) {
    avatarEl.className = isSprint ? "runna-runner-motion cadence-sprint"
      : isWarmup ? "runna-runner-motion cadence-warmup"
      : "runna-runner-motion cadence-jog";
  }

  if (cadenceBadge) {
    cadenceBadge.textContent = isSprint ? "⚡ Cadencia: ~182 ppm"
      : isWarmup ? "🌱 Cadencia: ~160 ppm"
      : "🏃 Cadencia: ~174 ppm";
  }

  const hrEl = document.getElementById("runna-hud-hr");
  if (hrEl) {
    hrEl.textContent = isSprint ? "Z4 Umbral" : isWarmup ? "Z1-Z2 Aeróbica" : "Z3 Tempo";
    hrEl.style.color = isSprint ? "#FF1744" : isWarmup ? "#2979FF" : "#00E676";
  }

  if (_runnaNeedleInterval) clearInterval(_runnaNeedleInterval);
  const needle = document.getElementById("runna-pace-indicator");
  _runnaNeedleInterval = setInterval(() => {
    if (needle && guided.phase === "running") {
      const jitter = 48 + Math.sin(Date.now() / 600) * 4;
      needle.style.left = `${jitter}%`;
    }
  }, 300);

  const coachPrompt = isSprint
    ? `Comenzando intervalo. Objetivo: ritmo ${targetPaceStr}. ¡Aumenta la zancada!`
    : isWarmup
    ? `Fase de ${phase.name || "calentamiento"}. Ritmo suave ${targetPaceStr}. Respira con calma.`
    : `Bloque de carrera. Mantén el ritmo en ${targetPaceStr}.`;
  speakRunnaCoach(coachPrompt);
}

function startGuidedSession() {
  const workout = state.currentWorkout;
  if (!workout) return;

  guided.tipo       = workout.tipo_sesion;
  guided.exercises  = (workout.tipo_sesion === "Fuerza" || workout.tipo_sesion === "Yoga") ? workout.ejercicios : workout.phases;
  guided.exIndex    = 0;
  guided.setIndex   = 0;
  guided.totalSeries= 0;
  guided.startTime  = new Date();
  guided.selectedFeedback = null;
  guided.paused     = false;

  stravaState.sessionVolume = 0;
  stravaState.workedMuscles.clear();

  clearTimer();
  elGuidedFeedbackBtns.forEach(b => b.classList.remove("active"));
  elBtnGuardarSesion.setAttribute("disabled", "true");

  // Reset progress bar colour
  if (guided.tipo === "Carrera") {
    elGuidedProgressFill.className = "guided-progress-fill carrera";
  } else if (guided.tipo === "Yoga") {
    elGuidedProgressFill.className = "guided-progress-fill yoga";
  } else {
    elGuidedProgressFill.className = "guided-progress-fill";
  }

  elGuidedOverlay.style.display = "flex";
  lucide.createIcons();

  unlockAudio();
  playGoSound();

  if (guided.tipo === "Fuerza" || guided.tipo === "Yoga") {
    showFuerzaExercise();
  } else {
    showCarreraPhase();
  }

}

let _stravaFrameInterval = null;
let _stravaRigRaf = null;
let _guidedPhotoUrl = "";
let _guidedShowPhoto = false;

function _stopStravaFrameAnim() {
  if (_stravaFrameInterval) {
    clearInterval(_stravaFrameInterval);
    _stravaFrameInterval = null;
  }
}

function stopStravaMotionRig() {
  if (_stravaRigRaf) {
    cancelAnimationFrame(_stravaRigRaf);
    _stravaRigRaf = null;
  }
}

function startStravaMotionRig(animClass) {
  stopStravaMotionRig();
  const svg = document.getElementById("strava-motion-svg");
  if (!svg) return;

  const setL = (id, x1, y1, x2, y2) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.setAttribute("x1", x1);
    el.setAttribute("y1", y1);
    el.setAttribute("x2", x2);
    el.setAttribute("y2", y2);
  };
  const setC = (id, cx, cy, r) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.setAttribute("cx", cx);
    el.setAttribute("cy", cy);
    if (r !== undefined) el.setAttribute("r", r);
  };

  const tempoEl = document.getElementById("guided-tempo-text");
  const mode = (animClass || "anim-squat").replace("anim-", "");

  function frame(ts) {
    // 3.2s full rep cycle: smooth eccentric -> pause -> concentric
    const t = (ts % 3200) / 3200;
    const p = 0.5 - 0.5 * Math.cos(t * Math.PI * 2); // 0 -> 1 -> 0

    if (tempoEl && !_guidedShowPhoto) {
      if (t < 0.42) tempoEl.textContent = "⬇️ BAJADA CONTROLADA (3s)";
      else if (t < 0.58) tempoEl.textContent = "🔥 CONTRACCIÓN MÁXIMA (1s)";
      else tempoEl.textContent = "⬆️ EMPUJE EXPLOSIVO (1s)";
    }

    if (mode === "squat") {
      const hipY = 95 + p * 36;
      const kneeX = 124 + p * 22;
      const kneeY = 128 + p * 8;
      const torsoLean = p * 12;
      setC("rig-shadow", 120, 162, 30 + p * 10);
      setC("rig-muscle-glow", 120, hipY + 8, 22 + p * 10);
      setL("rig-torso", 120 - torsoLean * 0.4, hipY, 120 + torsoLean, hipY - 43);
      setC("rig-head", 120 + torsoLean + 2, hipY - 58);
      // Legs
      setL("rig-thigh-b", 120 - torsoLean * 0.4, hipY, kneeX - 10, kneeY);
      setL("rig-calf-b", kneeX - 10, kneeY, 108, 158);
      setL("rig-thigh-f", 120 - torsoLean * 0.4, hipY, kneeX + 6, kneeY);
      setL("rig-calf-f", kneeX + 6, kneeY, 126, 158);
      // Arms holding 5kg dumbbells
      const shX = 120 + torsoLean, shY = hipY - 38;
      const handX = shX + 18 + p * 18, handY = shY + 26 - p * 18;
      setL("rig-uarm-b", shX, shY, shX + 8, shY + 18);
      setL("rig-farm-b", shX + 8, shY + 18, handX - 8, handY);
      setC("rig-db-b", handX - 8, handY);
      setL("rig-uarm-f", shX, shY, shX + 10, shY + 20);
      setL("rig-farm-f", shX + 10, shY + 20, handX, handY);
      setC("rig-db-f", handX, handY);
    } else if (mode === "lunge") {
      const hipY = 95 + p * 28;
      setC("rig-shadow", 120, 162, 38);
      setC("rig-muscle-glow", 126, hipY + 12, 22 + p * 10);
      setL("rig-torso", 120, hipY, 122, hipY - 43);
      setC("rig-head", 122, hipY - 58);
      // Split legs
      setL("rig-thigh-b", 120, hipY, 92, 126 + p * 20);
      setL("rig-calf-b", 92, 126 + p * 20, 74, 158);
      setL("rig-thigh-f", 120, hipY, 152, 122 + p * 8);
      setL("rig-calf-f", 152, 122 + p * 8, 154, 158);
      // Arms at sides with 5kg dumbbells
      setL("rig-uarm-b", 122, hipY - 38, 108, hipY - 14);
      setL("rig-farm-b", 108, hipY - 14, 106, hipY + 6);
      setC("rig-db-b", 106, hipY + 6);
      setL("rig-uarm-f", 122, hipY - 38, 134, hipY - 14);
      setL("rig-farm-f", 134, hipY - 14, 136, hipY + 6);
      setC("rig-db-f", 136, hipY + 6);
    } else if (mode === "press") {
      // Overhead / shoulder press with 5kg dumbbells
      setC("rig-shadow", 120, 162, 28);
      setC("rig-muscle-glow", 120, 56, 20 + p * 12);
      setL("rig-torso", 120, 98, 120, 54);
      setC("rig-head", 120, 36);
      setL("rig-thigh-b", 120, 98, 110, 128);
      setL("rig-calf-b", 110, 128, 108, 158);
      setL("rig-thigh-f", 120, 98, 130, 128);
      setL("rig-calf-f", 130, 128, 132, 158);
      const elbowY = 62 - p * 26;
      const handY = 42 - p * 28;
      setL("rig-uarm-b", 120, 58, 94, elbowY);
      setL("rig-farm-b", 94, elbowY, 98, handY);
      setC("rig-db-b", 98, handY);
      setL("rig-uarm-f", 120, 58, 146, elbowY);
      setL("rig-farm-f", 146, elbowY, 142, handY);
      setC("rig-db-f", 142, handY);
    } else if (mode === "row") {
      // Bent-over row / hinge with 5kg dumbbells
      setC("rig-shadow", 120, 162, 34);
      setC("rig-muscle-glow", 126, 72, 20 + p * 10);
      setL("rig-torso", 104, 100, 144, 68);
      setC("rig-head", 156, 56);
      setL("rig-thigh-b", 104, 100, 98, 130);
      setL("rig-calf-b", 98, 130, 96, 158);
      setL("rig-thigh-f", 104, 100, 116, 130);
      setL("rig-calf-f", 116, 130, 114, 158);
      const pullY = 122 - p * 44;
      setL("rig-uarm-b", 140, 72, 136 - p * 16, pullY - 12);
      setL("rig-farm-b", 136 - p * 16, pullY - 12, 138, pullY);
      setC("rig-db-b", 138, pullY);
      setL("rig-uarm-f", 144, 72, 140 - p * 16, pullY - 12);
      setL("rig-farm-f", 140 - p * 16, pullY - 12, 146, pullY);
      setC("rig-db-f", 146, pullY);
    } else {
      // Plank / Core isometric hold with breathing pulse
      const breath = Math.sin(ts / 450) * 2.5;
      setC("rig-shadow", 120, 162, 65);
      setC("rig-muscle-glow", 120, 128 + breath, 22 + Math.abs(breath) * 2);
      setL("rig-torso", 76, 132 + breath, 154, 122 + breath);
      setC("rig-head", 172, 116 + breath);
      setL("rig-thigh-b", 76, 132 + breath, 52, 146);
      setL("rig-calf-b", 52, 146, 38, 158);
      setL("rig-thigh-f", 76, 132 + breath, 54, 148);
      setL("rig-calf-f", 54, 148, 40, 158);
      setL("rig-uarm-b", 150, 124 + breath, 154, 144);
      setL("rig-farm-b", 154, 144, 168, 156);
      setC("rig-db-b", 168, 156, 3);
      setL("rig-uarm-f", 154, 124 + breath, 158, 144);
      setL("rig-farm-f", 158, 144, 174, 156);
      setC("rig-db-f", 174, 156, 3);
    }

    _stravaRigRaf = requestAnimationFrame(frame);
  }
  _stravaRigRaf = requestAnimationFrame(frame);
}

function toggleGuidedMediaMode() {
  _guidedShowPhoto = !_guidedShowPhoto;
  const canvasEl = document.getElementById("guided-biomechanics-canvas");
  const imgEl = document.getElementById("guided-exercise-img");
  const btn = document.getElementById("btn-toggle-ex-photo");

  if (_guidedShowPhoto && _guidedPhotoUrl && imgEl) {
    stopStravaMotionRig();
    if (canvasEl) canvasEl.style.display = "none";
    imgEl.src = _guidedPhotoUrl;
    imgEl.style.display = "block";
    if (btn) btn.textContent = "🏃 Ver Muñeco";
  } else {
    _guidedShowPhoto = false;
    if (imgEl) imgEl.style.display = "none";
    if (canvasEl) canvasEl.style.display = "flex";
    if (btn) btn.textContent = "📷 Ver Foto";
    const animClass = canvasEl?.dataset?.anim || "anim-squat";
    startStravaMotionRig(animClass);
  }
}

function closeGuided() {
  clearTimer();
  _stopStravaFrameAnim();
  stopStravaMotionRig();
  if (_runnaNeedleInterval) {
    clearInterval(_runnaNeedleInterval);
    _runnaNeedleInterval = null;
  }
  if (window.speechSynthesis) window.speechSynthesis.cancel();
  elGuidedOverlay.style.display = "none";
}

// ============================================================
// FUERZA — exercise display & progression (STRAVA STRENGTH)
// ============================================================
function showFuerzaExercise() {
  const ex = guided.exercises[guided.exIndex];
  guided.phase = "working";

  updateProgress();
  setPhaseLabel("EJERCICIO", "working");

  // Show Strength container, hide Running container
  const strengthCont = document.getElementById("guided-strength-container");
  const runningCont  = document.getElementById("guided-running-container");
  const restCtrls    = document.getElementById("strava-rest-quick-ctrls");
  if (strengthCont) strengthCont.style.display = "flex";
  if (runningCont)  runningCont.style.display  = "none";
  if (restCtrls)    restCtrls.style.display    = "none";

  // Update Assisted Video Demo & Tempo Cues
  updateGuidedVideo(ex.nombre, ex.descripcion);

  elGuidedExName.textContent = ex.nombre;
  elGuidedExName.style.animation = "none";
  requestAnimationFrame(() => elGuidedExName.style.animation = "");

  // Parse suggested reps or default
  const parsedReps = parseInt((ex.repeticiones || "").replace(/\D/g, ""), 10) || 12;
  stravaState.currentReps = parsedReps;

  const repsInput = document.getElementById("strava-reps-input");
  if (repsInput) repsInput.value = stravaState.currentReps;

  const weightInput = document.getElementById("strava-weight-input");
  if (weightInput) weightInput.value = stravaState.currentWeight;

  const setBadge = document.getElementById("guided-set-counter-badge");
  if (setBadge) setBadge.textContent = `Serie ${guided.setIndex + 1} de ${ex.series}`;

  const volumeChip = document.getElementById("strava-total-volume-chip");
  if (volumeChip) volumeChip.textContent = `${stravaState.sessionVolume} kg movidos`;

  // Update Strava Muscular Heatmap
  updateStravaHeatmap(ex.nombre);

  elGuidedSetCurrent.textContent = guided.setIndex + 1;
  elGuidedSetTotal.textContent   = ex.series;
  elGuidedReps.textContent       = ex.repeticiones;

  // Show or hide description tip
  let descEl = document.getElementById("guided-ex-desc");
  if (ex.descripcion) {
    if (!descEl) {
      descEl = document.createElement("div");
      descEl.id = "guided-ex-desc";
      descEl.className = "guided-ex-desc";
      elGuidedReps.insertAdjacentElement("afterend", descEl);
    }
    descEl.textContent = ex.descripcion;
    descEl.style.display = "block";
  } else if (descEl) {
    descEl.style.display = "none";
  }

  show(elGuidedSetCounter);
  show(elGuidedReps);

  const workSeconds = getDurationFromReps(ex.repeticiones);
  const isYoga = guided.tipo === "Yoga";

  if (workSeconds) {
    show(elGuidedTimerWrap);
    elGuidedTimerArc.className = isYoga ? "guided-timer-arc yoga" : "guided-timer-arc";
    updateTimerUI(workSeconds, workSeconds);

    elGuidedActionsFuerza.innerHTML = `
      <button id="btn-start-work-fuerza" class="btn btn-primary guided-action-btn ${isYoga ? 'yoga' : ''}" style="${isYoga ? '' : 'background: linear-gradient(135deg, #FC5200 0%, #FF7A00 100%); border:none;'}">
        <i data-lucide="play" style="width:22px;height:22px;"></i>
        ${isYoga ? 'Mantener Postura' : 'Iniciar Serie'} (${ex.repeticiones})
      </button>
      <button id="btn-skip-exercise" class="btn btn-ghost" style="font-size:0.9rem; padding:12px;">
        <i data-lucide="skip-forward" style="width:18px;height:18px;"></i>
        ${isYoga ? 'Saltar Postura' : 'Saltar ejercicio'}
      </button>
    `;
    lucide.createIcons();

    document.getElementById("btn-start-work-fuerza").addEventListener("click", () => {
      elGuidedActionsFuerza.innerHTML = `
        <button id="btn-skip-work-timer" class="btn btn-primary guided-action-btn ${isYoga ? 'yoga' : ''}" style="${isYoga ? 'background: #A78BFA !important; box-shadow: 0 8px 30px rgba(167, 139, 250, 0.3) !important; color:#0e0e10 !important;' : 'background: #FC5200 !important; box-shadow: 0 8px 30px rgba(252, 82, 0, 0.35) !important;'}">
          <i data-lucide="skip-forward" style="width:22px;height:22px;"></i>
          ${isYoga ? 'Siguiente Asana' : `Completar Serie (${stravaState.currentWeight}kg × ${stravaState.currentReps})`}
        </button>
      `;
      lucide.createIcons();
      document.getElementById("btn-skip-work-timer").addEventListener("click", () => {
        clearTimer();
        onSerieDone();
      });

      startCountdown(workSeconds, () => {
        onSerieDone();
      });
    });

    document.getElementById("btn-skip-exercise").addEventListener("click", onSkipExercise);
  } else {
    hide(elGuidedTimerWrap);
    elGuidedActionsFuerza.innerHTML = `
      <button id="btn-serie-done" class="btn btn-primary guided-action-btn ${isYoga ? 'yoga' : ''}" style="${isYoga ? '' : 'background: linear-gradient(135deg, #FC5200 0%, #FF7A00 100%); border:none; box-shadow: 0 4px 18px rgba(252,82,0,0.35);'}">
        <i data-lucide="check" style="width:22px;height:22px;"></i>
        ${isYoga ? 'Postura completada' : `Completar Serie (${stravaState.currentWeight}kg × ${stravaState.currentReps})`}
      </button>
      <button id="btn-skip-exercise" class="btn btn-ghost" style="font-size:0.9rem; padding:12px;">
        <i data-lucide="skip-forward" style="width:18px;height:18px;"></i>
        ${isYoga ? 'Saltar Postura' : 'Saltar ejercicio'}
      </button>
    `;
    lucide.createIcons();

    document.getElementById("btn-serie-done").addEventListener("click", onSerieDone);
    document.getElementById("btn-skip-exercise").addEventListener("click", onSkipExercise);
  }

  showActions("fuerza");
}

function onSerieDone() {
  guided.totalSeries++;
  
  // Calculate Strava Volume (kg * reps)
  const setVolume = Math.round(stravaState.currentWeight * stravaState.currentReps);
  stravaState.sessionVolume += setVolume;

  const volumeChip = document.getElementById("strava-total-volume-chip");
  if (volumeChip) volumeChip.textContent = `${stravaState.sessionVolume} kg movidos`;

  playSetCompleteSound();
  const ex = guided.exercises[guided.exIndex];

  if (guided.setIndex + 1 < ex.series) {
    // More sets → rest
    guided.setIndex++;
    startRest();
  } else {
    // All sets done → next exercise
    guided.setIndex = 0;
    guided.exIndex++;
    if (guided.exIndex < guided.exercises.length) {
      showFuerzaExercise();
    } else {
      showDone();
    }
  }
}

function onSkipExercise() {
  clearTimer();
  playSkipSound();
  guided.setIndex = 0;
  guided.exIndex++;
  if (guided.exIndex < guided.exercises.length) {
    showFuerzaExercise();
  } else {
    showDone();
  }
}

// ============================================================
// REST TIMER (STRAVA REST CONTROLS)
// ============================================================
function startRest() {
  guided.phase = "resting";
  const isYoga = guided.tipo === "Yoga";
  setPhaseLabel(isYoga ? "TRANSICIÓN" : "DESCANSO", "resting");
  updateProgress();

  hide(elGuidedSetCounter);
  hide(elGuidedReps);
  elGuidedExName.textContent = isYoga ? "Cambio de Postura" : "Descansa";

  // Show quick rest +/-15s buttons
  const restCtrls = document.getElementById("strava-rest-quick-ctrls");
  if (restCtrls) restCtrls.style.display = "flex";

  showActions("rest");
  show(elGuidedTimerWrap);
  elGuidedTimerArc.className = isYoga ? "guided-timer-arc yoga" : "guided-timer-arc";

  const duration = isYoga ? 10 : REST_DURATION;

  startCountdown(duration, () => {
    // Auto-advance after rest with sound ping
    playGoSound();
    showFuerzaExercise();
  });
}


function onSkipRest() {
  clearTimer();
  playSkipSound();
  showFuerzaExercise();
}

// ============================================================
// CARRERA — phase display & progression (RUNNA RUNNING)
// ============================================================
function showCarreraPhase() {
  if (guided.exIndex >= guided.exercises.length) { showDone(); return; }

  const phase = guided.exercises[guided.exIndex];
  guided.phase = "running";
  guided.paused = false;

  updateProgress();

  // Show Running container, hide Strength container
  const strengthCont = document.getElementById("guided-strength-container");
  const runningCont  = document.getElementById("guided-running-container");
  const restCtrls    = document.getElementById("strava-rest-quick-ctrls");
  if (strengthCont) strengthCont.style.display = "none";
  if (runningCont)  runningCont.style.display  = "flex";
  if (restCtrls)    restCtrls.style.display    = "none";

  const typeLabel = phase.type === "WARMUP" ? "CALENTAMIENTO"
    : phase.type === "COOLDOWN" ? "ENFRIAMIENTO"
    : "INTERVALO RUNNA";
  setPhaseLabel(typeLabel, "running");

  elGuidedExName.textContent = phase.name;
  elGuidedExName.style.animation = "none";
  requestAnimationFrame(() => elGuidedExName.style.animation = "");

  hide(elGuidedSetCounter);
  hide(elGuidedReps);
  show(elGuidedTimerWrap);
  elGuidedTimerArc.className = "guided-timer-arc carrera-arc";

  // Update Runna timeline and display
  renderRunnaTimeline();
  updateRunnaRunningDisplay(phase);

  updatePauseBtn(false);
  showActions("carrera");

  startCountdown(phase.duration_seconds, () => {
    guided.exIndex++;
    showCarreraPhase();
  });
}

function onPauseCarrera() {
  if (!guided.paused) {
    pauseTimer();
    guided.paused = true;
    updatePauseBtn(true);
    speakRunnaCoach("Sesión pausada. Tómate un respiro.");
  } else {
    resumeTimer();
    guided.paused = false;
    updatePauseBtn(false);
    speakRunnaCoach("Reanudando. ¡A por ello!");
  }
}

function updatePauseBtn(isPaused) {
  elBtnPauseCarrera.innerHTML = isPaused
    ? `<i data-lucide="play" style="width:18px;height:18px;"></i> Continuar`
    : `<i data-lucide="pause" style="width:18px;height:18px;"></i> Pausar Intervalo`;
  lucide.createIcons();
}

// ============================================================
// DONE SCREEN (STRAVA & RUNNA SUMMARY)
// ============================================================
function showDone() {
  clearTimer();
  guided.phase = "done";
  playWorkoutCompleteSound();

  if (_runnaNeedleInterval) {
    clearInterval(_runnaNeedleInterval);
    _runnaNeedleInterval = null;
  }

  setPhaseLabel("¡COMPLETADO!", "done");
  updateProgress(true);

  const elapsed = Math.round((new Date() - guided.startTime) / 1000);
  const mins    = Math.floor(elapsed / 60);

  const strengthCont = document.getElementById("guided-strength-container");
  const runningCont  = document.getElementById("guided-running-container");
  const restCtrls    = document.getElementById("strava-rest-quick-ctrls");
  if (strengthCont) strengthCont.style.display = "none";
  if (runningCont)  runningCont.style.display  = "none";
  if (restCtrls)    restCtrls.style.display    = "none";

  elGuidedExName.style.display = "none";
  hide(elGuidedSetCounter);
  hide(elGuidedReps);
  hide(elGuidedTimerWrap);

  const workedMusclesList = Array.from(stravaState.workedMuscles)
    .map(m => m.charAt(0).toUpperCase() + m.slice(1))
    .join(", ");

  // Build done content inside main
  const mainEl = document.querySelector(".guided-main");
  mainEl.innerHTML = `
    <div class="guided-done-emoji">${guided.tipo === "Fuerza" ? "🏋️‍♂️" : "🏃"}</div>
    <div class="guided-done-title" style="margin-bottom: 4px;">¡Sesión completada!</div>
    <div style="margin-bottom: 16px;">
      <span class="label-caps" style="color: ${guided.tipo === "Fuerza" ? "#FC5200" : "#00E676"}; font-size: 0.8rem; font-weight: 800;">
        ${guided.tipo === "Fuerza" ? "STRAVA STRENGTH SUMMARY" : "RUNNA COACHING SUMMARY"}
      </span>
    </div>

    <div class="guided-done-stats">
      <div class="guided-done-stat">
        <div class="guided-done-stat-value">${mins} min</div>
        <div class="guided-done-stat-label">Duración</div>
      </div>
      ${guided.tipo === "Fuerza" ? `
      <div class="guided-done-stat">
        <div class="guided-done-stat-value" style="color: #FC5200;">${stravaState.sessionVolume} kg</div>
        <div class="guided-done-stat-label">Volumen Total</div>
      </div>
      <div class="guided-done-stat">
        <div class="guided-done-stat-value">${guided.totalSeries}</div>
        <div class="guided-done-stat-label">Series</div>
      </div>` : `
      <div class="guided-done-stat">
        <div class="guided-done-stat-value" style="color: #00E676;">${guided.exercises.length}</div>
        <div class="guided-done-stat-label">Intervalos</div>
      </div>
      <div class="guided-done-stat">
        <div class="guided-done-stat-value">100%</div>
        <div class="guided-done-stat-label">En Ritmo</div>
      </div>`}
    </div>

    ${guided.tipo === "Fuerza" && workedMusclesList ? `
      <div style="background: rgba(252,82,0,0.1); border: 1px solid rgba(252,82,0,0.3); border-radius: var(--rounded-md); padding: 10px 14px; margin-top: 14px; max-width: 340px; text-align: center;">
        <span class="label-caps" style="color: #FC5200; font-size: 0.72rem;">MÚSCULOS ENTRENADOS:</span>
        <div class="body-sm" style="color: var(--on-surface); font-weight: 700; margin-top: 4px;">${workedMusclesList}</div>
      </div>
    ` : ""}
  `;

  if (guided.tipo === "Carrera") {
    speakRunnaCoach("¡Excelente entrenamiento! Has completado todas las fases con éxito.");
  }

  showActions("done");
  lucide.createIcons();
}

// ============================================================
// SAVE SESSION → backend → Intervals.icu
// ============================================================
async function onGuardarSesion() {
  elBtnGuardarSesion.setAttribute("disabled", "true");
  elBtnGuardarSesion.textContent = "Guardando…";

  const elapsed = Math.round((new Date() - guided.startTime) / 1000);

  const payload = {
    tipo:                   guided.tipo,
    duracion_segundos:      elapsed,
    esfuerzo_subjetivo:     guided.selectedFeedback,
    series_completadas:     (guided.tipo === "Fuerza" || guided.tipo === "Yoga") ? guided.totalSeries : null,
    ejercicios_completados: (guided.tipo === "Fuerza" || guided.tipo === "Yoga") ? guided.exercises.length : null,

    distancia_km:           null,
    calorias:               null,
    frecuencia_cardiaca_media: null
  };

  // Note: HR and calories come from Apple Watch → Apple Health → Intervals.icu
  // We only register what we actually know: duration, type, effort, series count


  try {
    const res = await aaronfitAuthFetch("/registrar-actividad", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });

    if (res.ok) {
      const data = await res.json();
      state.db = data.db;
      closeGuided();
      updateStatsBanner();
      showSuccessBanner(true, data.registrado_en_intervals);
      
      // Clear today's cache as the session is completed successfully
      localStorage.removeItem("cached_workout");
      localStorage.removeItem("cached_workout_date");
      localStorage.removeItem("cached_recommendation");
      localStorage.removeItem("cached_recommendation_date");

      showLoading(true);
      await initApp();
      showLoading(false);

    } else {
      elBtnGuardarSesion.textContent = "Error. Reintentar";
      elBtnGuardarSesion.removeAttribute("disabled");
    }
  } catch (err) {
    console.error("Save error:", err);
    elBtnGuardarSesion.textContent = "Error. Reintentar";
    elBtnGuardarSesion.removeAttribute("disabled");
  }
}

// ============================================================
// COUNTDOWN TIMER
// ============================================================
let _pausedRemaining = 0;

function startCountdown(seconds, onDone) {
  clearTimer();
  guided.timerTotal     = seconds;
  guided.timerRemaining = seconds;
  _pausedRemaining = 0;

  updateTimerUI(seconds, seconds);

  guided.timerInterval = setInterval(() => {
    guided.timerRemaining--;
    updateTimerUI(guided.timerRemaining, guided.timerTotal);

    // Update Runna HUD if in running phase
    if (guided.phase === "running") {
      const hudTime = document.getElementById("runna-hud-time");
      if (hudTime) {
        const m = Math.floor(guided.timerRemaining / 60);
        const s = guided.timerRemaining % 60;
        hudTime.textContent = `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
      }

      const hudDist = document.getElementById("runna-hud-dist");
      if (hudDist) {
        const elapsedSecs = guided.timerTotal - guided.timerRemaining;
        // Assume avg ~4:45/km = 285s/km -> ~0.0035 km/s
        const estDist = (elapsedSecs / 285).toFixed(2);
        hudDist.textContent = `${estDist} km`;
      }

      // Coaching triggers
      if (guided.timerTotal > 30 && guided.timerRemaining === Math.floor(guided.timerTotal / 2)) {
        speakRunnaCoach("Mitad de fase completada. ¡Mantén esa zancada!");
      } else if (guided.timerRemaining === 10 && guided.timerTotal >= 20) {
        speakRunnaCoach("10 segundos. ¡Fuerza hasta el final!");
      }
    }
    
    // Play warning count down sound on 3, 2, 1 seconds left
    if (guided.timerRemaining >= 1 && guided.timerRemaining <= 3) {
      playBeep(600, 0.12);
    } else if (guided.timerRemaining === 0) {
      // Deeper beep indicating start/end
      playBeep(900, 0.25);
    }

    if (guided.timerRemaining <= 0) {
      clearTimer();
      onDone();
    }
  }, 1000);
}

function pauseTimer() {
  _pausedRemaining = guided.timerRemaining;
  clearTimer();
}

function resumeTimer() {
  guided.timerRemaining = _pausedRemaining;
  updateTimerUI(_pausedRemaining, guided.timerTotal);
  guided.timerInterval = setInterval(() => {
    guided.timerRemaining--;
    updateTimerUI(guided.timerRemaining, guided.timerTotal);

    if (guided.phase === "running") {
      const hudTime = document.getElementById("runna-hud-time");
      if (hudTime) {
        const m = Math.floor(guided.timerRemaining / 60);
        const s = guided.timerRemaining % 60;
        hudTime.textContent = `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
      }
    }

    // Play warning count down sound on 3, 2, 1 seconds left
    if (guided.timerRemaining >= 1 && guided.timerRemaining <= 3) {
      playBeep(600, 0.12);
    } else if (guided.timerRemaining === 0) {
      playBeep(900, 0.25);
    }

    if (guided.timerRemaining <= 0) {
      clearTimer();
      guided.exIndex++;
      showCarreraPhase();
    }
  }, 1000);
}

function clearTimer() {
  if (guided.timerInterval) {
    clearInterval(guided.timerInterval);
    guided.timerInterval = null;
  }
}

function updateTimerUI(remaining, total) {
  const m = Math.floor(remaining / 60);
  const s = remaining % 60;
  elGuidedTimerDisplay.textContent = `${m > 0 ? m + ":" : ""}${String(s).padStart(m > 0 ? 2 : 1, "0")}`;

  // SVG arc
  const ratio  = total > 0 ? remaining / total : 0;
  const offset = CIRCUMFERENCE * (1 - ratio);
  elGuidedTimerArc.style.strokeDashoffset = offset;
}

// ============================================================
// HELPERS — audio synthesize & time parsing (Web Audio API)
// ============================================================
let _audioCtx = null;
let _audioMuted = false;

function getAudioCtx() {
  if (_audioMuted) return null;
  if (!_audioCtx) {
    const AudioContextClass = window.AudioContext || window.webkitAudioContext;
    if (AudioContextClass) {
      _audioCtx = new AudioContextClass();
    }
  }
  if (_audioCtx && _audioCtx.state === "suspended") {
    _audioCtx.resume();
  }
  return _audioCtx;
}

function unlockAudio() {
  const ctx = getAudioCtx();
  if (ctx && ctx.state === "suspended") {
    ctx.resume();
  }
}

function toggleAudioMute() {
  _audioMuted = !_audioMuted;
  const iconEl = document.getElementById("guided-audio-icon");
  if (iconEl) {
    iconEl.setAttribute("data-lucide", _audioMuted ? "volume-x" : "volume-2");
    iconEl.style.color = _audioMuted ? "var(--text-muted)" : "var(--primary)";
    if (window.lucide) lucide.createIcons();
  }
  showSuccessBanner(_audioMuted ? "🔇 Avisos sonoros desactivados" : "🔊 Avisos sonoros activados");
}

function playBeep(frequency = 800, duration = 0.12, type = "sine", volume = 0.15) {
  try {
    const ctx = getAudioCtx();
    if (!ctx) return;
    const now = ctx.currentTime;
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    
    osc.type = type;
    osc.frequency.setValueAtTime(frequency, now);
    gain.gain.setValueAtTime(volume, now);
    gain.gain.exponentialRampToValueAtTime(0.001, now + duration);
    
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start(now);
    osc.stop(now + duration);
  } catch (e) {}
}

function playSetCompleteSound() {
  try {
    const ctx = getAudioCtx();
    if (!ctx) return;
    const now = ctx.currentTime;
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = "sine";
    osc.frequency.setValueAtTime(587.33, now); // D5
    osc.frequency.exponentialRampToValueAtTime(880, now + 0.15); // A5
    gain.gain.setValueAtTime(0.3, now);
    gain.gain.exponentialRampToValueAtTime(0.001, now + 0.35);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start(now);
    osc.stop(now + 0.35);
  } catch (e) {}
}

function playGoSound() {
  try {
    const ctx = getAudioCtx();
    if (!ctx) return;
    const now = ctx.currentTime;
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = "triangle";
    osc.frequency.setValueAtTime(880, now); // A5
    osc.frequency.exponentialRampToValueAtTime(1318.51, now + 0.2); // E6
    gain.gain.setValueAtTime(0.35, now);
    gain.gain.exponentialRampToValueAtTime(0.001, now + 0.4);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start(now);
    osc.stop(now + 0.4);
  } catch (e) {}
}

function playSkipSound() {
  try {
    const ctx = getAudioCtx();
    if (!ctx) return;
    const now = ctx.currentTime;
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = "sine";
    osc.frequency.setValueAtTime(600, now);
    osc.frequency.exponentialRampToValueAtTime(300, now + 0.15);
    gain.gain.setValueAtTime(0.2, now);
    gain.gain.exponentialRampToValueAtTime(0.001, now + 0.18);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start(now);
    osc.stop(now + 0.18);
  } catch (e) {}
}

function playWorkoutCompleteSound() {
  try {
    const ctx = getAudioCtx();
    if (!ctx) return;
    const now = ctx.currentTime;
    const notes = [523.25, 659.25, 783.99, 1046.50]; // C5, E5, G5, C6 Major chord
    notes.forEach((freq, i) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "triangle";
      osc.frequency.setValueAtTime(freq, now + i * 0.1);
      gain.gain.setValueAtTime(0.3, now + i * 0.1);
      gain.gain.exponentialRampToValueAtTime(0.001, now + i * 0.1 + 0.6);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + i * 0.1);
      osc.stop(now + i * 0.1 + 0.6);
    });
  } catch (e) {}
}

function getDurationFromReps(repsStr) {
  if (!repsStr) return null;
  const clean = repsStr.toLowerCase();

  // Match minutes: e.g. "3 min" or "2 min" or "1 min por lado"
  if (clean.includes("min") || clean.includes("minuto") || clean.includes("minute")) {
    const match = clean.match(/\d+/);
    if (match) {
      return parseInt(match[0], 10) * 60;
    }
  }

  // Match seconds
  if (clean.includes("seg") || clean.includes("segundos") || clean.includes(" sec") || clean.includes("second") || (clean.endsWith("s") && !clean.includes("reps") && !clean.includes("series"))) {
    const match = clean.match(/\d+/);
    if (match) {
      return parseInt(match[0], 10);
    }
  }
  return null;
}


// ============================================================
// HELPERS — show/hide action panels
// ============================================================
function showActions(panel) {
  hide(elGuidedActionsFuerza);
  hide(elGuidedActionsRest);
  hide(elGuidedActionsCarrera);
  hide(elGuidedActionsDone);

  if (panel === "fuerza")   show(elGuidedActionsFuerza,  "flex");
  if (panel === "rest")     show(elGuidedActionsRest,    "flex");
  if (panel === "carrera")  show(elGuidedActionsCarrera, "flex");
  if (panel === "done")     show(elGuidedActionsDone,    "flex");
}

function show(el, display = "block") { if (el) el.style.display = display; }
function hide(el)                    { if (el) el.style.display = "none"; }

function setPhaseLabel(text, cls) {
  elGuidedPhaseLabel.textContent  = text;
  elGuidedPhaseLabel.className    = `guided-phase-label ${cls}`;
}

function updateProgress(forceComplete = false) {
  const total   = guided.exercises.length;
  const current = forceComplete ? total : guided.exIndex;
  const pct     = total > 0 ? (current / total) * 100 : 0;
  elGuidedProgressFill.style.width = `${pct}%`;

  const label = forceComplete
    ? `${total}/${total}`
    : `${Math.min(guided.exIndex + 1, total)}/${total}`;
  elGuidedCounter.textContent = label;
}

// ============================================================
// SUCCESS BANNER
// ============================================================
let _successBannerTimer = null;

function showSuccessBanner(completado, synced = false) {
  if (!elSuccessBanner || !elSuccessText) return;
  elSuccessBanner.style.display = "flex";
  if (typeof completado === "string") {
    elSuccessText.textContent = completado;
  } else if (completado) {
    const syncMsg = synced ? " Registrado en Garmin/DB ✅" : "";
    elSuccessText.innerHTML = `💪 <strong>¡Sesión guardada!</strong>${syncMsg} Tu próxima rutina está lista.`;
  } else {
    elSuccessText.innerHTML = `🧘 <strong>Día de descanso registrado.</strong> Sin culpas. Tu entrenamiento te espera mañana.`;
  }
  if (_successBannerTimer) clearTimeout(_successBannerTimer);
  _successBannerTimer = setTimeout(hideSuccessBanner, 5000);
}

function hideSuccessBanner() { elSuccessBanner.style.display = "none"; }

// ============================================================
// STRAVA TRAINING TAB (#tab-training)
// ============================================================
function _buildWorkoutFromPlannedDay(d) {
  const isFuerza = d.tipo === "Fuerza";
  const franja = d.franja || "s1";
  return {
    local_session_id: d.local_session_id || `aaronfit:weekly:${d.fecha}:${franja}`,
    franja,
    tipo_sesion: isFuerza ? "Fuerza" : (d.tipo === "Ciclismo" ? "Ciclismo" : "Carrera"),
    fecha: d.fecha,
    titulo: d.titulo,
    explicacion_tipo: d.detalle || d.titulo,
    mensaje_adaptacion: `${d.dia} (${d.fecha}) • ${d.zona_objetivo || ""}`,
    nota_coach: d.detalle || "",
    ejercicios: d.ejercicios || [],
    phases: d.phases || []
  };
}

let _selectedHomeWeekIdx = null;

function toggleHomeWeekDay(idx) {
  const panel = document.getElementById("stride-week-day-panel");
  if (!panel || !_latestWeeklyPlan || !_latestWeeklyPlan.dias || !_latestWeeklyPlan.dias[idx]) return;

  _selectedHomeWeekIdx = _selectedHomeWeekIdx === idx ? null : idx;
  document.querySelectorAll("#stride-week-strip .stride-day-col").forEach((el, i) => {
    el.classList.toggle("is-selected", i === _selectedHomeWeekIdx);
  });

  if (_selectedHomeWeekIdx === null) {
    panel.style.display = "none";
    return;
  }

  const d = _latestWeeklyPlan.dias[idx];
  const isRest = d.tipo === "Descanso";
  const distInfo = d.distancia_km > 0 ? `${d.distancia_km} km` : (d.duracion_min > 0 ? `${d.duracion_min} min` : "Descanso");

  let preview = "";
  if (Array.isArray(d.phases) && d.phases.length > 0) {
    preview = d.phases.map(p => `${p.name} (${Math.max(1, Math.round((p.duration_seconds || 0) / 60))}')`).join(" → ");
  } else if (Array.isArray(d.ejercicios) && d.ejercicios.length > 0) {
    preview = d.ejercicios.map(ex => `${ex.nombre} ${ex.series}×${ex.repeticiones}`).join(" · ");
  }

  panel.style.display = "flex";
  panel.innerHTML = `
    <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:8px;">
      <div>
        <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
          <strong style="font-size:0.86rem; color:var(--primary-text);">${d.dia}${d.es_hoy ? " • HOY" : ""}</strong>
          <span class="body-xs tabular-num">${d.fecha}</span>
          <span class="pill-tag">${d.tipo}</span>
          ${d.completado ? `<span class="pill-tag" style="background:rgba(21,128,61,0.12); color:#15803D;">✓ Completado</span>` : d.garmin_scheduled ? `<span class="pill-tag" style="background:rgba(21,128,61,0.10); color:#15803D;">📅 Garmin</span>` : ""}
        </div>
        <div style="font-weight:800; font-size:1rem; color:var(--on-surface); margin-top:4px;">${d.titulo}</div>
        <div class="body-xs" style="margin-top:2px;">${distInfo}${d.zona_objetivo ? ` • ${d.zona_objetivo}` : ""} — ${d.detalle}</div>
      </div>
      <button type="button" class="strava-chip-btn" style="padding:4px 9px; font-size:0.74rem;" onclick="toggleHomeWeekDay(${idx})" aria-label="Cerrar">✕</button>
    </div>
    ${preview ? `<div class="body-xs" style="padding:7px 10px; background:#F4F4F6; border-radius:10px; color:var(--text-primary);">${preview}</div>` : ""}
    ${!isRest ? `
      <div style="display:flex; gap:8px; flex-wrap:wrap;">
        <button type="button" class="btn btn-primary" style="padding:8px 14px; font-size:0.82rem;" onclick="startPlannedWorkout(${idx})">Ver desglose / Iniciar</button>
        <button type="button" data-garmin-write-btn="true" class="btn btn-ghost" style="padding:8px 12px; font-size:0.82rem;${isGarminReadonlyActive() ? ' opacity:0.55; cursor:not-allowed;' : ''}" ${isGarminReadonlyActive() ? 'disabled aria-disabled="true" title="Garmin está en modo solo lectura. No se pueden enviar entrenamientos"' : ''} onclick="sendPlannedDayToGarmin(${idx})">⌚ Enviar a Garmin</button>
      </div>
    ` : ""}
  `;
}

function renderTrainingTab(plan) {
  if (!plan) return;
  _latestWeeklyPlan = plan;

  const weekRange = document.getElementById("training-week-range");
  if (weekRange && plan.semana_inicio && plan.semana_fin) {
    const comp = plan.weekly_compliance;
    weekRange.textContent = comp
      ? `${plan.semana_inicio} – ${plan.semana_fin} • ${comp.overall_pct}% (${comp.status_label})`
      : `${plan.semana_inicio} – ${plan.semana_fin}`;
  }

  const goals = plan.goals || {};
  const prog = plan.week_progress || {};
  const gRun = Number(goals.goal_run_km ?? plan.objetivo_km_carrera ?? 20);
  const gElev = Number(goals.goal_elevation_gain_m ?? plan.elevation_gain_target_m ?? 0);
  const gBike = Number(goals.goal_bike_km ?? 35);
  const gStr = Number(goals.goal_strength_sessions ?? 2);
  const pRun = Number(prog.run_km || 0);
  const pElev = Number(prog.elev_gain_m || 0);
  const pBike = Number(prog.bike_km || 0);
  const pStr = Number(prog.strength_sessions || 0);

  const setBar = (lblId, barId, txt, pct) => {
    const l = document.getElementById(lblId);
    const b = document.getElementById(barId);
    if (l) l.textContent = txt;
    if (b) b.style.width = `${Math.min(100, Math.max(0, Math.round(pct)))}%`;
  };
  const runBarLabel = gElev > 0
    ? `${pRun.toFixed(1)} / ${gRun} km · D+ ${Math.round(pElev)} / ${Math.round(gElev)} m`
    : `${pRun.toFixed(1)} / ${gRun} km`;
  setBar("goal-run-progress-label", "goal-run-bar", runBarLabel, gRun > 0 ? (pRun / gRun) * 100 : 0);
  setBar("goal-bike-progress-label", "goal-bike-bar", `${pBike.toFixed(1)} / ${gBike} km`, gBike > 0 ? (pBike / gBike) * 100 : 0);
  setBar("goal-strength-progress-label", "goal-strength-bar", `${pStr} / ${gStr} ses`, gStr > 0 ? (pStr / gStr) * 100 : 0);
  if (window.AaronCharts) {
    const goalsCardEl = document.getElementById("training-goals-card");
    if (goalsCardEl) window.AaronCharts.animate(goalsCardEl);
  }

  // Populate Stride 10 · Progress, history & profile cards in Objetivos Semanales
  const elTotKm = document.getElementById("goals-total-km");
  const elTgtKm = document.getElementById("goals-target-km");
  const elOverallBadge = document.getElementById("goals-overall-badge");
  const elHeroRun = document.getElementById("goals-hero-run");
  const elHeroBike = document.getElementById("goals-hero-bike");
  const elHeroStr = document.getElementById("goals-hero-str");
  const elAvgPace = document.getElementById("goals-avg-pace");
  const elCompPct = document.getElementById("goals-compliance-pct");
  const compPct = plan.weekly_compliance ? Number(plan.weekly_compliance.overall_pct || 0) : 0;

  if (elTotKm) elTotKm.textContent = (pRun + pBike).toFixed(1);
  if (elTgtKm) elTgtKm.textContent = `/ ${(gRun + gBike).toFixed(0)} km obj.`;
  if (elOverallBadge) elOverallBadge.textContent = `${compPct}%`;
  if (elHeroRun) elHeroRun.textContent = `${pRun.toFixed(1)} km`;
  if (elHeroBike) elHeroBike.textContent = `${pBike.toFixed(1)} km`;
  if (elHeroStr) elHeroStr.textContent = `${pStr} ses`;
  if (elAvgPace) elAvgPace.textContent = (plan.metrics && plan.metrics.ritmo_medio_garmin) ? plan.metrics.ritmo_medio_garmin : "—";
  if (elCompPct) elCompPct.textContent = `${compPct}%`;

  const elWeeklySpark = document.getElementById("goals-weekly-spark-svg");
  if (elWeeklySpark && Array.isArray(plan.dias) && plan.dias.length > 0) {
    const dayVals = plan.dias.map(d => Number(d.distancia_km || (d.duracion_min ? d.duracion_min * 0.15 : 0)));
    const maxD = Math.max(...dayVals, 0);
    if (maxD <= 0) {
      elWeeklySpark.innerHTML = `<div class="body-xs" style="color:rgba(255,255,255,0.65); padding-top:10px;">Sin volumen planificado esta semana.</div>`;
    } else {
      const bars = plan.dias.map((d, i) => {
        const v = dayVals[i];
        const h = Math.max(4, Math.round((v / maxD) * 34));
        const x = 6 + i * 45;
        const y = 40 - h;
        const fill = d.completado ? "#EE5A2B" : "rgba(255,255,255,0.28)";
        return `<rect x="${x}" y="${y}" width="32" height="${h}" rx="4" fill="${fill}"><title>${d.dia}: ${d.distancia_km || 0} km</title></rect>`;
      }).join("");
      elWeeklySpark.innerHTML = `<svg viewBox="0 0 320 44" preserveAspectRatio="none" style="width:100%; height:44px;">${bars}</svg>`;
      if (window.AaronCharts) window.AaronCharts.animate(elWeeklySpark);
    }
  }

  const planType = plan.plan_type || goals.plan_type || "mantenimiento";
  const planLabels = {
    mantenimiento: "BASE / MANTENIMIENTO",
    ciclismo: "GRAN FONDO BICI",
    "10k": "PLAN 10K",
    "21k": "MEDIA MARATÓN (21K)",
    "42k": "MARATÓN (42K)",
    "10k_mtn": "10K MONTAÑA / TRAIL",
    "21k_mtn": "21K MONTAÑA / TRAIL",
    "25k_mtn": "25K MONTAÑA / TRAIL"
  };
  const rmWeeks = (plan.roadmap && Array.isArray(plan.roadmap.weeks)) ? plan.roadmap.weeks : [];
  if (typeof window._roadmapPreviewIdx !== "number" || window._roadmapPreviewIdx < 0 || window._roadmapPreviewIdx >= rmWeeks.length) {
    window._roadmapPreviewIdx = 0;
  }
  const previewWeek = rmWeeks[window._roadmapPreviewIdx] || null;
  const calEl = document.getElementById("training-weekly-calendar");
  if (calEl && window._roadmapPreviewIdx > 0 && previewWeek) {
    const elevTxt = previewWeek.target_elev_m ? ` · +${previewWeek.target_elev_m} m D+` : "";
    const longTxt = previewWeek.phase === "carrera"
      ? `Carrera ${previewWeek.race_km || previewWeek.target_km} km`
      : `Tirada larga ${Number(previewWeek.target_long_km || 0).toFixed(1).replace(".", ",")} km`;
    calEl.innerHTML = `
      <div class="stride-card" style="padding:20px; display:flex; flex-direction:column; gap:12px;">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap;">
          <span class="stride-eyebrow">${String(previewWeek.phase_label || previewWeek.phase || "").toUpperCase()}</span>
          <button type="button" class="stride-chip" style="cursor:pointer;" onclick="stepRoadmapWeekPreview(-${window._roadmapPreviewIdx})">Volver a semana actual</button>
        </div>
        <div style="display:flex; justify-content:space-between; align-items:baseline; gap:12px;">
          <strong style="font-size:24px; font-weight:300; color:var(--stride-ink);" class="tabular-num">${Number(previewWeek.target_km || 0).toFixed(1).replace(".", ",")} <span class="stride-unit">km</span></strong>
          <span class="body-xs tabular-num" style="color:var(--stride-ink-secondary);">${previewWeek.sessions_count || "—"} salidas${elevTxt}</span>
        </div>
        <div class="body-xs" style="color:var(--stride-ink-secondary);">${longTxt} · ${previewWeek.note || "Carga"}</div>
      </div>`;
  }
  const badge = document.getElementById("training-plan-badge");
  if (badge) {
    if (previewWeek && rmWeeks.length > 0) {
      const phRaw = String(previewWeek.phase_label || previewWeek.phase || plan.phase_label || plan.phase || "BASE").toUpperCase();
      badge.textContent = `SEMANA ${previewWeek.week_num || (window._roadmapPreviewIdx + 1)} DE ${rmWeeks.length} · ${phRaw}`;
    } else {
      badge.textContent = planLabels[planType] || "BASE / MANTENIMIENTO";
    }
  }
  const hdrRange = document.getElementById("training-week-header-range");
  if (hdrRange) {
    const sIso = (previewWeek && previewWeek.semana_inicio) || plan.semana_inicio;
    const eIso = (previewWeek && previewWeek.semana_fin) || plan.semana_fin;
    hdrRange.textContent = _formatWeekDateRangeES(sIso, eIso) || "Plan Semanal";
  }
  const prevBtn = document.getElementById("stride-week-prev-btn");
  const nextBtn = document.getElementById("stride-week-next-btn");
  if (prevBtn) prevBtn.disabled = window._roadmapPreviewIdx <= 0;
  if (nextBtn) nextBtn.disabled = rmWeeks.length <= 1 || window._roadmapPreviewIdx >= rmWeeks.length - 1;

  populateUnifiedGoalForm(plan.goal_config || {
    discipline: planType,
    race_name: plan.carrera_objetivo?.nombre || "",
    race_date: plan.carrera_objetivo?.fecha || "",
    elevation_gain_m: plan.carrera_objetivo?.elevation_gain_m ?? null,
    elevation_loss_m: plan.carrera_objetivo?.elevation_loss_m ?? null,
    goal_bike_km: gBike,
    goal_strength_sessions: gStr
  });

  const warnBox = document.getElementById("plan-warnings-banner");
  if (warnBox) {
    warnBox.innerHTML = "";
    const warns = Array.isArray(plan.warnings) ? plan.warnings : [];
    const overlapAlerts = Array.isArray(plan.overlap_alerts) ? plan.overlap_alerts : [];
    const isCriticalWarn = (txt) => /hueco sin confirmar|lesión|molestia|médico|sincronización de garmin|insuficiente|viabilidad|difiere más de un 40/i.test(String(txt || ""));
    const criticalWarns = warns.filter(isCriticalWarn);
    const infoWarns = warns.filter(w => !isCriticalWarn(w));

    if (warns.length > 0 || overlapAlerts.length > 0) {
      warnBox.style.display = "flex";
      overlapAlerts.forEach((oText) => {
        const div = document.createElement("div");
        div.className = "body-xs";
        div.style.padding = "10px 12px";
        div.style.borderRadius = "12px";
        div.style.background = "var(--stitch-info-soft, #EFF6FF)";
        div.style.border = "1px solid rgba(0, 102, 179, 0.25)";
        div.style.color = "var(--stitch-info, #0066B3)";
        div.style.fontWeight = "600";
        div.textContent = `🔄 ${oText}`;
        warnBox.appendChild(div);
      });
      criticalWarns.forEach((wText) => {
        const div = document.createElement("div");
        div.className = "body-xs";
        div.style.padding = "10px 12px";
        div.style.borderRadius = "12px";
        div.style.background = "#FEF2F2";
        div.style.border = "1px solid #FCA5A5";
        div.style.color = "#991B1B";
        div.style.fontWeight = "600";
        div.textContent = `⚠️ ${wText}`;
        warnBox.appendChild(div);
      });
      if (infoWarns.length > 0) {
        const details = document.createElement("details");
        details.className = "stride-info-notes";
        const sum = document.createElement("summary");
        sum.textContent = `Notas del plan (${infoWarns.length})`;
        details.appendChild(sum);
        infoWarns.forEach((wText) => {
          const p = document.createElement("div");
          p.className = "body-xs";
          p.style.marginTop = "6px";
          p.style.color = "var(--stride-ink-secondary)";
          p.textContent = `• ${wText}`;
          details.appendChild(p);
        });
        warnBox.appendChild(details);
      }
    } else {
      warnBox.style.display = "none";
    }
  }

  renderAthleteStateCard(plan);

  const race = plan.carrera_objetivo;
  const raceBanner = document.getElementById("training-race-countdown-banner");
  if (race && race.activo) {
    if (raceBanner && race.fecha) {
      const daysLeft = Math.max(0, Math.ceil((new Date(race.fecha) - new Date()) / 86400000));
      const weeksLeft = Math.max(1, Math.ceil(daysLeft / 7));
      raceBanner.style.display = "flex";
      raceBanner.innerHTML = `
        <span class="stride-stitch-race-kicker">${(race.nombre || "CARRERA OBJETIVO").toUpperCase()} · ${race.distancia_km || 10} KM</span>
        <h2 class="stride-stitch-race-title">Carrera objetivo en ${weeksLeft} ${weeksLeft === 1 ? "semana" : "semanas"}</h2>
        <span class="stride-stitch-race-sub">${(race.fecha || "").slice(0, 10)} · Faltan ${daysLeft} días · Progresión adaptada</span>
      `;
    }
  } else if (raceBanner) {
    raceBanner.style.display = "none";
  }

  const volWrap = document.getElementById("training-volume-chart-wrap");
  if (volWrap) {
    const diasList = Array.isArray(plan.dias) && plan.dias.length > 0 ? plan.dias : [];
    if (diasList.length === 0) {
      volWrap.style.display = "none";
    } else {
      const W = 350, H = 96, padT = 14, padB = 10;
      const plotH = H - padT - padB;
      let cumPlan = 0;
      const pts = diasList.map((d, i) => {
        cumPlan += Number(d.distancia_km || (d.duracion_min ? d.duracion_min * 0.12 : 0));
        return { d, i, cum: cumPlan };
      });
      const maxVal = Math.max(gRun, cumPlan, pRun, 10);
      const todayIdx = Math.max(0, pts.findIndex(p => p.d.es_hoy));
      const splitIdx = todayIdx >= 0 ? todayIdx : Math.floor(pts.length / 2);

      const coords = pts.map((p, i) => {
        const x = (i / Math.max(1, pts.length - 1)) * W;
        const y = padT + plotH - (p.cum / maxVal) * plotH;
        return { x, y, ...p };
      });

      const doneCoords = coords.slice(0, splitIdx + 1);
      const futCoords = coords.slice(splitIdx);
      const doneLine = doneCoords.map((c, i) => `${i === 0 ? "M" : "L"}${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ");
      const doneArea = doneCoords.length > 0
        ? `${doneLine} L${doneCoords[doneCoords.length - 1].x.toFixed(1)},${H} L0,${H} Z`
        : "";
      const futLine = futCoords.map((c, i) => `${i === 0 ? "M" : "L"}${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ");
      const futArea = futCoords.length > 1
        ? `${futLine} L${W},${H} L${futCoords[0].x.toFixed(1)},${H} Z`
        : "";

      const nowPt = coords[splitIdx] || coords[0];
      const nowLeftPct = Math.min(82, Math.max(18, (nowPt.x / W) * 100));

      volWrap.style.display = "block";
      volWrap.innerHTML = `
        <div class="stride-volume-header-pills">
          <span class="stride-volume-now-pill-inline">Hoy · ${pRun.toFixed(1)} km</span>
          <span class="stride-volume-target-lbl tabular-num">Obj. ${gRun.toFixed(0)} km</span>
        </div>
        <div class="stride-volume-chart-box">
          <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="width:100%; height:100%; display:block;">
            <defs>
              <pattern id="stride-diag-stripe" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
                <line x1="0" y1="0" x2="0" y2="8" stroke="#E7E5E4" stroke-width="3"></line>
              </pattern>
            </defs>
            ${doneArea ? `<path d="${doneArea}" fill="#171716"></path>` : ""}
            ${futArea ? `<path d="${futArea}" fill="url(#stride-diag-stripe)"></path>` : ""}
            ${doneLine ? `<path d="${doneLine}" fill="none" stroke="#171716" stroke-width="2" vector-effect="non-scaling-stroke"></path>` : ""}
            ${futLine ? `<path d="${futLine}" fill="none" stroke="#A8A29E" stroke-dasharray="3 3" stroke-width="1.5" vector-effect="non-scaling-stroke"></path>` : ""}
          </svg>
          <span class="stride-volume-now-dot" style="left:${nowLeftPct.toFixed(1)}%; top:${((nowPt.y / H) * 100).toFixed(1)}%;"></span>
        </div>
        <div class="stride-volume-days-axis">
          ${diasList.map((d, i) => `<span class="${i === splitIdx ? "is-today" : ""}">${(d.dia || "").slice(0, 1).toUpperCase()}</span>`).join("")}
        </div>
      `;
      if (window.AaronCharts) window.AaronCharts.animate(volWrap);
    }
  }

  if (!calEl || !Array.isArray(plan.dias)) return;
  if (typeof window._roadmapPreviewIdx === "number" && window._roadmapPreviewIdx > 0 && plan.roadmap && Array.isArray(plan.roadmap.weeks) && plan.roadmap.weeks[window._roadmapPreviewIdx]) {
    return;
  }

  const isReadonlyMode = Boolean(plan.garmin_readonly || window._garminReadonlyMode);
  window._garminReadonlyMode = isReadonlyMode;
  syncGarminReadonlyButtons();
  const syncWeekBtn = document.getElementById("btn-sync-week-garmin");
  if (syncWeekBtn) {
    applyGarminReadonlyButtonState(syncWeekBtn, isReadonlyMode);
  }

  const authNotice = isReadonlyMode
    ? `<div style="padding:10px 12px; border-radius:12px; background:#F5F5F4; border:1px solid #ECECEA; display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;">
         <span class="body-xs" style="color:var(--on-surface);"><strong>Modo solo lectura Garmin activo:</strong> Las escrituras en Garmin Connect están bloqueadas por seguridad (<code>AARONFIT_GARMIN_READONLY=1</code>).</span>
       </div>`
    : plan.garmin_write_ready === false
    ? `<div style="padding:10px 12px; border-radius:12px; background:#FFF2EB; border:1px solid rgba(255,85,0,0.28); display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;">
         <span class="body-xs" style="color:var(--on-surface);"><strong>Envío al Reloj:</strong> Tu clave <code>GCDC_</code> de Garmin es solo lectura. Conecta tu <strong>API Key personal de Intervals.icu</strong> en Perfil (1 clic) para enviar tus sesiones al calendario y al reloj.</span>
         <a href="/perfil" class="btn btn-primary" style="padding:6px 12px; font-size:0.76rem; text-decoration:none;" onclick="navigateTo(event, '/perfil', 'tab-profile')">Vincular en Perfil</a>
       </div>`
    : "";

  const totalActiveDays = plan.dias.filter(d => d.tipo !== "Descanso" && !d.cancelado).length;
  const doneDaysCount = plan.dias.filter(d => d.completado && d.tipo !== "Descanso").length;
  const wp = plan.week_progress || {};
  const gObj = plan.goals || {};
  const runDoneKm = Number(wp.run_km || 0);
  const runGoalKm = Number(gObj.goal_run_km || plan.objetivo_km_carrera || 20);
  const bikeDoneKm = Number(wp.bike_km || 0);
  const bikeGoalKm = Number(gObj.goal_bike_km || 35);
  const totDoneKm = Math.round((runDoneKm + bikeDoneKm) * 10) / 10;
  const totGoalKm = Math.max(1, Math.round((runGoalKm + bikeGoalKm) * 10) / 10);
  const fmtComma = (n) => Number(n || 0).toFixed(1).replace(".", ",");
  const activeSessions = plan.dias.filter(d => d.tipo !== "Descanso" && !d.cancelado);
  const segHtml = (activeSessions.length > 0 ? activeSessions : [{ completado: false, es_hoy: false }]).map(d => {
    const cls = d.completado ? "is-done" : (d.es_hoy ? "is-today" : "is-pending");
    return `<span class="stride-seg-chunk ${cls}" title="${d.dia || ""}: ${d.titulo || ""}"></span>`;
  }).join("");
  const weekHeroHtml = `
    <div class="stride-plan-week-summary">
      <div class="stride-plan-seg-bar stride-segmented-bar" role="progressbar" aria-label="Progreso semanal">
        ${segHtml}
      </div>
      <div class="stride-plan-week-summary-head">
        <span class="tabular-num" style="color:var(--stride-ink-secondary); font-size:13px;">${fmtComma(totDoneKm)} de ${fmtComma(totGoalKm)} km · ${doneDaysCount} de ${totalActiveDays} salidas</span>
      </div>
    </div>`;

  calEl.innerHTML = authNotice + weekHeroHtml + plan.dias.map((d, idx) => {
    const isRest = d.tipo === "Descanso";
    const isFuerza = d.tipo === "Fuerza";
    const isBici = d.tipo === "Ciclismo";
    const badgeCls = isFuerza ? "orange" : isBici ? "cyan" : "";
    const isCancelled = !!d.cancelado;
    const hasActions = !isRest;
    const elevTag = Number(d.desnivel_objetivo_m || 0) > 0 ? ` · +${Math.round(d.desnivel_objetivo_m)} m D+` : "";
    const distInfo = d.distancia_km > 0 ? `${d.distancia_km} km${elevTag}` : (d.duracion_min > 0 ? `${d.duracion_min} min${elevTag}` : "Descanso");
    const matchedLabel = Array.isArray(d.garmin_actividades) && d.garmin_actividades.length > 0
      ? `✓ Garmin (${d.garmin_actividades[0]})`
      : "✓ Garmin";
    const dayAbbr = (d.dia || "").slice(0, 3).toUpperCase();
    const dayNum = (d.fecha || "").slice(8, 10) || "—";

    let breakdownPreview = "";
    if (Array.isArray(d.phases) && d.phases.length > 0) {
      breakdownPreview = d.phases.map(p => {
        const mins = Math.max(1, Math.round((p.duration_seconds || 0) / 60));
        return `${p.name} (${mins}')`;
      }).join(" → ");
    } else if (Array.isArray(d.ejercicios) && d.ejercicios.length > 0) {
      breakdownPreview = d.ejercicios.map(ex => `${ex.nombre} ${ex.series}×${ex.repeticiones}`).join(" · ");
    }

    const estadoDia = d.estado_dia || (d.completado ? "completado" : isCancelled ? "cancelado" : "pendiente");
    const isNotDone = estadoDia === "no_realizado";
    const isSubstituted = estadoDia === "sustituido";
    const isExtra = estadoDia === "extra";
    const stateCardCls = estadoDia === "completado"
      ? "state-done"
      : (isSubstituted || isExtra)
        ? "state-other"
        : (isNotDone || isCancelled)
          ? "state-missed"
          : "state-pending";
    const dotCls = estadoDia === "completado"
      ? "is-done"
      : (isSubstituted || isExtra)
        ? "is-other"
        : (isNotDone || isCancelled)
          ? "is-missed"
          : (d.es_hoy && !isCancelled ? "is-today" : (isRest ? "is-rest" : "is-pending"));
    const reales = Array.isArray(d.actividades_reales) ? d.actividades_reales : [];
    const realChipHtml = reales.length > 0 && (isSubstituted || isExtra || d.overlap_message)
      ? `<div style="margin-top:6px; padding:6px 10px; border-radius:10px; background:${isExtra || d.overlap_status === "exceeded" || d.overlap_status === "double_session" ? "var(--stitch-accent-soft)" : d.completado ? "rgba(21,128,61,0.10)" : "var(--stitch-info-soft)"}; color:${isExtra || d.overlap_status === "exceeded" || d.overlap_status === "double_session" ? "var(--stitch-accent-hover)" : d.completado ? "#15803D" : "var(--stitch-info)"}; font-size:0.78rem; font-weight:600;">
           ${d.overlap_message ? `<div>${d.overlap_message}</div>` : ""}
           ${(isSubstituted || isExtra) ? `<div style="margin-top:2px; font-weight:500; opacity:0.9;">Real: ${reales.map(r => `${r.nombre} (${r.tipo}${r.distancia_km > 0 ? ` · ${r.distancia_km} km` : ""}${r.duracion_min > 0 ? ` · ${r.duracion_min} min` : ""})`).join(" + ")}</div>` : ""}
         </div>`
      : "";

    let statusBadgeHtml = `<span class="body-xs tabular-num">${distInfo}${d.zona_objetivo ? ` • ${d.zona_objetivo}` : ""}</span>`;
    if (estadoDia === "completado") {
      statusBadgeHtml = `<span class="stitch-status-badge is-done">✓ Completado</span>`;
    } else if (isSubstituted) {
      statusBadgeHtml = `<span class="stitch-status-badge is-other">Realizado · Otro deporte</span>`;
    } else if (isExtra) {
      statusBadgeHtml = `<span class="stitch-status-badge is-extra">Extra · Fuera de plan</span>`;
    } else if (isNotDone) {
      statusBadgeHtml = `<span class="stitch-status-badge is-missed">No realizado · 0 carga</span>`;
    } else if (isCancelled) {
      statusBadgeHtml = `<span class="stitch-status-badge is-missed">Cancelado</span>`;
    } else if (d.garmin_scheduled) {
      statusBadgeHtml = `<span class="stitch-status-badge is-pending">Pendiente · 📅 Garmin</span>`;
    } else if (!isRest) {
      statusBadgeHtml = `<span class="stitch-status-badge is-pending">Pendiente</span>`;
    }

    const isTodayActive = !!(d.es_hoy && !isCancelled);
    const todayWaveHtml = isTodayActive
      ? `<svg class="stride-plan-today-wave" viewBox="0 0 300 28" preserveAspectRatio="none" aria-hidden="true">
           <defs><linearGradient id="stridePlanWaveGrad" x1="0%" y1="0%" x2="100%" y2="0%"><stop offset="0%" stop-color="#FFA463"/><stop offset="50%" stop-color="#EE5A2B"/><stop offset="100%" stop-color="#C93218"/></linearGradient></defs>
           <path d="M0 24 L26 24 C34 24 38 8 46 8 L88 8 C96 8 100 22 108 22 L126 22 C134 22 138 6 146 6 L192 6 C200 6 204 22 212 22 L234 22 C242 22 246 10 254 10 L274 10 C282 10 286 24 294 24 L300 24" fill="none" stroke="url(#stridePlanWaveGrad)" stroke-width="2.2" stroke-linecap="round"/>
         </svg>`
      : "";

    const checkSvg = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="#FFFFFF" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>`;
    const rightMetricHtml = d.distancia_km > 0
      ? `<span class="stride-plan-right-km tabular-num">${Number(d.distancia_km).toFixed(1).replace(".", ",")} <span class="stride-unit">km</span></span>`
      : (d.duracion_min > 0 ? `<span class="stride-plan-right-km tabular-num">${d.duracion_min} <span class="stride-unit">min</span></span>` : "");
    return `
      <div class="training-day-card ${stateCardCls} ${isTodayActive ? "is-today stride-hero-card" : ""}">
        <div class="stride-day-row-main">
          <div class="stride-day-datecol">
            <span class="stride-day-abbr">${dayAbbr}</span>
            <span class="stride-day-num-col">${dayNum}</span>
          </div>
          <div class="stride-day-nodecol">
            <span class="stride-timeline-dot ${dotCls}">${estadoDia === "completado" ? checkSvg : (isSubstituted || isExtra) ? "~" : isNotDone ? "–" : ""}</span>
          </div>
          <div class="training-day-info" style="${!isRest && !isCancelled ? "cursor:pointer;" : ""}" ${!isRest && !isCancelled ? `onclick="startPlannedWorkout(${idx})"` : ""}>
            <div class="training-day-head">
              <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap; min-width:0;">
                <span class="training-day-title">${d.titulo}</span>
                ${!isTodayActive && !isRest ? `<span class="pill-tag ${badgeCls}">${d.tipo}</span>` : ""}
                ${d.opcional ? `<span class="pill-tag">OPCIONAL</span>` : ""}
              </div>
              <div class="stride-day-rightcol">
                ${rightMetricHtml}
              </div>
            </div>
            <div class="stride-plan-day-sub">${isTodayActive ? statusBadgeHtml : (d.detalle || "")}</div>
            ${todayWaveHtml}
            ${realChipHtml}
            ${breakdownPreview && !isCancelled && !isNotDone && !isTodayActive ? `<div class="stride-plan-breakdown">${breakdownPreview}</div>` : ""}
          </div>
        </div>
        ${hasActions ? `
          <div class="training-day-actions">
            ${isCancelled ? `
              <button type="button" class="btn btn-ghost" style="padding:7px 12px; font-size:0.8rem;" onclick="toggleCancelPlannedDay('${d.fecha}', false)">Reactivar</button>
            ` : isTodayActive ? `
              <button type="button" data-garmin-write-btn="true" class="stride-plan-btn-dark" ${isReadonlyMode ? 'disabled aria-disabled="true" title="Garmin está en modo solo lectura. No se pueden enviar entrenamientos" style="opacity:0.55; cursor:not-allowed;"' : ''} onclick="sendPlannedDayToGarmin(${idx})">⌚ Garmin</button>
              <button type="button" class="stride-plan-btn-white" onclick="startPlannedWorkout(${idx})">▶ Iniciar</button>
            ` : `
              <button type="button" class="stride-plan-btn-chip" onclick="startPlannedWorkout(${idx})">Ver</button>
              <button type="button" data-garmin-write-btn="true" class="stride-plan-btn-chip" ${isReadonlyMode ? 'disabled aria-disabled="true" title="Garmin está en modo solo lectura. No se pueden enviar entrenamientos" style="opacity:0.55; cursor:not-allowed;"' : ''} onclick="sendPlannedDayToGarmin(${idx})">⌚ Garmin</button>
              ${!d.completado && !d.overlap_avoid_duplicate ? `<button type="button" class="stride-plan-btn-chip is-danger" onclick="toggleCancelPlannedDay('${d.fecha}', true)">Cancelar</button>` : ""}
            `}
          </div>
        ` : ""}
      </div>
    `;
  }).join("");
}

function _formatWeekDateRangeES(startIso, endIso) {
  if (!startIso || !endIso) return "";
  const months = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"];
  const parse = (s) => {
    const p = String(s).slice(0, 10).split("-");
    if (p.length !== 3) return null;
    return { d: parseInt(p[2], 10), m: months[parseInt(p[1], 10) - 1] || "" };
  };
  const a = parse(startIso);
  const b = parse(endIso);
  if (!a || !b) return `${startIso} – ${endIso}`;
  return a.m === b.m ? `${a.d} – ${b.d} ${b.m}` : `${a.d} ${a.m} – ${b.d} ${b.m}`;
}

function stepRoadmapWeekPreview(delta) {
  if (!_latestWeeklyPlan) return;
  const wks = (_latestWeeklyPlan.roadmap && Array.isArray(_latestWeeklyPlan.roadmap.weeks)) ? _latestWeeklyPlan.roadmap.weeks : [];
  if (wks.length === 0) return;
  const next = Math.max(0, Math.min(wks.length - 1, (window._roadmapPreviewIdx || 0) + delta));
  window._roadmapPreviewIdx = next;
  renderTrainingTab(_latestWeeklyPlan);
}

function switchTrainingSubView(mode, btnEl) {
  const tab = document.getElementById("tab-training");
  if (!tab) return;
  tab.dataset.planView = mode === "full" ? "full" : "week";
  tab.querySelectorAll(".stride-seg-btn").forEach((b) => {
    b.classList.toggle("active", b.getAttribute("data-plan-view") === tab.dataset.planView);
  });
  if (btnEl) btnEl.classList.add("active");
}

async function confirmProposedThresholdPace(sec) {
  const val = Math.round(Number(sec));
  if (!Number.isFinite(val) || val < 150 || val > 600) return;
  try {
    const res = await aaronfitAuthFetch("/api/settings/threshold-pace", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ threshold_pace_sec: val })
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showSuccessBanner(`⚠️ ${data.detail || "No se pudo confirmar el ritmo umbral."}`);
      return;
    }
    showSuccessBanner(`✓ Ritmo umbral confirmado: ${data.threshold_pace_str || `${val} s/km`}`);
    if (typeof loadWeeklyPlan === "function") loadWeeklyPlan(true);
  } catch (e) {
    showSuccessBanner("⚠️ Error de red confirmando el ritmo umbral.");
  }
}

function renderAthleteStateCard(plan) {
  const box = document.getElementById("plan-athlete-state-card");
  if (!box) return;
  box.innerHTML = "";
  const st = plan && plan.athlete_state;
  if (!st || typeof st !== "object") {
    box.style.display = "none";
    return;
  }
  box.style.display = "block";

  const bv = st.base_volumen || {};
  const fat = st.fatiga || {};
  const thr = st.threshold_pace || {};
  const lvlMap = {
    sin_historial: "Sin historial",
    principiante: "Principiante",
    intermedio: "Intermedio",
    avanzado: "Avanzado"
  };

  const head = document.createElement("div");
  head.style.display = "flex";
  head.style.justifyContent = "space-between";
  head.style.alignItems = "center";
  head.style.flexWrap = "wrap";
  head.style.gap = "8px";
  head.style.marginBottom = "6px";

  const title = document.createElement("strong");
  title.style.fontSize = "0.84rem";
  const tr = plan.transparency || {};
  const faseLbl = tr.fase_label || plan.phase_label || "";
  title.textContent = `Estado de forma: ${lvlMap[st.nivel] || st.nivel || "—"}${faseLbl ? ` · Fase: ${faseLbl}` : ""}`;
  head.appendChild(title);

  const badge = document.createElement("span");
  badge.className = "pill-tag tabular-num";
  badge.textContent = `Confianza: ${(st.nivel_confianza || "baja").toUpperCase()} · Fatiga: ${fat.estado || "baja"}`;
  head.appendChild(badge);
  box.appendChild(head);

  if (tr.cambios_respecto_semana_anterior) {
    const chgEl = document.createElement("div");
    chgEl.className = "body-xs tabular-num";
    chgEl.style.marginBottom = "4px";
    chgEl.style.fontWeight = "600";
    chgEl.style.color = "var(--on-surface)";
    const dPlusSuffix = Number(tr.elevation_gain_target_m || 0) > 0 ? ` · D+ obj: ${Math.round(tr.elevation_gain_target_m)} m` : "";
    const reajSuffix = tr.reajuste_desnivel ? ` · ${tr.reajuste_desnivel}` : "";
    chgEl.textContent = `Objetivo: ${tr.km_objetivo ?? plan.objetivo_km_carrera ?? 0} km/sem${dPlusSuffix} · ${tr.cambios_respecto_semana_anterior}${reajSuffix}`;
    box.appendChild(chgEl);
  }

  const stats = document.createElement("div");
  stats.className = "body-xs tabular-num";
  stats.style.color = "var(--text-secondary)";
  stats.textContent =
    `Media 4 sem: ${bv.run_weekly_avg_4w_km ?? 0} km/sem · Larga 8 sem: ${bv.longest_run_km_8w ?? 0} km · ` +
    `D+ 4 sem: ${Math.round(bv.elev_gain_weekly_avg_4w_m ?? 0)} m/sem · ` +
    `CTL ${fat.ctl ?? 0} / ATL ${fat.atl ?? 0} / TSB ${fat.tsb ?? 0}` +
    (thr.confirmed && thr.confirmed_str ? ` · Umbral: ${thr.confirmed_str}` : " · Umbral sin confirmar (RPE/Pulso)");
  box.appendChild(stats);

  const weak = Array.isArray(st.puntos_debiles) ? st.puntos_debiles : [];
  if (weak.length > 0) {
    const wEl = document.createElement("div");
    wEl.className = "body-xs";
    wEl.style.marginTop = "6px";
    wEl.style.color = "var(--on-surface)";
    wEl.textContent = `Puntos a vigilar: ${weak.slice(0, 2).join(" · ")}`;
    box.appendChild(wEl);
  }

  if (thr.needs_confirmation && thr.proposal_sec) {
    const propRow = document.createElement("div");
    propRow.style.display = "flex";
    propRow.style.alignItems = "center";
    propRow.style.justifyContent = "space-between";
    propRow.style.flexWrap = "wrap";
    propRow.style.gap = "8px";
    propRow.style.marginTop = "8px";
    propRow.style.paddingTop = "8px";
    propRow.style.borderTop = "1px solid #ECECEA";

    const msg = document.createElement("span");
    msg.className = "body-xs";
    msg.style.fontWeight = "600";
    msg.textContent = thr.proposal_reason || `Umbral estimado: ${thr.proposal_str}`;
    propRow.appendChild(msg);

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "strava-chip-btn";
    btn.style.fontSize = "0.74rem";
    btn.style.padding = "5px 10px";
    btn.textContent = `Confirmar ${thr.proposal_str}`;
    btn.addEventListener("click", () => confirmProposedThresholdPace(thr.proposal_sec));
    propRow.appendChild(btn);
    box.appendChild(propRow);
  }
  renderPlanStartingPointCard(plan);
  renderPlanRoadmapCard(plan);
}

async function savePlanStartingPoint(weeklyVal, longVal, gapConfirmation = undefined) {
  try {
    const payload = {
      manual_current_weekly_km: weeklyVal === "" ? null : Number(weeklyVal),
      manual_current_long_km: longVal === "" ? null : Number(longVal)
    };
    if (gapConfirmation !== undefined) {
      payload.gap_confirmation = gapConfirmation;
    }
    const res = await aaronfitAuthFetch("/api/plan/starting-point", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "No se pudo actualizar el punto de partida");
    if (typeof loadPlanSemanal === "function") await loadPlanSemanal();
  } catch (err) {
    alert(err.message || "Error guardando punto de partida");
  }
}

function renderPlanStartingPointCard(plan) {
  const card = document.getElementById("plan-starting-point-card");
  if (!card) return;
  const sp = plan && plan.starting_point;
  if (!sp) {
    card.style.display = "none";
    card.innerHTML = "";
    return;
  }
  card.innerHTML = "";
  card.style.display = "block";

  const hdr = document.createElement("div");
  hdr.style.display = "flex";
  hdr.style.justifyContent = "space-between";
  hdr.style.alignItems = "center";
  hdr.style.flexWrap = "wrap";
  hdr.style.gap = "8px";

  const title = document.createElement("strong");
  title.className = "body-xs";
  title.textContent = "🧭 Tu punto de partida";
  hdr.appendChild(title);

  const srcBadge = document.createElement("span");
  srcBadge.className = "body-xs muted tabular-num";
  const srcs = Array.isArray(sp.sources) && sp.sources.length ? sp.sources.join(", ") : "Historial";
  srcBadge.textContent = `${srcs} · ${sp.history_weeks || 0} sem de historial · Confianza ${sp.data_confidence || "media"}`;
  hdr.appendChild(srcBadge);
  card.appendChild(hdr);

  const metrics = document.createElement("div");
  metrics.className = "body-xs tabular-num";
  metrics.style.marginTop = "6px";
  metrics.textContent = `Base: ${sp.weekly_km} km/sem · Larga: ${sp.long_run_km} km · Salidas: ${sp.runs_per_week}/sem · Ritmo: ${sp.pace_str}`;
  card.appendChild(metrics);

  const syncInfo = document.createElement("div");
  syncInfo.className = "body-xs muted tabular-num";
  syncInfo.style.marginTop = "4px";
  const syncDateStr = sp.last_garmin_sync_at ? String(sp.last_garmin_sync_at).slice(0, 10) : "sin registro";
  const syncStale = sp.garmin_sync_days_ago != null && sp.garmin_sync_days_ago > 7;
  if (syncStale) {
    syncInfo.style.color = "#B45309";
    syncInfo.textContent = `Última sincronización Garmin: ${syncDateStr} (hace ${sp.garmin_sync_days_ago} días · > 7 días)`;
  } else {
    syncInfo.textContent = `Última sincronización Garmin: ${syncDateStr}`;
  }
  card.appendChild(syncInfo);

  if (sp.unconfirmed_gap) {
    const gapBox = document.createElement("div");
    gapBox.className = "body-xs";
    gapBox.style.marginTop = "8px";
    gapBox.style.padding = "8px 10px";
    gapBox.style.borderRadius = "10px";
    gapBox.style.background = "rgba(180, 83, 9, 0.08)";
    gapBox.style.border = "1px solid rgba(180, 83, 9, 0.25)";

    const gapMsg = document.createElement("div");
    gapMsg.style.color = "#B45309";
    gapMsg.textContent = `Dato no confirmado: ${sp.trailing_zero_weeks || 1} semana(s) reciente(s) con 0 km en Garmin.`;
    gapBox.appendChild(gapMsg);

    const gapBtns = document.createElement("div");
    gapBtns.style.display = "flex";
    gapBtns.style.flexWrap = "wrap";
    gapBtns.style.gap = "8px";
    gapBtns.style.marginTop = "6px";

    const btnStopped = document.createElement("button");
    btnStopped.type = "button";
    btnStopped.className = "strava-chip-btn";
    btnStopped.textContent = "He parado";

    const btnUnsynced = document.createElement("button");
    btnUnsynced.type = "button";
    btnUnsynced.className = "strava-chip-btn";
    btnUnsynced.textContent = "No estaba sincronizado";

    gapBtns.appendChild(btnStopped);
    gapBtns.appendChild(btnUnsynced);
    gapBox.appendChild(gapBtns);
    card.appendChild(gapBox);

    btnStopped.addEventListener("click", () => savePlanStartingPoint(wkInput.value, longInput.value, "stopped"));
    btnUnsynced.addEventListener("click", () => savePlanStartingPoint(wkInput.value, longInput.value, "unsynced"));
  }

  if (sp.needs_manual_prompt) {
    const promptEl = document.createElement("div");
    promptEl.className = "body-xs";
    promptEl.style.marginTop = "6px";
    promptEl.style.color = "#B45309";
    promptEl.textContent = "Historial corto o incompleto: puedes rellenar manualmente tus km y tirada larga actuales para ajustar el punto de partida.";
    card.appendChild(promptEl);
  }

  const formRow = document.createElement("div");
  formRow.style.display = "flex";
  formRow.style.flexWrap = "wrap";
  formRow.style.alignItems = "center";
  formRow.style.gap = "8px";
  formRow.style.marginTop = "8px";

  const wkInput = document.createElement("input");
  wkInput.type = "number";
  wkInput.step = "0.5";
  wkInput.min = "1";
  wkInput.placeholder = "Km semanales actuales";
  wkInput.value = sp.manual_current_weekly_km != null ? String(sp.manual_current_weekly_km) : "";
  wkInput.className = "strava-chip-btn";
  wkInput.style.width = "155px";

  const longInput = document.createElement("input");
  longInput.type = "number";
  longInput.step = "0.5";
  longInput.min = "1";
  longInput.placeholder = "Tirada larga actual";
  longInput.value = sp.manual_current_long_km != null ? String(sp.manual_current_long_km) : "";
  longInput.className = "strava-chip-btn";
  longInput.style.width = "145px";

  const saveBtn = document.createElement("button");
  saveBtn.type = "button";
  saveBtn.className = "strava-chip-btn";
  saveBtn.textContent = "Aplicar y regenerar";
  saveBtn.addEventListener("click", () => savePlanStartingPoint(wkInput.value, longInput.value));

  formRow.appendChild(wkInput);
  formRow.appendChild(longInput);
  formRow.appendChild(saveBtn);
  card.appendChild(formRow);
}

function renderPlanRoadmapCard(plan) {
  const card = document.getElementById("plan-roadmap-card");
  if (!card) return;
  const rm = plan && plan.roadmap;
  const wks = rm && Array.isArray(rm.weeks) ? rm.weeks : [];
  if (wks.length === 0) {
    card.style.display = "block";
    card.innerHTML = `<div class="stride-eyebrow">PLAN COMPLETO</div><p class="body-xs" style="margin:6px 0 0; color:var(--stride-ink-secondary);">Fija un objetivo con fecha (10K, 21K, 42K o Montaña) para ver la gráfica semanal por fases.</p>`;
    return;
  }
  card.innerHTML = "";
  card.style.display = "block";

  const hdr = document.createElement("div");
  hdr.style.display = "flex";
  hdr.style.justifyContent = "space-between";
  hdr.style.alignItems = "baseline";
  hdr.style.flexWrap = "wrap";
  hdr.style.gap = "8px";
  hdr.style.marginBottom = "14px";

  const titleWrap = document.createElement("div");
  const ey = document.createElement("span");
  ey.className = "stride-eyebrow";
  ey.textContent = `PLAN COMPLETO · ${wks.length} SEMANAS`;
  const h2 = document.createElement("h2");
  h2.className = "headline-sm";
  h2.style.margin = "2px 0 0";
  h2.textContent = "Volumen semanal por fases";
  titleWrap.appendChild(ey);
  titleWrap.appendChild(h2);

  const peakTag = document.createElement("span");
  peakTag.className = "stride-chip tabular-num";
  peakTag.textContent = `Pico ${rm.projected_peak_km} km/sem${rm.projected_peak_elev_m ? ` · +${rm.projected_peak_elev_m} m D+` : ""}`;
  hdr.appendChild(titleWrap);
  hdr.appendChild(peakTag);
  card.appendChild(hdr);

  // Gráfica de barras por fases con marcador "Ahora" y pico etiquetado
  const maxKm = Math.max(...wks.map(w => Number(w.target_km || 0)), 1);
  let peakIdx = 0;
  wks.forEach((w, i) => {
    if (Number(w.target_km || 0) >= Number(wks[peakIdx].target_km || 0)) peakIdx = i;
  });

  const chartWrap = document.createElement("div");
  chartWrap.className = "stride-roadmap-bars";
  wks.forEach((w, i) => {
    const km = Number(w.target_km || 0);
    const pct = Math.max(12, Math.round((km / maxKm) * 100));
    const isNow = i === 0 || (plan.semana_inicio && w.semana_inicio === plan.semana_inicio);
    const isPeak = i === peakIdx;
    const ph = String(w.phase || "base").toLowerCase();
    const phaseCls = ph.includes("base") ? "phase-base"
      : (ph.includes("construc") || ph.includes("build")) ? "phase-build"
      : (ph.includes("espec") || ph.includes("peak")) ? "phase-peak"
      : "phase-taper";

    const col = document.createElement("div");
    col.className = `stride-roadmap-col ${phaseCls}${isNow ? " is-now" : ""}${isPeak ? " is-peak" : ""}`;

    if (isNow) {
      const nowLbl = document.createElement("span");
      nowLbl.className = "stride-roadmap-marker is-now";
      nowLbl.textContent = "Ahora";
      col.appendChild(nowLbl);
    } else if (isPeak) {
      const pkLbl = document.createElement("span");
      pkLbl.className = "stride-roadmap-marker is-peak tabular-num";
      pkLbl.textContent = `${km.toFixed(0)} km`;
      col.appendChild(pkLbl);
    }

    const bar = document.createElement("div");
    bar.className = "stride-roadmap-bar";
    bar.style.height = `${pct}%`;
    bar.title = `S${w.week_num} (${w.phase_label || w.phase}): ${km} km`;
    col.appendChild(bar);

    const lbl = document.createElement("span");
    lbl.className = "stride-roadmap-xlbl tabular-num";
    lbl.textContent = `S${w.week_num}`;
    col.appendChild(lbl);
    chartWrap.appendChild(col);
  });
  card.appendChild(chartWrap);

  // Leyenda de fases
  const legend = document.createElement("div");
  legend.className = "stride-roadmap-legend body-xs";
  [
    ["phase-base", "Base"],
    ["phase-build", "Build"],
    ["phase-peak", "Peak"],
    ["phase-taper", "Taper / Carrera"]
  ].forEach(([cls, label]) => {
    const item = document.createElement("span");
    item.className = "stride-roadmap-leg-item";
    const dot = document.createElement("span");
    dot.className = `stride-roadmap-leg-dot ${cls}`;
    item.appendChild(dot);
    item.appendChild(document.createTextNode(label));
    legend.appendChild(item);
  });
  card.appendChild(legend);

  // Fases plegables con km completados
  const groups = [];
  const runDoneNow = Number((plan.week_progress && plan.week_progress.run_km) || 0);
  wks.forEach((w, i) => {
    const lbl = String(w.phase_label || w.phase || "Fase");
    const last = groups[groups.length - 1];
    const doneInWeek = (i === 0 || (plan.semana_inicio && w.semana_inicio === plan.semana_inicio)) ? runDoneNow : 0;
    if (last && last.label === lbl) {
      last.weeks.push(w);
      last.totalKm += Number(w.target_km || 0);
      last.doneKm += doneInWeek;
    } else {
      groups.push({ label: lbl, weeks: [w], totalKm: Number(w.target_km || 0), doneKm: doneInWeek });
    }
  });

  const phasesWrap = document.createElement("div");
  phasesWrap.className = "stride-roadmap-phases";
  groups.forEach((g, gi) => {
    const details = document.createElement("details");
    details.className = "stride-phase-details";
    if (gi === 0) details.open = true;

    const summary = document.createElement("summary");
    summary.className = "stride-phase-summary tabular-num";
    const sRange = g.weeks.length > 1 ? `S${g.weeks[0].week_num}–S${g.weeks[g.weeks.length - 1].week_num}` : `S${g.weeks[0].week_num}`;
    const left = document.createElement("span");
    left.textContent = `${g.label} (${sRange})`;
    const right = document.createElement("span");
    right.className = "stride-phase-km";
    right.textContent = g.doneKm > 0
      ? `${g.doneKm.toFixed(1)} / ${g.totalKm.toFixed(1)} km`
      : `${g.totalKm.toFixed(1)} km`;
    summary.appendChild(left);
    summary.appendChild(right);
    details.appendChild(summary);

    const list = document.createElement("div");
    list.className = "stride-phase-rows";
    g.weeks.forEach((w) => {
      const row = document.createElement("div");
      row.className = "stride-list-row";
      const lCol = document.createElement("div");
      lCol.style.fontSize = "13px";
      lCol.textContent = `S${w.week_num} · ${_formatWeekDateRangeES(w.semana_inicio, w.semana_fin)}`;
      const rCol = document.createElement("div");
      rCol.className = "tabular-num";
      rCol.style.fontSize = "13px";
      rCol.style.color = "var(--stride-ink-secondary)";
      rCol.textContent = w.phase === "carrera"
        ? `${w.race_km || w.target_km} km`
        : `${w.target_km} km · Larga ${w.target_long_km} km`;
      row.appendChild(lCol);
      row.appendChild(rCol);
      list.appendChild(row);
    });
    details.appendChild(list);
    phasesWrap.appendChild(details);
  });
  card.appendChild(phasesWrap);
}

const _MOUNTAIN_DISCIPLINES = new Set(["10k_mtn", "21k_mtn", "25k_mtn"]);
const _RACE_DISCIPLINES = new Set(["10k", "21k", "42k", "10k_mtn", "21k_mtn", "25k_mtn"]);
const _DEFAULT_BIKE_KM_BY_DISC = {
  mantenimiento: 35,
  ciclismo: 90,
  "10k": 25,
  "21k": 20,
  "42k": 15,
  "10k_mtn": 20,
  "21k_mtn": 20,
  "25k_mtn": 15
};
let _loadedGoalDiscipline = null;

function onGoalDisciplineChange(fromPopulate = false) {
  const disc = document.getElementById("goal-discipline")?.value || "mantenimiento";
  const raceBox = document.getElementById("goal-race-fields");
  const mtnBox = document.getElementById("goal-mountain-fields");
  if (raceBox) raceBox.style.display = _RACE_DISCIPLINES.has(disc) ? "flex" : "none";
  if (mtnBox) mtnBox.style.display = _MOUNTAIN_DISCIPLINES.has(disc) ? "grid" : "none";
  if (!fromPopulate && _loadedGoalDiscipline && disc !== _loadedGoalDiscipline) {
    const runEl = document.getElementById("goal-manual-run-km");
    if (runEl) runEl.value = "";
    const bikeEl = document.getElementById("goal-bike-km");
    if (bikeEl && Object.prototype.hasOwnProperty.call(_DEFAULT_BIKE_KM_BY_DISC, disc)) {
      bikeEl.value = _DEFAULT_BIKE_KM_BY_DISC[disc];
    }
    _loadedGoalDiscipline = disc;
  }
}

function toggleGoalDayChip(btnEl) {
  if (!btnEl) return;
  btnEl.classList.toggle("active");
}

function toggleGoalTerrainChip(btnEl) {
  if (!btnEl) return;
  btnEl.classList.toggle("active");
}

function populateUnifiedGoalForm(cfg) {
  if (!cfg || typeof cfg !== "object") return;
  const discEl = document.getElementById("goal-discipline");
  if (discEl && cfg.discipline) discEl.value = cfg.discipline;
  _loadedGoalDiscipline = cfg.discipline || discEl?.value || "mantenimiento";
  onGoalDisciplineChange(true);

  const dateEl = document.getElementById("goal-race-date");
  const nameEl = document.getElementById("goal-race-name");
  const egEl = document.getElementById("goal-elev-gain");
  const elEl = document.getElementById("goal-elev-loss");
  const maxMinEl = document.getElementById("goal-max-minutes");
  const longDayEl = document.getElementById("goal-long-day");
  const injEl = document.getElementById("goal-injury-status");
  const runEl = document.getElementById("goal-manual-run-km");
  const bikeEl = document.getElementById("goal-bike-km");
  const strEl = document.getElementById("goal-strength-ses");

  if (dateEl && typeof cfg.race_date === "string") dateEl.value = cfg.race_date.slice(0, 10);
  if (nameEl && typeof cfg.race_name === "string") nameEl.value = cfg.race_name;
  if (egEl) egEl.value = cfg.elevation_gain_m != null ? cfg.elevation_gain_m : "";
  if (elEl) elEl.value = cfg.elevation_loss_m != null ? cfg.elevation_loss_m : "";
  if (maxMinEl && cfg.max_minutes_per_day != null) maxMinEl.value = cfg.max_minutes_per_day;
  if (longDayEl && cfg.long_run_day != null) longDayEl.value = String(cfg.long_run_day);
  if (injEl && typeof cfg.injury_status === "string") injEl.value = cfg.injury_status;
  if (runEl) runEl.value = cfg.manual_run_km != null && cfg.manual_run_km !== "" ? cfg.manual_run_km : "";
  if (bikeEl && cfg.goal_bike_km != null) bikeEl.value = cfg.goal_bike_km;
  if (strEl && cfg.goal_strength_sessions != null) strEl.value = cfg.goal_strength_sessions;

  if (Array.isArray(cfg.available_days)) {
    const daySet = new Set(cfg.available_days.map(Number));
    document.querySelectorAll("#goal-days-chips .goal-day-chip").forEach((b) => {
      b.classList.toggle("active", daySet.has(Number(b.getAttribute("data-day-idx"))));
    });
  }
  if (Array.isArray(cfg.accessible_terrain)) {
    const terSet = new Set(cfg.accessible_terrain.map((t) => String(t).toLowerCase()));
    document.querySelectorAll("#goal-terrain-chips .goal-terrain-chip").forEach((b) => {
      b.classList.toggle("active", terSet.has(String(b.getAttribute("data-terrain") || "").toLowerCase()));
    });
  }
}

async function saveUnifiedPlanGoal() {
  const discipline = document.getElementById("goal-discipline")?.value || "mantenimiento";
  const raceDate = (document.getElementById("goal-race-date")?.value || "").trim();
  const raceName = (document.getElementById("goal-race-name")?.value || "").trim();
  const rawGain = document.getElementById("goal-elev-gain")?.value;
  const rawLoss = document.getElementById("goal-elev-loss")?.value;
  const maxMinutes = parseInt(document.getElementById("goal-max-minutes")?.value || "60", 10);
  const longDay = parseInt(document.getElementById("goal-long-day")?.value || "5", 10);
  const injuryStatus = (document.getElementById("goal-injury-status")?.value || "").trim();
  const rawRunKm = (document.getElementById("goal-manual-run-km")?.value || "").trim();
  const parsedRunKm = rawRunKm !== "" ? parseFloat(rawRunKm) : null;
  const bikeKm = parseFloat(document.getElementById("goal-bike-km")?.value || "0");
  const strSes = parseInt(document.getElementById("goal-strength-ses")?.value || "2", 10);

  if (_RACE_DISCIPLINES.has(discipline) && !raceDate) {
    showSuccessBanner("⚠️ Selecciona la fecha de la carrera objetivo.");
    return;
  }
  const elevGain = rawGain !== undefined && rawGain !== "" ? parseInt(rawGain, 10) : null;
  if (_MOUNTAIN_DISCIPLINES.has(discipline) && (!elevGain || elevGain <= 0)) {
    showSuccessBanner("⚠️ En disciplinas de montaña el desnivel positivo (D+) es obligatorio.");
    return;
  }
  const elevLoss = rawLoss !== undefined && rawLoss !== "" ? parseInt(rawLoss, 10) : null;

  const availableDays = [];
  document.querySelectorAll("#goal-days-chips .goal-day-chip.active").forEach((b) => {
    availableDays.push(parseInt(b.getAttribute("data-day-idx"), 10));
  });
  if (availableDays.length < 2) {
    showSuccessBanner("⚠️ Marca al menos 2 días disponibles a la semana.");
    return;
  }

  const accessibleTerrain = [];
  document.querySelectorAll("#goal-terrain-chips .goal-terrain-chip.active").forEach((b) => {
    accessibleTerrain.push(b.getAttribute("data-terrain"));
  });

  try {
    const res = await aaronfitAuthFetch("/api/plan/goal", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        discipline,
        race_date: _RACE_DISCIPLINES.has(discipline) ? raceDate : "",
        race_name: _RACE_DISCIPLINES.has(discipline) ? raceName : "",
        elevation_gain_m: _MOUNTAIN_DISCIPLINES.has(discipline) ? elevGain : null,
        elevation_loss_m: _MOUNTAIN_DISCIPLINES.has(discipline) ? elevLoss : null,
        available_days: availableDays,
        max_minutes_per_day: Number.isFinite(maxMinutes) ? maxMinutes : 60,
        long_run_day: Number.isFinite(longDay) ? longDay : 5,
        injury_status: injuryStatus,
        accessible_terrain: accessibleTerrain,
        manual_run_km: (parsedRunKm !== null && Number.isFinite(parsedRunKm) && parsedRunKm > 0) ? parsedRunKm : null,
        goal_bike_km: Number.isFinite(bikeKm) ? bikeKm : 0,
        goal_strength_sessions: Number.isFinite(strSes) ? strSes : 2
      })
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showSuccessBanner(`⚠️ ${data.detail || "No se pudo guardar el objetivo."}`);
      return;
    }
    if (data.plan) renderWeeklyPlan(data.plan);
    showSuccessBanner("Objetivo único guardado y plan actualizado sin modificar días completados.");
  } catch (e) {
    showSuccessBanner("⚠️ Error de red guardando el objetivo del plan.");
  }
}

function closePlannedWorkoutModal() {
  const modal = document.getElementById("planned-workout-modal");
  if (modal) modal.style.display = "none";
}

function startGuidedFromPlannedDay(dayIdx) {
  if (!_latestWeeklyPlan || !_latestWeeklyPlan.dias || !_latestWeeklyPlan.dias[dayIdx]) return;
  const d = _latestWeeklyPlan.dias[dayIdx];
  const w = _buildWorkoutFromPlannedDay(d);
  state.currentWorkout = w;
  closePlannedWorkoutModal();
  if (typeof startGuidedSession === "function") {
    startGuidedSession();
  }
}

function startPlannedWorkout(dayIdx) {
  if (!_latestWeeklyPlan || !_latestWeeklyPlan.dias || !_latestWeeklyPlan.dias[dayIdx]) return;
  const d = _latestWeeklyPlan.dias[dayIdx];
  const modal = document.getElementById("planned-workout-modal");
  const body = document.getElementById("planned-modal-body");
  const kickerEl = document.getElementById("planned-modal-kicker");
  const dateEl = document.getElementById("planned-modal-date");
  if (!modal || !body) return;

  state.currentWorkout = _buildWorkoutFromPlannedDay(d);
  if (kickerEl) kickerEl.textContent = `${(d.tipo || "SESIÓN").toUpperCase()}${d.es_hoy ? " • HOY" : ""}`;
  if (dateEl) dateEl.textContent = `${d.dia} · ${d.fecha}`;

  const phases = Array.isArray(d.phases) ? d.phases : [];
  const exercises = Array.isArray(d.ejercicios) ? d.ejercicios : [];
  const totalSec = phases.reduce((acc, p) => acc + Number(p.duration_seconds || 0), 0);
  const totalMins = d.duracion_min || Math.max(1, Math.round(totalSec / 60));
  const horaStr = String(d.hora || d.start_time || "").trim();
  const eyebrowTxt = horaStr ? `${(d.tipo || "ENTRENO").toUpperCase()} · ${horaStr}` : `${(d.tipo || "ENTRENO").toUpperCase()}`;

  // Extraer ritmo y RPE si existen en las fases o en el día
  const workPhase = phases.find(p => p.type === "WORK" || /interval|tempo|serie|fartlek|velocidad|ritmo|umbral/i.test(p.name || ""));
  const paceChip = d.ritmo_objetivo || (workPhase && workPhase.target_pace ? `${workPhase.target_pace} /km` : "");
  const rpeChip = d.rpe ? `RPE ${d.rpe}` : (workPhase && /RPE\s*[\d-]+/i.test(workPhase.target_zone || "") ? workPhase.target_zone.match(/RPE\s*[\d-]+/i)[0] : "");

  // Silueta del esfuerzo: tramos suaves en gris, trabajo con relleno naranja degradado + etiqueta distancia
  let profileSvg = "";
  if (phases.length > 0) {
    const safeTotal = Math.max(1, totalSec);
    let xAcc = 0;
    const bars = phases.map((p) => {
      const dur = Math.max(1, Number(p.duration_seconds || 60));
      const w = (dur / safeTotal) * 336;
      const isWork = p.type === "WORK" || /interval|tempo|serie|fartlek|velocidad|ritmo|umbral/i.test(p.name || "");
      const h = isWork ? 34 : 14;
      const y = 40 - h;
      const fill = isWork ? "url(#strideEffortWorkGrad)" : "rgba(255,255,255,0.20)";
      const rect = `<rect x="${xAcc.toFixed(1)}" y="${y}" width="${Math.max(3, w - 2).toFixed(1)}" height="${h}" rx="3" fill="${fill}"/>`;
      xAcc += w;
      return rect;
    }).join("");
    const workDistKm = phases.reduce((acc, p) => {
      const isWork = p.type === "WORK" || /interval|tempo|serie|fartlek|velocidad|ritmo|umbral/i.test(p.name || "");
      if (!isWork) return acc;
      if (p.distance_km > 0) return acc + Number(p.distance_km);
      if (d.distancia_km > 0 && safeTotal > 0) return acc + (Number(d.distancia_km) * (Number(p.duration_seconds || 0) / safeTotal));
      return acc;
    }, 0);
    const distTag = workDistKm > 0 ? `<div class="stride-effort-dist-lbl tabular-num">Trabajo: ${workDistKm.toFixed(1).replace(".", ",")} km</div>` : "";
    profileSvg = `
      <div class="stride-effort-wrap">
        <svg viewBox="0 0 336 42" preserveAspectRatio="none" style="width:100%; height:42px; display:block;">
          <defs>
            <linearGradient id="strideEffortWorkGrad" x1="0%" y1="0%" x2="0%" y2="100%">
              <stop offset="0%" stop-color="#FF8A4C"/>
              <stop offset="100%" stop-color="#E8532B"/>
            </linearGradient>
          </defs>
          ${bars}
        </svg>
        ${distTag}
      </div>`;
  }

  let breakdownHtml = "";
  if (phases.length > 0) {
    breakdownHtml = `
      <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin:4px 0 0;">
        <h3 class="stride-section-title" style="margin:0;">Pasos</h3>
        <button type="button" class="stride-chip" style="cursor:pointer;" onclick="openExerciseVideoModal({nombre:'Técnica de Carrera y Cadencia', target_muscle:'Tobillo · Glúteo medio · Core', instructions:['Mantén el tronco ligeramente inclinado desde los tobillos sin doblar la cintura.','Aterriza con el pie debajo de tu centro de gravedad (cadencia viva ~170-180 ppm).','Lleva los codos atrás a ~90° evitando cruzar los brazos por delante del torso.'], tips:'Evita talonear lejos del cuerpo en los tramos rápidos.'})">Ver técnica</button>
      </div>
      <div class="stride-steps-card stride-list-card">
        ${phases.map((p, i) => {
          const sec = Number(p.duration_seconds || 0);
          const m = Math.floor(sec / 60);
          const s = sec % 60;
          const isWork = p.type === "WORK" || /interval|tempo|serie|fartlek|velocidad|ritmo|umbral/i.test(p.name || "");
          const typeLbl = p.type === "WARMUP" ? "Calentamiento" : p.type === "COOLDOWN" ? "Vuelta a la calma" : p.type === "REST" ? "Recuperación" : "Trabajo";
          const descParts = [typeLbl, `${m}:${String(s).padStart(2, "0")}`];
          if (p.target_pace) descParts.push(p.target_pace);
          else if (p.target_zone) descParts.push(p.target_zone);
          const phaseDist = p.distance_km > 0
            ? Number(p.distance_km)
            : (d.distancia_km > 0 && totalSec > 0 ? Number(d.distancia_km) * (sec / totalSec) : 0);
          const rightVal = phaseDist > 0
            ? `${phaseDist.toFixed(1).replace(".", ",")} <span class="stride-unit">km</span>`
            : `${m}:${String(s).padStart(2, "0")}`;
          return `
            <div class="stride-step-row stride-list-row">
              <span class="stride-step-bar ${isWork ? "work" : ""}"></span>
              <div style="flex:1; min-width:0;">
                <div style="font-weight:500; font-size:15px; color:var(--stride-ink);">${i + 1}. ${p.name}</div>
                <div class="body-xs" style="color:var(--stride-ink-secondary); margin-top:2px;">${descParts.join(" · ")}</div>
              </div>
              <strong class="tabular-num" style="font-size:14px; font-weight:500; color:var(--stride-ink); flex-shrink:0;">${rightVal}</strong>
            </div>
          `;
        }).join("")}
      </div>
    `;
  } else if (exercises.length > 0) {
    breakdownHtml = `
      <h3 class="stride-section-title" style="margin:4px 0 0;">Pasos</h3>
      <div class="stride-steps-card stride-list-card">
        ${exercises.map((ex, i) => `
          <div class="stride-step-row stride-list-row">
            <span class="stride-step-bar work"></span>
            <div style="flex:1; min-width:0;">
              <div style="font-weight:500; font-size:15px; color:var(--stride-ink);">${i + 1}. ${ex.nombre}</div>
              <div class="body-xs" style="color:var(--stride-ink-secondary); margin-top:2px;">${ex.target_muscle || "Full Body"} · ${ex.equipment || "Mancuernas 5 kg / Cintas"}${ex.descanso_seg ? ` · Descanso ${ex.descanso_seg}s` : ""}</div>
            </div>
            <div style="display:flex; flex-direction:column; align-items:flex-end; gap:4px; flex-shrink:0;">
              <strong class="tabular-num" style="font-size:14px; font-weight:500; color:var(--stride-ink);">${ex.series} × ${ex.repeticiones}</strong>
              <button type="button" class="stride-chip" style="cursor:pointer; padding:3px 9px; font-size:11px;" onclick="openExerciseVideoModal(_latestWeeklyPlan.dias[${dayIdx}].ejercicios[${i}])">Ver técnica</button>
            </div>
          </div>
        `).join("")}
      </div>
    `;
  } else {
    breakdownHtml = `
      <div class="stride-card" style="padding:16px 20px;">
        <p class="body-md" style="margin:0; color:var(--stride-ink-secondary);">${d.detalle || "Día de descanso y asimilación muscular."}</p>
      </div>
    `;
  }

  const bigMetric = d.distancia_km > 0
    ? `<span class="stride-metric-hero tabular-num" style="color:var(--stride-hero-text);">${Number(d.distancia_km).toFixed(1).replace(".", ",")}</span><span class="stride-unit" style="font-size:18px; color:var(--stride-hero-text-muted);">km</span>`
    : `<span class="stride-metric-hero tabular-num" style="color:var(--stride-hero-text);">${totalMins}</span><span class="stride-unit" style="font-size:18px; color:var(--stride-hero-text-muted);">min</span>`;

  body.innerHTML = `
    <div class="stride-workout-detail-hero stride-hero-card">
      <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
        <span class="stride-eyebrow" style="color:var(--stride-hero-text-muted);">${eyebrowTxt}</span>
        ${d.completado
          ? `<span style="font-size:12px; color:#4ADE80; font-weight:600;">✓ Completado</span>`
          : d.garmin_scheduled
            ? `<span style="font-size:12px; color:#4ADE80; font-weight:600;">📅 En Garmin</span>`
            : ""}
      </div>
      <h2 style="margin:4px 0 0; font-size:22px; font-weight:300; letter-spacing:-0.02em; color:var(--stride-hero-text);">${d.titulo}</h2>
      <div style="display:flex; align-items:baseline; gap:6px; margin-top:4px;">${bigMetric}</div>
      <div class="stride-detail-pills">
        ${totalMins > 0 ? `<span class="stride-detail-pill tabular-num">${totalMins} min</span>` : ""}
        ${paceChip ? `<span class="stride-detail-pill tabular-num">${paceChip}</span>` : ""}
        ${d.zona_objetivo ? `<span class="stride-detail-pill">${d.zona_objetivo}</span>` : ""}
        ${rpeChip ? `<span class="stride-detail-pill">${rpeChip}</span>` : ""}
      </div>
      ${profileSvg}
    </div>

    ${breakdownHtml}

    <div class="stride-detail-actions-bar">
      ${d.tipo !== "Descanso" ? `
        <button type="button" class="btn btn-primary stride-btn-dark" style="border-radius:9999px; padding:12px 18px;" onclick="startGuidedFromPlannedDay(${dayIdx})">
          Comenzar Guiado
        </button>
        <button type="button" data-garmin-write-btn="true" class="btn btn-ghost" style="border-radius:9999px; padding:11px 16px; border:1px solid var(--stride-hairline);${isGarminReadonlyActive() ? ' opacity:0.55; cursor:not-allowed;' : ''}" ${isGarminReadonlyActive() ? 'disabled aria-disabled="true" title="Garmin está en modo solo lectura. No se pueden enviar entrenamientos"' : ''} onclick="sendPlannedDayToGarmin(${dayIdx})">
          ⌚ Garmin
        </button>
      ` : ""}
      <button type="button" class="btn btn-ghost" style="border-radius:9999px; padding:11px 16px; border:1px solid var(--stride-hairline);" onclick="closePlannedWorkoutModal()">Cerrar</button>
    </div>
  `;

  modal.style.display = "flex";
}

async function toggleCancelPlannedDay(fecha, cancel = true) {
  try {
    const res = await aaronfitAuthFetch("/api/training/cancel-day", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ fecha, cancel })
    });
    if (!res.ok) return;
    const data = await res.json();
    if (data.plan) renderWeeklyPlan(data.plan);
    showSuccessBanner(cancel ? "Entrenamiento cancelado en el plan semanal." : "Entrenamiento reactivado.");
  } catch (e) {}
}

function _renderSyncCleanupPreviewPanel(data) {
  const panel = document.getElementById("sync-cleanup-preview-panel");
  if (!panel) return;
  panel.innerHTML = "";
  const candidates = Array.isArray(data?.candidates) ? data.candidates : [];

  const title = document.createElement("div");
  title.className = "body-xs";
  title.style.fontWeight = "700";
  title.style.color = "#9A3412";
  title.style.marginBottom = "6px";
  title.textContent = candidates.length > 0
    ? `🧹 Revisar y limpiar antes de enviar (${candidates.length} ${candidates.length === 1 ? "evento" : "eventos"} de la app)`
    : "✅ Revisión completada: no hay eventos antiguos ni obsoletos pendientes";
  panel.appendChild(title);

  if (candidates.length > 0) {
    const reasonLabels = {
      legacy_id_migration: "ID antiguo (se migrará sin duplicar)",
      legacy_local_sync_cleanup: "Registro local antiguo (se marcará migrado)",
      obsolete_plan_session: "Sesión futura obsoleta de la app",
      garmin_calendar_unreadable: "Estado desconocido (calendario Garmin no legible; no se borra ni migra)"
    };
    const ul = document.createElement("ul");
    ul.style.margin = "0 0 10px 16px";
    ul.style.padding = "0";
    ul.className = "body-xs";
    candidates.forEach((c) => {
      const li = document.createElement("li");
      li.style.marginBottom = "3px";
      const rTxt = reasonLabels[c.reason] || c.reason || "Pendiente de limpieza";
      li.textContent = `${c.fecha || "—"} · ${c.name || c.external_id || "Sesión"} — ${rTxt}`;
      ul.appendChild(li);
    });
    panel.appendChild(ul);
  }
  if (data?.warning) {
    const warnEl = document.createElement("div");
    warnEl.className = "body-xs";
    warnEl.style.color = "#B91C1C";
    warnEl.style.fontWeight = "600";
    warnEl.style.marginBottom = "8px";
    warnEl.textContent = data.warning;
    panel.appendChild(warnEl);
  } else if (candidates.length === 0 && data?.message) {
    const msg = document.createElement("div");
    msg.className = "body-xs";
    msg.style.marginBottom = "8px";
    msg.textContent = data.message;
    panel.appendChild(msg);
  }

  const actions = document.createElement("div");
  actions.style.display = "flex";
  actions.style.gap = "8px";
  actions.style.flexWrap = "wrap";

  const hasDeletable = candidates.some((c) => c.can_delete !== false && c.status !== "desconocido");
  if (candidates.length > 0 && hasDeletable) {
    const btnDel = document.createElement("button");
    btnDel.type = "button";
    btnDel.id = "btn-confirm-delete-and-sync";
    btnDel.className = "btn btn-primary";
    btnDel.style.fontSize = "0.74rem";
    btnDel.style.padding = "6px 12px";
    btnDel.textContent = "🗑️ Borrar y enviar";
    btnDel.onclick = confirmDeleteAndSyncWeeklyPlan;
    actions.appendChild(btnDel);
  }

  const btnClose = document.createElement("button");
  btnClose.type = "button";
  btnClose.className = "strava-chip-btn";
  btnClose.style.fontSize = "0.74rem";
  btnClose.style.padding = "5px 10px";
  btnClose.textContent = "Cerrar";
  btnClose.onclick = () => { panel.style.display = "none"; };
  actions.appendChild(btnClose);

  panel.appendChild(actions);
  panel.style.display = "block";
}

async function previewSyncCleanup() {
  const btn = document.getElementById("btn-preview-sync-cleanup");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "⏳ Revisando...";
  }
  try {
    const res = await aaronfitAuthFetch("/api/training/sync-cleanup-preview");
    const data = await res.json();
    _renderSyncCleanupPreviewPanel(data);
  } catch (e) {
    showSuccessBanner("❌ No se pudo consultar la simulación de limpieza.");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "🧹 Revisar y limpiar antes de enviar";
    }
  }
}

async function confirmDeleteAndSyncWeeklyPlan() {
  if (isGarminReadonlyActive()) {
    showSuccessBanner("Garmin está en modo solo lectura. No se pueden enviar entrenamientos");
    syncGarminReadonlyButtons();
    return;
  }
  const btn = document.getElementById("btn-confirm-delete-and-sync");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "⏳ Limpiando y enviando...";
  }
  try {
    const res = await aaronfitAuthFetch("/api/training/sync-garmin-calendar?delete_obsolete=true", { method: "POST" });
    const data = await res.json();
    if (data.plan) renderWeeklyPlan(data.plan);
    const sm = data.sync_summary || {};
    const panel = document.getElementById("sync-cleanup-preview-panel");
    if (panel && (!sm.errors_count || sm.errors_count === 0) && (!sm.migration_blocked_count || sm.migration_blocked_count === 0)) {
      panel.style.display = "none";
    }
    if (typeof sm.checked_count === "number") {
      const errDetail = Array.isArray(sm.errors) && sm.errors.length > 0 ? ` · ❌ ${sm.errors[0]}` : "";
      const localMig = sm.local_migrated_count ? ` · ${sm.local_migrated_count} locales migrados` : "";
      showSuccessBanner(
        `📅 Limpieza y envío: ${sm.deleted_count || 0} borrados en remoto${localMig} · ${sm.uploaded_count || 0} nuevos · ` +
        `${sm.updated_count || 0} actualizados · ${sm.scheduled_new_count || 0} programados` +
        (sm.migration_blocked_count ? ` · 🛑 ${sm.migration_blocked_count} aún bloqueados` : "") +
        errDetail
      );
    } else {
      showSuccessBanner(data.message || "⚠️ No se pudo completar la limpieza y el envío.");
    }
  } catch (e) {
    showSuccessBanner("❌ Error ejecutando limpieza y envío.");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "🗑️ Borrar y enviar";
    }
  }
}

async function syncWeeklyPlanToGarmin() {
  if (isGarminReadonlyActive()) {
    showSuccessBanner("Garmin está en modo solo lectura. No se pueden enviar entrenamientos");
    syncGarminReadonlyButtons();
    return;
  }
  const btn = document.getElementById("btn-sync-week-garmin");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "⏳ Enviando a Garmin...";
  }
  try {
    const res = await aaronfitAuthFetch("/api/training/sync-garmin-calendar", { method: "POST" });
    const data = await res.json();
    if (data.plan) renderWeeklyPlan(data.plan);
    const sm = data.sync_summary;
    if (sm && typeof sm.checked_count === "number") {
      if ((sm.migration_blocked_count || 0) > 0 || (Array.isArray(sm.obsolete_delete_candidates) && sm.obsolete_delete_candidates.length > 0)) {
        _renderSyncCleanupPreviewPanel({ dry_run: true, candidates: sm.obsolete_delete_candidates || [] });
      }
      showSuccessBanner(
        `📅 Garmin: ${sm.checked_count} comprobados · ${sm.already_exists_count} existentes · ` +
        `${sm.uploaded_count} nuevos · ${sm.already_scheduled_count} ya programados · ` +
        `${sm.scheduled_new_count} nuevas prog.` +
        (sm.migration_blocked_count ? ` · 🛑 ${sm.migration_blocked_count} bloq. por ID antiguo` : "") +
        (sm.needs_review_count ? ` · ⚠️ ${sm.needs_review_count} revisión` : "") +
        (sm.errors_count ? ` · ❌ ${sm.errors_count} errores` : "")
      );
    } else {
      showSuccessBanner(data.message || "⚠️ No se pudo comprobar el estado en Garmin Connect.");
    }
  } catch (e) {
    showSuccessBanner("❌ Error conectando con Garmin Connect.");
  } finally {
    if (btn) {
      btn.textContent = "📅 Enviar semana a Garmin";
      applyGarminReadonlyButtonState(btn);
    }
  }
}

async function exportWorkoutFitFile(workout, filename = "aaronfit_sesion.fit", successMessage = "") {
  const fitRes = await aaronfitAuthFetch("/api/garmin/export-fit", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(workout)
  });
  if (!fitRes.ok) return false;
  const blob = await fitRes.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
  if (successMessage) showSuccessBanner(successMessage);
  return true;
}

async function exportPlannedDayFit(dayIdx) {
  if (!_latestWeeklyPlan || !_latestWeeklyPlan.dias || !_latestWeeklyPlan.dias[dayIdx]) return false;
  const d = _latestWeeklyPlan.dias[dayIdx];
  const workout = _buildWorkoutFromPlannedDay(d);
  const filename = `aaronfit_${(d.tipo || "sesion").toLowerCase()}_${d.fecha || "hoy"}.fit`;
  return exportWorkoutFitFile(workout, filename, `Archivo .FIT generado para "${d.titulo}".`);
}

async function sendPlannedDayToGarmin(dayIdx) {
  if (isGarminReadonlyActive()) {
    showSuccessBanner("Garmin está en modo solo lectura. No se pueden enviar entrenamientos");
    syncGarminReadonlyButtons();
    return;
  }
  if (!_latestWeeklyPlan || !_latestWeeklyPlan.dias || !_latestWeeklyPlan.dias[dayIdx]) return;
  const d = _latestWeeklyPlan.dias[dayIdx];
  const workout = _buildWorkoutFromPlannedDay(d);
  showSuccessBanner(`⌚ Enviando "${d.titulo}" a Garmin Connect...`);
  try {
    const sendRes = await aaronfitAuthFetch("/api/garmin/send-workout", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(workout)
    });
    const sendData = await sendRes.json().catch(() => ({}));
    if (sendRes.ok) {
      if (sendData.status === "readonly_blocked") {
        window._garminReadonlyMode = true;
        syncGarminReadonlyButtons();
        showSuccessBanner("Garmin está en modo solo lectura. No se pueden enviar entrenamientos");
        return;
      }
      if (sendData.status === "sent" || sendData.status === "already_scheduled") {
        showSuccessBanner(`⌚ ${sendData.message || `Sesión "${d.titulo}" enviada a tu reloj Garmin.`}`);
        return;
      }
      if (sendData.status === "needs_garmin_login") {
        showSuccessBanner(`🔐 ${sendData.message || "Inicia sesión en Garmin Connect en Perfil para enviar entrenamientos."}`);
        switchTab("tab-profile");
        return;
      }
      showSuccessBanner(`⚠️ ${sendData.message || `No se pudo enviar "${d.titulo}" a Garmin Connect (${sendData.status || "error"}).`}`);
      return;
    }
    showSuccessBanner(`⚠️ ${sendData.detail || sendData.message || `Error HTTP ${sendRes.status} enviando a Garmin Connect.`}`);
  } catch (e) {
    showSuccessBanner("⚠️ Error de red enviando la sesión a Garmin Connect.");
  }
}

const ROUTE_TO_TAB = {
  "/": "tab-dashboard",
  "/inicio": "tab-dashboard",
  "/entrenamiento": "tab-metrics",
  "/analisis": "tab-metrics",
  "/entrenamientos": "tab-training",
  "/plan": "tab-training",
  "/historial": "tab-history",
  "/perfil": "tab-profile"
};

const TAB_TO_ROUTE = {
  "tab-dashboard": "/inicio",
  "tab-metrics": "/analisis",
  "tab-training": "/plan",
  "tab-history": "/historial",
  "tab-profile": "/perfil"
};

let _lastTabId = "tab-dashboard";

function navigateTo(event, path, tabId) {
  if (event && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) {
    event.preventDefault();
    if (window.location.pathname !== path) {
      history.pushState({ tabId }, "", path);
    }
    switchTab(tabId, false);
  }
}

function syncRouteFromLocation() {
  const path = window.location.pathname.replace(/\/+$/, "") || "/";
  const actMatch = path.match(/^\/actividad\/([^/]+)$/);
  if (actMatch) {
    switchTab(_lastTabId, false);
    openActivityDetail(actMatch[1], false);
    return;
  }
  closeActivityDetailModal(false);
  const tabId = ROUTE_TO_TAB[path] || "tab-dashboard";
  switchTab(tabId, false);
}

function switchTab(tabId, updateUrl = true) {
  _lastTabId = tabId;
  const tabs = document.querySelectorAll(".tab-view");
  tabs.forEach(t => t.classList.remove("active"));

  const navBtns = document.querySelectorAll(".nav-tab-btn");
  navBtns.forEach(b => b.classList.remove("active"));

  const targetTab = document.getElementById(tabId);
  if (targetTab) targetTab.classList.add("active");

  const activeBtns = document.querySelectorAll(`.nav-tab-btn[data-target="${tabId}"]`);
  activeBtns.forEach(b => b.classList.add("active"));

  if (updateUrl && TAB_TO_ROUTE[tabId] && window.location.pathname !== TAB_TO_ROUTE[tabId]) {
    history.pushState({ tabId }, "", TAB_TO_ROUTE[tabId]);
  }

  if (window.lucide) lucide.createIcons();

  if (tabId === "tab-profile" && typeof loadMultiDeviceProviders === "function") {
    loadMultiDeviceProviders();
  }

  if (tabId === "tab-metrics") {
    if (!_summitLoadedOnce) {
      _summitLoadedOnce = true;
      loadSummitAnalytics();
      loadGeminiCoachV1();
      if (typeof loadAdaptiveCoachPanel === "function") loadAdaptiveCoachPanel(false);
    }
    loadWellnessHistory(state.wellnessHistoryDays || 28);
    if (Array.isArray(state.history) && state.history.length > 0) {
      renderMetricsTab(state.history, state.lastCoachText || "");
    } else {
      aaronfitAuthFetch("/historial-actividades")
        .then(res => res.json())
        .then(data => {
          if (data.status === "ok" && data.historial) {
            state.history = data.historial;
            renderMetricsTab(data.historial, state.lastCoachText || "");
          }
        })
        .catch(e => console.error("Error fetching real history on tab switch:", e));
    }
  } else if (tabId === "tab-history") {
    if (_feedActivitiesCache && _feedActivitiesCache.length > 0) {
      renderHistoryTab(_feedActivitiesCache);
    } else {
      loadActivitiesFeed();
    }
  }
}


function getMondayOfCurrentWeek() {
  const now = new Date();
  const day = now.getDay();
  const diff = now.getDate() - day + (day === 0 ? -6 : 1);
  const monday = new Date(now.setDate(diff));
  monday.setHours(0, 0, 0, 0);
  return monday;
}

function renderMetricsTab(history, coachText) {
  const elMetricsHistoryList = document.getElementById("metrics-history-list");
  const elMetricFuerzaCount = document.getElementById("metric-fuerza-count");
  const elMetricFuerzaBar = document.getElementById("metric-fuerza-bar");
  const elMetricCarreraCount = document.getElementById("metric-carrera-count");
  const elMetricCarreraBar = document.getElementById("metric-carrera-bar");
  const elMetricsCoachText = document.getElementById("metrics-coach-text");
  
  if (elMetricsCoachText && coachText) {
    elMetricsCoachText.textContent = coachText;
  }
  
  let fuerzaCount = 0;
  let carreraCount = 0;
  
  if (history && history.length > 0) {
    const monday = getMondayOfCurrentWeek();
    
    history.forEach(act => {
      let actDate = null;
      if (act.fecha === "Hoy") {
        actDate = new Date();
      } else if (act.fecha === "Ayer") {
        actDate = new Date();
        actDate.setDate(actDate.getDate() - 1);
      } else if (act.fecha) {
        actDate = new Date(act.fecha);
      }
      
      if (actDate && actDate >= monday) {
        if (act.tipo === "Fuerza") fuerzaCount++;
        if (act.tipo === "Carrera") carreraCount++;
      }
    });
  }
  
  const targetFuerza = 2;  // 1-2 opcionales por semana
  const targetCarrera = 3; // Base semanal Garmin

  if (elMetricFuerzaCount) elMetricFuerzaCount.innerHTML = `${fuerzaCount}<small> / ${targetFuerza} opc</small>`;
  if (elMetricFuerzaBar) elMetricFuerzaBar.style.width = `${Math.min(100, Math.round((fuerzaCount / targetFuerza) * 100))}%`;
  if (elMetricCarreraCount) elMetricCarreraCount.innerHTML = `${carreraCount}<small> / ${targetCarrera} ses</small>`;
  if (elMetricCarreraBar) elMetricCarreraBar.style.width = `${Math.min(100, Math.round((carreraCount / targetCarrera) * 100))}%`;

  // Compute 14-day Garmin Run & Bike distance totals
  const runKmEl = document.getElementById("metric-garmin-run-km");
  const bikeKmEl = document.getElementById("metric-garmin-bike-km");
  const hrvEl = document.getElementById("metric-garmin-hrv");
  if (history && history.length > 0) {
    const cutoff14d = new Date();
    cutoff14d.setDate(cutoff14d.getDate() - 14);
    let runKm14 = 0;
    let bikeKm14 = 0;
    history.forEach(act => {
      const dt = act.fecha ? new Date(act.fecha) : null;
      if (dt && dt >= cutoff14d && act.distancia_km) {
        if (act.tipo === "Carrera") runKm14 += Number(act.distancia_km);
        if (act.tipo === "Ciclismo") bikeKm14 += Number(act.distancia_km);
      }
    });
    if (runKmEl) runKmEl.textContent = `${runKm14.toFixed(1)} km`;
    if (bikeKmEl) bikeKmEl.textContent = `${bikeKm14.toFixed(1)} km`;
  }

  // Render Garmin wellness (HRV / Body Battery) strictly from cached DB summary (0 background Garmin API calls)
  if (hrvEl) {
    const wt = (state && state.wellnessToday && state.wellnessToday.wellness) || {};
    const hrv = wt.hrv_last_night ?? wt.hrv_ultima_noche ?? wt.hrv;
    const bb = wt.body_battery_high ?? wt.body_battery_actual ?? wt.body_battery_charged;
    if (hrv && bb) hrvEl.textContent = `${hrv} / ${bb}%`;
    else if (hrv) hrvEl.textContent = `${hrv} ms`;
    else if (bb) hrvEl.textContent = `${bb}%`;
    else hrvEl.textContent = "DB Sync";
  }

  if (elMetricsHistoryList && !elMetricsHistoryList.dataset.feedLoaded) {
    if (!history || history.length === 0) {
      elMetricsHistoryList.innerHTML = `<p class="body-sm-muted" style="text-align:center; padding: 20px 0;">No hay actividades sincronizadas en Garmin Connect todavía.</p>`;
      return;
    }

    let html = "";
    history.slice(0, 5).forEach(act => {
      const isFuerza = act.tipo === "Fuerza";
      const borderClass = isFuerza ? "fuerza" : "carrera";
      const tagClass = isFuerza ? "lime" : "cyan";
      
      let statsPills = `<span class="stat-chip">⏱️ ${Math.round(act.duracion_minutos)} min</span>`;
      if (act.distancia_km) statsPills += `<span class="stat-chip">📏 ${act.distancia_km} km</span>`;
      if (act.ritmo_medio) statsPills += `<span class="stat-chip">⚡ ${act.ritmo_medio}</span>`;
      if (act.frecuencia_cardiaca_media) statsPills += `<span class="stat-chip">❤️ ${Math.round(act.frecuencia_cardiaca_media)} ppm</span>`;
      if (act.efecto_aerobico) statsPills += `<span class="stat-chip">🫁 TE ${Number(act.efecto_aerobico).toFixed(1)}</span>`;
      if (act.calorias_activas) statsPills += `<span class="stat-chip">🔥 ${Math.round(act.calorias_activas)} kcal</span>`;
      
      html += `
        <div class="history-card-item ${borderClass}">
          <div class="history-card-header">
            <span class="label-caps">${act.fecha}</span>
            <span class="pill-tag ${tagClass}">${act.tipo}</span>
          </div>
          <div class="history-title-row">
            <span class="headline-sm">${act.nombre || 'Sesión de ' + act.tipo}</span>
          </div>
          <div class="history-stat-chips">
            ${statsPills}
          </div>
        </div>
      `;
    });
    elMetricsHistoryList.innerHTML = html;
  }
}

// Profile Workout Rules & Preference Selectors
state.prefFuerzaDays = 3;
state.prefCarreraDays = 2;

function updateEquipChip(checkboxEl) {
  if (!checkboxEl) return;
  const chipLabel = checkboxEl.closest(".equip-chip");
  if (chipLabel) {
    if (checkboxEl.checked) {
      chipLabel.classList.add("active");
    } else {
      chipLabel.classList.remove("active");
    }
  }
}

function cargarPreferenciasGuardadas() {
  const savedStr = localStorage.getItem("user_workout_preferences");
  if (!savedStr) return;
  try {
    const prefs = JSON.parse(savedStr);
    if (prefs.fuerzaDays) setFuerzaPreference(parseInt(prefs.fuerzaDays));
    if (prefs.carreraDays) setCarreraPreference(parseInt(prefs.carreraDays));
    
    if (prefs.maxCalidad !== undefined) {
      const elMax = document.getElementById("pref-max-calidad");
      if (elMax) elMax.checked = !!prefs.maxCalidad;
    }
    
    if (prefs.equipment) {
      const elMan = document.getElementById("equip-mancuernas");
      const elCin = document.getElementById("equip-cintas");
      const elWat = document.getElementById("equip-watch");
      
      if (elMan) { elMan.checked = !!prefs.equipment.mancuernas5kg; updateEquipChip(elMan); }
      if (elCin) { elCin.checked = !!prefs.equipment.cintas; updateEquipChip(elCin); }
      if (elWat) { elWat.checked = !!prefs.equipment.appleWatch; updateEquipChip(elWat); }
    }
  } catch (e) {
    console.error("Error loading saved workout preferences:", e);
  }
}

function setFuerzaPreference(days) {
  state.prefFuerzaDays = days;
  const btns = document.querySelectorAll(".pref-fuerza-btn");
  btns.forEach(b => {
    if (parseInt(b.getAttribute("data-val")) === days) {
      b.classList.add("active");
    } else {
      b.classList.remove("active");
    }
  });
}

function setCarreraPreference(days) {
  state.prefCarreraDays = days;
  const btns = document.querySelectorAll(".pref-carrera-btn");
  btns.forEach(b => {
    if (parseInt(b.getAttribute("data-val")) === days) {
      b.classList.add("active");
    } else {
      b.classList.remove("active");
    }
  });
}

function guardarPreferenciasEntrenamiento() {
  const maxCalidad = document.getElementById("pref-max-calidad")?.checked ?? true;
  const hasMancuernas = document.getElementById("equip-mancuernas")?.checked ?? true;
  const hasCintas = document.getElementById("equip-cintas")?.checked ?? true;
  const hasWatch = document.getElementById("equip-watch")?.checked ?? true;

  const userPrefs = {
    fuerzaDays: state.prefFuerzaDays,
    carreraDays: state.prefCarreraDays,
    maxCalidad: maxCalidad,
    equipment: {
      mancuernas5kg: hasMancuernas,
      cintas: hasCintas,
      appleWatch: hasWatch
    }
  };

  localStorage.setItem("user_workout_preferences", JSON.stringify(userPrefs));
  
  // Clear cached recommendation so dashboard re-evaluates immediately with new preferences
  localStorage.removeItem("cached_recommendation");
  localStorage.removeItem("cached_recommendation_date");

  // Re-render metrics tab with new target goals
  if (state.history) {
    renderMetricsTab(state.history, state.lastCoachText || "");
  }

  // Refresh recommendation on dashboard
  fetchRecommendation();

  showSuccessBanner("✨ Reglas y preferencias de entrenamiento guardadas.");
}

// Assisted Strength Workout Video Demonstration Engine
const EXERCISE_MEDIA_MAP = [
  {
    keywords: ["zancada", "lunge"],
    gif: "https://raw.githubusercontent.com/yuhonas/free-exercise-db/main/exercises/Dumbbell_Lunges/0.jpg",
    animClass: "anim-lunge",
    muscle: "CUÁDRICEPS Y GLÚTEOS",
    tempo: "3s Bajada • 1s Pausa • 1s Empuje",
    cues: "Mantén el torso erguido. La rodilla trasera desciende rozando el suelo."
  },
  {
    keywords: ["sentadilla", "squat", "goblet"],
    gif: "https://raw.githubusercontent.com/yuhonas/free-exercise-db/main/exercises/Goblet_Squat/0.jpg",
    animClass: "anim-squat",
    muscle: "TREN INFERIOR • GLÚTEOS",
    tempo: "3s Bajar • 1s Pausa • 1s Subir",
    cues: "Peso en talones, rodillas alineadas con las puntas de los pies."
  },
  {
    keywords: ["peso muerto", "deadlift", "puente", "hip thrust"],
    gif: "https://raw.githubusercontent.com/yuhonas/free-exercise-db/main/exercises/Barbell_Glute_Bridge/0.jpg",
    animClass: "anim-squat",
    muscle: "CADENA POSTERIOR • GLÚTEO",
    tempo: "3s Bajar • 1s Apretar Glúteo",
    cues: "Empuja la cadera atrás manteniendo la columna totalmente neutra."
  },
  {
    keywords: ["press", "hombro", "militar", "elevaciones"],
    gif: "https://raw.githubusercontent.com/yuhonas/free-exercise-db/main/exercises/Dumbbell_Shoulder_Press/0.jpg",
    animClass: "anim-press",
    muscle: "EMPUJE • DELTOIDES Y TRÍCEPS",
    tempo: "1s Empujar • 3s Controlar Bajada",
    cues: "Abdomen tenso, empuja vertical sin arquear la zona lumbar."
  },
  {
    keywords: ["remo", "row", "pull"],
    gif: "https://raw.githubusercontent.com/yuhonas/free-exercise-db/main/exercises/Bent_Over_Two-Dumbbell_Row/0.jpg",
    animClass: "anim-row",
    muscle: "TRACCIÓN • DORSAL Y ESCÁPULAS",
    tempo: "1s Tirar • 1s Apretar Escápulas",
    cues: "Tracciona el codo hacia la cadera apretando las escápulas atrás."
  },
  {
    keywords: ["plancha", "plank", "core", "bicho", "escaladores"],
    gif: "https://raw.githubusercontent.com/yuhonas/free-exercise-db/main/exercises/Plank/0.jpg",
    animClass: "anim-plank",
    muscle: "CORE • ESTABILIZACIÓN ABDOMINAL",
    tempo: "Tensión Isométrica Constante",
    cues: "Alinea cabeza, pelvis y tobillos. Aprieta fuertemente abdomen y glúteos."
  }
];

function updateGuidedVideo(exerciseName, exerciseDesc) {
  const videoCard = document.getElementById("guided-video-card");
  const canvasEl = document.getElementById("guided-biomechanics-canvas");
  const imgEl = document.getElementById("guided-exercise-img");
  const muscleEl = document.getElementById("guided-muscle-name");
  const tempoEl = document.getElementById("guided-tempo-text");
  const descEl = document.getElementById("guided-exercise-desc");
  
  if (!videoCard) return;

  videoCard.style.display = "flex";

  const wrapperEl = document.querySelector(".guided-video-wrapper");

  if (state.currentWorkout && state.currentWorkout.tipo_sesion === "Yoga") {
    if (wrapperEl) wrapperEl.style.background = "#f9f9fb";
    if (muscleEl) muscleEl.textContent = "YOGA • FLEXIBILIDAD Y CONEXIÓN";
    if (tempoEl) tempoEl.textContent = "Respiración Controlada (Pranayama)";
    if (descEl) descEl.textContent = exerciseDesc || "Mantén la postura respirando con calma.";

    const currentEx = state.currentWorkout.ejercicios[guided.exIndex];
    if (currentEx && currentEx.gif_url) {
      if (imgEl) {
        imgEl.src = currentEx.gif_url;
        imgEl.style.objectFit = "contain";
        imgEl.style.padding = "12px";
        imgEl.style.display = "block";
      }
      if (canvasEl) {
        canvasEl.style.display = "none";
      }
      return;
    }
  } else {
    if (wrapperEl) wrapperEl.style.background = "#000000";
    if (imgEl) {
      imgEl.style.objectFit = "cover";
      imgEl.style.padding = "0";
    }
  }


  const nameLower = (exerciseName || "").toLowerCase();

  let match = EXERCISE_MEDIA_MAP.find(item => item.keywords.some(k => nameLower.includes(k)));

  if (!match) {
    match = {
      gif: "https://raw.githubusercontent.com/yuhonas/free-exercise-db/main/exercises/Goblet_Squat/0.jpg",
      animClass: "anim-squat",
      muscle: "FULL-BODY • RESISTENCIA",
      tempo: "3s Bajada • 1s Pausa • 1s Empuje",
      cues: exerciseDesc || "Mantén la postura erguida y tensión constante con tus pesas o cintas."
    };
  }

  if (tempoEl) tempoEl.textContent = match.tempo;
  if (descEl) descEl.textContent = exerciseDesc || match.cues;
  if (muscleEl) muscleEl.textContent = match.muscle;

  if (canvasEl) {
    canvasEl.style.display = "flex";
    canvasEl.className = `biomechanics-canvas ${match.animClass}`;
  }

  if (match.gif && imgEl) {
    imgEl.src = match.gif;
    imgEl.style.display = "block";
    imgEl.onload = () => { imgEl.style.display = "block"; };
    imgEl.onerror = () => { imgEl.style.display = "none"; };
  } else if (imgEl) {
    imgEl.style.display = "none";
  }
}

function openExerciseVideoModal(arg1, arg2, arg3) {
  let name = "";
  let desc = "";
  let exData = null;

  if (typeof arg1 === "number") {
    const list = window.currentRoutineExercises || (state.currentWorkout ? state.currentWorkout.ejercicios : null);
    if (list && list[arg1]) {
      exData = list[arg1];
    }
  } else if (typeof arg1 === "object" && arg1 !== null) {
    exData = arg1;
  } else if (typeof arg1 === "string") {
    name = decodeURIComponent(arg1 || '');
    desc = decodeURIComponent(arg2 || '');
    try {
      if (arg3) exData = JSON.parse(decodeURIComponent(arg3));
    } catch (e) {
      console.error("Error parsing exercise details:", e);
    }
  }

  if (exData) {
    name = exData.nombre || exData.name || name;
    desc = exData.descripcion || desc;
  }

  const modal = document.getElementById("exercise-video-modal");
  const titleEl = document.getElementById("modal-video-title");
  const canvasEl = document.getElementById("modal-biomechanics-canvas");
  const imgEl = document.getElementById("modal-exercise-img");
  const videoEl = document.getElementById("modal-exercise-video");
  const muscleEl = document.getElementById("modal-muscle-name");
  const tempoEl = document.getElementById("modal-video-tempo");
  const cuesEl = document.getElementById("modal-video-cues");

  if (!modal) return;

  if (titleEl) titleEl.textContent = name;

  const nameLower = (name || "").toLowerCase();
  let match = EXERCISE_MEDIA_MAP.find(item => item.keywords.some(k => nameLower.includes(k)));

  const gifUrl = exData?.gif_url || (match ? match.gif : "");
  const videoUrl = exData?.video_url || null;
  const targetMuscle = exData?.target_muscle || (match ? match.muscle : "TREN INFERIOR Y SUPERIOR");
  const instructions = exData?.instructions;
  const tips = exData?.tips || desc || (match ? match.cues : "");

  const isYogaSession = state.currentWorkout && state.currentWorkout.tipo_sesion === "Yoga";

  if (isYogaSession) {
    if (muscleEl) muscleEl.textContent = `🧘‍♀️ TIPO: YOGA / FLEXIBILIDAD`;
    if (tempoEl) tempoEl.textContent = "Respiración Controlada Consciente";
    if (canvasEl) canvasEl.style.display = "none";
  } else {
    if (muscleEl) muscleEl.textContent = `🎯 MÚSCULO: ${targetMuscle.toUpperCase()}`;
    if (tempoEl) tempoEl.textContent = match ? match.tempo : "3s Bajada • 1s Pausa • 1s Empuje";
    if (canvasEl) {
      canvasEl.style.display = "flex";
      canvasEl.className = `biomechanics-canvas ${match ? match.animClass : 'anim-squat'}`;
    }
  }

  // ── Media priority: real video > image > SVG canvas ──────────────────────
  function _showVideo(url) {
    if (!videoEl) return;
    videoEl.src = url;
    videoEl.style.display = "block";
    if (imgEl) imgEl.style.display = "none";
    if (canvasEl) canvasEl.style.display = "none";
    videoEl.load();
    videoEl.play().catch(() => {});
  }

  function _showImage(url) {
    if (!imgEl) return;
    _stopStravaFrameAnim();

    const frame0 = url;
    const frame1 = url.includes("/0.jpg") ? url.replace("/0.jpg", "/1.jpg") : null;
    let showingFrame1 = false;

    imgEl.src = frame0;
    imgEl.style.display = "block";
    imgEl.style.opacity = "1";
    imgEl.style.transition = "opacity 0.25s ease-in-out";
    if (videoEl) videoEl.style.display = "none";
    if (canvasEl) canvasEl.style.display = "none";
    imgEl.style.background = "#F7F7FA";
    imgEl.style.padding = "0";
    imgEl.style.objectFit = "contain";

    // Animate 2-frame Strava-style start <-> contraction sequence
    if (frame1) {
      const preload = new Image();
      preload.src = frame1;
      _stravaFrameInterval = setInterval(() => {
        if (!imgEl || imgEl.style.display === "none") return;
        showingFrame1 = !showingFrame1;
        imgEl.style.opacity = "0.82";
        setTimeout(() => {
          imgEl.src = showingFrame1 ? frame1 : frame0;
          imgEl.style.opacity = "1";
          if (tempoEl) {
            tempoEl.textContent = showingFrame1
              ? "🔥 CONTRACCIÓN MÁXIMA • 1s Pausa"
              : "⚡ FASE EXCÉNTRICA • 3s Controlado";
          }
        }, 120);
      }, 1250);
    }

    imgEl.onerror = () => {
      _stopStravaFrameAnim();
      imgEl.style.display = "none";
      if (canvasEl) canvasEl.style.display = "flex";
    };
  }

  // Media priority: real video > gif/photo > Articulated SVG fallback
  _stopStravaFrameAnim();
  _guidedPhotoUrl = gifUrl || "";
  _guidedShowPhoto = Boolean(gifUrl || videoUrl);
  const animClass = match ? match.animClass : "anim-squat";
  const toggleBtn = document.getElementById("btn-toggle-ex-photo");
  if (toggleBtn) toggleBtn.style.display = _guidedPhotoUrl ? "inline-block" : "none";
  if (toggleBtn) toggleBtn.textContent = _guidedShowPhoto ? "🏃 Ver Muñeco" : "📷 Ver Foto";

  if (videoEl) { videoEl.pause(); videoEl.src = ""; videoEl.style.display = "none"; }
  if (imgEl)   imgEl.style.display = "none";

  if (videoUrl) {
    _showVideo(videoUrl);
    if (videoEl) {
      videoEl.onerror = () => {
        if (gifUrl) _showImage(gifUrl);
        else if (canvasEl) {
          canvasEl.dataset.anim = animClass;
          canvasEl.style.display = "flex";
          startStravaMotionRig(animClass);
        }
      };
    }
  } else if (gifUrl) {
    _showImage(gifUrl);
  } else if (canvasEl) {
    canvasEl.dataset.anim = animClass;
    canvasEl.style.display = "flex";
    startStravaMotionRig(animClass);
  }

  // ── Instructions and tips ─────────────────────────────────────────────────
  function _renderCues(instructions, tips) {
    if (instructions && instructions.length > 0) {
      let stepsHtml = `<span class="label-caps" style="color: var(--secondary); display: block; margin-bottom: 6px;">TÉCNICA PASO A PASO:</span><ol class="exercise-instructions-list">`;
      instructions.forEach(step => { stepsHtml += `<li>${step}</li>`; });
      stepsHtml += `</ol>`;
      if (tips) {
        stepsHtml += `<div style="margin-top: 10px; padding-top: 8px; border-top: 1px solid var(--border-glass);"><span class="label-caps" style="color: var(--primary); display: block; margin-bottom: 2px;">CONSEJO DE TÉCNICA:</span><p class="body-sm" style="margin: 0; color: var(--on-surface); line-height:1.4;">${tips}</p></div>`;
      }
      if (cuesEl) cuesEl.innerHTML = stepsHtml;
    } else {
      if (cuesEl) cuesEl.textContent = tips || "Mantén la postura erguida y tensión constante con tus pesas de 5kg o cintas.";
    }
  }

  _renderCues(instructions, tips);

  // ── Lazy-fetch full detail if exercise_id available and not yet enriched ──
  const exerciseId = exData?.exercise_id;
  if (exerciseId && (!videoUrl || !instructions || instructions.length === 0)) {
    const cacheKey = `edb_detail_${exerciseId}`;
    const cached = localStorage.getItem(cacheKey);
    if (cached) {
      try {
        const detail = JSON.parse(cached);
        if (!videoUrl && detail.videoUrl) _showVideo(detail.videoUrl);
        if ((!instructions || instructions.length === 0) && detail.instructions) {
          const tips2 = (detail.exerciseTips || [])[0] || tips;
          _renderCues(detail.instructions, tips2);
        }
      } catch(e) {}
    } else {
      aaronfitAuthFetch(`/ejercicio-detalle/${exerciseId}`)
        .then(r => r.json())
        .then(res => {
          if (res.status === "ok" && res.data) {
            const detail = res.data;
            localStorage.setItem(cacheKey, JSON.stringify(detail));
            // Only update if modal still open for this exercise
            if (document.getElementById("modal-video-title")?.textContent === name) {
              if (!videoUrl && detail.videoUrl) _showVideo(detail.videoUrl);
              if ((!instructions || instructions.length === 0) && detail.instructions) {
                const tips2 = (detail.exerciseTips || [])[0] || tips;
                _renderCues(detail.instructions, tips2);
              }
            }
          }
        })
        .catch(e => console.warn("[EDB] lazy detail fetch failed:", e));
    }
  }

  modal.style.display = "flex";
  if (window.lucide) lucide.createIcons();
}


function closeExerciseVideoModal() {
  const modal = document.getElementById("exercise-video-modal");
  if (modal) modal.style.display = "none";
  const videoEl = document.getElementById("modal-exercise-video");
  if (videoEl) { videoEl.pause(); videoEl.src = ""; }
}

// ============================================================
// GARMIN CONNECT DIRECT SYNC UI
// ============================================================
function isGarminReadonlyActive() {
  return Boolean(
    window._garminReadonlyMode ||
    (_latestWeeklyPlan && _latestWeeklyPlan.garmin_readonly)
  );
}

function applyGarminReadonlyButtonState(btn, isReadonly = isGarminReadonlyActive()) {
  if (!btn) return;
  btn.disabled = Boolean(isReadonly);
  btn.setAttribute("aria-disabled", isReadonly ? "true" : "false");
  btn.title = isReadonly ? "Garmin está en modo solo lectura. No se pueden enviar entrenamientos" : "";
  btn.style.opacity = isReadonly ? "0.55" : "";
  btn.style.cursor = isReadonly ? "not-allowed" : "";
}

function syncGarminReadonlyButtons() {
  const isReadonly = isGarminReadonlyActive();
  const seen = new Set();
  const targets = [
    document.getElementById("btn-sync-week-garmin"),
    document.getElementById("btn-send-garmin-fuerza"),
    document.getElementById("btn-send-garmin-carrera"),
    ...document.querySelectorAll('[data-garmin-write-btn="true"]'),
  ];
  for (const btn of targets) {
    if (!btn || seen.has(btn)) continue;
    seen.add(btn);
    applyGarminReadonlyButtonState(btn, isReadonly);
  }
}

async function checkGarminStatus() {
  try {
    const res = await aaronfitAuthFetch("/api/garmin/status");
    if (!res.ok) return;
    const data = await res.json();
    window._garminReadonlyMode = Boolean(data.readonly);
    updateGarminUI(data.connected, data.profile, data.write_connected, data.readonly);
  } catch (e) {
    console.warn("Garmin status check failed:", e);
  }
}

function updateGarminUI(connected, profile, writeConnected = false, readonly = false) {
  state.garminConnected = !!connected;
  const isReadonly = Boolean(readonly || window._garminReadonlyMode);
  window._garminReadonlyMode = isReadonly;
  syncGarminReadonlyButtons();
  const dashDisBanner = document.getElementById("wellness-dash-disconnected-banner");
  if (dashDisBanner) {
    dashDisBanner.style.display = connected ? "none" : "flex";
  }

  const badge = document.getElementById("garmin-status-badge");
  const loginForm = document.getElementById("garmin-login-form");
  const connectedPanel = document.getElementById("garmin-connected-panel");
  const summaryText = document.getElementById("garmin-summary-text");
  const writeStatus = document.getElementById("garmin-write-status");

  if (!badge || !loginForm || !connectedPanel) return;

  if (connected) {
    badge.textContent = isReadonly ? "Solo lectura" : (writeConnected ? "Lectura + Reloj OK" : "Lectura Activa");
    badge.style.background = isReadonly ? "rgba(180, 83, 9, 0.14)" : "rgba(0, 174, 239, 0.18)";
    badge.style.color = isReadonly ? "#B45309" : "#00AEEF";
    connectedPanel.style.display = "flex";
    loginForm.style.display = writeConnected ? "none" : "flex";
    if (writeStatus) {
      writeStatus.textContent = isReadonly
        ? "🔒 MODO SOLO LECTURA ACTIVO (AARONFIT_GARMIN_READONLY=1)"
        : (writeConnected
            ? "✅ ENVÍO AUTOMÁTICO AL RELOJ ACTIVO"
            : "ENVÍO AUTOMÁTICO AL RELOJ: INICIA SESIÓN CON TU CUENTA GARMIN");
    }
    if (profile && profile.nombre && summaryText) {
      const vo2 = profile.vo2max_carrera ? ` • VO2 Máx: ${profile.vo2max_carrera}` : "";
      const peso = profile.peso_kg ? ` • Peso Garmin: ${profile.peso_kg} kg` : "";
      summaryText.textContent = `Vinculado como ${profile.nombre}${peso}${vo2}. Tus entrenamientos y métricas se analizan automáticamente.`;
    }
  } else {
    badge.textContent = "Desconectado";
    badge.style.background = "rgba(255, 255, 255, 0.08)";
    badge.style.color = "var(--text-secondary)";
    loginForm.style.display = "flex";
    connectedPanel.style.display = "none";
  }
}

async function saveGarminPersonalKey() {
  const keyEl = document.getElementById("garmin-apikey-input");
  const key = keyEl ? keyEl.value.trim() : "";
  if (!key || !key.startsWith("GCDC_")) {
    showSuccessBanner("⚠️ Introduce una clave válida que empiece por GCDC_");
    return;
  }
  showLoading(true, "Validando clave de Garmin Connect...");
  try {
    const res = await aaronfitAuthFetch("/api/garmin/set-key", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ api_key: key })
    });
    const data = await res.json();
    if (data.status === "connected") {
      showSuccessBanner("✅ ¡Garmin Connect conectado!");
      await checkGarminStatus();
      if (typeof loadMultiDeviceProviders === "function") await loadMultiDeviceProviders();
      await initApp();
      await loadWeeklyPlanAndRaceGoal();
    } else {
      showSuccessBanner(`⚠️ ${data.message || "Error validando clave."}`);
    }
  } catch (e) {
    showSuccessBanner("⚠️ Error de red conectando Garmin.");
  } finally {
    showLoading(false);
  }
}

async function connectGarminAccount() {
  const emailEl = document.getElementById("garmin-email-input");
  const passEl = document.getElementById("garmin-password-input");
  const btn = document.getElementById("btn-garmin-login");
  const mfaBox = document.getElementById("garmin-mfa-box");
  if (!emailEl || !passEl) return;

  const email = emailEl.value.trim();
  const password = passEl.value;
  if (!email || !password) {
    showSuccessBanner("⚠️ Introduce tu email y contraseña de Garmin Connect.");
    return;
  }

  if (btn) btn.textContent = "Conectando...";
  try {
    const res = await aaronfitAuthFetch("/api/garmin/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password })
    });
    const data = await res.json();
    if (data.status === "needs_mfa") {
      if (mfaBox) mfaBox.style.display = "flex";
      showSuccessBanner("🔐 Garmin requiere código 2FA. Introdúcelo debajo.");
    } else if (data.status === "connected") {
      showSuccessBanner("✅ ¡Garmin Connect vinculado!");
      await checkGarminStatus();
      if (typeof loadMultiDeviceProviders === "function") await loadMultiDeviceProviders();
      await initApp();
      await loadWeeklyPlanAndRaceGoal();
    } else {
      showSuccessBanner(`⚠️ ${data.message || "Error al conectar con Garmin."}`);
    }
  } catch (e) {
    showSuccessBanner("⚠️ Error de red conectando con Garmin.");
  } finally {
    if (btn) btn.textContent = "Conectar Garmin Connect";
  }
}

async function importGarminTokens() {
  const inp = document.getElementById("garmin-token-import-input");
  const tokens = inp ? inp.value.trim() : "";
  if (!tokens) {
    showSuccessBanner("⚠️ Pega el token OAuth generado en tu PC.");
    return;
  }
  try {
    const res = await aaronfitAuthFetch("/api/garmin/import-tokens", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tokens })
    });
    const data = await res.json();
    if (data.status === "connected") {
      showSuccessBanner("✅ ¡Tokens OAuth de Garmin importados!");
      await checkGarminStatus();
      if (typeof loadMultiDeviceProviders === "function") await loadMultiDeviceProviders();
      await initApp();
      await loadWeeklyPlanAndRaceGoal();
    } else {
      showSuccessBanner(`⚠️ ${data.message || "Error importando tokens."}`);
    }
  } catch (e) {
    showSuccessBanner("⚠️ Error de red importando tokens de Garmin.");
  }
}

async function submitGarminMfa() {
  const mfaEl = document.getElementById("garmin-mfa-input");
  if (!mfaEl || !mfaEl.value.trim()) return;

  try {
    const res = await aaronfitAuthFetch("/api/garmin/mfa", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code: mfaEl.value.trim() })
    });
    const data = await res.json();
    if (data.status === "connected") {
      showSuccessBanner("✅ ¡Garmin Connect verificado!");
      await checkGarminStatus();
      if (typeof loadMultiDeviceProviders === "function") await loadMultiDeviceProviders();
      await initApp();
      await loadWeeklyPlanAndRaceGoal();
    } else {
      showSuccessBanner(`⚠️ ${data.message || "Código 2FA inválido."}`);
    }
  } catch (e) {
    showSuccessBanner("⚠️ Error verificando el código 2FA.");
  }
}

async function syncGarminNow() {
  try {
    showSuccessBanner("🔄 Sincronizando actividades, puente (Intervals.icu) y telemetría...");
    const res = await aaronfitAuthFetch("/api/garmin/sync?force=true");
    if (!res.ok) {
      let errMsg = "No se pudo sincronizar.";
      try {
        const errBody = await res.json();
        if (errBody && errBody.detail) errMsg = String(errBody.detail);
      } catch (_) {}
      showSuccessBanner(`⚠️ ${errMsg}`);
      return;
    }
    const data = await res.json();
    const syncStatus = String(data.sync_status || data.status || "ok");
    const newActs = Number(data.inserted_garmin || 0) + Number(data.inserted_providers || 0);
    const existingActs = Number(data.already_existing_garmin || 0);
    if (syncStatus === "throttled") {
      showSuccessBanner(`ℹ️ ${data.message || "Protección de cuota Garmin activa."}`);
      if (typeof loadMultiDeviceProviders === "function") await loadMultiDeviceProviders();
      return;
    }
    if (["auth_error", "network_error", "parse_error"].includes(syncStatus) && newActs === 0) {
      showSuccessBanner(`⚠️ ${data.message || "Error al sincronizar con Garmin Connect (" + syncStatus + ")."}`);
      if (typeof loadMultiDeviceProviders === "function") await loadMultiDeviceProviders();
      return;
    }
    if (syncStatus === "partial") {
      showSuccessBanner(`⚠️ ${data.message || "Sincronización parcial: revisa el historial."}`);
    } else if (syncStatus === "empty_from_garmin" && newActs === 0) {
      showSuccessBanner(`ℹ️ ${data.message || "Garmin Connect devolvió 0 actividades en la consulta."}`);
    } else if (newActs > 0) {
      showSuccessBanner(`✅ Sincronizado: ${newActs} actividades nuevas · Parámetros y plan actualizados.`);
    } else {
      showSuccessBanner(`✅ Al día (${existingActs} actividades ya existentes · telemetría actualizada).`);
    }
    _summitLoadedOnce = false;
    if (typeof _wellnessCache !== "undefined") {
      _wellnessCache.today = null;
      _wellnessCache.history = {};
    }
    await Promise.all([
      loadDashboardSummary(true),
      loadActivitiesFeed(),
      typeof loadWeeklyPlanAndRaceGoal === "function" ? loadWeeklyPlanAndRaceGoal() : Promise.resolve(),
      typeof loadWellnessToday === "function" ? loadWellnessToday(true) : Promise.resolve(),
      typeof loadSummitAnalytics === "function" ? loadSummitAnalytics() : Promise.resolve(),
      initApp(),
      typeof loadMultiDeviceProviders === "function" ? loadMultiDeviceProviders() : Promise.resolve(),
    ]);
    if (state.wellnessHistoryDays && _lastTabId === "tab-metrics") {
      await loadWellnessHistory(state.wellnessHistoryDays, true);
    }
  } catch (e) {
    showSuccessBanner("⚠️ Error de conexión al sincronizar.");
  }
}

async function sendWorkoutToGarminWatch() {
  if (isGarminReadonlyActive()) {
    showSuccessBanner("Garmin está en modo solo lectura. No se pueden enviar entrenamientos");
    syncGarminReadonlyButtons();
    return;
  }
  if (!state.currentWorkout) return;
  showLoading(true, "Enviando entrenamiento a Garmin Connect...");
  try {
    const res = await aaronfitAuthFetch("/api/garmin/send-workout", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(state.currentWorkout)
    });
    const data = await res.json();
    if (data.status === "sent" || data.status === "already_scheduled") {
      state.currentWorkout.enviado_al_reloj = true;
      showSuccessBanner(`⌚ ${data.message}`);
      renderWorkout(state.currentWorkout);
    } else if (data.status === "needs_review") {
      showSuccessBanner(`⚠️ ${data.message}`);
    } else if (data.status === "needs_garmin_login") {
      showSuccessBanner(`🔐 ${data.message}`);
      switchTab("tab-profile");
    } else {
      showSuccessBanner(`⚠️ ${data.message || "Error sincronizando con Garmin Connect."}`);
    }
  } catch (e) {
    showSuccessBanner("⚠️ Error enviando el entrenamiento a Garmin Connect.");
  } finally {
    showLoading(false);
  }
}

// ============================================================
// WEEKLY GARMIN PLANNER & TARGET RACE GOAL
// ============================================================
async function loadWeeklyPlanAndRaceGoal() {
  try {
    const res = await aaronfitAuthFetch("/api/plan-semanal");
    if (!res.ok) return;
    const plan = await res.json();
    renderWeeklyPlan(plan);
  } catch (e) {
    console.warn("Weekly plan load failed:", e);
  }
}

function renderWeeklyPlan(plan) {
  const m = plan.metrics || {};
  const trendEl = document.getElementById("dashboard-trend-val");
  const paceEl = document.getElementById("dashboard-pace-val");
  const kmBadge = document.getElementById("weekly-plan-km-badge");
  const listEl = document.getElementById("weekly-plan-list");
  const banner = document.getElementById("race-goal-banner");
  const titleEl = document.getElementById("race-goal-title");

  if (trendEl) trendEl.textContent = m.tendencia_label || "En Ascenso";
  if (paceEl) paceEl.textContent = m.ritmo_medio_garmin || "5:35 min/km";
  if (kmBadge) kmBadge.textContent = `${plan.objetivo_km_carrera || 0} km obj.`;

  const race = plan.carrera_objetivo;
  if (race && race.activo && banner) {
    banner.style.display = "block";
    if (titleEl) titleEl.textContent = `Objetivo: ${race.nombre}`;
    const bName = document.getElementById("race-banner-name");
    const bDays = document.getElementById("race-banner-days");
    const bPhase = document.getElementById("race-banner-phase");
    if (bName) bName.textContent = `🏁 ${race.nombre} (${race.distancia_km} km)`;
    if (bDays) {
      const d = m.dias_para_carrera;
      bDays.textContent = d !== null && d !== undefined ? (d >= 0 ? `Faltan ${d} días` : "Completada") : race.fecha;
    }
    if (bPhase) bPhase.textContent = `Fase actual: ${m.fase_actual}`;
  } else if (banner) {
    banner.style.display = "none";
    if (titleEl) titleEl.textContent = m.fase_actual || "Tendencia Ascendente";
  }

  if (listEl && Array.isArray(plan.dias)) {
    let html = "";
    plan.dias.forEach(d => {
      const isFuerza = d.tipo === "Fuerza";
      const isCarrera = d.tipo === "Carrera" || d.tipo === "Carrera Objetivo";
      const accent = isCarrera ? "#16A34A" : isFuerza ? "#FF5500" : "var(--text-muted)";
      const todayBorder = d.es_hoy ? `border: 1.5px solid ${accent}; background: #FFF7F3;` : "border: 1px solid var(--border-glass); background: var(--surface-dim);";
      const clickable = (isFuerza || isCarrera) ? `onclick="iniciarGeneracionEntrenamiento('${isFuerza ? 'Fuerza' : 'Carrera'}')" style="cursor:pointer; ${todayBorder} border-radius:14px; padding:10px 12px; display:flex; flex-direction:column; gap:4px;"` : `style="${todayBorder} border-radius:14px; padding:10px 12px; display:flex; flex-direction:column; gap:4px;"`;

      html += `
        <div ${clickable}>
          <div style="display:flex; justify-content:space-between; align-items:center; gap:6px;">
            <div style="display:flex; align-items:center; gap:6px;">
              <span class="label-caps" style="color:${accent}; font-size:0.72rem;">${d.dia}${d.es_hoy ? " • HOY" : ""}</span>
              ${d.opcional ? `<span class="label-caps" style="background:rgba(255,85,0,0.12); color:#C23B00; padding:2px 6px; border-radius:6px; font-size:0.62rem;">OPCIONAL</span>` : ""}
            </div>
            ${d.completado ? `<span class="label-caps" style="color:#0077CC; font-size:0.68rem;">✓ Garmin</span>` : (d.duracion_min > 0 ? `<span class="body-xs tabular-num" style="color:var(--text-muted);">${d.duracion_min} min</span>` : "")}
          </div>
          <div style="font-weight:700; font-size:0.9rem; color: var(--on-surface);">${d.titulo}</div>
          <div style="font-size:0.76rem; color:var(--text-secondary);">${d.detalle}</div>
        </div>
      `;
    });
    listEl.innerHTML = html;

    // 1. Render Stride Weekly Calendar Strip (L M X J V S D) with inline expandable day panel
    const weekStripEl = document.getElementById("stride-week-strip");
    if (weekStripEl) {
      const dayLetters = ["L", "M", "X", "J", "V", "S", "D"];
      weekStripEl.innerHTML = plan.dias.map((d, idx) => {
        const letter = dayLetters[idx] || (d.dia || "").slice(0, 1).toUpperCase();
        const dayNum = (d.fecha || "").split("-")[2] ? parseInt(d.fecha.split("-")[2], 10) : (idx + 1);
        const cls = [
          "stride-day-col",
          d.es_hoy ? "is-today" : "",
          _selectedHomeWeekIdx === idx ? "is-selected" : "",
          d.completado ? "is-done" : (d.tipo !== "Descanso" ? "is-planned" : "")
        ].filter(Boolean).join(" ");
        return `
          <button type="button" class="${cls}" onclick="toggleHomeWeekDay(${idx})" aria-label="${d.dia} ${dayNum}: ${d.titulo}">
            <span class="stride-day-letter">${letter}</span>
            <span class="stride-day-num">${dayNum}</span>
            <span class="stride-day-dot"></span>
          </button>
        `;
      }).join("");
    }

    // 2. Enhance Stride Dark Hero Card with today's planned session if available
    const todayDay = plan.dias.find(d => d.es_hoy);
    if (todayDay) {
      const hTitle = document.getElementById("stride-hero-title");
      const hSub = document.getElementById("stride-hero-subtitle");
      const hBadge = document.getElementById("stride-hero-badge");
      const hPlay = document.getElementById("stride-hero-play-btn");
      const todayIdx = plan.dias.indexOf(todayDay);
      if (hTitle) hTitle.textContent = todayDay.titulo || hTitle.textContent;
      const metricsParts = [];
      if (todayDay.distancia_km > 0) metricsParts.push(`${todayDay.distancia_km} km`);
      if (todayDay.duracion_min > 0) metricsParts.push(`${todayDay.duracion_min} min`);
      if (hSub) {
        if (todayDay.overlap_message) {
          hSub.textContent = todayDay.overlap_message;
          hSub.style.display = "block";
        } else if (metricsParts.length > 0) {
          hSub.textContent = metricsParts.join(" · ");
          hSub.style.display = "block";
        } else {
          hSub.textContent = "";
          hSub.style.display = "none";
        }
      }
      if (hBadge) {
        const horaStr = String(todayDay.hora || todayDay.start_time || "").trim();
        if (todayDay.completado && todayDay.estado_dia === "extra") {
          hBadge.textContent = "HOY · EXTRA REALIZADO";
        } else if (todayDay.completado) {
          hBadge.textContent = "HOY · ✓ COMPLETADO";
        } else if (todayDay.estado_dia === "sustituido") {
          hBadge.textContent = "HOY · SUSTITUIDO";
        } else {
          hBadge.textContent = horaStr ? `HOY · ${horaStr}` : "HOY";
        }
      }
      if (hPlay) {
        if (todayIdx >= 0 && todayDay.tipo !== "Descanso" && !todayDay.overlap_avoid_duplicate) {
          hPlay.style.display = "inline-flex";
          hPlay.onclick = () => startPlannedWorkout(todayIdx);
        } else {
          hPlay.style.display = "none";
        }
      }
      const heroCard = document.getElementById("stride-hero-card");
      if (heroCard) {
        const waveSvg = heroCard.querySelector(".stride-hero-wave-svg");
        if (waveSvg) {
          if (todayDay.tipo !== "Descanso" && Array.isArray(todayDay.phases) && todayDay.phases.length > 0) {
            const totalSec = todayDay.phases.reduce((s, p) => s + Math.max(30, Number(p.duration_seconds || 60)), 0) || 1;
            let curX = 0;
            const pts = ["M0 30"];
            todayDay.phases.forEach((p) => {
              const w = (Math.max(30, Number(p.duration_seconds || 60)) / totalSec) * 340;
              const isWork = p.type === "WORK" || /interval|tempo|serie|fartlek|velocidad|ritmo/i.test(p.name || "");
              const isWarmCool = p.type === "WARMUP" || p.type === "COOLDOWN";
              const y = isWork ? 8 : isWarmCool ? 28 : 22;
              const xEnd = Math.min(340, curX + w);
              pts.push(`L${(curX + 3).toFixed(1)} ${y} L${Math.max(curX + 3, xEnd - 3).toFixed(1)} ${y}`);
              curX = xEnd;
            });
            pts.push("L340 30");
            waveSvg.style.display = "block";
            waveSvg.innerHTML = `<defs><linearGradient id="strideWaveGradDyn" x1="0%" y1="0%" x2="100%" y2="0%"><stop offset="0%" stop-color="#E8532B"/><stop offset="100%" stop-color="#FF8A4C"/></linearGradient></defs><path d="${pts.join(" ")}" fill="none" stroke="url(#strideWaveGradDyn)" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>`;
          } else {
            waveSvg.style.display = "none";
          }
        }
        if (window.AaronCharts) window.AaronCharts.animate(heroCard);
      }
    }

    // 3. Render Stride "Siguiente" (lista en tarjeta blanca con filas de 2 líneas y chevron)
    const upNextWrap = document.getElementById("stride-up-next-wrap");
    const upNextCard = document.getElementById("stride-up-next-card");
    if (upNextWrap && upNextCard) {
      const todayIdx = plan.dias.findIndex(d => d.es_hoy);
      const upcoming = plan.dias
        .map((d, idx) => ({ d, idx }))
        .filter(({ d, idx }) => idx > todayIdx && d.tipo !== "Descanso")
        .slice(0, 3);

      if (upcoming.length > 0) {
        upNextWrap.style.display = "flex";
        upNextCard.innerHTML = upcoming.map(({ d, idx }) => {
          const dayShort = (d.dia || "").slice(0, 3);
          const dayNum = (d.fecha || "").split("-")[2] ? parseInt(d.fecha.split("-")[2], 10) : "";
          const metaParts = [`${dayShort} ${dayNum}`.trim()];
          if (d.distancia_km > 0) metaParts.push(`${d.distancia_km} km`);
          if (d.duracion_min > 0) metaParts.push(`${d.duracion_min} min`);
          return `
            <button type="button" class="stride-up-next-item stride-list-row" onclick="startPlannedWorkout(${idx})">
              <div style="flex:1; min-width:0; text-align:left;">
                <div style="font-weight:500; font-size:15px; line-height:1.3; color:#111111; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${d.titulo}</div>
                <div class="tabular-num" style="font-weight:400; font-size:13px; line-height:1.3; color:#625F59; margin-top:2px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${metaParts.join(" · ")}</div>
              </div>
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#625F59" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg>
            </button>
          `;
        }).join("");
      } else {
        upNextWrap.style.display = "none";
      }
    }
  }
  renderTrainingTab(plan);
}

function openUnifiedGoalForm() {
  if (typeof navigateTo === "function") {
    navigateTo(null, "/plan", "tab-training");
  }
  if (typeof switchTrainingSubView === "function") {
    switchTrainingSubView("full");
  }
  const card = document.getElementById("unified-plan-goal-card");
  if (card) {
    setTimeout(() => card.scrollIntoView({ behavior: "smooth", block: "center" }), 120);
  }
}

// ============================================================
// FASE 2 & 3: STRAVA ACTIVITY FEED, LEAFLET MAPS & SUMMIT ANALYTICS
// ============================================================
let _summitData = null;
let _detailMapInstance = null;

async function loadSummitAnalytics() {
  try {
    const res = await aaronfitAuthFetch("/api/analytics/summit");
    if (!res.ok) return;
    _summitData = await res.json();
    renderTrainingLogBubbles("Todo");
    renderFitnessFreshnessChart(_summitData.fitness_curve || []);
    renderSummitExplorations(_summitData);
    renderPersonalRecords(_summitData.personal_records || []);
    renderOfficialRecords(_summitData.official_records || []);
    loadSegmentsList();
    loadAnalyticsOverviewAndAI();
  } catch (e) {
    console.warn("Summit analytics load failed:", e);
  }
}

function renderSummitExplorations(summit) {
  if (!summit) return;
  const days = Array.isArray(summit.training_log) ? summit.training_log : [];
  const last14 = days.slice(-14);
  const prev14 = days.slice(-28, -14);

  let km14 = 0, kmPrev14 = 0;
  let minRun = 0, minBike = 0, minStr = 0;

  last14.forEach(d => {
    (d.entries || []).forEach(e => {
      km14 += Number(e.km || 0);
      if (e.sport_type === "Carrera") minRun += Number(e.min || 0);
      else if (e.sport_type === "Ciclismo") minBike += Number(e.min || 0);
      else if (e.sport_type === "Fuerza") minStr += Number(e.min || 0);
    });
  });
  prev14.forEach(d => {
    (d.entries || []).forEach(e => { kmPrev14 += Number(e.km || 0); });
  });

  const elVolKm = document.getElementById("summit-exp-vol-km");
  const elVolDelta = document.getElementById("summit-exp-vol-delta");
  const elVolSvg = document.getElementById("summit-exp-vol-svg");
  if (elVolKm) elVolKm.textContent = km14.toFixed(1);
  if (elVolDelta) {
    if (kmPrev14 > 0) {
      const pct = Math.round(((km14 - kmPrev14) / kmPrev14) * 100);
      elVolDelta.textContent = `${pct >= 0 ? "+" : ""}${pct}%`;
    } else {
      elVolDelta.textContent = "14 días";
    }
  }
  if (elVolSvg) {
    if (km14 <= 0 || last14.length < 2) {
      elVolSvg.innerHTML = `<div class="body-xs" style="color:rgba(255,255,255,0.65); padding-top:12px;">Sin datos de volumen en los últimos 14 días.</div>`;
    } else {
      const dayKms = last14.map(d => (d.entries || []).reduce((s, e) => s + Number(e.km || 0), 0));
      const maxK = Math.max(0.5, ...dayKms);
      const W = 280, H = 48, pad = 4;
      const pts = dayKms.map((v, i) => {
        const x = pad + (i / (dayKms.length - 1)) * (W - pad * 2);
        const y = H - pad - (v / maxK) * (H - pad * 2);
        return `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`;
      }).join(" ");
      const area = `${pts} L${W - pad},${H - pad} L${pad},${H - pad} Z`;
      elVolSvg.innerHTML = `
        <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="width:100%; height:100%;">
          <defs>
            <linearGradient id="expDarkGrad" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stop-color="#EE5A2B" stop-opacity="0.45"/>
              <stop offset="100%" stop-color="#EE5A2B" stop-opacity="0.02"/>
            </linearGradient>
          </defs>
          <path d="${area}" fill="url(#expDarkGrad)"/>
          <path d="${pts}" fill="none" stroke="#EE5A2B" stroke-width="2.2" stroke-linecap="round"/>
        </svg>
      `;
    }
  }

  // Effort breakdown (Carrera / Ciclismo / Fuerza)
  const totalMin = Math.max(1, minRun + minBike + minStr);
  const pRun = Math.round((minRun / totalMin) * 100);
  const pBike = Math.round((minBike / totalMin) * 100);
  const pStr = Math.max(0, 100 - pRun - pBike);
  const elEffTot = document.getElementById("summit-exp-eff-total");
  const elEffBar = document.getElementById("summit-exp-eff-bar");
  const elEffLeg = document.getElementById("summit-exp-eff-legend");
  if (elEffTot) elEffTot.textContent = `${Math.round(minRun + minBike + minStr)} min`;
  if (elEffBar) {
    elEffBar.innerHTML = (minRun + minBike + minStr) > 0
      ? `
        ${pRun > 0 ? `<div style="width:${pRun}%; background:#15803D;"></div>` : ""}
        ${pBike > 0 ? `<div style="width:${pBike}%; background:#0077CC;"></div>` : ""}
        ${pStr > 0 ? `<div style="width:${pStr}%; background:#EE5A2B;"></div>` : ""}
      `
      : `<div style="width:100%; background:#ECECEA;"></div>`;
  }
  if (elEffLeg) {
    elEffLeg.innerHTML = `
      <span><strong style="color:#15803D;">●</strong> Carrera ${pRun}%</span>
      <span><strong style="color:#0077CC;">●</strong> Ciclismo ${pBike}%</span>
      <span><strong style="color:#C83E00;">●</strong> Fuerza ${pStr}%</span>
    `;
  }

  // Weekly ring from _latestWeeklyPlan
  const plan = _latestWeeklyPlan;
  const elRingArc = document.getElementById("summit-exp-ring-arc");
  const elRingPct = document.getElementById("summit-exp-ring-pct");
  const elRingRem = document.getElementById("summit-exp-ring-rem");
  const elRingSub = document.getElementById("summit-exp-ring-sub");
  const elRingSt = document.getElementById("summit-exp-ring-status");
  if (plan && plan.weekly_compliance) {
    const pct = Math.min(100, Math.max(0, Number(plan.weekly_compliance.overall_pct || 0)));
    const circ = 326.7;
    if (elRingArc) elRingArc.style.strokeDashoffset = (circ - (pct / 100) * circ).toFixed(1);
    if (elRingPct) elRingPct.textContent = `${pct}%`;
    const gRun = Number((plan.goals && plan.goals.goal_run_km) || plan.objetivo_km_carrera || 20);
    const pRunKm = Number((plan.week_progress && plan.week_progress.run_km) || 0);
    const remKm = Math.max(0, gRun - pRunKm).toFixed(1);
    if (elRingRem) elRingRem.textContent = remKm > 0 ? `Faltan ${remKm} km` : "Objetivo cumplido";
    if (elRingSub) elRingSub.textContent = `${pRunKm.toFixed(1)} / ${gRun} km carrera`;
    if (elRingSt) elRingSt.textContent = plan.plan_type ? plan.plan_type.toUpperCase() : "ACTIVO";
  }
  if (window.AaronCharts) {
    const expRow = document.getElementById("summit-explorations-row");
    if (expRow) window.AaronCharts.animate(expRow);
  }
  renderStrideProgressPanel();
}

let _strideProgressRange = "week";
function setStrideProgressRange(range, btnEl) {
  _strideProgressRange = (range === "month" || range === "year") ? range : "week";
  document.querySelectorAll("#tab-metrics [data-prog-range]").forEach((b) => {
    b.classList.toggle("active", b.getAttribute("data-prog-range") === _strideProgressRange);
  });
  if (btnEl) btnEl.classList.add("active");
  renderStrideProgressPanel();
}

function renderStrideProgressPanel() {
  const panel = document.getElementById("stride-progress-panel");
  if (!panel) return;
  const days = _strideProgressRange === "year" ? 365 : _strideProgressRange === "month" ? 30 : 7;
  const now = new Date();
  const curStart = new Date(now);
  curStart.setDate(curStart.getDate() - days);
  const prevStart = new Date(curStart);
  prevStart.setDate(prevStart.getDate() - days);

  // Usar actividades reales ya cargadas en memoria (sin guardar nada nuevo)
  const rawActs = (typeof _feedActivitiesCache !== "undefined" && Array.isArray(_feedActivitiesCache) && _feedActivitiesCache.length > 0)
    ? _feedActivitiesCache
    : (Array.isArray(window._latestActivities) ? window._latestActivities : []);
  const parseDate = (a) => {
    const s = String(a.start_date || a.fecha || "").slice(0, 10);
    const d = s ? new Date(s + "T12:00:00") : null;
    return (d && !isNaN(d.getTime())) ? d : null;
  };
  const isRun = (a) => /carrera|run|trail/i.test(String(a.sport_type || a.tipo || ""));

  let curDist = 0, curMin = 0, prevDist = 0, prevMin = 0;
  rawActs.forEach((a) => {
    if (!isRun(a)) return;
    const dt = parseDate(a);
    if (!dt) return;
    const dkm = Number(a.distance_km || a.distancia_km || 0);
    const dmin = Number(a.duration_min || a.duracion_minutos || 0);
    if (dt >= curStart && dt <= now) {
      curDist += dkm;
      curMin += dmin;
    } else if (dt >= prevStart && dt < curStart) {
      prevDist += dkm;
      prevMin += dmin;
    }
  });

  // Fallback a training_log del _summitData si no había actividades en caché
  if (curDist === 0 && curMin === 0 && _summitData && Array.isArray(_summitData.training_log)) {
    _summitData.training_log.forEach((day) => {
      const dt = day.date ? new Date(day.date + "T12:00:00") : null;
      if (!dt || isNaN(dt.getTime())) return;
      (day.entries || []).forEach((e) => {
        if (!/carrera|run|trail/i.test(String(e.sport || ""))) return;
        const dkm = Number(e.km || 0);
        const dmin = Number(e.min || 0);
        if (dt >= curStart && dt <= now) {
          curDist += dkm;
          curMin += dmin;
        } else if (dt >= prevStart && dt < curStart) {
          prevDist += dkm;
          prevMin += dmin;
        }
      });
    });
  }

  const fmtPace = (sec) => {
    if (!sec || !Number.isFinite(sec)) return "—";
    const m = Math.floor(sec / 60);
    const s = Math.round(sec % 60);
    return `${m}:${String(s).padStart(2, "0")}`;
  };
  const fmtHrs = (mins) => {
    if (!mins || mins <= 0) return "0 h";
    const h = Math.floor(mins / 60);
    const m = Math.round(mins % 60);
    return h > 0 ? `${h}h ${String(m).padStart(2, "0")}m` : `${m} min`;
  };

  const curPaceSec = (curDist > 0.2 && curMin > 0) ? (curMin * 60) / curDist : 0;
  const prevPaceSec = (prevDist > 0.2 && prevMin > 0) ? (prevMin * 60) / prevDist : 0;

  const elPace = document.getElementById("stride-prog-pace");
  const elPaceDelta = document.getElementById("stride-prog-pace-delta");
  const elTime = document.getElementById("stride-prog-time");
  const elTimeDelta = document.getElementById("stride-prog-time-delta");

  if (elPace) {
    elPace.innerHTML = curPaceSec > 0 ? `${fmtPace(curPaceSec)} <span class="stride-unit">/km</span>` : "—";
  }
  if (elPaceDelta) {
    if (curPaceSec > 0 && prevPaceSec > 0) {
      const diff = Math.round(curPaceSec - prevPaceSec);
      elPaceDelta.textContent = `${diff > 0 ? "+" : ""}${diff} s/km`;
      elPaceDelta.style.display = "inline-flex";
    } else {
      elPaceDelta.style.display = "none";
    }
  }
  if (elTime) elTime.textContent = fmtHrs(curMin);
  if (elTimeDelta) {
    if (prevMin > 0) {
      const pct = Math.round(((curMin - prevMin) / prevMin) * 100);
      elTimeDelta.textContent = `${pct >= 0 ? "+" : ""}${pct}%`;
      elTimeDelta.style.display = "inline-flex";
    } else {
      elTimeDelta.style.display = "none";
    }
  }

  // Zonas Z1-Z5 si ya existen en _summitData.hr_zones
  const zonesCard = document.getElementById("stride-prog-zones-card");
  const zonesBar = document.getElementById("stride-prog-zones-bar");
  const zonesLeg = document.getElementById("stride-prog-zones-legend");
  const zonesTot = document.getElementById("stride-prog-zones-total");
  const zSource = (_summitData && (_summitData.hr_zones || _summitData.zones_z1_z5)) || null;
  if (zonesCard && zonesBar && zonesLeg) {
    const zColors = ["#B8B4AA", "#625F59", "#0066B3", "#EE5A2B", "#111111"];
    let zPcts = null;
    if (Array.isArray(zSource) && zSource.length >= 5) {
      const vals = zSource.slice(0, 5).map(z => Number(z.pct ?? z.minutes ?? z.seconds ?? z ?? 0));
      const tot = vals.reduce((a, b) => a + b, 0);
      if (tot > 0) zPcts = vals.map(v => Math.round((v / tot) * 100));
    }
    if (zPcts) {
      zonesBar.innerHTML = zPcts.map((p, i) => p > 0 ? `<div style="width:${p}%; background:${zColors[i]};"></div>` : "").join("");
      zonesLeg.innerHTML = zPcts.map((p, i) => `<span class="stride-zone-leg-item"><span class="stride-zone-dot" style="background:${zColors[i]};"></span>Z${i + 1} ${p}%</span>`).join("");
      if (zonesTot) zonesTot.textContent = _strideProgressRange === "year" ? "Año" : _strideProgressRange === "month" ? "30 días" : "7 días";
      zonesCard.style.display = "block";
    } else {
      zonesCard.style.display = "none";
    }
  }

  // Insignia récord personal si ya existe en _summitData.personal_records
  const prCard = document.getElementById("stride-prog-pr-badge");
  const prLbl = document.getElementById("stride-prog-pr-label");
  const prVal = document.getElementById("stride-prog-pr-val");
  const prs = (_summitData && Array.isArray(_summitData.personal_records)) ? _summitData.personal_records : [];
  if (prCard && prLbl && prVal) {
    if (prs.length > 0 && prs[0].best_value) {
      prLbl.textContent = prs[0].label || "Mejor marca";
      prVal.textContent = prs[0].best_value;
      prCard.style.display = "block";
    } else {
      prCard.style.display = "none";
    }
  }
}

function renderOfficialRecords(records) {
  const grid = document.getElementById("summit-official-prs-grid");
  if (!grid) return;
  if (!records || records.length === 0) {
    grid.innerHTML = `<p class="body-sm-muted" style="grid-column:1/-1;">Añade tus marcas oficiales en carrera o competición.</p>`;
    return;
  }
  grid.innerHTML = records.map(pr => `
    <div class="p-stat-box" style="text-align:left; border-color:#FFD5BF; background:#FFF7F3;">
      <span class="label-caps" style="color: var(--primary-text); font-size:0.72rem;">RP • ${pr.label}</span>
      <span class="p-stat-val tabular-num" style="color: var(--on-surface); font-size:1.05rem;">${pr.best_value}</span>
      <span class="body-xs tabular-num" style="color:var(--text-muted);">${pr.achieved_date || ""}</span>
    </div>
  `).join("");
}

function toggleOfficialPrForm() {
  const f = document.getElementById("official-pr-form");
  if (f) f.style.display = f.style.display === "none" ? "flex" : "none";
}

async function saveOfficialPr() {
  const cat = document.getElementById("official-pr-category")?.value || "10K";
  const val = document.getElementById("official-pr-value")?.value.trim();
  const label = document.getElementById("official-pr-label")?.value.trim() || cat;
  const dt = document.getElementById("official-pr-date")?.value || "";
  if (!val) return;
  try {
    const res = await aaronfitAuthFetch("/api/personal-records/official", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ category: cat, label, best_value: val, achieved_date: dt })
    });
    if (res.ok) {
      const data = await res.json();
      renderOfficialRecords(data.official_records || []);
      toggleOfficialPrForm();
      showSuccessBanner("RP Oficial guardado.");
    }
  } catch (e) {}
}

async function loadSegmentsList() {
  const listEl = document.getElementById("summit-segments-list");
  if (!listEl) return;
  try {
    const res = await aaronfitAuthFetch("/api/segments");
    if (!res.ok) return;
    const data = await res.json();
    const segs = data.segments || [];
    if (segs.length === 0) {
      listEl.innerHTML = `<p class="body-sm-muted">Abre cualquier actividad con mapa y pulsa «Guardar ruta como Segmento» para seguir tus tiempos históricos.</p>`;
      return;
    }
    listEl.innerHTML = segs.map(seg => {
      const distKm = ((seg.distance_m || 0) / 1000).toFixed(2);
      const effortsHtml = (seg.efforts || []).slice(0, 6).map((e, i) => `
        <button type="button" class="segment-effort-chip ${i === 0 ? 'best' : ''}" onclick="openActivityDetail('${e.activity_id}')">
          ${i === 0 ? 'PR ' : ''}${e.elapsed_str} (${(e.achieved_date || '').slice(0, 10)})${e.vam_mh ? ` • ${e.vam_mh} m/h` : ''}
        </button>
      `).join("");
      return `
        <div class="segment-card-row">
          <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
            <button type="button" onclick="openSegmentProgression(${seg.id})" style="background:none; border:none; padding:0; text-align:left; cursor:pointer; font-weight:700; font-size:0.92rem; color:var(--on-surface); display:inline-flex; align-items:center; gap:6px;">
              <span>${seg.name}</span>
              <span style="font-size:0.74rem; color:var(--accent-orange, #EE5A2B); font-weight:600;">Progresión →</span>
            </button>
            <div style="display:flex; gap:6px; align-items:center;">
              ${(seg.local_legend_90d_count || 0) > 0 ? `<span class="pill-tag tabular-num" title="Esfuerzos en los últimos 90 días">${seg.local_legend_90d_count}x (90d)</span>` : ''}
              <span class="pill-tag orange tabular-num">${seg.sport_type} • ${distKm} km</span>
            </div>
          </div>
          <div class="segment-efforts-list">${effortsHtml || `<span class="body-xs">Sin intentos detectados todavía.</span>`}</div>
        </div>
      `;
    }).join("");
  } catch (e) {}
  if (typeof loadPersonalHeatmap === "function") {
    loadPersonalHeatmap();
  }
  if (typeof loadUpwardTrendAndGear === "function") {
    loadUpwardTrendAndGear();
  }
  if (typeof loadRoutesAndPrivacy === "function") {
    loadRoutesAndPrivacy();
  }
}

let _heatmapMap = null;
let _heatmapLayerGroup = null;
let _heatmapSport = "all";
let _heatmapDays = 0;

function setHeatmapSport(sport, btnEl) {
  _heatmapSport = sport || "all";
  document.querySelectorAll("#heatmap-sport-pills .stride-period-pill").forEach(b => b.classList.remove("active"));
  if (btnEl) btnEl.classList.add("active");
  loadPersonalHeatmap();
}

function setHeatmapDays(days, btnEl) {
  _heatmapDays = Number(days) || 0;
  document.querySelectorAll("#heatmap-days-pills .stride-period-pill").forEach(b => b.classList.remove("active"));
  if (btnEl) btnEl.classList.add("active");
  loadPersonalHeatmap();
}

async function loadPersonalHeatmap() {
  const mapEl = document.getElementById("personal-heatmap-map");
  if (!mapEl || typeof L === "undefined") return;
  try {
    const params = new URLSearchParams();
    if (_heatmapSport && _heatmapSport !== "all") params.set("sport_type", _heatmapSport);
    if (_heatmapDays > 0) params.set("days", String(_heatmapDays));
    const qs = params.toString();
    const res = await aaronfitAuthFetch(`/api/maps/heatmap${qs ? "?" + qs : ""}`);
    if (!res.ok) return;
    const payload = await res.json();
    const hm = payload.heatmap || {};

    const actsEl = document.getElementById("heatmap-stat-acts");
    const kmEl = document.getElementById("heatmap-stat-km");
    const cellsEl = document.getElementById("heatmap-stat-cells");
    const emptyEl = document.getElementById("personal-heatmap-empty");
    if (actsEl) actsEl.textContent = `${hm.total_activities || 0} rutas GPS`;
    if (kmEl) kmEl.textContent = `${hm.total_km || 0} km acumulados`;
    if (cellsEl) cellsEl.textContent = `${hm.unique_cells || 0} zonas`;

    if (!_heatmapMap) {
      _heatmapMap = L.map(mapEl, { zoomControl: true, preferCanvas: true }).setView([40.4168, -3.7038], 12);
      L.tileLayer("https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png", {
        attribution: "&copy; OpenStreetMap &copy; CARTO",
        maxZoom: 18,
      }).addTo(_heatmapMap);
      _heatmapLayerGroup = L.layerGroup().addTo(_heatmapMap);
    }

    _heatmapLayerGroup.clearLayers();
    const tracks = hm.tracks || [];
    const heatPts = hm.heat_points || [];

    if (tracks.length === 0) {
      if (emptyEl) emptyEl.style.display = "block";
      return;
    }
    if (emptyEl) emptyEl.style.display = "none";

    tracks.forEach(tr => {
      if (!tr.coords || tr.coords.length < 2) return;
      const line = L.polyline(tr.coords, {
        color: "#EE5A2B",
        weight: 2.6,
        opacity: 0.42,
      });
      line.bindTooltip(`${tr.name} (${tr.distance_km} km • ${tr.start_date})`);
      _heatmapLayerGroup.addLayer(line);
    });

    heatPts.forEach(pt => {
      const intensity = Number(pt[2] || 0.2);
      if (intensity < 0.25) return;
      L.circleMarker([pt[0], pt[1]], {
        radius: 3 + intensity * 6,
        stroke: false,
        fillColor: intensity > 0.7 ? "#FFF3E0" : "#FF6B35",
        fillOpacity: Math.min(0.55, 0.14 + intensity * 0.4),
      }).addTo(_heatmapLayerGroup);
    });

    if (hm.bounds) {
      _heatmapMap.fitBounds(hm.bounds, { padding: [22, 22], maxZoom: 15 });
    }
    setTimeout(() => _heatmapMap && _heatmapMap.invalidateSize(), 120);
  } catch (e) {}
}

async function openSegmentProgression(segmentId) {
  const panel = document.getElementById("segment-progression-panel");
  if (!panel) return;
  panel.style.display = "block";
  panel.innerHTML = `<span class="body-sm-muted">Cargando progresión fisiológica...</span>`;
  try {
    const res = await aaronfitAuthFetch(`/api/segments/${segmentId}/progression`);
    if (!res.ok) {
      panel.innerHTML = `<span class="body-sm-muted">No se pudo cargar la progresión del segmento.</span>`;
      return;
    }
    const data = await res.json();
    const p = data.progression || {};
    const trendMap = {
      improving: { label: "Tendencia positiva", color: "#15803D" },
      fatigued: { label: "Fatiga / Caída", color: "#BA1A1A" },
      stable: { label: "Estable", color: "#6B7280" },
      insufficient_data: { label: "Datos insuficientes", color: "#6B7280" },
    };
    const tr = trendMap[p.trend_label] || trendMap.insufficient_data;
    const effDelta = p.efficiency_delta_pct != null ? `${p.efficiency_delta_pct > 0 ? "+" : ""}${p.efficiency_delta_pct}% efic. FC` : "—";
    const rowsHtml = (p.history || []).slice().reverse().map(h => `
      <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; padding:6px 0; border-top:1px solid rgba(0,0,0,0.06); font-size:0.82rem;">
        <div>
          <strong class="tabular-num">${h.elapsed_str}</strong>
          ${h.is_best ? `<span class="pill-tag orange" style="font-size:0.68rem; padding:1px 6px; margin-left:4px;">PR</span>` : `<span class="body-xs tabular-num" style="margin-left:4px;">+${h.delta_vs_pr_sec}s</span>`}
          <span class="body-xs" style="margin-left:6px;">${(h.recorded_at || "").slice(0, 10)}</span>
        </div>
        <div class="tabular-num body-xs">
          ${h.avg_hr ? `${h.avg_hr} bpm` : "—"} · ${h.hr_efficiency != null ? `Efic ${h.hr_efficiency}` : (h.vam_mh ? `${h.vam_mh} m/h` : "—")}
        </div>
      </div>
    `).join("");

    panel.innerHTML = `
      <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:8px;">
        <div>
          <strong style="font-size:0.95rem;">${p.segment_name || "Segmento"}</strong>
          <span class="body-xs" style="margin-left:6px;">${((p.distance_m || 0) / 1000).toFixed(2)} km · +${Math.round(p.elevation_gain || 0)} m</span>
        </div>
        <button type="button" class="strava-chip-btn" onclick="document.getElementById('segment-progression-panel').style.display='none'" style="font-size:0.75rem; padding:3px 9px;">Cerrar</button>
      </div>
      <div style="display:flex; flex-wrap:wrap; gap:8px; margin-bottom:10px;">
        <span class="pill-tag orange tabular-num">PR: ${p.best_elapsed_str || "—"}</span>
        <span class="pill-tag tabular-num">Local Legend 90d: ${p.local_legend_90d_count || 0}x</span>
        <span class="pill-tag tabular-num" style="color:${tr.color};">${tr.label} (${effDelta})</span>
      </div>
      <div>${rowsHtml || `<span class="body-xs">Sin esfuerzos históricos registrados.</span>`}</div>
    `;
  } catch (e) {
    panel.innerHTML = `<span class="body-sm-muted">Error al cargar la progresión.</span>`;
  }
}

async function loadUpwardTrendAndGear() {
  const weeksEl = document.getElementById("upward-trend-weeks");
  const badgeEl = document.getElementById("upward-trend-badge");
  const recoEl = document.getElementById("upward-trend-reco");
  const goalsEl = document.getElementById("training-goals-list");
  const alertsEl = document.getElementById("gear-wear-alerts-list");
  if (!weeksEl) return;

  try {
    const [tRes, gRes] = await Promise.all([
      aaronfitAuthFetch("/api/analytics/upward-trend"),
      aaronfitAuthFetch("/api/gear/alerts"),
    ]);
    if (tRes.ok) {
      const tData = (await tRes.json()).trend || {};
      const statusLabels = {
        sweet_spot: { text: "Zona Óptima (+5–10%)", color: "#15803D" },
        building: { text: "Construcción", color: "#0066B3" },
        overload_risk: { text: "Riesgo sobrecarga", color: "#BA1A1A" },
        deload_or_drop: { text: "Descarga / Bajada", color: "#B45309" },
        no_data: { text: "Sin datos", color: "#6B7280" },
      };
      const st = statusLabels[tData.trend_status] || statusLabels.no_data;
      if (badgeEl) {
        const wow = tData.wow_delta_pct != null ? ` (${tData.wow_delta_pct > 0 ? "+" : ""}${tData.wow_delta_pct}%)` : "";
        badgeEl.textContent = `${st.text}${wow}`;
        badgeEl.style.color = st.color;
      }
      if (recoEl) recoEl.textContent = tData.recommendation || "";
      weeksEl.innerHTML = (tData.weeks || []).map(w => `
        <div style="padding:10px; border-radius:14px; background:var(--stitch-bg, #F5F5F4); border:1px solid var(--stitch-border, #ECECEA);">
          <div class="body-xs" style="font-weight:700;">${w.label}</div>
          <div class="tabular-num" style="font-size:1.02rem; font-weight:800; margin:2px 0;">${w.distance_km} km</div>
          <div class="body-xs tabular-num">${w.sessions} ses. · ${Math.round(w.duration_min)}m</div>
        </div>
      `).join("");

      if (goalsEl) {
        const goals = tData.goals || [];
        goalsEl.innerHTML = goals.length
          ? goals.map(g => `
              <div style="padding:9px 11px; border-radius:14px; background:var(--stitch-bg, #F5F5F4); font-size:0.84rem;">
                <div style="display:flex; justify-content:space-between; gap:6px;">
                  <strong>${g.label}</strong>
                  <span class="tabular-num" style="color:${g.completed ? '#15803D' : 'var(--accent-orange)'};">${g.done_km}/${g.target_km} km</span>
                </div>
              </div>
            `).join("")
          : `<span class="body-xs">Sin objetivos activos. Pulsa «+ Objetivo» para fijar una meta semanal o mensual.</span>`;
      }
    }

    if (gRes.ok && alertsEl) {
      const alerts = (await gRes.json()).alerts || [];
      const colorMap = { replace: "#BA1A1A", warning: "#B45309", ok: "#15803D" };
      alertsEl.innerHTML = alerts.length
        ? alerts.map(a => `
            <div style="padding:9px 11px; border-radius:14px; background:var(--stitch-bg, #F5F5F4); display:flex; justify-content:space-between; align-items:center; gap:8px; font-size:0.84rem;">
              <div>
                <strong>${a.name}</strong>
                <div class="body-xs tabular-num">${a.total_km} / ${a.alert_km} km</div>
              </div>
              <span class="pill-tag tabular-num" style="color:${colorMap[a.status] || '#6B7280'};">${a.wear_pct}%</span>
            </div>
          `).join("")
        : `<span class="body-xs">Sin material registrado.</span>`;
    }
  } catch (e) {}
}

async function promptNewTrainingGoal() {
  const label = window.prompt("Nombre del objetivo (ej. Base semanal 30 km):", "Base semanal 30 km");
  if (!label || !label.trim()) return;
  const kmRaw = window.prompt("Kilómetros objetivo:", "30");
  const targetKm = Number(kmRaw) || 0;
  if (targetKm <= 0) return;
  try {
    const res = await aaronfitAuthFetch("/api/goals", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ period: "weekly", sport_type: "all", target_km: targetKm, label: label.trim() }),
    });
    if (res.ok) await loadUpwardTrendAndGear();
  } catch (e) {}
}

async function loadRoutesAndPrivacy() {
  const routesEl = document.getElementById("personal-routes-list");
  const pzEl = document.getElementById("privacy-zones-list");
  if (!routesEl) return;
  try {
    const [rRes, pRes] = await Promise.all([
      aaronfitAuthFetch("/api/routes"),
      aaronfitAuthFetch("/api/privacy-zones"),
    ]);
    if (pRes.ok && pzEl) {
      const zones = (await pRes.json()).privacy_zones || [];
      pzEl.innerHTML = zones.map(z => `
        <span class="pill-tag tabular-num">${z.label} (${Math.round(z.radius_m)} m)
          <button type="button" onclick="deletePrivacyZoneItem(${z.id})" style="background:none; border:none; margin-left:4px; cursor:pointer; color:inherit;">×</button>
        </span>
      `).join("");
    }
    if (rRes.ok) {
      const routes = (await rRes.json()).routes || [];
      routesEl.innerHTML = routes.length
        ? routes.map(r => `
            <div class="segment-card-row" style="flex-direction:row; justify-content:space-between; align-items:center;">
              <div>
                <strong style="font-size:0.9rem;">${r.name}</strong>
                <div class="body-xs tabular-num">${((r.distance_m || 0) / 1000).toFixed(2)} km · +${Math.round(r.elevation_gain || 0)} m · ${r.sport_type}</div>
              </div>
              <a class="strava-chip-btn" href="/api/routes/${r.id}/gpx" download style="text-decoration:none; font-size:0.75rem; padding:5px 10px;">Descargar GPX</a>
            </div>
          `).join("")
        : `<p class="body-sm-muted">Aún no has guardado rutas personales. Crea una desde cualquier actividad con GPS.</p>`;
    }
  } catch (e) {}
}

async function promptNewPrivacyZone() {
  const label = window.prompt("Nombre de la zona privada (ej. Casa):", "Casa");
  if (!label || !label.trim()) return;
  const lat = Number(window.prompt("Latitud:", "40.4168"));
  const lon = Number(window.prompt("Longitud:", "-3.7038"));
  const radius = Number(window.prompt("Radio en metros:", "250")) || 250;
  if (!Number.isFinite(lat) || !Number.isFinite(lon)) return;
  try {
    const res = await aaronfitAuthFetch("/api/privacy-zones", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ label: label.trim(), lat, lon, radius_m: radius }),
    });
    if (res.ok) await loadRoutesAndPrivacy();
  } catch (e) {}
}

async function deletePrivacyZoneItem(zoneId) {
  try {
    const res = await aaronfitAuthFetch(`/api/privacy-zones/${zoneId}`, { method: "DELETE" });
    if (res.ok) await loadRoutesAndPrivacy();
  } catch (e) {}
}

let _selectedManualProvider = "";

function _getProviderLogoSvg(providerId) {
  const pid = String(providerId || "").toLowerCase();
  if (pid === "garmin") {
    return `<svg width="26" height="26" viewBox="0 0 28 28" aria-hidden="true"><rect width="28" height="28" rx="8" fill="#007CC3"/><polygon points="14,6 22,21 6,21" fill="#FFFFFF"/></svg>`;
  }
  if (pid === "strava") {
    return `<svg width="26" height="26" viewBox="0 0 28 28" aria-hidden="true"><rect width="28" height="28" rx="8" fill="#FC4C02"/><path d="M12.6 7L8.2 15.6H11.4L12.6 13.1L13.8 15.6H17L12.6 7ZM17 15.6L15.4 18.7L13.8 15.6H11.4L15.4 22.5L19.4 15.6H17Z" fill="#FFFFFF"/></svg>`;
  }
  if (pid === "coros") {
    return `<svg width="26" height="26" viewBox="0 0 28 28" aria-hidden="true"><rect width="28" height="28" rx="8" fill="#151415"/><circle cx="14" cy="14" r="7.5" fill="none" stroke="#E8412C" stroke-width="3"/><circle cx="14" cy="14" r="2.5" fill="#FFFFFF"/></svg>`;
  }
  if (pid === "suunto") {
    return `<svg width="26" height="26" viewBox="0 0 28 28" aria-hidden="true"><rect width="28" height="28" rx="8" fill="#111111"/><polygon points="14,5 21,21 14,17 7,21" fill="#E4002B"/></svg>`;
  }
  if (pid === "polar") {
    return `<svg width="26" height="26" viewBox="0 0 28 28" aria-hidden="true"><rect width="28" height="28" rx="8" fill="#D31145"/><path d="M7 15C10 10 14 19 18 11C19.5 8 21 13 22 15" fill="none" stroke="#FFFFFF" stroke-width="2.6" stroke-linecap="round"/></svg>`;
  }
  if (pid === "wahoo") {
    return `<svg width="26" height="26" viewBox="0 0 28 28" aria-hidden="true"><rect width="28" height="28" rx="8" fill="#0072CE"/><path d="M6.5 9.5L10.2 19L14 11.5L17.8 19L21.5 9.5" fill="none" stroke="#FFFFFF" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  }
  if (pid === "intervals_icu" || pid === "intervals") {
    return `<svg width="26" height="26" viewBox="0 0 28 28" aria-hidden="true"><rect width="28" height="28" rx="8" fill="#1E293B"/><path d="M6 19L11 11L15 15L22 8" fill="none" stroke="#38BDF8" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  }
  if (pid === "apple_health") {
    return `<svg width="26" height="26" viewBox="0 0 28 28" aria-hidden="true"><rect width="28" height="28" rx="8" fill="#FFFFFF" stroke="#ECECEA"/><path d="M14 20.5C14 20.5 8.5 16.9 8.5 12.6C8.5 10.6 10.1 9 12 9C13.1 9 14 9.6 14 9.6C14 9.6 14.9 9 16 9C17.9 9 19.5 10.6 19.5 12.6C19.5 16.9 14 20.5 14 20.5Z" fill="#FF2D55"/></svg>`;
  }
  return `<svg width="26" height="26" viewBox="0 0 28 28" aria-hidden="true"><rect width="28" height="28" rx="8" fill="#374151"/><circle cx="14" cy="14" r="5" fill="#FFFFFF"/></svg>`;
}

function _formatProviderState(p) {
  const st = String((p && p.status) || (p && p.connected ? "connected" : "disconnected")).toLowerCase();
  if (st === "connected") return { label: "Conectado", bg: "rgba(21, 128, 61, 0.12)", color: "#15803D" };
  if (st === "syncing") return { label: "Sincronizando", bg: "rgba(0, 102, 179, 0.12)", color: "#0066B3" };
  if (st === "connecting") return { label: "Conectando", bg: "rgba(0, 102, 179, 0.12)", color: "#0066B3" };
  if (st === "pending_authorization") return { label: "Pendiente de autorización", bg: "rgba(180, 83, 9, 0.12)", color: "#B45309" };
  if (st === "error") return { label: "Error", bg: "rgba(186, 26, 26, 0.12)", color: "#BA1A1A" };
  if (st === "revoked") return { label: "Autorización revocada", bg: "rgba(186, 26, 26, 0.12)", color: "#BA1A1A" };
  if (st === "future") return { label: "Próximamente", bg: "var(--surface-dim, #F5F5F4)", color: "var(--text-secondary)" };
  return { label: "No conectado", bg: "var(--surface-dim, #F5F5F4)", color: "var(--text-secondary)" };
}

async function loadMultiDeviceProviders() {
  const listEl = document.getElementById("multi-device-providers-list");
  if (!listEl) return;
  try {
    const res = await aaronfitAuthFetch("/api/devices/providers");
    if (!res.ok) return;
    const data = await res.json();
    const providers = data.providers || [];
    listEl.innerHTML = "";
    providers.forEach(p => {
      const row = document.createElement("div");
      row.className = "segment-card-row";
      row.style.flexDirection = "row";
      row.style.justifyContent = "space-between";
      row.style.alignItems = "center";
      row.style.gap = "10px";
      row.style.flexWrap = "wrap";

      const leftWrap = document.createElement("div");
      leftWrap.style.display = "flex";
      leftWrap.style.alignItems = "center";
      leftWrap.style.gap = "10px";
      leftWrap.style.minWidth = "0";
      leftWrap.style.flex = "1 1 220px";

      const logoWrap = document.createElement("div");
      logoWrap.style.flexShrink = "0";
      logoWrap.innerHTML = _getProviderLogoSvg(p.provider);

      const left = document.createElement("div");
      left.style.minWidth = "0";

      const titleRow = document.createElement("div");
      titleRow.style.display = "flex";
      titleRow.style.alignItems = "center";
      titleRow.style.gap = "6px";
      titleRow.style.flexWrap = "wrap";

      const title = document.createElement("strong");
      title.style.fontSize = "0.9rem";
      title.textContent = p.display_name || p.provider;

      const stateInfo = _formatProviderState(p);
      const stateBadge = document.createElement("span");
      stateBadge.className = "label-caps";
      stateBadge.style.fontSize = "0.66rem";
      stateBadge.style.padding = "2px 8px";
      stateBadge.style.borderRadius = "999px";
      stateBadge.style.background = stateInfo.bg;
      stateBadge.style.color = stateInfo.color;
      stateBadge.textContent = stateInfo.label;

      titleRow.appendChild(title);
      titleRow.appendChild(stateBadge);

      const caps = [
        p.supports_read ? "Lectura" : null,
        p.supports_write ? "Envío" : null,
        p.supports_webhooks ? "Webhooks" : null,
        p.supports_wellness ? "Bienestar" : null,
      ].filter(Boolean).join(" · ");

      const metaParts = [caps];
      if (p.provider === "intervals_icu" && p.connected && p.auth_type === "api_key") {
        metaParts.push("Puente calendario Garmin activo");
      }
      if (p.account_label) metaParts.push(`Cuenta: ${p.account_label}`);
      if (p.last_sync_at) {
        const sIso = String(p.last_sync_at);
        const sFmt = sIso.length >= 16 ? `${sIso.slice(0, 10)} ${sIso.slice(11, 16)}` : sIso.slice(0, 10);
        metaParts.push(`Último sync ${sFmt}`);
      }
      if (p.connected && p.scopes) metaParts.push(`Permisos: ${p.scopes}`);
      if (p.cooldown_remaining_sec > 0) {
        metaParts.push(`Cuota protegida · ${Math.ceil(p.cooldown_remaining_sec / 60)} min`);
      }

      const sub = document.createElement("div");
      sub.className = "body-xs tabular-num";
      sub.textContent = metaParts.filter(Boolean).join(" · ");

      left.appendChild(titleRow);
      left.appendChild(sub);

      if (p.last_error) {
        const errLine = document.createElement("div");
        errLine.className = "body-xs";
        errLine.style.color = "#BA1A1A";
        errLine.style.marginTop = "2px";
        const errSuffix = (p.status === "error" || p.status === "revoked") && p.connectable
          ? " · Vuelve a autorizar la conexión para reanudar."
          : "";
        errLine.textContent = `Detalle: ${p.last_error}${errSuffix}`;
        left.appendChild(errLine);
      }

      leftWrap.appendChild(logoWrap);
      leftWrap.appendChild(left);

      const actions = document.createElement("div");
      actions.style.display = "flex";
      actions.style.gap = "6px";
      actions.style.alignItems = "center";
      actions.style.flexShrink = "0";

      if (p.availability === "future") {
        const futSpan = document.createElement("span");
        futSpan.className = "body-xs";
        futSpan.style.padding = "4px 10px";
        futSpan.style.borderRadius = "999px";
        futSpan.style.background = "var(--surface-dim, #F5F5F4)";
        futSpan.textContent = "App iOS futura";
        actions.appendChild(futSpan);
      } else if (p.connected) {
        const syncBtn = document.createElement("button");
        syncBtn.type = "button";
        syncBtn.className = "strava-chip-btn";
        syncBtn.style.fontSize = "0.74rem";
        syncBtn.style.padding = "5px 9px";
        syncBtn.textContent = p.cooldown_remaining_sec > 0 ? "Enfriamiento" : "Sincronizar";
        syncBtn.onclick = () => p.provider === "garmin" && p.auth_type !== "oauth2" ? syncGarminNow() : syncDeviceProvider(p.provider, syncBtn);
        actions.appendChild(syncBtn);

        if (p.provider === "garmin" && p.configured && p.auth_type !== "oauth2") {
          const upgradeBtn = document.createElement("button");
          upgradeBtn.type = "button";
          upgradeBtn.className = "strava-chip-btn";
          upgradeBtn.style.fontSize = "0.74rem";
          upgradeBtn.style.padding = "5px 9px";
          upgradeBtn.textContent = "Activar OAuth Oficial";
          upgradeBtn.onclick = () => openDeviceConnectFlow(p, upgradeBtn);
          actions.appendChild(upgradeBtn);
        }

        if (p.provider !== "garmin" || p.configured || p.auth_type === "oauth2") {
          const discBtn = document.createElement("button");
          discBtn.type = "button";
          discBtn.className = "strava-chip-btn";
          discBtn.style.fontSize = "0.74rem";
          discBtn.style.padding = "5px 9px";
          discBtn.textContent = "Desconectar";
          discBtn.onclick = () => disconnectDeviceProvider(p.provider);
          actions.appendChild(discBtn);
        }
      } else if ((p.status === "error" || p.status === "revoked") && p.connectable) {
        const reconnBtn = document.createElement("button");
        reconnBtn.type = "button";
        reconnBtn.className = "strava-chip-btn";
        reconnBtn.style.fontSize = "0.74rem";
        reconnBtn.style.padding = "5px 12px";
        reconnBtn.textContent = "Reconectar";
        reconnBtn.onclick = () => openDeviceConnectFlow(p, reconnBtn);
        actions.appendChild(reconnBtn);

        const discBtn = document.createElement("button");
        discBtn.type = "button";
        discBtn.className = "strava-chip-btn";
        discBtn.style.fontSize = "0.74rem";
        discBtn.style.padding = "5px 9px";
        discBtn.textContent = "Desconectar";
        discBtn.onclick = () => disconnectDeviceProvider(p.provider);
        actions.appendChild(discBtn);
      } else if (p.connectable && (p.configured || p.provider === "garmin" || p.provider === "intervals_icu")) {
        const connBtn = document.createElement("button");
        connBtn.type = "button";
        connBtn.className = "strava-chip-btn";
        connBtn.style.fontSize = "0.74rem";
        connBtn.style.padding = "5px 12px";
        connBtn.textContent = "Conectar";
        connBtn.onclick = () => openDeviceConnectFlow(p, connBtn);
        actions.appendChild(connBtn);
      } else {
        const pendSpan = document.createElement("span");
        pendSpan.className = "body-xs";
        pendSpan.style.padding = "4px 10px";
        pendSpan.style.borderRadius = "999px";
        pendSpan.style.background = "var(--surface-dim, #F5F5F4)";
        pendSpan.textContent = "Credenciales pendientes";
        actions.appendChild(pendSpan);
      }

      row.appendChild(leftWrap);
      row.appendChild(actions);
      listEl.appendChild(row);
    });
  } catch (e) {}
}

function toggleIntervalsApiKeyCard(show) {
  const card = document.getElementById("intervals-apikey-card");
  if (!card) return;
  const visible = typeof show === "boolean" ? show : card.style.display === "none";
  card.style.display = visible ? "flex" : "none";
  if (visible) {
    card.scrollIntoView({ behavior: "smooth", block: "center" });
    const inp = document.getElementById("intervals-apikey-input");
    if (inp) inp.focus();
  }
}

async function saveIntervalsPersonalApiKey() {
  const inp = document.getElementById("intervals-apikey-input");
  const btn = document.getElementById("btn-save-intervals-apikey");
  const rawKey = (inp && inp.value ? inp.value : "").trim();
  if (rawKey.length < 6) {
    showSuccessBanner("⚠️ Pega tu API Key personal de Intervals.icu (mínimo 6 caracteres).");
    if (inp) inp.focus();
    return;
  }
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Validando clave...";
  }
  try {
    const res = await aaronfitAuthFetch("/api/devices/intervals_icu/connect-token", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ access_token: rawKey }),
    });
    const data = await res.json().catch(() => ({}));
    if (res.ok && data.status === "ok") {
      if (inp) inp.value = "";
      toggleIntervalsApiKeyCard(false);
      const acct = (data.connection && data.connection.account_label) ? ` (${data.connection.account_label})` : "";
      showSuccessBanner(`✅ Intervals.icu conectado${acct}: tus envíos al reloj Garmin ya usan el puente en la nube.`);
      await loadMultiDeviceProviders();
      if (typeof loadWeeklyPlanAndRaceGoal === "function") {
        await loadWeeklyPlanAndRaceGoal();
      }
      return;
    }
    showSuccessBanner(`⚠️ ${data.detail || "No se pudo validar tu API Key de Intervals.icu."}`);
  } catch (e) {
    showSuccessBanner("⚠️ Error de red conectando con Intervals.icu.");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "Guardar y Activar Puente Intervals.icu";
    }
  }
}

function openDeviceConnectFlow(p, btnEl) {
  if (p.configured) {
    if (btnEl) {
      btnEl.disabled = true;
      btnEl.textContent = "Conectando...";
    }
    connectDeviceProvider(p.provider, btnEl);
    return;
  }
  if (p.provider === "intervals_icu") {
    toggleIntervalsApiKeyCard(true);
    return;
  }
  if (p.provider === "garmin") {
    const gCard = document.getElementById("garmin-connect-card");
    if (gCard) gCard.scrollIntoView({ behavior: "smooth", block: "center" });
    const gInput = document.getElementById("garmin-apikey-input") || document.getElementById("garmin-email-input");
    if (gInput) gInput.focus();
    return;
  }
  showSuccessBanner(`ℹ️ ${p.display_name || p.provider} requiere credenciales OAuth del fabricante.`);
}

async function connectDeviceProvider(provider, btnEl) {
  try {
    const res = await aaronfitAuthFetch(`/api/devices/${encodeURIComponent(provider)}/authorize`);
    const data = await res.json().catch(() => ({}));
    if (res.ok && data.authorize_url) {
      window.location.href = data.authorize_url;
      return;
    }
    if (btnEl) {
      btnEl.disabled = false;
      btnEl.textContent = "Conectar";
    }
    showSuccessBanner(`⚠️ ${data.detail || "No se pudo iniciar la conexión OAuth."}`);
  } catch (e) {
    if (btnEl) {
      btnEl.disabled = false;
      btnEl.textContent = "Conectar";
    }
    showSuccessBanner("⚠️ Error conectando con el proveedor.");
  }
}

async function syncDeviceProvider(provider, btnEl) {
  if (btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = "Sincronizando...";
  }
  try {
    const res = await aaronfitAuthFetch(`/api/devices/${encodeURIComponent(provider)}/sync`, { method: "POST" });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
      showSuccessBanner(`✅ ${provider.toUpperCase()}: ${data.fetched || 0} actividades sincronizadas.`);
      await loadMultiDeviceProviders();
      return;
    }
    showSuccessBanner(`⚠️ ${data.detail || "Error sincronizando proveedor."}`);
  } catch (e) {
    showSuccessBanner("⚠️ Error de red sincronizando proveedor.");
  } finally {
    if (btnEl) {
      btnEl.disabled = false;
      btnEl.textContent = "Sincronizar";
    }
  }
}

async function disconnectDeviceProvider(provider) {
  try {
    const res = await aaronfitAuthFetch(`/api/devices/${encodeURIComponent(provider)}`, { method: "DELETE" });
    if (res.ok) {
      showSuccessBanner(`🔌 ${provider.toUpperCase()} desconectado.`);
      await loadMultiDeviceProviders();
    }
  } catch (e) {}
}

async function importActivityFileFromProfile(inputEl) {
  const file = inputEl && inputEl.files && inputEl.files[0];
  if (!file) return;
  try {
    const buf = await file.arrayBuffer();
    const bytes = new Uint8Array(buf);
    let bin = "";
    for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    const b64 = btoa(bin);
    const res = await aaronfitAuthFetch("/api/activities/import-file", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ filename: file.name, content_base64: b64 }),
    });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
      showSuccessBanner(`✅ Archivo ${file.name} importado correctamente.`);
      inputEl.value = "";
      return;
    }
    showSuccessBanner(`⚠️ ${data.detail || "No se pudo importar el archivo."}`);
  } catch (e) {
    showSuccessBanner("⚠️ Error leyendo o subiendo el archivo.");
  }
}

async function createSegmentFromActivity(externalId, defaultName) {
  const segName = window.prompt("Nombre del segmento (ej. Subida al Garbí):", defaultName || "Segmento Personal");
  if (!segName || !segName.trim()) return;
  try {
    const res = await aaronfitAuthFetch("/api/segments", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: segName.trim(), activity_id: externalId })
    });
    if (res.ok) {
      await loadSegmentsList();
      showSuccessBanner("Segmento guardado e intentos históricos detectados.");
    }
  } catch (e) {}
}

function filterTrainingLog(sport, btnEl) {
  document.querySelectorAll("#training-log-filters .strava-chip-btn").forEach(b => {
    b.classList.remove("active");
    b.style.background = "";
    b.style.color = "";
  });
  if (btnEl) {
    btnEl.classList.add("active");
    btnEl.style.background = "#FC5200";
    btnEl.style.color = "#FFF";
  }
  renderTrainingLogBubbles(sport);
}

function renderTrainingLogBubbles(sportFilter) {
  const grid = document.getElementById("summit-bubble-grid");
  if (!grid || !_summitData || !_summitData.training_log) return;

  const days = _summitData.training_log;
  const hasAny = days.some(item => {
    const f = sportFilter === "Todo" ? (item.entries || []) : (item.entries || []).filter(e => e.sport_type === sportFilter);
    return f.some(e => (e.min || 0) > 0);
  });
  if (!days.length || !hasAny) {
    grid.innerHTML = `<div class="body-sm-muted" style="padding:18px 8px; text-align:center;">Sin datos de entrenamientos en las últimas 12 semanas${sportFilter !== "Todo" ? ` (${sportFilter})` : ""}.</div>`;
    return;
  }
  const todayIso = new Date().toISOString().slice(0, 10);
  const months = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"];

  let html = `
    <div class="summit-calendar-grid">
      <div class="summit-cal-head">
        <span>SEM</span>
        <span>L</span><span>M</span><span>X</span><span>J</span><span>V</span><span>S</span><span>D</span>
      </div>
  `;

  for (let w = 0; w < 12; w++) {
    const weekStart = days[w * 7];
    let weekLbl = `S${w + 1}`;
    if (weekStart && weekStart.date) {
      const parts = weekStart.date.split("-");
      const mIdx = parseInt(parts[1], 10) - 1;
      weekLbl = `${parseInt(parts[2], 10)} ${months[mIdx] || ""}`;
    }

    html += `<div class="summit-cal-row"><span class="summit-cal-week-lbl">${weekLbl}</span>`;
    for (let d = 0; d < 7; d++) {
      const item = days[w * 7 + d];
      if (!item) { html += `<div class="summit-cal-cell"></div>`; continue; }
      const filtered = sportFilter === "Todo"
        ? item.entries
        : item.entries.filter(e => e.sport_type === sportFilter);
      const totalMin = Math.round(filtered.reduce((s, e) => s + (e.min || 0), 0));
      const mainSport = filtered[0]?.sport_type || "";
      const color = mainSport === "Carrera" ? "#15803D" : mainSport === "Ciclismo" ? "#0077CC" : mainSport === "Fuerza" ? "#C83E00" : "transparent";
      const dayNum = parseInt((item.date || "").split("-")[2] || "0", 10) || "";
      const isToday = item.date === todayIso;

      html += `
        <div class="summit-cal-cell ${totalMin > 0 ? "has-act" : ""} ${isToday ? "is-today" : ""}" title="${item.date}: ${totalMin} min">
          <span class="summit-cal-daynum">${dayNum}</span>
          ${totalMin > 0 ? `<span class="summit-cal-badge" style="background:${color};">${totalMin}'</span>` : ""}
        </div>
      `;
    }
    html += `</div>`;
  }
  html += `</div>`;
  grid.innerHTML = html;
  if (window.AaronCharts) window.AaronCharts.animate(grid, { hash: sportFilter });
}

function renderFitnessFreshnessChart(curve) {
  const wrap = document.getElementById("summit-fitness-svg-wrap");
  const summaryEl = document.getElementById("fitness-plain-summary");
  const tooltipEl = document.getElementById("fitness-tooltip");
  if (!wrap) return;

  const hasData = Array.isArray(curve) && curve.length >= 2 && curve.some(p => p.ctl > 0 || p.atl > 0);
  if (!hasData) {
    if (window.AaronShadcnCharts && typeof window.AaronShadcnCharts.unmountChart === "function") {
      window.AaronShadcnCharts.unmountChart(wrap);
    }
    wrap.innerHTML = `<div style="height:100%; display:flex; align-items:center; justify-content:center;" class="body-sm-muted">Sin datos de carga (CTL / ATL / TSB) en los últimos 90 días.</div>`;
    if (summaryEl) summaryEl.innerHTML = "";
    return;
  }

  if (window.AaronShadcnCharts && typeof window.AaronShadcnCharts.renderFitnessFreshnessChart === "function") {
    const lastPt = curve[curve.length - 1];
    const legend = document.getElementById("fitness-legend");
    if (legend && lastPt) {
      legend.innerHTML = `<span style="color:#EE5A2B; font-weight:700;">Forma ${lastPt.ctl}</span> • <span style="color:#18181B; font-weight:700;">Fatiga ${lastPt.atl}</span> • <span style="color:#15803D; font-weight:700;">Frescura ${lastPt.tsb}</span>`;
    }
    if (summaryEl && lastPt) {
      const tsb = Number(lastPt.tsb || 0);
      const diag = tsb >= 5
        ? "Descansado y fresco: momento óptimo para series exigentes o competición."
        : tsb >= -10
          ? "Equilibrio ideal: estás asimilando bien la carga semanal sin sobreentrenarte."
          : "Fatiga acumulada alta: prioriza rodajes suaves en Z2 o descanso para recuperar frescura.";
      summaryEl.innerHTML = `
        <div class="fitness-explain-grid">
          <div class="fitness-explain-box">
            <span style="font-size:11px; font-weight:700; color:#EE5A2B;">● FORMA (CTL): ${lastPt.ctl}</span>
            <span class="body-xs">Tu condición física base acumulada en los últimos 42 días.</span>
          </div>
          <div class="fitness-explain-box">
            <span style="font-size:11px; font-weight:700; color:#18181B;">● FATIGA (ATL): ${lastPt.atl}</span>
            <span class="body-xs">El cansancio y carga reciente de tus últimos 7 días.</span>
          </div>
          <div class="fitness-explain-box">
            <span style="font-size:11px; font-weight:700; color:#15803D;">● FRESCURA (TSB): ${tsb > 0 ? `+${tsb}` : tsb}</span>
            <span class="body-xs">${diag}</span>
          </div>
        </div>
      `;
    }
    window.AaronShadcnCharts.renderFitnessFreshnessChart(wrap, curve);
    return;
  }

  const isDesktop = typeof window !== "undefined" && window.innerWidth >= 1024;
  const W = isDesktop ? 960 : 480;
  const H = isDesktop ? 210 : 175;
  const padL = 46, padR = 16, padT = 18, padB = 26;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const allVals = curve.flatMap(p => [p.ctl, p.atl, p.tsb]);
  const minV = Math.min(...allVals, -10);
  const maxV = Math.max(...allVals, 20);
  const range = (maxV - minV) || 1;

  const toPath = (key) => curve.map((pt, i) => {
    const x = padL + (i / Math.max(1, curve.length - 1)) * plotW;
    const y = padT + plotH - ((pt[key] - minV) / range) * plotH;
    return `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(" ");

  const zeroY = padT + plotH - ((0 - minV) / range) * plotH;
  const last = curve[curve.length - 1];
  const midPt = curve[Math.floor((curve.length - 1) / 2)];
  const fmtD = (iso) => (iso || "").slice(5).split("-").reverse().join("/");

  const ctlPath = toPath('ctl');
  const ctlArea = ctlPath
    ? `${ctlPath} L${(padL + plotW).toFixed(1)},${(padT + plotH).toFixed(1)} L${padL.toFixed(1)},${(padT + plotH).toFixed(1)} Z`
    : "";

  wrap.innerHTML = `
    <svg id="fitness-svg-el" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet" style="width:100%; height:100%; cursor:crosshair; display:block; background:var(--surface);">
      <defs>
        <linearGradient id="strideCtlAreaGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="var(--curve-stroke-accent)" stop-opacity="0.28"/>
          <stop offset="100%" stop-color="var(--curve-stroke-accent)" stop-opacity="0"/>
        </linearGradient>
      </defs>
      <line x1="${padL}" y1="${padT}" x2="${W - padR}" y2="${padT}" stroke="var(--curve-grid-stroke)" stroke-width="1"/>
      <line x1="${padL}" y1="${zeroY.toFixed(1)}" x2="${W - padR}" y2="${zeroY.toFixed(1)}" stroke="var(--border-strong)" stroke-width="1" stroke-dasharray="4 3"/>
      <line x1="${padL}" y1="${padT + plotH}" x2="${W - padR}" y2="${padT + plotH}" stroke="var(--curve-grid-stroke)" stroke-width="1.5"/>
      <text x="${padL - 6}" y="${padT + 4}" text-anchor="end" font-size="11" fill="var(--text-muted)">${Math.round(maxV)} pts</text>
      <text x="${padL - 6}" y="${zeroY + 3}" text-anchor="end" font-size="11" fill="var(--text-muted)">0</text>
      <text x="${padL - 6}" y="${padT + plotH}" text-anchor="end" font-size="11" fill="var(--text-muted)">${Math.round(minV)}</text>
      <text x="${padL}" y="${H - 6}" text-anchor="start" font-size="11" fill="var(--text-muted)">${fmtD(curve[0].date) || "-90d"}</text>
      <text x="${padL + plotW / 2}" y="${H - 6}" text-anchor="middle" font-size="11" fill="var(--text-muted)">${fmtD(midPt.date) || "-45d"}</text>
      <text x="${W - padR}" y="${H - 6}" text-anchor="end" font-size="11" fill="var(--text-muted)">${fmtD(last.date) || "Hoy"}</text>
      ${ctlArea ? `<path d="${ctlArea}" fill="url(#strideCtlAreaGrad)"/>` : ""}
      <path d="${toPath('atl')}" fill="none" stroke="var(--curve-stroke-dark)" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" opacity="0.85"/>
      <path d="${ctlPath}" fill="none" stroke="var(--curve-stroke-accent)" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>
      <path d="${toPath('tsb')}" fill="none" stroke="var(--text-secondary)" stroke-width="1.8" stroke-linecap="round" stroke-dasharray="3 2"/>
      <line id="fitness-crosshair" x1="0" y1="${padT}" x2="0" y2="${padT + plotH}" stroke="var(--surface-dark)" stroke-width="1.2" stroke-dasharray="3 2" style="display:none;"/>
      <circle id="fitness-dot-ctl" cx="0" cy="0" r="4" fill="var(--accent-orange)" stroke="var(--surface)" stroke-width="2" style="display:none;"/>
    </svg>
  `;
  if (window.AaronCharts) window.AaronCharts.animate(wrap, { pointCount: curve.length });

  const svgEl = document.getElementById("fitness-svg-el");
  const crosshair = document.getElementById("fitness-crosshair");
  const dotCtl = document.getElementById("fitness-dot-ctl");
  if (svgEl) {
    const scrubFitness = (clientX) => {
      const rect = svgEl.getBoundingClientRect();
      if (!rect.width) return;
      const svgX = ((clientX - rect.left) / rect.width) * W;
      const clampedX = Math.max(padL, Math.min(padL + plotW, svgX));
      const frac = (clampedX - padL) / plotW;
      const idx = Math.min(curve.length - 1, Math.max(0, Math.round(frac * (curve.length - 1))));
      const pt = curve[idx];
      const ptX = padL + (idx / Math.max(1, curve.length - 1)) * plotW;
      const ptY = padT + plotH - ((pt.ctl - minV) / range) * plotH;

      if (crosshair) {
        crosshair.setAttribute("x1", ptX.toFixed(1));
        crosshair.setAttribute("x2", ptX.toFixed(1));
        crosshair.style.display = "block";
      }
      if (dotCtl) {
        dotCtl.setAttribute("cx", ptX.toFixed(1));
        dotCtl.setAttribute("cy", ptY.toFixed(1));
        dotCtl.style.display = "block";
      }
      if (tooltipEl) {
        tooltipEl.innerHTML = `
          <span style="font-weight:700;">${pt.date || ""}</span> ·
          <span style="color:#60A5FA;">CTL ${pt.ctl}</span> ·
          <span style="color:#FF7A33;">ATL ${pt.atl}</span> ·
          <span style="color:#4ADE80;">TSB ${pt.tsb > 0 ? `+${pt.tsb}` : pt.tsb}</span>
        `;
        tooltipEl.style.display = "flex";
      }
    };
    svgEl.addEventListener("mousemove", (e) => scrubFitness(e.clientX));
    svgEl.addEventListener("touchstart", (e) => { if (e.touches && e.touches[0]) scrubFitness(e.touches[0].clientX); }, { passive: true });
    svgEl.addEventListener("touchmove", (e) => { if (e.touches && e.touches[0]) scrubFitness(e.touches[0].clientX); }, { passive: true });
    svgEl.addEventListener("mouseleave", () => {
      if (crosshair) crosshair.style.display = "none";
      if (dotCtl) dotCtl.style.display = "none";
      if (tooltipEl) tooltipEl.style.display = "none";
    });
  }

  const legend = document.getElementById("fitness-legend");
  if (legend && last) {
    legend.innerHTML = `<span style="color:#0077CC; font-weight:700;">Forma ${last.ctl}</span> • <span style="color:#C23B00; font-weight:700;">Fatiga ${last.atl}</span> • <span style="color:#15803D; font-weight:700;">Frescura ${last.tsb}</span>`;
  }

  if (summaryEl && last) {
    const tsb = Number(last.tsb || 0);
    const diag = tsb >= 5
      ? "Descansado y fresco: momento óptimo para series exigentes o competición."
      : tsb >= -10
        ? "Equilibrio ideal: estás asimilando bien la carga semanal sin sobreentrenarte."
        : "Fatiga acumulada alta: prioriza rodajes suaves en Z2 o descanso para recuperar frescura.";

    summaryEl.innerHTML = `
      <div class="fitness-explain-grid">
        <div class="fitness-explain-box">
          <span style="font-size:11px; font-weight:700; color:#0077CC;">● FORMA (CTL): ${last.ctl}</span>
          <span class="body-xs">Tu condición física base acumulada en los últimos 42 días.</span>
        </div>
        <div class="fitness-explain-box">
          <span style="font-size:11px; font-weight:700; color:#C23B00;">● FATIGA (ATL): ${last.atl}</span>
          <span class="body-xs">El cansancio y carga reciente de tus últimos 7 días.</span>
        </div>
        <div class="fitness-explain-box">
          <span style="font-size:11px; font-weight:700; color:#15803D;">● FRESCURA (TSB): ${last.tsb > 0 ? `+${last.tsb}` : last.tsb}</span>
          <span class="body-xs">Diferencia entre Forma y Fatiga (+ descansado / − con carga).</span>
        </div>
      </div>
      <div class="fitness-diagnosis-pill">
        <strong style="color:#FF7A33;">Lectura actual:</strong> ${diag}
      </div>
    `;
  }
}

function renderPersonalRecords(prs) {
  const grid = document.getElementById("summit-prs-grid");
  if (!grid) return;
  if (!prs || prs.length === 0) {
    grid.innerHTML = `<p class="body-sm-muted" style="grid-column:1/-1;">Sincroniza tus carreras y salidas en bici para calcular tus récords.</p>`;
    return;
  }
  grid.innerHTML = prs.map(pr => `
    <div class="p-stat-box" style="text-align:left; cursor:pointer;" onclick="openActivityDetail('${pr.activity_id}')">
      <span class="label-caps" style="color: var(--primary); font-size:0.65rem;">🏆 ${pr.label}</span>
      <span class="p-stat-val tabular-num" style="color: var(--on-surface); font-size:1.05rem;">${pr.best_value}</span>
      <span class="body-xs tabular-num" style="color:var(--text-muted);">${pr.achieved_date || ""}</span>
    </div>
  `).join("");
}

const OSM_TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png";
const ARCGIS_FALLBACK_TILE_URL = "https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}";
let _feedMapInstances = [];

function renderStravaLeafletRoute(map, polyline) {
  const primaryLayer = L.tileLayer(OSM_TILE_URL, {
    attribution: "&copy; OpenStreetMap contributors",
    maxZoom: 19
  });

  let fallbackAdded = false;
  primaryLayer.on("tileerror", () => {
    if (fallbackAdded) return;
    fallbackAdded = true;
    map.removeLayer(primaryLayer);
    L.tileLayer(ARCGIS_FALLBACK_TILE_URL, {
      attribution: "&copy; Esri",
      maxZoom: 19
    }).addTo(map);
  });

  primaryLayer.addTo(map);
  const route = L.polyline(polyline, { color: "#FC5200", weight: 3.5, opacity: 0.95 }).addTo(map);
  const bounds = route.getBounds();
  map.fitBounds(bounds, { padding: [16, 16] });
  requestAnimationFrame(() => {
    map.invalidateSize();
    map.fitBounds(bounds, { padding: [16, 16] });
  });
  return route;
}

let _feedActivitiesCache = [];
const _feedPageSize = 20;
let _feedOffset = 0;
let _feedHasMore = false;
let _dashboardVisibleCount = 5;

function loadMoreActivities() {
  _dashboardVisibleCount += 10;
  if (_dashboardVisibleCount <= _feedActivitiesCache.length && !_feedHasMore) {
    loadActivitiesFeed(_feedPageSize, 0, false);
  } else {
    loadActivitiesFeed(_feedPageSize, _feedOffset, true);
  }
}

async function loadActivitiesFeed(limit = _feedPageSize, offset = 0, append = false) {
  const feedEl = document.getElementById("dashboard-activities-feed");
  const listEl = document.getElementById("metrics-history-list");
  if (!feedEl && !listEl) return;

  if (!append && _feedActivitiesCache.length === 0) {
    const skel = `<div class="skeleton-shimmer" style="height:120px; margin-bottom:12px;"></div><div class="skeleton-shimmer" style="height:120px;"></div>`;
    if (feedEl) feedEl.innerHTML = skel;
    if (listEl) listEl.innerHTML = skel;
  }

  try {
    const res = await aaronfitAuthFetch(`/api/activities?limit=${limit}&offset=${offset}`);
    if (!res.ok) return;
    const data = await res.json();
    const pageActs = data.activities || [];
    _feedHasMore = Boolean(data.has_more);
    if (append) {
      const seen = new Set(_feedActivitiesCache.map(x => String(x.external_id)));
      pageActs.forEach(x => {
        if (!seen.has(String(x.external_id))) _feedActivitiesCache.push(x);
      });
    } else {
      _feedActivitiesCache = pageActs;
    }
    _feedOffset = _feedActivitiesCache.length;
    const acts = _feedActivitiesCache;

    // Update Desktop Weekly Summary (Left Column Profile Card)
    const monday = getMondayOfCurrentWeek();
    let weekRunKm = 0, weekBikeKm = 0, weekStrengthCount = 0;
    acts.forEach(a => {
      if (!a.start_date) return;
      const dt = new Date(a.start_date);
      if (dt >= monday) {
        if (a.sport_type === "Carrera") weekRunKm += Number(a.distance_km || 0);
        else if (a.sport_type === "Ciclismo") weekBikeKm += Number(a.distance_km || 0);
        else if (a.sport_type === "Fuerza") weekStrengthCount++;
      }
    });
    const elWeekRun = document.getElementById("desktop-week-run-km");
    const elWeekBike = document.getElementById("desktop-week-bike-km");
    const elWeekStr = document.getElementById("desktop-week-strength-count");
    if (elWeekRun) elWeekRun.textContent = `${weekRunKm.toFixed(1)} km`;
    if (elWeekBike) elWeekBike.textContent = `${weekBikeKm.toFixed(1)} km`;
    if (elWeekStr) elWeekStr.textContent = `${weekStrengthCount} ses`;

    if (acts.length === 0) {
      const emptyMsg = `
        <div class="glass-card" style="text-align:center; padding: 24px 16px;">
          <p class="body-md" style="font-weight:700; margin-bottom:4px;">Sin actividades sincronizadas todavía</p>
          <p class="body-sm-muted" style="margin-bottom:12px;">Conecta o sincroniza tu Garmin Connect para ver tus rutas, ritmos y mapas aquí.</p>
          <button type="button" class="btn btn-primary" style="margin:0 auto;" onclick="syncGarminNow()">Sincronizar Garmin Ahora</button>
        </div>`;
      if (feedEl) feedEl.innerHTML = emptyMsg;
      if (listEl) listEl.innerHTML = emptyMsg;
      return;
    }

    let feedHtml = "";
    let listHtml = "";

    acts.forEach((a, idx) => {
      const isFuerza = a.sport_type === "Fuerza";
      const isBici = a.sport_type === "Ciclismo";
      const sportSvg = isFuerza
        ? `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#FC5200" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m6.5 6.5 11 11"/><path d="m21 21-1-1"/><path d="m3 3 1 1"/><path d="m18 22 4-4"/><path d="m2 6 4-4"/></svg>`
        : isBici
        ? `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#0077CC" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="18.5" cy="17.5" r="3.5"/><circle cx="5.5" cy="17.5" r="3.5"/><circle cx="15" cy="5" r="1"/><path d="M12 17.5V14l-3-3 4-3 2 3h2"/></svg>`
        : `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#16A34A" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="15" cy="4" r="2"/><path d="M10.5 9.5 7 11.5l1 3.5"/><path d="m14 9.5 3.5 2.5 2.5-.5"/><path d="m13.5 9.5-2.5 5 3.5 2.5 1.5 4.5"/><path d="m11 14.5-4 2.5-2 3.5"/></svg>`;
      const badgeBg = isFuerza ? "rgba(252,82,0,0.10)" : isBici ? "rgba(0,119,204,0.10)" : "rgba(22,163,74,0.10)";
      const badgeColor = isFuerza ? "#FC5200" : isBici ? "#0077CC" : "#16A34A";
      const paceOrSpeed = isBici && a.duration_min > 0
        ? `${((a.distance_km || 0) / (a.duration_min / 60)).toFixed(1)} km/h`
        : (a.avg_pace_str || `${Math.round(a.duration_min || 0)} min`);
      const distVal = a.distance_km ? `${a.distance_km} km` : `${Math.round(a.duration_min || 0)} min`;
      const elevVal = `+${Math.round(a.elevation_gain || 0)} m`;
      const hasPoly = Array.isArray(a.polyline) && a.polyline.length > 2;

      if (idx < _dashboardVisibleCount) {
        feedHtml += `
        <article class="glass-card strava-feed-card" onclick="openActivityDetail('${a.external_id}')">
          <div class="strava-feed-header">
            <div class="strava-feed-meta">
              <span class="strava-feed-avatar">${sportSvg}</span>
              <div>
                <a href="/actividad/${a.external_id}" class="strava-feed-title" style="text-decoration:none; display:block;" onclick="event.preventDefault(); event.stopPropagation(); openActivityDetail('${a.external_id}')">${a.name}</a>
                <span class="strava-feed-date tabular-num">${a.start_date} • ${a.sport_type}</span>
              </div>
            </div>
            <span class="pill-tag" style="background:${badgeBg}; color:${badgeColor};">${a.sport_type}</span>
          </div>
          <div class="strava-feed-metrics">
            <div class="strava-feed-metric">
              <span class="label-caps">DISTANCIA</span>
              <strong class="tabular-num">${distVal}</strong>
            </div>
            <div class="strava-feed-metric">
              <span class="label-caps">${isBici ? "VELOCIDAD" : "RITMO"}</span>
              <strong class="tabular-num">${paceOrSpeed}</strong>
            </div>
            <div class="strava-feed-metric">
              <span class="label-caps">DESNIVEL</span>
              <strong class="tabular-num">${elevVal}</strong>
            </div>
          </div>
          ${hasPoly ? `<div id="feed-minimap-${idx}" class="activity-feed-map"></div>` : ""}
        </article>
      `;
      }

      if (idx < _dashboardVisibleCount) {
        listHtml += `
          <div class="history-card-item" onclick="openActivityDetail('${a.external_id}')" style="cursor:pointer; border-left: 3px solid ${badgeColor};">
            <div class="history-card-header">
              <span class="label-caps tabular-num">${a.start_date}</span>
              <span class="pill-tag" style="background:${badgeBg}; color:${badgeColor};">${a.sport_type}</span>
            </div>
            <div class="history-title-row">
              <span class="headline-sm">${a.name}</span>
            </div>
            <div style="display:grid; grid-template-columns:repeat(3,1fr); gap:6px; margin-top:6px;">
              <div><span class="body-xs" style="color:var(--text-muted); display:block;">DISTANCIA</span><strong class="tabular-num">${distVal}</strong></div>
              <div><span class="body-xs" style="color:var(--text-muted); display:block;">${isBici ? 'VELOCIDAD' : 'RITMO'}</span><strong class="tabular-num">${paceOrSpeed}</strong></div>
              <div><span class="body-xs" style="color:var(--text-muted); display:block;">DESNIVEL</span><strong class="tabular-num">${elevVal}</strong></div>
            </div>
          </div>
        `;
      }
    });

    const canShowMore = (acts.length > _dashboardVisibleCount) || _feedHasMore;
    const loadMoreBtn = canShowMore
      ? `<button type="button" class="btn btn-ghost" style="width:100%; border-radius:9999px; margin-top:4px;" onclick="loadMoreActivities()">Cargar más actividades</button>`
      : "";

    if (feedEl) feedEl.innerHTML = feedHtml + loadMoreBtn;
    if (listEl) {
      listEl.dataset.feedLoaded = "1";
      listEl.innerHTML = listHtml;
    }
    renderHistoryTab(acts);

    // Render interactive Leaflet Voyager maps for activities with GPS polylines
    _feedMapInstances.forEach(m => { try { m.remove(); } catch (e) {} });
    _feedMapInstances = [];
    if (window.L && feedEl) {
      acts.forEach((a, idx) => {
        if (Array.isArray(a.polyline) && a.polyline.length > 2) {
          const mapEl = document.getElementById(`feed-minimap-${idx}`);
          if (!mapEl) return;
          const mapRect = mapEl.getBoundingClientRect();
          if (mapRect.width === 0 || mapRect.height === 0) return;
          if (mapEl._leaflet_id) {
            mapEl._leaflet_id = null;
            mapEl.innerHTML = "";
          }
          const m = L.map(mapEl, { zoomControl: false, attributionControl: false, dragging: false, scrollWheelZoom: false, zoomAnimation: false, fadeAnimation: false });
          renderStravaLeafletRoute(m, a.polyline);
          _feedMapInstances.push(m);
        }
      });
    }
  } catch (e) {
    console.warn("Activities feed load error:", e);
  }
}

let _historySportFilter = "Todo";
let _historyMonthCursor = new Date();
_historyMonthCursor.setDate(1);

function setHistorySportFilter(sport, btnEl) {
  _historySportFilter = sport || "Todo";
  document.querySelectorAll("#history-sport-filters .stride-seg-btn").forEach((b) => {
    b.classList.toggle("active", b.getAttribute("data-sport") === _historySportFilter);
  });
  if (btnEl) btnEl.classList.add("active");
  renderHistoryTab(_feedActivitiesCache || []);
}

function shiftHistoryMonth(delta) {
  _historyMonthCursor = new Date(_historyMonthCursor.getFullYear(), _historyMonthCursor.getMonth() + delta, 1);
  renderHistoryTab(_feedActivitiesCache || []);
}

function renderHistoryTab(actsList) {
  const calCard = document.getElementById("history-calendar-card");
  const feedWrap = document.getElementById("history-tab-feed-wrap");
  const deltaEl = document.getElementById("history-month-delta");
  if (!calCard && !feedWrap) return;

  const allActs = Array.isArray(actsList) ? actsList : [];
  const filtered = _historySportFilter === "Todo"
    ? allActs
    : allActs.filter((a) => a.sport_type === _historySportFilter);

  const year = _historyMonthCursor.getFullYear();
  const month = _historyMonthCursor.getMonth();
  const monthNames = ["Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"];
  const monthPrefix = `${year}-${String(month + 1).padStart(2, "0")}`;
  const monthActs = filtered.filter((a) => String(a.start_date || "").startsWith(monthPrefix));
  const monthKm = monthActs.reduce((s, a) => s + Number(a.distance_km || 0), 0);

  const daysByDate = {};
  monthActs.forEach((a) => {
    const key = String(a.start_date || "").slice(0, 10);
    if (!daysByDate[key]) daysByDate[key] = [];
    daysByDate[key].push(a);
  });

  const plannedByDate = {};
  if (_latestWeeklyPlan && Array.isArray(_latestWeeklyPlan.dias)) {
    _latestWeeklyPlan.dias.forEach((d) => {
      if (d.fecha && d.tipo !== "Descanso" && !d.completado && !d.cancelado) {
        plannedByDate[String(d.fecha).slice(0, 10)] = d;
      }
    });
  }

  const todayIso = new Date().toISOString().slice(0, 10);
  const firstDow = (new Date(year, month, 1).getDay() + 6) % 7;
  const daysInMonth = new Date(year, month + 1, 0).getDate();
  const dayCells = [];
  for (let i = 0; i < firstDow; i++) {
    dayCells.push(`<div class="stride-hcal-cell is-empty"></div>`);
  }
  for (let day = 1; day <= daysInMonth; day++) {
    const iso = `${monthPrefix}-${String(day).padStart(2, "0")}`;
    const dayActs = daysByDate[iso] || [];
    const isToday = iso === todayIso;
    const isPlanned = !dayActs.length && !!plannedByDate[iso];
    const cls = [
      "stride-hcal-day",
      dayActs.length > 0 ? "is-done" : "",
      isToday ? "is-today" : "",
      isPlanned ? "is-planned" : ""
    ].filter(Boolean).join(" ");
    const clickAttr = dayActs.length > 0 ? `onclick="openActivityDetail('${dayActs[0].external_id}')"` : "";
    dayCells.push(`<button type="button" class="${cls}" ${clickAttr} ${dayActs.length === 0 ? "disabled" : ""} aria-label="${iso}">${day}</button>`);
  }

  if (calCard) {
    calCard.innerHTML = `
      <div class="stride-hcal-top">
        <div>
          <span class="stride-plan-kicker">${monthNames[month].toUpperCase()} ${year}</span>
          <div class="stride-hcal-total">
            <strong class="tabular-num">${monthKm.toFixed(1)}</strong>
            <span>km · ${monthActs.length} sesiones</span>
          </div>
        </div>
        <div style="display:flex; gap:8px;">
          <button type="button" class="stride-hcal-nav-btn" onclick="shiftHistoryMonth(-1)" aria-label="Mes anterior">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 18 9 12 15 6"/></svg>
          </button>
          <button type="button" class="stride-hcal-nav-btn" onclick="shiftHistoryMonth(1)" aria-label="Mes siguiente">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>
          </button>
        </div>
      </div>
      <div class="stride-hcal-weekdays">
        <span>L</span><span>M</span><span>X</span><span>J</span><span>V</span><span>S</span><span>D</span>
      </div>
      <div class="stride-hcal-grid">${dayCells.join("")}</div>
      <div class="stride-hcal-legend">
        <span><i class="dot-done"></i> Realizado</span>
        <span><i class="dot-today"></i> Hoy</span>
        <span><i class="dot-planned"></i> Planificado</span>
        <span class="legend-muted">Sin círculo = descanso</span>
      </div>
    `;
  }

  if (deltaEl) {
    deltaEl.textContent = `${filtered.length} actividades`;
  }

  if (feedWrap) {
    if (filtered.length === 0) {
      feedWrap.innerHTML = `
        <div style="text-align:center; padding:28px 18px;">
          <p style="font-weight:600; font-size:15px; color:#111111; margin:0 0 4px;">Sin actividades para este filtro</p>
          <p style="font-size:13px; color:#6B6B6B; margin:0 0 12px;">Sincroniza Garmin Connect o cambia el filtro de deporte.</p>
          <button type="button" class="btn btn-primary" onclick="syncGarminNow()">Sincronizar Garmin</button>
        </div>
      `;
      return;
    }

    const rowsHtml = filtered.map((a) => {
      const isFuerza = a.sport_type === "Fuerza";
      const isBici = a.sport_type === "Ciclismo";
      const strokeCol = isFuerza ? "#111111" : isBici ? "#0066B3" : "#EE5A2B";
      const paceOrSpeed = isBici && a.duration_min > 0
        ? `${((a.distance_km || 0) / (a.duration_min / 60)).toFixed(1)} km/h`
        : (a.avg_pace_str || `${Math.round(a.duration_min || 0)} min`);
      const distNum = a.distance_km ? `${Number(a.distance_km).toFixed(1)}` : `${Math.round(a.duration_min || 0)}`;
      const distUnit = a.distance_km ? "km" : "min";
      const elevTxt = a.elevation_gain ? `+${Math.round(a.elevation_gain)} m` : "";
      const meta = [a.start_date, a.sport_type, paceOrSpeed, elevTxt].filter(Boolean).join(" · ");
      const miniThumb = isFuerza
        ? `<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="${strokeCol}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m6.5 6.5 11 11"/><path d="m21 21-1-1"/><path d="m3 3 1 1"/><path d="m18 22 4-4"/><path d="m2 6 4-4"/></svg>`
        : `<svg width="48" height="48" viewBox="0 0 48 48" fill="none"><path d="M0 14H48M16 0V48M32 0V48M0 34H48" stroke="#E2E2DF" stroke-width="1"/><path d="M11 32 L17 16 L29 14 L37 24 L31 35 L18 35 Z" stroke="${strokeCol}" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round"/></svg>`;

      return `
        <button type="button" class="stride-up-next-item stride-history-row" onclick="openActivityDetail('${a.external_id}')">
          <div class="stride-mini-route">${miniThumb}</div>
          <div style="flex:1; min-width:0;">
            <div style="font-weight:600; font-size:15px; line-height:1.3; color:#111111; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${a.name}</div>
            <div style="font-weight:400; font-size:13px; line-height:1.3; color:#6B6B6B; margin-top:2px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${meta}</div>
          </div>
          <div class="stride-history-dist tabular-num">
            <strong>${distNum}</strong><span>${distUnit}</span>
          </div>
        </button>
      `;
    }).join("");

    const loadMoreHtml = _feedHasMore
      ? `<div style="padding:12px 14px; border-top:1px solid #ECECEA;"><button type="button" class="btn btn-ghost" style="width:100%; border-radius:999px;" onclick="loadMoreActivities()">Cargar más actividades</button></div>`
      : "";

    feedWrap.innerHTML = rowsHtml + loadMoreHtml;
  }
}

let _currentDetailActivity = null;
let _detailStreamState = { pace: true, hr: true, cadence: false, temp: false };
let _detailSelectedSplitIdx = null;
let _detailMapCursorMarker = null;
let _detailMapHighlightLayer = null;
let _detailMapInitTimer = null;

function _destroyDetailMap() {
  if (_detailMapInitTimer) {
    clearTimeout(_detailMapInitTimer);
    _detailMapInitTimer = null;
  }
  if (_detailMapInstance) {
    try {
      _detailMapInstance.stop();
      _detailMapInstance.off();
      _detailMapInstance.remove();
    } catch (_) {}
    _detailMapInstance = null;
  }
  _detailMapCursorMarker = null;
  _detailMapHighlightLayer = null;
  const mapCont = document.getElementById("detail-map-container");
  if (mapCont && mapCont._leaflet_id) {
    mapCont._leaflet_id = null;
    mapCont.innerHTML = "";
  }
}

function _getSplitKmBounds(splits, idx) {
  if (!splits || idx < 0 || idx >= splits.length) return [0, 0];
  let acc = 0;
  for (let i = 0; i < idx; i++) {
    acc += splits[i].is_partial ? Number(splits[i].km || 0) : 1.0;
  }
  const len = splits[idx].is_partial ? Number(splits[idx].km || 0) : 1.0;
  return [acc, acc + len];
}

function _fmtSecMS(sec) {
  if (sec === null || sec === undefined || isNaN(sec)) return "—";
  const s = Math.max(0, Math.round(sec));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${m}:${String(r).padStart(2, "0")}`;
}

function _syncMapMarkerAtIndex(idx) {
  const act = _currentDetailActivity;
  if (!_detailMapInstance || !window.L || !act || !act.polyline || act.polyline.length < 2) return;
  const cs = act.chart_series || {};
  const n = Math.max(1, (cs.dist_km || []).length - 1);
  const ratio = Math.min(1, Math.max(0, idx / n));
  const polyIdx = Math.min(act.polyline.length - 1, Math.round(ratio * (act.polyline.length - 1)));
  const pt = act.polyline[polyIdx];
  if (!pt) return;
  if (!_detailMapCursorMarker) {
    _detailMapCursorMarker = L.circleMarker(pt, {
      radius: 7,
      color: "#FFFFFF",
      weight: 3,
      fillColor: "#FF5500",
      fillOpacity: 1
    }).addTo(_detailMapInstance);
  } else {
    _detailMapCursorMarker.setLatLng(pt);
  }
}

function selectActivitySplit(idx) {
  const act = _currentDetailActivity;
  if (!act || !act.splits || !act.splits[idx]) return;
  _detailSelectedSplitIdx = _detailSelectedSplitIdx === idx ? null : idx;

  document.querySelectorAll("#detail-splits-list .detail-split-row").forEach((el) => {
    const rowIdx = Number(el.getAttribute("data-split-idx"));
    el.classList.toggle("active", rowIdx === _detailSelectedSplitIdx);
  });

  const inspector = document.getElementById("detail-split-inspector");
  if (_detailSelectedSplitIdx === null) {
    if (inspector) inspector.style.display = "none";
    if (_detailMapHighlightLayer && _detailMapInstance) {
      _detailMapInstance.removeLayer(_detailMapHighlightLayer);
      _detailMapHighlightLayer = null;
    }
    renderStravaDetailChart(act.chart_series || {});
    return;
  }

  const s = act.splits[idx];
  const [startKm, endKm] = _getSplitKmBounds(act.splits, idx);
  const cs = act.chart_series || {};
  const dists = cs.dist_km || [];
  const cads = cs.cadence || [];
  const temps = cs.temp_c || [];

  const inRange = (arr) => {
    const vals = [];
    for (let i = 0; i < dists.length; i++) {
      const d = Number(dists[i]);
      if (d >= startKm && d <= endKm && arr[i] !== null && arr[i] !== undefined) {
        vals.push(Number(arr[i]));
      }
    }
    return vals.length ? (vals.reduce((a, b) => a + b, 0) / vals.length) : null;
  };

  const avgCad = inRange(cads);
  const avgTemp = inRange(temps);
  const elevTxt = s.elev_diff !== undefined && s.elev_diff !== null ? `${s.elev_diff >= 0 ? "+" : ""}${Math.round(s.elev_diff)} m` : "—";
  const splitTitle = s.is_partial ? `Último parcial (${s.km} km)` : `Parcial Km ${s.km}`;

  if (inspector) {
    inspector.style.display = "flex";
    inspector.innerHTML = `
      <div class="detail-split-inspector-head">
        <div>
          <span style="font-size:0.68rem; font-weight:700; letter-spacing:0.06em; color:#FF7A33; display:block;">DETALLE DEL PARCIAL</span>
          <strong style="font-size:0.95rem; color:#FFFFFF;">${splitTitle}</strong>
        </div>
        <button type="button" class="strava-chip-btn" style="padding:3px 9px; font-size:0.72rem; background:rgba(255,255,255,0.12); color:#FFFFFF; border:none;" onclick="selectActivitySplit(${idx})">Cerrar</button>
      </div>
      <div class="detail-split-inspector-grid">
        <div class="detail-split-metric"><span>Ritmo</span><strong>${s.pace_str || "—"}</strong></div>
        <div class="detail-split-metric"><span>GAP</span><strong>${s.gap_str || "—"}</strong></div>
        <div class="detail-split-metric"><span>FC Media</span><strong>${s.avg_hr ? `${s.avg_hr} ppm` : "—"}</strong></div>
        <div class="detail-split-metric"><span>Desnivel</span><strong>${elevTxt}</strong></div>
        <div class="detail-split-metric"><span>Cadencia</span><strong>${avgCad ? `${Math.round(avgCad)} ppm` : (act.avg_cadence ? `${act.avg_cadence} ppm` : "—")}</strong></div>
        <div class="detail-split-metric"><span>Temp</span><strong>${avgTemp !== null ? `${avgTemp.toFixed(1)} °C` : (act.avg_temp_c !== null && act.avg_temp_c !== undefined ? `${Number(act.avg_temp_c).toFixed(1)} °C` : "—")}</strong></div>
      </div>
    `;
  }

  // Highlight km segment on Leaflet map
  if (_detailMapInstance && window.L && act.polyline && act.polyline.length > 2) {
    if (_detailMapHighlightLayer) {
      _detailMapInstance.removeLayer(_detailMapHighlightLayer);
      _detailMapHighlightLayer = null;
    }
    const totalKm = Math.max(0.1, Number(act.distance_km || (dists.length ? dists[dists.length - 1] : 1)));
    const pStart = Math.max(0, Math.floor((startKm / totalKm) * (act.polyline.length - 1)));
    const pEnd = Math.min(act.polyline.length - 1, Math.ceil((endKm / totalKm) * (act.polyline.length - 1)));
    const segPts = act.polyline.slice(pStart, Math.max(pStart + 2, pEnd + 1));
    if (segPts.length >= 2) {
      _detailMapHighlightLayer = L.polyline(segPts, {
        color: "#111113",
        weight: 6,
        opacity: 0.95
      }).addTo(_detailMapInstance);
      _detailMapInstance.fitBounds(_detailMapHighlightLayer.getBounds(), { padding: [36, 36], maxZoom: 16 });
    }
  }

  renderStravaDetailChart(act.chart_series || {});
}

function _fmtDurationHMS(mins) {
  const totalSec = Math.max(0, Math.round(Number(mins || 0) * 60));
  const h = Math.floor(totalSec / 3600);
  const m = Math.floor((totalSec % 3600) / 60);
  const s = totalSec % 60;
  return h > 0 ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}` : `${m}:${String(s).padStart(2, "0")}`;
}

function scrollDetailSection(secId, btnEl) {
  document.querySelectorAll(".strava-detail-sidebar .detail-nav-item").forEach(b => b.classList.remove("active"));
  if (btnEl) btnEl.classList.add("active");
  const target = document.getElementById(secId);
  if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
}

async function saveActivityNotes() {
  if (!_currentDetailActivity) return;
  const description = document.getElementById("detail-input-description")?.value ?? "";
  const private_notes = document.getElementById("detail-input-notes")?.value ?? "";
  try {
    const res = await aaronfitAuthFetch(`/api/activities/${_currentDetailActivity.external_id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ description, private_notes })
    });
    if (res.ok) showSuccessBanner("Descripción y notas privadas guardadas.");
  } catch (e) {}
}

async function saveActivityGear(gearIdVal) {
  if (!_currentDetailActivity) return;
  const gear_id = parseInt(gearIdVal || "0", 10);
  try {
    const res = await aaronfitAuthFetch(`/api/activities/${_currentDetailActivity.external_id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ gear_id })
    });
    if (res.ok) showSuccessBanner("Material asignado a la actividad.");
  } catch (e) {}
}

function toggleChartLayer(layerKey) {
  _detailStreamState[layerKey] = !_detailStreamState[layerKey];
  window._detailChartToggleTriggered = true;
  if (_currentDetailActivity) renderStravaDetailChart(_currentDetailActivity.chart_series || {});
}

function _cleanAndSmoothSeries(rawArr, windowSize = 5, minValid = null, maxValid = null) {
  if (!Array.isArray(rawArr) || rawArr.length === 0) return [];
  const filtered = rawArr.map(v => {
    if (v === null || v === undefined || isNaN(v)) return null;
    const n = Number(v);
    if (minValid !== null && n < minValid) return null;
    if (maxValid !== null && n > maxValid) return null;
    return n;
  });
  const half = Math.floor(windowSize / 2);
  return filtered.map((v, i) => {
    if (v === null) return null;
    let sum = 0, cnt = 0;
    for (let k = Math.max(0, i - half); k <= Math.min(filtered.length - 1, i + half); k++) {
      if (filtered[k] !== null) {
        sum += filtered[k];
        cnt++;
      }
    }
    return cnt > 0 ? (sum / cnt) : null;
  });
}

function renderStravaDetailChart(series) {
  const act = _currentDetailActivity || { chart_series: series || {} };
  const chartCard = document.getElementById("detail-chart-card");
  const chartSvg = document.getElementById("detail-chart-svg");
  const togglesEl = document.getElementById("detail-stream-toggles");
  const tooltipEl = document.getElementById("detail-chart-tooltip");
  if (!chartSvg || !togglesEl) return;

  const cs = series || act.chart_series || {};
  const dists = cs.dist_km || [];

  // Rolling average (5-7 pts) + spike filter (pace 2:30/km to 12:00/km)
  const smoothElev = _cleanAndSmoothSeries(cs.elevation_m || [], 5, -200, 6000);
  const smoothPace = _cleanAndSmoothSeries(cs.pace_sec || [], 5, 150, 720);
  const smoothHr = _cleanAndSmoothSeries(cs.hr || [], 3, 40, 230);
  const smoothCad = _cleanAndSmoothSeries(cs.cadence || [], 3, 40, 240);
  const cleanTemp = _cleanAndSmoothSeries(cs.temp_c || [], 3, -30, 60);

  const elevs = smoothElev.filter(v => v !== null);
  const paces = smoothPace.filter(v => v !== null);
  const hrs = smoothHr.filter(v => v !== null);
  const cads = smoothCad.filter(v => v !== null);
  const temps = cleanTemp.filter(v => v !== null);

  const avg = (arr) => arr.length ? (arr.reduce((a, b) => a + b, 0) / arr.length) : null;
  const avgPaceSec = avg(paces);
  const avgPaceStr = avgPaceSec ? `${Math.floor(avgPaceSec / 60)}:${String(Math.round(avgPaceSec % 60)).padStart(2, "0")} /km` : (act.avg_pace_str || "Sin datos");
  const avgHrVal = avg(hrs) ? `${Math.round(avg(hrs))} ppm` : (act.avg_hr ? `${Math.round(act.avg_hr)} ppm` : "Sin datos");
  const avgCadVal = avg(cads) ? `${Math.round(avg(cads))} ppm` : (act.avg_cadence ? `${act.avg_cadence} ppm` : "Sin datos");
  const avgTempVal = avg(temps) !== null ? `${avg(temps).toFixed(1)} °C` : (act.avg_temp_c !== null && act.avg_temp_c !== undefined ? `${Number(act.avg_temp_c).toFixed(1)} °C` : "Sin datos");

  const streamsMeta = [
    { key: "pace", label: "Ritmo", avg: avgPaceStr, color: "#0077CC", data: smoothPace, invert: true, unit: "min/km" },
    { key: "hr", label: "Frecuencia cardíaca", avg: avgHrVal, color: "#E53935", data: smoothHr, invert: false, unit: "ppm" },
    { key: "cadence", label: "Cadencia", avg: avgCadVal, color: "#8E24AA", data: smoothCad, invert: false, unit: "ppm" },
    { key: "temp", label: "Temperatura", avg: avgTempVal, color: "#FB8C00", data: cleanTemp, invert: false, unit: "°C" }
  ];

  togglesEl.innerHTML = streamsMeta.map(s => {
    const isOn = !!_detailStreamState[s.key];
    return `
      <div class="detail-toggle-row">
        <div>
          <span class="body-xs" style="display:flex; align-items:center; gap:6px; font-weight:700; color:var(--text-secondary);">
            <span style="width:8px; height:8px; border-radius:50%; background:${s.color}; display:inline-block;"></span>
            ${s.label}
          </span>
          <strong class="tabular-num" style="font-size:0.9rem; color:var(--on-surface);">${s.avg}</strong>
        </div>
        <button type="button" class="detail-toggle-btn ${isOn ? "on" : ""}" onclick="toggleChartLayer('${s.key}')">${isOn ? "Sí" : "No"}</button>
      </div>
    `;
  }).join("");

  if (!dists || dists.length < 4) {
    if (window.AaronShadcnCharts && typeof window.AaronShadcnCharts.unmountChart === "function") {
      window.AaronShadcnCharts.unmountChart(chartSvg);
    }
    if (chartCard) chartCard.style.display = "flex";
    chartSvg.innerHTML = `<div style="height:100%; display:flex; align-items:center; justify-content:center;" class="body-xs">Sin datos de telemetría GPS en esta sesión.</div>`;
    return;
  }

  if (window.AaronShadcnCharts && typeof window.AaronShadcnCharts.renderActivityDetailChart === "function") {
    if (chartCard) chartCard.style.display = "flex";
    const step = Math.max(1, Math.floor(dists.length / 260));
    const chartData = [];
    for (let i = 0; i < dists.length; i += step) {
      chartData.push({
        distLabel: Number(dists[i] || 0).toFixed(1),
        elev: smoothElev[i] != null ? Math.round(smoothElev[i]) : null,
        pace: smoothPace[i] != null ? Math.round(smoothPace[i]) : null,
        hr: smoothHr[i] != null ? Math.round(smoothHr[i]) : null,
        cadence: smoothCad[i] != null ? Math.round(smoothCad[i]) : null,
        temp: cleanTemp[i] != null ? Math.round(cleanTemp[i] * 10) / 10 : null,
      });
    }
    window.AaronShadcnCharts.renderActivityDetailChart(chartSvg, chartData, _detailStreamState);
    return;
  }

  const W = 680, H = 220;
  const padL = 44, padR = 52, padT = 14, padB = 26;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const maxDist = Math.max(0.1, Number(dists[dists.length - 1] || act.distance_km || 1));

  const buildCoords = (rawArr, invert = false) => {
    const valid = rawArr.filter(v => v !== null && v !== undefined);
    if (valid.length < 3) return { path: "", coords: [], mn: 0, mx: 0 };
    const mn = Math.min(...valid), mx = Math.max(...valid), rng = (mx - mn) || 1;
    const coords = new Array(rawArr.length).fill(null);
    const pts = [];
    rawArr.forEach((v, i) => {
      if (v === null || v === undefined) return;
      const x = padL + (i / Math.max(1, rawArr.length - 1)) * plotW;
      const norm = (v - mn) / rng;
      const y = invert ? (padT + norm * plotH) : (padT + plotH - norm * plotH);
      coords[i] = { x, y, v };
      pts.push(`${pts.length === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`);
    });
    return { path: pts.join(" "), coords, mn, mx };
  };

  const elevRes = buildCoords(smoothElev, false);
  const elevLine = elevRes.path;
  const elevArea = elevLine
    ? `${elevLine} L${(padL + plotW).toFixed(1)},${(padT + plotH).toFixed(1)} L${padL.toFixed(1)},${(padT + plotH).toFixed(1)} Z`
    : "";

  // Y-axis elevation ticks & horizontal gridlines
  const minElev = elevs.length ? Math.round(Math.min(...elevs)) : 0;
  const maxElev = elevs.length ? Math.round(Math.max(...elevs)) : 100;
  const midElev = Math.round((minElev + maxElev) / 2);
  const yTicks = [
    { y: padT, label: `${maxElev}m` },
    { y: padT + plotH * 0.5, label: `${midElev}m` },
    { y: padT + plotH, label: `${minElev}m` }
  ];
  const gridSvg = yTicks.map(t => `
    <line x1="${padL}" y1="${t.y.toFixed(1)}" x2="${W - padR}" y2="${t.y.toFixed(1)}" stroke="#E5E5EA" stroke-dasharray="3 4" stroke-width="1"/>
    <text x="${padL - 6}" y="${(t.y + 3).toFixed(1)}" text-anchor="end" font-size="10" fill="#5B5B66" font-family="Geist, sans-serif">${t.label}</text>
  `).join("");

  // X-axis distance ticks
  const xTickCount = 4;
  const xTicksSvg = Array.from({ length: xTickCount + 1 }, (_, i) => {
    const frac = i / xTickCount;
    const x = padL + frac * plotW;
    const dLbl = `${(frac * maxDist).toFixed(1)} km`;
    const anchor = i === 0 ? "start" : i === xTickCount ? "end" : "middle";
    return `<text x="${x.toFixed(1)}" y="${H - 6}" text-anchor="${anchor}" font-size="10" fill="#5B5B66" font-family="Geist, sans-serif">${dLbl}</text>`;
  }).join("");

  // Optional selected split highlight band
  let splitBandSvg = "";
  if (_detailSelectedSplitIdx !== null && act.splits && act.splits[_detailSelectedSplitIdx]) {
    const [sKm, eKm] = _getSplitKmBounds(act.splits, _detailSelectedSplitIdx);
    const x1 = padL + Math.min(1, sKm / maxDist) * plotW;
    const x2 = padL + Math.min(1, eKm / maxDist) * plotW;
    splitBandSvg = `<rect x="${x1.toFixed(1)}" y="${padT}" width="${Math.max(4, x2 - x1).toFixed(1)}" height="${plotH}" fill="rgba(255, 85, 0, 0.14)" stroke="rgba(255, 85, 0, 0.45)" stroke-width="1"/>`;
  }

  // Right Y-axis for active primary stream (Pace inverted: fast on top, slow at bottom; or HR in ppm)
  let rightAxisSvg = "";
  const activeStream = streamsMeta.find(s => _detailStreamState[s.key] && s.data.filter(v => v !== null).length >= 3);
  if (activeStream) {
    const aRes = buildCoords(activeStream.data, activeStream.invert);
    const topVal = activeStream.invert ? aRes.mn : aRes.mx;
    const botVal = activeStream.invert ? aRes.mx : aRes.mn;
    const fmtAxisVal = (v) => activeStream.key === "pace" ? _fmtSecMS(v) : activeStream.key === "temp" ? `${v.toFixed(1)}°` : `${Math.round(v)}`;
    rightAxisSvg = `
      <text x="${W - padR + 5}" y="${padT + 4}" text-anchor="start" font-size="9.5" fill="${activeStream.color}" font-family="Geist, sans-serif">${fmtAxisVal(topVal)}</text>
      <text x="${W - padR + 5}" y="${padT + plotH / 2 + 3}" text-anchor="start" font-size="9" fill="${activeStream.color}" font-family="Geist, sans-serif">${activeStream.unit}</text>
      <text x="${W - padR + 5}" y="${padT + plotH}" text-anchor="start" font-size="9.5" fill="${activeStream.color}" font-family="Geist, sans-serif">${fmtAxisVal(botVal)}</text>
    `;
  }

  const overlays = streamsMeta
    .filter(s => _detailStreamState[s.key])
    .map(s => {
      const res = buildCoords(s.data, s.invert);
      return res.path ? `<path d="${res.path}" fill="none" stroke="${s.color}" stroke-width="2.2" stroke-linecap="round"/>` : "";
    })
    .join("");

  chartSvg.innerHTML = `
    <svg id="detail-streams-svg-el" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="width:100%; height:100%; background:#FFFFFF; border:1px solid rgba(0,0,0,0.06); border-radius:16px; cursor:crosshair; display:block;">
      <defs>
        <linearGradient id="strideElevGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#111113" stop-opacity="0.16"/>
          <stop offset="100%" stop-color="#111113" stop-opacity="0.02"/>
        </linearGradient>
      </defs>
      ${gridSvg}
      ${rightAxisSvg}
      ${splitBandSvg}
      ${elevArea ? `<path d="${elevArea}" fill="url(#strideElevGrad)"/>` : ""}
      ${elevLine ? `<path d="${elevLine}" fill="none" stroke="#8A8A94" stroke-width="1.5"/>` : ""}
      ${overlays}
      ${xTicksSvg}
      <line id="detail-chart-crosshair" x1="0" y1="${padT}" x2="0" y2="${padT + plotH}" stroke="#111113" stroke-width="1.2" stroke-dasharray="3 2" style="display:none;"/>
      <circle id="detail-chart-dot" cx="0" cy="0" r="4.5" fill="#FF5500" stroke="#FFFFFF" stroke-width="2" style="display:none;"/>
    </svg>
  `;
  if (window.AaronCharts) {
    window.AaronCharts.animate(chartSvg, {
      isToggleUpdate: !!window._detailChartToggleTriggered,
      pointCount: dists.length
    });
  }
  window._detailChartToggleTriggered = false;

  const svgEl = document.getElementById("detail-streams-svg-el");
  const crosshair = document.getElementById("detail-chart-crosshair");
  const dot = document.getElementById("detail-chart-dot");
  if (!svgEl) return;

  const handleScrub = (clientX) => {
    const rect = svgEl.getBoundingClientRect();
    if (!rect.width) return;
    const svgX = ((clientX - rect.left) / rect.width) * W;
    const clampedX = Math.max(padL, Math.min(padL + plotW, svgX));
    const frac = (clampedX - padL) / plotW;
    const idx = Math.min(dists.length - 1, Math.max(0, Math.round(frac * (dists.length - 1))));

    const ptX = padL + (idx / Math.max(1, dists.length - 1)) * plotW;
    if (crosshair) {
      crosshair.setAttribute("x1", ptX.toFixed(1));
      crosshair.setAttribute("x2", ptX.toFixed(1));
      crosshair.style.display = "block";
    }
    const elevCoord = elevRes.coords[idx];
    if (dot && elevCoord) {
      dot.setAttribute("cx", ptX.toFixed(1));
      dot.setAttribute("cy", elevCoord.y.toFixed(1));
      dot.style.display = "block";
    }

    if (tooltipEl) {
      const dVal = dists[idx] !== null && dists[idx] !== undefined ? `${Number(dists[idx]).toFixed(2)} km` : "—";
      const tVal = (cs.time_sec && cs.time_sec[idx] !== null && cs.time_sec[idx] !== undefined) ? _fmtSecMS(cs.time_sec[idx]) : "";
      const eVal = (cs.elevation_m && cs.elevation_m[idx] !== null && cs.elevation_m[idx] !== undefined) ? `${Math.round(cs.elevation_m[idx])} m` : "";
      const pRaw = cs.pace_sec ? cs.pace_sec[idx] : null;
      const pVal = (pRaw && pRaw > 120 && pRaw < 1200) ? `${_fmtSecMS(pRaw)}/km` : "";
      const hVal = (cs.hr && cs.hr[idx]) ? `${cs.hr[idx]} ppm` : "";
      const cVal = (cs.cadence && cs.cadence[idx]) ? `${cs.cadence[idx]} cad` : "";
      const tmpVal = (cs.temp_c && cs.temp_c[idx] !== null && cs.temp_c[idx] !== undefined) ? `${cs.temp_c[idx]}°C` : "";

      const parts = [
        `<span style="display:inline-flex;align-items:center;gap:5px;font-weight:700;"><span style="width:7px;height:7px;border-radius:50%;background:#FF5500;display:inline-block;"></span>${dVal}</span>`,
        tVal ? `<span>${tVal}</span>` : "",
        eVal ? `<span>${eVal}</span>` : "",
        pVal ? `<span style="color:#60A5FA;">${pVal}</span>` : "",
        hVal ? `<span style="color:#F87171;">${hVal}</span>` : "",
        cVal ? `<span style="color:#C084FC;">${cVal}</span>` : "",
        tmpVal ? `<span style="color:#FBBF24;">${tmpVal}</span>` : ""
      ].filter(Boolean);
      tooltipEl.innerHTML = parts.join(" · ");
      tooltipEl.style.display = "flex";
    }

    _syncMapMarkerAtIndex(idx);
  };

  svgEl.addEventListener("mousemove", (e) => handleScrub(e.clientX));
  svgEl.addEventListener("touchstart", (e) => {
    if (e.touches && e.touches[0]) handleScrub(e.touches[0].clientX);
  }, { passive: true });
  svgEl.addEventListener("touchmove", (e) => {
    if (e.touches && e.touches[0]) handleScrub(e.touches[0].clientX);
  }, { passive: true });
  svgEl.addEventListener("mouseleave", () => {
    if (crosshair) crosshair.style.display = "none";
    if (dot) dot.style.display = "none";
    if (tooltipEl) tooltipEl.style.display = "none";
  });
}

function _paintActivityDetailHeaderAndMap(act) {
  document.getElementById("detail-modal-sport").textContent = (act.sport_type || "GARMIN").toUpperCase();
  document.getElementById("detail-modal-date").textContent = act.start_date || "";
  const dtHeader = document.getElementById("detail-header-datetime");
  if (dtHeader) dtHeader.textContent = `${act.start_date || ""} • ${act.sport_type || ""}`;
  document.getElementById("detail-modal-title").textContent = act.name || "Actividad";
  const verdictEl = document.getElementById("detail-verdict-line");
  if (verdictEl) {
    const verdictTxt = act.verdict || act.workout_eval || act.resumen || "";
    if (verdictTxt) {
      verdictEl.textContent = verdictTxt;
      verdictEl.style.display = "block";
    } else {
      verdictEl.style.display = "none";
    }
  }

  const descEl = document.getElementById("detail-input-description");
  const notesEl = document.getElementById("detail-input-notes");
  if (descEl) descEl.value = act.description || "";
  if (notesEl) notesEl.value = act.private_notes || "";

  document.getElementById("detail-stat-dist").textContent = act.distance_km ? `${act.distance_km} km` : `${Math.round(act.duration_min || 0)} min`;
  const movingEl = document.getElementById("detail-stat-moving");
  if (movingEl) movingEl.textContent = _fmtDurationHMS(act.moving_duration_min || act.duration_min || 0);
  const isBici = act.sport_type === "Ciclismo";
  document.getElementById("detail-stat-pace").textContent = isBici && act.duration_min > 0
    ? `${((act.distance_km || 0) / (act.duration_min / 60)).toFixed(1)} km/h`
    : (act.avg_pace_str || "—");
  document.getElementById("detail-stat-elev").textContent = `+${Math.round(act.elevation_gain || 0)} m`;
  const hrEl = document.getElementById("detail-stat-hr");
  if (hrEl) hrEl.textContent = act.avg_hr ? `${Math.round(act.avg_hr)} bpm` : "—";
  const elapsedEl = document.getElementById("detail-stat-elapsed");
  if (elapsedEl) elapsedEl.textContent = _fmtDurationHMS(act.elapsed_duration_min || act.duration_min || 0);
  const calEl = document.getElementById("detail-stat-calories");
  if (calEl) calEl.textContent = act.calories ? `${Math.round(act.calories)} kcal` : "—";
  const devEl = document.getElementById("detail-device-name");
  if (devEl) devEl.textContent = act.device_name || "Garmin Connect";

  const mapCont = document.getElementById("detail-map-container");
  const segBtn = document.getElementById("btn-create-segment-from-act");
  const gpxBtn = document.getElementById("btn-download-gpx");
  const flyoverBtn = document.getElementById("btn-play-flyover-3d");
  _destroyDetailMap();
  if (flyoverBtn) {
    flyoverBtn.style.display = (act.polyline && act.polyline.length >= 2) ? "inline-flex" : "none";
  }
  if (window.L && act.polyline && act.polyline.length > 2) {
    const mapCard = mapCont ? mapCont.closest(".glass-card") : null;
    if (mapCard) mapCard.style.display = "flex";
    mapCont.style.display = "block";
    if (segBtn) {
      segBtn.style.display = "inline-flex";
      segBtn.onclick = () => createSegmentFromActivity(act.external_id, act.name);
    }
    if (gpxBtn) {
      gpxBtn.style.display = "inline-flex";
      gpxBtn.href = `/api/activities/${act.external_id}/gpx`;
    }
    _detailMapInitTimer = setTimeout(() => {
      _detailMapInitTimer = null;
      const modal = document.getElementById("activity-detail-modal");
      if (!modal || modal.style.display === "none" || !mapCont || !mapCont.isConnected) return;
      if (_detailMapInstance) {
        try { _detailMapInstance.remove(); } catch (_) {}
        _detailMapInstance = null;
      }
      if (mapCont._leaflet_id) {
        mapCont._leaflet_id = null;
        mapCont.innerHTML = "";
      }
      _detailMapInstance = L.map(mapCont, {
        zoomAnimation: false,
        fadeAnimation: false,
        markerZoomAnimation: false
      });
      renderStravaLeafletRoute(_detailMapInstance, act.polyline);
    }, 40);
  } else {
    mapCont.style.display = "none";
    if (segBtn) segBtn.style.display = "none";
    if (gpxBtn) gpxBtn.style.display = "none";
  }
}

function _renderActivityImprovementLoop(act) {
  const box = document.getElementById("detail-improvement-loop");
  if (!box || !act) return;
  const dist = Number(act.distance_km || 0);
  const mins = Math.round(Number(act.duration_min || 0));
  const rpe = act.rpe != null ? Number(act.rpe) : null;
  const te = act.aerobic_te != null ? Number(act.aerobic_te) : null;
  const hr = act.avg_hr != null ? Math.round(Number(act.avg_hr)) : null;

  const doneParts = [];
  if (dist > 0) doneParts.push(`${dist.toFixed(1)} km`);
  if (mins > 0) doneParts.push(`${mins} min`);
  if (act.avg_pace_str) doneParts.push(act.avg_pace_str);
  if (hr) doneParts.push(`${hr} bpm`);

  let reading = "Sesión registrada en tu historial.";
  if (act.verdict || act.workout_eval) {
    reading = String(act.verdict || act.workout_eval);
  } else if (te != null && te >= 4.0) {
    reading = `Impacto aeróbico alto (TE ${te.toFixed(1)}): exige asimilación.`;
  } else if (te != null && te >= 2.5) {
    reading = `Estímulo aeróbico productivo (TE ${te.toFixed(1)}).`;
  } else if (rpe != null) {
    reading = `Esfuerzo percibido registrado: RPE ${rpe}/10.`;
  }

  let nextStep = "Mantén tu progresión semanal según el plan.";
  if (rpe != null && rpe >= 8) {
    nextStep = "Prioriza 24–48 h suaves o descanso antes de tu próxima sesión de calidad.";
  } else if (te != null && te >= 4.0) {
    nextStep = "Asegura rodaje suave o descanso mañana para consolidar la mejora.";
  } else if (rpe == null) {
    nextStep = "Marca tu RPE (1–10) más abajo para ajustar el cálculo de fatiga.";
  }

  box.style.display = "flex";
  box.innerHTML = `
    <span class="stride-eyebrow">CIERRE Y MEJORA DE SESIÓN</span>
    <div class="body-xs tabular-num" style="color:var(--stride-ink-secondary);"><strong>Realizado:</strong> ${doneParts.join(" · ") || "Sesión completada"}</div>
    <div class="body-sm" style="color:var(--stride-ink);">${reading}</div>
    <div class="body-xs" style="color:var(--stride-ink-secondary);"><strong>Siguiente paso:</strong> ${nextStep}</div>
  `;
}

async function openActivityDetail(externalId, updateUrl = true) {
  const modal = document.getElementById("activity-detail-modal");
  if (!modal) return;
  modal.style.display = "flex";
  if (updateUrl) {
    const targetPath = `/actividad/${externalId}`;
    if (window.location.pathname !== targetPath) {
      history.pushState({ externalId }, "", targetPath);
    }
  }
  if (window.lucide) lucide.createIcons();

  // 1. Instant render from cached feed data while full detail streams load in background
  const cached = _feedActivitiesCache.find(x => String(x.external_id) === String(externalId));
  if (cached) {
    _currentDetailActivity = cached;
    _paintActivityDetailHeaderAndMap(cached);
    const splitsList = document.getElementById("detail-splits-list");
    if (splitsList) splitsList.innerHTML = `<div class="skeleton-shimmer" style="height:48px;"></div>`;
    const chartSvg = document.getElementById("detail-chart-svg");
    if (chartSvg) {
      if (window.AaronShadcnCharts && typeof window.AaronShadcnCharts.unmountChart === "function") {
        window.AaronShadcnCharts.unmountChart(chartSvg);
      }
      chartSvg.innerHTML = `<div class="skeleton-shimmer" style="height:100%;"></div>`;
    }
  }

  try {
    const res = await aaronfitAuthFetch(`/api/activities/${externalId}`);
    if (!res.ok) return;
    const act = await res.json();
    _currentDetailActivity = act;
    const isBici = act.sport_type === "Ciclismo";

    // Re-paint header & map (with full-resolution polyline if available)
    _paintActivityDetailHeaderAndMap(act);
    _renderActivityImprovementLoop(act);

    // Populate gear dropdown
    const gearSel = document.getElementById("detail-gear-select");
    if (gearSel) {
      try {
        const gRes = await aaronfitAuthFetch("/api/gear");
        if (gRes.ok) {
          const gData = await gRes.json();
          const opts = [`<option value="0">Sin asignar</option>`].concat(
            (gData.gear || []).map(g => `<option value="${g.id}">${g.name}</option>`)
          );
          gearSel.innerHTML = opts.join("");
          gearSel.value = String(act.gear_id || 0);
        }
      } catch (e) {}
    }

    // Render Relative Effort, VAM & Interactive RPE (1-10)
    const relEl = document.getElementById("detail-relative-effort");
    const vamEl = document.getElementById("detail-vam-mh");
    const rpeWrap = document.getElementById("detail-rpe-buttons");
    if (relEl) relEl.textContent = act.relative_effort !== null && act.relative_effort !== undefined ? `${act.relative_effort}` : "—";
    if (vamEl) vamEl.textContent = act.vam_mh ? `${act.vam_mh} m/h` : "—";
    if (rpeWrap) {
      const currentRpe = Number(act.rpe || 0);
      rpeWrap.innerHTML = Array.from({ length: 10 }, (_, i) => i + 1).map(n => `
        <button type="button" class="rpe-btn ${currentRpe === n ? 'active' : ''}" onclick="setActivityRpe('${act.external_id}', ${n})">${n}</button>
      `).join("");
    }

    // Render Cycling Power, Energy & Intensity Band
    const cycCard = document.getElementById("detail-cycling-card");
    if (cycCard) {
      if (isBici && act.avg_power_w) {
        cycCard.style.display = "flex";
        document.getElementById("detail-power-w").textContent = `${Math.round(act.avg_power_w)} W`;
        document.getElementById("detail-energy-kj").textContent = act.energy_kj ? `${Math.round(act.energy_kj)} kJ` : "—";
        const pct = Number(act.intensity_pct || 0);
        document.getElementById("detail-intensity-pct").textContent = pct ? `${pct}%` : "—";
        const band = pct >= 95 ? "Contrarreloj (Z4–Z5)" : pct >= 80 ? "Con ritmo (Tempo)" : pct >= 65 ? "Moderada (Aeróbica)" : "Resistencia (Z1–Z2)";
        document.getElementById("detail-intensity-band").textContent = `Zona de Intensidad: ${band}`;
      } else {
        cycCard.style.display = "none";
      }
    }

    // Render Strava-style Parciales Table (KM, Ritmo, Desn.) including fractional last split & clickable inspector
    _detailSelectedSplitIdx = null;
    const splitInspector = document.getElementById("detail-split-inspector");
    if (splitInspector) splitInspector.style.display = "none";
    const splitsChartEl = document.getElementById("detail-splits-bar-chart");
    if (splitsChartEl) {
      if (act.splits && act.splits.length > 0) {
        const paces = act.splits.map(s => Number(s.pace_sec || 0)).filter(p => p > 0);
        const minP = Math.min(...paces);
        const maxP = Math.max(...paces);
        const avgP = paces.reduce((a, b) => a + b, 0) / Math.max(1, paces.length);
        const bandLo = Number((act.target_pace_min_sec || (avgP - 8)));
        const bandHi = Number((act.target_pace_max_sec || (avgP + 8)));
        const span = Math.max(10, maxP - minP);
        const W = 320, H = 96, padB = 18, padT = 8;
        const plotH = H - padB - padT;
        const yOf = (p) => padT + ((p - minP) / span) * plotH;
        const yBandTop = Math.max(padT, Math.min(padT + plotH, yOf(bandLo)));
        const yBandBot = Math.max(padT, Math.min(padT + plotH, yOf(bandHi)));
        const barW = Math.max(8, Math.floor((W - 12) / act.splits.length) - 4);
        const barsSvg = act.splits.map((s, idx) => {
          const p = Number(s.pace_sec || avgP);
          const x = 6 + idx * ((W - 12) / act.splits.length);
          const h = Math.max(12, Math.round((1 - (p - minP) / span) * (plotH - 8) + 8));
          const y = (padT + plotH) - h;
          const inBandOrFast = p <= bandHi;
          const fill = inBandOrFast ? "url(#strideSplitGrad)" : "#D6D3CB";
          return `
            <rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW}" height="${h}" rx="4" fill="${fill}">
              <title>Km ${s.km}: ${s.pace_str}</title>
            </rect>
            <text x="${(x + barW / 2).toFixed(1)}" y="${H - 4}" text-anchor="middle" font-size="9" fill="#625F59">${s.km}</text>
          `;
        }).join("");
        splitsChartEl.style.display = "block";
        splitsChartEl.innerHTML = `
          <svg viewBox="0 0 ${W} ${H}" style="width:100%; height:96px; display:block;" aria-label="Ritmo por kilómetro con banda objetivo">
            <defs>
              <linearGradient id="strideSplitGrad" x1="0%" y1="0%" x2="0%" y2="100%">
                <stop offset="0%" stop-color="#FF8A4C"/>
                <stop offset="100%" stop-color="#E8532B"/>
              </linearGradient>
            </defs>
            <rect x="0" y="${Math.min(yBandTop, yBandBot).toFixed(1)}" width="${W}" height="${Math.max(10, Math.abs(yBandBot - yBandTop)).toFixed(1)}" fill="rgba(17,17,17,0.06)"/>
            ${barsSvg}
          </svg>`;
      } else {
        splitsChartEl.style.display = "none";
        splitsChartEl.innerHTML = "";
      }
    }

    const splitsList = document.getElementById("detail-splits-list");
    if (act.splits && act.splits.length > 0) {
      const minPace = Math.min(...act.splits.map(s => s.pace_sec));
      const maxPace = Math.max(...act.splits.map(s => s.pace_sec));
      splitsList.innerHTML = act.splits.map((s, idx) => {
        const ratio = maxPace > minPace ? 100 - ((s.pace_sec - minPace) / (maxPace - minPace)) * 45 : 85;
        const elevTxt = s.elev_diff !== undefined && s.elev_diff !== null ? `${s.elev_diff >= 0 ? "+" : ""}${Math.round(s.elev_diff)} m` : "—";
        return `
          <button type="button" class="detail-split-row" data-split-idx="${idx}" onclick="selectActivitySplit(${idx})">
            <span style="color:var(--text-secondary); font-weight:700;">${s.km} km</span>
            <div class="detail-split-pace-wrap">
              <span style="font-weight:800; color:var(--on-surface); min-width:58px;">${s.pace_str}</span>
              <div class="split-bar-track" style="flex:1;"><div class="split-bar-fill" style="width:${Math.round(ratio)}%;"></div></div>
            </div>
            <span style="color:var(--text-secondary); text-align:right;">${elevTxt}</span>
          </button>
        `;
      }).join("");
      if (window.AaronCharts) window.AaronCharts.animate(splitsList);
    } else {
      splitsList.innerHTML = `<p class="body-xs">Sin parciales disponibles para esta actividad.</p>`;
    }

    // Render Synchronized Chart + Toggles
    renderStravaDetailChart(act.chart_series || {});

    // Render HR Zones Z1-Z5 + Cardiac Drift + HR Curve SVG
    renderHrAnalysisSubview(act);

    // Render Matched Runs + Pace Analysis (GAP) + Pace Distribution (Z1-Z6)
    renderMatchedRuns(act.matched_runs || []);
    renderPaceAnalysisSubview(act);
    renderPaceDistributionSubview(act.pace_distribution || null);
    loadActivityDeepAnalysis(act.external_id || externalId, act.chart_series || {});

    // Render Detected Segments in this Activity
    const segListEl = document.getElementById("detail-segments-list");
    if (segListEl) {
      const effs = act.segment_efforts || [];
      segListEl.innerHTML = effs.length > 0
        ? effs.map(se => `
            <div class="segment-card-row" style="flex-direction:row; justify-content:space-between; align-items:center;">
              <div>
                <strong style="font-size:0.88rem;">${se.segment_name}</strong>
                <span class="body-xs" style="display:block;">${((se.distance_m || 0) / 1000).toFixed(2)} km${se.vam_mh ? ` • ${se.vam_mh} m/h` : ""}</span>
              </div>
              <strong class="tabular-num" style="color:var(--primary-text);">${se.elapsed_str}</strong>
            </div>
          `).join("")
        : `<p class="body-xs">Sin segmentos detectados en esta actividad.</p>`;
    }

    // Render PRs achieved in this activity (from _summitData)
    const prsListEl = document.getElementById("detail-prs-list");
    if (prsListEl && _summitData && Array.isArray(_summitData.personal_records)) {
      const actPrs = _summitData.personal_records.filter(p => String(p.activity_id) === String(act.external_id));
      prsListEl.innerHTML = actPrs.length > 0
        ? actPrs.map(p => `
            <div class="p-stat-box" style="text-align:left;">
              <span class="label-caps" style="color:var(--primary-text);">${p.label}</span>
              <span class="p-stat-val tabular-num">${p.best_value}</span>
            </div>
          `).join("")
        : `<p class="body-xs" style="grid-column:1/-1;">Sin récords GPS asignados a esta sesión.</p>`;
    }
  } catch (e) {
    console.warn("Detail modal error:", e);
  }
}

function closeActivityDetailModal(updateUrl = true) {
  const modal = document.getElementById("activity-detail-modal");
  if (modal) modal.style.display = "none";
  _destroyDetailMap();
  const chartSvg = document.getElementById("detail-chart-svg");
  if (chartSvg && window.AaronShadcnCharts && typeof window.AaronShadcnCharts.unmountChart === "function") {
    window.AaronShadcnCharts.unmountChart(chartSvg);
  }
  if (updateUrl && window.location.pathname.startsWith("/actividad/")) {
    const backPath = TAB_TO_ROUTE[_lastTabId] || "/inicio";
    history.pushState({ tabId: _lastTabId }, "", backPath);
  }
}

async function setActivityRpe(externalId, rpe) {
  try {
    const res = await aaronfitAuthFetch(`/api/activities/${externalId}/rpe`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ rpe })
    });
    if (!res.ok) return;
    const data = await res.json();
    const relEl = document.getElementById("detail-relative-effort");
    if (relEl && data.relative_effort !== null && data.relative_effort !== undefined) {
      relEl.textContent = `${data.relative_effort}`;
    }
    const rpeBtns = document.querySelectorAll("#detail-rpe-buttons .rpe-btn");
    rpeBtns.forEach((btn, idx) => btn.classList.toggle("active", idx + 1 === rpe));
    loadSummitAnalytics();
    showSuccessBanner(`RPE ${rpe}/10 guardado.`);
  } catch (e) {}
}

// ============================================================
// FASE 4: GEAR TRACKER (ZAPATILLAS & BICI)
// ============================================================
function renderGearListItems(list) {
  const cont = document.getElementById("gear-list-container");
  const dashCont = document.getElementById("dashboard-gear-list");
  if (!cont && !dashCont) return;
  const safeList = Array.isArray(list) ? list : [];
  const html = safeList.map(g => {
    const pct = Math.min(100, Math.round((g.total_km / (g.alert_km || 650)) * 100));
    const warn = g.total_km >= (g.alert_km || 650) * 0.9;
    return `
      <div style="background:var(--surface-dim); border:1px solid ${warn ? '#FC5200' : 'var(--border-glass)'}; border-radius:8px; padding:10px 12px;">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:6px;">
          <strong style="font-size:0.85rem; color:var(--on-surface);">${g.gear_type === 'shoes' ? '👟' : '🚴'} ${g.name}</strong>
          <span class="label-caps tabular-num" style="color:${warn ? '#FC5200' : 'var(--text-secondary)'}; font-size:0.74rem;">${g.total_km} / ${g.alert_km} km</span>
        </div>
        <div class="progress-bar-wrap" style="margin-top:6px;">
          <div class="progress-fill" style="width:${pct}%; background:${warn ? '#FC5200' : '#0077CC'};"></div>
        </div>
        ${warn ? `<span class="body-xs" style="color:#FC5200; margin-top:4px; display:block;">⚠️ Cerca del límite de desgaste recomendado</span>` : ""}
      </div>
    `;
  }).join("");
  if (cont) cont.innerHTML = html;
  if (dashCont) dashCont.innerHTML = html || `<p class="body-xs" style="color:var(--text-muted);">Sin material registrado.</p>`;
}

async function loadGearList() {
  const cont = document.getElementById("gear-list-container");
  const dashCont = document.getElementById("dashboard-gear-list");
  if (!cont && !dashCont) return;
  try {
    const res = await aaronfitAuthFetch("/api/gear");
    if (!res.ok) return;
    const data = await res.json();
    renderGearListItems(data.gear || []);
  } catch (e) {}
}

function toggleGearForm() {
  const f = document.getElementById("gear-add-form");
  if (f) f.style.display = f.style.display === "none" ? "flex" : "none";
}

async function saveNewGear() {
  const name = document.getElementById("gear-input-name")?.value.trim();
  const type = document.getElementById("gear-input-type")?.value || "shoes";
  const alertKm = parseFloat(document.getElementById("gear-input-alert")?.value || "650");
  if (!name) return;
  try {
    await aaronfitAuthFetch("/api/gear", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, gear_type: type, brand: "", initial_km: 0, alert_km: alertKm })
    });
    toggleGearForm();
    await loadGearList();
    showSuccessBanner("✅ Material añadido al Gear Tracker.");
  } catch (e) {}
}












// ============================================================
// STRAVA PREMIUM SUBVIEWS & THRESHOLD PACE CALIBRATION
// ============================================================
async function loadThresholdPace() {
  try {
    const res = await aaronfitAuthFetch("/api/settings/threshold-pace");
    if (!res.ok) return;
    const data = await res.json();
    const sec = Number(data.threshold_pace_sec || 285);
    const mm = Math.floor(sec / 60);
    const ss = String(sec % 60).padStart(2, "0");
    const inp = document.getElementById("profile-threshold-pace-input");
    const badge = document.getElementById("profile-threshold-badge");
    if (inp) inp.value = `${mm}:${ss}`;
    if (badge) badge.textContent = `${mm}:${ss} /km`;
  } catch (e) {}
}

async function saveThresholdPace() {
  const inp = document.getElementById("profile-threshold-pace-input");
  const badge = document.getElementById("profile-threshold-badge");
  if (!inp) return;
  const raw = inp.value.trim();
  const match = raw.match(/^(\d{1,2}):(\d{2})$/);
  if (!match) {
    showSuccessBanner("⚠️ Usa formato mm:ss (ej. 4:45).");
    return;
  }
  const sec = parseInt(match[1], 10) * 60 + parseInt(match[2], 10);
  try {
    const res = await aaronfitAuthFetch("/api/settings/threshold-pace", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ threshold_pace_sec: sec })
    });
    if (res.ok) {
      const data = await res.json();
      if (badge) badge.textContent = data.threshold_pace_str || `${raw} /km`;
      showSuccessBanner(`✅ Ritmo umbral calibrado a ${data.threshold_pace_str || raw}`);
    }
  } catch (e) {}
}

function renderMatchedRuns(matchedRuns) {
  const card = document.getElementById("detail-matched-runs-card");
  const countEl = document.getElementById("detail-matched-count");
  const svgEl = document.getElementById("detail-matched-svg");
  if (!card || !svgEl) return;

  if (!Array.isArray(matchedRuns) || matchedRuns.length <= 1) {
    card.style.display = "none";
    return;
  }
  card.style.display = "flex";
  if (countEl) countEl.textContent = `${matchedRuns.length} carreras`;

  const valid = matchedRuns.filter(r => r.pace_sec && r.pace_sec > 0);
  if (valid.length < 2) {
    svgEl.innerHTML = `<p class="body-xs">Sin datos de ritmo suficientes para comparar.</p>`;
    return;
  }

  const isDesktop = typeof window !== "undefined" && window.innerWidth >= 1024;
  const W = isDesktop ? 720 : 520;
  const H = 150;
  const padL = 48, padR = 22, padT = 22, padB = 26;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const paces = valid.map(r => r.pace_sec);
  const minP = Math.min(...paces), maxP = Math.max(...paces), rng = (maxP - minP) || 10;

  const coords = valid.map((r, i) => {
    const x = padL + (i / (valid.length - 1)) * plotW;
    // Faster pace (lower sec) higher up on chart
    const y = padT + ((r.pace_sec - minP) / rng) * plotH;
    return { x, y, r };
  });

  const linePath = coords.map((pt, i) => `${i === 0 ? "M" : "L"}${pt.x.toFixed(1)},${pt.y.toFixed(1)}`).join(" ");
  const areaPath = `${linePath} L${coords[coords.length - 1].x.toFixed(1)},${(padT + plotH).toFixed(1)} L${coords[0].x.toFixed(1)},${(padT + plotH).toFixed(1)} Z`;
  const midP = Math.round((minP + maxP) / 2);
  const fmtPace = (s) => `${Math.floor(s / 60)}:${String(Math.round(s % 60)).padStart(2, "0")}`;
  const fmtDateShort = (d) => (d || "").slice(5).split("-").reverse().join("/");

  const gridLines = [
    { y: padT, label: fmtPace(minP) },
    { y: padT + plotH / 2, label: fmtPace(midP) },
    { y: padT + plotH, label: fmtPace(maxP) }
  ].map(t => `
    <line x1="${padL}" y1="${t.y.toFixed(1)}" x2="${W - padR}" y2="${t.y.toFixed(1)}" stroke="var(--curve-grid-stroke)" stroke-width="1"/>
    <text x="${padL - 8}" y="${(t.y + 3).toFixed(1)}" text-anchor="end" font-size="11" fill="var(--text-muted)">${t.label}</text>
  `).join("");

  const dotsHtml = coords.map(pt => {
    const isCur = !!pt.r.is_current;
    const col = isCur ? "var(--accent-orange)" : "var(--curve-stroke-dark)";
    const rad = isCur ? 6 : 4.5;
    return `
      <g class="matched-dot-group" style="cursor:pointer;" onclick="openActivityDetail('${pt.r.external_id}')">
        <title>${pt.r.start_date} · ${pt.r.avg_pace_str}</title>
        ${isCur ? `<circle cx="${pt.x.toFixed(1)}" cy="${pt.y.toFixed(1)}" r="11" fill="rgba(238,90,43,0.16)"/>` : ""}
        <circle cx="${pt.x.toFixed(1)}" cy="${pt.y.toFixed(1)}" r="${rad}" fill="${col}" stroke="var(--surface)" stroke-width="2"/>
        ${isCur ? `<text x="${pt.x.toFixed(1)}" y="${Math.max(12, pt.y - 10).toFixed(1)}" text-anchor="middle" font-size="11" font-weight="600" fill="var(--accent-orange-hover)">${pt.r.avg_pace_str || ""}</text>` : ""}
      </g>
    `;
  }).join("");

  svgEl.innerHTML = `
    <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet" style="width:100%; height:100%; background:var(--surface); border:1px solid var(--border-default); border-radius:18px; display:block;">
      <defs>
        <linearGradient id="matchedAreaGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="var(--curve-stroke-accent)" stop-opacity="0.28"/>
          <stop offset="100%" stop-color="var(--curve-stroke-accent)" stop-opacity="0"/>
        </linearGradient>
      </defs>
      ${gridLines}
      <text x="${padL}" y="${H - 6}" text-anchor="start" font-size="11" fill="var(--text-muted)">${fmtDateShort(valid[0].start_date)}</text>
      <text x="${W - padR}" y="${H - 6}" text-anchor="end" font-size="11" fill="var(--text-muted)">${fmtDateShort(valid[valid.length - 1].start_date)}</text>
      <path d="${areaPath}" fill="url(#matchedAreaGrad)"/>
      <path d="${linePath}" fill="none" stroke="var(--curve-stroke-accent)" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>
      ${dotsHtml}
    </svg>
  `;
  if (window.AaronCharts) window.AaronCharts.animate(svgEl);
}

async function loadActivityDeepAnalysis(externalId, chartSeries) {
  const sec = document.getElementById("detail-sec-deep-analysis");
  if (!sec || !externalId) return;
  sec.style.display = "flex";
  sec.innerHTML = `<div class="skeleton-shimmer" style="height:160px; border-radius:var(--radius-row);"></div>`;
  try {
    const res = await aaronfitAuthFetch(`/api/activity/${encodeURIComponent(externalId)}/analysis`);
    if (!res.ok) {
      sec.style.display = "none";
      return;
    }
    const analysis = await res.json();
    renderActivityDeepAnalysis(analysis, chartSeries || {});
  } catch (e) {
    console.warn("Deep analysis fetch error:", e);
    sec.style.display = "none";
  }
}

function renderActivityDeepAnalysis(analysis, chartSeries) {
  const sec = document.getElementById("detail-sec-deep-analysis");
  if (!sec || !analysis) return;

  const tipoLabels = {
    series: "SERIES / INTERVALOS",
    fartlek: "FARTLEK",
    tempo: "TEMPO / UMBRAL",
    rodaje: "RODAJE AERÓBICO",
    bici_potencia: "CICLISMO · CON POTENCIA",
    bici_sin_potencia: "CICLISMO · SIN POTENCIA",
    fuerza: "FUERZA",
    otro: "SESIÓN"
  };
  const fuenteLabels = {
    laps_garmin: "Fuente: Vueltas Garmin",
    laps_strava: "Fuente: Vueltas Strava",
    stream: "Fuente: Tramos detectados del stream"
  };

  const tipo = analysis.tipo || "otro";
  const fuente = analysis.fuente || "stream";
  const m = analysis.metricas || {};
  const laps = Array.isArray(analysis.series_o_laps) ? analysis.series_o_laps : [];
  const avisos = Array.isArray(analysis.avisos) ? analysis.avisos : [];
  const ai = analysis.ai_interpretation || null;

  const avisosHtml = avisos.length > 0
    ? `<div style="display:flex; flex-direction:column; gap:6px;">
         ${avisos.map(av => `<div style="padding:8px 12px; border-radius:var(--radius-control); background:var(--surface-elevated); border:1px solid var(--border-strong); font-size:12px; color:var(--text-dark-secondary);">⚠️ ${_escHtml(av)}</div>`).join("")}
       </div>`
    : "";

  let bodyHtml = "";

  if (tipo === "series" || tipo === "fartlek") {
    const workReps = laps.filter(l => l.role === "work");
    const avgPaceSec = Number(m.ritmo_medio_trabajo_sec || 0);
    const planComp = m.cumplimiento_plan;

    // SVG bar chart per repetition (pace height + HR & recovery drop)
    let chartHtml = "";
    if (workReps.length >= 2) {
      const W = 560, H = 160, padL = 44, padR = 16, padT = 20, padB = 28;
      const plotW = W - padL - padR, plotH = H - padT - padB;
      const paces = workReps.map(r => Number(r.pace_sec || avgPaceSec || 300));
      const minP = Math.min(...paces) * 0.92;
      const maxP = Math.max(...paces) * 1.05;
      const rng = Math.max(10, maxP - minP);
      // Faster pace (lower sec) -> taller bar
      const toH = (p) => Math.max(14, Math.min(plotH, ((maxP - p) / rng) * plotH));
      const avgY = avgPaceSec > 0 ? (padT + plotH - toH(avgPaceSec)) : null;
      const slotW = plotW / workReps.length;
      const barW = Math.min(38, Math.max(14, slotW * 0.56));

      const barsSvg = workReps.map((r, i) => {
        const p = Number(r.pace_sec || avgPaceSec || 300);
        const bh = toH(p);
        const bx = padL + i * slotW + (slotW - barW) / 2;
        const by = padT + plotH - bh;
        const dropTxt = r.recovery_drop_60s_bpm !== null && r.recovery_drop_60s_bpm !== undefined
          ? `-${r.recovery_drop_60s_bpm}`
          : "";
        return `
          <rect x="${bx.toFixed(1)}" y="${by.toFixed(1)}" width="${barW.toFixed(1)}" height="${bh.toFixed(1)}" rx="6" fill="var(--accent-orange)">
            <title>Serie #${r.rep_num || (i + 1)}: ${r.pace_str || "—"}${r.avg_hr ? ` · ${r.avg_hr} ppm` : ""}${dropTxt ? ` · Rec 60s: ${dropTxt} ppm` : ""}</title>
          </rect>
          <text x="${(bx + barW / 2).toFixed(1)}" y="${Math.max(12, by - 5).toFixed(1)}" text-anchor="middle" font-size="10" font-weight="600" fill="var(--text-primary)" style="paint-order:stroke; stroke:#FFFFFF; stroke-width:3px; stroke-linejoin:round;">${(r.pace_str || "").replace(" /km", "")}</text>
          <text x="${(bx + barW / 2).toFixed(1)}" y="${H - 8}" text-anchor="middle" font-size="10" fill="var(--text-muted)">#${r.rep_num || (i + 1)}${dropTxt ? ` (${dropTxt})` : ""}</text>
        `;
      }).join("");

      chartHtml = `
        <div id="deep-intervals-chart-wrap" style="width:100%; height:165px;">
          <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet" style="width:100%; height:100%; background:var(--surface); border:1px solid var(--border-default); border-radius:var(--radius-row); display:block;">
            <line x1="${padL}" y1="${padT + plotH}" x2="${W - padR}" y2="${padT + plotH}" stroke="var(--curve-grid-stroke)" stroke-width="1.5"/>
            ${avgY !== null ? `<line x1="${padL}" y1="${avgY.toFixed(1)}" x2="${W - padR}" y2="${avgY.toFixed(1)}" stroke="var(--curve-stroke-dark)" stroke-width="1.5" stroke-dasharray="4 3"/>` : ""}
            ${avgY !== null ? `<text x="${padL - 5}" y="${(avgY + 3).toFixed(1)}" text-anchor="end" font-size="10" fill="var(--text-secondary)">Media</text>` : ""}
            ${barsSvg}
          </svg>
        </div>
      `;
    }

    const warmCoolHtml = (analysis.calentamiento || analysis.enfriamiento)
      ? `<div style="display:flex; gap:8px; flex-wrap:wrap; font-size:12px; color:var(--text-secondary);">
           ${analysis.calentamiento ? `<span class="pill-tag">Calentamiento: ${Math.round((analysis.calentamiento.duration_sec || 0) / 60)}' @ ${analysis.calentamiento.pace_str || "—"}</span>` : ""}
           ${analysis.enfriamiento ? `<span class="pill-tag">Enfriamiento: ${Math.round((analysis.enfriamiento.duration_sec || 0) / 60)}' @ ${analysis.enfriamiento.pace_str || "—"}</span>` : ""}
         </div>`
      : "";

    bodyHtml = `
      <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(125px, 1fr)); gap:8px;">
        <div class="p-stat-box">
          <span class="label-caps">REPETICIONES</span>
          <span class="p-stat-val tabular-num">${m.repeticiones_trabajo ?? "—"}</span>
        </div>
        <div class="p-stat-box">
          <span class="label-caps">RITMO TRABAJO</span>
          <span class="p-stat-val tabular-num">${m.ritmo_medio_trabajo_str || "—"}</span>
        </div>
        <div class="p-stat-box">
          <span class="label-caps">FC MEDIA / MÁX</span>
          <span class="p-stat-val tabular-num">${m.fc_media_trabajo ?? "—"} / ${m.fc_max_trabajo ?? "—"}</span>
        </div>
        <div class="p-stat-box">
          <span class="label-caps">CONSISTENCIA (CV)</span>
          <span class="p-stat-val tabular-num">${m.consistencia_cv_pct !== null && m.consistencia_cv_pct !== undefined ? `${m.consistencia_cv_pct}%` : "—"}</span>
        </div>
        <div class="p-stat-box">
          <span class="label-caps">FATIGA 1ª VS ÚLT.</span>
          <span class="p-stat-val tabular-num">${m.fatiga_primera_vs_ultima_sec !== null && m.fatiga_primera_vs_ultima_sec !== undefined ? `${m.fatiga_primera_vs_ultima_sec > 0 ? "+" : ""}${m.fatiga_primera_vs_ultima_sec}s` : "—"}</span>
        </div>
        <div class="p-stat-box">
          <span class="label-caps">CAÍDA FC 60S</span>
          <span class="p-stat-val tabular-num">${m.recuperacion_caida_60s_media_bpm !== null && m.recuperacion_caida_60s_media_bpm !== undefined ? `-${m.recuperacion_caida_60s_media_bpm} ppm` : "—"}</span>
        </div>
      </div>
      ${planComp ? `<div class="body-xs tabular-num" style="padding:8px 12px; border-radius:var(--radius-control); background:var(--surface-muted);"><strong>Cumplimiento del plan:</strong> ${planComp.in_target_reps}/${planComp.total_reps} series en objetivo (${planComp.target_pace_str}) · ${planComp.compliance_pct}%</div>` : ""}
      ${warmCoolHtml}
      ${chartHtml}
    `;
  } else if (tipo === "bici_potencia") {
    const be = m.mejores_esfuerzos_w || {};
    const pwrs = (chartSeries.power_w || []).filter(p => p !== null && p !== undefined);
    let pwrChartHtml = "";
    if (pwrs.length >= 4) {
      const W = 560, H = 140, padL = 44, padR = 16, padT = 16, padB = 22;
      const plotW = W - padL - padR, plotH = H - padT - padB;
      const maxP = Math.max(...pwrs, Number(m.potencia_normalizada_np_w || 200), 100);
      const pts = pwrs.map((v, i) => {
        const x = padL + (i / (pwrs.length - 1)) * plotW;
        const y = padT + plotH - (Math.max(0, Number(v)) / maxP) * plotH;
        return `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`;
      }).join(" ");
      const npVal = Number(m.potencia_normalizada_np_w || 0);
      const npY = npVal > 0 ? (padT + plotH - (npVal / maxP) * plotH) : null;
      pwrChartHtml = `
        <div style="width:100%; height:145px;">
          <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet" style="width:100%; height:100%; background:var(--surface); border:1px solid var(--border-default); border-radius:var(--radius-row); display:block;">
            <path d="${pts}" fill="none" stroke="var(--curve-stroke-dark)" stroke-width="1.8" stroke-linecap="round"/>
            ${npY !== null ? `<line x1="${padL}" y1="${npY.toFixed(1)}" x2="${W - padR}" y2="${npY.toFixed(1)}" stroke="var(--curve-stroke-accent)" stroke-width="2" stroke-dasharray="4 3"/>` : ""}
            ${npY !== null ? `<text x="${padL - 5}" y="${(npY + 3).toFixed(1)}" text-anchor="end" font-size="10" fill="var(--accent-orange-hover)">NP ${Math.round(npVal)}W</text>` : ""}
          </svg>
        </div>
      `;
    }

    const effortsList = [
      { lbl: "5 seg", val: be["5s"] },
      { lbl: "1 min", val: be["1m"] },
      { lbl: "5 min", val: be["5m"] },
      { lbl: "20 min", val: be["20m"] }
    ];
    const maxEff = Math.max(1, ...effortsList.map(e => Number(e.val || 0)));
    const effortsBarsHtml = effortsList.map(e => {
      const pct = e.val ? Math.round((Number(e.val) / maxEff) * 100) : 0;
      return `
        <div class="pace-dist-row" style="grid-template-columns:64px 1fr 64px;">
          <strong>${e.lbl}</strong>
          <div class="split-bar-track"><div class="split-bar-fill" style="width:${pct}%;"></div></div>
          <span class="tabular-num" style="text-align:right; font-weight:600;">${e.val !== null && e.val !== undefined ? `${e.val} W` : "—"}</span>
        </div>
      `;
    }).join("");

    bodyHtml = `
      <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(125px, 1fr)); gap:8px;">
        <div class="p-stat-box">
          <span class="label-caps">POTENCIA MEDIA</span>
          <span class="p-stat-val tabular-num">${m.potencia_media_w !== null && m.potencia_media_w !== undefined ? `${m.potencia_media_w} W` : "—"}</span>
        </div>
        <div class="p-stat-box">
          <span class="label-caps">POTENCIA NORM. (NP)</span>
          <span class="p-stat-val tabular-num">${m.potencia_normalizada_np_w !== null && m.potencia_normalizada_np_w !== undefined ? `${m.potencia_normalizada_np_w} W` : "—"}</span>
        </div>
        <div class="p-stat-box">
          <span class="label-caps">IF / TSS</span>
          <span class="p-stat-val tabular-num">${m.factor_intensidad_if ?? "—"} / ${m.tss ?? "—"}</span>
        </div>
        <div class="p-stat-box">
          <span class="label-caps">EFICIENCIA (W/FC)</span>
          <span class="p-stat-val tabular-num">${m.eficiencia_w_fc ?? "—"}</span>
        </div>
        <div class="p-stat-box">
          <span class="label-caps">DESACOPLAMIENTO</span>
          <span class="p-stat-val tabular-num">${m.desacoplamiento_potencia_fc_pct !== null && m.desacoplamiento_potencia_fc_pct !== undefined ? `${m.desacoplamiento_potencia_fc_pct}%` : "—"}</span>
        </div>
        <div class="p-stat-box">
          <span class="label-caps">FTP EST. (20M)</span>
          <span class="p-stat-val tabular-num">${m.ftp_estimado_20m_w !== null && m.ftp_estimado_20m_w !== undefined ? `~${m.ftp_estimado_20m_w} W` : "—"}</span>
        </div>
      </div>
      ${pwrChartHtml}
      <div style="display:flex; flex-direction:column; gap:6px;">
        <span class="label-caps">CURVA DE MEJORES ESFUERZOS (POTENCIA)</span>
        ${effortsBarsHtml}
      </div>
    `;
  } else if (tipo === "bici_sin_potencia") {
    const fcp = m.fc_por_pendiente || {};
    bodyHtml = `
      <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(125px, 1fr)); gap:8px;">
        <div class="p-stat-box">
          <span class="label-caps">VELOCIDAD MEDIA</span>
          <span class="p-stat-val tabular-num">${m.velocidad_media_kmh ? `${m.velocidad_media_kmh} km/h` : "—"}</span>
        </div>
        <div class="p-stat-box">
          <span class="label-caps">VAM</span>
          <span class="p-stat-val tabular-num">${m.vam_mh ? `${m.vam_mh} m/h` : "—"}</span>
        </div>
        <div class="p-stat-box">
          <span class="label-caps">FC LLANO (&lt;2%)</span>
          <span class="p-stat-val tabular-num">${fcp.llano ? `${fcp.llano} ppm` : "—"}</span>
        </div>
        <div class="p-stat-box">
          <span class="label-caps">FC SUBIDA (2–6% / &gt;6%)</span>
          <span class="p-stat-val tabular-num">${fcp.subida_moderada ?? "—"} / ${fcp.subida_fuerte ?? "—"} ppm</span>
        </div>
      </div>
    `;
  } else {
    bodyHtml = `
      <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(125px, 1fr)); gap:8px;">
        <div class="p-stat-box">
          <span class="label-caps">RITMO MEDIO</span>
          <span class="p-stat-val tabular-num">${m.ritmo_medio_str || "—"}</span>
        </div>
        <div class="p-stat-box">
          <span class="label-caps">ESTABILIDAD (CV)</span>
          <span class="p-stat-val tabular-num">${m.estabilidad_ritmo_cv_pct !== null && m.estabilidad_ritmo_cv_pct !== undefined ? `${m.estabilidad_ritmo_cv_pct}%` : "—"}</span>
        </div>
        <div class="p-stat-box">
          <span class="label-caps">DERIVA FC MITADES</span>
          <span class="p-stat-val tabular-num">${m.deriva_fc_mitades_bpm !== null && m.deriva_fc_mitades_bpm !== undefined ? `${m.deriva_fc_mitades_bpm > 0 ? "+" : ""}${m.deriva_fc_mitades_bpm} ppm` : "—"}</span>
        </div>
      </div>
    `;
  }

  const aiHtml = ai
    ? `<div style="margin-top:6px; padding:14px 16px; border-radius:var(--radius-row); background:var(--surface-muted); border:1px solid var(--border-default); display:flex; flex-direction:column; gap:8px;">
         <span class="label-caps" style="color:var(--accent-orange-hover);">LECTURA ESTRUCTURADA DE LA SESIÓN</span>
         <ul style="margin:0; padding-left:18px; font-size:13px; color:var(--text-primary); display:flex; flex-direction:column; gap:4px;">
           ${(ai.conclusiones || []).map(c => `<li>${_escHtml(c)}</li>`).join("")}
         </ul>
         <div class="body-xs" style="color:var(--text-dark-secondary);"><strong>Punto a mejorar:</strong> ${_escHtml(ai.punto_a_mejorar || "—")}</div>
         <div class="body-xs" style="color:var(--text-dark-secondary);"><strong>Siguiente sesión:</strong> ${_escHtml(ai.recomendacion_siguiente_sesion || "—")}</div>
       </div>`
    : "";

  sec.innerHTML = `
    <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap;">
      <h3 class="headline-sm" style="margin:0;">Análisis Específico · ${tipoLabels[tipo] || tipo.toUpperCase()}</h3>
      <span class="pill-tag">${fuenteLabels[fuente] || fuente}</span>
    </div>
    ${avisosHtml}
    ${bodyHtml}
    ${aiHtml}
  `;

  if (window.AaronCharts) {
    const pwrPts = ((chartSeries && chartSeries.power_w) || []).length;
    window.AaronCharts.animate(sec, { hash: `${analysis.activity_id}_${tipo}_${fuente}`, pointCount: pwrPts });
  }
}

function renderPaceAnalysisSubview(act) {
  const mvEl = document.getElementById("detail-pace-moving");
  const gapEl = document.getElementById("detail-pace-gap");
  const elEl = document.getElementById("detail-pace-elapsed");
  const listEl = document.getElementById("detail-pace-analysis-list");
  if (!listEl) return;

  if (mvEl) mvEl.textContent = act.avg_pace_str || "—";
  if (gapEl) gapEl.textContent = act.avg_gap_str || act.avg_pace_str || "—";
  if (elEl) {
    const dist = Number(act.distance_km || 0);
    const elMin = Number(act.elapsed_duration_min || act.duration_min || 0);
    if (dist > 0.1 && elMin > 0.1) {
      const s = Math.round((elMin * 60) / dist);
      elEl.textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")} /km`;
    } else {
      elEl.textContent = act.avg_pace_str || "—";
    }
  }

  const splits = act.splits || [];
  if (splits.length === 0) {
    listEl.innerHTML = `<p class="body-xs">Sin parciales detallados para esta sesión.</p>`;
    return;
  }

  const minPace = Math.min(...splits.map(s => s.pace_sec));
  const maxPace = Math.max(...splits.map(s => s.pace_sec));
  listEl.innerHTML = splits.map(s => {
    const ratio = maxPace > minPace ? 100 - ((s.pace_sec - minPace) / (maxPace - minPace)) * 48 : 85;
    const isFast = s.pace_sec <= minPace + 5;
    const barColor = isFast ? "#FC5200" : "#0066B3";
    const elevTxt = s.elev_diff !== undefined && s.elev_diff !== null ? `${s.elev_diff >= 0 ? "+" : ""}${Math.round(s.elev_diff)}m` : "—";
    const hrTxt = s.avg_hr ? `${Math.round(s.avg_hr)}` : "—";
    return `
      <div class="pace-analysis-row">
        <strong style="color:var(--text-secondary);">${s.km}</strong>
        <div class="pace-bar-dual">
          <strong style="min-width:54px; color:var(--on-surface);">${s.pace_str}</strong>
          <div class="split-bar-track" style="flex:1;"><div style="height:100%; width:${Math.round(ratio)}%; background:${barColor}; border-radius:999px;"></div></div>
        </div>
        <strong style="color:var(--primary-text);">${s.gap_str || s.pace_str}</strong>
        <span style="color:var(--text-secondary);">${elevTxt}</span>
        <span style="text-align:right; color:var(--text-secondary);">${hrTxt}</span>
      </div>
    `;
  }).join("");
  if (window.AaronCharts) window.AaronCharts.animate(listEl);
}

function _normalizeZonePercentages(zones) {
  if (!Array.isArray(zones) || zones.length === 0) return [];
  const rawSum = zones.reduce((s, z) => s + Number(z.pct || 0), 0);
  if (rawSum <= 0) return zones.map(z => ({ ...z, pct: 0 }));
  const exact = zones.map(z => (Number(z.pct || 0) / rawSum) * 100);
  const floored = exact.map(v => Math.floor(v));
  let rem = 100 - floored.reduce((a, b) => a + b, 0);
  const order = exact.map((v, i) => ({ i, frac: v - floored[i] })).sort((a, b) => b.frac - a.frac);
  for (let k = 0; k < rem && k < order.length; k++) {
    floored[order[k].i] += 1;
  }
  return zones.map((z, i) => ({ ...z, pct: floored[i] }));
}

function renderPaceDistributionSubview(paceDist) {
  const listEl = document.getElementById("detail-pace-dist-list");
  const lblEl = document.getElementById("detail-pace-threshold-label");
  if (!listEl) return;

  const rawZones = (paceDist && Array.isArray(paceDist.zones)) ? paceDist.zones : [];
  const hasTime = rawZones.some(z => Number(z.pct || 0) > 0);
  if (rawZones.length === 0 || !hasTime) {
    listEl.innerHTML = `<p class="body-xs">Sin datos de distribución de ritmo en esta sesión.</p>`;
    return;
  }
  const zones = _normalizeZonePercentages(rawZones);
  if (lblEl && paceDist.threshold_pace_str) {
    lblEl.textContent = `Umbral: ${paceDist.threshold_pace_str}`;
  }

  listEl.innerHTML = zones.map(z => `
    <div class="pace-dist-row">
      <div>
        <strong style="display:block; color:var(--on-surface);">${z.zone}</strong>
        <span class="body-xs" style="font-size:11px;">${z.range_str}</span>
      </div>
      <div class="split-bar-track" style="height:12px;">
        <div style="height:100%; width:${z.pct}%; background:${z.color}; border-radius:999px;"></div>
      </div>
      <span style="text-align:right; font-weight:700;">${z.time_str}</span>
      <span style="text-align:right; color:var(--text-secondary);">${z.pct}%</span>
    </div>
  `).join("");
  if (window.AaronCharts) window.AaronCharts.animate(listEl);
}

function renderHrAnalysisSubview(act) {
  const zonesCard = document.getElementById("detail-zones-card");
  const zonesList = document.getElementById("detail-zones-list");
  const driftBadge = document.getElementById("detail-drift-badge");
  const hrSvg = document.getElementById("detail-hr-curve-svg");
  if (!zonesCard || !zonesList) return;

  const rawZones = act.hr_zones || [];
  const hasHrZones = rawZones.some(z => Number(z.pct || 0) > 0);
  if (rawZones.length === 0 || !hasHrZones) {
    zonesCard.style.display = "flex";
    if (hrSvg) { hrSvg.innerHTML = ""; hrSvg.style.height = "auto"; }
    if (driftBadge) driftBadge.textContent = "Desacoplamiento: —";
    zonesList.innerHTML = `<p class="body-xs">Sin datos de frecuencia cardíaca en esta sesión.</p>`;
    return;
  }
  zonesCard.style.display = "flex";
  const zones = _normalizeZonePercentages(rawZones);

  const hrAnalysis = act.hr_analysis || {};
  if (driftBadge) {
    const drift = hrAnalysis.cardiac_drift_pct;
    if (drift !== null && drift !== undefined) {
      driftBadge.textContent = `Desacoplamiento: ${drift >= 0 ? "+" : ""}${drift}%`;
      driftBadge.className = `pill-tag tabular-num ${Math.abs(drift) <= 5 ? "" : "orange"}`;
    } else {
      driftBadge.textContent = "Desacoplamiento: —";
    }
  }

  if (hrSvg) {
    const cs = act.chart_series || {};
    const dists = cs.dist_km || [];
    const hrs = _cleanAndSmoothSeries(cs.hr || [], 3, 40, 230).filter(v => v !== null);
    if (hrs.length >= 6) {
      const W = 560, H = 140, padL = 42, padR = 12, padT = 10, padB = 22;
      const plotW = W - padL - padR;
      const plotH = H - padT - padB;
      const mn = Math.min(...hrs, 100), mx = Math.max(...hrs, 180), rng = (mx - mn) || 1;
      const maxD = dists.length ? Number(dists[dists.length - 1] || act.distance_km || 0) : 0;
      const pathPts = hrs.map((h, i) => {
        const x = padL + (i / (hrs.length - 1)) * plotW;
        const y = padT + plotH - ((h - mn) / rng) * plotH;
        return `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`;
      }).join(" ");
      hrSvg.style.height = "140px";
      hrSvg.innerHTML = `
        <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="width:100%; height:100%; border:1px solid #E5E5EA; border-radius:10px; background:#FFFFFF;">
          <rect x="${padL}" y="${padT}" width="${plotW}" height="${plotH * 0.2}" fill="rgba(255,23,68,0.08)"/>
          <rect x="${padL}" y="${padT + plotH * 0.2}" width="${plotW}" height="${plotH * 0.2}" fill="rgba(255,152,0,0.08)"/>
          <rect x="${padL}" y="${padT + plotH * 0.4}" width="${plotW}" height="${plotH * 0.2}" fill="rgba(0,230,118,0.08)"/>
          <rect x="${padL}" y="${padT + plotH * 0.6}" width="${plotW}" height="${plotH * 0.2}" fill="rgba(0,174,239,0.08)"/>
          <rect x="${padL}" y="${padT + plotH * 0.8}" width="${plotW}" height="${plotH * 0.2}" fill="rgba(100,116,139,0.08)"/>
          <text x="${padL - 5}" y="${padT + 8}" text-anchor="end" font-size="9.5" fill="#5B5B66">${Math.round(mx)} ppm</text>
          <text x="${padL - 5}" y="${padT + plotH / 2 + 3}" text-anchor="end" font-size="9.5" fill="#5B5B66">${Math.round((mn + mx) / 2)}</text>
          <text x="${padL - 5}" y="${padT + plotH}" text-anchor="end" font-size="9.5" fill="#5B5B66">${Math.round(mn)} ppm</text>
          <text x="${padL}" y="${H - 5}" text-anchor="start" font-size="9.5" fill="#5B5B66">0 km</text>
          <text x="${W - padR}" y="${H - 5}" text-anchor="end" font-size="9.5" fill="#5B5B66">${maxD > 0 ? `${maxD.toFixed(1)} km` : "Fin"}</text>
          <path d="${pathPts}" fill="none" stroke="#E53935" stroke-width="2.2" stroke-linecap="round"/>
        </svg>
      `;
    } else {
      hrSvg.innerHTML = `<div class="body-xs" style="padding:8px 0;">Sin curva continua de frecuencia cardíaca en esta sesión.</div>`;
      hrSvg.style.height = "auto";
    }
  }

  zonesList.innerHTML = zones.map(z => `
    <div style="display:flex; flex-direction:column; gap:3px;">
      <div style="display:flex; justify-content:space-between; font-size:0.75rem; gap:6px; flex-wrap:wrap;">
        <span style="color:var(--on-surface); font-weight:700;">${z.zone} <small class="tabular-num" style="color:var(--text-muted);">(${z.range})</small></span>
        <span class="tabular-num" style="color:${z.color}; font-weight:800;">
          ${z.time_str || "0:00"} • ${z.pct}% ${z.trimp_points ? `• ${z.trimp_points} TRIMP` : ""}
        </span>
      </div>
      <div class="split-bar-track"><div style="height:100%; width:${z.pct}%; background:${z.color}; border-radius:999px;"></div></div>
    </div>
  `).join("");
  if (window.AaronCharts) {
    if (hrSvg) window.AaronCharts.animate(hrSvg);
    window.AaronCharts.animate(zonesList);
  }
}


// ============================================================
// FASE 3 & 4: MOTOR ANALÍTICO + INTERPRETACIÓN IA (GEMINI)
// ============================================================
let _analyticsOverviewData = null;
let _analyticsPeriodKey = "week";

function _escHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function _formatDeltaPct(pct, unitSuffix = "%") {
  if (pct === null || pct === undefined || Number.isNaN(Number(pct))) {
    return { text: "Sin base previa", cls: "" };
  }
  const n = Number(pct);
  const sign = n > 0 ? "+" : "";
  return {
    text: `${sign}${n.toFixed(1)}${unitSuffix} vs anterior`,
    cls: n > 0 ? "pos" : n < 0 ? "neg" : ""
  };
}

async function loadAnalyticsOverviewAndAI(forceRefresh = false) {
  const refreshBtn = document.getElementById("summit-ai-refresh-btn");
  if (refreshBtn && forceRefresh) {
    refreshBtn.disabled = true;
    refreshBtn.textContent = "Actualizando...";
  }

  const aiUrl = forceRefresh
    ? "/api/analytics/ai-interpretation?days=730&refresh=1"
    : "/api/analytics/ai-interpretation?days=730";

  try {
    const [overviewRes, aiRes] = await Promise.all([
      aaronfitAuthFetch("/api/analytics/overview?days=730").catch(() => null),
      aaronfitAuthFetch(aiUrl).catch(() => null),
    ]);

    if (overviewRes && overviewRes.ok) {
      _analyticsOverviewData = await overviewRes.json();
      renderHomeTrainingLoad(_analyticsOverviewData.training_load, _analyticsOverviewData.aerobic_efficiency);
      renderAnalyticsComparisons(_analyticsPeriodKey);
      renderAerobicEfficiencyCard(_analyticsOverviewData.aerobic_efficiency);
      renderProfileRunnerStats(_analyticsOverviewData);
    }

    if (aiRes) {
      if (aiRes.status === 401) {
        renderAIAuthRequired();
      } else if (aiRes.ok) {
        const aiPayload = await aiRes.json();
        renderAIInterpretationCards(aiPayload);
      }
    }
  } catch (e) {
    console.warn("Analytics overview/AI parallel load failed:", e);
  } finally {
    if (refreshBtn) {
      refreshBtn.disabled = false;
      refreshBtn.textContent = "Actualizar";
    }
  }
}

function selectAnalyticsPeriod(periodKey, btnEl) {
  _analyticsPeriodKey = periodKey;
  const pills = document.querySelectorAll("#summit-period-pills .stride-period-pill");
  pills.forEach(p => p.classList.remove("active"));
  if (btnEl) btnEl.classList.add("active");
  renderAnalyticsComparisons(periodKey);
}

function renderAnalyticsComparisons(periodKey) {
  const grid = document.getElementById("summit-comp-grid");
  const subtitle = document.getElementById("summit-comp-subtitle");
  if (!grid || !_analyticsOverviewData || !_analyticsOverviewData.comparisons) return;

  const comp = _analyticsOverviewData.comparisons[periodKey];
  if (!comp || !comp.current) {
    grid.innerHTML = `<div class="body-sm-muted">Sin datos reales para este periodo.</div>`;
    return;
  }

  const c = comp.current;
  const d = comp.deltas || {};
  if (subtitle) {
    const qualityTag = comp.sample_quality === "reliable" ? "Muestra comparable" : "Muestra parcial";
    subtitle.textContent = `${comp.label} • ${c.activities_count || 0} actividades • ${qualityTag}`;
  }

  const kmDelta = _formatDeltaPct(d.distance_pct);
  const durDelta = _formatDeltaPct(d.duration_pct);
  const elevDelta = _formatDeltaPct(d.elevation_gain_pct);
  const effDelta = _formatDeltaPct(d.relative_effort_pct);

  const hoursVal = ((Number(c.duration_min || 0)) / 60).toFixed(1);
  grid.innerHTML = `
    <div class="stride-comp-box">
      <span class="stride-comp-label">Distancia</span>
      <strong class="stride-comp-val tabular-num">${Number(c.distance_km || 0).toFixed(1)} km</strong>
      <span class="stride-comp-delta ${kmDelta.cls}">${_escHtml(kmDelta.text)}</span>
    </div>
    <div class="stride-comp-box">
      <span class="stride-comp-label">Tiempo activo</span>
      <strong class="stride-comp-val tabular-num">${hoursVal} h</strong>
      <span class="stride-comp-delta ${durDelta.cls}">${_escHtml(durDelta.text)}</span>
    </div>
    <div class="stride-comp-box">
      <span class="stride-comp-label">Desnivel +</span>
      <strong class="stride-comp-val tabular-num">${Math.round(Number(c.elevation_gain_m || 0))} m</strong>
      <span class="stride-comp-delta ${elevDelta.cls}">${_escHtml(elevDelta.text)}</span>
    </div>
    <div class="stride-comp-box">
      <span class="stride-comp-label">Esfuerzo rel.</span>
      <strong class="stride-comp-val tabular-num">${Math.round(Number(c.relative_effort || 0))}</strong>
      <span class="stride-comp-delta ${effDelta.cls}">${_escHtml(effDelta.text)}</span>
    </div>
  `;
}

function renderAerobicEfficiencyCard(eff) {
  const badge = document.getElementById("summit-eff-badge");
  const metricsEl = document.getElementById("summit-eff-metrics");
  const conclusionEl = document.getElementById("summit-eff-conclusion");
  const homeEffEl = document.getElementById("home-ai-efficiency-pill");
  if (!eff) return;

  const rec = eff.recent_period || {};
  const base = eff.baseline_period || {};

  if (badge) {
    if (eff.status === "insufficient_sample") {
      badge.textContent = "Muestra insuf.";
      badge.className = "pill-tag";
    } else {
      const pct = Number(eff.ef_change_pct || 0);
      badge.textContent = `${pct >= 0 ? "+" : ""}${pct.toFixed(1)}% EF`;
      badge.className = pct >= 2.5 ? "pill-tag green tabular-num" : "pill-tag orange tabular-num";
    }
  }

  if (homeEffEl) {
    if (eff.status === "insufficient_sample") {
      homeEffEl.textContent = "Eficiencia 6s vs 6s: muestra insuficiente";
    } else {
      const pct = Number(eff.ef_change_pct || 0);
      homeEffEl.textContent = `Eficiencia 6s vs 6s: ${pct >= 0 ? "+" : ""}${pct.toFixed(1)}% (${rec.mean_pace_str || "--"} @ ${rec.mean_hr || "--"} ppm)`;
    }
  }

  if (metricsEl) {
    metricsEl.innerHTML = `
      <div class="stride-eff-window-box">
        <span class="stride-comp-label">Últimas 6 semanas (${rec.count || 0} car.)</span>
        <strong class="tabular-num" style="font-size:1rem; color:#111111;">${_escHtml(rec.mean_pace_str || "--")} /km</strong>
        <span class="body-xs tabular-num" style="color:#5B5B66;">${rec.mean_hr ? `${rec.mean_hr} ppm` : "Sin FC"} • EF ${rec.mean_ef ?? "--"}</span>
      </div>
      <div class="stride-eff-window-box">
        <span class="stride-comp-label">6 semanas previas (${base.count || 0} car.)</span>
        <strong class="tabular-num" style="font-size:1rem; color:#111111;">${_escHtml(base.mean_pace_str || "--")} /km</strong>
        <span class="body-xs tabular-num" style="color:#5B5B66;">${base.mean_hr ? `${base.mean_hr} ppm` : "Sin FC"} • EF ${base.mean_ef ?? "--"}</span>
      </div>
    `;
  }

  if (conclusionEl) {
    conclusionEl.textContent = eff.conclusion || "Sin conclusiones disponibles.";
  }
}

function renderAIAuthRequired() {
  const homeBadge = document.getElementById("home-ai-mode-badge");
  const homeSummary = document.getElementById("home-ai-summary");
  const summitBody = document.getElementById("summit-ai-body");
  if (homeBadge) homeBadge.textContent = "Garmin requerido";
  if (homeSummary) homeSummary.textContent = "Conecta tu cuenta de Garmin Connect en Perfil para desbloquear el análisis IA de tu historial real.";
  if (summitBody) summitBody.innerHTML = `<p class="stride-ai-summary">Conecta Garmin Connect en Perfil para generar la interpretación inteligente con Gemini.</p>`;
}

function renderHomeTrainingLoad(loadObj, effObj) {
  const latest = (loadObj && loadObj.latest) || {};
  const elCtl = document.getElementById("home-ctl-val");
  const elAtl = document.getElementById("home-atl-val");
  const elTsb = document.getElementById("home-tsb-val");
  const elEf = document.getElementById("home-ef-val");

  if (elCtl) elCtl.textContent = latest.ctl !== undefined && latest.ctl !== null ? Number(latest.ctl).toFixed(1) : "--";
  if (elAtl) elAtl.textContent = latest.atl !== undefined && latest.atl !== null ? Number(latest.atl).toFixed(1) : "--";
  if (elTsb) {
    if (latest.tsb !== undefined && latest.tsb !== null) {
      const tsbNum = Number(latest.tsb);
      elTsb.textContent = `${tsbNum > 0 ? "+" : ""}${tsbNum.toFixed(1)}`;
    } else {
      elTsb.textContent = "--";
    }
  }
  if (elEf) {
    if (effObj && effObj.status !== "insufficient_sample" && effObj.ef_change_pct !== null && effObj.ef_change_pct !== undefined) {
      const pct = Number(effObj.ef_change_pct);
      elEf.textContent = `${pct > 0 ? "+" : ""}${pct.toFixed(1)}%`;
    } else {
      elEf.textContent = "Insuf.";
    }
  }
}

function renderAIInterpretationCards(payload) {
  const interp = (payload && payload.interpretation) || {};
  const modeLabel = interp.source_mode === "gemini" ? "Gemini Live" : "Motor Determinista";

  const homeBadge = document.getElementById("home-ai-mode-badge");
  const homeSummary = document.getElementById("home-ai-summary");
  const homeTrend = document.getElementById("home-ai-trend");
  const homeHighlights = document.getElementById("home-ai-highlights");

  if (homeBadge) homeBadge.textContent = modeLabel;
  if (homeSummary) homeSummary.textContent = interp.resumen_estado_deportivo || "Sin resumen disponible.";
  if (homeTrend) {
    const trendTxt = interp.evolucion || interp.eficiencia || "";
    if (trendTxt) {
      homeTrend.textContent = trendTxt;
      homeTrend.style.display = "block";
    } else {
      homeTrend.style.display = "none";
    }
  }
  if (homeHighlights) {
    const chips = [];
    if (Array.isArray(interp.puntos_fuertes) && interp.puntos_fuertes.length > 0) {
      chips.push(`✓ ${interp.puntos_fuertes[0]}`);
    }
    if (Array.isArray(interp.aspectos_a_mejorar) && interp.aspectos_a_mejorar.length > 0) {
      chips.push(`• ${interp.aspectos_a_mejorar[0]}`);
    }
    if (chips.length > 0) {
      homeHighlights.innerHTML = chips.map(c => `<span class="stride-home-ai-chip">${_escHtml(c)}</span>`).join("");
      homeHighlights.style.display = "flex";
    } else {
      homeHighlights.style.display = "none";
    }
  }

  const summitBody = document.getElementById("summit-ai-body");
  if (!summitBody) return;
  const coachBriefingEl = document.getElementById("coach-v1-briefing");
  if (coachBriefingEl && _coachV1RenderedOnce) return;

  const strengths = Array.isArray(interp.puntos_fuertes) ? interp.puntos_fuertes : [];
  const improvements = Array.isArray(interp.aspectos_a_mejorar) ? interp.aspectos_a_mejorar : [];
  const periods = Array.isArray(interp.periodos_evaluados) ? interp.periodos_evaluados : [];

  summitBody.innerHTML = `
    <div class="stride-ai-section">
      <div class="stride-ai-section-title">Estado deportivo • ${_escHtml(modeLabel)}</div>
      <p class="stride-ai-summary">${_escHtml(interp.resumen_estado_deportivo || "")}</p>
    </div>
    <div class="stride-ai-section">
      <div class="stride-ai-section-title">Evolución &amp; Eficiencia</div>
      <p class="stride-ai-summary">${_escHtml(interp.evolucion || "")}</p>
      <p class="stride-ai-summary" style="margin-top:6px;">${_escHtml(interp.eficiencia || "")}</p>
    </div>
    <div class="stride-ai-section">
      <div class="stride-ai-section-title">Carga &amp; Recuperación (Cálculo AaronFit)</div>
      <p class="stride-ai-summary">${_escHtml(interp.carga || "")}</p>
    </div>
    ${strengths.length ? `
    <div class="stride-ai-section">
      <div class="stride-ai-section-title">Puntos fuertes</div>
      <ul class="stride-ai-list">${strengths.map(s => `<li>${_escHtml(s)}</li>`).join("")}</ul>
    </div>` : ""}
    ${improvements.length ? `
    <div class="stride-ai-section">
      <div class="stride-ai-section-title">Aspectos a vigilar</div>
      <ul class="stride-ai-list">${improvements.map(s => `<li>${_escHtml(s)}</li>`).join("")}</ul>
    </div>` : ""}
    <div class="stride-ai-footer">
      <span class="stride-ai-meta">${_escHtml(interp.conclusion || "")}</span>
      ${periods.length ? `<span class="stride-ai-badge">${_escHtml(periods.join(" · "))}</span>` : ""}
    </div>
  `;
}

function renderProfileRunnerStats(overview) {
  if (!overview || !overview.comparisons || !overview.comparisons.months_12) return;
  const c12 = overview.comparisons.months_12.current || {};
  const scope = overview.data_scope || {};

  const elScope = document.getElementById("profile-stats-scope");
  const elKm = document.getElementById("profile-rs-km");
  const elHours = document.getElementById("profile-rs-hours");
  const elElev = document.getElementById("profile-rs-elev");
  const elEffort = document.getElementById("profile-rs-effort");

  if (elScope) elScope.textContent = `${scope.activities_analyzed || c12.activities_count || 0} act. totales`;
  if (elKm) elKm.textContent = `${Number(c12.distance_km || 0).toFixed(1)} km`;
  if (elHours) elHours.textContent = `${(Number(c12.duration_min || 0) / 60).toFixed(1)} h`;
  if (elElev) elElev.textContent = `${Math.round(Number(c12.elevation_gain_m || 0))} m`;
  if (elEffort) elEffort.textContent = `${Math.round(Number(c12.relative_effort || 0))}`;
}

/* ==========================================================================
   AARONFIT — FASE 5.2: BIENESTAR, SUEÑO, MOVILIDAD Y RECUPERACIÓN (CLIENT ENGINE)
   ========================================================================== */

let _wellnessCache = {
  today: null,
  todayFetchedAt: 0,
  history: {},
  historyFetchedAt: {}
};

/**
 * Carga el contexto de bienestar fisiológico de hoy (/api/wellness/today).
 * No bloqueante, con manejo limpio de caché y estados.
 */
async function loadWellnessToday(force = false) {
  const now = Date.now();
  if (!force && _wellnessCache.today && (now - _wellnessCache.todayFetchedAt < 90000)) {
    renderWellnessTodayDashboard(_wellnessCache.today);
    return;
  }

  try {
    const res = await aaronfitAuthFetch(`/api/wellness/today?sync=${force ? 'true' : 'false'}`);
    if (!res.ok) {
      console.warn("[Wellness] /api/wellness/today returned", res.status);
      return;
    }
    const data = await res.json();
    if (data.status === "ok") {
      _wellnessCache.today = data;
      _wellnessCache.todayFetchedAt = now;
      state.wellnessToday = data;
      renderWellnessTodayDashboard(data);
    }
  } catch (err) {
    console.error("[Wellness] Error fetching today wellness:", err);
  }
}

/**
 * Renderiza las 4 tarjetas del Dashboard de Inicio:
 * 1. Sueño, 2. Pasos, 3. Recuperación, 4. Estado Diario (Readiness).
 */
function renderWellnessTodayDashboard(data) {
  if (!data) return;
  const w = data.wellness || {};
  const b = data.baselines || {};
  const r = data.readiness || {};
  const chk = data.checkin || {};
  const bSleep = b.sleep || {};
  const bMob = b.mobility || {};
  const bRec = b.recovery || {};

  // --- TARJETA 1: SUEÑO ---
  const elSleepDuration = document.getElementById("wellness-dash-sleep-duration");
  const elSleepScore = document.getElementById("wellness-dash-sleep-score");
  const elSleepDiff = document.getElementById("wellness-dash-sleep-diff");
  const elSleepDeep = document.getElementById("wellness-dash-sleep-deep");
  const elSleepLight = document.getElementById("wellness-dash-sleep-light");
  const elSleepRem = document.getElementById("wellness-dash-sleep-rem");

  if (elSleepDuration) {
    if (w.sleep_total_sec != null && Number(w.sleep_total_sec) > 0) {
      const h = Math.floor(w.sleep_total_sec / 3600);
      const m = Math.floor((w.sleep_total_sec % 3600) / 60);
      elSleepDuration.textContent = `${h}h ${m.toString().padStart(2, "0")}m`;
    } else {
      elSleepDuration.textContent = data.day_status === "unavailable" ? "Sin datos" : "Pendiente";
    }
  }

  if (elSleepScore) {
    if (w.sleep_score != null) {
      elSleepScore.textContent = `${w.sleep_score} / 100`;
      elSleepScore.className = `pill-tag tabular-num ${w.sleep_score >= 80 ? "orange" : ""}`;
    } else {
      elSleepScore.textContent = "Sin datos";
      elSleepScore.className = "pill-tag tabular-num";
    }
  }

  if (elSleepDiff) {
    if (w.sleep_total_sec != null && bSleep.avg_hours_7d != null) {
      const curH = w.sleep_total_sec / 3600;
      const diffMin = Math.round((curH - bSleep.avg_hours_7d) * 60);
      const sign = diffMin >= 0 ? "+" : "";
      elSleepDiff.textContent = `${sign}${diffMin} min vs media 7d (${bSleep.avg_hours_7d.toFixed(1)}h)`;
      elSleepDiff.style.color = diffMin >= 0 ? "var(--stitch-success)" : "var(--text-secondary)";
    } else {
      elSleepDiff.textContent = bSleep.avg_hours_7d != null ? `Media 7d: ${bSleep.avg_hours_7d.toFixed(1)}h` : "Sin línea base 7d";
      elSleepDiff.style.color = "var(--text-secondary)";
    }
  }

  function _fmtMin(sec) {
    if (sec == null) return "—";
    const m = Math.round(Number(sec) / 60);
    const h = Math.floor(m / 60);
    const remM = m % 60;
    return h > 0 ? `${h}h ${remM}m` : `${remM}m`;
  }

  if (elSleepDeep) elSleepDeep.textContent = _fmtMin(w.deep_sleep_sec);
  if (elSleepLight) elSleepLight.textContent = _fmtMin(w.light_sleep_sec);
  if (elSleepRem) elSleepRem.textContent = _fmtMin(w.rem_sleep_sec);

  // --- TARJETA 2: PASOS & MOVILIDAD ---
  const elStepsCount = document.getElementById("wellness-dash-steps-count");
  const elStepsGoalSub = document.getElementById("wellness-dash-steps-goal-sub");
  const elStepsPct = document.getElementById("wellness-dash-steps-pct");
  const elStepsBar = document.getElementById("wellness-dash-steps-bar");
  const elStepsDiff = document.getElementById("wellness-dash-steps-diff");
  const elStepsDist = document.getElementById("wellness-dash-steps-dist");
  const elStepsFloors = document.getElementById("wellness-dash-steps-floors");
  const elStepsNonSport = document.getElementById("wellness-dash-steps-non-sport");

  const stepsVal = w.steps;
  const goalVal = w.step_goal || 10000;

  if (elStepsCount) {
    elStepsCount.textContent = stepsVal != null ? Number(stepsVal).toLocaleString("es-ES") : (data.day_status === "unavailable" ? "Sin datos" : "Pendiente");
  }
  if (elStepsGoalSub) {
    elStepsGoalSub.textContent = `/ ${Number(goalVal).toLocaleString("es-ES")} meta`;
  }
  if (elStepsPct) {
    if (stepsVal != null) {
      const pct = Math.round((stepsVal / goalVal) * 100);
      elStepsPct.textContent = `${pct}%`;
      elStepsPct.className = `pill-tag tabular-num ${pct >= 100 ? "orange" : ""}`;
    } else {
      elStepsPct.textContent = "—";
      elStepsPct.className = "pill-tag tabular-num";
    }
  }
  if (elStepsBar) {
    const pct = stepsVal != null ? Math.min(100, Math.round((stepsVal / goalVal) * 100)) : 0;
    elStepsBar.style.width = `${pct}%`;
    elStepsBar.style.background = pct >= 100 ? "var(--stitch-success)" : "var(--accent-orange)";
  }
  if (elStepsDiff) {
    if (stepsVal != null && bMob.avg_steps_7d != null) {
      const diffSteps = stepsVal - bMob.avg_steps_7d;
      const sign = diffSteps >= 0 ? "+" : "";
      elStepsDiff.textContent = `${sign}${Number(diffSteps).toLocaleString("es-ES")} vs media 7d (${Number(bMob.avg_steps_7d).toLocaleString("es-ES")})`;
      elStepsDiff.style.color = diffSteps >= 0 ? "var(--stitch-success)" : "var(--text-secondary)";
    } else {
      elStepsDiff.textContent = bMob.avg_steps_7d != null ? `Media 7d: ${Number(bMob.avg_steps_7d).toLocaleString("es-ES")} pasos` : "Sin línea base 7d";
      elStepsDiff.style.color = "var(--text-secondary)";
    }
  }
  if (elStepsDist) {
    elStepsDist.textContent = w.steps_distance_m != null ? `${(Number(w.steps_distance_m) / 1000).toFixed(1)} km` : "—";
  }
  if (elStepsFloors) {
    elStepsFloors.textContent = w.floors_climbed != null ? `${Math.round(Number(w.floors_climbed))} pisos` : "—";
  }
  if (elStepsNonSport) {
    if (bMob.avg_non_sport_steps_7d != null) {
      elStepsNonSport.textContent = `${Number(bMob.avg_non_sport_steps_7d).toLocaleString("es-ES")}`;
    } else {
      elStepsNonSport.textContent = "—";
    }
  }

  // --- TARJETA 3: RECUPERACIÓN FISIOLÓGICA ---
  const elHrvVal = document.getElementById("wellness-dash-hrv-val");
  const elHrvStatus = document.getElementById("wellness-dash-hrv-status");
  const elHrvBaseline = document.getElementById("wellness-dash-hrv-baseline");
  const elRhrVal = document.getElementById("wellness-dash-rhr-val");
  const elBbVal = document.getElementById("wellness-dash-bb-val");
  const elStressVal = document.getElementById("wellness-dash-stress-val");

  if (elHrvVal) {
    elHrvVal.textContent = w.hrv_last_night != null ? `${Math.round(w.hrv_last_night)} ms` : (data.day_status === "unavailable" ? "Sin datos" : "Pendiente");
  }
  if (elHrvStatus) {
    const statusText = w.hrv_status_garmin || (w.hrv_last_night ? "Equilibrada" : "Sin datos");
    elHrvStatus.textContent = statusText;
    elHrvStatus.className = `pill-tag tabular-num ${w.hrv_last_night ? "orange" : ""}`;
  }
  if (elHrvBaseline) {
    if (bRec.hrv_baseline_28d != null) {
      const base = Math.round(bRec.hrv_baseline_28d);
      const std = bRec.hrv_std_28d ? Math.round(bRec.hrv_std_28d * 0.75) : 4;
      elHrvBaseline.textContent = `Banda basal 28d: ${base - std}–${base + std} ms`;
    } else {
      elHrvBaseline.textContent = "Banda basal 28d: Pendiente";
    }
  }
  if (elRhrVal) {
    elRhrVal.textContent = w.resting_hr != null ? `${Math.round(w.resting_hr)} ppm` : "—";
  }
  if (elBbVal) {
    const curBb = w.body_battery_most_recent ?? w.body_battery_actual;
    const maxBb = w.body_battery_max;
    if (curBb != null && maxBb != null) {
      elBbVal.textContent = `${curBb} / ${maxBb}`;
    } else if (curBb != null) {
      elBbVal.textContent = `${curBb}`;
    } else if (maxBb != null) {
      elBbVal.textContent = `Máx ${maxBb}`;
    } else {
      elBbVal.textContent = "—";
    }
  }
  if (elStressVal) {
    elStressVal.textContent = w.stress_avg != null ? `${Math.round(w.stress_avg)} / 100` : "—";
  }

  // --- TARJETA 4: ESTADO DIARIO (READINESS ENGINE) ---
  const elBadge = document.getElementById("wellness-dash-readiness-badge");
  const elRecTitle = document.getElementById("wellness-dash-rec-title");
  const elRecText = document.getElementById("wellness-dash-rec-text");
  const elReasons = document.getElementById("wellness-dash-reasons");
  const elConf = document.getElementById("wellness-dash-confidence");

  const estado = r.estado || "DATOS INSUFICIENTES";
  const estadoClassMap = {
    "LISTO": "readiness-listo",
    "PRECAUCIÓN": "readiness-precaucion",
    "RECUPERACIÓN": "readiness-recuperacion",
    "DESCANSO": "readiness-descanso",
    "DATOS INSUFICIENTES": "readiness-insuficiente"
  };

  if (elBadge) {
    elBadge.textContent = estado;
    elBadge.className = `pill-tag pill-readiness tabular-num ${estadoClassMap[estado] || "readiness-insuficiente"}`;
  }

  if (elRecTitle) {
    const titles = {
      "LISTO": "Condición favorable para asimilar entrenamiento",
      "PRECAUCIÓN": "Fatiga moderada detectada: modula la intensidad",
      "RECUPERACIÓN": "Signos fisiológicos de estrés: sesión suave sugerida",
      "DESCANSO": "Sobrecarga acumulada: prioridad a la recuperación",
      "DATOS INSUFICIENTES": "Datos fisiológicos pendientes"
    };
    elRecTitle.textContent = titles[estado] || "Estado del día";
  }

  if (elRecText) {
    elRecText.textContent = r.recomendacion || "Sincroniza tu reloj Garmin tras levantarte para una recomendación fundamentada.";
  }

  if (elReasons && Array.isArray(r.motivos_principales)) {
    if (r.motivos_principales.length > 0) {
      elReasons.innerHTML = r.motivos_principales.map(m => `<li>${_escHtml(m)}</li>`).join("");
    } else {
      elReasons.innerHTML = "<li>Línea base fisiológica en curso.</li>";
    }
  }

  if (elConf) {
    const conf = r.confianza ? r.confianza.toUpperCase() : "BAJA";
    elConf.textContent = `Confianza: ${conf}`;
  }

  renderStrideMorningReadiness(data);
}

function _buildStrideHatchedSparkline(values, patternId) {
  const pts = (Array.isArray(values) ? values : []).map(Number).filter(v => Number.isFinite(v));
  const series = pts.length >= 2 ? pts : pts.length === 1 ? [pts[0], pts[0]] : [];
  if (series.length < 2) return "";
  const w = 78;
  const h = 28;
  const padX = 5;
  const padY = 5;
  const minV = Math.min(...series);
  const maxV = Math.max(...series);
  const span = maxV - minV || 1;
  const coords = series.map((v, idx) => {
    const x = padX + (idx / (series.length - 1)) * (w - padX * 2);
    const y = (h - padY) - ((v - minV) / span) * (h - padY * 2);
    return [Number(x.toFixed(1)), Number(y.toFixed(1))];
  });
  const lineD = coords.map((c, i) => `${i === 0 ? "M" : "L"}${c[0]} ${c[1]}`).join(" ");
  const last = coords[coords.length - 1];
  const first = coords[0];
  const areaD = `${lineD} L${last[0]} ${h - 2} L${first[0]} ${h - 2} Z`;
  return `
    <svg viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" aria-hidden="true">
      <defs>
        <pattern id="${patternId}" width="5" height="5" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
          <line x1="0" y1="0" x2="0" y2="5" stroke="rgba(17,17,17,0.16)" stroke-width="1.2"/>
        </pattern>
      </defs>
      <path d="${areaD}" fill="url(#${patternId})" stroke="none"/>
      <path d="${lineD}" fill="none" stroke="#111111" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>
      <circle cx="${last[0]}" cy="${last[1]}" r="4.5" fill="rgba(232,83,43,0.22)"/>
      <circle cx="${last[0]}" cy="${last[1]}" r="2.6" fill="#E8532B" stroke="#FFFFFF" stroke-width="1.2"/>
    </svg>`;
}

function renderStrideMorningReadiness(data) {
  const wrap = document.getElementById("stride-morning-readiness");
  if (!wrap || !data) return;
  const w = data.wellness || {};
  const b = data.baselines || {};
  const r = data.readiness || {};
  const bSleep = b.sleep || {};
  const bRec = b.recovery || {};

  // 1. Marcas de graduación alrededor del anillo (36 ticks)
  const ticksG = document.getElementById("stride-mr-ticks");
  if (ticksG && ticksG.childElementCount === 0) {
    let ticksHtml = "";
    for (let i = 0; i < 36; i++) {
      const deg = i * 10;
      const major = i % 3 === 0;
      const r1 = major ? 89 : 91;
      const r2 = 95;
      ticksHtml += `<line x1="100" y1="${100 - r2}" x2="100" y2="${100 - r1}" stroke="rgba(17,17,17,${major ? "0.22" : "0.10"})" stroke-width="${major ? "1.5" : "1"}" transform="rotate(${deg} 100 100)"/>`;
    }
    ticksG.innerHTML = ticksHtml;
  }

  // 2. Score central + arco degradado naranja (Body Battery, Sleep Score o Readiness AaronFit)
  const todayHasMetrics = (
    w.sleep_total_sec != null ||
    w.sleep_score != null ||
    w.hrv_last_night != null ||
    w.resting_hr != null ||
    w.body_battery_most_recent != null ||
    w.body_battery_max != null
  );
  const isFallback = !todayHasMetrics && !!data.fallback_wellness;
  const dw = isFallback ? (data.fallback_wellness || {}) : w;
  const dr = isFallback ? (data.fallback_readiness || r) : r;

  const pill = document.getElementById("wellness-dash-status-pill");
  if (pill) {
    const dt = window._dashboardUpdatedAt ? new Date(window._dashboardUpdatedAt) : new Date();
    const hhmm = isNaN(dt.getTime()) ? "" : dt.toLocaleTimeString("es-ES", { hour: "2-digit", minute: "2-digit" });
    const srcObj = dw.sources || {};
    const srcStr = `${srcObj.sleep || ""} ${srcObj.recovery || ""} ${srcObj.mobility || ""}`.toLowerCase();
    if (isFallback) {
      pill.textContent = `ÚLTIMO REGISTRO · ${String(dw.date || "").slice(5) || "RECIENTE"}`;
    } else if (!todayHasMetrics) {
      pill.textContent = hhmm ? `SIN DATOS HOY · ${hhmm}` : "SIN DATOS HOY";
    } else if (srcStr.includes("intervals") && !srcStr.includes("garmin") && !srcStr.includes("personal_api")) {
      pill.textContent = hhmm ? `INTERVALS.ICU · ${hhmm}` : "INTERVALS.ICU";
    } else {
      pill.textContent = hhmm ? `GARMIN REAL · ${hhmm}` : "GARMIN REAL";
    }
  }

  const bbVal = dw.body_battery_most_recent ?? dw.body_battery_actual ?? dw.body_battery_max;
  const rawScore = dr.score ?? dr.readiness_score ?? bbVal ?? dw.sleep_score;
  const scoreNum = rawScore != null && Number.isFinite(Number(rawScore)) ? Math.max(0, Math.min(100, Math.round(Number(rawScore)))) : null;
  const elScore = document.getElementById("stride-mr-score");
  const elArc = document.getElementById("stride-mr-arc");
  const elDelta = document.getElementById("stride-mr-delta");
  const elExplain = document.getElementById("stride-mr-explain");
  const circ = 2 * Math.PI * 76; // 477.52

  if (elScore) elScore.textContent = scoreNum != null ? String(scoreNum) : "—";
  if (elArc) {
    const pct = scoreNum != null ? scoreNum / 100 : 0;
    elArc.style.strokeDasharray = String(circ.toFixed(2));
    elArc.style.strokeDashoffset = String((circ * (1 - pct)).toFixed(2));
  }
  if (elDelta) {
    const deltaVal = !isFallback ? (dr.delta_vs_yesterday ?? dr.score_delta ?? dw.readiness_delta) : null;
    if (deltaVal != null && Number.isFinite(Number(deltaVal))) {
      const d = Math.round(Number(deltaVal));
      elDelta.textContent = `${d >= 0 ? "+" : ""}${d} vs ayer`;
      elDelta.style.display = "inline-block";
    } else {
      elDelta.style.display = "none";
    }
  }

  // 3. Tarjeta blanca con 3 filas (oculta si falta dato)
  const hist = (typeof _wellnessCache !== "undefined" && Array.isArray(_wellnessCache.history)) ? _wellnessCache.history : (Array.isArray(data.history) ? data.history : []);
  const rowsCard = document.getElementById("stride-mr-rows-card");
  let visibleRows = 0;

  // Sueño
  const rowSleep = document.getElementById("stride-mr-row-sleep");
  if (rowSleep) {
    if (dw.sleep_total_sec != null && Number(dw.sleep_total_sec) > 0) {
      const hrs = Number(dw.sleep_total_sec) / 3600;
      const stEl = document.getElementById("stride-mr-sleep-state");
      const valEl = document.getElementById("stride-mr-sleep-val");
      const spEl = document.getElementById("stride-mr-sleep-spark");
      if (stEl) stEl.textContent = (dw.sleep_score >= 80 || hrs >= 7.2) ? "Óptimo" : (hrs >= 6.2 ? "Aceptable" : "Corto");
      if (valEl) valEl.innerHTML = `${hrs.toFixed(1).replace(".", ",")} <span class="stride-unit">h</span>`;
      if (spEl) {
        const sSeries = hist.map(d => d.sleep_total_sec ? Number(d.sleep_total_sec) / 3600 : null).filter(v => v != null).slice(-6);
        if (sSeries.length < 2 && bSleep.avg_hours_7d != null) sSeries.unshift(Number(bSleep.avg_hours_7d));
        if (!sSeries.length || sSeries[sSeries.length - 1] !== hrs) sSeries.push(hrs);
        spEl.innerHTML = _buildStrideHatchedSparkline(sSeries, "strideHatchSleep");
      }
      rowSleep.style.display = "flex";
      visibleRows += 1;
    } else {
      rowSleep.style.display = "none";
    }
  }

  // HRV
  const rowHrv = document.getElementById("stride-mr-row-hrv");
  if (rowHrv) {
    if (dw.hrv_last_night != null && Number(dw.hrv_last_night) > 0) {
      const hrv = Math.round(Number(dw.hrv_last_night));
      const stEl = document.getElementById("stride-mr-hrv-state");
      const valEl = document.getElementById("stride-mr-hrv-val");
      const spEl = document.getElementById("stride-mr-hrv-spark");
      if (stEl) stEl.textContent = dw.hrv_status_garmin || dw.hrv_status || "Equilibrada";
      if (valEl) valEl.innerHTML = `${hrv} <span class="stride-unit">ms</span>`;
      if (spEl) {
        const hSeries = hist.map(d => d.hrv_last_night != null ? Number(d.hrv_last_night) : null).filter(v => v != null).slice(-6);
        if (hSeries.length < 2 && bRec.hrv_baseline_28d != null) hSeries.unshift(Number(bRec.hrv_baseline_28d));
        if (!hSeries.length || hSeries[hSeries.length - 1] !== hrv) hSeries.push(hrv);
        spEl.innerHTML = _buildStrideHatchedSparkline(hSeries, "strideHatchHrv");
      }
      rowHrv.style.display = "flex";
      visibleRows += 1;
    } else {
      rowHrv.style.display = "none";
    }
  }

  // FC reposo
  const rowRhr = document.getElementById("stride-mr-row-rhr");
  if (rowRhr) {
    if (dw.resting_hr != null && Number(dw.resting_hr) > 0) {
      const rhr = Math.round(Number(dw.resting_hr));
      const stEl = document.getElementById("stride-mr-rhr-state");
      const valEl = document.getElementById("stride-mr-rhr-val");
      const spEl = document.getElementById("stride-mr-rhr-spark");
      const baseRhr = bRec.rhr_baseline_28d != null ? Number(bRec.rhr_baseline_28d) : null;
      if (stEl) stEl.textContent = (baseRhr != null && rhr > baseRhr + 4) ? "Elevada" : "Estable";
      if (valEl) valEl.innerHTML = `${rhr} <span class="stride-unit">bpm</span>`;
      if (spEl) {
        const rSeries = hist.map(d => d.resting_hr != null ? Number(d.resting_hr) : null).filter(v => v != null).slice(-6);
        if (rSeries.length < 2 && baseRhr != null) rSeries.unshift(baseRhr);
        if (!rSeries.length || rSeries[rSeries.length - 1] !== rhr) rSeries.push(rhr);
        spEl.innerHTML = _buildStrideHatchedSparkline(rSeries, "strideHatchRhr");
      }
      rowRhr.style.display = "flex";
      visibleRows += 1;
    } else {
      rowRhr.style.display = "none";
    }
  }

  if (rowsCard) rowsCard.style.display = visibleRows > 0 ? "block" : "none";

  if (elExplain) {
    if (isFallback) {
      elExplain.textContent = `Sin datos de hoy todavía · Mostrando último registro (${dw.date || "reciente"}): ${dr.estado || "Evaluado"}${scoreNum != null ? ` (${scoreNum}/100)` : ""}.`;
    } else if (scoreNum != null) {
      const srcLabel = bbVal != null ? "Body Battery de Garmin" : (dw.sleep_score != null ? "Puntuación de sueño" : "Preparación AaronFit");
      elExplain.textContent = `${srcLabel} (${scoreNum}/100) · Estado: ${dr.estado || "Evaluado"}`;
    } else if (visibleRows > 0) {
      elExplain.textContent = `${dr.estado || "Evaluado"} · Métricas fisiológicas cargadas.`;
    } else {
      elExplain.textContent = "Todavía no hay métricas de hoy. Sincroniza tu reloj en Garmin Connect o registra un check-in rápido (1–5).";
    }
  }

  // 4. Tarjeta oscura inferior con el mensaje del backend
  const darkEyebrow = document.getElementById("stride-mr-dark-eyebrow");
  const darkMsg = document.getElementById("stride-mr-dark-msg");
  if (darkEyebrow) darkEyebrow.textContent = dr.estado ? `ESTADO · ${String(dr.estado).toUpperCase()}` : "ESTADO DIARIO";
  if (darkMsg) darkMsg.textContent = dr.recomendacion || "Sincroniza tu reloj Garmin tras levantarte para ver tu recomendación.";
}

/**
 * Inicializa eventos del modal de Check-in diario (escala 1 a 5).
 */
function initWellnessCheckinEvents() {
  document.querySelectorAll(".checkin-scale-buttons").forEach(group => {
    const metric = group.dataset.metric;
    const badge = document.getElementById(`checkin-val-${metric === "sleep_quality" ? "sleep" : (metric === "muscle_fatigue" ? "fatigue" : (metric === "perceived_stress" ? "stress" : (metric === "general_feeling" ? "feeling" : metric)))}`);

    group.querySelectorAll(".checkin-btn-scale").forEach(btn => {
      btn.addEventListener("click", () => {
        group.querySelectorAll(".checkin-btn-scale").forEach(b => b.classList.remove("active"));
        btn.classList.add("active");
        const val = btn.dataset.val;
        const sub = btn.querySelector("small") ? btn.querySelector("small").textContent : "";
        if (badge) badge.textContent = `${val}/5 · ${sub}`;
      });
    });
  });
}

/**
 * Abre el modal de check-in diario preseleccionando datos si ya existen.
 */
function openWellnessCheckinModal(dateStr) {
  const modal = document.getElementById("wellness-checkin-modal");
  if (!modal) return;

  const todayStr = (dateStr || new Date().toISOString()).slice(0, 10);
  const dateInput = document.getElementById("checkin-input-date");
  if (dateInput) dateInput.value = todayStr;

  const existing = state.wellnessToday?.checkin || {};
  const metrics = [
    { key: "energy", tag: "energy" },
    { key: "sleep_quality", tag: "sleep" },
    { key: "muscle_fatigue", tag: "fatigue" },
    { key: "perceived_stress", tag: "stress" },
    { key: "general_feeling", tag: "feeling" }
  ];

  metrics.forEach(m => {
    const group = document.querySelector(`.checkin-scale-buttons[data-metric="${m.key}"]`);
    const badge = document.getElementById(`checkin-val-${m.tag}`);
    const val = existing[m.key];
    if (group) {
      group.querySelectorAll(".checkin-btn-scale").forEach(b => {
        if (val && b.dataset.val === String(val)) {
          b.classList.add("active");
          const sub = b.querySelector("small") ? b.querySelector("small").textContent : "";
          if (badge) badge.textContent = `${val}/5 · ${sub}`;
        } else if (!val) {
          b.classList.remove("active");
          if (badge) badge.textContent = "—";
        }
      });
    }
  });

  const disInput = document.getElementById("checkin-input-discomfort");
  if (disInput) disInput.value = existing.physical_discomfort || "";

  const notesInput = document.getElementById("checkin-input-notes");
  if (notesInput) notesInput.value = existing.notes || "";

  modal.style.display = "flex";
}

function closeWellnessCheckinModal() {
  const modal = document.getElementById("wellness-checkin-modal");
  if (modal) modal.style.display = "none";
}

/**
 * Procesa el envío del check-in diario (POST /api/wellness/checkin).
 */
async function handleWellnessCheckinSubmit(event) {
  if (event) event.preventDefault();
  const dateInput = document.getElementById("checkin-input-date");
  const dateStr = dateInput ? dateInput.value : new Date().toISOString().slice(0, 10);

  function _getActive(metric) {
    const active = document.querySelector(`.checkin-scale-buttons[data-metric="${metric}"] .checkin-btn-scale.active`);
    return active ? parseInt(active.dataset.val, 10) : null;
  }

  const payload = {
    date: dateStr,
    energy: _getActive("energy"),
    sleep_quality: _getActive("sleep_quality"),
    muscle_fatigue: _getActive("muscle_fatigue"),
    perceived_stress: _getActive("perceived_stress"),
    general_feeling: _getActive("general_feeling"),
    physical_discomfort: document.getElementById("checkin-input-discomfort")?.value.trim() || null,
    notes: document.getElementById("checkin-input-notes")?.value.trim() || null
  };

  const btn = document.getElementById("btn-save-wellness-checkin");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Guardando...";
  }

  try {
    const res = await aaronfitAuthFetch("/api/wellness/checkin", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    if (!res.ok) throw new Error("Error en servidor al guardar check-in");
    const data = await res.json();
    if (data.status === "ok") {
      closeWellnessCheckinModal();
      showSuccessBanner("✅ Check-in diario guardado correctamente.");
      // Actualizar estado local inmediatamente
      if (state.wellnessToday) {
        state.wellnessToday.checkin = data.checkin;
        state.wellnessToday.readiness = data.readiness;
        renderWellnessTodayDashboard(state.wellnessToday);
      }
      // Invalidar cache de histórico
      _wellnessCache.history = {};
      loadWellnessToday(true);
    }
  } catch (err) {
    console.error("[Wellness] Error saving checkin:", err);
    showSuccessBanner("⚠️ No se pudo guardar el check-in diario.");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "Guardar Check-in";
    }
  }
}

/**
 * Sincroniza telemetría de bienestar desde Garmin Connect (POST /api/wellness/sync).
 */
async function syncWellnessData(event) {
  if (event) event.preventDefault();
  const btn = document.getElementById("btn-sync-wellness-dash");
  const label = document.getElementById("btn-sync-wellness-label");
  if (btn) btn.disabled = true;
  if (label) label.textContent = "Sincronizando...";

  showSuccessBanner("🔄 Sincronizando sueño, pasos y HRV con Garmin Connect...");

  try {
    const res = await aaronfitAuthFetch("/api/wellness/sync", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ days: 5, force: true })
    });
    if (!res.ok) throw new Error("Error en sincronización de bienestar");
    const data = await res.json();
    const syn = data.sync || {};
    if (syn.status === "not_connected") {
      showSuccessBanner("⚠️ Ni Garmin ni Intervals.icu están conectados. Conecta una plataforma en Perfil para sincronizar telemetría.");
      const dashDisBanner = document.getElementById("wellness-dash-disconnected-banner");
      if (dashDisBanner) dashDisBanner.style.display = "flex";
    } else if ((syn.days_with_data ?? 0) > 0) {
      const srcLabel = syn.source === "intervals_icu" ? "Intervals.icu" : (syn.source === "garmin+intervals_icu" ? "Garmin + Intervals.icu" : "Garmin");
      showSuccessBanner(`✅ Bienestar sincronizado: ${syn.days_with_data} días con datos (${srcLabel}).`);
    } else {
      showSuccessBanner("ℹ️ Sin métricas de bienestar nuevas hoy en Garmin ni Intervals.icu. Asegúrate de sincronizar tu reloj.");
    }
    window._dashboardUpdatedAt = new Date().toISOString();
    _wellnessCache.today = null;
    _wellnessCache.history = {};
    await loadWellnessToday(true);
    if (state.wellnessHistoryDays) {
      await loadWellnessHistory(state.wellnessHistoryDays, true);
    }
  } catch (err) {
    console.error("[Wellness] Sync error:", err);
    showSuccessBanner("⚠️ No se pudo sincronizar el bienestar. Revisa tu conexión en Perfil.");
  } finally {
    if (btn) btn.disabled = false;
    if (label) label.textContent = "Sincronizar";
  }
}

/**
 * Selecciona el periodo de análisis (7, 14, 28 días).
 */
function selectWellnessPeriod(days, btn) {
  state.wellnessHistoryDays = days;
  document.querySelectorAll("#wellness-period-pills .stride-period-pill").forEach(p => p.classList.remove("active"));
  if (btn) btn.classList.add("active");
  loadWellnessHistory(days, false);
}

/**
 * Carga el histórico de bienestar (/api/wellness/history?days=X).
 */
async function loadWellnessHistory(days = 28, force = false) {
  const boundedDays = Math.max(1, Math.min(days || 28, 90));
  const now = Date.now();
  if (!force && _wellnessCache.history[boundedDays] && (now - (_wellnessCache.historyFetchedAt[boundedDays] || 0) < 120000)) {
    renderWellnessHistoryViews(_wellnessCache.history[boundedDays]);
    return;
  }

  try {
    const res = await aaronfitAuthFetch(`/api/wellness/history?days=${boundedDays}`);
    if (!res.ok) {
      console.warn("[Wellness] /api/wellness/history error:", res.status);
      return;
    }
    const data = await res.json();
    if (data.status === "ok") {
      _wellnessCache.history[boundedDays] = data;
      _wellnessCache.historyFetchedAt[boundedDays] = now;
      state.wellnessHistory = data;
      renderWellnessHistoryViews(data);
    }
  } catch (err) {
    console.error("[Wellness] Error fetching wellness history:", err);
  }
}

/**
 * Renderiza los 4 bloques de la sección de Análisis de Bienestar en Summit:
 * A. Sueño, B. Movilidad, C. Recuperación, D. Lectura Coach IA.
 */
function renderWellnessHistoryViews(histData) {
  if (!histData) return;
  const history = Array.isArray(histData.history) ? histData.history : [];
  const baselines = histData.baselines || {};
  const bSleep = baselines.sleep || {};
  const bMob = baselines.mobility || {};
  const bRec = baselines.recovery || {};

  // --- BLOQUE A: SUEÑO ---
  const elSleepAvgHours = document.getElementById("wellness-sleep-avg-hours");
  const elSleepAvgScore = document.getElementById("wellness-sleep-avg-score");
  const elSleepReg = document.getElementById("wellness-sleep-regularity");
  const elSleep7d = document.getElementById("wellness-sleep-7d");
  const elSleep28d = document.getElementById("wellness-sleep-28d");
  const elSleepSched = document.getElementById("wellness-sleep-schedule");

  if (elSleepAvgHours) {
    elSleepAvgHours.textContent = bSleep.avg_hours_28d != null ? `${bSleep.avg_hours_28d.toFixed(1)} h` : (bSleep.avg_hours_7d != null ? `${bSleep.avg_hours_7d.toFixed(1)} h` : "—");
  }
  if (elSleepAvgScore) {
    elSleepAvgScore.textContent = bSleep.avg_score_28d != null ? `${Math.round(bSleep.avg_score_28d)}` : (bSleep.avg_score_7d != null ? `${Math.round(bSleep.avg_score_7d)}` : "—");
  }
  if (elSleepReg) {
    const regMap = { "alta": "Alta", "moderada": "Moderada", "irregular": "Irregular" };
    elSleepReg.textContent = regMap[bSleep.schedule_regularity_label] || "—";
  }
  if (elSleep7d) elSleep7d.textContent = bSleep.avg_hours_7d != null ? `${bSleep.avg_hours_7d.toFixed(1)} h` : "—";
  if (elSleep28d) elSleep28d.textContent = bSleep.avg_hours_28d != null ? `${bSleep.avg_hours_28d.toFixed(1)} h` : "—";

  // Horario medio si hay días con sleep_start_local / sleep_end_local
  if (elSleepSched) {
    const daysWithSched = history.filter(d => d.sleep_start_local && d.sleep_end_local);
    if (daysWithSched.length > 0) {
      const last = daysWithSched[daysWithSched.length - 1];
      const startT = (last.sleep_start_local || "").slice(11, 16);
      const endT = (last.sleep_end_local || "").slice(11, 16);
      elSleepSched.textContent = startT && endT ? `${startT} → ${endT}` : "—";
    } else {
      elSleepSched.textContent = "—";
    }
  }

  // Fases apiladas
  let totDeep = 0, totLight = 0, totRem = 0, totAwake = 0, countStages = 0;
  history.forEach(d => {
    if (d.deep_sleep_sec || d.light_sleep_sec || d.rem_sleep_sec) {
      totDeep += Number(d.deep_sleep_sec || 0);
      totLight += Number(d.light_sleep_sec || 0);
      totRem += Number(d.rem_sleep_sec || 0);
      totAwake += Number(d.awake_sec || 0);
      countStages++;
    }
  });

  const sumStages = totDeep + totLight + totRem + totAwake;
  const elStgDeep = document.getElementById("stage-deep");
  const elStgLight = document.getElementById("stage-light");
  const elStgRem = document.getElementById("stage-rem");
  const elStgAwake = document.getElementById("stage-awake");
  const elLegDeep = document.getElementById("legend-deep-val");
  const elLegLight = document.getElementById("legend-light-val");
  const elLegRem = document.getElementById("legend-rem-val");
  const elLegAwake = document.getElementById("legend-awake-val");

  if (sumStages > 0 && countStages > 0) {
    const pctD = Math.round((totDeep / sumStages) * 100);
    const pctL = Math.round((totLight / sumStages) * 100);
    const pctR = Math.round((totRem / sumStages) * 100);
    const pctA = Math.max(0, 100 - pctD - pctL - pctR);

    if (elStgDeep) elStgDeep.style.width = `${pctD}%`;
    if (elStgLight) elStgLight.style.width = `${pctL}%`;
    if (elStgRem) elStgRem.style.width = `${pctR}%`;
    if (elStgAwake) elStgAwake.style.width = `${pctA}%`;

    const avgD = Math.round(totDeep / countStages / 60);
    const avgL = Math.round(totLight / countStages / 60);
    const avgR = Math.round(totRem / countStages / 60);
    const avgA = Math.round(totAwake / countStages / 60);

    if (elLegDeep) elLegDeep.textContent = `${pctD}% (${avgD}m)`;
    if (elLegLight) elLegLight.textContent = `${pctL}% (${avgL}m)`;
    if (elLegRem) elLegRem.textContent = `${pctR}% (${avgR}m)`;
    if (elLegAwake) elLegAwake.textContent = `${pctA}% (${avgA}m)`;
  } else {
    if (elLegDeep) elLegDeep.textContent = "—";
    if (elLegLight) elLegLight.textContent = "—";
    if (elLegRem) elLegRem.textContent = "—";
    if (elLegAwake) elLegAwake.textContent = "—";
  }

  // Gráfico SVG Sueño
  renderWellnessSleepChart(history);

  // --- BLOQUE B: MOVILIDAD ---
  const elStepsAvg = document.getElementById("wellness-steps-avg");
  const elStepsGoalRate = document.getElementById("wellness-steps-goal-rate");
  const elStepsWow = document.getElementById("wellness-steps-wow");
  const elStepsTotalDist = document.getElementById("wellness-steps-total-dist");
  const elStepsTotalFloors = document.getElementById("wellness-steps-total-floors");
  const elIntensityMins = document.getElementById("wellness-intensity-mins");
  const elStepsNonSportAvg = document.getElementById("wellness-steps-non-sport-avg");

  if (elStepsAvg) {
    elStepsAvg.textContent = bMob.avg_steps_28d != null ? Number(bMob.avg_steps_28d).toLocaleString("es-ES") : (bMob.avg_steps_7d != null ? Number(bMob.avg_steps_7d).toLocaleString("es-ES") : "—");
  }

  let daysWithSteps = 0, daysMetGoal = 0, sumDistM = 0, sumFloors = 0, sumIntMins = 0;
  history.forEach(d => {
    if (d.steps != null && Number(d.steps) > 0) {
      daysWithSteps++;
      if (d.step_goal && Number(d.steps) >= Number(d.step_goal)) {
        daysMetGoal++;
      }
      sumDistM += Number(d.steps_distance_m || 0);
      sumFloors += Number(d.floors_climbed || 0);
      sumIntMins += Number(d.moderate_intensity_min || 0) + Number(d.vigorous_intensity_min || 0);
    }
  });

  if (elStepsGoalRate) {
    if (daysWithSteps > 0) {
      const rate = Math.round((daysMetGoal / daysWithSteps) * 100);
      elStepsGoalRate.textContent = `${rate}% (${daysMetGoal}/${daysWithSteps}d)`;
    } else {
      elStepsGoalRate.textContent = "—";
    }
  }

  if (elStepsWow) {
    if (bMob.avg_steps_7d != null && bMob.avg_steps_prev_7d != null && bMob.avg_steps_prev_7d > 0) {
      const pctChange = Math.round(((bMob.avg_steps_7d - bMob.avg_steps_prev_7d) / bMob.avg_steps_prev_7d) * 100);
      const sign = pctChange >= 0 ? "+" : "";
      elStepsWow.textContent = `${sign}${pctChange}% vs sem. ant.`;
      elStepsWow.style.color = pctChange >= 0 ? "var(--stitch-success)" : "var(--text-secondary)";
    } else {
      elStepsWow.textContent = "—";
      elStepsWow.style.color = "var(--text-secondary)";
    }
  }

  if (elStepsTotalDist) elStepsTotalDist.textContent = `${(sumDistM / 1000).toFixed(1)} km`;
  if (elStepsTotalFloors) elStepsTotalFloors.textContent = `${Math.round(sumFloors)}`;
  if (elIntensityMins) elIntensityMins.textContent = `${Math.round(sumIntMins)} min`;
  if (elStepsNonSportAvg) {
    elStepsNonSportAvg.textContent = bMob.avg_non_sport_steps_7d != null ? `${Number(bMob.avg_non_sport_steps_7d).toLocaleString("es-ES")} / día` : "—";
  }

  // Gráfico SVG Pasos
  renderWellnessStepsChart(history);

  // --- BLOQUE C: RECUPERACIÓN & AUTÓNOMO ---
  const elHrvBase = document.getElementById("wellness-recovery-hrv-baseline");
  const elRhrAvg = document.getElementById("wellness-recovery-rhr-avg");
  const elBbAvg = document.getElementById("wellness-recovery-bb-avg");
  const elStressAvg = document.getElementById("wellness-recovery-stress-avg");
  const elBbChargeDrain = document.getElementById("wellness-recovery-bb-charge-drain");
  const elSpo2Resp = document.getElementById("wellness-recovery-spo2-resp");

  if (elHrvBase) {
    if (bRec.hrv_baseline_28d != null) {
      const base = Math.round(bRec.hrv_baseline_28d);
      const std = bRec.hrv_std_28d ? Math.round(bRec.hrv_std_28d * 0.75) : 4;
      elHrvBase.textContent = `${base} ms (${base - std}–${base + std})`;
    } else {
      elHrvBase.textContent = "—";
    }
  }
  if (elRhrAvg) {
    elRhrAvg.textContent = bRec.resting_hr_avg_7d != null ? `${Math.round(bRec.resting_hr_avg_7d)} ppm` : (bRec.resting_hr_baseline_28d != null ? `${Math.round(bRec.resting_hr_baseline_28d)} ppm` : "—");
  }
  if (elBbAvg) {
    elBbAvg.textContent = bRec.body_battery_max_avg_7d != null ? `${Math.round(bRec.body_battery_max_avg_7d)}` : (bRec.body_battery_max_baseline_28d != null ? `${Math.round(bRec.body_battery_max_baseline_28d)}` : "—");
  }
  if (elStressAvg) {
    elStressAvg.textContent = bRec.stress_avg_7d != null ? `${Math.round(bRec.stress_avg_7d)}` : (bRec.stress_baseline_28d != null ? `${Math.round(bRec.stress_baseline_28d)}` : "—");
  }

  let sumCharge = 0, countCharge = 0;
  history.forEach(d => {
    if (d.body_battery_charged != null && Number(d.body_battery_charged) > 0) {
      sumCharge += Number(d.body_battery_charged);
      countCharge++;
    }
  });
  if (elBbChargeDrain) {
    elBbChargeDrain.textContent = countCharge > 0 ? `+${Math.round(sumCharge / countCharge)} pts/noche` : "—";
  }

  if (elSpo2Resp) {
    const parts = [];
    if (bRec.spo2_avg != null) parts.push(`SpO2 ${bRec.spo2_avg.toFixed(0)}%`);
    if (bRec.respiration_avg != null) parts.push(`Resp. ${bRec.respiration_avg.toFixed(1)} rpm`);
    elSpo2Resp.textContent = parts.length > 0 ? parts.join(" • ") : "Normal";
  }

  // Gráfico SVG Recuperación (HRV + Banda)
  renderWellnessRecoveryChart(history, baselines);

  // --- BLOQUE D: LECTURA DEL ENTRENADOR IA ---
  loadWellnessAnalysisAndAI(false);
}

/**
 * Gráfico SVG de duración de sueño (horas) + sleep score (0-100).
 */
function renderWellnessSleepChart(history) {
  const wrap = document.getElementById("wellness-sleep-chart-svg");
  const tip = document.getElementById("wellness-sleep-tooltip");
  if (!wrap) return;

  if (!history || history.length === 0) {
    if (window.AaronShadcnCharts && typeof window.AaronShadcnCharts.unmountChart === "function") {
      window.AaronShadcnCharts.unmountChart(wrap);
    }
    wrap.innerHTML = `<div style="display:flex; align-items:center; justify-content:center; height:100%; color:var(--text-secondary); font-size:12px;">Sin registros de sueño en el periodo seleccionado.</div>`;
    return;
  }

  if (window.AaronShadcnCharts && typeof window.AaronShadcnCharts.renderWellnessSleepChart === "function") {
    window.AaronShadcnCharts.renderWellnessSleepChart(wrap, history);
    return;
  }

  const W = 620, H = 180, padL = 36, padR = 36, padT = 18, padB = 26;
  const plotW = W - padL - padR, plotH = H - padT - padB;
  const N = history.length;
  const barW = Math.max(6, Math.min(26, Math.floor(plotW / N) - 4));
  const slotW = plotW / N;

  const maxHours = 10;
  function yH(h) { return padT + plotH - (Math.min(maxHours, Math.max(0, h)) / maxHours) * plotH; }
  function yScore(s) { return padT + plotH - (Math.min(100, Math.max(0, s)) / 100) * plotH; }

  let barsHtml = "";
  let scorePoints = [];

  history.forEach((d, i) => {
    const cx = padL + i * slotW + slotW / 2;
    const durH = d.sleep_total_sec ? Number(d.sleep_total_sec) / 3600 : null;
    const isComplete = d.day_status === "complete";

    if (durH != null && durH > 0) {
      const topY = yH(durH);
      const bHeight = Math.max(2, padT + plotH - topY);
      const x = cx - barW / 2;
      const fill = isComplete ? "var(--accent-orange)" : "rgba(238, 90, 43, 0.35)";
      const stroke = isComplete ? "none" : "var(--accent-orange)";
      const strokeDash = isComplete ? "none" : "2,2";

      barsHtml += `
        <rect class="wellness-chart-bar" x="${x.toFixed(1)}" y="${topY.toFixed(1)}" width="${barW}" height="${bHeight.toFixed(1)}"
              rx="3" fill="${fill}" stroke="${stroke}" stroke-dasharray="${strokeDash}" stroke-width="1.2"
              data-date="${d.date}" data-hours="${durH.toFixed(2)}" data-score="${d.sleep_score ?? ''}"
              data-status="${isComplete ? 'Completo' : 'Incompleto / En curso'}" style="cursor:pointer; transition:opacity 0.15s ease;">
        </rect>
      `;
    }

    if (d.sleep_score != null && Number(d.sleep_score) > 0) {
      scorePoints.push({ x: cx, y: yScore(Number(d.sleep_score)), score: Number(d.sleep_score), date: d.date });
    }
  });

  // Línea de Score
  let scoreLinePath = "";
  let scoreDotsHtml = "";
  if (scorePoints.length >= 2) {
    scoreLinePath = "M " + scorePoints.map(p => `${p.x.toFixed(1)} ${p.y.toFixed(1)}`).join(" L ");
  }
  scorePoints.forEach(p => {
    scoreDotsHtml += `<circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="3" fill="#00AEEF" stroke="#FFFFFF" stroke-width="1.2"></circle>`;
  });

  // Ejes X etiquetas
  let xLabelsHtml = "";
  const step = Math.max(1, Math.floor(N / 7));
  for (let i = 0; i < N; i += step) {
    const d = history[i];
    const cx = padL + i * slotW + slotW / 2;
    const dayLabel = d.date ? d.date.slice(8, 10) + "/" + d.date.slice(5, 7) : "";
    xLabelsHtml += `<text x="${cx.toFixed(1)}" y="${H - 6}" font-size="9" fill="var(--text-muted)" text-anchor="middle" font-family="var(--font-mono)">${dayLabel}</text>`;
  }

  wrap.innerHTML = `
    <svg viewBox="0 0 ${W} ${H}" style="width:100%; height:100%; overflow:visible;">
      <!-- Grid horizontal -->
      <line x1="${padL}" y1="${yH(7)}" x2="${W - padR}" y2="${yH(7)}" stroke="var(--border-default)" stroke-dasharray="3,3" stroke-width="1"/>
      <text x="${padL - 4}" y="${yH(7) + 3}" font-size="9" fill="var(--text-muted)" text-anchor="end" font-family="var(--font-mono)">7h</text>
      
      <line x1="${padL}" y1="${yH(8)}" x2="${W - padR}" y2="${yH(8)}" stroke="var(--border-default)" stroke-dasharray="3,3" stroke-width="1"/>
      <text x="${padL - 4}" y="${yH(8) + 3}" font-size="9" fill="var(--text-muted)" text-anchor="end" font-family="var(--font-mono)">8h</text>

      <!-- Eje derecho score -->
      <text x="${W - padR + 6}" y="${yScore(80) + 3}" font-size="9" fill="#00AEEF" text-anchor="start" font-family="var(--font-mono)">80</text>

      <!-- Barras de sueño -->
      ${barsHtml}

      <!-- Línea y puntos de Score -->
      ${scoreLinePath ? `<path d="${scoreLinePath}" fill="none" stroke="#00AEEF" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>` : ""}
      ${scoreDotsHtml}

      <!-- Eje X -->
      ${xLabelsHtml}
    </svg>
  `;

  // Attach tooltips
  if (tip) {
    wrap.querySelectorAll(".wellness-chart-bar").forEach(el => {
      el.addEventListener("mouseenter", (e) => {
        const dt = el.dataset.date;
        const hrs = Number(el.dataset.hours || 0);
        const sc = el.dataset.score;
        const st = el.dataset.status;
        const h = Math.floor(hrs);
        const m = Math.round((hrs - h) * 60);

        tip.innerHTML = `
          <div style="font-weight:700; font-size:11px; margin-bottom:2px;">${dt} (${st})</div>
          <div style="color:var(--accent-orange); font-weight:600;">Sueño: ${h}h ${m}m</div>
          ${sc ? `<div style="color:#00AEEF; font-size:11px;">Score: ${sc}/100</div>` : ""}
        `;
        tip.style.display = "block";
        const rect = wrap.getBoundingClientRect();
        tip.style.left = `${e.clientX - rect.left + 10}px`;
        tip.style.top = `${e.clientY - rect.top - 20}px`;
      });
      el.addEventListener("mousemove", (e) => {
        const rect = wrap.getBoundingClientRect();
        tip.style.left = `${e.clientX - rect.left + 10}px`;
        tip.style.top = `${e.clientY - rect.top - 20}px`;
      });
      el.addEventListener("mouseleave", () => {
        tip.style.display = "none";
      });
    });
  }
}

/**
 * Gráfico SVG de pasos diarios con línea de objetivo.
 */
function renderWellnessStepsChart(history) {
  const wrap = document.getElementById("wellness-steps-chart-svg");
  const tip = document.getElementById("wellness-steps-tooltip");
  if (!wrap) return;

  if (!history || history.length === 0) {
    if (window.AaronShadcnCharts && typeof window.AaronShadcnCharts.unmountChart === "function") {
      window.AaronShadcnCharts.unmountChart(wrap);
    }
    wrap.innerHTML = `<div style="display:flex; align-items:center; justify-content:center; height:100%; color:var(--text-secondary); font-size:12px;">Sin registros de pasos en el periodo seleccionado.</div>`;
    return;
  }

  if (window.AaronShadcnCharts && typeof window.AaronShadcnCharts.renderWellnessStepsChart === "function") {
    window.AaronShadcnCharts.renderWellnessStepsChart(wrap, history);
    return;
  }

  const W = 620, H = 180, padL = 40, padR = 20, padT = 18, padB = 26;
  const plotW = W - padL - padR, plotH = H - padT - padB;
  const N = history.length;
  const barW = Math.max(6, Math.min(26, Math.floor(plotW / N) - 4));
  const slotW = plotW / N;

  const maxSteps = Math.max(12000, ...history.map(d => Number(d.steps || 0) * 1.15));
  function yS(s) { return padT + plotH - (Math.min(maxSteps, Math.max(0, s)) / maxSteps) * plotH; }

  let barsHtml = "";
  const avgGoal = Math.round(history.reduce((acc, d) => acc + (d.step_goal || 10000), 0) / N);
  const goalY = yS(avgGoal);

  history.forEach((d, i) => {
    const cx = padL + i * slotW + slotW / 2;
    const steps = d.steps != null ? Number(d.steps) : null;
    const goal = d.step_goal || 10000;
    const isComplete = d.day_status === "complete";

    if (steps != null && steps > 0) {
      const topY = yS(steps);
      const bHeight = Math.max(2, padT + plotH - topY);
      const x = cx - barW / 2;
      const metGoal = steps >= goal;
      const fill = metGoal ? "#15803D" : "var(--accent-orange)";
      const opacity = isComplete ? "1" : "0.55";

      barsHtml += `
        <rect class="wellness-step-bar" x="${x.toFixed(1)}" y="${topY.toFixed(1)}" width="${barW}" height="${bHeight.toFixed(1)}"
              rx="3" fill="${fill}" opacity="${opacity}"
              data-date="${d.date}" data-steps="${steps}" data-goal="${goal}"
              data-dist="${d.steps_distance_m ? (d.steps_distance_m / 1000).toFixed(1) : ''}"
              data-floors="${d.floors_climbed ? Math.round(d.floors_climbed) : ''}"
              data-status="${isComplete ? 'Completo' : 'Incompleto / En curso'}" style="cursor:pointer; transition:opacity 0.15s ease;">
        </rect>
      `;
    }
  });

  // Ejes X etiquetas
  let xLabelsHtml = "";
  const step = Math.max(1, Math.floor(N / 7));
  for (let i = 0; i < N; i += step) {
    const d = history[i];
    const cx = padL + i * slotW + slotW / 2;
    const dayLabel = d.date ? d.date.slice(8, 10) + "/" + d.date.slice(5, 7) : "";
    xLabelsHtml += `<text x="${cx.toFixed(1)}" y="${H - 6}" font-size="9" fill="var(--text-muted)" text-anchor="middle" font-family="var(--font-mono)">${dayLabel}</text>`;
  }

  wrap.innerHTML = `
    <svg viewBox="0 0 ${W} ${H}" style="width:100%; height:100%; overflow:visible;">
      <!-- Línea de Objetivo -->
      <line x1="${padL}" y1="${goalY}" x2="${W - padR}" y2="${goalY}" stroke="var(--text-secondary)" stroke-dasharray="4,4" stroke-width="1.4"/>
      <text x="${padL - 4}" y="${goalY + 3}" font-size="9" fill="var(--text-secondary)" text-anchor="end" font-family="var(--font-mono)">${(avgGoal / 1000).toFixed(0)}k</text>

      <!-- Barras de pasos -->
      ${barsHtml}

      <!-- Eje X -->
      ${xLabelsHtml}
    </svg>
  `;

  // Attach tooltips
  if (tip) {
    wrap.querySelectorAll(".wellness-step-bar").forEach(el => {
      el.addEventListener("mouseenter", (e) => {
        const dt = el.dataset.date;
        const st = Number(el.dataset.steps || 0);
        const gl = Number(el.dataset.goal || 10000);
        const km = el.dataset.dist;
        const fl = el.dataset.floors;
        const stat = el.dataset.status;
        const pct = Math.round((st / gl) * 100);

        tip.innerHTML = `
          <div style="font-weight:700; font-size:11px; margin-bottom:2px;">${dt} (${stat})</div>
          <div style="color:${st >= gl ? '#15803D' : 'var(--accent-orange)'}; font-weight:700;">Pasos: ${st.toLocaleString('es-ES')} (${pct}%)</div>
          ${km ? `<div style="font-size:11px; color:var(--text-secondary);">Distancia: ${km} km</div>` : ""}
          ${fl ? `<div style="font-size:11px; color:var(--text-secondary);">Pisos: ${fl}</div>` : ""}
        `;
        tip.style.display = "block";
        const rect = wrap.getBoundingClientRect();
        tip.style.left = `${e.clientX - rect.left + 10}px`;
        tip.style.top = `${e.clientY - rect.top - 20}px`;
      });
      el.addEventListener("mousemove", (e) => {
        const rect = wrap.getBoundingClientRect();
        tip.style.left = `${e.clientX - rect.left + 10}px`;
        tip.style.top = `${e.clientY - rect.top - 20}px`;
      });
      el.addEventListener("mouseleave", () => {
        tip.style.display = "none";
      });
    });
  }
}

/**
 * Gráfico SVG de recuperación: HRV nocturna vs Banda normal personal de 28 días.
 */
function renderWellnessRecoveryChart(history, baselines) {
  const wrap = document.getElementById("wellness-recovery-chart-svg");
  const tip = document.getElementById("wellness-recovery-tooltip");
  if (!wrap) return;

  if (!history || history.length === 0) {
    if (window.AaronShadcnCharts && typeof window.AaronShadcnCharts.unmountChart === "function") {
      window.AaronShadcnCharts.unmountChart(wrap);
    }
    wrap.innerHTML = `<div style="display:flex; align-items:center; justify-content:center; height:100%; color:var(--text-secondary); font-size:12px;">Sin registros de HRV en el periodo seleccionado.</div>`;
    return;
  }

  if (window.AaronShadcnCharts && typeof window.AaronShadcnCharts.renderWellnessRecoveryChart === "function") {
    window.AaronShadcnCharts.renderWellnessRecoveryChart(wrap, history, baselines);
    return;
  }

  const W = 620, H = 180, padL = 40, padR = 20, padT = 18, padB = 26;
  const plotW = W - padL - padR, plotH = H - padT - padB;
  const N = history.length;
  const slotW = plotW / N;

  const validHrvs = history.map(d => Number(d.hrv_last_night)).filter(v => !isNaN(v) && v > 0);
  const baseVal = baselines.recovery?.hrv_baseline_28d;
  const stdVal = baselines.recovery?.hrv_std_28d || 4;

  const minHrv = Math.max(20, Math.min(...(validHrvs.length ? validHrvs : [40]), baseVal ? baseVal - stdVal * 1.8 : 40) - 6);
  const maxHrv = Math.max(...(validHrvs.length ? validHrvs : [70]), baseVal ? baseVal + stdVal * 1.8 : 70) + 6;

  function yHrv(v) { return padT + plotH - ((Math.min(maxHrv, Math.max(minHrv, v)) - minHrv) / (maxHrv - minHrv)) * plotH; }

  // Banda de normalidad (±0.75 SD)
  let bandHtml = "";
  if (baseVal != null) {
    const bandTop = yHrv(baseVal + stdVal * 0.75);
    const bandBottom = yHrv(baseVal - stdVal * 0.75);
    const bandH = Math.max(4, bandBottom - bandTop);
    const baseLineY = yHrv(baseVal);

    bandHtml = `
      <rect x="${padL}" y="${bandTop.toFixed(1)}" width="${plotW}" height="${bandH.toFixed(1)}"
            fill="rgba(238, 90, 43, 0.12)" stroke="rgba(238, 90, 43, 0.3)" stroke-width="1"/>
      <line x1="${padL}" y1="${baseLineY.toFixed(1)}" x2="${W - padR}" y2="${baseLineY.toFixed(1)}"
            stroke="var(--accent-orange)" stroke-dasharray="3,3" stroke-width="1.2" opacity="0.8"/>
      <text x="${padL - 4}" y="${baseLineY.toFixed(1) + 3}" font-size="9" fill="var(--accent-orange)" text-anchor="end" font-family="var(--font-mono)">${Math.round(baseVal)}</text>
    `;
  }

  // Puntos y línea HRV
  const pts = [];
  history.forEach((d, i) => {
    const cx = padL + i * slotW + slotW / 2;
    const v = d.hrv_last_night != null ? Number(d.hrv_last_night) : null;
    if (v != null && v > 0) {
      pts.push({ x: cx, y: yHrv(v), val: v, date: d.date, rhr: d.resting_hr, stress: d.stress_avg });
    }
  });

  let hrvLinePath = "";
  let hrvDotsHtml = "";
  if (pts.length >= 2) {
    hrvLinePath = "M " + pts.map(p => `${p.x.toFixed(1)} ${p.y.toFixed(1)}`).join(" L ");
  }

  pts.forEach(p => {
    let dotColor = "var(--accent-orange)";
    if (baseVal != null) {
      const topBand = baseVal + stdVal * 0.75;
      const btmBand = baseVal - stdVal * 0.75;
      if (p.val < btmBand || p.val > topBand) dotColor = "#BA1A1A";
    }
    hrvDotsHtml += `
      <circle class="wellness-hrv-dot" cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="4" fill="${dotColor}" stroke="#FFFFFF" stroke-width="1.5"
              data-date="${p.date}" data-hrv="${p.val}" data-rhr="${p.rhr || ''}" data-stress="${p.stress || ''}"
              style="cursor:pointer; transition:transform 0.15s ease;">
      </circle>
    `;
  });

  // Ejes X etiquetas
  let xLabelsHtml = "";
  const step = Math.max(1, Math.floor(N / 7));
  for (let i = 0; i < N; i += step) {
    const d = history[i];
    const cx = padL + i * slotW + slotW / 2;
    const dayLabel = d.date ? d.date.slice(8, 10) + "/" + d.date.slice(5, 7) : "";
    xLabelsHtml += `<text x="${cx.toFixed(1)}" y="${H - 6}" font-size="9" fill="var(--text-muted)" text-anchor="middle" font-family="var(--font-mono)">${dayLabel}</text>`;
  }

  wrap.innerHTML = `
    <svg viewBox="0 0 ${W} ${H}" style="width:100%; height:100%; overflow:visible;">
      <!-- Banda basal de 28 días -->
      ${bandHtml}

      <!-- Línea HRV -->
      ${hrvLinePath ? `<path d="${hrvLinePath}" fill="none" stroke="var(--accent-orange)" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>` : ""}
      
      <!-- Puntos HRV -->
      ${hrvDotsHtml}

      <!-- Eje X -->
      ${xLabelsHtml}
    </svg>
  `;

  // Attach tooltips
  if (tip) {
    wrap.querySelectorAll(".wellness-hrv-dot").forEach(el => {
      el.addEventListener("mouseenter", (e) => {
        const dt = el.dataset.date;
        const hrv = el.dataset.hrv;
        const rhr = el.dataset.rhr;
        const str = el.dataset.stress;

        tip.innerHTML = `
          <div style="font-weight:700; font-size:11px; margin-bottom:2px;">${dt}</div>
          <div style="color:var(--accent-orange); font-weight:700;">HRV nocturna: ${hrv} ms</div>
          ${rhr ? `<div style="font-size:11px; color:var(--text-secondary);">FC Reposo: ${rhr} ppm</div>` : ""}
          ${str ? `<div style="font-size:11px; color:var(--text-secondary);">Estrés medio: ${str}/100</div>` : ""}
        `;
        tip.style.display = "block";
        const rect = wrap.getBoundingClientRect();
        tip.style.left = `${e.clientX - rect.left + 10}px`;
        tip.style.top = `${e.clientY - rect.top - 20}px`;
      });
      el.addEventListener("mousemove", (e) => {
        const rect = wrap.getBoundingClientRect();
        tip.style.left = `${e.clientX - rect.left + 10}px`;
        tip.style.top = `${e.clientY - rect.top - 20}px`;
      });
      el.addEventListener("mouseleave", () => {
        tip.style.display = "none";
      });
    });
  }
}

/**
 * Carga o actualiza la interpretación de Gemini para Bienestar y Recuperación.
 */
async function loadWellnessAnalysisAndAI(force = false) {
  const contentEl = document.getElementById("wellness-ai-content");
  const refreshBtn = document.getElementById("wellness-ai-refresh-btn");
  if (!contentEl) return;

  if (refreshBtn) {
    refreshBtn.disabled = true;
    refreshBtn.textContent = "Analizando...";
  }

  try {
    const res = await aaronfitAuthFetch(`/api/wellness/readiness?include_ai=true${force ? '&sync=true' : ''}`);
    if (!res.ok) throw new Error("Error en lectura IA");
    const data = await res.json();
    const interp = data.readiness?.ai_interpretation || data.ai_interpretation;

    if (interp) {
      const p1 = interp.impacto_entrenamiento || interp.correlacion_sueno_hrv || "";
      const p2 = interp.recomendacion_movilidad || interp.resumen || "";
      const p3 = interp.aviso_fisiologico ? `<strong>Nota técnica:</strong> ${_escHtml(interp.aviso_fisiologico)}` : "";

      contentEl.innerHTML = `
        <div style="display:flex; flex-direction:column; gap:8px;">
          ${p1 ? `<p style="margin:0; font-size:0.86rem; line-height:1.5;">${_escHtml(p1)}</p>` : ""}
          ${p2 ? `<p style="margin:0; font-size:0.86rem; line-height:1.5;">${_escHtml(p2)}</p>` : ""}
          ${p3 ? `<p style="margin:0; font-size:0.80rem; opacity:0.8; line-height:1.4;">${p3}</p>` : ""}
        </div>
      `;
    } else {
      contentEl.innerHTML = `
        <p class="stride-ai-summary">
          Basado en tu telemetría reciente de Garmin Connect, tu recuperación autónoma y tu volumen de actividad se encuentran en equilibrio fisiológico.
          Prioriza regularidad en el descanso nocturno para sostener la progresión ascendente de tus entrenamientos.
        </p>
      `;
    }
  } catch (err) {
    console.error("[Wellness] Error loading AI analysis:", err);
    contentEl.innerHTML = `
      <p class="stride-ai-summary" style="opacity:0.8;">
        Telemetría fisiológica registrada correctamente. Tus métricas basales de sueño y HRV se monitorizan para evaluar la asimilación del entrenamiento.
      </p>
    `;
  } finally {
    if (refreshBtn) {
      refreshBtn.disabled = false;
      refreshBtn.textContent = "Actualizar";
    }
  }
}

let _flyoverScriptsPromise = null;
function _loadScriptOnce(src) {
  return new Promise((resolve, reject) => {
    if (document.querySelector(`script[src="${src}"]`)) {
      resolve();
      return;
    }
    const s = document.createElement("script");
    s.src = src;
    s.async = true;
    s.onload = () => resolve();
    s.onerror = () => reject(new Error(`Error cargando ${src}`));
    document.head.appendChild(s);
  });
}

async function launchActivityFlyover3D() {
  if (!_currentDetailActivity || !_currentDetailActivity.polyline || _currentDetailActivity.polyline.length < 2) {
    showSuccessBanner("⚠️ Esta actividad no dispone de trazado GPS.");
    return;
  }
  const btn = document.getElementById("btn-play-flyover-3d");
  if (btn) {
    btn.disabled = true;
    btn.querySelector("span").textContent = "Cargando 3D...";
  }
  try {
    if (!_flyoverScriptsPromise) {
      _flyoverScriptsPromise = _loadScriptOnce("/flyover-engine.js?v=135")
        .then(() => _loadScriptOnce("/flyover-3d.js?v=135"));
    }
    await _flyoverScriptsPromise;
    if (window.AaronFlyover3D) {
      await window.AaronFlyover3D.openFlyover3D(_currentDetailActivity);
    }
  } catch (err) {
    console.error("[Flyover 3D] Launch error:", err);
    _flyoverScriptsPromise = null;
    showSuccessBanner("⚠️ No se pudo iniciar el modo Flyover 3D.");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.querySelector("span").textContent = "REPRODUCIR FLYOVER 3D";
    }
  }
}

/* ==========================================================================
   AARONFIT 2.0 — FASE 5: INTERFAZ GEMINI COACH V1 (SOLO LECTURA DE MEMORIA)
   ========================================================================== */

let _coachV1RenderedOnce = false;
let _coachV1InFlight = false;
let _coachAskInFlight = false;
let _coachLastContext = null;

function _formatCoachSourceMeta(sourceMode) {
  const sm = String(sourceMode || "").trim();
  if (sm === "gemini_live") {
    return { label: "Gemini Live", cls: "is-gemini" };
  }
  if (sm === "deterministic_preview") {
    return { label: "Preview Determinista", cls: "is-preview" };
  }
  return { label: "Motor Determinista", cls: "is-deterministic" };
}

function _renderCoachMemorySection(mem) {
  if (!mem) {
    return `
      <details class="coach-details">
        <summary>Memoria deportiva (solo lectura) <span>Sin registros</span></summary>
        <div class="coach-details-body">
          <p class="stride-ai-summary" style="opacity:0.8;">Sin memoria deportiva persistida todavía. El entrenador utiliza exclusivamente tus datos actuales de Garmin y AaronFit Engine.</p>
        </div>
      </details>
    `;
  }
  const confirmed = mem.datos_confirmados_usuario || {};
  const prefs = confirmed.preferencias_y_disponibilidad || {};
  const goals = Array.isArray(confirmed.objetivos_vigentes) ? confirmed.objetivos_vigentes : [];
  const prevRecs = Array.isArray(mem.recomendaciones_previas_coach) ? mem.recomendaciones_previas_coach : [];
  const hyps = Array.isArray(mem.hipotesis_pendientes) ? mem.hipotesis_pendientes : [];

  const prefEntries = Object.entries(prefs).map(([k, v]) => `${_escHtml(k)}: ${_escHtml(typeof v === "object" ? JSON.stringify(v) : String(v))}`);
  return `
    <details class="coach-details">
      <summary>Memoria deportiva (solo lectura) <span>v${Number(mem.memory_version || 0)}</span></summary>
      <div class="coach-details-body">
        <div class="coach-meta-grid">
          <div class="coach-meta-cell">
            <span>Hechos confirmados</span>
            ${prefEntries.length ? prefEntries.join("<br>") : "Sin preferencias registradas"}
          </div>
          <div class="coach-meta-cell">
            <span>Objetivos vigentes</span>
            ${goals.length ? goals.map(g => `${_escHtml(g.nombre)} (${_escHtml(g.fecha)})`).join("<br>") : "Ningún objetivo vigente"}
          </div>
        </div>
        ${prevRecs.length ? `
          <div>
            <div class="stride-ai-section-title">Recomendaciones previas (no son hechos)</div>
            <ul class="stride-ai-list">
              ${prevRecs.slice(0, 3).map(r => `<li>[${_escHtml(r.fecha || "")}] ${_escHtml(r.titulo || "")} · <em>${_escHtml(r.origen || r.source_mode || "")}</em> (${r.vigente ? "vigente" : "histórica"})</li>`).join("")}
            </ul>
          </div>
        ` : ""}
        ${hyps.length ? `
          <div>
            <div class="stride-ai-section-title">Hipótesis pendientes de confirmar</div>
            <ul class="stride-ai-list">
              ${hyps.slice(0, 3).map(h => `<li>${_escHtml(typeof h === "string" ? h : (h.texto || h.hipotesis || JSON.stringify(h)))}</li>`).join("")}
            </ul>
          </div>
        ` : ""}
      </div>
    </details>
  `;
}

function renderGeminiCoachBriefing(coachResp, contextResp) {
  const container = document.getElementById("coach-v1-briefing");
  const badge = document.getElementById("coach-source-badge");
  const legacyBody = document.getElementById("summit-ai-body");
  if (!container) return;

  if (!coachResp) {
    container.innerHTML = `<p class="stride-ai-summary">No se pudo cargar Gemini Coach v1.</p>`;
    return;
  }

  _coachV1RenderedOnce = true;
  if (legacyBody) legacyBody.style.display = "none";

  const srcMeta = _formatCoachSourceMeta(coachResp.source_mode);
  if (badge) {
    badge.className = `coach-source-pill ${srcMeta.cls}`;
    badge.textContent = coachResp.cache_hit ? `${srcMeta.label} · Caché` : srcMeta.label;
  }

  const obs = Array.isArray(coachResp.observaciones) ? coachResp.observaciones : [];
  const evs = Array.isArray(coachResp.evidencias) ? coachResp.evidencias : [];
  const lims = Array.isArray(coachResp.limitaciones) ? coachResp.limitaciones : [];
  const rec = coachResp.recomendacion_siguiente_entrenamiento || {};
  const conf = coachResp.confianza || {};

  const load = (contextResp && contextResp.carga_y_recuperacion) || {};
  const eff = (contextResp && contextResp.eficiencia_aerobica) || {};
  const well = (contextResp && contextResp.sueno_y_bienestar) || null;
  const refDate = (contextResp && contextResp.reference_date) || "";

  const loadSummary = (load.disponible && load.ctl !== null && load.ctl !== undefined)
    ? `CTL ${load.ctl} · ATL ${load.atl} · TSB ${load.tsb} (${load.sample_quality || "ok"})`
    : `No disponible (${load.sample_quality || "insufficient"})`;

  const effSummary = (eff.status === "ok" && eff.comparable)
    ? `${eff.ef_change_pct >= 0 ? "+" : ""}${eff.ef_change_pct}% EF`
    : (eff.status === "ok" ? "Inconclusa (FC no comparable)" : "Muestra insuficiente");

  const wellSummary = well
    ? `Sueño ${well.sleep_hours !== null && well.sleep_hours !== undefined ? well.sleep_hours + "h" : "null"} · RHR ${well.resting_hr ?? "null"} · HRV ${well.hrv_ms ?? "null"}`
    : "Sin datos de bienestar";

  container.innerHTML = `
    <div class="stride-ai-section">
      <div class="stride-ai-section-title">Resumen del entrenador</div>
      <p class="stride-ai-summary">${_escHtml(coachResp.interpretacion || "")}</p>
      ${obs.length ? `<ul class="stride-ai-list">${obs.map(o => `<li>${_escHtml(o)}</li>`).join("")}</ul>` : ""}
    </div>

    <div class="coach-rec-box">
      <div class="coach-rec-head">
        <span class="coach-rec-title">${_escHtml(rec.titulo || "Recomendación")}</span>
        <span class="coach-rec-chip">${_escHtml(rec.disciplina || "Carrera")}${rec.duracion_min ? ` · ${Number(rec.duracion_min)} min` : ""}</span>
      </div>
      <div class="body-xs" style="color:#FFB088;"><strong>Intensidad:</strong> ${_escHtml(rec.intensidad_objetivo || "Según esfuerzo percibido")}</div>
      <div class="body-xs" style="color:rgba(255,255,255,0.85); line-height:1.45;">${_escHtml(rec.justificacion || "")}</div>
    </div>

    <details class="coach-details">
      <summary>Evidencias y métricas <span>${evs.length} puntos</span></summary>
      <div class="coach-details-body">
        <div class="coach-meta-grid">
          <div class="coach-meta-cell"><span>Carga (AaronFit Engine)</span>${_escHtml(loadSummary)}</div>
          <div class="coach-meta-cell"><span>Eficiencia aeróbica</span>${_escHtml(effSummary)}</div>
          <div class="coach-meta-cell"><span>Sueño y bienestar</span>${_escHtml(wellSummary)}</div>
          <div class="coach-meta-cell"><span>Fecha referencia</span>${_escHtml(refDate || "Hoy")}</div>
        </div>
        ${evs.length ? `<ul class="stride-ai-list">${evs.map(e => `<li>${_escHtml(e)}</li>`).join("")}</ul>` : `<p class="body-xs" style="color:rgba(255,255,255,0.7);">Sin evidencias adicionales.</p>`}
      </div>
    </details>

    <details class="coach-details">
      <summary>Confianza y limitaciones <span>${_escHtml((conf.nivel || "media").toUpperCase())}</span></summary>
      <div class="coach-details-body">
        <p class="body-xs" style="color:#E5E7EB;"><strong>Confianza ${_escHtml(conf.nivel || "media")}:</strong> ${_escHtml(conf.motivo || "")}</p>
        <p class="body-xs" style="color:rgba(255,255,255,0.65);"><strong>Origen:</strong> ${_escHtml(srcMeta.label)} (<code>${_escHtml(coachResp.source_mode || "")}</code>)${coachResp.cache_hit ? " · Servido desde caché" : ""}</p>
        ${lims.length ? `<ul class="stride-ai-list">${lims.map(l => `<li>${_escHtml(l)}</li>`).join("")}</ul>` : ""}
      </div>
    </details>

    ${_renderCoachMemorySection(contextResp ? contextResp.memoria_deportiva : null)}
  `;
}

async function loadGeminiCoachV1(forceRefresh = false) {
  if (_coachV1InFlight) return;
  const container = document.getElementById("coach-v1-briefing");
  const badge = document.getElementById("coach-source-badge");
  const refreshBtn = document.getElementById("summit-ai-refresh-btn");
  if (!container) return;

  _coachV1InFlight = true;
  if (refreshBtn && forceRefresh) {
    refreshBtn.disabled = true;
    refreshBtn.textContent = "Actualizando...";
  }
  try {
    const _authFetch = (typeof aaronfitAuthFetch === "function") ? aaronfitAuthFetch : fetch;
    const briefingUrl = forceRefresh ? "/api/coach/briefing?refresh=1" : "/api/coach/briefing";
    const [briefRes, ctxRes] = await Promise.all([
      _authFetch(briefingUrl).catch(() => null),
      _authFetch("/api/coach/context").catch(() => null),
    ]);

    if (briefRes && briefRes.status === 401) {
      const errBody = await briefRes.json().catch(() => ({}));
      const detail = String(errBody.detail || "").toLowerCase();
      if (!detail || detail.includes("garmin")) {
        if (badge) {
          badge.className = "coach-source-pill is-preview";
          badge.textContent = "Garmin no vinculado";
        }
        container.innerHTML = `<p class="stride-ai-summary">Conecta Garmin Connect en Perfil para activar Gemini Coach v1.</p>`;
      }
      return;
    }

    if (!briefRes || !briefRes.ok) {
      if (badge) {
        badge.className = "coach-source-pill is-deterministic";
        badge.textContent = "Error de conexión";
      }
      container.innerHTML = `<p class="stride-ai-summary">No se pudo obtener la lectura de Gemini Coach. Puedes reintentar con «Actualizar».</p>`;
      return;
    }

    const briefJson = await briefRes.json();
    const ctxJson = (ctxRes && ctxRes.ok) ? await ctxRes.json() : null;
    _coachLastContext = ctxJson ? ctxJson.context : _coachLastContext;
    renderGeminiCoachBriefing(briefJson.coach, _coachLastContext);
  } catch (err) {
    console.warn("loadGeminiCoachV1 error:", err);
    container.innerHTML = `<p class="stride-ai-summary">Error de red al cargar Gemini Coach v1.</p>`;
  } finally {
    _coachV1InFlight = false;
    if (refreshBtn) {
      refreshBtn.disabled = false;
      refreshBtn.textContent = "Actualizar";
    }
  }
}

function refreshGeminiCoachPanel() {
  loadGeminiCoachV1(true);
  loadAnalyticsOverviewAndAI(true);
}

async function submitGeminiCoachQuestion(event) {
  if (event && event.preventDefault) event.preventDefault();
  if (_coachAskInFlight) return;
  const input = document.getElementById("coach-ask-input");
  const submitBtn = document.getElementById("coach-ask-submit");
  const resultBox = document.getElementById("coach-ask-result");
  if (!input || !resultBox) return;

  const question = (input.value || "").trim();
  if (!question) {
    resultBox.style.display = "flex";
    resultBox.innerHTML = `<p class="body-xs" style="color:#FCD34D;">Escribe una pregunta deportiva concreta para consultarla con tu historial.</p>`;
    return;
  }

  _coachAskInFlight = true;
  if (submitBtn) {
    submitBtn.disabled = true;
    submitBtn.textContent = "Pensando...";
  }
  resultBox.style.display = "flex";
  resultBox.innerHTML = `<p class="body-xs" style="color:rgba(255,255,255,0.8);">Consultando a Gemini Coach con tu contexto real...</p>`;

  try {
    const _authFetch = (typeof aaronfitAuthFetch === "function") ? aaronfitAuthFetch : fetch;
    const res = await _authFetch("/api/coach/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question, refresh: false }),
    });
    if (!res.ok) {
      const errData = await res.json().catch(() => ({}));
      resultBox.innerHTML = `<p class="body-xs" style="color:#FCA5A5;">${_escHtml(errData.detail || "No se pudo procesar la consulta en este momento.")}</p>`;
      return;
    }
    const data = await res.json();
    const coach = data.coach || {};
    const srcMeta = _formatCoachSourceMeta(coach.source_mode);
    const evs = Array.isArray(coach.evidencias) ? coach.evidencias : [];
    const rec = coach.recomendacion_siguiente_entrenamiento || {};
    const conf = coach.confianza || {};
    resultBox.innerHTML = `
      <div class="coach-rec-head">
        <strong class="body-xs" style="color:#FFFFFF;">“${_escHtml(question)}”</strong>
        <span class="coach-source-pill ${srcMeta.cls}">${_escHtml(srcMeta.label)}${coach.cache_hit ? " · Caché" : ""}</span>
      </div>
      <p class="stride-ai-summary">${_escHtml(coach.interpretacion || "")}</p>
      ${rec.titulo ? `<div class="body-xs" style="color:#FFB088;"><strong>Sugerencia:</strong> ${_escHtml(rec.titulo)} — ${_escHtml(rec.intensidad_objetivo || "")}</div>` : ""}
      ${evs.length ? `<details class="coach-details"><summary>Evidencias de la respuesta <span>${evs.length}</span></summary><div class="coach-details-body"><ul class="stride-ai-list">${evs.map(e => `<li>${_escHtml(e)}</li>`).join("")}</ul></div></details>` : ""}
      <div class="body-xs" style="color:rgba(255,255,255,0.65);">Confianza ${_escHtml(conf.nivel || "media")}: ${_escHtml(conf.motivo || "")}</div>
    `;
  } catch (e) {
    resultBox.innerHTML = `<p class="body-xs" style="color:#FCA5A5;">Error de conexión al consultar a Gemini Coach.</p>`;
  } finally {
    _coachAskInFlight = false;
    if (submitBtn) {
      submitBtn.disabled = false;
      submitBtn.textContent = "Preguntar";
    }
  }
}

// ============================================================
// ADAPTIVE COACH UI (Subfase 6.6.3B)
// ============================================================
var _adaptiveCoachState = {
  loading: false,
  evaluating: false,
  acting: false,
  activeData: null,
  contextData: null,
  briefingData: null,
  lastExplanation: null,
  lastEvaluatedRecommendation: null,
  lastServiceStatus: null,
  lastSourceMode: null,
  confirmApplyOpen: false,
  rejectBoxOpen: false,
};

var _ADAPTIVE_STATUS_LABELS = {
  proposed: "Propuesta",
  accepted: "Aceptada",
  rejected: "Rechazada",
  applied: "Aplicada",
  invalid: "Obsoleta",
  expired: "Expirada",
  failed: "Fallida",
};

var _ADAPTIVE_ACTION_LABELS = {
  HOLD_PLAN: "Mantener plan actual",
  ABSTAIN: "Abstenerse (sin cambios)",
  ABSTAIN_INSUFFICIENT_DATA: "Abstenerse por datos insuficientes",
  REDUCE_VOLUME: "Reducir volumen semanal",
  INCREASE_VOLUME: "Incrementar volumen moderadamente",
  REDUCE_INTENSITY: "Reducir intensidad",
  SWAP_HARD_TO_EASY: "Cambiar sesión exigente por suave",
  RECOMMEND_REST: "Recomendar descanso",
};

function _setAdaptiveBanner(kind, message) {
  const errEl = document.getElementById("adaptive-coach-error");
  const okEl = document.getElementById("adaptive-coach-feedback");
  if (errEl) {
    errEl.style.display = (kind === "error" && message) ? "block" : "none";
    errEl.textContent = (kind === "error" && message) ? message : "";
  }
  if (okEl) {
    okEl.style.display = (kind === "ok" && message) ? "block" : "none";
    okEl.textContent = (kind === "ok" && message) ? message : "";
  }
}

function _isAdaptiveAbstention(prop) {
  if (!prop) return true;
  if (prop.applicable === false) return true;
  const action = String(prop.allowed_action || "").toUpperCase();
  return action === "ABSTAIN" || action === "ABSTAIN_INSUFFICIENT_DATA" || action === "HOLD_PLAN";
}

function _formatAdaptiveAction(action) {
  const key = String(action || "").toUpperCase();
  return _ADAPTIVE_ACTION_LABELS[key] || key || "Sin acción";
}

function _formatAdaptiveStatus(status) {
  const key = String(status || "").toLowerCase();
  return _ADAPTIVE_STATUS_LABELS[key] || key || "Desconocido";
}

function _renderAdaptiveDiffRow(diff) {
  const before = (diff && diff.before) || {};
  const after = (diff && diff.after) || {};
  const dayLabel = [diff && diff.dia, diff && diff.fecha].filter(Boolean).join(" · ") || "Sesión";
  const beforeVol = [
    before.duracion_min !== undefined && before.duracion_min !== null ? `${before.duracion_min} min` : null,
    before.distancia_km !== undefined && before.distancia_km !== null ? `${before.distancia_km} km` : null,
  ].filter(Boolean).join(" / ");
  const afterVol = [
    after.duracion_min !== undefined && after.duracion_min !== null ? `${after.duracion_min} min` : null,
    after.distancia_km !== undefined && after.distancia_km !== null ? `${after.distancia_km} km` : null,
  ].filter(Boolean).join(" / ");

  return `
    <div class="adaptive-diff-row">
      <div style="display:flex; justify-content:space-between; gap:8px; flex-wrap:wrap;">
        <strong style="color:#FFFFFF;">${_escHtml(dayLabel)}</strong>
        <span class="body-xs" style="color:#FFB088;">${_escHtml(diff && diff.change_type ? diff.change_type : "ajuste")}</span>
      </div>
      <div class="body-xs tabular-num" style="color:rgba(255,255,255,0.78);">
        <span>Actual:</span> ${_escHtml(before.titulo || "—")}${beforeVol ? ` (${_escHtml(beforeVol)})` : ""}${before.zona_objetivo ? ` · ${_escHtml(before.zona_objetivo)}` : ""}
      </div>
      <div class="body-xs tabular-num" style="color:#86EFAC;">
        <span>Propuesto:</span> ${_escHtml(after.titulo || "—")}${afterVol ? ` (${_escHtml(afterVol)})` : ""}${after.zona_objetivo ? ` · ${_escHtml(after.zona_objetivo)}` : ""}
      </div>
      ${diff && diff.reason ? `<div class="body-xs" style="color:rgba(255,255,255,0.65);">${_escHtml(diff.reason)}</div>` : ""}
    </div>
  `;
}

function renderAdaptiveCoachPanel() {
  const container = document.getElementById("adaptive-coach-body");
  const pill = document.getElementById("adaptive-coach-status-pill");
  if (!container) return;

  const activeData = _adaptiveCoachState.activeData || {};
  const ctx = _adaptiveCoachState.contextData || (typeof _coachLastContext !== "undefined" ? _coachLastContext : null) || {};
  const activeProp = activeData.active_recommendation || null;
  const prop = activeProp || _adaptiveCoachState.lastEvaluatedRecommendation || null;
  const history = Array.isArray(activeData.history) ? activeData.history : [];
  const load = ctx.carga_y_recuperacion || {};
  const well = ctx.sueno_y_bienestar || null;
  const eff = ctx.eficiencia_aerobica || {};

  if (pill) {
    if (!prop) {
      pill.className = "coach-source-pill is-deterministic";
      pill.textContent = "Sin propuesta activa";
    } else if (_isAdaptiveAbstention(prop)) {
      pill.className = "coach-source-pill is-preview";
      pill.textContent = "Abstención / Mantener";
    } else {
      pill.className = "coach-source-pill is-gemini";
      pill.textContent = _formatAdaptiveStatus(prop.status);
    }
  }

  // A. Estado actual
  const dataQuality = load.disponible
    ? `Carga disponible (calidad: ${load.sample_quality || "ok"} · CTL ${load.ctl ?? "--"} · ATL ${load.atl ?? "--"} · TSB ${load.tsb ?? "--"})`
    : `Datos insuficientes (${load.sample_quality || "sin histórico suficiente"})`;
  const effText = (eff.status === "ok" && eff.comparable)
    ? `Eficiencia comparable (${eff.ef_change_pct >= 0 ? "+" : ""}${eff.ef_change_pct}%)`
    : "Eficiencia no concluyente o sin muestra";
  const wellText = well
    ? `Sueño ${well.sleep_hours ?? "null"}h · RHR ${well.resting_hr ?? "null"} · HRV ${well.hrv_ms ?? "null"}`
    : "Sin datos de bienestar recientes";
  const coachStatus = (activeData && activeData.coach_status && typeof activeData.coach_status === "object")
    ? activeData.coach_status
    : {};
  const lastAnalysis = (coachStatus.last_analysis && typeof coachStatus.last_analysis === "object")
    ? coachStatus.last_analysis
    : {};
  const explainability = (coachStatus.explainability && typeof coachStatus.explainability === "object")
    ? coachStatus.explainability
    : {};
  const lastEvalRaw = lastAnalysis.timestamp || (prop ? (prop.updated_at || prop.created_at) : null);
  const lastEvalText = lastEvalRaw
    ? `${lastEvalRaw}${lastAnalysis.trigger_source ? ` (${lastAnalysis.trigger_source})` : ""}`
    : "Pendiente de análisis inicial";
  const nextEvalText = coachStatus.next_evaluation_at || "Tras nueva sincronización o revisión diaria";
  const detectedChanges = Array.isArray(explainability.detected_changes) && explainability.detected_changes.length
    ? explainability.detected_changes
    : (prop && Array.isArray(prop.reasons) ? prop.reasons : []);
  const coherence = (coachStatus.coherence && typeof coachStatus.coherence === "object")
    ? coachStatus.coherence
    : null;
  const evol = (coherence && coherence.latest_vs_previous && typeof coherence.latest_vs_previous === "object")
    ? coherence.latest_vs_previous
    : null;
  const evolText = evol
    ? (evol.changed
        ? `Cambio respecto al análisis anterior: ${_formatAdaptiveAction(evol.previous_action)} → ${_formatAdaptiveAction(evol.latest_action)}`
        : `Estable respecto al análisis anterior (${_formatAdaptiveAction(evol.latest_action)})`)
    : "";

  const blockA = `
    <div class="adaptive-subcard">
      <div class="stride-ai-section-title">A. Estado actual</div>
      <div class="coach-meta-grid tabular-num">
        <div class="coach-meta-cell"><span>Semana analizada</span>${_escHtml(activeData.week_start || "--")}</div>
        <div class="coach-meta-cell"><span>Último análisis</span>${_escHtml(lastEvalText)}</div>
        <div class="coach-meta-cell"><span>Próxima evaluación</span>${_escHtml(nextEvalText)}</div>
        <div class="coach-meta-cell"><span>Recomendación vigente</span>${activeProp ? `Sí (${_escHtml(_formatAdaptiveStatus(activeProp.status))})` : (prop ? "No (abstención registrada)" : "Sin cambios necesarios")}</div>
        <div class="coach-meta-cell"><span>Disponibilidad de datos</span>${_escHtml(dataQuality)}</div>
      </div>
      <div class="body-xs" style="color:rgba(255,255,255,0.72);">${_escHtml(effText)} · ${_escHtml(wellText)}</div>
      ${evolText ? `<div class="body-xs" style="color:rgba(255,255,255,0.78); margin-top:4px;"><strong>Evolución:</strong> ${_escHtml(evolText)}</div>` : ""}
      ${detectedChanges.length ? `<div class="body-xs" style="color:rgba(255,255,255,0.85); margin-top:6px;"><strong>Cambios y motivo detectado:</strong> ${_escHtml(detectedChanges.join(" "))}</div>` : ""}
    </div>
  `;

  // B. Recomendación
  let blockB = "";
  if (!prop) {
    blockB = `
      <div class="adaptive-subcard">
        <div class="stride-ai-section-title">B. Recomendación</div>
        <p class="stride-ai-summary">No hay ninguna propuesta adaptativa activa para esta semana. Pulsa «Evaluar semana» para analizar tus datos reales sin modificar el calendario.</p>
      </div>
    `;
  } else {
    const isAbst = _isAdaptiveAbstention(prop);
    const evs = Array.isArray(prop.evidences) ? prop.evidences : [];
    const lims = Array.isArray(prop.limitations) ? prop.limitations : [];
    const deltaStr = Number(prop.volume_delta_pct || 0) !== 0
      ? `${Number(prop.volume_delta_pct) > 0 ? "+" : ""}${Number(prop.volume_delta_pct).toFixed(1)}%`
      : "0%";
    blockB = `
      <div class="adaptive-subcard">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap;">
          <div class="stride-ai-section-title">B. Recomendación determinista</div>
          <span class="adaptive-status-badge is-${_escHtml(String(prop.status || "").toLowerCase())}">${_escHtml(_formatAdaptiveStatus(prop.status))}</span>
        </div>
        <div class="body-xs" style="color:#FFFFFF;">
          <strong>Acción propuesta:</strong> ${_escHtml(_formatAdaptiveAction(prop.allowed_action))}
          ${isAbst ? " <em>(No aplicable al calendario)</em>" : ` · <span class="tabular-num">Δ Volumen: ${_escHtml(deltaStr)}</span>`}
        </div>
        <div class="body-xs" style="color:#FFB088;">
          <strong>Regla activada:</strong> <code>${_escHtml(prop.triggered_rule_id || "—")}</code> · <strong>Confianza:</strong> ${_escHtml(prop.confidence_level || "—")}
        </div>
        ${explainability.conflict_resolution ? `<div class="body-xs" style="color:rgba(255,255,255,0.78);"><strong>Jerarquía aplicada:</strong> ${_escHtml(explainability.conflict_resolution)}</div>` : ""}
        ${evs.length ? `<div class="body-xs" style="color:rgba(255,255,255,0.85);"><strong>Datos que justifican la decisión:</strong><ul class="stride-ai-list">${evs.map(e => `<li>${_escHtml(e)}</li>`).join("")}</ul></div>` : `<div class="body-xs" style="color:rgba(255,255,255,0.7);">Sin evidencias suficientes registradas.</div>`}
        ${lims.length ? `<div class="body-xs" style="color:#FDE68A;"><strong>Limitaciones de la evaluación:</strong><ul class="stride-ai-list">${lims.map(l => `<li>${_escHtml(l)}</li>`).join("")}</ul></div>` : ""}
      </div>
    `;
  }

  // C. Explicación de Gemini (separada explícitamente de la decisión determinista)
  const persistedExp = (prop && prop.explanation && typeof prop.explanation === "object") ? prop.explanation : null;
  const memExp = (_adaptiveCoachState.lastExplanation && prop && _adaptiveCoachState.lastExplanation.proposal_id === prop.proposal_id)
    ? _adaptiveCoachState.lastExplanation
    : null;
  const exp = persistedExp || memExp;
  let blockC = "";
  if (exp) {
    const expSrcMeta = _formatCoachSourceMeta(exp.source_mode);
    const expLims = Array.isArray(exp.limitations) ? exp.limitations : [];
    const expBenefits = Array.isArray(exp.expected_benefits) ? exp.expected_benefits : [];
    const expTradeoffs = Array.isArray(exp.potential_tradeoffs) ? exp.potential_tradeoffs : [];
    blockC = `
      <div class="adaptive-subcard">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap;">
          <div class="stride-ai-section-title">C. Explicación de Gemini</div>
          <span class="coach-source-pill ${expSrcMeta.cls}">${_escHtml(expSrcMeta.label)}</span>
        </div>
        <p class="stride-ai-summary">${_escHtml(exp.summary || "")}</p>
        ${exp.decision_explanation ? `<div class="body-xs" style="color:rgba(255,255,255,0.86);"><strong>Por qué se activó:</strong> ${_escHtml(exp.decision_explanation)}</div>` : ""}
        ${exp.evidence_interpretation ? `<div class="body-xs" style="color:rgba(255,255,255,0.82);"><strong>Evidencias interpretadas:</strong> ${_escHtml(exp.evidence_interpretation)}</div>` : ""}
        ${expBenefits.length ? `<div class="body-xs" style="color:#BBF7D0;"><strong>Beneficios potenciales:</strong><ul class="stride-ai-list">${expBenefits.map(b => `<li>${_escHtml(b)}</li>`).join("")}</ul></div>` : ""}
        ${expTradeoffs.length ? `<div class="body-xs" style="color:#FECACA;"><strong>Compromisos / riesgos:</strong><ul class="stride-ai-list">${expTradeoffs.map(t => `<li>${_escHtml(t)}</li>`).join("")}</ul></div>` : ""}
        ${expLims.length ? `<div class="body-xs" style="color:#FDE68A;"><strong>Qué no se puede concluir:</strong><ul class="stride-ai-list">${expLims.map(l => `<li>${_escHtml(l)}</li>`).join("")}</ul></div>` : ""}
        <div class="body-xs" style="color:rgba(255,255,255,0.6);">
          <em>Separación de roles: el motor determinista (<code>${_escHtml(prop ? prop.rules_version || "v1" : "v1")}</code>) decide la acción y los límites; Gemini solo redacta la explicación sin alterar cifras ni sesiones.</em>
        </div>
      </div>
    `;
  } else {
    const briefInterp = (_adaptiveCoachState.briefingData && _adaptiveCoachState.briefingData.interpretacion)
      ? _adaptiveCoachState.briefingData.interpretacion
      : "";
    blockC = `
      <div class="adaptive-subcard">
        <div class="stride-ai-section-title">C. Explicación de Gemini</div>
        ${briefInterp ? `<p class="body-xs" style="color:rgba(255,255,255,0.82);">${_escHtml(briefInterp)}</p>` : ""}
        <p class="body-xs" style="color:rgba(255,255,255,0.68);">
          ${prop ? "Pulsa «Evaluar semana» para obtener o refrescar la interpretación narrativa de Gemini sobre esta propuesta." : "Cuando exista una propuesta evaluada, aquí verás la explicación de Gemini separada de la regla determinista."}
        </p>
      </div>
    `;
  }

  // D. Comparación de planificación
  const diffs = prop && Array.isArray(prop.diffs) ? prop.diffs : [];
  const blockD = `
    <div class="adaptive-subcard">
      <div class="stride-ai-section-title">D. Comparación de planificación</div>
      ${diffs.length
        ? `<div style="display:flex; flex-direction:column; gap:8px;">${diffs.map(_renderAdaptiveDiffRow).join("")}</div>`
        : `<p class="body-xs" style="color:rgba(255,255,255,0.72);">Sin cambios propuestos sobre sesiones del plan actual.</p>`}
    </div>
  `;

  // E. Acciones
  let blockE = "";
  if (prop && !_isAdaptiveAbstention(prop)) {
    const st = String(prop.status || "").toLowerCase();
    const pid = _escHtml(prop.proposal_id || "");
    if (st === "proposed") {
      blockE = `
        <div class="adaptive-subcard">
          <div class="stride-ai-section-title">E. Acciones sobre la propuesta</div>
          <div class="body-xs" style="color:rgba(255,255,255,0.78);">
            Aceptar registra tu visto bueno <strong>sin modificar todavía el calendario</strong>. Solo cambiará cuando confirmes la aplicación.
          </div>
          <div class="adaptive-actions-bar">
            <div class="adaptive-action-row">
              <button type="button" id="adaptive-btn-accept" class="adaptive-btn-primary" onclick="acceptAdaptiveProposal('${pid}')">Aceptar propuesta</button>
              <button type="button" id="adaptive-btn-toggle-reject" class="adaptive-btn-danger" onclick="toggleAdaptiveRejectBox(true)">Rechazar</button>
            </div>
            <div id="adaptive-reject-box" style="display:${_adaptiveCoachState.rejectBoxOpen ? "flex" : "none"}; flex-direction:column; gap:6px;">
              <input id="adaptive-reject-reason" type="text" class="coach-ask-input" maxlength="280" placeholder="Motivo del rechazo (obligatorio)" />
              <div class="adaptive-action-row">
                <button type="button" id="adaptive-btn-reject-submit" class="adaptive-btn-danger" onclick="rejectAdaptiveProposal('${pid}')">Confirmar rechazo</button>
                <button type="button" class="adaptive-btn-secondary" onclick="toggleAdaptiveRejectBox(false)">Cancelar</button>
              </div>
            </div>
          </div>
        </div>
      `;
    } else if (st === "accepted") {
      blockE = `
        <div class="adaptive-subcard">
          <div class="stride-ai-section-title">E. Aplicar propuesta aceptada</div>
          <div class="adaptive-confirm-box">
            <div class="body-xs" style="color:#FDE68A;">
              Al aplicar se actualizarán únicamente las ${diffs.length} sesiones autorizadas en tu plan local. Garmin permanece en modo solo lectura (sin envíos).
            </div>
            <label class="body-xs" style="display:flex; align-items:center; gap:8px; color:#FFFFFF; cursor:pointer;">
              <input type="checkbox" id="adaptive-apply-confirm-check" />
              <span>Confirmo que quiero aplicar estos cambios al plan semanal</span>
            </label>
            <div class="adaptive-action-row">
              <button type="button" id="adaptive-btn-apply" class="adaptive-btn-primary" onclick="applyAdaptiveProposal('${pid}')">Aplicar al plan semanal</button>
              <button type="button" id="adaptive-btn-toggle-reject" class="adaptive-btn-danger" onclick="toggleAdaptiveRejectBox(true)">Rechazar</button>
            </div>
            <div id="adaptive-reject-box" style="display:${_adaptiveCoachState.rejectBoxOpen ? "flex" : "none"}; flex-direction:column; gap:6px;">
              <input id="adaptive-reject-reason" type="text" class="coach-ask-input" maxlength="280" placeholder="Motivo del rechazo (obligatorio)" />
              <div class="adaptive-action-row">
                <button type="button" id="adaptive-btn-reject-submit" class="adaptive-btn-danger" onclick="rejectAdaptiveProposal('${pid}')">Confirmar rechazo</button>
                <button type="button" class="adaptive-btn-secondary" onclick="toggleAdaptiveRejectBox(false)">Cancelar</button>
              </div>
            </div>
          </div>
        </div>
      `;
    } else {
      blockE = `
        <div class="adaptive-subcard">
          <div class="stride-ai-section-title">E. Estado de la propuesta</div>
          <div class="body-xs" style="color:rgba(255,255,255,0.78);">
            Estado actual: <strong>${_escHtml(_formatAdaptiveStatus(st))}</strong>. No requiere acciones pendientes.
          </div>
        </div>
      `;
    }
  }

  // F. Historial
  const blockF = `
    <div class="adaptive-subcard">
      <div class="stride-ai-section-title">F. Historial reciente</div>
      ${history.length
        ? `<div style="display:flex; flex-direction:column; gap:6px;">${history.map(item => {
            const hStatus = String(item.status || "").toLowerCase();
            const hDiffCount = Array.isArray(item.diffs) ? item.diffs.length : 0;
            return `
              <div class="adaptive-history-item">
                <div style="display:flex; flex-direction:column; gap:2px;">
                  <strong style="color:#FFFFFF;">${_escHtml(_formatAdaptiveAction(item.allowed_action))}</strong>
                  <span class="body-xs tabular-num" style="color:rgba(255,255,255,0.65);">
                    Semana ${_escHtml(item.week_start || "--")} · ${_escHtml(item.updated_at || item.created_at || "--")} · ${_escHtml(item.triggered_rule_id || "—")} · ${hDiffCount} cambios
                  </span>
                </div>
                <span class="adaptive-status-badge is-${_escHtml(hStatus)}">${_escHtml(_formatAdaptiveStatus(hStatus))}</span>
              </div>
            `;
          }).join("")}</div>`
        : `<p class="body-xs" style="color:rgba(255,255,255,0.68);">Sin propuestas previas registradas para esta semana.</p>`}
    </div>
  `;

  container.innerHTML = `
    <div class="adaptive-grid">
      ${blockA}
      ${blockB}
    </div>
    ${blockC}
    ${blockD}
    ${blockE}
    ${blockF}
  `;
}

function toggleAdaptiveRejectBox(open) {
  _adaptiveCoachState.rejectBoxOpen = Boolean(open);
  const box = document.getElementById("adaptive-reject-box");
  if (box) box.style.display = _adaptiveCoachState.rejectBoxOpen ? "flex" : "none";
}

async function loadAdaptiveCoachPanel(forceRefresh = false) {
  if (_adaptiveCoachState.loading) return;
  const container = document.getElementById("adaptive-coach-body");
  const refreshBtn = document.getElementById("adaptive-coach-refresh-btn");
  if (!container) return;

  _adaptiveCoachState.loading = true;
  if (forceRefresh) _setAdaptiveBanner("", "");
  if (refreshBtn && forceRefresh) {
    refreshBtn.disabled = true;
    refreshBtn.textContent = "Actualizando...";
  }
  try {
    const _authFetch = (typeof aaronfitAuthFetch === "function") ? aaronfitAuthFetch : fetch;
    const [activeRes, ctxRes, briefRes] = await Promise.all([
      _authFetch("/api/coach/adaptive/active?include_history=true&history_limit=10").catch(() => null),
      _authFetch("/api/coach/context").catch(() => null),
      _authFetch("/api/coach/briefing").catch(() => null),
    ]);

    if (!activeRes || !activeRes.ok) {
      const errBody = activeRes ? await activeRes.json().catch(() => ({})) : {};
      _setAdaptiveBanner("error", errBody.detail || "No se pudo cargar el estado del Adaptive Coach.");
      renderAdaptiveCoachPanel();
      return;
    }

    _adaptiveCoachState.activeData = await activeRes.json();
    if (ctxRes && ctxRes.ok) {
      const ctxJson = await ctxRes.json().catch(() => ({}));
      if (ctxJson && ctxJson.context) _adaptiveCoachState.contextData = ctxJson.context;
    }
    if (briefRes && briefRes.ok) {
      const briefJson = await briefRes.json().catch(() => ({}));
      if (briefJson && briefJson.coach) _adaptiveCoachState.briefingData = briefJson.coach;
    }
    _adaptiveCoachState.rejectBoxOpen = false;
    renderAdaptiveCoachPanel();
  } catch (_) {
    _setAdaptiveBanner("error", "Error de red al consultar Adaptive Coach.");
  } finally {
    _adaptiveCoachState.loading = false;
    if (refreshBtn) {
      refreshBtn.disabled = false;
      refreshBtn.textContent = "Actualizar";
    }
  }
}

async function evaluateAdaptiveCoach(useGemini = true) {
  if (_adaptiveCoachState.evaluating) return;
  const evalBtn = document.getElementById("adaptive-coach-evaluate-btn");
  _adaptiveCoachState.evaluating = true;
  _setAdaptiveBanner("", "");
  if (evalBtn) {
    evalBtn.disabled = true;
    evalBtn.textContent = "Evaluando...";
  }
  try {
    const _authFetch = (typeof aaronfitAuthFetch === "function") ? aaronfitAuthFetch : fetch;
    const res = await _authFetch("/api/coach/adaptive/evaluate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ use_gemini: Boolean(useGemini) }),
    });
    if (!res.ok) {
      const errBody = await res.json().catch(() => ({}));
      _setAdaptiveBanner("error", errBody.detail || "No se pudo evaluar la semana.");
      return;
    }
    const data = await res.json();
    const rec = data.recommendation || null;
    _adaptiveCoachState.lastEvaluatedRecommendation = rec;
    _adaptiveCoachState.lastServiceStatus = data.service_status || null;
    _adaptiveCoachState.lastSourceMode = data.source_mode || null;
    _adaptiveCoachState.lastExplanation = (rec && rec.explanation) ? rec.explanation : null;
    _setAdaptiveBanner("ok", "Evaluación semanal completada sin modificar el calendario.");
    await loadAdaptiveCoachPanel(false);
  } catch (_) {
    _setAdaptiveBanner("error", "Error de conexión al evaluar el Adaptive Coach.");
  } finally {
    _adaptiveCoachState.evaluating = false;
    if (evalBtn) {
      evalBtn.disabled = false;
      evalBtn.textContent = "Evaluar semana";
    }
  }
}

async function acceptAdaptiveProposal(proposalId) {
  if (_adaptiveCoachState.acting || !proposalId) return;
  _adaptiveCoachState.acting = true;
  _setAdaptiveBanner("", "");
  try {
    const _authFetch = (typeof aaronfitAuthFetch === "function") ? aaronfitAuthFetch : fetch;
    const res = await _authFetch(`/api/coach/adaptive/proposals/${encodeURIComponent(proposalId)}/accept`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    if (!res.ok) {
      const errBody = await res.json().catch(() => ({}));
      _setAdaptiveBanner("error", errBody.detail || "No se pudo aceptar la propuesta.");
      await loadAdaptiveCoachPanel(false);
      return;
    }
    _adaptiveCoachState.lastEvaluatedRecommendation = null;
    _setAdaptiveBanner("ok", "Propuesta aceptada. El calendario no se ha modificado; confirma la aplicación si deseas aplicarla.");
    await loadAdaptiveCoachPanel(false);
  } catch (_) {
    _setAdaptiveBanner("error", "Error de conexión al aceptar la propuesta.");
  } finally {
    _adaptiveCoachState.acting = false;
  }
}

async function rejectAdaptiveProposal(proposalId) {
  if (_adaptiveCoachState.acting || !proposalId) return;
  const reasonEl = document.getElementById("adaptive-reject-reason");
  const reason = (reasonEl ? reasonEl.value : "").trim();
  if (!reason) {
    _setAdaptiveBanner("error", "Indica un motivo para rechazar la propuesta.");
    return;
  }
  _adaptiveCoachState.acting = true;
  _setAdaptiveBanner("", "");
  try {
    const _authFetch = (typeof aaronfitAuthFetch === "function") ? aaronfitAuthFetch : fetch;
    const res = await _authFetch(`/api/coach/adaptive/proposals/${encodeURIComponent(proposalId)}/reject`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reason }),
    });
    if (!res.ok) {
      const errBody = await res.json().catch(() => ({}));
      _setAdaptiveBanner("error", errBody.detail || "No se pudo rechazar la propuesta.");
      await loadAdaptiveCoachPanel(false);
      return;
    }
    _adaptiveCoachState.rejectBoxOpen = false;
    _adaptiveCoachState.lastEvaluatedRecommendation = null;
    _setAdaptiveBanner("ok", "Propuesta rechazada correctamente.");
    await loadAdaptiveCoachPanel(false);
  } catch (_) {
    _setAdaptiveBanner("error", "Error de conexión al rechazar la propuesta.");
  } finally {
    _adaptiveCoachState.acting = false;
  }
}

async function applyAdaptiveProposal(proposalId) {
  if (_adaptiveCoachState.acting || !proposalId) return;
  const confirmEl = document.getElementById("adaptive-apply-confirm-check");
  if (!confirmEl || !confirmEl.checked) {
    _setAdaptiveBanner("error", "Debes marcar la casilla de confirmación explícita antes de aplicar los cambios al plan.");
    return;
  }
  _adaptiveCoachState.acting = true;
  _setAdaptiveBanner("", "");
  try {
    const _authFetch = (typeof aaronfitAuthFetch === "function") ? aaronfitAuthFetch : fetch;
    const res = await _authFetch(`/api/coach/adaptive/proposals/${encodeURIComponent(proposalId)}/apply`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirm: true }),
    });
    if (!res.ok) {
      const errBody = await res.json().catch(() => ({}));
      _setAdaptiveBanner("error", errBody.detail || "No se pudo aplicar la propuesta (puede estar obsoleta o en conflicto).");
      await loadAdaptiveCoachPanel(false);
      return;
    }
    const data = await res.json();
    const count = Number(data.changes_applied || 0);
    _adaptiveCoachState.lastEvaluatedRecommendation = null;
    _setAdaptiveBanner("ok", `Propuesta aplicada al plan semanal (${count} cambios aplicados; Garmin sigue en solo lectura).`);
    await loadAdaptiveCoachPanel(false);
    if (typeof loadWeeklyPlan === "function") loadWeeklyPlan();
    if (typeof loadDashboardSummary === "function") loadDashboardSummary(true);
  } catch (_) {
    _setAdaptiveBanner("error", "Error de conexión al aplicar la propuesta.");
  } finally {
    _adaptiveCoachState.acting = false;
  }
}


