using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Markup;
using D = System.Collections.Generic.Dictionary<string, object>;

public class BorrowerDesk {
    static string Read(string n) { using (var s = new StreamReader(Assembly.GetExecutingAssembly().GetManifestResourceStream(n))) return s.ReadToEnd(); }
    readonly Window w;
    readonly Action<object> send;
    readonly Action<string> setStatus;
    readonly Action openGuide;
    public readonly UserControl View;
    int seq;
    bool loadedOnce, hasVscode, hasCursor, hasWt, suppressAutoPeek;
    string verifiedToken = "";
    string focusedAlias = "";
    List<D> lastLinks = new List<D>();
    Dictionary<string, Border> linkCards = new Dictionary<string, Border>(StringComparer.OrdinalIgnoreCase);

    public string EditorLabel { get { return hasVscode ? "VS Code" : (hasCursor ? "Cursor" : ""); } }

    T E<T>(string n) where T : class { return (T)View.FindName(n); }
    Button B(string n) { return E<Button>(n); }
    TextBlock T(string n) { return E<TextBlock>(n); }
    TextBox Box(string n) { return E<TextBox>(n); }

    public BorrowerDesk(Window owner, Action<object> sendCommand, Action<string> statusCallback, Action onOpenGuide = null) {
        w = owner;
        send = sendCommand;
        setStatus = statusCallback;
        openGuide = onOpenGuide;
        var common = Read("desktop.xaml");
        int a = common.IndexOf("<Window.Resources>"), b = common.IndexOf("</Window.Resources>") + "</Window.Resources>".Length;
        View = (UserControl)XamlReader.Parse(Read("Borrower.xaml").Replace("<!--styles-->",
            common.Substring(a, b - a).Replace("Window.Resources", "UserControl.Resources")));

        B("BRefreshBtn").Click += (s, e) => RefreshStatus();
        B("BOpenGuideBtn").Click += (s, e) => { if (openGuide != null) openGuide(); };
        B("BOpenTsDownload").Click += (s, e) => Process.Start(new ProcessStartInfo("https://tailscale.com/download") { UseShellExecute = true });
        B("BPasteCodeBtn").Click += (s, e) => PasteAndImport();
        B("BParseBtn").Click += (s, e) => PeekCode(Box("BCodeInput").Text);
        B("BImportCodeBtn").Click += (s, e) => ImportCode();
        B("BCloseTestBtn").Click += (s, e) => E<FrameworkElement>("BTestBox").Visibility = Visibility.Collapsed;
        Box("BCodeInput").TextChanged += (s, e) => {
            string txt = Box("BCodeInput").Text;
            E<FrameworkElement>("BCodePlaceholder").Visibility = string.IsNullOrEmpty(txt) ? Visibility.Visible : Visibility.Collapsed;
            if (suppressAutoPeek) return;
            verifiedToken = "";
            E<FrameworkElement>("BCodePreviewCard").Visibility = Visibility.Collapsed;
            if (txt.IndexOf("GPU-KEY-V1:", StringComparison.Ordinal) >= 0 && txt.Length >= 55) {
                PeekCode(txt);
            }
        };
    }

    public void Activate() {
        if (!loadedOnce) {
            loadedOnce = true;
            RefreshStatus();
        }
    }

    public void RefreshStatus() {
        T("BTsText").Text = "检测网络…";
        send(new { op = "borrower_status", seq = ++seq });
    }

    void SetHint(string text, string tone = "Muted") {
        T("BCodeHint").Text = text;
        T("BCodeHint").Foreground = Appearance.Paint(tone);
    }

    void PasteAndImport() {
        string raw;
        if (!SafeClipboard.TryGetText(out raw)) {
            SetHint("剪贴板暂被其他程序占用，请点下方输入框按 Ctrl+V 手动粘贴（将自动解密预览）。", "Warning");
            Box("BCodeInput").Focus();
            return;
        }
        if (string.IsNullOrWhiteSpace(raw)) {
            SetHint("剪贴板为空，请先复制机主发来的加密连接码（GPU-KEY-V1:...）。", "Warning");
            return;
        }
        suppressAutoPeek = true;
        try {
            Box("BCodeInput").Text = raw.Trim();
            E<FrameworkElement>("BCodePlaceholder").Visibility = Visibility.Collapsed;
        } finally {
            suppressAutoPeek = false;
        }
        verifiedToken = "";
        E<FrameworkElement>("BCodePreviewCard").Visibility = Visibility.Collapsed;
        B("BPasteCodeBtn").IsEnabled = false;
        B("BImportCodeBtn").IsEnabled = false;
        SetHint("正在自动解密校验并导入到原生 SSH…", "Link");
        send(new { op = "borrower_import_code", seq = ++seq, code = raw.Trim(), alias = "" });
    }

