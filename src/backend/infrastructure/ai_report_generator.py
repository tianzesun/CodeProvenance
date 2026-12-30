"""AI Detector originality report generator.

Builds a Turnitin-grade HTML report for AI-generated code detection results.
Kept in a separate module so the CSS/HTML strings never conflict with
Python 3.12 f-string parsing rules.
"""

import math
from datetime import datetime, timezone
from html import escape as _esc
from typing import Any


def _pct(value: Any) -> str:
    """Format a 0-1 float as a percentage string."""
    try:
        return f"{float(value):.0%}"
    except (TypeError, ValueError):
        return "0%"


def _coerce(value: Any) -> float:
    """Safe float coercion."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


_SIGNAL_LABELS: dict[str, str] = {
    "perplexity": "Token Entropy",
    "burstiness": "Code Burstiness",
    "stylometry": "Style Profile",
    "pattern_library": "LLM Fingerprints",
    "structural_entropy": "AST Uniformity",
    "vocabulary_richness": "Vocabulary Diversity",
    "whitespace_rhythm": "Whitespace Rhythm",
    "docstring_density": "Docstring Density",
}

# Plain CSS — no f-string, no {{ }} escaping needed
# WeasyPrint 60 doesn't support: gap, grid, place-items, user-select, box-shadow
# Use flexbox with margins instead
_BASE_CSS = (
    "*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}"
    "html{font-size:14px}"
    "body{background:#f0f4f8;color:#0f172a;"
    "font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;line-height:1.55}"
    ".shell{max-width:960px;margin:0 auto;background:#fff;"
    "border:1px solid #e2e8f0}"
    ".conf-banner{background:#0f172a;color:#94a3b8;text-align:center;"
    "padding:7px 16px;font-size:10px;font-weight:700;letter-spacing:.14em;text-transform:uppercase}"
    ".rpt-header{background:linear-gradient(135deg,#2563eb 0%,#1557b0 100%);"
    "color:#fff;padding:28px 36px 24px}"
    ".chips{display:flex;flex-wrap:wrap;margin-left:auto}"
    ".chip{display:inline-flex;flex-direction:column;align-items:center;"
    "background:#fff;border:1px solid #e2e8f0;border-radius:8px;padding:8px 14px;min-width:72px;margin-right:10px}"
    ".chip-val{font-size:18px;font-weight:800;color:#0f172a;line-height:1}"
    ".chip-lbl{font-size:9px;font-weight:700;text-transform:uppercase;"
    "letter-spacing:.08em;color:#64748b;margin-top:3px}"
    "main{padding:24px 36px 48px}"
    ".sec{border:1px solid #e2e8f0;border-radius:10px;background:#fff;"
    "margin-top:20px;overflow:hidden}"
    ".sec-head{padding:12px 18px;border-bottom:1px solid #e2e8f0;background:#f8fafc;"
    "display:flex;justify-content:space-between;align-items:center}"
    ".sec-head h2{font-size:13px;font-weight:700;color:#0f172a}"
    ".sec-body{padding:18px}"
    ".notice{border:1px solid #bfdbfe;background:#eff6ff;border-radius:8px;"
    "padding:12px 16px;color:#1e40af;font-size:12px;line-height:1.6;margin-top:20px}"
    "footer{border-top:1px solid #e2e8f0;padding:14px 36px;font-size:11px;"
    "color:#94a3b8;display:flex;justify-content:space-between;flex-wrap:wrap}"
    "@media print{"
    "body{background:#fff}"
    ".shell{border:none;max-width:100%}"
    ".no-print{display:none!important}"
    "}"
)


def _bar(value: float, color: str) -> str:
    """Render a small inline progress bar."""
    w = int(value * 100)
    return (
        "<div style='display:flex;align-items:center;gap:8px'>"
        "<div style='flex:1;height:6px;background:#e2e8f0;border-radius:999px;overflow:hidden'>"
        "<div style='width:"
        + str(w)
        + "%;height:100%;background:"
        + color
        + ";border-radius:999px'></div>"
        "</div>"
        "<span style='font-size:12px;font-weight:700;color:#0f172a;"
        "min-width:36px;text-align:right'>" + _pct(value) + "</span>"
        "</div>"
    )


def _risk_color(score: float) -> str:
    """Return hex color for a risk score."""
    if score >= 0.70:
        return "#dc2626"
    if score >= 0.40:
        return "#d97706"
    return "#16a34a"


# Turnitin-style score bands. Ordered high-to-low; first match wins.
# display="*%" mirrors Turnitin's convention of withholding exact percentages
# below 20% because of the elevated false-positive risk in that range.
_SCORE_BANDS: list[dict[str, Any]] = [
    {
        "min": 0.80,
        "label": "Likely AI-generated",
        "color": "#dc2626",
        "bg": "#fef2f2",
        "range": "80\u2013100%",
        "description": (
            "Most of this code is likely AI-generated or heavily modified by "
            "AI tools. Thorough human review is required \u2014 but a high score "
            "alone does not confirm misconduct."
        ),
    },
    {
        "min": 0.50,
        "label": "Substantial AI involvement",
        "color": "#ea580c",
        "bg": "#fff7ed",
        "range": "50\u201379%",
        "description": (
            "A significant portion of this code appears AI-generated or "
            "AI-assisted. Detailed review of the flagged evidence is "
            "recommended before any conclusions are drawn."
        ),
    },
    {
        "min": 0.20,
        "label": "Mixed \u2014 possibly AI-assisted",
        "color": "#d97706",
        "bg": "#fffbeb",
        "range": "20\u201349%",
        "description": (
            "A mix of human and AI-assisted code. This range often reflects "
            "boilerplate, standard idioms, or minor AI use such as "
            "brainstorming or auto-completion."
        ),
    },
    {
        "min": 0.0,
        "label": "Faint AI patterns",
        "color": "#64748b",
        "bg": "#f8fafc",
        "range": "1\u201319%",
        "description": (
            "Faint AI-like patterns were detected, but scores in this range "
            "carry a high risk of false positives, so the exact percentage is "
            "withheld (\u201c*%\u201d). Treat as noise unless other evidence agrees."
        ),
    },
    {
        "min": -1.0,
        "label": "No AI patterns detected",
        "color": "#16a34a",
        "bg": "#f0fdf4",
        "range": "0%",
        "description": (
            "No detectable AI patterns were found. A 0% score means the "
            "detector found nothing \u2014 it is not a guarantee of originality."
        ),
    },
]

# A stable order so interpretation rows render high-to-low.
_BAND_LABELS_IN_ORDER = [
    "Likely AI-generated",
    "Substantial AI involvement",
    "Mixed \u2014 possibly AI-assisted",
    "Faint AI patterns",
    "No AI patterns detected",
]


#: Headline for a report in which no file could be scored.
_NOT_SCORED_BAND: dict[str, Any] = {
    "label": "Not scored",
    "color": "#64748b",
    "bg": "#f8fafc",
    "range": "\u2014",
    "description": (
        "No file in this report could be scored: each was too short to assess "
        "or could not be analysed. See the files below."
    ),
    "display": "\u2014",
}


def _band_pct(score: float) -> str:
    """Whole percentage, rounded down so it stays inside the score's band.

    Rounded to nearest, 0.796 printed as "80%" under the 50-79% band's label.
    The inner round absorbs float error (0.29 * 100 is 28.999...).
    """
    return f"{math.floor(round(score * 100, 6))}%"


def _score_band(score: float) -> dict[str, Any]:
    """Return the Turnitin-style interpretation band for a 0-1 AI score.

    Args:
        score: Fused AI probability in [0, 1] (clamped).

    Returns:
        Dict with keys: label, color, bg, range, description, display.
        ``display`` is the headline percentage string; scores in 1-19% render
        as "*%" following Turnitin's asterisk convention.
    """
    s = max(0.0, min(1.0, _coerce(score)))
    if s <= 0.0:
        return dict(_SCORE_BANDS[-1], display="0%")
    for band in _SCORE_BANDS:
        if s >= band["min"]:
            return {
                "label": band["label"],
                "color": band["color"],
                "bg": band["bg"],
                "range": band["range"],
                "description": band["description"],
                "display": "*%" if 0.0 < s < 0.20 else _band_pct(s),
            }
    return dict(_SCORE_BANDS[-1], display="0%")


def _measured_fp_sentence() -> str:
    """The report's false-positive statement, read from the measured baseline.

    The figures used to be typed into the report, so after the detector changed
    the report still quoted the September run (2.3% / 9.8%) while the artifact
    the rest of the product reads had moved on.
    """
    from src.backend.engines.ai.fp_baseline import (
        baseline_measured_at,
        load_human_fp_baseline,
    )

    corpora = load_human_fp_baseline().get("corpora") or {}
    student = corpora.get("kaggle_student_code") or {}
    controls = [corpus for name, corpus in corpora.items() if name != "kaggle_student_code"]
    if not all(isinstance(student.get(key), (int, float)) for key in ("fp_at_0.70", "fp_at_0.40")):
        return "False-positive rates on known-human code are not available for this build."
    control_count = sum(int(corpus.get("count") or 0) for corpus in controls)
    control_max = max(
        (float(corpus.get(key) or 0.0) for corpus in controls for key in corpus if key.startswith("fp_at_")),
        default=0.0,
    )
    measured = baseline_measured_at()
    return (
        f"Run against known-human code, the production detector flags "
        f"{student['fp_at_0.70']:.1%} of {student.get('count', 0)} real novice student "
        f"submissions at the &ge;0.70 high band and {student['fp_at_0.40']:.1%} at &ge;0.40"
        + (f" (measured {_esc(measured)})" if measured else "")
        + f"; experienced and community human code scores at most {control_max:.0%} at any "
        f"band (n={student.get('count', 0)} student / {control_count} control files)."
    )


def _band_interpretation_table(active_label: str) -> str:
    """Build the 'How to Read This Score' band table for the report.

    Args:
        active_label: Label of the band matching the headline score; that row
            is highlighted with a 'THIS REPORT' pill.

    Returns:
        HTML string for the interpretation section.
    """
    by_label = {b["label"]: b for b in _SCORE_BANDS}
    rows = ""
    for label in _BAND_LABELS_IN_ORDER:
        band = by_label[label]
        active = label == active_label
        row_bg = band["bg"] if active else "#ffffff"
        rows += (
            "<tr style='background:" + row_bg + "'>"
            "<td style='padding:10px 12px;font-size:12px;font-weight:"
            + ("800" if active else "700")
            + ";color:"
            + band["color"]
            + ";white-space:nowrap'>"
            + _esc(band["range"])
            + "</td>"
            "<td style='padding:10px 12px;font-size:12px;font-weight:"
            + ("800" if active else "600")
            + ";color:#0f172a;white-space:nowrap'>"
            + _esc(label)
            + (
                " <span style='background:" + band["color"] + ";color:#fff;"
                "border-radius:999px;padding:1px 8px;font-size:9px;"
                "font-weight:800;letter-spacing:.06em;margin-left:4px'>"
                "THIS REPORT</span>"
                if active
                else ""
            )
            + "</td>"
            "<td style='padding:10px 12px;font-size:12px;color:#475569;"
            "line-height:1.55'>" + _esc(band["description"]) + "</td>"
            "</tr>"
        )
    return (
        "<div class='sec'>"
        "<div class='sec-head'><h2>How to Read This Score</h2>"
        "<span style='font-size:11px;color:#64748b'>"
        "Interpretation bands follow the Turnitin convention</span></div>"
        "<div class='sec-body'>"
        "<table style='width:100%;border-collapse:collapse'>"
        "<thead><tr>"
        "<th style='padding:8px 12px;text-align:left;font-size:11px;font-weight:700;"
        "text-transform:uppercase;letter-spacing:.08em;color:#64748b;"
        "background:#f8fafc;border-bottom:1px solid #e2e8f0;width:80px'>Score</th>"
        "<th style='padding:8px 12px;text-align:left;font-size:11px;font-weight:700;"
        "text-transform:uppercase;letter-spacing:.08em;color:#64748b;"
        "background:#f8fafc;border-bottom:1px solid #e2e8f0;width:200px'>Meaning</th>"
        "<th style='padding:8px 12px;text-align:left;font-size:11px;font-weight:700;"
        "text-transform:uppercase;letter-spacing:.08em;color:#64748b;"
        "background:#f8fafc;border-bottom:1px solid #e2e8f0'>What it indicates</th>"
        "</tr></thead>"
        "<tbody>" + rows + "</tbody>"
        "</table>"
        "<div style='margin-top:12px;font-size:11px;color:#64748b;line-height:1.6'>"
        "&#42; Scores between 1% and 19% are shown as \u201c*%\u201d because faint "
        "AI-like patterns in this range are usually false alarms \u2014 the same "
        "convention Turnitin uses for its AI writing score."
        "</div>"
        "</div></div>"
    )


def _signal_rows(signal_summary: dict[str, Any]) -> str:
    """Build HTML rows for the signal summary table."""
    rows = ""
    for key, data in signal_summary.items():
        label = _SIGNAL_LABELS.get(key, key.replace("_", " ").title())
        avg = _coerce(data.get("average") if isinstance(data, dict) else data)
        peak = _coerce(data.get("peak") if isinstance(data, dict) else data)
        color = _risk_color(avg)
        rows += (
            "<tr>"
            "<td style='padding:9px 12px;font-size:12px;color:#334155'>"
            + _esc(label)
            + "</td>"
            "<td style='padding:9px 12px'>" + _bar(avg, color) + "</td>"
            "<td style='padding:9px 12px;font-size:12px;font-weight:700;"
            "color:#0f172a;text-align:right'>" + _pct(peak) + "</td>"
            "</tr>"
        )
    return rows


def _submission_card(entry: dict[str, Any]) -> str:
    """Build HTML for one submission evidence card."""
    name = _esc(str(entry.get("name") or "Submission"))
    prob = _coerce(entry.get("ai_probability"))
    conf = _coerce(entry.get("confidence"))
    status = _esc(str(entry.get("status") or "Review Signal"))
    language = _esc(str(entry.get("language") or ""))
    indicators = entry.get("indicators") or []
    signals = entry.get("signals") or {}
    annotated = entry.get("annotated_snippet") or []

    border = _risk_color(prob)
    card_band = _score_band(prob)
    conf_display = _pct(conf)
    if entry.get("error"):
        # Not scored: the 0.0 is a placeholder, and printing it as "0% / No AI
        # patterns detected" told the reader the file was checked and clean.
        border = "#94a3b8"
        card_band = {"display": "—", "label": "Not scored"}
        conf_display = "—"
        bg = "#f8fafc"
        badge_bg = "#f1f5f9"
        badge_fg = "#475569"
    elif prob >= 0.70:
        bg = "#fef2f2"
        badge_bg = "#fee2e2"
        badge_fg = "#991b1b"
    elif prob >= 0.40:
        bg = "#fffbeb"
        badge_bg = "#fef3c7"
        badge_fg = "#92400e"
    else:
        bg = "#f0fdf4"
        badge_bg = "#dcfce7"
        badge_fg = "#166534"

    # Indicator pills
    pills = "".join(
        "<span style='display:inline-block;background:#f1f5f9;"
        "border:1px solid #e2e8f0;border-radius:999px;"
        "padding:3px 10px;font-size:11px;color:#475569;margin:2px'>"
        + _esc(str(ind))
        + "</span>"
        for ind in indicators[:5]
    )

    # Signal mini-bars
    sig_html = ""
    for sig_key, sig_val in list(signals.items())[:6]:
        lbl = _SIGNAL_LABELS.get(sig_key, sig_key.replace("_", " ").title())
        sv = _coerce(sig_val)
        color = _risk_color(sv)
        w = int(sv * 100)
        sig_html += (
            "<div style='margin-bottom:6px'>"
            "<div style='display:flex;justify-content:space-between;"
            "font-size:11px;color:#64748b;margin-bottom:3px'>"
            "<span>" + _esc(lbl) + "</span>"
            "<span style='font-weight:700;color:#0f172a'>" + _pct(sv) + "</span>"
            "</div>"
            "<div style='height:5px;background:#e2e8f0;border-radius:999px;overflow:hidden'>"
            "<div style='width:"
            + str(w)
            + "%;height:100%;background:"
            + color
            + ";border-radius:999px'></div>"
            "</div>"
            "</div>"
        )

    # Annotated code snippet
    code_rows = ""
    for line_info in annotated[:30]:
        ln_num = int(line_info.get("line", 0))
        ln_text = _esc(str(line_info.get("text", "")))
        flagged = bool(line_info.get("flagged"))
        row_bg = "#2d1f06" if flagged else "#0f172a"
        ln_color = "#fbbf24" if flagged else "#475569"
        text_color = "#fef3c7" if flagged else "#cbd5e1"
        code_rows += (
            "<tr style='background:" + row_bg + "'>"
            "<td style='width:40px;text-align:right;color:"
            + ln_color
            + ";background:#111827;border-right:1px solid #1e293b;"
            "padding:1px 8px;font-size:11px;vertical-align:top'>"
            + str(ln_num)
            + "</td>"
            "<td style='color:"
            + text_color
            + ";white-space:pre-wrap;overflow-wrap:anywhere;"
            "padding:1px 10px;font-size:11px;vertical-align:top'>" + ln_text + "</td>"
            "</tr>"
        )

    snippet = ""
    if code_rows:
        snippet = (
            "<div style='margin-top:14px;border:1px solid #1e293b;"
            "border-radius:8px;overflow:hidden'>"
            "<div style='background:#1e293b;color:#94a3b8;font-size:10px;"
            "font-weight:700;padding:7px 12px;display:flex;"
            "justify-content:space-between'>"
            "<span>" + name + "</span>"
            "<span style='color:#64748b'>Amber lines matched LLM fingerprints</span>"
            "</div>"
            "<table style='width:100%;border-collapse:collapse;"
            "font-family:SFMono-Regular,Consolas,monospace;background:#0f172a'>"
            + code_rows
            + "</table>"
            "</div>"
        )

    return (
        "<div style='border:1px solid " + border + ";border-radius:12px;"
        "background:" + bg + ";margin-bottom:16px;overflow:hidden'>"
        "<div style='padding:14px 18px;display:flex;align-items:flex-start;"
        "justify-content:space-between;flex-wrap:wrap'>"
        "<div>"
        "<div style='display:flex;align-items:center;flex-wrap:wrap'>"
        "<span style='font-size:14px;font-weight:700;color:#0f172a;margin-right:8px'>"
        + name
        + "</span>"
        "<span style='background:"
        + badge_bg
        + ";color:"
        + badge_fg
        + ";border-radius:999px;padding:3px 10px;font-size:11px;font-weight:800;margin-right:8px'>"
        + status
        + "</span>"
        + (
            "<span style='background:#f1f5f9;color:#64748b;border-radius:999px;"
            "padding:3px 10px;font-size:11px'>" + language + "</span>"
            if language
            else ""
        )
        + "</div>"
        "<div style='margin-top:8px;display:flex;flex-wrap:wrap'>"
        "<div style='margin-right:16px'>"
        "<div style='font-size:10px;font-weight:700;text-transform:uppercase;"
        "letter-spacing:.08em;color:#64748b'>AI Probability</div>"
        "<div style='font-size:22px;font-weight:900;color:"
        + border
        + "'>"
        + card_band["display"]
        + "</div>"
        "<div style='font-size:10px;font-weight:700;color:#64748b;"
        "margin-top:1px'>" + _esc(card_band["label"]) + "</div>"
        "</div>"
        "<div>"
        "<div style='font-size:10px;font-weight:700;text-transform:uppercase;"
        "letter-spacing:.08em;color:#64748b'>Confidence</div>"
        "<div style='font-size:22px;font-weight:900;color:#0f172a'>"
        + conf_display
        + "</div>"
        "</div>"
        "</div>"
        + ("<div style='margin-top:10px'>" + pills + "</div>" if pills else "")
        + "</div>"
        "<div style='min-width:200px;flex:1;max-width:320px;margin-left:20px'>"
        + sig_html
        + "</div>"
        "</div>" + snippet + "</div>"
    )


def build_ai_originality_report_html(job: dict[str, Any]) -> str:
    """Build a Turnitin-grade printable AI Detector originality report.

    Args:
        job: The job dict from _jobs / job.json, must have job_type == 'ai_detector'.

    Returns:
        Complete HTML string ready for WeasyPrint or browser rendering.
    """
    ai = job.get("ai_detection") if isinstance(job.get("ai_detection"), dict) else {}
    submissions = (
        ai.get("submissions") if isinstance(ai.get("submissions"), list) else []
    )
    timestamp = datetime.now(timezone.utc).strftime("%B %d, %Y at %H:%M UTC")
    report_id = str(job.get("id") or "")
    assignment = _esc(str(job.get("assignment_name") or "AI Generated Code Review"))
    course = _esc(str(job.get("course_name") or "Course"))
    total_files = int(ai.get("total_files") or job.get("file_count") or 0)
    flagged = int(ai.get("flagged_count") or 0)
    highest = _coerce(ai.get("highest_score"))
    average = _coerce(ai.get("average_score"))

    band = _score_band(highest)
    avg_band = _score_band(average)
    entries = [e for e in submissions if isinstance(e, dict)]
    if entries and all(e.get("error") for e in entries):
        # No file was scored (too short, or the analysis failed): the 0.0 is a
        # placeholder, and banding it printed "0% - No AI patterns detected"
        # above cards that each say "Not scored".
        band = avg_band = _NOT_SCORED_BAND
    risk_color = band["color"]
    risk_bg = band["bg"]

    # Dynamic CSS rules that need variable values
    dynamic_css = (
        ".score-banner{background:"
        + risk_bg
        + ";border-bottom:3px solid "
        + risk_color
        + ";padding:18px 36px;display:flex;align-items:center;"
        "flex-wrap:wrap}"
        ".score-circle{width:72px;height:72px;border-radius:50%;background:"
        + risk_color
        + ";display:flex;align-items:center;justify-content:center;flex-shrink:0}"
        ".score-circle span{font-size:20px;font-weight:900;color:#fff}"
    )

    # Signal summary section
    signal_summary = ai.get("signal_summary") or {}
    sig_rows = _signal_rows(signal_summary)
    signal_section = ""
    if sig_rows:
        signal_section = (
            "<div class='sec'>"
            "<div class='sec-head'><h2>Signal Summary</h2>"
            "<span style='font-size:11px;color:#64748b'>Batch averages and peaks</span></div>"
            "<div class='sec-body'>"
            "<table style='width:100%;border-collapse:collapse'>"
            "<thead><tr>"
            "<th style='padding:8px 12px;text-align:left;font-size:11px;font-weight:700;"
            "text-transform:uppercase;letter-spacing:.08em;color:#64748b;"
            "background:#f8fafc;border-bottom:1px solid #e2e8f0'>Signal</th>"
            "<th style='padding:8px 12px;text-align:left;font-size:11px;font-weight:700;"
            "text-transform:uppercase;letter-spacing:.08em;color:#64748b;"
            "background:#f8fafc;border-bottom:1px solid #e2e8f0'>Batch Average</th>"
            "<th style='padding:8px 12px;text-align:right;font-size:11px;font-weight:700;"
            "text-transform:uppercase;letter-spacing:.08em;color:#64748b;"
            "background:#f8fafc;border-bottom:1px solid #e2e8f0'>Peak</th>"
            "</tr></thead>"
            "<tbody>" + sig_rows + "</tbody>"
            "</table></div></div>"
        )

    # Submission cards
    cards = "".join(_submission_card(e) for e in submissions if isinstance(e, dict))
    if not cards:
        cards = "<div style='color:#64748b;font-size:13px'>No AI evidence stored for this report.</div>"

    return (
        "<!doctype html>"
        "<html lang='en'>"
        "<head>"
        "<meta charset='utf-8'/>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'/>"
        "<title>AI Detection Report — " + assignment + "</title>"
        "<style>" + _BASE_CSS + dynamic_css + "</style>"
        "</head>"
        "<body>"
        "<div class='shell'>"
        "<div class='conf-banner'>"
        "Confidential \u2014 AI Detector Evidence Report \u2014 Authorized Use Only"
        "</div>"
        "<header class='rpt-header'>"
        "<div style='display:flex;align-items:flex-start;"
        "justify-content:space-between;flex-wrap:wrap'>"
        "<div style='display:flex;align-items:center'>"
        "<div style='width:44px;height:44px;background:rgba(255,255,255,.18);"
        "border-radius:10px;display:flex;align-items:center;justify-content:center;font-weight:900;"
        "font-size:16px;border:1.5px solid rgba(255,255,255,.25);margin-right:14px'>ID</div>"
        "<div>"
        "<div style='font-size:10px;font-weight:700;letter-spacing:.12em;"
        "text-transform:uppercase;color:rgba(255,255,255,.75);margin-bottom:4px'>"
        "AI Detection Evidence</div>"
        "<h1 style='font-size:20px;font-weight:800;color:#fff'>" + assignment + "</h1>"
        "<div style='font-size:12px;color:rgba(255,255,255,.75);margin-top:3px'>"
        + course
        + "</div>"
        "</div></div>"
        "<div style='text-align:right;font-size:11px;color:rgba(255,255,255,.80);line-height:1.7;margin-top:10px'>"
        "<div><strong style='color:#fff'>Generated</strong><br>" + timestamp + "</div>"
        "<div style='margin-top:6px'><strong style='color:#fff'>Report ID</strong><br>"
        + _esc(report_id)
        + "</div>"
        "</div></div>"
        "</header>"
        "<div class='score-banner'>"
        "<div class='score-circle'><span>" + band["display"] + "</span></div>"
        "<div>"
        "<div style='font-size:17px;font-weight:800;color:" + risk_color + "'>"
        "AI-Generated Code Score: "
        + band["display"]
        + " &nbsp;\u2014&nbsp; "
        + _esc(band["label"])
        + "</div>"
        "<div style='font-size:12px;color:#475569;margin-top:4px;max-width:520px'>"
        + _esc(band["description"])
        + "</div>"
        "<div style='font-size:11px;color:#64748b;margin-top:5px'>"
        "Fused from 8 independent detection signals. Like Turnitin's AI writing "
        "score, this is an interpretation aid \u2014 not proof of misconduct."
        + (
            " Scores under 20% are shown as \u201c*%\u201d (false-positive protection)."
            if band["display"] == "*%"
            else ""
        )
        + "</div>"
        "</div>"
        "<div class='chips'>"
        "<div class='chip'><span class='chip-val'>"
        + str(total_files)
        + "</span><span class='chip-lbl'>Files</span></div>"
        "<div class='chip'><span class='chip-val'>"
        + str(flagged)
        + "</span><span class='chip-lbl'>Flagged</span></div>"
        "<div class='chip'><span class='chip-val' style='color:"
        + risk_color
        + "'>"
        + band["display"]
        + "</span><span class='chip-lbl'>Highest</span></div>"
        "<div class='chip'><span class='chip-val' style='color:"
        + avg_band["color"]
        + "'>"
        + avg_band["display"]
        + "</span><span class='chip-lbl'>Average</span></div>"
        "</div>"
        "</div>"
        "<main>" + _band_interpretation_table(band["label"]) + "<div class='sec'>"
        "<div class='sec-head'><h2>Detection Methodology</h2>"
        "<span style='font-size:11px;color:#64748b'>8-signal ensemble</span></div>"
        "<div class='sec-body' style='display:flex;flex-wrap:wrap'>"
        "<div style='border-left:3px solid #2563eb;background:#f8fafc;padding:10px 12px;"
        "border-radius:0 6px 6px 0;font-size:12px;color:#334155;flex:1;min-width:200px;margin-right:10px;margin-bottom:10px'>"
        "<strong style='display:block;color:#0f172a;margin-bottom:3px'>"
        "Token Entropy &amp; Perplexity</strong>"
        "LLMs produce lower-entropy token streams. We measure bigram entropy and invert it."
        "</div>"
        "<div style='border-left:3px solid #2563eb;background:#f8fafc;padding:10px 12px;"
        "border-radius:0 6px 6px 0;font-size:12px;color:#334155;flex:1;min-width:200px;margin-right:10px;margin-bottom:10px'>"
        "<strong style='display:block;color:#0f172a;margin-bottom:3px'>"
        "Burstiness &amp; Rhythm</strong>"
        "Human code has irregular complexity bursts. LLM code is uniformly structured."
        "</div>"
        "<div style='border-left:3px solid #2563eb;background:#f8fafc;padding:10px 12px;"
        "border-radius:0 6px 6px 0;font-size:12px;color:#334155;flex:1;min-width:200px;margin-right:10px;margin-bottom:10px'>"
        "<strong style='display:block;color:#0f172a;margin-bottom:3px'>"
        "LLM Fingerprint Library</strong>"
        "19 curated regex fingerprints (comment, naming and structure families) "
        "honed on GPT-4 / Claude / Copilot output, matched at phrase level only "
        "with per-family saturation caps so one comment style cannot flag a file."
        "</div>"
        "<div style='border-left:3px solid #2563eb;background:#f8fafc;padding:10px 12px;"
        "border-radius:0 6px 6px 0;font-size:12px;color:#334155;flex:1;min-width:200px;margin-right:10px;margin-bottom:10px'>"
        "<strong style='display:block;color:#0f172a;margin-bottom:3px'>"
        "AST Structural Entropy</strong>"
        "LLMs produce ASTs with very uniform node-type distributions."
        "</div>"
        "<div style='border-left:3px solid #2563eb;background:#f8fafc;padding:10px 12px;"
        "border-radius:0 6px 6px 0;font-size:12px;color:#334155;flex:1;min-width:200px;margin-right:10px;margin-bottom:10px'>"
        "<strong style='display:block;color:#0f172a;margin-bottom:3px'>"
        "Vocabulary Richness</strong>"
        "Type-Token Ratio and hapax legomena ratio. LLMs reuse a smaller vocabulary."
        "</div>"
        "<div style='border-left:3px solid #2563eb;background:#f8fafc;padding:10px 12px;"
        "border-radius:0 6px 6px 0;font-size:12px;color:#334155;flex:1;min-width:200px;margin-bottom:10px'>"
        "<strong style='display:block;color:#0f172a;margin-bottom:3px'>"
        "Stylometry Profile</strong>"
        "Comment formality, generic naming, type-hint saturation, docstring density."
        "</div>"
        "</div></div>"
        "<div class='notice' style='background:#f0fdf4;border-color:#bbf7d0;"
        "color:#166534'>"
        "<strong style='color:#14532d'>Measured, not asserted.</strong> "
        + _measured_fp_sentence()
        + "</div>"
        "<div class='notice'>"
        "<strong>Built for source code.</strong> Commercial AI-writing "
        "indicators are calibrated for prose: Turnitin's own file requirements "
        "state AI detection is &ldquo;most reliable for English prose&rdquo; "
        "(300+ words) and that non-prose formats such as code &ldquo;may not "
        "be accurately analyzed.&rdquo; This report parses the code itself - "
        "syntax tree, token statistics and phrase-level LLM fingerprints - and "
        "shows the exact lines behind every score."
        "</div>" + signal_section + "<div class='sec'>"
        "<div class='sec-head'><h2>Submission Evidence</h2>"
        "<span style='font-size:11px;color:#64748b'>"
        + str(len(submissions))
        + " submission(s) \u2014 flagged lines highlighted in amber</span></div>"
        "<div class='sec-body'>" + cards + "</div>"
        "</div>"
        "<div class='notice'>"
        "&#9432; AI Detector results are review signals and should not be used as "
        "standalone misconduct findings. All flagged submissions require human review "
        "before any academic action is taken."
        "</div>"
        "</main>"
        "<footer>"
        "<span style='font-weight:700;color:#64748b'>IntegrityDesk</span>"
        "<span>Report ID: " + _esc(report_id) + " &middot; " + timestamp + "</span>"
        "<span>Prepared as an institutional evidence packet. Requires authorized sign-off.</span>"
        "</footer>"
        "</div>"
        "</body>"
        "</html>"
    )
