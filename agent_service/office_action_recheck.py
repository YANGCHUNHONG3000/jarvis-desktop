"""Explicit read-only recovery of an unknown, already-saved Word action.

Never changes the old attempt, never calls the mutating driver branch, and never
turns its unknown outcome into a historical success. A new receipt attests a new
byte-identical copy with fresh preservation and native readback evidence.
"""
from hashlib import sha256
import json
from pathlib import Path

from . import office_action_native as base

ROUTE = 'wps_readonly_recheck_pywin32'


def _load(path):
    base._require(not base.office_source._linked(path) and path.is_file()
                  and path.stat().st_size <= 1_000_000, 'office_recheck_record_invalid')
    def unique(pairs):
        result = {}
        for key, value in pairs:
            base._require(key not in result, 'office_recheck_duplicate_key')
            result[key] = value
        return result
    return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique)


def _stamp(path):
    return {'sha256': base._hash(path), 'mtime_ns': path.stat().st_mtime_ns}


def _prior(step, source, root):
    base._require(step['op'] == 'word_table_align', 'office_recheck_operation_unsupported')
    raw = Path(root)
    base._require(raw.is_absolute() and not base.office_source._linked(raw), 'office_recheck_path_invalid')
    root = raw.resolve()
    path = root / 'native-output.docx'
    request = _load(root / 'native-request.json')
    base._require(request == {'schema': 1, 'step': step, 'source': source, 'path': str(path)},
                  'office_recheck_prior_request_mismatch')
    intent = _load(root / 'native-intent.json')
    base._require(intent == {'schema': 1, 'request_sha256': sha256((root / 'native-request.json').read_bytes()).hexdigest(),
                           'route': 'wps_object_model_pywin32'}, 'office_recheck_prior_intent_mismatch')
    outcome = _load(root / 'native-outcome.json')
    base._require(type(outcome) is dict and set(outcome) == {'state', 'code'} and outcome['state'] == 'unknown'
                  and type(outcome['code']) is str and 0 < len(outcome['code']) <= 300,
                  'office_recheck_prior_not_unknown')
    base._require(not (root / 'receipt.json').exists(), 'office_recheck_prior_already_verified')
    source_path = base._source(source, step)
    files = {name: _stamp(root / name) for name in ('native-request.json', 'native-intent.json', 'native-outcome.json', 'native-output.docx')}
    return path, {'root': str(root), 'files': files, 'source': _stamp(source_path)}


class NativeBackend(base.NativeBackend):
    def recheck(self, step, source_record, step_dir, prior_dir, stop=lambda: False):
        base._require(self.pilot is True, 'office_action_pilot_required')
        step = base.validate_step(step)
        source = base._source(source_record, step)
        prior, origin = _prior(step, source_record, prior_dir)
        root = Path(step_dir).resolve()
        base._require(root.is_dir() and not base.office_source._linked(root)
                      and root != prior.parent, 'office_recheck_path_invalid')
        output = root / 'native-output.docx'
        base._require(not any((root / name).exists() for name in ('native-output.docx', 'native-request.json', 'native-intent.json', 'native-outcome.json')),
                      'office_action_already_started')
        def check():
            base._require(not stop(), 'office_action_cancelled')
            _, current = _prior(step, source_record, prior.parent)
            base._require(current == origin, 'office_recheck_prior_changed')
            if output.exists():
                base._require(base._hash(output) == origin['files']['native-output.docx']['sha256'], 'office_recheck_copy_changed')
        check()
        preservation = base.validate_result(source, prior, step)
        check()
        with output.open('xb') as stream:
            stream.write(prior.read_bytes())
        # Enforce read-only at the filesystem boundary as well: this WPS build
        # can ignore Word's named ReadOnly argument on an otherwise writable
        # file. Only the new private verification copy receives this attribute.
        import stat
        output.chmod(stat.S_IREAD)
        request = {'schema': 1, 'step': step, 'source': source_record, 'path': str(output), 'route': ROUTE, 'prior': origin}
        base._write(root / 'native-request.json', request)
        check()
        base._write(root / 'native-intent.json', {'schema': 1, 'route': ROUTE,
                    'request_sha256': sha256((root / 'native-request.json').read_bytes()).hexdigest()})
        try:
            check()
            proof = self.driver.run(output, step, readonly=True, check=check)
            check()
            base._validate_proof(proof, output, step)
            base._require(base.validate_result(source, output, step) == preservation)
            verification = {'schema': 1, 'route': ROUTE, 'step': step, 'source_sha256': source_record['sha256'],
                            'prior': origin, 'preservation': preservation, 'readback': proof}
            receipt = {'path': str(output), 'sha256': base._hash(output), 'verification': verification}
            base._write(root / 'native-outcome.json', {'state': 'verified', 'receipt': receipt})
            return receipt
        except Exception as exc:
            base._write(root / 'native-outcome.json', {'state': 'failed', 'code': getattr(exc, 'safe_code', 'office_recheck_failed')})
            raise

    def verify(self, step, source_record, step_dir, receipt):
        if type(receipt) is not dict or type(receipt.get('verification')) is not dict or receipt['verification'].get('route') != ROUTE:
            return super().verify(step, source_record, step_dir, receipt)
        step = base.validate_step(step)
        source = base._source(source_record, step)
        base._require(set(receipt) in ({'path', 'sha256', 'verification'}, {'path', 'sha256', 'verification', 'claim_sha256'}))
        receipt = {key: value for key, value in receipt.items() if key != 'claim_sha256'}
        root = Path(step_dir).resolve()
        base._require(not base.office_source._linked(root))
        output = root / 'native-output.docx'
        verification = receipt['verification']
        base._require(type(verification.get('prior')) is dict)
        _, origin = _prior(step, source_record, verification['prior']['root'])
        base._require(origin == verification['prior'], 'office_recheck_prior_changed')
        base._require(receipt['path'] == str(output) and base._hash(output) == receipt['sha256']
                      == origin['files']['native-output.docx']['sha256'], 'office_recheck_output_changed')
        request = {'schema': 1, 'step': step, 'source': source_record, 'path': str(output), 'route': ROUTE, 'prior': origin}
        base._require(_load(root / 'native-request.json') == request)
        base._require(_load(root / 'native-intent.json') == {'schema': 1, 'route': ROUTE,
                      'request_sha256': sha256((root / 'native-request.json').read_bytes()).hexdigest()})
        base._require(_load(root / 'native-outcome.json') == {'state': 'verified', 'receipt': receipt})
        preservation = base.validate_result(source, output, step)
        base._validate_proof(verification['readback'], output, step)
        base._require(verification == {'schema': 1, 'route': ROUTE, 'step': step, 'source_sha256': source_record['sha256'],
                      'prior': origin, 'preservation': preservation, 'readback': verification['readback']})
        return True
