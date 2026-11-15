"""Offline adversarial package/receipt proofs, never native acceptance evidence."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import zipfile

from lxml import etree as ET
from openpyxl import Workbook
from openpyxl.styles import PatternFill
import pytest

from agent_service import office_action_native as native


def xlsx(tmp_path):
    path = tmp_path / 'source.xlsx'
    book = Workbook()
    sheet = book.active
    sheet.title = 'Data'
    for row in [['Name', 'Amount', 'Keep'], ['beta', 20, 'B'], ['alpha', 10, 'A'], ['gamma', 30, 'C']]:
        sheet.append(row)
    sheet['A2'].fill = PatternFill('solid', fgColor='FFFF0000')
    sheet['B2'].number_format = '0.00'
    sheet['E1'] = '=SUM(B2:B4)'
    book.create_sheet('Other')['A1'] = 'protected'
    book.save(path)
    book.close()
    return path


def step(op='xlsx_sort', **args):
    defaults = {'sheet': 'Data', 'range': 'A1:C4', 'key': 'B', 'order': 'ascending', 'header': True}
    if op == 'xlsx_filter':
        defaults = {'sheet': 'Data', 'range': 'A1:E4', 'field': 'A', 'value': 'alpha'}
    if op == 'word_table_align':
        defaults = {'table_index': 0, 'alignment': 'center'}
    return {'id': 's1', 'source': 'input', 'op': op, 'args': dict(defaults, **args)}


def source(path):
    return {'id': 'input', 'path': str(path), 'sha256': sha256(path.read_bytes()).hexdigest()}


def rewrite(path, transform):
    with zipfile.ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    transform(parts)
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, value in parts.items():
            archive.writestr(name, value)


def mutate(path, action):
    def transform(parts):
        if action['op'] == 'word_table_align':
            tree = native._xml(parts['word/document.xml'])
            table = list(tree.iter(f'{{{native.W}}}tbl'))[action['args']['table_index']]
            prop = table.find(f'{{{native.W}}}tblPr')
            old = prop.find(f'{{{native.W}}}jc')
            if old is not None:
                prop.remove(old)
            ET.SubElement(prop, f'{{{native.W}}}jc', {f'{{{native.W}}}val': action['args']['alignment']})
            parts['word/document.xml'] = ET.tostring(tree)
            return
        key = 'xl/worksheets/sheet1.xml'
        tree = native._xml(parts[key])
        data = tree.find(f'{{{native.S}}}sheetData')
        if action['op'] == 'xlsx_sort':
            rows = list(data)[1:4]
            # Fixture's unique Amount keys sort to original rows 3,2,4.
            order = [rows[1], rows[0], rows[2]]
            if action['args']['order'] == 'descending':
                order.reverse()
            cells = [[deepcopy(c) for c in row if c.get('r')[0] in 'ABC'] for row in order]
            for row, replacement in zip(rows, cells):
                for cell in list(row):
                    if cell.get('r')[0] in 'ABC':
                        row.remove(cell)
                for cell in replacement:
                    cell.set('r', cell.get('r')[0] + row.get('r'))
                    row.append(cell)
        else:
            for row in list(data)[1:4]:
                if row.get('r') != '3':
                    row.set('hidden', '1')
            filt = ET.SubElement(tree, f'{{{native.S}}}autoFilter', {'ref': action['args']['range']})
            column = ET.SubElement(filt, f'{{{native.S}}}filterColumn', {'colId': '0'})
            filters = ET.SubElement(column, f'{{{native.S}}}filters')
            ET.SubElement(filters, f'{{{native.S}}}filter', {'val': 'alpha'})
        parts[key] = ET.tostring(tree)
    rewrite(path, transform)


class OfflineDriver:
    def __init__(self, *, fail=False):
        self.calls = []
        self.fail = fail

    def run(self, path, action, *, readonly, check, intent=None):
        self.calls.append(readonly)
        check()
        if not readonly:
            intent()
            if self.fail:
                raise RuntimeError('simulated ambiguous native failure')
            mutate(path, action)
        if action['op'] == 'word_table_align':
            return {'native': 'KWPS', 'alignment': {'left': 0, 'center': 1, 'right': 2}[action['args']['alignment']], 'content_and_merge': True}
        return {'native': 'KET', 'all_values_and_formulas': True,
                'hidden': {str(k): v for k, v in native.inspect(path, action)['hidden'].items()}}


def execute(tmp_path, op='xlsx_sort'):
    path = xlsx(tmp_path)
    folder = tmp_path / 'step'
    folder.mkdir()
    driver = OfflineDriver()
    backend = native.NativeBackend(pilot=True, driver=driver)
    action = step(op)
    record = source(path)
    receipt = backend.execute(action, record, folder)
    return path, folder, driver, backend, action, record, receipt


@pytest.mark.parametrize('op', ['xlsx_sort', 'xlsx_filter'])
def test_execute_and_offline_recovery(tmp_path, op):
    path, folder, driver, backend, action, record, receipt = execute(tmp_path, op)
    assert driver.calls == [False, True]
    assert backend.verify(action, record, folder, receipt) is True
    assert driver.calls == [False, True]  # Restart verification must not open COM.
    assert source(path) == record
    assert receipt['verification']['route'] == 'wps_object_model_pywin32'
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}
    assert backend.verify(action, record, folder, json.loads(json.dumps(receipt))) is True
    assert before == {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}


def test_pilot_required():
    backend = native.NativeBackend()
    with pytest.raises(native.ActionError, match='pilot_required'):
        backend.execute(None, None, None)


def test_nonpilot_verify_batch_receipt(tmp_path):
    _, folder, driver, _, action, record, receipt = execute(tmp_path)
    receipt['claim_sha256'] = 'a' * 64
    backend = native.NativeBackend(driver=driver)
    assert backend.verify(action, record, folder, receipt) is True
    assert driver.calls == [False, True]


@pytest.mark.parametrize('changes', [
    {'key': 2}, {'key': 'E'}, {'order': 'asc'}, {'header': 1},
    {'range': 'A1:C999'}, {'range': 'C1:A4'}, {'range': 'A1:C1'},
])
def test_scope_rejects_invalid_args(changes):
    with pytest.raises(native.ActionError):
        native.validate_step(step(**changes))


def test_preexisting_operation_not_replayed(tmp_path):
    _, folder, driver, backend, action, record, _ = execute(tmp_path)
    with pytest.raises(native.ActionError, match='already_started'):
        backend.execute(action, record, folder)
    assert driver.calls == [False, True]


def test_unknown_action_never_replayed(tmp_path):
    path = xlsx(tmp_path)
    folder = tmp_path / 'step'
    folder.mkdir()
    driver = OfflineDriver(fail=True)
    backend = native.NativeBackend(pilot=True, driver=driver)
    with pytest.raises(RuntimeError):
        backend.execute(step(), source(path), folder)
    assert json.loads((folder / 'native-outcome.json').read_text())['state'] == 'unknown'
    with pytest.raises(native.ActionError, match='already_started'):
        backend.execute(step(), source(path), folder)
    assert driver.calls == [False]


@pytest.mark.parametrize('kind', ['style', 'formula', 'other_sheet', 'outside', 'row_format'])
def test_preservation_rejects_unapproved_changes(tmp_path, kind):
    path, folder, _, _, action, _, receipt = execute(tmp_path)
    output = Path(receipt['path'])
    def corrupt(parts):
        key = 'xl/worksheets/sheet2.xml' if kind == 'other_sheet' else 'xl/worksheets/sheet1.xml'
        tree = native._xml(parts[key])
        if kind == 'style':
            tree.find(f'.//{{{native.S}}}c[@r="A3"]').set('s', '0')
        elif kind == 'formula':
            tree.find(f'.//{{{native.S}}}f').text = 'SUM(B2:B3)'
        elif kind == 'outside':
            tree.find(f'.//{{{native.S}}}c[@r="E1"]').set('s', '1')
        elif kind == 'row_format':
            tree.find(f'.//{{{native.S}}}row[@r="2"]').set('ht', '40')
        else:
            tree.find(f'.//{{{native.S}}}t').text = 'changed'
        parts[key] = ET.tostring(tree)
    rewrite(output, corrupt)
    with pytest.raises((native.ActionError, ValueError)):
        native.validate_result(path, output, action)


def test_formula_in_sort_range_rejected_before_native(tmp_path):
    path = xlsx(tmp_path)
    def corrupt(parts):
        tree = native._xml(parts['xl/worksheets/sheet1.xml'])
        cell = tree.find(f'.//{{{native.S}}}c[@r="B2"]')
        ET.SubElement(cell, f'{{{native.S}}}f').text = 'B3+1'
        parts['xl/worksheets/sheet1.xml'] = ET.tostring(tree)
    rewrite(path, corrupt)
    with pytest.raises(native.ActionError, match='sort_formula_unsupported'):
        native.inspect(path, step())


def test_filter_must_hide_exact_rows(tmp_path):
    path, _, _, _, action, _, receipt = execute(tmp_path, 'xlsx_filter')
    output = Path(receipt['path'])
    def corrupt(parts):
        tree = native._xml(parts['xl/worksheets/sheet1.xml'])
        tree.find(f'.//{{{native.S}}}row[@r="3"]').set('hidden', '1')
        parts['xl/worksheets/sheet1.xml'] = ET.tostring(tree)
    rewrite(output, corrupt)
    with pytest.raises(native.ActionError, match='visibility_mismatch'):
        native.validate_result(path, output, action)


@pytest.mark.parametrize('target', ['request', 'intent', 'outcome', 'receipt', 'proof'])
def test_recovery_rejects_evidence_tampering(tmp_path, target):
    _, folder, _, backend, action, record, receipt = execute(tmp_path)
    if target in {'request', 'intent', 'outcome'}:
        path = folder / ('native-' + target + '.json')
        value = json.loads(path.read_text())
        value['extra'] = True
        path.write_text(json.dumps(value))
    elif target == 'receipt':
        receipt['sha256'] = '0' * 64
    else:
        receipt['verification']['readback']['all_values_and_formulas'] = False
        (folder / 'native-outcome.json').write_text(json.dumps({'state': 'verified', 'receipt': receipt}))
    with pytest.raises(native.ActionError):
        backend.verify(action, record, folder, receipt)


def test_word_table_only_alignment_preserved(tmp_path):
    path = tmp_path / 'source.docx'
    xml = f'''<w:document xmlns:w="{native.W}"><w:body>
    <w:p><w:r><w:t>keep</w:t></w:r></w:p><w:tbl><w:tblPr/>
    <w:tblGrid><w:gridCol w:w="1000"/><w:gridCol w:w="1000"/></w:tblGrid>
    <w:tr><w:tc><w:tcPr/><w:p><w:r><w:t>text</w:t></w:r></w:p></w:tc>
    <w:tc><w:tcPr/><w:p/></w:tc></w:tr>
    <w:tr><w:tc><w:tcPr><w:gridSpan w:val="2"/></w:tcPr>
    <w:p><w:r><w:t>merged</w:t></w:r></w:p></w:tc></w:tr>
    </w:tbl><w:sectPr/></w:body></w:document>'''
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('[Content_Types].xml', '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        archive.writestr('word/document.xml', xml)
    output = tmp_path / 'output.docx'
    output.write_bytes(path.read_bytes())
    action = step('word_table_align')
    mutate(output, action)
    assert native.validate_result(path, output, action)['alignment'] == 'center'
    def corrupt(parts):
        tree = native._xml(parts['word/document.xml'])
        tree.find(f'.//{{{native.W}}}t').text = 'altered'
        parts['word/document.xml'] = ET.tostring(tree)
    rewrite(output, corrupt)
    with pytest.raises(native.ActionError, match='word_preservation_failed'):
        native.validate_result(path, output, action)


@pytest.mark.parametrize('scenario', ['readonly', 'write', 'existing', 'wrong_path', 'wrong_readonly'])
def test_native_driver_never_closes_other_documents(tmp_path, monkeypatch, scenario):
    import sys
    from types import SimpleNamespace, ModuleType
    from agent_service import office_action_guard
    class NoopGuard:
        def __init__(self, *args): pass
        def check(self): pass
        def untouched(self): return True
    monkeypatch.setattr(office_action_guard, 'OfficeGuard', NoopGuard)
    path = xlsx(tmp_path)
    events = []
    readonly = scenario != 'write'
    owned = SimpleNamespace(FullName=str(tmp_path / 'other.xlsx') if scenario == 'wrong_path' else str(path),
                            ReadOnly=not readonly if scenario == 'wrong_readonly' else readonly,
                            Close=lambda save: events.append(('close', save)),
                            Save=lambda: events.append(('save',)))
    target = SimpleNamespace(Columns=SimpleNamespace(Item=lambda key: key),
                             Sort=lambda **kwargs: events.append(('sort', kwargs)))
    owned.Worksheets = SimpleNamespace(Item=lambda name: SimpleNamespace(Range=lambda address: target))
    class Collection:
        opened = False

        @property
        def Count(self):
            return 1 if self.opened or scenario == 'existing' else 0

        def Open(self, name, **kwargs):
            self.opened = True
            events.append(('open', name, kwargs))
            return owned
    app = SimpleNamespace(Workbooks=Collection(), Visible=False,
                          Quit=lambda: pytest.fail('global Quit forbidden'))
    client = ModuleType('win32com.client')
    client.DispatchEx = lambda progid: app
    package = ModuleType('win32com')
    package.client = client
    monkeypatch.setitem(sys.modules, 'win32com', package)
    monkeypatch.setitem(sys.modules, 'win32com.client', client)
    monkeypatch.setitem(sys.modules, 'pythoncom', SimpleNamespace(CoInitialize=lambda: events.append(('init',)),
                                                               CoUninitialize=lambda: events.append(('uninit',))))
    monkeypatch.setattr(native.WpsDriver, '_read', staticmethod(lambda *a: {'test': True}))
    driver = native.WpsDriver()
    if scenario in {'existing', 'wrong_path', 'wrong_readonly'}:
        with pytest.raises(native.ActionError):
            driver.run(path, step(), readonly=readonly, check=lambda: None, intent=lambda: events.append(('intent',)))
    else:
        driver.run(path, step(), readonly=readonly, check=lambda: None, intent=lambda: events.append(('intent',)))
    assert events[-1] == ('uninit',)
    if scenario in {'existing', 'wrong_path'}:
        assert not any(e[0] == 'close' for e in events)
    else:
        assert ('close', False) in events
    assert any(e[0] == 'save' for e in events) == (scenario == 'write')
    if scenario == 'write':
        assert [e[0] for e in events].index('intent') < [e[0] for e in events].index('sort')


def test_word_top_level_mapping_with_nested_content(tmp_path):
    from types import SimpleNamespace
    path = tmp_path / 'nested.docx'
    paragraph = '<w:p><w:r><w:t>cell</w:t></w:r></w:p>'
    inner = '<w:tbl><w:tblPr/><w:tblGrid><w:gridCol w:w="1000"/></w:tblGrid><w:tr><w:tc><w:tcPr/>' + paragraph + '</w:tc></w:tr></w:tbl>'
    outer = '<w:tbl><w:tblPr/><w:tblGrid><w:gridCol w:w="1000"/></w:tblGrid><w:tr><w:tc><w:tcPr/>' + paragraph + inner + '<w:p/></w:tc></w:tr></w:tbl>'
    xml = f'<w:document xmlns:w="{native.W}"><w:body>{outer}</w:body></w:document>'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('[Content_Types].xml', '<Types/>')
        archive.writestr('word/document.xml', xml)
    pkg = 'http://schemas.microsoft.com/office/2006/xmlPackage'
    native_xml = f'<pkg:package xmlns:pkg="{pkg}"><pkg:part pkg:name="/word/document.xml"><pkg:xmlData>{xml}</pkg:xmlData></pkg:part></pkg:package>'
    table = SimpleNamespace(Range=SimpleNamespace(WordOpenXML=native_xml))
    calls = []
    def item(index):
        calls.append(index)
        return table
    owned = SimpleNamespace(Tables=SimpleNamespace(Count=1, Item=item))
    assert native.WpsDriver._table(owned, path, step('word_table_align'), lambda: None) is table
    assert calls == [1]
    with pytest.raises(native.ActionError, match='nested_target_unsupported'):
        native.WpsDriver._table(owned, path, step('word_table_align', table_index=1), lambda: None)
    table.Range.WordOpenXML = native_xml.replace('cell', 'wrong')
    with pytest.raises(native.ActionError, match='table_identity_mismatch'):
        native.WpsDriver._table(owned, path, step('word_table_align'), lambda: None)


@pytest.mark.parametrize('mutation', ['version', 'bad_version', 'user_property', 'style_reindex', 'font_change', 'dxf_change', 'column_style', 'other_filter', 'rich_string', 'formula_cache', 'formula_attribute'])
def test_save_normalization_has_narrow_semantic_boundaries(tmp_path, mutation):
    path = xlsx(tmp_path)
    custom = b'''<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties" xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">
    <property name="KSOProductBuildVer" pid="2" fmtid="fixed"><vt:lpwstr>2052-12.1.0.29161</vt:lpwstr></property>
    <property name="UserNote" pid="3" fmtid="fixed"><vt:lpwstr>keep</vt:lpwstr></property></Properties>'''
    rewrite(path, lambda parts: parts.update({'docProps/custom.xml': custom}))
    output = tmp_path / 'normalized.xlsx'
    output.write_bytes(path.read_bytes())
    action = step()
    mutate(output, action)
    def transform(parts):
        if mutation in {'version', 'bad_version', 'user_property'}:
            tree = native._xml(parts['docProps/custom.xml'])
            if mutation == 'user_property':
                tree[1][0].text = 'lost'
            else:
                tree[0][0].text = '2052-12.1.0.29690' if mutation == 'version' else 'arbitrary'
            parts['docProps/custom.xml'] = ET.tostring(tree)
        elif mutation in {'style_reindex', 'font_change', 'dxf_change'}:
            tree = native._xml(parts['xl/styles.xml'])
            if mutation == 'dxf_change':
                ET.SubElement(tree, f'{{{native.S}}}dxfs', {'count': '1'})
            elif mutation == 'font_change':
                tree.find(f'{{{native.S}}}fonts/{{{native.S}}}font/{{{native.S}}}sz').set('val', '33')
            else:
                fonts = tree.find(f'{{{native.S}}}fonts')
                original = list(fonts)
                for font in original:
                    fonts.remove(font)
                for font in reversed(original):
                    fonts.append(font)
                for xf in tree.findall(f'.//{{{native.S}}}xf'):
                    if xf.get('fontId') is not None:
                        xf.set('fontId', str(len(original) - 1 - int(xf.get('fontId'))))
            parts['xl/styles.xml'] = ET.tostring(tree)
        else:
            key = 'xl/worksheets/sheet2.xml' if mutation == 'other_filter' else 'xl/worksheets/sheet1.xml'
            tree = native._xml(parts[key])
            if mutation == 'column_style':
                cols = ET.Element(f'{{{native.S}}}cols')
                ET.SubElement(cols, f'{{{native.S}}}col', {'min': '1', 'max': '1', 'style': '1'})
                tree.insert(0, cols)
            elif mutation == 'other_filter':
                ET.SubElement(tree, f'{{{native.S}}}autoFilter', {'ref': 'A1:A2'})
            elif mutation == 'rich_string':
                text = tree.find(f'.//{{{native.S}}}c[@r="A2"]/{{{native.S}}}is')
                old = text[0]
                text.remove(old)
                run = ET.SubElement(text, f'{{{native.S}}}r')
                prop = ET.SubElement(run, f'{{{native.S}}}rPr')
                ET.SubElement(prop, f'{{{native.S}}}b')
                run.append(old)
            else:
                formula = tree.find(f'.//{{{native.S}}}f')
                if mutation == 'formula_attribute':
                    formula.set('ca', '1')
                else:
                    formula.getparent().find(f'{{{native.S}}}v').text = '54'
            parts[key] = ET.tostring(tree)
    rewrite(output, transform)
    if mutation in {'version', 'style_reindex', 'formula_cache'}:
        assert native.validate_result(path, output, action)['preserved'] is True
    else:
        with pytest.raises(native.ActionError):
            native.validate_result(path, output, action)


def test_filter_partial_scope_is_rejected_before_any_native_intent(tmp_path):
    path = xlsx(tmp_path)
    folder = tmp_path / 'partial'
    folder.mkdir()
    driver = OfflineDriver()
    backend = native.NativeBackend(pilot=True, driver=driver)
    with pytest.raises(native.ActionError, match='full_used_range_required'):
        backend.execute(step('xlsx_filter', range='A1:C4'), source(path), folder)
    assert driver.calls == []
    assert list(folder.iterdir()) == []


@pytest.mark.parametrize('change', ['exact', 'second_condition', 'not_equal', 'wrong_column', 'extension', 'follow_range', 'database_range', 'user_name'])
def test_wps_custom_filter_is_exactly_one_approved_predicate(tmp_path, change):
    path, _, _, _, action, _, receipt = execute(tmp_path, 'xlsx_filter')
    output = Path(receipt['path'])
    def transform(parts):
        tree = native._xml(parts['xl/worksheets/sheet1.xml'])
        filt = tree.find(f'{{{native.S}}}autoFilter')
        filt.set('{http://www.wps.cn/officeDocument/2017/etCustomData}filterBottomFollowUsedRange', '1' if change == 'follow_range' else '0')
        col = filt[0]
        if change == 'wrong_column':
            col.set('colId', '1')
        col.remove(col[0])
        custom = ET.SubElement(col, f'{{{native.S}}}customFilters')
        ET.SubElement(custom, f'{{{native.S}}}customFilter', {'operator': 'notEqual' if change == 'not_equal' else 'equal', 'val': 'alpha'})
        if change == 'second_condition':
            ET.SubElement(custom, f'{{{native.S}}}customFilter', {'operator': 'equal', 'val': 'beta'})
        ext = ET.SubElement(filt, f'{{{native.S}}}extLst')
        if change == 'extension':
            ET.SubElement(ext, f'{{{native.S}}}ext', {'uri': 'unapproved'})
        parts['xl/worksheets/sheet1.xml'] = ET.tostring(tree)
        tree = native._xml(parts['xl/workbook.xml'])
        names = tree.find(f'{{{native.S}}}definedNames')
        if names is None:
            names = ET.SubElement(tree, f'{{{native.S}}}definedNames')
        name = ET.SubElement(names, f'{{{native.S}}}definedName', {'name': '_xlnm._FilterDatabase', 'localSheetId': '0', 'hidden': '1'})
        name.text = 'Data!$A$1:$E$3' if change == 'database_range' else 'Data!$A$1:$E$4'
        if change == 'user_name':
            ET.SubElement(names, f'{{{native.S}}}definedName', {'name': 'UNAPPROVED'}).text = 'Data!$A$1'
        parts['xl/workbook.xml'] = ET.tostring(tree)
    rewrite(output, transform)
    if change == 'exact':
        assert native.validate_result(path, output, action)['preserved'] is True
    else:
        with pytest.raises(native.ActionError):
            native.validate_result(path, output, action)


@pytest.mark.parametrize('change', ['exact', 'row_wrong', 'nested_wrong', 'row_format', 'nonzero_indent',
                                    'margin_exact', 'margin_wrong', 'margin_extra', 'margin_existing'])
def test_word_alignment_semantics_preserve_nested_and_nonzero_indents(tmp_path, change):
    path = tmp_path / 'source.docx'
    w = native.W
    p = '<w:p><w:r><w:t>kept</w:t></w:r></w:p>'
    inner = '<w:tbl><w:tblPr><w:jc w:val="right"/></w:tblPr><w:tblGrid><w:gridCol w:w="1000"/></w:tblGrid><w:tr><w:tc><w:tcPr/>' + p + '</w:tc></w:tr></w:tbl>'
    outer = '<w:tbl><w:tblPr><w:tblInd w:w="' + ('20' if change == 'nonzero_indent' else '0') + '" w:type="dxa"/></w:tblPr><w:tblGrid><w:gridCol w:w="1000"/></w:tblGrid><w:tr><w:tc><w:tcPr/>' + p + inner + '<w:p/></w:tc></w:tr></w:tbl>'
    margins = '<w:tblCellMar><w:top w:w="0" w:type="dxa"/><w:left w:w="108" w:type="dxa"/><w:bottom w:w="0" w:type="dxa"/><w:right w:w="108" w:type="dxa"/></w:tblCellMar>'
    if change.startswith('margin_'):
        outer = outer.replace('</w:tblPr>', margins + '</w:tblPr>', 1)
    if change == 'margin_existing':
        outer = outer.replace('<w:tr>', '<w:tr><w:tblPrEx>' + margins + '</w:tblPrEx>', 1)
    xml = f'<w:document xmlns:w="{w}"><w:body>{outer}</w:body></w:document>'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('[Content_Types].xml', '<Types/>')
        archive.writestr('word/document.xml', xml)
    output = tmp_path / 'output.docx'
    output.write_bytes(path.read_bytes())
    action = step('word_table_align')
    mutate(output, action)
    def transform(parts):
        tree = native._xml(parts['word/document.xml'])
        table = list(tree.iter(f'{{{w}}}tbl'))[0]
        prop = table.find(f'{{{w}}}tblPr')
        prop.remove(prop.find(f'{{{w}}}tblInd'))
        for row in table.findall(f'{{{w}}}tr'):
            if change.startswith('margin_'):
                ex = row.find(f'{{{w}}}tblPrEx')
                if ex is None:
                    ex = ET.Element(f'{{{w}}}tblPrEx')
                    ex.append(deepcopy(prop.find(f'{{{w}}}tblCellMar')))
                    row.insert(0, ex)
                if change in {'margin_wrong', 'margin_existing'}:
                    ex[0][0].set(f'{{{w}}}w', '1')
                if change == 'margin_extra':
                    ET.SubElement(ex, f'{{{w}}}jc', {f'{{{w}}}val': 'center'})
            rowprop = ET.Element(f'{{{w}}}trPr')
            ET.SubElement(rowprop, f'{{{w}}}jc', {f'{{{w}}}val': 'right' if change == 'row_wrong' else 'center'})
            if change == 'row_format':
                ET.SubElement(rowprop, f'{{{w}}}cantSplit')
            row.insert(1 if row.find(f'{{{w}}}tblPrEx') is not None else 0, rowprop)
        if change == 'nested_wrong':
            list(tree.iter(f'{{{w}}}tbl'))[1].find(f'{{{w}}}tblPr/{{{w}}}jc').set(f'{{{w}}}val', 'left')
        parts['word/document.xml'] = ET.tostring(tree)
    rewrite(output, transform)
    if change in {'exact', 'margin_exact'}:
        assert native.validate_result(path, output, action)['alignment'] == 'center'
    else:
        with pytest.raises(native.ActionError):
            native.validate_result(path, output, action)


@pytest.mark.parametrize('change', ['gallery_flag', 'actual_font', 'other_style_flag', 'valid_rsid', 'lost_rsid'])
def test_word_gallery_and_revision_metadata_do_not_hide_format_changes(change):
    w = native.W
    style = f'<w:styles xmlns:w="{w}"><w:style w:type="character" w:styleId="3"><w:name w:val="Default Paragraph Font"/><w:rPr><w:b/></w:rPr></w:style><w:style w:type="paragraph" w:styleId="9"><w:name w:val="UserStyle"/></w:style></w:styles>'
    settings = f'<w:settings xmlns:w="{w}"><w:rsids><w:rsid w:val="00112233"/></w:rsids></w:settings>'
    before = {'word/styles.xml': style.encode(), 'word/settings.xml': settings.encode()}
    after = dict(before)
    if change in {'valid_rsid', 'lost_rsid'}:
        tree = native._xml(after['word/settings.xml'])
        rsids = tree[0]
        if change == 'lost_rsid':
            rsids.remove(rsids[0])
        ET.SubElement(rsids, f'{{{w}}}rsid', {f'{{{w}}}val': 'AABBCCDD'})
        after['word/settings.xml'] = ET.tostring(tree)
    else:
        tree = native._xml(after['word/styles.xml'])
        selected = tree[1] if change == 'other_style_flag' else tree[0]
        ET.SubElement(selected, f'{{{w}}}qFormat')
        if change == 'actual_font':
            selected.find(f'{{{w}}}rPr').remove(selected.find(f'{{{w}}}rPr')[0])
        after['word/styles.xml'] = ET.tostring(tree)
    if change in {'gallery_flag', 'valid_rsid'}:
        native._package_equal(before, after, set())
    else:
        with pytest.raises(native.ActionError):
            native._package_equal(before, after, set())


@pytest.mark.parametrize('flag', ['quotePrefix', 'pivotButton', 'applyNumberFormat', 'applyFont',
                                 'applyFill', 'applyBorder', 'applyAlignment', 'applyProtection'])
@pytest.mark.parametrize('scope', ['cell', 'row', 'column', 'named'])
def test_semantic_style_flags_are_preserved_everywhere(tmp_path, flag, scope):
    from openpyxl import load_workbook
    from openpyxl.styles import NamedStyle, Font
    path = xlsx(tmp_path)
    book = load_workbook(path)
    sheet = book['Data']
    if scope == 'row':
        sheet.row_dimensions[2].font = Font(bold=True)
    elif scope == 'column':
        sheet.column_dimensions['C'].font = Font(italic=True)
    elif scope == 'named':
        book.add_named_style(NamedStyle(name='UserNamed'))
    book.save(path)
    book.close()
    output = tmp_path / 'output.xlsx'
    output.write_bytes(path.read_bytes())
    action = step()
    mutate(output, action)
    def transform(parts):
        styles = native._xml(parts['xl/styles.xml'])
        sheetxml = native._xml(parts['xl/worksheets/sheet1.xml'])
        if scope == 'cell':
            index = int(sheetxml.find(f'.//{{{native.S}}}c[@r="A3"]').get('s', '0'))
            target = styles.find(f'{{{native.S}}}cellXfs')[index]
        elif scope in {'row', 'column'}:
            node = (sheetxml.find(f'.//{{{native.S}}}row[@r="2"]') if scope == 'row'
                    else sheetxml.find(f'{{{native.S}}}cols/{{{native.S}}}col'))
            index = int(node.get('s' if scope == 'row' else 'style'))
            target = styles.find(f'{{{native.S}}}cellXfs')[index]
        else:
            named = styles.find(f'{{{native.S}}}cellStyles')[-1]
            target = styles.find(f'{{{native.S}}}cellStyleXfs')[int(named.get('xfId'))]
        target.set(flag, '1')
        parts['xl/styles.xml'] = ET.tostring(styles)
    rewrite(output, transform)
    with pytest.raises(native.ActionError):
        native.validate_result(path, output, action)


@pytest.mark.parametrize('scope', ['cellXfs', 'cellStyleXfs'])
def test_unknown_xf_semantics_fail_before_native(tmp_path, scope):
    path = xlsx(tmp_path)
    def transform(parts):
        tree = native._xml(parts['xl/styles.xml'])
        tree.find(f'{{{native.S}}}{scope}')[0].set('futureMeaning', '1')
        parts['xl/styles.xml'] = ET.tostring(tree)
    rewrite(path, transform)
    with pytest.raises(native.ActionError, match='unknown_xf_attribute'):
        native.inspect(path, step())


def test_non_target_protected_sheet_cannot_disable_unlocked_cell(tmp_path):
    from openpyxl import load_workbook
    from openpyxl.styles import Protection
    path = xlsx(tmp_path)
    book = load_workbook(path)
    book['Other'].protection.sheet = True
    book['Other']['A1'].protection = Protection(locked=False)
    book.save(path)
    book.close()
    output = tmp_path / 'output.xlsx'
    output.write_bytes(path.read_bytes())
    action = step()
    mutate(output, action)
    def transform(parts):
        sheet = native._xml(parts['xl/worksheets/sheet2.xml'])
        index = int(sheet.find(f'.//{{{native.S}}}c[@r="A1"]').get('s'))
        styles = native._xml(parts['xl/styles.xml'])
        xf = styles.find(f'{{{native.S}}}cellXfs')[index]
        assert xf.get('applyProtection') == '1'
        xf.set('applyProtection', '0')
        parts['xl/styles.xml'] = ET.tostring(styles)
    rewrite(output, transform)
    with pytest.raises(native.ActionError, match='data_or_style_changed'):
        native.validate_result(path, output, action)


def test_apply_flags_normalize_boolean_spelling_but_not_missing(tmp_path):
    path = xlsx(tmp_path)
    def enable(parts):
        tree = native._xml(parts['xl/styles.xml'])
        tree.find(f'{{{native.S}}}cellXfs')[0].set('applyProtection', '1')
        parts['xl/styles.xml'] = ET.tostring(tree)
    rewrite(path, enable)
    output = tmp_path / 'output.xlsx'
    output.write_bytes(path.read_bytes())
    action = step()
    mutate(output, action)
    def normalize(parts):
        tree = native._xml(parts['xl/styles.xml'])
        tree.find(f'{{{native.S}}}cellXfs')[0].set('applyProtection', 'true')
        parts['xl/styles.xml'] = ET.tostring(tree)
    rewrite(output, normalize)
    assert native.validate_result(path, output, action)['preserved'] is True
    def remove(parts):
        tree = native._xml(parts['xl/styles.xml'])
        tree.find(f'{{{native.S}}}cellXfs')[0].attrib.pop('applyProtection')
        parts['xl/styles.xml'] = ET.tostring(tree)
    rewrite(output, remove)
    with pytest.raises(native.ActionError):
        native.validate_result(path, output, action)


@pytest.mark.parametrize('field', ['Words', 'Characters', 'CharactersWithSpaces'])
@pytest.mark.parametrize('change', ['derived', 'negative', 'huge', 'extra_attribute', 'other_property'])
def test_only_three_bounded_derived_word_statistics_may_change(field, change):
    ns = 'http://schemas.openxmlformats.org/officeDocument/2006/extended-properties'
    before = {'docProps/app.xml': f'<Properties xmlns="{ns}"><{field}>16</{field}><Pages>1</Pages></Properties>'.encode()}
    tree = native._xml(before['docProps/app.xml'])
    tree[0].text = {'derived': '30', 'negative': '-1', 'huge': '999999999', 'extra_attribute': '30', 'other_property': '30'}[change]
    if change == 'extra_attribute':
        tree[0].set('unknown', '1')
    if change == 'other_property':
        tree[1].text = '2'
    after = {'docProps/app.xml': ET.tostring(tree)}
    if change == 'derived':
        native._package_equal(before, after, set())
    else:
        with pytest.raises(native.ActionError):
            native._package_equal(before, after, set())


@pytest.mark.parametrize('change', ['exact', 'bad_pid', 'bad_fmtid', 'extra_json', 'bad_hdid', 'bad_user', 'extra_attribute', 'existing_changed'])
def test_wps_new_save_record_is_bounded_and_never_overwrites_user_metadata(change):
    import base64
    ns = 'http://schemas.openxmlformats.org/officeDocument/2006/custom-properties'
    vt = 'http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes'
    fmtid = '{D5CDD505-2E9C-101B-9397-08002B2CF9AE}'
    a = ET.Element(f'{{{ns}}}Properties', nsmap={None: ns, 'vt': vt})
    old = ET.SubElement(a, f'{{{ns}}}property', {'fmtid': fmtid, 'pid': '2', 'name': 'UserNote'})
    ET.SubElement(old, f'{{{vt}}}lpwstr').text = 'keep'
    record = {'hdid': '0' * 32, 'userId': '12345'}
    if change == 'extra_json':
        record['extra'] = True
    if change == 'bad_hdid':
        record['hdid'] = 'not_hex'
    if change == 'bad_user':
        record['userId'] = '-1'
    b = deepcopy(a)
    node = ET.SubElement(b, f'{{{ns}}}property', {'fmtid': 'invalid' if change == 'bad_fmtid' else fmtid,
                         'pid': '4' if change == 'bad_pid' else '3', 'name': 'KSOTemplateDocerSaveRecord'})
    ET.SubElement(node, f'{{{vt}}}lpwstr').text = base64.b64encode(json.dumps(record).encode()).decode()
    if change == 'extra_attribute':
        node.set('unknown', '1')
    if change == 'existing_changed':
        a.append(deepcopy(node))
        node[0].text = base64.b64encode(json.dumps({'hdid': '1' * 32, 'userId': '12345'}).encode()).decode()
    before, after = {'docProps/custom.xml': ET.tostring(a)}, {'docProps/custom.xml': ET.tostring(b)}
    if change == 'exact':
        native._package_equal(before, after, set())
    else:
        with pytest.raises(native.ActionError):
            native._package_equal(before, after, set())
