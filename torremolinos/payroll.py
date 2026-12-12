"""Configuracion del salario de los empleados y montos derivados.

Un solo lugar define el sueldo base, la bonificacion incentivo (Decreto 37-2001),
la cantidad de empleados y de casas aportantes. A partir de ahi se calculan:

- salario quincenal (50% del sueldo base + 50% de la bonificacion)
- Aguinaldo y Bono 14 por empleado (un sueldo base; la bonificacion no aplica)
- Vacaciones por empleado (50% del sueldo base)
- aporte por casa de cada concepto = monto por empleado x empleados / casas

Al guardar, los montos se escriben como vigencias (concept_rates) de los conceptos
relacionados, para que el resto del sistema los use sin cambios.
"""

from __future__ import annotations

from datetime import date

DEFAULT_BASE_SALARY_CENTS = 400228
DEFAULT_LEGAL_BONUS_CENTS = 25000
DEFAULT_EMPLOYEE_COUNT = 2
DEFAULT_CONTRIBUTING_HOUSES = 15


def get_payroll_settings(conn):
    row = conn.execute("SELECT * FROM payroll_settings WHERE id = 1").fetchone()
    if row:
        return row
    conn.execute(
        """
        INSERT INTO payroll_settings (
            id, base_salary_cents, legal_bonus_cents, employee_count,
            contributing_houses, valid_from
        )
        VALUES (1, ?, ?, ?, ?, ?)
        """,
        (
            DEFAULT_BASE_SALARY_CENTS,
            DEFAULT_LEGAL_BONUS_CENTS,
            DEFAULT_EMPLOYEE_COUNT,
            DEFAULT_CONTRIBUTING_HOUSES,
            date.today().isoformat(),
        ),
    )
    return conn.execute("SELECT * FROM payroll_settings WHERE id = 1").fetchone()


def _share(amount_cents: int, employees: int, houses: int) -> int:
    houses = max(1, houses)
    return int((amount_cents * employees * 2 + houses) // (houses * 2))


def payroll_breakdown(settings) -> dict:
    base = int(settings["base_salary_cents"])
    bonus = int(settings["legal_bonus_cents"])
    employees = int(settings["employee_count"])
    houses = int(settings["contributing_houses"])
    fortnight_base = base // 2
    fortnight_bonus = bonus // 2
    vacation = base // 2
    return {
        "base": base,
        "bonus": bonus,
        "monthly": base + bonus,
        "employees": employees,
        "houses": houses,
        "fortnight_base": fortnight_base,
        "fortnight_bonus": fortnight_bonus,
        "fortnight": fortnight_base + fortnight_bonus,
        "aguinaldo": base,
        "bono14": base,
        "vacaciones": vacation,
        "share_aguinaldo": _share(base, employees, houses),
        "share_bono14": _share(base, employees, houses),
        "share_vacaciones": _share(vacation, employees, houses),
        "annual_salaries": (base + bonus) * 12 * employees,
        "annual_benefits": (base * 2 + vacation) * employees,
    }


def payroll_rate_targets(breakdown: dict) -> list[tuple[str, str, int]]:
    """(nombre del concepto, direccion, monto) que deben quedar como vigencia."""
    return [
        ("Salario quincenal", "EGRESO", breakdown["fortnight"]),
        ("Aguinaldo", "EGRESO", breakdown["aguinaldo"]),
        ("Bono 14", "EGRESO", breakdown["bono14"]),
        ("Vacaciones", "EGRESO", breakdown["vacaciones"]),
        ("Aporte aguinaldo", "INGRESO", breakdown["share_aguinaldo"]),
        ("Aporte Bono 14", "INGRESO", breakdown["share_bono14"]),
        ("Aporte vacaciones", "INGRESO", breakdown["share_vacaciones"]),
    ]


def sync_payroll_rates(conn, valid_from: str, user: str = "ADM") -> list[str]:
    """Crea/actualiza las vigencias de los conceptos de planilla; devuelve los afectados."""
    breakdown = payroll_breakdown(get_payroll_settings(conn))
    note = "Calculado desde la configuracion de salario."
    updated = []
    for name, direction, amount in payroll_rate_targets(breakdown):
        concept = conn.execute(
            """
            SELECT id FROM concepts
            WHERE lower(name) = lower(?) AND direction = ? AND is_deleted = 0
            """,
            (name, direction),
        ).fetchone()
        if not concept:
            continue
        concept_id = concept["id"]
        current = conn.execute(
            """
            SELECT * FROM concept_rates
            WHERE concept_id = ? AND employee_id IS NULL AND is_deleted = 0
              AND active = 1 AND valid_from <= ?
              AND (valid_to IS NULL OR valid_to >= ?)
            ORDER BY valid_from DESC LIMIT 1
            """,
            (concept_id, valid_from, valid_from),
        ).fetchone()
        if current and current["amount_cents"] == amount:
            continue
        if current and current["valid_from"] == valid_from:
            conn.execute(
                """
                UPDATE concept_rates
                SET amount_cents = ?, notes = ?, updated_at = CURRENT_TIMESTAMP, updated_by = ?
                WHERE id = ?
                """,
                (amount, note, user, current["id"]),
            )
        else:
            conn.execute(
                """
                UPDATE concept_rates
                SET valid_to = date(?, '-1 day'), updated_at = CURRENT_TIMESTAMP, updated_by = ?
                WHERE concept_id = ? AND employee_id IS NULL AND valid_to IS NULL
                  AND valid_from < ? AND is_deleted = 0
                """,
                (valid_from, user, concept_id, valid_from),
            )
            conn.execute(
                """
                INSERT INTO concept_rates (
                    concept_id, amount_cents, valid_from, notes,
                    updated_at, created_by, updated_by
                )
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, ?, ?)
                """,
                (concept_id, amount, valid_from, note, user, user),
            )
        updated.append(name)
    return updated


def salary_split(settings, amount_cents: int) -> tuple[int, int]:
    """Separa un pago de salario en (sueldo base, bonificacion) proporcionalmente."""
    breakdown = payroll_breakdown(settings)
    monthly = breakdown["monthly"]
    if amount_cents == breakdown["fortnight"]:
        return breakdown["fortnight_base"], breakdown["fortnight_bonus"]
    if not monthly:
        return amount_cents, 0
    bonus = int(round(breakdown["bonus"] * amount_cents / monthly))
    return amount_cents - bonus, bonus
