using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Documents;
using System.Windows.Input;
using System.Windows.Markup;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Threading;
using Microsoft.Win32;
using D = System.Collections.Generic.Dictionary<string, object>;

public class TutorialDesk {
    static string Read(string n) { using (var s = new StreamReader(Assembly.GetExecutingAssembly().GetManifestResourceStream(n))) return s.ReadToEnd(); }
    readonly Window w;
    readonly Action<string> setStatus;
    readonly Action openShareUrl;
    readonly Action spotlightShare;
    readonly Action goHosts;
    readonly Action goCreate;
    readonly Action goBorrower;
    readonly Action replayOnboarding;
    readonly Action<string> startTour;
    public readonly UserControl View;

    T E<T>(string n) where T : class { return (T)View.FindName(n); }
    Button B(string n) { return E<Button>(n); }

    public TutorialDesk(
        Window owner,
        Action<string> statusCallback,
        Action onOpenShareUrl,
        Action onSpotlightShare,
        Action onGoHosts,
        Action onGoCreate,
        Action onGoBorrower,
        Action onReplayOnboarding,
        Action<string> onStartTour = null
    ) {
        w = owner;
        setStatus = statusCallback;
        openShareUrl = onOpenShareUrl;
        spotlightShare = onSpotlightShare;
        goHosts = onGoHosts;
        goCreate = onGoCreate;
        goBorrower = onGoBorrower;
        replayOnboarding = onReplayOnboarding;
        startTour = onStartTour;

        var common = Read("desktop.xaml");
        int a = common.IndexOf("<Window.Resources>"), b = common.IndexOf("</Window.Resources>") + "</Window.Resources>".Length;
        View = (UserControl)XamlReader.Parse(Read("Tutorial.xaml").Replace("<!--styles-->",
            common.Substring(a, b - a).Replace("Window.Resources", "UserControl.Resources")));

        E<RadioButton>("TRoleProvider").Checked += (s, e) => ShowRole("provider");
        E<RadioButton>("TRoleBorrower").Checked += (s, e) => ShowRole("borrower");
        E<RadioButton>("TRoleSelf").Checked += (s, e) => ShowRole("self");
        E<RadioButton>("TRoleFaq").Checked += (s, e) => ShowRole("faq");

        B("TReplayOnboard").Click += (s, e) => replayOnboarding();
        B("TTourProvider").Click += (s, e) => { if (startTour != null) startTour("provider"); else replayOnboarding(); };
        B("TTourBorrower").Click += (s, e) => { if (startTour != null) startTour("borrower"); else replayOnboarding(); };
        B("TTourSelf").Click += (s, e) => { if (startTour != null) startTour("self"); else replayOnboarding(); };
        B("TCopyBorrowerImg").Click += (s, e) => CopyBorrowerGuideImage();
        B("TSaveBorrowerImg").Click += (s, e) => SaveBorrowerGuideImage();
        B("TCopyBorrowerText").Click += (s, e) => CopyBorrowerGuideText();
        B("TSpotlightShare").Click += (s, e) => spotlightShare();
        B("TOpenShare").Click += (s, e) => openShareUrl();
        B("TGoHosts").Click += (s, e) => goHosts();
        B("TGoCreate").Click += (s, e) => goCreate();
        B("TGoBorrower").Click += (s, e) => goBorrower();
        B("TGoSelfCreate").Click += (s, e) => goCreate();
        B("TBOpenTs").Click += (s, e) => Process.Start(new ProcessStartInfo("https://tailscale.com/download") { UseShellExecute = true });
        B("TOpenGitHub").Click += (s, e) => Process.Start(new ProcessStartInfo("https://github.com/" + AppPaths.GitHubRepo) { UseShellExecute = true });
        B("TOpenDocsFolder").Click += (s, e) => Process.Start("explorer.exe", "\"" + AppPaths.AppDir + "\"");
    }

    public void SelectRole(string role) {
        string id = role == "borrower" ? "TRoleBorrower" : role == "self" ? "TRoleSelf" : role == "faq" ? "TRoleFaq" : "TRoleProvider";
        E<RadioButton>(id).IsChecked = true;
        ShowRole(role);
    }

