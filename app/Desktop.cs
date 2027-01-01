using System;
using System.Linq;
using System.Collections.Generic;
using System.IO;
using System.Text;
using System.Diagnostics;
using System.Windows;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Controls;
using System.Windows.Markup;
using System.Windows.Threading;
using System.Reflection;
using System.Web.Script.Serialization;
using System.Globalization;
using D = System.Collections.Generic.Dictionary<string,object>;

public class Row {
    public D Raw;
    public bool Unlimited, Changing;
    public string Target, HostLabel, HostHome, WorkspaceRoot, GpuModel, WorkspacePath;
    public List<ExtraDirConfig> ExtraDirs = new List<ExtraDirConfig>();
    public bool HasExtraDirs { get { return ExtraDirs.Count > 0; } }
    public int HostPort, Revision;
    public string Period;
    public string Deadline { get{return Unlimited?"不过期，需手动撤销":"截止 "+Desk.When(End,"yyyy-MM-dd HH:mm:ss zzz");} }
    public string Resources,Paths;
    public string Id, Role, Peer, Fp, Device, Cards, RawGpus;
    public string State {get;set;}
    public Brush Tone {get{return Appearance.Paint(Live?"Good":Closed?"Neutral":"Warning");}}
    public Brush Tint {get{return Appearance.Paint(Live?"GoodBg":Closed?"NeutralBg":"WarningBg");}}
    public string Who {get;set;}
    public string Purpose {get;set;}
    public string Note {get;set;}
    public string SidebarSub {get;set;}
    public string SidebarTip {get;set;}
    public double Start, End, Used, Stopped;
    public bool Live {get{return State=="使用中";}}
    public bool CanRenameDevice {get{return Raw.ContainsKey("can_rename_device")&&Convert.ToBoolean(Raw["can_rename_device"]);}}
    public string DeviceAlias {get{return S(Raw,"device_alias","");}}
    public bool Closed {get{return State=="已撤销"||State=="已停止"||State=="已到期"||State=="待恢复";}}
    public bool Archived {get{return Closed&&Raw.ContainsKey("archived")&&object.Equals(Raw["archived"],true);}}
    public string Profile {get{return Raw.ContainsKey("profile_id")?(string)Raw["profile_id"]:"";}}
    string searchText;
    public bool Matches(string query){
        if(query.Length==0)return true;
        // Each state message creates new rows. Reuse the same text across keystrokes.
        if(searchText==null)searchText=Who+" "+Purpose+" "+Device+" "+Id+" "+Peer+" "+Profile+" "+HostLabel+" "+Target;
        return searchText.IndexOf(query,StringComparison.OrdinalIgnoreCase)>=0;
    }
    public bool Reused {get{return Raw.ContainsKey("reused")&&object.Equals(Raw["reused"],true);}}
    public bool HasCode {get{return Raw.ContainsKey("has_code")&&object.Equals(Raw["has_code"],true);}}
    public string CodeShort {get{return S(Raw,"code_short","");}}
    public string NetMode {get{return S(Raw,"net_mode","tailscale");}}
    public bool EtLockDevice {get{return !Raw.ContainsKey("et_lock_device")||object.Equals(Raw["et_lock_device"],true);}}
    public string EtBoundName {get{return S(Raw,"et_bound_name","");}}
    public string EtBoundId {get{return S(Raw,"et_bound_id","");}}
    public int EtBlockedCount {get{return Raw.ContainsKey("et_blocked_count")&&Raw["et_blocked_count"]!=null?Convert.ToInt32(Raw["et_blocked_count"]):0;}}
    public string EtLastBlocked {get{return S(Raw,"et_last_blocked","");}}
    public string BackupMode {get{return S(Raw,"backup_mode","");}}
    public string TsBackupPeer {get{return S(Raw,"ts_backup_peer","");}}
    public string TsBackupDevice {get{return S(Raw,"ts_backup_device","");}}
    public string EtPeerTsId {get{return S(Raw,"et_peer_ts_id","");}}
    public bool? TsSameMachine {
        get {
            if(Raw.ContainsKey("ts_same_machine")&&Raw["ts_same_machine"]!=null)return Convert.ToBoolean(Raw["ts_same_machine"]);
            return null;
        }
    }
    public string EtTunnelLabel {
        get {
            if(Raw.ContainsKey("et_tunnel")&&Raw["et_tunnel"] is D){
                var t=(D)Raw["et_tunnel"];
                return S(t,"label","");
            }
            return "";
        }
    }
    static string S(D r,string k,string def=""){return r.ContainsKey(k)&&r[k]!=null?Convert.ToString(r[k]):def;}
    public Row(D r) {
        Raw=r;
        Id=(string)r["unit"];
        if(r.ContainsKey("extra_dirs")&&r["extra_dirs"] is object[]){
            foreach(D item in ((object[])r["extra_dirs"]).OfType<D>()){
                var ed=ExtraDirConfig.FromDict(item);
                if(!string.IsNullOrWhiteSpace(ed.Path))ExtraDirs.Add(ed);
            }
        }
        Resources=Desk.ResourceText(r.ContainsKey("memory")?Convert.ToInt32(r["memory"]):8,
            r.ContainsKey("cpu")?Convert.ToInt32(r["cpu"]):2,ExtraDirs);
        Target=S(r,"target","");
        HostLabel=S(r,"host_label",Target);
        HostHome=S(r,"host_home","");
        WorkspaceRoot=S(r,"workspace_root",HostHome);
        GpuModel=S(r,"gpu_model","");
        HostPort=r.ContainsKey("host_port")?Convert.ToInt32(r["host_port"]):24090;
        Changing=r.ContainsKey("changing") && (bool)r["changing"];
        WorkspacePath=string.IsNullOrEmpty(WorkspaceRoot)?Id:(WorkspaceRoot.TrimEnd('/')+"/"+Id);
        var pathLines=new List<string>{WorkspacePath};
        foreach(var ed in ExtraDirs)pathLines.Add(ed.Path.TrimEnd('/')+"/"+Id);
        Paths=string.Join("\n",pathLines);
        RawGpus=S(r,"gpus","0");
        Cards=Desk.CardName(RawGpus);
        Peer=(string)r["peer"]; Role=(string)r["role"]; Fp=(string)r["fingerprint"];
        Device=Convert.ToString(r["device"]); State=(string)r["state"]; Who=(string)r["who"]; Purpose=(string)r["purpose"];
        Start=Convert.ToDouble(r["created"]); End=Convert.ToDouble(r["expires"]);
        Used=Convert.ToDouble(r["used"]); Stopped=Convert.ToDouble(r["ended"]);
        Unlimited=r["expires"]==null;
        Revision=r.ContainsKey("revision")?Convert.ToInt32(r["revision"]):0;
        Period=Unlimited?"不过期":Desk.Span(Convert.ToInt32(r["minutes"]));
        string tag=string.IsNullOrEmpty(GpuModel)?Target:GpuModel;
        Note=tag+" · "+(Archived?"历史":Role)+"   ·   "+Desk.When(Start,"MM-dd  HH:mm")+"   ·   "+Period;
        string pClean=(Purpose??"").Trim();
        bool hasCustomPurpose=!string.IsNullOrEmpty(pClean)&&pClean!="共享使用"&&pClean!="自用"&&pClean!=Who;
        SidebarSub=tag+" · "+(hasCustomPurpose?pClean:Desk.When(Start,"MM-dd HH:mm"));
        SidebarTip=Who+(string.IsNullOrEmpty(pClean)?"":(" · "+pClean))+"\n"+Note;
    }
}

public class ImportedLinkRow {
    public string Alias { get; set; }
    public string Hostname { get; set; }
    public string Port { get; set; }
    public string User { get; set; }
    public string NetMode { get; set; }
    public string CodeShort { get; set; }
    public bool EtRunning { get; set; }
    public string EtMode { get; set; }
    public string EtLabel { get; set; }
    public bool EtLock { get; set; }
    public bool HasTsFallback { get; set; }
    public bool TailscaleOk { get; set; }
    public string Badge { get; set; }
    public string SidebarSub { get; set; }
    public string SidebarTip { get; set; }
    string toneKey, tintKey, searchText;
    public Brush Tone { get { return Appearance.Paint(toneKey); } }
    public Brush Tint { get { return Appearance.Paint(tintKey); } }
    public bool Matches(string query) {
        if (query.Length == 0) return true;
        if (searchText == null) searchText = Alias + " " + User + " " + Hostname + " " + Port + " " + NetMode + " " + CodeShort + " " + EtLabel + " " + Badge;
        return searchText.IndexOf(query, StringComparison.OrdinalIgnoreCase) >= 0;
    }
    static string S(D r, string k, string def = "") { return r != null && r.ContainsKey(k) && r[k] != null ? Convert.ToString(r[k]) : def; }
    public ImportedLinkRow(D d, bool tsOk) {
        Alias = S(d, "alias");
        Hostname = S(d, "hostname");
        Port = S(d, "port", "22");
        User = S(d, "user");
        NetMode = S(d, "net_mode", "tailscale");
        CodeShort = S(d, "code_short");
        EtLock = !d.ContainsKey("et_lock") || Convert.ToBoolean(d["et_lock"]);
        HasTsFallback = d.ContainsKey("has_ts_fallback") && Convert.ToBoolean(d["has_ts_fallback"]);
        TailscaleOk = tsOk;
        D etSt = (NetMode == "easytier" && d.ContainsKey("et_status") && d["et_status"] is D) ? (D)d["et_status"] : null;
        EtRunning = etSt != null && etSt.ContainsKey("running") && Convert.ToBoolean(etSt["running"]);
        EtMode = etSt != null ? S(etSt, "mode") : "";
        EtLabel = etSt != null ? S(etSt, "label") : "";
        string target = (string.IsNullOrEmpty(User) ? "" : (User + "@")) + Hostname + ":" + Port;
        if (NetMode == "easytier") {
            if (EtRunning) {
                Badge = EtMode == "p2p" ? "P2P 已连" : "已连通";
                toneKey = "Good"; tintKey = "GoodBg";
                SidebarSub = string.IsNullOrEmpty(EtLabel) ? ("EasyTier · " + target) : (EtLabel + " · " + target);
            } else {
                Badge = "已就绪";
                toneKey = "Link"; tintKey = "Tint";
                SidebarSub = "EasyTier · " + target;
            }
        } else if (NetMode == "lan") {
            Badge = "局域网";
            toneKey = "Link"; tintKey = "Soft";
            SidebarSub = target;
        } else {
            Badge = "Tailscale";
            toneKey = tsOk ? "Good" : "Link";
            tintKey = tsOk ? "GoodBg" : "Tint";
            SidebarSub = target;
        }
        string modeDesc = NetMode == "easytier"
            ? (HasTsFallback ? "EasyTier+TS备用" : ("EasyTier·" + (EtLock ? "锁单机" : "不限机")))
            : (NetMode == "lan" ? "局域网直连" : "Tailscale");
        if (!string.IsNullOrEmpty(CodeShort)) modeDesc += " · #" + CodeShort;
        string stLine = NetMode == "easytier" ? ("\n状态：" + (string.IsNullOrEmpty(EtLabel) ? "待连接（SSH 自动拉起）" : EtLabel)) : "";
        SidebarTip = "ssh " + Alias + "\n" + target + " · " + modeDesc + stLine + "\n单击跳转「我要连卡」，双击直接打开终端，右键更多操作";
    }
}

