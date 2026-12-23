"""The Integrity Assessment Report must only state what the analysis found."""

from src.backend.infrastructure.integrity_assessment_report import (
    IntegrityAssessmentReportGenerator,
)
from src.backend.infrastructure.integrity_assessment_report_html import (
    render_integrity_report_html,
)

CODE_A = "def total(xs):\n    s = 0\n    for x in xs:\n        s += x\n    return s\n"
CODE_B = "def add_all(values):\n    acc = 0\n    for v in values:\n        acc += v\n    return acc\n"


def _job(**extra) -> dict:
    return {
        "id": "job-1",
        "assignment_name": "Lab 3",
        "course_name": "CSC108",
        "owner_user_id": "prof-1",
        "owner_user_email": "professor@example.edu",
        "results": [
            {
                "file_a": "a.py",
                "file_b": "b.py",
                "score": 0.93,
                "features": {"winnowing": 0.67, "fused_score": 1.0, "raw_score": 0.93},
                "contributions": {"winnowing": 3.0, "coverage": 1.0, "embedding": -0.2},
                "matching_blocks": [
                    {
                        "lines_a": "1-5",
                        "lines_b": "1-5",
                        "similarity": 0.95,
                        "clone_type": "Type 2",
                    }
                ],
                "code_a": CODE_A,
                "code_b": CODE_B,
            },
            {"file_a": "a.py", "file_b": "c.py", "score": 0.2, "features": {}},
            {"file_a": "b.py", "file_b": "c.py", "score": 0.4, "features": {}},
        ],
        **extra,
    }


def _render(job: dict) -> tuple:
    report = IntegrityAssessmentReportGenerator().generate_from_job(job)
    return report, render_integrity_report_html(report)


def test_the_uploader_is_never_named_as_the_student() -> None:
    report, page = _render(_job())

    assert report.student_display == ""
    assert "professor@example.edu" not in page
    assert "Whole class (3 submissions)" in page


def test_types_come_from_matched_blocks_not_from_scores() -> None:
    report, _ = _render(_job())

    top, *rest = report.pair_results
    assert (
        top.plagiarism_type == "T2"
    )  # the block says renamed, the 0.93 score once said "T1"
    assert all(
        p.plagiarism_type == "" for p in rest
    )  # no blocks, no type (0.2 was "T4")
    assert report.plagiarism_type_breakdown == {"T2": 1.0}


def test_the_appendix_shows_code_not_line_ranges() -> None:
    _, page = _render(_job())

    assert "acc += v" in page
    assert "1-5</div>" not in page


def test_engine_section_shows_what_raised_the_top_score() -> None:
    report, _ = _render(_job())

    assert [e.engine for e in report.engine_scores] == ["winnowing", "coverage"]
    assert abs(sum(e.score for e in report.engine_scores) - 1.0) < 1e-9
    assert [e.label for e in report.engine_scores] == [
        "Chunk hash match",
        "Matched-line coverage",
    ]


def test_class_context_is_computed_not_zero() -> None:
    report, _ = _render(_job())

    cc = report.class_context
    assert (cc.total_submissions, cc.total_pairs) == (3, 3)
    assert cc.median_similarity == 0.4
    assert abs(cc.flagged_ratio - 1 / 3) < 1e-9


def test_no_legal_claims_invented_policy_or_made_up_statistics() -> None:
    report, page = _render(_job())

    for phrase in (
        "preponderance",
        "FERPA",
        "bootstrap",
        "independent engines",
        "Sanctions Matrix",
        "Confidence Interval",
        "Course failure to suspension",
    ):
        assert phrase not in page, phrase
    assert report.sanctions_matrix == []
    assert "does not set or recommend any sanction" in page
    assert "confidence" not in report.to_dict()["pair_results"][0]


def test_bands_match_the_product() -> None:
    generator = IntegrityAssessmentReportGenerator()

    assert generator._classify_risk(0.35) == "moderate"
    assert generator._classify_risk(0.65) == "high"
    assert generator._classify_risk(0.85) == "critical"


