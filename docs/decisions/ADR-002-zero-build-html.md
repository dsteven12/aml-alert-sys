# ADR-002: Zero-Build Single HTML File vs. React/Vite Frontend

## Status
Accepted

## Date
2026-12-15

## Context
The BSA Analyst Console must launch directly from `python run_all.py --serve` with zero Node.js build steps, while providing a typed Rule Builder, case dossier drawer, and guided tour.

## Decision
Serve a single self-contained `static/index.html` file directly from FastAPI `GET /` using semantic CSS tokens and vanilla JavaScript.

## Alternatives Considered

### React + Vite SPA
- Pros: Component bundling and TypeScript compile-time checks.
- Cons: Requires `npm install`, Node runtime, and a separate build step before serving.
- Rejected: Breaks zero-build startup and complicates single-command local verification.

## Consequences
- Instant startup from `uvicorn` with no `node_modules` or bundler toolchain.
- All UI state and views live in one file (`static/index.html`), kept organized via focused tab renderers and explicit DOM escaping (`esc()`).
