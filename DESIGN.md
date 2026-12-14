---
name: IntegrityDesk
description: A calm review workspace where code-similarity and AI-authorship evidence is laid out for instructors and committees to inspect.
colors:
  ledger-blue: "#2563eb"
  ledger-indigo: "#4f46e5"
  ledger-cyan: "#0891b2"
  canvas: "#f3f6fb"
  ink: "#0f172a"
  slate-secondary: "#475569"
  slate-muted: "#64748b"
  surface: "rgba(255, 255, 255, 0.86)"
  surface-strong: "rgba(255, 255, 255, 0.94)"
  surface-muted: "rgba(241, 245, 249, 0.9)"
  hairline: "rgba(15, 23, 42, 0.08)"
  hairline-strong: "rgba(15, 23, 42, 0.12)"
  risk-high: "#ef4444"
  risk-high-text: "#b91c1c"
  risk-medium: "#f59e0b"
  risk-medium-text: "#b45309"
  risk-clear: "#10b981"
  risk-clear-text: "#047857"
typography:
  display:
    fontFamily: "Space Grotesk, sans-serif"
    fontSize: "1.125rem"
    fontWeight: 600
    lineHeight: 1.4
  headline:
    fontFamily: "Manrope, sans-serif"
    fontSize: "1.25rem"
    fontWeight: 600
    lineHeight: 1.4
    letterSpacing: "-0.025em"
  title:
    fontFamily: "Manrope, sans-serif"
    fontSize: "1.125rem"
    fontWeight: 600
    lineHeight: 1.55
  body:
    fontFamily: "Manrope, sans-serif"
    fontSize: "0.875rem"
    fontWeight: 400
    lineHeight: 1.43
  label:
    fontFamily: "Manrope, sans-serif"
    fontSize: "0.6875rem"
    fontWeight: 700
    lineHeight: 1.4
    letterSpacing: "0.08em"
  code:
    fontFamily: "ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace"
    fontSize: "0.75rem"
    fontWeight: 400
    lineHeight: 1.67
rounded:
  sm: "8px"
  field: "10px"
  md: "12px"
  lg: "16px"
  xl: "24px"
  panel: "30px"
  full: "9999px"
spacing:
  "1": "4px"
  "1.5": "6px"
  "2": "8px"
  "3": "12px"
  "4": "16px"
  "5": "20px"
  "6": "24px"
  "8": "32px"
components:
  button-primary:
    backgroundColor: "{colors.ledger-blue}"
    textColor: "#ffffff"
    typography: "{typography.body}"
    rounded: "{rounded.lg}"
    padding: "12px 20px"
  button-secondary:
    backgroundColor: "{colors.surface-muted}"
    textColor: "{colors.slate-secondary}"
    rounded: "{rounded.lg}"
    padding: "12px 20px"
  button-icon:
    backgroundColor: "{colors.surface-strong}"
    textColor: "{colors.slate-secondary}"
    rounded: "{rounded.field}"
    size: "32px"
  input-field:
    backgroundColor: "{colors.surface-strong}"
    textColor: "{colors.ink}"
    typography: "{typography.body}"
    rounded: "{rounded.md}"
    padding: "0 12px"
    height: "44px"
  input-compact:
    backgroundColor: "{colors.surface-strong}"
    textColor: "{colors.ink}"
    rounded: "{rounded.field}"
    padding: "0 12px"
    height: "36px"
  card:
    backgroundColor: "{colors.surface}"
    rounded: "{rounded.lg}"
    padding: "20px"
  card-hero:
    backgroundColor: "{colors.surface}"
    rounded: "{rounded.panel}"
    padding: "32px"
  badge-high:
    backgroundColor: "rgba(239, 68, 68, 0.1)"
    textColor: "{colors.risk-high-text}"
    typography: "{typography.label}"
    rounded: "{rounded.full}"
    padding: "4px 10px"
  badge-medium:
    backgroundColor: "rgba(245, 158, 11, 0.12)"
    textColor: "{colors.risk-medium-text}"
    typography: "{typography.label}"
    rounded: "{rounded.full}"
    padding: "4px 10px"
  badge-clear:
    backgroundColor: "rgba(16, 185, 129, 0.1)"
    textColor: "{colors.risk-clear-text}"
    typography: "{typography.label}"
    rounded: "{rounded.full}"
    padding: "4px 10px"
  pill:
    backgroundColor: "rgba(37, 99, 235, 0.08)"
    textColor: "{colors.ledger-blue}"
    rounded: "{rounded.full}"
    padding: "4px 10px"
  table-header:
    backgroundColor: "{colors.surface-muted}"
    textColor: "{colors.slate-secondary}"
    typography: "{typography.label}"
    padding: "12px 16px"
---

# Design System: IntegrityDesk

## Overview

**Creative North Star: "The Evidence Desk"**

IntegrityDesk is a calm, orderly desk where evidence is laid out to inspect. The chrome stays quiet: a cool slate canvas, soft translucent panels and a single blue-to-indigo accent for the next action. The weight sits with the evidence itself: the risk colour of a band, the matching code and the stated reasons behind a score. An instructor should be able to scan a class's pairs between lectures. A committee member should be able to read the same finding later without the screen raising its voice.

