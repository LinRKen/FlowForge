param(
  [ValidateSet("stable", "beta", "rc")]
  [string]$Channel = "stable",
  [switch]$BuildOnly,
  [switch]$SkipInstall,
  [switch]$Launch
)

$ErrorActionPreference = "Stop"
$Channel = $Channel.ToLowerInvariant()
$SourceDir = Split-Path -Parent $PSScriptRoot
$Version = (Get-Content -Raw -LiteralPath (Join-Path (Split-Path -Parent $SourceDir) "VERSION")).Trim()
if ($Version -cnotmatch '^0[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)(-(beta|rc)[.][1-9][0-9]*)?$') { throw "Invalid EA VERSION: $Version" }
if ($Channel -eq 'stable' -and $Version.Contains('-')) { throw 'Stable builds require a final version.' }
if ($Channel -eq 'rc' -and $Version -cnotmatch '-rc[.][1-9][0-9]*$') { throw 'RC builds require an RC version.' }

$Profile = (Get-Content -Raw -LiteralPath (Join-Path $SourceDir 'channels.json') | ConvertFrom-Json).$Channel
$ProductName = $Profile.name
$ExeName = "$ProductName.exe"
$BuildDir = Join-Path $env:LOCALAPPDATA ($ProductName.Replace(' ', '-') + '-build')
$InstallDir = Join-Path (Join-Path $env:LOCALAPPDATA 'Programs') $ProductName
$ExePath = Join-Path $InstallDir $ExeName

Write-Host "Building $ProductName $Version in $BuildDir"
New-Item -ItemType Directory -Force -Path $BuildDir | Out-Null
foreach ($sub in @('src', 'assets')) {
  $dstSub = Join-Path $BuildDir $sub
  if (Test-Path -LiteralPath $dstSub) { Remove-Item -LiteralPath $dstSub -Recurse -Force }
  Copy-Item -LiteralPath (Join-Path $SourceDir $sub) -Destination $dstSub -Recurse
}
Copy-Item -Force -LiteralPath (Join-Path $SourceDir 'channels.json') -Destination $BuildDir
$Package = Get-Content -Raw -LiteralPath (Join-Path $SourceDir 'package.json') | ConvertFrom-Json
$Package.version = $Version
$Package.build.appId = $Profile.id
$Package.build.productName = $ProductName
$Package | Add-Member -NotePropertyName flowforgeChannel -NotePropertyValue $Channel
$Utf8 = New-Object System.Text.UTF8Encoding($false)
[IO.File]::WriteAllText((Join-Path $BuildDir 'package.json'), ($Package | ConvertTo-Json -Depth 12), $Utf8)

Push-Location $BuildDir
try {
  if (-not ($SkipInstall -and (Test-Path 'node_modules/electron/dist/electron.exe'))) {
    & npm.cmd install --no-audit --no-fund
    if ($LASTEXITCODE -ne 0) { throw "npm install failed ($LASTEXITCODE)" }
  }
  $env:CSC_IDENTITY_AUTO_DISCOVERY = 'false'
  & npx.cmd --no-install electron-builder --win dir
  if ($LASTEXITCODE -ne 0) { throw "electron-builder failed ($LASTEXITCODE)" }
  $UnpackedDir = Join-Path $BuildDir 'dist/win-unpacked'
  $Artifact = Join-Path $UnpackedDir $ExeName
  if (-not (Test-Path -LiteralPath $Artifact)) { throw "Build artifact not found: $Artifact" }
  $Editor = @('node_modules/rcedit/bin/rcedit-x64.exe', 'node_modules/rcedit/bin/rcedit.exe') | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
  if (-not $Editor) { throw 'rcedit executable missing' }
  & (Resolve-Path $Editor).Path $Artifact --set-icon (Join-Path $BuildDir 'assets/icon.ico') --set-version-string ProductName $ProductName --set-version-string FileDescription $ProductName --set-version-string ProductVersion $Version --set-file-version ($Version.Split('-')[0])
  if ($LASTEXITCODE -ne 0) { throw "rcedit failed ($LASTEXITCODE)" }
} finally { Pop-Location }

if ($BuildOnly) { Write-Host "Built $Artifact"; return }
$running = Get-Process -Name $ProductName -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $ExePath }
if ($running) { throw "Quit $ProductName from its tray menu before updating it." }
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
& robocopy.exe $UnpackedDir $InstallDir /MIR /NFL /NDL /NJH /NJS /NC /NS | Out-Null
if ($LASTEXITCODE -gt 7) { throw "robocopy failed ($LASTEXITCODE)" }

