import csv
import io
import json

import pytest

from agent_service import csv_edit_difference as csv_diff


compare = csv_diff.compare_csv_edits


def difference(data_row, column, column_name, before, after):
    return dict(data_row=data_row, column=column, column_name=column_name,
                before=before, after=after)


def test_reports_all_field_differences_in_original_logical_coordinates():
    before = (
        '\ufeffcode,note,note,\r\n'
        '001,"caf\u00e9, ""ok""\r\nsecond line",,=1+2\r\n'
        '0007,unchanged,old,\r\n'
    ).encode('utf-8')
    after = (
        '"code",note,note,""\r'
        '1,"caf\u00e9, ""ok""\r\nsecond line",new,=1+2\r'
        '0007,unchanged,,=2+3'
    ).encode('utf-8')
    assert compare(before, after) == {
        'status': 'different',
        'changes': [
            difference(1, 1, 'code', '001', '1'),
            difference(1, 3, 'note', '', 'new'),
            difference(2, 3, 'note', 'old', ''),
            difference(2, 4, '', '', '=2+3'),
        ],
    }


@pytest.mark.parametrize('line_end', [b'\r\n', b'\r', b'\n'])
def test_byte_identity_is_distinct_from_field_identity(line_end):
    before = b'code,flag\n001,\n002,yes'
    after = b'\xef\xbb\xbf' + line_end.join([b'"code",flag', b'"001",""', b'002,"yes"', b''])
    assert compare(before, before) == {'status': 'identical_bytes', 'changes': []}
    assert compare(before, after) == {'status': 'identical_fields', 'changes': []}


def test_embedded_newlines_are_field_text_not_record_separators():
    assert compare(b'note\r\n"a\r\nb"\r\n', b'note\n"a\nb"\n') == {
        'status': 'different', 'changes': [difference(1, 1, 'note', 'a\r\nb', 'a\nb')],
    }


def test_header_only_and_quoted_empty_data_record():
    assert compare(b'h', b'"h"\r\n') == {'status': 'identical_fields', 'changes': []}
    assert compare(b'h\n""', b'h\nx') == {
        'status': 'different', 'changes': [difference(1, 1, 'h', '', 'x')],
    }


def test_reordered_records_are_compared_by_position():
    assert compare(b'code\na\nb', b'code\nb\na') == {
        'status': 'different',
        'changes': [difference(1, 1, 'code', 'a', 'b'), difference(2, 1, 'code', 'b', 'a')],
    }


@pytest.mark.parametrize(('after', 'reason'), [
    (b'a,b\n1,2\n3,4', 'row_count_changed'),
    (b'a,b', 'row_count_changed'),
    (b'a,b,c\n1,2,3', 'column_count_changed'),
    (b'a\n1', 'column_count_changed'),
    (b'a,c\n1,2', 'header_changed'),
    (b'b,a\n2,1', 'header_changed'),
])
def test_structural_changes_are_not_field_diffs(after, reason):
    assert compare(b'a,b\n1,2', after) == {'status': 'not_comparable', 'reason': reason}


@pytest.mark.parametrize(('bad', 'reason', 'row'), [
    (b'a,b\n1,\xff', 'invalid_utf8', None),
    (b'', 'missing_header', None),
    (b'\xef\xbb\xbf', 'missing_header', None),
    (b'\na,b\n1,2', 'missing_header', 0),
    (b'a,b\n1,2\n3', 'ragged_row', 2),
    (b'a,b\n1,2,3', 'ragged_row', 1),
    (b'a,b\n1,2\n\n', 'ragged_row', 2),
    (b'a,b\n1,"unterminated', 'malformed_csv', None),
    (b'a,b\n1,"closed"tail', 'malformed_csv', None),
    (b'a,b\n1,un"quoted', 'malformed_csv', None),
    (b'a,b\n1, "not a quoted field"', 'malformed_csv', None),
])
def test_invalid_snapshots_fail_closed_even_if_byte_identical(bad, reason, row):
    detail = {} if row is None else {'data_row': row}
    good = b'a,b\n1,2'
    for before, after, side in [(bad, bad, 'before'), (bad, good, 'before'), (good, bad, 'after')]:
        assert compare(before, after) == {
            'status': 'not_comparable', 'reason': reason, 'side': side, **detail,
        }


