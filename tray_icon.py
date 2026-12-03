"""Windows notification-area entry point for the independent RSM popup."""
import os


class TrayIcon:
    def __init__(self, root, icon_path, open_popup, exit_app):
        import win32api
        import win32con
        import win32gui
        from pywintypes import error as WindowsError

        self.root = root
        self.api, self.con, self.gui = win32api, win32con, win32gui
        self.WindowsError = WindowsError
        self.open_popup = open_popup
        self.exit_app = exit_app
        self.instance = win32api.GetModuleHandle(None)
        self.class_name = f'RSMTrayWindow-{os.getpid()}'
        self.tray_message = win32con.WM_APP + 1
        self.taskbar_created = win32gui.RegisterWindowMessage('TaskbarCreated')
        self.hwnd = None
        self.icon = None
        self.registered_class = False
        self.loaded_icon = False
        self.visible = False
        self.retry = None
        try:
            try:
                self.icon = win32gui.LoadImage(
                    0, str(icon_path), win32con.IMAGE_ICON, 0, 0,
                    win32con.LR_LOADFROMFILE | win32con.LR_DEFAULTSIZE)
                self.loaded_icon = True
            except WindowsError:
                self.icon = win32gui.LoadIcon(0, win32con.IDI_APPLICATION)
            window_class = win32gui.WNDCLASS()
            window_class.hInstance = self.instance
            window_class.lpszClassName = self.class_name
            window_class.lpfnWndProc = self.window_proc
            win32gui.RegisterClass(window_class)
            self.registered_class = True
            self.hwnd = win32gui.CreateWindow(self.class_name, 'Random Skin Manager',
                                              0, 0, 0, 0, 0, 0, 0, self.instance, None)
            self.add_icon()
        except (OSError, WindowsError) as exc:
            self.close()
            raise OSError('Could not initialize the Windows notification icon') from exc

    def add_icon(self):
        if self.retry is not None:
            self.root.after_cancel(self.retry)
            self.retry = None
        if self.hwnd is None:
            return
        gui = self.gui
        flags = gui.NIF_ICON | gui.NIF_MESSAGE | gui.NIF_TIP
        data = (self.hwnd, 1, flags, self.tray_message, self.icon, 'Random Skin Manager')
        try:
            gui.Shell_NotifyIcon(gui.NIM_ADD, data)
        except self.WindowsError:
            # Explorer may still be starting or restarting.
            self.retry = self.root.after(2000, self.add_icon)
        else:
            self.visible = True

    def window_proc(self, hwnd, message, wparam, lparam):
        if message == self.taskbar_created:
            self.visible = False
            self.add_icon()
            return 0
        if message == self.tray_message:
            event = lparam & 0xffff
            if event == self.con.WM_RBUTTONUP:
                self.show_menu()
            elif event == self.con.WM_LBUTTONDBLCLK:
                self.root.after_idle(self.open_popup)
            return 0
        return self.gui.DefWindowProc(hwnd, message, wparam, lparam)

    def show_menu(self):
        gui, con = self.gui, self.con
        menu = gui.CreatePopupMenu()
        try:
            gui.AppendMenu(menu, con.MF_STRING, 1, 'RSM 열기')
            gui.SetMenuDefaultItem(menu, 1, False)
            gui.AppendMenu(menu, con.MF_SEPARATOR, 0, '')
            gui.AppendMenu(menu, con.MF_STRING, 2, '종료')
            x, y = self.api.GetCursorPos()
            try:
                gui.SetForegroundWindow(self.hwnd)
            except self.WindowsError:
                pass
            try:
                choice = gui.TrackPopupMenu(menu, con.TPM_RETURNCMD | con.TPM_RIGHTBUTTON,
                                           x, y, 0, self.hwnd, None)
            except self.WindowsError:
                choice = 0
            gui.PostMessage(self.hwnd, con.WM_NULL, 0, 0)
        finally:
            gui.DestroyMenu(menu)
        callback = {1: self.open_popup, 2: self.exit_app}.get(choice)
        if callback is not None:
            self.root.after_idle(callback)

    def close(self):
        if self.retry is not None:
            self.root.after_cancel(self.retry)
            self.retry = None
        gui = self.gui
        if self.hwnd is not None:
            if self.visible:
                try:
                    gui.Shell_NotifyIcon(gui.NIM_DELETE, (self.hwnd, 1))
                except self.WindowsError:
                    pass
            self.visible = False
            gui.DestroyWindow(self.hwnd)
            self.hwnd = None
        if self.registered_class:
            gui.UnregisterClass(self.class_name, self.instance)
            self.registered_class = False
        if self.loaded_icon:
            gui.DestroyIcon(self.icon)
            self.loaded_icon = False
        self.icon = None
