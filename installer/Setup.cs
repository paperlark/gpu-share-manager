using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using Microsoft.Win32;

public static class InstallerProgram {
    public const string AppTitle = "GPU 共享管理器";
    public const string ExeName = "GPU 共享管理器.exe";
    public const string UninstallExeName = "uninstall.exe";
    public const string AppVersion = "1.1.1";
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

    static bool AddToUserPath(string fullDir) {
        string target = NormalizePathEntry(fullDir);
        if (string.IsNullOrEmpty(target)) return false;
        try {
            using (RegistryKey key = Registry.CurrentUser.CreateSubKey("Environment")) {
                if (key == null) return false;
                object rawObj = key.GetValue("Path", null, RegistryValueOptions.DoNotExpandEnvironmentNames);
                string raw = rawObj as string ?? "";
                RegistryValueKind kind = rawObj != null ? key.GetValueKind("Path") : RegistryValueKind.ExpandString;
                if (kind != RegistryValueKind.String && kind != RegistryValueKind.ExpandString) {
                    kind = RegistryValueKind.ExpandString;
                }
                var parts = raw.Split(new[] { ';' }, StringSplitOptions.RemoveEmptyEntries)
                               .Select(x => x.Trim())
                               .Where(x => !string.IsNullOrEmpty(x))
                               .ToList();
                bool exists = parts.Any(x => string.Equals(NormalizePathEntry(x), target, StringComparison.OrdinalIgnoreCase));
                if (!exists) {
                    parts.Add(target);
                    key.SetValue("Path", string.Join(";", parts), kind);
                    BroadcastEnvironmentChange();
                }
                return true;
            }
        } catch {
            return false;
        }
    }

    static void UpdateUninstallVersionIfMatching(string fullDir) {
        string target = NormalizePathEntry(fullDir);
        try {
            using (RegistryKey key = Registry.CurrentUser.OpenSubKey(UninstallRegPath, true)) {
                if (key == null) return;
                string loc = key.GetValue("InstallLocation", "") as string ?? "";
                if (!string.IsNullOrEmpty(loc) && string.Equals(NormalizePathEntry(loc), target, StringComparison.OrdinalIgnoreCase)) {
                    key.SetValue("DisplayVersion", AppVersion, RegistryValueKind.String);
                }
            }
        } catch { }
    }

    static void RegisterUninstallEntry(string fullDir, string exePath, string uninstallExePath) {
        try {
            using (RegistryKey key = Registry.CurrentUser.CreateSubKey(UninstallRegPath)) {
                if (key == null) return;
                key.SetValue("DisplayName", AppTitle, RegistryValueKind.String);
                key.SetValue("DisplayVersion", AppVersion, RegistryValueKind.String);
                key.SetValue("Publisher", "GPU Share Manager", RegistryValueKind.String);
                key.SetValue("DisplayIcon", exePath + ",0", RegistryValueKind.String);
                key.SetValue("InstallLocation", NormalizePathEntry(fullDir), RegistryValueKind.String);
                key.SetValue("UninstallString", "\"" + uninstallExePath + "\"", RegistryValueKind.String);
                key.SetValue("QuietUninstallString", "\"" + uninstallExePath + "\" --silent", RegistryValueKind.String);
                key.SetValue("URLInfoAbout", "https://github.com/paperlark/gpu-share-manager", RegistryValueKind.String);
                key.SetValue("NoModify", 1, RegistryValueKind.DWord);
                key.SetValue("NoRepair", 1, RegistryValueKind.DWord);
                key.SetValue("EstimatedSize", 35000, RegistryValueKind.DWord);
            }
        } catch { }
    }

