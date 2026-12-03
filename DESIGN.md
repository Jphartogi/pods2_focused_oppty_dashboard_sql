# Design system

Standard enterprise software (Google Cloud Console, AWS Console, Salesforce Lightning), played straight. Chosen by the user at the direction round on 2026-12-03; Inter is binding. Mode: Operate. Color strategy: Restrained.

## Type
Inter 400/500/600/700, `font-variant-numeric: tabular-nums` on every figure. Page title 22/600, section 15-16/600, body 14, dense data 13, labels and helper text 12. Sentence case; no tracked micro-caps.

## Color
Light: canvas #f4f6f9, surface #fff, border #dce2ea, text #1a2332, muted #455264, faint #5e6b7d, primary #0b5cd5. Dark: canvas #0e141c, surface #151d27, text #e8edf3, primary #5b9bf5. Status only: success #0f7b4b, warning #8a5a00, danger #c62828 (soft tints for pills). Stages: Lead slate, Prospecting amber, Negotiation blue, Closed green, Blocked red. Tokens live in `:root` and `[data-theme="dark"]` in `templates/index.html`.

## Shape and density
8px card radius with a 1px border and almost no shadow; 6px controls, 34px high; 44px table rows; underline tabs; pills for status and stage.

## Shell
White top bar (logo, global search, primary **+ New** menu, notifications, theme, profile) and a light left nav with section labels. KPI band on the Tracker: four figures and a coverage bar. Tracker views: Opportunities (table with inline stage and progress), Board (drag or use the stage dropdown), Accounts.

## Motion
State only: 120-240ms fades, a count-up on the headline figures, a 600ms coverage-bar fill. Reduced motion keeps a short fade and drops movement.

## Do not
Colored side stripes, gradient text, decorative blur, hero-metric ring, uppercase tracked labels, display fonts in UI.

## Analytics briefing
One scrolling page, not tabs. Order: verdict sentence and five headline figures, coverage bars per account manager, stage strip, timing, attention queues, team table. Each section is titled with the question it answers and carries a one-line computed answer. Bars are HTML/CSS (no chart library); gap is a hatched remainder.

## Tracker, Management, Performance
Same briefing grammar as Analytics: a verdict sentence first, then sections that each answer one question. Tracker is built for entry: coverage in one line, stage chips with counts, quick filters for blockers and stale deals, two-line rows with inline stage and progress. Management View lists people worst first with a one-line reason. Performance reads forecast against target per account manager before the detail.

## Tailwind and navigation
`static/css/tailwind.css` is a generated snapshot of the Tailwind utilities used by the page; it loads last in the head so utilities keep the same cascade position they had under the Play CDN. Regenerate it when adding new utility classes. Below 768px the left rail is a slide-over (hamburger, backdrop, Escape).

## Tracker grid
Every block on the Tracker (band, header, tabs, filter bar, chips, table) shares the same left and right edges. Table header text and cell text share the same 12px padding, so headers sit exactly over their columns; numeric columns right-align in both. Top bar: the search box starts at the page content edge.

## Weekly meeting and AM page
Same briefing grammar: verdict sentence and figures first, then one section per question. The weekly meeting reads as three numbered questions (step badges, not display numerals) because the sequence is the agenda. Forms live in solid panels, never dashed boxes.
