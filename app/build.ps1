$ErrorActionPreference='Stop'
$fx = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319'
Push-Location -LiteralPath $PSScriptRoot
try {
 $args0=@(
  '/nologo','/codepage:65001','/optimize+','/win32icon:gpu.ico',
  '/reference:System.Web.Extensions.dll','/reference:System.Drawing.dll','/reference:System.Windows.Forms.dll',
  "/reference:$fx\WPF\WindowsBase.dll","/reference:$fx\WPF\PresentationCore.dll","/reference:$fx\WPF\PresentationFramework.dll","/reference:$fx\System.Xaml.dll",
  '/resource:desktop.xaml,desktop.xaml','/resource:Files.xaml,Files.xaml','/resource:Monitor.xaml,Monitor.xaml','/resource:Hosts.xaml,Hosts.xaml','/resource:Borrower.xaml,Borrower.xaml','/resource:Tutorial.xaml,Tutorial.xaml'
 )
 $args0+=@('/target:winexe','/out:..\GPU 共享管理器.exe')
 & "$fx\csc.exe" @args0 AppPaths.cs Desktop.cs Files.cs Monitor.cs Hosts.cs Borrower.cs Tutorial.cs WebViewHost.cs Appearance.cs TrayHost.cs
 if($LASTEXITCODE -ne 0){throw 'build failed'}
}finally{Pop-Location}