public class Desk {
    static string root=AppPaths.AppDir;
    static readonly DateTime Epoch=new DateTime(1970,1,1,0,0,0,DateTimeKind.Utc);
    public static string When(double t,string f="yyyy-MM-dd HH:mm:ss"){return Epoch.AddSeconds(t).ToLocalTime().ToString(f);}
    Window w;
    FileDesk files;
    MonitorDesk monitor;
    string openMonitorTarget;
    HostsDesk hostsDesk;
    BorrowerDesk borrowerDesk;
    TutorialDesk tutorialDesk;
    OnboardingController onboarding;
    DispatcherTimer spotlightTimer;
    int spotlightTicks;
    string adjusting="", gpuAdjusting="", backingUp="";
    bool filtering,filteringLinks,changing,rebuildingTargets,updateForced,updateDownloading,autoUpdateTriggered,tourShowingDemo;
    bool autoResumeEnabled,sessionEnding,quitSent,borrowerTailscaleOk,borrowerBootLoaded,userSwitchedTab,borrowerAutoLanded;
    string selectedImportedAlias="";
    List<ImportedLinkRow> importedLinks=new List<ImportedLinkRow>();
    string updateStatusText="v"+AppPaths.AppVersion+" · 检查更新";
    Action refreshSettingsDialog;
    D latestUpdate;
    D etStatus;
    string etCustomRelay="";
    string selectedTargetId="", pendingNewHostId="", lastEditorGpuSig="";
    bool etRelaysLoaded;
    List<HostConfig> hosts=new List<HostConfig>();
    HashSet<string> available=new HashSet<string>();
    const int MaxMinutes=525600;
    public static string Span(int minutes){
        if(minutes%1440==0)return (minutes/1440)+" 天";
        if(minutes%60==0)return (minutes/60)+" 小时";
        return minutes+" 分钟";
    }
    bool Forever(string id){return E<CheckBox>(id).IsChecked==true;}
    void Page(){
        bool file=!editing&&Radio("FileTab");
        bool mon=!editing&&Radio("MonitorTab");
        bool htab=!editing&&Radio("HostsTab");
        bool btab=!editing&&Radio("BorrowerTab");
        bool gtab=!editing&&Radio("GuideTab");
        Show("Heading",editing);Show("Tabs",!editing);
        Show("Workspace",!file&&!mon&&!htab&&!btab&&!gtab);Show("FilesHost",file);Show("MonitorHost",mon);Show("HostsHost",htab);Show("BorrowerHost",btab);Show("GuideHost",gtab);
        if(file)files.Select(selected);
        if(mon&&borrowerDesk!=null)borrowerDesk.Activate();
        if(monitor!=null)monitor.Activate(mon);
        if(htab&&hostsDesk!=null)hostsDesk.Activate();
        if(btab&&borrowerDesk!=null)borrowerDesk.Activate();
    }
    void OpenTutorial(string role="provider"){
        if(editing)Edit(false);
        E<RadioButton>("GuideTab").IsChecked=true;
        Page();
        if(tutorialDesk!=null)tutorialDesk.SelectRole(role);
    }
    void HideTourDemo(){
        if(!tourShowingDemo)return;
        tourShowingDemo=false;
        Show("TourSendDemo",false);
        if(!editing)Details();
    }
    FrameworkElement ResolveSpotlightTarget(string key){
        switch(key){
            case "hosts_scan": return hostsDesk==null?null:hostsDesk.View.FindName("HostsActionBar") as FrameworkElement;
            case "share_link": return E<FrameworkElement>("SettingsBtnWrap");
            case "create_btn": return E<FrameworkElement>("Create");
            case "send_bar": return tourShowingDemo?E<FrameworkElement>("TourDemoSendBar"):E<FrameworkElement>("SendBar");
            case "files_top": return files==null?null:files.View.FindName("FileTopBar") as FrameworkElement;
            case "monitor_tab": return E<FrameworkElement>("MonitorTab");
            case "borrower_step1": return borrowerDesk==null?null:borrowerDesk.View.FindName("BStep1Card") as FrameworkElement;
            case "borrower_step2": return borrowerDesk==null?null:borrowerDesk.View.FindName("BStep2Card") as FrameworkElement;
            default: return null;
        }
    }
    void NavigateSpotlight(string key){
        if(editing)Edit(false);
        if(key!="auth_after_grant")HideTourDemo();
        if(key=="hosts"){E<RadioButton>("HostsTab").IsChecked=true;Page();}
        else if(key=="auth"){E<RadioButton>("AuthTab").IsChecked=true;Page();}
        else if(key=="auth_after_grant"){
            E<RadioButton>("AuthTab").IsChecked=true;Page();
            Row liveRow=rows.FirstOrDefault(r=>r.Live&&r.HasCode);
            if(liveRow!=null){
                HideTourDemo();
                if(selected==null||selected.Id!=liveRow.Id){
                    Box("Query").Clear();E<RadioButton>("All").IsChecked=true;Filter(liveRow.Id);
                }
            }else{
                tourShowingDemo=true;
                Show("Empty",false);Show("Details",false);Show("Editor",false);Show("TourSendDemo",true);
            }
            E<ScrollViewer>("Workspace").ScrollToTop();
            w.UpdateLayout();
        }
        else if(key=="files"){E<RadioButton>("FileTab").IsChecked=true;Page();}
        else if(key=="borrower_top"||key=="borrower_bot"){
            E<RadioButton>("BorrowerTab").IsChecked=true;Page();
            w.UpdateLayout();
            var sc=borrowerDesk==null?null:borrowerDesk.View.FindName("BorrowerScroll") as ScrollViewer;
            if(sc!=null){
                if(key=="borrower_top")sc.ScrollToTop();
                else sc.ScrollToBottom();
            }
        }
    }
    void ClearShareSpotlight(){
        if(spotlightTimer!=null){spotlightTimer.Stop();spotlightTimer=null;}
        var wrap=E<Border>("SettingsBtnWrap");
        if(wrap!=null){wrap.BorderBrush=Brushes.Transparent;wrap.Background=Brushes.Transparent;}
        var call=E<FrameworkElement>("ShareCallout");
        if(call!=null)call.Visibility=Visibility.Collapsed;
    }
    void HighlightShareLink(){
        ClearShareSpotlight();
        var wrap=E<Border>("SettingsBtnWrap");
        var call=E<FrameworkElement>("ShareCallout");
        if(wrap==null)return;
        spotlightTicks=0;
        wrap.BorderBrush=Appearance.Paint("Primary");
        wrap.Background=Appearance.Paint("Soft");
        if(call!=null)call.Visibility=Visibility.Visible;
        Status("← 点左下角「设置」→「分享本机（Tailscale）」即可在浏览器定位本机并分享给借用人！");
        spotlightTimer=new DispatcherTimer{Interval=TimeSpan.FromMilliseconds(420)};
        spotlightTimer.Tick+=(s,e)=>{
            spotlightTicks++;
            if(spotlightTicks>=14){ClearShareSpotlight();return;}
            wrap.BorderBrush=Appearance.Paint(spotlightTicks%2==0?"Primary":"SelectedEdge");
            wrap.Background=Appearance.Paint(spotlightTicks%2==0?"Soft":"Selected");
        };
        spotlightTimer.Start();
    }
    List<Row> rows=new List<Row>();
    Row selected;
    string laststate="",reopening="",replacing="";
    bool editingLive;
    bool FromRecord {get{return reopening!=""||replacing!="";}}
    const string RotateHint="开通成功后旧码永久失效，原设备绑定和备用通道不再沿用。请将新码发给目标设备导入。";
    bool busy=true,editing,quitting,failed,waiting,exiting,modeSwitching;
    Process proc;
    TrayHost tray;
    JavaScriptSerializer json=new JavaScriptSerializer {MaxJsonLength=16777216};
    DispatcherTimer timer;
    T E<T>(string k) where T:class {return (T)w.FindName(k);}
    TextBox Box(string k){return E<TextBox>(k);}
    TextBlock Txt(string k){return E<TextBlock>(k);}
    Button Btn(string k){return E<Button>(k);}
    bool Radio(string k){return E<RadioButton>(k).IsChecked==true;}
    void Show(string k,bool show){E<FrameworkElement>(k).Visibility=show?Visibility.Visible:Visibility.Collapsed;}
    void Status(string t){Txt("Status").Text=t;Txt("Status").ToolTip=t;}
    void On(string k,Action a){Btn(k).Click+=(s,e)=>{try{a();}catch(Exception ex){Alert(ex.Message);}};}
    void Alert(string t){if(tray!=null&&!w.IsVisible)tray.Reveal();Appearance.Prompt(w,"GPU 共享管理器",t);}
    bool Ask(string t,string action="确认",bool danger=false){return Appearance.Prompt(w,"请确认操作",t,action,danger);}
    void ChangeAppearance(bool save,string hueOverride=null,bool? darkOverride=null){
        string hue=string.IsNullOrEmpty(hueOverride)?Appearance.Hue:hueOverride;
        bool dark=darkOverride.HasValue?darkOverride.Value:Forever("Dark");
        var sideDark=E<CheckBox>("Dark");
        if(sideDark!=null&&sideDark.IsChecked!=dark)sideDark.IsChecked=dark;
        Appearance.Set(w,hue,dark);
        filtering=true;
        try{E<ListBox>("Records").Items.Refresh();}finally{filtering=false;}
        filteringLinks=true;
        try{E<ListBox>("ImportedLinks").Items.Refresh();}finally{filteringLinks=false;}
        if(editing)Enable();else Details();
        if(monitor!=null)monitor.RefreshTheme();
        if(hostsDesk!=null)hostsDesk.SetHosts(hosts,AppPaths.DataDir);
        if(borrowerDesk!=null)borrowerDesk.RefreshTheme();
        if(onboarding!=null)onboarding.RefreshTheme();
        UpdateVersionBadge();
        if(refreshSettingsDialog!=null)refreshSettingsDialog();
        if(save)try{Appearance.Save();}catch(Exception e){Alert("已切换外观，但未能保存偏好。"+e.Message);}
    }
    void UpdateVersionBadge(){
        var dot=E<System.Windows.Shapes.Ellipse>("UpdateDot");
        var ver=Txt("VersionTag");
        var verBtn=Btn("VersionBtn");
        var btn=Btn("SettingsBtn");
        bool hasUpd=latestUpdate!=null&&latestUpdate.ContainsKey("has_update")&&Convert.ToBoolean(latestUpdate["has_update"]);
        string lat=hasUpd&&latestUpdate.ContainsKey("latest")?Convert.ToString(latestUpdate["latest"]):"";
        if(dot!=null){
            dot.Visibility=hasUpd?Visibility.Visible:Visibility.Collapsed;
            dot.Fill=Appearance.Paint(updateForced?"Danger":"Link");
        }
        if(ver!=null){
            if(updateDownloading){
                ver.Text="下载中…";
                ver.FontWeight=FontWeights.SemiBold;
                ver.Foreground=Appearance.Paint("Link");
            }else if(hasUpd){
                ver.Text=updateForced?"需更新":"有更新";
                ver.FontWeight=FontWeights.SemiBold;
                ver.Foreground=Appearance.Paint(updateForced?"Danger":"Link");
            }else{
                ver.Text="v"+AppPaths.AppVersion;
                ver.FontWeight=FontWeights.Normal;
                ver.Foreground=Appearance.Paint("Muted");
            }
        }
        if(verBtn!=null){
            verBtn.IsEnabled=!updateDownloading;
            if(hasUpd&&!updateDownloading){
                verBtn.Background=Appearance.Paint(updateForced?"DangerBg":"Tint");
                verBtn.BorderBrush=Appearance.Paint(updateForced?"DangerEdge":"SelectedEdge");
                verBtn.Padding=new Thickness(8,0,8,0);
                verBtn.ToolTip="发现新版本"+(string.IsNullOrEmpty(lat)?"":(" v"+lat))+"，点击直接打开更新弹窗";
            }else{
                verBtn.Background=Brushes.Transparent;
                verBtn.BorderBrush=Brushes.Transparent;
                verBtn.Padding=new Thickness(6,0,6,0);
                verBtn.ToolTip=updateDownloading?"正在下载更新安装包，请稍候…":("当前版本 v"+AppPaths.AppVersion+"，点击检查更新");
            }
        }
        if(btn!=null){
            btn.ToolTip="外观、开机自启、自动恢复、Tailscale 分享与更新（"+updateStatusText+"）";
        }
        if(refreshSettingsDialog!=null)refreshSettingsDialog();
    }
    void SendQuit(string reason,int waitMs){
        if(quitSent)return;
        quitSent=true;
        quitting=true;
        timer.Stop();
        files.Stop();
        if(monitor!=null)monitor.Stop();
        if(proc!=null&&!proc.HasExited){
            try{Send(new{op="quit",reason=reason});}catch{}
            try{proc.StandardInput.Close();}catch{}
            if(waitMs>0){
                try{proc.WaitForExit(waitMs);}catch{}
            }
        }
    }
    public void HandleSessionEnding(){
        sessionEnding=true;
        SendQuit("system_shutdown",3500);
    }
    public void HandleUpgradeQuit(){
        if(quitting)return;
        Status("收到升级程序请求，正在保存当前状态并退出以完成原地更新…");
        SendQuit("upgrade",5000);
        try{w.Close();}catch{}
    }
    void OpenSettingsDialog(){
        ClearShareSpotlight();
        var dialog=new Window{
            Title="设置",
            Owner=w,
            ShowInTaskbar=false,
            WindowStartupLocation=WindowStartupLocation.CenterOwner,
            SizeToContent=SizeToContent.Height,
            Width=468,
            ResizeMode=ResizeMode.NoResize,
            FontFamily=w.FontFamily,
            FontSize=14
        };
        dialog.SetResourceReference(Window.BackgroundProperty,"Surface");
        dialog.SetResourceReference(Window.ForegroundProperty,"Ink");
        dialog.SourceInitialized+=(s,e)=>Appearance.Frame(dialog);

        var rootPanel=new StackPanel{Margin=new Thickness(24,20,24,20)};

        var head=new DockPanel{Margin=new Thickness(0,0,0,4)};
        var verBadge=new TextBlock{Text="v"+AppPaths.AppVersion,FontSize=12.5,VerticalAlignment=VerticalAlignment.Center};
        verBadge.SetResourceReference(TextBlock.ForegroundProperty,"Muted");
        DockPanel.SetDock(verBadge,Dock.Right);
        head.Children.Add(verBadge);
        head.Children.Add(new TextBlock{Text="设置",FontSize=19,FontWeight=FontWeights.SemiBold});
        rootPanel.Children.Add(head);

        Func<string,TextBlock> secTitle=label=>{
            var tb=new TextBlock{Text=label,FontSize=12,FontWeight=FontWeights.SemiBold,Margin=new Thickness(2,14,0,6)};
            tb.SetResourceReference(TextBlock.ForegroundProperty,"Muted");
            return tb;
        };
        Func<UIElement,Border> card=inner=>{
            var b=new Border{CornerRadius=new CornerRadius(11),BorderThickness=new Thickness(1),Padding=new Thickness(14,12,14,12),Child=inner};
            b.SetResourceReference(Border.BackgroundProperty,"Inset");
            b.SetResourceReference(Border.BorderBrushProperty,"Line");
            return b;
        };
        Func<Border> divider=()=>{
            var d=new Border{Height=1,Margin=new Thickness(0,10,0,10)};
            d.SetResourceReference(Border.BackgroundProperty,"Line");
            return d;
        };
        var switchStyle=(Style)w.FindResource("ToggleSwitch");
        var swatchStyle=(Style)w.FindResource("Swatch");
        var btnStyle=(Style)w.FindResource(typeof(Button));

        // 1. 外观
        rootPanel.Children.Add(secTitle("外观"));
        var appearBody=new StackPanel();
        var hueRow=new DockPanel();
        var swatches=new StackPanel{Orientation=Orientation.Horizontal,VerticalAlignment=VerticalAlignment.Center};
        var hueBtns=new Dictionary<string,RadioButton>();
        var hueDefs=new[]{
            Tuple.Create("Blue","海蓝","#2672E4"),
            Tuple.Create("Orange","暖橙","#E5691E"),
            Tuple.Create("Purple","紫罗兰","#7857E6")
        };
        foreach(var hd in hueDefs){
            string key=hd.Item1;
            var rb=new RadioButton{
                GroupName="SettingsColors",
                ToolTip=hd.Item2,
                Style=swatchStyle,
                Background=new SolidColorBrush((Color)ColorConverter.ConvertFromString(hd.Item3)),
                IsChecked=(Appearance.Hue==key),
                Margin=new Thickness(2,0,0,0)
            };
            rb.Click+=(s,e)=>ChangeAppearance(true,key,null);
            hueBtns[key]=rb;
            swatches.Children.Add(rb);
        }
        DockPanel.SetDock(swatches,Dock.Right);
        hueRow.Children.Add(swatches);
        hueRow.Children.Add(new TextBlock{Text="主题色",FontSize=13.5,FontWeight=FontWeights.SemiBold,VerticalAlignment=VerticalAlignment.Center});
        appearBody.Children.Add(hueRow);
        appearBody.Children.Add(divider());
        var darkRow=new DockPanel();
        var dlgDark=new CheckBox{Style=switchStyle,IsChecked=Appearance.Dark};
        dlgDark.Click+=(s,e)=>ChangeAppearance(true,null,dlgDark.IsChecked==true);
        DockPanel.SetDock(dlgDark,Dock.Right);
        darkRow.Children.Add(dlgDark);
        darkRow.Children.Add(new TextBlock{Text="深色模式",FontSize=13.5,FontWeight=FontWeights.SemiBold,VerticalAlignment=VerticalAlignment.Center});
        appearBody.Children.Add(darkRow);
        rootPanel.Children.Add(card(appearBody));

        // 2. 启动与后台
        rootPanel.Children.Add(secTitle("启动与后台"));
        var bootBody=new StackPanel();

        var autoStartRow=new DockPanel();
        var autoStartChk=new CheckBox{Style=switchStyle,IsChecked=Autostart.IsEnabled(),VerticalAlignment=VerticalAlignment.Top,Margin=new Thickness(10,2,0,0)};
        var autoStartHint=new TextBlock{
            Text="登录 Windows 时静默最小化到系统托盘，持续后台显卡监控。",
            FontSize=12,TextWrapping=TextWrapping.Wrap,Margin=new Thickness(0,3,0,0)
        };
        autoStartHint.SetResourceReference(TextBlock.ForegroundProperty,"Muted");
        autoStartChk.Click+=(s,e)=>{
            bool want=autoStartChk.IsChecked==true;
            try{
                Autostart.SetEnabled(want);
                Status(want?"已开启开机自启（登录后将静默最小化到系统托盘）。":"已关闭开机自启。");
            }catch(Exception ex){
                autoStartChk.IsChecked=!want;
                Alert("设置开机自启失败："+ex.Message);
            }
        };
        DockPanel.SetDock(autoStartChk,Dock.Right);
        autoStartRow.Children.Add(autoStartChk);
        var autoStartText=new StackPanel();
        autoStartText.Children.Add(new TextBlock{Text="开机自动启动",FontSize=13.5,FontWeight=FontWeights.SemiBold});
        autoStartText.Children.Add(autoStartHint);
        autoStartRow.Children.Add(autoStartText);
        bootBody.Children.Add(autoStartRow);

        bootBody.Children.Add(divider());

        var resumeRow=new DockPanel();
        var resumeChk=new CheckBox{Style=switchStyle,IsChecked=autoResumeEnabled,VerticalAlignment=VerticalAlignment.Top,Margin=new Thickness(10,2,0,0)};
        var resumeHint=new TextBlock{
            Text="默认开启。关机、重启或异常退出后按原期限恢复。升级时即使关闭此项也会尝试恢复。已撤销、已到期或彻底退出的授权除外。",
            FontSize=12,TextWrapping=TextWrapping.Wrap,Margin=new Thickness(0,3,0,0)
        };
        resumeHint.SetResourceReference(TextBlock.ForegroundProperty,"Muted");
        resumeChk.Click+=(s,e)=>{
            bool want=resumeChk.IsChecked==true;
            autoResumeEnabled=want;
            try{
                Send(new{op="set_settings",auto_resume=want});
                Status(want?"已开启「启动时自动恢复未关闭的授权」（仅限未过期且非手动关闭的授权）。":"已关闭启动时自动恢复授权。");
            }catch(Exception ex){
                autoResumeEnabled=!want;
                resumeChk.IsChecked=!want;
                Alert("保存设置失败："+ex.Message);
            }
        };
        DockPanel.SetDock(resumeChk,Dock.Right);
        resumeRow.Children.Add(resumeChk);
        var resumeText=new StackPanel();
        resumeText.Children.Add(new TextBlock{Text="启动时自动恢复未关闭的授权",FontSize=13.5,FontWeight=FontWeights.SemiBold});
        resumeText.Children.Add(resumeHint);
        resumeRow.Children.Add(resumeText);
        bootBody.Children.Add(resumeRow);
        rootPanel.Children.Add(card(bootBody));

        // 3. 快捷与关于
        rootPanel.Children.Add(secTitle("快捷与关于"));
        var aboutBody=new StackPanel();

        var shareRow=new DockPanel();
        var shareBtn=new Button{Content="打开控制台 ↗",Style=btnStyle,Height=30,Padding=new Thickness(12,0,12,0),FontSize=12.5,VerticalAlignment=VerticalAlignment.Center};
        shareBtn.Click+=(s,e)=>OpenUrl(TailscaleShareUrl());
        DockPanel.SetDock(shareBtn,Dock.Right);
        shareRow.Children.Add(shareBtn);
        var shareText=new StackPanel{VerticalAlignment=VerticalAlignment.Center};
        shareText.Children.Add(new TextBlock{Text="分享本机（Tailscale）",FontSize=13.5,FontWeight=FontWeights.SemiBold});
        var shareSub=new TextBlock{Text="事前锁单机或作为 EasyTier 备用通道时使用",FontSize=12,Margin=new Thickness(0,2,10,0)};
        shareSub.SetResourceReference(TextBlock.ForegroundProperty,"Muted");
        shareText.Children.Add(shareSub);
        shareRow.Children.Add(shareText);
        aboutBody.Children.Add(shareRow);

        aboutBody.Children.Add(divider());

        var updRow=new DockPanel();
        var updBtn=new Button{Content="检查更新",Style=btnStyle,Height=30,Padding=new Thickness(12,0,12,0),FontSize=12.5,VerticalAlignment=VerticalAlignment.Center};
        updBtn.Click+=(s,e)=>{
            bool hasKnown=latestUpdate!=null&&latestUpdate.ContainsKey("has_update")&&Convert.ToBoolean(latestUpdate["has_update"]);
            if(hasKnown&&!updateDownloading){
                dialog.Close();
                w.Dispatcher.BeginInvoke(new Action(()=>CheckUpdateManual()));
            }else{
                CheckUpdateManual();
            }
        };
        DockPanel.SetDock(updBtn,Dock.Right);
        updRow.Children.Add(updBtn);
        var updText=new StackPanel{VerticalAlignment=VerticalAlignment.Center};
        updText.Children.Add(new TextBlock{Text="版本更新",FontSize=13.5,FontWeight=FontWeights.SemiBold});
        var updSub=new TextBlock{Text=updateStatusText,FontSize=12,Margin=new Thickness(0,2,10,0)};
        updSub.SetResourceReference(TextBlock.ForegroundProperty,"Muted");
        updText.Children.Add(updSub);
        updRow.Children.Add(updText);
        aboutBody.Children.Add(updRow);

        aboutBody.Children.Add(divider());

        var ghRow=new DockPanel();
        var ghBtn=new Button{Content="GitHub ↗",Style=btnStyle,Height=30,Padding=new Thickness(12,0,12,0),FontSize=12.5,VerticalAlignment=VerticalAlignment.Center};
        ghBtn.Click+=(s,e)=>OpenUrl("https://github.com/"+AppPaths.GitHubRepo);
        DockPanel.SetDock(ghBtn,Dock.Right);
        ghRow.Children.Add(ghBtn);
        var ghText=new StackPanel{VerticalAlignment=VerticalAlignment.Center};
        ghText.Children.Add(new TextBlock{Text="开源主页",FontSize=13.5,FontWeight=FontWeights.SemiBold});
        var ghSub=new TextBlock{Text=AppPaths.GitHubRepo,FontSize=12,Margin=new Thickness(0,2,10,0)};
        ghSub.SetResourceReference(TextBlock.ForegroundProperty,"Muted");
        ghText.Children.Add(ghSub);
        ghRow.Children.Add(ghText);
        aboutBody.Children.Add(ghRow);
        rootPanel.Children.Add(card(aboutBody));

        var footer=new StackPanel{Orientation=Orientation.Horizontal,HorizontalAlignment=HorizontalAlignment.Right,Margin=new Thickness(0,16,0,0)};
        var doneBtn=new Button{Content="完成",IsCancel=true,Style=(Style)w.FindResource("primary"),MinWidth=84,Height=34};
        footer.Children.Add(doneBtn);
        rootPanel.Children.Add(footer);
        dialog.Content=rootPanel;

        Action syncDlg=()=>{
            Appearance.Frame(dialog);
            foreach(var kv in hueBtns)kv.Value.IsChecked=(Appearance.Hue==kv.Key);
            dlgDark.IsChecked=Appearance.Dark;
            resumeChk.IsChecked=autoResumeEnabled;
            updSub.Text=updateStatusText;
            bool hasUpd=latestUpdate!=null&&latestUpdate.ContainsKey("has_update")&&Convert.ToBoolean(latestUpdate["has_update"]);
            updSub.SetResourceReference(TextBlock.ForegroundProperty,hasUpd?(updateForced?"Danger":"Link"):"Muted");
            updBtn.Content=updateDownloading?"下载中…":hasUpd?"查看并更新":"检查更新";
            updBtn.IsEnabled=!updateDownloading;
        };
        syncDlg();
        refreshSettingsDialog=syncDlg;
        dialog.Closed+=(s,e)=>{if(refreshSettingsDialog==syncDlg)refreshSettingsDialog=null;};
        dialog.ShowDialog();
    }
    string Find(string mask){return Directory.GetFiles(root,mask).First();}
    void Locate(string path){if(!File.Exists(path))throw new IOException("文件不存在，请检查授权是否已经结束。"); Process.Start("explorer.exe","/select,\""+path+"\"");}
    static string TailscaleShareUrl(){
        try{
            var psi=new ProcessStartInfo("tailscale.exe","ip -4"){UseShellExecute=false,CreateNoWindow=true,RedirectStandardOutput=true,RedirectStandardError=true};
            using(var p=Process.Start(psi)){
                string line=p.StandardOutput.ReadLine()??"";
                p.WaitForExit(2500);
                string ip=line.Trim();
                if(System.Text.RegularExpressions.Regex.IsMatch(ip,@"^100\.\d{1,3}\.\d{1,3}\.\d{1,3}$"))
                    return "https://login.tailscale.com/admin/machines?q="+ip;
            }
        }catch{}
        return "https://login.tailscale.com/admin/machines";
    }
    static void OpenUrl(string url){Process.Start(new ProcessStartInfo(url){UseShellExecute=true});}
    void Copy(string text,string message){SafeClipboard.CopyText(w,text,Status,message,"复制内容");}
    HostConfig FindHost(string id){return hosts.FirstOrDefault(h=>h.Id==id);}
    HostConfig SelectedTargetHost(){return FindHost(selectedTargetId);}
    string TargetName(){var h=SelectedTargetHost();return h==null?"":h.Id;}

