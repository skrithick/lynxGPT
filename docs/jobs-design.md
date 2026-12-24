# Design guide for the web pages

Colours, type, spacing, controls and motion are from the team's Figma file "lynx" (boards 01-08), read
on 2026-12-23. The layouts are the owner's choice of 2026-12-24, and differ from the boards on purpose:
the table of jobs was hard to scan. What is shared is in `lynxlib/web/ui/`; `jobs/web/` and `nitt/web/`
hold only their own.

## Colour
| Role | Light | Dark |
|---|---|---|
| Canvas (page ground) | Canvas `#F3F6F8` | Canvas Dark `#061D30` |
| Surface (cards, rows, panels) | `#FFFFFF` | Surface Midnight `#102639` |
| Surface subtle (hover rows, neutral tags, table head) | `#EEF1F3` (table head and hover: canvas) | `#1D3246` (table head: canvas dark) |
| Ink | Midnight `#102639` | `#E8F2FF` |
| Ink secondary | `#4C6076` | `#BEC9C6` |
| Hairline (every border and rule, 1 px) | `#DDE4EA` | `#2A3F54` |
| Accent (primary actions, links, active, focus) | Mineral `#00695F` | Teal Accent `#84D5C8` |
| Accent container (selected pills, chips, tags) | Pale Teal `#D4F5EE`, ink text | Teal Container `#005048`, ink text |
| Error | `#B3261E`, tint `#FFEDEA` | `#FFB4AA`, container `#910809` |

No pure black, no gradients, no shadows except a faint one under open menus.

## Type
Space Grotesk for titles, Inter for reading and labels, no monospace anywhere.

| Style | Font | Size/line |
|---|---|---|
| display-lg | Space Grotesk 700 | 36/42 |
| headline-lg | Space Grotesk 600 | 24/30 |
| title-lg | Space Grotesk 600 | 18/24 |
| row title | Space Grotesk 600 | 16/22 |
| body-lg | Inter 400 | 15/24 |
| body-sm | Inter 400 | 13/18, ink secondary |
| label-sm | Inter 600 | 12/14, +0.6 px, upper case, ink secondary |

## Shape and space
- Spacing on a 4 px grid: 4, 8, 12, 16, 24, 32, 48. Every control is at least 44 px high.
- Radius: 6 px tags, switches, citations; 8 px buttons, inputs, cards; 10 px menus and popovers. Pills (fully round) are
  only for scope and filters.
- Focus: 2 px solid accent outline, 2 px offset.
- Icons: 20 x 20 grid, 1.75 px stroke, round caps (search, filter, jobs, external, chevron, overflow, close, check, error, settings, arrow).
- Content is at most 1280 px wide, with 32 px side margins (16 px on a phone).

## Controls
| | Default | Hover | Pressed | Disabled | Error |
|---|---|---|---|---|---|
| Primary button | accent, white text (dark mode: canvas-dark text) | `#005048` (dark `#A0F2E4`) | Midnight (dark: teal container) | subtle surface, faded text | error fill, white text (dark: `#690005` text) |
| Secondary button | surface, hairline | subtle surface, grey border | accent container, accent border | faded | error tint, error border and text |
| Input | surface (dark: canvas), hairline, search icon left | darker border | accent border, accent icon | subtle surface, dashed border | error tint and border, icon right, message below |

- **Scope and filter pills**: selected = accent container with an accent border; default = surface with a hairline and secondary
  ink; hover = subtle surface. A chip reads "Location: Bengaluru" with a close icon. "Add filter" is a pill with the filter icon.
- **Navigation rows**: 44 px, icon + label, active = accent container.
- **Switch**: 44 x 24, radius 6, square-ish thumb.

## Layout
- **Bar on top**: brand, the sections Jobs and NITT, and on Jobs the search field, Trackers and Sign out.
- **Filters**: one row of pills, always there: Freshers, City, Experience, Minimum pay, Any date, More
  filters. A set one is filled. Chosen cities, companies and the like are chips below it.
- **Jobs**: cards on the left, the open job on the right; each scrolls on its own. The first job is
  open until one is chosen. Under 1001 px there are only cards, and a job opens as a side sheet.
- **Job card**: company initials, title, company, places and work mode, then pay and level as tags and
  the date. What is not known is left out: no "Unlisted".
- **Company initials** stand in for logos. Real ones would come from another host, which the
  Content-Security-Policy refuses and which would learn what people look at.
- **Signing in**: what the site does on the left, the form in a card on the right.
- **Admin**: four tiles with the number of sites in each state, which also choose the list.
- **NITT**: the chat on the left with the question box below it, the notices on the right, and a notice as
  a side sheet. A citation in an answer is a small numbered link; the sources are listed under it.

## Motion
| | Motion | With reduced motion |
|---|---|---|
| Switch thumb, pill selection, search field | 220 ms `cubic-bezier(0.2, 0, 0, 1)` | 100-120 ms fade, no travel |
| Buttons | 150 ms, same curve | 100 ms colour only |
| Menus and popovers | 160 ms `cubic-bezier(0.16, 1, 0.3, 1)`, scale 0.94 to 1 from the trigger's corner | 100 ms fade |
| Button to progress | 240 ms, then the fill | label swap |
