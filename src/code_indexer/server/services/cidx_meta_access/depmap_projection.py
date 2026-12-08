"""Line projection of a catalog document for one caller.

The result is aligned 1:1 with the input lines; ``None`` marks a removed
line. ``project_lines`` takes a whole document and fails closed: only
recognised dependency-map tables (header plus separator, matching cell
count) and parseable, closed frontmatter reach a restricted caller; any
other table, header-less row or malformed block is removed. A search or
regex chunk goes through ``project_chunk``, which takes each line's verdict
from the projection of the current whole document (so a chunk never shows
more than its document) and removes lines that no longer match it.

A table is recognised by its header row (the row right before a separator,
compared case-insensitively; see ``depmap_model.table_kind``). In a
recognised table only the repo-bearing cells, the domain cells and the Via
Repos list decide whether a row is dropped, by whole-value or name-shaped
matching; every free-text cell only goes through prose redaction. YAML list
items and counts are filtered and recomputed from the caller's view, so
counts equal the rows kept. Exact hidden names in prose become
``[restricted repository]``, or ``[restricted domain]`` for a hidden domain
that is not also a repository. Unrestricted callers get the input unchanged.

Callers are synchronous; async doors run them through
``anyio.to_thread.run_sync``. A door projecting several hits opens one
``MetaProjector`` per request (one model and universe load per request).
"""

from __future__ import annotations

import datetime
import hashlib
import html
import logging
import re
import threading
import unicodedata
import urllib.parse
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    Mapping,
    Optional,
    Pattern,
    Sequence,
    Set,
    Tuple,
)

import yaml

from ..constants import is_internal_meta_repo
from ..dep_map_parser_tables import parse_frontmatter_strict
from ..repo_access_guard import normalize_repo_alias
from .alias_universe import AliasUniverse, UniverseSnapshot
from .depmap_model import (
    CATALOG,
    GRAPH,
    LINE_HEADER,
    LINE_SEPARATOR,
    LINE_TEXT,
    DepMapModel,
    TableKind,
    cell_names,
    classify_lines,
    load_depmap_model,
    needs_decoding,
    needs_rendering_check,
    normalize_name,
    rendered_form,
    single_repo_name,
)
from .visibility import MetaVisibility

logger = logging.getLogger(__name__)

RESTRICTED_PLACEHOLDER = "[restricted repository]"
DOMAIN_PLACEHOLDER = "[restricted domain]"
# The only documents whose projection synthesizes text beyond the marker
# strings and recomputed numbers: the dependency-map summary line.
SYNTHESIZING_DOCUMENTS = frozenset({"dependency-map/_index.md"})
MIN_PROSE_ALIAS_LENGTH = 4
VIEW_CACHE_MAX_ENTRIES = 64
PROJECTION_CACHE_MAX_ENTRIES = 256
_DIAGNOSTIC_LIMIT = 4096

# A hidden name is matched between characters outside this ASCII class; a
# match touching a non-ASCII word character is still found, and _redact
# removes its line rather than split that token.
_NAME_EDGE = "A-Za-z0-9_-"
_LIST_ITEM = re.compile(r"^\s*-\s+(?P<value>.+?)\s*$")
_YAML_SHAPED = re.compile(r"^\s*(?:[A-Za-z_][\w-]*\s*:.*|-\s+.*)?$")
_INLINE_LIST = re.compile(r"^(?P<prefix>\s*[A-Za-z_][\w-]*:\s*)\[(?P<body>.*)\]\s*$")
_SCALAR_LINE = re.compile(
    r"^(?P<prefix>\s*[^\s\-?:#\[\]{},&*!|>'\"%@`][^:#]*?:[ \t]+)(?P<value>\S.*?)\s*$"
)
_COUNT_LINE = re.compile(
    r"^(?P<prefix>\s*(?P<key>repos_analyzed_count|domains_count):\s*)\d+\s*$"
)
_SUMMARY_LINE = re.compile(
    r"^\*\*Summary\*\*: \d+ cross-domain edges across \d+ domains\."
)


@dataclass(frozen=True)
class ProjectionCacheStats:
    view_builds: int
    projections_computed: int
    projection_hits: int