    public Desk() {
        Appearance.Load();
        using(var stream=Assembly.GetExecutingAssembly().GetManifestResourceStream("desktop.xaml"))
            w=(Window)XamlReader.Load(stream);
        w.MaxHeight=Math.Max(640,SystemParameters.WorkArea.Height);
        w.Height=Math.Min(w.Height,w.MaxHeight);
        w.Width=Math.Min(w.Width,SystemParameters.WorkArea.Width);
        w.SourceInitialized+=(s,e)=>Appearance.Frame(w);
        E<CheckBox>("Dark").IsChecked=Appearance.Dark;
        E<CheckBox>("Dark").Click+=(s,e)=>ChangeAppearance(true);
        files=new FileDesk(w);
        E<ContentControl>("FilesHost").Content=files.View;
        monitor=new MonitorDesk(w);
        E<ContentControl>("MonitorHost").Content=monitor.View;
        hostsDesk=new HostsDesk(w, Send, hostId => Edit(true, null, hostId));
        E<ContentControl>("HostsHost").Content=hostsDesk.View;
        borrowerDesk=new BorrowerDesk(w, Send, Status, ()=>OpenTutorial("borrower"));
        E<ContentControl>("BorrowerHost").Content=borrowerDesk.View;
        tutorialDesk=new TutorialDesk(
            w, Status,
            ()=>OpenUrl(TailscaleShareUrl()),
            ()=>{HighlightShareLink();if(onboarding!=null)onboarding.OpenAt("tailscale_share",0,true);},
            ()=>{E<RadioButton>("HostsTab").IsChecked=true;Page();},
            ()=>{if(available.Count>0)Edit(true);else{E<RadioButton>("HostsTab").IsChecked=true;Page();Status("请先在「主机管理」扫描并添加至少一台 GPU 服务器，然后再新建授权。");}},
            ()=>{E<RadioButton>("BorrowerTab").IsChecked=true;Page();},
            ()=>{if(onboarding!=null)onboarding.Open();},
            role=>{if(onboarding!=null)onboarding.StartTour(role);}
        );
        E<ContentControl>("GuideHost").Content=tutorialDesk.View;
        onboarding=new OnboardingController(
            w,
            ResolveSpotlightTarget,
            NavigateSpotlight,
            active=>{if(!active)HideTourDemo();if(monitor!=null)monitor.SetVisible(!active&&w.IsVisible);},
            ()=>OpenUrl(TailscaleShareUrl()),
            ()=>{SafeClipboard.CopyImage(w,TutorialDesk.RenderBorrowerShareCard(),Status,"已复制高清「借用人 1 步连卡引导图」到剪贴板，可直接微信 / QQ 粘贴发送！");},
            ()=>{if(hosts.Count==0){E<RadioButton>("HostsTab").IsChecked=true;Page();}else{E<RadioButton>("AuthTab").IsChecked=true;Page();}},
            ()=>{if(hosts.Count==0){E<RadioButton>("HostsTab").IsChecked=true;Page();}else{E<RadioButton>("AuthTab").IsChecked=true;Page();}},
            ()=>{E<RadioButton>("BorrowerTab").IsChecked=true;Page();},
            OpenTutorial
        );
        foreach(string id in new[]{"AuthTab","FileTab","MonitorTab","HostsTab","BorrowerTab","GuideTab"}){
            E<RadioButton>(id).Checked+=(s,e)=>Page();
            E<RadioButton>(id).Click+=(s,e)=>{userSwitchedTab=true;};
        }
        w.IsVisibleChanged+=(s,e)=>{if(monitor!=null)monitor.SetVisible(w.IsVisible);};
        Btn("Create").IsEnabled=false;
        ToolTipService.SetShowOnDisabled(Btn("Create"),true);
        UpdateVersionBadge();
        E<CheckBox>("Forever").Click+=(s,e)=>Enable();
        On("GoHosts",()=>{userSwitchedTab=true;E<RadioButton>("HostsTab").IsChecked=true;Page();});
        On("GoBorrower",()=>{userSwitchedTab=true;E<RadioButton>("BorrowerTab").IsChecked=true;Page();});
        On("GoGuide",()=>{userSwitchedTab=true;OpenTutorial(hosts.Count==0?"provider":"provider");});
        On("SettingsBtn",OpenSettingsDialog);
        On("VersionBtn",CheckUpdateManual);
        Txt("HostSummary").MouseLeftButtonUp+=(s,e)=>{
            if(editing)return;
            userSwitchedTab=true;
            if(hosts.Count==0&&importedLinks.Count>0){E<RadioButton>("BorrowerTab").IsChecked=true;Page();}
            else{E<RadioButton>("HostsTab").IsChecked=true;Page();}
        };
        On("OpenShareGuide",()=>{if(onboarding!=null)onboarding.OpenAt("tailscale_share",0,true);});
        On("Adjust",OpenAdjust);
        On("AdjustGpus",OpenGpuAdjust);
        On("BackupChannelBtn",OpenBackupChannel);
        On("BackupOpenShare",()=>OpenUrl(TailscaleShareUrl()));
        On("BackupRefreshPeers",LoadBackupPeers);
        On("DismissBackup",CloseBackup);
        On("ApplyBackup",ApplyBackupTs);
        E<ComboBox>("BackupPeerCombo").SelectionChanged+=(s,e)=>UpdateBackupPeerHint();
        On("Hour",()=>Box("ExtraMinutes").Text="60");
        On("Day",()=>Box("ExtraMinutes").Text="1440");
        On("Week",()=>Box("ExtraMinutes").Text="10080");
        On("DismissAdjust",CloseAdjust);
        On("ApplyAdjust",ApplyAdjust);
        On("DismissGpuAdjust",CloseGpuAdjust);
        On("ApplyGpuAdjust",ApplyGpuAdjust);
        Box("ExtraMinutes").TextChanged+=(s,e)=>EstimateChange();
        E<CheckBox>("AdjustForever").Click+=(s,e)=>EstimateChange();
        On("OpenShare",()=>OpenUrl(TailscaleShareUrl()));
        On("RefreshPeers",LoadPeers);
        On("RenamePeer",RenameSelectedPeer);
        On("RefreshLan",LoadPeers);
        On("RefreshEtRelays",()=>LoadEasyTierInfo(true));
        On("SetCustomRelay",EditCustomRelay);
        On("EtUnbindBtn",UnbindEasyTierDevice);
        On("EtToggleLockBtn",ToggleEasyTierLock);
        On("GpuAllBtn",()=>{
            foreach(var cb in E<WrapPanel>("GpuPanel").Children.OfType<CheckBox>())cb.IsChecked=true;
            Enable();
        });
        On("GpuOneBtn",()=>{
            var cbs=E<WrapPanel>("GpuPanel").Children.OfType<CheckBox>().ToList();
            for(int i=0;i<cbs.Count;i++)cbs[i].IsChecked=(i==0);
            Enable();
        });
        On("Create",()=>Edit(true));
        On("Reopen",()=>DirectRestore(false));
        On("EditRestore",()=>OpenReopen(false,false));
        On("EditResources",()=>OpenReopen(false,true));
        On("EditStorage",()=>OpenReopen(false,true));
        On("ReplaceCode",()=>OpenReopen(true,false));
        On("RetryResume",()=>DirectRestore(true));
        On("Cancel",()=>{Send(new {op="cancel"}); Edit(false);});
        On("CancelTop",()=>{Send(new {op="cancel"}); Edit(false);});
        On("EditLeaseMeta",EditSelectedLeaseMeta);
        On("RenameLeaseDevice",RenameSelectedLeaseDevice);
        w.PreviewKeyDown+=(s,e)=>{
            if(e.Key==Key.Escape&&editing
               &&E<FrameworkElement>("OnboardingOverlay").Visibility!=Visibility.Visible
               &&E<FrameworkElement>("SpotlightLayer").Visibility!=Visibility.Visible){
                Send(new {op="cancel"});
                Edit(false);
                e.Handled=true;
            }
        };
        On("Confirm",Grant);
        On("CopyCode",()=>RequestCode("copy"));
        E<ComboBox>("WorkChoice").SelectionChanged+=(s,e)=>{if(editing)Enable();};
        On("CopyPaths",()=>Copy(selected.Paths,"已复制该次授权在组机上的实际目录，仅供机主找回文件。"));
        On("CopyID",()=>Copy(selected.Id,"已复制授权编号。"));
        On("Revoke",()=>Remove(false));
        On("Remove",()=>Remove(true));
        On("GoBorrowerSidebarBtn",()=>{if(!editing){E<RadioButton>("BorrowerTab").IsChecked=true;Page();}});
        E<ListBox>("Records").SelectionChanged+=(s,e)=>{
            if(!editing&&!filtering){
                selected=E<ListBox>("Records").SelectedItem as Row;
                if(selected!=null){
                    filteringLinks=true;
                    try{E<ListBox>("ImportedLinks").SelectedItem=null;}finally{filteringLinks=false;}
                    if(!Radio("AuthTab")&&!Radio("FileTab")){userSwitchedTab=true;E<RadioButton>("AuthTab").IsChecked=true;Page();}
                }
                Details();
            }
        };
        E<ListBox>("Records").PreviewMouseLeftButtonUp+=(s,e)=>{
            if(editing)return;
            var lbi=FindVisualParent<ListBoxItem>(e.OriginalSource as DependencyObject);
            if(lbi!=null&&lbi.DataContext is Row){
                filteringLinks=true;
                try{E<ListBox>("ImportedLinks").SelectedItem=null;}finally{filteringLinks=false;}
                if(!Radio("AuthTab")&&!Radio("FileTab")){userSwitchedTab=true;E<RadioButton>("AuthTab").IsChecked=true;Page();}
            }
        };
        var linkList=E<ListBox>("ImportedLinks");
        linkList.SelectionChanged+=(s,e)=>{
            if(!editing&&!filteringLinks){
                var item=linkList.SelectedItem as ImportedLinkRow;
                if(item!=null)OpenImportedLink(item);
            }
        };
        linkList.PreviewMouseLeftButtonUp+=(s,e)=>{
            if(editing)return;
            var lbi=FindVisualParent<ListBoxItem>(e.OriginalSource as DependencyObject);
            if(lbi!=null&&lbi.DataContext is ImportedLinkRow){
                OpenImportedLink((ImportedLinkRow)lbi.DataContext);
            }
        };
        linkList.MouseDoubleClick+=(s,e)=>{
            if(editing||borrowerDesk==null)return;
            var lbi=FindVisualParent<ListBoxItem>(e.OriginalSource as DependencyObject);
            if(lbi!=null&&lbi.DataContext is ImportedLinkRow){
                var item=(ImportedLinkRow)lbi.DataContext;
                OpenImportedLink(item);
                borrowerDesk.OpenTerminal(item.Alias);
            }
        };
        linkList.ContextMenu=new ContextMenu();
        linkList.ContextMenuOpening+=(s,e)=>{
            var lbi=FindVisualParent<ListBoxItem>(e.OriginalSource as DependencyObject);
            if(lbi==null||!(lbi.DataContext is ImportedLinkRow)){e.Handled=true;return;}
            var item=(ImportedLinkRow)lbi.DataContext;
            var cm=linkList.ContextMenu;
            cm.Items.Clear();
            var miTerm=new MenuItem{Header="打开终端 (ssh "+item.Alias+")"};
            miTerm.Click+=(s2,e2)=>{if(borrowerDesk!=null)borrowerDesk.OpenTerminal(item.Alias);};
            cm.Items.Add(miTerm);
            string edLbl=borrowerDesk==null?"":borrowerDesk.EditorLabel;
            if(!string.IsNullOrEmpty(edLbl)){
                var miEd=new MenuItem{Header="用 "+edLbl+" 打开"};
                miEd.Click+=(s2,e2)=>{if(borrowerDesk!=null)borrowerDesk.OpenEditor(item.Alias);};
                cm.Items.Add(miEd);
            }
            var miTest=new MenuItem{Header="查卡 & 空间"};
            miTest.Click+=(s2,e2)=>{OpenImportedLink(item);if(borrowerDesk!=null)borrowerDesk.TestLink(item.Alias);};
            cm.Items.Add(miTest);
            var miMon=new MenuItem{Header="在显卡监控中查看"};
            miMon.Click+=(s2,e2)=>{
                if(editing)return;
                if(monitor!=null&&monitor.SelectLink(item.Alias)){E<RadioButton>("MonitorTab").IsChecked=true;Page();}
                else{OpenImportedLink(item);}
            };
            cm.Items.Add(miMon);
            var miCopy=new MenuItem{Header="复制 ssh 命令"};
            miCopy.Click+=(s2,e2)=>SafeClipboard.CopyText(w,"ssh "+item.Alias,Status,"已复制命令：ssh "+item.Alias,"SSH 连接命令");
            cm.Items.Add(miCopy);
        };
        Box("Query").TextChanged+=(s,e)=>Filter();
        foreach(string id in new[]{"All","Active","Past"})E<RadioButton>(id).Checked+=(s,e)=>Filter();
        Box("Minutes").TextChanged+=(s,e)=>Enable();
        Box("Who").TextChanged+=(s,e)=>Enable();
        Box("Purpose").TextChanged+=(s,e)=>{Show("PurposeHint",Box("Purpose").Text.Length==0); Enable();};
        Box("LanPeer").TextChanged+=(s,e)=>Enable();
        foreach(string id in new[]{"MemoryQuota","CpuQuota"})E<ComboBox>(id).SelectionChanged+=(s,e)=>Enable();
        E<RadioButton>("ModeEasyTier").Checked+=(s,e)=>ModeChanged();
        E<RadioButton>("ModeTailscale").Checked+=(s,e)=>ModeChanged();
        E<RadioButton>("ModeLan").Checked+=(s,e)=>ModeChanged();
        E<CheckBox>("EtLockDevice").Click+=(s,e)=>{UpdateEasyTierHint();Enable();};
        E<ComboBox>("EtRelayCombo").SelectionChanged+=(s,e)=>{if(!modeSwitching)Enable();};
        E<ComboBox>("PeerDevice").SelectionChanged+=(s,e)=>PeerDeviceChanged();
        E<ComboBox>("LanBind").SelectionChanged+=(s,e)=>{if(!modeSwitching)Enable();};
        timer=new DispatcherTimer {Interval=TimeSpan.FromMilliseconds(600)};
        timer.Tick+=(s,e)=>{if(!w.IsVisible)return;if(editing)Enable();else {Clock();EstimateChange();}};
        timer.Start();
        w.Closing+=(s,e)=>{
            if(failed||quitting||sessionEnding||(tray!=null&&tray.IsSessionEnding))return;
            if(tray!=null&&tray.HideInstead(e))return;
            if(files.Working){e.Cancel=true;Alert("文件操作尚未完成。可在授权详情中单独撤销授权。");return;}
            int count=rows.Count(r=>r.Live);
            if(busy||waiting||exiting){e.Cancel=true;Alert("正在处理授权，请等待操作完成。");}
            else if(count>0){
                e.Cancel=true;
                if(Ask("退出会撤销本窗口内全部 "+count+" 条有效授权，断开连接并停止任务（组机已有工作目录会保留）。\n如要继续授权，请点“取消”，再点 × 收到托盘。\n\n确定全部撤销并退出吗？","全部撤销并退出",true)){
                    exiting=true; Send(new{op="revoke_all"});Status("正在收回全部授权…");
                }
            }
            else if(rows.Any(r=>!r.Closed)&&!Ask("组机状态待核实。退出后，下次启动会重试收回。确认退出？"))e.Cancel=true;
        };
        w.Closed+=(s,e)=>{
            SendQuit(sessionEnding?"system_shutdown":"exit",sessionEnding?3500:1500);
            if(Application.Current!=null)try{Application.Current.Shutdown();}catch{}
        };
    }

    static string HostGpuSig(HostConfig h){
        if(h==null)return "";
        return h.Id+"|"+string.Join(",",h.EnabledGpus)+"|"+string.Join(",",h.Inventory.Select(g=>g.Index+"="+g.Name+":"+g.MemMib));
    }