    void PeekCode(string raw) {
        if (string.IsNullOrWhiteSpace(raw)) {
            SetHint("请先粘贴机主发来的加密连接码。", "Muted");
            return;
        }
        verifiedToken = "";
        E<FrameworkElement>("BCodePreviewCard").Visibility = Visibility.Collapsed;
        SetHint("正在自动解密并验证连接码完整性…", "Link");
        send(new { op = "borrower_peek_code", seq = ++seq, code = raw });
    }

    void ImportCode() {
        if (string.IsNullOrEmpty(verifiedToken)) {
            SetHint("请先粘贴有效的加密连接码。", "Warning");
            return;
        }
        string alias = Box("BCodeAlias").Text.Trim();
        if (string.IsNullOrEmpty(alias)) {
            Appearance.Prompt(w, "请填写别名", "请输入本机 SSH 别名（字母/数字/._-，例如 gpu-4090）。");
            return;
        }
        B("BPasteCodeBtn").IsEnabled = false;
        B("BImportCodeBtn").IsEnabled = false;
        SetHint("正在写入 ~/.ssh/config 与受保护密钥…", "Link");
        send(new { op = "borrower_import_code", seq = ++seq, code = verifiedToken, alias = alias });
    }

    static string S(D d, string k, string def = "") {
        return d != null && d.ContainsKey(k) && d[k] != null ? Convert.ToString(d[k]) : def;
    }

    public void OnStatus(D m) {
        string err = S(m, "error");
        if (!string.IsNullOrEmpty(err)) {
            T("BCodeHint").Text = err;
            return;
        }
        bool tsOk = m.ContainsKey("tailscale_ok") && Convert.ToBoolean(m["tailscale_ok"]);
        hasVscode = m.ContainsKey("has_vscode") && Convert.ToBoolean(m["has_vscode"]);
        hasCursor = m.ContainsKey("has_cursor") && Convert.ToBoolean(m["has_cursor"]);
        hasWt = m.ContainsKey("has_wt") && Convert.ToBoolean(m["has_wt"]);

        var etBadge = E<Border>("BEtBadge");
        bool etReady = false;
        if (m.ContainsKey("easytier") && m["easytier"] is D) {
            var etd = (D)m["easytier"];
            etReady = etd.ContainsKey("ready") && Convert.ToBoolean(etd["ready"]);
        }
        etBadge.Background = Appearance.Paint(etReady ? "GoodBg" : "Soft");
        T("BEtText").Foreground = Appearance.Paint(etReady ? "Good" : "Link");
        T("BEtText").Text = etReady ? "EasyTier 免装通道就绪" : "EasyTier 按需自动下载";

        var tsBadge = E<Border>("BTsBadge");
        if (tsOk) {
            tsBadge.Background = Appearance.Paint("GoodBg");
            T("BTsText").Foreground = Appearance.Paint("Good");
            T("BTsText").Text = "Tailscale 在线 · " + S(m, "tailscale_ip");
            E<FrameworkElement>("BOpenTsDownload").Visibility = Visibility.Collapsed;
        } else {
            tsBadge.Background = Appearance.Paint("NeutralBg");
            T("BTsText").Foreground = Appearance.Paint("Muted");
            T("BTsText").Text = "Tailscale 未连接（EasyTier/局域网免装）";
            E<FrameworkElement>("BOpenTsDownload").Visibility = Visibility.Visible;
        }

        if (m.ContainsKey("links") && m["links"] is object[]) {
            RenderLinks(((object[])m["links"]).OfType<D>().ToList());
        }
    }

