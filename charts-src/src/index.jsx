import React from "react";
import { createRoot } from "react-dom/client";
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  ComposedChart,
  Line,
  ReferenceArea,
  ReferenceLine,
  XAxis,
  YAxis,
} from "recharts";
import {
  ChartContainer,
  ChartLegend,
  ChartLegendContent,
  ChartTooltip,
  ChartTooltipContent,
} from "./components/ui/chart";
import "./charts.css";

const _roots = new WeakMap();

function _mountChart(containerEl, element) {
  if (!containerEl) return false;
  let root = _roots.get(containerEl);
  if (!root) {
    containerEl.innerHTML = "";
    root = createRoot(containerEl);
    _roots.set(containerEl, root);
  }
  root.render(element);
  return true;
}

export function unmountChart(containerEl) {
  const root = containerEl && _roots.get(containerEl);
  if (root) {
    root.unmount();
    _roots.delete(containerEl);
  }
}

function _fmtShortDate(iso) {
  if (!iso) return "";
  const parts = String(iso).slice(0, 10).split("-");
  return parts.length === 3 ? `${parts[2]}/${parts[1]}` : String(iso);
}

function _fmtPace(sec) {
  if (sec == null || isNaN(sec) || sec <= 0) return "—";
  const s = Math.round(Number(sec));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")} /km`;
}

// 1. Fitness & Freshness (CTL / ATL / TSB)
export function renderFitnessFreshnessChart(containerEl, curve) {
  const data = (curve || []).map((pt) => ({
    date: _fmtShortDate(pt.date),
    fullDate: pt.date,
    ctl: Math.round((Number(pt.ctl) || 0) * 10) / 10,
    atl: Math.round((Number(pt.atl) || 0) * 10) / 10,
    tsb: Math.round((Number(pt.tsb) || 0) * 10) / 10,
  }));

  const config = {
    ctl: { label: "Fitness (CTL)", color: "#EE5A2B" },
    atl: { label: "Fatiga (ATL)", color: "#18181B" },
    tsb: { label: "Forma (TSB)", color: "#15803D" },
  };

  return _mountChart(
    containerEl,
    <ChartContainer id="fitness-freshness" config={config}>
      <ComposedChart data={data} margin={{ top: 10, right: 12, left: -12, bottom: 0 }}>
        <defs>
          <linearGradient id="shadcnCtlFill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="5%" stopColor="#EE5A2B" stopOpacity={0.28} />
            <stop offset="95%" stopColor="#EE5A2B" stopOpacity={0.02} />
          </linearGradient>
        </defs>
        <CartesianGrid vertical={false} strokeDasharray="3 3" />
        <XAxis dataKey="date" tickLine={false} axisLine={false} minTickGap={28} />
        <YAxis tickLine={false} axisLine={false} width={40} />
        <ReferenceLine y={0} stroke="#A1A1AA" strokeDasharray="4 4" />
        <ChartTooltip
          content={
            <ChartTooltipContent
              labelFormatter={(_, payload) => payload?.[0]?.payload?.fullDate || ""}
              formatter={(val, name) => `${val} pts`}
            />
          }
        />
        <ChartLegend content={<ChartLegendContent />} />
        <Area
          type="monotone"
          dataKey="ctl"
          stroke="#EE5A2B"
          strokeWidth={2.4}
          fill="url(#shadcnCtlFill)"
          dot={false}
          activeDot={{ r: 4 }}
        />
        <Line
          type="monotone"
          dataKey="atl"
          stroke="#18181B"
          strokeWidth={1.8}
          dot={false}
          activeDot={{ r: 4 }}
        />
        <Line
          type="monotone"
          dataKey="tsb"
          stroke="#15803D"
          strokeWidth={1.6}
          strokeDasharray="4 3"
          dot={false}
          activeDot={{ r: 4 }}
        />
      </ComposedChart>
    </ChartContainer>
  );
}

