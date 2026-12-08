"""
Inventory routes — all HTTP endpoints for the application.
No SQL here: delegate everything to app.models.database.
"""
from flask import (
    Blueprint, render_template, redirect, url_for, request, flash, jsonify
)
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile
from xml.sax.saxutils import escape
import json
import os
import re
import sqlite3
import tempfile
import unicodedata
import uuid
from itertools import chain, islice
from flask import current_app, g, send_file
from datetime import date, datetime, timezone
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Border, Side, Alignment
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.table import Table, TableStyleInfo
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from app.models.database import (
    get_all_models, get_total_count,
    get_items_by_slug, get_item_by_id, get_items_by_status,
    get_compatible_donors, execute_component_transfers, COMPONENT_LABELS,
    fan_exists, insert_item, update_item, bulk_insert_free,
    delete_item_by_id, delete_items_batch, get_all_inventory, get_status_summary,
    get_db,
)

inventory_bp = Blueprint('inventory', __name__)

try:
    import xlrd
except ImportError:
    xlrd = None

EXCEL_IMPORT_MAX_BYTES = 32 * 1024 * 1024
EXCEL_IMPORT_MAX_ROWS = 50000
EXCEL_PREVIEW_LIMIT = 100
EXCEL_IMPORT_TTL_SECONDS = 2 * 60 * 60

EXCEL_FIELD_ALIASES = {
    'model_name': {'modele', 'model', 'modele ordinateur', 'computer model', 'modele pc'},
    'fan': {'numero fan', 'fan', 'fan number', 'numero de fan'},
    'sn': {'sn', 'serial number', 'numero de serie', 'numero serie'},
    'statut': {'statut', 'status', 'etat', 'computer status'},
    'disque_dur': {'disque dur', 'disque', 'hard drive', 'hard disk'},
    'etat_clavier': {'clavier', 'etat clavier', 'keyboard', 'keyboard status'},
    'systeme_operateur': {'systeme operateur', 'systeme dexploitation', 'systeme d exploitation', 'os', 'operating system'},
    'etat_ecran': {'ecran', 'etat ecran', 'screen', 'display'},
    'batterie': {'batterie', 'battery', 'battery percentage', 'pourcentage batterie'},
    'ram': {'ram', 'memoire ram', 'ram status'},
    'ports_usb': {'ports usb', 'usb ports', 'usb'},
    'pave_tactile': {'pave tactile', 'touchpad', 'trackpad'},
    'username': {'nom utilisateur', 'nom d utilisateur', 'nom dusager', 'utilisateur', 'username', 'employee name', 'full name'},
    'code_user': {'code user', 'code utilisateur', 'user code'},
    'license_num': {'n licence', 'numero licence', 'licence', 'license number', 'numero de licence'},
    'obs': {'obs', 'observation', 'observations', 'commentaire', 'commentaires', 'notes'},
}
EXCEL_REQUIRED_FIELDS = {'model_name', 'fan', 'statut'}
EXCEL_STATUSES = {
    'en stock': 'En stock',
    'affecter': 'Affecter',
    'cree': 'Créé',
    'free': 'Free',
    'utilisation hors domaine': 'Utilisation hors domaine',
}
EXCEL_COMPONENT_FIELDS = {'disque_dur', 'etat_clavier', 'systeme_operateur', 'etat_ecran', 'ram', 'pave_tactile'}
EXCEL_TEMPLATE_HEADERS = [
    ('Modèle', 'model_name'), ('Numéro FAN', 'fan'), ('SN', 'sn'), ('Statut', 'statut'),
    ('Disque dur', 'disque_dur'), ('Clavier', 'etat_clavier'),
    ('Système opérateur', 'systeme_operateur'), ('Écran', 'etat_ecran'),
    ('Batterie', 'batterie'), ('RAM', 'ram'), ('Ports USB', 'ports_usb'),
    ('Pavé tactile', 'pave_tactile'), ("Nom d'utilisateur", 'username'),
    ('Code User', 'code_user'), ('N° Licence', 'license_num'), ('OBS', 'obs'),
]


def _excel_header_key(value):
    text = unicodedata.normalize('NFKD', str(value or '').replace('’', "'"))
    text = ''.join(char for char in text if not unicodedata.combining(char)).casefold()
    return re.sub(r'[^a-z0-9]+', ' ', text).strip()


def _excel_cell_text(value):
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'Oui' if value else 'Non'
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if float(value).is_integer():
            return str(int(value))
        return format(value, '.15g')
    if isinstance(value, datetime):
        return value.isoformat(sep=' ')
    return str(value).strip()


def _excel_column_map(header_row):
    aliases = {}
    for field, names in EXCEL_FIELD_ALIASES.items():
        for name in names | {label for label, mapped_field in EXCEL_TEMPLATE_HEADERS if mapped_field == field}:
            aliases[_excel_header_key(name)] = field
    mapping = {}
    duplicates = []
    for index, cell in enumerate(header_row):
        field = aliases.get(_excel_header_key(cell))
        if not field:
            continue
        if field in mapping:
            duplicates.append(field)
        else:
            mapping[field] = index
    return mapping, duplicates


def _read_excel_rows(extension, file_bytes):
    if extension == '.xls':
        if xlrd is None:
            raise ValueError('La lecture des fichiers .xls nécessite la dépendance xlrd. Installez les dépendances du projet puis réessayez.')
        workbook = xlrd.open_workbook(file_contents=file_bytes, on_demand=True)
        if workbook.nsheets == 0:
            raise ValueError('Le fichier Excel ne contient aucune feuille.')
        sheet = workbook.sheet_by_index(0)
        iterator = (sheet.row_values(index) for index in range(sheet.nrows))
        return iterator, workbook
    workbook = load_workbook(BytesIO(file_bytes), read_only=True, data_only=True)
    if not workbook.worksheets:
        workbook.close()
        raise ValueError('Le fichier Excel ne contient aucune feuille.')
    sheet = workbook.worksheets[0]
    return sheet.iter_rows(values_only=True), workbook


def _parse_excel_upload(extension, file_bytes, db):
    iterator, workbook = _read_excel_rows(extension, file_bytes)
    try:
        sample = list(islice(enumerate(iterator, start=1), 10))
        header_entry = None
        header_map = None
        duplicate_headers = []
        for row_number, values in sample:
            candidate_map, candidate_duplicates = _excel_column_map(values)
            if EXCEL_REQUIRED_FIELDS.issubset(candidate_map):
                header_entry = (row_number, values)
                header_map = candidate_map
                duplicate_headers = candidate_duplicates
                break
        if header_entry is None:
            raise ValueError('Colonnes obligatoires introuvables. Le fichier doit contenir Modèle, Numéro FAN et Statut dans les 10 premières lignes.')
        if duplicate_headers:
            labels = sorted({field for field in duplicate_headers})
            raise ValueError('Plusieurs colonnes correspondent au même champ : ' + ', '.join(labels) + '.')
        header_row_number = header_entry[0]

        rows_after_header = chain(
            ((index, row) for index, row in sample if index > header_row_number),
            enumerate(iterator, start=11),
        )

        parsed = []
        rejected = []
        empty_rows = 0
        for row_number, values in rows_after_header:
            if row_number - header_row_number > EXCEL_IMPORT_MAX_ROWS:
                raise ValueError(f'Le fichier dépasse la limite de {EXCEL_IMPORT_MAX_ROWS:,} lignes après son en-tête. Divisez le classeur en plusieurs fichiers.')
            if not any(_excel_cell_text(value) for value in values):
                empty_rows += 1
                continue
            record, errors = _normalize_import_record(values, header_map, row_number)
            if errors:
                rejected.append({'row_number': row_number, 'fan': record['fan'], 'model_name': record['model_name'], 'errors': errors})
            else:
                parsed.append(record)
            if len(parsed) + len(rejected) > EXCEL_IMPORT_MAX_ROWS:
                raise ValueError(f'Le fichier dépasse la limite de {EXCEL_IMPORT_MAX_ROWS:,} lignes de données. Divisez le classeur en plusieurs fichiers.')

        fan_groups = {}
        sn_groups = {}
        for record in parsed:
            fan_groups.setdefault(record['fan'].casefold(), []).append(record)
            if record['sn']:
                sn_groups.setdefault(record['sn'].casefold(), []).append(record)
        duplicate_rows = {}
        for group, description in ((fan_groups, 'Numéro FAN dupliqué dans le fichier'), (sn_groups, 'SN dupliqué dans le fichier')):
            for records in group.values():
                if len(records) > 1:
                    for record in records:
                        duplicate_rows.setdefault(record['row_number'], []).append(description)
        for record in parsed:
            errors = duplicate_rows.get(record['row_number'])
            if errors:
                rejected.append({'row_number': record['row_number'], 'fan': record['fan'], 'model_name': record['model_name'], 'errors': errors})

        parsed = [record for record in parsed if record['row_number'] not in duplicate_rows]
        existing_fans, existing_sns = _existing_inventory_keys(db)
        to_import = []
        skipped = []
        for record in parsed:
            fan_key = record['fan'].casefold()
            sn_key = record['sn'].casefold() if record['sn'] else None
            if fan_key in existing_fans:
                skipped.append({'row_number': record['row_number'], 'fan': record['fan'], 'model_name': record['model_name'], 'reason': 'Numéro FAN déjà enregistré; aucune donnée existante n’a été modifiée.'})
            elif sn_key and sn_key in existing_sns:
                skipped.append({'row_number': record['row_number'], 'fan': record['fan'], 'model_name': record['model_name'], 'reason': 'SN déjà enregistré sur un ordinateur existant; aucune donnée existante n’a été modifiée.'})
            else:
                to_import.append(record)
        return {
            'to_import': to_import,
            'skipped': skipped,
            'rejected': rejected,
            'empty_rows': empty_rows,
            'header_row_number': header_row_number,
        }
    finally:
        if hasattr(workbook, 'close'):
            workbook.close()
        elif hasattr(workbook, 'release_resources'):
            workbook.release_resources()


