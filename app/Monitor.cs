using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Text;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Markup;
using System.Windows.Media;
using System.Windows.Media.Effects;
using System.Windows.Shapes;
using System.Windows.Threading;
using System.Web.Script.Serialization;
using D = System.Collections.Generic.Dictionary<string, object>;

public class MonitorDesk {
    static string root = AppPaths.AppDir;
    static string Read(string n) { using (var s = new StreamReader(Assembly.GetExecutingAssembly().GetManifestResourceStream(n))) return s.ReadToEnd(); }
    readonly Window w;
    public readonly UserControl View;
    Process proc;
    DispatcherTimer autoTimer;
    bool closing, waiting, active, buildingTargets, buildingGpuFilter, showingExternal;
    string currentKey = ""; // "host:<id>" or "link:<alias>"
    string cachedReport = "";
    int reqSeq;

    List<HostConfig> hosts = new List<HostConfig>();
    List<BorrowerLinkItem> borrowerLinks = new List<BorrowerLinkItem>();
    List<D> lastLive = new List<D>();
    List<D> lastProcs = new List<D>();
    List<D> lastSpaces = new List<D>();
    List<D> lastHistory = new List<D>();
    List<D> lastHours = new List<D>();
    int rangeSeconds = 3600;
    double lastLiveTs;
    int selectedChartGpu = -2; // -2 compares cards, -1 summarizes all cards.
    readonly HashSet<int> hiddenGpus = new HashSet<int>();

    JavaScriptSerializer json = new JavaScriptSerializer { MaxJsonLength = 16000000 };

    public class BorrowerLinkItem {
        public string Alias, Hostname, Port, NetMode;
    }

    T E<T>(string n) where T : class { return (T)View.FindName(n); }
    Button B(string n) { return E<Button>(n); }
    TextBlock T(string n) { return E<TextBlock>(n); }

    public MonitorDesk(Window owner) {
        w = owner;
        var common = Read("desktop.xaml");
        int a = common.IndexOf("<Window.Resources>"), b = common.IndexOf("</Window.Resources>") + "</Window.Resources>".Length;
        View = (UserControl)XamlReader.Parse(Read("Monitor.xaml").Replace("<!--styles-->",
            common.Substring(a, b - a).Replace("Window.Resources", "UserControl.Resources")));

        B("Refresh").Click += (s, e) => {
            if (showingExternal) FetchExternal(false);
            else FetchLive(false);
        };
        B("ToggleExternalBtn").Click += (s, e) => ToggleExternalView(!showingExternal);
        B("Regen").Click += (s, e) => FetchExternal(true);
        B("OpenBrowser").Click += (s, e) => OpenExternal();

        E<ComboBox>("AutoInterval").SelectionChanged += (s, e) => ResetAutoTimer();
        foreach (var option in E<StackPanel>("ChartRange").Children.OfType<RadioButton>()) {
            option.Checked += (s,e) => {
                rangeSeconds = int.Parse(Convert.ToString(option.Tag));
                if (active && !string.IsNullOrEmpty(currentKey) && !showingExternal) RequestHistoryOnly();
            };
        }
        E<ComboBox>("ChartGpuFilter").SelectionChanged += (s, e) => {
            if (buildingGpuFilter) return;
            var item = E<ComboBox>("ChartGpuFilter").SelectedItem as ComboBoxItem;
            int idx;
            selectedChartGpu = (item != null && int.TryParse(Convert.ToString(item.Tag), out idx)) ? idx : -1;
            hiddenGpus.Clear();
            RenderTrendChart();
        };
        E<Canvas>("UtilCanvas").SizeChanged += (s, e) => RenderTrendChart();
        E<Canvas>("UtilCanvas").MouseMove += (s, e) => ShowTrendAt(e.GetPosition((Canvas)s), false);
        E<Canvas>("UtilCanvas").MouseLeave += (s, e) => ResetReadout();
        E<Canvas>("MemCanvas").SizeChanged += (s, e) => RenderTrendChart();
        E<Canvas>("MemCanvas").MouseMove += (s, e) => ShowTrendAt(e.GetPosition((Canvas)s), true);
        E<Canvas>("MemCanvas").MouseLeave += (s, e) => ResetReadout();
        B("GapToggle").Click += (s,e) => { foldGaps=!foldGaps; RenderTrendChart(); };
        E<Border>("UtilSpikeToggle").MouseLeftButtonDown += (s, e) => {
            spikeLinesOverride = !ShowSpikeLines();
            RenderTrendChart();
        };

        autoTimer = new DispatcherTimer();
        autoTimer.Tick += (s, e) => {
            if (!active || !w.IsVisible || closing || waiting || showingExternal || string.IsNullOrEmpty(currentKey)) return;
            FetchLive(true);
        };
        ResetAutoTimer();
        UpdateButtons();
    }

    int AutoIntervalSeconds() {
        var cb = E<ComboBox>("AutoInterval");
        var item = cb == null ? null : cb.SelectedItem as ComboBoxItem;
        int sec;
        return (item != null && int.TryParse(Convert.ToString(item.Tag), out sec)) ? sec : 15;
    }

    int ChartWindowSeconds() {
        return rangeSeconds;
    }

    void ResetAutoTimer() {
        if (autoTimer == null) return;
        autoTimer.Stop();
        int sec = AutoIntervalSeconds();
        if (sec > 0 && active && !closing) {
            autoTimer.Interval = TimeSpan.FromSeconds(sec);
            autoTimer.Start();
        }
    }

    static bool ParseKey(string key, out string kind, out string id) {
        kind = ""; id = "";
        if (string.IsNullOrEmpty(key)) return false;
        int p = key.IndexOf(':');
        if (p <= 0) return false;
        kind = key.Substring(0, p);
        id = key.Substring(p + 1);
        return !string.IsNullOrEmpty(id);
    }

    HostConfig CurrentHost() {
        string kind, id;
        if (!ParseKey(currentKey, out kind, out id) || kind != "host") return null;
        return hosts.FirstOrDefault(h => h.Id == id);
    }

    BorrowerLinkItem CurrentLink() {
        string kind, id;
        if (!ParseKey(currentKey, out kind, out id) || kind != "link") return null;
        return borrowerLinks.FirstOrDefault(l => l.Alias == id);
    }

    public void SetHosts(List<HostConfig> list) {
        hosts = list ?? new List<HostConfig>();
        RebuildTargetBar();
    }

    public bool SelectHost(string id) {
        if (!hosts.Any(h => h.Id == id)) return false;
        SwitchTarget("host:" + id);
        RebuildTargetBar();
        return true;
    }

    public bool SelectLink(string alias) {
        if (!borrowerLinks.Any(l => l.Alias == alias)) return false;
        SwitchTarget("link:" + alias);
        RebuildTargetBar();
        return true;
    }

    public void SetBorrowerLinks(List<D> links) {
        var next = new List<BorrowerLinkItem>();
        if (links != null) {
            foreach (var d in links) {
                string alias = d.ContainsKey("alias") ? Convert.ToString(d["alias"]) : "";
                if (string.IsNullOrWhiteSpace(alias)) continue;
                next.Add(new BorrowerLinkItem {
                    Alias = alias,
                    Hostname = d.ContainsKey("hostname") ? Convert.ToString(d["hostname"]) : "",
                    Port = d.ContainsKey("port") ? Convert.ToString(d["port"]) : "",
                    NetMode = d.ContainsKey("net_mode") ? Convert.ToString(d["net_mode"]) : "tailscale",
                });
            }
        }
        bool changed = next.Count != borrowerLinks.Count ||
            !next.Select(x => x.Alias + "|" + x.Hostname + "|" + x.Port)
                 .SequenceEqual(borrowerLinks.Select(x => x.Alias + "|" + x.Hostname + "|" + x.Port));
        borrowerLinks = next;
        if (changed) RebuildTargetBar();
    }

