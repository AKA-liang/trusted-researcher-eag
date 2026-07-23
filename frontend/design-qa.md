# Design QA — 信号棱镜动态研究工作台

## Visual truth and comparison setup

- Accepted visual truth: `C:\Users\ADMINI~1\AppData\Local\Temp\codex-clipboard-8e21a525-050e-491f-b352-f92744e0800f.png`
- Final desktop implementation capture: `C:\kaifa\opencode\search\frontend\qa-desktop-final.png`
- Final tablet capture: `C:\kaifa\opencode\search\frontend\qa-tablet-final.png`
- Final mobile capture: `C:\kaifa\opencode\search\frontend\qa-mobile-final.png`
- Browser-rendered implementation: `http://localhost:4173/`
- Primary comparison viewport: 1440 × 1024, default research-running state.
- Responsive checks: 820 × 1180 and 390 × 844.

The approved source and the final desktop screenshot were inspected together in one full-view comparison. Focused inspection covered the header/task summary, source-to-prism-to-output flow, activity rail, bottom stage rail, and the mobile/tablet adaptations.

The final desktop alignment pass also used the annotated review capture `C:\Users\ADMINI~1\AppData\Local\Temp\codex-clipboard-4c8a044f-5fd1-41ca-933a-7fa61b7e33b0.png` to verify the four requested corrections.

## Mandatory comparison passes

1. **Layout and spacing — passed.** Header, task summary, three-part evidence flow, right activity rail, and six-step bottom rail preserve the source hierarchy. The final desktop stage is 1086 px wide and terminates before the 286 px activity rail; no output content overlaps the rail. The bottom rail intentionally spans the full 1396 px interior width, matching the approved composition.
2. **Typography and copy — passed.** The above-the-fold navigation, title, metadata, action labels, source labels, output labels, activity labels, and stage labels match the approved copy. The implementation uses the platform Chinese sans-serif stack with source-like weights, scale, and line wrapping.
3. **Colors and surfaces — passed.** Ink-blue canvas, electric blue and violet streams, amber conflict state, restrained borders, glows, and disabled-state contrast map to the approved palette. Cards remain quiet and translucent rather than generic elevated panels.
4. **Image and icon fidelity — passed.** A transparent generated prism and matching transparent brand mark replace placeholder/CSS illustration shortcuts. Phosphor outline icons supply a consistent stroke family for product controls and status states. No custom SVG substitutes are used.
5. **Motion and behavior — passed.** Canvas particles travel from source lanes into the prism and refract toward outcome lanes; the prism breathes and responds to pointer position; activity/state accents pulse. Pause/resume freezes and restores motion. `prefers-reduced-motion` disables nonessential animation.
6. **Responsiveness — passed.** Desktop has no horizontal or vertical document overflow at 1440 × 1024. Tablet and mobile reflow the prism, outcomes, horizontally scrollable sources, stage rail, and activity feed without overlap or clipped controls. Mobile navigation occupies a dedicated second header row.
7. **Accessibility and semantics — passed.** Main regions, navigation, complementary activity, dialog, buttons, pressed states, labels, and image alt text are exposed in the browser semantic snapshot. Tap targets, keyboard-native controls, visible focus styling, contrast, and reduced-motion handling are present.

## Above-the-fold copy diff

No material copy difference. The final implementation preserves “可信研究员”, “研究任务 / 证据库 / 更新追踪”, the full research question, “正在交叉验证 · 42 个来源 · 11 个独立来源 · 2026-07-21”, “审阅研究范围”, and “暂停研究”.

## Interaction and console verification

- Pause → “继续研究” → resume: passed.
- Open research-scope dialog, toggle “用户口碑与样本偏差”, confirm, and close: passed.
- Select “官方文档” source and verify `aria-pressed=true`, then clear selection: passed.
- Desktop semantic snapshot: all primary regions and controls present.
- Browser console: no error-level messages; only Vite connection and React development informational messages.
- Production build: passed with Vite 6.4.2.

## Iteration history and resolved findings

- **P1 / layout:** the full-width stage rail initially enlarged the workbench grid, pushing outcomes under the activity panel. Fixed by removing the rail from grid sizing while retaining its full-width visual span.
- **P1 / image fidelity:** the early central geometry did not match the tall faceted prism closely enough. Fixed with a purpose-generated transparent prism asset and corrected scaling.
- **P2 / motion density:** the initial evidence streams were too sparse. Fixed by increasing incoming/outgoing strand counts, particle highlights, and lane-specific color separation.
- **P2 / responsiveness:** the initial narrow-screen layout overlapped navigation, prism, outcomes, and sources. Fixed with a two-row mobile header and ordered vertical stage flow; verified at 390 × 844 and 820 × 1180.
- **P1 / short desktop height:** at 1912 × 914 the fixed-height activity panel intersected the viewport-anchored stage rail by 77 px. Fixed by preserving the approved 958 px workbench composition height and allowing short desktop viewports to scroll; the final measured gap is 33 px.
- **P2 / mobile visual hierarchy:** the first responsive pass left the central prism at roughly 353 × 393 px, pushing the four outcome summaries to the bottom edge of a 390 × 844 viewport. The compact layout now uses a roughly 279 × 295 px prism, a matching mobile canvas convergence point, concise two-column outcomes, and exposes the source carousel within the first screen.
- **P1 / evidence-lane alignment:** incoming and outgoing curves previously used fixed percentage anchors, so they drifted away from source rows and outcome icons at wide desktop sizes. The canvas now measures every rendered lane/icon center on resize and uses those exact coordinates; the five source streams and four outcome streams are aligned in both 1440 px and 1912 px desktop captures.
- **P2 / desktop annotation pass:** “来源流入” and “证据折射” now align with their respective icon columns, desktop actions moved 84 px left, and the live activity panel moved 25 px upward. The prism was enlarged and raised to closely match the accepted 1440 px silhouette, while the canvas convergence point now follows its measured center.

## Remaining intentional deviations

- P3 only: the generated prism has slightly different internal facet highlights than the static concept, while preserving its silhouette, palette, transparency, and visual role.
- P3 only: the still reference cannot encode motion; the implementation adds restrained continuous streams, breathing, parallax, live pulses, and interaction feedback as requested.

No material P0, P1, or P2 mismatches remain.

final result: passed