    void RebuildTargetPills(string preferId=null){
        var panel=E<WrapPanel>("TargetPills");
        string keep=!string.IsNullOrEmpty(preferId)?preferId:selectedTargetId;
        HostConfig chosen=hosts.FirstOrDefault(h=>h.Id==keep&&(FromRecord||available.Contains(h.Id)))
            ??hosts.FirstOrDefault(h=>available.Contains(h.Id))
            ??hosts.FirstOrDefault();
        selectedTargetId=chosen==null?"":chosen.Id;
        rebuildingTargets=true;
        try{
            panel.Children.Clear();
            foreach(var host in hosts){
                var h=host;
                bool avail=available.Contains(h.Id);
                bool active=h.Id==selectedTargetId;
                string gcnt=h.EnabledGpus.Count<h.GpuCount?(h.EnabledGpus.Count+"/"+h.GpuCount+"卡"):(h.EnabledGpus.Count+"卡");
                var rb=new RadioButton{
                    GroupName="EditHost",
                    Height=31,
                    Content=h.Label+"  ("+gcnt+")"+(avail?"":" · 占用中"),
                    IsChecked=active,
                    IsEnabled=!FromRecord&&avail,
                    Opacity=avail?1:.45,
                    Margin=new Thickness(0,0,4,2),
                    ToolTip=h.DropdownLabel
                };
                rb.Checked+=(s,e)=>{
                    if(rebuildingTargets)return;
                    selectedTargetId=h.Id;
                    UpdateTargetHeader(h);
                    TargetChanged();
                };
                panel.Children.Add(rb);
            }
            var wrap=E<FrameworkElement>("TargetPillsWrap");
            wrap.IsEnabled=!FromRecord;
            wrap.Opacity=FromRecord ? 0.75:1;
            UpdateTargetHeader(chosen);
        }finally{rebuildingTargets=false;}
    }

    void UpdateTargetHeader(HostConfig h){
        Txt("TargetCountBadge").Text=FromRecord?"（沿用原主机）":(hosts.Count>1?("共 "+hosts.Count+" 台，点击切换"):"共 "+hosts.Count+" 台");
        Txt("TargetMeta").Text=h==null?"":("TCP "+h.Port+(string.IsNullOrEmpty(h.SshHost)?"":("  ·  SSH "+h.SshHost)));
    }

    void RebuildEditorGpus(HostConfig h, HashSet<int> prechecked=null){
        var panel=E<WrapPanel>("GpuPanel");
        panel.Children.Clear();
        lastEditorGpuSig=HostGpuSig(h);
        Txt("GpuTitle").Text=h==null?"显卡权限   ·   可多选":("显卡权限   ·   "+h.Label+"（开放 "+h.EnabledGpus.Count+" 卡，可多选）");
        Show("GpuQuickBar",h!=null&&h.EnabledGpus.Count>=2);
        if(h==null)return;
        var pool=h.EnabledGpus;
        for(int k=0;k<pool.Count;k++){
            int idx=pool[k];
            bool check=prechecked!=null?prechecked.Contains(idx):(pool.Count<=2||k==0);
            var cb=new CheckBox{
                Tag=idx,
                Content=h.GpuDisplay(idx),
                IsChecked=check,
                VerticalContentAlignment=VerticalAlignment.Center,
                Margin=new Thickness(0,4,16,4)
            };
            cb.Click+=(s,e)=>Enable();
            panel.Children.Add(cb);
        }
    }

    void RebuildEditorExtraDirs(HostConfig h, HashSet<string> prechecked=null){
        var panel=E<WrapPanel>("ExtraDirsPanel");
        panel.Children.Clear();
        bool has=h!=null&&h.ExtraDirs.Count>0;
        Show("ExtraDirsSection",has);
        if(!has)return;
        foreach(var ed in h.ExtraDirs){
            var cb=new CheckBox{
                Tag=ed,
                Content=ed.CheckLabel,
                IsChecked=prechecked!=null&&prechecked.Contains(ed.Id),
                VerticalContentAlignment=VerticalAlignment.Center,
                Margin=new Thickness(0,4,16,4),
                ToolTip="远端路径："+ed.Path+(ed.RequireMount?"（已启用独立挂载盘校验）":"")
            };
            cb.Click+=(s,e)=>Enable();
            panel.Children.Add(cb);
        }
    }

    List<ExtraDirConfig> SelectedExtraDirs(){
        return E<WrapPanel>("ExtraDirsPanel").Children.OfType<CheckBox>()
            .Where(c=>c.IsChecked==true).Select(c=>(ExtraDirConfig)c.Tag).ToList();
    }

    void RequestCode(string action){
        if(selected==null)return;
        if(!selected.HasCode){Alert("该条旧版历史记录未生成加密连接码，请新建授权。");return;}
        Send(new {op="get_code",unit=selected.Id,action=action});
    }

    void OnCodeReady(D m){
        string action=Convert.ToString(m["action"]);
        string tok=Convert.ToString(m["token"]);
        string short4=m.ContainsKey("short4")?Convert.ToString(m["short4"]):"";

        if(action=="auto_copy"){
            if(SafeClipboard.TrySetText(tok, new System.Windows.Interop.WindowInteropHelper(w).Handle)){
                Status("已开通并自动复制加密连接码 (#"+short4+")！直接去微信 / QQ 按 Ctrl+V 发给对方即可。");
            }else{
                Status("已开通！请点「复制连接码」发给对方，对方点「一键导入」即可连上。");
            }
            return;
        }
        Copy(tok,"已复制加密连接码 (#"+short4+")！微信 / QQ 粘贴发给对方，对方点「一键导入」即可直连。");
    }

    void CheckUpdateManual(){
        if(updateDownloading){Status("正在下载更新安装包，请稍候…");return;}
        if(latestUpdate!=null&&latestUpdate.ContainsKey("has_update")&&Convert.ToBoolean(latestUpdate["has_update"])){
            ShowUpdateDialog(latestUpdate);
            return;
        }
        updateStatusText="正在检查更新…";
        UpdateVersionBadge();
        Send(new {op="check_update",manual=true});
    }

    void ShowUpdateDialog(D info){
        string latest=Convert.ToString(info["latest"]);
        bool force=info.ContainsKey("force")&&Convert.ToBoolean(info["force"]);
        string reason=info.ContainsKey("force_reason")?Convert.ToString(info["force_reason"]):"";
        string msg=info.ContainsKey("message")?Convert.ToString(info["message"]):"";
        string notes=info.ContainsKey("release_notes")?Convert.ToString(info["release_notes"]):"";
        string url=info.ContainsKey("installer_url")?Convert.ToString(info["installer_url"]):"";
        string sha=info.ContainsKey("installer_sha256")?Convert.ToString(info["installer_sha256"]):"";
        string fname=info.ContainsKey("installer_name")?Convert.ToString(info["installer_name"]):("GPUShareManager-Setup-v"+latest+".exe");
        string relUrl=info.ContainsKey("release_url")?Convert.ToString(info["release_url"]):("https://github.com/"+AppPaths.GitHubRepo+"/releases");

        var body=new StringBuilder();
        body.AppendLine("当前版本：v"+AppPaths.AppVersion+"    →    最新版本：v"+latest);
        if(force&&!string.IsNullOrEmpty(reason))body.AppendLine("\n[必须升级] "+reason);
        if(!string.IsNullOrEmpty(msg))body.AppendLine("\n"+msg);
        if(!string.IsNullOrEmpty(notes))body.AppendLine("\n更新内容：\n"+notes);
        body.AppendLine("\n覆盖安装会自动完整保留你的 data\\ 配置与历史记录，不会丢失主机与授权历史。");
        int liveCount=rows.Count(r=>r.Live);
        if(liveCount>0){
            body.AppendLine("\n当前有 "+liveCount+" 条生效中的授权：原地更新期间会短暂重启管理程序（约数秒），重启新版后会自动按原连接码与剩余时长恢复这些授权（工作目录保留，对方重连即可继续）。");
        }else if(importedLinks.Count>0){
            body.AppendLine("\n已导入的 "+importedLinks.Count+" 个 GPU 连接与正在使用的 SSH / VS Code 终端均不受影响，更新期间无需关闭终端。");
        }

        string title=force?"发现必须安装的版本更新":"发现新版本 v"+latest;
        if(!string.IsNullOrEmpty(url)){
            string okLabel=liveCount>0?"立即更新并自动恢复":"下载并安装更新";
            if(Appearance.Prompt(w,title,body.ToString(),okLabel,force)){
                updateDownloading=true;
                updateStatusText="正在下载 v"+latest+"…";
                UpdateVersionBadge();
                Status("正在下载安装包到 data\\updates\\ 并校验 SHA256…");
                Send(new {op="download_update",url=url,filename=fname,sha256=sha});
            }
        }else{
            if(Appearance.Prompt(w,title,body.ToString(),"打开发布页下载",force)){
                OpenUrl(relUrl);
            }
        }
    }

    void Edit(bool yes,Row previous=null,string preferHostId=null,bool rotate=false,bool liveEdit=false){
        CloseAdjust();
        CloseGpuAdjust();
        CloseBackup();
        if(yes&&updateForced){
            if(latestUpdate!=null)ShowUpdateDialog(latestUpdate);
            else Alert("当前版本需要升级后才能继续创建新授权。");
            return;
        }
        if(yes&&hosts.Count==0){
            Alert("尚未配置任何 GPU 主机，请先在「主机管理」扫描并添加主机。");
            E<RadioButton>("HostsTab").IsChecked=true;Page();
            return;
        }
        editing=yes;
        editingLive=liveEdit;
        replacing=rotate?previous.Id:"";
        Show("WorkChoice",previous!=null&&!rotate);
        Btn("Confirm").Content=liveEdit?"保存并重连":rotate?"重开新授权":previous!=null?"修改并恢复":"确认开通";
        bool fresh=previous==null||rotate;
        reopening=fresh?"":previous.Id;
        E<CheckBox>("Forever").IsEnabled=!liveEdit;
        modeSwitching=true;
        try{
            string prevMode=fresh?"easytier":previous.NetMode;
            E<RadioButton>("ModeEasyTier").IsChecked=prevMode=="easytier";
            E<RadioButton>("ModeTailscale").IsChecked=prevMode=="tailscale";
            E<RadioButton>("ModeLan").IsChecked=prevMode=="lan";
            E<CheckBox>("EtLockDevice").IsChecked=fresh||previous.EtLockDevice;
            Show("ModeSwitch",fresh);
            Show("EasyTierPanel",prevMode=="easytier"&&fresh);
            Show("TailscalePanel",prevMode=="tailscale"&&fresh);
            Show("LanPanel",prevMode=="lan"&&fresh);
        }finally{modeSwitching=false;}
        E<RadioButton>("AuthTab").IsChecked=true;Page();
        E<CheckBox>("Forever").IsChecked=false;
        foreach(string id in new[]{"Query","Records","Filters"})E<FrameworkElement>(id).IsEnabled=!yes;
        Show("Create",!yes);Show("CancelTop",yes);Show("Editor",yes);
        Box("Who").Clear();Box("Minutes").Text="120";Box("Purpose").Clear();Box("LanPeer").Clear();
        E<ComboBox>("MemoryQuota").SelectedIndex=2;E<ComboBox>("CpuQuota").SelectedIndex=2;
        string wantHost=previous!=null?previous.Target:
            (!string.IsNullOrEmpty(preferHostId)?preferHostId:
            (!string.IsNullOrEmpty(pendingNewHostId)&&available.Contains(pendingNewHostId)?pendingNewHostId:null));
        if(yes&&previous==null)pendingNewHostId="";
        RebuildTargetPills(wantHost);
        TargetChanged();
        E<RadioButton>("Personal").IsChecked=true;
        if(yes){
            Show("Details",false);Show("Empty",false);Show("PeerFields",fresh);Show("ReopenBanner",previous!=null);
            Txt("Heading").Text=rotate?"重开新授权":liveEdit?"调整资源与工作目录":previous==null?"新建授权":"修改并恢复";
            Txt("RequestGuide").Text="沿用原连接码与 SSH 别名。确认后开启新的使用时段，对方无需重新导入。";
            Status("选定主机与显卡后点「确认开通」，将自动复制加密连接码。");
            if(fresh){LoadEasyTierInfo(false);LoadPeers();ModeChanged();}
            else Status("沿用原连接码，无需重新导入。");
            if(liveEdit)Txt("RequestGuide").Text="保存会断开当前连接并停止任务。重新开通后沿用原连接码和原截止时间。";
            Enable();
            E<ScrollViewer>("Workspace").ScrollToTop();
            w.Dispatcher.BeginInvoke(DispatcherPriority.Loaded,new Action(()=>{
                var sv=E<ScrollViewer>("Workspace");
                if(sv!=null)sv.ScrollToTop();
            }));
        }
        else {Filter();Status("仅管理本机创建的授权");}
    }

    void DirectRestore(bool retry){
        Row r=selected;
        if(r==null||!r.Closed||r.Archived||busy||waiting||updateForced||!CanReopen(r))return;
        waiting=true;busy=true;
        Send(new {op="grant_direct",target=r.Target,source=r.Id,restore_saved=true,retry_resume=retry});
        Status("正在恢复原授权、设备绑定和工作目录…");
        Details();
    }

    void OpenReopen(bool rotate,bool live){
        Row r=selected;
        if(r==null||r.Archived||busy||waiting||updateForced||!available.Contains(r.Target))return;
        if(live?(!r.Live||r.Changing):(!r.Closed||(!rotate&&!CanReopen(r))))return;
        Edit(true,r,null,rotate,live);
        var work=E<ComboBox>("WorkChoice");
        work.Items.Clear();
        if(!rotate){
            work.Items.Add(new ComboBoxItem{Tag=r.Id,Content="沿用当前目录 · "+r.WorkspacePath});
            foreach(var old in rows.Where(x=>x.Archived&&x.Target==r.Target&&x.Fp==r.Fp&&!string.IsNullOrEmpty(r.Fp)
                &&(!x.Raw.ContainsKey("workspace_owner")||DictStr(x.Raw,"workspace_owner")==r.Profile))){
                work.Items.Add(new ComboBoxItem{Tag=old.Id,Content="历史 · "+When(old.Start,"yyyy-MM-dd")+" · "+old.WorkspacePath});
            }
            work.Items.Add(new ComboBoxItem{Tag="new",Content="新建独立工作目录（保留旧目录）"});
            work.SelectedIndex=0;
        }
        Box("Who").Text=r.Who;Box("Purpose").Text=r.Purpose;
        E<RadioButton>("External").IsChecked=r.Role=="外借";
        E<RadioButton>("Personal").IsChecked=r.Role!="外借";
        int minutes=r.Raw["minutes"]!=null?Convert.ToInt32(r.Raw["minutes"]):0;
        if(r.Unlimited||minutes<=0){E<CheckBox>("Forever").IsChecked=true;Box("Minutes").Text="120";}
        else{E<CheckBox>("Forever").IsChecked=false;Box("Minutes").Text=Math.Min(minutes,MaxMinutes).ToString();}
        var prevCards=new HashSet<int>();
        foreach(string p in r.RawGpus.Split(',')){int idx;if(int.TryParse(p.Trim(),out idx))prevCards.Add(idx);}
        RebuildEditorGpus(SelectedTargetHost(),prevCards);
        var prevExtraIds=new HashSet<string>(r.ExtraDirs.Select(x=>x.Id));
        RebuildEditorExtraDirs(SelectedTargetHost(),rotate?new HashSet<string>():prevExtraIds);
        foreach(string field in new[]{"MemoryQuota","CpuQuota"}){
            string key=field=="MemoryQuota"?"memory":"cpu";
            string tag=r.Raw.ContainsKey(key)?Convert.ToString(r.Raw[key]):key=="memory"?"8":"2";
            var quota=E<ComboBox>(field);
            quota.SelectedItem=quota.Items.OfType<ComboBoxItem>().FirstOrDefault(item=>object.Equals(item.Tag,tag));
        }
        Enable();
    }

    bool CanReopen(Row r){
        if(!available.Contains(r.Target)||string.IsNullOrEmpty(r.Profile))return false;
        if(r.NetMode=="easytier")return !rows.Any(x=>!x.Closed&&x.Profile==r.Profile&&x.Target==r.Target);
        return !rows.Any(x=>!x.Closed&&r.Peer==x.Peer&&r.Target==x.Target);
    }

    string SelectedNetMode(){
        if(reopening!="")return selected!=null?selected.NetMode:"tailscale";
        if(Radio("ModeEasyTier"))return "easytier";
        if(Radio("ModeLan"))return "lan";
        return "tailscale";
    }

    void ModeChanged(){
        if(modeSwitching||!editing)return;
        string nm=SelectedNetMode();
        Show("EasyTierPanel",reopening==""&&nm=="easytier");
        Show("TailscalePanel",reopening==""&&nm=="tailscale");
        Show("LanPanel",reopening==""&&nm=="lan");
        if(nm=="easytier"){
            Txt("RequestGuide").Text="EasyTier 免装跨网：借用人免注册账号、免装组网软件、免点 Share 链接，复制一串加密连接码直接粘贴即连！";
            E<RadioButton>("External").IsChecked=true;
            if(!etRelaysLoaded)LoadEasyTierInfo(false);
            UpdateEasyTierHint();
        }else if(nm=="lan"){
            Txt("RequestGuide").Text="局域网直连（同校园网 / 实验室 / VPN）：对方免装 Tailscale，开通后自动复制加密连接码发给对方即可。";
            if(E<ComboBox>("LanBind").Items.Count==0)LoadPeers();
        }else{
            Txt("RequestGuide").Text="Tailscale 事前强锁单机：直接选择目标设备（本人或已共享设备），开通后自动复制加密连接码发给对方即可。";
            if(E<ComboBox>("PeerDevice").Items.Count==0)LoadPeers();
            else PeerDeviceChanged();
        }
        if(replacing!="")Txt("RequestGuide").Text=RotateHint;
        Enable();
    }

    void LoadEasyTierInfo(bool refresh){
        if(proc==null||proc.HasExited)return;
        Txt("EtStatusText").Text=refresh?"正在测速国内公益节点与自定义中转…":"正在加载 EasyTier 通道与中转节点…";
        Send(new {op="easytier_info",refresh=refresh});
    }

