"""
Checks SQL written by the Claude assistant before it reaches the warehouse.

The SQL is parsed (sqlglot, Databricks dialect), not pattern-matched. A query is accepted only if:

* it is exactly one read-only query (SELECT / WITH / UNION ...), with no write, DDL or command anywhere;
* every table it reads is the dashboard's source table (or a CTE defined in the same query):
  no other tables, file paths, table-valued functions or time travel;
* it calls no function that reads secrets, files or the network or calls a model;
* it never reads a protected identifier column, except inside COUNT(...) (e.g. COUNT(DISTINCT crx_ptnt_id)),
  and never uses * outside COUNT(*);

and is then rewritten so the source table becomes the same typed source the dashboard queries
(text-stored columns cast, calculated columns added), with a LIMIT of at most `max_rows + 1`.
"""
from __future__ import annotations

import sqlglot
from sqlglot import exp

PLACEHOLDER = "__ia_ai_source__"

# Identifiers of individual patients, and HCP contact details: never returned to the model.
PROTECTED_COLUMNS = frozenset({
    "crx_ptnt_id", "ltst_sp_ptnt_id", "ptnt_yob", "ptnt_gndr",
    "enrolling_hcp_npi", "enrolling_hcp_address", "enrolling_hcp_zip",
})

_BLOCKED_FUNCTIONS = frozenset({
    "SECRET", "TRY_SECRET", "LIST_SECRETS", "HTTP_REQUEST", "REFLECT", "TRY_REFLECT", "JAVA_METHOD",
    "VECTOR_SEARCH", "REMOTE_QUERY", "CLOUD_FILES_STATE", "SESSION_USER", "CURRENT_USER", "USER",
})
_BLOCKED_PREFIXES = ("AI_", "READ_")   # ai_query, ai_gen..., read_files, read_kafka...


class SqlRejected(ValueError):
    """The SQL is not allowed. The message says why, in words the model can act on."""


def _function_name(func: exp.Func) -> str:
    return (func.name if isinstance(func, exp.Anonymous) else func.sql_name()).upper()


def _is_source_table(table: exp.Table, source_parts: list[str]) -> bool:
    parts = [p.lower() for p in (table.catalog, table.db, table.name) if p]
    return bool(parts) and source_parts[-len(parts):] == parts


def prepare_sql(sql: str, source_table: str, source_sql: str, max_rows: int) -> str:
    """Validates `sql` and returns the statement to run. Raises SqlRejected."""
    try:
        statements = [s for s in sqlglot.parse(sql, read="databricks") if s is not None]
    except sqlglot.errors.SqlglotError as exc:
        raise SqlRejected(f"The SQL could not be parsed: {str(exc).splitlines()[0]}") from exc
    if len(statements) != 1:
        raise SqlRejected("Send exactly one SQL statement.")
    tree = statements[0]
    if not isinstance(tree, exp.Query):
        raise SqlRejected("Only read-only SELECT queries are allowed.")

    for node in tree.walk():
        if isinstance(node, (exp.DML, exp.DDL, exp.Command, exp.Set, exp.Use)):
            raise SqlRejected("Only read-only SELECT queries are allowed.")
        if isinstance(node, exp.Func):
            name = _function_name(node)
            if name in _BLOCKED_FUNCTIONS or name.startswith(_BLOCKED_PREFIXES):
                raise SqlRejected(f"The function {name.lower()}() is not allowed.")
        if isinstance(node, exp.Star) and not node.find_ancestor(exp.Count):
            raise SqlRejected("List the columns you need instead of using *.")
        if (isinstance(node, exp.Column) and node.name.lower() in PROTECTED_COLUMNS
                and not node.find_ancestor(exp.Count)):
            raise SqlRejected(
                f"The column {node.name} identifies individual patients or HCPs and can only be used inside "
                f"COUNT(...), e.g. COUNT(DISTINCT {node.name}).")

    source_parts = source_table.lower().split(".")
    ctes = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    replaced = 0
    for table in list(tree.find_all(exp.Table)):
        if isinstance(table.this, exp.Func):
            raise SqlRejected(f"Only the {source_parts[-1]} table can be queried.")
        if not table.catalog and not table.db and table.name.lower() in ctes:
            continue
        if not _is_source_table(table, source_parts):
            raise SqlRejected(f"Only the {source_parts[-1]} table can be queried (not {table.sql('databricks')}).")
        if table.args.get("version") or table.args.get("when"):
            raise SqlRejected("Time travel (VERSION/TIMESTAMP AS OF) is not allowed.")
        alias = table.alias or table.name
        table.replace(exp.Table(this=exp.to_identifier(PLACEHOLDER), alias=exp.TableAlias(this=exp.to_identifier(alias))))
        replaced += 1
    if not replaced:
        raise SqlRejected(f"The query must read from the {source_parts[-1]} table.")

    limit = tree.args.get("limit")
    current = limit.expression if isinstance(limit, exp.Limit) else None
    if not (isinstance(current, exp.Literal) and current.is_int and int(current.this) <= max_rows):
        tree = tree.limit(max_rows + 1)

    rendered = tree.sql(dialect="databricks")
    if rendered.count(PLACEHOLDER) != replaced:  # e.g. the placeholder text also appears in a literal
        raise SqlRejected("The SQL could not be prepared safely.")
    return rendered.replace(PLACEHOLDER, source_sql)
