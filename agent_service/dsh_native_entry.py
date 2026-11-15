"""Main-entry source routing only; planning stays in the original DSH loop."""
from pathlib import Path

NATIVE_MODE = 'DSH（审阅后执行）'
LEGACY_MODE = '原有办公／邮件流程'


def main_inputs(source, path, *, carry=True, batch=False):
    """Never downgrade a managed/recovery source into an unverified raw path."""
    if source.get('pending') or source.get('auto_required'):
        raise ValueError('来源尚未核验完成；请等待或重新选用成果，当前未调用模型。')
    if source.get('retry_ref') is not None or source.get('retry_changed'):
        raise ValueError('这是原失败任务的恢复请求；请选“原有办公／邮件流程”继续，原记录不变。')
    if source.get('artifact_ref') is not None or source.get('mail_export_source') or batch:
        raise ValueError('当前是有来源回执的办公或邮件成果；请选“原有办公／邮件流程”，不能跳过原核验。')
    if path:
        if Path(path).suffix.lower() != '.csv':
            raise ValueError('Word、Excel 等来源请选“原有办公／邮件流程”；DSH 此入口尚未接入原格式编辑工具。')
        return [Path(path)]
    return None if carry else []