    void UpdateEasyTierHint(){
        bool ready=etStatus!=null&&etStatus.ContainsKey("ready")&&Convert.ToBoolean(etStatus["ready"]);
        bool locked=E<CheckBox>("EtLockDevice").IsChecked==true;
        string readyTxt=ready?"✓ 内置 EasyTier 引擎已就绪":"⚡ 首次开通将自动下载 EasyTier 引擎 (~15MB)";
        string lockTxt=locked
            ?"已开启单机锁：借用人首次连上即自动绑定其电脑，其他人使用同码会被拦截并告警。"
            :"已关闭单机锁：任何拿到连接码的设备均可接入（适合本人多台设备共用一码）。";
        Txt("EtStatusText").Text=readyTxt+"   ·   "+lockTxt;
    }

    void EditCustomRelay(){
        string cur=etCustomRelay??"";
        string prompt="可填写你自己的国内云服务器 EasyTier 中转地址（独享满速，不走公益节点），例如：\n  tcp://你的公网IP:11010\n\n留空点保存可清除自定义中转，恢复自动测速选国内公益节点：";
        string next=Appearance.AskText(w,"配置自定义 EasyTier 中转节点",prompt,cur,"保存并测速",160,!string.IsNullOrEmpty(cur));
        if(next==null)return;
        Txt("EtStatusText").Text="正在保存并测速自定义中转节点…";
        Send(new {op="easytier_set_config",custom_relay=next.Trim(),preferred_relay=string.IsNullOrWhiteSpace(next)?"auto":next.Trim()});
    }

    void UnbindEasyTierDevice(){
        Row r=selected;
        if(r==null||!r.Live||(r.NetMode!="easytier"&&r.BackupMode!="easytier"))return;
        if(!Ask("确定重置授权「"+r.Who+"」的单设备绑定吗？\n\n将立即断开当前已绑定的「"+r.EtBoundName+"」，之后下一台使用原连接码接入的电脑会自动成为新的锁定设备。","重置设备绑定",true))return;
        Send(new {op="easytier_unbind",unit=r.Id});
        Status("已重置单设备绑定，等待新设备接入…");
    }

    void ToggleEasyTierLock(){
        Row r=selected;
        if(r==null||!r.Live||(r.NetMode!="easytier"&&r.BackupMode!="easytier"))return;
        bool next=!r.EtLockDevice;
        string msg=next
            ?"开启单设备锁定后，仅允许已绑定设备（或下一台首次连入的设备）使用该连接码，其他设备将被拦截。"
            :"关闭单设备锁定后，持有该连接码的多台设备均可接入（仍受显卡/目录隔离与有效期限制）。";
        if(!Ask(msg+"\n\n确认切换吗？",next?"开启单机锁":"关闭单机锁",!next))return;
        Send(new {op="easytier_set_lock",unit=r.Id,lock_device=next});
        Status(next?"已开启该授权的单设备锁定。":"已关闭该授权的单设备锁定。");
    }

    void LoadPeers(){
        if(proc==null||proc.HasExited)return;
        string keepId="";
        var curItem=E<ComboBox>("PeerDevice").SelectedItem as ComboBoxItem;
        var curD=curItem==null?null:curItem.Tag as D;
        if(curD!=null&&curD.ContainsKey("id"))keepId=Convert.ToString(curD["id"]);
        Txt("PeerStatusText").Text="正在读取 Tailscale 设备与本机网卡…";
        Send(new {op="list_peers",selected_peer_id=keepId});
        Enable();
    }

    static string DictStr(D d,string key){return (d!=null&&d.ContainsKey(key)&&d[key]!=null)?Convert.ToString(d[key]):"";}

    void RenameSelectedPeer(){
        var item=E<ComboBox>("PeerDevice").SelectedItem as ComboBoxItem;
        var d=item==null?null:item.Tag as D;
        if(d==null){Alert("请先在下拉框中选择一台 Tailscale 设备。");return;}
        string pid=DictStr(d,"id");
        string ip=DictStr(d,"ip");
        string curAlias=DictStr(d,"alias");
        string ownerLbl=DictStr(d,"owner_label");
        string hostNm=DictStr(d,"host_name");
        string lastWho=DictStr(d,"last_who");
        string initial=!string.IsNullOrEmpty(curAlias)?curAlias:(!string.IsNullOrEmpty(lastWho)?lastWho:(!string.IsNullOrEmpty(hostNm)?hostNm:""));
        string info="设备 IP："+ip;
        if(!string.IsNullOrEmpty(ownerLbl))info+="\nTailscale 账号："+ownerLbl;
        else if(!string.IsNullOrEmpty(hostNm))info+="\n原主机名："+hostNm;
        else info+="\n（Tailscale 未返回对方邮箱/设备名，设置本地别名后以后即可一眼分辨）";
        info+="\n\n请输入好记的别名（如「张三笔记本」「实验室台式机」）：";
        string next=Appearance.AskText(w,"给 Tailscale 设备设别名",info,initial,"保存别名",32,!string.IsNullOrEmpty(curAlias));
        if(next==null)return;
        Send(new {op="set_device_alias",peer_id=pid,alias=next});
        Status(next==""?"已清除该设备别名。":"已保存设备别名：「"+next+"」（保存在 data\\device_aliases.json）。");
    }

    void RenameSelectedLeaseDevice(){
        Row r=selected;
        if(r==null||r.Archived||!r.CanRenameDevice)return;
        string curAlias=r.DeviceAlias;
        string info="当前设备："+r.Device+"\n别名仅保存在本地 data\\device_aliases.json（清空可恢复默认设备名）。";
        string next=Appearance.AskText(w,"修改设备别名",info,string.IsNullOrEmpty(curAlias)?r.Who:curAlias,"保存别名",32,!string.IsNullOrEmpty(curAlias));
        if(next==null)return;
        Send(new {op="set_device_alias",unit=r.Id,alias=next});
        Status(next==""?"已清除该设备别名。":"已保存设备别名：「"+next+"」。");
    }

    void EditSelectedLeaseMeta(){
        Row r=selected;
        if(r==null||r.Archived)return;
        var dlg=new Window{
            Title="编辑授权备注",Owner=w,ShowInTaskbar=false,WindowStartupLocation=WindowStartupLocation.CenterOwner,
            SizeToContent=SizeToContent.Height,Width=440,ResizeMode=ResizeMode.NoResize,
            Background=Appearance.Paint("Surface"),Foreground=Appearance.Paint("Ink"),
            FontFamily=w.FontFamily,FontSize=13.5
        };
        dlg.SourceInitialized+=(s,e)=>Appearance.Frame(dlg);
        var root=new StackPanel{Margin=new Thickness(24,20,24,20)};
        root.Children.Add(new TextBlock{Text="编辑使用人 / 用途备注",FontSize=17,FontWeight=FontWeights.SemiBold});
        root.Children.Add(new TextBlock{Text=r.HostLabel+"   ·   "+r.Id+"（仅更新本地显示记录，不影响运行中的连接）",Foreground=Appearance.Paint("Muted"),FontSize=12,TextWrapping=TextWrapping.Wrap,Margin=new Thickness(0,5,0,14)});
        root.Children.Add(new TextBlock{Text="使用人 / 备注名（1-32 字）",FontWeight=FontWeights.SemiBold,Margin=new Thickness(0,0,0,5)});
        var tbWho=new TextBox{Text=r.Who??"",MaxLength=32,Height=36,Margin=new Thickness(0,0,0,12)};
        root.Children.Add(tbWho);
        root.Children.Add(new TextBlock{Text="用途说明（可选，最多 100 字）",FontWeight=FontWeights.SemiBold,Margin=new Thickness(0,0,0,5)});
        var tbPurp=new TextBox{Text=r.Purpose??"",MaxLength=100,Height=36,Margin=new Thickness(0,0,0,16)};
        root.Children.Add(tbPurp);
        var btns=new StackPanel{Orientation=Orientation.Horizontal,HorizontalAlignment=HorizontalAlignment.Right};
        var cancel=new Button{Content="取消",IsCancel=true,Style=(Style)w.FindResource(typeof(Button)),MinWidth=74,Margin=new Thickness(0,0,10,0)};
        var save=new Button{Content="保存",IsDefault=true,Style=(Style)w.FindResource("primary"),MinWidth=86};
        save.Click+=(s,e)=>{
            if(string.IsNullOrWhiteSpace(tbWho.Text)){
                Appearance.Prompt(dlg,"提示","使用人 / 备注名不能为空。");
                return;
            }
            dlg.DialogResult=true;
        };
        btns.Children.Add(cancel);btns.Children.Add(save);
        root.Children.Add(btns);
        dlg.Content=root;
        dlg.Loaded+=(s,e)=>{tbWho.Focus();tbWho.SelectAll();};
        if(dlg.ShowDialog()==true){
            Send(new {op="rename_lease",unit=r.Id,who=tbWho.Text.Trim(),purpose=tbPurp.Text.Trim()});
        }
    }

    void PeerDeviceChanged(){
        if(modeSwitching||!editing||reopening!=""||SelectedNetMode()!="tailscale")return;
        var item=E<ComboBox>("PeerDevice").SelectedItem as ComboBoxItem;
        if(item==null){Txt("PeerStatusText").Text="未选择目标设备";Enable();return;}
        var d=item.Tag as D;
        if(d!=null){
            string sugWho=DictStr(d,"suggested_who");
            string detail=DictStr(d,"detail_line");
            string nm=DictStr(d,"display_name");
            if(string.IsNullOrEmpty(nm))nm=DictStr(d,"name");
            string ip=DictStr(d,"ip");
            bool isSelf=d.ContainsKey("is_self")&&Convert.ToBoolean(d["is_self"]);
            bool on=d.ContainsKey("online")&&Convert.ToBoolean(d["online"]);
            E<RadioButton>("Personal").IsChecked=isSelf;
            E<RadioButton>("External").IsChecked=!isSelf;
            if(isSelf){E<CheckBox>("Forever").IsChecked=true;}
            else{E<CheckBox>("Forever").IsChecked=false;if(Box("Minutes").Text.Trim()=="")Box("Minutes").Text="120";}
            Box("Who").Text=sugWho;
            Txt("PeerStatusText").Text=!string.IsNullOrEmpty(detail)
                ?detail
                :((isSelf?"[本人同账号设备] ":"[已共享外部设备] ")+nm+"  ·  "+ip+"  ·  "+(on?"在线":"离线（开通仍可提前生成连接码）"));
        }
        Enable();
    }

    void TargetChanged(){
        var h=SelectedTargetHost();
        RebuildEditorGpus(h);
        RebuildEditorExtraDirs(h,null);
        Enable();
    }

    void Availability(){
        string prevHost=selectedTargetId;
        RebuildTargetPills();
        if(editing){
            var cur=SelectedTargetHost();
            string sig=HostGpuSig(cur);
            if(prevHost!=selectedTargetId){
                TargetChanged();
            }else if(sig!=lastEditorGpuSig){
                var checkedGpus=new HashSet<int>(E<WrapPanel>("GpuPanel").Children.OfType<CheckBox>().Where(c=>c.IsChecked==true).Select(c=>(int)c.Tag));
                RebuildEditorGpus(cur,checkedGpus.Count>0?checkedGpus:null);
            }
        }
        var busyHosts=hosts.Where(h=>!available.Contains(h.Id)).Select(h=>h.Label).ToList();
        string note=hosts.Count==0?"尚未配置主机，请先在「主机管理」扫描导入 SSH 服务器。":
            busyHosts.Count==hosts.Count?"所有已配置主机正由其他管理器实例负责。":
            busyHosts.Count>0?(string.Join("、",busyHosts)+" 正由其他管理器负责，释放后将自动接管。"):"";
        Txt("TargetHint").Text=note;Show("TargetHint",note!="");

        Txt("HostSummary").Text=hosts.Count==0
            ?(importedLinks.Count>0?("已导入 "+importedLinks.Count+" 个 GPU 连接"):"尚未配置主机 · 点主机管理导入")
            :string.Join("  /  ",hosts.Take(3).Select(h=>h.ShortSummary))+(hosts.Count>3?" …":"");
        var tipLines=hosts.Select(h=>h.Label+" · "+h.CardLine).ToList();
        if(importedLinks.Count>0)tipLines.Add("已导入连接："+string.Join("、",importedLinks.Select(l=>l.Alias)));
        Txt("HostSummary").ToolTip=tipLines.Count>0?string.Join("\n",tipLines):null;

        var availPorts=hosts.Where(h=>available.Contains(h.Id)).Select(h=>h.Port.ToString()).ToList();
        Txt("Endpoint").Text=hosts.Count==0
            ?(importedLinks.Count>0?("已导入 "+importedLinks.Count+" 个 GPU 连接"):"未配置主机 · 请打开「主机管理」")
            :availPorts.Count==0?"等待释放主机锁"
            :"EasyTier / Tailscale   ·   TCP "+string.Join(" / ",availPorts);
        Txt("Endpoint").ToolTip=hosts.Count==0&&importedLinks.Count>0?"已导入 "+importedLinks.Count+" 个 GPU 连接，可在左侧点击或前往「我要连卡」直接使用。":note;
        bool showOnboarding=hosts.Count==0&&rows.Count==0;
        Show("GoHosts",showOnboarding);
        Show("GoBorrower",showOnboarding);
    }

    public static string CardName(string ids){return "GPU "+ids.Replace(",",", ");}
    string Cards(){
        return string.Join(",",E<WrapPanel>("GpuPanel").Children.OfType<CheckBox>()
            .Where(c=>c.IsChecked==true).Select(c=>(int)c.Tag).OrderBy(x=>x).Select(x=>x.ToString()));
    }
    public static string ResourceText(int mem,int cores,List<ExtraDirConfig> extras) {
        string dirTxt=(extras==null||extras.Count==0)?"仅主工作目录":
            extras.Count==1?("主目录 + 附加("+extras[0].DisplayName+")"):
            ("主目录 + "+extras.Count+" 个附加目录");
        return (mem==0?"系统内存不限制":mem+" GiB 系统内存")+"   ·   "+
               (cores==0?"CPU 不限制":cores+" 核 CPU")+"   ·   "+dirTxt;
    }
    int Quota(string id){return int.Parse((string)((ComboBoxItem)E<ComboBox>(id).SelectedItem).Tag);}

    void Enable(){
        var h=SelectedTargetHost();
        bool forever=Forever("Forever");
        Box("Minutes").IsEnabled=!forever&&!editingLive;
        Box("Minutes").Opacity=forever?0.4:1;
        int m=0;bool good=forever||(int.TryParse(Box("Minutes").Text,out m)&&m>0&&m<=MaxMinutes);
        string ws=h==null?"目标主工作根目录":h.WorkspaceRoot;
        var pickedExtras=SelectedExtraDirs();
        Txt("MainDirBadge").Text="主工作目录（"+ws+"/）已默认开启";
        Txt("StorageNote").Text=pickedExtras.Count>0
            ?("对方首次连接时除主目录（"+ws+"/）外，还将额外开放 "+pickedExtras.Count+" 个附加目录："+
              string.Join("、",pickedExtras.Select(e=>e.DisplayName+" ("+e.Path+")"))+
              "。若附加目录可供组机其他用户读写，请勿存放敏感文件。")
            :("对方首次连接时在 "+ws+"/ 下新建独立主目录；未访问则不建目录。");
        Txt("StorageNote").Foreground=Appearance.Paint(pickedExtras.Count>0?"Warning":"Body");
        Txt("Estimate").Text=Cards()==""?"请至少选择一张显卡":forever?"不过期   ·   需手动撤销，管理器须保持在线":good?"预计截止    "+DateTime.Now.AddMinutes(m).ToString("yyyy-MM-dd  HH:mm:ss"):"有效期为 1 至 525600 分钟，或勾选不过期";
        var choice=E<ComboBox>("WorkChoice").SelectedItem as ComboBoxItem;
        if(reopening!=""&&choice!=null&&Convert.ToString(choice.Tag)!="new"){
            Txt("MainDirBadge").Text="沿用已保存的工作目录";
            Txt("StorageNote").Text="复用所选目录内的文件。仅挂载已勾选的附加目录，取消勾选不会删除文件。";
        }
        if(editingLive)Txt("Estimate").Text="按原授权截止时间恢复，不延长有效期。";
        bool okHost=h!=null&&available.Contains(h.Id)&&!updateForced;
        string nm=SelectedNetMode();
        bool hasPeer=E<ComboBox>("PeerDevice").SelectedItem!=null;
        Btn("RenamePeer").IsEnabled=reopening==""&&nm=="tailscale"&&hasPeer;
        bool okPeer=reopening!=""||(nm=="easytier"?true:(nm=="lan"?(E<ComboBox>("LanBind").SelectedItem!=null):hasPeer));
        bool okWho=Box("Who").Text.Trim()!=""||nm=="lan"||nm=="easytier";
        Btn("Confirm").IsEnabled=okHost&&okPeer&&good&&Cards()!=""&&!busy&&okWho&&
            E<ComboBox>("MemoryQuota").SelectedItem!=null&&E<ComboBox>("CpuQuota").SelectedItem!=null;
    }

