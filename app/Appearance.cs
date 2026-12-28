using System;
using System.IO;
using System.Threading;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Interop;
using System.Runtime.InteropServices;

public static class Appearance {
    static string SettingsPath { get { return Path.Combine(AppPaths.DataDir, "appearance.txt"); } }
    public static string Hue="Blue";
    public static bool Dark;
    [DllImport("dwmapi.dll")]
    static extern int DwmSetWindowAttribute(IntPtr hwnd,int attr,ref int value,int size);
    public static void Frame(Window w){
        try{
            IntPtr hwnd=new WindowInteropHelper(w).Handle;
            int enabled=Dark?1:0;
            if(hwnd!=IntPtr.Zero)DwmSetWindowAttribute(hwnd,20,ref enabled,sizeof(int));
        }catch(DllNotFoundException){}catch(EntryPointNotFoundException){}
    }
    public static void Load(){
        try{
            string[] v=File.ReadAllText(SettingsPath).Trim().Split('|');
            if(v.Length==2 && (v[0]=="Blue"||v[0]=="Orange"||v[0]=="Purple")){
                Hue=v[0];Dark=v[1]=="dark";
            }
        }catch(IOException){}catch(UnauthorizedAccessException){}
        Palette();
    }
    public static void Set(Window w,string hue,bool dark){
        Hue=hue;Dark=dark;Palette();Frame(w);
    }
    public static void Save(){
        Directory.CreateDirectory(Path.GetDirectoryName(SettingsPath));
        File.WriteAllText(SettingsPath,Hue+"|"+(Dark?"dark":"light"));
    }
    public static Brush Paint(string key){return (Brush)Application.Current.Resources[key];}
    static void Add(string name,string hex){
        var color=(Color)ColorConverter.ConvertFromString("#"+hex);
        var brush=new SolidColorBrush(color);
        brush.Freeze();
        Application.Current.Resources[name]=brush;
        Application.Current.Resources[name+"Color"]=color;
    }
    static void Colors(string keys,string light,string dark) {
        var names=keys.Split(' ');
        var values=(Dark?dark:light).Split(' ');
        if(names.Length!=values.Length)throw new InvalidDataException("配色表不完整");
        for(int i=0;i<names.Length;i++)Add(names[i],values[i]);
    }
    static void Palette(){
        Colors("CanvasBg Surface Inset Group Hover Line Edge Ink Body Muted Icon Scroll",
               "F4F6FA FFFFFF F7F9FC E9EDF4 E3E9F2 E9EDF3 D6DFEB 182338 3D4D65 62718A 677A94 C0CADB",
               "10151E 181F2B 202938 252F41 303D52 2A3547 394960 EAF0FA CDD8E9 A2B1C9 98AAC5 455975");
        Colors("Good GoodBg GoodEdge Neutral NeutralBg Warning WarningBg Danger DangerEdge DangerFill",
               "06715D E1F6F0 CDEEE5 566579 E8EDF4 984807 FFF1DC B1283F EBC8CF B43147",
               "60DFC0 143C38 21534A C0CCDE 2B3749 FFC17E 4D351D FF94A4 794450 C44157");
        const string accents="Primary PrimaryEdge Link Strong Soft Selected SelectedEdge Focus LogoStart LogoEnd Tint Bar ArtLight ArtMid ArtShade";
        if(Hue=="Orange"){
            Colors(accents,"C34C09 B64106 B54305 9F3F0A FFF6ED FFEBD9 FBD3B0 EA762A FF9A43 CF4E08 FFE4CE F9DCC5 FFF5EE FFBA7D E9611A",
                          "CA520C D96B27 FFA76A FFC192 33261F 492F1F 784523 F48D48 FF9A43 CF4E08 523421 5B3922 57351F A65B28 F98D46");
        }else if(Hue=="Purple"){
            Colors(accents,"5446D6 483AC4 5041C9 4132AC F5F4FF ECE9FF DCD5FF 887AF7 8A7BFF 4935BF E4DFFF DEDAF4 F3F1FF BCB1FF 7564F3",
                           "6857E4 8172F5 B5AAFF CBC1FF 27253F 333053 544B87 9789FF 8A7BFF 4935BF 393359 433C6F 3E3766 7565AC A99CFF");
        }else{
            Colors(accents,"1763D6 1558BE 155BC5 134EA9 F0F6FF E2EEFF C4DBFF 438EF5 489BFF 1454BC D9E9FF D5E4FC ECF5FF 8EBFFF 3683EC",
                           "216BDB 3579E2 77B5FF 97C6FF 192D48 1A385E 2F5688 62ABFF 489BFF 1454BC 203F66 274568 244875 4179B3 77B6FF");
        }
        Application.Current.Resources[SystemColors.HighlightBrushKey]=Paint("Primary");
        Application.Current.Resources[SystemColors.HighlightTextBrushKey]=Brushes.White;
        Application.Current.Resources[SystemColors.WindowBrushKey]=Paint("Surface");
        Application.Current.Resources[SystemColors.WindowTextBrushKey]=Paint("Ink");
        Application.Current.Resources[SystemColors.ControlBrushKey]=Paint("Group");
        Application.Current.Resources[SystemColors.ControlTextBrushKey]=Paint("Body");
    }
    public static bool Prompt(Window owner,string title,string message,string action=null,bool danger=false){
        var dialog=new Window{Title=title,Owner=owner,ShowInTaskbar=false,WindowStartupLocation=WindowStartupLocation.CenterOwner,
            SizeToContent=SizeToContent.Height,Width=482,ResizeMode=ResizeMode.NoResize,
            Background=Paint("Surface"),Foreground=Paint("Ink"),FontFamily=owner.FontFamily,FontSize=14};
        dialog.SourceInitialized+=(s,e)=>Frame(dialog);
        var panel=new StackPanel{Margin=new Thickness(25,22,25,22)};
        panel.Children.Add(new TextBlock{Text=title,FontSize=19,FontWeight=FontWeights.SemiBold});
        var content=new TextBlock{Text=message,TextWrapping=TextWrapping.Wrap,Foreground=Paint("Body"),LineHeight=23};
        panel.Children.Add(new ScrollViewer{MaxHeight=Math.Max(160,SystemParameters.WorkArea.Height-260),
            VerticalScrollBarVisibility=ScrollBarVisibility.Auto,Margin=new Thickness(0,15,0,22),Content=content});
        var actions=new StackPanel{Orientation=Orientation.Horizontal,HorizontalAlignment=HorizontalAlignment.Right};
        if(action!=null){
            var cancel=new Button{Content="取消",IsCancel=true,Style=(Style)owner.FindResource(typeof(Button)),MinWidth=76,Margin=new Thickness(0,0,10,0)};
            actions.Children.Add(cancel);
            dialog.Loaded+=(s,e)=>cancel.Focus();
        }
        var confirm=new Button{Content=action??"知道了",MinWidth=88,Style=(Style)owner.FindResource("primary")};
        if(danger)confirm.Background=confirm.BorderBrush=Paint("DangerFill");
        confirm.Click+=(s,e)=>dialog.DialogResult=true;
        actions.Children.Add(confirm);panel.Children.Add(actions);dialog.Content=panel;
        return dialog.ShowDialog()==true;
    }
    public static string AskText(Window owner,string title,string message,string initial="",string action="保存",int maxLength=32,bool allowClear=false){
        var dialog=new Window{Title=title,Owner=owner,ShowInTaskbar=false,WindowStartupLocation=WindowStartupLocation.CenterOwner,
            SizeToContent=SizeToContent.Height,Width=460,ResizeMode=ResizeMode.NoResize,
            Background=Paint("Surface"),Foreground=Paint("Ink"),FontFamily=owner.FontFamily,FontSize=14};
        dialog.SourceInitialized+=(s,e)=>Frame(dialog);
        var panel=new StackPanel{Margin=new Thickness(24,20,24,20)};
        panel.Children.Add(new TextBlock{Text=title,FontSize=18,FontWeight=FontWeights.SemiBold});
        if(!string.IsNullOrEmpty(message)){
            panel.Children.Add(new TextBlock{Text=message,TextWrapping=TextWrapping.Wrap,Foreground=Paint("Body"),LineHeight=21,Margin=new Thickness(0,10,0,12)});
        }
        var box=new TextBox{Text=initial??"",Height=38,MaxLength=maxLength,Margin=new Thickness(0,0,0,18)};
        panel.Children.Add(box);
        string result=null;
        var footer=new DockPanel();
        if(allowClear){
            var clearBtn=new Button{Content="清除别名",Style=(Style)owner.FindResource("flat"),Foreground=Paint("Danger"),Height=34,Padding=new Thickness(8,0,8,0)};
            clearBtn.Click+=(s,e)=>{result="";dialog.DialogResult=true;};
            DockPanel.SetDock(clearBtn,Dock.Left);
            footer.Children.Add(clearBtn);
        }
        var actions=new StackPanel{Orientation=Orientation.Horizontal,HorizontalAlignment=HorizontalAlignment.Right};
        var cancel=new Button{Content="取消",IsCancel=true,Style=(Style)owner.FindResource(typeof(Button)),MinWidth=74,Margin=new Thickness(0,0,10,0)};
        var confirm=new Button{Content=action,IsDefault=true,MinWidth=84,Style=(Style)owner.FindResource("primary")};
        confirm.Click+=(s,e)=>{result=box.Text.Trim();dialog.DialogResult=true;};
        actions.Children.Add(cancel);actions.Children.Add(confirm);
        footer.Children.Add(actions);
        panel.Children.Add(footer);
        dialog.Content=panel;
        dialog.Loaded+=(s,e)=>{box.Focus();box.SelectAll();};
        return dialog.ShowDialog()==true?result:null;
    }
}