    void ShowRole(string role) {
        E<FrameworkElement>("TPanelProvider").Visibility = role == "provider" ? Visibility.Visible : Visibility.Collapsed;
        E<FrameworkElement>("TPanelBorrower").Visibility = role == "borrower" ? Visibility.Visible : Visibility.Collapsed;
        E<FrameworkElement>("TPanelSelf").Visibility = role == "self" ? Visibility.Visible : Visibility.Collapsed;
        E<FrameworkElement>("TPanelFaq").Visibility = role == "faq" ? Visibility.Visible : Visibility.Collapsed;
        var sc = E<ScrollViewer>("TutScroll");
        if (sc != null) sc.ScrollToTop();
    }

    public static string BuildBorrowerInviteText() {
        string releaseUrl = "https://github.com/" + AppPaths.GitHubRepo + "/releases/latest";
        return "【1 步连上远程 GPU（免装 Python）】\n"
             + "1. 安装打开「GPU 共享管理器」：" + releaseUrl + "\n"
             + "   点顶部「我要连卡」→ 复制我发你的连接码点「从剪贴板一键导入」→ 直接点「打开终端」或「VS Code」开跑！\n"
             + "   · EasyTier / 局域网连接码：免注册、免装任何组网软件，粘贴即通。\n"
             + "   · 仅当我同时发了 Tailscale 链接时：首次请先装 Tailscale（https://tailscale.com/download）并点 Accept invite。";
    }

    void CopyBorrowerGuideText() {
        SafeClipboard.CopyText(w, BuildBorrowerInviteText(), setStatus, "已复制借用人上手引导文案！可直接粘贴微信 / QQ 发给借用人。", "借用人上手引导文案");
    }

    public static BitmapSource RenderBorrowerShareCard() {
        var font = new FontFamily("Segoe UI, Microsoft YaHei UI");
        var mono = new FontFamily("Consolas");
        Func<string, SolidColorBrush> br = hex => {
            var b = new SolidColorBrush((Color)ColorConverter.ConvertFromString(hex));
            b.Freeze();
            return b;
        };

        var root = new Border {
            Width = 860,
            Background = br("#F4F7FC"),
            Padding = new Thickness(24),
        };
        var card = new Border {
            Background = Brushes.White,
            BorderBrush = br("#D5E1F2"),
            BorderThickness = new Thickness(1),
            CornerRadius = new CornerRadius(16),
            ClipToBounds = true,
        };
        var body = new StackPanel();

        // Gradient header
        var hdr = new Border {
            Padding = new Thickness(28, 22, 28, 20),
            Background = new LinearGradientBrush(
                (Color)ColorConverter.ConvertFromString("#1763D6"),
                (Color)ColorConverter.ConvertFromString("#3580EE"),
                new Point(0, 0), new Point(1, 0.8)
            )
        };
        var hdrStack = new StackPanel();
        hdrStack.Children.Add(new TextBlock {
            Text = "GPU 共享管理器 · 借用人 1 步连卡指南",
            FontFamily = font, FontSize = 22, FontWeight = FontWeights.Bold, Foreground = Brushes.White
        });
        hdrStack.Children.Add(new TextBlock {
            Text = "免装 Python · 默认 EasyTier 免装组网软件 · 粘贴连接码一键连终端 / VS Code",
            FontFamily = font, FontSize = 13, Foreground = br("#DCEBFF"), Margin = new Thickness(0, 6, 0, 0)
        });
        hdr.Child = hdrStack;
        body.Children.Add(hdr);

        var steps = new StackPanel { Margin = new Thickness(26, 20, 26, 18) };
        Action<string, string, string, string, string, string> addStep = (badge, badgeBg, badgeFg, title, desc, note) => {
            var box = new Border {
                Background = br("#F8FAFD"),
                BorderBrush = br("#DCE5F2"),
                BorderThickness = new Thickness(1),
                CornerRadius = new CornerRadius(11),
                Padding = new Thickness(16, 13, 16, 13),
                Margin = new Thickness(0, 0, 0, 12)
            };
            var sp = new StackPanel();
            var top = new StackPanel { Orientation = Orientation.Horizontal, Margin = new Thickness(0, 0, 0, 6) };
            var pill = new Border {
                Background = br(badgeBg), CornerRadius = new CornerRadius(6),
                Padding = new Thickness(9, 3, 9, 3), Margin = new Thickness(0, 0, 10, 0),
                VerticalAlignment = VerticalAlignment.Center
            };
            pill.Child = new TextBlock { Text = badge, FontFamily = font, FontSize = 12, FontWeight = FontWeights.Bold, Foreground = br(badgeFg) };
            top.Children.Add(pill);
            top.Children.Add(new TextBlock { Text = title, FontFamily = font, FontSize = 15.5, FontWeight = FontWeights.Bold, Foreground = br("#182338"), VerticalAlignment = VerticalAlignment.Center });
            sp.Children.Add(top);
            sp.Children.Add(new TextBlock { Text = desc, FontFamily = font, FontSize = 13.5, Foreground = br("#334155"), TextWrapping = TextWrapping.Wrap, LineHeight = 21 });
            if (!string.IsNullOrEmpty(note)) {
                sp.Children.Add(new TextBlock { Text = note, FontFamily = font, FontSize = 12, Foreground = br("#64748B"), TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 5, 0, 0) });
            }
            box.Child = sp;
            steps.Children.Add(box);
        };