    void Grant(){
        var h=SelectedTargetHost();
        if(h==null)throw new Exception("请选择目标主机。");
        string netMode=SelectedNetMode();
        string peerIp="", lanBind="", peerDesc="", etRelay="auto";
        bool etLock=E<CheckBox>("EtLockDevice").IsChecked==true;
        if(reopening==""){
            if(netMode=="easytier"){
                var rItem=E<ComboBox>("EtRelayCombo").SelectedItem as ComboBoxItem;
                etRelay=rItem!=null?Convert.ToString(rItem.Tag):"auto";
                string rDisp=rItem!=null?Convert.ToString(rItem.Content):"自动选最快国内公益节点";
                peerDesc="EasyTier 免装跨网（"+(etLock?"首次连上锁单机":"不限设备")+" · "+rDisp+"）";
            }else if(netMode=="lan"){
                var bItem=E<ComboBox>("LanBind").SelectedItem as ComboBoxItem;
                if(bItem==null)throw new Exception("请先选择本机局域网网卡 IP。");
                lanBind=Convert.ToString(bItem.Tag);
                peerIp=Box("LanPeer").Text.Trim();
                peerDesc="局域网直连（中转 "+lanBind+"，来源 "+(peerIp==""?"同局域网设备":peerIp)+"）";
            }else{
                var pItem=E<ComboBox>("PeerDevice").SelectedItem as ComboBoxItem;
                var d=pItem==null?null:pItem.Tag as D;
                if(d==null)throw new Exception("请先选择目标 Tailscale 设备（如看不到对方设备，请先分享本机并让对方点 Accept invite 后点「刷新设备」）。");
                peerIp=DictStr(d,"ip");
                string disp=DictStr(d,"display_name");
                if(string.IsNullOrEmpty(disp))disp=DictStr(d,"name");
                string own=DictStr(d,"owner_label");
                peerDesc=disp+((!string.IsNullOrEmpty(own)&&!disp.Contains(own))?(" · "+own):"")+" ("+peerIp+")";
            }
        }else if(selected!=null){
            netMode=selected.NetMode;
            etLock=selected.EtLockDevice;
            peerDesc=selected.Device+" ("+selected.Peer+")";
        }
        string role=Radio("Personal")?"自用":"外借";
        string who=Box("Who").Text.Trim();
        if(who==""&&netMode=="lan")who="局域网设备";
        if(who==""&&netMode=="easytier")who="EasyTier 借用人";
        string purpose=Box("Purpose").Text.Trim();
        if(purpose=="")purpose=role=="自用"?"自用":"共享使用";
        bool unlimited=Forever("Forever");
        int minutes=unlimited?0:int.Parse(Box("Minutes").Text);string ids=Cards();if(ids=="")return;
        int memory=Quota("MemoryQuota"),cpu=Quota("CpuQuota");
        var pickedExtras=SelectedExtraDirs();
        var pickedIds=pickedExtras.Select(e=>e.Id).ToArray();
        string msg=ResourceText(memory,cpu,pickedExtras)+"\n";
        if(pickedExtras.Count>0) msg+="已选附加目录："+string.Join("、",pickedExtras.Select(e=>e.DisplayName+" ("+e.Path+")"))+"。\n";
        msg+=replacing!=""?RotateHint+"\n":reopening!=""?"沿用原连接码，对方已导入的别名可直接重连。\n":
            "默认生成防篡改加密连接码（GPU-KEY-V1），开通后将自动复制到剪贴板。\n";
        var choice=E<ComboBox>("WorkChoice").SelectedItem as ComboBoxItem;
        string workspaceId=reopening!=""&&choice!=null?Convert.ToString(choice.Tag):"";
        if(reopening!="")msg+=Convert.ToString(choice.Content)+"\n";
        if(editingLive)msg+="保存会断开当前连接并停止运行中的任务。请确认已保存进度。\n";
        string portNote=netMode=="easytier"?"确认启动 EasyTier 独立沙箱通道并开通吗？":"确认通过端口 "+h.Port+" 开通吗？";
        if(!Ask(h.Label+"  ·  "+role+"  ·  "+who+"\n"+purpose+"\n\n"+peerDesc+"\n\n"+msg+CardName(ids)+"   ·   "+(editingLive?"按原截止时间恢复":unlimited?"不过期（需手动撤销）":"有效 "+Span(minutes))+"\n"+portNote,"确认开通"))return;
        waiting=true;busy=true;
        Send(new {
            op="grant_direct",target=h.Id,source=reopening,replace_source=replacing,net_mode=netMode,
            workspace_unit=workspaceId,reconfigure=editingLive,
            expected_created=selected==null?0:selected.Start,expected_revision=selected==null?0:selected.Revision,
            peer_ip=peerIp,lan_bind=lanBind,et_lock_device=etLock,et_relay=etRelay,
            role=role,who=who,purpose=purpose,minutes=minutes,unlimited=unlimited,
            gpus=ids,memory=memory,cpu=cpu,extra_dir_ids=pickedIds
        });
        bool reuseCode=reopening!="";
        Edit(false);Status(reuseCode?"正在沿用原连接码和所选目录恢复授权…":netMode=="easytier"?"正在启动 EasyTier 通道并生成加密连接码…":"正在连接组机并生成加密连接码…");
    }

    void OpenAdjust(){
        if(selected==null||!selected.Live||changing)return;
        CloseGpuAdjust();
        CloseBackup();
        adjusting=selected.Id;
        E<CheckBox>("AdjustForever").IsChecked=false;
        Show("AdjustForever",!selected.Unlimited);
        Txt("AdjustLabel").Text=selected.Unlimited?"改为限时，从现在开始计时":"在原截止时间上增加";
        Box("ExtraMinutes").Text="60";
        Show("AdjustPanel",true);EstimateChange();
        E<FrameworkElement>("AdjustPanel").BringIntoView();
    }
    void CloseAdjust(){ adjusting="";Show("AdjustPanel",false); }

    void OpenGpuAdjust(){
        Row r=selected;
        if(r==null||!r.Live||changing)return;
        var h=FindHost(r.Target);
        if(h==null){Alert("找不到主机配置，请检查「主机管理」。");return;}
        CloseAdjust();
        CloseBackup();
        gpuAdjusting=r.Id;
        var panel=E<WrapPanel>("AdjustGpuBoxes");
        panel.Children.Clear();
        var curSet=new HashSet<int>();
        foreach(string p in r.RawGpus.Split(',')){int idx;if(int.TryParse(p.Trim(),out idx))curSet.Add(idx);}
        var pool=new SortedSet<int>(h.EnabledGpus);
        foreach(int c in curSet)pool.Add(c);
        foreach(int idx in pool){
            bool inPool=h.EnabledGpus.Contains(idx);
            var cb=new CheckBox{
                Tag=idx,
                Content=h.GpuDisplay(idx)+(inPool?"":"（已移出卡池）"),
                IsChecked=curSet.Contains(idx),
                IsEnabled=inPool||curSet.Contains(idx),
                VerticalContentAlignment=VerticalAlignment.Center,
                Margin=new Thickness(0,4,16,4)
            };
            cb.Click+=(s,e)=>EstimateGpuChange();
            panel.Children.Add(cb);
        }
        Show("GpuAdjustPanel",true);
        EstimateGpuChange();
        E<FrameworkElement>("GpuAdjustPanel").BringIntoView();
    }
    void CloseGpuAdjust(){ gpuAdjusting="";Show("GpuAdjustPanel",false); }

    void OpenBackupChannel(){
        Row r=selected;
        if(r==null||!r.Live||changing||!string.IsNullOrEmpty(r.BackupMode))return;
        CloseAdjust();
        CloseGpuAdjust();
        if(r.NetMode=="tailscale"){
            string tip="将在不中断当前任务、原 Tailscale 连接与工作目录的前提下，为本授权动态加绑 EasyTier 国内高速主通道（4 节点热备 · 默认单机锁 + 同机 Tailscale 身份校验），同时保留 Tailscale 自动兜底。\n\n加绑完成后会自动复制新版双通道连接码，对方点「一键导入」即可原地升级原 SSH 别名。\n\n确认加绑吗？";
            if(!Ask(r.HostLabel+"  ·  "+r.Who+"\n"+r.Id+"\n\n"+tip,"确认加绑 EasyTier"))return;
            Send(new {op="attach_backup",unit=r.Id,backup_kind="easytier"});
            r.Changing=true;Details();Status("正在启动 EasyTier 通道并生成双通道连接码…");
            return;
        }
        if(r.NetMode=="easytier"){
            backingUp=r.Id;
            Show("BackupPanel",true);
            Btn("ApplyBackup").IsEnabled=false;
            LoadBackupPeers();
            E<FrameworkElement>("BackupPanel").BringIntoView();
        }
    }
    void CloseBackup(){ backingUp="";Show("BackupPanel",false); }
    void LoadBackupPeers(){
        if(proc==null||proc.HasExited)return;
        Txt("BackupPeerHint").Text="正在读取 Tailscale 设备列表…";
        Txt("BackupPeerHint").Foreground=Appearance.Paint("Muted");
        Send(new {op="list_peers",selected_peer_id=""});
    }
    void UpdateBackupPeerHint(){
        if(string.IsNullOrEmpty(backingUp))return;
        Row br=rows.FirstOrDefault(x=>x.Id==backingUp);
        var item=E<ComboBox>("BackupPeerCombo").SelectedItem as ComboBoxItem;
        var d=item==null?null:item.Tag as D;
        Btn("ApplyBackup").IsEnabled=d!=null&&br!=null&&br.Live&&!changing;
        if(d==null||br==null)return;
        string pid=DictStr(d,"id");
        string obs=br.EtPeerTsId;
        if(!string.IsNullOrEmpty(obs)&&pid==obs){
            Txt("BackupPeerHint").Text="✓ 已通过 EasyTier 加密握手自动核验为同一台机器！加绑后生成双通道连接码，EasyTier 故障将自动秒切 Tailscale。";
            Txt("BackupPeerHint").Foreground=Appearance.Paint("Good");
        }else if(!string.IsNullOrEmpty(obs)){
            Txt("BackupPeerHint").Text="⚠ 提示：所选 Tailscale 设备与对方 EasyTier 握手报告的设备不一致，请确认没有选错人。";
            Txt("BackupPeerHint").Foreground=Appearance.Paint("Warning");
        }else{
            Txt("BackupPeerHint").Text="对方若在连上 EasyTier 后才装 Tailscale，先分享本机并等对方接受后点「刷新设备」选中即可加绑（后续连入将自动完成同机核验）。";
            Txt("BackupPeerHint").Foreground=Appearance.Paint("Muted");
        }
    }
    void ApplyBackupTs(){
        Row r=selected;
        if(r==null||r.Id!=backingUp||!r.Live||changing)return;
        var item=E<ComboBox>("BackupPeerCombo").SelectedItem as ComboBoxItem;
        var d=item==null?null:item.Tag as D;
        if(d==null){Alert("请先选择对方的 Tailscale 设备。");return;}
        string peerIp=DictStr(d,"ip");
        string pid=DictStr(d,"id");
        string disp=DictStr(d,"display_name");
        if(string.IsNullOrEmpty(disp))disp=DictStr(d,"name");
        bool matched=!string.IsNullOrEmpty(r.EtPeerTsId)&&r.EtPeerTsId==pid;
        bool mismatch=!string.IsNullOrEmpty(r.EtPeerTsId)&&r.EtPeerTsId!=pid;
        string vnote=matched?"✓ 已核验与当前 EasyTier 接入电脑为同一台机器。\n"
            :mismatch?"⚠ 注意：所选 Tailscale 设备与对方 EasyTier 握手报告的设备不同，请确认是否继续。\n"
            :"提示：尚未收到对方 EasyTier 握手中的 Tailscale 标识（例如对方刚刚才安装 Tailscale），加绑后仍可正常容灾，对方下次重连将自动补核验。\n";
        if(!Ask(r.HostLabel+"  ·  "+r.Who+"\n将动态加绑 Tailscale 备用通道："+disp+" ("+peerIp+")\n\n"+vnote+"\n不中断当前任务与工作目录，完成后自动复制新版双通道连接码。确认加绑吗？","确认加绑备用通道",mismatch))return;
        Send(new {op="attach_backup",unit=r.Id,backup_kind="tailscale",peer_ip=peerIp});
        r.Changing=true;CloseBackup();Details();Status("正在挂载 Tailscale 备用通道并生成双通道连接码…");
    }
    string SelectedAdjustGpus(){
        return string.Join(",",E<WrapPanel>("AdjustGpuBoxes").Children.OfType<CheckBox>()
            .Where(c=>c.IsChecked==true).Select(c=>(int)c.Tag).OrderBy(x=>x).Select(x=>x.ToString()));
    }
    void EstimateGpuChange(){
        Row r=selected;
        if(gpuAdjusting==""||r==null||!r.Live||gpuAdjusting!=r.Id)return;
        string next=SelectedAdjustGpus();
        if(next==""){
            Txt("GpuAdjustHint").Text="请至少保留一张显卡。";
            Txt("GpuAdjustHint").Foreground=Appearance.Paint("Warning");
            Btn("ApplyGpuAdjust").IsEnabled=false;
            return;
        }
        if(next==r.RawGpus){
            Txt("GpuAdjustHint").Text="当前已授权 "+CardName(r.RawGpus)+"，勾选新卡或取消旧卡即可调整。";
            Txt("GpuAdjustHint").Foreground=Appearance.Paint("Muted");
            Btn("ApplyGpuAdjust").IsEnabled=false;
            return;
        }
        var oldSet=new HashSet<string>(r.RawGpus.Split(','));
        var newSet=new HashSet<string>(next.Split(','));
        var added=newSet.Except(oldSet).ToList();
        var removed=oldSet.Except(newSet).ToList();
        if(removed.Count>0){
            Txt("GpuAdjustHint").Text="将移除 GPU "+string.Join(", ",removed)+(added.Count>0?"、新增 GPU "+string.Join(", ",added):"")+
                "：为立即回收移除的显卡，确认后会断开当前活跃 SSH 会话；原连接码、端口与工作目录保留，重连即生效。";
            Txt("GpuAdjustHint").Foreground=Appearance.Paint("Warning");
        }else{
            Txt("GpuAdjustHint").Text="将新增 GPU "+string.Join(", ",added)+"：已有 SSH 会话不中断，新开的 SSH 登录立即可见新增显卡。";
            Txt("GpuAdjustHint").Foreground=Appearance.Paint("Link");
        }
        Btn("ApplyGpuAdjust").IsEnabled=!changing;
    }
    void ApplyGpuAdjust(){
        Row r=selected;
        if(r==null||r.Id!=gpuAdjusting||!r.Live||changing)return;
        string next=SelectedAdjustGpus();
        if(next==""||next==r.RawGpus)return;
        var oldSet=new HashSet<string>(r.RawGpus.Split(','));
        var newSet=new HashSet<string>(next.Split(','));
        bool hasRemoved=oldSet.Except(newSet).Any();
        string impact=hasRemoved
            ?"由于移除了部分显卡，确认后会立即断开该授权当前活跃的 SSH 会话并停止其残留任务，以回收移除的显卡。\n原连接码、端口和工作目录保留，对方重新连接即只看到新卡。"
            :"本次为纯加卡操作，不中断已有会话，新开的 SSH 连接立即生效。";
        if(!Ask(r.HostLabel+"  ·  "+r.Who+"\n"+r.Id+"\n\n原显卡："+r.Cards+"\n新显卡："+CardName(next)+"\n\n"+impact+"\n\n确认调整显卡权限吗？","确认调整显卡",hasRemoved))return;
        if(selected==null||selected.Id!=r.Id||!selected.Live||selected.Revision!=r.Revision)throw new Exception("状态已变化，请重新选择。");
        Send(new {op="adjust_gpus",unit=r.Id,revision=r.Revision,gpus=next});
        r.Changing=true;CloseGpuAdjust();Details();Status("正在向组机同步新的显卡权限…");
    }

    void EstimateChange(){
        Row r=selected;
        if(adjusting==""||r==null||!r.Live||adjusting!=r.Id)return;
        bool unlimited=Forever("AdjustForever");
        E<FrameworkElement>("Amounts").IsEnabled=!unlimited;
        E<FrameworkElement>("Amounts").Opacity=unlimited?.45:1;
        int m;
        bool good=int.TryParse(Box("ExtraMinutes").Text,out m)&&m>0&&m<=MaxMinutes;
        bool alive=r.Unlimited||r.End>(DateTime.UtcNow-Epoch).TotalSeconds;
        Txt("NewEnd").Text=!alive?"授权已到期":unlimited?"不过期   ·   需手动撤销，管理器须保持在线":
            good?"预计截止    "+(r.Unlimited?DateTime.UtcNow:Epoch.AddSeconds(r.End)).AddMinutes(m).ToLocalTime().ToString("yyyy-MM-dd  HH:mm:ss"):
            "请输入 1 至 525600 分钟";
        Btn("ApplyAdjust").IsEnabled=alive&&!changing&&(unlimited||good);
    }
    void ApplyAdjust(){
        Row r=selected;
        if(r==null||r.Id!=adjusting||!r.Live||changing)return;
        bool unlimited=Forever("AdjustForever");
        int minutes=unlimited?0:int.Parse(Box("ExtraMinutes").Text);
        string change=unlimited?"改为不过期，需手动撤销。\n从托盘彻底退出或与组机失联约 15 分钟会停止授权。":
            (r.Unlimited?"从现在起改为限时 ":"在原截止时间上增加 ")+Span(minutes)+"。\n"+Txt("NewEnd").Text;
        if(!Ask(r.HostLabel+"  ·  "+r.Who+"  ·  "+r.Purpose+"\n"+r.Id+"\n\n当前"+r.Deadline+"\n"+change+"\n\n沿用原连接码、权限和工作目录。确认调整吗？","确认调整"))return;
        if(selected==null||selected.Id!=r.Id||!selected.Live||selected.Revision!=r.Revision)throw new Exception("状态已变化，请重新选择。");
        Send(new {op="adjust",unit=r.Id,revision=r.Revision,minutes=minutes,unlimited=unlimited});
        r.Changing=true;CloseAdjust();Details();Status("正在向组机确认新有效期…");
    }
    void Remove(bool del){
        Row r=selected;if(r==null)return;
        if(del&&files.Working){Alert("请等文件操作完成后再删除记录。");return;}
        string prompt;
        if(del){
            prompt=(r.Closed?"":"会立即断开本次连接并停止任务。")+"将永久删除该工作目录及其所有附加目录中的授权文件（包括已取消挂载的目录，不可恢复）。\n";
            if(r.Profile!="")prompt+="同时删除此记录和连接配置，对方导入的连接码将永久失效。";
            else prompt+=r.Archived?"同时移除本次历史记录。":"同时删除本机记录。";
            prompt+="\n若对方尚未连接过，组机未建目录，仅删除本机记录。对方 Tailscale 共享会保留。";
        }else prompt="会立即断开本次连接并停止任务。保留组机上的工作目录（若已创建）及连接配置，直接恢复后对方可复用原 SSH 别名重连。\n对方 Tailscale 共享会保留。";
        if(!Ask(r.HostLabel+"  ·  "+r.Who+"  ·  "+r.Purpose+"\n\n"+prompt+"\n\n确认继续吗？",del?Txt("RemoveText").Text:"提前撤销",true))return;
        Send(new {op=del?"delete":"revoke",unit=r.Id});
        Status(del?(r.Closed?"正在清理组机目录并删除记录…":"正在撤销授权并清理组机目录…"):"正在核实授权状态…");
    }
    static T FindVisualParent<T>(DependencyObject child) where T : DependencyObject {
        DependencyObject cur=child;
        while(cur!=null){
            if(cur is T)return (T)cur;
            cur=VisualTreeHelper.GetParent(cur);
        }
        return null;
    }