@dataclass(frozen=True)
class _View:
    """``blocked_repos`` decides repo cells and YAML items; ``blocked_domains``
    decides domain cells; catalog/graph rows need a visible domain."""

    blocked_repos: FrozenSet[str]
    blocked_domains: FrozenSet[str]
    visible: FrozenSet[str]
    visible_domains: FrozenSet[str]
    domain_only: FrozenSet[str]
    domain_counts: Mapping[str, int]
    counts: Mapping[str, int]
    summary: str
    prose: Optional[Pattern[str]]


_lock = threading.Lock()
_views: "OrderedDict[Tuple[str, str, str], _View]" = OrderedDict()
_projections: "OrderedDict[Tuple[str, ...], Tuple[Optional[str], ...]]" = OrderedDict()
_diagnosed: Set[Tuple[str, str]] = set()
_stats = {"view_builds": 0, "projections_computed": 0, "projection_hits": 0}


def projection_cache_stats() -> ProjectionCacheStats:
    """Process-wide counters of the projection caches (diagnostics)."""
    with _lock:
        return ProjectionCacheStats(**_stats)


def _trie_pattern(node: Dict[str, Any]) -> str:
    branches: List[str] = []
    singles: List[str] = []
    for char in sorted(key for key in node if key):
        child = node[char]
        if set(child) == {""}:
            singles.append(re.escape(char))
        else:
            branches.append(re.escape(char) + _trie_pattern(child))
    if singles:
        branches.append(singles[0] if len(singles) == 1 else f"[{''.join(singles)}]")
    body = branches[0] if len(branches) == 1 else f"(?:{'|'.join(branches)})"
    return f"(?:{body})?" if "" in node else body


def _redaction_regex(names: Sequence[str]) -> Optional[Pattern[str]]:
    """One alternation (a character trie, linear per position) over *names*."""
    if not names:
        return None
    trie: Dict[str, Any] = {}
    for name in names:
        node = trie
        for char in name:
            node = node.setdefault(char, {})
        node[""] = {}
    return re.compile(
        rf"(?<![{_NAME_EDGE}]){_trie_pattern(trie)}(?:-global)?(?![{_NAME_EDGE}])",
        re.IGNORECASE,
    )


def _build_view(
    model: DepMapModel, universe: UniverseSnapshot, vis: MetaVisibility
) -> _View:
    visible = frozenset(name.lower() for name in vis.visible)
    visible_domains = model.visible_domains(visible)
    universe_names = frozenset(
        normalize_repo_alias(name).lower() for name in universe.names
    )
    repo_names = frozenset(
        name
        for name in (universe_names | model.structured_names) - visible
        if not is_internal_meta_repo(name)
    )
    hidden_domains = model.domains - visible_domains - visible
    hidden = frozenset(repo_names | hidden_domains)
    edges = [
        (source, target)
        for source, target, via in model.edges
        if source in visible_domains and target in visible_domains and via & visible
    ]
    linked = {domain for edge in edges for domain in edge}
    standalone = sorted(
        model.domain_display.get(d, d) for d in visible_domains - linked
    )
    summary = (
        f"**Summary**: {len(edges)} cross-domain edges across "
        f"{len(visible_domains)} domains."
    )
    if standalone:
        summary += f" {len(standalone)} standalone domains: {', '.join(standalone)}."
    return _View(
        blocked_repos=hidden,
        blocked_domains=frozenset(hidden_domains | (repo_names - visible_domains)),
        visible=visible,
        visible_domains=visible_domains,
        domain_only=frozenset(
            form
            for name in hidden_domains - repo_names
            for form in (name, f"{name}-global")
        ),
        domain_counts={
            d: len(model.participants[d] & visible) for d in visible_domains
        },
        counts={
            "repos_analyzed_count": len(model.analyzed_repos & visible),
            "domains_count": len(visible_domains),
        },
        summary=summary,
        prose=_redaction_regex(
            [
                name
                for name in hidden - visible_domains
                if len(name) >= MIN_PROSE_ALIAS_LENGTH
            ]
        ),
    )


