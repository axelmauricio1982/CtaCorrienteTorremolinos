import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
from torremolinos.db import connect, init_db
from torremolinos.payment_reports import contribution_balance


class ContributionTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "aportes.sqlite3"
        init_db(self.database)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def _concept(self, conn, name, direction):
        row = conn.execute("SELECT id FROM concepts WHERE name = ?", (name,)).fetchone()
        if row:
            return row["id"]
        return conn.execute(
            "INSERT INTO concepts (name, direction, frequency, requires_receipt) VALUES (?, ?, 'EVENTUAL', 1)",
            (name, direction),
        ).lastrowid

    def _movement(self, conn, concept_id, direction, cents, year=2026):
        property_id = conn.execute("SELECT id FROM properties WHERE house_number = 3").fetchone()["id"]
        return conn.execute(
            """INSERT INTO movements (movement_date, direction, concept_id, property_id,
                   amount_cents, period_year) VALUES (?, ?, ?, ?, ?, ?)""",
            (f"{year}-06-15", direction, concept_id, property_id if direction == "INGRESO" else None, cents, year),
        ).lastrowid

    def test_receipt_text_for_resident_contributions_includes_year(self):
        expected = {
            "Aporte Bono 14": "Aporte vecinos Torremolinos - Bono 14 correspondiente al año 2026",
            "Aporte aguinaldo": "Aporte vecinos Torremolinos - Aguinaldo correspondiente al año 2026",
            "Aporte vacaciones": "Aporte vecinos Torremolinos - Vacaciones correspondiente al año 2026",
        }
        with connect(self.database) as conn:
            for name, text in expected.items():
                movement_id = self._movement(conn, self._concept(conn, name, "INGRESO"), "INGRESO", 48800)
                receipt_id = app.create_receipt(conn, int(movement_id))
                stored = conn.execute("SELECT concept_text FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
                self.assertEqual(stored["concept_text"], text)

    def test_balance_adds_contributions_and_subtracts_staff_payments(self):
        with connect(self.database) as conn:
            self._movement(conn, self._concept(conn, "Aporte aguinaldo", "INGRESO"), "INGRESO", 97600)
            self._movement(conn, self._concept(conn, "Aguinaldo", "EGRESO"), "EGRESO", 60000)
            self._movement(conn, self._concept(conn, "Aguinaldo", "EGRESO"), "EGRESO", 99999, year=2025)
            balance = {item["key"]: item for item in contribution_balance(conn, 2026, "2026-12-31")}
        self.assertEqual(balance["aguinaldo"]["income"], 97600)
        self.assertEqual(balance["aguinaldo"]["expense"], 60000)
        self.assertEqual(balance["aguinaldo"]["balance"], 37600)
        self.assertEqual(balance["bono14"]["balance"], 0)

    def test_whatsapp_reuses_open_safari_tab_before_opening_new_one(self):
        with patch.object(app.sys, "platform", "darwin"), \
             patch("app.whatsapp_browser_name", return_value="Safari"), \
             patch("app.reuse_safari_whatsapp_tab", return_value=True) as reuse, \
             patch("app.subprocess.run") as run:
            app.open_url_for_whatsapp("https://web.whatsapp.com/send?phone=50200000000")
        reuse.assert_called_once()
        run.assert_not_called()

        with patch.object(app.sys, "platform", "darwin"), \
             patch("app.whatsapp_browser_name", return_value="Safari"), \
             patch("app.reuse_safari_whatsapp_tab", return_value=False), \
             patch("app.subprocess.run") as run:
            run.return_value.returncode = 0
            app.open_url_for_whatsapp("https://web.whatsapp.com/send?phone=50200000000")
        self.assertEqual(run.call_args.args[0][:3], ["/usr/bin/open", "-a", "Safari"])


if __name__ == "__main__":
    unittest.main()


class QuincenalFrequencyTests(unittest.TestCase):
    def test_legacy_database_accepts_quincenal_after_migration(self):
        import sqlite3
        from contextlib import closing
        from torremolinos import db
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "legacy.sqlite3"
            legacy_schema = db.SCHEMA.replace(db.CONCEPT_FREQUENCY_CHECK, db.LEGACY_FREQUENCY_CHECK)
            with closing(sqlite3.connect(database)) as conn:
                conn.executescript(legacy_schema)
            init_db(database)
            with connect(database) as conn:
                conn.execute(
                    "INSERT INTO concepts (name, direction, frequency) VALUES ('Planilla quincenal', 'EGRESO', 'QUINCENAL')"
                )
                self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
                count = conn.execute("SELECT COUNT(*) FROM concepts WHERE frequency='QUINCENAL' AND name='Planilla quincenal'").fetchone()[0]
                form = app.render_concept_form(conn)
        self.assertEqual(count, 1)
        self.assertIn('<option value="QUINCENAL"', form)


class IntegratedQuotaTests(unittest.TestCase):
    def test_integrated_quota_covered_only_when_quotas_paid_up_to_due_month(self):
        from torremolinos.payment_reports import payment_matrix, contribution_cell_text, matrix_xlsx
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "integrada.sqlite3"
            init_db(database)
            with connect(database) as conn:
                conn.execute("UPDATE properties SET integrated_quota = 1, monthly_quota_cents = 71167 WHERE house_number = 1")
                house = conn.execute("SELECT id FROM properties WHERE house_number = 1").fetchone()["id"]
                concept = conn.execute("SELECT id FROM concepts WHERE name = 'Cuota ordinaria residencial'").fetchone()["id"]
                june = payment_matrix(conn, 2026, "2026-06-15")
                unpaid_december = payment_matrix(conn, 2026, "2026-12-11")
                for month in (9, 10, 11, 12):
                    conn.execute(
                        """INSERT INTO movements (movement_date, direction, concept_id, property_id,
                               amount_cents, period_month, period_year)
                           VALUES ('2026-12-10', 'INGRESO', ?, ?, 71167, ?, 2026)""",
                        (concept, house, month),
                    )
                december = payment_matrix(conn, 2026, "2026-12-11")
                balance = {item["key"]: item for item in contribution_balance(conn, 2026, "2026-12-11")}
        house1 = next(row for row in june["rows"] if row["house_number"] == 1)
        # Antes del inicio del registro (septiembre 2026) no hay historial: se considera cubierto.
        self.assertEqual(contribution_cell_text(house1, "vacaciones"), "Q 244.00 (en cuota)")
        self.assertEqual(contribution_cell_text(house1, "bono14"), "Q 488.00 (en cuota)")
        self.assertEqual(contribution_cell_text(house1, "aguinaldo"), "En cuota")
        unpaid = next(row for row in unpaid_december["rows"] if row["house_number"] == 1)
        self.assertEqual(contribution_cell_text(unpaid, "aguinaldo"), "Pendiente (en cuota)")
        house1_dec = next(row for row in december["rows"] if row["house_number"] == 1)
        self.assertEqual(contribution_cell_text(house1_dec, "aguinaldo"), "Q 488.00 (en cuota)")
        self.assertEqual(house1_dec["cells"][11]["amount"], 71167)
        self.assertEqual(balance["aguinaldo"]["income"], 48800)
        self.assertTrue(matrix_xlsx(december))

    def test_parking_row_and_totals(self):
        from torremolinos.payment_reports import payment_matrix
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "parqueo.sqlite3"
            init_db(database)
            with connect(database) as conn:
                house = conn.execute("SELECT id FROM properties WHERE house_number = 10").fetchone()["id"]
                conn.execute("UPDATE properties SET monthly_quota_cents = 118000 WHERE id = ?", (house,))
                parking = conn.execute(
                    "INSERT INTO concepts (name, direction, frequency) VALUES ('Pago parqueo', 'INGRESO', 'MENSUAL')"
                ).lastrowid
                quota = conn.execute("SELECT id FROM concepts WHERE name = 'Cuota ordinaria residencial'").fetchone()["id"]
                movement = conn.execute(
                    """INSERT INTO movements (movement_date, direction, concept_id, property_id, amount_cents, period_month, period_year)
                       VALUES ('2026-10-01', 'INGRESO', ?, ?, 236000, 9, 2026)""",
                    (quota, house),
                ).lastrowid
                conn.executemany("INSERT INTO movement_periods (movement_id, year, month) VALUES (?, 2026, ?)", [(movement, 9), (movement, 10)])
                conn.execute(
                    """INSERT INTO movements (movement_date, direction, concept_id, property_id, amount_cents, period_month, period_year)
                       VALUES ('2026-10-01', 'INGRESO', ?, ?, 37500, 10, 2026)""",
                    (parking, house),
                )
                matrix = payment_matrix(conn, 2026, "2026-10-15")
                page = app.render_payment_matrix(conn, {}, matrix)
        rows = [row for row in matrix["rows"] if row["house_number"] == 10]
        self.assertEqual([row["kind"] for row in rows], ["house", "parking"])
        self.assertEqual([rows[0]["cells"][8]["amount"], rows[0]["cells"][9]["amount"]], [118000, 118000])
        self.assertEqual(rows[0]["cells"][10]["expected"], 118000)
        self.assertEqual(rows[1]["cells"][9]["amount"], 37500)
        self.assertEqual(rows[1]["cells"][8]["status"], "outside")
        self.assertEqual(matrix["totals"]["months"][9], 118000 + 37500)
        self.assertIn("Parqueo", page)
        self.assertIn("Esperado", page)
