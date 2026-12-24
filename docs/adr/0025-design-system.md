# ADR 0025: One design system for the web app

- **Status:** accepted
- **Date:** 2026-12-24
- **Phase:** 8 (SaaS polish)

## Context

The frontend was styled with Tailwind's default palettes picked per
component: slate for text and borders, emerald, amber and red for status,
and one-off sizes. Nothing tied a colour to a meaning, so the same idea
(a warning, a border, secondary text) looked slightly different on each
page. VendorIQ is used to approve or reject suppliers: the interface has
to read as calm, consistent and precise, and a status must never be
ambiguous.

The owner chose Vercel's Geist design system as the reference. Geist's
published guidance gives principles and meanings (a 10-step gray scale
where each step has one job, semantic colours, a small set of radii,
translucent shadows, notes and badges, copy rules) but not exact values,
and its brand is Vercel's. We adopt the principles and define our own
values.

## Decision

### Tokens

`frontend/src/index.css` defines the tokens as CSS variables (`R G B`,
so Tailwind can add opacity); `frontend/tailwind.config.js` names them.

| Scale | Steps | Meaning |
|---|---|---|
| `background` | 100, 200 | Page and card surface; 200 for secondary areas (table headers, quoted text) |
| `gray` | 100–300 | Component backgrounds: default, hover, active |
| | 400–600 | Borders: default, hover, active |
| | 700–800 | Solid marks (icons, dots) and their hover |
| | 900 | Secondary text, 6.4:1 on white |
| | 1000 | Primary text and the primary button |
| `green`, `amber`, `red`, `blue` | 100, 200, 400, 700, 900, 1000 | Background, hover background, border, solid mark, text, strong text |

Green means clear or verified, amber needs attention, red is a failure or
a match, blue is information or a focus ring. Every text pairing meets
WCAG AA (4.5:1). Colour never carries meaning alone: each status has
words, and notes have an icon.

`theme.colors` is **replaced**, not extended. Tailwind's own palettes
don't exist, so a stray `text-slate-600` would compile to nothing and the
element would silently lose its colour. `src/designTokens.test.ts` scans
every source file and fails on any colour class outside the tokens (it
was checked by planting `text-slate-600` in a component: the test
failed and named the file).

Radii are 6px for controls and 12px for cards and menus; shadows are
light and translucent, and each surface draws its border once.

### Type

Geist Sans and Geist Mono (OFL-1.1), self-hosted through
`@fontsource-variable/geist` and `@fontsource-variable/geist-mono`: the
woff2 files are bundled by Vite and served by our nginx, so no request
goes to a font service. Body copy and labels are 14px and 13px; numbers
use tabular figures; identifiers (evaluation ids, certification codes,
SDN entries) are in Geist Mono.

### Components

Shared classes in `index.css`: `card`, `section-title`,
`section-description`, `page-title`, `label`, `hint`, `field-error`,
`input`, `btn-primary` / `btn-secondary` / `btn-tertiary` (+ `btn-sm`),
`note-*` (neutral, success, warning, error), `badge-*`, `link`,
`table-head`. Icons are inline SVGs in `components/Icons.tsx`, hidden
from screen readers because the text beside each one says the same
thing. One focus style (a 2px blue outline, keyboard only) applies to
every control.

### What did not change

No behaviour, data, route or API call changed. Accessible names, roles,
test ids and every string the tests assert are kept, so the existing
119 frontend tests pass unchanged. Labels stay in sentence case (Geist
suggests Title Case): the wording is already established in the app and
its tests, and sentence case reads more plainly in long forms.

## Consequences

- A new colour, size or status style is added to the tokens first, then
  used; the guard test enforces this for colours.
- A dark theme needs only a second set of variable values under a
  selector; no component changes.
- The bundle grows by the Latin font files actually used (about 30 kB
  for Geist, 23 kB for Geist Mono, loaded with `font-display: swap`);
  other scripts load only when a page contains their characters.