    void OpenImportedLink(ImportedLinkRow item){
        if(item==null||editing)return;
        selectedImportedAlias=item.Alias;
        filteringLinks=true;
        try{E<ListBox>("ImportedLinks").SelectedItem=item;}finally{filteringLinks=false;}
        if(!Radio("BorrowerTab")){E<RadioButton>("BorrowerTab").IsChecked=true;Page();}
        if(borrowerDesk!=null)borrowerDesk.FocusLink(item.Alias);
    }

    void SyncBorrowerLinks(D m,bool updateTs=false,string focusAlias=null){
        if(updateTs&&m.ContainsKey("tailscale_ok"))borrowerTailscaleOk=Convert.ToBoolean(m["tailscale_ok"]);
        if(!m.ContainsKey("links")||!(m["links"] is object[]))return;
        var raw=((object[])m["links"]).OfType<D>().ToList();
        importedLinks=raw.Select(d=>new ImportedLinkRow(d,borrowerTailscaleOk)).ToList();
        if(!string.IsNullOrEmpty(focusAlias))selectedImportedAlias=focusAlias;
        else if(!string.IsNullOrEmpty(selectedImportedAlias)&&!importedLinks.Any(x=>x.Alias==selectedImportedAlias))selectedImportedAlias="";
        if(monitor!=null)monitor.SetBorrowerLinks(raw);
        Availability();
        Filter();
        UpdateTrayAndIdleStatus(false);
        if(!borrowerAutoLanded&&!userSwitchedTab&&!editing&&hosts.Count==0&&rows.Count==0&&importedLinks.Count>0&&Radio("AuthTab")){
            borrowerAutoLanded=true;
            E<RadioButton>("BorrowerTab").IsChecked=true;
            Page();
        }
    }

    void FilterImportedLinks(string query){
        bool hasLinks=importedLinks.Count>0;
        bool linksOnly=rows.Count==0&&hasLinks;
        Show("LeaseHeaderPanel",!linksOnly);
        Show("Records",!linksOnly);
        if(linksOnly)Show("NoRecords",false);
        var leaseRow=E<RowDefinition>("LeaseAreaRow");
        var linkRow=E<RowDefinition>("LinkAreaRow");
        if(leaseRow!=null)leaseRow.Height=linksOnly?GridLength.Auto:new GridLength(1,GridUnitType.Star);
        if(linkRow!=null)linkRow.Height=linksOnly?new GridLength(1,GridUnitType.Star):GridLength.Auto;
        Show("ImportedLinksSection",hasLinks);
        Show("ImportedLinksDivider",hasLinks&&!linksOnly);
        var list=E<ListBox>("ImportedLinks");
        list.MaxHeight=linksOnly?double.PositiveInfinity:200;
        if(!hasLinks){
            filteringLinks=true;
            try{list.ItemsSource=null;list.SelectedItem=null;}finally{filteringLinks=false;}
            Show("NoImportedLinks",false);
            return;
        }
        var view=importedLinks.Where(l=>l.Matches(query)).ToList();
        filteringLinks=true;
        try{
            list.ItemsSource=view;
            list.SelectedItem=string.IsNullOrEmpty(selectedImportedAlias)?null:view.FirstOrDefault(l=>l.Alias==selectedImportedAlias);
        }finally{filteringLinks=false;}
        Txt("ImportedLinksCounter").Text="已导入连接     "+view.Count;
        Show("NoImportedLinks",view.Count==0);
    }

    void Filter(string focus=null){
        string query=Box("Query").Text.Trim();
        Show("SearchHint",query=="");
        bool all=Radio("All"),past=Radio("Past");
        var view=rows.Where(r=>(all?(!r.Archived||query!=""):past?r.Closed:!r.Closed)&&r.Matches(query)).ToList();
        var list=E<ListBox>("Records");
        string id=focus??(selected==null?"":selected.Id);
        filtering=true;
        try{list.ItemsSource=view;list.SelectedItem=view.FirstOrDefault(r=>r.Id==id)??view.FirstOrDefault();}
        finally{filtering=false;}
        if(list.SelectedItem!=null&&focus!=null)list.ScrollIntoView(list.SelectedItem);
        Txt("Counter").Text="授权记录     "+view.Count;
        Show("NoRecords",view.Count==0);
        Txt("NoRecords").Text=rows.Count==0?"暂无授权记录":rows.All(r=>r.Archived)&&all?"过往目录可在“历史”中查看":"没有匹配的记录";
        FilterImportedLinks(query);
        var createBtn=Btn("Create");
        createBtn.IsEnabled=!busy&&!exiting&&available.Count>0&&!updateForced;
        createBtn.ToolTip=updateForced?"请先点击左下角「需更新」升级到最新版本后再新建授权":
            hosts.Count==0?"尚未配置 GPU 主机，请先在「主机管理」扫描并添加服务器":
            available.Count==0?"所有已配置主机正被其他管理器实例占用，释放后自动可用":
            "为自用或他人开通新的 GPU 临时授权";
        if(!editing){selected=list.SelectedItem as Row;Details();}
    }
    void Details(){
        Row r=selected;
        changing=r!=null&&r.Changing;
        files.Select(r);
        if(r==null||!r.Live||r.Id!=adjusting)CloseAdjust();
        if(r==null||!r.Live||r.Id!=gpuAdjusting)CloseGpuAdjust();
        if(r==null||!r.Live||r.Id!=backingUp||!string.IsNullOrEmpty(r.BackupMode))CloseBackup();
        Show("Details",r!=null); Show("Empty",r==null);
        Txt("Heading").Text=r==null?"访问管理":"授权详情";
        if(r==null){
            Txt("Intro").Text=hosts.Count==0?(importedLinks.Count>0?("已导入 "+importedLinks.Count+" 个 GPU 连接"):"双端合一 · 机主分享或借用连卡"):rows.Count==0?"创建你的第一条授权":rows.All(x=>x.Archived)?"暂无可用授权":"没有匹配的授权";
            bool showOnboarding=hosts.Count==0&&rows.Count==0;
            Show("GoHosts",showOnboarding);
            Show("GoBorrower",showOnboarding);
            Btn("GoBorrower").Content=importedLinks.Count>0?("查看已导入连接 ("+importedLinks.Count+")"):"我是借用人 · 我要连卡";
            return;
        }
        Txt("Avatar").Text=StringInfo.GetNextTextElement(r.Who);
        Txt("Person").Text=r.Who+"   /   "+r.Role;Txt("Task").Text=r.HostLabel+"   /   "+r.Purpose;
        Show("EditLeaseMeta",!r.Archived);
        Show("RenameLeaseDevice",!r.Archived&&r.CanRenameDevice);
        if(!r.Archived&&r.CanRenameDevice)Btn("RenameLeaseDevice").Content=string.IsNullOrEmpty(r.DeviceAlias)?"设别名":"改别名";
        Txt("State").Text=r.State;Txt("State").Foreground=r.Tone;
        E<System.Windows.Controls.Border>("Badge").Background=r.Tint;
        Txt("Duration").Text=r.Cards+"   ·   允许多任务   ·   "+(r.Unlimited?"无固定期限":"有效 "+r.Period)+(r.Revision>0?"   ·   已调整 "+r.Revision+" 次":"");
        Txt("Duration").ToolTip=r.Raw.ContainsKey("adjusted")?"上次调整   "+When(Convert.ToDouble(r.Raw["adjusted"])):null;
        Btn("Adjust").IsEnabled=!changing;
        Btn("AdjustGpus").IsEnabled=!changing;
        Txt("AdjustTitle").Text=changing?"确认中…":r.Unlimited?"改为限时":"延长有效期";
        Txt("AdjustGpuTitle").Text=changing?"确认中…":"调整显卡";
        Txt("Since").Text="创建   "+When(r.Start);Txt("Until").Text=r.Unlimited?(r.Live?"保持管理器在线，结束时手动撤销":"原定不过期"):"截止   "+When(r.End);
        Txt("Resources").Text=r.Resources;
        Txt("WorkPath").Text=r.WorkspacePath;
        Txt("AttachedPaths").Text=r.ExtraDirs.Count==0?"未开放":string.Join("、",r.ExtraDirs.Select(ed=>ed.DisplayName+" · "+ed.Path));
        foreach(string key in new[]{"EditResources","EditStorage"}){
            Show(key,r.Live&&r.HasCode);
            Btn(key).IsEnabled=!busy&&!changing&&!waiting&&!exiting&&!updateForced;
        }
        string devTxt=r.Device+"     ·     "+r.Peer;
        bool hasEtCh=r.NetMode=="easytier"||r.BackupMode=="easytier";
        if(hasEtCh){
            if(!string.IsNullOrEmpty(r.EtTunnelLabel))devTxt+="     ·     "+(r.BackupMode=="easytier"?"EasyTier ":"")+r.EtTunnelLabel;
            if(r.EtBlockedCount>0)devTxt+="     ·     ⚠ 已拦截 "+r.EtBlockedCount+" 次他机接入（最近："+r.EtLastBlocked+"）";
        }
        if(r.BackupMode=="tailscale"){
            string sm=r.TsSameMachine==true?" · ✓ 已核验同机":(r.TsSameMachine==false?" · ⚠ 非同机":"");
            devTxt+="     ·     Tailscale 备用："+r.TsBackupDevice+" ("+r.TsBackupPeer+sm+")";
        }else if(r.BackupMode=="easytier"){
            string sm=r.TsSameMachine==true?" · ✓ 已核验同机":"";
            devTxt+="     ·     已开双通道（EasyTier 加速 + Tailscale 兜底"+sm+"）";
        }
        Txt("Device").Text=devTxt;Txt("Fingerprint").Text=r.Fp;Txt("Unit").Text=r.Id;
        bool unknown=object.Equals(r.Raw["audit_ok"],false);
        Txt("Usage").Text=r.Used>0?When(r.Used)+(unknown?"   ·   日志同步中断，显示上次记录":""):unknown?"日志待核实":"未见成功登录";
        Show("SendBar",r.Live);
        Show("CopyCode",r.Live&&r.HasCode);
        bool canBackup=r.Live&&string.IsNullOrEmpty(r.BackupMode)&&(r.NetMode=="easytier"||r.NetMode=="tailscale");
        Show("BackupChannelBtn",canBackup);
        if(canBackup){
            Btn("BackupChannelBtn").IsEnabled=!changing;
            Txt("BackupChannelText").Text=r.NetMode=="easytier"?"+ Tailscale 备用":"+ EasyTier 加速";
        }
        bool isLiveEt=r.Live&&hasEtCh;
        Show("EtUnbindBtn",isLiveEt&&r.EtLockDevice&&!string.IsNullOrEmpty(r.EtBoundId));
        Show("EtToggleLockBtn",isLiveEt);
        if(isLiveEt)Txt("EtToggleLockText").Text=r.EtLockDevice?"关闭单机锁":"开启单机锁";
        Txt("CopyCodeText").Text=string.IsNullOrEmpty(r.CodeShort)?"复制连接码":("复制连接码 #"+r.CodeShort);
        Show("ClosedBar",r.Closed&&!r.Archived);
        Show("Reopen",r.Closed&&!r.Archived&&!string.IsNullOrEmpty(r.Profile));
        Show("RetryResume",r.State=="待恢复"&&!r.Archived);
        Show("ReplaceCode",r.Closed&&!r.Archived&&!string.IsNullOrEmpty(r.Profile));
        Btn("ReplaceCode").IsEnabled=!busy&&!exiting&&!updateForced&&available.Contains(r.Target);
        Btn("RetryResume").IsEnabled=!busy&&!exiting&&!updateForced&&CanReopen(r);
        Show("EditRestore",r.Closed&&!r.Archived&&!string.IsNullOrEmpty(r.Profile));
        Btn("EditRestore").IsEnabled=!busy&&!exiting&&!waiting&&!updateForced&&CanReopen(r);
        Show("ProfileHint",r.Live||r.Closed);
        Txt("ProfileHint").Text=r.Archived?"过往工作目录，用于查找或删除历史及对应目录。":
            !r.HasCode?"旧版历史记录，请直接新建授权生成新版加密连接码。":
            r.State=="待恢复"?"重试恢复保留原截止时间。"+DictStr(r.Raw,"resume_error"):
            r.Closed?"直接恢复："+(r.Unlimited?"不过期":"从现在起 "+r.Period)+"，沿用原目录。前两项沿用原码，无需重新导入。重开新授权会换码，需重新导入并绑定设备。":
            r.BackupMode=="tailscale"?("已开启双通道容灾（EasyTier 主通道 + Tailscale 自动兜底，连接码 #"+r.CodeShort+"）。发给对方一键导入即可原地升级别名，EasyTier 异常时自动切换。"):
            r.BackupMode=="easytier"?("已开启双通道加速（EasyTier 加速主通道 + 原 Tailscale 自动兜底，连接码 #"+r.CodeShort+"）。原 Tailscale 仍可用，对方导入新码即可原地升级。"):
            r.Reused?"已沿用原连接码（#"+r.CodeShort+"），对方无需重新导入。工作目录见下方。":
            ("已生成防篡改加密连接码（#"+r.CodeShort+"），微信 / QQ 粘贴发给对方，对方点「一键导入」即可连上。");
        Txt("ProfileHint").ToolTip=null;
        Btn("Reopen").IsEnabled=!busy&&!waiting&&!exiting&&!updateForced&&CanReopen(r);
        if(r.Closed&&!r.Archived&&!CanReopen(r))Txt("ProfileHint").Text="此设备在同一主机已有授权或该主机暂不可用。";
        Show("Revoke",r.Live||r.State=="待核实");
        Btn("Revoke").Content=r.Live?"提前撤销":"重试收回";
        Btn("Revoke").IsEnabled=r.Live||!busy;
        Btn("Remove").IsEnabled=r.Live||(!busy&&(r.Closed||r.State=="待核实"));
        Txt("RemoveText").Text=r.Archived?"删除历史及文件":r.Closed?"删除记录及文件":"撤销并删除";
        Clock();
    }
    void Clock(){
        Row r=selected;if(r==null)return;
        double t=(DateTime.UtcNow-Epoch).TotalSeconds;
        double left=Math.Max(0,r.End-t);
        bool indefinite=r.Live&&r.Unlimited;
        Txt("ClockLabel").Text=indefinite?"有效期":r.Live?"剩余时间":r.Closed?"实际结束时间":"授权状态";
        Txt("Clock").Text=indefinite?"不过期":r.Live?(left>=86400?((long)left/86400)+" 天  ":"")+string.Format("{0:D2}:{1:D2}:{2:D2}",(long)left/3600%24,(long)left/60%60,(long)left%60):
            r.Closed?When(r.Stopped):r.State;
        Txt("Clock").FontSize=r.Live?32:23;
        Show("Track",!r.Unlimited);
        E<FrameworkElement>("Progress").Width=E<FrameworkElement>("Track").ActualWidth*Math.Min(1,Math.Max(0,
          (r.Live?left:(r.Stopped-r.Start))/Math.Max(1,r.End-r.Start)));
    }

