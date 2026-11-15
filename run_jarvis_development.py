"""Local maintainer entry for verified capability-gap development."""

import argparse
import json
from pathlib import Path

from agent_service import adapter_development as development


ROOT = Path(__file__).resolve().parent


def main(argv=None):
    parser = argparse.ArgumentParser(description="Jarvis 适配器开发与恢复")
    parser.add_argument("--base", type=Path, default=ROOT / "data" / "assistant_tasks")
    parser.add_argument("--store", type=Path, default=ROOT / "data" / "capabilities")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    for name in ("inspect", "start", "start-external", "test", "review", "trial", "resume", "live", "activate", "suspend"):
        command = commands.add_parser(name)
        command.add_argument("task_root", type=Path)
        if name not in {"inspect", "start", "start-external"}:
            command.add_argument("digest")
        if name == "start":
            command.add_argument("manifest", type=Path)
            command.add_argument("--source-artifact", type=Path,
                                 help="JSON file containing a verified artifact reference; external gaps use their pinned source automatically")
            command.add_argument("--effect", required=True)
            command.add_argument("--proposer", required=True)
        if name == "start-external":
            command.add_argument("--proposer", required=True)
        if name == "review":
            command.add_argument("--reviewer", required=True)
            command.add_argument("--note", required=True)
        if name == "activate":
            command.add_argument("--runs", type=int, default=1, choices=(1, 3))
        if name == "trial":
            command.add_argument("--pause-after-step", choices=("s1", "s2", "s3", "s4"))
    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            result = development.list_requests(args.base, args.store)
        elif args.command == "inspect":
            result = development.inspect(args.task_root, args.base, args.store)
        elif args.command == "start":
            if args.manifest.stat().st_size > 10_000 or (args.source_artifact is not None
                    and args.source_artifact.stat().st_size > 20_000):
                raise ValueError("development_input_oversize")
            manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
            source = (json.loads(args.source_artifact.read_text(encoding="utf-8"))
                      if args.source_artifact is not None else None)
            result = development.start_proposal(args.task_root, args.base, args.store, manifest,
                                                effect=args.effect, source_artifact=source,
                                                proposer=args.proposer)
        elif args.command == "start-external":
            result = development.propose_external(args.task_root, args.base, args.store,
                                                  proposer=args.proposer)
        elif args.command == "test":
            result = development.test(args.task_root, args.base, args.store, args.digest)
        elif args.command == "review":
            result = development.review(args.task_root, args.base, args.store, args.digest,
                                        reviewer=args.reviewer, note=args.note)
        elif args.command == "trial":
            result = development.trial(args.task_root, args.base, args.store, args.digest,
                                       pause_after_step=args.pause_after_step)
        elif args.command == "resume":
            result = development.resume(args.task_root, args.base, args.store, args.digest)
        elif args.command == "live":
            result = development.verify_live(args.task_root, args.base, args.store, args.digest)
        elif args.command == "activate":
            result = development.activate(args.task_root, args.base, args.store, args.digest, runs=args.runs)
        else:
            result = development.suspend(args.task_root, args.base, args.store, args.digest)
        print(json.dumps({"ok": True, "result": result}, ensure_ascii=False))
        return 0
    except (ValueError, OSError, KeyError, TypeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
