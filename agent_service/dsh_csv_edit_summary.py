"""Describe same-coordinate differences using only an inspected task's local copies."""
from hashlib import sha256
from pathlib import Path

from .csv_edit_difference import MAX_SNAPSHOT_BYTES, compare_csv_edits
from .dsh_native_tasks import _physical


def _checked_bytes(ref, directory):
    path = _physical(ref['path'])
    if (not path.is_relative_to(directory) or not path.is_file()
            or path.stat().st_size != ref['size'] or not 0 <= ref['size'] <= MAX_SNAPSHOT_BYTES):
        raise ValueError('csv_snapshot_unavailable')
    with path.open('rb') as stream:
        data = stream.read(ref['size'] + 1)
    if len(data) != ref['size'] or sha256(data).hexdigest() != ref['sha256']:
        raise ValueError('csv_snapshot_changed')
    return data


def history_summary(store, record):
    """Called after store.inspect; never use the external path of the original source."""
    if record.get('status') != 'execution_completed':
        return None
    inputs = [item['copy'] for item in record.get('inputs', [])
              if Path(item['copy']['path']).suffix.casefold() == '.csv']
    outputs = [item for item in record.get('artifacts', [])
               if Path(item['path']).suffix.casefold() == '.csv']
    if len(inputs) != 1 or len(outputs) != 1:
        return None
    if max(inputs[0]['size'], outputs[0]['size']) > MAX_SNAPSHOT_BYTES:
        return 'CSV 对比超出单份 1 MiB 的处理范围。'
    try:
        workspace = _physical(store._folder(record['id']) / 'workspace')
        before = _checked_bytes(inputs[0], workspace / 'inputs')
        after = _checked_bytes(outputs[0], workspace / 'outputs')
    except (OSError, ValueError):
        return 'CSV 对比未完成，任务内文件无法读取或与已核验回执不符。'
    result = compare_csv_edits(before, after)
    if result['status'] == 'identical_bytes':
        return 'CSV 原件快照与成果逐字节相同。'
    if result['status'] == 'identical_fields':
        return 'CSV 字节不同，所有表头和字段的文本一致。'
    if result['status'] == 'not_comparable':
        reason = result['reason']
        if reason in {'column_count_changed', 'header_changed', 'row_count_changed'}:
            return 'CSV 表头或行列结构发生变化，无法按原坐标给出完整的字段对比。'
        if reason.endswith('_limit'):
            return 'CSV 内容或差异超过处理上限，无法列出完整对比。'
        return 'CSV 编码或记录格式不符合 UTF-8 CSV 要求，无法按字段对比。'
    changes = result['changes']
    limit = 8
    positions = []
    for change in changes[:limit]:
        name = ' '.join(change['column_name'][:48].split())
        if len(change['column_name']) > 48:
            name += '…'
        positions.append(f"第{change['data_row']}行第{change['column']}列" + (f'（{name}）' if name else ''))
    subset = f'，显示前 {limit} 处' if len(changes) > limit else ''
    return f'CSV 按原坐标比较有 {len(changes)} 处字段变化（行号从表头后算起{subset}）：' + '、'.join(positions) + '。'
