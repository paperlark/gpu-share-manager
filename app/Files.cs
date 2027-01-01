using System;
using System.Collections.Generic;
using System.IO;
using System.Text;
using System.Linq;
using System.Reflection;
using System.Diagnostics;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Markup;
using System.Web.Script.Serialization;
using D = System.Collections.Generic.Dictionary<string, object>;

public class FileDesk {
    static string root = AppPaths.AppDir;
    static string Read(string n) { using (var s = new StreamReader(Assembly.GetExecutingAssembly().GetManifestResourceStream(n))) return s.ReadToEnd(); }
    readonly Window w;
    public readonly UserControl View;
    public bool Working { get { return waiting; } }
    string pending = "";
    Process proc;
    bool waiting, closing;
    int page, pages, count;
    string token = "", unit = "", details = "", activeDiskFilter = "";
    List<string> diskOrder = new List<string>();
    Dictionary<string, DiskCardState> diskStates = new Dictionary<string, DiskCardState>();
    JavaScriptSerializer json = new JavaScriptSerializer { MaxJsonLength = 16000000 };
    Row Current;

    class DiskCardState {
        public string Id, Name, Path, Status, Reason, Token;
        public long Bytes;
        public int Files, Dirs, Other, Entries;
    }

    public class Item {
        public string Disk { get; set; }
        public string Rel { get; set; }
        public string Kind { get; set; }
        public string Size { get; set; }
        public string Modified { get; set; }
    }

    T E<T>(string n) where T : class { return (T)View.FindName(n); }
    Button B(string n) { return E<Button>(n); }
    TextBlock T(string n) { return E<TextBlock>(n); }
    void Why(string text) { T("Reason").Text = text; }
    void Button(string name, Action a) { B(name).Click += (s, e) => { try { a(); } catch (Exception err) { Busy(false); Appearance.Prompt(w, "文件管理", err.Message); } }; }
    static string Size(object raw) {
        double bytes = Convert.ToDouble(raw); int order = 0;
        var units = new[] { "B", "KiB", "MiB", "GiB", "TiB", "PiB" };
        while (bytes >= 1024 && order < 5) { bytes /= 1024; order++; }
        return bytes.ToString("0.##") + " " + units[order];
    }

    void Busy(bool value) {
        waiting = value;
        B("Scan").IsEnabled = !waiting && Current != null;
        B("Purge").IsEnabled = !waiting && token != "" && Current != null && unit == Current.Id;
        B("Export").IsEnabled = !waiting && unit != "";
        B("Previous").IsEnabled = !waiting && page > 0;
        B("Next").IsEnabled = !waiting && page + 1 < pages;
        RenderDiskCards();
    }

    void BuildPlaceholderDisks() {
        diskOrder.Clear();
        diskStates.Clear();
        if (Current == null) return;
        diskOrder.Add("Home");
        diskStates["Home"] = new DiskCardState {
            Id = "Home", Name = "主工作目录", Path = Current.WorkspacePath,
            Status = "idle", Reason = "等待统计", Token = ""
        };
        foreach (var ed in Current.ExtraDirs) {
            diskOrder.Add(ed.Id);
            diskStates[ed.Id] = new DiskCardState {
                Id = ed.Id, Name = ed.DisplayName,
                Path = ed.Path.TrimEnd('/') + "/" + Current.Id,
                Status = "idle", Reason = "等待统计", Token = ""
            };
        }
    }

