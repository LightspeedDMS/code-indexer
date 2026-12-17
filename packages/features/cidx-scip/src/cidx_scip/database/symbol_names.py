"""What a SCIP symbol name says about the symbol: parameters, locals, scopes."""


# ^ external scip-python sets no symbol kind; the descriptor `method().(name)` or `method(+1).(name)` is the only mark
def is_parameter(symbol_name: str) -> bool:
    return symbol_name.endswith(")") and ").(" in symbol_name


def is_scope(symbol_name: str) -> bool:
    return not symbol_name.startswith("local ") and not is_parameter(symbol_name)


# ^ coupled the LIKE pattern = is_parameter
# ^ why cut at `).(`, not at the first `).`; a nested `outer().inner().(x)` belongs to inner
def parameter_owner_sql(column: str) -> str:
    """SQL for the name of the function owning the parameter in ``column``;
    NULL when ``column`` is not a parameter."""
    return (
        f"CASE WHEN {column} LIKE '%).(%)' "
        f"THEN substr({column}, 1, instr({column}, ').(') + 1) END"
    )


# ^ hazard a local as a vertex => joins unrelated files; `local N` names repeat in every file
def vertex_id_sql(symbol: str) -> str:
    """SQL for the graph vertex the ``symbols`` row ``symbol`` stands for: a
    parameter is its function; NULL for a local or a parameter without one."""
    owner = parameter_owner_sql(f"{symbol}.name")
    return (
        f"CASE WHEN ({owner}) IS NOT NULL "
        f"THEN (SELECT MAX(id) FROM symbols WHERE name = ({owner})) "
        f"WHEN {symbol}.name LIKE 'local %' THEN NULL ELSE {symbol}.id END"
    )


# ^ perf name ranges, not LIKE; LIKE skips idx_symbols_name and reads `_` in a name as a wildcard
def with_parameters_sql(column: str, name: str) -> str:
    """SQL: ``column`` is the symbol ``name`` or one of its parameters."""
    return (
        f"{column} >= {name} AND {column} < {name} || ')' "
        f"AND ({column} = {name} OR {column} >= {name} || '(')"
    )


def nested_sql(column: str, name: str) -> str:
    """SQL: ``column`` is the symbol ``name`` or is defined inside it."""
    return (
        f"{column} >= {name} AND {column} < substr({name}, 1, length({name}) - 1) "
        f"|| char(unicode(substr({name}, -1)) + 1) "
        f"AND ({column} = {name} OR substr({name}, -1) IN ('#', '.'))"
    )