def test_a_check_without_results_still_renders() -> None:
    report, page = _render({"id": "job-2", "results": []})

    assert report.pair_results == [] and report.engine_scores == []
    assert "Integrity Assessment Report" in page


def _ai_job() -> dict:
    return _job(
        ai_detection={
            "enabled": True,
            "total_files": 3,
            "flagged_count": 1,
            "average_score": 0.4,
            "highest_score": 0.82,
            "submissions": [
                {
                    "name": "a.py",
                    "ai_probability": 0.82,
                    "confidence": 0.6,
                    "signals": {"perplexity": 0.7},
                },
                {"name": "b.py", "ai_probability": 0.31, "confidence": 0.5},
                {
                    "name": "c.py",
                    "ai_probability": 0.0,
                    "confidence": 0.0,
                    "status": "Not scored",
                    "error": "analysis_failed",
                },
            ],
        }
    )


def test_per_file_ai_scores_come_from_the_detection_entries() -> None:
    report, page = _render(_ai_job())

    by_name = {f.filename: f for f in report.files}
    assert by_name["a.py"].ai_probability == 0.82
    assert by_name["a.py"].ai_signals == {"perplexity": 0.7}
    assert by_name["b.py"].ai_probability == 0.31
    assert "82.0%" in page


def test_a_file_the_detector_could_not_score_is_not_printed_as_zero() -> None:
    report, page = _render(_ai_job())

    by_name = {f.filename: f for f in report.files}
    assert by_name["c.py"].ai_scored is False
    assert by_name["a.py"].ai_scored is True
    ai_table = page[page.index("Per-File AI Detection Scores") :]
    row = ai_table[ai_table.index(">c.py<") :].split("</tr>")[0]
    assert "0.0%" not in row
    assert "Not scored" in row


def test_signal_breakdown_names_the_file_it_belongs_to() -> None:
    _, page = _render(_ai_job())

    breakdown = page[page.index("Signal Breakdown") :]
    assert breakdown.index(">a.py<") < breakdown.index("Perplexity")


def test_appendix_numbers_lines_at_newlines_only_like_the_matcher() -> None:
    """A form feed in a file must not shift the code printed for a matched block.

    The matcher numbers lines at ``\\n`` only; the appendix cut the block out with
    ``str.splitlines``, which also breaks at form feeds, so it printed the line
    above the match.
    """
    code_a = "# header\x0c page two\nx = 1\ndef total(xs):\n    return sum(xs)\n"
    job = _job()
    pair = job["results"][0]
    pair["code_a"] = code_a
    pair["matching_blocks"] = [
        {"lines_a": "3-4", "lines_b": "1-2", "similarity": 0.9, "clone_type": "Type 2"}
    ]
    report = IntegrityAssessmentReportGenerator().generate_from_job(job)
    block = report.pair_results[0].matched_blocks[0]
    assert block.lines_a == "def total(xs):\n    return sum(xs)"


def test_source_provenance_describes_the_whole_file_not_the_preview() -> None:
    """Jobs keep a 3000-character preview; the printed hash must be the full file's."""
    import hashlib

    from src.backend.api import server

    full = "".join(f"value_{i} = {i}\n" for i in range(400))  # well over 3000 chars
    job = _job(
        submissions={"a.py": full[:3000]},
        source_digests=server._source_digests({"a.py": full}),
    )
    report = IntegrityAssessmentReportGenerator().generate_from_job(job)

    (source,) = report.sources
    assert source.sha256 == hashlib.sha256(full.encode("utf-8")).hexdigest()
    assert source.line_count == 400
    assert source.file_size == len(full)


def test_a_final_newline_does_not_count_as_a_line() -> None:
    report = IntegrityAssessmentReportGenerator().generate_from_job(
        _job(submissions={"a.py": CODE_A})
    )
    assert report.sources[0].line_count == 5
