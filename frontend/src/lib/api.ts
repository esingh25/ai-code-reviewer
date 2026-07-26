/**
 * Thin fetch wrapper around the FastAPI backend.
 *
 * Base URL comes from `VITE_API_BASE_URL` at build time, defaulting to
 * http://localhost:8000 for local dev. CORS is wired on the backend for
 * the Vite dev origin only — see `app/main.py`.
 */

const BASE_URL =
  (import.meta.env.VITE_API_BASE_URL as string | undefined) ??
  "http://localhost:8000";

export type Severity = "critical" | "major" | "minor" | "pass";
export type Category = "security" | "architecture" | "quality";

export interface RepoStat {
  repo_full_name: string;
  review_count: number;
  last_reviewed_at: string;
}

export interface StoredReviewComment {
  id: number;
  file: string;
  line: number;
  category: Category;
  severity: "critical" | "major" | "minor";
  message: string;
  suggestion?: string | null;
}

export interface StoredReview {
  id: number;
  repo_full_name: string;
  pr_number: number;
  head_sha: string;
  summary: string;
  severity: Severity;
  model_version: string;
  processing_time_ms?: number | null;
  created_at: string;
  comments: StoredReviewComment[];
}

export interface DailySeverityCounts {
  date: string;
  critical: number;
  major: number;
  minor: number;
  pass: number;
}

export interface CategoryCount {
  category: Category;
  count: number;
}

export interface RepoStats {
  repo_full_name: string;
  window_days: number;
  total_reviews: number;
  by_day: DailySeverityCounts[];
  by_category: CategoryCount[];
}

async function getJson<T>(path: string): Promise<T> {
  const resp = await fetch(`${BASE_URL}${path}`);
  if (!resp.ok) {
    throw new Error(`${resp.status} ${resp.statusText}: ${await resp.text()}`);
  }
  return (await resp.json()) as T;
}

export const api = {
  listRepos: () => getJson<RepoStat[]>("/repos"),
  listReviewsForRepo: (repo: string, limit = 25) =>
    getJson<StoredReview[]>(
      `/reviews?repo=${encodeURIComponent(repo)}&limit=${limit}`,
    ),
  getRepoStats: (repo: string, days = 30) =>
    getJson<RepoStats>(
      `/stats?repo=${encodeURIComponent(repo)}&days=${days}`,
    ),
};
