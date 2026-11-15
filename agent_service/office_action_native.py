"""Pilot-only WPS object-model actions on isolated copies.

This is native Office automation, not a UI click adapter. Disk inspection never
writes Office files; only the owned native document may perform and save actions.
The driver seam exists for offline counterexamples, not as production evidence.
"""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re

from lxml import etree as ET

from . import office_edit as edit
from . import office_source

W = edit.W
S = edit.S
OPS = {'xlsx_sort', 'xlsx_filter', 'word_table_align'}


class ActionError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.safe_code = code


def _require(value, code='office_action_invalid'):
    if not value:
        raise ActionError(code)


def _hash(path):
    path = Path(path)
    _require(path.is_absolute() and not office_source._linked(path)
             and path.is_file() and 0 < path.stat().st_size <= 20_000_000,
             'office_action_path_invalid')
    return sha256(path.read_bytes()).hexdigest()


def _write(path, value):
    with Path(path).open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _canonical(node):
    # Prefix/attribute order are serializer choices; preserve every actual node,
    # attribute and text value, including all formatting properties.
    return (node.tag, tuple(sorted(node.attrib.items())), node.text or '',
            tuple(_canonical(child) for child in node), node.tail or '')


def _xml(data):
    _require(b'<!DOCTYPE' not in data and b'<!ENTITY' not in data)
    return ET.fromstring(data, ET.XMLParser(resolve_entities=False, no_network=True))


def validate_step(step):
    _require(type(step) is dict and set(step) == {'id', 'source', 'op', 'args'})
    for key in ('id', 'source'):
        _require(type(step[key]) is str and bool(re.fullmatch(r'[\w.-]{1,128}', step[key])))
    op, args = step['op'], step['args']
    _require(op in OPS and type(args) is dict)
    if op == 'word_table_align':
        _require(set(args) == {'table_index', 'alignment'} and type(args['table_index']) is int
                 and 0 <= args['table_index'] < 128 and args['alignment'] in {'left', 'center', 'right'})
    else:
        fields = {'sheet', 'range', 'key', 'order', 'header'} if op == 'xlsx_sort' else {'sheet', 'range', 'field', 'value'}
        _require(set(args) == fields and type(args['sheet']) is str and 0 < len(args['sheet']) <= 31)
        _require(type(args['range']) is str and bool(re.fullmatch(r'[A-Z]{1,2}[1-9][0-9]{0,2}:[A-Z]{1,2}[1-9][0-9]{0,2}', args['range'])))
        from openpyxl.utils.cell import range_boundaries
        c1, r1, c2, r2 = range_boundaries(args['range'])
        _require(1 <= c1 <= c2 <= 12 and 1 <= r1 < r2 <= 201)
        field = args['key'] if op == 'xlsx_sort' else args['field']
        _require(type(field) is str and bool(re.fullmatch(r'[A-Z]{1,2}', field))
                 and c1 <= __import__('openpyxl').utils.cell.column_index_from_string(field) <= c2)
        if op == 'xlsx_sort':
            _require(args['order'] in {'ascending', 'descending'} and type(args['header']) is bool)
        else:
            _require(type(args['value']) is str and 0 < len(args['value']) <= 300
                     and not any(ord(c) < 32 for c in args['value']))
    return deepcopy(step)


def _field(args, key):
    from openpyxl.utils.cell import column_index_from_string, range_boundaries
    return column_index_from_string(args[key]) - range_boundaries(args['range'])[0] + 1


def _validate_proof(proof, path, step):
    if step['op'] == 'word_table_align':
        expected = {'native': 'KWPS', 'alignment': {'left': 0, 'center': 1, 'right': 2}[step['args']['alignment']],
                    'content_and_merge': True}
    else:
        # JSON uses string keys. Normalize at the recording boundary as well.
        hidden = {str(k): v for k, v in inspect(path, step)['hidden'].items()}
        expected = {'native': 'KET', 'all_values_and_formulas': True, 'hidden': hidden}
    _require(proof == expected, 'office_action_native_proof_invalid')


def _source(record, step):
    _require(type(record) is dict and set(record) == {'id', 'path', 'sha256'})
    _require(record['id'] == step['source'] and type(record['sha256']) is str)
    path = Path(record['path'])
    _require(path.suffix.casefold() == ('.docx' if step['op'].startswith('word') else '.xlsx'))
    _require(_hash(path) == record['sha256'], 'office_action_source_changed')
    return path


def _style(cell):
    # Resolve style IDs into actual components; numbering changes alone are safe.
    flags = tuple(bool(getattr(cell._style, name, 0)) for name in ('quotePrefix', 'pivotButton'))
    return (cell.number_format, (tuple(_canonical(getattr(cell, name).to_tree()) for name in
                  ('font', 'fill', 'border', 'alignment', 'protection')), flags))


def _style_xml_guard(parts):
    allowed = {'numFmtId', 'fontId', 'fillId', 'borderId', 'xfId', 'quotePrefix', 'pivotButton',
               'applyNumberFormat', 'applyFont', 'applyFill', 'applyBorder', 'applyAlignment', 'applyProtection'}
    flags = {name for name in allowed if name.startswith('apply')} | {'quotePrefix', 'pivotButton'}
    tree = _xml(parts['xl/styles.xml'])
    for collection in ('cellXfs', 'cellStyleXfs'):
        for xf in tree.findall(f'{{{S}}}{collection}/{{{S}}}xf'):
            _require(set(xf.attrib) <= allowed, 'office_action_unknown_xf_attribute')
            for name in flags & set(xf.attrib):
                _require(xf.get(name) in {'0', '1', 'true', 'false'}, 'office_action_xf_flag_invalid')
            _require(all(child.tag in {f'{{{S}}}alignment', f'{{{S}}}protection'} for child in xf),
                     'office_action_unknown_xf_child')


