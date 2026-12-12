"""Estado mensual de cuotas: separado de las fechas de caja y de los saldos."""
from datetime import date
from io import BytesIO
from zipfile import ZipFile, ZIP_DEFLATED
from xml.sax.saxutils import escape
import unicodedata

CONTRIBUTIONS = (('vacaciones', 'Vacaciones'), ('bono14', 'Bono 14'), ('aguinaldo', 'Aguinaldo'))

# Casas con cuota integrada (Q711.67 = Q610.00 + Q101.67): el excedente anual
# (Q1,220) cubre estos aportes. Se reconocen al llegar el mes en que se paga al
# personal: Vacaciones en marzo, Bono 14 en junio y Aguinaldo en diciembre.
INTEGRATED_AMOUNTS = {'vacaciones': 24400, 'bono14': 48800, 'aguinaldo': 48800}
INTEGRATED_DUE_MONTHS = {'vacaciones': 3, 'bono14': 6, 'aguinaldo': 12}


def integrated_contributions(year, cutoff):
    """Aportes cubiertos por la cuota integrada ya vencidos al corte."""
    cutoff_date = date.fromisoformat(cutoff)
    return {
        key: INTEGRATED_AMOUNTS[key]
        for key, month in INTEGRATED_DUE_MONTHS.items()
        if (year, month) <= (cutoff_date.year, cutoff_date.month)
    }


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
    integrated_houses = conn.execute(
        "SELECT COUNT(*) FROM properties WHERE active=1 AND is_deleted=0 AND integrated_quota=1"
    ).fetchone()[0]
    for key, cents in integrated_contributions(year, cutoff).items():
        totals[key]['income'] += cents * integrated_houses
        totals[key]['integrated'] = cents * integrated_houses
    for item in totals.values():
        item.setdefault('integrated', 0)
        item['balance'] = item['income'] - item['expense']
    return list(totals.values())


def format_quetzales(cents):
    return f'Q {cents / 100:,.2f}' if cents else '—'


MONTH_NAMES = ('Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio', 'Julio', 'Agosto', 'Septiembre', 'Octubre', 'Noviembre', 'Diciembre')


def payment_matrix(conn, year, cutoff, property_id=None):
    if not 2000 <= year <= 2100:
        raise ValueError('El año debe estar entre 2000 y 2100.')
    cutoff_date = date.fromisoformat(cutoff)
    cutoff_period = cutoff_date.strftime('%Y-%m')
    start = conn.execute('SELECT start_period FROM payment_tracking_settings WHERE id=1').fetchone()['start_period']
    properties = conn.execute('''
        SELECT p.id, p.house_number, p.owner_name, p.integrated_quota,
               COALESCE(b.start_period, ?) AS start_period, b.notes
        FROM properties p LEFT JOIN property_payment_baselines b ON b.property_id=p.id
        WHERE p.active=1 AND p.is_deleted=0 AND (? IS NULL OR p.id=?)
        ORDER BY p.house_number
    ''', (start, property_id, property_id)).fetchall()
    payments = conn.execute('''
        SELECT m.id, m.property_id, m.movement_date, r.receipt_no,
               COALESCE(mp.year, m.period_year, CAST(substr(m.movement_date,1,4) AS INTEGER)) AS year,
               COALESCE(mp.month, r.receipt_month, m.period_month) AS month
        FROM movements m JOIN concepts c ON c.id=m.concept_id
        LEFT JOIN receipts r ON r.movement_id=m.id AND r.is_deleted=0 AND r.active=1
        LEFT JOIN movement_periods mp ON mp.movement_id=m.id
        WHERE m.active=1 AND m.is_deleted=0 AND m.direction='INGRESO'
          AND m.amount_cents>0 AND c.name='Cuota ordinaria residencial'
          AND m.movement_date<=? AND m.property_id IS NOT NULL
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
    paid = {}
    unassigned = set()
    for payment in payments:
        if property_id is not None and payment['property_id'] != property_id:
            continue
        if payment['month'] is None:
            unassigned.add(payment['id'])
            continue
        key = (payment['property_id'], f"{payment['year']:04d}-{payment['month']:02d}")
        paid.setdefault(key, []).append(dict(payment))
    rows = []
    for prop in properties:
        cells = []
        for month in range(1, 13):
            period = f'{year:04d}-{month:02d}'
            matches = paid.get((prop['id'], period), [])
            status = 'paid' if matches else 'outside' if period < prop['start_period'] else 'future' if period > cutoff_period else 'pending'
            cells.append({'month': month, 'period': period, 'status': status, 'payments': matches})
        pending = []
        yy, mm = map(int, prop['start_period'].split('-'))
        while f'{yy:04d}-{mm:02d}' <= cutoff_period:
            period = f'{yy:04d}-{mm:02d}'
            if (prop['id'], period) not in paid:
                pending.append(period)
            yy, mm = (yy + 1, 1) if mm == 12 else (yy, mm + 1)
        totals = contributions.get(prop['id'], {})
        integrated = integrated_contributions(year, cutoff) if prop['integrated_quota'] else {}
        rows.append({**dict(prop), 'cells': cells, 'pending': pending,
                     'contributions': {key: totals.get(key, 0) for key, _ in CONTRIBUTIONS},
                     'integrated': {key: integrated.get(key, 0) for key, _ in CONTRIBUTIONS},
                     'year_pending': sum(cell['status']=='pending' for cell in cells)})
    return {'year': year, 'cutoff': cutoff, 'start': start, 'rows': rows, 'unassigned': len(unassigned)}


STATUS_LABELS = {'paid': 'Pagado', 'pending': 'Pendiente', 'future': 'Por vencer', 'outside': 'Sin historial'}


def contribution_cell_text(row, key, empty='—'):
    """Texto de la columna de aporte: pagos directos y/o lo cubierto en la cuota."""
    direct = row['contributions'][key]
    integrated = row.get('integrated', {}).get(key, 0)
    if integrated:
        return f"{format_quetzales(direct + integrated)} (en cuota)"
    return format_quetzales(direct) if direct else empty


def matrix_export_rows(matrix):
    rows = [['Casa', 'Propietario', *MONTH_NAMES, *[label for _, label in CONTRIBUTIONS],
             'Pendientes del año', 'Pendientes acumulados al corte']]
    for row in matrix['rows']:
        rows.append([row['house_number'], row['owner_name'],
                     *[STATUS_LABELS[cell['status']] for cell in row['cells']],
                     *[contribution_cell_text(row, key, format_quetzales(0)) for key, _ in CONTRIBUTIONS],
                     row['year_pending'], len(row['pending'])])
    return rows


def matrix_xlsx(matrix):
    rows = [['Cuotas por casa', matrix['year']], ['Fecha de corte', matrix['cutoff']],
            ['Inicio de registro', matrix['start']],
            ['Pagado: cuota con pago registrado; no es una conciliación de importes.'],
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
        archive.writestr('xl/worksheets/sheet1.xml', f'''<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetViews><sheetView workbookViewId="0"><pane xSplit="2" ySplit="5" topLeftCell="C6" activePane="bottomRight" state="frozen"/></sheetView></sheetViews><cols><col min="1" max="1" width="8" customWidth="1"/><col min="2" max="2" width="35" customWidth="1"/><col min="3" max="19" width="16" customWidth="1"/></cols><sheetData>{''.join(xml_rows)}</sheetData><autoFilter ref="A5:S{5+len(matrix['rows'])}"/></worksheet>''')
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
    table = Table(table_rows, colWidths=[32, 115] + [50]*12 + [72]*3 + [64, 90], repeatRows=1)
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
