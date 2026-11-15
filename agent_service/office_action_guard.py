"""Reuse Windows input epochs and native ownership for Office COM calls."""
from pathlib import Path


class OfficeGuard:
    def __init__(self, app, document, path, word):
        import win32gui
        import win32process
        from .windows_access import _input_epoch
        self.gui, self.process, self.epoch = win32gui, win32process, _input_epoch
        self.input = self.epoch()
        self.app, self.document, self.path, self.word = app, document, Path(path).resolve(), word
        self.hwnd = int(document.ActiveWindow.Hwnd if word else app.Hwnd)
        if not self.hwnd or not self.gui.IsWindow(self.hwnd):
            raise ValueError('office_action_window_unavailable')
        self.root = self.gui.GetAncestor(self.hwnd, 2)
        self.identity = self.process.GetWindowThreadProcessId(self.root)
        self.check()

    def untouched(self):
        return self.epoch() == self.input

    def check(self):
        if not self.untouched(): raise ValueError('office_action_user_takeover')
        if (not self.gui.IsWindow(self.root) or not self.gui.IsWindowEnabled(self.root)
                or self.process.GetWindowThreadProcessId(self.root) != self.identity):
            raise ValueError('office_action_window_changed')
        if Path(str(self.document.FullName)).resolve() != self.path:
            raise ValueError('office_action_document_changed')
        collection = self.app.Documents if self.word else self.app.Workbooks
        active = self.app.ActiveDocument if self.word else self.app.ActiveWorkbook
        if int(collection.Count) != 1 or Path(str(active.FullName)).resolve() != self.path:
            raise ValueError('office_action_document_changed')
        blocked = []
        def visit(hwnd, _):
            if hwnd == self.root or not self.gui.IsWindowVisible(hwnd): return
            if self.process.GetWindowThreadProcessId(hwnd)[1] != self.identity[1]: return
            # Same narrowly scoped decoration rule as the Winapp/MCP native
            # observation path; an actual WPS popup is still blocked.
            if (self.gui.GetClassName(hwnd) == 'KLiteMainWindowShadowBorder'
                    and self.gui.GetWindowLong(hwnd, -20) & 0x80080 == 0x80080
                    and not self.gui.GetWindowText(hwnd)):
                return
            owner = self.gui.GetWindow(hwnd, 4)
            if owner and self.gui.GetAncestor(owner, 2) == self.root:
                blocked.append(hwnd)
        self.gui.EnumWindows(visit, None)
        if blocked:
            import json
            diagnostic = self.path.parent / 'guard-popup.json'
            if not diagnostic.exists():
                value = {'root': self.root, 'app_hwnd': self.hwnd,
                         'root_class': self.gui.GetClassName(self.root),
                         'root_visible': bool(self.gui.IsWindowVisible(self.root)),
                         'blocked': [{'hwnd': h, 'class': self.gui.GetClassName(h),
                                      'bounds': list(self.gui.GetWindowRect(h)),
                                      'title': self.gui.GetWindowText(h), 'owner': self.gui.GetWindow(h, 4)} for h in blocked]}
                with diagnostic.open('x', encoding='utf-8') as f: json.dump(value, f, ensure_ascii=False)
            raise ValueError('office_action_unexpected_popup')
        if not self.untouched(): raise ValueError('office_action_user_takeover')
