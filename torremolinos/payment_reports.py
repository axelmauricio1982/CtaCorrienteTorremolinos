"""Estado mensual de cuotas: separado de las fechas de caja y de los saldos."""
from datetime import date
from io import BytesIO
from zipfile import ZipFile, ZIP_DEFLATED
from xml.sax.saxutils import escape
import unicodedata

CONTRIBUTIONS = (('vacaciones', 'Vacaciones'), ('bono14', 'Bono 14'), ('aguinaldo', 'Aguinaldo'))

# Casas con cuota integrada: el recargo mensual sobre la cuota ordinaria cubre
# Vacaciones, Bono 14 y Aguinaldo. En 2026 (Q711.67 = Q610 + Q101.67) se cubrian
# Q244 / Q488 / Q488; desde 2027 se usan los aportes vigentes (pantalla Salario).
# Un aporte integrado se marca cubierto cuando la casa tiene pagadas todas sus
# cuotas del año hasta el mes en que se paga al personal (marzo, junio, diciembre).
INTEGRATED_AMOUNTS = {'vacaciones': 24400, 'bono14': 48800, 'aguinaldo': 48800}
INTEGRATED_AMOUNTS_BY_YEAR = {2026: INTEGRATED_AMOUNTS}
INTEGRATED_DUE_MONTHS = {'vacaciones': 3, 'bono14': 6, 'aguinaldo': 12}
# Mes en que se cobra a los vecinos cuando difiere del pago al personal.
# 2026: el complemento de Vacaciones (Q133) se cobro en diciembre.
CONTRIBUTION_DUE_OVERRIDES = {2026: {'vacaciones': 12}}


def expected_contributions(conn, year):
    """Aporte por casa vigente para cada rubro en su mes de pago."""
    result = {key: 0 for key in INTEGRATED_DUE_MONTHS}
    for concept in conn.execute(
        "SELECT id, name FROM concepts WHERE direction='INGRESO' AND is_deleted=0"
    ).fetchall():
        key = contribution_key(concept['name'])
        if not key or result[key]:
            continue
        as_of = f'{year:04d}-{INTEGRATED_DUE_MONTHS[key]:02d}-15'
        rate = conn.execute(
            """SELECT amount_cents FROM concept_rates
               WHERE concept_id=? AND employee_id IS NULL AND active=1 AND is_deleted=0
                 AND valid_from<=? AND (valid_to IS NULL OR valid_to>=?)
               ORDER BY valid_from DESC LIMIT 1""",
            (concept['id'], as_of, as_of),
        ).fetchone()
        result[key] = rate['amount_cents'] if rate else 0
    return result


def integrated_amounts(conn, year):
    return dict(INTEGRATED_AMOUNTS_BY_YEAR.get(year) or expected_contributions(conn, year))


def integrated_covered(cells, due_month):
    """Cubierto si todas las cuotas del año hasta el mes de pago estan pagadas."""
    relevant = cells[:due_month]
    return (relevant[-1]['status'] in ('paid', 'outside')
            and all(cell['status'] in ('paid', 'outside') for cell in relevant))


def contribution_key(concept_name):
    """Clasifica un concepto de ingreso como aporte de vacaciones, Bono 14 o aguinaldo."""
    text = unicodedata.normalize('NFKD', str(concept_name or '')).encode('ascii', 'ignore').decode().casefold()
    if 'vacacion' in text:
        return 'vacaciones'
    if 'bono 14' in text or 'bono14' in text:
        return 'bono14'
    if 'aguinaldo' in text:
        return 'aguinaldo'
    return None