def _named_style_flags(parts):
    # openpyxl reconstructs NamedStyle components but drops these two xf flags.
    tree = _xml(parts['xl/styles.xml'])
    xfs = tree.find(f'{{{S}}}cellStyleXfs')
    result = {}
    _, named_flags = _xf_flags(parts)
    for named in tree.findall(f'{{{S}}}cellStyles/{{{S}}}cellStyle'):
        index = int(named.get('xfId'))
        _require(xfs is not None and 0 <= index < len(xfs) and named.get('name') not in result)
        result[named.get('name')] = named_flags[index]
    return result


def _xf_flags(parts):
    """Resolve flags independently of openpyxl's lossy StyleArray conversion."""
    tree = _xml(parts['xl/styles.xml'])
    flags = ('applyNumberFormat', 'applyFont', 'applyFill', 'applyBorder',
             'applyAlignment', 'applyProtection', 'quotePrefix', 'pivotButton')
    def signature(xf):
        # Missing apply* is distinct from an explicit disabling instruction.
        # quotePrefix/pivotButton have established false defaults.
        return tuple((name, None if name.startswith('apply') and name not in xf.attrib
                      else xf.get(name, '0') in {'1', 'true'}) for name in flags)
    named = [signature(xf) for xf in tree.findall(f'{{{S}}}cellStyleXfs/{{{S}}}xf')]
    cells = []
    for xf in tree.findall(f'{{{S}}}cellXfs/{{{S}}}xf'):
        parent = xf.get('xfId')
        _require(parent is None or (parent.isdigit() and int(parent) < len(named)))
        cells.append((signature(xf), None if parent is None else named[int(parent)]))
    return cells, named


def _cell(cell):
    return (cell.value, cell.data_type, *_style(cell),
            cell.hyperlink.target if cell.hyperlink else None,
            (cell.comment.text, cell.comment.author) if cell.comment else None)


def _xml_cells(parts, name):
    strings = list(_xml(parts['xl/sharedStrings.xml'])) if 'xl/sharedStrings.xml' in parts else []
    result = {}
    styles, _ = _xf_flags(parts)
    for cell in _xml(parts[name]).findall(f'{{{S}}}sheetData/{{{S}}}row/{{{S}}}c'):
        address = cell.attrib.pop('r')
        index = int(cell.attrib.pop('s', '0'))
        _require(0 <= index < len(styles))
        kind = cell.get('t', 'n')
        if kind in {'s', 'inlineStr'}:
            if kind == 's':
                text = deepcopy(strings[int(cell.find(f'{{{S}}}v').text)])
                cell.remove(cell.find(f'{{{S}}}v'))
            else:
                text = cell.find(f'{{{S}}}is')
                cell.remove(text)
            text.tag = f'{{{S}}}is'
            for node in text.iter():
                node.attrib.pop('{http://www.w3.org/XML/1998/namespace}space', None)
            cell.set('t', 'inlineStr')
            cell.append(text)
        elif kind == 'n':
            cell.attrib.pop('t', None)
        if cell.find(f'{{{S}}}f') is not None:
            cache = cell.find(f'{{{S}}}v')
            if cache is not None:
                cell.remove(cache)
        result[address] = (_canonical(cell), styles[index])
    return result


def _dimensions(sheet, parts, sheet_part):
    result = {}
    styles, _ = _xf_flags(parts)
    tree = _xml(parts[sheet_part])
    raw = {}
    for node in tree.findall(f'{{{S}}}sheetData/{{{S}}}row'):
        raw[('row', int(node.get('r')))] = int(node.get('s', '0'))
    from openpyxl.utils.cell import get_column_letter
    for node in tree.findall(f'{{{S}}}cols/{{{S}}}col'):
        raw[('column', get_column_letter(int(node.get('min'))))] = int(node.get('style', '0'))
    for kind, dimensions in [('row', sheet.row_dimensions), ('column', sheet.column_dimensions)]:
        for key, dim in dimensions.items():
            attrs = dict(dim)
            for attr in ('s', 'style', 'hidden'):
                attrs.pop(attr, None)
            # Hidden state is independently compared below for rows; columns
            # are never changed and therefore retain it here.
            if kind == 'column':
                attrs['hidden'] = bool(dim.hidden)
            if attrs or dim.has_style:
                index = raw.get((kind, key), 0)
                _require(0 <= index < len(styles))
                result[(kind, key)] = (attrs, _style(dim), styles[index])
    return result


