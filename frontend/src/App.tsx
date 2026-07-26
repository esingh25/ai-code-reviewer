import { useEffect, useState } from "react";
import { api, type RepoStat, type RepoStats, type StoredReview } from "./lib/api";
import { ReviewHistory } from "./components/ReviewHistory";
import { SeverityOverTimeChart } from "./components/SeverityOverTimeChart";
import { CategoryBreakdownChart } from "./components/CategoryBreakdownChart";

export function App() {
  const [repos, setRepos] = useState<RepoStat[] | null>(null);
  const [selectedRepo, setSelectedRepo] = useState<string | null>(null);
  const [reviews, setReviews] = useState<StoredReview[] | null>(null);
  const [stats, setStats] = useState<RepoStats | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Load repos once, auto-select the first one.
  useEffect(() => {
    api
      .listRepos()
      .then((rs) => {
        setRepos(rs);
        if (rs.length > 0 && selectedRepo === null) {
          setSelectedRepo(rs[0].repo_full_name);
        }
      })
      .catch((e: Error) => setError(e.message));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Reload reviews + stats whenever the selected repo changes.
  useEffect(() => {
    if (!selectedRepo) return;
    setReviews(null);
    setStats(null);
    Promise.all([
      api.listReviewsForRepo(selectedRepo, 25),
      api.getRepoStats(selectedRepo, 30),
    ])
      .then(([rs, st]) => {
        setReviews(rs);
        setStats(st);
      })
      .catch((e: Error) => setError(e.message));
  }, [selectedRepo]);

  return (
    <div className="app">
      <header className="app__header">
        <h1>AI Code Reviewer</h1>
        <RepoSelector
          repos={repos}
          value={selectedRepo}
          onChange={setSelectedRepo}
        />
      </header>

      {error && <div className="error">Error: {error}</div>}

      {!repos && !error && <div className="muted">Loading repos…</div>}
      {repos && repos.length === 0 && (
        <EmptyState />
      )}

      {selectedRepo && (
        <main className="app__main">
          <section className="stats-grid">
            <div className="card">
              <h2>Severity over the last 30 days</h2>
              <SeverityOverTimeChart data={stats?.by_day ?? null} />
            </div>
            <div className="card">
              <h2>Top categories</h2>
              <CategoryBreakdownChart data={stats?.by_category ?? null} />
            </div>
            <div className="card stat-card">
              <div className="stat-card__label">Reviews in window</div>
              <div className="stat-card__value">
                {stats?.total_reviews ?? "—"}
              </div>
            </div>
          </section>

          <section className="card">
            <h2>Recent reviews</h2>
            <ReviewHistory reviews={reviews} />
          </section>
        </main>
      )}
    </div>
  );
}

function RepoSelector({
  repos,
  value,
  onChange,
}: {
  repos: RepoStat[] | null;
  value: string | null;
  onChange: (repo: string) => void;
}) {
  if (!repos || repos.length === 0) {
    return <span className="muted">no repos yet</span>;
  }
  return (
    <select
      className="repo-selector"
      value={value ?? ""}
      onChange={(e) => onChange(e.target.value)}
    >
      {repos.map((r) => (
        <option key={r.repo_full_name} value={r.repo_full_name}>
          {r.repo_full_name} ({r.review_count})
        </option>
      ))}
    </select>
  );
}

function EmptyState() {
  return (
    <div className="empty">
      <h2>No reviews yet</h2>
      <p>
        Point a repo's webhook at <code>POST /webhooks/github</code> and open a
        pull request — reviews will appear here as they're processed.
      </p>
    </div>
  );
}