        addStep(
            "第 1 步 · 核心", "#E2EEFF", "#155BC5",
            "点「我要连卡」→「从剪贴板一键导入」→ 打开终端 / VS Code",
            "复制我发你的连接码（整段聊天消息即可）→ 点一键导入自动配好原生 SSH → 直接点「打开终端」「VS Code」或运行 ssh <别名> 开跑！",
            "EasyTier / 局域网连接码免注册、免装任何组网软件；首次连上自动锁定你的电脑，以后再次开通直接复用原别名。"
        );
        addStep(
            "可选 · 第 0 步", "#E1F6F0", "#06715D",
            "仅当我发了 Tailscale 分享链接时才看（否则直接跳过）",
            "若我同时发了 Tailscale 分享链接，首次请先安装登录 Tailscale（tailscale.com/download）并点 Accept invite，之后再点一键导入。",
            "常用命令：nvidia-smi（查卡）  ·  gpu-space（查剩余空间）"
        );
        body.Children.Add(steps);

        // Footer
        var foot = new Border {
            Background = br("#F1F5FB"),
            BorderBrush = br("#E2E8F0"),
            BorderThickness = new Thickness(0, 1, 0, 0),
            Padding = new Thickness(26, 12, 26, 12)
        };
        var footDock = new DockPanel();
        var urlTxt = new TextBlock {
            Text = "github.com/" + AppPaths.GitHubRepo + "/releases/latest",
            FontFamily = mono, FontSize = 12, Foreground = br("#155BC5"), VerticalAlignment = VerticalAlignment.Center
        };
        DockPanel.SetDock(urlTxt, Dock.Right);
        footDock.Children.Add(urlTxt);
        footDock.Children.Add(new TextBlock {
            Text = "安装包下载（Windows / Linux 双平台，机主与借用人共用）",
            FontFamily = font, FontSize = 12, Foreground = br("#475569"), VerticalAlignment = VerticalAlignment.Center
        });
        foot.Child = footDock;
        body.Children.Add(foot);

        card.Child = body;
        root.Child = card;

        root.Measure(new Size(860, double.PositiveInfinity));
        Size sz = root.DesiredSize;
        root.Arrange(new Rect(new Point(0, 0), sz));
        root.UpdateLayout();