def _view_for(
    model: DepMapModel, universe: UniverseSnapshot, vis: MetaVisibility
) -> _View:
    key = (model.fingerprint, universe.digest, vis.vis_hash)
    with _lock:
        view = _views.get(key)
        if view is not None:
            _views.move_to_end(key)
            return view
    view = _build_view(model, universe, vis)
    with _lock:
        _stats["view_builds"] += 1
        _views[key] = view
        while len(_views) > VIEW_CACHE_MAX_ENTRIES:
            _views.popitem(last=False)
    return view


def _splits_engine_token(text: str, start: int, end: int) -> bool:
    """A non-ASCII character next to text[start:end] is a word character or
    one the engine keeps inside a token: replacing the match would split
    that token."""
    from .fulltext_terms import is_engine_token_char

    edges = (text[start - 1] if start else "", text[end] if end < len(text) else "")
    return any(
        ch and not ch.isascii() and (ch.isalnum() or is_engine_token_char(ch))
        for ch in edges
    )


def _redact(line: str, view: _View) -> Optional[str]:
    """Plain hidden names become placeholders; a hidden name still present
    in the rendered form (decoded, inline markup stripped) was encoded or
    split by markup, and one inside an engine token cannot be replaced
    without splitting that token, so such a line is removed."""
    if view.prose is None:
        return line

    domain_only = view.domain_only
    refused: List[bool] = []

    def _placeholder(match: "re.Match[str]") -> str:
        if _splits_engine_token(match.string, match.start(), match.end()):
            refused.append(True)
            return match.group(0)
        if match.group(0).lower() in domain_only:
            return DOMAIN_PLACEHOLDER
        return RESTRICTED_PLACEHOLDER

    redacted = view.prose.sub(_placeholder, line)
    if refused or _decoded_variants_name_hidden(redacted, view):
        return None
    if not needs_rendering_check(line):
        return redacted
    blanked = redacted.replace(RESTRICTED_PLACEHOLDER, " ").replace(
        DOMAIN_PLACEHOLDER, " "
    )
    if view.prose.search(rendered_form(blanked)):
        return None
    return redacted


def _blocked(cell: str, names: FrozenSet[str]) -> bool:
    return any(name in names for name in cell_names(cell))


# Decodings a reader may apply to any part of a line, in any order.
_YAML_ESCAPE = re.compile(
    r"\\(?:x([0-9A-Fa-f]{2})|u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8})|(.))", re.DOTALL
)
# YAML's single-character double-quote escapes (code points, so the table
# itself carries no escape text).
_YAML_SIMPLE_ESCAPES = {
    "0": chr(0x00),
    "a": chr(0x07),
    "b": chr(0x08),
    "t": chr(0x09),
    chr(0x09): chr(0x09),
    "n": chr(0x0A),
    "v": chr(0x0B),
    "f": chr(0x0C),
    "r": chr(0x0D),
    "e": chr(0x1B),
    " ": " ",
    '"': '"',
    "/": "/",
    chr(0x5C): chr(0x5C),
    "N": chr(0x85),
    "_": chr(0xA0),
    "L": chr(0x2028),
    "P": chr(0x2029),
}


def _yaml_unescaped(value: str) -> str:
    """*value* with YAML double-quoted escapes decoded wherever they occur
    (a code point beyond Unicode, or an unknown escape, stays as written)."""

    def _one(match: "re.Match[str]") -> str:
        code = match.group(1) or match.group(2) or match.group(3)
        if code is not None:
            point = int(code, 16)
            return chr(point) if point <= 0x10FFFF else match.group(0)
        return _YAML_SIMPLE_ESCAPES.get(match.group(4), match.group(0))

    return _YAML_ESCAPE.sub(_one, value)


# A complete HTML comment, the abrupt empty forms <!--> and <!---> included.
_HTML_COMMENT = re.compile(r"<!--(?:-?>|.*?-->)", re.DOTALL)
_DECODE_STEPS: Tuple[Callable[[str], str], ...] = (
    html.unescape,
    urllib.parse.unquote,
    _yaml_unescaped,
    lambda value: value.replace("\\", ""),
    lambda value: unicodedata.normalize("NFKC", value),
    lambda value: _HTML_COMMENT.sub("", value),
)
_DECODE_PASSES = 4