    public void OnCodeInfo(D m) {
        string err = S(m, "error");
        if (!string.IsNullOrEmpty(err)) {
            verifiedToken = "";
            E<FrameworkElement>("BCodePreviewCard").Visibility = Visibility.Collapsed;
            SetHint("校验未通过：" + err, "Warning");
            return;
        }
        string tag = S(m, "tag"), short4 = S(m, "short4");
        verifiedToken = S(m, "token");
        string host = S(m, "hostname"), port = S(m, "port"), user = S(m, "user"), sug = S(m, "suggested_alias");
        string nm = S(m, "net_mode", "tailscale");
        bool etLock = m.ContainsKey("et_lock") && Convert.ToBoolean(m["et_lock"]);
        bool hasFb = m.ContainsKey("has_ts_fallback") && Convert.ToBoolean(m["has_ts_fallback"]);
        string net = nm == "easytier"
            ? (hasFb
                ? ("EasyTier 主通道 + Tailscale 自动备用（故障约 6 秒自动切换 · " + (etLock ? "锁单机" : "不限机") + "）")
                : ("EasyTier 免装直通（零账号 · " + (etLock ? "首次连上锁单机" : "不限设备") + "）"))
            : (nm == "lan" ? "局域网直连（免 Tailscale）" : "Tailscale 跨网（事前锁单机）");
        T("BCodeSummary").Text = tag + "  (#" + short4 + ")   ·   " + user + "@" + host + ":" + port;
        T("BCodeMeta").Text = net + "   ·   ChaCha20-Poly1305 已解密   ·   主机指纹已锁定";
        Box("BCodeAlias").Text = sug;
        B("BImportCodeBtn").IsEnabled = true;
        E<FrameworkElement>("BCodePreviewCard").Visibility = Visibility.Visible;
        SetHint("解密校验通过！可直接点「确认导入到原生 SSH」（或修改下方别名）。", "Good");
    }

    public void OnImported(D m) {
        B("BPasteCodeBtn").IsEnabled = true;
        B("BImportCodeBtn").IsEnabled = true;
        string err = S(m, "error");
        if (!string.IsNullOrEmpty(err)) {
            SetHint("导入未成功：" + err, "Warning");
            return;
        }
        string alias = S(m, "alias");
        E<FrameworkElement>("BCodePreviewCard").Visibility = Visibility.Collapsed;
        suppressAutoPeek = true;
        try {
            Box("BCodeInput").Clear();
            E<FrameworkElement>("BCodePlaceholder").Visibility = Visibility.Visible;
        } finally {
            suppressAutoPeek = false;
        }
        verifiedToken = "";
        SetHint("✓ 已导入「" + alias + "」！现在直接点下方「打开终端」或「VS Code」，或运行 ssh " + alias + "。", "Good");
        setStatus("已导入 SSH 连接：" + alias);
        if (m.ContainsKey("links") && m["links"] is object[]) {
            RenderLinks(((object[])m["links"]).OfType<D>().ToList());
        }
    }

    public void OnRemoved(D m) {
        string err = S(m, "error");
        if (!string.IsNullOrEmpty(err)) {
            Appearance.Prompt(w, "移除失败", err);
            return;
        }
        setStatus("已移除 SSH 连接：" + S(m, "alias"));
        if (m.ContainsKey("links") && m["links"] is object[]) {
            RenderLinks(((object[])m["links"]).OfType<D>().ToList());
        }
    }

    public void OnTunnelStopped(D m) {
        string err = S(m, "error");
        if (!string.IsNullOrEmpty(err)) {
            Appearance.Prompt(w, "断开隧道失败", err);
            return;
        }
        setStatus("已停止 EasyTier 隧道：" + S(m, "alias"));
        if (m.ContainsKey("links") && m["links"] is object[]) {
            RenderLinks(((object[])m["links"]).OfType<D>().ToList());
        }
    }

    public void OnTestResult(D m) {
        string alias = S(m, "alias");
        string err = S(m, "error");
        E<FrameworkElement>("BTestBox").Visibility = Visibility.Visible;
        if (!string.IsNullOrEmpty(err)) {
            T("BTestTitle").Text = alias + " · 探测未通过";
            T("BTestTitle").Foreground = Appearance.Paint("Warning");
            T("BTestOutput").Text = err;
            return;
        }
        T("BTestTitle").Text = alias + " · 连接正常";
        T("BTestTitle").Foreground = Appearance.Paint("Good");
        var lines = new List<string>();
        var gpus = m.ContainsKey("gpus") && m["gpus"] is object[] ? ((object[])m["gpus"]).Select(x => Convert.ToString(x)).ToList() : new List<string>();
        lines.Add("可用显卡 (" + gpus.Count + " 张)：");
        foreach (var g in gpus) lines.Add("  · " + g);
        var spaces = m.ContainsKey("spaces") && m["spaces"] is object[] ? ((object[])m["spaces"]).Select(x => Convert.ToString(x)).ToList() : new List<string>();
        if (spaces.Count > 0) {
            lines.Add("");
            lines.Add("可写目录剩余空间 (gpu-space)：");
            foreach (var sp in spaces) lines.Add("  · " + sp);
        }
        if (m.ContainsKey("et_status") && m["et_status"] is D) {
            string etLbl = S((D)m["et_status"], "label");
            if (!string.IsNullOrEmpty(etLbl)) {
                lines.Add("");
                lines.Add("EasyTier 通道状态：" + etLbl);
            }
        }
        T("BTestOutput").Text = string.Join("\n", lines);
        setStatus(alias + " 连接测试通过（" + gpus.Count + " 张卡可用）");
        if (m.ContainsKey("links") && m["links"] is object[]) {
            RenderLinks(((object[])m["links"]).OfType<D>().ToList());
        }
    }

