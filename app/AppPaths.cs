using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using System.Windows.Media;
using Microsoft.Win32;
using D = System.Collections.Generic.Dictionary<string, object>;

public static class AppPaths {
    public const string AppVersion = "1.1.2";
    public const string GitHubRepo = "paperlark/gpu-share-manager";
    static string cachedPyExe;
    static string cachedPyPrefix;

    public static string AppDir { get { return AppDomain.CurrentDomain.BaseDirectory; } }
    public static string DataDir {
        get {
            string env = Environment.GetEnvironmentVariable("GPU_MANAGER_DATA_DIR");
            if (!string.IsNullOrWhiteSpace(env)) return Path.GetFullPath(env.Trim());
            return Path.Combine(AppDir, "data");
        }
    }
    public static string HostDir(string target) {
        return Path.Combine(DataDir, "hosts", target);
    }
    public static string ShortHash(string text) {
        using (var sha = SHA256.Create()) {
            byte[] bytes = sha.ComputeHash(Encoding.UTF8.GetBytes((text ?? "").ToLowerInvariant()));
            return string.Concat(bytes.Take(8).Select(b => b.ToString("x2")));
        }
    }

    static bool ProbePython(string exe, string prefixArgs) {
        try {
            string check = (string.IsNullOrEmpty(prefixArgs) ? "" : (prefixArgs + " "))
                + "-c \"import sys, ssl, json; sys.exit(0 if sys.version_info >= (3, 9) else 2)\"";
            var psi = new ProcessStartInfo(exe, check) {
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
            };
            psi.EnvironmentVariables["PYTHON_MANAGER_AUTOMATIC_INSTALL"] = "false";
            using (var p = Process.Start(psi)) {
                if (!p.WaitForExit(4500)) { try { p.Kill(); } catch { } return false; }
                return p.ExitCode == 0;
            }
        } catch {
            return false;
        }
    }

    public static void ResolvePython(out string exe, out string prefixArgs) {
        if (!string.IsNullOrEmpty(cachedPyExe)) {
            exe = cachedPyExe;
            prefixArgs = cachedPyPrefix ?? "";
            return;
        }
        // 1. Bundled portable Python inside <AppDir>\python\python.exe (zero external dependency)
        string bundled = Path.Combine(AppDir, "python", "python.exe");
        if (File.Exists(bundled)) {
            cachedPyExe = bundled;
            cachedPyPrefix = "";
            exe = cachedPyExe;
            prefixArgs = cachedPyPrefix;
            return;
        }

        // 2. Fallback: py.exe, PATH python.exe (skipping broken Windows Store stubs), and common roots
        var candidates = new List<Tuple<string, string>>();
        string winDir = Environment.GetFolderPath(Environment.SpecialFolder.Windows);
        string winPy = Path.Combine(winDir, "py.exe");
        if (File.Exists(winPy)) candidates.Add(Tuple.Create(winPy, "-3"));
        candidates.Add(Tuple.Create("py.exe", "-3"));
        candidates.Add(Tuple.Create("py.exe", ""));

        string pathEnv = Environment.GetEnvironmentVariable("PATH") ?? "";
        foreach (string rawDir in pathEnv.Split(new[] { ';' }, StringSplitOptions.RemoveEmptyEntries)) {
            string d = rawDir.Trim().Trim('"');
            if (string.IsNullOrEmpty(d)) continue;
            if (d.IndexOf("\\Microsoft\\WindowsApps", StringComparison.OrdinalIgnoreCase) >= 0) continue;
            foreach (string name in new[] { "python.exe", "python3.exe" }) {
                try {
                    string full = Path.Combine(d, name);
                    if (File.Exists(full)) candidates.Add(Tuple.Create(full, ""));
                } catch { }
            }
        }

        string localApp = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        string userProfile = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
        string progFiles = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles);
        foreach (string baseDir in new[] { Path.Combine(localApp, "Programs", "Python"), progFiles, @"C:\" }) {
            try {
                if (Directory.Exists(baseDir)) {
                    foreach (string sub in Directory.GetDirectories(baseDir, "Python3*")) {
                        string fp = Path.Combine(sub, "python.exe");
                        if (File.Exists(fp)) candidates.Add(Tuple.Create(fp, ""));
                    }
                }
            } catch { }
        }
        foreach (string condaDir in new[] {
            Path.Combine(userProfile, "miniconda3"),
            Path.Combine(userProfile, "anaconda3"),
            Path.Combine(localApp, "miniconda3"),
            Path.Combine(localApp, "anaconda3"),
            @"C:\ProgramData\miniconda3",
            @"C:\ProgramData\anaconda3",
            @"D:\miniconda3",
            @"D:\anaconda3",
        }) {
            string fp = Path.Combine(condaDir, "python.exe");
            if (File.Exists(fp)) candidates.Add(Tuple.Create(fp, ""));
        }

        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var c in candidates) {
            if (!seen.Add(c.Item1 + "|" + c.Item2)) continue;
            if (ProbePython(c.Item1, c.Item2)) {
                cachedPyExe = c.Item1;
                cachedPyPrefix = c.Item2;
                exe = cachedPyExe;
                prefixArgs = cachedPyPrefix;
                return;
            }
        }
        throw new FileNotFoundException(
            "未找到可用的 Python 3.9+ 运行环境（也未找到程序内置的 python\\python.exe）。\n\n"
            + "请使用完整版安装向导 GPUShareManager-Setup-v" + AppVersion + ".exe 重新安装（已内置便携 Python，无需手动安装 Python）。"
        );
    }

    public static ProcessStartInfo CreatePythonProcessInfo(string scriptPath, string workingDir) {
        string exe, prefix;
        ResolvePython(out exe, out prefix);
        string args = (string.IsNullOrEmpty(prefix) ? "" : (prefix + " ")) + "-B -u \"" + scriptPath + "\"";
        var p = new ProcessStartInfo(exe, args) {
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardInput = true,
            RedirectStandardOutput = true,
            StandardOutputEncoding = Encoding.UTF8,
            WorkingDirectory = workingDir
        };
        p.EnvironmentVariables["PYTHON_MANAGER_AUTOMATIC_INSTALL"] = "false";
        p.EnvironmentVariables["PYTHONUTF8"] = "1";
        p.EnvironmentVariables["GPU_MANAGER_DATA_DIR"] = DataDir;
        return p;
    }
}

