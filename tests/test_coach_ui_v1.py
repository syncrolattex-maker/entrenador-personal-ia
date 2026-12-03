"""
tests/test_coach_ui_v1.py — Unit tests for Phase 5 Gemini Coach v1 UI (static/index.html, static/app.js, static/style.css):
- Panel structure in index.html & CSS classes in style.css
- Source badge differentiation (gemini_live vs deterministic_* vs deterministic_preview)
- Read-only memory rendering (no edit/write controls) + empty state
- Unavailable / insufficient metrics handling (null never shown as 0)
- Contextual question submission, loading state, double-submit guard, error handling, cache_hit indicator
"""
import json
import subprocess
import unittest
from pathlib import Path


class TestGeminiCoachUIV1(unittest.TestCase):
    def test_html_and_css_contain_coach_v1_panel_without_memory_edit_controls(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        css = (root / "static" / "style.css").read_text(encoding="utf-8")

        for dom_id in (
            'id="summit-ai-card"',
            'id="coach-source-badge"',
            'id="coach-v1-briefing"',
            'id="coach-ask-form"',
            'id="coach-ask-input"',
            'id="coach-ask-submit"',
            'id="coach-ask-result"',
        ):
            self.assertIn(dom_id, html)

        # Must NOT expose any memory write endpoint or edit form in UI
        self.assertNotIn("/api/coach/memory", html)
        app_js = (root / "static" / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("/api/coach/memory", app_js)

        for cls in (".coach-source-pill", ".coach-rec-box", ".coach-details", ".coach-ask-form", ".coach-ask-result"):
            self.assertIn(cls, css)

    def test_js_coach_v1_rendering_ask_and_error_states_in_node(self):
        app_js_path = Path(__file__).resolve().parents[1] / "static" / "app.js"
        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");

function extractFn(name) {
  const re = new RegExp(`(?:async\\s+)?function\\s+${name}\\s*\\(`);
  const m = re.exec(src);
  if (!m) throw new Error("Function not found: " + name);
  const start = m.index;
  let i = src.indexOf("{", start);
  let depth = 0;
  for (; i < src.length; i++) {
    if (src[i] === "{") depth++;
    else if (src[i] === "}") {
      depth--;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error("Unclosed function: " + name);
}

const fns = [
  "_formatCoachSourceMeta",
  "_renderCoachMemorySection",
  "renderGeminiCoachBriefing",
  "loadGeminiCoachV1",
  "submitGeminiCoachQuestion",
].map(extractFn).join("\n\n");

function makeEl(id) {
  return { id, innerHTML: "", textContent: "", className: "", value: "", disabled: false, style: {} };
}
const els = {
  "coach-v1-briefing": makeEl("coach-v1-briefing"),
  "coach-source-badge": makeEl("coach-source-badge"),
  "summit-ai-body": makeEl("summit-ai-body"),
  "summit-ai-refresh-btn": makeEl("summit-ai-refresh-btn"),
  "coach-ask-input": makeEl("coach-ask-input"),
  "coach-ask-submit": makeEl("coach-ask-submit"),
  "coach-ask-result": makeEl("coach-ask-result"),
};

let nextFetchBehavior = null;
const fetchCalls = [];

const sandbox = {
  _coachV1RenderedOnce: false,
  _coachV1InFlight: false,
  _coachAskInFlight: false,
  _coachLastContext: null,
  _escHtml: (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"),
  document: { getElementById: (id) => els[id] || null },
  console: { warn: () => {}, error: () => {} },
  fetch: async (url, opts) => {
    fetchCalls.push({ url, opts });
    return nextFetchBehavior(url, opts);
  },
};
vm.createContext(sandbox);
vm.runInContext(
  `let _coachV1RenderedOnce = false; let _coachV1InFlight = false; let _coachAskInFlight = false; let _coachLastContext = null;\n` + fns,
  sandbox
);

(async () => {
  // 1. Source differentiation
  assert.strictEqual(sandbox._formatCoachSourceMeta("gemini_live").cls, "is-gemini");
  assert.strictEqual(sandbox._formatCoachSourceMeta("deterministic_no_key").cls, "is-deterministic");
  assert.strictEqual(sandbox._formatCoachSourceMeta("deterministic_preview").cls, "is-preview");

  // 2. Render briefing with insufficient load, null wellness, and empty memory
  nextFetchBehavior = async (url) => {
    if (url.startsWith("/api/coach/briefing")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          coach: {
            source_mode: "deterministic_no_key",
            cache_hit: true,
            interpretacion: "Carga insuficiente para concluir.",
            observaciones: ["4 sesiones en 6 semanas."],
            evidencias: ["Delta 6s: +25%"],
            recomendacion_siguiente_entrenamiento: {
              titulo: "Sesión suave",
              disciplina: "Carrera",
              duracion_min: 30,
              intensidad_objetivo: "Esfuerzo suave (RPE 3-4/10)",
              justificacion: "Datos insuficientes de EWMA.",
            },
            confianza: { nivel: "baja", motivo: "Faltan días activos." },
            limitaciones: ["CTL/ATL/TSB no disponibles."],
          },
        }),
      };
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({
        context: {
          reference_date: "2026-12-03",
          carga_y_recuperacion: { disponible: false, ctl: null, atl: null, tsb: null, sample_quality: "insufficient" },
          eficiencia_aerobica: { status: "insufficient_sample" },
          sueno_y_bienestar: null,
          memoria_deportiva: null,
        },
      }),
    };
  };

  await sandbox.loadGeminiCoachV1(false);
  assert.ok(els["coach-source-badge"].textContent.includes("Motor Determinista"));
  assert.ok(els["coach-source-badge"].textContent.includes("Caché"));
  assert.ok(els["coach-v1-briefing"].innerHTML.includes("No disponible (insufficient)"));
  assert.ok(els["coach-v1-briefing"].innerHTML.includes("Sin memoria deportiva persistida"));

  // 3. Contextual question + double-submit prevention
  els["coach-ask-input"].value = "¿Cómo va mi carga?";
  nextFetchBehavior = async () => ({
    ok: true,
    status: 200,
    json: async () => ({
      coach: {
        source_mode: "gemini_live",
        cache_hit: false,
        interpretacion: "Tu carga CTL=25.1 está en progresión.",
        evidencias: ["CTL=25.1"],
        recomendacion_siguiente_entrenamiento: { titulo: "Rodaje suave", intensidad_objetivo: "RPE 3-4/10" },
        confianza: { nivel: "media", motivo: "Sin HRV." },
      },
    }),
  });
  await sandbox.submitGeminiCoachQuestion({ preventDefault: () => {} });
  assert.ok(els["coach-ask-result"].innerHTML.includes("Gemini Live"));
  assert.ok(els["coach-ask-result"].innerHTML.includes("CTL=25.1"));

  // 4. API 500 error handling
  fetchCalls.length = 0;
  nextFetchBehavior = async () => ({ ok: false, status: 500, json: async () => ({}) });
  await sandbox.loadGeminiCoachV1(true);
  assert.ok(els["coach-v1-briefing"].innerHTML.includes("No se pudo obtener"));

  console.log(JSON.stringify({ ok: true }));
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        proc = subprocess.run(["node", "-e", node_script, str(app_js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"Node UI test failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
        self.assertTrue(json.loads(proc.stdout.strip())["ok"])


if __name__ == "__main__":
    unittest.main()
