"""The AST feature must not depend on which file of a pair comes first.

The learned fusion model weights ``ast`` at about -2.9 logits. When the feature
was computed from file A's evidence only, renaming two students' files moved a
pair's score by up to 0.21 and changed the band of 4% of labelled pairs.
"""

from src.backend.engines.ast_multi_layer import compute_ast_layer_scores

#: A small, flat solution: few functions, calls or branches.
SMALL = """\
n = int(input())
print(n * 2)
"""

#: A larger solution of a different shape: functions, loops and branches.
LARGE = """\
def read_numbers(count):
    values = []
    for _ in range(count):
        values.append(int(input()))
    return values


def classify(value):
    if value < 0:
        return "negative"
    elif value == 0:
        return "zero"
    return "positive"


def summarize(values):
    totals = {}
    for value in values:
        label = classify(value)
        totals[label] = totals.get(label, 0) + 1
    while values and values[-1] == 0:
        values.pop()
    return totals, max(values) if values else None


print(summarize(read_numbers(int(input()))))
"""

LAYER_KEYS = (
    "final_score",
    "shape_similarity",
    "node_type_similarity",
    "control_flow_similarity",
    "semantic_node_similarity",
    "component_similarity",
    "boilerplate_discount",
    "divergence_score",
)


def test_layer_scores_are_independent_of_pair_order() -> None:
    """Every numeric layer score is the same for (a, b) and (b, a)."""
    forward = compute_ast_layer_scores(SMALL, LARGE)
    backward = compute_ast_layer_scores(LARGE, SMALL)
    for key in LAYER_KEYS:
        assert forward[key] == backward[key], f"{key} depends on pair order"


def test_final_score_averages_both_files() -> None:
    """The score sits between the two files' one-sided scores, not at file A's."""
    one_sided_small = compute_ast_layer_scores(SMALL, SMALL)["final_score"]
    one_sided_large = compute_ast_layer_scores(LARGE, LARGE)["final_score"]
    assert one_sided_small < one_sided_large, "fixture files should differ in size"

    mixed = compute_ast_layer_scores(SMALL, LARGE)
    divergence = mixed["divergence_score"]
    expected = (one_sided_small + one_sided_large) / 2 * (1.0 - divergence * 0.5)
    assert abs(mixed["final_score"] - expected) < 1e-9