public static class SafeClipboard {
    const uint CF_UNICODETEXT = 13;
    const uint GMEM_MOVEABLE = 0x0002;
    const uint GMEM_ZEROINIT = 0x0040;

    [DllImport("user32.dll", SetLastError = true)] static extern bool OpenClipboard(IntPtr hWndNewOwner);
    [DllImport("user32.dll", SetLastError = true)] static extern bool CloseClipboard();
    [DllImport("user32.dll", SetLastError = true)] static extern bool EmptyClipboard();
    [DllImport("user32.dll", SetLastError = true)] static extern IntPtr SetClipboardData(uint uFormat, IntPtr hMem);
    [DllImport("user32.dll", SetLastError = true)] static extern IntPtr GetClipboardData(uint uFormat);
    [DllImport("user32.dll", SetLastError = true)] static extern bool IsClipboardFormatAvailable(uint format);
    [DllImport("kernel32.dll", SetLastError = true)] static extern IntPtr GlobalAlloc(uint uFlags, UIntPtr dwBytes);
    [DllImport("kernel32.dll", SetLastError = true)] static extern IntPtr GlobalLock(IntPtr hMem);
    [DllImport("kernel32.dll", SetLastError = true)] static extern bool GlobalUnlock(IntPtr hMem);
    [DllImport("kernel32.dll", SetLastError = true)] static extern IntPtr GlobalFree(IntPtr hMem);

