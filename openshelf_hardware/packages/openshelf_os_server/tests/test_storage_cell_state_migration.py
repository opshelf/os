import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy.exc import IntegrityError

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
