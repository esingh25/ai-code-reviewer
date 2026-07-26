import {
  Area,
  AreaChart,
  CartesianGrid,
  Legend,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import type { DailySeverityCounts } from "../lib/api";

/**
 * Stacked area chart of severity buckets per day. We stack rather than
 * line-overlay so the eye reads "total volume" easily and the relative mix
 * stays visible.
 *
 * Colors are picked to be roughly semantic — red for critical, orange for
 * major, yellow for minor, green for pass — and to stay legible if
 * displayed in grayscale (decreasing luminance from pass → critical).
 */

const COLORS = {
  critical: "#dc2626",
  major: "#ea580c",
  minor: "#ca8a04",
  pass: "#16a34a",
};

export function SeverityOverTimeChart({
  data,
}: {
  data: DailySeverityCounts[] | null;
}) {
  if (data === null) return <div className="muted">Loading…</div>;
  if (data.length === 0) return <div className="muted">No data.</div>;

  // Show only short dates (MM-DD) on the x-axis to avoid crowding.
  const trimmed = data.map((d) => ({ ...d, label: d.date.slice(5) }));

  return (
    <ResponsiveContainer width="100%" height={240}>
      <AreaChart data={trimmed} margin={{ top: 8, right: 16, left: 0, bottom: 0 }}>
        <CartesianGrid strokeDasharray="3 3" stroke="#e5e7eb" />
        <XAxis dataKey="label" tick={{ fontSize: 11 }} />
        <YAxis allowDecimals={false} tick={{ fontSize: 11 }} />
        <Tooltip />
        <Legend wrapperStyle={{ fontSize: 12 }} />
        <Area
          type="monotone"
          dataKey="pass"
          stackId="1"
          stroke={COLORS.pass}
          fill={COLORS.pass}
          fillOpacity={0.6}
        />
        <Area
          type="monotone"
          dataKey="minor"
          stackId="1"
          stroke={COLORS.minor}
          fill={COLORS.minor}
          fillOpacity={0.6}
        />
        <Area
          type="monotone"
          dataKey="major"
          stackId="1"
          stroke={COLORS.major}
          fill={COLORS.major}
          fillOpacity={0.6}
        />
        <Area
          type="monotone"
          dataKey="critical"
          stackId="1"
          stroke={COLORS.critical}
          fill={COLORS.critical}
          fillOpacity={0.7}
        />
      </AreaChart>
    </ResponsiveContainer>
  );
}