def _normalize_import_record(values, column_map, row_number):
    record = {field: _excel_cell_text(values[index]) if index < len(values) else ''
              for field, index in column_map.items()}
    errors = []
    for field in EXCEL_REQUIRED_FIELDS:
        if not record.get(field, '').strip():
            label = next(label for label, mapped in EXCEL_TEMPLATE_HEADERS if mapped == field)
            errors.append(f'{label} manquant')

    model_name = record.get('model_name', '').strip()
    fan = record.get('fan', '').strip()
    sn = record.get('sn', '').strip() or None
    statut_text = record.get('statut', '').strip()
    statut_key = _excel_header_key(statut_text)
    statut = EXCEL_STATUSES.get(statut_key)
    if statut_text and not statut:
        errors.append('Statut invalide (valeurs autorisées : En stock, Affecter, Créé, Free, Utilisation hors domaine)')
    if len(model_name) > 120:
        errors.append('Modèle trop long (120 caractères maximum)')
    if len(fan) > 100:
        errors.append('Numéro FAN trop long (100 caractères maximum)')
    if sn and len(sn) > 120:
        errors.append('SN trop long (120 caractères maximum)')

    result = {
        'row_number': row_number,
        'model_name': model_name,
        'model_slug': model_name.lower().replace(' ', '-'),
        'fan': fan,
        'sn': sn,
        'statut': statut or statut_text,
        'username': record.get('username', '').strip() or None,
        'code_user': record.get('code_user', '').strip() or None,
        'license_num': record.get('license_num', '').strip() or None,
        'obs': record.get('obs', '').strip() or None,
    }
    for field in ('username', 'code_user', 'license_num'):
        if result[field] and len(result[field]) > 100:
            errors.append(f'{field} dépasse 100 caractères')
    if result['obs'] and len(result['obs']) > 2000:
        errors.append('OBS dépasse 2 000 caractères')

    for field in EXCEL_COMPONENT_FIELDS:
        text = record.get(field, '').strip()
        if not text:
            result[field] = None
        elif _excel_header_key(text) in {'oui', 'yes', 'true', '1'}:
            result[field] = 'Oui'
        elif _excel_header_key(text) in {'non', 'no', 'false', '0'}:
            result[field] = 'Non'
        else:
            label = next(label for label, mapped in EXCEL_TEMPLATE_HEADERS if mapped == field)
            errors.append(f'{label} doit être Oui ou Non')
            result[field] = None

    battery_text = record.get('batterie', '').strip().replace('%', '').strip()
    if not battery_text:
        result['batterie'] = None
    else:
        try:
            battery_number = float(battery_text)
            if not battery_number.is_integer() or not 0 <= battery_number <= 100:
                raise ValueError
            result['batterie'] = int(battery_number)
        except ValueError:
            errors.append('Batterie doit être un pourcentage entier entre 0 et 100')
            result['batterie'] = None

    usb_text = record.get('ports_usb', '').strip()
    usb_key = _excel_header_key(usb_text)
    usb_values = {'toutes': 'Toutes', 'all': 'Toutes', '1': '1', '2': '2', '3': '3'}
    result['ports_usb'] = usb_values.get(usb_key) if usb_text else None
    if usb_text and result['ports_usb'] is None:
        errors.append('Ports USB doit être Toutes, 1, 2 ou 3')
    return result, errors


def _existing_inventory_keys(db):
    rows = db.execute('SELECT fan, sn FROM inventory').fetchall()
    return (
        {row['fan'].strip().casefold() for row in rows if row['fan'] and row['fan'].strip()},
        {row['sn'].strip().casefold() for row in rows if row['sn'] and row['sn'].strip()},
    )


def _excel_stage_directory():
    directory = os.path.join(tempfile.gettempdir(), 'pc-inventory-excel-imports')
    os.makedirs(directory, exist_ok=True)
    return directory


def _excel_stage_path(token):
    if not re.fullmatch(r'[a-f0-9]{32}', token or ''):
        return None
    return os.path.join(_excel_stage_directory(), token + '.json')


def _cleanup_excel_stages():
    cutoff = datetime.now().timestamp() - EXCEL_IMPORT_TTL_SECONDS
    for entry in os.scandir(_excel_stage_directory()):
        if entry.is_file() and entry.name.endswith('.json'):
            try:
                if entry.stat().st_mtime < cutoff:
                    os.remove(entry.path)
            except OSError:
                continue


def _log_excel_import(imported, skipped, rejected, errors, filename='', error_details=''):
    user = (g.get('current_user') or {}).get('username', 'unknown')
    safe_filename = re.sub(r'[\t\r\n]+', ' ', os.path.basename(filename or ''))
    safe_error_details = re.sub(r'[\t\r\n]+', ' ', str(error_details or ''))[:1000]
    line = (f"{datetime.now(timezone.utc).isoformat()}\t{user}\tEXCEL_IMPORT\t/import/excel"
            f"\timported={imported}\tskipped={skipped}\trejected={rejected}\terrors={errors}"
            f"\tfile={safe_filename}\terror_details={safe_error_details}\n")
    log_path = os.path.abspath(os.path.join(current_app.root_path, '..', 'src', 'activity.log'))
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, 'a', encoding='utf-8') as activity_file:
        activity_file.write(line)


def _document_download(html, filename):
    """Return a standalone styled HTML copy of a rendered movement document."""
    def inline_stylesheet(match):
        stylesheet_name = match.group(1) + '.css'
        stylesheet_path = os.path.join(current_app.static_folder, 'css', stylesheet_name)
        try:
            with open(stylesheet_path, encoding='utf-8') as stylesheet_file:
                stylesheet = stylesheet_file.read()
        except OSError:
            return match.group(0)
        return '<style>\n' + stylesheet + '\n</style>'

    standalone_html = re.sub(
        r'<link\s+rel="stylesheet"\s+href="[^"]*/static/css/(main|animations)\.css"\s*>',
        inline_stylesheet, html, flags=re.IGNORECASE,
    )
    return send_file(BytesIO(standalone_html.encode('utf-8')), mimetype='text/html',
                     as_attachment=True, download_name=filename)


