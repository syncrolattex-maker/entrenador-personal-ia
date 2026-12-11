import json
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class TestChartMotionSystem(unittest.TestCase):
    def test_chart_motion_tokens_and_guards_in_node(self):
        script = r"""
        const fs = require("fs");
        const vm = require("vm");

        function runWithReducedMotion(reduced) {
          const sandbox = {
            window: {
              matchMedia: () => ({
                matches: reduced,
                addEventListener: () => {},
              }),
            },
            document: {
              readyState: "complete",
              documentElement: { style: { setProperty: () => {} } },
              querySelectorAll: () => [],
              addEventListener: () => {},
            },
            performance: { now: () => 0 },
            requestAnimationFrame: () => 1,
            cancelAnimationFrame: () => {},
          };
          sandbox.window.window = sandbox.window;
          vm.createContext(sandbox);
          const code = fs.readFileSync("static/chart-animations.js", "utf8");
          vm.runInContext(code, sandbox);
          return {
            motion: sandbox.window.CHART_MOTION,
            enterCfg: sandbox.window.CHART_MOTION.getRechartsConfig({ pointCount: 50, isUpdate: false }),
            updateCfg: sandbox.window.CHART_MOTION.getRechartsConfig({ pointCount: 50, isUpdate: true }),
            overLimitCfg: sandbox.window.CHART_MOTION.getRechartsConfig({ pointCount: 501, isUpdate: false }),
            hasApi: Boolean(
              sandbox.window.AaronCharts &&
              typeof sandbox.window.AaronCharts.init === "function" &&
              typeof sandbox.window.AaronCharts.update === "function" &&
              typeof sandbox.window.AaronCharts.cleanup === "function" &&
              typeof sandbox.window.AaronCharts.animateRing === "function"
            ),
          };
        }

        const normal = runWithReducedMotion(false);
        const reduced = runWithReducedMotion(true);
        console.log(JSON.stringify({ normal, reduced }));
        """
        proc = subprocess.run(
            ["node", "-e", script],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        res = json.loads(proc.stdout.strip())
        normal = res["normal"]
        reduced = res["reduced"]

        self.assertTrue(normal["hasApi"])
        self.assertEqual(normal["motion"]["lineDuration"], 650)
        self.assertEqual(normal["motion"]["barDuration"], 500)
        self.assertEqual(normal["motion"]["areaDuration"], 650)
        self.assertEqual(normal["motion"]["ringDuration"], 700)
        self.assertEqual(normal["motion"]["stagger"], 25)
        self.assertEqual(normal["motion"]["staggerMax"], 200)
        self.assertEqual(normal["motion"]["maxPointsForDraw"], 500)

        self.assertTrue(normal["enterCfg"]["isAnimationActive"])
        self.assertEqual(normal["enterCfg"]["lineDuration"], 650)
        self.assertEqual(normal["enterCfg"]["barDuration"], 500)
        self.assertEqual(normal["enterCfg"]["areaDuration"], 650)
        self.assertEqual(normal["enterCfg"]["easing"], "ease-out")

        self.assertTrue(normal["updateCfg"]["isAnimationActive"])
        self.assertEqual(normal["updateCfg"]["lineDuration"], 380)

        self.assertFalse(normal["overLimitCfg"]["isAnimationActive"])
        self.assertFalse(reduced["enterCfg"]["isAnimationActive"])
        self.assertFalse(reduced["updateCfg"]["isAnimationActive"])

    def test_cache_versions_and_assets_aligned(self):
        import re

        html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        sw = (ROOT / "static" / "sw.js").read_text(encoding="utf-8")
        m = re.search(r'CACHE_NAME\s*=\s*"aaronfit-cache-v(\d+)"', sw)
        self.assertIsNotNone(m)
        ver = int(m.group(1))
        self.assertGreaterEqual(ver, 139)
        self.assertIn(f"/shadcn-charts.js?v={ver}", html)
        self.assertIn(f"/chart-animations.js?v={ver}", html)
        self.assertIn(f"/app.js?v={ver}", html)
        self.assertTrue((ROOT / "static" / "shadcn-charts.js").exists())
        self.assertTrue((ROOT / "static" / "shadcn-charts.css").exists())