    public static bool TrySetText(string text, IntPtr ownerHwnd = default(IntPtr)) {
        string val = text ?? "";
        for (int i = 0; i < 12; i++) {
            if (OpenClipboard(ownerHwnd)) {
                try {
                    EmptyClipboard();
                    int byteLen = (val.Length + 1) * 2;
                    IntPtr hGlobal = GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, (UIntPtr)byteLen);
                    if (hGlobal != IntPtr.Zero) {
                        IntPtr ptr = GlobalLock(hGlobal);
                        if (ptr != IntPtr.Zero) {
                            try {
                                if (val.Length > 0) Marshal.Copy(val.ToCharArray(), 0, ptr, val.Length);
                            } finally {
                                GlobalUnlock(hGlobal);
                            }
                            if (SetClipboardData(CF_UNICODETEXT, hGlobal) != IntPtr.Zero) {
                                return true;
                            }
                        }
                        GlobalFree(hGlobal);
                    }
                } finally {
                    CloseClipboard();
                }
            }
            Thread.Sleep(25 + i * 10);
        }
        try {
            Clipboard.SetDataObject(val, false);
            return true;
        } catch {
            return false;
        }
    }

    public static bool TryGetText(out string text) {
        text = "";
        for (int i = 0; i < 10; i++) {
            if (OpenClipboard(IntPtr.Zero)) {
                try {
                    if (!IsClipboardFormatAvailable(CF_UNICODETEXT)) return true;
                    IntPtr h = GetClipboardData(CF_UNICODETEXT);
                    if (h != IntPtr.Zero) {
                        IntPtr ptr = GlobalLock(h);
                        if (ptr != IntPtr.Zero) {
                            try {
                                text = Marshal.PtrToStringUni(ptr) ?? "";
                                return true;
                            } finally {
                                GlobalUnlock(h);
                            }
                        }
                    }
                    return true;
                } finally {
                    CloseClipboard();
                }
            }
            Thread.Sleep(25 + i * 10);
        }
        try {
            text = Clipboard.GetText() ?? "";
            return true;
        } catch {
            text = "";
            return false;
        }
    }

    public static bool TrySetImage(BitmapSource bmp) {
        if (bmp == null) return false;
        for (int i = 0; i < 10; i++) {
            try {
                Clipboard.SetImage(bmp);
                return true;
            } catch (ExternalException) {
                Thread.Sleep(35 + i * 15);
            }
        }
        return false;
    }

    public static bool CopyText(Window owner, string text, Action<string> setStatus, string okMessage, string fallbackTitle = "剪贴板暂被占用") {
        IntPtr hwnd = owner != null ? new WindowInteropHelper(owner).Handle : IntPtr.Zero;
        if (TrySetText(text, hwnd)) {
            if (setStatus != null && !string.IsNullOrEmpty(okMessage)) setStatus(okMessage);
            return true;
        }
        if (setStatus != null) setStatus("剪贴板暂被其他程序占用，已在弹窗中显示内容供手动 Ctrl+C 复制。");
        if (owner != null) ShowCopyFallback(owner, fallbackTitle, text ?? "", okMessage, setStatus);
        return false;
    }

    public static bool CopyImage(Window owner, BitmapSource bmp, Action<string> setStatus, string okMessage) {
        if (TrySetImage(bmp)) {
            if (setStatus != null && !string.IsNullOrEmpty(okMessage)) setStatus(okMessage);
            return true;
        }
        if (setStatus != null) setStatus("剪贴板暂被其他程序占用，请稍后重试或直接保存 PNG。");
        if (owner != null) {
            Appearance.Prompt(owner, "剪贴板暂被其他程序占用",
                "未能将引导图写入剪贴板（通常由远程桌面、截图工具或剪贴板历史短暂占用导致）。\n\n请稍后再点一次，或直接点击「保存高清 PNG」发给借用人。");
        }
        return false;
    }

    public static void ShowCopyFallback(Window owner, string title, string text, string okMessage, Action<string> setStatus) {
        var dialog = new Window {
            Title = title,
            Owner = owner,
            ShowInTaskbar = false,
            WindowStartupLocation = WindowStartupLocation.CenterOwner,
            SizeToContent = SizeToContent.Height,
            Width = 560,
            ResizeMode = ResizeMode.NoResize,
            Background = Appearance.Paint("Surface"),
            Foreground = Appearance.Paint("Ink"),
            FontFamily = owner.FontFamily,
            FontSize = 14
        };
        dialog.SourceInitialized += (s, e) => Appearance.Frame(dialog);
        var panel = new StackPanel { Margin = new Thickness(24, 20, 24, 20) };
        panel.Children.Add(new TextBlock { Text = title, FontSize = 18, FontWeight = FontWeights.SemiBold });
        panel.Children.Add(new TextBlock {
            Text = "系统剪贴板正被其他软件（如远程桌面、截图工具或剪贴板历史）占用。可直接按 Ctrl+C 复制下方完整内容，或点「重试自动复制」：",
            TextWrapping = TextWrapping.Wrap,
            Foreground = Appearance.Paint("Body"),
            LineHeight = 21,
            Margin = new Thickness(0, 10, 0, 12)
        });
        var box = new TextBox {
            Text = text,
            IsReadOnly = true,
            TextWrapping = TextWrapping.Wrap,
            AcceptsReturn = true,
            FontFamily = new FontFamily("Consolas"),
            FontSize = 12.5,
            MaxHeight = 220,
            MinHeight = 84,
            Padding = new Thickness(10, 8, 10, 8),
            VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
            Background = Appearance.Paint("Inset"),
            Foreground = Appearance.Paint("Ink"),
            BorderBrush = Appearance.Paint("Edge")
        };
        panel.Children.Add(box);
        var hint = new TextBlock { Text = "", Foreground = Appearance.Paint("Warning"), FontSize = 12.5, Margin = new Thickness(0, 8, 0, 14) };
        panel.Children.Add(hint);
        var actions = new StackPanel { Orientation = Orientation.Horizontal, HorizontalAlignment = HorizontalAlignment.Right };
        var retry = new Button { Content = "重试自动复制", Style = (Style)owner.FindResource("primary"), MinWidth = 112, Margin = new Thickness(0, 0, 10, 0) };
        var close = new Button { Content = "关闭", IsCancel = true, Style = (Style)owner.FindResource(typeof(Button)), MinWidth = 76 };
        retry.Click += (s, e) => {
            if (TrySetText(text)) {
                if (setStatus != null && !string.IsNullOrEmpty(okMessage)) setStatus(okMessage);
                dialog.DialogResult = true;
            } else {
                hint.Text = "剪贴板仍被占用，请直接点击上方文本框按 Ctrl+A、Ctrl+C 手动复制。";
                box.Focus();
                box.SelectAll();
            }
        };
        actions.Children.Add(retry);
        actions.Children.Add(close);
        panel.Children.Add(actions);
        dialog.Content = panel;
        dialog.Loaded += (s, e) => { box.Focus(); box.SelectAll(); };
        dialog.ShowDialog();
    }
}