def _decode_one_layer(value: str) -> str:
    """*value* with one layer of every decoding removed."""
    for step in _DECODE_STEPS:
        value = step(value)
    return value


def _decoded_variants_name_hidden(text: str, view: _View) -> bool:
    """Some decoding of the whole of *text* (entities, percent, YAML and
    backslash escapes, NFKC forms, inline comments; each repeated, in any
    order, at most _DECODE_PASSES deep) names a hidden repository, or the
    text is encoded more deeply than that (fail closed)."""
    if view.prose is None or not needs_decoding(text):
        return False
    layers = [text]
    for _ in range(_DECODE_PASSES):
        layers.append(_decode_one_layer(layers[-1]))
    if _decode_one_layer(layers[-1]) != layers[-1]:
        return True
    seen = {text}
    frontier = [text]
    for _ in range(_DECODE_PASSES):
        found = []
        for value in frontier:
            for step in _DECODE_STEPS:
                decoded = step(value)
                if decoded not in seen:
                    seen.add(decoded)
                    found.append(decoded)
        if not found:
            break
        frontier = found
    else:
        # The bound was reached: a further step nothing checked fails closed.
        if any(step(v) not in seen for v in frontier for step in _DECODE_STEPS):
            return True
    return any(view.prose.search(value) for value in (*layers, *seen))


def _mentions_hidden(text: str, view: _View) -> bool:
    if view.prose is None:
        return False
    if view.prose.search(text) or _decoded_variants_name_hidden(text, view):
        return True
    return (
        needs_rendering_check(text)
        and view.prose.search(rendered_form(text)) is not None
    )


def _repo_cell_allowed(cell: str, view: _View) -> bool:
    """Exactly one repository value that is not hidden; anything else (a
    list, punctuation around the name, a hidden name inside a note) fails."""
    name = single_repo_name(cell)
    if name is None or name in view.blocked_repos:
        return False
    return name.rstrip(".") not in view.blocked_repos and not _mentions_hidden(
        cell, view
    )


def _row_kept(kind: TableKind, cells: List[str], view: _View) -> bool:
    """Only repo, domain and list columns decide; a structured cell never
    keeps a hidden name (no placeholder is ever written into one). Catalog
    and graph rows are kept only for visible domains: the set the summary
    and the counts are computed from, so every count equals the rows kept."""
    if not all(_repo_cell_allowed(cells[c], view) for c in kind.repo_columns):
        return False
    if any(_mentions_hidden(cells[c], view) for c in kind.domain_columns):
        return False
    domains = [normalize_name(cells[c]) for c in kind.domain_columns]
    if kind in (CATALOG, GRAPH):
        return all(domain in view.visible_domains for domain in domains)
    return not any(
        _blocked(cells[c], view.blocked_domains) for c in kind.domain_columns
    )


def _project_row(
    line: str, kind: TableKind, cells: List[str], view: _View
) -> Optional[str]:
    if not _row_kept(kind, cells, view):
        return None
    projected = list(cells)
    if kind.list_column is not None:
        entries = [e.strip() for e in cells[kind.list_column].split(",")]
        kept = [e for e in entries if normalize_name(e) in view.visible]
        if not kept:
            return None
        projected[kind.list_column] = ", ".join(kept)
    if kind.count_column is not None:
        domain = normalize_name(cells[kind.domain_columns[0]])
        projected[kind.count_column] = str(view.domain_counts[domain])
    if projected != cells:
        line = "| " + " | ".join(projected) + " |"
    return _redact(line, view)


def _project_text(
    line: str, view: _View, *, synthesizes: bool = False
) -> Optional[str]:
    count = _COUNT_LINE.match(line)
    if count:
        return f"{count.group('prefix')}{view.counts[count.group('key')]}"
    if _SUMMARY_LINE.match(line):
        return view.summary if synthesizes else None
    inline = _INLINE_LIST.match(line)
    if inline:
        entries = [e.strip() for e in inline.group("body").split(",") if e.strip()]
        kept = [e for e in entries if normalize_name(e) not in view.blocked_repos]
        if len(kept) != len(entries):
            line = f"{inline.group('prefix')}[{', '.join(kept)}]"
    else:
        item = _LIST_ITEM.match(line)
        if item and normalize_name(item.group("value")) in view.blocked_repos:
            return None
    return _redact(line, view)


