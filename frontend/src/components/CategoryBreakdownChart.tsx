import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import type { CategoryCount } from "../lib/api";

const COLORS: Record<string, string> = {
  security: "#dc2626",
  architecture: "#2563eb",
  quality: "#0891b2",
};

export function CategoryBreakdownChart({
  data,
}: {
  data: CategoryCount[] | null;
}) {
  if (data === null) return <div className="muted">Loading…</div>;
  if (data.length === 0) return <div className="muted">No comments yet.</div>;

  return (
    <ResponsiveContainer width="100%" height={240}>
      <BarChart data={data} margin={{ top: 8, right: 16, left: 0, bottom: 0 }}>
        <CartesianGrid strokeDasharray="3 3" stroke="#e5e7eb" />
        <XAxis dataKey="category" tick={{ fontSize: 12 }} />
        <YAxis allowDecimals={false} tick={{ fontSize: 11 }} />
        <Tooltip />
        <Bar dataKey="count" radius={[4, 4, 0, 0]}>
          {data.map((d) => (
            <Cell key={d.category} fill={COLORS[d.category] ?? "#64748b"} />
          ))}
        </Bar>
      </BarChart>
    </ResponsiveContainer>
  );
}
