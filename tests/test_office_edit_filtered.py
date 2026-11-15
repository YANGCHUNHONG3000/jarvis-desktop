"""Filtered Office edit sources: precise local-name validation and preservation."""
from copy import deepcopy
from pathlib import Path
from types import ModuleType, SimpleNamespace
import sys
import zipfile

from lxml import etree as ET
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
import pytest

from agent_service import office_edit as edit


def rewrite(path, transform):
    parts = edit._parts(path)
    transform(parts)
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, data in parts.items():
            archive.writestr(name, data)


def fixture(tmp_path, title='预算'):
    path = tmp_path / 'filtered.xlsx'
    book = Workbook()
    sheet = book.active
    sheet.title = title
    for row in [['项目', '金额', '状态'], ['笔', 24, '待修改'], ['纸张', 30, '保留'], [None, '=SUM(B2:B3)', None]]:
        sheet.append(row)
    sheet['B2'].font = Font(bold=True)
    sheet['B2'].fill = PatternFill('solid', fgColor='FFEEEE00')
    sheet['B2'].number_format = '0.00'
    sheet.auto_filter.ref = 'A1:C4'
    sheet.auto_filter.add_filter_column(0, ['笔'])
    sheet.auto_filter.add_sort_condition('B2:B3')
    sheet.row_dimensions[3].hidden = True
    sheet.row_dimensions[4].hidden = True
    book.create_sheet('Other')['A1'] = 'keep'
    book.save(path)
    book.close()
    return path


def names(parts):
    tree = edit._xml(parts['xl/workbook.xml'])
    container = tree.find(f'{{{edit.S}}}definedNames')
    assert container is not None and len(container) == 1
    return tree, container, container[0]


@pytest.mark.parametrize('title', ['预算', "Budget O'Brien"])
def test_accept_only_matching_local_filter_name_and_preserve_every_other_member(tmp_path, title):
    path = fixture(tmp_path, title)
    original = path.read_bytes()
    observation = edit._observe(path, 'spreadsheet')
    assert edit._formula_expectations(observation)[0] == {(title, 'B4'): 54}
    root = tmp_path / 'input'
    root.mkdir()
    source = edit.snapshot_edit_source(path, root)
    spec = {'kind': 'spreadsheet', 'source_id': 'selected-edit', 'source_sha256': source['sha256'],
            'changes': [{'sheet': title, 'cell': 'C2', 'before': '待修改', 'after': '已续接'}]}
    edit._bind(spec, root)
    output = tmp_path / 'edited.xlsx'
    edit._make_copy(spec, root / 'source.xlsx', output)
    edit.verify_preservation(path, output, spec)
    before, after = edit._parts(path), edit._parts(output)
    sheet_part = edit._sheet_parts(before)[title]
    assert all(before[name] == after[name] for name in before if name != sheet_part)
    a, b = edit._xml(before[sheet_part]), edit._xml(after[sheet_part])
    assert ET.tostring(a.find(f'{{{edit.S}}}autoFilter')) == ET.tostring(b.find(f'{{{edit.S}}}autoFilter'))
    assert [row.get('hidden') for row in a.findall(f'{{{edit.S}}}sheetData/{{{edit.S}}}row')] == [row.get('hidden') for row in b.findall(f'{{{edit.S}}}sheetData/{{{edit.S}}}row')]
    book = load_workbook(output)
    assert book[title]['B2'].font.bold and book[title]['B2'].number_format == '0.00'
    assert book[title]['B4'].value == '=SUM(B2:B3)'
    assert book[title].auto_filter.ref == 'A1:C4'
    assert book[title].row_dimensions[3].hidden and book[title].row_dimensions[4].hidden
    book.close()
    assert path.read_bytes() == original


@pytest.mark.parametrize('kind', ['other_name', 'global', 'wrong_sheet', 'wrong_range', 'union', 'duplicate',
                                 'extra_attribute', 'not_hidden', 'child', 'no_filter', 'duplicate_filter', 'bad_filter_range'])
def test_reject_other_or_mismatched_defined_names(tmp_path, kind):
    path = fixture(tmp_path)
    def transform(parts):
        tree, container, node = names(parts)
        if kind == 'other_name':
            node.set('name', 'UserFormula')
        elif kind == 'global':
            node.attrib.pop('localSheetId')
        elif kind == 'wrong_sheet':
            node.set('localSheetId', '1')
        elif kind == 'wrong_range':
            node.text = "'预算'!$A$1:$C$3"
        elif kind == 'union':
            node.text += ",Other!$A$1"
        elif kind == 'duplicate':
            container.append(deepcopy(node))
        elif kind == 'extra_attribute':
            node.set('function', '1')
        elif kind == 'not_hidden':
            node.set('hidden', '0')
        elif kind == 'child':
            ET.SubElement(node, f'{{{edit.S}}}unknown')
        else:
            sheet = edit._xml(parts['xl/worksheets/sheet1.xml'])
            filt = sheet.find(f'{{{edit.S}}}autoFilter')
            if kind == 'no_filter':
                sheet.remove(filt)
            elif kind == 'duplicate_filter':
                sheet.append(deepcopy(filt))
            else:
                filt.set('ref', 'A1:XFD999999')
            parts['xl/worksheets/sheet1.xml'] = ET.tostring(sheet)
        parts['xl/workbook.xml'] = ET.tostring(tree)
    rewrite(path, transform)
    with pytest.raises((edit.EditError, ValueError)):
        edit._observe(path, 'spreadsheet')