def contribution_balance(conn, year, cutoff):
    """Aportes de vecinos (INGRESO, suman) frente a pagos a empleados (EGRESO, restan).

    Un mismo rubro anual (Vacaciones, Bono 14, Aguinaldo) puede aparecer como
    ingreso, cuando los residentes aportan, y como egreso, cuando se paga al
    personal. La diferencia indica cuanto falta por reunir o cuanto sobra.
    """
    totals = {key: {'key': key, 'label': label, 'income': 0, 'expense': 0} for key, label in CONTRIBUTIONS}
    for item in conn.execute('''
        SELECT c.name AS concept_name, m.direction, m.amount_cents
        FROM movements m JOIN concepts c ON c.id=m.concept_id
        WHERE m.active=1 AND m.is_deleted=0 AND m.movement_date<=?
          AND COALESCE(m.period_year, CAST(substr(m.movement_date,1,4) AS INTEGER))=?
    ''', (cutoff, year)).fetchall():
        key = contribution_key(item['concept_name'])
        if key:
            side = 'income' if item['direction'] == 'INGRESO' else 'expense'
            totals[key][side] += item['amount_cents']
    for row in payment_matrix(conn, year, cutoff)['rows']:
        for key, cents in row['integrated'].items():
            if cents:
                totals[key]['income'] += cents
                totals[key]['integrated'] = totals[key].get('integrated', 0) + cents
    for item in totals.values():
        item.setdefault('integrated', 0)
        item['balance'] = item['income'] - item['expense']
    return list(totals.values())


def format_quetzales(cents):
    return f'Q {cents / 100:,.2f}' if cents else '—'


MONTH_NAMES = ('Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio', 'Julio', 'Agosto', 'Septiembre', 'Octubre', 'Noviembre', 'Diciembre')


def _is_quota(name):
    return str(name or '') == 'Cuota ordinaria residencial'


def _is_parking(name):
    return 'parqueo' in unicodedata.normalize('NFKD', str(name or '')).encode('ascii', 'ignore').decode().casefold()


def _month_cells(year, cutoff_period, start_period, paid, expected):
    cells = []
    for month in range(1, 13):
        period = f'{year:04d}-{month:02d}'
        matches = paid.get(period, [])
        status = ('paid' if matches else 'outside' if period < start_period
                  else 'future' if period > cutoff_period else 'pending')
        amount = sum(item['share'] for item in matches)
        cells.append({'month': month, 'period': period, 'status': status, 'payments': matches,
                      'amount': amount, 'expected': 0 if status == 'outside' else expected})
    return cells


