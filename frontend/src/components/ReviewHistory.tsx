import type { Severity, StoredReview } from "../lib/api";

const SEVERITY_LABEL: Record<Severity, string> = {
  critical: "Critical",
  major: "Major",
  minor: "Minor",
  pass: "Pass",
};

export function ReviewHistory({
  reviews,
}: {
  reviews: StoredReview[] | null;
}) {
  if (reviews === null) return <div className="muted">Loading…</div>;
  if (reviews.length === 0)
    return <div className="muted">No reviews stored for this repo.</div>;

  return (
    <table className="reviews">
      <thead>
        <tr>
          <th>When</th>
          <th>PR</th>
          <th>Severity</th>
          <th>Comments</th>
          <th>Model</th>
          <th>Time</th>
        </tr>
      </thead>
      <tbody>
        {reviews.map((r) => (
          <tr key={r.id}>
            <td className="muted">{formatRelative(r.created_at)}</td>
            <td>
              <a
                href={`https://github.com/${r.repo_full_name}/pull/${r.pr_number}`}
                target="_blank"
                rel="noreferrer"
              >
                #{r.pr_number}
              </a>
            </td>
            <td>
              <span className={`badge badge--${r.severity}`}>
                {SEVERITY_LABEL[r.severity]}
              </span>
            </td>
            <td>{r.comments.length}</td>
            <td className="muted mono">{r.model_version}</td>
            <td className="muted">
              {r.processing_time_ms != null
                ? `${(r.processing_time_ms / 1000).toFixed(1)}s`
                : "—"}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function formatRelative(iso: string): string {
  const then = new Date(iso).getTime();
  const seconds = Math.round((Date.now() - then) / 1000);
  if (seconds < 60) return "just now";
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`;
  return `${Math.round(seconds / 86400)}d ago`;
}
