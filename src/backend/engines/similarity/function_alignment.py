"""Function alignment: how closely each function in one file matches its best counterpart.

A copied solution is often moved into the copier's own template: a different reader class,
different helpers, the algorithm pasted into ``solve()`` instead of ``main()``. Whole-file
measures then dilute the copied core with template code that independent authors share
just as often. This signal compares *functions* instead:

1. Each file is split into functions with tree-sitter. A file with no function large enough
   to compare (a top-level script) counts as one function.
2. Each function becomes a token sequence. Identifiers and literal values are replaced by
   placeholders (small integers are kept); keywords, operators and type names are kept.
   Comments are dropped.
3. Every function on the smaller side is aligned with its best match on the other side
   (``difflib.SequenceMatcher`` ratio, which respects token order). The score is the mean of
   those best ratios, weighted by function length.

Class-shared and starter code is masked (its tokens dropped) rather than deleted before
parsing: deleting a shared ``public static void main(...) {`` line dissolves the function it
opened, which cost ConPlag 0.07 AUC. Measured offline on labelled pairs with shared code
masked as production does: ConPlag AUC 0.940 against 0.875 for structural containment. It is a learned-fusion input and only
changes a score once an artifact trained with it ships.
"""

from __future__ import annotations

from collections.abc import Sequence
from difflib import SequenceMatcher
from functools import lru_cache

from src.backend.engines.similarity.structural_containment import _parser_for

#: Functions shorter than this many tokens (getters, one-line helpers) are not compared on
#: their own. They are too generic to say anything about copying.
MIN_FUNCTION_TOKENS = 20

#: Longest function compared, in tokens. ``SequenceMatcher`` is quadratic in the worst case,
#: so longer functions are compared on their leading part.
MAX_FUNCTION_TOKENS = 4_000

#: Most functions per file that are compared (the largest ones). Bounds the pairwise cost
#: for generated or library-sized files.
MAX_FUNCTIONS = 64

#: Upper bound on tokens read per file, as in ``structural_containment``.
MAX_FILE_TOKENS = 200_000

#: Small integer literals are kept because loop bounds and offsets (0, 1, 2, 10) are part of
#: an algorithm's shape; longer literals are replaced by a placeholder.
MAX_KEPT_INTEGER_DIGITS = 2

_FUNCTION_TYPES = frozenset(
    {
        "function_definition",  # Python, C, C++
        "method_declaration",  # Java, C#, Go
        "constructor_declaration",  # Java, C#
        "function_declaration",  # JavaScript, TypeScript, Go
        "method_definition",  # JavaScript, TypeScript
        "function_item",  # Rust
    }
)
_IDENTIFIER_TYPES = frozenset(
    {
        "identifier",
        "field_identifier",
        "property_identifier",
        "shorthand_property_identifier",
    }
)
_INTEGER_TYPES = frozenset(
    {
        "decimal_integer_literal",
        "integer",
        "number",
        "number_literal",
        "int_literal",
        "integer_literal",
    }
)
_OTHER_LITERAL_TYPES = frozenset(
    {"string_content", "character", "float", "true", "false", "none", "null"}
)
_COMMENT_TYPES = frozenset({"comment", "line_comment", "block_comment", "doc_comment"})

_IDENTIFIER = "ID"
_LITERAL = "LIT"


def _leaf_token(node_type: str, text: str) -> str:
    """Normalised token for one leaf node."""
    if node_type in _IDENTIFIER_TYPES:
        return _IDENTIFIER
    if node_type in _INTEGER_TYPES:
        return (
            text
            if len(text) <= MAX_KEPT_INTEGER_DIGITS and text.isdigit()
            else _LITERAL
        )
    if node_type.endswith("_literal") or node_type in _OTHER_LITERAL_TYPES:
        return _LITERAL
    if node_type == "type_identifier":
        return f"T:{text}"
    if node_type in {"primitive_type", "predefined_type"}:
        return text
    return node_type


