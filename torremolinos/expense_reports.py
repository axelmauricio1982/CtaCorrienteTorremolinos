"""Matriz de egresos por mes: salarios, prestaciones y pagos varios.

Los salarios se agrupan por el mes trabajado (periodo del pago); el resto de
egresos y los ingresos, por la fecha del movimiento (salida o entrada de caja).
"""
from io import BytesIO
from zipfile import ZipFile, ZIP_DEFLATED
from xml.sax.saxutils import escape

from torremolinos.payment_reports import MONTH_NAMES, contribution_key, format_quetzales

GROUPS = (
    ('salarios', 'Salarios'),
    ('prestaciones', 'Prestaciones (Vacaciones, Bono 14, Aguinaldo)'),
    ('varios', 'Servicios y pagos varios'),
)


def _group_for(concept_name):
    text = str(concept_name or '').casefold()
    if 'salario' in text:
        return 'salarios'
    if contribution_key(concept_name):
        return 'prestaciones'
    return 'varios'


def _monthly_totals(conn, year, direction):
    totals = [0] * 12
    for item in conn.execute(
        """SELECT CAST(substr(movement_date, 6, 2) AS INTEGER) AS month, SUM(amount_cents) AS cents
           FROM movements
           WHERE active = 1 AND is_deleted = 0 AND direction = ?
             AND substr(movement_date, 1, 4) = ?
           GROUP BY month""",
        (direction, f'{year:04d}'),
    ).fetchall():
        totals[item['month'] - 1] = item['cents'] or 0
    return totals


def _expense_items(conn, year):
    """Egresos del año con su mes: salarios por mes trabajado, el resto por fecha de pago.

    El mes trabajado de un salario sale de los periodos del movimiento; si no tiene,
    de la fecha de pago. Un pago de varios periodos se reparte en partes iguales.
    """
    periods = {}
    for row in conn.execute('SELECT movement_id, year, month FROM movement_periods ORDER BY year, month').fetchall():
        periods.setdefault(row['movement_id'], []).append((row['year'], row['month']))
    items = []
    for movement in conn.execute(
        """SELECT m.id, m.movement_date, m.period_month, m.period_year, m.amount_cents,
                  c.name AS concept_name, e.name AS employee_name
           FROM movements m
           JOIN concepts c ON c.id = m.concept_id
           LEFT JOIN employees e ON e.id = m.employee_id
           WHERE m.active = 1 AND m.is_deleted = 0 AND m.direction = 'EGRESO'"""
    ).fetchall():
        paid_on = (int(movement['movement_date'][:4]), int(movement['movement_date'][5:7]))
        if _group_for(movement['concept_name']) == 'salarios':
            worked = periods.get(movement['id'])
            if not worked and movement['period_month']:
                worked = [(movement['period_year'] or paid_on[0], movement['period_month'])]
            months = worked or [paid_on]
        else:
            months = [paid_on]
        share, rest = divmod(movement['amount_cents'], len(months))
        for index, (item_year, month) in enumerate(months):
            if item_year == year:
                items.append({'concept_name': movement['concept_name'],
                              'employee_name': movement['employee_name'], 'month': month,
                              'cents': share + (rest if index == 0 else 0), 'payments': 1})
    return items


def expense_matrix(conn, year):
    if not 2000 <= year <= 2100:
        raise ValueError('El año debe estar entre 2000 y 2100.')
    lines = {}
    for item in _expense_items(conn, year):
        group = _group_for(item['concept_name'])
        if group == 'salarios':
            label = f"Salario - {item['employee_name'] or 'Sin empleado'}"
        elif group == 'prestaciones' and item['employee_name']:
            label = f"{item['concept_name']} - {item['employee_name']}"
        else:
            label = item['concept_name']
        line = lines.setdefault((group, label), {'group': group, 'label': label,
                                                 'months': [0] * 12, 'payments': 0})
        line['months'][item['month'] - 1] += item['cents'] or 0
        line['payments'] += item['payments']
    groups = []
    for key, title in GROUPS:
        rows = sorted((line for line in lines.values() if line['group'] == key), key=lambda line: line['label'])
        for row in rows:
            row['total'] = sum(row['months'])
        subtotal = [sum(row['months'][index] for row in rows) for index in range(12)]
        groups.append({'key': key, 'title': title, 'rows': rows,
                       'subtotal': subtotal, 'total': sum(subtotal)})
    expenses = [sum(group['subtotal'][index] for group in groups) for index in range(12)]
    income = _monthly_totals(conn, year, 'INGRESO')
    difference = [income[index] - expenses[index] for index in range(12)]
    active_months = [index for index in range(12) if expenses[index]]
    average = sum(expenses) // len(active_months) if active_months else 0
    return {
        'year': year, 'groups': groups,
        'expenses': expenses, 'expenses_total': sum(expenses),
        'income': income, 'income_total': sum(income),
        'difference': difference, 'difference_total': sum(income) - sum(expenses),
        'active_months': len(active_months), 'average_expense': average,
    }


