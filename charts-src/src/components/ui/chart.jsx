import * as React from "react";
import * as RechartsPrimitive from "recharts";

const ChartContext = React.createContext(null);

export function useChart() {
  const context = React.useContext(ChartContext);
  if (!context) {
    throw new Error("useChart must be used within a <ChartContainer />");
  }
  return context;
}

export const ChartStyle = ({ id, config }) => {
  const colorConfig = Object.entries(config || {}).filter(
    ([, itemConfig]) => itemConfig && (itemConfig.theme || itemConfig.color)
  );
  if (!colorConfig.length) return null;

  const cssVars = colorConfig
    .map(([key, itemConfig]) => {
      const color = itemConfig.color || (itemConfig.theme && itemConfig.theme.light);
      return color ? `  --color-${key}: ${color};` : null;
    })
    .filter(Boolean)
    .join("\n");

  if (!cssVars) return null;

  return (
    <style
      dangerouslySetInnerHTML={{
        __html: `[data-chart="${id}"] {\n${cssVars}\n}`,
      }}
    />
  );
};

export const ChartContainer = React.forwardRef(
  ({ id, className = "", children, config = {}, ...props }, ref) => {
    const uniqueId = React.useId();
    const chartId = `chart-${id || uniqueId.replace(/:/g, "")}`;

    return (
      <ChartContext.Provider value={{ config }}>
        <div
          data-chart={chartId}
          ref={ref}
          className={`shadcn-chart-container ${className}`.trim()}
          {...props}
        >
          <ChartStyle id={chartId} config={config} />
          <RechartsPrimitive.ResponsiveContainer width="100%" height="100%">
            {children}
          </RechartsPrimitive.ResponsiveContainer>
        </div>
      </ChartContext.Provider>
    );
  }
);
ChartContainer.displayName = "ChartContainer";

export const ChartTooltip = RechartsPrimitive.Tooltip;

export const ChartTooltipContent = React.forwardRef(
  (
    {
      active,
      payload,
      className = "",
      indicator = "dot",
      hideLabel = false,
      label,
      labelFormatter,
      formatter,
      nameKey,
      labelKey,
    },
    ref
  ) => {
    const { config } = useChart();

    if (!active || !payload || !payload.length) return null;

    const item0 = payload[0];
    const key0 = `${labelKey || item0?.dataKey || item0?.name || "value"}`;
    const itemConfig0 = config[key0] || {};
    const rawLabel = !labelKey && typeof label === "string" ? config[label]?.label || label : itemConfig0.label || label;
    const formattedLabel = labelFormatter ? labelFormatter(rawLabel, payload) : rawLabel;

    return (
      <div ref={ref} className={`shadcn-chart-tooltip ${className}`.trim()}>
        {!hideLabel && formattedLabel != null && (
          <div className="shadcn-chart-tooltip-label">{formattedLabel}</div>
        )}
        <div className="shadcn-chart-tooltip-items">
          {payload.map((item, idx) => {
            const key = `${nameKey || item.name || item.dataKey || "value"}`;
            const itemConfig = config[key] || {};
            const indicatorColor = item.color || item.payload?.fill || itemConfig.color || "#EE5A2B";
            const displayName = itemConfig.label || item.name || key;
            const displayVal = formatter
              ? formatter(item.value, displayName, item, idx, item.payload)
              : (typeof item.value === "number" ? item.value.toLocaleString("es-ES") : item.value);

            return (
              <div key={`${key}-${idx}`} className="shadcn-chart-tooltip-row">
                <span className="shadcn-chart-tooltip-left">
                  <span
                    className={`shadcn-chart-indicator shadcn-chart-indicator--${indicator}`}
                    style={{ backgroundColor: indicatorColor }}
                  />
                  <span className="shadcn-chart-tooltip-name">{displayName}</span>
                </span>
                <span className="shadcn-chart-tooltip-val tabular-num">{displayVal}</span>
              </div>
            );
          })}
        </div>
      </div>
    );
  }
);
ChartTooltipContent.displayName = "ChartTooltipContent";

export const ChartLegend = RechartsPrimitive.Legend;

export const ChartLegendContent = React.forwardRef(
  ({ className = "", payload, verticalAlign = "bottom", nameKey }, ref) => {
    const { config } = useChart();
    if (!payload || !payload.length) return null;

    return (
      <div
        ref={ref}
        className={`shadcn-chart-legend ${verticalAlign === "top" ? "is-top" : "is-bottom"} ${className}`.trim()}
      >
        {payload.map((item, idx) => {
          const key = `${nameKey || item.dataKey || "value"}`;
          const itemConfig = config[key] || {};
          return (
            <div key={`${key}-${idx}`} className="shadcn-chart-legend-item">
              <span
                className="shadcn-chart-legend-dot"
                style={{ backgroundColor: item.color || itemConfig.color }}
              />
              <span>{itemConfig.label || item.value}</span>
            </div>
          );
        })}
      </div>
    );
  }
);
ChartLegendContent.displayName = "ChartLegendContent";
