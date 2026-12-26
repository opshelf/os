import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy.exc import IntegrityError

from openshelf_os_server import main
from openshelf_os_server.core.migrations import (
	STORAGE_BINS_ACTIVE_BARCODE,
	STORAGE_BINS_ACTIVE_HOME,
	rebuild_storage_bins,
)
from openshelf_os_server.database.base import Base

VERSIONS = Path(__file__).parents[1] / "src/openshelf_os_server/alembic/versions"
BIN = "INSERT INTO storage_bins VALUES ({id}, '{barcode}', 'front_module', 0, 0, '{{}}', 4, 'at_home', NULL, {active}, '2026-01-01', '2026-01-01')"


def _load(name: str):
	spec = importlib.util.spec_from_file_location(name, next(VERSIONS.glob(f"{name}*.py")))
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	return module


def test_removed_bin_frees_its_barcode_and_cell_and_contents_survive() -> None:
	engine = sa.create_engine("sqlite://")
	with engine.begin() as connection:
		operations = Operations(MigrationContext.configure(connection))
		original = _load("c0d1e2f3a4b5")
		original.op = operations
		original.upgrade()
		connection.exec_driver_sql(BIN.format(id=1, barcode="BIN-1", active=1))
		connection.exec_driver_sql("INSERT INTO storage_bin_items VALUES (1, 1, 7, '2026-01-01')")
		with pytest.raises(IntegrityError):
			connection.exec_driver_sql(BIN.format(id=2, barcode="BIN-2", active=0))

		migration = _load("6e7f8a9b0c1d")
		migration.op = operations
		migration.upgrade()

		assert connection.exec_driver_sql("SELECT barcode, active FROM storage_bins").all() == [("BIN-1", 1)]
		assert connection.exec_driver_sql("SELECT bin_id, item_id FROM storage_bin_items").all() == [(1, 7)]
		with pytest.raises(IntegrityError):
			connection.exec_driver_sql(BIN.format(id=2, barcode="BIN-1", active=1))
		connection.exec_driver_sql("UPDATE storage_bins SET active = 0 WHERE id = 1")
		connection.exec_driver_sql(BIN.format(id=2, barcode="BIN-1", active=1))
		connection.exec_driver_sql("INSERT INTO storage_cell_states (side, shelf_idx, cell_idx, updated_at) VALUES ('front_module', 0, 0, '2026-01-01')")

		migration.upgrade()
		assert connection.exec_driver_sql("SELECT COUNT(*) FROM storage_bins").scalar() == 2


def test_interrupted_upgrade_is_replayed_and_keeps_the_bins() -> None:
	engine = sa.create_engine("sqlite://")
	with engine.begin() as connection:
		operations = Operations(MigrationContext.configure(connection))
		original = _load("c0d1e2f3a4b5")
		original.op = operations
		original.upgrade()
		connection.exec_driver_sql(BIN.format(id=1, barcode="BIN-1", active=1))
		connection.exec_driver_sql("INSERT INTO storage_bin_items VALUES (1, 1, 7, '2026-01-01')")
		# What a run stopped inside the rebuild leaves: indexes gone, temp copy there, no new tables.
		for index in sa.inspect(connection).get_indexes("storage_bins"):
			connection.exec_driver_sql(f"DROP INDEX {index['name']}")
		connection.exec_driver_sql("CREATE TABLE _alembic_tmp_storage_bins (id INTEGER PRIMARY KEY)")

		migration = _load("6e7f8a9b0c1d")
		migration.op = operations
		migration.upgrade()

		inspector = sa.inspect(connection)
		assert connection.exec_driver_sql("SELECT barcode, active FROM storage_bins").all() == [("BIN-1", 1)]
		assert connection.exec_driver_sql("SELECT bin_id, item_id FROM storage_bin_items").all() == [(1, 7)]
		assert {index["name"] for index in inspector.get_indexes("storage_bins") if index["unique"]} == {
			STORAGE_BINS_ACTIVE_BARCODE,
			STORAGE_BINS_ACTIVE_HOME,
		}
		assert not inspector.get_unique_constraints("storage_bins")
		assert inspector.has_table("storage_cell_states") and inspector.has_table("storage_cell_conversions")
		assert not inspector.has_table("_alembic_tmp_storage_bins")
		connection.exec_driver_sql("UPDATE storage_bins SET active = 0 WHERE id = 1")
		connection.exec_driver_sql(BIN.format(id=2, barcode="BIN-1", active=1))


def _bin(*, id: int, barcode: str, active: int) -> str:
	return (
		"INSERT INTO storage_bins (id, barcode, side, shelf_idx, cell_idx, inner_dimensions, max_items, status, active, created_at, updated_at) "
		f"VALUES ({id}, '{barcode}', 'front_module', 0, 0, '{{}}', 4, 'at_home', {active}, '2026-01-01', '2026-01-01')"
	)


def test_failed_rebuild_is_repaired_at_startup_and_keeps_the_bins(tmp_path, monkeypatch) -> None:
	# A rebuild that failed once: create_all added the new tables, the old constraint stayed, and
	# the name comparison stamps the database at head.
	url = f"sqlite:///{tmp_path / 'field.db'}"
	engine = sa.create_engine(url)
	Base.metadata.create_all(engine)
	with engine.begin() as connection:
		rebuild_storage_bins(connection, unique_rows=True)
		connection.exec_driver_sql(_bin(id=1, barcode="BIN-1", active=1))
		connection.exec_driver_sql("INSERT INTO storage_bin_items (id, bin_id, item_id, created_at) VALUES (1, 1, 7, '2026-01-01')")
	monkeypatch.setattr(main, "get_database_url", lambda: url)

	for _ in range(2):  # the second start finds it repaired and changes nothing
		main._run_migrations()

		with engine.connect() as connection:
			assert connection.exec_driver_sql("SELECT barcode, active FROM storage_bins").all() == [("BIN-1", 1)]
			assert connection.exec_driver_sql("SELECT bin_id, item_id FROM storage_bin_items").all() == [(1, 7)]
			inspector = sa.inspect(connection)
			assert not inspector.get_unique_constraints("storage_bins")
			assert {index["name"] for index in inspector.get_indexes("storage_bins") if index["unique"]} == {
				STORAGE_BINS_ACTIVE_BARCODE,
				STORAGE_BINS_ACTIVE_HOME,
			}

	with engine.begin() as connection:
		connection.exec_driver_sql("UPDATE storage_bins SET active = 0 WHERE id = 1")
		connection.exec_driver_sql(_bin(id=2, barcode="BIN-1", active=1))
