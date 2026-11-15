"""Opt-in WorkBuddy trial entry, sharing the same store as the Jarvis GUI."""
import argparse
import json
from pathlib import Path

from agent_service.workbuddy_bridge import WorkBuddyStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['gui', 'prepare', 'inspect', 'stage-desktop', 'dispatch',
                                         'dispatch-desktop', 'reconcile-desktop', 'run-desktop', 'collect'])
    parser.add_argument('--task-id')
    parser.add_argument('--instruction-file', type=Path)
    parser.add_argument('--input', action='append', default=[], type=Path)
    parser.add_argument('--wait-seconds', type=int, default=180)
    args = parser.parse_args()
    store = WorkBuddyStore()
    if args.action == 'gui':
        import tkinter as tk
        from agent_service.workbuddy_panel import WorkBuddyPanel
        root = tk.Tk()
        root.withdraw()
        panel = WorkBuddyPanel(root, store=store, task_id=args.task_id)
        def close():
            panel.close()
            root.destroy()
        panel.window.protocol('WM_DELETE_WINDOW', close)
        root.mainloop()
        return
    if args.action == 'prepare':
        if args.instruction_file is None:
            parser.error('--instruction-file required')
        result = store.prepare(args.instruction_file.read_text('utf-8-sig'), args.input)
    else:
        if args.task_id is None:
            parser.error('--task-id required')
        action = {'stage-desktop': 'stage_desktop', 'dispatch-desktop': 'dispatch_desktop',
                  'reconcile-desktop': 'reconcile_desktop',
                  'run-desktop': 'dispatch_desktop'}.get(args.action, args.action)
        if not 1 <= args.wait_seconds <= 600:
            parser.error('--wait-seconds must be 1..600')
        result = getattr(store, action)(args.task_id)
        if args.action == 'run-desktop':
            from agent_service.workbuddy_desktop import wait_and_collect
            result = wait_and_collect(store, args.task_id, seconds=args.wait_seconds)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
