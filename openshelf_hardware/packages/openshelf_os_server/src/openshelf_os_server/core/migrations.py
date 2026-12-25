"""Fixes shared by the alembic chain and the startup migration path.

`main._run_migrations` baselines create_all-built field databases with a stamp
instead of replaying the chain, and `_schema_state` compares table and column
names only: a data-only revision, or a rebuild that changes constraints, is
invisible to that comparison, so a stamp that lands on head would silently skip
it. The revision that carries a fix calls its helper on the normal upgrade
route, and the startup path re-runs it after both of its own paths.
"""

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Connection, MetaData, Table, UniqueConstraint, inspect, text

STORAGE_BINS_ACTIVE_BARCODE = "uq_storage_bins_active_barcode"
STORAGE_BINS_ACTIVE_HOME = "uq_storage_bins_active_home"

_SIDE_VALUE_TABLES = ("item_locations", "storage_bins")
_SIDE_VALUE_RENAMES = (
    ("left_module", "front_module"),
    ("right_module", "back_module"),
)


def rename_module_side_values(connection: Connection, *, forward: bool) -> None:
    """Rename the stored left/right module side values to front/back (or back).

    Each UPDATE only touches rows that still carry the source value, so the
    function is a no-op once the rename has happened and is safe to run on
    every startup path.
    """
    for table in _SIDE_VALUE_TABLES:
        if inspect(connection).has_table(table) is False:
            continue

        for old_value, new_value in _SIDE_VALUE_RENAMES:
            source, target = (old_value, new_value) if forward else (new_value, old_value)
            connection.execute(text(f"UPDATE {table} SET side = '{target}' WHERE side = '{source}'"))


def ensure_active_only_storage_bins(connection: Connection) -> None:
    """Rebuild `storage_bins` with unique barcode and home cell for active bins only.

    A no-op without the table or once the active-only indexes exist, so a rebuild that
    failed once (disk full, locked database) is retried at the next start instead of
    being stamped as done by the name comparison.
    """
    inspector = inspect(connection)
    if inspector.has_table("storage_bins") is False:
        return
    if STORAGE_BINS_ACTIVE_HOME in {index["name"] for index in inspector.get_indexes("storage_bins")}:
        return
    rebuild_storage_bins(connection, unique_rows=False)


def rebuild_storage_bins(connection: Connection, *, unique_rows: bool) -> None:
    """Swap the table-wide unique constraints for ones on active bins only, or back.

    SQLite cannot drop a constraint in place, so the table is copied. Dropping the old copy
    would cascade into the bins' contents with foreign keys enforced, which the migration
    connection never turns on; refuse rather than lose them if that ever changes.
    """
    if connection.dialect.name == "sqlite" and connection.exec_driver_sql("PRAGMA foreign_keys").scalar():
        raise RuntimeError("storage_bins cannot be rebuilt while foreign keys are enforced")

    op = Operations(MigrationContext.configure(connection))

    # Clean up any temp table left by an interrupted sqlite batch rebuild.
    if inspect(connection).has_table("_alembic_tmp_storage_bins"):
        op.execute(text("DROP TABLE _alembic_tmp_storage_bins"))

    table = Table("storage_bins", MetaData(), autoload_with=connection)
    for constraint in [c for c in table.constraints if isinstance(c, UniqueConstraint)]:
        table.constraints.remove(constraint)
    for index in list(table.indexes):
        op.drop_index(index.name, table_name="storage_bins")
        table.indexes.remove(index)
    if unique_rows:
        table.append_constraint(UniqueConstraint("side", "shelf_idx", "cell_idx", name="uq_storage_bins_home_cell"))

    with op.batch_alter_table("storage_bins", copy_from=table, recreate="always"):
        pass

    op.create_index("ix_storage_bins_status", "storage_bins", ["status"])
    op.create_index("ix_storage_bins_barcode", "storage_bins", ["barcode"], unique=unique_rows)
    if unique_rows:
        return
    active = {"sqlite_where": text("active = 1"), "postgresql_where": text("active")}
    op.create_index(STORAGE_BINS_ACTIVE_BARCODE, "storage_bins", ["barcode"], unique=True, **active)
    op.create_index(STORAGE_BINS_ACTIVE_HOME, "storage_bins", ["side", "shelf_idx", "cell_idx"], unique=True, **active)
