import io
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

import pymupdf
import app
from torremolinos.db import connect, init_db
from torremolinos.expense_reports import expense_matrix, expense_pdf, expense_xlsx


class ExpenseMatrixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "egresos.sqlite3"
        init_db(path)
        self.conn = connect(path)
        self.addCleanup(self.conn.close)

    def concept(self, name, direction="EGRESO"):
        row = self.conn.execute("SELECT id FROM concepts WHERE name = ?", (name,)).fetchone()
        return row["id"] if row else self.conn.execute(
            "INSERT INTO concepts (name, direction) VALUES (?, ?)", (name, direction)).lastrowid

    def move(self, concept, cents, when, direction="EGRESO", employee=None, deleted=0):
        self.conn.execute(
            """INSERT INTO movements (movement_date, direction, concept_id, employee_id, amount_cents, is_deleted)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (when, direction, self.concept(concept, direction), employee, cents, deleted))

    def test_groups_months_and_difference(self):
        employee = self.conn.execute("SELECT id, name FROM employees ORDER BY id LIMIT 1").fetchone()
        self.move("Salario quincenal", 212614, "2026-11-15", employee=employee["id"])
        self.move("Salario quincenal", 212614, "2026-11-30", employee=employee["id"])
        # Segunda quincena de octubre pagada el 2 de noviembre: cuenta en octubre.
        self.conn.execute(
            """INSERT INTO movements (movement_date, direction, concept_id, employee_id, amount_cents, period_month, period_year)
               VALUES ('2026-11-02', 'EGRESO', ?, ?, 212614, 10, 2026)""",
            (self.concept("Salario quincenal"), employee["id"]))
        self.move("Aguinaldo", 400228, "2026-12-15", employee=employee["id"])
        self.move("Electricidad", 11000, "2026-11-30")
        self.move("Electricidad", 99999, "2026-11-30", deleted=1)
        self.move("Electricidad", 50000, "2025-11-30")
        self.move("Cuota ordinaria residencial", 500000, "2026-11-10", direction="INGRESO")
        matrix = expense_matrix(self.conn, 2026)
        groups = {group["key"]: group for group in matrix["groups"]}
        salary = groups["salarios"]["rows"][0]
        self.assertEqual(salary["label"], f"Salario - {employee['name']}")
        self.assertEqual(salary["months"][10], 425228)
        self.assertEqual(salary["months"][9], 212614)
        self.assertEqual(groups["prestaciones"]["rows"][0]["months"][11], 400228)
        self.assertEqual(groups["varios"]["total"], 11000)
        self.assertEqual(matrix["expenses"][10], 436228)
        self.assertEqual(matrix["difference"][10], 500000 - 436228)
        self.assertEqual(matrix["difference"][11], -400228)
        page = app.render_expense_matrix(self.conn, {}, matrix)
        self.assertIn("Egresos por mes", page)
        self.assertIn("4,252.28", page)
        with ZipFile(io.BytesIO(expense_xlsx(matrix))) as archive:
            self.assertIn("Total egresos", archive.read("xl/worksheets/sheet1.xml").decode())
        with pymupdf.open(stream=expense_pdf(matrix), filetype="pdf") as pdf:
            self.assertIn("Ingresos - egresos", "".join(p.get_text() for p in pdf))


if __name__ == "__main__":
    unittest.main()