def _yaml_unfilterable(text: str) -> bool:
    """Anchors, aliases, explicit tags or a flow collection spanning lines:
    YAML forms the line rules cannot filter."""
    if not any(char in text for char in "&*[{!"):
        return False
    open_collections: List[int] = []
    try:
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
                return True
            # ^ inv parser events carry a tag only when it is explicit
            if getattr(event, "tag", None) is not None:
                return True
            if isinstance(event, (yaml.SequenceStartEvent, yaml.MappingStartEvent)):
                if event.flow_style:
                    if event.start_mark is None:
                        return True
                    open_collections.append(event.start_mark.line)
                else:
                    open_collections.append(-1)
            elif isinstance(event, (yaml.SequenceEndEvent, yaml.MappingEndEvent)):
                start = open_collections.pop()
                if start >= 0 and (
                    event.end_mark is None or event.end_mark.line != start
                ):
                    return True
    except yaml.YAMLError:
        return True
    return False


def _frontmatter_span(lines: Sequence[str]) -> int:
    """How many leading lines are frontmatter that must be removed: an
    unparseable, unclosed or unfilterable block, or YAML-shaped lines before
    a lone delimiter (a frontmatter fragment of unknown validity); 0
    otherwise."""
    if not lines:
        return 0
    delimiters = [i for i, line in enumerate(lines) if line.strip() == "---"]
    if lines[0].strip() == "---":
        closing = next((i for i in delimiters if i > 0), None)
        if closing is None:
            return len(lines)
        try:
            parse_frontmatter_strict("\n".join(lines[: closing + 1]) + "\n")
        except (yaml.YAMLError, ValueError):
            return closing + 1
        if _yaml_unfilterable("\n".join(lines[1:closing])):
            return closing + 1
        return 0
    if delimiters:
        head = lines[: delimiters[0]]
        if any(line.strip() for line in head) and all(
            _YAML_SHAPED.match(line) for line in head
        ):
            return delimiters[0] + 1
    return 0


def _diagnose(relative_path: str, fingerprint: str, line_numbers: List[int]) -> None:
    key = (relative_path, fingerprint)
    with _lock:
        if key in _diagnosed:
            return
        if len(_diagnosed) >= _DIAGNOSTIC_LIMIT:
            _diagnosed.clear()
        _diagnosed.add(key)
    logger.warning(
        "Catalog document %s: %d malformed line(s) removed for restricted "
        "callers (lines %s)",
        relative_path,
        len(line_numbers),
        ", ".join(str(n) for n in line_numbers[:20]),
    )


def _frontmatter_end(lines: Sequence[str], span: int) -> int:
    """Index of the closing delimiter of a kept frontmatter block; 0 when
    the document has none (or it was removed whole)."""
    if span or not lines or lines[0].strip() != "---":
        return 0
    return next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), 0)


def _scalar_string(text: str) -> Optional[str]:
    """The string a YAML value spells; None for any other value."""
    try:
        value = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    return value if isinstance(value, str) else None


def _names_hidden(text: str, view: _View) -> bool:
    """*text* mentions a hidden name, or is one whatever its length."""
    return normalize_name(text) in view.blocked_repos or _mentions_hidden(text, view)


def _decoded_hidden(text: str, view: _View) -> bool:
    """A double-quoted YAML value written with backslash escapes whose
    decoded string names a hidden repository."""
    if "\\" not in text or not text.startswith('"'):
        return False
    value = _scalar_string(text)
    return value is not None and _names_hidden(value, view)


