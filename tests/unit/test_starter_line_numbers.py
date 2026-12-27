"""Matched-code line numbers refer to the files as uploaded, with starter code in place."""

from src.backend.application.services.batch_detection_service import (
    BatchDetectionService,
    _original_line_span,
)

STARTER = (
    "import sys\n"
    "\n"
    "def read_numbers(path):\n"
    "    with open(path) as handle:\n"
    "        return [int(line) for line in handle if line.strip()]\n"
    "\n"
    "def write_result(value):\n"
    "    sys.stdout.write(str(value) + '\\n')\n"
)

COPIED = (
    "def running_median(values):\n"
    "    window = []\n"
    "    medians = []\n"
    "    for item in values:\n"
    "        window.append(item)\n"
    "        window.sort()\n"
    "        middle = len(window) // 2\n"
    "        medians.append(window[middle])\n"
    "    return medians\n"
)


def _block_lines(code: str, span: str) -> list[str]:
    start, end = (int(part) for part in span.split("-"))
    return code.split("\n")[start - 1 : end]


def test_matched_lines_point_at_the_copied_code_not_the_handout() -> None:
    """Ranges were found on the files without the handout but stored beside the originals."""
    files = {
        "alice.py": STARTER + "\n" + COPIED + "\nwrite_result(running_median([3, 1, 2]))\n",
        "bob.py": STARTER + "\n# my solution\nTOTAL = 0\n\n" + COPIED,
    }
    service = BatchDetectionService(starter_sources=[STARTER])
    result = service._compare_single_pair(
        files, "alice.py", "bob.py", _highlighter()
    )
    assert result.matching_blocks, "the copied function should be matched"
    assert result.code_a == files["alice.py"]
    assert result.code_b == files["bob.py"]
    shown_a = "\n".join(
        line
        for block in result.matching_blocks
        for line in _block_lines(result.code_a, block["lines_a"])
    )
    shown_b = "\n".join(
        line
        for block in result.matching_blocks
        for line in _block_lines(result.code_b, block["lines_b"])
    )
    for text in ("def running_median", "medians.append(window[middle])"):
        assert text in shown_a and text in shown_b
    assert "def read_numbers" not in shown_a + shown_b


def test_without_starter_code_the_numbers_and_text_are_unchanged() -> None:
    files = {"a.py": COPIED, "b.py": "# note\n" + COPIED}
    service = BatchDetectionService()
    result = service._compare_single_pair(files, "a.py", "b.py", _highlighter())
    assert result.code_a == COPIED
    assert result.code_b == files["b.py"]


def test_original_line_span_maps_through_removed_lines() -> None:
    kept = (1, 2, 9, 10, 11)
    assert _original_line_span(3, 5, kept) == "9-11"
    assert _original_line_span(1, 2, ()) == "1-2"
    assert _original_line_span(4, 99, kept) == "10-11"


def _highlighter():
    from src.backend.engines.similarity.code_matching import CodeHighlighter

    return CodeHighlighter(min_match_length=4)