    void RebuildTargetBar() {
        var bar = E<StackPanel>("HostBar");
        string prev = currentKey;
        var allKeys = new List<string>();
        foreach (var h in hosts) allKeys.Add("host:" + h.Id);
        foreach (var l in borrowerLinks) allKeys.Add("link:" + l.Alias);

        if (!allKeys.Contains(currentKey)) {
            currentKey = allKeys.Count > 0 ? allKeys[0] : "";
        }

        buildingTargets = true;
        try {
            bar.Children.Clear();
            if (allKeys.Count == 0) {
                bar.Children.Add(new TextBlock {
                    Text = "暂无监控目标",
                    Margin = new Thickness(10, 6, 10, 6),
                    Foreground = Appearance.Paint("Muted"),
                    FontSize = 13
                });
            } else {
                foreach (var h in hosts) {
                    string key = "host:" + h.Id;
                    var rb = new RadioButton {
                        GroupName = "MonTarget",
                        Height = 30,
                        Content = h.Label + "  (" + h.GpuCount + "卡)",
                        IsChecked = key == currentKey,
                        Tag = key
                    };
                    rb.Checked += (s, e) => { if (!buildingTargets) SwitchTarget(key); };
                    bar.Children.Add(rb);
                }
                foreach (var l in borrowerLinks) {
                    string key = "link:" + l.Alias;
                    var rb = new RadioButton {
                        GroupName = "MonTarget",
                        Height = 30,
                        Content = "连卡 · " + l.Alias,
                        IsChecked = key == currentKey,
                        Tag = key
                    };
                    rb.Checked += (s, e) => { if (!buildingTargets) SwitchTarget(key); };
                    bar.Children.Add(rb);
                }
            }
        } finally {
            buildingTargets = false;
        }

        if (prev != currentKey) {
            ++reqSeq;
            waiting = false;
        }
        if (allKeys.Count == 0) {
            showingExternal = false;
            cachedReport = "";
            lastLive.Clear(); lastProcs.Clear(); lastSpaces.Clear(); lastHistory.Clear(); lastHours.Clear();
            ApplyViewMode();
            ShowEmptyState("尚未配置 GPU 主机或连卡",
                "• 机主：切换到「主机管理」扫描并添加 SSH 服务器，即可实时监控整机显卡与进程。\n• 借用人：在「我要连卡」粘贴导入连接码后，这里会自动展示你分到的显卡实时占用与目录空间。");
            T("Meta").Text = "等待添加主机或导入连卡后开始监控。";
            E<FrameworkElement>("SourceBadge").Visibility = Visibility.Collapsed;
        } else if (prev != currentKey) {
            showingExternal = false;
            cachedReport = "";
            selectedChartGpu = -2;
            spikeLinesOverride = null;
            hiddenGpus.Clear();
            lastLive.Clear(); lastProcs.Clear(); lastSpaces.Clear(); lastHistory.Clear(); lastHours.Clear();
            ApplyViewMode();
            UpdateSourceBadge();
            if (active) FetchLive(false);
        } else {
            UpdateSourceBadge();
        }
        UpdateButtons();
    }

    void UpdateSourceBadge() {
        var h = CurrentHost();
        var l = CurrentLink();
        var badge = E<Border>("SourceBadge");
        if (h != null) {
            badge.Visibility = Visibility.Visible;
            badge.Background = Appearance.Paint("Soft");
            T("SourceBadgeText").Foreground = Appearance.Paint("Link");
            T("SourceBadgeText").Text = "机主主机 · " + h.Label;
        } else if (l != null) {
            badge.Visibility = Visibility.Visible;
            badge.Background = Appearance.Paint("GoodBg");
            T("SourceBadgeText").Foreground = Appearance.Paint("Good");
            T("SourceBadgeText").Text = "借用连卡 · 仅授权显卡";
        } else {
            badge.Visibility = Visibility.Collapsed;
        }
    }

    void SwitchTarget(string key) {
        if (currentKey == key) return;
        currentKey = key;
        showingExternal = false;
        cachedReport = "";
        selectedChartGpu = -2;
        spikeLinesOverride = null;
        hiddenGpus.Clear();
        lastLive.Clear(); lastProcs.Clear(); lastSpaces.Clear(); lastHistory.Clear(); lastHours.Clear();
        ApplyViewMode();
        UpdateSourceBadge();
        UpdateButtons();
        if (active) FetchLive(false);
    }

    void ToggleExternalView(bool showExt) {
        var h = CurrentHost();
        if (showExt && (h == null || string.IsNullOrEmpty(h.MonitorDir))) return;
        showingExternal = showExt;
        ApplyViewMode();
        UpdateButtons();
        if (showingExternal) {
            if (!string.IsNullOrEmpty(cachedReport) && File.Exists(cachedReport)) {
                ShowOverlay("已拉取外部 report.html", "点击右上角「浏览器打开」即可在系统浏览器中查看完整报告。\n" + cachedReport);
            } else {
                FetchExternal(false);
            }
        } else if (active && !waiting) FetchLive(false);
    }

    void ApplyViewMode() {
        E<FrameworkElement>("LiveDashboard").Visibility = showingExternal ? Visibility.Collapsed : Visibility.Visible;
        E<FrameworkElement>("ExternalReportView").Visibility = showingExternal ? Visibility.Visible : Visibility.Collapsed;
        B("ToggleExternalBtn").Content = showingExternal ? "← 返回实时监控" : "历史 report.html";
    }

    public void Activate(bool show) {
        bool entering = show && !active;
        active = show;
        if (show) {
            ApplyViewMode();
            ResetAutoTimer();
            if (entering && !showingExternal && !waiting) FetchLive(false);
        } else {
            if (autoTimer != null) autoTimer.Stop();
        }
    }

    public void SetVisible(bool show) {
        if (show && active && !showingExternal && !waiting) FetchLive(false);
    }

    int SelectedDays() {
        var item = E<ComboBox>("Days").SelectedItem as ComboBoxItem;
        int d;
        return item != null && int.TryParse(Convert.ToString(item.Tag), out d) ? d : 7;
    }

    void UpdateButtons() {
        var h = CurrentHost();
        bool hasTarget = !string.IsNullOrEmpty(currentKey);
        bool hasReportDir = h != null && !string.IsNullOrEmpty(h.MonitorDir);
        B("Refresh").IsEnabled = !waiting && hasTarget;
        E<StackPanel>("ChartRange").IsEnabled = !waiting && hasTarget;
        B("ToggleExternalBtn").Visibility = hasReportDir ? Visibility.Visible : Visibility.Collapsed;
        B("ToggleExternalBtn").IsEnabled = !waiting && hasReportDir;
        E<ComboBox>("AutoInterval").Visibility = showingExternal ? Visibility.Collapsed : Visibility.Visible;
        B("Regen").IsEnabled = !waiting && hasReportDir;
        E<ComboBox>("Days").IsEnabled = !waiting && hasReportDir;
        B("OpenBrowser").IsEnabled = !string.IsNullOrEmpty(cachedReport) && File.Exists(cachedReport);
    }

    void ShowEmptyState(string title, string body) {
        if (lastHistory.Count > 0 || lastHours.Count > 0) {
            ShowLiveContent();
            RenderTrendChart();
            return;
        }
        T("EmptyStateTitle").Text = title;
        T("EmptyStateBody").Text = body;
        E<FrameworkElement>("EmptyStateCard").Visibility = Visibility.Visible;
        E<FrameworkElement>("LiveContent").Visibility = Visibility.Collapsed;
    }

    void ShowLiveContent() {
        E<FrameworkElement>("EmptyStateCard").Visibility = Visibility.Collapsed;
        E<FrameworkElement>("LiveContent").Visibility = Visibility.Visible;
        var visible = lastLive.Count > 0 ? Visibility.Visible : Visibility.Collapsed;
        foreach (var name in new[] { "GpuCardsHost", "ProcsCard" })
            E<FrameworkElement>(name).Visibility = visible;
        if (lastLive.Count == 0) E<FrameworkElement>("SpacesCard").Visibility = Visibility.Collapsed;
    }

    void ShowOverlay(string title, string body) {
        T("OverlayTitle").Text = title;
        T("OverlayBody").Text = body;
        E<FrameworkElement>("Overlay").Visibility = Visibility.Visible;
    }

    void OpenExternal() {
        if (string.IsNullOrEmpty(cachedReport) || !File.Exists(cachedReport)) {
            Appearance.Prompt(w, "显卡监控", "尚未拉取到本地 report.html，请先点击「刷新」。");
            return;
        }
        Process.Start(new ProcessStartInfo(cachedReport) { UseShellExecute = true });
    }

    void SendCmd(object payload) {
        if (proc == null || proc.HasExited) Start();
        byte[] b = Encoding.UTF8.GetBytes(json.Serialize(payload) + "\n");
        Stream st = proc.StandardInput.BaseStream;
        st.Write(b, 0, b.Length);
        st.Flush();
    }

    void FetchLive(bool silent) {
        string kind, id;
        if (closing || !ParseKey(currentKey, out kind, out id)) return;
        try {
            int seq = ++reqSeq;
            waiting = true;
            UpdateButtons();
            if (!silent && lastLive.Count == 0) {
                ShowEmptyState("正在采样实时显卡状态…", kind == "link"
                    ? ("正在通过已导入的 SSH 连接「" + id + "」读取你获授权的显卡与空间…")
                    : ("正在连接主机「" + id + "」读取实时 nvidia-smi 与显存进程…"));
            }
            if (!silent) {
                T("Meta").Text = "正在采样 " + id + " 实时显卡状态…";
            }
            SendCmd(new { op = "fetch_live", source_kind = kind, target = id, window_sec = ChartWindowSeconds(), seq = seq,
                          preview = !silent || lastLive.Count == 0 });
        } catch (Exception ex) {
            waiting = false;
            UpdateButtons();
            T("Meta").Text = "采样失败：" + ex.Message;
            if (lastLive.Count == 0) ShowEmptyState("无法启动本地监控进程", ex.Message);
        }
    }

    void RequestHistoryOnly() {
        string kind, id;
        if (closing || !ParseKey(currentKey, out kind, out id)) return;
        try {
            int seq = ++reqSeq;
            SendCmd(new { op = "load_history", source_kind = kind, target = id, window_sec = ChartWindowSeconds(), seq = seq });
        } catch { }
    }