def inspect(path, step):
    """Read-only bounded package inspection; no COM, saves or output creation."""
    validate_step(step)
    parts = edit._parts(Path(path))
    if step['op'] == 'word_table_align':
        body = _xml(parts['word/document.xml']).find(f'{{{W}}}body')
        _require(body is not None)
        tables = list(body.iter(f'{{{W}}}tbl'))
        _require(0 < len(tables) <= 128 and step['args']['table_index'] < len(tables))
        indent = tables[step['args']['table_index']].find(f'{{{W}}}tblPr/{{{W}}}tblInd')
        _require(indent is None or (indent.attrib == {f'{{{W}}}w': '0', f'{{{W}}}type': 'dxa'} and len(indent) == 0),
                 'office_action_nonzero_table_indent_unsupported')
        return {'parts': parts, 'body': body, 'tables': tables}
    from openpyxl import load_workbook
    from openpyxl.utils.cell import range_boundaries
    _style_xml_guard(parts)
    book = load_workbook(path, data_only=False, keep_links=False)
    try:
        _require(1 <= len(book.worksheets) <= 8)
        name = step['args']['sheet']
        _require(name in book.sheetnames)
        signatures, dimensions = {}, {}
        sheet_parts = edit._sheet_parts(parts)
        for sheet in book:
            _require(sheet.max_row <= 201 and sheet.max_column <= 12)
            raw = _xml_cells(parts, sheet_parts[sheet.title])
            signatures[sheet.title] = {cell.coordinate: (*_cell(cell), raw.get(cell.coordinate)) for row in sheet for cell in row}
            dimensions[sheet.title] = _dimensions(sheet, parts, sheet_parts[sheet.title])
        sheet = book[name]
        c1, r1, c2, r2 = range_boundaries(step['args']['range'])
        _require(r2 <= sheet.max_row and c2 <= sheet.max_column)
        _require(not sheet.merged_cells.ranges and not sheet.tables and not sheet.protection.sheet,
                 'office_action_sheet_unsupported')
        rows = [[signatures[name][sheet.cell(r, c).coordinate] for c in range(c1, c2 + 1)] for r in range(r1, r2 + 1)]
        hidden = {r: bool(sheet.row_dimensions[r].hidden) for r in range(1, sheet.max_row + 1)}
        if step['op'] == 'xlsx_filter':
            # This WPS build extends partial AutoFilter ranges to UsedRange.
            # Require approval of the whole bounded area, including total rows;
            # never discover the enlarged write scope by performing the action.
            _require(step['args']['range'] == sheet.calculate_dimension(),
                     'office_action_filter_full_used_range_required')
            values = [row[_field(step['args'], 'field') - 1][0] for row in rows[1:]]
            _require(all(value is None or type(value) is str for value in values),
                     'office_action_filter_type_unsupported')
            _require(not any(type(value) is str and value != step['args']['value']
                             and value.casefold() == step['args']['value'].casefold() for value in values),
                     'office_action_filter_case_ambiguous')
        if step['op'] == 'xlsx_sort':
            _require(not any(cell[1] == 'f' for row in rows for cell in row), 'office_action_sort_formula_unsupported')
            _require(not any(hidden.values()) and not sheet.auto_filter.ref, 'office_action_sort_filter_unsupported')
            values = [row[_field(step['args'], 'key') - 1][0] for row in rows[int(step['args']['header']):]]
            # Exact deterministic semantics first; no locale/case/blank coercion.
            _require(values and (all(type(v) in (int, float) for v in values)
                                 or all(type(v) is str and v.isascii() for v in values)),
                     'office_action_sort_key_unsupported')
            _require(len(set(values)) == len(values), 'office_action_sort_ties_unsupported')
        raw_flags = _named_style_flags(parts)
        named = [(style.name, style.builtinId, style.hidden, getattr(style, 'customBuiltin', None),
                  _style(style), raw_flags[style.name]) for style in book._named_styles]
        return {'parts': parts, 'cells': signatures, 'rows': rows, 'hidden': hidden, 'dimensions': dimensions, 'named_styles': named,
                'sheet_part': edit._sheet_parts(parts)[name], 'bounds': (c1, r1, c2, r2)}
    finally:
        book.close()