def _project_frontmatter_line(line: str, view: _View) -> Optional[str]:
    """A frontmatter line stays YAML of the same shape, judged by what a
    YAML reader decodes: list items and values naming a hidden name are
    removed; a value is redacted in place only when written literally,
    never re-encoded; a scalar continuation line (literal text) keeps its
    redaction; the caller re-parses the whole block."""
    if _COUNT_LINE.match(line):
        return _project_text(line, view)
    item = _LIST_ITEM.match(line)
    if item is not None:
        return _project_list_item(line, item, view)
    escaped = _SCALAR_LINE.match(line) if "\\" in line else None
    if escaped is not None and _decoded_hidden(escaped.group("value"), view):
        return None
    inline = _INLINE_LIST.match(line)
    if inline:
        entries = [e.strip() for e in inline.group("body").split(",") if e.strip()]
        kept = [
            e
            for e in entries
            if normalize_name(e) not in view.blocked_repos
            and not _mentions_hidden(e, view)
            and _decoded_value_safe(e, view)
        ]
        line = f"{inline.group('prefix')}[{', '.join(kept)}]"
        return None if _mentions_hidden(line, view) else line
    scalar = _SCALAR_LINE.match(line) if item is None else None
    if scalar is not None:
        return _project_scalar_line(line, scalar, view)
    redacted = _redact(line, view)
    if redacted == line:
        return line
    if item is not None:
        return None
    return redacted


def _decoded_value_safe(raw: str, view: _View) -> bool:
    """*raw* decodes (safe loader, no custom tags) and no decoded leaf (a
    mapping key or value, a sequence item, at any depth) names a hidden
    repository."""
    try:
        value = yaml.safe_load(raw)
    except yaml.YAMLError:
        return False
    return not _parsed_names_hidden(value, view)


def _project_list_item(line: str, item: "re.Match[str]", view: _View) -> Optional[str]:
    """A block-sequence item, judged by what it decodes to: removed when it
    is a hidden name, does not decode, or decodes to one; kept as written
    only when no redaction would change it."""
    raw = item.group("value")
    if normalize_name(raw) in view.blocked_repos:
        return None
    if not _decoded_value_safe(raw, view):
        return None
    return line if _redact(line, view) == line else None


def _scalar_content(raw: str) -> str:
    """The characters of a scalar value as written (inside its quotes)."""
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return raw[1:-1]
    return raw


def _project_scalar_line(
    line: str, scalar: "re.Match[str]", view: _View
) -> Optional[str]:
    """A ``key: value`` line judged by the string a YAML reader decodes:
    kept as written when neither form needs redaction, redacted in place
    only when the value is written literally, else removed (an encoded
    value is never rewritten, nor a decoded form emitted)."""
    prefix, raw = scalar.group("prefix"), scalar.group("value")
    if _mentions_hidden(prefix, view):
        return None
    decoded = _scalar_string(raw)
    if decoded is None:
        # Not a string (number, date, flow collection): every decoded leaf
        # is judged, and the line is kept only as written.
        if not _decoded_value_safe(raw, view):
            return None
        return line if _redact(line, view) == line else None
    if _redact(decoded, view) == decoded and _redact(raw, view) == raw:
        return line
    if _scalar_content(raw) != decoded:
        return None
    value = _redact(raw, view)
    if not value:
        return None
    if not value.startswith(('"', "'")):
        # A plain value: single quotes keep it a string with no escapes.
        value = "'" + value.replace("'", "''") + "'"
    projected = _scalar_string(value)
    if projected is None or _mentions_hidden(projected, view):
        return None
    return prefix + value


#: Parsed values that render as digits and separators only (datetime is a
#: date), so they can never spell a name.
_PLAIN_SCALARS = (int, float, bool, type(None), datetime.date)


def _parsed_names_hidden(value: Any, view: _View) -> bool:
    """Any decoded string key or value of a parsed frontmatter names a
    hidden repository, or a value is of a type the rules cannot judge
    (bytes, sets, objects): fail closed."""
    if isinstance(value, str):
        return _names_hidden(value, view)
    if isinstance(value, dict):
        return any(
            _parsed_names_hidden(k, view) or _parsed_names_hidden(v, view)
            for k, v in value.items()
        )
    if isinstance(value, list):
        return any(_parsed_names_hidden(item, view) for item in value)
    return not isinstance(value, _PLAIN_SCALARS)