        double scale = 1.5;
        var rtb = new RenderTargetBitmap(
            (int)Math.Ceiling(sz.Width * scale),
            (int)Math.Ceiling(sz.Height * scale),
            96 * scale, 96 * scale, PixelFormats.Pbgra32
        );
        rtb.Render(root);
        rtb.Freeze();
        return rtb;
    }

    void CopyBorrowerGuideImage() {
        var bmp = RenderBorrowerShareCard();
        if (SafeClipboard.CopyImage(w, bmp, setStatus, "已生成高清「借用人 1 步连卡引导图」并复制到剪贴板！在微信 / QQ 直接 Ctrl+V 即可发送。")) {
            Appearance.Prompt(w, "引导图已复制到剪贴板",
                "已将高清「借用人 1 步连卡引导图」复制到剪贴板！\n\n直接切到微信 / QQ / 飞书按 Ctrl+V 即可发给借用人。");
        }
    }

    void SaveBorrowerGuideImage() {
        var sd = new SaveFileDialog {
            Title = "保存借用人图文引导图",
            Filter = "PNG 图片 (*.png)|*.png",
            FileName = "GPU共享管理器-借用人1步连卡指南.png"
        };
        if (sd.ShowDialog(w) != true) return;
        var bmp = RenderBorrowerShareCard();
        var enc = new PngBitmapEncoder();
        enc.Frames.Add(BitmapFrame.Create(bmp));
        using (var fs = File.Create(sd.FileName)) enc.Save(fs);
        setStatus("已保存借用人引导图：" + sd.FileName);
        Process.Start("explorer.exe", "/select,\"" + sd.FileName + "\"");
    }
}

public class OnboardingController {
    readonly Window w;
    readonly Func<string, FrameworkElement> resolveTarget;
    readonly Action<string> navigateTo;
    readonly Action<bool> setOverlayActive;
    readonly Action openShareUrl;
    readonly Action copyBorrowerImg;
    readonly Action onFinishProvider;
    readonly Action onFinishSelf;
    readonly Action onFinishBorrower;
    readonly Action<string> openTutorialRole;
    string activeRole = "";
    int stepIndex;
    bool singleFocus;

    static string StatePath { get { return Path.Combine(AppPaths.DataDir, "onboarding.json"); } }

    T E<T>(string n) where T : class { return (T)w.FindName(n); }
    Button B(string n) { return E<Button>(n); }
    TextBlock T(string n) { return E<TextBlock>(n); }

    class ExtraBtn {
        public string Label;
        public Action Fn;
    }

    class StepDef {
        public string Badge, Title, Desc, NavKey, TargetKey, PreferSide;
        public ExtraBtn[] Extras;
    }

    public OnboardingController(
        Window owner,
        Func<string, FrameworkElement> targetResolver,
        Action<string> navigator,
        Action<bool> overlayVisibilityChanged,
        Action onOpenShareUrl,
        Action onCopyBorrowerImg,
        Action finishProvider,
        Action finishSelf,
        Action finishBorrower,
        Action<string> onOpenTutorialRole
    ) {
        w = owner;
        resolveTarget = targetResolver;
        navigateTo = navigator;
        setOverlayActive = overlayVisibilityChanged;
        openShareUrl = onOpenShareUrl;
        copyBorrowerImg = onCopyBorrowerImg;
        onFinishProvider = finishProvider;
        onFinishSelf = finishSelf;
        onFinishBorrower = finishBorrower;
        openTutorialRole = onOpenTutorialRole;

        B("OBRoleProvider").Click += (s, e) => StartTour("provider");
        B("OBRoleBorrower").Click += (s, e) => StartTour("borrower");
        B("OBRoleSelf").Click += (s, e) => StartTour("self");
        B("OBSkipBtn").Click += (s, e) => CloseAll(true, null);
        B("OBOpenFullGuide").Click += (s, e) => CloseAll(true, () => openTutorialRole("provider"));

        B("SpotClose").Click += (s, e) => CloseAll(!singleFocus, null);
        B("SpotBackRoles").Click += (s, e) => Open();
        B("SpotPrev").Click += (s, e) => { if (stepIndex > 0) { stepIndex--; RenderStep(); } };
        B("SpotNext").Click += (s, e) => Advance();

        w.SizeChanged += (s, e) => {
            if (E<FrameworkElement>("SpotlightLayer").Visibility == Visibility.Visible) PositionSpotlight();
        };
        w.PreviewKeyDown += (s, e) => {
            if (E<FrameworkElement>("SpotlightLayer").Visibility == Visibility.Visible) {
                if (e.Key == Key.Escape) { CloseAll(!singleFocus, null); e.Handled = true; }
                else if (e.Key == Key.Right && !singleFocus) { Advance(); e.Handled = true; }
                else if (e.Key == Key.Left && !singleFocus && stepIndex > 0) { stepIndex--; RenderStep(); e.Handled = true; }
            } else if (E<FrameworkElement>("OnboardingOverlay").Visibility == Visibility.Visible) {
                if (e.Key == Key.Escape) { CloseAll(true, null); e.Handled = true; }
            }
        };
    }

