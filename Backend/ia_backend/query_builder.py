"""
Safe SQL generation on top of the semantic model.

Callers only pass *names* (dimensions, measures) and *values* (filter values).
Names are checked against the semantic model whitelist and values are sent as
named parameters (:p0, :p1, ...), so nothing user-supplied is concatenated into SQL.

Filter format (same for every endpoint), keyed by dimension name:

    {"enrolling_hcp_region": ["East", "West"]}            -> IN (blank = None)
    {"prgrm_nm": "Commercial"}                            -> =
    {"enrollment_date": {"between": ["2025-01-01", "2025-06-30"]}}
    {"enrollment_pyr_typ": {"not_in": ["Medicaid"]}}
    {"first_fill_date": {"is_null": false}}
    {"enrolling_hcp_name": {"contains": "smith"}}
    operators: eq ne gt gte lt lte in not_in between is_null contains
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from .errors import QueryError
from .semantic_model import Dimension, SemanticModel

MAX_AGGREGATE_ROWS = 50_000
MAX_DETAIL_ROWS = 10_000
MAX_SET_DIMENSIONS = 6    # grouping_sets: dimensions in one request
MAX_GROUPING_SETS = 16    # grouping_sets: groupings in one request
LEVEL = "__level"         # grouping_sets helper columns, dropped by the service
RANK = "__rn"

_COMPARISON_OPS = {"eq": "=", "ne": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
SUPPORTED_OPERATORS = (*_COMPARISON_OPS, "in", "not_in", "between", "is_null", "contains")


@dataclass(frozen=True)
class SqlQuery:
    sql: str
    params: dict[str, Any]


@dataclass(frozen=True)
class GroupingSet:
    dimensions: list[str]   # canonical dimension names, a subset of the request's dimensions
    order_by: list[str]     # as sent ("-name" / "name desc"), checked against this set's columns


def grouping_level(set_dimensions: Iterable[str], dimensions: list[str]) -> int:
    """GROUPING_ID of a set over `dimensions`: bit = 1 when the column is rolled up,
    the first dimension is the highest bit (as in Databricks and DuckDB)."""
    present = set(set_dimensions)
    n = len(dimensions)
    return sum(1 << (n - 1 - i) for i, d in enumerate(dimensions) if d not in present)


def quote_ident(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def normalize_filter_spec(spec: Any) -> dict[str, Any]:
    if spec is None:
        return {"is_null": True}
    if isinstance(spec, Mapping):
        return dict(spec)
    if isinstance(spec, (list, tuple, set)):
        return {"in": list(spec)}
    return {"eq": spec}


def merge_filters(filters: Mapping[str, Any] | None, name: str, extra: dict) -> dict:
    """Add operators for one dimension without dropping what the caller already set."""
    merged = dict(filters or {})
    merged[name] = {**normalize_filter_spec(merged[name]), **extra} if name in merged else dict(extra)
    return merged


class _Params:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    def add(self, value: Any) -> str:
        key = f"p{len(self.values)}"
        self.values[key] = value
        return f":{key}"


def _parse_order(item: str) -> tuple[str, bool]:
    """'-x' or 'x desc' -> (x, True); 'x' or 'x asc' -> (x, False)."""
    item = str(item).strip()
    if item.startswith("-"):
        return item[1:].strip(), True
    parts = item.rsplit(None, 1)
    if len(parts) == 2 and parts[1].lower() in ("asc", "desc"):
        return parts[0].strip(), parts[1].lower() == "desc"
    return item, False


def _limit(value: Any, maximum: int) -> int | None:
    if value is None:
        return None
    n = int(value)
    if not 1 <= n <= maximum:
        raise QueryError(f"limit must be between 1 and {maximum}")
    return n


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y")
    return bool(value)


def _escape_like(text: str) -> str:
    return text.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def _coerce(dim: Dimension, value: Any) -> Any:
    """Turn ISO date strings into dates for date dimensions (validates them too)."""
    if dim.kind == "date" and isinstance(value, str):
        try:
            return dt.date.fromisoformat(value.strip()[:10])
        except ValueError:
            raise QueryError(f"'{value}' is not a valid date for '{dim.name}' (use YYYY-MM-DD).")
    if isinstance(value, (dict, list, tuple, set)):
        raise QueryError(f"Unexpected nested value in filter on '{dim.name}'.")
    return value


class QueryBuilder:
    def __init__(self, model: SemanticModel, source_from: str):
        self.model = model
        self.source_from = source_from  # e.g. "`workspace`.`default`.`sample_data` AS source"

    # ------------------------------------------------------------------ #
    def aggregate(self, measures: Iterable[str] = (), dimensions: Iterable[str] = (),
                  filters: Mapping[str, Any] | None = None, order_by: Iterable[str] | None = (),
                  limit: int | None = None) -> SqlQuery:
        dims = [self.model.dimension(n) for n in dimensions]
        meas = [self.model.measure(n) for n in measures]
        if not dims and not meas:
            raise QueryError("Select at least one measure or dimension.")
        aliases = [d.name for d in dims] + [m.name for m in meas]
        if len(set(aliases)) != len(aliases):
            raise QueryError("Each dimension/measure can only be selected once per query.")

        params = _Params()
        select = [f"{d.expr} AS {quote_ident(d.name)}" for d in dims]
        select += [f"{m.expr} AS {quote_ident(m.name)}" for m in meas]
        sql = ["SELECT\n  " + ",\n  ".join(select), f"FROM {self.source_from}"]
        where = self._where(filters, params)
        if where:
            sql.append(f"WHERE {where}")
        if dims:
            sql.append("GROUP BY " + ", ".join(d.expr for d in dims))

        order = []
        for item in order_by or ():
            name, desc = _parse_order(item)
            alias = self._selected_alias(name, set(aliases))
            order.append(f"{quote_ident(alias)} {'DESC' if desc else 'ASC'} NULLS LAST")
        if order:
            sql.append("ORDER BY " + ", ".join(order))
        n = _limit(limit, MAX_AGGREGATE_ROWS)
        if n:
            sql.append(f"LIMIT {n}")
        return SqlQuery("\n".join(sql), params.values)

    def parse_sets(self, measures: Iterable[str], dimensions: Iterable[str], sets: Iterable[Any],
                   order_by: Iterable[str] | None = ()) -> tuple[list[str], list[str], list[GroupingSet]]:
        """Checks a grouping-sets request; returns canonical (measures, dimensions, sets). A set is a
        list of dimension names or {"dimensions": [...], "order_by": [...]} (default: `order_by`)."""
        dims = [self.model.dimension(n).name for n in dimensions]
        meas = [self.model.measure(n).name for n in measures]
        if len(set(dims)) != len(dims) or len(set(dims + meas)) != len(dims + meas):
            raise QueryError("Each dimension/measure can only be selected once per query.")
        if len(dims) > MAX_SET_DIMENSIONS:
            raise QueryError(f"At most {MAX_SET_DIMENSIONS} dimensions per grouping-sets query.")
        parsed: list[GroupingSet] = []
        for item in sets:
            if isinstance(item, Mapping):
                names, order = item.get("dimensions") or [], item.get("order_by")
            else:
                names, order = item, None
            if isinstance(names, str) or not isinstance(names, (list, tuple)):
                raise QueryError("Each grouping set is a list of dimension names.")
            set_dims = [self.model.dimension(n).name for n in names]
            if outside := [d for d in set_dims if d not in dims]:
                raise QueryError(f"Grouping set uses {', '.join(outside)}, which is not in 'dimensions'.")
            if len(set(set_dims)) != len(set_dims):
                raise QueryError("A grouping set lists a dimension twice.")
            order = list(order_by or ()) if order is None else list(order)
            selected = set(set_dims) | set(meas)
            for o in order:
                self._selected_alias(_parse_order(o)[0], selected)  # must be in this set
            parsed.append(GroupingSet(set_dims, order))
        if not parsed or len(parsed) > MAX_GROUPING_SETS:
            raise QueryError(f"Send between 1 and {MAX_GROUPING_SETS} grouping sets.")
        if not dims and not meas:
            raise QueryError("Select at least one measure or dimension.")
        return meas, dims, parsed

    def grouping_sets(self, measures: Iterable[str], dimensions: Iterable[str], sets: Iterable[Any],
                      filters: Mapping[str, Any] | None = None, order_by: Iterable[str] | None = (),
                      limit: int | None = None) -> SqlQuery:
        """One query for several groupings (GROUP BY GROUPING SETS). Each grouping keeps its own
        top `limit` rows in its own order; one extra row is read per grouping so the caller can
        tell it was cut. Rows carry `__level` (GROUPING_ID) and `__rn` (rank within the grouping)."""
        meas, dims, parsed = self.parse_sets(measures, dimensions, sets, order_by)
        by_name = {n: self.model.dimension(n) for n in dims}
        measure_exprs = [self.model.measure(m) for m in meas]
        params = _Params()

        levels: dict[int, GroupingSet] = {}
        for gs in parsed:
            levels.setdefault(grouping_level(gs.dimensions, dims), gs)

        select = [f"{by_name[d].expr} AS {quote_ident(d)}" for d in dims]
        select += [f"{m.expr} AS {quote_ident(m.name)}" for m in measure_exprs]
        level_expr = f"GROUPING_ID({', '.join(by_name[d].expr for d in dims)})" if dims else "0"
        inner = ["SELECT\n  " + ",\n  ".join([*select, f"{level_expr} AS {quote_ident(LEVEL)}"]),
                 f"FROM {self.source_from}"]
        where = self._where(filters, params)
        if where:
            inner.append(f"WHERE {where}")
        if dims:
            groups = ", ".join("(" + ", ".join(by_name[d].expr for d in gs.dimensions) + ")"
                               for gs in levels.values())
            inner.append(f"GROUP BY GROUPING SETS ({groups})")

        # One ROW_NUMBER per distinct ordering; each level reads the one for its own order.
        # Databricks requires ORDER BY in ROW_NUMBER: an unordered set ranks by its own
        # dimensions, the grand total (one row) by the constant __level.
        lvl = quote_ident(LEVEL)
        by_order: dict[str, list[int]] = {}
        for level, gs in levels.items():
            order_sql = (self._order_sql(gs.order_by, set(gs.dimensions) | set(meas))
                         or self._order_sql(gs.dimensions, set(gs.dimensions)) or lvl)
            by_order.setdefault(order_sql, []).append(level)

        def rank(order_sql: str) -> str:
            return f"ROW_NUMBER() OVER (PARTITION BY {lvl} ORDER BY {order_sql})"

        if len(by_order) == 1:
            rank_expr = rank(next(iter(by_order)))
        else:
            rank_expr = "CASE " + " ".join(
                f"WHEN {lvl} IN ({', '.join(str(n) for n in lvls)}) THEN {rank(o)}"
                for o, lvls in by_order.items()) + " END"
        columns = ", ".join(quote_ident(c) for c in [*dims, *meas, LEVEL])
        sql = [f"SELECT {columns}, {quote_ident(RANK)}",
               f"FROM (SELECT {columns}, {rank_expr} AS {quote_ident(RANK)}",
               "FROM (\n" + "\n".join(inner) + "\n) AS agg) AS ranked"]
        n = _limit(limit, MAX_AGGREGATE_ROWS)
        if n:
            sql.append(f"WHERE {quote_ident(RANK)} <= {n + 1}")
        sql.append(f"ORDER BY {lvl}, {quote_ident(RANK)}")
        return SqlQuery("\n".join(sql), params.values)

    def _order_sql(self, order_by: Iterable[str], selected: set[str]) -> str:
        items = []
        for item in order_by:
            name, desc = _parse_order(item)
            items.append(f"{quote_ident(self._selected_alias(name, selected))} {'DESC' if desc else 'ASC'} NULLS LAST")
        return ", ".join(items)

    def detail(self, columns: Iterable[str], filters: Mapping[str, Any] | None = None,
               order_by: Iterable[str] | None = (), limit: int = 100, offset: int = 0) -> SqlQuery:
        dims = [self.model.dimension(c) for c in columns]
        if not dims:
            raise QueryError("Select at least one column.")
        if len({d.name for d in dims}) != len(dims):
            raise QueryError("Each column can only be selected once.")
        params = _Params()
        sql = ["SELECT\n  " + ",\n  ".join(f"{d.expr} AS {quote_ident(d.name)}" for d in dims),
               f"FROM {self.source_from}"]
        where = self._where(filters, params)
        if where:
            sql.append(f"WHERE {where}")
        order = []
        for item in order_by or ():
            name, desc = _parse_order(item)
            order.append(f"{self.model.dimension(name).expr} {'DESC' if desc else 'ASC'} NULLS LAST")
        if order:
            sql.append("ORDER BY " + ", ".join(order))
        offset = int(offset)
        if offset < 0:
            raise QueryError("offset must be >= 0")
        sql.append(f"LIMIT {_limit(limit, MAX_DETAIL_ROWS) or 100} OFFSET {offset}")
        return SqlQuery("\n".join(sql), params.values)

    def count(self, filters: Mapping[str, Any] | None = None) -> SqlQuery:
        params = _Params()
        sql = [f"SELECT COUNT(*) AS {quote_ident('row_count')}", f"FROM {self.source_from}"]
        where = self._where(filters, params)
        if where:
            sql.append(f"WHERE {where}")
        return SqlQuery("\n".join(sql), params.values)

    def distinct_values(self, dimension: str, filters: Mapping[str, Any] | None = None,
                        limit: int = 500) -> SqlQuery:
        dim = self.model.dimension(dimension)
        params = _Params()
        sql = [f"SELECT DISTINCT {dim.expr} AS {quote_ident('value')}", f"FROM {self.source_from}"]
        where = self._where(filters, params)
        if where:
            sql.append(f"WHERE {where}")
        sql.append(f"ORDER BY {quote_ident('value')} ASC NULLS LAST")
        sql.append(f"LIMIT {_limit(limit, MAX_DETAIL_ROWS)}")
        return SqlQuery("\n".join(sql), params.values)

    def slicer_values(self, slicers: Iterable[str], filters: Mapping[str, Any] | None = None,
                      limit: int = 500) -> SqlQuery:
        """Values of several slicers in one scan. Each slicer respects every active filter except
        its own: filters on this request's slicers become a FILTER clause per slicer, the others go
        in the WHERE once. Per slicer: `<name>__values` = its first `limit` distinct non-blank
        values, sorted; `<name>__blank` = 1 if it has blanks (collect_set drops NULLs)."""
        names = [self.model.dimension(n).name for n in slicers]
        if not names or len(set(names)) != len(names):
            raise QueryError("List each slicer once.")
        if filters is not None and not isinstance(filters, Mapping):
            raise QueryError("filters must be an object keyed by dimension name.")
        n = _limit(limit, MAX_DETAIL_ROWS)
        params = _Params()
        own: dict[str, str] = {}      # slicer -> its filter condition
        shared: list[str] = []
        for key, spec in (filters or {}).items():
            dim = self.model.dimension(key)
            clause = " AND ".join(f"({c})" for c in self._compile(dim, normalize_filter_spec(spec), params))
            if not clause:
                continue
            if dim.name in names:
                own[dim.name] = f"{own[dim.name]} AND {clause}" if dim.name in own else clause
            else:
                shared.append(clause)

        select = []
        for name in names:
            expr = self.model.dimension(name).expr
            cond = " AND ".join(c for other, c in own.items() if other != name)
            select.append(f"{self.sorted_values(expr, cond, n)} AS {quote_ident(name + '__values')}")
            blank = f"MAX(CASE WHEN {expr} IS NULL THEN 1 ELSE 0 END)" + (f" FILTER (WHERE {cond})" if cond else "")
            select.append(f"{blank} AS {quote_ident(name + '__blank')}")
        sql = ["SELECT\n  " + ",\n  ".join(select), f"FROM {self.source_from}"]
        if shared:
            sql.append("WHERE " + " AND ".join(shared))
        return SqlQuery("\n".join(sql), params.values)

    @staticmethod
    def sorted_values(expr: str, cond: str, limit: int) -> str:
        """Sorted distinct non-NULL values (first `limit`) of rows meeting `cond`; Databricks SQL.
        The dialect hook for tests on other engines."""
        where = f" FILTER (WHERE {cond})" if cond else ""
        return f"slice(array_sort(collect_set({expr}){where}), 1, {limit})"

    # ------------------------------------------------------------------ #
    def _selected_alias(self, name: str, selected: set[str]) -> str:
        for lookup in (self.model.measure, self.model.dimension):
            try:
                alias = lookup(name).name
            except QueryError:
                continue
            if alias in selected:
                return alias
        raise QueryError(f"Cannot order by '{name}': it is not selected in this query.")

    def _where(self, filters: Mapping[str, Any] | None, params: _Params) -> str:
        if filters is not None and not isinstance(filters, Mapping):
            raise QueryError("filters must be an object keyed by dimension name.")
        clauses: list[str] = []
        for name, spec in (filters or {}).items():
            dim = self.model.dimension(name)
            clauses.extend(self._compile(dim, normalize_filter_spec(spec), params))
        return " AND ".join(f"({c})" for c in clauses)

    def _compile(self, dim: Dimension, spec: dict, params: _Params) -> list[str]:
        col = dim.expr
        out: list[str] = []
        for op, value in spec.items():
            if op in _COMPARISON_OPS:
                if value is None:
                    raise QueryError(f"'{op}' on '{dim.name}' needs a value (use is_null for blanks).")
                out.append(f"{col} {_COMPARISON_OPS[op]} {params.add(_coerce(dim, value))}")

            elif op in ("in", "not_in"):
                values = list(value) if isinstance(value, (list, tuple, set)) else [value]
                present = [_coerce(dim, v) for v in values if v is not None]
                blanks = len(present) != len(values)  # None in the list = "(Blank)"
                markers = ", ".join(params.add(v) for v in present)
                if op == "in":
                    parts = ([f"{col} IN ({markers})"] if present else []) + \
                            ([f"{col} IS NULL"] if blanks else [])
                    out.append(" OR ".join(parts) if parts else "1 = 0")
                elif present and blanks:
                    out.append(f"{col} IS NOT NULL AND {col} NOT IN ({markers})")
                elif present:  # like Power BI "exclude": blanks stay in
                    out.append(f"{col} IS NULL OR {col} NOT IN ({markers})")
                elif blanks:
                    out.append(f"{col} IS NOT NULL")

            elif op == "between":
                if not isinstance(value, (list, tuple)) or len(value) != 2:
                    raise QueryError(f"'between' on '{dim.name}' needs [low, high].")
                low, high = value
                if low is not None:
                    out.append(f"{col} >= {params.add(_coerce(dim, low))}")
                if high is not None:
                    out.append(f"{col} <= {params.add(_coerce(dim, high))}")

            elif op == "is_null":
                out.append(f"{col} IS NULL" if _as_bool(value) else f"{col} IS NOT NULL")

            elif op == "contains":
                if value in (None, ""):
                    continue
                pattern = "%" + _escape_like(str(value).lower()) + "%"
                out.append(f"LOWER(CAST({col} AS STRING)) LIKE {params.add(pattern)} ESCAPE '!'")

            else:
                raise QueryError(f"Unsupported filter operator '{op}' on '{dim.name}'. "
                                 f"Use one of: {', '.join(SUPPORTED_OPERATORS)}.")
        return out
