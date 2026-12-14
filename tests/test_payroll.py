import tempfile
import unittest
from pathlib import Path

import app
from torremolinos.db import connect, init_db
from torremolinos.payroll import get_payroll_settings, payroll_breakdown, sync_payroll_rates


class PayrollTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "salario.sqlite3"
        init_db(self.database)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def _concept_id(self, conn, name, direction):
        row = conn.execute("SELECT id FROM concepts WHERE name = ?", (name,)).fetchone()
        if row:
            return row["id"]
        return conn.execute(
            "INSERT INTO concepts (name, direction, frequency, requires_receipt) VALUES (?, ?, 'EVENTUAL', 1)",
            (name, direction),
        ).lastrowid

    def test_breakdown_uses_base_salary_for_benefits(self):
        with connect(self.database) as conn:
            calc = payroll_breakdown(get_payroll_settings(conn))
        self.assertEqual(calc["monthly"], 425228)
        self.assertEqual(calc["fortnight"], 212614)
        self.assertEqual((calc["fortnight_base"], calc["fortnight_bonus"]), (200114, 12500))
        self.assertEqual(calc["share_aguinaldo"], 53364)
        self.assertEqual(calc["share_bono14"], 53364)
        self.assertEqual(calc["share_vacaciones"], 26682)

    def test_sync_rates_closes_previous_and_applies_changes(self):
        with connect(self.database) as conn:
            aporte = self._concept_id(conn, "Aporte aguinaldo", "INGRESO")
            get_payroll_settings(conn)
            sync_payroll_rates(conn, "2026-01-01")
            conn.execute("UPDATE payroll_settings SET base_salary_cents = 450000 WHERE id = 1")
            sync_payroll_rates(conn, "2027-01-01")
            old = app.current_rate(conn, aporte, None, "2026-12-15")
            new = app.current_rate(conn, aporte, None, "2027-02-01")
            salary = conn.execute("SELECT id FROM concepts WHERE name = 'Salario quincenal'").fetchone()["id"]
            fortnight = app.current_rate(conn, salary, None, "2027-02-01")
        self.assertEqual(old["amount_cents"], 53364)
        self.assertEqual(old["valid_to"], "2026-12-31")
        self.assertEqual(new["amount_cents"], 60000)
        self.assertEqual(fortnight["amount_cents"], 237500)

    def test_salary_receipt_uses_employee_legend(self):
        with connect(self.database) as conn:
            concept = self._concept_id(conn, "Salario quincenal", "EGRESO")
            employee = conn.execute("SELECT id FROM employees LIMIT 1").fetchone()["id"]
            movement = conn.execute(
                """INSERT INTO movements (movement_date, direction, concept_id, employee_id,
                       amount_cents, period_month, period_year, receipt_text)
                   VALUES ('2026-12-15', 'EGRESO', ?, ?, 212614, 12, 2026, 'otro texto')""",
                (concept, employee),
            ).lastrowid
            receipt = app.create_receipt(conn, int(movement))
            text = conn.execute("SELECT concept_text FROM receipts WHERE id = ?", (receipt,)).fetchone()[0]
        self.assertEqual(text, "Aporte vecinos Torremolinos - vigilancia y guardianía diciembre 2026")

    def test_salary_description_keeps_internal_breakdown(self):
        with connect(self.database) as conn:
            concept = conn.execute("SELECT * FROM concepts WHERE name = 'Salario quincenal'").fetchone()
            text = app.internal_movement_description(
                conn, concept, {"description": ""}, "2026-12-15", 12, 2026, 212614,
            )
        self.assertIn("primera quincena de diciembre 2026", text)
        self.assertIn("Sueldo base Q 2,001.14", text.replace("Q2", "Q 2"))
        self.assertIn("Decreto 37-2001", text)

    def test_annual_benefit_receipt_period_and_filename(self):
        receipt = {
            "direction": "EGRESO", "concept_name": "Bono 14", "issued_date": "2026-06-15",
            "period_year": 2026, "period_month": 6, "receipt_month": 6,
            "receiver_name": "Edwin López", "covered_months": None,
        }
        class Row(dict):
            pass
        row = Row(receipt)
        self.assertEqual(app.receipt_period_text(row), "Bono 14: de julio 2025 a junio 2026")
        self.assertEqual(app.receipt_pdf_filename(row), "pagado_junio2026_EdwinLópez.pdf")
        row["concept_name"] = "Aguinaldo"
        self.assertEqual(app.receipt_period_text(row), "Aguinaldo: de diciembre 2025 a noviembre 2026")

    def test_ordinary_quota_uses_house_amount(self):
        with connect(self.database) as conn:
            house = conn.execute("SELECT id FROM properties WHERE house_number = 10").fetchone()["id"]
            conn.execute("UPDATE properties SET monthly_quota_cents = 118000 WHERE id = ?", (house,))
            concept = conn.execute(
                "SELECT * FROM concepts WHERE name = 'Cuota ordinaria residencial'"
            ).fetchone()
            other = conn.execute("SELECT * FROM concepts WHERE name = 'Agua'").fetchone()
            self.assertEqual(app.property_quota_cents(conn, concept, house), 118000)
            self.assertIsNone(app.property_quota_cents(conn, other, house))
            self.assertIsNone(app.property_quota_cents(conn, concept, None))


if __name__ == "__main__":
    unittest.main()