    public static bool IsCompleted() {
        try {
            if (!File.Exists(StatePath)) return false;
            var obj = new JavaScriptSerializer().Deserialize<D>(File.ReadAllText(StatePath));
            return obj != null && obj.ContainsKey("done") && Convert.ToBoolean(obj["done"]);
        } catch {
            return false;
        }
    }

    public static void SaveCompleted(string role) {
        try {
            Directory.CreateDirectory(AppPaths.DataDir);
            var json = new JavaScriptSerializer().Serialize(new D {
                { "done", true },
                { "role", role ?? "" },
                { "version", AppPaths.AppVersion },
            });
            File.WriteAllText(StatePath, json);
        } catch { }
    }

    public void ShowIfFirstRun() {
        if (!IsCompleted()) Open();
    }

    public void Open() {
        singleFocus = false;
        activeRole = "";
        stepIndex = 0;
        E<CheckBox>("OBDontShow").IsChecked = true;
        E<FrameworkElement>("SpotlightLayer").Visibility = Visibility.Collapsed;
        E<FrameworkElement>("OnboardingOverlay").Visibility = Visibility.Visible;
        if (setOverlayActive != null) setOverlayActive(true);
    }

    public void StartTour(string role) {
        singleFocus = false;
        activeRole = role;
        stepIndex = 0;
        E<FrameworkElement>("OnboardingOverlay").Visibility = Visibility.Collapsed;
        E<FrameworkElement>("SpotlightLayer").Visibility = Visibility.Visible;
        if (setOverlayActive != null) setOverlayActive(true);
        RenderStep();
    }

    public void OpenAt(string role, int index, bool singleStepOnly = true) {
        singleFocus = singleStepOnly;
        activeRole = role;
        stepIndex = index;
        E<FrameworkElement>("OnboardingOverlay").Visibility = Visibility.Collapsed;
        E<FrameworkElement>("SpotlightLayer").Visibility = Visibility.Visible;
        if (setOverlayActive != null) setOverlayActive(true);
        RenderStep();
    }

    public void RefreshTheme() {
        if (E<FrameworkElement>("SpotlightLayer").Visibility == Visibility.Visible) {
            RenderStep();
        }
    }