// 2. Activity Detail Telemetry Chart (Elevation + Pace/Speed + HR + Cadence + Temp)
export function renderActivityDetailChart(containerEl, data, streamState = {}) {
  const config = {
    elev: { label: "Altitud", color: "#A1A1AA" },
    pace: { label: "Ritmo", color: "#0077CC" },
    hr: { label: "FC", color: "#E53935" },
    cadence: { label: "Cadencia", color: "#8E24AA" },
    temp: { label: "Temperatura", color: "#FB8C00" },
  };

  return _mountChart(
    containerEl,
    <ChartContainer id="activity-detail" config={config}>
      <ComposedChart data={data} margin={{ top: 10, right: 12, left: -10, bottom: 0 }}>
        <defs>
          <linearGradient id="shadcnElevFill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="5%" stopColor="#A1A1AA" stopOpacity={0.32} />
            <stop offset="95%" stopColor="#A1A1AA" stopOpacity={0.04} />
          </linearGradient>
        </defs>
        <CartesianGrid vertical={false} strokeDasharray="3 3" />
        <XAxis
          dataKey="distLabel"
          tickLine={false}
          axisLine={false}
          minTickGap={34}
        />
        <YAxis yAxisId="elev" tickLine={false} axisLine={false} width={40} unit="m" />
        <YAxis yAxisId="metric" orientation="right" hide domain={["auto", "auto"]} />
        <YAxis yAxisId="pace" orientation="right" hide reversed domain={["auto", "auto"]} />
        <ChartTooltip
          content={
            <ChartTooltipContent
              labelFormatter={(lbl) => `Km ${lbl}`}
              formatter={(val, name, item) => {
                if (item?.dataKey === "elev") return `${Math.round(val)} m`;
                if (item?.dataKey === "pace") return _fmtPace(val);
                if (item?.dataKey === "hr") return `${Math.round(val)} ppm`;
                if (item?.dataKey === "cadence") return `${Math.round(val)} ppm`;
                if (item?.dataKey === "temp") return `${Number(val).toFixed(1)} °C`;
                return val;
              }}
            />
          }
        />
        <Area
          yAxisId="elev"
          type="monotone"
          dataKey="elev"
          stroke="#71717A"
          strokeWidth={1.4}
          fill="url(#shadcnElevFill)"
          dot={false}
          connectNulls
        />
        {streamState.pace && (
          <Line
            yAxisId="pace"
            type="monotone"
            dataKey="pace"
            stroke="#0077CC"
            strokeWidth={2}
            dot={false}
            connectNulls
          />
        )}
        {streamState.hr && (
          <Line
            yAxisId="metric"
            type="monotone"
            dataKey="hr"
            stroke="#E53935"
            strokeWidth={2}
            dot={false}
            connectNulls
          />
        )}
        {streamState.cadence && (
          <Line
            yAxisId="metric"
            type="monotone"
            dataKey="cadence"
            stroke="#8E24AA"
            strokeWidth={1.8}
            dot={false}
            connectNulls
          />
        )}
        {streamState.temp && (
          <Line
            yAxisId="metric"
            type="monotone"
            dataKey="temp"
            stroke="#FB8C00"
            strokeWidth={1.8}
            dot={false}
            connectNulls
          />
        )}
      </ComposedChart>
    </ChartContainer>
  );
}

// 3. Wellness Sleep Chart (Duration Bars + Sleep Score Line)
export function renderWellnessSleepChart(containerEl, history) {
  const data = (history || []).map((d) => ({
    date: _fmtShortDate(d.date),
    fullDate: d.date,
    sleepHours: d.sleep_total_sec ? Math.round((Number(d.sleep_total_sec) / 3600) * 10) / 10 : null,
    sleepScore: d.sleep_score != null ? Math.round(Number(d.sleep_score)) : null,
    complete: d.day_status === "complete",
  }));

  const config = {
    sleepHours: { label: "Horas de sueño", color: "#0066B3" },
    sleepScore: { label: "Puntuación", color: "#EE5A2B" },
  };

  return _mountChart(
    containerEl,
    <ChartContainer id="wellness-sleep" config={config}>
      <ComposedChart data={data} margin={{ top: 10, right: 8, left: -14, bottom: 0 }}>
        <CartesianGrid vertical={false} strokeDasharray="3 3" />
        <XAxis dataKey="date" tickLine={false} axisLine={false} minTickGap={18} />
        <YAxis yAxisId="hours" domain={[0, 10]} tickLine={false} axisLine={false} width={36} unit="h" />
        <YAxis yAxisId="score" orientation="right" domain={[0, 100]} tickLine={false} axisLine={false} width={32} />
        <ReferenceLine yAxisId="hours" y={7} stroke="#15803D" strokeDasharray="4 4" />
        <ChartTooltip
          content={
            <ChartTooltipContent
              labelFormatter={(_, p) => p?.[0]?.payload?.fullDate || ""}
              formatter={(val, name, item) =>
                item?.dataKey === "sleepHours" ? `${val} h` : `${val}/100`
              }
            />
          }
        />
        <ChartLegend content={<ChartLegendContent />} />
        <Bar yAxisId="hours" dataKey="sleepHours" radius={[5, 5, 0, 0]} maxBarSize={24}>
          {data.map((entry, idx) => (
            <Cell
              key={`sleep-${idx}`}
              fill="#0066B3"
              fillOpacity={entry.complete ? 0.9 : 0.45}
            />
          ))}
        </Bar>
        <Line
          yAxisId="score"
          type="monotone"
          dataKey="sleepScore"
          stroke="#EE5A2B"
          strokeWidth={2.2}
          dot={{ r: 3, fill: "#EE5A2B" }}
          connectNulls
        />
      </ComposedChart>
    </ChartContainer>
  );
}

