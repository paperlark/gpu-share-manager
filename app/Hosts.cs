using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Markup;
using Microsoft.Win32;
using D = System.Collections.Generic.Dictionary<string, object>;

public class HostsDesk {
    static string Read(string n) { using (var s = new StreamReader(Assembly.GetExecutingAssembly().GetManifestResourceStream(n))) return s.ReadToEnd(); }
    readonly Window w;
    readonly Action<object> send;
    public readonly UserControl View;
    List<HostConfig> hosts = new List<HostConfig>();
    List<ScanEntry> discovered = new List<ScanEntry>();
    int opSeq;
    bool busy, scannedOnce;
    string dataDir = AppPaths.DataDir;
    Action<D> pendingDialogProbe;

    public class ScanEntry {
        public string SshHost { get; set; }
        public string HostName { get; set; }
        public string SshPort { get; set; }
        public string User { get; set; }
        public string IdentityFile { get; set; }
        public string Source { get; set; }
        public string SshConfig { get; set; }
        public bool NeedsImport { get; set; }
        public bool AlreadyAdded { get; set; }
        public string Address { get { return string.IsNullOrEmpty(HostName) ? "（由 SSH 配置解析）" : (HostName + ":" + SshPort); } }
        public string Status { get { return AlreadyAdded ? "已添加" : NeedsImport ? "导入并探测" : "可探测"; } }
    }

    T E<T>(string n) where T : class { return (T)View.FindName(n); }
    Button B(string n) { return E<Button>(n); }
    TextBlock T(string n) { return E<TextBlock>(n); }

    public HostsDesk(Window owner, Action<object> sendCommand) {
        w = owner;
        send = sendCommand;
        var common = Read("desktop.xaml");
        int a = common.IndexOf("<Window.Resources>"), b = common.IndexOf("</Window.Resources>") + "</Window.Resources>".Length;
        View = (UserControl)XamlReader.Parse(Read("Hosts.xaml").Replace("<!--styles-->",
            common.Substring(a, b - a).Replace("Window.Resources", "UserControl.Resources")));

        B("ScanBtn").Click += (s, e) => TriggerScan(null);
        B("PickFileBtn").Click += (s, e) => PickConfigFile();
        B("AddManualBtn").Click += (s, e) => OpenHostDialog(null, false);
        B("OpenDataBtn").Click += (s, e) => {
            Directory.CreateDirectory(dataDir);
            Process.Start("explorer.exe", "\"" + dataDir + "\"");
        };
        B("ProbeAddBtn").Click += (s, e) => ProbeSelected();
        B("ManualFromScanBtn").Click += (s, e) => ManualFromSelected();

        var grid = E<DataGrid>("DiscoveredGrid");
        grid.SelectionChanged += (s, e) => UpdateButtons();
        grid.MouseDoubleClick += (s, e) => {
            if (grid.SelectedItem is ScanEntry && !busy) ProbeSelected();
        };
        UpdateButtons();
    }

    public void Activate() {
        if (!scannedOnce && !busy) {
            scannedOnce = true;
            TriggerScan(null);
        }
    }

    void SetBusy(bool value, string message = null) {
        busy = value;
        if (message != null) T("ScanMeta").Text = message;
        UpdateButtons();
    }

    void UpdateButtons() {
        var sel = E<DataGrid>("DiscoveredGrid").SelectedItem as ScanEntry;
        B("ScanBtn").IsEnabled = !busy;
        B("PickFileBtn").IsEnabled = !busy;
        B("AddManualBtn").IsEnabled = !busy;
        B("ProbeAddBtn").IsEnabled = !busy && sel != null;
        B("ManualFromScanBtn").IsEnabled = !busy && sel != null;
    }

    public void SetHosts(List<HostConfig> list, string dir) {
        hosts = list ?? new List<HostConfig>();
        if (!string.IsNullOrEmpty(dir)) dataDir = dir;
        T("DataPathText").Text = "本地数据目录：" + dataDir + "（所有配置、历史与缓存均在此文件夹，不写 C 盘）";
        T("ConfiguredCount").Text = hosts.Count + " 台已配置";
        E<FrameworkElement>("NoHostsBanner").Visibility = hosts.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        RenderHostCards();
        // Refresh AlreadyAdded badges on discovered entries
        var ids = new HashSet<string>(hosts.Select(h => h.Id));
        var pairs = new HashSet<string>(hosts.Select(h => h.SshHost + "|" + h.SshConfig));
        foreach (var item in discovered) {
            item.AlreadyAdded = ids.Contains(item.SshHost) || pairs.Contains(item.SshHost + "|" + item.SshConfig);
        }
        E<DataGrid>("DiscoveredGrid").Items.Refresh();
    }