def test_user_defined_name_rejected_even_without_formulas(tmp_path):
    path = fixture(tmp_path)
    def transform(parts):
        tree, _, node = names(parts)
        node.set('name', 'UserDefined')
        parts['xl/workbook.xml'] = ET.tostring(tree)
        sheet = edit._xml(parts['xl/worksheets/sheet1.xml'])
        cell = sheet.find(f'.//{{{edit.S}}}c[@r="B4"]')
        cell.remove(cell.find(f'{{{edit.S}}}f'))
        parts['xl/worksheets/sheet1.xml'] = ET.tostring(sheet)
    rewrite(path, transform)
    with pytest.raises(edit.EditError, match='formula_unsupported'):
        edit._observe(path, 'spreadsheet')


@pytest.mark.parametrize('target', ['workbook', 'hidden', 'sort', 'style', 'formula'])
def test_edit_preservation_still_rejects_unapproved_filter_assets(tmp_path, target):
    path = fixture(tmp_path)
    root = tmp_path / 'input'
    root.mkdir()
    source = edit.snapshot_edit_source(path, root)
    spec = {'kind': 'spreadsheet', 'source_id': 'selected-edit', 'source_sha256': source['sha256'],
            'changes': [{'sheet': '预算', 'cell': 'C2', 'before': '待修改', 'after': '已续接'}]}
    output = tmp_path / 'edited.xlsx'
    edit._make_copy(spec, root / 'source.xlsx', output)
    def corrupt(parts):
        if target == 'workbook':
            tree, _, node = names(parts)
            node.text = "'预算'!$A$1:$C$3"
            parts['xl/workbook.xml'] = ET.tostring(tree)
            return
        tree = edit._xml(parts['xl/worksheets/sheet1.xml'])
        if target == 'hidden':
            tree.find(f'.//{{{edit.S}}}row[@r="3"]').set('hidden', '0')
        elif target == 'sort':
            tree.find(f'.//{{{edit.S}}}sortCondition').set('descending', '1')
        elif target == 'style':
            tree.find(f'.//{{{edit.S}}}c[@r="B2"]').set('s', '0')
        else:
            tree.find(f'.//{{{edit.S}}}f').text = 'SUM(B2:B2)'
        parts['xl/worksheets/sheet1.xml'] = ET.tostring(tree)
    rewrite(output, corrupt)
    with pytest.raises(edit.EditError, match='preservation_mismatch'):
        edit.verify_preservation(path, output, spec)


def test_existing_native_readback_contract_accepts_filtered_source_offline(tmp_path, monkeypatch):
    path = fixture(tmp_path)
    observation = edit._observe(path, 'spreadsheet')
    expected, _ = edit._formula_expectations(observation)
    book = load_workbook(path)
    calls = []
    class Sheet:
        def __init__(self, sheet):
            self.sheet = sheet

        def Range(self, address):
            cell = self.sheet[address]
            value = expected[(self.sheet.title, address)] if cell.data_type == 'f' else cell.value
            return SimpleNamespace(Value2=value, Formula=cell.value, Dirty=lambda: calls.append(('dirty', address)),
                                   Calculate=lambda: calls.append(('calculate', address)))
    owned = SimpleNamespace(FullName=str(path), Worksheets=SimpleNamespace(Count=len(book.worksheets),
                            Item=lambda name: Sheet(book[name])), Close=lambda save: calls.append(('close', save)))
    app = SimpleNamespace(Name='offline fake', Version='0', Workbooks=SimpleNamespace(Open=lambda *a, **k: owned))
    client = ModuleType('win32com.client')
    client.DispatchEx = lambda progid: app
    package = ModuleType('win32com')
    package.client = client
    monkeypatch.setitem(sys.modules, 'win32com', package)
    monkeypatch.setitem(sys.modules, 'win32com.client', client)
    monkeypatch.setitem(sys.modules, 'pythoncom', SimpleNamespace(CoInitialize=lambda: None, CoUninitialize=lambda: None))
    spec = {'kind': 'spreadsheet', 'changes': []}
    proof = edit._native_readback(path, spec, observation, lambda: None)
    assert proof['formula_results'][0]['native_result'] == 54
    assert calls == [('dirty', 'B4'), ('calculate', 'B4'), ('close', False)]
    book.close()
