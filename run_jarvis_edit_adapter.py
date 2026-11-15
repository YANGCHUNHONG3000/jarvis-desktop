"""Maintainer entry for the reviewed Office editing adapter; never schedules work."""
import argparse
import json
from pathlib import Path
from agent_service import office_edit_adapter as adapter


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('status','offline','review','activate','reconcile',
                                          'adoption-show','adoption-review'))
    parser.add_argument('--store',type=Path,default=adapter.DEFAULT_STORE)
    parser.add_argument('--candidate')
    parser.add_argument('--reviewer')
    parser.add_argument('--request',help='Exact adoption request SHA-256')
    parser.add_argument('--note')
    parser.add_argument('--runs',type=int,choices=(1,3),default=1)
    args=parser.parse_args(argv)
    candidate=args.candidate or adapter.current_candidate()
    if args.action=='reconcile':
        adapter.reconcile(args.store,candidate)
    elif args.action=='adoption-show':
        if not args.request:
            parser.error('adoption-show requires --request')
        root=adapter._candidate(args.store,candidate)
        print(json.dumps(adapter._adoption_request(root,args.request),ensure_ascii=False,indent=2))
        return 0
    elif args.action=='review':
        adapter.record_review(args.store,candidate,reviewer=args.reviewer,note=args.note)
    elif args.action=='adoption-review':
        if not args.request:
            parser.error('adoption-review requires --request')
        adapter.record_adoption_review(args.store,candidate,args.request,
                                       reviewer=args.reviewer,note=args.note)
    elif args.action=='offline':
        adapter.offline(args.store,candidate)
    elif args.action=='activate':
        adapter.activate(args.store,candidate,runs=args.runs)
    print(json.dumps(adapter.status(args.store,candidate),ensure_ascii=False,indent=2))
    return 0


if __name__=='__main__':
    raise SystemExit(main())