    void RenderDiskCards() {
        var panel = E<WrapPanel>("DiskCards");
        if (panel == null) return;
        panel.Children.Clear();
        if (Current == null) return;

        var flatBtn = (Style)w.FindResource("flat");
        var stdBtn = (Style)w.FindResource(typeof(Button));
        bool multi = diskOrder.Count > 1;
        double cardW = multi ? 290 : 520;

        foreach (string did in diskOrder) {
            DiskCardState ds;
            if (!diskStates.TryGetValue(did, out ds)) continue;
            bool isHome = did == "Home";
            bool isSelected = activeDiskFilter == did;
            bool isMuted = ds.Status == "cleaned" || ds.Status == "absent";

            string bgKey = isMuted ? "NeutralBg" : (isHome ? "Selected" : "GoodBg");
            string edgeKey = isSelected ? "Focus" : isMuted ? "Edge" : (isHome ? "SelectedEdge" : "GoodEdge");
            string accentKey = isMuted ? "Muted" : (isHome ? "Link" : "Good");

            var card = new Border {
                Width = cardW,
                Background = Appearance.Paint(bgKey),
                BorderBrush = Appearance.Paint(edgeKey),
                BorderThickness = new Thickness(isSelected ? 2 : 1),
                CornerRadius = new CornerRadius(12),
                Padding = new Thickness(14, 12, 14, 11),
                Margin = new Thickness(0, 0, 12, 10),
            };

            var stack = new StackPanel();
            var top = new DockPanel();
            string rightSize = ds.Status == "present" ? Size(ds.Bytes)
                : ds.Status == "cleaned" ? "已清理"
                : ds.Status == "absent" ? "未创建" : "—";
            var tbSize = new TextBlock {
                Text = rightSize,
                FontSize = ds.Status == "present" ? 18 : 14,
                FontWeight = FontWeights.SemiBold,
                Foreground = Appearance.Paint(accentKey),
                Margin = new Thickness(8, 0, 0, 0)
            };
            DockPanel.SetDock(tbSize, Dock.Right);
            top.Children.Add(tbSize);
            top.Children.Add(new TextBlock {
                Text = isHome ? "主工作目录" : ("附加 · " + ds.Name),
                FontSize = 15,
                FontWeight = FontWeights.SemiBold,
                Foreground = Appearance.Paint("Ink"),
                ToolTip = ds.Path
            });
            stack.Children.Add(top);

            stack.Children.Add(new TextBlock {
                Text = ds.Path,
                FontFamily = new System.Windows.Media.FontFamily("Consolas"),
                FontSize = 11.5,
                Foreground = Appearance.Paint("Muted"),
                Margin = new Thickness(0, 4, 0, 0),
                ToolTip = ds.Path
            });

            string countText = ds.Status == "present"
                ? (ds.Files + " 个文件  ·  " + ds.Dirs + " 个目录  ·  " + ds.Other + " 个其他")
                : ds.Status == "cleaned" ? "该目录已单独清理完成"
                : ds.Status == "absent" ? "组机尚未创建或不存在此目录"
                : "等待统计";
            stack.Children.Add(new TextBlock {
                Text = countText,
                FontSize = 12,
                Foreground = Appearance.Paint("Body"),
                TextWrapping = TextWrapping.Wrap,
                Margin = new Thickness(0, 5, 0, 0)
            });

            if (unit != "" && unit == Current.Id) {
                var actRow = new DockPanel { Margin = new Thickness(0, 8, 0, 0) };
                if (ds.Status == "present" && !string.IsNullOrEmpty(ds.Token)) {
                    var captureId = did;
                    var captureState = ds;
                    var btnCleanOne = new Button {
                        Content = "单独清理",
                        Style = stdBtn,
                        Height = 27,
                        FontSize = 12,
                        Padding = new Thickness(10, 0, 10, 0),
                        Foreground = Appearance.Paint("Danger"),
                        BorderBrush = Appearance.Paint("DangerEdge"),
                        IsEnabled = !waiting,
                    };
                    DockPanel.SetDock(btnCleanOne, Dock.Right);
                    btnCleanOne.Click += (s, e) => PurgeDisk(captureId, captureState);
                    actRow.Children.Add(btnCleanOne);
                }
                if (multi && ds.Status == "present") {
                    var captureId = did;
                    var btnFilter = new Button {
                        Content = isSelected ? "已筛选 · 显示全部" : "只看此目录",
                        Style = flatBtn,
                        Height = 27,
                        FontSize = 12,
                        Padding = new Thickness(6, 0, 6, 0),
                        Foreground = Appearance.Paint("Link"),
                        HorizontalAlignment = HorizontalAlignment.Left,
                        IsEnabled = !waiting,
                    };
                    btnFilter.Click += (s, e) => SetDiskFilter(isSelected ? "" : captureId);
                    actRow.Children.Add(btnFilter);
                } else if (!string.IsNullOrEmpty(ds.Reason) && ds.Status == "present") {
                    actRow.Children.Add(new TextBlock {
                        Text = ds.Reason,
                        FontSize = 11.5,
                        Foreground = Appearance.Paint("Warning"),
                        TextWrapping = TextWrapping.Wrap
                    });
                }
                if (actRow.Children.Count > 0) stack.Children.Add(actRow);
            }
            card.Child = stack;
            panel.Children.Add(card);
        }

        if (!multi && Current != null) {
            panel.Children.Add(new Border {
                Background = Appearance.Paint("Inset"),
                BorderBrush = Appearance.Paint("Edge"),
                BorderThickness = new Thickness(1),
                CornerRadius = new CornerRadius(12),
                Padding = new Thickness(14, 12, 14, 11),
                Margin = new Thickness(0, 0, 0, 10),
                VerticalAlignment = VerticalAlignment.Stretch,
                Child = new TextBlock {
                    Text = "本次授权仅开放主工作目录，未挂载附加数据目录。",
                    Foreground = Appearance.Paint("Muted"),
                    FontSize = 12.5,
                    VerticalAlignment = VerticalAlignment.Center,
                    TextWrapping = TextWrapping.Wrap,
                    MaxWidth = 220
                }
            });
        }
    }