Panels are generously rounded and roomy, so a busy instructor who is not a forensic specialist finds the product approachable. Density rises only where the work needs it: pair tables, code comparison and signal breakdowns. The product ships in light and dark themes. The theme follows an in-app toggle (`data-theme` on the root), not the OS preference.

**Key Characteristics:**
- Cool slate canvas with translucent, softly blurred panels.
- One accent family (Ledger Blue → Indigo) for actions, links and focus.
- Red, amber and emerald are reserved for risk and status meaning.
- Generous rounding (12–16px for controls, up to 30px for hero panels).
- Small, uppercase, widely tracked labels give structure without extra headings.
- Light and dark themes share one token set, remapped under `[data-theme='dark']`.

## Colors

A cool, desaturated slate world with one confident blue-to-indigo accent and a separate, semantic risk ramp.

### Primary
- **Ledger Blue** (`ledger-blue`): primary buttons, links, focus borders and halos, active navigation and informational pills. In the dark theme it lifts to `#60a5fa`.
- **Ledger Indigo** (`ledger-indigo`): the far end of the primary gradient (135°, blue → indigo) on primary buttons and the brand mark. It is never used on its own as a text colour. In the dark theme it is `#818cf8`.

### Secondary
- **Ledger Cyan** (`ledger-cyan`): a sparing third accent for supporting data marks. It never marks an action. In the dark theme it is `#67e8f9`.

### Tertiary: risk ramp
- **Risk High** (`risk-high`, text `risk-high-text`): high band, flagged and negative states.
- **Risk Medium** (`risk-medium`, text `risk-medium-text`): review and medium band, warnings and held pairs.
- **Risk Clear** (`risk-clear`, text `risk-clear-text`): low band, dismissed and success states.
- Badges use the hue at 10–12% fill with a 20% border and the darker text shade. In the dark theme, text lifts to `#fca5a5`, `#fcd34d` and `#6ee7b7`.

### Neutral
- **Canvas** (`canvas`): the page background. Dark: `#0b1120`.
- **Ink** (`ink`): primary text and headings. Dark: `#ebf2fb`.
- **Slate Secondary** (`slate-secondary`): body copy, secondary text and table headers. Dark: `#c9d5e6`.
- **Slate Muted** (`slate-muted`): metadata, placeholders and helper text. Dark: `#8ca0ba`.
- **Surface / Surface Strong / Surface Muted**: translucent white panel fills at 86%, 94% and 90% (muted is slate-100-based). Dark: near-black navy at 82–90%.
- **Hairline / Hairline Strong**: 8% and 12% ink borders. Dark: 12% and 18% slate-400.

### Named Rules
**The One Accent Rule.** Ledger Blue → Indigo is the only accent that means "act here". Cyan supports data, and no further accent hues are introduced.

**The Risk Is Semantic Rule.** Red, amber and emerald only mean risk or status. They never decorate, brand or highlight a feature.

**The Label-With-Colour Rule.** Severity is never conveyed by colour alone. Every risk colour is paired with a band name, a score or an icon, so it holds up for WCAG 2.1 AA and on greyscale print.

## Typography

**Display Font:** Space Grotesk (with sans-serif), via `next/font` as `--font-display`
**Body Font:** Manrope (with sans-serif), via `next/font` as `--font-body`
**Label/Mono Font:** Tailwind's default monospace stack, for code and fingerprints

**Character:** Manrope is a warm, open grotesque that keeps dense review tables readable. Space Grotesk adds a slightly technical voice and is reserved for the brand and a few display moments.

### Hierarchy
- **Display** (600, 1.125rem): the IntegrityDesk wordmark in the sidebar and a few hero titles. It is applied with `.font-display` (about 11 uses).
- **Headline** (600, 1.25rem, tight tracking): page titles.
- **Title** (600, 1.125rem): card and section headings, the most common heading.
- **Body** (400–600, 0.875rem): the working size for copy, table cells, buttons and fields.
- **Label** (700, 0.6875rem, 0.08em tracking, uppercase): table headers, eyebrow labels and badge text. Sidebar group labels drop to 10px at 0.18–0.2em tracking.
- **Code** (monospace, 0.75rem): side-by-side code, matched regions and identifiers.

### Named Rules
**The Small-Label Rule.** Structure comes from small, uppercase, widely tracked labels rather than extra heading levels. Headings stop at roughly 1.25rem, and the app has no marketing-size type.

## Layout

The app shell is a fixed left sidebar (288px, `--sidebar-width`) beside a main column from the `lg` breakpoint (1024px). Below that, the sidebar becomes an overlay opened by a floating menu button. Page content sits in a centred container capped at 1600px, with 16px side padding on phones, 24px from 640px and 32px from 1024px.

The spacing rhythm follows Tailwind's 4px scale. The common pairs are 16×12 for cards and rows, 12×8 for compact controls, 20×16 for roomier panels and 10×4 for badges. Dashboard home cards are user-reorderable, and their order persists per browser. Review tables use full-width rows with a 150ms hover tint.