def function_tokens(
    code: str, language: str, removed_lines: frozenset[int] = frozenset()
) -> list[list[str]] | None:
    """Normalised token sequence of each function, in source order.

    Code outside every function (and every nested function's own body) is not included.
    Tokens on ``removed_lines`` (1-based; class-shared or starter code) are left out, but
    the file is parsed whole, so removing a shared method header does not dissolve the
    function around it. Returns None when no parser is available for ``language``.
    """
    parser = _parser_for(language)
    if parser is None:
        return None
    tree = parser.parse(code.encode("utf-8", errors="replace"))
    functions: list[tuple[int, list[str]]] = []
    outside: list[str] = []
    budget = MAX_FILE_TOKENS
    # (node, the token list it writes into)
    stack: list[tuple[object, list[str]]] = [(tree.root_node, outside)]
    while stack and budget > 0:
        node, sink = stack.pop()
        node_type = node.type  # type: ignore[attr-defined]
        if node_type in _COMMENT_TYPES:
            continue
        if node_type in _FUNCTION_TYPES:
            own: list[str] = []
            functions.append((node.start_byte, own))  # type: ignore[attr-defined]
            sink = own
        children = node.children  # type: ignore[attr-defined]
        if not children:
            line = node.start_point[0] + 1  # type: ignore[attr-defined]
            if line not in removed_lines:
                text = node.text.decode("utf-8", errors="replace")  # type: ignore[attr-defined]
                sink.append(_leaf_token(node_type, text))
                budget -= 1
            continue
        stack.extend((child, sink) for child in reversed(children))
    functions.sort(key=lambda item: item[0])
    return [tokens for _, tokens in functions] or ([outside] if outside else [])


@lru_cache(maxsize=2048)
def comparable_units(
    code: str, language: str, removed_lines: frozenset[int] = frozenset()
) -> tuple[tuple[str, ...], ...] | None:
    """Functions of ``code`` that are compared, longest first; None without a parser.

    Cached, because each file takes part in many pairs.
    """
    functions = function_tokens(code, language, removed_lines)
    if functions is None:
        return None
    units = [f for f in functions if len(f) >= MIN_FUNCTION_TOKENS]
    if not units:
        # A script, or only tiny functions: compare the whole file as one unit.
        whole = [token for f in functions for token in f]
        units = [whole] if whole else []
    units.sort(key=len, reverse=True)
    return tuple(tuple(u[:MAX_FUNCTION_TOKENS]) for u in units[:MAX_FUNCTIONS])


def _best_ratio(unit: Sequence[str], others: Sequence[Sequence[str]]) -> float:
    """Highest ``SequenceMatcher`` ratio between ``unit`` and any of ``others``.

    The cheap upper bounds (``real_quick_ratio``, ``quick_ratio``) skip candidates that
    cannot beat the best ratio found so far; the result is the same as the full search.
    """
    matcher = SequenceMatcher(None, autojunk=False)
    matcher.set_seq2(unit)
    best = 0.0
    for other in others:
        matcher.set_seq1(other)
        if matcher.real_quick_ratio() <= best or matcher.quick_ratio() <= best:
            continue
        best = max(best, matcher.ratio())
        if best >= 1.0:
            break
    return best


def align_units(
    units_a: Sequence[Sequence[str]], units_b: Sequence[Sequence[str]]
) -> float:
    """Length-weighted mean best-match ratio of the smaller side's units; 0.0 if either is empty."""
    if not units_a or not units_b:
        return 0.0
    size_a = sum(len(u) for u in units_a)
    size_b = sum(len(u) for u in units_b)
    side, other = (units_a, units_b) if size_a <= size_b else (units_b, units_a)
    total = sum(len(u) for u in side)
    if total == 0:
        return 0.0
    return sum(_best_ratio(u, other) * len(u) for u in side) / total


def function_alignment(
    code_a: str,
    code_b: str,
    language: str | None,
    removed_a: frozenset[int] = frozenset(),
    removed_b: frozenset[int] = frozenset(),
) -> float | None:
    """Function alignment of two files in one language, or None without a parser.

    ``removed_a`` / ``removed_b`` are the 1-based line numbers of each file's class-shared
    or starter code; pass the original source with them, not the source with those lines
    deleted.
    """
    if not language:
        return None
    units_a = comparable_units(code_a, language, removed_a)
    if units_a is None:
        return None
    units_b = comparable_units(code_b, language, removed_b)
    if units_b is None:
        return None
    return align_units(units_a, units_b)