def test_snapshot_byte_limit_includes_record_separators():
    header = b'h\n'
    line = b'x' * 4095 + b'\n'
    whole_lines, tail_bytes = divmod(csv_diff.MAX_SNAPSHOT_BYTES - len(header), len(line))
    snapshot = header + line * whole_lines + b'x' * tail_bytes
    assert len(snapshot) == csv_diff.MAX_SNAPSHOT_BYTES
    assert compare(snapshot, snapshot) == {'status': 'identical_bytes', 'changes': []}
    assert compare(snapshot, snapshot + b'\n') == {
        'status': 'not_comparable', 'reason': 'snapshot_size_limit', 'side': 'after',
    }


def test_data_row_limit_excludes_header():
    snapshot = b'h\n' + b'x\n' * csv_diff.MAX_DATA_ROWS
    assert compare(snapshot, snapshot) == {'status': 'identical_bytes', 'changes': []}
    assert compare(snapshot, snapshot + b'x\n') == {
        'status': 'not_comparable', 'reason': 'row_limit', 'side': 'after',
        'data_row': csv_diff.MAX_DATA_ROWS + 1,
    }


def test_column_limit_includes_empty_final_column():
    snapshot = b',' * (csv_diff.MAX_COLUMNS - 1) + b'\n'
    assert compare(snapshot, snapshot) == {'status': 'identical_bytes', 'changes': []}
    assert compare(snapshot, b',' + snapshot) == {
        'status': 'not_comparable', 'reason': 'column_limit', 'side': 'after', 'data_row': 0,
    }


def test_field_size_limit_counts_decoded_text_and_reports_reader_overflow():
    field = '\u00e9'.encode('utf-8') * csv_diff.MAX_FIELD_CHARS
    snapshot = b'h\n"' + field + b'"'
    assert compare(snapshot, snapshot) == {'status': 'identical_bytes', 'changes': []}
    expected = {
        'status': 'not_comparable', 'reason': 'field_size_limit', 'side': 'after', 'data_row': 1,
    }
    assert compare(snapshot, b'h\n"' + field + b'x"') == expected
    assert compare(snapshot, b'h\n' + b'x' * (csv_diff.MAX_SNAPSHOT_BYTES - 2)) == expected


def test_change_limit_is_inclusive_and_overflow_returns_no_partial_changes():
    count = csv_diff.MAX_CHANGES
    before = b'h\n' + b'x\n' * (count + 1)
    after = b'h\n' + b'y\n' * count
    assert compare(before, after + b'x\n') == {
        'status': 'different',
        'changes': [difference(row, 1, 'h', 'x', 'y') for row in range(1, count + 1)],
    }
    assert compare(before, after + b'y\n') == {
        'status': 'not_comparable', 'reason': 'change_limit',
    }


def test_repeated_long_headers_reject_before_expanding_the_full_result(monkeypatch):
    header = b'a' * csv_diff.MAX_FIELD_CHARS + b'\n'
    before, after = (header + value * csv_diff.MAX_CHANGES for value in (b'1\n', b'2\n'))
    seen = []
    dumps = json.dumps

    def counted(value, **kwargs):
        seen.append(len(value.get('changes', [])))
        return dumps(value, **kwargs)

    monkeypatch.setattr(csv_diff.json, 'dumps', counted)
    assert compare(before, after) == {'status': 'not_comparable', 'reason': 'result_size_limit'}
    assert 1 < len(seen) < csv_diff.MAX_CHANGES
    assert not any(seen)  # No serialization of an accumulated changes list.


def test_result_budget_counts_whole_json_and_escaped_unicode(monkeypatch):
    name = '值🧾"'
    old, new = 'a\t\\\n', '"\r\n\x00🪶'

    def snapshot(value):
        stream = io.StringIO(newline='')
        csv.writer(stream, lineterminator='\r\n').writerows([[name], [value], [value]])
        return stream.getvalue().encode('utf-8')

    before, after = snapshot(old), snapshot(new)
    expected = {'status':'different','changes':[difference(i, 1, name, old, new) for i in (1, 2)]}
    limit = len(json.dumps(expected).encode('ascii'))
    assert limit > len(json.dumps(expected, ensure_ascii=False).encode('utf-8'))
    monkeypatch.setattr(csv_diff, 'MAX_RESULT_BYTES', limit)
    assert compare(before, after) == expected
    monkeypatch.setattr(csv_diff, 'MAX_RESULT_BYTES', limit - 1)
    assert compare(before, after) == {'status':'not_comparable', 'reason':'result_size_limit'}
