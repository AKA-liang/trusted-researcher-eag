# Prototype Instructions

Run the local server yourself and open the preview in the browser available to this environment. Do not give the user server-start instructions when you can run it.

Before making substantial visual changes, use the Product Design plugin's `get-context` skill when the visual source is unclear or no longer matches the current goal. When the user gives durable prototype-specific design feedback, preferences, or decisions, record them in `AGENTS.md`.

When implementing from a selected generated mock, treat that image as the source of truth for layout, component anatomy, density, spacing, color, typography, visible content, and hierarchy.

## Approved direction

- The selected source of truth is the attached “信号棱镜” desktop mockup (1440 × 1024).
- Preserve the deep ink-blue palette, left-to-right evidence refraction, right-side live activity rail, and bottom research-stage timeline.
- The page must be meaningfully dynamic: source particles flow into the prism, evidence streams refract outward, conflicts pulse in amber, and the active research stage visibly advances.
- Motion must remain readable, support pause/resume, and respect `prefers-reduced-motion`.
- Backend integration and live local testing were approved on 2026-07-23.
- Keep the HTTP layer thin: project existing `TaskStore` records and audit events without coupling visual components to backend domain models.
- Never report pause/resume as successful until the research engine exposes a cooperative control point.
- Product information architecture must follow persisted backend artifacts: task overview, Claim-to-Evidence library, append-only audit timeline, and verified JSON/Markdown report. Do not ship decorative navigation items.
- Keep the approved demo as the zero-network default; only enable live snapshot/SSE mode when an API base URL and task ID are explicitly configured.