if (-not ('FfaShortcutHelper.ShortcutCreator' -as [type])) {
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.Text;

namespace FfaShortcutHelper {
    [ComImport]
    [Guid("00021401-0000-0000-C000-000000000046")]
    internal class ShellLink {}

    [ComImport]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    [Guid("000214F9-0000-0000-C000-000000000046")]
    internal interface IShellLinkW {
        void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszFile, int cchMaxPath, IntPtr pfd, int fFlags);
        void GetIDList(out IntPtr ppidl);
        void SetIDList(IntPtr pidl);
        void GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszName, int cchMaxName);
        void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string pszName);
        void GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszDir, int cchMaxPath);
        void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string pszDir);
        void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszArgs, int cchMaxPath);
        void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string pszArgs);
        void GetHotkey(out short pwHotkey);
        void SetHotkey(short wHotkey);
        void GetShowCmd(out int piShowCmd);
        void SetShowCmd(int iShowCmd);
        void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszIconPath, int cchIconPath, out int piIcon);
        void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string pszIconPath, int iIcon);
        void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string pszPathRel, int dwReserved);
        void Resolve(IntPtr hwnd, int fFlags);
        void SetPath([MarshalAs(UnmanagedType.LPWStr)] string pszFile);
    }

    [ComImport]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    [Guid("0000010b-0000-0000-C000-000000000046")]
    internal interface IPersistFile {
        void GetClassID(out Guid pClassID);
        void IsDirty();
        void Load([MarshalAs(UnmanagedType.LPWStr)] string pszFileName, uint dwMode);
        void Save([MarshalAs(UnmanagedType.LPWStr)] string pszFileName, [MarshalAs(UnmanagedType.Bool)] bool fRemember);
        void SaveCompleted([MarshalAs(UnmanagedType.LPWStr)] string pszFileName);
        void GetCurFile([MarshalAs(UnmanagedType.LPWStr)] out string ppszFileName);
    }

    [StructLayout(LayoutKind.Sequential, Pack = 4)]
    internal struct PROPERTYKEY {
        public Guid fmtid;
        public uint pid;
    }

    [StructLayout(LayoutKind.Sequential)]
    internal struct PROPVARIANT {
        public ushort vt;
        public ushort wReserved1;
        public ushort wReserved2;
        public ushort wReserved3;
        public IntPtr p;
        public IntPtr p2;
    }

    [ComImport]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    [Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99")]
    internal interface IPropertyStore {
        void GetCount(out uint cProps);
        void GetAt(uint iProp, out PROPERTYKEY pkey);
        void GetValue(ref PROPERTYKEY key, out PROPVARIANT pv);
        void SetValue(ref PROPERTYKEY key, ref PROPVARIANT pv);
        void Commit();
    }

    public static class ShortcutCreator {
        public static void Create(string lnkPath, string targetPath, string workDir, string iconPath, string desc, string appUserModelId) {
            var link = (IShellLinkW)new ShellLink();
            link.SetPath(targetPath);
            link.SetWorkingDirectory(workDir);
            link.SetIconLocation(iconPath, 0);
            link.SetDescription(desc);

            var store = (IPropertyStore)link;
            var key = new PROPERTYKEY {
                fmtid = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"),
                pid = 5
            };
            var pv = new PROPVARIANT {
                vt = 31, // VT_LPWSTR
                p = Marshal.StringToCoTaskMemUni(appUserModelId)
            };
            try {
                store.SetValue(ref key, ref pv);
                store.Commit();
            } finally {
                Marshal.FreeCoTaskMem(pv.p);
            }

            var persist = (IPersistFile)link;
            persist.Save(lnkPath, true);
        }
    }
}
"@

}
$DesktopDir = [Environment]::GetFolderPath('Desktop')
$StartMenuDir = [Environment]::GetFolderPath('Programs')
New-Item -ItemType Directory -Force -Path $StartMenuDir | Out-Null
foreach ($shortcutDir in @($DesktopDir, $StartMenuDir)) {
  [FfaShortcutHelper.ShortcutCreator]::Create((Join-Path $shortcutDir "$ProductName.lnk"), $ExePath, $InstallDir, $ExePath, $ProductName, $Profile.id)
}
Write-Host "Installed $ExePath"
if ($Launch) { Start-Process -FilePath $ExePath -WorkingDirectory $InstallDir }