    List<StepDef> StepsFor(string role) {
        if (role == "tailscale_share") {
            return new List<StepDef> {
                new StepDef {
                    Badge = "可选 · 仅用 Tailscale 时才看",
                    Title = "点左下角「分享本机」给对方",
                    Desc = "不用 Tailscale 可直接跳过。若需事前锁单机或作为备用通道，点此打开网页找到本机 → ··· → Share... 发给对方点 Accept invite 即可（首次一次）。",
                    NavKey = "stay",
                    TargetKey = "share_link",
                    PreferSide = "right",
                    Extras = new[] {
                        new ExtraBtn { Label = "打开分享页", Fn = openShareUrl }
                    }
                }
            };
        }
        if (role == "borrower") {
            return new List<StepDef> {
                new StepDef {
                    Badge = "借用人 · 1/2",
                    Title = "复制连接码，点这里一键导入",
                    Desc = "EasyTier / 局域网连接码免装软件直接粘贴即通；仅机主发了 Tailscale 链接时，首次需先接受分享。",
                    NavKey = "borrower_top",
                    TargetKey = "borrower_step1",
                    PreferSide = "bottom",
                    Extras = new[] {
                        new ExtraBtn { Label = "下载 Tailscale（可选）", Fn = () => Process.Start(new ProcessStartInfo("https://tailscale.com/download") { UseShellExecute = true }) }
                    }
                },
                new StepDef {
                    Badge = "借用人 · 2/2",
                    Title = "一键打开终端 / VS Code",
                    Desc = "导入后直接在这里开终端或 VS Code；以后机主「再次开通」直接复用原别名，无需重导。",
                    NavKey = "borrower_bot",
                    TargetKey = "borrower_step2",
                    PreferSide = "top",
                    Extras = null
                }
            };
        }
        if (role == "self") {
            return new List<StepDef> {
                new StepDef {
                    Badge = "自用 · 1/3",
                    Title = "导入你的 GPU 服务器",
                    Desc = "点「一键扫描 SSH」自动发现服务器，探测显卡并保存即可。",
                    NavKey = "hosts",
                    TargetKey = "hosts_scan",
                    PreferSide = "bottom",
                    Extras = null
                },
                new StepDef {
                    Badge = "自用 · 2/3",
                    Title = "点「新建授权」并复制连接码",
                    Desc = "可用 EasyTier（可取消单机锁）、同账号 Tailscale 或局域网，选卡后勾选「不过期」开通并自动复制连接码。",
                    NavKey = "auth",
                    TargetKey = "create_btn",
                    PreferSide = "bottom",
                    Extras = null
                },
                new StepDef {
                    Badge = "自用 · 3/3",
                    Title = "另一台电脑一键导入直连",
                    Desc = "把连接码发到另一台电脑，在这里点「从剪贴板一键导入」即可原生 ssh / VS Code 直连。",
                    NavKey = "borrower_top",
                    TargetKey = "borrower_step1",
                    PreferSide = "bottom",
                    Extras = null
                }
            };
        }
        // Provider concise 3-step live spotlight tour (EasyTier-first, zero clutter)
        return new List<StepDef> {
            new StepDef {
                Badge = "机主 · 1/3",
                Title = "扫描导入 GPU 服务器",
                Desc = "点这里一键扫描本机 SSH，选中服务器探测显卡并保存即可。",
                NavKey = "hosts",
                TargetKey = "hosts_scan",
                PreferSide = "bottom",
                Extras = null
            },
            new StepDef {
                Badge = "机主 · 2/3",
                Title = "点「新建授权」发加密连接码",
                Desc = "默认 EasyTier 跨网（免注册、对方免装软件、4 节点热备、默认锁单机）；也支持 Tailscale 或局域网，选卡定时后点确认自动复制连接码。",
                NavKey = "auth",
                TargetKey = "create_btn",
                PreferSide = "bottom",
                Extras = null
            },
            new StepDef {
                Badge = "机主 · 3/3",
                Title = "开通后：发码、调卡与加绑备用通道",
                Desc = "微信 / QQ 粘贴连接码发给对方即完事！这里还支持在线加卡去卡、延期，或不断任务点「+ 备用通道」在 EasyTier ↔ Tailscale 间动态互备。",
                NavKey = "auth_after_grant",
                TargetKey = "send_bar",
                PreferSide = "bottom",
                Extras = new[] {
                    new ExtraBtn { Label = "复制借用人引导图", Fn = copyBorrowerImg }
                }
            }
        };
    }

