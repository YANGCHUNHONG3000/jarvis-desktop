"""Local entry for Windows goals. Loading a saved task never executes it."""
import argparse
from pathlib import Path


def main():
    import tkinter as tk
    from tkinter import ttk
    from agent_service.windows_panel import WindowsPanel
    from agent_service import windows_task
    parser = argparse.ArgumentParser()
    parser.add_argument('--resume', type=Path)
    args = parser.parse_args()
    root = tk.Tk()
    root.title('Jarvis · Windows目标')
    root.geometry('1000x800')
    tab = ttk.Frame(root, padding=12)
    tab.pack(fill='both', expand=True)
    panel = WindowsPanel(tab, root)
    if args.resume:
        from agent_service.windows_visual_proposal import restore_task
        directory = args.resume
        panel.start('restore', lambda backend: restore_task(directory,backend,stop=panel.stopped.is_set))
    def close():
        if panel.running:
            panel.stop()
            root.after(200, close)
        else:
            panel.close()
            root.destroy()
    root.protocol('WM_DELETE_WINDOW', close)
    root.mainloop()


if __name__ == '__main__':
    main()