    void SetDiskFilter(string diskId) {
        if (waiting || unit == "") return;
        activeDiskFilter = diskId ?? "";
        B("ClearFilter").Visibility = activeDiskFilter == "" ? Visibility.Collapsed : Visibility.Visible;
        RenderDiskCards();
        Send(new { op = "page", unit = unit, index = 0, disk = activeDiskFilter });
    }

    void Clear() {
        token = ""; unit = ""; page = 0; pages = 0; count = 0; activeDiskFilter = "";
        T("Title").Text = "当前目录清单"; T("Pages").Text = "每页显示 100 条";
        B("ClearFilter").Visibility = Visibility.Collapsed;
        T("Empty").Visibility = Visibility.Visible;
        T("Empty").Text = Current == null ? "请先在左侧选择一条授权。" : "点击「统计文件」查看这次授权的主目录及附加目录。";
        E<DataGrid>("Entries").ItemsSource = null;
        BuildPlaceholderDisks();
        RenderDiskCards();
        Why("授权结束并重新统计后，可单独清理主目录或某个附加目录，也可一次全部清理。");
        Busy(waiting);
    }

    void Send(object data) {
        if (proc == null || proc.HasExited) Start();
        pending = Current.Id;
        Busy(true);
        byte[] b = Encoding.UTF8.GetBytes(json.Serialize(data) + "\n");
        Stream st = proc.StandardInput.BaseStream; st.Write(b, 0, b.Length); st.Flush();
    }

    void Scan() {
        Clear(); Why("正在核实本次主目录与附加目录并统计留存文件，大型数据集可能需要一些时间…");
        Send(new { op = "scan", unit = Current.Id });
    }

    void PurgeAll() {
        if (Current == null || unit != Current.Id || token == "") return;
        string original = unit, originalToken = token;
        string text = Current.Who + "  ·  " + Current.Purpose + "\n" + Current.Id + "\n\n" + details
            + "\n将永久删除该授权下所有尚未清理的目录及其全部内容，包括他人写入的文件。"
            + "\n无法恢复。若已取回需要保留的结果，确认全部清理吗？\n\n不会删除其他授权或密钥记录，不会跟随符号链接。";
        if (!Appearance.Prompt(w, "清理本次授权的全部目录", text, "永久清理全部", true)) return;
        if (Current == null || Current.Id != original || unit != original || token != originalToken) return;
        Why("正在复核清单并清理全部目录，请不要关闭窗口。");
        Send(new { op = "purge", unit = unit, token = token }); token = "";
    }

    void PurgeDisk(string diskId, DiskCardState ds) {
        if (Current == null || unit != Current.Id || string.IsNullOrEmpty(ds.Token)) return;
        string original = unit, originalToken = ds.Token;
        string label = diskId == "Home" ? "主工作目录" : ("附加目录「" + ds.Name + "」");
        string text = Current.Who + "  ·  " + Current.Purpose + "\n" + Current.Id
            + "\n\n目标目录：" + label + "\n路径：" + ds.Path
            + "\n统计：" + ds.Files + " 个文件 · " + ds.Dirs + " 个目录 · " + Size(ds.Bytes)
            + "\n\n将永久删除该目录及其全部文件，其他未选中的目录将原样保留。\n无法恢复，确认单独清理吗？";
        if (!Appearance.Prompt(w, "单独清理 · " + label, text, "永久清理此目录", true)) return;
        if (Current == null || Current.Id != original || unit != original) return;
        Why("正在复核并单独清理 " + label + "，请不要关闭窗口。");
        Send(new { op = "purge", unit = unit, token = originalToken, disk = diskId });
        ds.Token = ""; token = "";
    }