def _package_equal(before, after, changed, *, filter_scope=None):
    _require(set(before) == set(after), 'office_action_package_members_changed')
    for name in before:
        if name in changed or before[name] == after[name]:
            continue
        if name.endswith('.xml') or name.endswith('.rels'):
            a, b = _xml(before[name]), _xml(after[name])
            # A save may update these metadata values, but never remove fields.
            if name == 'docProps/core.xml':
                for tree in (a, b):
                    for child in tree:
                        if ET.QName(child).localname in {'modified', 'lastModifiedBy', 'revision'}:
                            child.text = ''
            if name == 'docProps/custom.xml':
                record_name = 'KSOTemplateDocerSaveRecord'
                old = [node for node in a if node.get('name') == record_name]
                new = [node for node in b if node.get('name') == record_name]
                _require(len(old) <= 1 and len(new) <= 1)
                if not old and new:
                    import base64
                    node = new[0]
                    pids = [int(item.get('pid')) for item in a]
                    _require(len(pids) == len(set(pids)) and all(2 <= pid <= 2_147_483_646 for pid in pids))
                    _require(node.tag == '{http://schemas.openxmlformats.org/officeDocument/2006/custom-properties}property'
                             and node.attrib == {'fmtid': '{D5CDD505-2E9C-101B-9397-08002B2CF9AE}',
                                                'pid': str(max(pids, default=1) + 1), 'name': record_name}
                             and len(node) == 1 and not (node.text or '').strip())
                    child = node[0]
                    _require(child.tag == '{http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes}lpwstr'
                             and not child.attrib and len(child) == 0 and type(child.text) is str
                             and 1 <= len(child.text) <= 4096 and not (child.tail or '').strip())
                    def unique(pairs):
                        value = {}
                        for key, item in pairs:
                            _require(key not in value, 'office_action_save_record_invalid')
                            value[key] = item
                        return value
                    try:
                        data = base64.b64decode(child.text, validate=True)
                        _require(base64.b64encode(data).decode('ascii') == child.text)
                        record = json.loads(data.decode('utf-8'), object_pairs_hook=unique)
                    except (ValueError, UnicodeError) as exc:
                        raise ActionError('office_action_save_record_invalid') from exc
                    _require(type(record) is dict and set(record) == {'hdid', 'userId'}
                             and type(record['hdid']) is str and re.fullmatch(r'[0-9A-Fa-f]{32}', record['hdid'])
                             and type(record['userId']) is str and re.fullmatch(r'[0-9]{1,20}', record['userId']),
                             'office_action_save_record_invalid')
                    b.remove(node)
                for tree in (a, b):
                    for child in tree:
                        if child.get('name') == 'KSOProductBuildVer':
                            _require(len(child) == 1 and ET.QName(child[0]).localname == 'lpwstr'
                                     and bool(re.fullmatch(r'[0-9]{4}-[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+', child[0].text or '')))
                            child[0].text = ''
            if name == 'docProps/app.xml':
                for tree in (a, b):
                    for child in tree:
                        if child.tag in {f'{{http://schemas.openxmlformats.org/officeDocument/2006/extended-properties}}{field}'
                                         for field in ('Words', 'Characters', 'CharactersWithSpaces')}:
                            _require(not child.attrib and len(child) == 0 and bool(re.fullmatch(r'[0-9]{1,8}', child.text or ''))
                                     and int(child.text) <= 20_000_000, 'office_action_document_statistics_invalid')
                            child.text = ''  # Derived counts; document XML is independently preserved in full.
                        if ET.QName(child).localname == 'Application' and (child.text or '').startswith('WPS Office_'):
                            match = re.fullmatch(r'(WPS Office_)[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+(_[0-9A-Fa-f-]{36})', child.text)
                            _require(match is not None)
                            child.text = match[1] + match[2]
            if name == 'word/styles.xml':
                for tree in (a, b):
                    for node in tree.findall(f'{{{W}}}latentStyles/{{{W}}}lsdException'):
                        if node.get(f'{{{W}}}name') in {'Default Paragraph Font', 'Normal Table'}:
                            flag = node.get(f'{{{W}}}qFormat')
                            _require(flag is None or flag == '1')
                            node.attrib.pop(f'{{{W}}}qFormat', None)
                    for style in tree.findall(f'{{{W}}}style'):
                        label = style.find(f'{{{W}}}name')
                        if label is not None and (style.get(f'{{{W}}}type'), label.get(f'{{{W}}}val')) in {
                                ('character', 'Default Paragraph Font'), ('table', 'Normal Table')}:
                            flags = style.findall(f'{{{W}}}qFormat')
                            _require(len(flags) <= 1 and all(not flag.attrib and len(flag) == 0 for flag in flags))
                            for flag in flags:
                                style.remove(flag)
            if name == 'word/settings.xml':
                old, new = (tree.find(f'{{{W}}}rsids') for tree in (a, b))
                if old is not None or new is not None:
                    _require(old is not None and new is not None and old.attrib == new.attrib)
                    _require(len(old) <= len(new) <= len(old) + 8)
                    roots = [[node for node in tree if node.tag == f'{{{W}}}rsidRoot'] for tree in (old, new)]
                    _require(len(roots[0]) <= 1 and [_canonical(x) for x in roots[0]] == [_canonical(x) for x in roots[1]])
                    mappings = []
                    for tree in (old, new):
                        ids = {}
                        for node in tree:
                            if node.tag == f'{{{W}}}rsidRoot':
                                continue
                            _require(node.tag == f'{{{W}}}rsid' and node.get(f'{{{W}}}val') not in ids)
                            ids[node.get(f'{{{W}}}val')] = _canonical(node)
                        mappings.append(ids)
                    _require(all(key in mappings[1] and mappings[1][key] == value for key, value in mappings[0].items()))
                    for node in new:
                        if node.tag == f'{{{W}}}rsidRoot':
                            continue
                        _require(node.tag == f'{{{W}}}rsid' and set(node.attrib) == {f'{{{W}}}val'}
                                 and bool(re.fullmatch(r'[0-9A-F]{8}', node.get(f'{{{W}}}val'))) and len(node) == 0)
                    a.remove(old)
                    b.remove(new)
            if name == 'xl/styles.xml':
                # Resolved cell/row/column/named styles are checked separately.
                # Keep differential/custom table styles and extension semantics.
                for tree in (a, b):
                    for child in list(tree):
                        if ET.QName(child).localname in {'numFmts', 'fonts', 'fills', 'borders', 'cellStyleXfs', 'cellXfs'}:
                            tree.remove(child)
                        elif child.tag == f'{{{S}}}cellStyles':
                            for style in child:
                                style.attrib.pop('xfId', None)
            if name == 'xl/workbook.xml':
                if filter_scope is not None:
                    sheet, area = filter_scope
                    for tree in (a, b):
                        names = tree.find(f'{{{S}}}definedNames')
                        if names is None:
                            continue
                        sheets = tree.findall(f'{{{S}}}sheets/{{{S}}}sheet')
                        index = [item.get('name') for item in sheets].index(sheet)
                        found = [item for item in names if item.get('name') == '_xlnm._FilterDatabase'
                                 and item.get('localSheetId') == str(index)]
                        _require(len(found) <= 1)
                        for item in found:
                            _require(item.attrib == {'name': '_xlnm._FilterDatabase', 'localSheetId': str(index), 'hidden': '1'}
                                     and item.text in {sheet + '!' + area, "'" + sheet.replace("'", "''") + "'!" + area}
                                     and len(item) == 0, 'office_action_filter_database_mismatch')
                            names.remove(item)
                        if len(names) == 0 and not names.attrib and not (names.text or '').strip():
                            tree.remove(names)
                for tree in (a, b):
                    for node in tree.iter():
                        if node.tag == '{http://schemas.microsoft.com/office/spreadsheetml/2010/11/ac}absPath':
                            _require(bool(re.fullmatch(r'[A-Za-z]:\\[^\r\n]*\\', node.get('url', ''))))
                            node.set('url', '')
                        if node.tag == f'{{{S}}}workbookView':
                            for key in ('windowWidth', 'windowHeight'):
                                if key in node.attrib:
                                    _require(node.get(key).isdigit())
                                    node.set(key, '')
            _require(_canonical(a) == _canonical(b), 'office_action_package_changed:' + name)
        else:
            _require(False, 'office_action_package_changed:' + name)