    void RenderHostCards() {
        var panel = E<StackPanel>("ConfiguredHostCards");
        panel.Children.Clear();
        var stdBtn = (Style)w.FindResource(typeof(Button));
        var flatBtn = (Style)w.FindResource("flat");
        foreach (var host in hosts) {
            var h = host;
            var card = new Border {
                Background = Appearance.Paint("Inset"),
                BorderBrush = Appearance.Paint("Edge"),
                BorderThickness = new Thickness(1),
                CornerRadius = new CornerRadius(11),
                Padding = new Thickness(15, 12, 15, 12),
                Margin = new Thickness(0, 0, 0, 9),
            };
            var dock = new DockPanel();
            var actions = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center, Margin = new Thickness(12, 0, 0, 0) };
            DockPanel.SetDock(actions, Dock.Right);

            var btnRefresh = new Button { Content = "刷新显卡", Style = stdBtn, Height = 31, Padding = new Thickness(11, 0, 11, 0), ToolTip = "只读执行 nvidia-smi 更新显卡列表与型号" };
            btnRefresh.Click += (s, e) => {
                if (busy) return;
                SetBusy(true, "正在连接 " + h.Label + " 执行只读 nvidia-smi 刷新显卡列表…");
                send(new { op = "refresh_host_gpus", id = h.Id, seq = ++opSeq });
            };
            var btnEdit = new Button { Content = "编辑 / 卡池", Style = stdBtn, Height = 31, Padding = new Thickness(11, 0, 11, 0), Margin = new Thickness(7, 0, 0, 0), ToolTip = "修改显示别名、勾选开放共享的显卡（加卡/去卡）、工作目录或监控目录" };
            btnEdit.Click += (s, e) => OpenHostDialog(h.Raw, true);
            var btnDel = new Button { Content = "移除", Style = flatBtn, Height = 31, Foreground = Appearance.Paint("Danger"), Margin = new Thickness(5, 0, 0, 0) };
            btnDel.Click += (s, e) => {
                if (h.ActiveCount > 0) {
                    Appearance.Prompt(w, "无法移除主机", "主机 " + h.Label + " 当前仍有 " + h.ActiveCount + " 条未结束授权，请先在「授权详情」中撤销后再移除。");
                    return;
                }
                if (!Appearance.Prompt(w, "移除主机", "确定从 data\\hosts.json 中移除「" + h.Label + "」（" + h.Id + "）吗？\n\n不会删除远端服务器或你本机 ~/.ssh/config 中的配置，历史记录目录也会保留在 data\\hosts\\" + h.Id + " 中。", "移除主机", true))
                    return;
                send(new { op = "delete_host", id = h.Id });
            };
            actions.Children.Add(btnRefresh);
            actions.Children.Add(btnEdit);
            actions.Children.Add(btnDel);
            dock.Children.Add(actions);

            var info = new StackPanel();
            var top = new StackPanel { Orientation = Orientation.Horizontal };
            top.Children.Add(new TextBlock { Text = h.Label, FontSize = 15, FontWeight = FontWeights.SemiBold, Foreground = Appearance.Paint("Ink") });
            var badge = new Border {
                Background = h.StatusBg,
                CornerRadius = new CornerRadius(5),
                Padding = new Thickness(7, 2, 7, 2),
                Margin = new Thickness(10, 0, 0, 0),
                VerticalAlignment = VerticalAlignment.Center,
            };
            badge.Child = new TextBlock { Text = h.StatusText, Foreground = h.StatusTone, FontSize = 11, FontWeight = FontWeights.SemiBold };
            top.Children.Add(badge);
            info.Children.Add(top);
            info.Children.Add(new TextBlock { Text = h.CardLine, FontSize = 12.5, Foreground = Appearance.Paint("Body"), Margin = new Thickness(0, 5, 0, 2), TextWrapping = TextWrapping.Wrap });
            info.Children.Add(new TextBlock { Text = h.PathLine, FontSize = 12, Foreground = Appearance.Paint("Muted"), TextWrapping = TextWrapping.Wrap });
            if (h.Inventory.Count > 0) {
                string gpuTags = string.Join("   |   ", h.Inventory.Select(g => (h.EnabledGpus.Contains(g.Index) ? "✓ " : "✕ ") + g.Display()));
                info.Children.Add(new TextBlock { Text = gpuTags, FontSize = 11.5, Foreground = Appearance.Paint("Link"), Margin = new Thickness(0, 4, 0, 0), TextWrapping = TextWrapping.Wrap });
            }
            dock.Children.Add(info);
            card.Child = dock;
            panel.Children.Add(card);
        }
    }

    public void TriggerScan(string[] extraFiles) {
        scannedOnce = true;
        SetBusy(true, "正在扫描 ~/.ssh/config、VS Code / Cursor / Windsurf（含便携版）与常用 SSH 客户端配置…");
        send(new { op = "scan_ssh", seq = ++opSeq, extra_files = extraFiles ?? new string[0] });
    }

    void PickConfigFile() {
        var dlg = new OpenFileDialog {
            Title = "选择 SSH 配置文件（如 config / lab_ssh_config）",
            Filter = "所有文件 (*.*)|*.*|SSH 配置 (*.config;*.conf;config)|*.config;*.conf;config",
            CheckFileExists = true,
        };
        if (dlg.ShowDialog(w) == true) {
            TriggerScan(new[] { dlg.FileName });
        }
    }

    void ProbeSelected() {
        var sel = E<DataGrid>("DiscoveredGrid").SelectedItem as ScanEntry;
        if (sel == null) return;
        if (sel.NeedsImport) {
            if (!OpenImportDialog(sel)) return;
            return;
        }
        SetBusy(true, "正在只读连接 " + sel.SshHost + " 并运行 nvidia-smi 探测显卡、账号与环境…");
        send(new { op = "probe_host", ssh_host = sel.SshHost, ssh_config = sel.SshConfig, seq = ++opSeq });
    }

    void ManualFromSelected() {
        var sel = E<DataGrid>("DiscoveredGrid").SelectedItem as ScanEntry;
        if (sel == null) return;
        int nextPort = NextFreePort();
        var pre = new D {
            { "id", sel.SshHost },
            { "ssh_host", sel.SshHost },
            { "ssh_config", sel.SshConfig },
            { "label", sel.SshHost },
            { "user", sel.User },
            { "home", string.IsNullOrEmpty(sel.User) ? "/home/user" : "/home/" + sel.User },
            { "workspace_root", string.IsNullOrEmpty(sel.User) ? "/home/user" : "/home/" + sel.User },
            { "port", nextPort },
            { "gpu_count", 1 },
            { "gpu_model", "" },
            { "default_ssh_alias", "gpu-" + sel.SshHost },
        };
        OpenHostDialog(pre, false);
    }

    int NextFreePort() {
        var used = new HashSet<int>(hosts.Select(h => h.Port));
        int p = 24090;
        while (used.Contains(p) && p < 65535) p++;
        return p;
    }

    public void OnScanResult(D m) {
        if (m.ContainsKey("seq") && Convert.ToInt32(m["seq"]) != opSeq) return;
        string err = m.ContainsKey("error") ? Convert.ToString(m["error"]) : "";
        if (!string.IsNullOrEmpty(err)) {
            SetBusy(false, "扫描失败：" + err);
            return;
        }
        var srcs = ((object[])m["sources"]).OfType<D>().Select(s => Convert.ToString(s["label"])).ToList();
        discovered = ((object[])m["entries"]).OfType<D>().Select(e => new ScanEntry {
            SshHost = Convert.ToString(e["ssh_host"]),
            HostName = Convert.ToString(e["hostname"]),
            SshPort = Convert.ToString(e["ssh_port"]),
            User = Convert.ToString(e["user"]),
            IdentityFile = Convert.ToString(e["identity_file"]),
            Source = Convert.ToString(e["source"]),
            SshConfig = Convert.ToString(e["ssh_config"]),
            NeedsImport = e.ContainsKey("needs_import") && Convert.ToBoolean(e["needs_import"]),
            AlreadyAdded = e.ContainsKey("already_added") && Convert.ToBoolean(e["already_added"]),
        }).ToList();
        var grid = E<DataGrid>("DiscoveredGrid");
        grid.ItemsSource = discovered;
        E<FrameworkElement>("DiscoveredEmpty").Visibility = discovered.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        T("DiscoveredEmpty").Text = "未在常见位置发现 SSH 主机。可点「选择配置文件…」指定其他盘的 SSH 配置，或点「手动添加」。";
        T("DiscoveredTitle").Text = "扫描发现的 SSH 主机（" + discovered.Count + " 个）";
        string srcSummary = srcs.Count > 0 ? ("来源：" + string.Join("、", srcs.Take(5)) + (srcs.Count > 5 ? " 等" : "")) : "未找到常见配置文件";
        SetBusy(false, "扫描完成，发现 " + discovered.Count + " 个 SSH 入口。" + srcSummary + "。选中一项点「探测显卡并添加」即可自动识别卡型。");
    }

    public void OnImported(D m) {
        if (m.ContainsKey("seq") && Convert.ToInt32(m["seq"]) != opSeq) return;
        string alias = Convert.ToString(m["ssh_host"]);
        string cfg = Convert.ToString(m["ssh_config"]);
        SetBusy(true, "已写入便携配置 data\\ssh_config，正在探测 " + alias + " 的显卡与环境…");
        send(new { op = "probe_host", ssh_host = alias, ssh_config = cfg, seq = ++opSeq });
    }

    public void OnProbeResult(D m) {
        if (m.ContainsKey("seq") && Convert.ToInt32(m["seq"]) != opSeq) return;
        if (pendingDialogProbe != null) {
            var cb = pendingDialogProbe;
            pendingDialogProbe = null;
            cb(m);
            SetBusy(false);
            return;
        }
        string err = m.ContainsKey("error") ? Convert.ToString(m["error"]) : "";
        if (!string.IsNullOrEmpty(err)) {
            SetBusy(false, "探测未通过：" + err);
            Appearance.Prompt(w, "SSH 探测未通过", err);
            return;
        }
        D probed = (D)m["host"];
        var warnings = probed.ContainsKey("warnings") ? ((object[])probed["warnings"]).Select(x => Convert.ToString(x)).ToList() : new List<string>();
        int gcnt = Convert.ToInt32(probed["gpu_count"]);
        string gmodel = Convert.ToString(probed["gpu_model"]);
        SetBusy(false, "探测成功：" + probed["ssh_host"] + " 检测到 " + gcnt + " 张 " + (string.IsNullOrEmpty(gmodel) ? "GPU" : gmodel)
            + (warnings.Count > 0 ? ("（有 " + warnings.Count + " 项环境提醒）") : "，全部依赖就绪。"));
        OpenHostDialog(probed, hosts.Any(h => h.Id == Convert.ToString(probed["id"])), warnings);
    }

    public void OnRefreshed(D m) {
        string err = m.ContainsKey("error") ? Convert.ToString(m["error"]) : "";
        if (!string.IsNullOrEmpty(err)) {
            SetBusy(false, "刷新显卡失败：" + err);
            Appearance.Prompt(w, "刷新显卡失败", err);
            return;
        }
        string id = Convert.ToString(m["id"]);
        int cnt = Convert.ToInt32(m["gpu_count"]);
        string model = Convert.ToString(m["gpu_model"]);
        var warns = m.ContainsKey("warnings") ? ((object[])m["warnings"]).Select(x => Convert.ToString(x)).ToList() : new List<string>();
        string msg = "主机 " + id + " 显卡已同步：" + cnt + " 张 " + (string.IsNullOrEmpty(model) ? "GPU" : model) + "。";
        if (warns.Count > 0) msg += " 提醒：" + string.Join("；", warns);
        SetBusy(false, msg);
    }

    public void OnSaved(D m) {
        SetBusy(false, "已保存主机 " + Convert.ToString(m["id"]) + " 到 data\\hosts.json 并即时生效。");
    }

    public void OnDeleted(D m) {
        SetBusy(false, "已移除主机 " + Convert.ToString(m["id"]) + "。");
    }

    bool OpenImportDialog(ScanEntry entry) {
        var dlg = new Window {
            Title = "导入到便携 SSH 配置（data\\ssh_config）",
            Owner = w, ShowInTaskbar = false, WindowStartupLocation = WindowStartupLocation.CenterOwner,
            SizeToContent = SizeToContent.Height, Width = 500, ResizeMode = ResizeMode.NoResize,
            Background = Appearance.Paint("Surface"), Foreground = Appearance.Paint("Ink"),
            FontFamily = w.FontFamily, FontSize = 13.5
        };
        dlg.SourceInitialized += (s, e) => Appearance.Frame(dlg);
        var root = new StackPanel { Margin = new Thickness(24, 20, 24, 20) };
        root.Children.Add(new TextBlock { Text = "从 " + entry.Source + " 导入为 OpenSSH 入口", FontSize = 17, FontWeight = FontWeights.SemiBold });
        root.Children.Add(new TextBlock { Text = "将写入本程序 data\\ssh_config（不修改你的系统 ~/.ssh/config，也不会触碰 C 盘），随后自动探测显卡。", Foreground = Appearance.Paint("Muted"), FontSize = 12, TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 6, 0, 14) });

        Func<string, string, TextBox> field = (lbl, val) => {
            root.Children.Add(new TextBlock { Text = lbl, FontWeight = FontWeights.SemiBold, Margin = new Thickness(0, 0, 0, 4) });
            var tb = new TextBox { Text = val ?? "", Height = 34, Margin = new Thickness(0, 0, 0, 10) };
            root.Children.Add(tb);
            return tb;
        };
        var tbAlias = field("SSH 别名（字母/数字/._-）", entry.SshHost);
        var tbHost = field("服务器地址 (HostName)", entry.HostName);
        var tbPort = field("SSH 端口", string.IsNullOrEmpty(entry.SshPort) ? "22" : entry.SshPort);
        var tbUser = field("登录用户名 (User)", entry.User);

        root.Children.Add(new TextBlock { Text = "私钥文件路径（可选，留空使用系统默认密钥 / ssh-agent）", FontWeight = FontWeights.SemiBold, Margin = new Thickness(0, 0, 0, 4) });
        var keyDock = new DockPanel { Margin = new Thickness(0, 0, 0, 14) };
        var btnBrowse = new Button { Content = "浏览…", Height = 34, Margin = new Thickness(8, 0, 0, 0), Style = (Style)w.FindResource(typeof(Button)) };
        DockPanel.SetDock(btnBrowse, Dock.Right);
        var tbKey = new TextBox { Text = entry.IdentityFile ?? "", Height = 34 };
        btnBrowse.Click += (s, e) => {
            var od = new OpenFileDialog { Title = "选择 OpenSSH 私钥文件", Filter = "所有文件 (*.*)|*.*" };
            if (od.ShowDialog(dlg) == true) tbKey.Text = od.FileName;
        };
        keyDock.Children.Add(btnBrowse);
        keyDock.Children.Add(tbKey);
        root.Children.Add(keyDock);

        var btns = new StackPanel { Orientation = Orientation.Horizontal, HorizontalAlignment = HorizontalAlignment.Right };
        var cancel = new Button { Content = "取消", IsCancel = true, Style = (Style)w.FindResource(typeof(Button)), MinWidth = 76, Margin = new Thickness(0, 0, 10, 0) };
        var ok = new Button { Content = "保存并探测显卡", Style = (Style)w.FindResource("primary"), MinWidth = 110 };
        ok.Click += (s, e) => {
            int p;
            if (!int.TryParse(tbPort.Text.Trim(), out p) || p < 1 || p > 65535) {
                Appearance.Prompt(dlg, "参数错误", "SSH 端口必须是 1-65535 之间的整数。");
                return;
            }
            dlg.DialogResult = true;
        };
        btns.Children.Add(cancel);
        btns.Children.Add(ok);
        root.Children.Add(btns);
        dlg.Content = root;
        if (dlg.ShowDialog() != true) return false;
        SetBusy(true, "正在写入 data\\ssh_config 并探测显卡…");
        send(new {
            op = "import_ssh_entry",
            seq = ++opSeq,
            alias = tbAlias.Text.Trim(),
            hostname = tbHost.Text.Trim(),
            port = int.Parse(tbPort.Text.Trim()),
            user = tbUser.Text.Trim(),
            identity_file = tbKey.Text.Trim(),
        });
        return true;
    }

    static string GetStr(D d, string k, string def = "") {
        return d != null && d.ContainsKey(k) && d[k] != null ? Convert.ToString(d[k]) : def;
    }

    void OpenHostDialog(D initial, bool isEdit, List<string> warnings = null) {
        var existingRaw = initial ?? new D();
        var dlg = new Window {
            Title = isEdit ? "编辑 GPU 主机与卡池" : "添加 GPU 主机",
            Owner = w, ShowInTaskbar = false, WindowStartupLocation = WindowStartupLocation.CenterOwner,
            Width = 640, MaxHeight = Math.Max(560, SystemParameters.WorkArea.Height - 60),
            SizeToContent = SizeToContent.Height, ResizeMode = ResizeMode.NoResize,
            Background = Appearance.Paint("Surface"), Foreground = Appearance.Paint("Ink"),
            FontFamily = w.FontFamily, FontSize = 13
        };
        dlg.SourceInitialized += (s, e) => Appearance.Frame(dlg);

        var outer = new Grid { Margin = new Thickness(24, 18, 24, 18) };
        outer.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        outer.RowDefinitions.Add(new RowDefinition { Height = new GridLength(1, GridUnitType.Star) });
        outer.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });

        var header = new DockPanel { Margin = new Thickness(0, 0, 0, 12) };
        var btnReprobe = new Button { Content = "自动探测显卡 (nvidia-smi)", Height = 32, Padding = new Thickness(12, 0, 12, 0), Style = (Style)w.FindResource(typeof(Button)) };
        DockPanel.SetDock(btnReprobe, Dock.Right);
        header.Children.Add(btnReprobe);
        header.Children.Add(new TextBlock { Text = isEdit ? "编辑主机与开放卡池" : "配置新 GPU 主机", FontSize = 18, FontWeight = FontWeights.SemiBold });
        Grid.SetRow(header, 0);
        outer.Children.Add(header);

        var scroll = new ScrollViewer { VerticalScrollBarVisibility = ScrollBarVisibility.Auto, MaxHeight = Math.Max(340, SystemParameters.WorkArea.Height - 230) };
        var form = new StackPanel { Margin = new Thickness(0, 0, 6, 0) };

        var warnBanner = new Border {
            Background = Appearance.Paint("WarningBg"),
            CornerRadius = new CornerRadius(8),
            Padding = new Thickness(12, 8, 12, 8),
            Margin = new Thickness(0, 0, 0, 12),
            Visibility = (warnings != null && warnings.Count > 0) ? Visibility.Visible : Visibility.Collapsed
        };
        var warnText = new TextBlock {
            Foreground = Appearance.Paint("Warning"),
            FontSize = 12,
            TextWrapping = TextWrapping.Wrap,
            Text = warnings != null && warnings.Count > 0 ? ("探测提醒：" + string.Join("；", warnings)) : ""
        };
        warnBanner.Child = warnText;
        form.Children.Add(warnBanner);

        Func<string, string, TextBox> makeBox = (val, tip) => new TextBox { Text = val ?? "", Height = 34, ToolTip = tip };
        Action<string, UIElement, string, UIElement> addRow2 = (l1, c1, l2, c2) => {
            var g = new Grid { Margin = new Thickness(0, 0, 0, 10) };
            g.ColumnDefinitions.Add(new ColumnDefinition());
            g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(14) });
            g.ColumnDefinitions.Add(new ColumnDefinition());
            var s1 = new StackPanel(); s1.Children.Add(new TextBlock { Text = l1, FontWeight = FontWeights.SemiBold, Margin = new Thickness(0, 0, 0, 4) }); s1.Children.Add(c1);
            var s2 = new StackPanel(); s2.Children.Add(new TextBlock { Text = l2, FontWeight = FontWeights.SemiBold, Margin = new Thickness(0, 0, 0, 4) }); s2.Children.Add(c2);
            Grid.SetColumn(s1, 0); Grid.SetColumn(s2, 2);
            g.Children.Add(s1); g.Children.Add(s2);
            form.Children.Add(g);
        };

        var tbLabel = makeBox(GetStr(existingRaw, "label"), "在界面上显示的好记别名，例如「实验室 4090」或「A800 八卡」");
        var tbId = makeBox(GetStr(existingRaw, "id"), "唯一主机标识（用于 data\\hosts\\<标识> 目录名）");
        if (isEdit) { tbId.IsReadOnly = true; tbId.Opacity = 0.65; }
        addRow2("显示别名（便于区分是啥卡）", tbLabel, "主机标识 ID（英文字母/数字/._-）", tbId);

        var tbSshHost = makeBox(GetStr(existingRaw, "ssh_host", GetStr(existingRaw, "id")), "SSH 配置中的 Host 别名");
        var tbPort = makeBox(existingRaw.ContainsKey("port") ? Convert.ToString(existingRaw["port"]) : NextFreePort().ToString(), "中转机在本机 Tailscale 监听的 TCP 端口（每台主机不同）");
        addRow2("SSH 别名（Host）", tbSshHost, "中转监听端口（Tailscale TCP）", tbPort);

        var tbUser = makeBox(GetStr(existingRaw, "user"), "远端 Linux 登录用户名（不能是 root）");
        var tbAlias = makeBox(GetStr(existingRaw, "default_ssh_alias"), "客户端 install-ssh.cmd 的默认 SSH 别名");
        addRow2("远端用户名", tbUser, "客户端默认 SSH 别名", tbAlias);

        var tbHome = makeBox(GetStr(existingRaw, "home"), "远端账号真实的 $HOME 路径，例如 /home/alice");
        var tbWork = makeBox(GetStr(existingRaw, "workspace_root", GetStr(existingRaw, "home")), "每份授权默认创建独立主目录的父路径；多人共用账号时可限定到个人子目录");
        addRow2("远端主目录 ($HOME)", tbHome, "授权主工作根目录（可限定子目录）", tbWork);

        var tbGpuCount = makeBox(existingRaw.ContainsKey("gpu_count") ? Convert.ToString(existingRaw["gpu_count"]) : "1", "服务器总显卡数（1-16）");
        var tbGpuModel = makeBox(GetStr(existingRaw, "gpu_model"), "显卡型号关键字（用于安全校验；混插多型号可留空）");
        addRow2("显卡数量 (1-16)", tbGpuCount, "显卡型号（可选，混插留空）", tbGpuModel);

        // GPU pool checkboxes (host-level 加卡 / 去卡)
        var currentInv = new List<GpuInfo>();
        if (existingRaw.ContainsKey("gpu_inventory") && existingRaw["gpu_inventory"] is object[]) {
            foreach (D item in ((object[])existingRaw["gpu_inventory"]).OfType<D>()) {
                currentInv.Add(new GpuInfo {
                    Index = Convert.ToInt32(item["index"]),
                    Name = GetStr(item, "name"),
                    MemMib = item.ContainsKey("mem_mib") ? Convert.ToInt32(item["mem_mib"]) : 0,
                });
            }
        }
        var initialEnabled = new HashSet<int>();
        if (existingRaw.ContainsKey("enabled_gpus") && existingRaw["enabled_gpus"] is object[]) {
            foreach (var o in (object[])existingRaw["enabled_gpus"]) initialEnabled.Add(Convert.ToInt32(o));
        }

        form.Children.Add(new TextBlock { Text = "开放共享的显卡卡池（勾选 = 允许外借/自用，取消 = 保留自用不开放）", FontWeight = FontWeights.SemiBold, Margin = new Thickness(0, 2, 0, 5) });
        var poolBorder = new Border { Background = Appearance.Paint("Inset"), BorderBrush = Appearance.Paint("Edge"), BorderThickness = new Thickness(1), CornerRadius = new CornerRadius(8), Padding = new Thickness(10, 8, 10, 4), Margin = new Thickness(0, 0, 0, 10) };
        var poolPanel = new WrapPanel();
        poolBorder.Child = poolPanel;
        form.Children.Add(poolBorder);

        Action<HashSet<int>> rebuildPool = (checkedSet) => {
            int cnt;
            if (!int.TryParse(tbGpuCount.Text.Trim(), out cnt) || cnt < 1) cnt = 1;
            if (cnt > 16) cnt = 16;
            poolPanel.Children.Clear();
            // 完整清单中的设备编号可能不连续，手工配置仍按数量创建选项。
            var indices = currentInv.Count == cnt ? currentInv.Select(g => g.Index).OrderBy(i => i) : Enumerable.Range(0, cnt);
            foreach (int i in indices) {
                var gi = currentInv.FirstOrDefault(g => g.Index == i);
                string caption = gi != null ? gi.Display() : ("GPU " + i);
                var cb = new CheckBox {
                    Tag = i,
                    Content = caption,
                    IsChecked = checkedSet == null || checkedSet.Contains(i),
                    Margin = new Thickness(0, 3, 14, 5),
                    VerticalContentAlignment = VerticalAlignment.Center
                };
                poolPanel.Children.Add(cb);
            }
        };
        rebuildPool(initialEnabled.Count == 0 ? null : initialEnabled);
        tbGpuCount.TextChanged += (s, e) => {
            var prev = new HashSet<int>(poolPanel.Children.OfType<CheckBox>().Where(c => c.IsChecked == true).Select(c => (int)c.Tag));
            int cnt;
            if (int.TryParse(tbGpuCount.Text.Trim(), out cnt) && cnt >= 1 && cnt <= 16) {
                for (int i = poolPanel.Children.Count; i < cnt; i++) prev.Add(i);
                rebuildPool(prev);
            }
        };

        // Collapsible Advanced Options (Extra directories, Monitor, Custom SSH Config)
        var extraRowsPanel = new StackPanel();
        var extraRowEntries = new List<Tuple<string, TextBox, TextBox, CheckBox, Border>>();
        var tbMonDir = makeBox(GetStr(existingRaw, "monitor_dir"), "可选 gpu-monitor 目录路径（含 report.html），留空仍可查看实时 nvidia-smi");
        var tbMonTz = makeBox(GetStr(existingRaw, "monitor_tz"), "可选时区，例如 Asia/Shanghai");
        var tbSshCfg = new TextBox { Text = GetStr(existingRaw, "ssh_config"), Height = 34 };

        var advHeaderText = new TextBlock { FontWeight = FontWeights.SemiBold, Foreground = Appearance.Paint("Ink") };
        Action updateAdvSummary = () => {
            var parts = new List<string>();
            int exCnt = extraRowEntries.Count(r => !string.IsNullOrWhiteSpace(r.Item3.Text));
            if (exCnt > 0) parts.Add("附加目录 " + exCnt + " 个");
            if (!string.IsNullOrWhiteSpace(tbMonDir.Text)) parts.Add("监控目录已配");
            if (!string.IsNullOrWhiteSpace(tbSshCfg.Text)) parts.Add("自定义 SSH 配置");
            advHeaderText.Text = parts.Count > 0
                ? ("高级选项（" + string.Join(" · ", parts) + "）")
                : "高级选项（附加数据目录 / 监控目录 / 自定义 SSH 配置，均可留空）";
        };

        var extraEmptyHint = new TextBlock {
            Text = "未配置附加目录：每份授权默认仅使用上方「授权主工作根目录」。如机器挂有额外数据盘或共享盘，可点击下方按钮添加（支持多个）。",
            Foreground = Appearance.Paint("Muted"), FontSize = 12, TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 2, 0, 6)
        };

        Action<string, string, string, bool> addExtraRow = (eid, ename, epath, reqMount) => {
            if (extraRowEntries.Count >= 8) {
                Appearance.Prompt(dlg, "数量已达上限", "每台主机最多可配置 8 个附加目录。");
                return;
            }
            var card = new Border {
                Background = Appearance.Paint("Surface"),
                BorderBrush = Appearance.Paint("Edge"),
                BorderThickness = new Thickness(1),
                CornerRadius = new CornerRadius(8),
                Padding = new Thickness(10, 8, 10, 8),
                Margin = new Thickness(0, 0, 0, 8),
            };
            var box = new StackPanel();
            var topGrid = new Grid();
            topGrid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(132) });
            topGrid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(8) });
            topGrid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            topGrid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(8) });
            topGrid.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });

            var nameCol = new StackPanel();
            nameCol.Children.Add(new TextBlock { Text = "显示名称（可选）", FontSize = 11.5, Foreground = Appearance.Paint("Muted"), Margin = new Thickness(0, 0, 0, 3) });
            var tbName = new TextBox { Text = ename ?? "", Height = 32, ToolTip = "在新建授权和文件管理中显示的简称，例如「数据盘」「数据集」；留空则自动取路径末级目录名" };
            nameCol.Children.Add(tbName);
            Grid.SetColumn(nameCol, 0);
            topGrid.Children.Add(nameCol);

            var pathCol = new StackPanel();
            pathCol.Children.Add(new TextBlock { Text = "远端绝对路径（必填）", FontSize = 11.5, Foreground = Appearance.Paint("Muted"), Margin = new Thickness(0, 0, 0, 3) });
            var tbPath = new TextBox { Text = epath ?? "", Height = 32, ToolTip = "例如 /mnt/data/alice 或 /home/Share/alice；授权时会在其下为每次授权建独立子目录" };
            pathCol.Children.Add(tbPath);
            Grid.SetColumn(pathCol, 2);
            topGrid.Children.Add(pathCol);

            var btnRem = new Button {
                Content = "移除",
                Style = (Style)w.FindResource("flat"),
                Foreground = Appearance.Paint("Danger"),
                Height = 32,
                VerticalAlignment = VerticalAlignment.Bottom,
                Padding = new Thickness(8, 0, 8, 0),
                ToolTip = "移除此附加目录（不影响已有历史授权的目录定位）"
            };
            Grid.SetColumn(btnRem, 4);
            topGrid.Children.Add(btnRem);
            box.Children.Add(topGrid);

            var cbMount = new CheckBox {
                IsChecked = reqMount,
                VerticalContentAlignment = VerticalAlignment.Center,
                Margin = new Thickness(0, 7, 0, 0),
                Content = new TextBlock {
                    Text = "校验为独立挂载盘（防外挂盘掉线时误写爆系统盘）",
                    TextWrapping = TextWrapping.Wrap,
                    FontSize = 12,
                    Foreground = Appearance.Paint("Body")
                }
            };
            box.Children.Add(cbMount);
            card.Child = box;

            var entry = Tuple.Create(eid ?? "", tbName, tbPath, cbMount, card);
            extraRowEntries.Add(entry);
            extraRowsPanel.Children.Add(card);
            extraEmptyHint.Visibility = Visibility.Collapsed;
            tbPath.TextChanged += (s, e) => updateAdvSummary();
            btnRem.Click += (s, e) => {
                extraRowEntries.Remove(entry);
                extraRowsPanel.Children.Remove(card);
                extraEmptyHint.Visibility = extraRowEntries.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
                updateAdvSummary();
            };
            updateAdvSummary();
        };

        // Load existing extra_dirs (or migrate legacy share_path)
        if (existingRaw.ContainsKey("extra_dirs") && existingRaw["extra_dirs"] is object[]) {
            foreach (D item in ((object[])existingRaw["extra_dirs"]).OfType<D>()) {
                string ep = GetStr(item, "path");
                if (!string.IsNullOrWhiteSpace(ep)) {
                    addExtraRow(GetStr(item, "id"), GetStr(item, "name"), ep,
                        item.ContainsKey("require_mount") && Convert.ToBoolean(item["require_mount"]));
                }
            }
        } else {
            string legShare = GetStr(existingRaw, "share_path");
            if (!string.IsNullOrWhiteSpace(legShare)) {
                addExtraRow("Share", "数据盘", legShare,
                    existingRaw.ContainsKey("share_require_mount") && Convert.ToBoolean(existingRaw["share_require_mount"]));
            }
        }

        var advBody = new StackPanel { Margin = new Thickness(0, 10, 0, 2) };
        var exHeader = new DockPanel { Margin = new Thickness(0, 0, 0, 6) };
        var btnAddExtra = new Button {
            Content = "+ 添加附加目录",
            Style = (Style)w.FindResource(typeof(Button)),
            Height = 29,
            Padding = new Thickness(10, 0, 10, 0),
            FontSize = 12
        };
        DockPanel.SetDock(btnAddExtra, Dock.Right);
        btnAddExtra.Click += (s, e) => addExtraRow("", "", "", false);
        exHeader.Children.Add(btnAddExtra);
        exHeader.Children.Add(new TextBlock { Text = "附加数据目录（可选，支持多个，新建授权时可逐个勾选）", FontWeight = FontWeights.SemiBold });
        advBody.Children.Add(exHeader);
        advBody.Children.Add(extraEmptyHint);
        advBody.Children.Add(extraRowsPanel);

        // Monitor + TZ row inside Advanced
        var monGrid = new Grid { Margin = new Thickness(0, 6, 0, 10) };
        monGrid.ColumnDefinitions.Add(new ColumnDefinition());
        monGrid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(14) });
        monGrid.ColumnDefinitions.Add(new ColumnDefinition());
        var ms1 = new StackPanel(); ms1.Children.Add(new TextBlock { Text = "可选显卡监控目录（report.html）", FontWeight = FontWeights.SemiBold, Margin = new Thickness(0, 0, 0, 4) }); ms1.Children.Add(tbMonDir);
        var ms2 = new StackPanel(); ms2.Children.Add(new TextBlock { Text = "监控时区（可选）", FontWeight = FontWeights.SemiBold, Margin = new Thickness(0, 0, 0, 4) }); ms2.Children.Add(tbMonTz);
        Grid.SetColumn(ms1, 0); Grid.SetColumn(ms2, 2);
        monGrid.Children.Add(ms1); monGrid.Children.Add(ms2);
        advBody.Children.Add(monGrid);
        tbMonDir.TextChanged += (s, e) => updateAdvSummary();
        tbSshCfg.TextChanged += (s, e) => updateAdvSummary();

        advBody.Children.Add(new TextBlock { Text = "自定义 SSH 配置文件（可选，留空默认使用 ~/.ssh/config）", FontWeight = FontWeights.SemiBold, Margin = new Thickness(0, 0, 0, 4) });
        var cfgDock = new DockPanel { Margin = new Thickness(0, 0, 0, 4) };
        var btnPickCfg = new Button { Content = "浏览…", Height = 34, Margin = new Thickness(8, 0, 0, 0), Style = (Style)w.FindResource(typeof(Button)) };
        DockPanel.SetDock(btnPickCfg, Dock.Right);
        btnPickCfg.Click += (s, e) => {
            var od = new OpenFileDialog { Title = "选择 SSH 配置文件", Filter = "所有文件 (*.*)|*.*" };
            if (od.ShowDialog(dlg) == true) tbSshCfg.Text = od.FileName;
        };
        cfgDock.Children.Add(btnPickCfg);
        cfgDock.Children.Add(tbSshCfg);
        advBody.Children.Add(cfgDock);

        var advBorder = new Border {
            Background = Appearance.Paint("Inset"),
            BorderBrush = Appearance.Paint("Edge"),
            BorderThickness = new Thickness(1),
            CornerRadius = new CornerRadius(10),
            Padding = new Thickness(12, 8, 12, 8),
            Margin = new Thickness(0, 2, 0, 8),
        };
        var advExpander = new Expander {
            Header = advHeaderText,
            IsExpanded = false,
            Foreground = Appearance.Paint("Ink"),
            Content = advBody
        };
        advBorder.Child = advExpander;
        form.Children.Add(advBorder);
        updateAdvSummary();

        btnReprobe.Click += (s, e) => {
            string sh = tbSshHost.Text.Trim();
            if (string.IsNullOrEmpty(sh)) {
                Appearance.Prompt(dlg, "提示", "请先填写 SSH 别名。");
                return;
            }
            btnReprobe.IsEnabled = false;
            btnReprobe.Content = "探测中…";
            pendingDialogProbe = (res) => {
                btnReprobe.IsEnabled = true;
                btnReprobe.Content = "自动探测显卡 (nvidia-smi)";
                string perr = res.ContainsKey("error") ? Convert.ToString(res["error"]) : "";
                if (!string.IsNullOrEmpty(perr)) {
                    Appearance.Prompt(dlg, "探测未通过", perr);
                    return;
                }
                D p = (D)res["host"];
                tbUser.Text = GetStr(p, "user", tbUser.Text);
                string newHome = GetStr(p, "home", tbHome.Text);
                bool wsSameAsOldHome = string.IsNullOrWhiteSpace(tbWork.Text) || tbWork.Text.Trim() == tbHome.Text.Trim();
                tbHome.Text = newHome;
                if (wsSameAsOldHome) tbWork.Text = newHome;
                if (string.IsNullOrWhiteSpace(tbId.Text) && !isEdit) tbId.Text = sh;
                if (string.IsNullOrWhiteSpace(tbLabel.Text) || tbLabel.Text.Trim() == sh) tbLabel.Text = GetStr(p, "label", sh);
                if (string.IsNullOrWhiteSpace(tbAlias.Text)) tbAlias.Text = GetStr(p, "default_ssh_alias");
                if (string.IsNullOrWhiteSpace(tbMonDir.Text)) tbMonDir.Text = GetStr(p, "monitor_dir");
                tbGpuModel.Text = GetStr(p, "gpu_model");
                currentInv.Clear();
                if (p.ContainsKey("gpu_inventory") && p["gpu_inventory"] is object[]) {
                    foreach (D item in ((object[])p["gpu_inventory"]).OfType<D>()) {
                        currentInv.Add(new GpuInfo {
                            Index = Convert.ToInt32(item["index"]),
                            Name = GetStr(item, "name"),
                            MemMib = item.ContainsKey("mem_mib") ? Convert.ToInt32(item["mem_mib"]) : 0,
                        });
                    }
                }
                tbGpuCount.Text = Convert.ToString(p["gpu_count"]);
                rebuildPool(new HashSet<int>(((object[])p["enabled_gpus"]).Select(x => Convert.ToInt32(x))));
                var pw = p.ContainsKey("warnings") ? ((object[])p["warnings"]).Select(x => Convert.ToString(x)).ToList() : new List<string>();
                if (pw.Count > 0) {
                    warnText.Text = "探测提醒：" + string.Join("；", pw);
                    warnBanner.Visibility = Visibility.Visible;
                } else {
                    warnBanner.Visibility = Visibility.Collapsed;
                }
            };
            send(new { op = "probe_host", ssh_host = sh, ssh_config = tbSshCfg.Text.Trim(), seq = ++opSeq });
        };

        scroll.Content = form;
        Grid.SetRow(scroll, 1);
        outer.Children.Add(scroll);

        var footer = new StackPanel { Orientation = Orientation.Horizontal, HorizontalAlignment = HorizontalAlignment.Right, Margin = new Thickness(0, 14, 0, 0) };
        var cancel = new Button { Content = "取消", IsCancel = true, Style = (Style)w.FindResource(typeof(Button)), MinWidth = 78, Margin = new Thickness(0, 0, 10, 0) };
        var save = new Button { Content = "保存主机", Style = (Style)w.FindResource("primary"), MinWidth = 96 };
        D resultPayload = null;
        save.Click += (s, e) => {
            int portNum, gcnt;
            if (!int.TryParse(tbPort.Text.Trim(), out portNum) || portNum < 1024 || portNum > 65535) {
                Appearance.Prompt(dlg, "参数有误", "中转监听端口必须是 1024-65535 之间的整数。");
                return;
            }
            if (!int.TryParse(tbGpuCount.Text.Trim(), out gcnt) || gcnt < 1 || gcnt > 16) {
                Appearance.Prompt(dlg, "参数有误", "显卡数量必须是 1-16 之间的整数。");
                return;
            }
            var enabled = poolPanel.Children.OfType<CheckBox>().Where(c => c.IsChecked == true).Select(c => (int)c.Tag).OrderBy(x => x).ToList();
            if (enabled.Count == 0) {
                Appearance.Prompt(dlg, "参数有误", "请至少勾选一张开放共享的显卡。");
                return;
            }
            string sh = tbSshHost.Text.Trim();
            string id = string.IsNullOrWhiteSpace(tbId.Text) ? sh : tbId.Text.Trim();
            var extraDirsList = new List<D>();
            foreach (var er in extraRowEntries) {
                string ep = er.Item3.Text.Trim();
                if (string.IsNullOrEmpty(ep)) continue;
                extraDirsList.Add(new D {
                    { "id", er.Item1 },
                    { "name", er.Item2.Text.Trim() },
                    { "path", ep },
                    { "require_mount", er.Item4.IsChecked == true },
                });
            }
            resultPayload = new D {
                { "id", id },
                { "ssh_host", sh },
                { "ssh_config", tbSshCfg.Text.Trim() },
                { "label", tbLabel.Text.Trim() },
                { "user", tbUser.Text.Trim() },
                { "home", tbHome.Text.Trim() },
                { "workspace_root", string.IsNullOrWhiteSpace(tbWork.Text) ? tbHome.Text.Trim() : tbWork.Text.Trim() },
                { "port", portNum },
                { "gpu_count", gcnt },
                { "gpu_model", tbGpuModel.Text.Trim() },
                { "gpu_inventory", currentInv.Select(g => new D { { "index", g.Index }, { "name", g.Name }, { "mem_mib", g.MemMib } }).ToArray() },
                { "enabled_gpus", enabled.ToArray() },
                { "extra_dirs", extraDirsList.ToArray() },
                { "monitor_dir", tbMonDir.Text.Trim() },
                { "monitor_tz", tbMonTz.Text.Trim() },
                { "default_ssh_alias", tbAlias.Text.Trim() },
            };
            // Preserve optional advanced fields if present in existing hosts.json entry.
            foreach (string adv in new[] { "readonly_binds", "extra_env", "extra_path" }) {
                if (existingRaw.ContainsKey(adv)) resultPayload[adv] = existingRaw[adv];
            }
            dlg.DialogResult = true;
        };
        footer.Children.Add(cancel);
        footer.Children.Add(save);
        Grid.SetRow(footer, 2);
        outer.Children.Add(footer);

        dlg.Content = outer;
        dlg.Closed += (s, e) => { pendingDialogProbe = null; };
        if (dlg.ShowDialog() == true && resultPayload != null) {
            send(new { op = "save_host", host = resultPayload });
        }
    }
}