    void RenderStep() {
        var steps = StepsFor(activeRole);
        if (stepIndex < 0) stepIndex = 0;
        if (stepIndex >= steps.Count) stepIndex = steps.Count - 1;
        var st = steps[stepIndex];

        if (!singleFocus && navigateTo != null && !string.IsNullOrEmpty(st.NavKey) && st.NavKey != "stay") {
            navigateTo(st.NavKey);
        }

        T("SpotBadge").Text = st.Badge;
        T("SpotCounter").Text = singleFocus ? "" : ((stepIndex + 1) + " / " + steps.Count);
        T("SpotTitle").Text = st.Title;
        T("SpotDesc").Text = st.Desc;

        var dots = E<StackPanel>("SpotDots");
        dots.Children.Clear();
        dots.Visibility = singleFocus ? Visibility.Collapsed : Visibility.Visible;
        if (!singleFocus) {
            for (int i = 0; i < steps.Count; i++) {
                dots.Children.Add(new Border {
                    Width = i == stepIndex ? 22 : 8,
                    Height = 5,
                    CornerRadius = new CornerRadius(3),
                    Margin = new Thickness(0, 0, 5, 0),
                    Background = Appearance.Paint(i == stepIndex ? "Primary" : "Edge")
                });
            }
        }

        var extras = E<WrapPanel>("SpotExtras");
        extras.Children.Clear();
        if (st.Extras != null && st.Extras.Length > 0) {
            var stdBtn = (Style)w.FindResource(typeof(Button));
            foreach (var ex in st.Extras) {
                var btn = new Button {
                    Content = ex.Label,
                    Style = stdBtn,
                    Height = 29,
                    Padding = new Thickness(10, 0, 10, 0),
                    Margin = new Thickness(0, 0, 8, 4),
                    FontSize = 12,
                    BorderBrush = Appearance.Paint("SelectedEdge"),
                    Foreground = Appearance.Paint("Link")
                };
                var fn = ex.Fn;
                btn.Click += (s, e) => { try { if (fn != null) fn(); } catch (Exception err) { Appearance.Prompt(w, "提示", err.Message); } };
                extras.Children.Add(btn);
            }
            extras.Visibility = Visibility.Visible;
        } else {
            extras.Visibility = Visibility.Collapsed;
        }

        B("SpotBackRoles").Visibility = singleFocus ? Visibility.Collapsed : Visibility.Visible;
        B("SpotPrev").Visibility = (!singleFocus && stepIndex > 0) ? Visibility.Visible : Visibility.Collapsed;
        B("SpotClose").Content = singleFocus ? "关闭" : "跳过";
        B("SpotNext").Content = singleFocus ? "知道了" :
            (stepIndex == steps.Count - 1
                ? (activeRole == "borrower" ? "完成 · 开始连卡" : activeRole == "self" ? "完成 · 开始配置" : "完成 · 开始使用")
                : "下一步 →");

        w.UpdateLayout();
        PositionSpotlight();
        w.Dispatcher.BeginInvoke(DispatcherPriority.Render, new Action(PositionSpotlight));
    }

    public Rect LastHoleRect { get; private set; }
    public Rect LastCardRect { get; private set; }

    static bool IsVisibleInTree(FrameworkElement el, FrameworkElement root) {
        DependencyObject cur = el;
        while (cur != null) {
            var ui = cur as UIElement;
            if (ui != null && ui.Visibility != Visibility.Visible) return false;
            if (cur == root) return true;
            cur = VisualTreeHelper.GetParent(cur) ?? LogicalTreeHelper.GetParent(cur);
        }
        return false;
    }

