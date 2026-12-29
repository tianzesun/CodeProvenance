"""Identifiers with accented letters are identifiers, so renaming them is still a match.

Python 3 and Java both allow names such as ``élèves`` or ``données``. The
identifier patterns only knew ASCII letters, so a renamed copy of a program
written with French names lost its matched code and much of its overlap.
"""

from __future__ import annotations

from src.backend.engines.similarity.code_matching import CodeHighlighter
from src.backend.engines.similarity.code_scan import scan
from src.backend.engines.similarity.token_similarity import TokenSimilarity
from src.backend.engines.similarity.winnowing_similarity import EnhancedWinnowingSimilarity

ORIGINAL = """def moyenne(données):
    somme = 0
    for élément in données:
        somme += élément
    résultat = somme / len(données)
    return résultat
"""

RENAMED = """def average(values):
    total = 0
    for item in values:
        total += item
    result = total / len(values)
    return result
"""


def _score(finding) -> float:
    return float(getattr(finding, "score", finding))


def test_an_accented_name_is_one_identifier_token() -> None:
    """``élément`` was split into an operator ``é`` and an identifier ``lément``."""
    assert ("ident", "élément") in list(scan("x = élément + 1\n"))
    assert list(scan("x1 = foo(2) + $y\n")) == [
        ("ident", "x1"),
        ("op", "="),
        ("ident", "foo"),
        ("op", "("),
        ("number", "2"),
        ("op", ")"),
        ("op", "+"),
        ("ident", "$y"),
    ]


def test_a_renamed_copy_of_accented_code_shows_its_matched_lines() -> None:
    """The results page showed no matched code for this copy."""
    result = CodeHighlighter().find_matching_segments(ORIGINAL, RENAMED)
    assert result.total_matched_lines_a == 6, "the whole program is the copy"


def test_a_renamed_copy_of_accented_code_keeps_its_token_overlap() -> None:
    """Fingerprint and winnowing treat accented names like any other name."""
    fingerprint = TokenSimilarity().compare({"raw": ORIGINAL}, {"raw": RENAMED})
    winnowing = EnhancedWinnowingSimilarity().compare({"raw": ORIGINAL}, {"raw": RENAMED})
    assert _score(fingerprint) == 1.0
    assert _score(winnowing) == 1.0


def test_ascii_normalisation_is_unchanged() -> None:
    """Pure-ASCII lines normalise exactly as before, including ``$`` names."""
    highlighter = CodeHighlighter()
    assert highlighter._normalize_identifiers("x1 = foo(2) + 3.5") == (
        "IDENT = IDENT(LITERAL) + LITERAL"
    )
    assert highlighter._normalize_identifiers("$x = 1abc") == "$IDENT = 1abc"
