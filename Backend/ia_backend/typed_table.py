"""Print the SQL that creates a typed copy of the source table (Backend/sql/create_typed_table.sql).

    python -m ia_backend.typed_table workspace.default.sample_data_typed
        reads the first readable table in IA_SOURCE_TABLE (Databricks settings from .env or the
        environment) and prints SQL for its actual columns and types.
    python -m ia_backend.typed_table workspace.default.sample_data_typed --template workspace.default.sample_data
        no connection: SQL for a table that stores every model column as text and lacks the
        calculated columns (a CSV upload). This is how the committed .sql file is made.
"""
from __future__ import annotations

import argparse

from .semantic_model import DERIVED_SOURCE_COLUMNS, MODEL
from .service import SourcePlan, plan_source


def template_plan(source: str) -> SourcePlan:
    columns: list[str] = []
    for dim in MODEL.dimensions.values():
        if not dim.derived and dim.column not in columns and dim.column not in DERIVED_SOURCE_COLUMNS:
            columns.append(dim.column)
    return plan_source(source, columns, ["string"] * len(columns))


def live_plan() -> SourcePlan:
    from .config import Settings
    from .db import DatabricksClient
    from .service import InsightAcceleratorService

    settings = Settings.from_env()
    client = DatabricksClient(settings)
    try:
        service = InsightAcceleratorService(client, settings)
        service.resolve_source()
        return service.source_plan
    finally:
        client.close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("target", help="table to create, e.g. workspace.default.sample_data_typed")
    parser.add_argument("--template", metavar="SOURCE", help="offline: assume SOURCE stores every column as text")
    args = parser.parse_args(argv)
    plan = template_plan(args.template) if args.template else live_plan()
    print(plan.typed_table_sql(args.target), end="")


if __name__ == "__main__":
    main()