def _strip_sheet(tree, *, filter_action, sort_action=False):
    for child in list(tree):
        if (filter_action and child.tag == f'{{{S}}}autoFilter') or (sort_action and child.tag == f'{{{S}}}sortState'):
            tree.remove(child)
    for node in tree.iter():
        if filter_action and node.tag == f'{{{S}}}sheetPr' and 'filterMode' in node.attrib:
            _require(node.get('filterMode') in {'0', '1'})
            node.attrib.pop('filterMode')
        if node.tag in {f'{{{S}}}row', f'{{{S}}}col'}:
            node.attrib.pop('s', None)
            node.attrib.pop('style', None)
        if node.tag == f'{{{S}}}selection':
            for attr in ('activeCell', 'sqref'):
                node.attrib.pop(attr, None)
    data = tree.find(f'{{{S}}}sheetData')
    if data is not None:
        for row in list(data):
            for cell in list(row):
                row.remove(cell)
            if filter_action:
                row.attrib.pop('hidden', None)
            # Empty row nodes introduced only to represent filter visibility.
            if set(row.attrib) == {'r'}:
                data.remove(row)
    return tree


def validate_result(before_path, after_path, step):
    """Independent disk proof of the entire permitted change, including styles."""
    before, after = inspect(before_path, step), inspect(after_path, step)
    args = step['args']
    if step['op'] == 'word_table_align':
        _package_equal(before['parts'], after['parts'], {'word/document.xml'})
        a, b = _xml(before['parts']['word/document.xml']), _xml(after['parts']['word/document.xml'])
        table = list(b.iter(f'{{{W}}}tbl'))[args['table_index']]
        prop = table.find(f'{{{W}}}tblPr')
        jc = None if prop is None else prop.find(f'{{{W}}}jc')
        _require(jc is not None and jc.attrib == {f'{{{W}}}val': args['alignment']} and len(jc) == 0, 'office_action_alignment_mismatch')
        original = list(a.iter(f'{{{W}}}tbl'))[args['table_index']]
        old_prop = original.find(f'{{{W}}}tblPr')
        # Apply the ONE allowed property to the expected tree, preserving order
        # of every other property and all table/text/merge structures.
        if old_prop is None:
            old_prop = ET.Element(f'{{{W}}}tblPr')
            original.insert(0, old_prop)
        old_jc = old_prop.find(f'{{{W}}}jc')
        if old_jc is not None:
            old_prop.remove(old_jc)
        index = list(prop).index(jc)
        indent = old_prop.find(f'{{{W}}}tblInd')
        if indent is not None and prop.find(f'{{{W}}}tblInd') is None:
            _require(indent.attrib == {f'{{{W}}}w': '0', f'{{{W}}}type': 'dxa'} and len(indent) == 0)
            old_prop.remove(indent)
        old_prop.insert(index, deepcopy(jc))
        old_rows, new_rows = original.findall(f'{{{W}}}tr'), table.findall(f'{{{W}}}tr')
        _require(len(old_rows) == len(new_rows))
        for old_row, new_row in zip(old_rows, new_rows):
            old_ex, new_ex = old_row.find(f'{{{W}}}tblPrEx'), new_row.find(f'{{{W}}}tblPrEx')
            if old_ex is None and new_ex is not None:
                inherited = old_prop.find(f'{{{W}}}tblCellMar')
                _require(not new_ex.attrib and len(new_ex) == 1 and new_ex[0].tag == f'{{{W}}}tblCellMar'
                         and inherited is not None and len(inherited) == 4
                         and {node.tag for node in inherited} == {f'{{{W}}}{side}' for side in ('top', 'left', 'bottom', 'right')}
                         and all(set(node.attrib) == {f'{{{W}}}w', f'{{{W}}}type'} and len(node) == 0 for node in inherited)
                         and _canonical(new_ex[0]) == _canonical(inherited), 'office_action_inherited_margin_changed')
                old_row.insert(list(new_row).index(new_ex), deepcopy(new_ex))
            new_pr = new_row.find(f'{{{W}}}trPr')
            new_jc = None if new_pr is None else new_pr.find(f'{{{W}}}jc')
            if new_jc is None:
                continue  # Canonical comparison below still preserves old jc.
            _require(new_jc.attrib == {f'{{{W}}}val': args['alignment']} and len(new_jc) == 0)
            old_pr = old_row.find(f'{{{W}}}trPr')
            if old_pr is None:
                old_pr = ET.Element(f'{{{W}}}trPr')
                old_row.insert(list(new_row).index(new_pr), old_pr)
            previous = old_pr.find(f'{{{W}}}jc')
            if previous is not None:
                old_pr.remove(previous)
            old_pr.insert(list(new_pr).index(new_jc), deepcopy(new_jc))
        _require(_canonical(a) == _canonical(b), 'office_action_word_preservation_failed')
        return {'op': step['op'], 'alignment': args['alignment']}
    name = before['sheet_part']
    _require(name == after['sheet_part'])
    sheets = set(edit._sheet_parts(before['parts']).values())
    from openpyxl.utils.cell import absolute_coordinate
    scope = (args['sheet'], absolute_coordinate(args['range'])) if step['op'] == 'xlsx_filter' else None
    _package_equal(before['parts'], after['parts'], sheets | {'xl/sharedStrings.xml'}, filter_scope=scope)
    _require(before['dimensions'] == after['dimensions'] and before['named_styles'] == after['named_styles'],
             'office_action_dimension_or_named_style_changed')
    is_filter = step['op'] == 'xlsx_filter'
    for sheet_part in sheets:
        target = sheet_part == name
        a, b = (_strip_sheet(_xml(item['parts'][sheet_part]), filter_action=target and is_filter,
                            sort_action=target and not is_filter) for item in (before, after))
        _require(_canonical(a) == _canonical(b), 'office_action_sheet_format_changed')
    expected = deepcopy(before['cells'])
    c1, r1, c2, r2 = before['bounds']
    if not is_filter:
        from openpyxl.utils.cell import get_column_letter
        header = int(args['header'])
        ordered = sorted(before['rows'][header:], key=lambda row: row[_field(args, 'key') - 1][0], reverse=args['order'] == 'descending')
        for r, row in enumerate(ordered, r1 + header):
            for c, cell in enumerate(row, c1):
                expected[args['sheet']][f'{get_column_letter(c)}{r}'] = cell
        _require(before['hidden'] == after['hidden'], 'office_action_row_visibility_changed')
    else:
        tree = _xml(after['parts'][name])
        filt = tree.find(f'{{{S}}}autoFilter')
        _require(filt is not None and filt.get('ref') == args['range'], 'office_action_filter_mismatch')
        _require(set(filt.attrib) <= {'ref', '{http://www.wps.cn/officeDocument/2017/etCustomData}filterBottomFollowUsedRange'})
        follow = filt.get('{http://www.wps.cn/officeDocument/2017/etCustomData}filterBottomFollowUsedRange')
        _require(follow is None or follow == '0', 'office_action_filter_follow_range_unsupported')
        extensions = filt.findall(f'{{{S}}}extLst')
        _require(len(extensions) <= 1 and all(len(item) == 0 and not item.attrib and not (item.text or '').strip() for item in extensions))
        columns = [child for child in filt if child.tag != f'{{{S}}}extLst']
        _require(len(columns) == 1 and columns[0].tag == f'{{{S}}}filterColumn'
                 and columns[0].attrib == {'colId': str(_field(args, 'field') - 1)} and len(columns[0]) == 1)
        filters = columns[0].find(f'{{{S}}}filters')
        custom = columns[0].find(f'{{{S}}}customFilters')
        literal = (filters is not None and not filters.attrib and len(filters) == 1
                   and filters[0].tag == f'{{{S}}}filter' and filters[0].attrib == {'val': args['value']}
                   and len(filters[0]) == 0)
        equal = (custom is not None and not custom.attrib and len(custom) == 1
                 and custom[0].tag == f'{{{S}}}customFilter'
                 and custom[0].attrib == {'operator': 'equal', 'val': args['value']} and len(custom[0]) == 0)
        _require(literal or equal, 'office_action_filter_mismatch')
        expected_hidden = dict(before['hidden'])
        for r, row in enumerate(before['rows'][1:], r1 + 1):
            value = row[_field(args, 'field') - 1][0]
            _require(value is None or type(value) is str, 'office_action_filter_type_unsupported')
            expected_hidden[r] = value != args['value']
        _require(after['hidden'] == expected_hidden, 'office_action_filter_visibility_mismatch')
    _require(after['cells'] == expected, 'office_action_data_or_style_changed')
    return {'op': step['op'], 'sheet': args['sheet'], 'range': args['range'], 'preserved': True}


