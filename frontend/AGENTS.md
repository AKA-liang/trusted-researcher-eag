# Prototype Instructions

Run the local server yourself and open the preview in the browser available to this environment. Do not give the user server-start instructions when you can run it.

Before making substantial visual changes, use the Product Design plugin's `get-context` skill when the visual source is unclear or no longer matches the current goal. When the user gives durable prototype-specific design feedback, preferences, or decisions, record them in `AGENTS.md`.

When implementing from a selected generated mock, treat that image as the source of truth for layout, component anatomy, density, spacing, color, typography, visible content, and hierarchy.

## Approved direction

- The selected source of truth is the attached “信号棱镜” desktop mockup (1440 × 1024).
- Preserve the deep ink-blue palette, left-to-right evidence refraction, right-side live activity rail, and bottom research-stage timeline.
- The page must be meaningfully dynamic: source particles flow into the prism, evidence streams refract outward, conflicts pulse in amber, and the active research stage visibly advances.
- Motion must remain readable, support pause/resume, and respect `prefers-reduced-motion`.
- Backend integration is now approved, but must remain contract-first while the Python backend is changing.
- Do not modify the Python backend or run requests against a real backend until the user explicitly approves live testing.
- Keep the approved demo as the zero-network default; only enable live snapshot/SSE mode when an API base URL and task ID are explicitly configured.
