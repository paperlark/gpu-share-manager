using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using Microsoft.Win32;

public static class UninstallerProgram {
    public const string AppTitle = "GPU 共享管理器";
    public const string ExeName = "GPU 共享管理器.exe";
    public const string AppVersion = "1.1.2";
    const string UninstallRegPath = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\GPUShareManager";

    [DllImport("user32.dll", SetLastError = true, CharSet = CharSet.Auto)]
    static extern IntPtr SendMessageTimeout(
        IntPtr hWnd, uint Msg, UIntPtr wParam, string lParam,
        uint fuFlags, uint uTimeout, out UIntPtr lpdwResult);

    static void BroadcastEnvironmentChange() {
        try {
            UIntPtr res;
            SendMessageTimeout(new IntPtr(0xFFFF), 0x001A, UIntPtr.Zero, "Environment", 0x0002, 3000, out res);
        } catch { }
    }

    static string NormalizePathEntry(string p) {
        if (string.IsNullOrWhiteSpace(p)) return "";
        string s = p.Trim().Trim('"').Trim();
        if (s.Length > 3) s = s.TrimEnd('\\', '/');
        return s;
    }

    static bool IsDangerousDir(string path) {
        string full = Path.GetFullPath(path).TrimEnd('\\');
        string root = Path.GetPathRoot(full).TrimEnd('\\');
        if (string.Equals(full, root, StringComparison.OrdinalIgnoreCase)) return true;
        string win = Environment.GetFolderPath(Environment.SpecialFolder.Windows).TrimEnd('\\');
        if (full.StartsWith(win, StringComparison.OrdinalIgnoreCase)) return true;
        string pf = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles).TrimEnd('\\');
        if (string.Equals(full, pf, StringComparison.OrdinalIgnoreCase)) return true;
        string prof = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile).TrimEnd('\\');
        if (string.Equals(full, prof, StringComparison.OrdinalIgnoreCase)) return true;
        return false;
    }

    static bool LooksLikeInstallDir(string fullDir) {
        return File.Exists(Path.Combine(fullDir, "app", "cli.py"))
            && (File.Exists(Path.Combine(fullDir, ExeName))
                || File.Exists(Path.Combine(fullDir, "gpu-share.cmd")));
    }

    static bool IsFileLocked(string filePath) {
        if (!File.Exists(filePath)) return false;
        try {
            using (var fs = new FileStream(filePath, FileMode.Open, FileAccess.ReadWrite, FileShare.Read | FileShare.Delete)) {
                return false;
            }
        } catch (IOException) {
            return true;
        } catch (UnauthorizedAccessException) {
            return true;
        }
    }

    static bool WaitUntilUnlocked(string filePath, int attempts = 12, int delayMs = 200) {
        for (int i = 0; i < attempts; i++) {
            if (!IsFileLocked(filePath)) return true;
            Thread.Sleep(delayMs);
        }
        return !IsFileLocked(filePath);
    }

    static void DeleteFileWithRetry(string path, int attempts = 8, int delayMs = 200) {
        for (int i = 0; i < attempts; i++) {
            if (!File.Exists(path)) return;
            try {
                File.Delete(path);
                return;
            } catch (Exception) {
                if (i + 1 >= attempts) throw;
                Thread.Sleep(delayMs);
            }
        }
    }

    static void DeleteDirWithRetry(string path, int attempts = 8, int delayMs = 250) {
        for (int i = 0; i < attempts; i++) {
            if (!Directory.Exists(path)) return;
            try {
                Directory.Delete(path, true);
                return;
            } catch (Exception) {
                if (i + 1 >= attempts) throw;
                Thread.Sleep(delayMs);
            }
        }
    }

    static string GetShortcutTarget(string lnkPath) {
        if (!File.Exists(lnkPath)) return "";
        Type shellType = Type.GetTypeFromProgID("WScript.Shell");
        if (shellType == null) return "";
        object shell = null;
        object sc = null;
        try {
            shell = Activator.CreateInstance(shellType);
            sc = shellType.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[] { lnkPath });
            object target = sc.GetType().InvokeMember("TargetPath", BindingFlags.GetProperty, null, sc, null);
            return target as string ?? "";
        } catch {
            return "";
        } finally {
            if (sc != null) Marshal.FinalReleaseComObject(sc);
            if (shell != null) Marshal.FinalReleaseComObject(shell);
        }
    }

    static bool RemoveFromUserPath(string fullDir) {
        string target = NormalizePathEntry(fullDir);
        if (string.IsNullOrEmpty(target)) return false;
        try {
            using (RegistryKey key = Registry.CurrentUser.OpenSubKey("Environment", true)) {
                if (key == null) return false;
                object rawObj = key.GetValue("Path", null, RegistryValueOptions.DoNotExpandEnvironmentNames);
                if (rawObj == null) return false;
                string raw = rawObj as string ?? "";
                RegistryValueKind kind = key.GetValueKind("Path");
                if (kind != RegistryValueKind.String && kind != RegistryValueKind.ExpandString) {
                    kind = RegistryValueKind.ExpandString;
                }
                var parts = raw.Split(new[] { ';' }, StringSplitOptions.RemoveEmptyEntries)
                               .Select(x => x.Trim())
                               .Where(x => !string.IsNullOrEmpty(x))
                               .ToList();
                var kept = parts.Where(x => !string.Equals(NormalizePathEntry(x), target, StringComparison.OrdinalIgnoreCase)).ToList();
                if (kept.Count == parts.Count) return false;
                if (kept.Count == 0) {
                    key.DeleteValue("Path", false);
                } else {
                    key.SetValue("Path", string.Join(";", kept), kind);
                }
                BroadcastEnvironmentChange();
                return true;
            }
        } catch {
            return false;
        }
    }

    static bool RemoveAutostartRegIfMatching(string fullDir) {
        string rootWithSep = NormalizePathEntry(fullDir) + "\\";
        try {
            using (RegistryKey key = Registry.CurrentUser.OpenSubKey(@"Software\Microsoft\Windows\CurrentVersion\Run", true)) {
                if (key == null) return false;
                string raw = key.GetValue("GPUShareManager", null) as string;
                if (string.IsNullOrWhiteSpace(raw)) return false;
                string s = raw.Trim();
                string exe = s;
                if (s[0] == '"') {
                    int end = s.IndexOf('"', 1);
                    if (end > 1) exe = s.Substring(1, end - 1);
                } else {
                    int sp = s.IndexOf(' ');
                    if (sp > 0) exe = s.Substring(0, sp);
                }
                string normExe = NormalizePathEntry(exe);
                if (!normExe.StartsWith(rootWithSep, StringComparison.OrdinalIgnoreCase)) {
                    return false;
                }
                key.DeleteValue("GPUShareManager", false);
                return true;
            }
        } catch {
            return false;
        }
    }

    static bool RemoveUninstallRegIfMatching(string fullDir) {
        string target = NormalizePathEntry(fullDir);
        try {
            using (RegistryKey key = Registry.CurrentUser.OpenSubKey(UninstallRegPath, false)) {
                if (key == null) return false;
                string loc = key.GetValue("InstallLocation", "") as string ?? "";
                if (!string.IsNullOrEmpty(loc) && !string.Equals(NormalizePathEntry(loc), target, StringComparison.OrdinalIgnoreCase)) {
                    return false;
                }
            }
            Registry.CurrentUser.DeleteSubKeyTree(UninstallRegPath, false);
            return true;
        } catch {
            return false;
        }
    }

    static int RemoveMatchingShortcuts(string fullDir) {
        int removed = 0;
        string rootWithSep = NormalizePathEntry(fullDir) + "\\";
        try {
            string desk = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), AppTitle + ".lnk");
            if (File.Exists(desk)) {
                string t = GetShortcutTarget(desk);
                if (t.StartsWith(rootWithSep, StringComparison.OrdinalIgnoreCase)) {
                    File.Delete(desk);
                    removed++;
                }
            }
        } catch { }

        try {
            string smDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs), AppTitle);
            if (Directory.Exists(smDir)) {
                foreach (string lnk in Directory.GetFiles(smDir, "*.lnk")) {
                    string t = GetShortcutTarget(lnk);
                    if (t.StartsWith(rootWithSep, StringComparison.OrdinalIgnoreCase)) {
                        try { File.Delete(lnk); removed++; } catch { }
                    }
                }
                try {
                    if (!Directory.EnumerateFileSystemEntries(smDir).Any()) {
                        Directory.Delete(smDir, false);
                    }
                } catch { }
            }
        } catch { }
        return removed;
    }

    static string RunHiddenCli(string fullDir, string args, int timeoutMs, out int exitCode) {
        exitCode = -1;
        string pyExe = Path.Combine(fullDir, "python", "python.exe");
        string cliPy = Path.Combine(fullDir, "app", "cli.py");
        if (!File.Exists(pyExe) || !File.Exists(cliPy)) return "";
        try {
            var psi = new ProcessStartInfo {
                FileName = pyExe,
                Arguments = "-B \"" + cliPy + "\" --data-dir \"" + Path.Combine(fullDir, "data") + "\" " + args,
                WorkingDirectory = fullDir,
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
            };
            psi.EnvironmentVariables["PYTHONUTF8"] = "1";
            using (var proc = Process.Start(psi)) {
                string stdout = proc.StandardOutput.ReadToEnd();
                if (!proc.WaitForExit(timeoutMs)) {
                    try { proc.Kill(); } catch { }
                    return stdout;
                }
                exitCode = proc.ExitCode;
                return stdout;
            }
        } catch {
            return "";
        }
    }

    static void ScheduleSelfDelete(string selfExePath, string fullDir, bool removeEmptyDir) {
        try {
            string escapedExe = selfExePath.Replace("\"", "\"\"");
            string cmd = "ping 127.0.0.1 -n 2 >nul & del /f /q \"" + escapedExe + "\" >nul 2>nul";
            if (removeEmptyDir) {
                string escapedDir = fullDir.Replace("\"", "\"\"");
                cmd += " & rd \"" + escapedDir + "\" >nul 2>nul";
            }
            var psi = new ProcessStartInfo {
                FileName = Environment.GetEnvironmentVariable("COMSPEC") ?? "cmd.exe",
                Arguments = "/c " + cmd,
                WorkingDirectory = Path.GetTempPath(),
                UseShellExecute = false,
                CreateNoWindow = true,
                WindowStyle = ProcessWindowStyle.Hidden,
            };
            Process.Start(psi);
        } catch { }
    }

    public struct UninstallResult {
        public bool PathRemoved;
        public bool RegRemoved;
        public int ShortcutsRemoved;
        public bool DataPurged;
    }

    static UninstallResult RunUninstallCore(string targetDir, bool purgeData, bool force, bool scheduleSelfCleanup, Action<int, string> progress) {
        string fullDir = NormalizePathEntry(Path.GetFullPath(targetDir.Trim()));
        if (string.IsNullOrEmpty(fullDir) || IsDangerousDir(fullDir)) {
            throw new InvalidOperationException("卸载目录路径不合法，已中止操作：" + fullDir);
        }
        if (!Directory.Exists(fullDir) || !LooksLikeInstallDir(fullDir)) {
            throw new InvalidOperationException("未在目标目录检测到 " + AppTitle + " 安装文件：" + fullDir);
        }

        progress(8, "正在检查程序与后台守护进程状态…");
        string exePath = Path.Combine(fullDir, ExeName);
        if (!WaitUntilUnlocked(exePath)) {
            throw new InvalidOperationException("检测到「" + ExeName + "」正在运行。\n\n请先确认是否仍有生效中的 GPU 授权，正常关闭主窗口后再执行卸载。");
        }

        string daemonJson = Path.Combine(fullDir, "data", "daemon.json");
        if (File.Exists(daemonJson)) {
            int ec;
            string statusOut = RunHiddenCli(fullDir, "status --json", 6000, out ec);
            if (ec == 0 && !string.IsNullOrEmpty(statusOut)) {
                var m = Regex.Match(statusOut, "\"active_leases\"\\s*:\\s*(\\d+)");
                int active = m.Success ? int.Parse(m.Groups[1].Value) : 0;
                if (active > 0 && !force) {
                    throw new InvalidOperationException("检测到当前有 " + active + " 条生效中的 GPU 授权，已中止卸载以防中断使用。\n\n请先撤销授权后重试，或在命令行加 --force 强制卸载。");
                }
            }
            progress(18, "正在停止本地后台守护进程…");
            RunHiddenCli(fullDir, "daemon stop", 15000, out ec);
            Thread.Sleep(250);
        }

        var result = new UninstallResult { DataPurged = purgeData };

        progress(32, "正在清理当前用户 PATH 环境变量…");
        result.PathRemoved = RemoveFromUserPath(fullDir);

        progress(45, "正在清理桌面与开始菜单快捷方式…");
        result.ShortcutsRemoved = RemoveMatchingShortcuts(fullDir);

        progress(55, "正在清理系统应用卸载与自启注册项…");
        RemoveAutostartRegIfMatching(fullDir);
        result.RegRemoved = RemoveUninstallRegIfMatching(fullDir);

        progress(68, "正在删除程序文件与内置 Python 运行时…");
        // 仅移除 Windows 安装包附带的说明，保留用户自己的 README 和编号笔记。
        foreach (string relFile in new[] {
            ExeName, "gpu-share.cmd", "LICENSE", "00 快速上手与便携迁移.md",
            "01 自用教程｜在家连接和给别人开通.md", "02 他用教程｜发给借用人和他的AI.md",
            "03 组内多机共享设计.md"
        }) {
            string p = Path.Combine(fullDir, relFile);
            if (File.Exists(p)) {
                try { DeleteFileWithRetry(p); } catch (Exception ex) {
                    throw new InvalidOperationException("无法删除文件 " + relFile + "（可能正被占用）：" + ex.Message);
                }
            }
        }
        foreach (string relDir in new[] { "app", "python", "easytier" }) {
            string d = Path.Combine(fullDir, relDir);
            if (Directory.Exists(d)) {
                try { DeleteDirWithRetry(d); } catch (Exception ex) {
                    throw new InvalidOperationException("无法删除目录 " + relDir + "（可能仍有终端或进程占用）：" + ex.Message);
                }
            }
        }

        if (purgeData) {
            progress(86, "正在删除本地数据目录 data\\ …");
            string dataDir = Path.Combine(fullDir, "data");
            if (Directory.Exists(dataDir)) {
                try { DeleteDirWithRetry(dataDir); } catch (Exception ex) {
                    throw new InvalidOperationException("无法删除 data\\ 目录：" + ex.Message);
                }
            }
        }

        string selfExe = Assembly.GetExecutingAssembly().Location;
        string rootWithSep = fullDir + "\\";
        if (scheduleSelfCleanup && !string.IsNullOrEmpty(selfExe) && selfExe.StartsWith(rootWithSep, StringComparison.OrdinalIgnoreCase)) {
            progress(96, "正在完成卸载收尾…");
            ScheduleSelfDelete(selfExe, fullDir, purgeData);
        }

        progress(100, purgeData
            ? "卸载完成！已移除环境变量、快捷方式及全部文件。"
            : "卸载完成！已移除环境变量与程序文件，data\\ 配置已保留。");
        return result;
    }

    static SolidColorBrush Hex(string h) { return (SolidColorBrush)new BrushConverter().ConvertFromString(h); }

    [STAThread]
    public static int Main(string[] args) {
        string targetDir = AppDomain.CurrentDomain.BaseDirectory;
        bool silentMode = false;
        bool purgeData = false;
        bool force = false;
        bool noSelfDelete = false;

        for (int i = 0; i < args.Length; i++) {
            string a = args[i];
            if (a.Equals("--dir", StringComparison.OrdinalIgnoreCase) && i + 1 < args.Length) {
                targetDir = args[++i].Trim('"');
            } else if (a.Equals("--silent", StringComparison.OrdinalIgnoreCase) || a.Equals("/S", StringComparison.OrdinalIgnoreCase)) {
                silentMode = true;
            } else if (a.Equals("--purge-data", StringComparison.OrdinalIgnoreCase)) {
                purgeData = true;
            } else if (a.Equals("--force", StringComparison.OrdinalIgnoreCase)) {
                force = true;
            } else if (a.Equals("--no-self-delete", StringComparison.OrdinalIgnoreCase)) {
                noSelfDelete = true;
            }
        }

        if (silentMode) {
            try { Console.OutputEncoding = new UTF8Encoding(false); } catch { }
            try {
                RunUninstallCore(targetDir, purgeData, force, !noSelfDelete, (p, m) => { });
                return 0;
            } catch (Exception ex) {
                Console.Error.WriteLine(ex.Message);
                return 1;
            }
        }

        string displayDir = NormalizePathEntry(Path.GetFullPath(targetDir));
        var app = new Application();
        var win = new Window {
            Title = "卸载 " + AppTitle + " v" + AppVersion,
            Width = 540,
            SizeToContent = SizeToContent.Height,
            ResizeMode = ResizeMode.NoResize,
            WindowStartupLocation = WindowStartupLocation.CenterScreen,
            Background = Hex("#F5F7FB"),
            Foreground = Hex("#162033"),
            FontFamily = new FontFamily("Segoe UI, Microsoft YaHei UI"),
            FontSize = 13.5,
        };

        var root = new StackPanel { Margin = new Thickness(26, 22, 26, 22) };

        var banner = new Border {
            CornerRadius = new CornerRadius(14),
            Padding = new Thickness(20, 16, 20, 16),
            Margin = new Thickness(0, 0, 0, 16),
            Background = new LinearGradientBrush(Color.FromRgb(198, 40, 40), Color.FromRgb(229, 83, 75), 30),
        };
        var bStack = new StackPanel();
        bStack.Children.Add(new TextBlock {
            Text = "卸载 " + AppTitle + "  v" + AppVersion,
            FontSize = 19, FontWeight = FontWeights.SemiBold, Foreground = Brushes.White
        });
        bStack.Children.Add(new TextBlock {
            Text = "将自动清理程序文件、当前用户 PATH 环境变量、快捷方式与卸载注册项",
            FontSize = 12.5, Foreground = Hex("#FFEAEA"), Margin = new Thickness(0, 6, 0, 0), TextWrapping = TextWrapping.Wrap
        });
        banner.Child = bStack;
        root.Children.Add(banner);

        var card = new Border {
            Background = Brushes.White,
            BorderBrush = Hex("#DCE3EE"),
            BorderThickness = new Thickness(1),
            CornerRadius = new CornerRadius(12),
            Padding = new Thickness(16, 14, 16, 14),
            Margin = new Thickness(0, 0, 0, 14),
        };
        var cStack = new StackPanel();
        cStack.Children.Add(new TextBlock {
            Text = "卸载目录：" + displayDir,
            FontWeight = FontWeights.SemiBold, TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 0, 0, 10)
        });
        cStack.Children.Add(new TextBlock {
            Text = "• 自动移除当前用户 PATH 中的本目录（删除 gpu-share 环境变量）\n"
                 + "• 自动清理桌面、开始菜单快捷方式及系统「应用和功能」记录\n"
                 + "• 默认完整保留 data\\ 中的主机配置与历史记录（勾选下方选项可一并清空）",
            Foreground = Hex("#4B5B73"), FontSize = 12.5, TextWrapping = TextWrapping.Wrap, LineHeight = 20, Margin = new Thickness(0, 0, 0, 12)
        });

        var cbPurge = new CheckBox {
            Content = "同时彻底删除 data\\ 数据目录（主机配置、历史记录与密钥，删除后不可恢复）",
            IsChecked = purgeData,
            Foreground = Hex("#B71C1C"),
        };
        cStack.Children.Add(cbPurge);
        card.Child = cStack;
        root.Children.Add(card);

        var bar = new ProgressBar { Height = 8, Minimum = 0, Maximum = 100, Value = 0, Visibility = Visibility.Collapsed, Margin = new Thickness(0, 0, 0, 6) };
        var statusTxt = new TextBlock {
            Text = "提示：若当前有生效中的 GPU 授权，请先撤销后再卸载。",
            Foreground = Hex("#5B6A82"), FontSize = 12, TextWrapping = TextWrapping.Wrap, Margin = new Thickness(2, 0, 2, 14)
        };
        root.Children.Add(bar);
        root.Children.Add(statusTxt);

        var btnRow = new StackPanel { Orientation = Orientation.Horizontal, HorizontalAlignment = HorizontalAlignment.Right };
        var btnCancel = new Button { Content = "取消", MinWidth = 82, Height = 36, Margin = new Thickness(0, 0, 10, 0), Cursor = System.Windows.Input.Cursors.Hand };
        var btnUninstall = new Button {
            Content = "确认卸载",
            MinWidth = 128, Height = 36, Padding = new Thickness(16, 0, 16, 0),
            Background = Hex("#C62828"), Foreground = Brushes.White, BorderBrush = Hex("#A31F1F"),
            FontWeight = FontWeights.SemiBold, Cursor = System.Windows.Input.Cursors.Hand
        };
        btnRow.Children.Add(btnCancel);
        btnRow.Children.Add(btnUninstall);
        root.Children.Add(btnRow);

        bool busy = false;
        btnCancel.Click += (s, e) => { if (!busy) win.Close(); };

        btnUninstall.Click += (s, e) => {
            if (busy) return;
            bool doPurge = cbPurge.IsChecked == true;
            if (doPurge) {
                var ans = MessageBox.Show(win,
                    "你勾选了「同时彻底删除 data\\ 数据目录」，这会清空所有主机配置、授权历史与监控记录且不可恢复。\n\n确认继续彻底卸载吗？",
                    "二次确认", MessageBoxButton.YesNo, MessageBoxImage.Warning);
                if (ans != MessageBoxResult.Yes) return;
            }
            busy = true;
            btnUninstall.IsEnabled = btnCancel.IsEnabled = cbPurge.IsEnabled = false;
            bar.Visibility = Visibility.Visible;
            bar.Value = 5;

            var worker = new Thread(() => {
                try {
                    var res = RunUninstallCore(displayDir, doPurge, force, !noSelfDelete, (pct, msg) => {
                        win.Dispatcher.BeginInvoke(new Action(() => {
                            bar.Value = pct;
                            statusTxt.Text = msg;
                            statusTxt.Foreground = Hex("#C62828");
                        }));
                    });
                    win.Dispatcher.BeginInvoke(new Action(() => {
                        busy = false;
                        statusTxt.Foreground = Hex("#156B3D");
                        string detail = AppTitle + " 已卸载完成。\n\n"
                            + (res.PathRemoved ? "• 已从当前用户 PATH 环境变量中移除本目录\n" : "• 当前用户 PATH 中未包含本目录（无需清理）\n")
                            + (res.ShortcutsRemoved > 0 ? "• 已清理 " + res.ShortcutsRemoved + " 个快捷方式\n" : "")
                            + (res.RegRemoved ? "• 已清理系统「应用和功能」卸载记录\n" : "")
                            + (doPurge
                                ? "• 已彻底清空 data\\ 数据目录"
                                : "• 你的 data\\ 数据目录已保留在：\n  " + Path.Combine(displayDir, "data"));
                        MessageBox.Show(win, detail, "卸载完成", MessageBoxButton.OK, MessageBoxImage.Information);
                        win.Close();
                    }));
                } catch (Exception ex) {
                    win.Dispatcher.BeginInvoke(new Action(() => {
                        busy = false;
                        btnUninstall.IsEnabled = btnCancel.IsEnabled = cbPurge.IsEnabled = true;
                        statusTxt.Text = "卸载未完成：" + ex.Message.Replace("\n", " ");
                        statusTxt.Foreground = Hex("#C62828");
                        MessageBox.Show(win, ex.Message, "无法完成卸载", MessageBoxButton.OK, MessageBoxImage.Warning);
                    }));
                }
            }) { IsBackground = true };
            worker.Start();
        };

        win.Content = root;
        app.Run(win);
        return 0;
    }
}