def _frontmatter_unsafe(out: Sequence[Optional[str]], end: int, view: _View) -> bool:
    """The projected frontmatter block does not parse, or once decoded it
    still names a hidden repository (escapes, continuations)."""
    kept = [line for line in out[: end + 1] if line is not None]
    try:
        parsed = parse_frontmatter_strict("\n".join(kept) + "\n")
    except (yaml.YAMLError, ValueError):
        return True
    return _parsed_names_hidden(parsed, view)


def _frontmatter_line_in_block(
    line: str, view: _View, dropped_at: Optional[int]
) -> Tuple[Optional[str], Optional[int]]:
    """One frontmatter line, and the indentation of a removed value still
    open after it. A non-blank line indented deeper than the last removed
    line continues that value (YAML structure) and is removed with it."""
    if not line.strip():
        return _project_frontmatter_line(line, view), dropped_at
    indent = len(line) - len(line.lstrip())
    if dropped_at is not None and indent > dropped_at:
        return None, dropped_at
    projected = _project_frontmatter_line(line, view)
    return projected, indent if projected is None else None


def _inside_open_comments(lines: Sequence[str]) -> List[bool]:
    """Per line: it opens an HTML comment it does not close, or lies inside
    one (through the line that closes it, or to the end). A renderer joins
    the text around such a comment, so these lines are never shown."""
    marked: List[bool] = []
    inside = False
    for line in lines:
        rest, hit = line, inside
        if inside:
            close = rest.find("-->")
            if close < 0:
                marked.append(True)
                continue
            rest, inside = rest[close + 3 :], False
        if "<!--" in _HTML_COMMENT.sub("", rest):
            inside = hit = True
        marked.append(hit)
    return marked


def _compute(
    lines: Sequence[str], relative_path: str, fingerprint: str, view: _View
) -> List[Optional[str]]:
    synthesizes = relative_path in SYNTHESIZING_DOCUMENTS
    span = _frontmatter_span(lines)
    end = _frontmatter_end(lines, span)
    out: List[Optional[str]] = [None] * span
    malformed: List[int] = list(range(1, span + 1))
    body = lines[span:]
    dropped_at: Optional[int] = None
    commented = _inside_open_comments(body)
    for offset, (line, (role, kind, cells)) in enumerate(
        zip(body, classify_lines(body))
    ):
        if commented[offset]:
            out.append(None)
            if 0 < span + offset < end:
                dropped_at = len(line) - len(line.lstrip())
        elif role == LINE_TEXT and 0 < span + offset < end:
            projected, dropped_at = _frontmatter_line_in_block(line, view, dropped_at)
            out.append(projected)
        elif role == LINE_TEXT:
            out.append(_project_text(line, view, synthesizes=synthesizes))
        elif role == LINE_HEADER:
            out.append(_redact(line, view))
        elif role == LINE_SEPARATOR:
            out.append(line)
        elif kind is not None and cells is not None:
            out.append(_project_row(line, kind, cells, view))
        else:
            malformed.append(span + offset + 1)
            out.append(None)
    if end and _frontmatter_unsafe(out, end, view):
        malformed += [i + 1 for i in range(end + 1) if out[i] is not None]
        out[: end + 1] = [None] * (end + 1)
    if malformed:
        _diagnose(relative_path, fingerprint, malformed)
    return out


def project_lines(
    lines: Sequence[str],
    relative_path: str,
    vis: MetaVisibility,
    model: DepMapModel,
    universe: UniverseSnapshot,
) -> List[Optional[str]]:
    """The caller's view of *lines* (a whole document or a chunk of one),
    aligned 1:1 with the input; ``None`` marks a removed line."""
    if vis.unrestricted:
        return list(lines)
    view = _view_for(model, universe, vis)
    digest = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()
    key = (digest, relative_path, model.fingerprint, universe.digest, vis.vis_hash)
    with _lock:
        cached = _projections.get(key)
        if cached is not None:
            _projections.move_to_end(key)
            _stats["projection_hits"] += 1
            return list(cached)
    projected = _compute(lines, relative_path, model.fingerprint, view)
    if len(projected) != len(lines):
        raise RuntimeError("projection lost line alignment")
    with _lock:
        _stats["projections_computed"] += 1
        _projections[key] = tuple(projected)
        while len(_projections) > PROJECTION_CACHE_MAX_ENTRIES:
            _projections.popitem(last=False)
    return projected