def payment_matrix(conn, year, cutoff, property_id=None):
    if not 2000 <= year <= 2100:
        raise ValueError('El año debe estar entre 2000 y 2100.')
    cutoff_date = date.fromisoformat(cutoff)
    cutoff_period = cutoff_date.strftime('%Y-%m')
    start = conn.execute('SELECT start_period FROM payment_tracking_settings WHERE id=1').fetchone()['start_period']
    properties = conn.execute('''
        SELECT p.id, p.house_number, p.owner_name, p.integrated_quota, p.monthly_quota_cents,
               COALESCE(b.start_period, ?) AS start_period, b.notes
        FROM properties p LEFT JOIN property_payment_baselines b ON b.property_id=p.id
        WHERE p.active=1 AND p.is_deleted=0 AND (? IS NULL OR p.id=?)
        ORDER BY p.house_number
    ''', (start, property_id, property_id)).fetchall()
    payments = conn.execute('''
        SELECT m.id, m.property_id, m.movement_date, m.amount_cents, r.receipt_no, c.name AS concept_name,
               COALESCE(mp.year, m.period_year, CAST(substr(m.movement_date,1,4) AS INTEGER)) AS year,
               COALESCE(mp.month, r.receipt_month, m.period_month) AS month
        FROM movements m JOIN concepts c ON c.id=m.concept_id
        LEFT JOIN receipts r ON r.movement_id=m.id AND r.is_deleted=0 AND r.active=1
        LEFT JOIN movement_periods mp ON mp.movement_id=m.id
        WHERE m.active=1 AND m.is_deleted=0 AND m.direction='INGRESO'
          AND m.amount_cents>0 AND m.movement_date<=? AND m.property_id IS NOT NULL
        ORDER BY m.id, year, month
    ''', (cutoff,)).fetchall()
    contributions = {}
    for item in conn.execute('''
        SELECT m.property_id, c.name AS concept_name, m.amount_cents
        FROM movements m JOIN concepts c ON c.id=m.concept_id
        WHERE m.active=1 AND m.is_deleted=0 AND m.direction='INGRESO'
          AND m.property_id IS NOT NULL AND m.movement_date<=?
          AND COALESCE(m.period_year, CAST(substr(m.movement_date,1,4) AS INTEGER))=?
    ''', (cutoff, year)).fetchall():
        key = contribution_key(item['concept_name'])
        if key:
            totals = contributions.setdefault(item['property_id'], {})
            totals[key] = totals.get(key, 0) + item['amount_cents']
    # Un pago de varios meses se reparte en partes iguales entre sus meses.
    periods_per_movement = {}
    for payment in payments:
        periods_per_movement.setdefault(payment['id'], []).append(payment)
    paid = {'quota': {}, 'parking': {}}
    parking_start = {}
    parking_amount = {}
    unassigned = set()
    for movement_id, items in periods_per_movement.items():
        first = items[0]
        kind = 'quota' if _is_quota(first['concept_name']) else 'parking' if _is_parking(first['concept_name']) else None
        if kind is None or (property_id is not None and first['property_id'] != property_id):
            continue
        if first['month'] is None:
            if kind == 'quota':
                unassigned.add(movement_id)
            continue
        share, rest = divmod(first['amount_cents'], len(items))
        for index, payment in enumerate(items):
            period = f"{payment['year']:04d}-{payment['month']:02d}"
            entry = {**dict(payment), 'share': share + (rest if index == 0 else 0)}
            paid[kind].setdefault((payment['property_id'], period), []).append(entry)
            if kind == 'parking':
                house = payment['property_id']
                parking_start[house] = min(parking_start.get(house, period), period)
                parking_amount[house] = share
    rows = []
    expected_aportes = expected_contributions(conn, year)
    integrated_values = integrated_amounts(conn, year)
    for prop in properties:
        by_period = {period: items for (house, period), items in paid['quota'].items() if house == prop['id']}
        cells = _month_cells(year, cutoff_period, prop['start_period'], by_period, prop['monthly_quota_cents'])
        pending = []
        yy, mm = map(int, prop['start_period'].split('-'))
        while f'{yy:04d}-{mm:02d}' <= cutoff_period:
            period = f'{yy:04d}-{mm:02d}'
            if (prop['id'], period) not in paid['quota']:
                pending.append(period)
            yy, mm = (yy + 1, 1) if mm == 12 else (yy, mm + 1)
        totals = contributions.get(prop['id'], {})
        contribution_status = {}
        integrated = {}
        for key, _ in CONTRIBUTIONS:
            due_month = INTEGRATED_DUE_MONTHS[key]
            due_passed = (year, due_month) <= (cutoff_date.year, cutoff_date.month)
            if prop['integrated_quota']:
                covered = due_passed and integrated_covered(cells, due_month)
                integrated[key] = integrated_values[key] if covered else 0
                contribution_status[key] = 'paid' if covered else 'pending' if due_passed else 'future'
            else:
                integrated[key] = 0
                direct = totals.get(key, 0)
                target = expected_aportes[key]
                collect_month = CONTRIBUTION_DUE_OVERRIDES.get(year, {}).get(key, due_month)
                collect_period = f'{year:04d}-{collect_month:02d}'
                due_passed = (year, collect_month) <= (cutoff_date.year, cutoff_date.month)
                contribution_status[key] = ('paid' if direct and direct >= target else 'partial' if direct
                                            else 'outside' if collect_period < prop['start_period']
                                            else 'pending' if due_passed else 'future')
        contribution_values = {key: totals.get(key, 0) for key, _ in CONTRIBUTIONS}
        expected_contrib = {key: (0 if prop['integrated_quota'] or contribution_status[key] == 'outside'
                                  else expected_aportes[key]) for key, _ in CONTRIBUTIONS}
        row = {**dict(prop), 'kind': 'house', 'cells': cells, 'pending': pending,
               'contributions': contribution_values, 'integrated': integrated,
               'contribution_status': contribution_status, 'expected_contributions': expected_contrib,
               'year_pending': sum(cell['status'] == 'pending' for cell in cells)}
        row['total_paid'] = sum(cell['amount'] for cell in cells) + sum(contribution_values.values())
        row['total_expected'] = sum(cell['expected'] for cell in cells) + sum(expected_contrib.values())
        rows.append(row)
        if prop['id'] in parking_start:
            by_period = {period: items for (house, period), items in paid['parking'].items() if house == prop['id']}
            parking_cells = _month_cells(year, cutoff_period, max(prop['start_period'], parking_start[prop['id']]),
                                         by_period, parking_amount[prop['id']])
            rows.append({'kind': 'parking', 'id': prop['id'], 'house_number': prop['house_number'],
                         'owner_name': 'Parqueo', 'cells': parking_cells,
                         'contributions': {key: 0 for key, _ in CONTRIBUTIONS},
                         'integrated': {key: 0 for key, _ in CONTRIBUTIONS},
                         'contribution_status': {key: 'none' for key, _ in CONTRIBUTIONS},
                         'expected_contributions': {key: 0 for key, _ in CONTRIBUTIONS},
                         'pending': [], 'year_pending': sum(cell['status'] == 'pending' for cell in parking_cells),
                         'notes': '', 'integrated_quota': 0,
                         'total_paid': sum(cell['amount'] for cell in parking_cells),
                         'total_expected': sum(cell['expected'] for cell in parking_cells)})
    house_rows = [row for row in rows if row['kind'] == 'house']
    totals_row = {
        'months': [sum(row['cells'][i]['amount'] for row in rows) for i in range(12)],
        'months_expected': [sum(row['cells'][i]['expected'] for row in rows) for i in range(12)],
        'contributions': {key: sum(row['contributions'][key] + row['integrated'][key] for row in rows) for key, _ in CONTRIBUTIONS},
        'contributions_expected': {key: sum(row['expected_contributions'][key] for row in rows) for key, _ in CONTRIBUTIONS},
        'paid': sum(row['total_paid'] + sum(row['integrated'].values()) for row in rows),
        'expected': sum(row['total_expected'] for row in rows),
    }
    return {'year': year, 'cutoff': cutoff, 'start': start, 'rows': rows, 'house_rows': house_rows,
            'totals': totals_row, 'unassigned': len(unassigned)}