public static class Autostart {
    const string RunKey = @"Software\Microsoft\Windows\CurrentVersion\Run";
    const string ValueName = "GPUShareManager";

    public static string CurrentExePath() {
        try {
            string loc = System.Reflection.Assembly.GetExecutingAssembly().Location;
            if (!string.IsNullOrWhiteSpace(loc)) return Path.GetFullPath(loc);
        } catch { }
        return Path.GetFullPath(Path.Combine(AppPaths.AppDir, "GPU 共享管理器.exe"));
    }

    static string ExtractExePath(string raw) {
        string s = (raw ?? "").Trim();
        if (s.Length == 0) return "";
        if (s[0] == '"') {
            int end = s.IndexOf('"', 1);
            if (end > 1) return s.Substring(1, end - 1);
        }
        int sp = s.IndexOf(' ');
        return sp > 0 ? s.Substring(0, sp) : s;
    }

    public static bool IsEnabled() {
        try {
            using (RegistryKey key = Registry.CurrentUser.OpenSubKey(RunKey, false)) {
                if (key == null) return false;
                string raw = key.GetValue(ValueName, null) as string;
                if (string.IsNullOrWhiteSpace(raw)) return false;
                string regExe = ExtractExePath(raw);
                if (string.IsNullOrWhiteSpace(regExe)) return false;
                return string.Equals(Path.GetFullPath(regExe), CurrentExePath(), StringComparison.OrdinalIgnoreCase);
            }
        } catch {
            return false;
        }
    }

    public static void SetEnabled(bool enable) {
        using (RegistryKey key = Registry.CurrentUser.OpenSubKey(RunKey, true) ?? Registry.CurrentUser.CreateSubKey(RunKey)) {
            if (key == null) throw new InvalidOperationException("无法访问当前用户的开机启动注册表项。");
            if (enable) {
                string exe = CurrentExePath();
                key.SetValue(ValueName, "\"" + exe + "\" --minimized", RegistryValueKind.String);
            } else {
                if (key.GetValue(ValueName, null) != null) key.DeleteValue(ValueName, false);
            }
        }
    }
}

public class ExtraDirConfig {
    public string Id { get; set; }
    public string Name { get; set; }
    public string Path { get; set; }
    public string Mount { get; set; }
    public bool RequireMount { get; set; }