    void FetchExternal(bool regen) {
        var h = CurrentHost();
        if (closing || h == null || string.IsNullOrEmpty(h.MonitorDir)) return;
        try {
            int seq = ++reqSeq;
            int days = SelectedDays();
            waiting = true;
            UpdateButtons();
            T("ExternalMeta").Text = regen
                ? ("正在 " + h.Label + " 上重生成 report.html（" + (days == 0 ? "全部" : days + " 天") + "）…")
                : ("正在读取 " + h.MonitorDir + "/report.html…");
            ShowOverlay(regen ? "正在重生成外部 report.html…" : "正在读取外部 report.html…", "来源：" + h.MonitorDir + "/report.html");
            SendCmd(new { op = "fetch_report", target = h.Id, regen = regen, days = days, seq = seq });
        } catch (Exception ex) {
            waiting = false;
            UpdateButtons();
            ShowOverlay("无法读取外部 report.html", ex.Message);
        }
    }

    static string FormatGiB(double mib) { return (mib / 1024.0).ToString("0.0"); }
    static int I(D d, string k, int def = 0) { return d != null && d.ContainsKey(k) && d[k] != null ? Convert.ToInt32(d[k]) : def; }
    static double F(D d, string k, double def = 0) { return d != null && d.ContainsKey(k) && d[k] != null ? Convert.ToDouble(d[k]) : def; }
    static string S(D d, string k, string def = "") { return d != null && d.ContainsKey(k) && d[k] != null ? Convert.ToString(d[k]) : def; }

    void Response(string line) {
        if (closing) return;
        if (line == null) {
            waiting = false; UpdateButtons();
            T("Meta").Text = "本地监控服务已退出，请点击「刷新」重试。";
            return;
        }
        D m = (D)json.DeserializeObject(line);
        int seq = I(m, "seq");
        if (seq != 0 && seq != reqSeq) return;
        string kind = S(m, "kind");
        if (kind != "history_preview") waiting = false;
        if (kind == "error") {
            UpdateButtons();
            string err = S(m, "text");
            if (showingExternal) {
                T("ExternalMeta").Text = err;
                ShowOverlay("读取外部报告失败", err);
            } else {
                T("Meta").Text = err;
                if (lastLive.Count == 0) ShowEmptyState("暂时无法获取显卡状态", err);
            }
            return;
        }
        if (kind == "history" || kind == "history_preview") {
            lastHistory = m.ContainsKey("history") && m["history"] is object[]
                ? ((object[])m["history"]).OfType<D>().ToList() : new List<D>();
            lastHours = Rows(m,"hours");
            if ((lastHistory.Count > 0 || lastHours.Count > 0) && lastLive.Count == 0) ShowLiveContent();
            if (m.ContainsKey("storage_error")) T("Meta").Text = S(m,"storage_error");
            RebuildGpuFilter();
            RenderTrendChart();
            UpdateButtons();
            return;
        }
        if (kind == "external_report") {
            HandleExternalReport(m);
            UpdateButtons();
            return;
        }
        if (kind != "sample") { UpdateButtons(); return; }

        ApplySample(m);
        UpdateButtons();
    }

    public void ApplySample(D m) {
        lastHours = Rows(m,"hours");
        lastLive = m.ContainsKey("live") && m["live"] is object[] ? ((object[])m["live"]).OfType<D>().ToList() : new List<D>();
        lastProcs = m.ContainsKey("procs") && m["procs"] is object[] ? ((object[])m["procs"]).OfType<D>().ToList() : new List<D>();
        lastSpaces = m.ContainsKey("spaces") && m["spaces"] is object[] ? ((object[])m["spaces"]).OfType<D>().ToList() : new List<D>();
        lastHistory = m.ContainsKey("history") && m["history"] is object[] ? ((object[])m["history"]).OfType<D>().ToList() : new List<D>();
        lastLiveTs = F(m, "live_time");

        if (lastLive.Count == 0) {
            RebuildGpuFilter();
            T("Meta").Text = "未检测到可用显卡。";
            ShowEmptyState("未检测到可用显卡", "远端 nvidia-smi 未返回显卡设备，请确认驱动与授权显卡配置。");
            return;
        }

        ShowLiveContent();
        int autoSec = AutoIntervalSeconds();
        string autoTxt = autoSec > 0 ? ("自动每 " + autoSec + " 秒刷新") : "手动刷新";
        T("Meta").Text = S(m,"storage_error", "最近采样  " + Desk.When(lastLiveTs, "HH:mm:ss") + "   ·   " + autoTxt + "   ·   本地保留 30 天");

        RenderGpuCards();
        RebuildGpuFilter();
        RenderTrendChart();
        RenderProcesses();
        RenderSpaces();
    }

    void HandleExternalReport(D m) {
        bool missing = m.ContainsKey("report_missing") && Convert.ToBoolean(m["report_missing"]);
        double repTs = F(m, "report_mtime");
        string expected = S(m, "report_expected");
        string regenErr = S(m, "regen_error");
        string file = S(m, "report_file");

        string info = (!missing && repTs > 0) ? ("report.html 生成于 " + Desk.When(repTs, "MM-dd HH:mm:ss")) : "组机未找到 report.html";
        if (!string.IsNullOrEmpty(regenErr)) info += " · " + regenErr;
        T("ExternalMeta").Text = info;

        if (!missing && !string.IsNullOrEmpty(file) && File.Exists(file)) {
            cachedReport = file;
            ShowOverlay("已拉取外部 report.html", "点击右上角「浏览器打开」即可在系统浏览器中查看完整报告。\n" + file);
        } else {
            cachedReport = "";
            ShowOverlay("组机未找到 report.html", "预期路径：" + expected + "\n可点左上角返回「内置实时监控」，不依赖任何服务端脚本。");
        }
    }

    static Brush BarBrushForPct(int pct) {
        if (pct >= 85) return Appearance.Paint("DangerFill");
        if (pct >= 55) return Appearance.Paint("Warning");
        if (pct >= 15) return Appearance.Paint("Primary");
        return Appearance.Paint("Good");
    }

    static TextBlock Label(string text, double size, string color="Body", bool bold=false) {
        return new TextBlock { Text=text, Foreground=Appearance.Paint(color), FontSize=size,
            FontWeight=bold ? FontWeights.SemiBold : FontWeights.Normal, VerticalAlignment=VerticalAlignment.Center };
    }

    static Border Meter(double percent, Brush fill, double height=5) {
        var grid = new Grid();
        double pct=Math.Min(100,Math.Max(0,percent));
        grid.ColumnDefinitions.Add(new ColumnDefinition { Width=new GridLength(pct,GridUnitType.Star) });
        grid.ColumnDefinitions.Add(new ColumnDefinition { Width=new GridLength(100-pct,GridUnitType.Star) });
        grid.Children.Add(new Border { Background=fill, CornerRadius=new CornerRadius(3) });
        return new Border { Background=Appearance.Paint("Bar"), Height=height, CornerRadius=new CornerRadius(3), Child=grid };
    }