    public void OpenTerminal(string alias) {
        if (!string.IsNullOrWhiteSpace(alias)) LaunchTerminal(alias);
    }

    public void OpenEditor(string alias) {
        if (string.IsNullOrWhiteSpace(alias)) return;
        if (hasVscode) LaunchEditor("code.cmd", alias);
        else if (hasCursor) LaunchEditor("cursor.cmd", alias);
    }

    public void TestLink(string alias) {
        if (string.IsNullOrWhiteSpace(alias)) return;
        E<FrameworkElement>("BTestBox").Visibility = Visibility.Visible;
        T("BTestTitle").Text = alias + " · 正在探测显卡与空间…";
        T("BTestTitle").Foreground = Appearance.Paint("Link");
        T("BTestOutput").Text = "正在连接 ssh " + alias + " …";
        send(new { op = "borrower_test_link", seq = ++seq, alias = alias });
    }

    public void FocusLink(string alias) {
        focusedAlias = alias ?? "";
        ApplyFocusHighlight(true);
    }

    public void RefreshTheme() {
        if (lastLinks != null && lastLinks.Count > 0) {
            RenderLinks(lastLinks);
        }
    }

    void ApplyFocusHighlight(bool scrollIntoView) {
        foreach (var kv in linkCards) {
            bool active = !string.IsNullOrEmpty(focusedAlias) && string.Equals(kv.Key, focusedAlias, StringComparison.OrdinalIgnoreCase);
            kv.Value.Background = Appearance.Paint(active ? "Selected" : "Inset");
            kv.Value.BorderBrush = Appearance.Paint(active ? "SelectedEdge" : "Edge");
            kv.Value.BorderThickness = new Thickness(active ? 1.5 : 1);
            if (active && scrollIntoView) {
                kv.Value.BringIntoView();
            }
        }
    }

    void LaunchTerminal(string alias) {
        if (hasWt) {
            Process.Start(new ProcessStartInfo("wt.exe", "ssh " + alias) { UseShellExecute = true });
        } else {
            Process.Start(new ProcessStartInfo("cmd.exe", "/k ssh " + alias) { UseShellExecute = true });
        }
    }

    void LaunchEditor(string exe, string alias) {
        Process.Start(new ProcessStartInfo(exe, "--remote ssh-remote+" + alias) { UseShellExecute = true });
    }

