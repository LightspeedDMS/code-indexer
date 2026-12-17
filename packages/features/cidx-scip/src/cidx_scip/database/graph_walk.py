"""Recursive walks over the edge tables of a SCIP database."""

try:
    from pysqlite3 import dbapi2 as sqlite3
except ImportError:
    import sqlite3

import json
from typing import Any, Dict, List, Sequence, Tuple, Union

from .builder import ROLE_DEFINITION
from .symbol_names import (
    nested_sql,
    parameter_owner_sql,
    vertex_id_sql,
    with_parameters_sql,
)

SymbolIds = Union[int, Sequence[int]]


# ^ external databases built by older versions record a function's last parameter as the caller of its whole body
# ^ perf CROSS JOIN pins the join order; any other order can scan the whole edge table per step
# ^ why join symbols by name; names repeat and edges attach to only one of the ids
def edge_join_sql(walk: str, table: str, near: str, far: str) -> str:
    """SQL joins from the vertex ``walk.symbol_id`` along ``table`` to the
    ``symbols`` row ``other`` at the ``far`` end."""
    return f"""
        CROSS JOIN symbols vertex ON vertex.id = {walk}.symbol_id
        CROSS JOIN symbols scope ON {with_parameters_sql("scope.name", "vertex.name")}
        CROSS JOIN {table} edge ON edge.{near} = scope.id
        CROSS JOIN symbols other ON other.id = edge.{far}
    """


# ^ hazard a parameter is also read by inner functions and by `self.x = x`; taking that as a call invents a caller
# ^ why ranges, not names; scip-python leaves the outer function out of an inner function's name
# ^ perf unary `+` rules out idx_occurrences_document; that index reads every occurrence of the file per edge
def defined_inside_sql(symbol_id: str, function_name: str) -> str:
    """SQL: the symbol is defined in the body of the function."""
    return f"""EXISTS (
        SELECT 1 FROM symbols function
        CROSS JOIN occurrences body ON body.symbol_id = function.id
            AND (body.role & {ROLE_DEFINITION}) = {ROLE_DEFINITION}
        CROSS JOIN occurrences start ON start.symbol_id = {symbol_id}
            AND (start.role & {ROLE_DEFINITION}) = {ROLE_DEFINITION}
            AND +start.document_id = body.document_id
            AND start.start_line BETWEEN body.enclosing_range_start_line
                AND body.enclosing_range_end_line
        WHERE function.name = ({function_name})
    )"""


def only_reads_parameter(conn: sqlite3.Connection, caller: str, callee: str) -> bool:
    """Whether a ``caller`` -> ``callee`` hop of a call chain only stands for
    code inside ``callee`` reading one of its parameters."""
    names = {"caller": caller, "callee": callee}
    direct_reference = conn.execute(
        f"""
        SELECT 1 FROM symbols source
        CROSS JOIN symbol_references edge ON edge.from_symbol_id = source.id
        CROSS JOIN symbols target ON target.id = edge.to_symbol_id
        WHERE {with_parameters_sql("source.name", ":caller")}
            AND target.name = :callee
        LIMIT 1
        """,
        names,
    ).fetchone()
    if direct_reference is not None:
        return False
    inside = conn.execute(
        f"""
        SELECT 1 FROM symbols caller
        WHERE caller.name = :caller
            AND {defined_inside_sql("caller.id", ":callee")}
        LIMIT 1
        """,
        names,
    ).fetchone()
    return inside is not None


CALLERS_JOIN = (
    edge_join_sql("walk", "call_graph", "callee_symbol_id", "caller_symbol_id")
    + f"AND NOT {defined_inside_sql('other.id', parameter_owner_sql('scope.name'))}"
)
CALLEES_JOIN = (
    edge_join_sql("walk", "call_graph", "caller_symbol_id", "callee_symbol_id")
    + f"AND NOT {defined_inside_sql('scope.id', parameter_owner_sql('other.name'))}"
)


def walk_call_graph(
    conn: sqlite3.Connection, symbol_ids: SymbolIds, depth: int, join: str
) -> List[Dict[str, Any]]:
    """Symbols within ``depth`` steps of the queried ones, one row per symbol
    and location; a class is queried together with its members."""
    if depth < 1 or depth > 10:
        raise ValueError(f"Depth must be between 1 and 10, got {depth}")

    rows = conn.execute(
        f"""
        WITH RECURSIVE queried(symbol_id) AS (
            SELECT DISTINCT {vertex_id_sql("member")}
            FROM json_each(:symbol_ids) target
            CROSS JOIN symbols root ON root.id = target.value
            CROSS JOIN symbols member ON {nested_sql("member.name", "root.name")}
        ),
        walk(symbol_id, depth, relationship) AS (
            SELECT symbol_id, 0, NULL FROM queried
            UNION
            SELECT {vertex_id_sql("other")}, walk.depth + 1, edge.relationship
            FROM walk {join}
            WHERE walk.depth < :depth
        )
        SELECT s.name, d.relative_path, o.start_line, o.start_char, s.kind,
            w.depth, w.relationship
        FROM walk w
        JOIN symbols s ON s.id = w.symbol_id
        JOIN occurrences o ON o.symbol_id = s.id
            AND (o.role & :definition) = :definition
        JOIN documents d ON d.id = o.document_id
        WHERE w.symbol_id NOT IN (
            SELECT symbol_id FROM queried WHERE symbol_id IS NOT NULL
        )
            AND (s.kind IS NULL OR s.kind NOT IN ('Local', 'Parameter'))
        ORDER BY s.name, d.relative_path, o.start_line, o.start_char,
            w.depth, w.relationship
        """,
        {
            "symbol_ids": json.dumps(
                [symbol_ids] if isinstance(symbol_ids, int) else list(symbol_ids)
            ),
            "depth": depth,
            "definition": ROLE_DEFINITION,
        },
    )

    # ^ order rows sorted by depth before dedup; the first row per location has the minimum depth
    nearest: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    for name, path, line, column, kind, row_depth, relationship in rows:
        nearest.setdefault(
            (name, path, line, column),
            {
                "symbol_name": name,
                "file_path": path,
                "line": line,
                "column": column,
                "kind": kind,
                "depth": row_depth,
                "relationship": relationship,
            },
        )
    return list(nearest.values())
