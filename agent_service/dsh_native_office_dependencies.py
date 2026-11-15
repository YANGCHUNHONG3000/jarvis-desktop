"""Close the file dependencies of historical, plain Office copy-edit proofs.

This is a dependency declaration, never an alternative proof reader. Call the
existing Office verifier after registration. Only successful original proofs may
be memoized inside one ``verification_transaction``.

Read graph / guards:
* Office session, requests, packets, reviews, batches, seals, computer pointer:
  complete session tree (including directory membership and absent new records).
* Computer goals, run steps, claims, recovery bookkeeping and edit snapshots:
  complete computer/run trees; absent continuation claims are explicit guards.
* ``source.json.original``: exact external original bytes.
* Edited references/native outputs: complete edit directory, manifest's run and
  plan, step results, source snapshot and original, worker and native receipts.
* Constructor's current_candidate: complete adapter._SOURCES plus optional CLI.

Creation/action references, located/browser/page/repository edits, recovery and
native rechecks are deliberately unsupported. Their original reader still runs,
but neither it nor its ancestors may be cached. Live qualification/status is NOT
part of these readers and must never be routed through this collector.
"""
import json
from pathlib import Path
import re

from . import office_edit_adapter as adapter
from .dsh_native_verification import guard_file, guard_tree, uncached_dependency


_SHA = re.compile(r'[a-f0-9]{64}\Z')
_ID = re.compile(r'[a-f0-9]{32}\Z')
_MAX_ROOTS = 256
_MAX_JSON = 2 * 1024 * 1024


class _Unsupported(Exception):
    pass


def _probe_inactive(run):
    from .run_lifecycle import assert_inactive
    return assert_inactive(run)


class _Dependencies:
    def __init__(self):
        self.roots, self.files, self.absent = set(), set(), set()
        self.computers, self.runs, self.artifacts, self.sources = set(), set(), set(), set()
        self.probes = set()

    def path(self, value):
        if not isinstance(value, (str, Path)) or not Path(value).is_absolute():
            raise _Unsupported
        path = Path(value).absolute()
        if '..' in path.parts:
            raise _Unsupported
        return path

    def file(self, value, *, optional=False):
        path = self.path(value)
        guard_file(path, missing_ok=optional)
        if not path.is_file():
            if optional and not path.exists():
                self.absent.add(str(path))
                return path
            raise _Unsupported
        self.files.add(str(path))
        return path

    def tree(self, value):
        path = self.path(value)
        if str(path) not in self.roots:
            if len(self.roots) >= _MAX_ROOTS:
                raise _Unsupported
            guard_tree(path)
            if not path.is_dir():
                raise _Unsupported
            self.roots.add(str(path))
        return path

    def read(self, value, *, envelope=False):
        path = self.file(value)
        if path.stat().st_size > _MAX_JSON:
            raise _Unsupported
        row = json.loads(path.read_text('utf-8-sig'))
        if type(row) is not dict:
            raise _Unsupported
        if envelope:
            if set(row) == {'data', 'sha256'}:
                row = row['data']
            elif set(row) == {'schema', 'payload', 'sha256'}:
                row = row['payload']
            else:
                raise _Unsupported
            if type(row) is not dict:
                raise _Unsupported
        return row

    def implementation(self):
        root = Path(adapter.__file__).resolve().parent
        for name in adapter._SOURCES:
            self.file(root / name)
        self.file(root.parent / 'run_jarvis_edit_adapter.py', optional=True)

    def source(self, value):
        root = self.path(value)
        if root in self.sources:
            return
        self.sources.add(root)
        self.tree(root)
        row = self.read(root / 'source.json')
        self.file(row['original'])

    def goal(self, row):
        if (type(row) is not dict or row.get('kind') != 'interactive'
                or row.get('browser') is not None or row.get('repository_document')
                or row.get('page_office') or type(row.get('edits')) is not list):
            raise _Unsupported
        for edit in row['edits']:
            if (type(edit) is not dict or 'location' in edit or 'locations' in edit
                    or edit.get('after_browser') is not False):
                raise _Unsupported
            self.source(edit['source_root'])

    def plan(self, value):
        row = self.read(value)
        if 'recovery' in row:
            raise _Unsupported
        self.goal(row['goal'])
        return row

    def run(self, value):
        run = self.path(value)
        if run in self.runs:
            return
        self.runs.add(run)
        if not run.name.endswith('.run') or not _SHA.fullmatch(run.stem):
            raise _Unsupported
        self.tree(run)
        self.plan(run.with_suffix('.json'))
        self.file(run / 'continuation-claim.json', optional=True)
        # Any dispatched non-Office route has additional readers of its own.
        for path in sorted(run.glob('step-*/environment-result.json')):
            record = self.read(path, envelope=True)
            if record.get('action', {}).get('kind') != 'office_edit':
                raise _Unsupported
            if record.get('result', {}).get('ok') is not True:
                raise _Unsupported  # native recheck has a separate proof graph
            self.artifact(record['native']['artifact'])

    def artifact(self, value):
        artifact = self.path(value)
        if artifact in self.artifacts:
            return
        self.artifacts.add(artifact)
        if artifact.name not in {'edited-document.docx', 'edited-spreadsheet.xlsx'}:
            raise _Unsupported
        output = artifact.parent
        self.tree(output)
        self.file(artifact)
        manifest = self.read(output / 'edit-manifest.json', envelope=True)
        self.source(manifest['source_root'])
        run, step = self.path(manifest['run']), self.path(manifest['step'])
        if step.parent != run or not re.fullmatch(r'step-\d{2}', step.name):
            raise _Unsupported
        self.run(run)
        # prepare_reference uses this result even when no batch _verified is run.
        record = self.read(step / 'environment-result.json', envelope=True)
        if record.get('result', {}).get('ok') is not True:
            raise _Unsupported

    def records(self, records, refs):
        if type(records) is not list or type(refs) is not list or len(records) != len(refs):
            raise _Unsupported
        for record, ref in zip(records, refs):
            self.file(record['path'])
            if ref is not None:
                if type(ref) is not dict or ref.get('kind') != 'office_edit':
                    raise _Unsupported
                self.artifact(ref['artifact'])

    def computer(self, value):
        root = self.path(value)
        if root in self.computers:
            return
        self.computers.add(root)
        self.tree(root)
        for path in sorted(root.glob('edit-inputs/*/source.json')):
            self.source(path.parent)
        for path in sorted(root.glob('goals/*.json')):
            if _SHA.fullmatch(path.stem):
                self.plan(path)
        for run in sorted(root.glob('goals/*.run')):
            self.run(run)

    def key(self):
        return ('office-dependencies-v1', tuple(sorted(self.roots)),
                tuple(sorted(self.files)), tuple(sorted(self.absent)))

    def inactive(self, run):
        # Only batch _verified invokes _inspect/assert_inactive. A reference's
        # prepare_reference reader does not; do not invent a new gate for it.
        claim_path = run / 'claim.json'
        claim = self.read(claim_path) if claim_path.is_file() else {}
        if ('lifecycle' in claim or (run / 'owner.json').exists()
                or (run / 'owner.lease').exists()):
            self.probes.add(run)

    def dynamic(self):
        if self.probes:
            from .dsh_native_verification import guard_predicate
            for run in sorted(self.probes):
                # Lock state can change while every byte remains identical.
                # Re-probe on cache hits and at exit; never cache lock state.
                guard_predicate('office-run-inactive', str(run),
                                lambda run=run: _probe_inactive(run))