    public string DisplayName {
        get { return string.IsNullOrWhiteSpace(Name) ? Id : Name; }
    }
    public string CheckLabel {
        get { return DisplayName + " (" + Path + ")"; }
    }

    static string Str(D d, string k, string def = "") {
        return d != null && d.ContainsKey(k) && d[k] != null ? Convert.ToString(d[k]) : def;
    }

    public static ExtraDirConfig FromDict(D d) {
        var e = new ExtraDirConfig {
            Id = Str(d, "id"),
            Name = Str(d, "name"),
            Path = Str(d, "path"),
            Mount = Str(d, "mount"),
            RequireMount = d != null && d.ContainsKey("require_mount") && Convert.ToBoolean(d["require_mount"]),
        };
        if (string.IsNullOrWhiteSpace(e.Name)) e.Name = e.Id;
        if (string.IsNullOrWhiteSpace(e.Mount)) e.Mount = e.Path;
        return e;
    }

    public D ToDict() {
        return new D {
            { "id", Id ?? "" },
            { "name", Name ?? "" },
            { "path", Path ?? "" },
            { "require_mount", RequireMount },
        };
    }
}

public class GpuInfo {
    public int Index { get; set; }
    public string Name { get; set; }
    public int MemMib { get; set; }
    public string ShortName() {
        string s = (Name ?? "").Trim();
        foreach (string tok in new[] {
            "RTX 5090", "RTX 5080", "RTX 4090", "RTX 4080", "RTX 3090", "RTX 3080",
            "H200", "H100", "H800", "H20", "A100", "A800", "A6000", "A5000", "A40",
            "L40S", "L40", "L4", "V100", "T4", "P100"
        }) {
            if (s.IndexOf(tok, StringComparison.OrdinalIgnoreCase) >= 0) return tok;
        }
        foreach (string p in new[] { "NVIDIA GeForce ", "NVIDIA Tesla ", "NVIDIA " }) {
            if (s.StartsWith(p, StringComparison.OrdinalIgnoreCase)) s = s.Substring(p.Length);
        }
        int dash = s.IndexOf('-');
        if (dash > 0) s = s.Substring(0, dash);
        return s.Trim();
    }
    public string Display() {
        string sn = ShortName();
        string mem = MemMib >= 1024 ? (" (" + Math.Round(MemMib / 1024.0) + "G)") : "";
        return string.IsNullOrEmpty(sn) ? ("GPU " + Index) : ("GPU " + Index + " · " + sn + mem);
    }
}

public class HostConfig {
    public D Raw;
    public string Id, SshHost, SshConfig, Label, User, Home, WorkspaceRoot, GpuModel, MonitorDir, MonitorTz, DefaultSshAlias, ExtraPath;
    public int Port, GpuCount, ActiveCount;
    public bool Available;
    public List<int> EnabledGpus = new List<int>();
    public List<GpuInfo> Inventory = new List<GpuInfo>();
    public List<ExtraDirConfig> ExtraDirs = new List<ExtraDirConfig>();

    public bool HasExtraDirs { get { return ExtraDirs.Count > 0; } }
    public string DropdownLabel {
        get {
            string model = string.IsNullOrEmpty(GpuModel) ? "GPU" : GpuModel;
            string pool = EnabledGpus.Count < GpuCount ? ("（开放 " + EnabledGpus.Count + "/" + GpuCount + " 卡）") : (" × " + GpuCount);
            return Label + "    ·    " + model + pool + "    ·    TCP " + Port;
        }
    }
    public string ShortSummary {
        get {
            string model = string.IsNullOrEmpty(GpuModel) ? Id : GpuModel;
            return model + " × " + EnabledGpus.Count;
        }
    }
    public string CardLine {
        get {
            string model = string.IsNullOrEmpty(GpuModel) ? "GPU" : GpuModel;
            string pool = string.Join(", ", EnabledGpus);
            return model + " × " + GpuCount + "（开放卡 " + pool + "）   ·   TCP " + Port + "   ·   SSH " + SshHost + " (" + User + ")";
        }
    }
    public string PathLine {
        get {
            string s = "主工作目录：" + WorkspaceRoot;
            if (ExtraDirs.Count == 1)
                s += "   ·   附加目录：" + ExtraDirs[0].DisplayName + " (" + ExtraDirs[0].Path + ")";
            else if (ExtraDirs.Count > 1)
                s += "   ·   附加目录：" + ExtraDirs.Count + " 个（" + string.Join("、", ExtraDirs.Select(x => x.DisplayName)) + "）";
            if (!string.IsNullOrEmpty(MonitorDir)) s += "   ·   监控报告已配置";
            return s;
        }
    }
    public string StatusText {
        get { return !Available ? "端口/锁被占用" : ActiveCount > 0 ? ("使用中 · " + ActiveCount) : "可用"; }
    }
    public Brush StatusTone {
        get { return Appearance.Paint(!Available ? "Warning" : ActiveCount > 0 ? "Link" : "Good"); }
    }
    public Brush StatusBg {
        get { return Appearance.Paint(!Available ? "WarningBg" : ActiveCount > 0 ? "Soft" : "GoodBg"); }
    }