class WpsDriver:
    """No ROT/global attachment, no application Quit, no global calculation."""
    def run(self, path, step, *, readonly, check, intent=None):
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        owned = None
        bound = False
        guard = None
        try:
            check()
            word = step['op'] == 'word_table_align'
            app = win32com.client.DispatchEx('KWPS.Application' if word else 'KET.Application')
            collection = app.Documents if word else app.Workbooks
            # DispatchEx is insufficient isolation on versions that reuse an
            # application server. Never manipulate a server with existing docs.
            _require(int(collection.Count) == 0, 'office_action_application_not_isolated')
            app.Visible = True
            owned = (collection.Open(str(path), ReadOnly=readonly) if word else
                     collection.Open(str(path), UpdateLinks=0, ReadOnly=readonly))
            _require(Path(str(owned.FullName)).resolve() == path.resolve(), 'office_action_native_identity_mismatch')
            bound = True
            _require(int(collection.Count) == 1 and bool(owned.ReadOnly) == readonly,
                     'office_action_native_ownership_mismatch')
            from .office_action_guard import OfficeGuard
            guard = OfficeGuard(app, owned, path, word)
            original_check = check
            def check():
                original_check()
                guard.check()
            args = step['args']
            check()
            table = self._table(owned, path, step, check) if word else None
            if not readonly and step['op'] == 'xlsx_filter':
                actual = str(owned.Worksheets.Item(args['sheet']).UsedRange.Address).replace('$', '')
                _require(actual == args['range'], 'office_action_filter_native_used_range_mismatch')
            if not readonly:
                intent()
                check()
                if word:
                    table.Rows.Alignment = {'left': 0, 'center': 1, 'right': 2}[args['alignment']]
                else:
                    sheet = owned.Worksheets.Item(args['sheet'])
                    target = sheet.Range(args['range'])
                    if step['op'] == 'xlsx_sort':
                        key = target.Columns.Item(_field(args, 'key'))
                        target.Sort(Key1=key, Order1=1 if args['order'] == 'ascending' else 2,
                                    Header=1 if args['header'] else 2, MatchCase=True, Orientation=1)
                    else:
                        # Escape wildcards: the contract is exact literal text.
                        criterion = '=' + args['value'].replace('~', '~~').replace('*', '~*').replace('?', '~?')
                        target.AutoFilter(Field=_field(args, 'field'), Criteria1=criterion)
                check()
                _require(Path(str(owned.FullName)).resolve() == path.resolve())
                owned.Save()
            check()
            proof = self._read(owned, path, step, check)
            _require(Path(str(owned.FullName)).resolve() == path.resolve())
            return proof
        finally:
            try:
                if (owned is not None and bound and (guard is None or guard.untouched())
                        and Path(str(owned.FullName)).resolve() == path.resolve()):
                    owned.Close(False)
            finally:
                pythoncom.CoUninitialize()

    @staticmethod
    def _table(owned, path, step, check):
        observed = inspect(path, step)
        selected = observed['tables'][step['args']['table_index']]
        top = observed['body'].findall(f'{{{W}}}tbl')
        _require(selected in top, 'office_action_nested_target_unsupported')
        _require(int(owned.Tables.Count) == len(top), 'office_action_native_table_count_mismatch')
        result = owned.Tables.Item(top.index(selected) + 1)
        check()
        xml = str(result.Range.WordOpenXML).encode('utf-8')
        _require(len(xml) <= 4_000_000)
        package = _xml(xml)
        ns = 'http://schemas.microsoft.com/office/2006/xmlPackage'
        bodies = package.findall(f'{{{ns}}}part[@{{{ns}}}name="/word/document.xml"]/{{{ns}}}xmlData/{{{W}}}document/{{{W}}}body')
        _require(len(bodies) == 1)
        native_tables = bodies[0].findall(f'{{{W}}}tbl')
        _require(len(native_tables) == 1, 'office_action_native_table_identity_mismatch')
        expected, actual = ET.Element(f'{{{W}}}body'), ET.Element(f'{{{W}}}body')
        expected.append(deepcopy(selected))
        actual.append(deepcopy(native_tables[0]))
        _require(edit._word_native_semantics(expected) == edit._word_native_semantics(actual),
                 'office_action_native_table_identity_mismatch')
        check()
        return result

    @staticmethod
    def _read(owned, path, step, check):
        args = step['args']
        if step['op'] == 'word_table_align':
            observed = inspect(path, step)
            edit._native_complex_word(owned, observed['body'], check)
            actual = int(WpsDriver._table(owned, path, step, check).Rows.Alignment)
            _require(actual == {'left': 0, 'center': 1, 'right': 2}[args['alignment']], 'office_action_native_alignment_mismatch')
            return {'native': 'KWPS', 'alignment': actual, 'content_and_merge': True}
        from openpyxl import load_workbook
        book = load_workbook(path, data_only=False, keep_links=False)
        try:
            _require(int(owned.Sheets.Count) == int(owned.Worksheets.Count) == len(book.worksheets))
            for index, expected_sheet in enumerate(book, 1):
                check()
                actual_sheet = owned.Worksheets.Item(index)
                _require(str(actual_sheet.Name) == expected_sheet.title)
                _require(int(actual_sheet.Visible) == {'visible': -1, 'hidden': 0, 'veryHidden': 2}[expected_sheet.sheet_state])
                for row in expected_sheet:
                    for cell in row:
                        check()
                        actual = actual_sheet.Range(cell.coordinate)
                        _require(type(actual.HasFormula) is bool and actual.HasFormula == (cell.data_type == 'f'))
                        if cell.data_type == 'f':
                            _require(str(actual.Formula) == cell.value, 'office_action_native_formula_mismatch')
                        else:
                            _require(edit._equal_scalar(actual.Value2, cell.value), 'office_action_native_value_mismatch')
        finally:
            book.close()
        sheet = owned.Worksheets.Item(args['sheet'])
        observed = inspect(path, step)
        hidden = {}
        for r in observed['hidden']:
            check()
            value = sheet.Rows.Item(r).Hidden
            _require(type(value) is bool)
            hidden[r] = value
        _require(hidden == observed['hidden'], 'office_action_native_visibility_mismatch')
        if step['op'] == 'xlsx_filter':
            _require(bool(sheet.AutoFilterMode) and bool(sheet.FilterMode), 'office_action_native_filter_missing')
            filt = sheet.AutoFilter
            address = str(filt.Range.Address).replace('$', '')
            _require(address == args['range'])
            filters = filt.Filters
            for index in range(1, int(filters.Count) + 1):
                check()
                entry = filters.Item(index)
                _require(bool(entry.On) == (index == _field(args, 'field')))
                if entry.On:
                    criterion = '=' + args['value'].replace('~', '~~').replace('*', '~*').replace('?', '~?')
                    _require(str(entry.Criteria1) == criterion, 'office_action_native_filter_mismatch')
        return {'native': 'KET', 'all_values_and_formulas': True, 'hidden': {str(k): v for k, v in hidden.items()}}