def _register(operation):
    dependencies = _Dependencies()
    try:
        operation(dependencies)
    except (_Unsupported, KeyError, TypeError, json.JSONDecodeError, OSError):
        # Retain the original validator's public failure and UNKNOWN semantics.
        uncached_dependency()
        return None
    # Do not attach extra gates to fallback paths that never proved closure.
    dependencies.dynamic()
    return dependencies.key()


def register_scope_dependencies(approval):
    """Register only historical/live=False scope validation external references."""
    def register(dependencies):
        dependencies.records(approval['records'], approval['artifact_refs'])
    return _register(register)


def register_dependencies(session):
    """Register all historical plain-session reads, or forbid ancestor reuse.

    The caller must keep the Office session lease outside memoization. Native run
    inactivity is a dynamic transaction predicate, re-probed on hits and at exit;
    its state is never inferred from the guarded lease-file bytes.
    """
    def register(dependencies):
        dependencies.implementation()
        root = dependencies.tree(session.root)
        saved = dependencies.read(root / 'session.json', envelope=True)
        dependencies.records(saved['records'], saved['artifact_refs'])
        pointer = dependencies.read(root / 'computer.json', envelope=True)
        computer = dependencies.path(pointer['root'])
        if (computer.parent != root / 'computer'
                or not computer.name.startswith('computer-')
                or not _ID.fullmatch(computer.name.removeprefix('computer-'))):
            raise _Unsupported
        dependencies.computer(computer)
        for path in sorted(root.glob('requests/*.intent.json')):
            result = path.with_name(path.name.replace('.intent.json', '.result.json'))
            if not result.exists():
                raise _Unsupported
            row = dependencies.read(result, envelope=True).get('result', {})
            if row.get('state') == 'unknown' or row.get('effects') == 'unknown' or row.get('fatal'):
                raise _Unsupported
        # Full-tree guards may conservatively include later records, but only
        # the exact historical prefix read by _scan may introduce live probes.
        included_batches = set(session._evidence_paths('batch-*.json'))
        for batch in sorted(root.glob('batch-*.json')):
            if not (root / batch.name.replace('batch-', 'sealed-')).is_file():
                raise _Unsupported
            row = dependencies.read(batch, envelope=True)
            key = row['plan']['sha256']
            if type(key) is not str or not _SHA.fullmatch(key):
                raise _Unsupported
            if batch in included_batches:
                dependencies.inactive(computer / 'goals' / (key + '.run'))
    return _register(register)
