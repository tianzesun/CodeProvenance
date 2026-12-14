# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

Two primary audiences, weighted equally:

- **Instructors and TAs.** After an assignment deadline they upload a class's submissions,
  scan the pairs ranked by risk, read why each pair scored as it did, compare the code side by
  side, record a review status and open a case for pairs that need follow-up. They are busy, not
  forensic specialists, and they act on what the screen tells them.
- **Academic integrity officers, chairs and committees.** They receive cases and read the
  per-student evidence dossier, the Integrity Assessment Report and the viva outcome. They need
  findings they can defend in a hearing, with the limits stated.

Secondary: workspace administrators (membership, settings, sharing) and the engineering team
(benchmark, accuracy, error-analysis and FPR-validation pages).

## Product Purpose

IntegrityDesk (repository `CodeProvenance`) detects code similarity and possible AI authorship in
student programming submissions, and replaces MOSS and JPlag for schools and universities. It turns a
flag into evidence a faculty member can act on: an explained score, the matching code, a case, a
printable dossier with viva questions, and a recorded outcome.

Success means the detector's numbers are as honest as its interface. Flags are well calibrated,
false-positive rates are measured and shown, and nothing a committee reads overstates what the
detector knows.

## Positioning

**Evidence, honestly scored.** IntegrityDesk works on code, not prose. Each pair's score comes
from a learned model over eight similarity signals, and the page shows which signals raised that
pair's score. The false-positive rate on real novice student code is measured and published in the
product. The case loop (detect → dossier → viva questions → PDF → outcome) gives a committee
something it can defend. Every result is a screening signal for human judgement, never an
accusation. Turnitin's AI detection disclaims code; MOSS and JPlag return one number with no
explanation and no case workflow.

## Operating Context

- Runs after a deadline, per course and assignment, in batches of a class's submissions.
- Hierarchy: organization → courses → terms → assignments → students; courses, analyses and cases
  are private unless shared.
- Review workflow: risk-ordered pairs → pair review status → case → comments → dossier → viva →
  outcome recording.
- Outputs leave the product as PDFs and exports (Integrity Assessment Report, committee report, AI
  originality PDF, HTML/JSON/CSV) and are read in meetings and hearings, often printed.
- Institutional setting: University of Toronto pilot (`docs/PILOT_RUNBOOK.md`); access depends
  on institutional email domains and organization membership.

## Capabilities and Constraints

- **Similarity:** learned fusion over eight signals (winnowing-led), per-pair contribution
  explanations, side-by-side code, shared or starter code excluded with a stated reason, and tiny,
  empty or reordered pairs held for review.
- **AI authorship:** eight-signal ensemble with a safe-blend ML classifier and Turnitin-style
  likelihood bands (0% / `*%` for 1–19% / 20–49% / 50–79% / 80–100%). **Off by default**, because
  it ranks near chance out of domain. Code under 15 lines abstains.
- **Source scanning** against GitHub and Stack Overflow, a public REST API (`/api/v1`), and a
  multi-vendor LLM provider catalogue.
- **Known limits that must stay visible:** copies rewritten inside a student's own template or
  scaffolding are often missed. AI detection is modest in domain and weak out of domain.
  Course-aware weight presets only partly apply.
- **Stack:** Next.js 16 / React 19 / Tailwind 3 / lucide-react frontend (`src/frontend`), FastAPI
  backend, Postgres. New dependencies need approval.
- **Terminology:** pair, band (similarity: critical / high / review; AI: Turnitin-style ranges), case, dossier, viva, outcome, analysis,
  course, assignment, workspace, organization.

## Brand Commitments

- Name: **IntegrityDesk**. The browser tab title template is `%s | IntegrityDesk`.
- Voice: plain, factual and measured. Copy says only what the product does (honest-copy PRs
  #36–#41). Show caveats next to the claims they qualify. Never present a score as proof of
  misconduct. Canadian English.
- Score bands follow Turnitin's ranges, with a green → red severity ramp (contract in
  `tests/unit/test_ai_report_score_bands.py`).
- No logo asset is committed. `src/frontend/public/` holds only `grain.svg`.

## Evidence on Hand

- ConPlag (911 human-annotated pairs): AUC 0.868, 95% interval 0.829–0.911, against JPlag 0.821 and
  Dolos 0.838. Similarity bands are review ≥ 0.35, high ≥ 0.65 and critical ≥ 0.85. On ConPlag,
  11.1% of innocent pairs reach the review band and 1.5% the high band, while 43.8% of copies reach
  the high band. Tracked in `src/backend/engines/similarity/similarity_fp_baseline.json` and served
  on the job payload. Source: `docs/BENCHMARK_WORK.md`.
- AI-detector human-code false-positive baseline (re-measured 2026-12-02): 2.9% of novice student
  Python at the 0.70 AI high band, 5.2% at 0.40. Source: `docs/HUMAN_FP_BASELINE.md`,
  `src/backend/engines/ai/human_fp_baseline.json`.
- AI detection: safe-blend AUC 0.591 in domain (grouped holdout) and 0.523 on the CoDet-M4
  external holdout. Source: `docs/AI_DETECTOR_VS_TURNITIN.md`.
- **Absent:** customer testimonials, institutional adoption figures, pricing and licensing
  terms. Do not invent them.

## Product Principles

1. **Honesty over impressiveness.** Show every number with its measured error and stated limits.
   When the detector cannot know, say so or abstain.
2. **Evidence, not verdicts.** Every flag should lead to inspectable evidence (matching code,
   contributing signals, reasons) and a human decision.
3. **Defensible downstream.** Anything an instructor records must hold up when a chair or
   committee reads it later in a PDF, out of context.
4. **Private by default.** Student work and cases are visible only to owners and the people they
   share with.
5. **Respect the instructor's time.** Rank by risk, explain at a glance and keep the review loop
   short.

## Accessibility & Inclusion

Target WCAG 2.1 AA, as Ontario's AODA requires for University of Toronto web content. Printed and
PDF outputs should stay legible in greyscale and should not encode severity by colour alone.