class NativeBackend:
    """Explicit maintenance pilot only; new operations have no stable release."""
    def __init__(self, *, pilot=False, driver=None):
        _require(type(pilot) is bool)
        self.pilot = pilot
        self.driver = driver if driver is not None else WpsDriver()

    def execute(self, step, source_record, step_dir, stop=lambda: False):
        _require(self.pilot is True, 'office_action_pilot_required')
        step = validate_step(step)
        source = _source(source_record, step)
        inspect(source, step)
        root = Path(step_dir).resolve()
        _require(not office_source._linked(root), 'office_action_path_invalid')
        _require(root.is_dir() and not any((root / name).exists() for name in ('native-request.json', 'native-intent.json', 'native-outcome.json', 'native-output' + source.suffix.lower())), 'office_action_already_started')
        output = root / ('native-output' + source.suffix.lower())
        with output.open('xb') as stream:
            stream.write(source.read_bytes())
        spec = {'schema': 1, 'step': step, 'source': deepcopy(source_record), 'path': str(output)}
        _write(root / 'native-request.json', spec)
        def check():
            _require(not stop(), 'office_action_cancelled')
            _require(_hash(source) == source_record['sha256'], 'office_action_source_changed')
        def intent():
            check()
            _write(root / 'native-intent.json', {'schema': 1, 'request_sha256': sha256((root / 'native-request.json').read_bytes()).hexdigest(),
                                               'route': 'wps_object_model_pywin32'})
        try:
            check()
            native = self.driver.run(output, step, readonly=False, check=check, intent=intent)
            _require((root / 'native-intent.json').is_file(), 'office_action_intent_missing')
            check()
            preservation = validate_result(source, output, step)
            # A fresh read-only open is independent of the mutating COM object.
            readback = self.driver.run(output, step, readonly=True, check=check)
            check()
            _validate_proof(native, output, step)
            _validate_proof(readback, output, step)
            verification = {'schema': 1, 'step': step, 'source_sha256': source_record['sha256'],
                            'preservation': preservation, 'native': native, 'readback': readback,
                            'route': 'wps_object_model_pywin32'}
            receipt = {'path': str(output), 'sha256': _hash(output), 'verification': verification}
            _write(root / 'native-outcome.json', {'state': 'verified', 'receipt': receipt})
            return receipt
        except Exception as exc:
            _write(root / 'native-outcome.json', {'state': 'unknown' if (root / 'native-intent.json').exists() else 'failed',
                                                'code': getattr(exc, 'safe_code', 'office_action_native_failed')})
            raise

    def verify(self, step, source_record, step_dir, receipt):
        step = validate_step(step)
        source = _source(source_record, step)
        root = Path(step_dir).resolve()
        _require(type(receipt) is dict and set(receipt) in ({'path', 'sha256', 'verification'},
                 {'path', 'sha256', 'verification', 'claim_sha256'}))
        receipt = {key: value for key, value in receipt.items() if key != 'claim_sha256'}
        path = root / ('native-output' + source.suffix.lower())
        _require(receipt['path'] == str(path) and _hash(path) == receipt['sha256'])
        request = json.loads((root / 'native-request.json').read_text(encoding='utf-8'))
        _require(request == {'schema': 1, 'step': step, 'source': source_record, 'path': str(path)})
        intent = json.loads((root / 'native-intent.json').read_text(encoding='utf-8'))
        _require(intent == {'schema': 1, 'request_sha256': sha256((root / 'native-request.json').read_bytes()).hexdigest(),
                            'route': 'wps_object_model_pywin32'})
        outcome = json.loads((root / 'native-outcome.json').read_text(encoding='utf-8'))
        _require(outcome == {'state': 'verified', 'receipt': receipt})
        expected = receipt['verification']
        _require(expected['schema'] == 1 and expected['step'] == step and expected['source_sha256'] == source_record['sha256'])
        preservation = validate_result(source, path, step)
        def check():
            _require(_hash(source) == source_record['sha256'] and _hash(path) == receipt['sha256'])
        _require(expected == {'schema': 1, 'step': step, 'source_sha256': source_record['sha256'],
                              'preservation': preservation, 'native': expected['native'],
                              'readback': expected['readback'], 'route': 'wps_object_model_pywin32'})
        _validate_proof(expected['native'], path, step)
        _validate_proof(expected['readback'], path, step)
        check()
        return True
