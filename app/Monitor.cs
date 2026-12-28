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
using System.Windows.Shapes;
using System.Windows.Threading;
using System.Web.Script.Serialization;
using D = System.Collections.Generic.Dictionary<string, object>;

public class MonitorDesk {
    static string root = AppPaths.AppDir;
    static string Read(string n) { using (var s = new StreamReader(Assembly.GetExecutingAssembly().GetManifestResourceStream(n))) return s.ReadToEnd(); }
    readonly Window w;
    public readonly UserControl View;
    WebViewHost web;
    Process proc;
    DispatcherTimer autoTimer;
    bool closing, waiting, active, loadedOnce, webFailed, buildingTargets, buildingGpuFilter, showingExternal;
    string webError = "";
    string currentKey = ""; // "host:<id>" or "link:<alias>"
    string cachedReport = "";
    int reqSeq;

    List<HostConfig> hosts = new List<HostConfig>();
    List<BorrowerLinkItem> borrowerLinks = new List<BorrowerLinkItem>();
    List<D> lastLive = new List<D>();
    List<D> lastProcs = new List<D>();
    List<D> lastSpaces = new List<D>();
    List<D> lastHistory = new List<D>();
    double lastLiveTs;
    int selectedChartGpu = -1; // -1 = average across all GPUs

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
        E<ComboBox>("ChartRange").SelectionChanged += (s, e) => {
            if (active && !string.IsNullOrEmpty(currentKey) && !showingExternal) RequestHistoryOnly();
        };
        E<ComboBox>("ChartGpuFilter").SelectionChanged += (s, e) => {
            if (buildingGpuFilter) return;
            var item = E<ComboBox>("ChartGpuFilter").SelectedItem as ComboBoxItem;
            int idx;
            selectedChartGpu = (item != null && int.TryParse(Convert.ToString(item.Tag), out idx)) ? idx : -1;
            RenderTrendChart();
        };
        E<Canvas>("TrendCanvas").SizeChanged += (s, e) => RenderTrendChart();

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
        var cb = E<ComboBox>("ChartRange");
        var item = cb == null ? null : cb.SelectedItem as ComboBoxItem;
        int sec;
        return (item != null && int.TryParse(Convert.ToString(item.Tag), out sec)) ? sec : 3600;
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

