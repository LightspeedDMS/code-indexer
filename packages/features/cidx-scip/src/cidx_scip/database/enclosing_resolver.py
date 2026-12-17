"""Enclosing symbol resolution for SCIP call graph generation."""

from typing import Any, Dict, List, Optional

from .symbol_names import is_scope


class EnclosingSymbolResolver:
    """
    Resolves which symbol encloses each occurrence (for call graph caller determination).

    Uses hybrid strategy:
    1. Primary: Use SCIP enclosing_range when present (~17.5% of occurrences)
    2. Fallback: Proximity heuristic - find nearest definition before occurrence (~82.5%)
    """

    def __init__(self):
        """Initialize resolver with empty caches."""
        self._enclosing_range_map: Dict[
            tuple, int
        ] = {}  # (doc_index, range) -> symbol_id
        self._document_definitions: Dict[
            int, List[Dict[str, Any]]
        ] = {}  # doc_index -> sorted definitions
        self._document_modules: Dict[int, int] = {}  # doc_index -> symbol_id

    def build_enclosing_range_map(
        self, occurrences: List[Dict[str, Any]], symbol_map: Dict[str, int]
    ) -> None:
        """
        Build mapping from enclosing ranges to symbol IDs and document definitions for proximity.

        Filters out local variables and parameters from proximity resolution to prevent
        incorrect enclosing symbol detection when parameters are defined on same line as methods.

        Args:
            occurrences: List of occurrence dicts (must include definition occurrences)
            symbol_map: Mapping of symbol name to database ID
        """
        self._enclosing_range_map.clear()
        self._document_definitions.clear()
        self._document_modules.clear()

        # Find all definition occurrences and build range -> symbol mapping
        for occ in occurrences:
            # Check if this is a definition (role bit 1) that can contain code
            if occ["role"] & 1 and is_scope(occ["symbol_name"]):
                # Create range key
                range_key = (
                    occ["document_index"],
                    occ["start_line"],
                    occ["start_char"],
                    occ["end_line"],
                    occ["end_char"],
                )

                # Map this range to the symbol ID
                symbol_name = occ["symbol_name"]
                if symbol_name in symbol_map:
                    symbol_id = symbol_map[symbol_name]
                    self._enclosing_range_map[range_key] = symbol_id

                    # Also track for proximity resolution
                    doc_index = occ["document_index"]
                    if doc_index not in self._document_definitions:
                        self._document_definitions[doc_index] = []

                    self._document_definitions[doc_index].append(
                        {
                            "symbol_id": symbol_id,
                            "line": occ["start_line"],
                            "range_end": occ["enclosing_range_end_line"],
                        }
                    )

                    # ^ external a module symbol ends with `:` (python `__init__:`) or `/`
                    if symbol_name.endswith((":", "/")):
                        self._document_modules.setdefault(doc_index, symbol_id)

        # Sort definitions by line number for each document
        for definitions in self._document_definitions.values():
            definitions.sort(key=lambda d: d["line"])
            self._link_parents(definitions)

    @staticmethod
    def _link_parents(definitions: List[Dict[str, Any]]) -> None:
        """Give each definition its enclosing one and the last line of its scope."""
        enclosing: List[Dict[str, Any]] = []
        for defn in definitions:
            while enclosing and enclosing[-1]["range_end"] < defn["line"]:
                enclosing.pop()
            defn["parent"] = enclosing[-1] if enclosing else None
            if defn["range_end"] is not None:
                defn["last_line"] = defn["range_end"]
                enclosing.append(defn)
            else:
                defn["last_line"] = enclosing[-1]["range_end"] if enclosing else None

    def resolve(self, occurrence: Dict[str, Any]) -> Optional[int]:
        """
        Resolve the enclosing symbol for an occurrence.

        Strategy:
        1. If occurrence has enclosing_range, look up symbol by range (17.5% of cases)
        2. Else, use proximity heuristic - find nearest definition before occurrence (82.5% of cases)

        Args:
            occurrence: Occurrence dict with location and optional enclosing_range

        Returns:
            Symbol ID of enclosing symbol, or None if not found
        """
        # Primary: Use enclosing_range if present
        if occurrence["enclosing_range_start_line"] is not None:
            range_key = (
                occurrence["document_index"],
                occurrence["enclosing_range_start_line"],
                occurrence["enclosing_range_start_char"],
                occurrence["enclosing_range_end_line"],
                occurrence["enclosing_range_end_char"],
            )

            if range_key in self._enclosing_range_map:
                return self._enclosing_range_map[range_key]

        # Fallback: Use proximity heuristic
        return self._resolve_by_proximity(occurrence)

    def _resolve_by_proximity(self, occurrence: Dict[str, Any]) -> Optional[int]:
        """
        Find nearest definition before occurrence line (proximity heuristic).

        When the scope of that definition ended before the line, the enclosing
        definition is meant, and at the top level the module.

        Args:
            occurrence: Occurrence dict with document_index and start_line

        Returns:
            Symbol ID of the enclosing definition, or None if not found
        """
        doc_index = occurrence["document_index"]
        occ_line = occurrence["start_line"]

        # Get definitions for this document
        if doc_index not in self._document_definitions:
            return None

        definitions = self._document_definitions[doc_index]

        # Find last definition before occurrence line
        nearest = None
        for defn in definitions:
            if defn["line"] <= occ_line:
                nearest = defn
            else:
                break

        if nearest is None:
            return None

        scope: Optional[Dict[str, Any]] = nearest
        while (
            scope and scope["last_line"] is not None and scope["last_line"] < occ_line
        ):
            scope = scope["parent"]

        symbol_id: int = (scope or nearest)["symbol_id"]
        if scope is None:
            return self._document_modules.get(doc_index, symbol_id)
        return symbol_id