    public void Select(Row row) {
        var old = Current;
        Current = row;
        T("FileWho").Text = row == null ? "选择一条授权" : row.HostLabel + "   /   " + row.Who + "   /   " + row.Purpose;
        string extraTag = (row != null && row.ExtraDirs.Count > 0)
            ? ("  (+ " + string.Join("、", row.ExtraDirs.Select(x => x.DisplayName)) + ")")
            : "";
        T("FileId").Text = row == null ? "从左侧选择要查看的授权记录。" : row.Id + "     ·     " + row.State + "     ·     " + row.WorkspacePath + extraTag;
        if (old == null || row == null || row.Id != old.Id || row.Closed != old.Closed) {
            if (waiting) pending = "";
            Clear();
            if (waiting) Why("正在完成上一次文件操作，请稍候再统计。");
        }
    }

    public void Stop() {
        closing = true;
        if (proc != null) {
            try { if (!proc.HasExited) proc.StandardInput.Close(); } catch { }
            try { if (!proc.HasExited && !proc.WaitForExit(500)) proc.Kill(); } catch { }
        }
    }

    public FileDesk(Window owner) {
        w = owner;
        var common = Read("desktop.xaml");
        int a = common.IndexOf("<Window.Resources>"), b = common.IndexOf("</Window.Resources>") + "</Window.Resources>".Length;
        View = (UserControl)XamlReader.Parse(Read("Files.xaml").Replace("<!--styles-->", common.Substring(a, b - a).Replace("Window.Resources", "UserControl.Resources")));
        Button("Scan", Scan); Button("Purge", PurgeAll);
        Button("ClearFilter", () => SetDiskFilter(""));
        Button("Next", () => Send(new { op = "page", unit = unit, index = page + 1, disk = activeDiskFilter }));
        Button("Previous", () => Send(new { op = "page", unit = unit, index = page - 1, disk = activeDiskFilter }));
        Button("Export", () => Send(new { op = "export", unit = unit, disk = activeDiskFilter }));
        Clear();
    }

    static string Str(D d, string k, string def = "") {
        return d != null && d.ContainsKey(k) && d[k] != null ? Convert.ToString(d[k]) : def;
    }

