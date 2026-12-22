"""The rewritten migration history builds exactly the schema the replaced one built.

Migrations 0003 to 0009 used to create the identity and event tables, drop
them, recreate them with plaintext identifiers replaced by an encrypted
dictionary, and drop and recreate them again with UUID keys. Nothing was
deployed, so that history was replaced by 0003 to 0005, which create each
table once in its final form. expected/schema_before_history_rewrite.json is
the catalog of the public schema the replaced chain produced at its head
(0009), captured from Postgres with schema_catalog below; it is pinned to the
old chain and never regenerated. Later migrations do not change the schema at
0005, so the comparison stays valid as the history grows.

Runs on a throwaway database (see tests/db/conftest.py) and skips when
Postgres is unreachable.
"""

import json
from pathlib import Path

from alembic import command
from sqlalchemy import create_engine, text

EXPECTED = Path(__file__).resolve().parent / "expected" / "schema_before_history_rewrite.json"
REWRITTEN_HEAD = "0005"

CATALOG_QUERIES = {
    "tables": """
        SELECT c.relname AS table
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname <> 'alembic_version'
        ORDER BY 1
    """,
    "columns": """
        SELECT c.relname AS table, a.attnum AS position, a.attname AS column,
               format_type(a.atttypid, a.atttypmod) AS type, a.attnotnull AS not_null,
               pg_get_expr(d.adbin, d.adrelid) AS default, a.attidentity AS identity
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname <> 'alembic_version'
          AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY 1, 2
    """,
    "constraints": """
        SELECT c.relname AS table, k.conname AS name, k.contype AS type,
               pg_get_constraintdef(k.oid) AS definition
        FROM pg_constraint k
        JOIN pg_class c ON c.oid = k.conrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname <> 'alembic_version'
        ORDER BY 1, 2
    """,
    "indexes": """
        SELECT tablename AS table, indexname AS name, indexdef AS definition
        FROM pg_indexes
        WHERE schemaname = 'public' AND tablename <> 'alembic_version'
        ORDER BY 1, 2
    """,
    "triggers": """
        SELECT c.relname AS table, t.tgname AS name, pg_get_triggerdef(t.oid) AS definition
        FROM pg_trigger t
        JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND NOT t.tgisinternal
        ORDER BY 1, 2
    """,
    "functions": """
        SELECT p.proname AS name, pg_get_functiondef(p.oid) AS definition
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public'
        ORDER BY 1
    """,
    "sequences": """
        SELECT sequencename AS name FROM pg_sequences WHERE schemaname = 'public' ORDER BY 1
    """,
}


def schema_catalog(url):
    """Return the public schema of the database at url as plain data: tables, columns, constraints, indexes, triggers, functions and sequences."""
    engine = create_engine(url, connect_args={"options": "-c timezone=UTC"})
    with engine.connect() as connection:
        catalog = {
            name: [dict(row._mapping) for row in connection.execute(text(sql))]
            for name, sql in CATALOG_QUERIES.items()
        }
    engine.dispose()
    return catalog


def test_rewritten_history_builds_the_replaced_schema(alembic_config, test_url):
    """upgrade to the rewritten head gives the same catalog, entry by entry, as the replaced chain did."""
    command.upgrade(alembic_config, REWRITTEN_HEAD)
    expected = json.loads(EXPECTED.read_text())
    actual = schema_catalog(test_url)
    assert list(actual) == list(expected)
    for section in expected:
        assert actual[section] == expected[section], section