A skip link is the first focusable element. Pinch-zoom is never disabled.

## Elevation & Depth

Depth comes from soft glass layering. Panels are translucent fills with a 16–22px backdrop blur, a hairline border and a wide, low-opacity ambient shadow, so they float slightly off the canvas. Stronger panels (dialogs, the mobile menu, hero cards) raise both opacity and shadow. Muted panels (nested blocks, code snippets, helper boxes) drop the shadow and blur and sit flat.

### Shadow Vocabulary
- **Soft** (`--shadow-soft`: `0 18px 50px rgba(15, 23, 42, 0.08)`; dark `0 22px 60px rgba(2, 6, 23, 0.3)`): standard cards and glass panels.
- **Elevated** (`--shadow-elevated`: `0 28px 80px rgba(15, 23, 42, 0.1)`; dark `0 34px 90px rgba(2, 6, 23, 0.4)`): strong cards, dialogs and overlays.
- **Primary glow** (`0 16px 38px rgba(37, 99, 235, 0.18)`): only under the primary button.
- **Focus halo** (`0 0 0 4px rgba(37, 99, 235, 0.08)`, 3px on compact fields): input focus.

### Named Rules
**The Nested-Goes-Flat Rule.** Only the outermost panel carries blur and shadow. Anything nested inside it uses the muted surface with a hairline border and no shadow.

## Shapes

The form language is soft and rounded throughout. Controls are 10–16px, and 16px (`rounded-2xl`) is the default for buttons and cards. Hero and empty-state panels go to 30px. Badges, pills, avatars and progress tracks are fully round. Borders are always 1px hairlines in translucent ink, never solid grey. The decorative section divider is a 1px line that fades in from transparent to a faint blue and back out.

## Components

### Buttons
Soft and approachable: generously rounded, with roomy padding and a gentle glow on the primary.
- **Shape:** rounded (16px).
- **Primary:** a 135° Ledger Blue → Indigo gradient with white text, the primary glow, 600-weight body text and 12×20px padding (12×24 or 16×32 for hero actions). Hover brightens it by 3%.
- **Secondary:** a muted surface fill with a hairline border and slate-secondary text.
- **Icon button:** 32px square, 10px radius, strong surface. Hover shifts to the muted surface and ink text. Disabled is 45% opacity.
- **Focus:** a visible ring or halo in Ledger Blue. Keyboard focus is never suppressed.

### Chips
- **Risk badges:** fully round, 10–12% hue fill with a 20% border, darker text and uppercase label type. They always carry a word ("High", "Review", "Clear") or a score.
- **Pill:** an informational tag in Ledger Blue at 8% fill. It never signals risk.
- **Neutral badge:** muted surface with a hairline border and slate-secondary text.

### Cards / Containers
- **Corner Style:** 16px standard, 30px for hero and empty-state panels.
- **Background:** the translucent surface with a 16px backdrop blur.
- **Shadow Strategy:** soft at rest, elevated for strong cards (see Elevation & Depth).
- **Border:** a 1px hairline.
- **Internal Padding:** 16–20px for content cards, 32px for hero panels.

### Inputs / Fields
- **Style:** strong surface, 1px hairline border and 12px radius at 44px tall. The compact variant is 10px radius at 36px.
- **Focus:** the border shifts to 40% Ledger Blue with a 4px (3px compact) halo at 8%, and the outline is removed in favour of the halo.
- **Disabled:** the muted surface, muted text and a not-allowed cursor.

### Navigation
The sidebar shows the brand block (a 48px gradient tile with the Space Grotesk wordmark) at the top, then grouped links under 10px tracked uppercase group labels. The active link takes a Ledger Blue tint, and hover takes the surface fill. On mobile, a floating strong-card menu button opens the sidebar as an overlay.

### Review Table (signature)
The risk-ordered pair table is the product's core surface. It has an uppercase label-type header on the muted surface, full-width rows with a hover tint, a risk badge, a numeric score and a short reason in each row, and side-by-side code in monospace beneath it.

## Do's and Don'ts

### Do:
- **Do** use the theme variables (`var(--surface)`, `var(--text-primary)`, `var(--border)`) or the `.theme-*` classes, so light and dark stay in step.
- **Do** keep Ledger Blue → Indigo for the primary action and focus only, with one primary button per view.
- **Do** pair every risk colour with a band word, score or icon.
- **Do** use 16px rounding for buttons and cards, and fully round shapes for badges.
- **Do** flatten nested panels to the muted surface with no shadow.
- **Do** keep body and table text at 0.875rem, and code at 0.75rem monospace.

### Don't:
- **Don't** use raw Tailwind `bg-white`, `text-slate-900` or `bg-blue-600` in new code. A large dark-mode override block in `globals.css` exists only to patch those.
- **Don't** reach for the unused `brand-*` palette in `tailwind.config.ts`. Ledger Blue (`--accent-blue`) is the live accent.
- **Don't** use red, amber or emerald for decoration or feature highlights.
- **Don't** stack glass panels inside glass panels.
- **Don't** add headings larger than about 1.25rem inside the app.
