"""Maintainer-only stable Office qualification; no model or desktop actions."""
import argparse
import json
import re
from hashlib import sha256
from pathlib import Path

from agent_service import office_edit_adapter as adapter, office_stable_release as stable
from agent_service.computer import ComputerSession, read_record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare', 'review', 'promote', 'status'))
    parser.add_argument('--store', type=Path, default=adapter.DEFAULT_STORE)
    parser.add_argument('--candidate')
    parser.add_argument('--profile', type=Path, help='Historical source_candidate/source_files/source_controls JSON')
    parser.add_argument('--session', type=Path, help='Existing authentic reviewed edit session')
    parser.add_argument('--plan', help='Existing real plan SHA-256; no execution or new planning')
    parser.add_argument('--proposer')
    parser.add_argument('--authorization')
    parser.add_argument('--reviewer')
    parser.add_argument('--note')
    parser.add_argument('--check', type=Path, action='append', default=[], help='Nonempty passed test log, independently reviewed')
    args = parser.parse_args(argv)
    candidate = args.candidate or adapter.current_candidate()
    if args.action == 'prepare':
        if not all((args.profile, args.session, args.plan, args.proposer, args.authorization)):
            parser.error('prepare requires --profile --session --plan --proposer --authorization')
        if not re.fullmatch(r'[0-9a-f]{64}', args.plan):
            parser.error('--plan must be an existing SHA-256 identifier')
        session = ComputerSession(args.session)
        plan = read_record(session.root / 'goals' / (args.plan + '.json'))
        state = adapter.ensure_candidate(args.store, session, plan, proposer=args.proposer)
        if state['candidate'] != candidate:
            parser.error('candidate does not match current implementation')
        profile = json.loads(args.profile.read_text(encoding='utf-8'))
        stable.prepare(args.store, candidate, source_candidate=profile['source_candidate'],
            source_files=profile['source_files'], source_controls=profile['source_controls'],
            proposer=args.proposer, authorization=args.authorization)
    elif args.action == 'review':
        if not all((args.reviewer, args.note, args.check)):
            parser.error('review requires --reviewer --note and passed --check logs')
        checks = [{'log_path': str(path.resolve()), 'sha256': sha256(path.read_bytes()).hexdigest(),
                   'exit_code': 0} for path in args.check]
        stable.record_review(args.store, candidate, reviewer=args.reviewer, note=args.note, checks=checks)
    elif args.action == 'promote':
        stable.promote(args.store, candidate)
    print(json.dumps(adapter.status(args.store, candidate), ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