    static string PickDefaultDir() {
        try {
            foreach (var d in DriveInfo.GetDrives()) {
                if (!d.IsReady || d.DriveType != DriveType.Fixed) continue;
                string root = d.RootDirectory.FullName;
                if (root.StartsWith("C:", StringComparison.OrdinalIgnoreCase)) continue;
                if (d.AvailableFreeSpace >= 100L * 1024 * 1024) {
                    return Path.Combine(root, "GPUShareManager");
                }
            }
        } catch { }
        return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), "GPUShareManager");
    }

    static bool IsDangerousDir(string path) {
        string full = Path.GetFullPath(path).TrimEnd('\\');
        string root = Path.GetPathRoot(full).TrimEnd('\\');
        if (string.Equals(full, root, StringComparison.OrdinalIgnoreCase)) return true;
        string win = Environment.GetFolderPath(Environment.SpecialFolder.Windows).TrimEnd('\\');
        if (full.StartsWith(win, StringComparison.OrdinalIgnoreCase)) return true;
        return string.Equals(full, Environment.GetFolderPath(Environment.SpecialFolder.UserProfile).TrimEnd('\\'),
                             StringComparison.OrdinalIgnoreCase);
    }

    static bool IsFileLocked(string path) {
        if (!File.Exists(path)) return false;
        try {
            using (var fs = new FileStream(path, FileMode.Open, FileAccess.ReadWrite, FileShare.Read | FileShare.Delete)) {
                return false;
            }
        } catch (IOException) {
            return true;
        } catch (UnauthorizedAccessException) {
            return true;
        }
    }

    static bool IsTargetRunning(string installDir) {
        string full = Path.GetFullPath(installDir);
        return IsFileLocked(Path.Combine(full, ExeName))
            || IsFileLocked(Path.Combine(full, "python", "python.exe"))
            || IsFileLocked(Path.Combine(full, "easytier", "easytier-core.exe"));
    }

    static void DeleteDirWithRetry(string path) {
        for (int i = 0; i < 16; i++) {
            if (!Directory.Exists(path)) return;
            try {
                Directory.Delete(path, true);
                return;
            } catch (IOException) {
                if (i == 15) throw;
            } catch (UnauthorizedAccessException) {
                if (i == 15) throw;
            }
            Thread.Sleep(250);
        }
    }

    static void CreateShortcut(string lnkPath, string targetPath, string workingDir, string description) {
        Directory.CreateDirectory(Path.GetDirectoryName(lnkPath));
        Type shellType = Type.GetTypeFromProgID("WScript.Shell");
        if (shellType == null) return;
        object shell = Activator.CreateInstance(shellType);
        object shortcut = null;
        try {
            shortcut = shellType.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[] { lnkPath });
            Type scType = shortcut.GetType();
            scType.InvokeMember("TargetPath", BindingFlags.SetProperty, null, shortcut, new object[] { targetPath });
            scType.InvokeMember("WorkingDirectory", BindingFlags.SetProperty, null, shortcut, new object[] { workingDir });
            scType.InvokeMember("Description", BindingFlags.SetProperty, null, shortcut, new object[] { description });
            scType.InvokeMember("IconLocation", BindingFlags.SetProperty, null, shortcut, new object[] { targetPath + ",0" });
            scType.InvokeMember("Save", BindingFlags.InvokeMethod, null, shortcut, null);
        } finally {
            if (shortcut != null) Marshal.FinalReleaseComObject(shortcut);
            if (shell != null) Marshal.FinalReleaseComObject(shell);
        }
    }

    static void RunInstallCore(string installDir, bool desktopShortcut, bool startMenuShortcut, bool addToPath, bool registerUninstall, Action<int, string> progress) {
        string fullDir = Path.GetFullPath(installDir.Trim());
        if (IsDangerousDir(fullDir))
            throw new InvalidOperationException("请不要直接安装到磁盘根目录或系统目录，请新建一个子文件夹（例如 D:\\GPUShareManager）。");

        progress(5, "正在检查目标目录与权限…");
        Directory.CreateDirectory(fullDir);
        string probe = Path.Combine(fullDir, Path.GetRandomFileName());
        try {
            File.WriteAllText(probe, "ok");
            File.Delete(probe);
        } catch (Exception ex) {
            throw new InvalidOperationException("所选目录没有写入权限，请更换到其他目录（例如 D:\\GPUShareManager）：" + ex.Message);
        }

        if (IsTargetRunning(fullDir)) {
            throw new InvalidOperationException("检测到目标目录中的「GPU 共享管理器.exe」正在运行。\n\n请先确认是否仍有生效中的 GPU 授权，正常关闭旧版窗口后，再点击「开始安装 / 升级」。");
        }

        string rootWithSep = fullDir.EndsWith("\\") ? fullDir : (fullDir + "\\");
        string pyDir = Path.Combine(fullDir, "python");
        using (Stream res = Assembly.GetExecutingAssembly().GetManifestResourceStream("payload.zip")) {
            if (res == null) throw new InvalidOperationException("安装包资源缺失，请重新下载安装包。");
            using (var zip = new ZipArchive(res, ZipArchiveMode.Read)) {
                var entries = zip.Entries.Where(e => !string.IsNullOrEmpty(e.Name)).ToList();
                var names = new HashSet<string>(entries.Select(e => e.FullName.Replace('/', '\\')), StringComparer.OrdinalIgnoreCase);
                if (!names.Contains(ExeName) || !names.Contains(@"app\cli.py"))
                    throw new InvalidOperationException("安装包文件不完整，请重新下载安装包。");
                bool upgrading = File.Exists(Path.Combine(fullDir, ExeName))
                    && File.Exists(Path.Combine(fullDir, "app", "cli.py"));
                // 首次安装若会覆盖同名文件或目录，先停止，保留用户已有内容。
                if (!upgrading) {
                    foreach (var item in names.Select(n => n.Split('\\')[0]).Distinct(StringComparer.OrdinalIgnoreCase)) {
                        if (item.Equals("data", StringComparison.OrdinalIgnoreCase)) continue;
                        var dest = Path.Combine(fullDir, item);
                        if (Directory.Exists(dest) || File.Exists(dest))
                            throw new InvalidOperationException("目标目录已有同名内容 " + item + "，请另选独立的安装目录。");
                    }
                }
                if (upgrading && Directory.Exists(pyDir) && names.Contains(@"python\python.exe")) {
                    if (!File.Exists(Path.Combine(pyDir, "python.exe")) && Directory.EnumerateFileSystemEntries(pyDir).Any())
                        throw new InvalidOperationException("无法确认 python 目录属于旧版运行时，已停止升级。");
                    progress(8, "正在清理旧版内置 Python 运行时…");
                    DeleteDirWithRetry(pyDir);
                }
                int total = Math.Max(1, entries.Count);
                int done = 0;
                foreach (var entry in entries) {
                    string rel = entry.FullName.Replace('/', '\\').TrimStart('\\');
                    // Never overwrite or touch user's data\ directory!
                    if (rel.Equals("data", StringComparison.OrdinalIgnoreCase)
                        || rel.StartsWith("data\\", StringComparison.OrdinalIgnoreCase)) {
                        done++;
                        continue;
                    }
                    string dest = Path.GetFullPath(Path.Combine(fullDir, rel));
                    if (!dest.StartsWith(rootWithSep, StringComparison.OrdinalIgnoreCase)) {
                        throw new InvalidOperationException("安装包路径校验失败：" + rel);
                    }
                    Directory.CreateDirectory(Path.GetDirectoryName(dest));
                    using (Stream src = entry.Open())
                    using (FileStream dst = new FileStream(dest, FileMode.Create, FileAccess.Write, FileShare.None)) {
                        src.CopyTo(dst);
                    }
                    done++;
                    int pct = 10 + (int)(done * 75.0 / total);
                    progress(pct, "正在释放：" + rel);
                }
            }
        }

        // Clean stale Python bytecode cache inside app\ and legacy v1.0 markdown tutorial files
        foreach (string cache in new[] { Path.Combine(fullDir, "app", "__pycache__"), Path.Combine(fullDir, "app", "gateway", "__pycache__") }) {
            try { if (Directory.Exists(cache)) Directory.Delete(cache, true); } catch { }
        }
        foreach (string legacyDoc in new[] {
            "00 快速上手与便携迁移.md",
            "01 自用教程｜在家连接和给别人开通.md",
            "02 他用教程｜发给借用人和他的AI.md",
            "03 组内多机共享设计.md"
        }) {
            try {
                string dp = Path.Combine(fullDir, legacyDoc);
                if (File.Exists(dp)) File.Delete(dp);
            } catch { }
        }

        // Ensure portable data\ directory exists inside the install folder (never on C:\AppData)
        progress(86, "正在初始化本地数据目录 data\\ …");
        Directory.CreateDirectory(Path.Combine(fullDir, "data"));

        string exePath = Path.Combine(fullDir, ExeName);
        string uninstallExePath = Path.Combine(fullDir, UninstallExeName);

        if (addToPath) {
            progress(90, "正在将 gpu-share 命令加入当前用户 PATH 环境变量…");
            AddToUserPath(fullDir);
        }
        if (desktopShortcut) {
            progress(93, "正在创建桌面快捷方式…");
            string desk = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), AppTitle + ".lnk");
            CreateShortcut(desk, exePath, fullDir, AppTitle + " v" + AppVersion + "（机主分享 / 借用人一键连卡）");
        }
        if (startMenuShortcut) {
            progress(96, "正在创建开始菜单快捷方式…");
            string smDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs), AppTitle);
            CreateShortcut(Path.Combine(smDir, AppTitle + ".lnk"), exePath, fullDir, AppTitle + " v" + AppVersion);
            if (File.Exists(uninstallExePath)) {
                CreateShortcut(Path.Combine(smDir, "卸载 " + AppTitle + ".lnk"), uninstallExePath, fullDir, "卸载 " + AppTitle + " 并自动清理 PATH 环境变量");
            }
        }
        if (registerUninstall && File.Exists(uninstallExePath)) {
            progress(98, "正在注册系统卸载项（仅当前用户，免管理员权限）…");
            RegisterUninstallEntry(fullDir, exePath, uninstallExePath);
        }
        progress(100, "安装完成！所有个人配置与历史都将保存在本目录 data\\ 中。");
    }

    static SolidColorBrush Hex(string h) { return (SolidColorBrush)new BrushConverter().ConvertFromString(h); }

    [STAThread]
    public static int Main(string[] args) {
        string presetDir = "";
        bool upgradeMode = false;
        bool silentMode = false;
        bool noShortcuts = false;
        bool noPath = false;
        bool noReg = false;

        for (int i = 0; i < args.Length; i++) {
            string a = args[i];
            if ((a.Equals("--upgrade", StringComparison.OrdinalIgnoreCase) || a.Equals("--dir", StringComparison.OrdinalIgnoreCase))
                && i + 1 < args.Length) {
                presetDir = args[++i].Trim('"');
                if (a.Equals("--upgrade", StringComparison.OrdinalIgnoreCase)) upgradeMode = true;
            } else if (a.Equals("--silent", StringComparison.OrdinalIgnoreCase)) {
                silentMode = true;
            } else if (a.Equals("--no-shortcuts", StringComparison.OrdinalIgnoreCase)) {
                noShortcuts = true;
            } else if (a.Equals("--no-path", StringComparison.OrdinalIgnoreCase)) {
                noPath = true;
            } else if (a.Equals("--no-reg", StringComparison.OrdinalIgnoreCase)) {
                noReg = true;
            }
        }

        if (silentMode) {
            try { Console.OutputEncoding = new UTF8Encoding(false); } catch { }
            string dir = string.IsNullOrWhiteSpace(presetDir) ? PickDefaultDir() : presetDir;
            try {
                // Wait briefly in case parent app is exiting during upgrade
                for (int t = 0; t < 40 && IsTargetRunning(dir); t++) Thread.Sleep(250);
                RunInstallCore(dir, !noShortcuts, !noShortcuts, !noPath, !noReg, (p, m) => { });
                if (upgradeMode) UpdateUninstallVersionIfMatching(Path.GetFullPath(dir));
                return 0;
            } catch (Exception ex) {
                Console.Error.WriteLine(ex.Message);
                return 1;
            }
        }

        // Seamless direct in-place upgrade mode (launched automatically by in-app updater via --upgrade "<dir>")
        if (upgradeMode && !string.IsNullOrWhiteSpace(presetDir)) {
            string upDir = Path.GetFullPath(presetDir.Trim());
            var upApp = new Application();
            var upWin = new Window {
                Title = "正在更新 " + AppTitle,
                Width = 440,
                SizeToContent = SizeToContent.Height,
                ResizeMode = ResizeMode.NoResize,
                WindowStartupLocation = WindowStartupLocation.CenterScreen,
                Background = Hex("#F5F7FB"),
                Foreground = Hex("#162033"),
                FontFamily = new FontFamily("Segoe UI, Microsoft YaHei UI"),
                FontSize = 13.5,
            };
            var upRoot = new StackPanel { Margin = new Thickness(24, 20, 24, 20) };
            upRoot.Children.Add(new TextBlock {
                Text = "正在原地更新 " + AppTitle + "  →  v" + AppVersion,
                FontSize = 16, FontWeight = FontWeights.SemiBold
            });
            upRoot.Children.Add(new TextBlock {
                Text = "按原目录直接替换程序文件，自动保留 data\\ 配置与历史：\n" + upDir,
                Foreground = Hex("#5B6A82"), FontSize = 12, TextWrapping = TextWrapping.Wrap,
                Margin = new Thickness(0, 6, 0, 14)
            });
            var upBar = new ProgressBar { Height = 8, Minimum = 0, Maximum = 100, Value = 5, Margin = new Thickness(0, 0, 0, 8) };
            var upStatus = new TextBlock {
                Text = "正在等待旧版程序退出…",
                Foreground = Hex("#2672E4"), FontSize = 12.5, TextWrapping = TextWrapping.Wrap
            };
            var upBtns = new StackPanel {
                Orientation = Orientation.Horizontal,
                HorizontalAlignment = HorizontalAlignment.Right,
                Margin = new Thickness(0, 14, 0, 0),
                Visibility = Visibility.Collapsed
            };
            var upClose = new Button { Content = "关闭", MinWidth = 76, Height = 32, Margin = new Thickness(0, 0, 8, 0), Cursor = System.Windows.Input.Cursors.Hand };
            var upRetry = new Button {
                Content = "重试更新", MinWidth = 96, Height = 32, Padding = new Thickness(14, 0, 14, 0),
                Background = Hex("#2672E4"), Foreground = Brushes.White, BorderBrush = Hex("#1D5EC2"),
                FontWeight = FontWeights.SemiBold, Cursor = System.Windows.Input.Cursors.Hand
            };
            upBtns.Children.Add(upClose);
            upBtns.Children.Add(upRetry);
            upRoot.Children.Add(upBar);
            upRoot.Children.Add(upStatus);
            upRoot.Children.Add(upBtns);
            upWin.Content = upRoot;

            bool upBusy = false;
            upWin.Closing += (s, e) => { if (upBusy) e.Cancel = true; };
            upClose.Click += (s, e) => { if (!upBusy) upWin.Close(); };

            Action startDirectUpgrade = () => {
                if (upBusy) return;
                upBusy = true;
                upBtns.Visibility = Visibility.Collapsed;
                upBar.Value = 5;
                upStatus.Foreground = Hex("#2672E4");
                upStatus.Text = "正在等待旧版程序退出…";
                var t = new Thread(() => {
                    try {
                        for (int i = 0; i < 40 && IsTargetRunning(upDir); i++) Thread.Sleep(250);
                        RunInstallCore(upDir, false, false, false, false, (pct, msg) => {
                            upWin.Dispatcher.BeginInvoke(new Action(() => {
                                upBar.Value = pct;
                                upStatus.Text = msg;
                            }));
                        });
                        UpdateUninstallVersionIfMatching(upDir);
                        upWin.Dispatcher.BeginInvoke(new Action(() => {
                            upBar.Value = 100;
                            upStatus.Foreground = Hex("#156B3D");
                            upStatus.Text = "更新完成，正在重新启动 " + AppTitle + " v" + AppVersion + "…";
                            upBusy = false;
                            try {
                                Process.Start(new ProcessStartInfo(Path.Combine(upDir, ExeName)) {
                                    WorkingDirectory = upDir,
                                    UseShellExecute = true
                                });
                            } catch { }
                            upWin.Close();
                        }));
                    } catch (Exception ex) {
                        upWin.Dispatcher.BeginInvoke(new Action(() => {
                            upBusy = false;
                            upStatus.Foreground = Hex("#C62828");
                            upStatus.Text = "原地更新失败：" + ex.Message;
                            upBtns.Visibility = Visibility.Visible;
                        }));
                    }
                });
                t.IsBackground = true;
                t.Start();
            };

            upRetry.Click += (s, e) => startDirectUpgrade();
            upWin.Loaded += (s, e) => startDirectUpgrade();
            upApp.Run(upWin);
            return 0;
        }

        var app = new Application();
        var win = new Window {
            Title = AppTitle + " v" + AppVersion + (upgradeMode ? " · 覆盖升级向导" : " · 安装向导"),
            Width = 560,
            SizeToContent = SizeToContent.Height,
            ResizeMode = ResizeMode.NoResize,
            WindowStartupLocation = WindowStartupLocation.CenterScreen,
            Background = Hex("#F5F7FB"),
            Foreground = Hex("#162033"),
            FontFamily = new FontFamily("Segoe UI, Microsoft YaHei UI"),
            FontSize = 13.5,
        };

        var root = new StackPanel { Margin = new Thickness(26, 22, 26, 22) };

        // Header Banner
        var banner = new Border {
            CornerRadius = new CornerRadius(14),
            Padding = new Thickness(20, 16, 20, 16),
            Margin = new Thickness(0, 0, 0, 16),
            Background = new LinearGradientBrush(Color.FromRgb(38, 114, 228), Color.FromRgb(82, 87, 229), 30),
        };
        var bStack = new StackPanel();
        bStack.Children.Add(new TextBlock {
            Text = AppTitle + "  v" + AppVersion,
            FontSize = 20, FontWeight = FontWeights.SemiBold, Foreground = Brushes.White
        });
        bStack.Children.Add(new TextBlock {
            Text = "机主 2 步分享 GPU  ·  借用人 1 步连卡  ·  默认内置 EasyTier 免装跨网 · 数据全放 data\\",
            FontSize = 12.5, Foreground = Hex("#E8F0FF"), Margin = new Thickness(0, 6, 0, 0), TextWrapping = TextWrapping.Wrap
        });
        banner.Child = bStack;
        root.Children.Add(banner);

        // Upgrade notice badge
        var upgradeBadge = new Border {
            Background = Hex("#E8F7EE"),
            BorderBrush = Hex("#B6E2C7"),
            BorderThickness = new Thickness(1),
            CornerRadius = new CornerRadius(9),
            Padding = new Thickness(12, 9, 12, 9),
            Margin = new Thickness(0, 0, 0, 14),
            Visibility = Visibility.Collapsed,
        };
        var upgradeText = new TextBlock {
            Text = "检测到该目录已有安装记录 / data\\ 数据：本次覆盖升级将完整保留你的 data\\ 主机配置与历史记录，仅更新程序文件。",
            Foreground = Hex("#156B3D"), FontSize = 12.5, TextWrapping = TextWrapping.Wrap
        };
        upgradeBadge.Child = upgradeText;
        root.Children.Add(upgradeBadge);

        // Path selector card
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
            Text = "选择安装目录（默认优先非 C 盘，所有配置与历史均保存在此目录的 data\\ 中）",
            FontWeight = FontWeights.SemiBold, Margin = new Thickness(0, 0, 0, 8), TextWrapping = TextWrapping.Wrap
        });

        var pathDock = new DockPanel();
        var btnBrowse = new Button {
            Content = "浏览…", Height = 34, Padding = new Thickness(14, 0, 14, 0),
            Margin = new Thickness(8, 0, 0, 0), Cursor = System.Windows.Input.Cursors.Hand
        };
        DockPanel.SetDock(btnBrowse, Dock.Right);
        var tbDir = new TextBox {
            Text = string.IsNullOrWhiteSpace(presetDir) ? PickDefaultDir() : presetDir,
            Height = 34, VerticalContentAlignment = VerticalAlignment.Center, Padding = new Thickness(10, 0, 10, 0)
        };
        pathDock.Children.Add(btnBrowse);
        pathDock.Children.Add(tbDir);
        cStack.Children.Add(pathDock);

        Func<string, bool, Thickness, CheckBox> mkCheck = (text, chk, margin) => new CheckBox {
            Content = new TextBlock { Text = text, TextWrapping = TextWrapping.Wrap },
            IsChecked = chk,
            Margin = margin
        };
        var cbDesk = mkCheck("创建桌面快捷方式（推荐：从桌面直接打开）", !noShortcuts, new Thickness(0, 12, 0, 6));
        var cbStart = mkCheck("创建开始菜单快捷方式（含卸载入口）", !noShortcuts, new Thickness(0, 0, 0, 6));
        var cbPath = mkCheck("将 gpu-share 加入当前用户 PATH（任意终端可用，卸载自动移除）", !noPath, new Thickness(0, 0, 0, 6));
        var cbLaunch = mkCheck("安装完成后立即启动 " + AppTitle, true, new Thickness(0));
        cStack.Children.Add(cbDesk);
        cStack.Children.Add(cbStart);
        cStack.Children.Add(cbPath);
        cStack.Children.Add(cbLaunch);
        card.Child = cStack;
        root.Children.Add(card);

        // Progress section
        var bar = new ProgressBar { Height = 8, Minimum = 0, Maximum = 100, Value = 0, Visibility = Visibility.Collapsed, Margin = new Thickness(0, 0, 0, 6) };
        var statusTxt = new TextBlock {
            Text = "提示：安装包已内置 Python 与 EasyTier 跨网引擎，装完即用，无需额外安装或注册账号。",
            Foreground = Hex("#5B6A82"), FontSize = 12, TextWrapping = TextWrapping.Wrap, Margin = new Thickness(2, 0, 2, 14)
        };
        root.Children.Add(bar);
        root.Children.Add(statusTxt);

        // Buttons
        var btnRow = new StackPanel { Orientation = Orientation.Horizontal, HorizontalAlignment = HorizontalAlignment.Right };
        var btnCancel = new Button { Content = "取消", MinWidth = 82, Height = 36, Margin = new Thickness(0, 0, 10, 0), Cursor = System.Windows.Input.Cursors.Hand };
        var btnInstall = new Button {
            Content = upgradeMode ? "立即覆盖升级（保留 data\\）" : "开始安装",
            MinWidth = 140, Height = 36, Padding = new Thickness(16, 0, 16, 0),
            Background = Hex("#2672E4"), Foreground = Brushes.White, BorderBrush = Hex("#1D5EC2"),
            FontWeight = FontWeights.SemiBold, Cursor = System.Windows.Input.Cursors.Hand
        };
        btnRow.Children.Add(btnCancel);
        btnRow.Children.Add(btnInstall);
        root.Children.Add(btnRow);

        Action refreshUpgradeBadge = () => {
            string p = tbDir.Text.Trim();
            bool hasExisting = false;
            try {
                hasExisting = !string.IsNullOrEmpty(p) && (Directory.Exists(Path.Combine(p, "data")) || File.Exists(Path.Combine(p, ExeName)));
            } catch { }
            upgradeBadge.Visibility = hasExisting ? Visibility.Visible : Visibility.Collapsed;
            btnInstall.Content = hasExisting ? "覆盖升级（保留 data\\）" : "开始安装";
        };
        tbDir.TextChanged += (s, e) => refreshUpgradeBadge();
        refreshUpgradeBadge();

        btnBrowse.Click += (s, e) => {
            using (var fb = new System.Windows.Forms.FolderBrowserDialog()) {
                fb.Description = "选择 " + AppTitle + " 的安装文件夹（所有 data 配置均存放在此目录内）";
                fb.ShowNewFolderButton = true;
                if (Directory.Exists(tbDir.Text.Trim())) fb.SelectedPath = tbDir.Text.Trim();
                if (fb.ShowDialog() == System.Windows.Forms.DialogResult.OK && !string.IsNullOrWhiteSpace(fb.SelectedPath)) {
                    string sel = fb.SelectedPath;
                    // If user picked an empty root or parent without our folder name and without existing exe/data, suggest appending GPUShareManager? Keep exact folder if already has data/exe, else use user's exact choice!
                    tbDir.Text = sel;
                }
            }
        };

        bool installing = false;
        btnCancel.Click += (s, e) => { if (!installing) win.Close(); };

        btnInstall.Click += (s, e) => {
            if (installing) return;
            string dir = tbDir.Text.Trim();
            if (string.IsNullOrWhiteSpace(dir)) {
                MessageBox.Show(win, "请先选择安装目录。", AppTitle, MessageBoxButton.OK, MessageBoxImage.Warning);
                return;
            }
            bool mkDesk = cbDesk.IsChecked == true;
            bool mkStart = cbStart.IsChecked == true;
            bool doPath = cbPath.IsChecked == true;
            bool runAfter = cbLaunch.IsChecked == true;

            installing = true;
            btnInstall.IsEnabled = btnBrowse.IsEnabled = btnCancel.IsEnabled = tbDir.IsEnabled = cbPath.IsEnabled = false;
            bar.Visibility = Visibility.Visible;
            bar.Value = 5;

            var worker = new Thread(() => {
                try {
                    // Brief grace wait if triggered by --upgrade while old window closes
                    if (upgradeMode) {
                        for (int t = 0; t < 24 && IsTargetRunning(dir); t++) Thread.Sleep(250);
                    }
                    RunInstallCore(dir, mkDesk, mkStart, doPath, !noReg, (pct, msg) => {
                        win.Dispatcher.BeginInvoke(new Action(() => {
                            bar.Value = pct;
                            statusTxt.Text = msg;
                            statusTxt.Foreground = Hex("#2672E4");
                        }));
                    });
                    win.Dispatcher.BeginInvoke(new Action(() => {
                        installing = false;
                        statusTxt.Foreground = Hex("#156B3D");
                        string pathHint = doPath
                            ? "\n• 已将 gpu-share 加入当前用户 PATH，新开终端即可直接运行 gpu-share。"
                            : "";
                        MessageBox.Show(win,
                            AppTitle + " v" + AppVersion + " 已安装到：\n" + Path.GetFullPath(dir) +
                            "\n\n• 所有配置与历史都保存在该目录的 data\\ 文件夹内，绝不写入 C 盘。" +
                            pathHint +
                            "\n• 如需卸载，运行目录内的 uninstall.exe 或在系统「应用和功能」中卸载即可自动清理 PATH 与快捷方式。",
                            "安装完成", MessageBoxButton.OK, MessageBoxImage.Information);
                        if (runAfter) {
                            try {
                                Process.Start(new ProcessStartInfo(Path.Combine(Path.GetFullPath(dir), ExeName)) {
                                    WorkingDirectory = Path.GetFullPath(dir),
                                    UseShellExecute = true
                                });
                            } catch { }
                        }
                        win.Close();
                    }));
                } catch (Exception ex) {
                    win.Dispatcher.BeginInvoke(new Action(() => {
                        installing = false;
                        btnInstall.IsEnabled = btnBrowse.IsEnabled = btnCancel.IsEnabled = tbDir.IsEnabled = cbPath.IsEnabled = true;
                        statusTxt.Text = "安装未完成：" + ex.Message.Replace("\n", " ");
                        statusTxt.Foreground = Hex("#C62828");
                        MessageBox.Show(win, ex.Message, "无法完成安装", MessageBoxButton.OK, MessageBoxImage.Warning);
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
