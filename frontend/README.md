# AI Code Reviewer — Dashboard

Small React + Vite + TypeScript dashboard for the AI Code Reviewer backend.
Shows review history, severity-over-time, and most common categories per repo.

## Run

```bash
cd frontend
npm install
npm run dev
```

Then open http://localhost:5173. The dev server expects the FastAPI backend on
http://localhost:8000 (override with `VITE_API_BASE_URL=...`).

## Build

```bash
npm run build
```

Outputs static assets to `dist/`. Drop them behind any CDN or serve them from
nginx in front of the FastAPI app.
