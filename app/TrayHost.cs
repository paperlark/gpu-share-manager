using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Threading;
using System.Windows;
using System.Windows.Threading;
using Drawing = System.Drawing;
using Forms = System.Windows.Forms;

// One activation event per logged-in user and portable data directory. It only requests Show(),
// never carries commands, keys, filenames or authorization data.
public sealed class TrayHost : IDisposable {
    readonly Window window;
    readonly string caption;
    readonly Forms.NotifyIcon icon;
    readonly Drawing.Icon artwork;
    readonly Forms.ContextMenuStrip menu;
    readonly Forms.ToolStripMenuItem state;
    readonly RegisteredWaitHandle wake;
    readonly EventWaitHandle upgradeQuitEvent;
    readonly RegisteredWaitHandle upgradeWake;
    bool disposed, exitRequested, shownHint, ending;
    WindowState lastState=WindowState.Normal;
    public bool IsSessionEnding { get { return ending; } }

    public static string UpgradeEventName(string dataDir) {
        string scope=AppPaths.ShortHash(dataDir);
        return @"Local\GpuShareManager.UpgradeQuit."+scope+"."+WindowsIdentity.GetCurrent().User.Value;
    }

    public static EventWaitHandle First(string appId) {
        bool first;
        string scope=AppPaths.ShortHash(AppPaths.DataDir);
        string name=@"Local\GpuShareManager."+appId+"."+scope+"."+WindowsIdentity.GetCurrent().User.Value;
        var ev=new EventWaitHandle(false,EventResetMode.AutoReset,name,out first);
        if(first)return ev;
        ev.Set();ev.Dispose();return null;
    }

    [DllImport("user32.dll")]
    static extern bool DestroyIcon(IntPtr handle);
    static Drawing.Icon DrawIcon() {
        using(var image=new Drawing.Bitmap(32,32))
        using(var g=Drawing.Graphics.FromImage(image))
        using(var bg=new Drawing.SolidBrush(Drawing.Color.FromArgb(26,103,223)))
        using(var white=new Drawing.Pen(Drawing.Color.White,3.2f)){
            g.SmoothingMode=System.Drawing.Drawing2D.SmoothingMode.AntiAlias;
            g.FillEllipse(bg,0,0,32,32);
            g.DrawEllipse(white,14,7,10,10);
            g.DrawLine(white,16,15,7,24);g.DrawLine(white,9,22,12,25);
            IntPtr h=image.GetHicon();
            try{return (Drawing.Icon)Drawing.Icon.FromHandle(h).Clone();}
            finally{DestroyIcon(h);}
        }
    }

    public TrayHost(Window w, EventWaitHandle activation, Action onSessionEnding = null, Action onUpgradeQuit = null) {
        window=w;
        caption="GPU 共享管理器";
        artwork=DrawIcon();
        menu=new Forms.ContextMenuStrip();
        state=new Forms.ToolStripMenuItem(){Enabled=false};
        menu.Items.Add(state);
        menu.Items.Add(new Forms.ToolStripSeparator());
        menu.Items.Add("打开"+caption,null,(s,e)=>Post(Reveal));
        menu.Items.Add("彻底退出",null,(s,e)=>Post(Exit));
        icon=new Forms.NotifyIcon{Icon=artwork,ContextMenuStrip=menu};
        icon.MouseDoubleClick+=DoubleClick;
        icon.BalloonTipClicked+=(s,e)=>Post(Reveal);
        Status("正在检查授权");
        icon.Visible=true;
        window.Closed+=(s,e)=>Dispose();
        Application.Current.SessionEnding+=(s,e)=>{ending=true;if(onSessionEnding!=null)try{onSessionEnding();}catch{}};
        wake=ThreadPool.RegisterWaitForSingleObject(activation,(s,t)=>Post(Reveal),null,Timeout.Infinite,false);
        if(onUpgradeQuit!=null){
            try{
                upgradeQuitEvent=new EventWaitHandle(false,EventResetMode.AutoReset,UpgradeEventName(AppPaths.DataDir));
                upgradeWake=ThreadPool.RegisterWaitForSingleObject(upgradeQuitEvent,(s,t)=>Post(onUpgradeQuit),null,Timeout.Infinite,false);
            }catch{}
        }
    }

    void Post(Action action) {
        if(!disposed&&!window.Dispatcher.HasShutdownStarted)
            window.Dispatcher.BeginInvoke(DispatcherPriority.Normal,new Action(()=>{if(!disposed)action();}));
    }
    void DoubleClick(object sender,Forms.MouseEventArgs e) {
        if(e.Button==Forms.MouseButtons.Left)Post(Reveal);
    }
    public void Status(string message) {
        if(disposed)return;
        string text=caption+" · "+message;
        if(state.Text==text)return;
        state.Text=text;
        icon.Text=text.Length<=63?text:text.Substring(0,63);
    }

    public bool HideInstead(CancelEventArgs e) {
        if(disposed||exitRequested||ending)return false;
        e.Cancel=true;
        if(!window.IsVisible)return true;
        if(window.WindowState!=WindowState.Minimized)lastState=window.WindowState;
        window.Hide();
        if(!shownHint){
            shownHint=true;
            try{icon.ShowBalloonTip(3200,caption+" 已收到托盘","双击图标或重新打开程序可恢复窗口。右键图标可彻底退出。",Forms.ToolTipIcon.Info);}
            catch(InvalidOperationException){}
        }
        return true;
    }
    public void Reveal() {
        if(disposed||ending)return;
        if(!window.IsVisible)window.Show();
        if(window.WindowState==WindowState.Minimized)window.WindowState=lastState;
        foreach(Window child in window.OwnedWindows){
            if(child.IsVisible){child.Activate();return;}
        }
        window.Activate();
    }
    void Exit() {
        if(disposed||exitRequested||ending)return;
        Reveal();
        foreach(Window child in window.OwnedWindows)if(child.IsVisible)return;
        exitRequested=true;
        try{window.Close();}finally{exitRequested=false;}
    }
    public void Dispose() {
        if(disposed)return;
        disposed=true;
        if(wake!=null)wake.Unregister(null);
        if(upgradeWake!=null)upgradeWake.Unregister(null);
        if(upgradeQuitEvent!=null)try{upgradeQuitEvent.Dispose();}catch{}
        icon.Visible=false;
        icon.Dispose();menu.Dispose();artwork.Dispose();
    }
}
