"""Database-side updated_at maintenance, wired into Alembic autogenerate.

A single plpgsql function, set_updated_at(), stamps NEW.updated_at with now()
(a timestamptz instant, so UTC) and each table gets a BEFORE UPDATE trigger
calling it, so updates from any client refresh updated_at.

To give a new table the trigger, add ``info=UPDATED_AT_TRIGGER`` (defined in
db/models.py, so the models never import Alembic) to its ``Table(...)`` in
db/models.py, then run ``alembic revision --autogenerate``; the comparator
below emits the function and trigger operations, and ``alembic check`` fails
while any flagged table lacks its trigger. A trigger whose table is no longer
flagged (the table was removed from the models or lost its flag) is dropped
first, so the generated downgrade recreates it after recreating the table.
migrations/env.py imports this module so the comparator is registered.
"""

from alembic.autogenerate import comparators, renderers
from alembic.util.langhelpers import DispatchPriority
from alembic.operations import MigrateOperation, Operations
from sqlalchemy import text

from db.models import UPDATED_AT_TRIGGER

FUNCTION_NAME = "set_updated_at"

CREATE_FUNCTION_SQL = f"""
CREATE FUNCTION public.{FUNCTION_NAME}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$
"""


def trigger_name(table):
    """Return the name of the updated_at trigger for a table."""
    return f"{table}_{FUNCTION_NAME}"


@Operations.register_operation("create_updated_at_function")
class CreateUpdatedAtFunctionOp(MigrateOperation):
    """Create the shared set_updated_at() trigger function."""

    def reverse(self):
        """Return the operation that undoes this one."""
        return DropUpdatedAtFunctionOp()

    def to_diff_tuple(self):
        """Return the diff entry reported by alembic check."""
        return ("add_updated_at_function",)

    @classmethod
    def create_updated_at_function(cls, operations):
        """Emit the function creation."""
        return operations.invoke(cls())


@Operations.register_operation("drop_updated_at_function")
class DropUpdatedAtFunctionOp(MigrateOperation):
    """Drop the shared set_updated_at() trigger function."""

    def reverse(self):
        """Return the operation that undoes this one."""
        return CreateUpdatedAtFunctionOp()

    @classmethod
    def drop_updated_at_function(cls, operations):
        """Emit the function removal."""
        return operations.invoke(cls())


@Operations.register_operation("create_updated_at_trigger")
class CreateUpdatedAtTriggerOp(MigrateOperation):
    """Create the BEFORE UPDATE trigger that stamps updated_at on a table."""

    def __init__(self, table):
        self.table = table

    def reverse(self):
        """Return the operation that undoes this one."""
        return DropUpdatedAtTriggerOp(self.table)

    def to_diff_tuple(self):
        """Return the diff entry reported by alembic check."""
        return ("add_updated_at_trigger", self.table)

    @classmethod
    def create_updated_at_trigger(cls, operations, table):
        """Emit the trigger creation."""
        return operations.invoke(cls(table))


@Operations.register_operation("drop_updated_at_trigger")
class DropUpdatedAtTriggerOp(MigrateOperation):
    """Drop the updated_at trigger from a table."""

    def __init__(self, table):
        self.table = table

    def reverse(self):
        """Return the operation that undoes this one."""
        return CreateUpdatedAtTriggerOp(self.table)

    def to_diff_tuple(self):
        """Return the diff entry reported by alembic check."""
        return ("remove_updated_at_trigger", self.table)

    @classmethod
    def drop_updated_at_trigger(cls, operations, table):
        """Emit the trigger removal."""
        return operations.invoke(cls(table))


@Operations.implementation_for(CreateUpdatedAtFunctionOp)
def _create_function(operations, operation):
    operations.execute(CREATE_FUNCTION_SQL)


@Operations.implementation_for(DropUpdatedAtFunctionOp)
def _drop_function(operations, operation):
    operations.execute(f"DROP FUNCTION public.{FUNCTION_NAME}()")


@Operations.implementation_for(CreateUpdatedAtTriggerOp)
def _create_trigger(operations, operation):
    operations.execute(
        f"CREATE TRIGGER {trigger_name(operation.table)} "
        f"BEFORE UPDATE ON public.{operation.table} "
        f"FOR EACH ROW EXECUTE FUNCTION public.{FUNCTION_NAME}()"
    )


@Operations.implementation_for(DropUpdatedAtTriggerOp)
def _drop_trigger(operations, operation):
    operations.execute(
        f"DROP TRIGGER {trigger_name(operation.table)} "
        f"ON public.{operation.table}"
    )


@renderers.dispatch_for(CreateUpdatedAtFunctionOp)
def _render_create_function(autogen_context, op):
    return "op.create_updated_at_function()"


@renderers.dispatch_for(DropUpdatedAtFunctionOp)
def _render_drop_function(autogen_context, op):
    return "op.drop_updated_at_function()"


@renderers.dispatch_for(CreateUpdatedAtTriggerOp)
def _render_create_trigger(autogen_context, op):
    return f"op.create_updated_at_trigger({op.table!r})"


@renderers.dispatch_for(DropUpdatedAtTriggerOp)
def _render_drop_trigger(autogen_context, op):
    return f"op.drop_updated_at_trigger({op.table!r})"


def existing_trigger_tables(connection):
    """Return the public tables that have an updated_at trigger, by trigger name."""
    return set(
        connection.execute(
            text(
                "SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND NOT t.tgisinternal "
                "AND t.tgname = c.relname || :suffix"
            ),
            {"suffix": f"_{FUNCTION_NAME}"},
        ).scalars()
    )


@comparators.dispatch_for("schema", priority=DispatchPriority.LAST)
def compare_updated_at_triggers(autogen_context, upgrade_ops, schemas):
    """Emit operations for flagged tables missing the function or trigger, and drop unflagged triggers.

    Drops go to the front of the upgrade, before any drop_table, so the
    reversed downgrade recreates the table first and its trigger after.
    """
    flag = next(iter(UPDATED_AT_TRIGGER))
    flagged = sorted(
        table.name
        for table in autogen_context.metadata.tables.values()
        if table.info.get(flag)
    )
    connection = autogen_context.connection
    existing = existing_trigger_tables(connection)
    for table in sorted(existing - set(flagged), reverse=True):
        upgrade_ops.ops.insert(0, DropUpdatedAtTriggerOp(table))
    if not flagged:
        return
    has_function = connection.execute(
        text(
            "SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = 'public' AND p.proname = :name"
        ),
        {"name": FUNCTION_NAME},
    ).first()
    if not has_function:
        upgrade_ops.ops.append(CreateUpdatedAtFunctionOp())
    for table in flagged:
        if table not in existing:
            upgrade_ops.ops.append(CreateUpdatedAtTriggerOp(table))