STATUS_LABELS = {'paid': 'Pagado', 'pending': 'Pendiente', 'future': 'Por vencer', 'outside': 'Sin historial'}


def contribution_cell_text(row, key, empty='—'):
    """Texto de la columna de aporte: pagos directos, lo cubierto en la cuota o lo esperado."""
    direct = row['contributions'][key]
    integrated = row.get('integrated', {}).get(key, 0)
    status = row.get('contribution_status', {}).get(key)
    expected = row.get('expected_contributions', {}).get(key, 0)
    if integrated:
        return f"{format_quetzales(direct + integrated)} (en cuota)"
    if row.get('integrated_quota'):
        return 'Pendiente (en cuota)' if status == 'pending' else 'En cuota'
    if direct:
        return format_quetzales(direct) + (' (parcial)' if status == 'partial' else '')
    if status in ('pending', 'future') and expected:
        return f"{'Pendiente' if status == 'pending' else 'Por vencer'} {format_quetzales(expected)}"
    return empty


def month_cell_text(cell):
    """Monto pagado del mes; si no hay pago, el estado y la cuota esperada."""
    if cell['status'] == 'paid':
        return format_quetzales(cell['amount'])
    if cell['status'] == 'outside':
        return '—'
    label = 'Pendiente' if cell['status'] == 'pending' else 'Por vencer'
    return f"{label} {format_quetzales(cell['expected'])}" if cell['expected'] else label


def row_label(row):
    return 'Parqueo' if row['kind'] == 'parking' else f"Casa {row['house_number']}"


def matrix_export_rows(matrix):
    rows = [['Casa', 'Propietario', *MONTH_NAMES, *[label for _, label in CONTRIBUTIONS],
             'Total pagado', 'Esperado del año', 'Pendientes del año', 'Pendientes acumulados al corte']]
    for row in matrix['rows']:
        rows.append([row_label(row), row['owner_name'] if row['kind'] == 'house' else f"Casa {row['house_number']}",
                     *[month_cell_text(cell) for cell in row['cells']],
                     *[contribution_cell_text(row, key, format_quetzales(0)) for key, _ in CONTRIBUTIONS],
                     format_quetzales(row['total_paid'] + sum(row['integrated'].values())),
                     format_quetzales(row['total_expected']),
                     row['year_pending'], len(row['pending'])])
    totals = matrix['totals']
    rows.append(['Total', 'Pagado', *[format_quetzales(v) for v in totals['months']],
                 *[format_quetzales(totals['contributions'][key]) for key, _ in CONTRIBUTIONS],
                 format_quetzales(totals['paid']), '', '', ''])
    rows.append(['Total', 'Esperado', *[format_quetzales(v) for v in totals['months_expected']],
                 *[format_quetzales(totals['contributions_expected'][key]) for key, _ in CONTRIBUTIONS],
                 '', format_quetzales(totals['expected']), '', ''])
    return rows