def expense_export_rows(matrix):
    rows = [['Rubro', *MONTH_NAMES, 'Total del año']]
    for group in matrix['groups']:
        if not group['rows']:
            continue
        rows.append([group['title'], *[''] * 13])
        for row in group['rows']:
            rows.append([f"  {row['label']}", *[format_quetzales(v) for v in row['months']], format_quetzales(row['total'])])
        rows.append([f"Subtotal {group['title'].split(' (')[0].lower()}",
                     *[format_quetzales(v) for v in group['subtotal']], format_quetzales(group['total'])])
    rows.append(['Total egresos', *[format_quetzales(v) for v in matrix['expenses']], format_quetzales(matrix['expenses_total'])])
    rows.append(['Ingresos del mes', *[format_quetzales(v) for v in matrix['income']], format_quetzales(matrix['income_total'])])
    rows.append(['Ingresos - egresos', *[_signed(v) for v in matrix['difference']], _signed(matrix['difference_total'])])
    return rows


def _signed(cents):
    if not cents:
        return '—'
    return f"-{format_quetzales(-cents)}" if cents < 0 else format_quetzales(cents)


def expense_xlsx(matrix):
    rows = [['Egresos por mes', matrix['year']],
            ['Salarios agrupados por el mes trabajado (periodo); demás egresos e ingresos por la fecha del pago.'], [],
            *expense_export_rows(matrix)]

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
        archive.writestr('xl/workbook.xml', '''<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Egresos por mes" sheetId="1" r:id="rId1"/></sheets></workbook>''')
        archive.writestr('xl/_rels/workbook.xml.rels', '''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>''')
        archive.writestr('xl/worksheets/sheet1.xml', f'''<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetViews><sheetView workbookViewId="0"><pane xSplit="1" ySplit="4" topLeftCell="B5" activePane="bottomRight" state="frozen"/></sheetView></sheetViews><cols><col min="1" max="1" width="40" customWidth="1"/><col min="2" max="14" width="15" customWidth="1"/></cols><sheetData>{''.join(xml_rows)}</sheetData></worksheet>''')
    return output.getvalue()


def expense_pdf(matrix):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A3, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    output = BytesIO()
    styles = getSampleStyleSheet()
    small = styles['BodyText'].clone('expense-small')
    small.fontSize, small.leading = 7, 9
    export = expense_export_rows(matrix)
    table = Table([[Paragraph(escape(str(value)), small) for value in row] for row in export],
                  colWidths=[170] + [62] * 12 + [74], repeatRows=1)
    commands = [('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#eef3f1')),
                ('GRID', (0, 0), (-1, -1), .3, colors.HexColor('#d9e2de')),
                ('VALIGN', (0, 0), (-1, -1), 'TOP')]
    for index, row in enumerate(export):
        label = str(row[0])
        if index and not label.startswith('  '):
            commands.append(('BACKGROUND', (0, index), (-1, index), colors.HexColor('#f5f5f5')))
    table.setStyle(TableStyle(commands))
    story = [Paragraph(f"Egresos por mes — {matrix['year']}", styles['Title']),
             Paragraph('Salarios agrupados por el mes trabajado (periodo); demás egresos e ingresos por la fecha del pago.', styles['BodyText']),
             Spacer(1, 12), table]
    SimpleDocTemplate(output, pagesize=landscape(A3), leftMargin=25, rightMargin=25).build(story)
    return output.getvalue()