    public string GpuDisplay(int idx) {
        var found = Inventory.FirstOrDefault(g => g.Index == idx);
        if (found != null) return found.Display();
        if (!string.IsNullOrEmpty(GpuModel) && !GpuModel.Contains(" / "))
            return "GPU " + idx + " · " + GpuModel;
        return "GPU " + idx;
    }

    static string Str(D d, string k, string def = "") {
        return d.ContainsKey(k) && d[k] != null ? Convert.ToString(d[k]) : def;
    }

    public static HostConfig FromDict(D d) {
        var h = new HostConfig {
            Raw = d,
            Id = Str(d, "id"),
            SshHost = Str(d, "ssh_host"),
            SshConfig = Str(d, "ssh_config"),
            Label = Str(d, "label"),
            User = Str(d, "user"),
            Home = Str(d, "home"),
            WorkspaceRoot = Str(d, "workspace_root"),
            GpuModel = Str(d, "gpu_model"),
            MonitorDir = Str(d, "monitor_dir"),
            MonitorTz = Str(d, "monitor_tz"),
            DefaultSshAlias = Str(d, "default_ssh_alias"),
            ExtraPath = Str(d, "extra_path"),
            Port = d.ContainsKey("port") ? Convert.ToInt32(d["port"]) : 24090,
            GpuCount = d.ContainsKey("gpu_count") ? Convert.ToInt32(d["gpu_count"]) : 1,
            ActiveCount = d.ContainsKey("active_count") ? Convert.ToInt32(d["active_count"]) : 0,
            Available = !d.ContainsKey("available") || Convert.ToBoolean(d["available"]),
        };
        if (string.IsNullOrEmpty(h.Label)) h.Label = h.Id;
        if (string.IsNullOrEmpty(h.WorkspaceRoot)) h.WorkspaceRoot = h.Home;
        if (d.ContainsKey("enabled_gpus") && d["enabled_gpus"] is object[]) {
            foreach (var o in (object[])d["enabled_gpus"]) h.EnabledGpus.Add(Convert.ToInt32(o));
        }
        if (h.EnabledGpus.Count == 0) {
            for (int i = 0; i < h.GpuCount; i++) h.EnabledGpus.Add(i);
        }
        if (d.ContainsKey("gpu_inventory") && d["gpu_inventory"] is object[]) {
            foreach (D item in ((object[])d["gpu_inventory"]).OfType<D>()) {
                h.Inventory.Add(new GpuInfo {
                    Index = Convert.ToInt32(item["index"]),
                    Name = Str(item, "name"),
                    MemMib = item.ContainsKey("mem_mib") ? Convert.ToInt32(item["mem_mib"]) : 0,
                });
            }
        }
        if (d.ContainsKey("extra_dirs") && d["extra_dirs"] is object[]) {
            foreach (D item in ((object[])d["extra_dirs"]).OfType<D>()) {
                var ed = ExtraDirConfig.FromDict(item);
                if (!string.IsNullOrWhiteSpace(ed.Path)) h.ExtraDirs.Add(ed);
            }
        } else {
            string legShare = Str(d, "share_path");
            if (!string.IsNullOrWhiteSpace(legShare)) {
                h.ExtraDirs.Add(new ExtraDirConfig {
                    Id = "Share",
                    Name = "Share",
                    Path = legShare,
                    Mount = legShare,
                    RequireMount = d.ContainsKey("share_require_mount") && Convert.ToBoolean(d["share_require_mount"]),
                });
            }
        }
        return h;
    }
}