        if (allKeys.Count == 0) {
            showingExternal = false;
            cachedReport = "";
            lastLive.Clear(); lastProcs.Clear(); lastSpaces.Clear(); lastHistory.Clear();
            ApplyViewMode();
            ShowEmptyState("尚未配置 GPU 主机或连卡",
                "• 机主：切换到「主机管理」扫描并添加 SSH 服务器，即可实时监控整机显卡与进程。\n• 借用人：在「我要连卡」粘贴导入连接码后，这里会自动展示你分到的显卡实时占用与目录空间。");
            T("Meta").Text = "等待添加主机或导入连卡后开始监控。";
            E<FrameworkElement>("SourceBadge").Visibility = Visibility.Collapsed;
        } else if (prev != currentKey) {
            showingExternal = false;
            cachedReport = "";
            selectedChartGpu = -1;
            lastLive.Clear(); lastProcs.Clear(); lastSpaces.Clear(); lastHistory.Clear();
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
        selectedChartGpu = -1;
        lastLive.Clear(); lastProcs.Clear(); lastSpaces.Clear(); lastHistory.Clear();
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
                EnsureWebView();
                if (web != null) { web.NavigateFile(cachedReport); HideOverlay(); }
            } else {
                FetchExternal(false);
            }
        }
    }

    void ApplyViewMode() {
        E<FrameworkElement>("LiveDashboard").Visibility = showingExternal ? Visibility.Collapsed : Visibility.Visible;
        E<FrameworkElement>("ExternalReportView").Visibility = showingExternal ? Visibility.Visible : Visibility.Collapsed;
        if (web != null) {
            bool showWeb = showingExternal && active && w.IsVisible && E<FrameworkElement>("Overlay").Visibility != Visibility.Visible;
            web.SetVisible(showWeb);
        }
        B("ToggleExternalBtn").Content = showingExternal ? "← 返回实时监控" : "历史 report.html";
    }

    void EnsureWebView() {
        if (web != null || webFailed) return;
        web = new WebViewHost();
        web.Failed += msg => w.Dispatcher.BeginInvoke(new Action(() => {
            webFailed = true;
            webError = msg;
            if (web != null) { web.SetVisible(false); web.CloseNow(); web = null; }
            E<ContentControl>("BrowserSlot").Content = null;
            ShowOverlay("内嵌浏览器不可用", msg);
        }));
        E<ContentControl>("BrowserSlot").Content = web;
    }

    public void Activate(bool show) {
        active = show;
        if (show) {
            ApplyViewMode();
            ResetAutoTimer();
            if (!string.IsNullOrEmpty(currentKey) && !loadedOnce && !waiting) {
                loadedOnce = true;
                FetchLive(false);
            }
        } else {
            if (autoTimer != null) autoTimer.Stop();
            if (web != null) web.SetVisible(false);
        }
    }

    public void SetVisible(bool show) {
        if (web != null) {
            web.SetVisible(show && active && showingExternal && E<FrameworkElement>("Overlay").Visibility != Visibility.Visible);
        }
    }

    public void NotifyMoved() {
        if (web != null && active && showingExternal) web.NotifyMoved();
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
        B("ToggleExternalBtn").Visibility = hasReportDir ? Visibility.Visible : Visibility.Collapsed;
        B("ToggleExternalBtn").IsEnabled = !waiting && hasReportDir;
        E<ComboBox>("AutoInterval").Visibility = showingExternal ? Visibility.Collapsed : Visibility.Visible;
        B("Regen").IsEnabled = !waiting && hasReportDir;
        E<ComboBox>("Days").IsEnabled = !waiting && hasReportDir;
        B("OpenBrowser").IsEnabled = !string.IsNullOrEmpty(cachedReport) && File.Exists(cachedReport);
    }

    void ShowEmptyState(string title, string body) {
        T("EmptyStateTitle").Text = title;
        T("EmptyStateBody").Text = body;
        E<FrameworkElement>("EmptyStateCard").Visibility = Visibility.Visible;
        E<FrameworkElement>("LiveContent").Visibility = Visibility.Collapsed;
    }

    void ShowLiveContent() {
        E<FrameworkElement>("EmptyStateCard").Visibility = Visibility.Collapsed;
        E<FrameworkElement>("LiveContent").Visibility = Visibility.Visible;
    }

    void ShowOverlay(string title, string body) {
        T("OverlayTitle").Text = title;
        T("OverlayBody").Text = body;
        E<FrameworkElement>("Overlay").Visibility = Visibility.Visible;
        if (web != null) web.SetVisible(false);
    }

    void HideOverlay() {
        E<FrameworkElement>("Overlay").Visibility = Visibility.Collapsed;
        if (web != null && active && showingExternal && w.IsVisible) web.SetVisible(true);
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
            SendCmd(new { op = "fetch_live", source_kind = kind, target = id, window_sec = ChartWindowSeconds(), seq = seq });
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

    static string FormatGiB(double mib) { return (mib / 1024.0).ToString("0.1"); }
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
        waiting = false;
        string kind = S(m, "kind");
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
        if (kind == "history") {
            lastHistory = m.ContainsKey("history") && m["history"] is object[]
                ? ((object[])m["history"]).OfType<D>().ToList() : new List<D>();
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
        lastLive = m.ContainsKey("live") && m["live"] is object[] ? ((object[])m["live"]).OfType<D>().ToList() : new List<D>();
        lastProcs = m.ContainsKey("procs") && m["procs"] is object[] ? ((object[])m["procs"]).OfType<D>().ToList() : new List<D>();
        lastSpaces = m.ContainsKey("spaces") && m["spaces"] is object[] ? ((object[])m["spaces"]).OfType<D>().ToList() : new List<D>();
        lastHistory = m.ContainsKey("history") && m["history"] is object[] ? ((object[])m["history"]).OfType<D>().ToList() : new List<D>();
        lastLiveTs = F(m, "live_time");

        if (lastLive.Count == 0) {
            ShowEmptyState("未检测到可用显卡", "远端 nvidia-smi 未返回显卡设备，请确认驱动与授权显卡配置。");
            return;
        }

        ShowLiveContent();
        int autoSec = AutoIntervalSeconds();
        string autoTxt = autoSec > 0 ? ("自动每 " + autoSec + " 秒刷新") : "手动刷新";
        T("Meta").Text = "最近采样 " + Desk.When(lastLiveTs, "HH:mm:ss") + "   ·   " + autoTxt + "   ·   本地历史 " + lastHistory.Count + " 点";

        RenderKpis();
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
            if (!webFailed) {
                EnsureWebView();
                if (web != null) { web.NavigateFile(file); HideOverlay(); }
            } else {
                ShowOverlay("已拉取 report.html（请点右上角浏览器打开）", webError);
            }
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

    void RenderKpis() {
        int n = lastLive.Count;
        int busyCount = 0, utilSum = 0, maxTemp = 0, totalPower = 0;
        double memUsed = 0, memTotal = 0;
        foreach (var g in lastLive) {
            int u = I(g, "util");
            double mu = F(g, "mem_used"), mt = F(g, "mem_total");
            int tp = I(g, "temp"), pw = I(g, "power");
            var usersObj = g.ContainsKey("users") && g["users"] is object[] ? (object[])g["users"] : new object[0];
            if (usersObj.Length > 0 || mu > 500 || u >= 10) busyCount++;
            utilSum += u;
            memUsed += mu;
            memTotal += mt;
            if (tp > maxTemp) maxTemp = tp;
            totalPower += pw;
        }
        int avgUtil = n > 0 ? (int)Math.Round((double)utilSum / n) : 0;
        int memPct = memTotal > 0 ? (int)Math.Round(memUsed / memTotal * 100.0) : 0;

        T("KpiCount").Text = n + " 张";
        T("KpiBusy").Text = busyCount + " 忙碌  ·  " + (n - busyCount) + " 空闲";
        T("KpiUtil").Text = avgUtil + "%";
        T("KpiUtil").Foreground = Appearance.Paint(avgUtil >= 80 ? "Warning" : avgUtil >= 15 ? "Primary" : "Good");
        T("KpiMem").Text = FormatGiB(memUsed) + " / " + FormatGiB(memTotal) + " G";
        T("KpiMemPct").Text = "总显存占比 " + memPct + "%";
        T("KpiTemp").Text = maxTemp + "°C";
        T("KpiTemp").Foreground = Appearance.Paint(maxTemp >= 80 ? "Danger" : maxTemp >= 68 ? "Warning" : "Ink");
        T("KpiPower").Text = totalPower > 0 ? ("总功耗 " + totalPower + " W") : "实时温度峰值";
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
        var host = E<Grid>("GpuCardsHost");
        host.Children.Clear();
        int cols = lastLive.Count <= 1 ? 1 : 2;
        var ug = new UniformGrid { Columns = cols };
        for (int i = 0; i < lastLive.Count; i++) {
            var g = lastLive[i];
            int idx = I(g, "index");
            string gname = S(g, "name");
            int util = I(g, "util");
            double mu = F(g, "mem_used"), mt = F(g, "mem_total");
            int memPct = mt > 0 ? (int)Math.Round(mu / mt * 100.0) : 0;
            int temp = I(g, "temp"), pw = I(g, "power"), pl = I(g, "power_limit");
            var usersObj = g.ContainsKey("users") && g["users"] is object[] ? (object[])g["users"] : new object[0];
            bool high = util >= 80 || memPct >= 85;
            bool busy = usersObj.Length > 0 || mu > 500 || util >= 10;

            string who = usersObj.Length == 0
                ? (busy ? "显存占用中" : "当前空闲")
                : string.Join(" · ", usersObj.OfType<D>().Select(u => S(u, "user") + " " + FormatGiB(F(u, "mem")) + "G"));
            var gi = new GpuInfo { Index = idx, Name = gname, MemMib = (int)mt };

            bool isRight = cols == 2 && (i % 2 == 1);
            var card = new Border {
                Background = Appearance.Paint("Inset"),
                BorderBrush = Appearance.Paint(high ? "DangerEdge" : "Edge"),
                BorderThickness = new Thickness(1),
                CornerRadius = new CornerRadius(12),
                Padding = new Thickness(15, 12, 15, 12),
                Margin = new Thickness(isRight ? 5 : 0, 0, (!isRight && cols == 2) ? 5 : 0, 10)
            };
            var sp = new StackPanel();

            var top = new DockPanel();
            var pill = new Border {
                Background = Appearance.Paint(high ? "DangerEdge" : busy ? "WarningBg" : "GoodBg"),
                CornerRadius = new CornerRadius(6),
                Padding = new Thickness(8, 2, 8, 2),
                VerticalAlignment = VerticalAlignment.Center
            };
            pill.Child = new TextBlock {
                Text = high ? "高负载" : busy ? "使用中" : "空闲",
                FontSize = 11.5,
                FontWeight = FontWeights.SemiBold,
                Foreground = Appearance.Paint(high ? "Danger" : busy ? "Warning" : "Good")
            };
            DockPanel.SetDock(pill, Dock.Right);
            top.Children.Add(pill);
            top.Children.Add(new TextBlock {
                Text = "GPU " + idx + (string.IsNullOrEmpty(gi.ShortName()) ? "" : "  ·  " + gi.ShortName()),
                FontSize = 14,
                FontWeight = FontWeights.SemiBold,
                Foreground = Appearance.Paint("Ink"),
                VerticalAlignment = VerticalAlignment.Center
            });
            sp.Children.Add(top);

            sp.Children.Add(BuildProgressRow("GPU 算力", util + "%", util, BarBrushForPct(util)));
            sp.Children.Add(BuildProgressRow("显存占用", FormatGiB(mu) + " / " + FormatGiB(mt) + " GiB  (" + memPct + "%)", memPct, BarBrushForPct(memPct)));

            var foot = new DockPanel { Margin = new Thickness(0, 9, 0, 0) };
            var whoTxt = new TextBlock {
                Text = who,
                FontSize = 11.5,
                Foreground = Appearance.Paint(busy ? "Body" : "Muted"),
                TextTrimming = TextTrimming.CharacterEllipsis,
                ToolTip = who,
                MaxWidth = 220
            };
            DockPanel.SetDock(whoTxt, Dock.Right);
            foot.Children.Add(whoTxt);
            string hw = "温度 " + temp + "°C" + (pw > 0 ? ("   ·   功耗 " + pw + (pl > 0 ? ("/" + pl) : "") + "W") : "");
            foot.Children.Add(new TextBlock { Text = hw, FontSize = 11.5, Foreground = Appearance.Paint("Muted") });
            sp.Children.Add(foot);

            card.Child = sp;
            ug.Children.Add(card);
        }
        host.Children.Add(ug);
    }

    void RebuildGpuFilter() {
        var cb = E<ComboBox>("ChartGpuFilter");
        var indices = lastLive.Select(g => I(g, "index")).OrderBy(x => x).ToList();
        if (selectedChartGpu != -1 && !indices.Contains(selectedChartGpu)) selectedChartGpu = -1;
        buildingGpuFilter = true;
        try {
            cb.Items.Clear();
            cb.Items.Add(new ComboBoxItem { Tag = "-1", Content = indices.Count > 1 ? "全部均线" : ("GPU " + (indices.Count == 1 ? indices[0] : 0)) });
            if (indices.Count > 1) {
                foreach (int idx in indices) {
                    cb.Items.Add(new ComboBoxItem { Tag = idx.ToString(), Content = "GPU " + idx });
                }
            }
            cb.SelectedItem = cb.Items.OfType<ComboBoxItem>().FirstOrDefault(x => Convert.ToString(x.Tag) == selectedChartGpu.ToString())
                              ?? cb.Items[0];
        } finally {
            buildingGpuFilter = false;
        }
    }

    void RenderTrendChart() {
        var cv = E<Canvas>("TrendCanvas");
        var emptyPill = E<Border>("TrendEmptyPill");
        if (cv == null) return;
        cv.Children.Clear();
        double w0 = cv.ActualWidth, h0 = cv.ActualHeight;
        if (w0 < 80 || h0 < 60) {
            w0 = 640; h0 = 174;
        }

        double padL = 36, padR = 12, padT = 10, padB = 22;
        double plotW = Math.Max(40, w0 - padL - padR);
        double plotH = Math.Max(40, h0 - padT - padB);

        Brush gridBrush = Appearance.Paint("Line");
        Brush mutedBrush = Appearance.Paint("Muted");
        Brush primaryBrush = Appearance.Paint("Primary");
        Brush goodBrush = Appearance.Paint("Good");

        // Grid lines + Y labels (0, 25, 50, 75, 100%)
        for (int step = 0; step <= 4; step++) {
            int pct = step * 25;
            double y = padT + plotH * (1.0 - pct / 100.0);
            cv.Children.Add(new Line {
                X1 = padL, X2 = padL + plotW, Y1 = y, Y2 = y,
                Stroke = gridBrush, StrokeThickness = 1,
                StrokeDashArray = step == 0 ? null : new DoubleCollection { 3, 3 }
            });
            var lbl = new TextBlock { Text = pct + "%", FontSize = 10.5, Foreground = mutedBrush };
            Canvas.SetLeft(lbl, 0);
            Canvas.SetTop(lbl, y - 7);
            cv.Children.Add(lbl);
        }

        var pts = new List<Tuple<double, double, double>>(); // (ts, utilPct, memPct)
        foreach (var rec in lastHistory) {
            double ts = F(rec, "t");
            var glist = rec.ContainsKey("gpus") && rec["gpus"] is object[] ? ((object[])rec["gpus"]).OfType<D>().ToList() : new List<D>();
            if (selectedChartGpu >= 0) glist = glist.Where(x => I(x, "i") == selectedChartGpu).ToList();
            if (glist.Count == 0) continue;
            double uAvg = glist.Average(x => F(x, "u"));
            double mUsed = glist.Sum(x => F(x, "m"));
            double mTot = glist.Sum(x => F(x, "mt"));
            double mPct = mTot > 0 ? (mUsed / mTot * 100.0) : 0.0;
            pts.Add(Tuple.Create(ts, Math.Max(0, Math.Min(100, uAvg)), Math.Max(0, Math.Min(100, mPct))));
        }

        if (pts.Count < 2) {
            emptyPill.Visibility = Visibility.Visible;
            T("TrendEmptyText").Text = pts.Count == 1
                ? "已采集 1 个采样点，自动刷新将持续绘制实时趋势曲线…"
                : "暂无本地趋势记录，刷新后将自动开始记录…";
            if (pts.Count == 1) {
                double cx = padL + plotW * 0.5;
                DrawDot(cv, cx, padT + plotH * (1.0 - pts[0].Item2 / 100.0), primaryBrush);
                DrawDot(cv, cx, padT + plotH * (1.0 - pts[0].Item3 / 100.0), goodBrush);
            }
            return;
        }
        emptyPill.Visibility = Visibility.Collapsed;

        double tMin = pts[0].Item1, tMax = pts[pts.Count - 1].Item1;
        double span = Math.Max(1.0, tMax - tMin);

        var utilPoly = new PointCollection();
        var memPoly = new PointCollection();
        var utilFill = new PointCollection { new Point(padL, padT + plotH) };
        var memFill = new PointCollection { new Point(padL, padT + plotH) };

        for (int i = 0; i < pts.Count; i++) {
            double x = padL + ((pts[i].Item1 - tMin) / span) * plotW;
            double yu = padT + plotH * (1.0 - pts[i].Item2 / 100.0);
            double ym = padT + plotH * (1.0 - pts[i].Item3 / 100.0);
            utilPoly.Add(new Point(x, yu));
            memPoly.Add(new Point(x, ym));
            utilFill.Add(new Point(x, yu));
            memFill.Add(new Point(x, ym));
        }
        utilFill.Add(new Point(padL + plotW, padT + plotH));
        memFill.Add(new Point(padL + plotW, padT + plotH));

        var fillU = primaryBrush.Clone(); fillU.Opacity = 0.12;
        var fillM = goodBrush.Clone(); fillM.Opacity = 0.10;
        cv.Children.Add(new Polygon { Points = memFill, Fill = fillM });
        cv.Children.Add(new Polygon { Points = utilFill, Fill = fillU });
        cv.Children.Add(new Polyline { Points = memPoly, Stroke = goodBrush, StrokeThickness = 2, StrokeLineJoin = PenLineJoin.Round });
        cv.Children.Add(new Polyline { Points = utilPoly, Stroke = primaryBrush, StrokeThickness = 2.2, StrokeLineJoin = PenLineJoin.Round });

        DrawDot(cv, memPoly[memPoly.Count - 1].X, memPoly[memPoly.Count - 1].Y, goodBrush);
        DrawDot(cv, utilPoly[utilPoly.Count - 1].X, utilPoly[utilPoly.Count - 1].Y, primaryBrush);

        // 3 clean time labels along X axis
        AddTimeLabel(cv, Desk.When(tMin, "HH:mm:ss"), padL, padT + plotH + 4, mutedBrush);
        AddTimeLabel(cv, Desk.When(tMin + span * 0.5, "HH:mm:ss"), padL + plotW * 0.5 - 24, padT + plotH + 4, mutedBrush);
        AddTimeLabel(cv, Desk.When(tMax, "HH:mm:ss"), padL + plotW - 50, padT + plotH + 4, mutedBrush);
    }

    static void DrawDot(Canvas cv, double x, double y, Brush fill) {
        var dot = new Ellipse { Width = 7, Height = 7, Fill = fill, Stroke = Appearance.Paint("Surface"), StrokeThickness = 1.5 };
        Canvas.SetLeft(dot, x - 3.5);
        Canvas.SetTop(dot, y - 3.5);
        cv.Children.Add(dot);
    }

    static void AddTimeLabel(Canvas cv, string text, double left, double top, Brush fg) {
        var tb = new TextBlock { Text = text, FontSize = 10.5, Foreground = fg };
        Canvas.SetLeft(tb, Math.Max(0, left));
        Canvas.SetTop(tb, top);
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
                Foreground = Appearance.Paint("Ink"),
                VerticalAlignment = VerticalAlignment.Center
            };
            DockPanel.SetDock(memTxt, Dock.Right);
            dock.Children.Add(memTxt);

            var left = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
            var gTag = new Border {
                Background = Appearance.Paint("Soft"),
                CornerRadius = new CornerRadius(5),
                Padding = new Thickness(7, 2, 7, 2),
                Margin = new Thickness(0, 0, 10, 0)
            };
            gTag.Child = new TextBlock { Text = "GPU " + I(p, "gpu"), FontSize = 11.5, FontWeight = FontWeights.SemiBold, Foreground = Appearance.Paint("Link") };
            left.Children.Add(gTag);
            left.Children.Add(new TextBlock { Text = S(p, "user"), Width = 96, FontWeight = FontWeights.SemiBold, FontSize = 12.5, Foreground = Appearance.Paint("Ink"), VerticalAlignment = VerticalAlignment.Center, TextTrimming = TextTrimming.CharacterEllipsis });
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
            var row = BuildProgressRow(mount, "可用 " + avail.ToString("0.1") + " GiB / 总计 " + total.ToString("0.1") + " GiB  (已用 " + pct + "%)", pct, BarBrushForPct(pct));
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
            RenderKpis();
            RenderGpuCards();
            RenderTrendChart();
            RenderProcesses();
            RenderSpaces();
        }
    }

    public void Stop() {
        closing = true;
        if (autoTimer != null) autoTimer.Stop();
        if (web != null) { web.CloseNow(); web = null; }
        if (proc != null && !proc.HasExited) {
            try { proc.StandardInput.Close(); } catch { }
        }
    }
}