    public void PositionSpotlight() {
        if (E<FrameworkElement>("SpotlightLayer").Visibility != Visibility.Visible) return;
        var root = w.Content as FrameworkElement;
        if (root == null) return;
        double rootW = root.ActualWidth > 10 ? root.ActualWidth : w.Width;
        double rootH = root.ActualHeight > 10 ? root.ActualHeight : w.Height;
        if (rootW < 100 || rootH < 100) return;

        var steps = StepsFor(activeRole);
        if (steps.Count == 0) return;
        var st = steps[Math.Max(0, Math.Min(stepIndex, steps.Count - 1))];
        var target = resolveTarget != null ? resolveTarget(st.TargetKey) : null;

        var maskPath = E<System.Windows.Shapes.Path>("SpotMask");
        var ring = E<Border>("SpotRing");
        var card = E<Border>("SpotCard");
        var outer = new RectangleGeometry(new Rect(0, 0, rootW, rootH));

        Rect hole = Rect.Empty;
        if (target != null && target.ActualWidth > 4 && target.ActualHeight > 4 && IsVisibleInTree(target, root)) {
            try {
                Rect bounds = target.TransformToAncestor(root).TransformBounds(new Rect(0, 0, target.ActualWidth, target.ActualHeight));
                DependencyObject cur = VisualTreeHelper.GetParent(target);
                while (cur != null && cur != root) {
                    var sv = cur as ScrollViewer;
                    if (sv != null && sv.Visibility == Visibility.Visible && sv.ActualWidth > 4 && sv.ActualHeight > 4) {
                        Rect svRect = sv.TransformToAncestor(root).TransformBounds(new Rect(0, 0, sv.ActualWidth, sv.ActualHeight));
                        bounds.Intersect(svRect);
                    }
                    cur = VisualTreeHelper.GetParent(cur);
                }
                if (!bounds.IsEmpty && bounds.Width > 8 && bounds.Height > 8) {
                    double pad = 6;
                    double x1 = Math.Max(4, bounds.Left - pad);
                    double y1 = Math.Max(4, bounds.Top - pad);
                    double x2 = Math.Min(rootW - 4, bounds.Right + pad);
                    double y2 = Math.Min(rootH - 4, bounds.Bottom + pad);
                    if (x2 > x1 + 8 && y2 > y1 + 8) hole = new Rect(x1, y1, x2 - x1, y2 - y1);
                }
            } catch { }
        }

        double cw = card.Width > 50 ? card.Width : 348;
        card.Measure(new Size(cw, Math.Max(160, rootH - 32)));
        double ch = Math.Min(card.DesiredSize.Height > 40 ? card.DesiredSize.Height : 220, rootH - 32);

        if (!hole.IsEmpty) {
            maskPath.Data = new CombinedGeometry(GeometryCombineMode.Exclude, outer, new RectangleGeometry(hole, 12, 12));
            ring.Visibility = Visibility.Visible;
            Canvas.SetLeft(ring, hole.Left);
            Canvas.SetTop(ring, hole.Top);
            ring.Width = hole.Width;
            ring.Height = hole.Height;

            const double gap = 16, m = 16;
            Func<double, double, double, double> clamp = (v, lo, hi) => Math.Max(lo, Math.Min(hi, v));
            var order = new List<string> { st.PreferSide ?? "bottom", "bottom", "top", "right", "left" }.Distinct();
            double cx = -1, cy = -1;
            foreach (string side in order) {
                if (side == "right" && hole.Right + gap + cw <= rootW - m) {
                    cx = hole.Right + gap;
                    cy = clamp(hole.Top + (hole.Height - ch) / 2, m, rootH - ch - m);
                    break;
                }
                if (side == "left" && hole.Left - gap - cw >= m) {
                    cx = hole.Left - gap - cw;
                    cy = clamp(hole.Top + (hole.Height - ch) / 2, m, rootH - ch - m);
                    break;
                }
                if (side == "bottom" && hole.Bottom + gap + ch <= rootH - m) {
                    cx = clamp(hole.Left, m, rootW - cw - m);
                    cy = hole.Bottom + gap;
                    break;
                }
                if (side == "top" && hole.Top - gap - ch >= m) {
                    cx = clamp(hole.Left, m, rootW - cw - m);
                    cy = hole.Top - gap - ch;
                    break;
                }
            }
            if (cx < 0) {
                cx = clamp(rootW - cw - 24, m, rootW - cw - m);
                cy = clamp(rootH - ch - 24, m, rootH - ch - m);
            }
            Canvas.SetLeft(card, cx);
            Canvas.SetTop(card, cy);
            LastHoleRect = hole;
            LastCardRect = new Rect(cx, cy, cw, ch);
        } else {
            maskPath.Data = outer;
            ring.Visibility = Visibility.Collapsed;
            double cx = Math.Max(16, (rootW - cw) / 2);
            double cy = Math.Max(16, (rootH - ch) / 2);
            Canvas.SetLeft(card, cx);
            Canvas.SetTop(card, cy);
            LastHoleRect = Rect.Empty;
            LastCardRect = new Rect(cx, cy, cw, ch);
        }
    }

    void Advance() {
        if (singleFocus) { CloseAll(false, null); return; }
        var steps = StepsFor(activeRole);
        if (stepIndex < steps.Count - 1) {
            stepIndex++;
            RenderStep();
            return;
        }
        Action after = activeRole == "borrower" ? onFinishBorrower : activeRole == "self" ? onFinishSelf : onFinishProvider;
        CloseAll(true, after);
    }

    void CloseAll(bool markDone, Action after) {
        if (markDone && E<CheckBox>("OBDontShow").IsChecked == true) SaveCompleted(activeRole);
        E<FrameworkElement>("OnboardingOverlay").Visibility = Visibility.Collapsed;
        E<FrameworkElement>("SpotlightLayer").Visibility = Visibility.Collapsed;
        singleFocus = false;
        if (setOverlayActive != null) setOverlayActive(false);
        if (after != null) after();
    }
}
