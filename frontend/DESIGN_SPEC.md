# 信号棱镜设计系统

## Source of truth

- Desktop mockup: `C:\Users\ADMINI~1\AppData\Local\Temp\codex-clipboard-8e21a525-050e-491f-b352-f92744e0800f.png`
- Native frame: 1440 × 1024
- Primary state: active research task, evidence construction stage

## Visual tokens

- Canvas: `#020817`
- Raised surface: `#071226`
- Primary text: `#f5f8ff`
- Secondary text: `#8b96aa`
- Evidence blue: `#1687ff`
- Cyan: `#56c8ff`
- Analysis violet: `#8b63ff`
- Conflict amber: `#ffab3d`
- Verified green: `#24c58b`
- Borders: `rgba(130, 164, 214, 0.13)`
- Radius: 10–16px; controls are compact, not pill-heavy

## Typography

- UI: Inter-style system sans, with `PingFang SC`, `Microsoft YaHei`, and system fallbacks.
- Task title: 28–32px, 600–650 weight, compact leading.
- Main UI labels: 14–16px.
- Meta and live rail: 12–13px.

## Layout

- 66px header.
- Main content: fluid workbench plus 286px activity rail.
- Workbench: task header, full-bleed signal stage, bottom process rail.
- Signal stage: source column → central prism → outcome lanes.

## Motion

- Canvas particle ribbons continuously travel left-to-right.
- Prism breathes and tilts subtly with pointer parallax.
- Outcome nodes pulse at different frequencies; conflict uses restrained amber.
- Timeline active stage carries a traveling energy ring.
- Pause/resume freezes all nonessential motion.
- Reduced-motion mode renders a stable evidence graph.

## Core interactions

- Pause/resume research.
- Review and edit research-scope dimensions in a modal.
- Select a source lane to isolate its evidence stream.
- Hover/focus outcome lanes and live events.
- Navigation and timeline controls expose clear selected states.
