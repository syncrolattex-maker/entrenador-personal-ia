/* ==========================================================================
   AARONFIT — MÓDULO ÚNICO DE CONFIGURACIÓN Y ANIMACIÓN DE GRÁFICAS
   Sistema centralizado para Recharts, SVG nativos y anillos circulares.
   ========================================================================== */

(function () {
  "use strict";

  const REDUCED_MOTION_QUERY = "(prefers-reduced-motion: reduce)";

  const CHART_MOTION = {
    lineDuration: 650,
    barDuration: 500,
    areaDuration: 650,
    ringDuration: 700,
    enter: 650,
    update: 380,
    stagger: 25,
    staggerMax: 200,
    easing: "ease-out",
    easeOutCubic: "cubic-bezier(0.22, 1, 0.36, 1)",
    easeInOutCubic: "cubic-bezier(0.65, 0, 0.35, 1)",
    easeOutFn: function (t) { return 1 - Math.pow(1 - t, 3); },
    easeInOutFn: function (t) { return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2; },
    maxPointsForDraw: 500
  };

  let _reducedMotion = false;

  function _syncCssTokens() {
    if (typeof document === "undefined" || !document.documentElement) return;
    const rootStyle = document.documentElement.style;
    if (_reducedMotion) {
      rootStyle.setProperty("--chart-ring-duration", "0ms");
      rootStyle.setProperty("--chart-update-duration", "0ms");
      rootStyle.setProperty("--chart-ease-out", "linear");
    } else {
      rootStyle.setProperty("--chart-ring-duration", `${CHART_MOTION.ringDuration}ms`);
      rootStyle.setProperty("--chart-update-duration", `${CHART_MOTION.update}ms`);
      rootStyle.setProperty("--chart-ease-out", CHART_MOTION.easeOutCubic);
    }
  }

  if (typeof window !== "undefined" && typeof window.matchMedia === "function") {
    const mql = window.matchMedia(REDUCED_MOTION_QUERY);
    _reducedMotion = !!mql.matches;
    const onMqlChange = (e) => {
      _reducedMotion = !!e.matches;
      _syncCssTokens();
    };
    if (typeof mql.addEventListener === "function") {
      mql.addEventListener("change", onMqlChange);
    } else if (typeof mql.addListener === "function") {
      mql.addListener(onMqlChange);
    }
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", _syncCssTokens, { once: true });
    } else {
      _syncCssTokens();
    }
  }

  function prefersReducedMotion() {
    return _reducedMotion;
  }

  function shouldAnimate(pointCount) {
    if (_reducedMotion) return false;
    if (typeof pointCount === "number" && pointCount > CHART_MOTION.maxPointsForDraw) {
      return false;
    }
    return true;
  }

  function getRechartsConfig(opts) {
    const o = opts || {};
    const pointCount = typeof o.pointCount === "number" ? o.pointCount : 0;
    const isUpdate = !!o.isUpdate;
    const active = shouldAnimate(pointCount);
    return {
      isAnimationActive: active,
      lineDuration: active ? (isUpdate ? CHART_MOTION.update : CHART_MOTION.lineDuration) : 0,
      areaDuration: active ? (isUpdate ? CHART_MOTION.update : CHART_MOTION.areaDuration) : 0,
      barDuration: active ? (isUpdate ? CHART_MOTION.update : CHART_MOTION.barDuration) : 0,
      stagger: CHART_MOTION.stagger,
      staggerMax: CHART_MOTION.staggerMax,
      easing: CHART_MOTION.easing,
      reducedMotion: _reducedMotion,
      maxPointsForDraw: CHART_MOTION.maxPointsForDraw
    };
  }

  CHART_MOTION.prefersReducedMotion = prefersReducedMotion;
  CHART_MOTION.shouldAnimate = shouldAnimate;
  CHART_MOTION.getRechartsConfig = getRechartsConfig;
  window.CHART_MOTION = CHART_MOTION;

  const stateStore = new WeakMap();
  const pendingOpts = new WeakMap();
  const activeRafs = new WeakMap();
  const observedContainers = new WeakSet();

  function _cancelContainerAnimations(container) {
    const id = activeRafs.get(container);
    if (id) {
      cancelAnimationFrame(id);
      activeRafs.delete(container);
    }
    if (!container || typeof container.querySelectorAll !== "function") return;
    const animatedEls = container.querySelectorAll(
      "svg path, svg polyline, svg rect, .split-bar-fill, .split-bar-track > div, .progress-fill, .stride-eff-bar > div, .summit-cal-row"
    );
    animatedEls.forEach((el) => {
      if (typeof el.getAnimations === "function") {
        el.getAnimations().forEach((anim) => anim.cancel());
      }
    });
  }

  function _isVisible(el) {
    if (!el || !el.isConnected) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  function _isDataCurve(el) {
    if (!el || el.closest("defs")) return false;
    const id = el.id || "";
    if (id === "fitness-crosshair" || id === "detail-chart-crosshair") return false;
    const stroke = el.getAttribute("stroke");
    if (!stroke || stroke === "none") return false;
    const fill = el.getAttribute("fill");
    if (fill && fill !== "none") return false;
    const dash = el.getAttribute("stroke-dasharray");
    if (dash === "3 4" || dash === "3 3" || dash === "4 3" || dash === "2 3") return false;
    return true;
  }

  function _countPathPoints(el) {
    const d = el.getAttribute("d") || "";
    const matches = d.match(/[ML]\s*-?\d/g);
    return matches ? matches.length : 0;
  }

  function _computeContainerHash(container, opts) {
    if (opts && opts.hash) return String(opts.hash);
    const paths = Array.from(container.querySelectorAll("svg path"))
      .map((p) => (p.getAttribute("d") || "").slice(0, 80))
      .join("|");
    const rects = Array.from(container.querySelectorAll("svg rect"))
      .map((r) => `${r.getAttribute("x") || ""},${r.getAttribute("y") || ""},${r.getAttribute("width") || ""},${r.getAttribute("height") || ""}`)
      .join("|");
    const bars = Array.from(
      container.querySelectorAll(".split-bar-fill, .split-bar-track > div, .progress-fill, .stride-eff-bar > div")
    )
      .map((b) => b.style.width)
      .join(",");
    const ring = container.querySelector("#summit-exp-ring-arc");
    const ringVal = ring ? (ring.style.strokeDashoffset || "") : "";
    const cal = container.querySelectorAll(".summit-cal-row").length;
    return `${paths}#${rects}#${bars}#${ringVal}#${cal}`;
  }

  function _animateCurves(container, isUpdate, opts) {
    const paths = container.querySelectorAll("svg path, svg polyline");
    const lineDuration = isUpdate ? CHART_MOTION.update : CHART_MOTION.lineDuration;
    const areaDuration = isUpdate ? CHART_MOTION.update : CHART_MOTION.areaDuration;
    const ringDuration = isUpdate ? CHART_MOTION.update : CHART_MOTION.ringDuration;
    const easing = isUpdate ? CHART_MOTION.easeInOutCubic : CHART_MOTION.easeOutCubic;
    const explicitPoints = opts && typeof opts.pointCount === "number" ? opts.pointCount : 0;

    if (paths && paths.length > 0) {
      paths.forEach((el) => {
        if (!_isDataCurve(el)) return;
        const pts = explicitPoints || _countPathPoints(el);
        if (pts > CHART_MOTION.maxPointsForDraw) return;
        if (typeof el.getTotalLength !== "function") return;

        let length = 0;
        try { length = el.getTotalLength(); } catch (_) { length = 0; }
        if (!length || !isFinite(length) || length <= 0) return;

        if (opts && opts.isToggleUpdate) {
          if (typeof el.animate === "function") {
            el.animate([{ opacity: 0 }, { opacity: Number(el.getAttribute("opacity") || 1) }], {
              duration: CHART_MOTION.update,
              easing: CHART_MOTION.easeInOutCubic,
              fill: "forwards"
            });
          }
          return;
        }

        const origDash = el.getAttribute("stroke-dasharray");
        if (typeof el.animate === "function") {
          el.style.strokeDasharray = `${length} ${length}`;
          const anim = el.animate(
            [{ strokeDashoffset: length }, { strokeDashoffset: 0 }],
            { duration: lineDuration, easing, fill: "both" }
          );
          anim.onfinish = () => {
            el.style.strokeDashoffset = "";
            el.style.strokeDasharray = origDash ? origDash : "";
          };
          anim.oncancel = () => {
            el.style.strokeDashoffset = "";
            el.style.strokeDasharray = origDash ? origDash : "";
          };
        }
      });

      // Área bajo la línea: revelación suave progresiva
      if (!(opts && opts.isToggleUpdate)) {
        const areas = container.querySelectorAll(
          'svg path[fill^="url("], svg path[fill="#171716"], svg path[fill="var(--surface-dark)"]'
        );
        areas.forEach((area) => {
          const pts = explicitPoints || _countPathPoints(area);
          if (pts > CHART_MOTION.maxPointsForDraw) return;
          if (typeof area.animate === "function") {
            area.animate([{ opacity: 0 }, { opacity: 1 }], {
              duration: isUpdate ? CHART_MOTION.update : Math.round(areaDuration * 0.55),
              delay: isUpdate ? 0 : Math.round(areaDuration * 0.35),
              easing: CHART_MOTION.easeOutCubic,
              fill: "both"
            });
          }
        });
      }
    }

    // Anillo semanal (#summit-exp-ring-arc) + contador central (#summit-exp-ring-pct)
    const ring = container.querySelector("#summit-exp-ring-arc");
    const pctEl = container.querySelector("#summit-exp-ring-pct");
    if (ring) {
      const circ = parseFloat(ring.getAttribute("stroke-dasharray")) || 326.7;
      const targetOffset = parseFloat(ring.style.strokeDashoffset);
      const targetPct = pctEl ? parseFloat((pctEl.textContent || "0").replace(/[^\d.]/g, "")) || 0 : 0;
      const prev = stateStore.get(ring) || { offset: circ, pct: 0 };
      const startOffset = isUpdate ? prev.offset : circ;
      const startPct = isUpdate ? prev.pct : 0;

      if (!isNaN(targetOffset)) {
        const prevRaf = activeRafs.get(container);
        if (prevRaf) cancelAnimationFrame(prevRaf);
        const startTs = performance.now();
        const easeFn = isUpdate ? CHART_MOTION.easeInOutFn : CHART_MOTION.easeOutFn;
        const stepRing = (now) => {
          if (!ring.isConnected) return;
          const t = Math.min(1, (now - startTs) / ringDuration);
          const e = easeFn(t);
          const curOffset = startOffset + (targetOffset - startOffset) * e;
          ring.style.strokeDashoffset = curOffset.toFixed(1);
          if (pctEl) {
            const curPct = Math.round(startPct + (targetPct - startPct) * e);
            pctEl.textContent = `${curPct}%`;
          }
          if (t < 1) {
            activeRafs.set(container, requestAnimationFrame(stepRing));
          } else {
            activeRafs.delete(container);
            stateStore.set(ring, { offset: targetOffset, pct: targetPct });
          }
        };
        activeRafs.set(container, requestAnimationFrame(stepRing));
      }
    }
  }

  function _animateBars(container, isUpdate) {
    const duration = isUpdate ? CHART_MOTION.update : CHART_MOTION.barDuration;
    const easing = isUpdate ? CHART_MOTION.easeInOutCubic : CHART_MOTION.easeOutCubic;

    // Barras horizontales (zonas Z1-Z6/Z1-Z5, parciales, esfuerzo, objetivos)
    const hBars = container.querySelectorAll(
      ".split-bar-fill, .split-bar-track > div, .progress-fill, .stride-eff-bar > div"
    );
    hBars.forEach((bar, idx) => {
      const targetW = parseFloat(bar.style.width);
      if (isNaN(targetW) || targetW <= 0) return;
      const prevW = stateStore.get(bar);
      const startScale = (isUpdate && typeof prevW === "number" && targetW > 0)
        ? Math.min(1.5, Math.max(0.05, prevW / targetW))
        : 0;
      const delay = isUpdate ? 0 : Math.min(idx * CHART_MOTION.stagger, CHART_MOTION.staggerMax);
      bar.style.transformOrigin = "left center";
      if (typeof bar.animate === "function") {
        bar.animate(
          [{ transform: `scaleX(${startScale})` }, { transform: "scaleX(1)" }],
          { duration, delay, easing, fill: "both" }
        );
      }
      stateStore.set(bar, targetW);
    });

    // Barras verticales SVG (#goals-weekly-spark-svg, intervalos, perfiles)
    const vRects = container.querySelectorAll("svg rect[rx]");
    vRects.forEach((rect, idx) => {
      if (rect.closest("clipPath")) return;
      const delay = isUpdate ? 0 : Math.min(idx * CHART_MOTION.stagger, CHART_MOTION.staggerMax);
      rect.style.transformBox = "fill-box";
      rect.style.transformOrigin = "center bottom";
      if (typeof rect.animate === "function") {
        rect.animate(
          [{ transform: "scaleY(0)" }, { transform: "scaleY(1)" }],
          { duration, delay, easing, fill: "both" }
        );
      }
    });

    // Registro 12 semanas (#summit-bubble-grid): stagger por fila semanal
    const calRows = container.querySelectorAll(".summit-cal-row");
    calRows.forEach((row, idx) => {
      const delay = isUpdate ? 0 : Math.min(idx * CHART_MOTION.stagger, CHART_MOTION.staggerMax);
      if (typeof row.animate === "function") {
        row.animate(
          [
            { opacity: 0, transform: "translateY(6px)" },
            { opacity: 1, transform: "translateY(0)" }
          ],
          { duration: isUpdate ? CHART_MOTION.update : CHART_MOTION.barDuration, delay, easing, fill: "both" }
        );
      }
    });
  }

  function _executeAnimation(container, opts) {
    if (!container || prefersReducedMotion()) {
      if (container) container.dataset.animated = "1";
      return;
    }

    const newHash = _computeContainerHash(container, opts);
    const prevMeta = stateStore.get(container) || { hash: null };
    const alreadyAnimated = container.dataset.animated === "1";

    // Si los datos no han cambiado y ya se animó (p. ej. cambio de pestaña), no reiniciar
    if (alreadyAnimated && prevMeta.hash === newHash && !(opts && opts.isToggleUpdate)) {
      return;
    }

    const isUpdate = alreadyAnimated && prevMeta.hash !== null;
    stateStore.set(container, { hash: newHash });
    container.dataset.animated = "1";

    _cancelContainerAnimations(container);
    _animateCurves(container, isUpdate, opts);
    _animateBars(container, isUpdate);
  }

  // IntersectionObserver único con umbral 0.25 para animar solo al entrar en viewport
  const io = (typeof IntersectionObserver !== "undefined")
    ? new IntersectionObserver((entries) => {
        entries.forEach((entry) => {
          if (entry.isIntersecting && entry.intersectionRatio >= 0.25) {
            const el = entry.target;
            io.unobserve(el);
            observedContainers.delete(el);
            const opts = pendingOpts.get(el) || {};
            _executeAnimation(el, opts);
          }
        });
      }, { threshold: 0.25 })
    : null;

  function scheduleAnimation(container, opts) {
    if (!container) return;
    _cancelContainerAnimations(container);

    if (prefersReducedMotion()) {
      container.dataset.animated = "1";
      return;
    }

    if (!_isVisible(container)) {
      container.dataset.aaronPendingAnim = "1";
      pendingOpts.set(container, opts || {});
      return;
    }

    delete container.dataset.aaronPendingAnim;
    pendingOpts.set(container, opts || {});

    // Si ya se animó antes (cambio de periodo/datos), evaluar transición directa
    if (container.dataset.animated === "1") {
      _executeAnimation(container, opts);
      return;
    }

    if (io) {
      if (!observedContainers.has(container)) {
        observedContainers.add(container);
        io.observe(container);
      }
    } else {
      _executeAnimation(container, opts);
    }
  }

  function cleanup(container) {
    if (!container) return;
    _cancelContainerAnimations(container);
    if (io && observedContainers.has(container)) {
      io.unobserve(container);
      observedContainers.delete(container);
    }
    pendingOpts.delete(container);
    stateStore.delete(container);
    delete container.dataset.aaronPendingAnim;
    delete container.dataset.animated;
  }

  function animateRing(ringEl, targetOffset, circ) {
    if (!ringEl) return;
    if (circ != null) {
      ringEl.style.strokeDasharray = String(circ);
    }
    if (prefersReducedMotion()) {
      ringEl.style.transition = "none";
    } else {
      ringEl.style.transition = `stroke-dashoffset ${CHART_MOTION.ringDuration}ms ${CHART_MOTION.easeOutCubic}`;
    }
    ringEl.style.strokeDashoffset = String(targetOffset);
  }

  function animateMuscles(container) {
    if (!container || prefersReducedMotion()) return;
    const activeEls = container.querySelectorAll(".muscle-poly.active-target, .muscle-poly.secondary-target");
    activeEls.forEach((el, idx) => {
      const delay = Math.min(idx * CHART_MOTION.stagger, CHART_MOTION.staggerMax);
      if (typeof el.animate === "function") {
        el.animate(
          [{ opacity: 0.35 }, { opacity: 1 }],
          { duration: CHART_MOTION.update, delay, easing: CHART_MOTION.easeInOutCubic, fill: "both" }
        );
      }
    });
  }

  function flushVisiblePending(root) {
    if (!root) return;
    const targets = root.querySelectorAll('[data-aaron-pending-anim="1"]');
    targets.forEach((el) => {
      if (_isVisible(el)) {
        const opts = pendingOpts.get(el) || {};
        scheduleAnimation(el, opts);
      }
    });
  }

  if (typeof MutationObserver !== "undefined" && typeof document !== "undefined") {
    const observer = new MutationObserver((mutations) => {
      mutations.forEach((m) => {
        if (m.type === "attributes" && m.attributeName === "class") {
          const target = m.target;
          if (target.classList && target.classList.contains("tab-view") && target.classList.contains("active")) {
            requestAnimationFrame(() => flushVisiblePending(target));
          }
        }
      });
    });

    const attachObserver = () => {
      document.querySelectorAll(".tab-view").forEach((tab) => {
        observer.observe(tab, { attributes: true, attributeFilter: ["class"] });
      });
    };

    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", attachObserver);
    } else {
      attachObserver();
    }
  }

  window.AaronCharts = {
    init: scheduleAnimation,
    update: scheduleAnimation,
    animate: scheduleAnimation,
    cleanup: cleanup,
    animateRing: animateRing,
    animateMuscles: animateMuscles
  };
})();
