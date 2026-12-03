"""C/C++ preprocessor directives are not LLM-style comments.

The fingerprint ``# Define ...`` is case-insensitive, so ``#define MAX 10``
matched it, and a human C file using macros scored 0.388 where the same
program with an ``enum`` scored 0.099.
"""

from src.backend.engines.ai.signals import compute_pattern_library_signal
from src.backend.engines.similarity.ai_detection import _LLM_COMMENT_PATTERNS

MACRO_PROGRAM = """\
#include <stdio.h>
#define MAX 10
#define MIN 0
#define STEP 2

int main(void) {
    int total = 0;
    for (int i = MIN; i < MAX; i += STEP) {
        total += i;
    }
    printf("%d\\n", total);
    return 0;
}
"""


def test_define_directives_do_not_fire_the_pipeline_fingerprint() -> None:
    """The live pattern-library signal ignores ``#define`` lines."""
    assert compute_pattern_library_signal(MACRO_PROGRAM) == 0.0


def test_define_directives_do_not_fire_the_engine_comment_patterns() -> None:
    """The similarity engine's copy of the comment patterns ignores them too."""
    hits = sum(len(pattern.findall(MACRO_PROGRAM)) for pattern in _LLM_COMMENT_PATTERNS)
    assert hits == 0


def test_python_define_comment_still_counts() -> None:
    """The fingerprint still catches the LLM-style Python comment it targets."""
    code = "# Define the grid size\nsize = 10\n# Compute the total\ntotal = size * 2\n"
    assert compute_pattern_library_signal(code) > 0.0