    void RenderLinks(List<D> links) {
        lastLinks = links ?? new List<D>();
        linkCards.Clear();
        var panel = E<StackPanel>("BLinksList");
        panel.Children.Clear();
        T("BLinksCount").Text = lastLinks.Count + " 个已导入连接";
        E<FrameworkElement>("BNoLinks").Visibility = lastLinks.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        var stdBtn = (Style)w.FindResource(typeof(Button));
        var priBtn = (Style)w.FindResource("primary");
        var flatBtn = (Style)w.FindResource("flat");

        foreach (var item in lastLinks) {
            string alias = S(item, "alias");
            string host = S(item, "hostname"), port = S(item, "port"), user = S(item, "user");
            string nm = S(item, "net_mode", "tailscale");
            bool isEt = nm == "easytier";
            bool isLan = nm == "lan";
            string short4 = S(item, "code_short");
            D etSt = (isEt && item.ContainsKey("et_status") && item["et_status"] is D) ? (D)item["et_status"] : null;
            bool etRunning = etSt != null && etSt.ContainsKey("running") && Convert.ToBoolean(etSt["running"]);
            string etLabel = etSt != null ? S(etSt, "label") : "";
            bool etLock = !item.ContainsKey("et_lock") || Convert.ToBoolean(item["et_lock"]);
            bool hasFb = item.ContainsKey("has_ts_fallback") && Convert.ToBoolean(item["has_ts_fallback"]);

            var card = new Border {
                Background = Appearance.Paint("Inset"),
                BorderBrush = Appearance.Paint("Edge"),
                BorderThickness = new Thickness(1),
                CornerRadius = new CornerRadius(10),
                Padding = new Thickness(14, 11, 14, 11),
                Margin = new Thickness(0, 0, 0, 8),
            };
            var dock = new DockPanel();
            var actions = new WrapPanel { VerticalAlignment = VerticalAlignment.Center, Margin = new Thickness(10, 0, 0, 0) };
            DockPanel.SetDock(actions, Dock.Right);

            var btnTerm = new Button { Content = "打开终端", Style = priBtn, Height = 30, Padding = new Thickness(11, 0, 11, 0), Margin = new Thickness(0, 0, 6, 0) };
            btnTerm.Click += (s, e) => LaunchTerminal(alias);
            actions.Children.Add(btnTerm);

            if (hasVscode) {
                var btnCode = new Button { Content = "VS Code", Style = stdBtn, Height = 30, Padding = new Thickness(10, 0, 10, 0), Margin = new Thickness(0, 0, 6, 0) };
                btnCode.Click += (s, e) => LaunchEditor("code.cmd", alias);
                actions.Children.Add(btnCode);
            } else if (hasCursor) {
                var btnCur = new Button { Content = "Cursor", Style = stdBtn, Height = 30, Padding = new Thickness(10, 0, 10, 0), Margin = new Thickness(0, 0, 6, 0) };
                btnCur.Click += (s, e) => LaunchEditor("cursor.cmd", alias);
                actions.Children.Add(btnCur);
            }

            var btnTest = new Button { Content = "查卡 & 空间", Style = stdBtn, Height = 30, Padding = new Thickness(10, 0, 10, 0), Margin = new Thickness(0, 0, 6, 0) };
            btnTest.Click += (s, e) => TestLink(alias);
            actions.Children.Add(btnTest);

            var btnCopy = new Button { Content = "复制命令", Style = flatBtn, Height = 30, Foreground = Appearance.Paint("Link"), Padding = new Thickness(8, 0, 8, 0) };
            btnCopy.Click += (s, e) => SafeClipboard.CopyText(w, "ssh " + alias, setStatus, "已复制命令：ssh " + alias, "SSH 连接命令");
            actions.Children.Add(btnCopy);

            if (isEt && etRunning) {
                var btnStop = new Button { Content = "停隧道", Style = flatBtn, Height = 30, Foreground = Appearance.Paint("Warning"), Padding = new Thickness(8, 0, 8, 0), ToolTip = "停止本机后台 EasyTier 隧道进程（下次 ssh 会自动重拉）" };
                btnStop.Click += (s, e) => send(new { op = "borrower_stop_tunnel", seq = ++seq, alias = alias });
                actions.Children.Add(btnStop);
            }

            var btnDel = new Button { Content = "移除", Style = flatBtn, Height = 30, Foreground = Appearance.Paint("Danger"), Padding = new Thickness(8, 0, 8, 0) };
            btnDel.Click += (s, e) => {
                if (!Appearance.Prompt(w, "移除连接", "确定从 ~/.ssh/config 移除「" + alias + "」并清理其密钥配置吗？", "移除连接", true)) return;
                send(new { op = "borrower_remove_link", seq = ++seq, alias = alias });
            };
            actions.Children.Add(btnDel);

            dock.Children.Add(actions);

            var info = new StackPanel();
            var top = new StackPanel { Orientation = Orientation.Horizontal };
            top.Children.Add(new TextBlock { Text = "ssh " + alias, FontFamily = new System.Windows.Media.FontFamily("Consolas"), FontSize = 14.5, FontWeight = FontWeights.SemiBold, Foreground = Appearance.Paint("Ink") });
            var badge = new Border {
                Background = Appearance.Paint(isEt ? "Tint" : (isLan ? "Soft" : "GoodBg")),
                CornerRadius = new CornerRadius(5),
                Padding = new Thickness(7, 2, 7, 2),
                Margin = new Thickness(8, 0, 0, 0),
                VerticalAlignment = VerticalAlignment.Center
            };
            string modeTitle = isEt ? (hasFb ? "EasyTier+TS备用" : ("EasyTier·" + (etLock ? "锁单机" : "不限机"))) : (isLan ? "局域网" : "Tailscale");
            string btxt = modeTitle + (string.IsNullOrEmpty(short4) ? "" : (" · #" + short4));
            badge.Child = new TextBlock { Text = btxt, Foreground = Appearance.Paint(isEt || isLan ? "Link" : "Good"), FontSize = 11, FontWeight = FontWeights.SemiBold };
            top.Children.Add(badge);
            info.Children.Add(top);
            string sub = user + "@" + host + ":" + port;
            if (isEt && !string.IsNullOrEmpty(etLabel)) sub += "   ·   " + etLabel;
            info.Children.Add(new TextBlock { Text = sub, Foreground = Appearance.Paint("Muted"), FontSize = 12, Margin = new Thickness(0, 4, 0, 0) });
            dock.Children.Add(info);
            card.Child = dock;
            linkCards[alias] = card;
            panel.Children.Add(card);
        }
        ApplyFocusHighlight(false);
    }
}
