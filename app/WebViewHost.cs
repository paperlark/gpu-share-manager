using System;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Windows;
using System.Windows.Interop;
using Microsoft.Win32;

[StructLayout(LayoutKind.Sequential)]
internal struct WvRect { public int Left, Top, Right, Bottom; }

[ComImport, Guid("4e8a3389-c9d8-4bd2-b6b5-124fee6cc14d"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
internal interface ICoreWebView2CreateEnvCompleted {
    [PreserveSig] int Invoke(int errorCode, ICoreWebView2Environment env);
}

[ComImport, Guid("6c4819f3-c9b7-4260-8127-c9f5bde7f68c"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
internal interface ICoreWebView2CreateCtrlCompleted {
    [PreserveSig] int Invoke(int errorCode, ICoreWebView2Controller ctrl);
}

[ComImport, Guid("b96d755e-0319-4e92-a296-23436f46a1fc"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
internal interface ICoreWebView2Environment {
    [PreserveSig] int CreateCoreWebView2Controller(IntPtr parentWindow, ICoreWebView2CreateCtrlCompleted handler);
    [PreserveSig] int _slot4();
    [PreserveSig] int get_BrowserVersionString([MarshalAs(UnmanagedType.LPWStr)] out string version);
}

[ComImport, Guid("4d00c0d1-9434-4eb6-8078-8697a560334f"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
internal interface ICoreWebView2Controller {
    [PreserveSig] int get_IsVisible([MarshalAs(UnmanagedType.Bool)] out bool visible);
    [PreserveSig] int put_IsVisible([MarshalAs(UnmanagedType.Bool)] bool visible);
    [PreserveSig] int get_Bounds(out WvRect bounds);
    [PreserveSig] int put_Bounds(WvRect bounds);
    [PreserveSig] int get_ZoomFactor(out double zoom);
    [PreserveSig] int put_ZoomFactor(double zoom);
    [PreserveSig] int _s9(); [PreserveSig] int _s10(); [PreserveSig] int _s11(); [PreserveSig] int _s12();
    [PreserveSig] int _s13(); [PreserveSig] int _s14(); [PreserveSig] int _s15(); [PreserveSig] int _s16();
    [PreserveSig] int _s17(); [PreserveSig] int _s18(); [PreserveSig] int _s19(); [PreserveSig] int _s20();
    [PreserveSig] int _s21(); [PreserveSig] int _s22();
    [PreserveSig] int NotifyParentWindowPositionChanged();
    [PreserveSig] int Close();
    [PreserveSig] int get_CoreWebView2(out ICoreWebView2 webview);
}

[ComImport, Guid("76eceacb-0462-4d94-ac83-423a6793775e"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
internal interface ICoreWebView2 {
    [PreserveSig] int _s3();
    [PreserveSig] int get_Source([MarshalAs(UnmanagedType.LPWStr)] out string uri);
    [PreserveSig] int Navigate([MarshalAs(UnmanagedType.LPWStr)] string uri);
    [PreserveSig] int NavigateToString([MarshalAs(UnmanagedType.LPWStr)] string html);
}

internal sealed class WvEnvHandler : ICoreWebView2CreateEnvCompleted {
    readonly Action<int, ICoreWebView2Environment> cb;
    public WvEnvHandler(Action<int, ICoreWebView2Environment> c) { cb = c; }
    public int Invoke(int hr, ICoreWebView2Environment env) { cb(hr, env); return 0; }
}

internal sealed class WvCtrlHandler : ICoreWebView2CreateCtrlCompleted {
    readonly Action<int, ICoreWebView2Controller> cb;
    public WvCtrlHandler(Action<int, ICoreWebView2Controller> c) { cb = c; }
    public int Invoke(int hr, ICoreWebView2Controller ctrl) { cb(hr, ctrl); return 0; }
}

public sealed class WebViewHost : HwndHost {
    const int WS_CHILD = 0x40000000, WS_VISIBLE = 0x10000000, WS_CLIPCHILDREN = 0x02000000;
    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateWindowEx(int exStyle, string cls, string name, int style, int x, int y, int w, int h,
        IntPtr parent, IntPtr menu, IntPtr inst, IntPtr param);
    [DllImport("user32.dll")] static extern bool DestroyWindow(IntPtr hwnd);
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr hwnd, int cmd);
    [DllImport("user32.dll")] static extern bool GetClientRect(IntPtr hwnd, out WvRect rect);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr LoadLibrary(string path);
    [DllImport("kernel32.dll", CharSet = CharSet.Ansi, SetLastError = true)]
    static extern IntPtr GetProcAddress(IntPtr mod, string name);
    [UnmanagedFunctionPointer(CallingConvention.StdCall, CharSet = CharSet.Unicode)]
    delegate int CreateEnvFn([MarshalAs(UnmanagedType.Bool)] bool checkRunning, int runtimeType,
        string userDataFolder, IntPtr envOptions, ICoreWebView2CreateEnvCompleted handler);

    static IntPtr runtimeModule;
    static CreateEnvFn createEnv;

    IntPtr hostHwnd;
    ICoreWebView2Controller controller;
    ICoreWebView2 webview;
    WvEnvHandler envHandler;
    WvCtrlHandler ctrlHandler;
    string pendingUri, pendingHtml;
    bool initialized, destroyed, visible = true;
    int lastW = 1, lastH = 1;

    public bool IsReady { get { return webview != null && !destroyed; } }
    public event Action Ready;
    public event Action<string> Failed;

    static string FindRuntimeDll() {
        foreach (var root in new[] { Registry.LocalMachine, Registry.CurrentUser }) {
            foreach (var sub in new[] {
                @"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}",
                @"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}" }) {
                try {
                    using (var k = root.OpenSubKey(sub)) {
                        if (k == null) continue;
                        var pv = k.GetValue("pv") as string;
                        var loc = k.GetValue("location") as string;
                        if (!string.IsNullOrEmpty(pv) && !string.IsNullOrEmpty(loc)) {
                            var dll = Path.Combine(loc, pv, "EBWebView", "x64", "EmbeddedBrowserWebView.dll");
                            if (File.Exists(dll)) return dll;
                        }
                    }
                } catch {}
            }
        }
        var baseDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86),
            @"Microsoft\EdgeWebView\Application");
        if (Directory.Exists(baseDir)) {
            var found = Directory.GetDirectories(baseDir)
                .OrderByDescending(d => Path.GetFileName(d), StringComparer.OrdinalIgnoreCase)
                .Select(d => Path.Combine(d, "EBWebView", "x64", "EmbeddedBrowserWebView.dll"))
                .FirstOrDefault(File.Exists);
            if (found != null) return found;
        }
        return null;
    }

    static bool EnsureRuntime() {
        if (createEnv != null) return true;
        var dll = FindRuntimeDll();
        if (dll == null) return false;
        runtimeModule = LoadLibrary(dll);
        if (runtimeModule == IntPtr.Zero) return false;
        var ptr = GetProcAddress(runtimeModule, "CreateWebViewEnvironmentWithOptionsInternal");
        if (ptr == IntPtr.Zero) return false;
        createEnv = (CreateEnvFn)Marshal.GetDelegateForFunctionPointer(ptr, typeof(CreateEnvFn));
        return true;
    }

    protected override HandleRef BuildWindowCore(HandleRef hwndParent) {
        int style = WS_CHILD | WS_CLIPCHILDREN | (visible ? WS_VISIBLE : 0);
        hostHwnd = CreateWindowEx(0, "static", "", style,
            0, 0, Math.Max(1, lastW), Math.Max(1, lastH), hwndParent.Handle, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero);
        Dispatcher.BeginInvoke(new Action(InitWebView));
        return new HandleRef(this, hostHwnd);
    }

    void InitWebView() {
        if (initialized || destroyed || hostHwnd == IntPtr.Zero) return;
        initialized = true;
        try {
            if (!EnsureRuntime()) {
                RaiseFailed("当前电脑未检测到 Edge WebView2 组件，请点右上角「浏览器打开」查看报告。");
                return;
            }
            string userData = Path.Combine(AppPaths.DataDir, "WebView2Cache");
            Directory.CreateDirectory(userData);
            envHandler = new WvEnvHandler((hr, env) => {
                if (destroyed) return;
                if (hr != 0 || env == null) {
                    RaiseFailed("内嵌浏览器初始化失败 (0x" + hr.ToString("X8") + ")，请点「浏览器打开」查看报告。");
                    return;
                }
                ctrlHandler = new WvCtrlHandler((hr2, ctrl) => {
                    if (destroyed) { if (ctrl != null) ctrl.Close(); return; }
                    if (hr2 != 0 || ctrl == null) {
                        RaiseFailed("内嵌视图创建失败 (0x" + hr2.ToString("X8") + ")，请点「浏览器打开」查看报告。");
                        return;
                    }
                    controller = ctrl;
                    ICoreWebView2 core;
                    if (ctrl.get_CoreWebView2(out core) != 0 || core == null) {
                        RaiseFailed("无法获取内嵌网页内核，请点「浏览器打开」查看报告。");
                        return;
                    }
                    webview = core;
                    UpdateBounds();
                    controller.put_IsVisible(visible);
                    if (pendingUri != null) { webview.Navigate(pendingUri); pendingUri = null; pendingHtml = null; }
                    else if (pendingHtml != null) { webview.NavigateToString(pendingHtml); pendingHtml = null; }
                    var r = Ready; if (r != null) r();
                });
                int hrCreate = env.CreateCoreWebView2Controller(hostHwnd, ctrlHandler);
                if (hrCreate != 0) RaiseFailed("创建内嵌控件失败 (0x" + hrCreate.ToString("X8") + ")。");
            });
            int hr0 = createEnv(true, 0, userData, IntPtr.Zero, envHandler);
            if (hr0 != 0) RaiseFailed("启动 Edge WebView2 失败 (0x" + hr0.ToString("X8") + ")。");
        } catch (Exception ex) {
            RaiseFailed("内嵌浏览器不可用：" + ex.Message);
        }
    }

    void RaiseFailed(string msg) {
        var f = Failed;
        if (f != null) f(msg);
    }

    void UpdateBounds() {
        if (controller == null || destroyed || hostHwnd == IntPtr.Zero) return;
        WvRect rc;
        if (GetClientRect(hostHwnd, out rc) && rc.Right > 0 && rc.Bottom > 0) {
            lastW = rc.Right;
            lastH = rc.Bottom;
        }
        controller.put_Bounds(new WvRect { Left = 0, Top = 0, Right = Math.Max(1, lastW), Bottom = Math.Max(1, lastH) });
    }

    protected override void OnWindowPositionChanged(Rect rcBoundingBox) {
        base.OnWindowPositionChanged(rcBoundingBox);
        UpdateBounds();
    }

    public void NavigateFile(string path) {
        if (destroyed || string.IsNullOrEmpty(path)) return;
        string uri = new Uri(path).AbsoluteUri + "?v=" + DateTime.UtcNow.Ticks;
        if (webview != null) webview.Navigate(uri);
        else { pendingUri = uri; pendingHtml = null; }
    }

    public void NavigateHtml(string html) {
        if (destroyed) return;
        if (webview != null) webview.NavigateToString(html ?? "");
        else { pendingHtml = html; pendingUri = null; }
    }

    public void SetVisible(bool show) {
        visible = show;
        if (destroyed) return;
        if (hostHwnd != IntPtr.Zero) ShowWindow(hostHwnd, show ? 5 : 0);
        if (show) UpdateBounds();
        if (controller != null) controller.put_IsVisible(show);
    }

    public void NotifyMoved() {
        if (controller != null && !destroyed) controller.NotifyParentWindowPositionChanged();
    }

    public void CloseNow() {
        if (destroyed) return;
        destroyed = true;
        if (controller != null) {
            try { controller.Close(); } catch {}
            controller = null;
        }
        webview = null;
    }

    protected override void DestroyWindowCore(HandleRef hwnd) {
        CloseNow();
        if (hwnd.Handle != IntPtr.Zero) DestroyWindow(hwnd.Handle);
        hostHwnd = IntPtr.Zero;
    }
}
