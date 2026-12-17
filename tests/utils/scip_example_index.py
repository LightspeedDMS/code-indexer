"""A small SCIP index with the shapes scip-python emits, built by the real builder."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import List, NamedTuple, Optional, Sequence, Tuple

from cidx_scip.database.builder import SCIPDatabaseBuilder
from cidx_scip.database.schema import DatabaseManager
from cidx_scip.protobuf import scip_pb2

PREFIX = "scip-python python example 0.1.0 "
DEFINITION = 1
IMPORT = 2
READ = 8

SERVICE = "`pkg.service`/"
CLI = "`pkg.cli`/"
COMPUTE = f"{SERVICE}ExampleService#compute_total()."
HELPER = f"{SERVICE}helper_price()."
ROUND = f"{SERVICE}round_price()."
RUN = f"{SERVICE}run()."
PICK = f"{SERVICE}run().pick()."
SCALE = f"{SERVICE}scale(+1)."
CLI_MODULE = f"{CLI}__init__:"
CLI_MAIN = f"{CLI}main()."


class Occurrence(NamedTuple):
    symbol: str
    role: int
    span: Tuple[int, int, int]
    enclosing: Optional[Tuple[int, int, int, int]] = None


# ^ external scip-python puts each parameter definition on its function's own line, without enclosing_range
DOCUMENTS: List[Tuple[str, List[Occurrence]]] = [
    (
        "pkg/service.py",
        [
            Occurrence(f"{SERVICE}__init__:", DEFINITION, (0, 0, 0)),
            Occurrence(
                f"{SERVICE}ExampleService#", DEFINITION, (3, 6, 20), (3, 0, 6, 9)
            ),
            Occurrence(COMPUTE, DEFINITION, (4, 8, 21), (4, 4, 6, 9)),
            Occurrence(f"{COMPUTE}(self)", DEFINITION, (4, 22, 26)),
            Occurrence(f"{COMPUTE}(items)", DEFINITION, (4, 28, 33)),
            Occurrence(HELPER, READ, (5, 15, 27)),
            Occurrence(f"{COMPUTE}(items)", READ, (5, 28, 33)),
            # ^ why no enclosing_range; older builders then recorded the body's calls under `(item)` alone
            Occurrence(HELPER, DEFINITION, (14, 4, 16)),
            Occurrence(f"{HELPER}(item)", DEFINITION, (14, 17, 21)),
            Occurrence(ROUND, READ, (15, 11, 22)),
            Occurrence(f"{HELPER}(item)", READ, (15, 23, 27)),
            Occurrence(ROUND, DEFINITION, (18, 4, 15), (18, 0, 20, 30)),
            Occurrence(f"{ROUND}(value)", DEFINITION, (18, 16, 21)),
            Occurrence(HELPER, READ, (19, 11, 23)),
            Occurrence(ROUND, READ, (20, 11, 22)),
            Occurrence(RUN, DEFINITION, (23, 4, 7), (23, 0, 26, 30)),
            Occurrence(COMPUTE, READ, (24, 28, 41)),
            Occurrence(PICK, DEFINITION, (25, 8, 12), (25, 4, 26, 30)),
            Occurrence(f"{PICK}(item)", DEFINITION, (25, 13, 17)),
            Occurrence(ROUND, READ, (26, 15, 26)),
            Occurrence(SCALE, DEFINITION, (29, 4, 9), (29, 0, 30, 30)),
            Occurrence(f"{SCALE}(factor)", DEFINITION, (29, 10, 16)),
            Occurrence("local 0", DEFINITION, (30, 4, 9)),
            Occurrence(ROUND, READ, (30, 12, 23)),
            Occurrence("local 0", READ, (30, 24, 29)),
        ],
    ),
    (
        "pkg/cli.py",
        [
            Occurrence(CLI_MODULE, DEFINITION, (0, 0, 0)),
            Occurrence(HELPER, IMPORT, (1, 24, 36)),
            Occurrence(CLI_MAIN, DEFINITION, (3, 4, 8), (3, 0, 5, 30)),
            Occurrence(f"{CLI_MAIN}(args)", DEFINITION, (3, 9, 13)),
            Occurrence(RUN, READ, (4, 4, 7)),
            Occurrence(f"{HELPER}(item)", READ, (5, 17, 21)),
            Occurrence(CLI_MAIN, READ, (8, 0, 4)),
            Occurrence(RUN, READ, (9, 0, 3)),
        ],
    ),
]


def build_example_index(root: Path, *, parameter_callers: bool = False) -> Path:
    """Build ``<root>/.code-indexer/scip/index.scip.db``; the source
    ``index.scip`` stays beside it. ``parameter_callers`` rewrites the call
    graph the way older builds recorded it."""
    index = scip_pb2.Index()  # type: ignore[attr-defined]  # protoc builds the classes at runtime
    for path, occurrences in DOCUMENTS:
        document = index.documents.add()
        document.relative_path, document.language = path, "python"
        for item in occurrences:
            occ = document.occurrences.add()
            local = item.symbol.startswith("local ")
            occ.symbol = item.symbol if local else PREFIX + item.symbol
            occ.symbol_roles = item.role
            occ.range.extend(item.span)
            if item.enclosing is not None:
                occ.enclosing_range.extend(item.enclosing)

    scip_file = root / ".code-indexer" / "scip" / "index.scip"
    scip_file.parent.mkdir(parents=True)
    scip_file.write_bytes(index.SerializeToString())
    db_path = Path(DatabaseManager(scip_file).db_path)
    SCIPDatabaseBuilder().build(scip_file, db_path)
    if parameter_callers:
        _rewrite_as_older_build(db_path)
    return db_path


# ^ external scip-python names an inner function `Class#inner().`; only the ranges say which function is around it
ENCLOSING_FUNCTION = "pkg/Tree#walk()."
REFERENCE_COLUMNS = (5, 6)


def build_edge_index(
    root: Path, edges: List[Tuple[str, str]], *, repeated: Sequence[str] = ()
) -> Path:
    """Write ``<root>/index.scip.db`` holding exactly these (caller, callee)
    edges in both edge tables; only symbols named by an edge exist. Each
    definition takes one line, except ENCLOSING_FUNCTION, which spans the file.
    Each name in ``repeated`` gets one more symbol id, without edges."""
    names = list(dict.fromkeys(name for edge in edges for name in edge))
    ids = {name: number for number, name in enumerate(names, start=1)}
    manager = DatabaseManager(root / "index.scip")
    manager.create_schema()
    conn = sqlite3.connect(manager.db_path)
    try:
        conn.execute("INSERT INTO documents (id, relative_path) VALUES (1, 'a.py')")
        conn.executemany(
            "INSERT INTO symbols (id, name) VALUES (?, ?)",
            [(number, name) for name, number in ids.items()],
        )
        conn.executemany(
            "INSERT INTO symbols (name) VALUES (?)", [(name,) for name in repeated]
        )
        for name, line in ids.items():
            whole_file = (0, len(ids))
            scope = whole_file if name == ENCLOSING_FUNCTION else (line, line)
            conn.execute(
                "INSERT INTO occurrences (id, symbol_id, document_id, start_line,"
                " start_char, end_line, end_char, role, enclosing_range_start_line,"
                " enclosing_range_end_line) VALUES (?, ?, 1, ?, 0, ?, 1, 1, ?, ?)",
                (line, line, line, line, *scope),
            )
        for number, (caller, callee) in enumerate(edges, start=len(ids) + 1):
            line = ids[caller]
            first, last = REFERENCE_COLUMNS
            conn.execute(
                "INSERT INTO occurrences (id, symbol_id, document_id, start_line,"
                " start_char, end_line, end_char, role) VALUES (?, ?, 1, ?, ?, ?, ?, ?)",
                (number, ids[callee], line, first, line, last, READ),
            )
            edge = (ids[caller], ids[callee], number)
            conn.execute(
                "INSERT INTO call_graph (caller_symbol_id, callee_symbol_id,"
                " relationship, occurrence_id) VALUES (?, ?, 'calls', ?)",
                edge,
            )
            conn.execute(
                "INSERT INTO symbol_references (from_symbol_id, to_symbol_id,"
                " relationship_type, occurrence_id) VALUES (?, ?, 'calls', ?)",
                edge,
            )
        conn.commit()
    finally:
        conn.close()
    return Path(manager.db_path)


def _rewrite_as_older_build(db_path: Path) -> None:
    """Older builders named a function's last parameter as a caller in both
    tables, and gave module-level calls to the function above them."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            DELETE FROM symbol_references WHERE relationship_type = 'calls'
              AND from_symbol_id = (SELECT id FROM symbols WHERE name = ?)
            """,
            (PREFIX + CLI_MODULE,),
        )
        conn.execute(
            """
            UPDATE call_graph
            SET caller_symbol_id = (SELECT id FROM symbols WHERE name = ?)
            WHERE relationship = 'calls'
              AND caller_symbol_id = (SELECT id FROM symbols WHERE name = ?)
            """,
            (PREFIX + CLI_MAIN, PREFIX + CLI_MODULE),
        )
        conn.execute(
            """
            UPDATE call_graph SET caller_symbol_id = COALESCE((
                SELECT MAX(p.id) FROM symbols f JOIN symbols p
                  ON substr(p.name, 1, length(f.name) + 1) = f.name || '('
                WHERE f.id = call_graph.caller_symbol_id
            ), caller_symbol_id)
            """
        )
        conn.execute(
            """
            INSERT INTO symbol_references
                (from_symbol_id, to_symbol_id, relationship_type, occurrence_id)
            SELECT e.caller_symbol_id, e.callee_symbol_id, e.relationship, e.occurrence_id
            FROM call_graph e
            JOIN symbols caller ON caller.id = e.caller_symbol_id
            JOIN symbols callee ON callee.id = e.callee_symbol_id
            WHERE caller.name LIKE '%).(%)' AND callee.name != caller.name
              AND callee.name NOT LIKE 'local %'
            """
        )
        conn.execute(
            """
            DELETE FROM symbol_references
            WHERE from_symbol_id = (SELECT id FROM symbols WHERE name = ?)
            """,
            (PREFIX + HELPER,),
        )
        conn.commit()
    finally:
        conn.close()