    static Grid BuildProgressRow(string label, string rightText, int pct, Brush fill) {
        var sp = new Grid { Margin = new Thickness(0, 6, 0, 0) };
        sp.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        sp.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });

        var hdr = new DockPanel();
        var rTxt = new TextBlock {
            Text = rightText,
            FontSize = 12,
            FontWeight = FontWeights.SemiBold,
            Foreground = Appearance.Paint("Ink")
        };
        DockPanel.SetDock(rTxt, Dock.Right);
        hdr.Children.Add(rTxt);
        hdr.Children.Add(new TextBlock { Text = label, FontSize = 12, Foreground = Appearance.Paint("Muted") });
        Grid.SetRow(hdr, 0);
        sp.Children.Add(hdr);

        int clamped = Math.Max(0, Math.Min(100, pct));
        var track = new Border {
            Height = 7,
            CornerRadius = new CornerRadius(3.5),
            Background = Appearance.Paint("Bar"),
            Margin = new Thickness(0, 4, 0, 0),
            ClipToBounds = true
        };
        var barGrid = new Grid();
        barGrid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(Math.Max(0.01, clamped), GridUnitType.Star) });
        barGrid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(Math.Max(0.01, 100 - clamped), GridUnitType.Star) });
        if (clamped > 0) {
            var bar = new Border { Background = fill, CornerRadius = new CornerRadius(3.5) };
            Grid.SetColumn(bar, 0);
            barGrid.Children.Add(bar);
        }
        track.Child = barGrid;
        Grid.SetRow(track, 1);
        sp.Children.Add(track);
        return sp;
    }

    void RenderGpuCards() {
        var host=E<Grid>("GpuCardsHost");
        host.Children.Clear();
        int cols=lastLive.Count == 1 ? 1 : 2;
        var grid=new UniformGrid { Columns=cols, Margin=new Thickness(-5,0,-5,-9) };
        foreach (var g in lastLive) {
            int idx=I(g,"index"), util=I(g,"util"), pw=I(g,"power"), limit=I(g,"power_limit");
            Brush color=CardColor(idx);
            double used=F(g,"mem_used"), total=F(g,"mem_total"), pct=total>0 ? used*100/total : 0;
            var card=new StackPanel();
            var top=new DockPanel { Margin=new Thickness(0,0,0,9) };
            var hw=Label(I(g,"temp")+" °C    "+pw+(limit>0?" / "+limit:"")+" W",12,"Muted");
            DockPanel.SetDock(hw,Dock.Right);
            top.Children.Add(hw);
            top.Children.Add(new Ellipse { Fill=color, Width=9, Height=9, Margin=new Thickness(0,0,7,0) });
            top.Children.Add(Label("GPU "+idx+"    "+S(g,"name").Replace("NVIDIA ",""),13,"Ink",true));
            card.Children.Add(top);
            var pair=new Grid();
            pair.ColumnDefinitions.Add(new ColumnDefinition {Width=new GridLength(39,GridUnitType.Star)});
            pair.ColumnDefinitions.Add(new ColumnDefinition {Width=new GridLength(61,GridUnitType.Star)});
            for (int i=0; i<2; i++) {
                var metric=new StackPanel { Margin=new Thickness(0,0,i==0 ? 18 : 0,0) };
                var line=new DockPanel { Margin=new Thickness(0,0,0,6) };
                var value=Label(i==0 ? util+"%" : FormatGiB(used)+" / "+FormatGiB(total)+" GiB",i==0?18:14,"Ink",true);
                DockPanel.SetDock(value,Dock.Right);
                line.Children.Add(value);
                line.Children.Add(Label(i==0?"算力":"显存  "+pct.ToString("0")+"%",12,"Muted"));
                line.Height=24;
                metric.Children.Add(line);
                metric.Children.Add(Meter(i==0 ? util : pct, i==0 ? color : Appearance.Paint("Good")));
                Grid.SetColumn(metric,i);
                pair.Children.Add(metric);
            }
            card.Children.Add(pair);
            grid.Children.Add(new Border { Background=Appearance.Paint("Inset"), BorderBrush=Appearance.Paint("Edge"),
                BorderThickness=new Thickness(1), CornerRadius=new CornerRadius(11), Padding=new Thickness(15,11,15,13),
                Margin=new Thickness(5,0,5,9), Child=card });
        }
        host.Children.Add(grid);
    }

    static IEnumerable<D> HistoryCards(D rec) {
        return rec.ContainsKey("gpus") && rec["gpus"] is object[] ? ((object[])rec["gpus"]).OfType<D>() : Enumerable.Empty<D>();
    }

    void RebuildGpuFilter() {
        var cb = E<ComboBox>("ChartGpuFilter");
        var indices = lastHistory.SelectMany(HistoryCards).Select(g => I(g, "i"))
            .Union(lastLive.Select(g => I(g, "index"))).OrderBy(i => i).ToList();
        if (selectedChartGpu >= 0 && !indices.Contains(selectedChartGpu)) selectedChartGpu = -2;
        hiddenGpus.IntersectWith(indices);
        if (hiddenGpus.Count >= indices.Count) hiddenGpus.Clear();
        buildingGpuFilter = true;
        try {
            cb.Items.Clear();
            cb.Items.Add(new ComboBoxItem { Tag = "-2", Content = indices.Count == 1 ? "GPU " + indices[0] : "各卡对比" });
            if (indices.Count > 1) {
                cb.Items.Add(new ComboBoxItem { Tag = "-1", Content = "全部均线" });
                foreach (int idx in indices)
                    cb.Items.Add(new ComboBoxItem { Tag = idx.ToString(), Content = "GPU " + idx });
            } else selectedChartGpu = -2;
            cb.SelectedItem = cb.Items.OfType<ComboBoxItem>().First(x => Convert.ToString(x.Tag) == selectedChartGpu.ToString());
        } finally {
            buildingGpuFilter = false;
        }
    }

    class TrendPoint {
        public double Start, Time, X;
        public bool Gap;
        public Dictionary<int,D> Cards = new Dictionary<int,D>();
    }

    const double PlotLeft = 44, PlotTop = 10, UtilHeight = 166, MemHeight = 130;
    const double UtilBottom = PlotTop + UtilHeight, MemBottom = PlotTop + MemHeight;
    readonly List<TrendPoint> trend = new List<TrendPoint>();
    readonly Dictionary<int,Brush> chartColors = new Dictionary<int,Brush>();
    readonly Dictionary<int,Color> chartRgbs = new Dictionary<int,Color>();
    double plotRight, memCeilingGiB;
    bool foldGaps = true;
    bool? spikeLinesOverride = null;

    bool ShowSpikeLines() { return spikeLinesOverride.HasValue ? spikeLinesOverride.Value : chartColors.Count <= 2; }
    bool ShowAreaFill() { return chartColors.Count <= 2; }

    static Color CardRgb(int id) {
        string[] colors = Appearance.Dark
            ? new[] {"#4EA1FF","#FFA94D","#34D399","#A78BFA","#FB7185","#22D3EE","#FACC15","#F472B6"}
            : new[] {"#2563EB","#EA580C","#059669","#7C3AED","#E11D48","#0891B2","#CA8A04","#C026D3"};
        return (Color)ColorConverter.ConvertFromString(colors[Math.Max(id,0) % colors.Length]);
    }

    static Brush CardColor(int id) {
        var b = new SolidColorBrush(CardRgb(id));
        b.Freeze();
        return b;
    }

    static Brush AreaBrush(Color c, bool memory) {
        byte topA = (byte)(Appearance.Dark ? (memory ? 46 : 36) : (memory ? 38 : 28));
        byte botA = (byte)(Appearance.Dark ? 4 : 3);
        var g = new LinearGradientBrush { StartPoint = new Point(0, 0), EndPoint = new Point(0, 1) };
        g.GradientStops.Add(new GradientStop(Color.FromArgb(topA, c.R, c.G, c.B), 0));
        g.GradientStops.Add(new GradientStop(Color.FromArgb(botA, c.R, c.G, c.B), 1));
        g.Freeze();
        return g;
    }

    static string CardName(int id) { return id < 0 ? "全部均线" : "GPU " + id; }
    static double MemPercent(D g) { return F(g,"mt") > 0 ? 100 * F(g,"m") / F(g,"mt") : 0; }
    double MemPlotRatio(D g) {
        if (memCeilingGiB > 0 && F(g,"mt") > 0) return Math.Max(0, Math.Min(100, (F(g,"m") / 1024.0) / memCeilingGiB * 100.0));
        return MemPercent(g);
    }
    static double PlotY(double value, bool memory) {
        double h = memory ? MemHeight : UtilHeight;
        return PlotTop + h * (1 - Math.Max(0, Math.Min(100, value)) / 100.0);
    }

    void BuildSeries() {
        trend.Clear();
        chartColors.Clear();
        chartRgbs.Clear();
        double maxMtMib = 0;
        foreach (var r in lastHistory) {
            var cards = HistoryCards(r).ToList();
            double ts = F(r,"t");
            var p = new TrendPoint { Time = ts, Start = F(r,"start",ts) };
            p.Gap = trend.Count > 0 && (r.ContainsKey("gap") ? Convert.ToBoolean(r["gap"]) : p.Start - trend.Last().Time > 75);
            if (selectedChartGpu == -1 && cards.Count > 0) {
                p.Cards[-1] = new D {
                    {"u", cards.Average(g => F(g,"u"))}, {"avg", cards.Average(g => F(g,"avg",F(g,"u")))},
                    {"m", cards.Sum(g => F(g,"m"))}, {"mt", cards.Sum(g => F(g,"mt"))}
                };
            } else {
                foreach (var g in cards) {
                    int id = I(g,"i");
                    if (selectedChartGpu < 0 || selectedChartGpu == id) p.Cards[id] = g;
                }
            }
            trend.Add(p);
        }
        var legend = E<WrapPanel>("TrendLegend");
        legend.Children.Clear();
        var ids = trend.SelectMany(p => p.Cards.Keys).Distinct().OrderBy(id => id).ToList();
        if (ids.All(id => hiddenGpus.Contains(id))) hiddenGpus.Clear();
        foreach (int id in ids) {
            Color rgb = CardRgb(id);
            Brush color = CardColor(id);
            if (!hiddenGpus.Contains(id)) {
                chartColors[id] = color;
                chartRgbs[id] = rgb;
                foreach (var p in trend) {
                    D g;
                    if (p.Cards.TryGetValue(id, out g)) maxMtMib = Math.Max(maxMtMib, F(g, "mt"));
                }
            }
            var panel = new StackPanel { Orientation = Orientation.Horizontal };
            panel.Children.Add(new Border { Width=9, Height=9, CornerRadius=new CornerRadius(2.5), Background=color, VerticalAlignment=VerticalAlignment.Center, Margin=new Thickness(0,0,6,0) });
            panel.Children.Add(new TextBlock { Text=CardName(id), FontSize=12, FontWeight=FontWeights.SemiBold, Foreground=Appearance.Paint("Ink") });
            var metrics = trend.Where(p=>p.Cards.ContainsKey(id)).Select(p=>p.Cards[id]).ToList();
            if (ids.Count <= 4 && id>=0 && metrics.Count>0) {
                double n=lastHistory.Where(r=>HistoryCards(r).Any(g=>I(g,"i")==id)).Sum(r=>F(r,"n",1));
                double avg=metrics.Sum(g=>F(g,"sum_u",F(g,"u")))/Math.Max(1,n);
                panel.Children.Add(Label("   均值 "+avg.ToString("0.#")+"% · 峰值 "+metrics.Max(g=>I(g,"u"))+"%",11.5,"Muted"));
            }
            var chip = new Border {
                Child=panel, Background=Appearance.Paint("Surface"), BorderBrush=Appearance.Paint("Edge"),
                BorderThickness=new Thickness(1), CornerRadius=new CornerRadius(7), Padding=new Thickness(9,4,9,4),
                Margin=new Thickness(0,0,7,4), Cursor=System.Windows.Input.Cursors.Hand,
                Opacity=hiddenGpus.Contains(id) ? 0.44 : 1, ToolTip="单击隐藏或显示 " + CardName(id)
            };
            chip.MouseLeftButtonDown += (s,e) => {
                if (!hiddenGpus.Remove(id)) {
                    if (chartColors.Count == 1) hiddenGpus.Clear();
                    else hiddenGpus.Add(id);
                }
                RenderTrendChart();
            };
            legend.Children.Add(chip);
        }
        memCeilingGiB = maxMtMib > 0 ? maxMtMib / 1024.0 : 0;
    }

    static string Duration(double seconds) {
        var t=TimeSpan.FromSeconds(Math.Round(seconds));
        if (t.Days>0) return t.Days+"天"+(t.Hours>0?t.Hours+"时":"");
        if (t.Hours>0) return t.Hours+"时"+(t.Minutes>0?t.Minutes+"分":"");
        return t.Minutes+"分"+(t.Seconds>0?t.Seconds+"秒":"");
    }

    static string DurationShort(double seconds) {
        var t = TimeSpan.FromSeconds(Math.Max(1, Math.Round(seconds)));
        if (t.Days > 0) return t.Days + "天";
        if (t.Hours > 0) return t.Hours + "时";
        if (t.Minutes > 0) return t.Minutes + "分";
        return t.Seconds + "秒";
    }

    static string FormatElapsed(int seconds) {
        if (seconds <= 0) return "1秒";
        var t = TimeSpan.FromSeconds(seconds);
        if (t.Days > 0) return t.Days + "天" + (t.Hours > 0 ? t.Hours + "时" : "");
        if (t.Hours > 0) return t.Hours + "时" + (t.Minutes > 0 ? t.Minutes + "分" : "");
        if (t.Minutes > 0) return t.Minutes + "分";
        return t.Seconds + "秒";
    }

    void LayoutIntervals(double width, double span) {
        int bigGaps = 0;
        for (int i = 1; i < trend.Count; i++) {
            if (!trend[i].Gap) continue;
            double nat = span > 0 ? (trend[i].Time - trend[i - 1].Time) * width / span : 0;
            if (nat > 28) bigGaps++;
        }
        double cap = Math.Min(68, width * .28 / Math.Max(1, bigGaps));
        double elapsed = 0, reserved = 0;
        int folded = 0;
        for (int i = 1; i < trend.Count; i++) {
            var p = trend[i];
            double dt = p.Time - trend[i - 1].Time;
            if (!p.Gap) { elapsed += dt; continue; }
            double natural = span > 0 ? dt * width / span : 0;
            if (natural > cap + 1) folded++;
            p.X = foldGaps ? Math.Min(cap, natural) : natural;
            reserved += p.X;
        }
        var toggle = B("GapToggle");
        toggle.Visibility = folded > 0 && elapsed > 0 ? Visibility.Visible : Visibility.Collapsed;
        toggle.Content = foldGaps ? "已折叠 " + folded + " 段缺采 · 展开" : "按时间比例 · 折叠缺采";
        trend[0].X = PlotLeft + (span > 0 ? 0 : width / 2);
        for (int i = 1; i < trend.Count; i++) {
            var p = trend[i]; var prev = trend[i - 1];
            p.X = elapsed == 0 ? PlotLeft + (span > 0 ? width * (p.Time - trend[0].Time) / span : width / 2) :
                prev.X + (p.Gap ? p.X : (p.Time - prev.Time) * (width - reserved) / elapsed);
        }
    }

    void DrawBreak(Canvas cv, TrendPoint a, TrendPoint b, bool memory) {
        double width = b.X - a.X, center = (a.X + b.X) / 2;
        if (width < 2) return;
        double h = memory ? MemHeight : UtilHeight;
        var ink = Appearance.Paint("Muted");
        var band = new Rectangle { Width = width, Height = h, Fill = ink, Opacity = Appearance.Dark ? .055 : .045 };
        Canvas.SetLeft(band, a.X); Canvas.SetTop(band, PlotTop);
        cv.Children.Add(band);
        foreach (double edgeX in new[] { a.X, b.X }) {
            cv.Children.Add(new Line {
                X1 = edgeX, X2 = edgeX, Y1 = PlotTop, Y2 = PlotTop + h,
                Stroke = Appearance.Paint("Edge"), StrokeThickness = 1, Opacity = .55,
                StrokeDashArray = new DoubleCollection { 3, 3 }
            });
        }
        if (width < 24) return;
        string text = width >= 54 ? (memory ? "无采样" : Duration(b.Start - a.Time))
                    : width >= 34 ? (memory ? "缺采" : DurationShort(b.Start - a.Time))
                    : "//";
        var caption = Label(text, 10, "Muted", false);
        caption.Measure(new Size(double.PositiveInfinity, double.PositiveInfinity));
        Canvas.SetLeft(caption, center - caption.DesiredSize.Width / 2);
        Canvas.SetTop(caption, PlotTop + 5);
        cv.Children.Add(caption);
    }

    void DrawChartFrame(Canvas cv, bool memory, double plotWidth, double lo, double span) {
        var muted = Appearance.Paint("Muted");
        var gridBrush = Appearance.Paint("Line");
        var baseBrush = Appearance.Paint("Edge");
        double bottom = memory ? MemBottom : UtilBottom;
        for (int i = 0; i <= 4; i++) {
            int pct = i * 25;
            double y = PlotY(pct, memory);
            cv.Children.Add(new Line {
                X1 = PlotLeft, X2 = plotRight, Y1 = y, Y2 = y,
                Stroke = pct == 0 ? baseBrush : gridBrush,
                StrokeThickness = 1,
                Opacity = pct == 0 ? 0.9 : (Appearance.Dark ? 0.85 : 0.95)
            });
            string lbl;
            if (memory && memCeilingGiB > 0) {
                double g = memCeilingGiB * pct / 100.0;
                lbl = pct == 0 ? "0" : g.ToString("0.#") + "G";
            } else {
                lbl = pct + "%";
            }
            AddLabel(cv, lbl, PlotLeft - 7, y - 6.5, muted, 10, 1);
        }
        for (int j = 1; j < trend.Count; j++) {
            if (trend[j].Gap) DrawBreak(cv, trend[j - 1], trend[j], memory);
        }
        bool multiDay = span >= 86400 || Desk.When(lo, "yyyyMMdd") != Desk.When(lo + span, "yyyyMMdd");
        int ticks = span <= 0 ? 0 : (plotWidth > 860 ? 7 : plotWidth > 540 ? 5 : 4);
        for (int i = 0; i <= ticks; i++) {
            double f = ticks == 0 ? 0.5 : (double)i / ticks;
            double x = PlotLeft + plotWidth * f, ts = lo + span * f;
            if (i > 0 && i < ticks) {
                int right = trend.FindIndex(p => p.X >= x);
                if (right <= 0 || trend[right].Gap) continue;
                var a = trend[right - 1]; var b = trend[right];
                ts = a.Time + (b.Time - a.Time) * (x - a.X) / (b.X - a.X);
            }
            string stamp = Desk.When(ts, multiDay ? "MM-dd HH:mm" : "HH:mm:ss");
            AddLabel(cv, stamp, x, bottom + 7, muted, 10, f == 0 || f == 1 ? f : 0.5);
        }
    }

    void RenderTrendChart() {
        var utilCv = E<Canvas>("UtilCanvas");
        var memCv = E<Canvas>("MemCanvas");
        if (utilCv == null || memCv == null) return;
        utilCv.Children.Clear();
        memCv.Children.Clear();
        E<Canvas>("UtilOverlay").Children.Clear();
        E<Canvas>("MemOverlay").Children.Clear();
        BuildSeries();
        RenderHourReport();
        ResetReadout();
        double width = utilCv.ActualWidth >= 80 ? utilCv.ActualWidth : (memCv.ActualWidth >= 80 ? memCv.ActualWidth : 640);
        plotRight = width - 12;
        bool empty = chartColors.Count == 0;
        E<Border>("UtilEmptyPill").Visibility = empty ? Visibility.Visible : Visibility.Collapsed;
        E<Border>("MemEmptyPill").Visibility = empty ? Visibility.Visible : Visibility.Collapsed;
        T("UtilEmptyText").Text = "当前时间范围内暂无采样记录。";
        T("MemEmptyText").Text = "当前时间范围内暂无显存记录。";
        if (empty) { B("GapToggle").Visibility = Visibility.Collapsed; return; }

        bool grouped = trend.Any(p => p.Start != p.Time);
        bool spikes = ShowSpikeLines();
        bool fill = ShowAreaFill();
        string thinName = grouped ? "峰值" : "瞬时";
        T("UtilThinKey").Text = spikes ? thinName : thinName + " (已隐藏)";
        var spikeBtn = E<Border>("UtilSpikeToggle");
        spikeBtn.Opacity = spikes ? 1.0 : 0.55;
        spikeBtn.Background = spikes ? Appearance.Paint("Surface") : Brushes.Transparent;
        T("UtilSub").Text = trend.Count == 1 ? "已采集 1 个点" : (!spikes ? "多卡默认仅绘均值曲线 · 点右侧可开细线" : (grouped ? "悬停查看窗口峰值与均值" : "悬停查看对应时刻读数"));
        T("MemSub").Text = memCeilingGiB > 0
            ? ("单位 GiB · " + (grouped ? "窗口峰值显存" : "实时显存占用"))
            : "显存占用比例";

        double lo = trend.First().Time, span = trend.Last().Time - lo;
        double plotWidth = plotRight - PlotLeft;
        LayoutIntervals(plotWidth, span);

        DrawChartFrame(utilCv, false, plotWidth, lo, span);
        DrawChartFrame(memCv, true, plotWidth, lo, span);

        if (spikes) {
            foreach (var pair in chartColors) DrawSeries(utilCv, pair.Key, pair.Value, chartRgbs[pair.Key], false, false, false);
        }
        foreach (var pair in chartColors) DrawSeries(utilCv, pair.Key, pair.Value, chartRgbs[pair.Key], false, true, fill);
        foreach (var pair in chartColors) DrawSeries(memCv, pair.Key, pair.Value, chartRgbs[pair.Key], true, false, fill);

        if (utilCv.IsMouseOver) ShowTrendAt(System.Windows.Input.Mouse.GetPosition(utilCv), false);
        else if (memCv.IsMouseOver) ShowTrendAt(System.Windows.Input.Mouse.GetPosition(memCv), true);
    }

    void DrawSeries(Canvas cv, int id, Brush color, Color rgb, bool memory, bool mean, bool fillArea) {
        var points = new PointCollection();
        double bottom = memory ? MemBottom : UtilBottom;
        Action flush = () => {
            if (points.Count == 1) DrawDot(cv, points[0].X, points[0].Y, color);
            if (points.Count > 1) {
                if (fillArea) {
                    var areaPts = new PointCollection(points.Count + 2);
                    areaPts.Add(new Point(points[0].X, bottom));
                    foreach (var pt in points) areaPts.Add(pt);
                    areaPts.Add(new Point(points[points.Count - 1].X, bottom));
                    cv.Children.Add(new Polygon { Points = areaPts, Fill = AreaBrush(rgb, memory), IsHitTestVisible = false });
                }
                cv.Children.Add(new Polyline {
                    Points = points, Stroke = color,
                    StrokeThickness = memory ? 1.85 : mean ? 2.25 : 0.95,
                    Opacity = memory || mean ? 1.0 : (Appearance.Dark ? 0.28 : 0.24),
                    StrokeLineJoin = PenLineJoin.Round,
                    StrokeStartLineCap = PenLineCap.Round,
                    StrokeEndLineCap = PenLineCap.Round
                });
            }
            points = new PointCollection();
        };
        foreach (var p in trend) {
            D g;
            if (!p.Cards.TryGetValue(id, out g) || (memory && F(g, "mt") <= 0)) {
                if (points.Count > 0) flush();
                continue;
            }
            if (p.Gap) flush();
            double v = memory ? MemPlotRatio(g) : mean ? F(g, "avg", F(g, "u")) : F(g, "u");
            points.Add(new Point(p.X, PlotY(v, memory)));
        }
        flush();
    }

    static string MemoryText(D g) {
        if (F(g,"mt") <= 0) return "—";
        return (F(g,"m")/1024).ToString("0.0") + " / " + (F(g,"mt")/1024).ToString("0.0") + " GiB  (" + MemPercent(g).ToString("0.#") + "%)";
    }

    static List<D> Rows(D obj, string key) {
        return obj.ContainsKey(key) && obj[key] is object[] ? ((object[])obj[key]).OfType<D>().ToList() : new List<D>();
    }

    class Hour {
        public string Stamp;
        public double Total, Peak, Count, Idle, Memory;
        public double Average { get { return Total / Math.Max(1,Count); } }
        public string Description() {
            return Stamp+" 时    平均 "+Average.ToString("0.#")+"%    峰值 "+Peak+"%    空闲 "+
                (100*Idle/Count).ToString("0.#")+"%    单卡最高显存 "+FormatGiB(Memory)+" GiB    "+Count+" 个卡样本";
        }
    }

    static Brush HeatColor(double value) {
        var a=Appearance.Dark?Color.FromRgb(40,63,95):Color.FromRgb(206,226,248);
        var b=Color.FromRgb(29,142,180);
        var c=Appearance.Dark?Color.FromRgb(90,223,164):Color.FromRgb(10,115,89);
        double f=Math.Min(1,Math.Max(0,value/100));
        if (f>=.5) { a=b; b=c; f-=.5; }
        f*=2;
        return new SolidColorBrush(Color.FromRgb((byte)(a.R+(b.R-a.R)*f),(byte)(a.G+(b.G-a.G)*f),(byte)(a.B+(b.B-a.B)*f)));
    }

    static void Cell(Grid grid, FrameworkElement element, int col, int row) {
        Grid.SetColumn(element,col); Grid.SetRow(element,row);
        grid.Children.Add(element);
    }

    void RenderHourReport() {
        var panel=E<StackPanel>("ReportSections");
        panel.Visibility=lastHours.Count==0 ? Visibility.Collapsed : Visibility.Visible;
        if(lastHours.Count==0) return;
        var hours=new Dictionary<string,Hour>();
        foreach(var row in lastHours) {
            var h=new Hour { Stamp=S(row,"stamp") };
            foreach(var g in HistoryCards(row)) {
                int id=I(g,"i");
                if ((selectedChartGpu>=0 && id!=selectedChartGpu) || hiddenGpus.Contains(id)) continue;
                h.Total+=F(g,"total"); h.Count+=F(g,"n"); h.Idle+=F(g,"idle");
                h.Peak=Math.Max(h.Peak,F(g,"peak")); h.Memory=Math.Max(h.Memory,F(g,"mem"));
            }
            if(h.Count>0) hours[h.Stamp]=h;
        }
        var grid=E<Grid>("HeatGrid");
        grid.Children.Clear(); grid.RowDefinitions.Clear(); grid.ColumnDefinitions.Clear();
        int days=rangeSeconds>604800?30:7;
        T("HeatPeriod").Text="近 "+days+" 天   ·   每格为一小时平均值";
        grid.ColumnDefinitions.Add(new ColumnDefinition {Width=new GridLength(55)});
        grid.RowDefinitions.Add(new RowDefinition {Height=new GridLength(21)});
        for(int hour=0;hour<24;hour++) {
            grid.ColumnDefinitions.Add(new ColumnDefinition());
            var text=Label(hour.ToString("00"),11,"Muted");
            text.HorizontalAlignment=HorizontalAlignment.Center;
            Cell(grid,text,hour+1,0);
        }
        string hint="移动鼠标查看每小时的平均算力、峰值、空闲占比和显存。";
        T("HeatDetail").Text=hint;
        var now=DateTime.Now;
        for(int day=1;day<=days;day++) {
            var date=now.Date.AddDays(day-days);
            grid.RowDefinitions.Add(new RowDefinition {Height=new GridLength(days==7 ? 22 : 17)});
            Cell(grid,Label(date.ToString("MM-dd"),11,day==days?"Link":"Muted",day==days),0,day);
            for(int hour=0;hour<24;hour++) {
                string stamp=date.ToString("yyyy-MM-dd")+" "+hour.ToString("00");
                Hour h;
                bool ok=hours.TryGetValue(stamp,out h);
                string description=ok ? h.Description() : stamp+" 时    无采样";
                var block=new Border { Margin=new Thickness(1.5), CornerRadius=new CornerRadius(3),
                    Background=ok?HeatColor(h.Average):Appearance.Paint("Line"), BorderThickness=new Thickness(1) };
                block.MouseEnter+=(s,e)=>{ block.BorderBrush=Appearance.Paint("Ink"); T("HeatDetail").Text=description; };
                block.MouseLeave+=(s,e)=>{ block.BorderBrush=null; T("HeatDetail").Text=hint; };
                Cell(grid,block,hour+1,day);
            }
        }
        var list=E<StackPanel>("HourRows");
        list.Children.Clear();
        for(int i=-1;i<24;i++) {
            var when=now.AddHours(-i);
            Hour h=null;
            if(i>=0 && !hours.TryGetValue(when.ToString("yyyy-MM-dd HH"),out h)) continue;
            var line=new Grid { Height=i<0?26:31 };
            foreach(double weight in new double[]{1.5,0.8,2.5,0.8,0.8,1.3,0.9})
                line.ColumnDefinitions.Add(new ColumnDefinition {Width=new GridLength(weight,GridUnitType.Star)});
            string[] labels=i<0 ? new[]{"时段","平均","平均算力","峰值","空闲","单卡显存峰值","卡样本"} :
                new[]{when.ToString("MM-dd  HH:00"),h.Average.ToString("0.#")+"%","",h.Peak+"%",
                    (h.Idle*100/h.Count).ToString("0.#")+"%", FormatGiB(h.Memory)+" GiB",h.Count.ToString()};
            for(int j=0;j<labels.Length;j++) {
                if(j==2 && i>=0) {
                    var meter=Meter(h.Average,HeatColor(Math.Max(28,h.Average)),7);
                    meter.Margin=new Thickness(0,0,24,0);
                    Cell(line,meter,2,0);
                } else Cell(line,Label(labels[j],11.5,i<0?"Muted":"Body",j==1 && i>=0),j,0);
            }
            list.Children.Add(line);
        }
        if(list.Children.Count==1) list.Children.Add(Label("最近 24 小时内没有采样。",12,"Muted"));
    }

    void ResetReadout() {
        var uOv = E<Canvas>("UtilOverlay");
        var mOv = E<Canvas>("MemOverlay");
        if (uOv != null) uOv.Children.Clear();
        if (mOv != null) mOv.Children.Clear();
        T("PeriodStats").Text = lastHistory.Sum(p => I(p, "n", 1)).ToString("N0") + " 次采样";
        if (trend.Count == 0) { T("TrendReadout").Text = ""; return; }
        string stamp = Desk.When(trend[0].Start, "MM-dd HH:mm") + " – " + Desk.When(trend.Last().Time, "MM-dd HH:mm");
        int breaks = trend.Count(p => p.Gap);
        T("TrendReadout").Text = stamp + (breaks == 0 ? "" : " · " + breaks + " 段缺采") +
            (trend.Any(p => p.Start != p.Time) ? " · 窗口峰值" : " · 逐点显示");
    }

    static FrameworkElement TipDivider() {
        return new Border { Height = 1, Background = Appearance.Paint("Line"), Margin = new Thickness(0, 5, 0, 5), Opacity = 0.75 };
    }

    void ShowTrendAt(Point mouse, bool fromMem) {
        var utilOv = E<Canvas>("UtilOverlay");
        var memOv = E<Canvas>("MemOverlay");
        utilOv.Children.Clear();
        memOv.Children.Clear();
        double hitBottom = fromMem ? MemBottom : UtilBottom;
        if (trend.Count == 0 || mouse.X < PlotLeft - 5 || mouse.X > plotRight + 5 ||
            mouse.Y < PlotTop - 6 || mouse.Y > hitBottom + 6) { ResetReadout(); return; }

        Panel.SetZIndex(E<Border>("UtilCard"), fromMem ? 1 : 2);
        Panel.SetZIndex(E<Border>("MemCard"), fromMem ? 2 : 1);

        int right = trend.FindIndex(p => p.X >= mouse.X);
        if (right < 0) right = trend.Count - 1;
        var b = trend[right]; var a = trend[Math.Max(0, right - 1)];
        var hit = mouse.X - a.X < b.X - mouse.X ? a : b;
        bool gap = a != b && b.Gap && Math.Abs(hit.X - mouse.X) > 5;
        double x = gap ? mouse.X : hit.X;

        var guideBrush = Appearance.Paint("Muted");
        foreach (double at in gap ? new[] { a.X, b.X } : new[] { x }) {
            utilOv.Children.Add(new Line { X1 = at, X2 = at, Y1 = PlotTop, Y2 = UtilBottom, Stroke = guideBrush, Opacity = fromMem ? 0.45 : 0.85, StrokeThickness = 1, StrokeDashArray = new DoubleCollection { 4, 4 } });
            memOv.Children.Add(new Line { X1 = at, X2 = at, Y1 = PlotTop, Y2 = MemBottom, Stroke = guideBrush, Opacity = fromMem ? 0.85 : 0.45, StrokeThickness = 1, StrokeDashArray = new DoubleCollection { 4, 4 } });
        }

        var body = new StackPanel();
        double from = gap ? a.Time : hit.Start, to = gap ? b.Start : hit.Time;
        string stamp = Desk.When(from, "MM-dd HH:mm:ss");
        if (from != to) stamp += " – " + Desk.When(to, Desk.When(from, "yyyyMMdd") == Desk.When(to, "yyyyMMdd") ? "HH:mm:ss" : "MM-dd HH:mm:ss");
        body.Children.Add(Label(stamp, 11.5, "Muted", true));

        bool grouped = hit.Start != hit.Time;
        if (gap) {
            bool groupedSides = a.Time != a.Start || b.Time != b.Start;
            var sub = Label("无采样 · " + Duration(to - from) + " · " + (groupedSides ? "相邻窗口峰值" : "中断前 → 恢复后"), 11, "Muted");
            sub.Margin = new Thickness(0, 2, 0, 0);
            body.Children.Add(sub);
            body.Children.Add(TipDivider());
            var tbl = new Grid();
            for (int c = 0; c < 2; c++) tbl.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            int rIdx = 0;
            foreach (var pair in chartColors.Take(8)) {
                D before, after;
                if (!a.Cards.TryGetValue(pair.Key, out before) || !b.Cards.TryGetValue(pair.Key, out after)) continue;
                tbl.RowDefinitions.Add(new RowDefinition { Height = new GridLength(22) });
                var tag = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
                tag.Children.Add(new Border { Width = 8, Height = 8, CornerRadius = new CornerRadius(2), Background = pair.Value, Margin = new Thickness(0, 0, 6, 0) });
                tag.Children.Add(Label(CardName(pair.Key), 12, "Ink", true));
                Cell(tbl, tag, 0, rIdx);
                string delta = fromMem && F(before, "mt") > 0 && F(after, "mt") > 0
                    ? FormatGiB(F(before, "m")) + " GiB → " + FormatGiB(F(after, "m")) + " GiB"
                    : F(before, "u").ToString("0.#") + "% → " + F(after, "u").ToString("0.#") + "%";
                var val = Label(delta, 12, "Body", false);
                val.Margin = new Thickness(14, 0, 0, 0);
                val.HorizontalAlignment = HorizontalAlignment.Right;
                Cell(tbl, val, 1, rIdx);
                rIdx++;
            }
            if (rIdx > 0) body.Children.Add(tbl);
        } else {
            if (grouped) {
                var sub = Label("窗口峰值 · 30 分钟滚动均值", 10.5, "Muted");
                sub.Margin = new Thickness(0, 1, 0, 0);
                body.Children.Add(sub);
            }
            var entries = new List<KeyValuePair<int, D>>();
            bool showSpikes = ShowSpikeLines();
            foreach (var pair in chartColors) {
                D g;
                if (!hit.Cards.TryGetValue(pair.Key, out g)) continue;
                double util = F(g, "u"), avg = F(g, "avg", util);
                DrawDot(utilOv, x, PlotY(avg, false), pair.Value);
                if (showSpikes && Math.Abs(util - avg) >= 2) DrawDot(utilOv, x, PlotY(util, false), pair.Value);
                if (F(g, "mt") > 0) DrawDot(memOv, x, PlotY(MemPlotRatio(g), true), pair.Value);
                entries.Add(new KeyValuePair<int, D>(pair.Key, g));
            }
            if (entries.Count == 0) {
                body.Children.Add(TipDivider());
                body.Children.Add(Label("此处无采样记录", 11.5, "Muted"));
            } else {
                body.Children.Add(TipDivider());
                var tbl = new Grid();
                for (int c = 0; c < 4; c++) tbl.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
                int rIdx = 0;
                foreach (var kv in entries.Take(8)) {
                    int id = kv.Key;
                    D g = kv.Value;
                    Brush color = chartColors[id];
                    double util = F(g, "u"), avg = F(g, "avg", util);
                    bool hasMem = F(g, "mt") > 0;

                    tbl.RowDefinitions.Add(new RowDefinition { Height = new GridLength(22) });
                    var namePanel = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
                    namePanel.Children.Add(new Border { Width = 8, Height = 8, CornerRadius = new CornerRadius(2), Background = color, Margin = new Thickness(0, 0, 6, 0) });
                    namePanel.Children.Add(Label(CardName(id), 12, "Ink", true));
                    Cell(tbl, namePanel, 0, rIdx);

                    string primaryVal = fromMem ? (hasMem ? FormatGiB(F(g, "m")) + " GiB" : "—") : (util.ToString("0.#") + "%");
                    string primaryTag = fromMem ? (hasMem ? MemPercent(g).ToString("0.#") + "%" : "") : (grouped ? "峰值" : "算力");
                    string secondary = fromMem
                        ? ("算力 " + util.ToString("0.#") + "% · 均值 " + avg.ToString("0.#") + "%")
                        : ("均值 " + avg.ToString("0.#") + "%" + (hasMem ? " · " + FormatGiB(F(g, "m")) + " GiB" : ""));

                    var pVal = Label(primaryVal, 12.5, "Ink", true);
                    pVal.Margin = new Thickness(12, 0, 0, 0);
                    pVal.HorizontalAlignment = HorizontalAlignment.Right;
                    Cell(tbl, pVal, 1, rIdx);

                    var pTag = Label(primaryTag, 10.5, "Muted");
                    pTag.Margin = new Thickness(4, 1, 0, 0);
                    Cell(tbl, pTag, 2, rIdx);

                    var sec = Label(secondary, 11.5, "Muted");
                    sec.Margin = new Thickness(14, 0, 0, 0);
                    sec.HorizontalAlignment = HorizontalAlignment.Right;
                    Cell(tbl, sec, 3, rIdx);
                    rIdx++;
                }
                body.Children.Add(tbl);
                if (entries.Count == 1 && entries[0].Value.ContainsKey("peak_t")) {
                    body.Children.Add(TipDivider());
                    body.Children.Add(Label("算力峰值 " + Desk.When(F(entries[0].Value, "peak_t"), "HH:mm:ss") + " · 显存峰值 " + Desk.When(F(entries[0].Value, "mem_t"), "HH:mm:ss"), 10.5, "Muted"));
                }
                if (entries.Count > 8) {
                    var more = Label("还有 " + (entries.Count - 8) + " 张卡，可按卡筛选", 10.5, "Muted");
                    more.Margin = new Thickness(0, 4, 0, 0);
                    body.Children.Add(more);
                }
            }
        }

        Color tipBgColor = Appearance.Dark ? Color.FromArgb(246, 21, 27, 38) : Color.FromArgb(252, 255, 255, 255);
        Color tipBorderColor = Appearance.Dark ? Color.FromRgb(56, 70, 92) : Color.FromRgb(203, 213, 225);
        var tip = new Grid();
        tip.Children.Add(new Border {
            Background = new SolidColorBrush(tipBgColor),
            BorderBrush = new SolidColorBrush(tipBorderColor),
            BorderThickness = new Thickness(1),
            CornerRadius = new CornerRadius(9),
            Effect = new DropShadowEffect {
                Color = Colors.Black,
                BlurRadius = 18,
                ShadowDepth = 4,
                Direction = 270,
                Opacity = Appearance.Dark ? 0.50 : 0.15
            }
        });
        tip.Children.Add(new Border {
            Padding = new Thickness(13, 9, 13, 9),
            Child = body
        });
        tip.Measure(new Size(double.PositiveInfinity, double.PositiveInfinity));
        double tw = tip.DesiredSize.Width, th = tip.DesiredSize.Height;
        double left = x + 16 + tw <= plotRight + 8 ? x + 16 : x - 16 - tw;
        if (gap && b.X + 16 + tw <= plotRight + 8) left = b.X + 16;
        else if (gap && a.X - 16 >= tw) left = a.X - 16 - tw;
        double canvasH = fromMem ? 168 : 204;
        double top = Math.Max(2, Math.Min(canvasH - th - 2, mouse.Y - th / 2));
        if (th > canvasH - 4) top = 2;
        Canvas.SetLeft(tip, Math.Max(PlotLeft + 4, left));
        Canvas.SetTop(tip, top);
        (fromMem ? memOv : utilOv).Children.Add(tip);
    }

    static void DrawDot(Canvas cv, double x, double y, Brush fill) {
        var dot = new Ellipse { Width=7, Height=7, Fill=fill, Stroke=Appearance.Paint("Surface"), StrokeThickness=1.5 };
        Canvas.SetLeft(dot,x-3.5); Canvas.SetTop(dot,y-3.5);
        cv.Children.Add(dot);
    }

    static void AddLabel(Canvas cv, string text, double x, double top, Brush fg, double fontSize, double align=0) {
        var tb = new TextBlock { Text=text, FontSize=fontSize, Foreground=fg };
        tb.Measure(new Size(double.PositiveInfinity,double.PositiveInfinity));
        Canvas.SetLeft(tb,Math.Max(0,x-align*tb.DesiredSize.Width)); Canvas.SetTop(tb,top);
        cv.Children.Add(tb);
    }

    void RenderProcesses() {
        var list = E<StackPanel>("ProcsList");
        list.Children.Clear();
        T("ProcsSummary").Text = lastProcs.Count > 0 ? (lastProcs.Count + " 个活跃进程") : "当前全部空闲";
        if (lastProcs.Count == 0) {
            list.Children.Add(new TextBlock {
                Text = "当前无活跃显存进程，显卡处于空闲状态。",
                Foreground = Appearance.Paint("Muted"),
                FontSize = 12.5,
                Margin = new Thickness(0, 2, 0, 2)
            });
            return;
        }
        for (int i = 0; i < lastProcs.Count; i++) {
            var p = lastProcs[i];
            var row = new Border {
                BorderBrush = Appearance.Paint("Line"),
                BorderThickness = new Thickness(0, i == 0 ? 0 : 1, 0, 0),
                Padding = new Thickness(0, 7, 0, 7)
            };
            var dock = new DockPanel();
            var memTxt = new TextBlock {
                Text = FormatGiB(F(p, "mem")) + " GiB",
                FontFamily = new FontFamily("Consolas"),
                FontWeight = FontWeights.SemiBold,
                FontSize = 12.5,
                MinWidth = 74,
                TextAlignment = TextAlignment.Right,
                Foreground = Appearance.Paint("Ink"),
                VerticalAlignment = VerticalAlignment.Center
            };
            DockPanel.SetDock(memTxt, Dock.Right);
            dock.Children.Add(memTxt);

            double startTs = F(p, "start_time");
            int elapsed = I(p, "elapsed");
            if (startTs > 0 || elapsed > 0) {
                string timeLabel = startTs > 0
                    ? (Desk.When(startTs, "MM-dd HH:mm") + " 启动 · 已运行 " + FormatElapsed(elapsed))
                    : ("已运行 " + FormatElapsed(elapsed));
                var timeTxt = new TextBlock {
                    Text = timeLabel,
                    FontSize = 11.5,
                    Foreground = Appearance.Paint("Muted"),
                    VerticalAlignment = VerticalAlignment.Center,
                    Margin = new Thickness(12, 0, 14, 0),
                    ToolTip = startTs > 0
                        ? ("启动时间：" + Desk.When(startTs, "yyyy-MM-dd HH:mm:ss") + "\n已持续运行：" + Duration(elapsed))
                        : ("已持续运行：" + Duration(elapsed))
                };
                DockPanel.SetDock(timeTxt, Dock.Right);
                dock.Children.Add(timeTxt);
            }

            var left = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
            var gTag = new Border {
                Background = Appearance.Paint("Soft"),
                CornerRadius = new CornerRadius(5),
                Padding = new Thickness(7, 2, 7, 2),
                Margin = new Thickness(0, 0, 10, 0)
            };
            gTag.Child = new TextBlock { Text = "GPU " + I(p, "gpu"), FontSize = 11.5, FontWeight = FontWeights.SemiBold, Foreground = Appearance.Paint("Link") };
            left.Children.Add(gTag);
            left.Children.Add(new TextBlock { Text = S(p, "user"), Width = 86, FontWeight = FontWeights.SemiBold, FontSize = 12.5, Foreground = Appearance.Paint("Ink"), VerticalAlignment = VerticalAlignment.Center, TextTrimming = TextTrimming.CharacterEllipsis });
            left.Children.Add(new TextBlock { Text = S(p, "name") + "  (PID " + S(p, "pid") + ")", FontFamily = new FontFamily("Consolas"), FontSize = 12, Foreground = Appearance.Paint("Body"), VerticalAlignment = VerticalAlignment.Center, TextTrimming = TextTrimming.CharacterEllipsis });
            dock.Children.Add(left);

            row.Child = dock;
            list.Children.Add(row);
        }
    }

    void RenderSpaces() {
        var card = E<Border>("SpacesCard");
        var list = E<StackPanel>("SpacesList");
        list.Children.Clear();
        if (lastSpaces.Count == 0) {
            card.Visibility = Visibility.Collapsed;
            return;
        }
        card.Visibility = Visibility.Visible;
        foreach (var sp in lastSpaces) {
            string mount = S(sp, "mount");
            double avail = F(sp, "avail_gib"), total = F(sp, "total_gib");
            int pct = I(sp, "used_pct");
            var row = BuildProgressRow(mount, "可用 " + avail.ToString("0.0") + " GiB / 总计 " + total.ToString("0.0") + " GiB  (已用 " + pct + "%)", pct, BarBrushForPct(pct));
            row.Margin = new Thickness(0, 4, 0, 6);
            list.Children.Add(row);
        }
    }

    void Start() {
        proc = new Process();
        proc.StartInfo = AppPaths.CreatePythonProcessInfo(System.IO.Path.Combine(root, "app", "monitor_console.py"), root);
        proc.OutputDataReceived += (s, e) => {
            if (!closing) w.Dispatcher.BeginInvoke(new Action(() => {
                if (s != proc) return;
                try { Response(e.Data); }
                catch (Exception ex) { waiting = false; UpdateButtons(); T("Meta").Text = ex.Message; }
            }));
        };
        proc.Start();
        proc.BeginOutputReadLine();
    }

    public void RefreshTheme() {
        UpdateSourceBadge();
        if (lastLive.Count > 0) {
            RenderGpuCards();
            RenderProcesses();
            RenderSpaces();
        }
        if (lastHistory.Count > 0 || lastLive.Count > 0) RenderTrendChart();
    }

    public void Stop() {
        closing = true;
        if (autoTimer != null) autoTimer.Stop();
        if (proc != null) {
            try { if (!proc.HasExited) proc.StandardInput.Close(); } catch { }
            try { if (!proc.HasExited && !proc.WaitForExit(350)) proc.Kill(); } catch { }
        }
    }
}