def _decharge_docx(record, issued, categories, today):
    """Build an editable Word document with the same sections as the web Décharge."""
    def paragraph(text='', *, style=None, align=None, bold=False, size=None, after=160):
        ppr = []
        if style:
            ppr.append(f'<w:pStyle w:val="{style}"/>')
        if align:
            ppr.append(f'<w:jc w:val="{align}"/>')
        ppr.append(f'<w:spacing w:after="{after}"/>')
        runprops = []
        if bold:
            runprops.append('<w:b/>')
        if size:
            runprops.append(f'<w:sz w:val="{size}"/>')
        return (f'<w:p><w:pPr>{"".join(ppr)}</w:pPr><w:r><w:rPr>{"".join(runprops)}</w:rPr>'
                f'<w:t xml:space="preserve">{escape(str(text or ""))}</w:t></w:r></w:p>')

    name = record['recipient_name'] or record['recipient_code'] or '________________________________'
    parts = [
        paragraph(f'Alger le : {today}', align='right', after=500),
        paragraph('STELLANTIS EL DJAZAIR', align='center', bold=True, size=28, after=180),
        paragraph('DIRECTION ADMINISTRATIVE ET FINANCES', align='center', size=22, after=180),
        paragraph('DEPARTEMENT INFORMATIQUE', align='center', size=22, after=700),
        paragraph('Décharge', align='center', bold=True, size=32, after=420),
        paragraph(f'Je soussigné(e) Mr (Mme) : {name}, atteste par la présente avoir reçu de la part de STELLANTIS EL DJAZAIR (Département IT) :', after=300),
    ]
    if record['document_type'] == 'computer':
        laptop = f"Un laptop {record['model_name']}"
        if record['sn']:
            laptop += f" dont le numéro de série est : {record['sn']}"
        parts.append(paragraph(f'•  {laptop}', after=180))
    for accessory in issued:
        if accessory['category'] == 'sim-cards':
            description = f"SIM Card {accessory['brand']} - Phone number {accessory['serial_number'] or ''} - Plan {accessory['technical_details'] or ''}"
        else:
            description = f"{categories.get(accessory['category'], accessory['category'])} {accessory['brand']}"
            if accessory['phone_model']:
                description += f" {accessory['phone_model']}"
            if accessory['category'] == 'sacoche' and accessory['technical_details']:
                description += f" - {accessory['technical_details']}"
            if accessory['serial_number']:
                description += f" · SN {accessory['serial_number']}"
        parts.append(paragraph(f'•  {description}', after=180))
    if not issued and record['document_type'] != 'computer':
        parts.append(paragraph('•  Aucun accessoire', after=180))
    parts.extend([paragraph('', after=900), paragraph('Signature du bénéficiaire', align='right', after=0)])

    document_xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:body>' + ''.join(parts) +
        '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"/></w:sectPr>'
        '</w:body></w:document>')
    content_types = ('<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '</Types>')
    rels = ('<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '</Relationships>')
    output = BytesIO()
    with ZipFile(output, 'w', ZIP_DEFLATED) as docx:
        docx.writestr('[Content_Types].xml', content_types)
        docx.writestr('_rels/.rels', rels)
        docx.writestr('word/document.xml', document_xml)
    output.seek(0)
    return output


@inventory_bp.route('/import/excel')
def excel_import_page():
    return render_template('excel_import.html', xls_supported=xlrd is not None)


@inventory_bp.route('/import/excel/template')
def excel_import_template():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'Inventaire'
    headers = [label for label, _ in EXCEL_TEMPLATE_HEADERS]
    sheet.append(headers)
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = f'A1:{get_column_letter(len(headers))}1001'
    for cell in sheet[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='12304A')
        cell.alignment = Alignment(vertical='center')
    sheet.row_dimensions[1].height = 26
    widths = [24, 20, 22, 24, 15, 15, 22, 15, 15, 12, 15, 17, 25, 18, 16, 40]
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    table = Table(displayName='InventaireOrdinateurs', ref=f'A1:{get_column_letter(len(headers))}2')
    table.tableStyleInfo = TableStyleInfo(name='TableStyleMedium2', showRowStripes=True,
                                         showColumnStripes=False, showFirstColumn=False,
                                         showLastColumn=False)
    sheet.add_table(table)
    # Text formatting keeps FAN numbers and serial numbers with leading zeroes intact.
    for row in range(2, 1002):
        sheet.cell(row, 2).number_format = '@'
        sheet.cell(row, 3).number_format = '@'
    status_validation = DataValidation(type='list', formula1='"En stock,Affecter,Créé,Free,Utilisation hors domaine"', allow_blank=True)
    yes_no_validation = DataValidation(type='list', formula1='"Oui,Non"', allow_blank=True)
    battery_validation = DataValidation(type='whole', operator='between', formula1='0', formula2='100', allow_blank=True)
    usb_validation = DataValidation(type='list', formula1='"Toutes,1,2,3"', allow_blank=True)
    for validation in (status_validation, yes_no_validation, battery_validation, usb_validation):
        sheet.add_data_validation(validation)
    status_validation.add('D2:D1001')
    for column in ('E', 'F', 'G', 'H', 'J', 'L'):
        yes_no_validation.add(f'{column}2:{column}1001')
    battery_validation.add('I2:I1001')
    usb_validation.add('K2:K1001')

    instructions = workbook.create_sheet('Instructions')
    instructions.append(['Importer un inventaire informatique'])
    instructions.append(['Colonnes obligatoires', 'Modèle, Numéro FAN, Statut'])
    instructions.append(['Valeurs de Statut', 'En stock, Affecter, Créé, Free, Utilisation hors domaine'])
    instructions.append(['Champs Oui / Non', 'Disque dur, Clavier, Système opérateur, Écran, RAM, Pavé tactile'])
    instructions.append(['Batterie', 'Entier compris entre 0 et 100 (pourcentage)'])
    instructions.append(['Ports USB', 'Toutes, 1, 2 ou 3'])
    instructions.append(['Identifiants', 'Numéro FAN doit être unique. SN doit être unique lorsqu’il est renseigné.'])
    instructions.append(['Format', 'Gardez les intitulés de la première ligne. Les autres colonnes sont facultatives.'])
    instructions.column_dimensions['A'].width = 25
    instructions.column_dimensions['B'].width = 95
    instructions.freeze_panes = 'A2'
    for cell in instructions[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='12304A')
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return send_file(output, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                     as_attachment=True, download_name='modele_import_inventaire.xlsx')


@inventory_bp.route('/import/excel/preview', methods=['POST'])
def excel_import_preview():
    upload = request.files.get('excel_file')
    filename = os.path.basename(upload.filename or '') if upload else ''
    extension = os.path.splitext(filename)[1].lower()
    if not upload or not filename:
        _log_excel_import(0, 0, 0, 1, filename, 'Aucun fichier sélectionné')
        return render_template('excel_import.html', xls_supported=xlrd is not None,
                               page_error='Sélectionnez un fichier Excel avant de continuer.'), 400
    if extension not in {'.xlsx', '.xls'}:
        _log_excel_import(0, 0, 0, 1, filename, 'Extension non prise en charge')
        return render_template('excel_import.html', xls_supported=xlrd is not None,
                               page_error='Format non pris en charge. Choisissez un fichier .xlsx ou .xls.'), 400
    file_bytes = upload.stream.read(EXCEL_IMPORT_MAX_BYTES + 1)
    if len(file_bytes) > EXCEL_IMPORT_MAX_BYTES:
        _log_excel_import(0, 0, 0, 1, filename, 'Fichier supérieur à 32 Mo')
        return render_template('excel_import.html', xls_supported=xlrd is not None,
                               page_error='Le fichier dépasse la limite de 32 Mo.'), 413
    try:
        batch = _parse_excel_upload(extension, file_bytes, get_db())
    except Exception as error:
        _log_excel_import(0, 0, 1, 1, filename, str(error))
        return render_template('excel_import.html', xls_supported=xlrd is not None,
                               page_error=str(error)), 400
    token = uuid.uuid4().hex
    batch.update({'filename': filename, 'created_by': g.current_user['id'],
                  'created_at': datetime.now(timezone.utc).isoformat()})
    _cleanup_excel_stages()
    with open(_excel_stage_path(token), 'w', encoding='utf-8') as stage_file:
        json.dump(batch, stage_file, ensure_ascii=False)
    return render_template('excel_import_preview.html', batch=batch, token=token,
                           preview_limit=EXCEL_PREVIEW_LIMIT)


@inventory_bp.route('/import/excel/confirm', methods=['POST'])
def excel_import_confirm():
    token = request.form.get('token', '')
    stage_path = _excel_stage_path(token)
    if not stage_path or not os.path.isfile(stage_path):
        flash('Cette prévisualisation a expiré. Veuillez importer le fichier à nouveau.', 'error')
        return redirect(url_for('inventory.excel_import_page'))
    with open(stage_path, 'r', encoding='utf-8') as stage_file:
        batch = json.load(stage_file)
    if batch.get('created_by') != g.current_user['id']:
        return 'Prévisualisation invalide.', 403

    imported = 0
    late_skipped = []
    critical_error = None
    db = get_db()
    try:
        db.execute('BEGIN IMMEDIATE')
        existing_fans, existing_sns = _existing_inventory_keys(db)
        insert_rows = []
        for record in batch['to_import']:
            fan_key = record['fan'].strip().casefold()
            sn_key = record['sn'].strip().casefold() if record.get('sn') else None
            if fan_key in existing_fans:
                late_skipped.append({'row_number': record['row_number'], 'fan': record['fan'], 'model_name': record['model_name'], 'reason': 'Numéro FAN enregistré depuis la prévisualisation.'})
                continue
            if sn_key and sn_key in existing_sns:
                late_skipped.append({'row_number': record['row_number'], 'fan': record['fan'], 'model_name': record['model_name'], 'reason': 'SN enregistré depuis la prévisualisation.'})
                continue
            existing_fans.add(fan_key)
            if sn_key:
                existing_sns.add(sn_key)
            if record['statut'] in ('Créé', 'Free'):
                record.update({'disque_dur': 'Oui', 'ram': 'Oui', 'etat_clavier': 'Oui',
                               'etat_ecran': 'Oui', 'systeme_operateur': 'Oui',
                               'pave_tactile': 'Oui', 'ports_usb': 'Toutes', 'batterie': 100})
            insert_rows.append((record['model_slug'], record['model_name'], record['fan'], record.get('sn'),
                                record['statut'], record.get('username'), record.get('code_user'),
                                record.get('license_num'), record.get('obs'), record.get('disque_dur'),
                                record.get('etat_clavier'), record.get('systeme_operateur'),
                                record.get('etat_ecran'), record.get('batterie'), record.get('ram'),
                                record.get('ports_usb'), record.get('pave_tactile')))
        if insert_rows:
            db.executemany('''INSERT INTO inventory
                (model_slug, model_name, fan, sn, statut, username, code_user, license_num, obs,
                 disque_dur, etat_clavier, systeme_operateur, etat_ecran, batterie, ram, ports_usb, pave_tactile)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''', insert_rows)
        db.commit()
        imported = len(insert_rows)
    except sqlite3.Error as error:
        db.rollback()
        critical_error = f'Import annulé : {error}'
    finally:
        try:
            os.remove(stage_path)
        except OSError:
            pass

    skipped = batch['skipped'] + late_skipped
    errors_count = len(batch['rejected']) + (1 if critical_error else 0)
    failure_details = critical_error or '; '.join(
        f"ligne {row['row_number']}: {', '.join(row['errors'])}"
        for row in batch['rejected'][:10]
    )
    _log_excel_import(imported, len(skipped), len(batch['rejected']), errors_count,
                      batch.get('filename', ''), failure_details)
    return render_template('excel_import_result.html', imported=imported, skipped=skipped,
                           rejected=batch['rejected'], critical_error=critical_error,
                           filename=batch.get('filename', ''), empty_rows=batch.get('empty_rows', 0))


@inventory_bp.route('/admin/database/backup')
def database_backup():
    source = sqlite3.connect(current_app.config['DB_PATH'])
    snapshot = sqlite3.connect(':memory:')
    source.backup(snapshot)
    source.close()
    output = BytesIO()
    # Serialize the consistent SQLite snapshot, including committed data.
    output.write(snapshot.serialize())
    output.seek(0)
    snapshot.close()
    return send_file(output, mimetype='application/vnd.sqlite3', as_attachment=True,
                     download_name='inventory-backup.sqlite3')


@inventory_bp.route('/admin/database/restore', methods=['POST'])
def database_restore():
    upload = request.files.get('database')
    if not upload or not upload.filename:
        flash('Sélectionnez un fichier de sauvegarde SQLite.', 'error')
        return redirect(url_for('inventory.index'))
    temp_path = None
    check = None
    try:
        with tempfile.NamedTemporaryFile(suffix='.sqlite3', delete=False) as temp:
            temp_path = temp.name
            upload.save(temp)
        check = sqlite3.connect(temp_path)
        valid = check.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
        tables = {row[0] for row in check.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        valid = valid and {'inventory', 'app_users'}.issubset(tables)
        if not valid:
            raise ValueError('Le fichier ne contient pas une base d’inventaire valide.')
        target_path = current_app.config['DB_PATH']
        current_db = g.pop('db', None)
        if current_db:
            current_db.close()
        target = sqlite3.connect(target_path)
        check.backup(target)
        target.close()
        check.close()
        flash('Base de données restaurée avec succès.', 'success')
    except (sqlite3.Error, ValueError) as error:
        flash(str(error) or 'Fichier SQLite invalide.', 'error')
    finally:
        if check:
            check.close()
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)
    return redirect(url_for('inventory.index'))

COMPONENT_ICONS = {
    'disque_dur': '💾',
    'ram': '🧠',
    'etat_clavier': '⌨️',
    'etat_ecran': '📺',
    'systeme_operateur': '🖥️',
    'ports_usb': '🔌',
    'batterie': '🔋',
}

ACCESSORY_CATEGORIES = {
    'sim-cards': 'SIM Cards',
    'disque-sauvegarde': 'Disque sauvegarde', 'casques': 'Casques',
    'clavier': 'Clavier', 'souris': 'Souris', 'telephones': 'Téléphones',
    'sacoche': 'Sacoche',
}


def accessory_category_name(category):
    """Name a known category, or an additional category already in inventory."""
    if category in ACCESSORY_CATEGORIES:
        return ACCESSORY_CATEGORIES[category]
    exists = get_db().execute(
        'SELECT 1 FROM accessories WHERE category = ? LIMIT 1', (category,)
    ).fetchone()
    if not exists:
        return None
    return category.replace('-', ' ').replace('_', ' ').title()


@inventory_bp.route('/accessoires/<category>')
def accessory_page(category):
    category_name = accessory_category_name(category)
    if not category_name:
        return redirect(url_for('inventory.index'))
    if category == 'sim-cards':
        rows = get_db().execute('''SELECT a.id, a.brand, a.serial_number, a.technical_details, a.created_at,
            a.discharge_id, COALESCE(d.recipient_name, d.recipient_code) AS assigned_to
            FROM accessories a LEFT JOIN discharges d ON d.id = a.discharge_id
            WHERE a.category = ? ORDER BY a.brand COLLATE NOCASE, a.id''', (category,)).fetchall()
        return render_template('sim_cards.html', rows=rows, total=len(rows))
    rows = get_db().execute('''SELECT id, brand, accessory_type, serial_number, phone_model, ram, storage,
        technical_details, created_at FROM accessories WHERE category = ? AND discharge_id IS NULL
        ORDER BY brand COLLATE NOCASE, phone_model COLLATE NOCASE, id''', (category,)).fetchall()
    brands = sorted({row['brand'] for row in rows}, key=str.casefold)
    return render_template('accessories.html', category=category, category_name=category_name, rows=rows, brands=brands, total=len(rows))


@inventory_bp.route('/accessoires/<category>/add', methods=['POST'])
def accessory_add(category):
    category_name = accessory_category_name(category)
    if not category_name:
        return redirect(url_for('inventory.index'))
    brand = request.form.get('brand', '').strip()
    is_phone = category == 'telephones'
    is_sim = category == 'sim-cards'
    is_bag = category == 'sacoche'
    accessory_type = 'Téléphone' if is_phone else request.form.get('accessory_type', '')
    serial_number = request.form.get('serial_number', '').strip() or None
    if is_sim:
        accessory_type = 'SIM Card'
    elif is_bag:
        accessory_type = 'Sacoche'
    phone_model = request.form.get('phone_model', '').strip() if is_phone else None
    ram = request.form.get('ram', '').strip() if is_phone else None
    storage = request.form.get('storage', '').strip() if is_phone else None
    technical_details = request.form.get('technical_details', '').strip() if is_phone else None
    if is_sim:
        technical_details = request.form.get('technical_details', '').strip()
    elif is_bag:
        technical_details = request.form.get('condition', '').strip()
    try:
        quantity = int(request.form.get('quantity', '0'))
    except ValueError:
        quantity = 0
    invalid_phone = is_phone and (
        not phone_model or len(phone_model) > 100 or len(ram) > 60 or len(storage) > 60 or
        len(technical_details) > 500 or (serial_number and quantity != 1)
    )
    invalid_sim = is_sim and (not brand or not serial_number or len(serial_number) > 40 or not technical_details or len(technical_details) > 120 or quantity < 1 or quantity > 10000)
    invalid_bag = is_bag and (not technical_details or len(technical_details) > 100)
    if not brand or len(brand) > 100 or (not is_phone and not is_sim and not is_bag and accessory_type not in {'USB/type-C', 'Bleutooth', 'USB', 'Type-C'}) or invalid_phone or invalid_sim or invalid_bag or (not is_sim and (quantity < 1 or quantity > 10000)):
        if invalid_phone and serial_number and quantity != 1:
            flash('Pour saisir un numéro de série, la quantité doit être égale à 1.', 'error')
        elif invalid_sim:
            flash('Renseignez le modèle SIM, le numéro de téléphone et le forfait.', 'error')
        elif invalid_phone:
            flash('Renseignez le modèle du téléphone et vérifiez les limites des champs.', 'error')
        elif invalid_bag:
            flash('Saisissez une marque et une condition pour la sacoche.', 'error')
        else:
            flash('Saisissez une marque et une quantité entre 1 et 10 000.', 'error')
    else:
        get_db().executemany('''INSERT INTO accessories
            (category, brand, accessory_type, serial_number, phone_model, ram, storage, technical_details)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
            [(category, brand, accessory_type, serial_number, phone_model, ram, storage, technical_details)] * quantity)
        get_db().commit()
        flash(f'{quantity} article(s) {category_name} ajouté(s).', 'success')
    return redirect(url_for('inventory.accessory_page', category=category))


@inventory_bp.route('/accessoires/<category>/update', methods=['POST'])
def accessory_update(category):
    item_id = request.form.get('id', type=int)
    brand = request.form.get('brand', '').strip()
    accessory_type = request.form.get('accessory_type', '')
    serial_number = request.form.get('serial_number', '').strip() or None
    is_phone = category == 'telephones'
    is_sim = category == 'sim-cards'
    is_bag = category == 'sacoche'
    if is_sim:
        accessory_type = 'SIM Card'
    elif is_bag:
        accessory_type = 'Sacoche'
    phone_model = request.form.get('phone_model', '').strip() if is_phone else None
    ram = request.form.get('ram', '').strip() if is_phone else None
    storage = request.form.get('storage', '').strip() if is_phone else None
    technical_details = request.form.get('technical_details', '').strip() if is_phone else None
    if is_sim:
        technical_details = request.form.get('technical_details', '').strip()
    elif is_bag:
        technical_details = request.form.get('condition', '').strip()
    invalid_phone = is_phone and (not phone_model or len(phone_model) > 100 or len(ram) > 60 or len(storage) > 60 or len(technical_details) > 500)
    invalid_sim = is_sim and (not brand or not serial_number or len(serial_number) > 40 or not technical_details or len(technical_details) > 120)
    invalid_bag = is_bag and (not technical_details or len(technical_details) > 100)
    if not accessory_category_name(category) or not item_id or not brand or len(brand) > 100 or invalid_phone or invalid_sim or invalid_bag or (not is_phone and not is_sim and not is_bag and accessory_type not in {'USB/type-C', 'Bleutooth', 'USB', 'Type-C'}):
        flash('Saisissez une marque et une condition pour la sacoche.' if invalid_bag else 'Marque invalide.', 'error')
    elif is_sim:
        get_db().execute('''UPDATE accessories SET brand = ?, accessory_type = 'SIM Card', serial_number = ?, technical_details = ?
            WHERE id = ? AND category = ? AND discharge_id IS NULL''',
            (brand, serial_number, technical_details, item_id, category))
        get_db().commit()
        flash('SIM Card updated.', 'success')
    elif is_phone:
        get_db().execute('''UPDATE accessories SET brand = ?, accessory_type = 'Téléphone', serial_number = ?,
            phone_model = ?, ram = ?, storage = ?, technical_details = ?
            WHERE id = ? AND category = ? AND discharge_id IS NULL''',
            (brand, serial_number, phone_model, ram, storage, technical_details, item_id, category))
        get_db().commit()
        flash('Téléphone modifié.', 'success')
    elif is_bag:
        get_db().execute('''UPDATE accessories SET brand = ?, accessory_type = 'Sacoche', technical_details = ?
            WHERE id = ? AND category = ? AND discharge_id IS NULL''',
            (brand, technical_details, item_id, category))
        get_db().commit()
        flash('Sacoche modifiée.', 'success')
    else:
        get_db().execute('UPDATE accessories SET brand = ?, accessory_type = ?, serial_number = ? WHERE id = ? AND category = ? AND discharge_id IS NULL', (brand, accessory_type, serial_number, item_id, category))
        get_db().commit()
        flash('Article modifié.', 'success')
    return redirect(url_for('inventory.accessory_page', category=category))


@inventory_bp.route('/accessoires/<category>/delete', methods=['POST'])
def accessory_delete(category):
    ids = [int(value) for value in request.form.getlist('ids') if value.isdigit()]
    if accessory_category_name(category) and ids:
        get_db().executemany('DELETE FROM accessories WHERE id = ? AND category = ? AND discharge_id IS NULL', [(item_id, category) for item_id in ids])
        get_db().commit()
        flash(f'{len(ids)} article(s) supprimé(s).', 'success')
    return redirect(url_for('inventory.accessory_page', category=category))


@inventory_bp.route('/decharges')
def discharge_index():
    db = get_db()
    records = db.execute("""SELECT d.id AS discharge_id, d.document_type, d.issued_at,
        COALESCE(d.recipient_name, i.username) AS display_user,
        COALESCE(d.recipient_code, i.code_user) AS display_code,
        i.id AS computer_id, i.fan, i.model_name,
        GROUP_CONCAT(CASE WHEN di.category = 'sim-cards' THEN 'SIM Cards' WHEN di.category = 'telephones' THEN 'Téléphone' WHEN di.category = 'sacoche' THEN 'Sacoche' ELSE di.category END || ': ' || di.brand || CASE WHEN di.phone_model IS NOT NULL THEN ' ' || di.phone_model ELSE '' END || CASE WHEN di.category = 'sim-cards' THEN ' - ' || COALESCE(di.serial_number, '') || ' - ' || COALESCE(di.technical_details, '') WHEN di.category = 'sacoche' THEN ' - ' || COALESCE(di.technical_details, '') ELSE '' END || CASE WHEN di.category = 'telephones' AND di.serial_number IS NOT NULL THEN ' · SN ' || di.serial_number ELSE '' END, ', ') AS taken_items
        FROM discharges d JOIN inventory i ON i.id=d.computer_id
        LEFT JOIN discharge_items di ON di.discharge_id=d.id AND di.returned_at IS NULL
        WHERE di.id IS NOT NULL OR (d.document_type = 'computer' AND i.statut IN ('Affecter', 'Utilisation hors domaine'))
        GROUP BY d.id ORDER BY d.id DESC""").fetchall()
    employees = db.execute("""SELECT id, model_name, fan, username, code_user FROM inventory
        WHERE statut IN ('Affecter', 'Utilisation hors domaine') AND
        (COALESCE(username, '') <> '' OR COALESCE(code_user, '') <> '')
        ORDER BY COALESCE(username, code_user) COLLATE NOCASE, id""").fetchall()
    return render_template('discharge_list.html', records=records, employees=employees)


@inventory_bp.route('/restitutions')
def restitution_index():
    records = get_db().execute("""SELECT r.id AS restitution_id, r.created_at AS issued_at,
        COALESCE(r.recipient_name, i.last_recipient, i.username,
            (SELECT d.recipient_name FROM discharges d WHERE d.computer_id=r.computer_id ORDER BY d.id DESC LIMIT 1)) AS display_user,
        COALESCE(r.recipient_code, i.code_user,
            (SELECT d.recipient_code FROM discharges d WHERE d.computer_id=r.computer_id ORDER BY d.id DESC LIMIT 1)) AS display_code,
        r.computer_returned, i.fan,
        GROUP_CONCAT(CASE WHEN ri.category = 'sim-cards' THEN 'SIM Cards' WHEN ri.category = 'telephones' THEN 'Téléphone' WHEN ri.category = 'sacoche' THEN 'Sacoche' ELSE ri.category END || ': ' || ri.brand || CASE WHEN ri.phone_model IS NOT NULL THEN ' ' || ri.phone_model ELSE '' END || CASE WHEN ri.category = 'sim-cards' THEN ' - ' || COALESCE(ri.serial_number, '') || ' - ' || COALESCE(ri.technical_details, '') WHEN ri.category = 'sacoche' THEN ' - ' || COALESCE(ri.technical_details, '') ELSE '' END, ', ') AS returned_items
        FROM restitutions r JOIN inventory i ON i.id=r.computer_id
        LEFT JOIN restitution_items ri ON ri.restitution_id=r.id
        GROUP BY r.id ORDER BY r.id DESC""").fetchall()
    return render_template('discharge_list.html', records=records, movement='restitution')


@inventory_bp.route('/decharge/<int:item_id>')
def discharge_document(item_id):
    item = get_item_by_id(item_id)
    has_discharge = get_db().execute('SELECT 1 FROM discharges WHERE computer_id = ? LIMIT 1', (item_id,)).fetchone() if item else None
    if not item or (item.get('statut') not in {'Affecter', 'Utilisation hors domaine'} and not has_discharge):
        flash('Cette fiche de décharge est disponible pour les ordinateurs affectés ou hors domaine.', 'error')
        return redirect(url_for('inventory.discharge_index'))
    categories = {
        'sim-cards': 'SIM Cards',
        'casques': 'Casque', 'souris': 'Souris', 'clavier': 'Clavier',
        'disque-sauvegarde': 'Disque de sauvegarde', 'telephones': 'Téléphone',
        'sacoche': 'Sacoche',
    }
    accessories = {}
    for slug, label in categories.items():
        if slug in {'telephones', 'sim-cards'}:
            accessories[slug] = get_db().execute('''SELECT id, brand, phone_model, ram, storage, serial_number, technical_details,
                CASE WHEN discharge_id IS NULL THEN 1 ELSE 0 END AS available_quantity
                FROM accessories WHERE category = ? ORDER BY brand COLLATE NOCASE, phone_model COLLATE NOCASE, id''', (slug,)).fetchall()
        else:
            accessories[slug] = get_db().execute('''SELECT brand, COUNT(*) AS total_quantity,
                SUM(CASE WHEN discharge_id IS NULL THEN 1 ELSE 0 END) AS available_quantity,
                (SELECT technical_details FROM accessories AS first
                    WHERE first.category = accessories.category AND first.brand = accessories.brand AND first.discharge_id IS NULL
                    ORDER BY first.id LIMIT 1) AS technical_details
                FROM accessories WHERE category = ? GROUP BY brand ORDER BY brand COLLATE NOCASE''', (slug,)).fetchall()
    return render_template('discharge.html', item=item, accessories=accessories, categories=categories, today=date.today().strftime('%d/%m/%Y'))


@inventory_bp.route('/decharge/<int:item_id>/confirm', methods=['POST'])
def discharge_confirm(item_id):
    item = get_item_by_id(item_id)
    if not item or item.get('statut') not in {'Affecter', 'Utilisation hors domaine'}:
        flash('Ordinateur non admissible pour une décharge.', 'error')
        return redirect(url_for('inventory.discharge_index'))
    categories = ['casques', 'souris', 'clavier', 'disque-sauvegarde', 'telephones', 'sim-cards', 'sacoche']
    db = get_db()
    discharge_id = None
    saved = False
    try:
        db.execute('BEGIN IMMEDIATE')
        selected = [(category, request.form.get(f'brand_{category}', '').strip()) for category in categories if request.form.get(f'brand_{category}', '').strip()]
        discharge_id = db.execute("INSERT INTO discharges (computer_id, recipient_name, recipient_code, assignment_number, document_type) VALUES (?, ?, ?, ?, 'computer')", (item_id, item.get('username'), item.get('code_user'), item.get('assignment_number', 0))).lastrowid
        for category, value in selected:
            if category in {'telephones', 'sim-cards'}:
                phone_id = int(value) if value.isdigit() else 0
                cursor = db.execute('UPDATE accessories SET discharge_id = ? WHERE id = ? AND category = ? AND discharge_id IS NULL', (discharge_id, phone_id, category))
                accessory = db.execute('''SELECT id, brand, serial_number, phone_model, ram, storage, technical_details
                    FROM accessories WHERE id = ? AND discharge_id = ?''', (phone_id, discharge_id)).fetchone()
                brand = accessory['brand'] if accessory else value
            else:
                brand = value
                cursor = db.execute('''UPDATE accessories SET discharge_id = ? WHERE id = (
                    SELECT id FROM accessories WHERE category = ? AND brand = ? AND discharge_id IS NULL ORDER BY id LIMIT 1
                ) AND discharge_id IS NULL''', (discharge_id, category, brand))
                accessory = db.execute('''SELECT id, brand, serial_number, phone_model, ram, storage, technical_details
                    FROM accessories WHERE category = ? AND brand = ? AND discharge_id = ? ORDER BY id DESC LIMIT 1''', (category, brand, discharge_id)).fetchone()
            if cursor.rowcount != 1:
                raise ValueError(f'Rupture de stock pour {ACCESSORY_CATEGORIES[category]} — {brand}.')
            db.execute('''INSERT INTO discharge_items
                (discharge_id, accessory_id, category, brand, serial_number, phone_model, ram, storage, technical_details)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (discharge_id, accessory['id'], category, brand, accessory['serial_number'], accessory['phone_model'],
                 accessory['ram'], accessory['storage'], accessory['technical_details']))
        db.commit()
        saved = True
    except ValueError as error:
        db.rollback()
        flash(str(error), 'error')
    except sqlite3.Error:
        db.rollback()
        flash('Impossible d’enregistrer la décharge. Réessayez.', 'error')
    if saved:
        return redirect(url_for('inventory.discharge_record_document', discharge_id=discharge_id))
    return redirect(url_for('inventory.discharge_document', item_id=item_id))


@inventory_bp.route('/decharge/accessoires/<int:item_id>')
def accessory_discharge(item_id):
    item = get_item_by_id(item_id)
    if not item or item.get('statut') not in {'Affecter', 'Utilisation hors domaine'}:
        flash('Sélectionnez un employé actuellement affecté à un ordinateur.', 'error')
        return redirect(url_for('inventory.discharge_index'))
    stock = get_db().execute('''SELECT id, category, brand, accessory_type, serial_number, phone_model, ram, storage, technical_details FROM accessories
        WHERE discharge_id IS NULL ORDER BY category, brand COLLATE NOCASE, id''').fetchall()
    labels = {'casques': 'Casque', 'souris': 'Souris', 'clavier': 'Clavier', 'disque-sauvegarde': 'Disque de sauvegarde', 'telephones': 'Téléphone', 'sacoche': 'Sacoche'}
    labels['sim-cards'] = 'SIM Cards'
    return render_template('accessory_discharge.html', item=item, stock=stock, categories=labels, today=date.today().strftime('%d/%m/%Y'))


@inventory_bp.route('/decharge/accessoires/<int:item_id>/confirm', methods=['POST'])
def accessory_discharge_confirm(item_id):
    item = get_item_by_id(item_id)
    if not item or item.get('statut') not in {'Affecter', 'Utilisation hors domaine'}:
        flash('Employé ou ordinateur non admissible pour une décharge.', 'error')
        return redirect(url_for('inventory.discharge_index'))
    accessory_ids = list(dict.fromkeys(int(value) for value in request.form.getlist('accessory_ids') if value.isdigit()))
    if not accessory_ids:
        flash('Sélectionnez au moins un accessoire.', 'error')
        return redirect(url_for('inventory.accessory_discharge', item_id=item_id))
    db = get_db()
    try:
        db.execute('BEGIN IMMEDIATE')
        placeholders = ','.join('?' for _ in accessory_ids)
        selected = db.execute(f'''SELECT id, category, brand, serial_number, phone_model, ram, storage, technical_details FROM accessories
            WHERE id IN ({placeholders}) AND discharge_id IS NULL ORDER BY id''', accessory_ids).fetchall()
        if len(selected) != len(accessory_ids):
            raise ValueError('Un ou plusieurs accessoires ne sont plus disponibles. Actualisez la page et réessayez.')
        discharge_id = db.execute("""INSERT INTO discharges
            (computer_id, recipient_name, recipient_code, assignment_number, document_type)
            VALUES (?, ?, ?, ?, 'accessories')""",
            (item_id, item.get('username'), item.get('code_user'), item.get('assignment_number', 0))).lastrowid
        for accessory in selected:
            changed = db.execute('UPDATE accessories SET discharge_id = ? WHERE id = ? AND discharge_id IS NULL', (discharge_id, accessory['id']))
            if changed.rowcount != 1:
                raise ValueError('Un accessoire vient d’être attribué. Actualisez la page et réessayez.')
            db.execute('''INSERT INTO discharge_items
                (discharge_id, accessory_id, category, brand, serial_number, phone_model, ram, storage, technical_details)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (discharge_id, accessory['id'], accessory['category'], accessory['brand'], accessory['serial_number'],
                 accessory['phone_model'], accessory['ram'], accessory['storage'], accessory['technical_details']))
        db.commit()
        flash('Décharge des accessoires enregistrée.', 'success')
        return redirect(url_for('inventory.discharge_record_document', discharge_id=discharge_id))
    except (sqlite3.Error, ValueError) as error:
        db.rollback()
        flash(str(error) if isinstance(error, ValueError) else 'Impossible d’enregistrer la décharge. Réessayez.', 'error')
        return redirect(url_for('inventory.accessory_discharge', item_id=item_id))


@inventory_bp.route('/decharge/document/<int:discharge_id>')
def discharge_record_document(discharge_id):
    db = get_db()
    record = db.execute('''SELECT d.id, d.document_type, d.issued_at, d.recipient_name, d.recipient_code,
        i.model_name, i.fan, i.sn FROM discharges d JOIN inventory i ON i.id=d.computer_id WHERE d.id=?''', (discharge_id,)).fetchone()
    if not record:
        flash('Cette décharge est introuvable.', 'error')
        return redirect(url_for('inventory.discharge_index'))
    issued = db.execute('SELECT category, brand, serial_number, phone_model, ram, storage, technical_details FROM discharge_items WHERE discharge_id=? ORDER BY id', (discharge_id,)).fetchall()
    categories = {'casques': 'Casque', 'souris': 'Souris', 'clavier': 'Clavier', 'disque-sauvegarde': 'Disque de sauvegarde', 'telephones': 'Téléphone', 'sacoche': 'Sacoche'}
    categories['sim-cards'] = 'SIM Cards'
    html = render_template('discharge_record.html', record=record, issued=issued, categories=categories,
                           today=date.today().strftime('%d/%m/%Y'))
    if request.args.get('download') == '1':
        output = _decharge_docx(record, issued, categories, date.today().strftime('%d/%m/%Y'))
        return send_file(output,
                         mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                         as_attachment=True, download_name=f'decharge-{discharge_id}.docx')
    return html


@inventory_bp.route('/restitution/<int:item_id>', methods=['GET', 'POST'])
def restitution_document(item_id):
    item = get_item_by_id(item_id)
    if not item:
        return redirect(url_for('inventory.discharge_index'))
    db = get_db()
    if request.method == 'POST':
        if request.form.get('confirm_return') != 'yes':
            flash('Confirmez explicitement le retour avant de valider.', 'error')
            return redirect(url_for('inventory.restitution_document', item_id=item_id))
        accessory_ids = [int(value) for value in request.form.getlist('accessory_ids') if value.isdigit()]
        if not accessory_ids and item.get('statut') != 'En stock':
            flash('Sélectionnez au moins un accessoire retourné.', 'error')
            return redirect(url_for('inventory.restitution_document', item_id=item_id))
        try:
            db.execute('BEGIN IMMEDIATE')
            valid_events = []
            for accessory_id in dict.fromkeys(accessory_ids):
                event = db.execute('''SELECT di.category, di.brand, di.serial_number, di.discharge_id,
                    di.phone_model, di.ram, di.storage, di.technical_details
                    FROM discharge_items di JOIN accessories a ON a.id = di.accessory_id
                    JOIN discharges d ON d.id = di.discharge_id
                    WHERE di.accessory_id = ? AND di.returned_at IS NULL AND a.discharge_id = di.discharge_id AND d.computer_id = ?''', (accessory_id, item_id)).fetchone()
                if not event:
                    continue
                valid_events.append((accessory_id, event))
            if accessory_ids and not valid_events:
                raise ValueError('Aucun des accessoires sélectionnés n’est encore en attente de restitution.')
            previous_discharge = db.execute('''SELECT recipient_name, recipient_code FROM discharges
                WHERE computer_id=? ORDER BY id DESC LIMIT 1''', (item_id,)).fetchone()
            recipient_name = (previous_discharge['recipient_name'] if previous_discharge else None) or item.get('last_recipient') or item.get('username')
            recipient_code = (previous_discharge['recipient_code'] if previous_discharge else None) or item.get('code_user')
            restitution_id = db.execute('''INSERT INTO restitutions
                (computer_id, recipient_name, recipient_code, computer_returned) VALUES (?, ?, ?, ?)''',
                (item_id, recipient_name, recipient_code, int(item.get('statut') == 'En stock'))).lastrowid
            for accessory_id, event in valid_events:
                db.execute('UPDATE accessories SET discharge_id = NULL WHERE id = ?', (accessory_id,))
                db.execute('UPDATE discharge_items SET returned_at = CURRENT_TIMESTAMP WHERE accessory_id = ? AND returned_at IS NULL', (accessory_id,))
                db.execute('''INSERT INTO restitution_items
                    (restitution_id, category, brand, serial_number, phone_model, ram, storage, technical_details)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                    (restitution_id, event['category'], event['brand'], event['serial_number'], event['phone_model'],
                     event['ram'], event['storage'], event['technical_details']))
            db.commit()
            flash('Retour enregistré et stock mis à jour.', 'success')
        except ValueError as error:
            db.rollback()
            flash(str(error), 'error')
        except (sqlite3.Error, TypeError):
            db.rollback()
            flash('Impossible d’enregistrer ce retour.', 'error')
        return redirect(url_for('inventory.restitution_document', item_id=item_id))
    outstanding = db.execute('''SELECT di.accessory_id, di.category, di.brand, di.serial_number,
        di.phone_model, di.ram, di.storage, di.technical_details FROM discharge_items di
        JOIN discharges d ON d.id = di.discharge_id WHERE d.computer_id = ? AND di.returned_at IS NULL ORDER BY di.id''', (item_id,)).fetchall()
    returned = db.execute('''SELECT category, brand, serial_number, phone_model, ram, storage, technical_details
        FROM restitution_items WHERE restitution_id = (SELECT id FROM restitutions WHERE computer_id = ? ORDER BY id DESC LIMIT 1) ORDER BY id''', (item_id,)).fetchall()
    previous_recipient = db.execute('SELECT recipient_name FROM discharges WHERE computer_id = ? ORDER BY id DESC LIMIT 1', (item_id,)).fetchone()
    recipient_name = (previous_recipient['recipient_name'] if previous_recipient and previous_recipient['recipient_name'] else None) or item.get('last_recipient') or item.get('username')
    return render_template('restitution.html', item=item, outstanding=outstanding, returned=returned, recipient_name=recipient_name, categories=ACCESSORY_CATEGORIES, today=date.today().strftime('%d/%m/%Y'))


@inventory_bp.route('/restitution/document/<int:restitution_id>')
def restitution_record_document(restitution_id):
    db = get_db()
    record = db.execute('''SELECT r.id, r.created_at, r.recipient_name, r.recipient_code,
        r.computer_returned, i.model_name, i.fan, i.sn
        FROM restitutions r JOIN inventory i ON i.id=r.computer_id WHERE r.id=?''', (restitution_id,)).fetchone()
    if not record:
        flash('Cette restitution est introuvable.', 'error')
        return redirect(url_for('inventory.restitution_index'))
    returned = db.execute('''SELECT category, brand, serial_number, phone_model, ram, storage, technical_details FROM restitution_items
        WHERE restitution_id=? ORDER BY id''', (restitution_id,)).fetchall()
    html = render_template('restitution_record.html', record=record, returned=returned, categories=ACCESSORY_CATEGORIES,
                           today=date.today().strftime('%d/%m/%Y'))
    if request.args.get('download') == '1':
        return _document_download(html, f'restitution-{restitution_id}.html')
    return html


@inventory_bp.route('/api/ai/inventory-analysis')
def ai_inventory_analysis():
    """Summarize assignments, unresolved Helpdesk requests, and low stock."""
    db = get_db()
    equipment = {
        'casques': 'Casque',
        'telephones': 'Téléphone',
        'disque-sauvegarde': 'Disque de sauvegarde',
        'sacoche': 'Sacoche',
    }
    people = {}

    def employee_key(name, code):
        normalized_code = (code or '').strip().casefold()
        if normalized_code:
            return 'code:' + normalized_code
        normalized_name = ' '.join((name or '').split()).casefold()
        return 'name:' + normalized_name if normalized_name else None

    def get_person(name, fan, code):
        key = employee_key(name, code)
        if not key:
            return None
        person = people.setdefault(key, {
            'full_name': '', 'fan': '', 'code_user': '', 'current': False,
            'issue_counts': {}, 'returned_counts': {}, 'restitution_counts': {},
        })
        if name and not person['full_name']:
            person['full_name'] = ' '.join(name.split())
        if fan and not person['fan']:
            person['fan'] = fan
        if code and not person['code_user']:
            person['code_user'] = code
        return person

    for row in db.execute('''SELECT username, fan, code_user FROM inventory
        WHERE statut IN ('Affecter', 'Utilisation hors domaine')
        AND (COALESCE(username, '') <> '' OR COALESCE(code_user, '') <> '')'''):
        person = get_person(row['username'], row['fan'], row['code_user'])
        if person:
            person['current'] = True

    issued_rows = db.execute('''SELECT d.recipient_name, d.recipient_code,
        i.username AS current_name, i.code_user AS current_code, i.fan,
        di.category, di.returned_at
        FROM discharges d JOIN inventory i ON i.id = d.computer_id
        JOIN discharge_items di ON di.discharge_id = d.id
        WHERE di.category IN ('casques', 'telephones', 'disque-sauvegarde', 'sacoche')''').fetchall()
    for row in issued_rows:
        name = row['recipient_name'] or row['current_name']
        code = row['recipient_code'] or row['current_code']
        person = get_person(name, row['fan'], code)
        if not person:
            continue
        category = row['category']
        person['issue_counts'][category] = person['issue_counts'].get(category, 0) + 1
        if row['returned_at']:
            person['returned_counts'][category] = person['returned_counts'].get(category, 0) + 1

    returned_rows = db.execute('''SELECT r.recipient_name, r.recipient_code,
        i.username AS current_name, i.code_user AS current_code, i.fan, ri.category, COUNT(*) AS quantity
        FROM restitutions r JOIN inventory i ON i.id = r.computer_id
        JOIN restitution_items ri ON ri.restitution_id = r.id
        WHERE ri.category IN ('casques', 'telephones', 'disque-sauvegarde', 'sacoche')
        GROUP BY r.id, ri.category''').fetchall()
    for row in returned_rows:
        name = row['recipient_name'] or row['current_name']
        code = row['recipient_code'] or row['current_code']
        person = get_person(name, row['fan'], code)
        if person:
            category = row['category']
            person['restitution_counts'][category] = person['restitution_counts'].get(category, 0) + row['quantity']

    results = []
    for person in people.values():
        for slug in equipment:
            person['issue_counts'][slug] = max(
                person['issue_counts'].get(slug, 0),
                person['restitution_counts'].get(slug, 0),
            )
        return_counts = {
            slug: max(person['returned_counts'].get(slug, 0), person['restitution_counts'].get(slug, 0))
            for slug in equipment
        }
        active_categories = {
            slug for slug, count in person['issue_counts'].items()
            if count > return_counts.get(slug, 0)
        }
        if not person['current'] and not active_categories:
            continue
        missing = [
            {'slug': slug, 'label': label}
            for slug, label in equipment.items()
            if not person['issue_counts'].get(slug, 0)
        ]
        issued = []
        for slug, label in equipment.items():
            if person['issue_counts'].get(slug, 0):
                statuses = []
                if slug in active_categories:
                    statuses.append('En dotation')
                if return_counts.get(slug, 0):
                    statuses.append('Restitué')
                issued.append({'slug': slug, 'label': label, 'statuses': statuses})
        if missing:
            results.append({
                'full_name': person['full_name'] or 'Nom non renseigné',
                'fan': person['fan'] or '—',
                'code_user': person['code_user'] or '—',
                'missing': missing,
                'issued': issued,
            })

    results.sort(key=lambda person: person['full_name'].casefold())
    unresolved_helpdesk = db.execute('''
        SELECT code_user, description, submitted_at
        FROM helpdesk_requests
        WHERE status = 'En attente'
        ORDER BY submitted_at DESC, id DESC
    ''').fetchall()
    low_stock = db.execute('''
        SELECT category, brand, COALESCE(phone_model, '') AS phone_model,
            COUNT(*) AS available_quantity
        FROM accessories
        WHERE discharge_id IS NULL
        GROUP BY category, brand COLLATE NOCASE, COALESCE(phone_model, '') COLLATE NOCASE
        HAVING COUNT(*) < 3
        ORDER BY category COLLATE NOCASE, brand COLLATE NOCASE, phone_model COLLATE NOCASE
    ''').fetchall()
    category_labels = {
        'casques': 'Casques', 'souris': 'Souris', 'clavier': 'Claviers',
        'disque-sauvegarde': 'Disques de sauvegarde', 'telephones': 'Téléphones',
        'sacoche': 'Sacoche',
    }
    low_stock_items = [{
        'name': ' · '.join(filter(None, [
            category_labels.get(row['category'], row['category'].replace('-', ' ').replace('_', ' ').title()),
            row['brand'], row['phone_model'],
        ])),
        'quantity': row['available_quantity'],
    } for row in low_stock]
    return jsonify({
        'employees_scanned': sum(1 for person in people.values() if person['current'] or any(
            count > max(person['returned_counts'].get(slug, 0), person['restitution_counts'].get(slug, 0))
            for slug, count in person['issue_counts'].items()
        )),
        'employees_with_missing': len(results),
        'employees': results,
        'unresolved_helpdesk_count': len(unresolved_helpdesk),
        'unresolved_helpdesk_requests': [dict(row) for row in unresolved_helpdesk],
        'low_stock_count': len(low_stock_items),
        'low_stock_accessories': low_stock_items,
    })


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

@inventory_bp.route('/', endpoint='index')
@inventory_bp.route('/dashboard')
def equipment_dashboard():
    """Centralized equipment directory, populated from the live inventory."""
    db = get_db()
    categories = db.execute('''
        SELECT category, COUNT(*) AS total_count
        FROM accessories
        WHERE discharge_id IS NULL
        GROUP BY category
        ORDER BY category COLLATE NOCASE
    ''').fetchall()
    category_counts = {row['category']: row['total_count'] for row in categories}
    known_categories = [{'slug': 'sim-cards', 'name': 'SIM Cards', 'total_count': category_counts.pop('sim-cards', 0)}] + [
        {'slug': slug, 'name': label, 'total_count': category_counts.pop(slug, 0)}
        for slug, label in [
            ('casques', 'Casques'),
            ('souris', 'Souris'),
            ('clavier', 'Claviers'),
            ('disque-sauvegarde', 'Disques de sauvegarde'),
            ('telephones', 'Téléphones'),
            ('sacoche', 'Sacoche'),
        ]
    ]
    accessory_categories = known_categories + [{
        'slug': row['category'],
        'name': row['category'].replace('-', ' ').replace('_', ' ').title(),
        'total_count': category_counts[row['category']],
    } for row in categories if row['category'] in category_counts]
    return render_template(
        'equipment_dashboard.html',
        models=get_all_models(),
        total_pcs=get_total_count(),
        accessory_categories=accessory_categories,
        total_accessories=sum(category['total_count'] for category in accessory_categories),
    )


@inventory_bp.route('/ordinateurs')
def computer_models():
    """Show all registered computer models before opening a model inventory."""
    return render_template('computer_models.html', models=get_all_models())


# ---------------------------------------------------------------------------
# Préparer un PC — Ordinateurs En stock
# ---------------------------------------------------------------------------

@inventory_bp.route('/preparer')
def preparer_pc():
    rows = get_items_by_status('En stock')
    items = [{
        'db_id':             r['id'],
        'model_name':        r['model_name'],
        'model_slug':        r['model_slug'],
        'FAN':               r['fan'],
        'SN':                r['sn'],
        'Statut':            r['statut'],
        'Obs':               r['obs'],
        'batterie':          r['batterie'],
        'has_details':       bool(r['disque_dur'] or r['etat_clavier'] or r['systeme_operateur'] or r['etat_ecran'] or (r['batterie'] is not None) or r['ram'] or r['ports_usb'] or r['pave_tactile']),
    } for r in rows]
    return render_template('preparer_pc.html', items=items, total_stock=len(items))


# ---------------------------------------------------------------------------
# AI PC Preparation Engine API
# ---------------------------------------------------------------------------

@inventory_bp.route('/preparer/analyze/<int:db_id>')
def analyze_pc_preparation(db_id):
    target = get_item_by_id(db_id)
    if not target:
        return jsonify({'error': 'Ordinateur introuvable'}), 404

    slug = target['model_slug']
    donors = get_compatible_donors(slug, db_id)

    components_analysis = []
    total_defective = 0
    can_be_repaired = 0

    order = ['disque_dur', 'ram', 'etat_clavier', 'etat_ecran', 'systeme_operateur', 'ports_usb', 'batterie']

    for key in order:
        label = COMPONENT_LABELS[key]
        icon = COMPONENT_ICONS.get(key, '⚙️')
        cur_val = target.get(key)

        is_defective = False
        if key == 'batterie':
            is_defective = (cur_val is None or int(cur_val) < 50)
        elif key == 'ports_usb':
            is_defective = (cur_val != 'Toutes')
        else:
            is_defective = (cur_val != 'Oui')

        available_donors = []
        if is_defective:
            total_defective += 1
            for d in donors:
                d_val = d.get(key)
                valid = False
                if key == 'batterie':
                    valid = (d_val is not None and int(d_val) >= 50)
                elif key == 'ports_usb':
                    valid = (d_val == 'Toutes')
                else:
                    valid = (d_val == 'Oui')

                if valid:
                    available_donors.append({
                        'id': d['id'],
                        'sn': d['sn'] or 'Sans SN',
                        'fan': d['fan'] or 'Sans FAN',
                        'model_name': d['model_name'],
                        'value': d_val
                    })

            if key == 'batterie':
                available_donors.sort(key=lambda x: int(x['value']), reverse=True)

            if available_donors:
                can_be_repaired += 1

        components_analysis.append({
            'key': key,
            'name': label,
            'icon': icon,
            'is_defective': is_defective,
            'current_value': cur_val,
            'available_donors': available_donors,
            'recommended_donor': available_donors[0] if available_donors else None
        })

    return jsonify({
        'target': {
            'id': target['id'],
            'model_name': target['model_name'],
            'model_slug': target['model_slug'],
            'fan': target['fan'] or '—',
            'sn': target['sn'] or '—',
            'statut': target['statut'],
            'batterie': target['batterie'],
            'obs': target['obs'] or ''
        },
        'components': components_analysis,
        'total_defective': total_defective,
        'can_be_repaired': can_be_repaired,
        'compatible_donors_count': len(donors)
    })


@inventory_bp.route('/preparer/execute-transfer', methods=['POST'])
def execute_transfer():
    data = request.get_json() or {}
    target_id = data.get('target_id')
    transfers = data.get('transfers', {})

    if not target_id or not transfers:
        return jsonify({'success': False, 'message': 'Paramètres de transfert invalides.'}), 400

    try:
        result = execute_component_transfers(target_id, transfers)
        return jsonify(result)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


# ---------------------------------------------------------------------------
# Model detail / table view
# ---------------------------------------------------------------------------

@inventory_bp.route('/model/<slug>')
def model_detail(slug):
    rows = get_items_by_slug(slug)
    model_name = rows[0]['model_name'] if rows else slug.upper()

    items = [{
        'db_id':             r['id'],
        'FAN':               r['fan'],
        'SN':                r['sn'],
        'Statut':            r['statut'],
        'type_systeme':      r['type_systeme'],
        "Nom d'utilisateur": r['username'],
        'Code User':         r['code_user'],
        'N° Licence':        r['license_num'],
        'Obs':               r['obs'],
        'disque_dur':        r['disque_dur'],
        'ram':               r['ram'],
        'etat_clavier':      r['etat_clavier'],
        'etat_ecran':        r['etat_ecran'],
        'systeme_operateur': r['systeme_operateur'],
        'ports_usb':         r['ports_usb'],
        'batterie':          r['batterie'],
        'has_details':       bool(r['disque_dur'] or r['etat_clavier'] or r['systeme_operateur'] or r['etat_ecran'] or (r['batterie'] is not None) or r['ram'] or r['ports_usb'] or r['pave_tactile']),
    } for r in rows]

    model_data = {
        'name':        model_name,
        'slug':        slug,
        'total_count': len(items),
        'rows':        items,
    }
    return render_template('model_detail.html', model=model_data)


# ---------------------------------------------------------------------------
# Item details API  (JSON — used by the popup)
# ---------------------------------------------------------------------------

@inventory_bp.route('/item/<int:db_id>/details')
def item_details(db_id):
    row = get_item_by_id(db_id)
    if not row:
        return jsonify({'error': 'Not found'}), 404
    # Return only the hardware-detail fields
    return jsonify({
        'fan':                row.get('fan'),
        'sn':                 row.get('sn'),
        'model_name':         row.get('model_name'),
        'statut':             row.get('statut'),
        'disque_dur':         row.get('disque_dur'),
        'etat_clavier':       row.get('etat_clavier'),
        'systeme_operateur':  row.get('systeme_operateur'),
        'etat_ecran':         row.get('etat_ecran'),
        'batterie':           row.get('batterie'),
        'ram':                row.get('ram'),
        'ports_usb':          row.get('ports_usb'),
        'pave_tactile':       row.get('pave_tactile'),
        'obs':                row.get('obs'),
    })


# ---------------------------------------------------------------------------
# Add computer
# ---------------------------------------------------------------------------

@inventory_bp.route('/add', methods=['GET', 'POST'])
def add_item():
    if request.method == 'POST':
        model_name = request.form.get('model_name', '').strip()
        statut     = request.form.get('statut', '').strip()
        slug       = model_name.lower().replace(' ', '-')
        type_systeme = request.form.get('type_systeme', '').strip() or None

        if statut == 'Affecter' and type_systeme not in {'PSAV3', 'StellOne'}:
            flash('Veuillez sélectionner un type de système valide.', 'error')
            return render_template('add_item.html', form_data=request.form)
        if statut != 'Affecter':
            type_systeme = None

        fan = request.form.get('fan', '').strip() or None
        if statut == 'Créé' and not fan:
            flash('Le numéro FAN est obligatoire pour un ordinateur créé.', 'error')
            return render_template('add_item.html', form_data=request.form)

        # ── Free: bulk insert ────────────────────────────────────────────
        if statut == 'Free':
            try:
                quantity = int(request.form.get('quantity', 1))
            except ValueError:
                quantity = 1
            quantity = max(1, min(quantity, 500))
            serial_number = request.form.get('sn', '').strip() or None
            bulk_insert_free(slug, model_name, statut, quantity, serial_number)
            return redirect(url_for('inventory.model_detail', slug=slug))

        # ── FAN uniqueness check ─────────────────────────────────────────
        if fan and fan_exists(fan):
            flash(
                f'❌ Le numéro FAN « {fan} » existe déjà. Veuillez en saisir un autre.',
                'error'
            )
            return render_template('add_item.html', form_data=request.form)

        sn          = request.form.get('sn',          '').strip() or None
        username    = request.form.get('username',    '').strip() or None
        code_user   = request.form.get('code_user',   '').strip() or None
        license_num = request.form.get('license_num', '').strip() or None
        obs         = request.form.get('obs',         '').strip() or None

        # ── Hardware details (En stock only) ─────────────────────────────
        disque_dur        = request.form.get('disque_dur')        or None
        etat_clavier      = request.form.get('etat_clavier')      or None
        systeme_operateur = request.form.get('systeme_operateur') or None
        etat_ecran        = request.form.get('etat_ecran')        or None
        ram               = request.form.get('ram')               or None
        ports_usb         = request.form.get('ports_usb')         or None
        pave_tactile      = request.form.get('pave_tactile')      or None
        try:
            batterie = int(request.form.get('batterie', 0))
        except (ValueError, TypeError):
            batterie = None

        insert_item(
            slug, model_name, fan, sn, statut,
            username, code_user, license_num, obs,
            disque_dur, etat_clavier, systeme_operateur,
            etat_ecran, batterie, ram, ports_usb,
            pave_tactile=pave_tactile,
            type_systeme=type_systeme,
        )
        if statut == 'Affecter':
            item_id = get_db().execute('SELECT last_insert_rowid()').fetchone()[0]
            return redirect(url_for('inventory.discharge_document', item_id=item_id))
        return redirect(url_for('inventory.model_detail', slug=slug))

    return render_template('add_item.html', form_data={})


# ---------------------------------------------------------------------------
# Update / Edit computer
# ---------------------------------------------------------------------------

@inventory_bp.route('/edit/<int:db_id>', methods=['GET', 'POST'])
def edit_item(db_id):
    item = get_item_by_id(db_id)
    if not item:
        flash('❌ Ordinateur introuvable.', 'error')
        return redirect(url_for('inventory.index'))

    if request.method == 'POST':
        model_name = request.form.get('model_name', '').strip()
        statut     = request.form.get('statut', '').strip()
        slug       = model_name.lower().replace(' ', '-')
        type_systeme = request.form.get('type_systeme', '').strip() or None

        if statut == 'Affecter' and type_systeme not in {'PSAV3', 'StellOne'}:
            flash('Veuillez sélectionner un type de système valide.', 'error')
            form_data = dict(item)
            form_data.update(request.form)
            return render_template('edit_item.html', item=form_data)
        if statut != 'Affecter':
            type_systeme = None

        # ── FAN uniqueness check (excluding current item) ────────────────
        fan = request.form.get('fan', '').strip() or None
        if statut == 'Créé' and not fan:
            flash('Le numéro FAN est obligatoire pour un ordinateur créé.', 'error')
            form_data = dict(item)
            form_data.update(request.form)
            return render_template('edit_item.html', item=form_data)
        if fan and fan_exists(fan, exclude_id=db_id):
            flash(
                f'❌ Le numéro FAN « {fan} » existe déjà pour un autre ordinateur.',
                'error'
            )
            form_data = dict(request.form)
            form_data['id'] = db_id
            return render_template('edit_item.html', item=form_data)

        sn          = request.form.get('sn',          '').strip() or None
        username    = request.form.get('username',    '').strip() or None
        code_user   = request.form.get('code_user',   '').strip() or None
        license_num = request.form.get('license_num', '').strip() or None
        obs         = request.form.get('obs',         '').strip() or None

        # ── Hardware & system details ────────────────────────────────────
        disque_dur        = request.form.get('disque_dur')        or None
        etat_clavier      = request.form.get('etat_clavier')      or None
        systeme_operateur = request.form.get('systeme_operateur') or None
        etat_ecran        = request.form.get('etat_ecran')        or None
        ram               = request.form.get('ram')               or None
        ports_usb         = request.form.get('ports_usb')         or None
        pave_tactile      = request.form.get('pave_tactile')      or None
        try:
            batterie_raw = request.form.get('batterie')
            batterie = int(batterie_raw) if batterie_raw is not None and batterie_raw != '' else None
        except (ValueError, TypeError):
            batterie = None

        if item.get('statut') in {'Free', 'Créé'} and statut == 'Affecter':
            disque_dur = disque_dur or 'Oui'
            etat_clavier = etat_clavier or 'Oui'
            systeme_operateur = systeme_operateur or 'Oui'
            etat_ecran = etat_ecran or 'Oui'
            ram = ram or 'Oui'
            ports_usb = ports_usb or 'Toutes'
            pave_tactile = pave_tactile or 'Oui'
            batterie = batterie if batterie is not None else 100

        update_item(
            db_id, slug, model_name, fan, sn, statut,
            username, code_user, license_num, obs,
            disque_dur, etat_clavier, systeme_operateur,
            etat_ecran, batterie, ram, ports_usb,
            pave_tactile=pave_tactile,
            type_systeme=type_systeme,
        )
        if statut in {'Affecter', 'Utilisation hors domaine'} and (
            item.get('statut') not in {'Affecter', 'Utilisation hors domaine'}
            or item.get('username') != username or item.get('code_user') != code_user
        ):
            get_db().execute('UPDATE inventory SET assignment_number = assignment_number + 1 WHERE id = ?', (db_id,))
            get_db().commit()
        flash('✅ Ordinateur mis à jour avec succès.', 'success')
        if item.get('statut') == 'Affecter' and statut == 'En stock':
            get_db().execute('UPDATE inventory SET last_recipient = ? WHERE id = ?', (item.get('username'), db_id))
            get_db().commit()
            return redirect(url_for('inventory.restitution_document', item_id=db_id))
        if statut in {'Affecter', 'Utilisation hors domaine'} and item.get('statut') != statut:
            return redirect(url_for('inventory.discharge_document', item_id=db_id))
        return redirect(url_for('inventory.model_detail', slug=slug))

    return render_template('edit_item.html', item=item)


# ---------------------------------------------------------------------------
# Delete computer
# ---------------------------------------------------------------------------

@inventory_bp.route('/delete/<int:db_id>', methods=['POST'])
def delete_item(db_id):
    slug = delete_item_by_id(db_id)
    if slug:
        return redirect(url_for('inventory.model_detail', slug=slug))
    return redirect(url_for('inventory.index'))


@inventory_bp.route('/delete-batch', methods=['POST'])
def delete_batch():
    ids = [int(value) for value in request.form.getlist('ids') if value.isdigit()]
    slugs = delete_items_batch(ids)
    return redirect(url_for('inventory.model_detail', slug=slugs[0]) if len(slugs) == 1 else url_for('inventory.index'))


@inventory_bp.route('/export/excel')
def export_excel():
    records = get_all_inventory()
    selected_ids = {int(value) for value in request.args.getlist('ids') if value.isdigit()}
    if selected_ids:
        records = [record for record in records if record['id'] in selected_ids]
    counts = {}
    for record in records:
        if record.get('statut'):
            counts[record['statut']] = counts.get(record['statut'], 0) + 1
    total = len(records)
    wb = Workbook()
    ws = wb.active
    ws.title = 'Inventaire'
    ws.merge_cells('A1:Q1')
    ws['A1'] = 'PSA STELLANTIS'
    ws['A1'].font = Font(name='Aptos Display', size=20, bold=True, color='FFFFFF')
    ws['A1'].fill = PatternFill('solid', fgColor='17365D')
    ws['A1'].alignment = Alignment(horizontal='center', vertical='center')
    ws.row_dimensions[1].height = 34
    ws.merge_cells('A2:Q2')
    ws['A2'] = "Rapport d'inventaire parc IT"
    ws['A2'].font = Font(size=14, bold=True, color='17365D')
    ws['A2'].alignment = Alignment(horizontal='center')
    ws.merge_cells('A3:Q3')
    ws['A3'] = f'Date : {date.today().strftime("%d/%m/%Y")}'
    ws['A3'].alignment = Alignment(horizontal='right')
    ws.merge_cells('A4:Q4')
    ws['A4'] = 'Ordinateurs sélectionnés' if selected_ids else 'Inventaire complet du parc informatique'
    fields = [
        ('model_name', 'Modèle'), ('fan', 'Numéro FAN'), ('sn', 'SN'),
        ('statut', 'Statut'), ('username', 'Utilisateur'), ('code_user', 'Code User'),
        ('license_num', 'Licence'), ('obs', 'Observations'), ('disque_dur', 'Disque dur'),
        ('ram', 'RAM'), ('etat_clavier', 'Clavier'), ('etat_ecran', 'Écran'),
        ('systeme_operateur', 'Système opérateur'), ('ports_usb', 'Ports USB'),
        ('batterie', 'Batterie (%)'), ('pave_tactile', 'Pavé tactile'), ('id', 'ID'),
    ]
    headers = [label for _, label in fields]
    header_row = 6
    for col, label in enumerate(headers, 1):
        cell = ws.cell(header_row, col, label)
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='2874A6')
        cell.alignment = Alignment(horizontal='center')
    thin = Side(style='thin', color='AAB7B8')
    for record in records:
        values = [record.get(field) if record.get(field) is not None else '' for field, _ in fields]
        ws.append(values)
    for row in ws.iter_rows(min_row=header_row, max_row=ws.max_row, min_col=1, max_col=len(headers)):
        for cell in row:
            cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
            if cell.row > header_row and cell.row % 2 == 1:
                cell.fill = PatternFill('solid', fgColor='F2F6FA')
    for col, (_, label) in enumerate(fields, 1):
        ws.column_dimensions[get_column_letter(col)].width = max(16, min(30, len(label) + 4))
    ws.freeze_panes = 'A7'
    ws.auto_filter.ref = f'A{header_row}:Q{ws.max_row}'

    summary = wb.create_sheet('Résumé')
    summary.merge_cells('A1:B1')
    summary['A1'] = 'Résumé de l’inventaire'
    summary['A1'].font = Font(size=16, bold=True, color='FFFFFF')
    summary['A1'].fill = PatternFill('solid', fgColor='17365D')
    summary['A1'].alignment = Alignment(horizontal='center')
    for col, label in enumerate(['Status', 'Total'], 1):
        cell = summary.cell(3, col, label)
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='2874A6')
    statuses = ['En stock', 'Affecter', 'Créé', 'Utilisation hors domaine', 'Free']
    for status in statuses:
        summary.append([status, counts.get(status, 0)])
    summary.append(['Total général', total])
    for row in summary.iter_rows(min_row=3, max_row=summary.max_row, min_col=1, max_col=2):
        for cell in row:
            cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
    summary['A9'].font = Font(bold=True)
    summary['B9'].font = Font(bold=True)
    summary.column_dimensions['A'].width = 32
    summary.column_dimensions['B'].width = 16
    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return send_file(output, as_attachment=True, download_name='rapport_inventaire_it.xlsx', mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
