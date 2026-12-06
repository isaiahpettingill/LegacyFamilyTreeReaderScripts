"""Materialize a private DuckDB analytics snapshot without changing SQLite."""
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

TABLES = (
    "genealogy_person", "genealogy_document", "genealogy_entity", "genealogy_life_event",
    "genealogy_relationship", "genealogy_family_component", "genealogy_family_household",
    "genealogy_tree_bridge", "genealogy_identity_proposal", "obituary_hint", "review_person_map",
    "review_queue", "review_likely_duplicate", "genealogy_metadata", "private_group_events",
    "private_group_fields", "familysearch_review_events", "genealogy_note_subject_review",
    "private_group_events_with_subject_review",
)


def snapshot(source: Path, output: Path):
    import duckdb
    import pyarrow as pa

    if output.exists() or source.resolve() == output.resolve():
        raise ValueError("Choose a new warehouse output path")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp, closing(
        sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
    ) as sql, closing(duckdb.connect(str(Path(temp) / "warehouse.duckdb"))) as wh:
        sql.execute("BEGIN")
        available = {name for name, in sql.execute("SELECT name FROM sqlite_master")}
        if "genealogy_person" not in available:
            raise ValueError("Expected a transformed tree database")
        for name in TABLES:
            if name not in available:
                continue
            columns = sql.execute(f'PRAGMA table_info("{name}")').fetchall()
            types = {}
            for _, col, declared, *_ in columns:
                declared = declared.upper()
                if declared in {"INTEGER", "INT", "BIGINT"} or (not declared and col in {"resolved_person_id","proposed_subject_id"}):
                    types[col] = pa.int64()
                elif declared in {"DOUBLE", "FLOAT", "REAL"} or col.endswith("_probability"):
                    types[col] = pa.float64()
                elif declared == "BLOB":
                    types[col] = pa.binary()
                else:
                    types[col] = pa.string()
            schema = pa.schema(list(types.items()))
            rows = sql.execute(f'SELECT * FROM "{name}"')
            first = True
            while True:
                batch = rows.fetchmany(4096)
                if not batch and not first:
                    break
                arrays = [
                    pa.array([(str(row[i]) if pa.types.is_string(t) and row[i] is not None else row[i])
                              for row in batch], type=t)
                    for i, t in enumerate(types.values())
                ]
                wh.register("copy_batch", pa.Table.from_arrays(arrays, schema=schema))
                statement = f'CREATE TABLE "{name}" AS' if first else f'INSERT INTO "{name}"'
                wh.execute(f"{statement} SELECT * FROM copy_batch").fetchall()
                wh.unregister("copy_batch")
                first = False
            print(f"{name}: {wh.execute(f'SELECT count(*) FROM {name}').fetchall()[0][0]}")
        wh.close()
        (Path(temp) / "warehouse.duckdb").replace(output)
