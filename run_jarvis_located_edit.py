"""Open the same located Office edit panel, optionally restoring a saved session."""
import argparse
from pathlib import Path


def main():
    import tkinter as tk
    from agent_service.located_edit_panel import open_panel
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--task', type=Path)
    group.add_argument('--resume', type=Path)
    args = parser.parse_args()
    root = tk.Tk()
    root.withdraw()
    panel = open_panel(root, task_root=args.task, session_root=args.resume)
    def done():
        if panel.closed:
            root.destroy()
        else:
            root.after(200, done)
    root.after(200, done)
    root.mainloop()


if __name__ == '__main__':
    main()
