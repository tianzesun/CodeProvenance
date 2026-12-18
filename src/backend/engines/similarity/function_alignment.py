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
3. Functions the program never calls are left out: only code reachable from an entry point
   (``main``, or top-level script code) or callable from outside the file (public, exported,
   annotated) is compared. Unused template libraries and padding then stop diluting the
   copied core. A file with no entry point keeps every function.
4. Every function on the smaller side is aligned with its best match on the other side
   (``difflib.SequenceMatcher`` ratio, which respects token order). The score is the mean of
   those best ratios, weighted by function length.

Class-shared and starter code is masked (its tokens dropped) rather than deleted before
parsing: deleting a shared ``public static void main(...) {`` line dissolves the function it
opened, which cost ConPlag 0.07 AUC. Measured offline on labelled pairs with shared code
masked as production does: ConPlag AUC 0.950 (0.940 before unreachable functions were left
out) against 0.875 for structural containment. It is a learned-fusion input: changing how it
is computed needs a retrained artifact shipped with the change.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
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

#: Below this many compared tokens on the smaller side, alignment is blended toward the
#: caller's fallback (structural containment) in proportion to size. Placeholders erase
#: names and values, so two short independent solutions to one task align almost token for
#: token: on generated short-Python classes, 12 of 112 innocent pairs aligned at >=0.8, and 2
#: did after blending, with copies unchanged. ConPlag pairs are all above it.
#: BENCHMARK_WORK.md § 1.7.
SIZE_BLEND_TOKENS = 150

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

#: Leaf types whose text names something a function body can refer to.
_NAME_TYPES = _IDENTIFIER_TYPES | {"type_identifier"}

#: Functions that start a program.
_ENTRY_NAMES = frozenset({"main", "Main"})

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


@dataclass
class _Function:
    """One function (or the code outside every function) as read from the tree."""

    name: str | None
    start: int
    exported: bool = False
    tokens: list[str] = field(default_factory=list)
    references: set[str] = field(default_factory=set)


def _function_name(node: object) -> str | None:
    """Declared name of a function node; C and C++ keep it inside nested declarators."""
    name = node.child_by_field_name("name")  # type: ignore[attr-defined]
    if name is None:
        declarator = node.child_by_field_name("declarator")  # type: ignore[attr-defined]
        while declarator is not None:
            inner = declarator.child_by_field_name("declarator")
            if inner is None:
                break
            declarator = inner
        name = declarator
    if name is None:
        return None
    return name.text.decode("utf-8", errors="replace").split("::")[-1]


def _is_exported(node: object, name: str | None, language: str) -> bool:
    """Whether code outside this file can call the function (a test harness, a framework).

    Each language's own visibility rule: public or annotated in Java and C#, not ``static``
    in C and C++, capitalised in Go, ``pub`` in Rust, exported or a class method in
    JavaScript and TypeScript, and not ``_private`` (or a dunder, or decorated) in Python.
    """
    children = node.children  # type: ignore[attr-defined]
    parent = node.parent  # type: ignore[attr-defined]
    parent_type = parent.type if parent is not None else ""
    if language in {"java", "csharp"}:
        for child in children:
            if child.type in {"marker_annotation", "annotation", "attribute_list"}:
                return True
            if child.type == "modifier" and child.text == b"public":
                return True
            if child.type == "modifiers" and any(
                m.type in {"public", "marker_annotation", "annotation"}
                for m in child.children
            ):
                return True
        return False
    if language in {"c", "cpp"}:
        return not any(
            c.type == "storage_class_specifier" and c.text == b"static"
            for c in children
        )
    if language == "go":
        return bool(name) and name[0].isupper()  # type: ignore[index]
    if language == "rust":
        return any(c.type == "visibility_modifier" for c in children)
    if language in {"javascript", "typescript"}:
        return parent_type == "export_statement" or node.type == "method_definition"  # type: ignore[attr-defined]
    if language == "python":
        if parent_type == "decorated_definition":
            return True
        if not name:
            return True
        return not name.startswith("_") or (
            name.startswith("__") and name.endswith("__")
        )
    return True


def _read_functions(
    code: str, language: str, removed_lines: frozenset[int]
) -> tuple[list[_Function], _Function] | None:
    """Every function in source order, and the code outside them; None without a parser.

    Tokens on ``removed_lines`` are left out, but the names on them still count as
    references, so masking a shared ``main`` does not make the functions it calls unreachable.
    """
    parser = _parser_for(language)
    if parser is None:
        return None
    tree = parser.parse(code.encode("utf-8", errors="replace"))
    functions: list[_Function] = []
    outside = _Function(name=None, start=-1)
    budget = MAX_FILE_TOKENS
    # (node, the function it belongs to)
    stack: list[tuple[object, _Function]] = [(tree.root_node, outside)]
    while stack and budget > 0:
        node, sink = stack.pop()
        node_type = node.type  # type: ignore[attr-defined]
        if node_type in _COMMENT_TYPES:
            continue
        if node_type in _FUNCTION_TYPES:
            name = _function_name(node)
            sink = _Function(
                name=name,
                start=node.start_byte,  # type: ignore[attr-defined]
                exported=_is_exported(node, name, language),
            )
            functions.append(sink)
        children = node.children  # type: ignore[attr-defined]
        if not children:
            text = node.text.decode("utf-8", errors="replace")  # type: ignore[attr-defined]
            if node_type in _NAME_TYPES:
                sink.references.add(text)
            line = node.start_point[0] + 1  # type: ignore[attr-defined]
            if line not in removed_lines:
                sink.tokens.append(_leaf_token(node_type, text))
                budget -= 1
            continue
        stack.extend((child, sink) for child in reversed(children))
    functions.sort(key=lambda f: f.start)
    return functions, outside


def _reachable(functions: list[_Function], outside: _Function) -> list[_Function]:
    """Functions reachable from an entry point or from outside the file.

    The entry points are ``main`` and top-level code that names a function. Calls are
    resolved by name, so an overloaded or shadowed name keeps every function with it.
    Without an entry point (a library, a class an autograder drives) nothing is dropped.
    """
    by_name: dict[str | None, list[_Function]] = {}
    for function in functions:
        by_name.setdefault(function.name, []).append(function)
    roots = [f for f in functions if f.name in _ENTRY_NAMES]
    if any(name in by_name for name in outside.references):
        roots.append(outside)
    if not roots:
        return functions
    roots.extend(f for f in functions if f.exported)
    seen: set[int] = set()
    while roots:
        function = roots.pop()
        if id(function) in seen:
            continue
        seen.add(id(function))
        for name in function.references:
            roots.extend(g for g in by_name.get(name, ()) if id(g) not in seen)
    return [f for f in functions if id(f) in seen]


def function_tokens(
    code: str, language: str, removed_lines: frozenset[int] = frozenset()
) -> list[list[str]] | None:
    """Normalised token sequence of each function the program can run, in source order.

    Functions that nothing calls are left out (see ``_reachable``). Code outside every
    function (and every nested function's own body) is not included. Tokens on
    ``removed_lines`` (1-based; class-shared or starter code) are left out, but the file is
    parsed whole, so removing a shared method header does not dissolve the function around
    it. Returns None when no parser is available for ``language``.
    """
    read = _read_functions(code, language, removed_lines)
    if read is None:
        return None
    functions, outside = read
    kept = [f.tokens for f in _reachable(functions, outside)]
    return kept or ([outside.tokens] if outside.tokens else [])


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


def blend_small(score: float, smaller_tokens: int, fallback: float | None) -> float:
    """Blend ``score`` toward ``fallback`` when the smaller side is under ``SIZE_BLEND_TOKENS``.

    The weight on ``score`` is ``smaller_tokens / SIZE_BLEND_TOKENS``, capped at 1, so the
    blend fades out smoothly. Without a fallback the score is returned unchanged.
    """
    if fallback is None or smaller_tokens >= SIZE_BLEND_TOKENS:
        return score
    weight = smaller_tokens / SIZE_BLEND_TOKENS
    return weight * score + (1.0 - weight) * fallback


def function_alignment(
    code_a: str,
    code_b: str,
    language: str | None,
    removed_a: frozenset[int] = frozenset(),
    removed_b: frozenset[int] = frozenset(),
    fallback: float | None = None,
) -> float | None:
    """Function alignment of two files in one language, or None without a parser.

    ``removed_a`` / ``removed_b`` are the 1-based line numbers of each file's class-shared
    or starter code; pass the original source with them, not the source with those lines
    deleted. With ``fallback`` (the pair's structural containment), small pairs are blended
    toward it (see ``blend_small``).
    """
    if not language:
        return None
    units_a = comparable_units(code_a, language, removed_a)
    if units_a is None:
        return None
    units_b = comparable_units(code_b, language, removed_b)
    if units_b is None:
        return None
    smaller = min(sum(len(u) for u in units_a), sum(len(u) for u in units_b))
    return blend_small(align_units(units_a, units_b), smaller, fallback)
