# Design guide for the web pages

Colours, type, spacing, controls and motion are from the team's Figma file "lynx" (boards 01-08), read
on 2026-12-23 and again for the redesign of 2026-12-24. The boards show parts, not whole pages: how the
parts are put together is ours. The table of jobs on the boards became a list, because the open job stands
beside it. What is shared is in `lynxlib/web/ui/`; `jobs/web/` and `nitt/web/`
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

| Band (the dark block, see Layout) | Midnight `#102639`, white text | `#1D3246`, ink text |
| Anchor (the second strong button: Search) | Midnight | Teal Accent |

The values are variables in `lynxlib/web/ui/base.css`; pages use the variables, never a value.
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
- Icons are the paths exported from Figma, in `icons.svg`: 20 x 20 grid, round caps. Only `left`, `right`, `send` and
  `leave` are not on the boards; they are drawn on the same grid.
- Panes run from edge to edge and are divided by hairlines. Cards are for things that stand alone: an answer, a tracker.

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
- **Rail**: brand, sections, and on Jobs Trackers and Sign out. On the left with labels from 1360 px, narrow with
  small labels from 1001 px, and a bar on top below that.
- **Band**: each page has one dark block, for what matters most there: the promise when signing in, the open job's
  title and pay, "Ask about NIT Trichy", the counts on the admin page. Never two on one screen.
- **Search and filters**: the search field with its button, and below it a row of pills that wraps when it must:
  Freshers, Location, Experience, Minimum pay, Any date, CGPA, Closing, More filters. More filters has a group for each
  list (level, industry, degree and so on), and "Also" for the yes-or-no ones; a group without jobs is left out. A set one is filled. Chosen cities, companies and the like are chips below.
- **Jobs**: the list on the left, the open job on the right; each scrolls on its own. The first job is
  open until one is chosen. Under 1001 px there is only the list, and a job opens as a side sheet.
- **Job row**: company initials, title, company, places and date, then pay, and level and work mode as tags. The open
  one has the accent container. What is not known is left out: no "Unlisted".
- **An open job's text**: a sentence, "What you will do" and "What you need" as short lists, and the whole text
  behind "Full description" where it is still stored; else a line points to the original posting. Without key points
  the whole text shows at once.
- **Company initials** stand in for logos. Real ones would come from another host, which the
  Content-Security-Policy refuses and which would learn what people look at.
- **Signing in**: what the site does on the left, the form on the right.
- **Admin**: the number of sites in each state, in the band, which also chooses the list.
- **NITT**: the chat on the left with the question box below it, the notices on the right, and a notice as
  a side sheet. An answer is a card with its question as the title and the number of sources; `[1]` in the text
  is a link, and the sources stand side by side under it.
- Facts are not strung together with middle dots: use a tag, a column or a comma.

## Motion
| | Motion | With reduced motion |
|---|---|---|
| Switch thumb, pill selection, search field | 220 ms `cubic-bezier(0.2, 0, 0, 1)` | 100-120 ms fade, no travel |
| Buttons | 150 ms, same curve | 100 ms colour only |
| Menus and popovers | 160 ms `cubic-bezier(0.16, 1, 0.3, 1)`, scale 0.94 to 1 from the trigger's corner | 100 ms fade |
| Button to progress | 240 ms, then the fill | label swap |

## The React app (`frontend/`)
It has its own design since 2026-12-26, by the owner's wish: only the dark teal `#00695F` and Space Grotesk
are shared with the pages above. The layout takes its cues from T3 Chat and T3 Code, not their identity.
All values are in `frontend/src/styles/tokens.css`; these are the main ones.

| Role | Light | Dark |
|---|---|---|
| Ground (sidebar, top bar) | `#EEF1F1` | `#0C0F0F` |
| Surface (the panel, sheets) | `#FFFFFF` | `#141817` |
| Subtle (the job list, table heads) | `#F4F6F6` | `#1A1F1E` |
| Selected | `#DDE8E6` | `#24302E` |
| Hairline, field and box edge | `#E1E6E5`, `#7F8987` | `#262D2C`, `#66716F` |
| Ink, secondary ink | `#17201F`, `#53605E` | `#E3E9E8`, `#9BA7A5` |
| Primary (filled actions, with white text) | `#00695F` | `#00695F`, edge `#2B897E` |
| Accent (links, focus, small text) | `#00695F` | `#66C9BB` |
| Accent container (set filters, citations, a question), its text | `#E3F0EE`, `#004D45` | `#17312E`, `#A3DED4` |
| Error, its tint | `#B3261E`, `#FCEDEB` | `#F59A8C`, `#2F1D1B` |

- **Type**: Space Grotesk for the wordmark, the greeting and the titles of a page, job or notice; Inter elsewhere.
- **Shell**: a sidebar with the page's main action (New chat, New search), the sections, the page's own list
  or tools, sign out and theme. It narrows to icons. The panel beside it has a rounded corner. Under 1001 px
  there is a top bar, and the sidebar is a drawer.
- **NITT**: a centred column. A question is a bubble at the right, its answer plain text with numbered
  citations, the sources as one list under it, and Copy answer. The question box floats at the foot; its
  button stops an answer being written. Recent chats of the tab are in the sidebar. Notices are a pane at
  the right from 1200 px and a sheet below; a notice opens as a sheet, from which it can be asked about.
- **Jobs**: one search box, the filters in a row under it, then the list and the open job side by side. A
  job's facts are a table of two columns where there is room. Under 1001 px a job opens as a sheet.
- **Signing in**: one column: the promise, the form, what the site does. **Admin**: the states as tabs with
  their counts, over one list.
- Controls are 32 px high, 42 px on phones and touch screens, with 8 px corners.
- The theme follows the system until one is chosen in the sidebar; that choice is kept in the browser.