    void Send(object data){
        byte[] b=Encoding.UTF8.GetBytes(json.Serialize(data)+"\n");
        Stream input=proc.StandardInput.BaseStream; input.Write(b,0,b.Length);input.Flush();
    }
    void Got(string line){
        if(quitting||failed)return;
        if(line==null){Fatal("本机授权进程已退出。请重开管理器，核实是否有待收回的授权。");return;}
        D m=(D)json.DeserializeObject(line);
        switch((string)m["kind"]){
         case "fatal":Fatal((string)m["text"]);break;
         case "error":
            waiting=false;exiting=false;
            if(editing)Enable();
            Alert((string)m["text"]);break;
         case "warn":
            Status("安全告警："+(string)m["text"]);
            Alert("安全拦截提醒：\n\n"+(string)m["text"]);
            break;
         case "et_unbound":
            Status("已重置单设备绑定，等待新设备连入自动锁定。");
            break;
         case "easytier_info":
            etRelaysLoaded=true;
            if(m.ContainsKey("status")&&m["status"] is D){
                etStatus=(D)m["status"];
                etCustomRelay=DictStr(etStatus,"custom_relay");
            }
            var rCombo=E<ComboBox>("EtRelayCombo");
            string forceRelay=m.ContainsKey("select_relay")?DictStr(m,"select_relay"):"";
            string keepRelay=!string.IsNullOrEmpty(forceRelay)?forceRelay:(rCombo.SelectedItem is ComboBoxItem?Convert.ToString(((ComboBoxItem)rCombo.SelectedItem).Tag):"");
            string prefRelay=etStatus!=null?DictStr(etStatus,"preferred_relay"):"auto";
            if(string.IsNullOrEmpty(keepRelay))keepRelay=string.IsNullOrEmpty(prefRelay)?"auto":prefRelay;
            modeSwitching=true;
            try{
                rCombo.Items.Clear();
                rCombo.Items.Add(new ComboBoxItem{Tag="auto",Content="自动选最快国内公益节点（推荐 · 优先 P2P 直连）"});
                int selR=0;
                if(m.ContainsKey("relays")&&m["relays"] is object[]){
                    foreach(D it in ((object[])m["relays"]).OfType<D>()){
                        string u=DictStr(it,"url");
                        string lb=DictStr(it,"label");
                        bool ok=it.ContainsKey("ok")&&Convert.ToBoolean(it["ok"]);
                        string rLat=(ok&&it.ContainsKey("latency_ms")&&it["latency_ms"]!=null)?(Convert.ToString(it["latency_ms"])+"ms"):(ok?"可用":"不可达");
                        string prefix=DictStr(it,"source")=="custom"?"[自定义] ":("["+rLat+"] ");
                        if(u==keepRelay)selR=rCombo.Items.Count;
                        rCombo.Items.Add(new ComboBoxItem{Tag=u,Content=prefix+lb+"   ·   "+u,Opacity=ok?1:.55});
                    }
                }
                rCombo.SelectedIndex=selR;
            }finally{modeSwitching=false;}
            UpdateEasyTierHint();
            Enable();break;
         case "ssh_scan": if(hostsDesk!=null)hostsDesk.OnScanResult(m); break;
         case "host_probe": if(hostsDesk!=null)hostsDesk.OnProbeResult(m); break;
         case "ssh_imported": if(hostsDesk!=null)hostsDesk.OnImported(m); break;
         case "host_refreshed": if(hostsDesk!=null)hostsDesk.OnRefreshed(m); break;
         case "host_saved":
            string savedHid=DictStr(m,"id");
            if(!string.IsNullOrEmpty(savedHid))pendingNewHostId=savedHid;
            if(hostsDesk!=null)hostsDesk.OnSaved(m);
            break;
         case "host_deleted": if(hostsDesk!=null)hostsDesk.OnDeleted(m); break;
         case "remote_dirs": if(hostsDesk!=null)hostsDesk.OnRemoteDirs(m); break;
         case "lease_renamed": Status("已更新授权使用人 / 备注。"); break;
         case "borrower_status":
            if(borrowerDesk!=null)borrowerDesk.OnStatus(m);
            SyncBorrowerLinks(m,true);
            break;
         case "borrower_code_info": if(borrowerDesk!=null)borrowerDesk.OnCodeInfo(m); break;
         case "borrower_imported":
            if(borrowerDesk!=null)borrowerDesk.OnImported(m);
            SyncBorrowerLinks(m,false,DictStr(m,"alias"));
            if(borrowerDesk!=null&&!string.IsNullOrEmpty(DictStr(m,"alias")))borrowerDesk.FocusLink(DictStr(m,"alias"));
            break;
         case "borrower_removed":
            if(borrowerDesk!=null)borrowerDesk.OnRemoved(m);
            SyncBorrowerLinks(m,false);
            break;
         case "borrower_test":
            if(borrowerDesk!=null)borrowerDesk.OnTestResult(m);
            SyncBorrowerLinks(m,false);
            break;
         case "borrower_tunnel_stopped":
            if(borrowerDesk!=null)borrowerDesk.OnTunnelStopped(m);
            SyncBorrowerLinks(m,false);
            break;
         case "code_ready": OnCodeReady(m); break;
         case "update_status":
            bool manual=m.ContainsKey("manual")&&Convert.ToBoolean(m["manual"]);
            string uerr=m.ContainsKey("error")?Convert.ToString(m["error"]):"";
            if(!string.IsNullOrEmpty(uerr)){
                updateStatusText="v"+AppPaths.AppVersion+" · 检查更新";
                UpdateVersionBadge();
                if(manual)Alert("未能检查更新："+uerr+"\n\n也可前往 GitHub Releases 页面手动查看。");
                break;
            }
            bool hasUpd=m.ContainsKey("has_update")&&Convert.ToBoolean(m["has_update"]);
            bool isForce=m.ContainsKey("force")&&Convert.ToBoolean(m["force"]);
            string lat=m.ContainsKey("latest")?Convert.ToString(m["latest"]):AppPaths.AppVersion;
            if(hasUpd){
                latestUpdate=m;
                updateForced=isForce;
                updateStatusText=(isForce?"必须更新 → v":"发现新版本 v")+lat;
                UpdateVersionBadge();
                Filter();
                if(manual||isForce)ShowUpdateDialog(m);
                else Status("发现新版本 v"+lat+"，直接点击左下角「有更新」即可一键升级（保留 data\\）。");
            }else{
                latestUpdate=null;updateForced=false;
                updateStatusText="v"+AppPaths.AppVersion+" · 已是最新";
                UpdateVersionBadge();
                if(manual&&Appearance.Prompt(w,"当前已是最新版本","当前 v"+AppPaths.AppVersion+" 已与 GitHub manifest.json 最新版本一致。\n\n如需查看源码、更新说明或手动下载，可前往 GitHub 官方主页：","打开 GitHub 主页")){
                    OpenUrl("https://github.com/"+AppPaths.GitHubRepo);
                }
            }
            break;
         case "update_downloaded":
            updateDownloading=false;
            string dlErr=m.ContainsKey("error")?Convert.ToString(m["error"]):"";
            if(!string.IsNullOrEmpty(dlErr)){
                latestUpdate=null;
                updateForced=false;
                updateStatusText="v"+AppPaths.AppVersion+" · 重试更新";
                UpdateVersionBadge();
                Alert("下载更新失败："+dlErr);
                break;
            }
            string installerPath=Convert.ToString(m["path"]);
            if(string.IsNullOrEmpty(installerPath)||!File.Exists(installerPath)){
                Alert("找不到已下载的安装包："+installerPath);
                break;
            }
            Status("安装包已校验通过，正在保存会话状态并启动原地更新…");
            try{
                SendQuit("upgrade",5000);
                string upArgs="--upgrade \""+AppPaths.AppDir.TrimEnd('\\')+"\" --wait-pid "+Process.GetCurrentProcess().Id;
                Process.Start(new ProcessStartInfo(installerPath,upArgs){UseShellExecute=true});
                w.Close();
            }catch(Exception ex){
                Alert("已下载安装包到 "+installerPath+"，但未能自动启动："+ex.Message);
            }
            break;
         case "peers":
            if(!string.IsNullOrEmpty(backingUp)){
                var bCombo=E<ComboBox>("BackupPeerCombo");
                Row br=rows.FirstOrDefault(x=>x.Id==backingUp);
                string obsTs=br!=null?br.EtPeerTsId:"";
                bCombo.Items.Clear();
                int bSel=0;
                if(m.ContainsKey("devices")&&m["devices"] is object[]){
                    foreach(D d in ((object[])m["devices"]).OfType<D>()){
                        string lbl=DictStr(d,"dropdown_label");
                        if(string.IsNullOrEmpty(lbl))lbl=DictStr(d,"name")+" · "+DictStr(d,"ip");
                        bool match=!string.IsNullOrEmpty(obsTs)&&DictStr(d,"id")==obsTs;
                        if(match){
                            lbl="[✓ 已核验同机]  "+lbl;
                            bSel=bCombo.Items.Count;
                        }
                        bCombo.Items.Add(new ComboBoxItem{Tag=d,Content=lbl});
                    }
                }
                string bTsErr=m.ContainsKey("ts_error")?Convert.ToString(m["ts_error"]):"";
                if(bCombo.Items.Count>0){
                    bCombo.SelectedIndex=bSel;
                    UpdateBackupPeerHint();
                }else{
                    Btn("ApplyBackup").IsEnabled=false;
                    Txt("BackupPeerHint").Text=!string.IsNullOrEmpty(bTsErr)
                        ?("Tailscale 状态异常："+bTsErr)
                        :"暂无可见的 Tailscale 设备。请先点右上角「去 Tailscale 分享本机」发给对方点 Accept invite，再点「刷新设备」。";
                    Txt("BackupPeerHint").Foreground=Appearance.Paint("Warning");
                }
            }
            if(!editing)break;
            var pCombo=E<ComboBox>("PeerDevice");
            var lCombo=E<ComboBox>("LanBind");
            string wantPid=m.ContainsKey("selected_peer_id")?Convert.ToString(m["selected_peer_id"]):"";
            if(string.IsNullOrEmpty(wantPid)){
                var oldIt=pCombo.SelectedItem as ComboBoxItem;
                var oldD=oldIt==null?null:oldIt.Tag as D;
                if(oldD!=null)wantPid=DictStr(oldD,"id");
            }
            modeSwitching=true;
            try{
                pCombo.Items.Clear();
                int selIdx=0;
                if(m.ContainsKey("devices")&&m["devices"] is object[]){
                    foreach(D d in ((object[])m["devices"]).OfType<D>()){
                        string lbl=DictStr(d,"dropdown_label");
                        if(string.IsNullOrEmpty(lbl)){
                            string nm=DictStr(d,"name");
                            string ip=DictStr(d,"ip");
                            bool isSelf=d.ContainsKey("is_self")&&Convert.ToBoolean(d["is_self"]);
                            bool on=d.ContainsKey("online")&&Convert.ToBoolean(d["online"]);
                            lbl=(isSelf?"[本人]":"[已共享]")+"  "+nm+"   ·   "+ip+(on?"   ·   在线":"   ·   离线");
                        }
                        if(!string.IsNullOrEmpty(wantPid)&&DictStr(d,"id")==wantPid)selIdx=pCombo.Items.Count;
                        pCombo.Items.Add(new ComboBoxItem{Tag=d,Content=lbl});
                    }
                }
                if(pCombo.Items.Count>0)pCombo.SelectedIndex=selIdx;

                lCombo.Items.Clear();
                if(m.ContainsKey("lans")&&m["lans"] is object[]){
                    foreach(D l in ((object[])m["lans"]).OfType<D>()){
                        string ip=Convert.ToString(l["ip"]);
                        string nm=Convert.ToString(l["name"]);
                        lCombo.Items.Add(new ComboBoxItem{Tag=ip,Content=nm+"   ·   "+ip});
                    }
                }
                if(lCombo.Items.Count>0)lCombo.SelectedIndex=0;
            }finally{modeSwitching=false;}
            string tsErr=m.ContainsKey("ts_error")?Convert.ToString(m["ts_error"]):"";
            if(!string.IsNullOrEmpty(tsErr)){
                Txt("PeerStatusText").Text=tsErr+"（同局域网可切换到「局域网直连」）";
            }else if(pCombo.Items.Count==0){
                Txt("PeerStatusText").Text="暂无可见的 Tailscale 设备。外借请先点「去 Tailscale 分享本机」并让对方接受；同账号请在另一台电脑登录同一账号后点刷新。";
            }else{
                PeerDeviceChanged();
            }
            Enable();break;
         case "settings":
            if(m.ContainsKey("settings")&&m["settings"] is D){
                var st=(D)m["settings"];
                autoResumeEnabled=st.ContainsKey("auto_resume")&&Convert.ToBoolean(st["auto_resume"]);
                if(refreshSettingsDialog!=null)refreshSettingsDialog();
            }
            break;
         case "state":
            busy=(bool)m["busy"];waiting=false;
            if(m.ContainsKey("settings")&&m["settings"] is D){
                var st=(D)m["settings"];
                autoResumeEnabled=st.ContainsKey("auto_resume")&&Convert.ToBoolean(st["auto_resume"]);
                if(refreshSettingsDialog!=null)refreshSettingsDialog();
            }
            if(m.ContainsKey("hosts")&&m["hosts"] is object[]){
                hosts=((object[])m["hosts"]).OfType<D>().Select(HostConfig.FromDict).ToList();
            }
            available=new HashSet<string>(((object[])m["available"]).Cast<string>());
            if(m.ContainsKey("easytier")&&m["easytier"] is D){
                etStatus=(D)m["easytier"];
                etCustomRelay=DictStr(etStatus,"custom_relay");
            }
            string ddir=m.ContainsKey("data_dir")?Convert.ToString(m["data_dir"]):AppPaths.DataDir;
            Availability();
            if(hostsDesk!=null)hostsDesk.SetHosts(hosts,ddir);
            if(monitor!=null)monitor.SetHosts(hosts);
            if(openMonitorTarget!=null) {
                string target=openMonitorTarget;
                openMonitorTarget=null;
                if(monitor.SelectHost(target)) E<RadioButton>("MonitorTab").IsChecked=true;
            }
            rows=((object[])m["rows"]).Select(x=>new Row((D)x)).ToList();
            int liveCount=rows.Count(r=>r.Live);
            Filter();
            UpdateTrayAndIdleStatus(true);
            if(editing&&!exiting){Enable();break;}
            if(exiting&&!busy&&liveCount==0){
                exiting=false;
                if(rows.Any(r=>!r.Closed)){Status("有授权待核实。请检查对应主机后重试收回。");}
                else if(files.Working){Status("已收回授权。请等文件操作完成再关闭。");}
                else{quitting=true;w.Close();}
            }
            if(!borrowerBootLoaded){
                borrowerBootLoaded=true;
                if(borrowerDesk!=null)borrowerDesk.Activate();
            }
            if(!autoUpdateTriggered){
                autoUpdateTriggered=true;
                var delay=new DispatcherTimer{Interval=TimeSpan.FromSeconds(2.5)};
                delay.Tick+=(s2,e2)=>{delay.Stop();if(!quitting&&proc!=null&&!proc.HasExited)try{Send(new {op="check_update",manual=false});}catch{}};
                delay.Start();
            }
            break;
         case "adjusted":
            Row updated=rows.FirstOrDefault(r=>r.Id==(string)m["unit"]);
            if(updated!=null&&updated.Live){Status("有效期调整成功，"+updated.Deadline+"。原连接码继续有效。");}
            break;
         case "gpus_adjusted":
            string newG=Convert.ToString(m["gpus"]);
            bool rem=m.ContainsKey("removed")&&Convert.ToBoolean(m["removed"]);
            Status(rem?("已更新显卡为 "+CardName(newG)+"，并已断开旧会话回收移除的卡；原连接码重连即生效。")
                      :("已新增显卡（当前 "+CardName(newG)+"），新开的 SSH 会话立即生效。"));
            break;
         case "backup_attached":
            CloseBackup();
            string bkUnit=DictStr(m,"unit");
            string bkMode=DictStr(m,"backup_mode");
            if(selected!=null&&selected.Id==bkUnit){
                Status("✓ 已动态加绑"+(bkMode=="tailscale"?" Tailscale 备用通道":" EasyTier 加速通道")+"！正在自动复制新版双通道连接码…");
                RequestCode("auto_copy");
            }else{
                Status("✓ 已动态加绑备用通道，可复制新版双通道连接码发给对方原地升级。");
            }
            break;
         case "resumed":
            Status("启动已自动恢复未关闭的授权（原连接码直接复用）。");
            break;
         case "live":
            Box("Query").Clear();E<RadioButton>("All").IsChecked=true;Filter((string)m["unit"]);
            if(selected!=null&&selected.Reused){
                Status("已恢复，对方可用原 SSH 别名重连。");
            }else if(selected!=null&&selected.HasCode){
                Status("已开通！正在自动复制加密连接码…");
                RequestCode("auto_copy");
            }else{
                Status("已开通！请点「复制连接码」发给对方。");
            }
            break;
        }
    }
    void UpdateTrayAndIdleStatus(bool allowStatusUpdate){
        int liveCount=rows.Count(r=>r.Live);
        bool lost=rows.Any(r=>r.Live&&r.Raw.ContainsKey("keep_error")&&object.Equals(r.Raw["keep_error"],true));
        if(tray!=null){
            tray.Status(rows.Any(r=>r.State=="待核实")?"待核实":lost?"心跳中断，请检查网络":
                exiting?"正在收回授权":liveCount>0?"中转中 · "+liveCount+" 条授权":busy?"正在处理":
                hosts.Count==0?(importedLinks.Count>0?("已导入 "+importedLinks.Count+" 个连接"):"未配置主机"):"当前无授权");
        }
        if(editing&&!exiting)return;
        string state=hosts.Count==0
            ?(importedLinks.Count>0
                ?("已导入 "+importedLinks.Count+" 个 GPU 连接。点击左侧连接可跳转「我要连卡」，双击直接打开终端。")
                :"尚未配置主机。请点顶部「主机管理」一键扫描本机 SSH 并探测显卡。")
            :rows.Any(r=>r.State=="待核实")?"请核实组机状态，选择对应记录并重试收回。"
            :rows.Any(r=>r.Changing)?"正在向组机确认权限变更…"
            :lost?"组机心跳中断。失联约 15 分钟会自动停止，请检查网络。"
            :liveCount>0?liveCount+" 条授权生效中。请保持电脑在线，点 × 可收到托盘。"
            :busy?"正在处理，请稍候…":rows.Count==0?"本地便携管理（data\\）    ·    当前未开通":"当前未开通。再次使用时，请在“全部”中选原记录。";
        if((allowStatusUpdate||hosts.Count==0&&importedLinks.Count>0&&laststate.StartsWith("尚未配置主机"))&&state!=laststate){
            Status(state);laststate=state;
        }
    }

    void Fatal(string error){if(failed||quitting)return;failed=true;Alert(error);w.Close();}
    void Start(){
        proc=new Process();
        proc.StartInfo=AppPaths.CreatePythonProcessInfo(Path.Combine(root,"app","backend.py"),root);
        proc.OutputDataReceived+=(s,e)=>{if(!quitting)w.Dispatcher.BeginInvoke(new Action(()=>{try{Got(e.Data);}catch(Exception ex){Alert("界面操作出现异常（现有授权不受影响）：\n"+ex.Message);}}));};
        proc.Start();proc.BeginOutputReadLine();
    }
    [STAThread] public static void Main(string[] args){
        try{
            using(var activation=TrayHost.First("MultiGPU")){
                if(activation==null)return;
                var app=new Application();
                Desk ui=null;
                app.DispatcherUnhandledException+=(s,e)=>{
                    e.Handled=true;
                    try{
                        if(ui!=null&&!ui.quitting&&!ui.failed)ui.Alert("界面操作出现异常（现有授权不受影响）：\n"+e.Exception.Message);
                        else MessageBox.Show(e.Exception.Message,"GPU 共享管理器");
                    }catch{}
                };
                ui=new Desk();
                bool startMinimized=args.Any(a=>string.Equals(a,"--minimized",StringComparison.OrdinalIgnoreCase)||string.Equals(a,"--autostart",StringComparison.OrdinalIgnoreCase));
                for(int i=0;i+1<args.Length;i++){
                    if(args[i]=="--monitor")ui.openMonitorTarget=args[i+1];
                }
                app.MainWindow=ui.w;
                app.ShutdownMode=ShutdownMode.OnExplicitShutdown;
                using(ui.tray=new TrayHost(ui.w,activation,ui.HandleSessionEnding,ui.HandleUpgradeQuit)){
                    if(startMinimized){
                        app.Dispatcher.BeginInvoke(new Action(()=>{
                            if(ui.proc!=null)return;
                            try{ui.Start();}catch(Exception ex){ui.Fatal(ex.Message);}
                        }));
                        app.Run();
                    }else{
                        ui.w.Loaded+=(s,e)=>{if(ui.proc!=null)return;try{ui.Start();if(ui.onboarding!=null)ui.onboarding.ShowIfFirstRun();}catch(Exception ex){ui.Fatal(ex.Message);}};
                        ui.w.Show();
                        app.Run();
                    }
                }
            }
        }catch(Exception ex){MessageBox.Show(ex.ToString(),"GPU 共享管理器");}
    }
}