    void Response(string line) {
        if (closing) return;
        if (line == null) throw new Exception("本地文件服务已退出，请重新统计。");
        D m = (D)json.DeserializeObject(line);
        string kind = (string)m["kind"];
        if (Current == null || pending != Current.Id) {
            if (kind != "summary") { Busy(false); Clear(); }
            if (kind == "success" || kind == "error") Appearance.Prompt(w, "上一次文件操作", kind == "success" ? "已清理之前确认的授权目录。" : (string)m["text"]);
            return;
        }
        switch (kind) {
            case "summary":
                unit = (string)m["unit"]; token = Str(m, "token"); count = Convert.ToInt32(m["total"]);
                if (Current.Id != unit) throw new Exception("授权已变化，请重新统计。");
                details = "";
                diskOrder.Clear();
                diskStates.Clear();
                var disksMap = (D)m["disks"];
                IEnumerable<string> order = m.ContainsKey("disk_order") && m["disk_order"] is object[]
                    ? ((object[])m["disk_order"]).Select(x => Convert.ToString(x))
                    : disksMap.Keys.Cast<string>();
                foreach (string did in order) {
                    if (!disksMap.ContainsKey(did)) continue;
                    var info = (D)disksMap[did];
                    string name = Str(info, "name", did == "Home" ? "主工作目录" : did);
                    string basePath = Str(info, "path");
                    var st = new DiskCardState {
                        Id = did,
                        Name = name,
                        Path = string.IsNullOrEmpty(basePath) ? unit : (basePath.TrimEnd('/') + "/" + unit),
                        Status = Str(info, "status", "present"),
                        Reason = Str(info, "reason"),
                        Token = Str(info, "token"),
                        Bytes = Convert.ToInt64(info["bytes"]),
                        Files = Convert.ToInt32(info["files"]),
                        Dirs = Convert.ToInt32(info["dirs"]),
                        Other = Convert.ToInt32(info["other"]),
                        Entries = Convert.ToInt32(info["entries"]),
                    };
                    diskOrder.Add(did);
                    diskStates[did] = st;
                    if (st.Status == "present") {
                        details += (did == "Home" ? "主工作目录" : ("附加·" + st.Name)) + "    "
                            + st.Files + " 个文件 · " + st.Dirs + " 个目录    " + Size(st.Bytes) + "\n";
                    }
                }
                RenderDiskCards();
                T("Title").Text = "当前目录清单    " + count.ToString("N0") + " 项";
                bool anySingle = diskStates.Values.Any(x => !string.IsNullOrEmpty(x.Token));
                Why(token != "" ? "已核实服务关闭。可点击每张卡片的「单独清理」或点击右侧「清理全部目录」，预览有效 5 分钟。"
                    : anySingle ? Str(m, "reason") + " 可点击未受限目录卡片的「单独清理」。"
                    : Str(m, "reason"));
                return;
            case "page":
                page = Convert.ToInt32(m["index"]); pages = Convert.ToInt32(m["count"]);
                int pageTotal = m.ContainsKey("total") ? Convert.ToInt32(m["total"]) : count;
                string fDisk = Str(m, "disk");
                activeDiskFilter = fDisk;
                B("ClearFilter").Visibility = activeDiskFilter == "" ? Visibility.Collapsed : Visibility.Visible;
                string filterLabel = "";
                if (fDisk != "" && diskStates.ContainsKey(fDisk)) {
                    filterLabel = " · 仅看" + (fDisk == "Home" ? "主工作目录" : ("「" + diskStates[fDisk].Name + "」"));
                }
                T("Title").Text = "当前目录清单" + filterLabel + "    " + pageTotal.ToString("N0") + " 项";
                var grid = E<DataGrid>("Entries");
                var entries = ((object[])m["rows"]).Select(o => (object[])o).Select(r => new Item {
                    Disk = (string)r[0], Rel = (string)r[1], Kind = (string)r[2],
                    Size = (string)r[2] == "文件" ? Size(r[3]) : "—", Modified = (string)r[4]
                }).ToList();
                grid.ItemsSource = entries;
                if (entries.Count > 0) grid.ScrollIntoView(entries[0]);
                T("Pages").Text = "第 " + (page + 1) + " / " + pages + " 页    ·    每页 100 项";
                T("Empty").Text = pageTotal == 0 && token == "" && (T("Reason").Text.Contains("未创建") || T("Reason").Text.Contains("不存在"))
                    ? "组机未创建工作目录" : "目录为空";
                T("Empty").Visibility = pageTotal == 0 ? Visibility.Visible : Visibility.Collapsed;
                break;
            case "export":
                Process.Start("explorer.exe", "/select,\"" + (string)m["file"] + "\"");
                Why("清单已导出到 data\\exports 目录，请妥善保管其中的文件名。"); break;
            case "success":
                string cleanedDisk = Str(m, "target_disk");
                var rem = m.ContainsKey("remaining") && m["remaining"] is object[] ? (object[])m["remaining"] : new object[0];
                if (!string.IsNullOrEmpty(cleanedDisk) && rem.Length > 0) {
                    // Single directory purged while others remain: automatically re-scan to refresh remaining cards!
                    Why("已单独清理该目录，正在刷新其余目录状态…");
                    Send(new { op = "scan", unit = Current.Id });
                    return;
                }
                Clear();
                T("Empty").Text = "本次授权目录已全部清理";
                Why("已确认删除本次授权目录。授权记录仍保留。");
                break;
            case "error":
                Clear(); Why((string)m["text"]); T("Empty").Text = "未完成，请核对目录或重新统计。"; break;
        }
        Busy(false);
    }

    void Fail(Exception exc) {
        if (closing) return;
        if (proc != null && !proc.HasExited) proc.StandardInput.Close();
        proc = null; Clear(); Busy(false); Why(exc.Message);
    }

    void Start() {
        proc = new Process();
        proc.StartInfo = AppPaths.CreatePythonProcessInfo(Path.Combine(root, "app", "file_console.py"), root);
        proc.OutputDataReceived += (s, e) => { if (!closing) w.Dispatcher.BeginInvoke(new Action(() => { if (s != proc) return; try { Response(e.Data); } catch (Exception ex) { Fail(ex); } })); };
        try { proc.Start(); proc.BeginOutputReadLine(); } catch { proc = null; throw; }
    }
}
