"""Explicit local DSH trial CLI; no background service or automatic resume."""
import argparse
import json
from pathlib import Path
from agent_service import dsh_trial


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--inspect', type=Path)
    parser.add_argument('--case', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--mode', choices=['baseline', 'dsh', 'dsh-direct', 'dsh-office'])
    parser.add_argument('--approve-scope')
    args = parser.parse_args()
    if args.inspect:
        result = dsh_trial.inspect(args.inspect)
    else:
        if not all((args.case, args.output, args.mode, args.approve_scope)):
            parser.error('case, output, mode and approve-scope are required for a new run')
        case = json.loads(args.case.read_text(encoding='utf-8'))
        result = dsh_trial.run(case, args.output, mode=args.mode,
                               approved_scope_sha256=args.approve_scope)
    print(json.dumps({k: result[k] for k in ('name', 'mode', 'status', 'elapsed_seconds',
        'model_usage', 'complete', 'acceptance', 'error') if k in result}, ensure_ascii=False))


if __name__ == '__main__':
    main()