def matrix_xlsx(matrix):
    rows = [['Cuotas por casa', matrix['year']], ['Fecha de corte', matrix['cutoff']],
            ['Inicio de registro', matrix['start']],
            ['Montos pagados por mes cubierto; si no hay pago se indica el estado y la cuota esperada de la casa.'],
            *matrix_export_rows(matrix)]
    for row in matrix['rows']:
        if row['notes']:
            rows.append([f"Antecedente casa {row['house_number']}", row['notes']])
    def column(number):
        result = ''
        while number:
            number, rest = divmod(number - 1, 26)
            result = chr(65 + rest) + result
        return result
    xml_rows = []
    for index, row in enumerate(rows, 1):
        cells = []
        for col, value in enumerate(row, 1):
            ref = f'{column(col)}{index}'
            if isinstance(value, int):
                cells.append(f'<c r="{ref}"><v>{value}</v></c>')
            else:
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{escape(str(value))}</t></is></c>')
        xml_rows.append(f'<row r="{index}">{"".join(cells)}</row>')
    output = BytesIO()
    with ZipFile(output, 'w', ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', '''<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>''')
        archive.writestr('_rels/.rels', '''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>''')
        archive.writestr('xl/workbook.xml', '''<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Cuotas por casa" sheetId="1" r:id="rId1"/></sheets></workbook>''')
        archive.writestr('xl/_rels/workbook.xml.rels', '''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>''')
        archive.writestr('xl/worksheets/sheet1.xml', f'''<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetViews><sheetView workbookViewId="0"><pane xSplit="2" ySplit="5" topLeftCell="C6" activePane="bottomRight" state="frozen"/></sheetView></sheetViews><cols><col min="1" max="1" width="8" customWidth="1"/><col min="2" max="2" width="35" customWidth="1"/><col min="3" max="21" width="18" customWidth="1"/></cols><sheetData>{''.join(xml_rows)}</sheetData><autoFilter ref="A5:U{5+len(matrix['rows'])}"/></worksheet>''')
    return output.getvalue()


def matrix_pdf(matrix):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A3, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    output = BytesIO()
    styles = getSampleStyleSheet()
    small = styles['BodyText'].clone('matrix-small')
    small.fontSize, small.leading = 7, 9
    table_rows = [[Paragraph(escape(str(value)), small) for value in row] for row in matrix_export_rows(matrix)]
    table = Table(table_rows, colWidths=[40, 100] + [62]*12 + [72]*3 + [62, 62, 46, 60], repeatRows=1)
    commands = [('BACKGROUND', (0,0), (-1,0), colors.HexColor('#eef3f1')), ('GRID', (0,0), (-1,-1), .3, colors.HexColor('#d9e2de')), ('VALIGN', (0,0), (-1,-1), 'TOP')]
    for index, row in enumerate(matrix['rows'], 1):
        for month, cell in enumerate(row['cells'], 2):
            color = {'paid':'#e3f3e9','pending':'#fbe4e4','future':'#f5f5f5','outside':'#f5f5f5'}[cell['status']]
            commands.append(('BACKGROUND',(month,index),(month,index),colors.HexColor(color)))
    table.setStyle(TableStyle(commands))
    story = [Paragraph(f"Cuotas por casa — {matrix['year']}", styles['Title']),
             Paragraph(f"Corte: {matrix['cutoff']}. Inicio del registro: {matrix['start']}. Pagado: cuota con pago registrado, no conciliación de importes. Los pendientes incluyen el mes del corte.", styles['BodyText']), Spacer(1,12), table]
    for row in matrix['rows']:
        if row['notes']:
            story.extend([Spacer(1,10), Paragraph(escape(f"Casa {row['house_number']}: {row['notes']}"), styles['BodyText'])])
    SimpleDocTemplate(output, pagesize=landscape(A3), leftMargin=25, rightMargin=25).build(story)
    return output.getvalue()