def project_meta_document(
    lines: Sequence[str],
    relative_path: str,
    vis: MetaVisibility,
    *,
    dep_map_dir: Path,
    universe: AliasUniverse,
) -> List[Optional[str]]:
    """One document through a one-shot ``MetaProjector`` (a door projecting
    several hits opens one ``MetaProjector`` per request instead)."""
    projector = MetaProjector(vis, dep_map_dir=dep_map_dir, universe=universe)
    return projector.project(lines, relative_path)


def project_chunk(
    chunk_lines: Sequence[str],
    first_line: int,
    document_lines: Sequence[str],
    relative_path: str,
    vis: MetaVisibility,
    model: DepMapModel,
    universe: UniverseSnapshot,
) -> List[Optional[str]]:
    """The caller's view of a chunk starting at 1-based *first_line* of the
    current *document_lines*: each line takes its verdict from the whole
    document's projection, so a chunk never shows more than the document.
    A chunk line that lies outside the document or differs from it (a stale
    index) is removed."""
    if first_line < 1:
        raise ValueError("first_line is 1-based")
    if vis.unrestricted:
        return list(chunk_lines)
    full = project_lines(document_lines, relative_path, vis, model, universe)
    out: List[Optional[str]] = []
    for offset, line in enumerate(chunk_lines):
        index = first_line - 1 + offset
        current = index < len(document_lines) and document_lines[index] == line
        out.append(full[index] if current else None)
    return out


class MetaProjector:
    """Per-request projection handle: the model and the universe are loaded
    once, at the first restricted projection, and reused for every hit of
    the request (an unrestricted caller costs no I/O). Create one per
    request; synchronous, so async doors call it through a worker thread."""

    def __init__(
        self, vis: MetaVisibility, *, dep_map_dir: Path, universe: AliasUniverse
    ) -> None:
        self._vis = vis
        self._dep_map_dir = Path(dep_map_dir)
        self._universe = universe
        self._lock = threading.Lock()
        self._loaded: Optional[Tuple[DepMapModel, UniverseSnapshot]] = None

    def _sources(self) -> Tuple[DepMapModel, UniverseSnapshot]:
        with self._lock:
            if self._loaded is None:
                self._loaded = (
                    load_depmap_model(self._dep_map_dir),
                    self._universe.snapshot(),
                )
            return self._loaded

    def model(self) -> DepMapModel:
        """The dependency-map model this request projects with."""
        return self._sources()[0]

    def redact_label(self, text: str) -> Optional[str]:
        """A one-line label (a title, a category name) through the caller's
        view, never stored in the shared projection cache; None when it is
        still a hidden name after redaction (a short alias prose keeps), or
        still spells one once rendered."""
        if self._vis.unrestricted:
            return text
        model, universe = self._sources()
        view = _view_for(model, universe, self._vis)
        redacted = _redact(text, view)
        if redacted is None or normalize_name(redacted) in view.blocked_repos:
            return None
        return redacted

    def project(self, lines: Sequence[str], relative_path: str) -> List[Optional[str]]:
        if self._vis.unrestricted:
            return list(lines)
        model, universe = self._sources()
        return project_lines(lines, relative_path, self._vis, model, universe)

    def project_chunk(
        self,
        chunk_lines: Sequence[str],
        first_line: int,
        document_lines: Sequence[str],
        relative_path: str,
    ) -> List[Optional[str]]:
        if first_line < 1:
            raise ValueError("first_line is 1-based")
        if self._vis.unrestricted:
            return list(chunk_lines)
        model, universe = self._sources()
        return project_chunk(
            chunk_lines,
            first_line,
            document_lines,
            relative_path,
            self._vis,
            model,
            universe,
        )


def render_line_aligned(projected: Sequence[Optional[str]]) -> str:
    """Removed lines as empty lines: line numbers stay valid (search,
    regex, paged reads)."""
    return "\n".join("" if line is None else line for line in projected)


def render_for_display(projected: Sequence[Optional[str]]) -> str:
    """Removed lines dropped: tables stay contiguous (wiki, Web UI)."""
    return "\n".join(line for line in projected if line is not None)