// 4. Wellness Steps Chart (Daily Steps vs Goal)
export function renderWellnessStepsChart(containerEl, history) {
  const data = (history || []).map((d) => ({
    date: _fmtShortDate(d.date),
    fullDate: d.date,
    steps: d.steps != null ? Number(d.steps) : null,
    goal: Number(d.step_goal || 10000),
    complete: d.day_status === "complete",
  }));

  const avgGoal = data.length
    ? Math.round(data.reduce((a, b) => a + b.goal, 0) / data.length)
    : 10000;

  const config = {
    steps: { label: "Pasos", color: "#EE5A2B" },
  };

  return _mountChart(
    containerEl,
    <ChartContainer id="wellness-steps" config={config}>
      <BarChart data={data} margin={{ top: 10, right: 10, left: -6, bottom: 0 }}>
        <CartesianGrid vertical={false} strokeDasharray="3 3" />
        <XAxis dataKey="date" tickLine={false} axisLine={false} minTickGap={18} />
        <YAxis
          tickLine={false}
          axisLine={false}
          width={44}
          tickFormatter={(v) => (v >= 1000 ? `${Math.round(v / 1000)}k` : v)}
        />
        <ReferenceLine y={avgGoal} stroke="#15803D" strokeDasharray="4 4" />
        <ChartTooltip
          content={
            <ChartTooltipContent
              labelFormatter={(_, p) => p?.[0]?.payload?.fullDate || ""}
              formatter={(val, name, item) => {
                const g = item?.payload?.goal || 10000;
                return `${Number(val).toLocaleString("es-ES")} / ${g.toLocaleString("es-ES")}`;
              }}
            />
          }
        />
        <Bar dataKey="steps" radius={[5, 5, 0, 0]} maxBarSize={24}>
          {data.map((entry, idx) => (
            <Cell
              key={`step-${idx}`}
              fill={entry.steps != null && entry.steps >= entry.goal ? "#15803D" : "#EE5A2B"}
              fillOpacity={entry.complete ? 0.92 : 0.5}
            />
          ))}
        </Bar>
      </BarChart>
    </ChartContainer>
  );
}

// 5. Wellness Recovery Chart (HRV vs 28d Personal Normal Band)
export function renderWellnessRecoveryChart(containerEl, history, baselines = {}) {
  const data = (history || []).map((d) => ({
    date: _fmtShortDate(d.date),
    fullDate: d.date,
    hrv: d.hrv_last_night != null && Number(d.hrv_last_night) > 0 ? Math.round(Number(d.hrv_last_night)) : null,
    rhr: d.resting_hr != null && Number(d.resting_hr) > 0 ? Math.round(Number(d.resting_hr)) : null,
  }));

  const baseVal = baselines?.recovery?.hrv_baseline_28d ?? null;
  const stdVal = baselines?.recovery?.hrv_std_28d || 4;
  const bandLow = baseVal != null ? Math.round((baseVal - stdVal * 0.75) * 10) / 10 : null;
  const bandHigh = baseVal != null ? Math.round((baseVal + stdVal * 0.75) * 10) / 10 : null;

  const config = {
    hrv: { label: "HRV nocturna", color: "#EE5A2B" },
    rhr: { label: "FC reposo", color: "#0066B3" },
  };

  return _mountChart(
    containerEl,
    <ChartContainer id="wellness-recovery" config={config}>
      <ComposedChart data={data} margin={{ top: 10, right: 10, left: -12, bottom: 0 }}>
        <CartesianGrid vertical={false} strokeDasharray="3 3" />
        <XAxis dataKey="date" tickLine={false} axisLine={false} minTickGap={18} />
        <YAxis yAxisId="hrv" domain={["auto", "auto"]} tickLine={false} axisLine={false} width={38} unit="ms" />
        <YAxis yAxisId="rhr" orientation="right" hide domain={["auto", "auto"]} />
        {bandLow != null && bandHigh != null && (
          <ReferenceArea
            yAxisId="hrv"
            y1={bandLow}
            y2={bandHigh}
            fill="#EE5A2B"
            fillOpacity={0.12}
            strokeOpacity={0}
          />
        )}
        {baseVal != null && (
          <ReferenceLine yAxisId="hrv" y={baseVal} stroke="#EE5A2B" strokeDasharray="3 3" />
        )}
        <ChartTooltip
          content={
            <ChartTooltipContent
              labelFormatter={(_, p) => p?.[0]?.payload?.fullDate || ""}
              formatter={(val, name, item) =>
                item?.dataKey === "hrv" ? `${val} ms` : `${val} ppm`
              }
            />
          }
        />
        <ChartLegend content={<ChartLegendContent />} />
        <Line
          yAxisId="hrv"
          type="monotone"
          dataKey="hrv"
          stroke="#EE5A2B"
          strokeWidth={2.4}
          dot={{ r: 3.5, fill: "#EE5A2B" }}
          connectNulls
        />
        <Line
          yAxisId="rhr"
          type="monotone"
          dataKey="rhr"
          stroke="#0066B3"
          strokeWidth={1.8}
          strokeDasharray="4 3"
          dot={false}
          connectNulls
        />
      </ComposedChart>
    </ChartContainer>
  );
}
