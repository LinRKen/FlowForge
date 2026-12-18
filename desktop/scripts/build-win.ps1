param(
  [switch]$SkipInstall,
  [switch]$Launch
)

$ErrorActionPreference = "Stop"

$SourceDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$BuildDir = Join-Path $env:LOCALAPPDATA "FlowForge-build"
$LegacyBuildDir = Join-Path $env:LOCALAPPDATA "FlowForge-agy-build"
$InstallDir = Join-Path $env:LOCALAPPDATA "Programs\FlowForge"
$LegacyInstallDir = Join-Path $env:LOCALAPPDATA "Programs\FlowForge-agy"

if ((Test-Path $LegacyBuildDir) -and (-not (Test-Path $BuildDir))) {
  Write-Host "[0/5] Migrating build cache directory from FlowForge-agy-build to FlowForge-build..."
  Move-Item -Force $LegacyBuildDir $BuildDir
}

Write-Host "[1/5] Syncing desktop source to NTFS build directory: $BuildDir"
New-Item -ItemType Directory -Force -Path $BuildDir | Out-Null
foreach ($sub in @("src", "assets")) {
  $dstSub = Join-Path $BuildDir $sub
  if (Test-Path $dstSub) {
    Remove-Item -Recurse -Force $dstSub
  }
  Copy-Item -Recurse -Force (Join-Path $SourceDir $sub) $dstSub
}
Copy-Item -Force (Join-Path $SourceDir "package.json") (Join-Path $BuildDir "package.json")

Push-Location $BuildDir
try {
  $electronExe = Join-Path $BuildDir "node_modules\electron\dist\electron.exe"
  if (-not ($SkipInstall -and (Test-Path $electronExe))) {
    Write-Host "[2/5] Installing npm dependencies (electron & electron-builder)..."
    & npm install --no-audit --no-fund
    if ($LASTEXITCODE -ne 0) {
      throw "npm install failed with exit code $LASTEXITCODE"
    }
  } else {
    Write-Host "[2/5] Skipping npm install (-SkipInstall, cached electron present)."
  }

  Write-Host "[3/5] Building unpacked Windows app with electron-builder..."
  if (Test-Path (Join-Path $BuildDir "dist")) {
    Remove-Item -Recurse -Force (Join-Path $BuildDir "dist")
  }
  $env:CSC_IDENTITY_AUTO_DISCOVERY = "false"
  & npx --no-install electron-builder --win dir
  if ($LASTEXITCODE -ne 0) {
    throw "electron-builder failed with exit code $LASTEXITCODE"
  }

  $builtExe = Join-Path $BuildDir "dist\win-unpacked\FlowForge.exe"
  $rceditExe = Join-Path $BuildDir "node_modules\rcedit\bin\rcedit-x64.exe"
  if (-not (Test-Path $rceditExe)) {
    $rceditExe = Join-Path $BuildDir "node_modules\rcedit\bin\rcedit.exe"
  }
  if (Test-Path $rceditExe) {
    Write-Host "  Embedding icon and Windows metadata via rcedit..."
    & $rceditExe $builtExe --set-icon (Join-Path $BuildDir "assets\icon.ico") --set-version-string "ProductName" "FlowForge" --set-version-string "FileDescription" "FlowForge"
    if ($LASTEXITCODE -ne 0) {
      throw "rcedit failed with exit code $LASTEXITCODE"
    }
  } else {
    Write-Warning "rcedit executable not found; skipping icon embedding."
  }
} finally {
  Pop-Location
}

$UnpackedDir = Join-Path $BuildDir "dist\win-unpacked"
if (-not (Test-Path (Join-Path $UnpackedDir "FlowForge.exe"))) {
  throw "Build artifact not found: $UnpackedDir\FlowForge.exe"
}

Write-Host "[4/5] Deploying to $InstallDir ..."
$running = Get-Process -Name "FlowForge", "FlowForge-agy" -ErrorAction SilentlyContinue
if ($running) {
  Write-Host "  Stopping running FlowForge / legacy FlowForge-agy instance(s)..."
  $running | Stop-Process -Force -ErrorAction SilentlyContinue
  Start-Sleep -Milliseconds 800
}

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
& robocopy $UnpackedDir $InstallDir /MIR /NFL /NDL /NJH /NJS /NC /NS | Out-Null
if ($LASTEXITCODE -gt 7) {
  throw "robocopy failed with exit code $LASTEXITCODE"
}

Write-Host "[5/5] Creating Desktop and Start Menu shortcuts with AppUserModelID..."
$ExePath = Join-Path $InstallDir "FlowForge.exe"
$IconPath = Join-Path $InstallDir "resources\app.asar.unpacked\assets\icon.ico"
if (-not (Test-Path $IconPath)) {
  $IconPath = $ExePath
}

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

$DesktopDir = [Environment]::GetFolderPath("Desktop")
$DesktopLnk = Join-Path $DesktopDir "FlowForge.lnk"
$StartMenuDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
New-Item -ItemType Directory -Force -Path $StartMenuDir | Out-Null
$StartMenuLnk = Join-Path $StartMenuDir "FlowForge.lnk"

[FfaShortcutHelper.ShortcutCreator]::Create($DesktopLnk, $ExePath, $InstallDir, $IconPath, "FlowForge 桌面控制台", "com.flowforge.app")
[FfaShortcutHelper.ShortcutCreator]::Create($StartMenuLnk, $ExePath, $InstallDir, $IconPath, "FlowForge 桌面控制台", "com.flowforge.app")

# Clean up legacy FlowForge-agy shortcuts, install directory, and stale startup entries
foreach ($oldLnk in @(
  (Join-Path $DesktopDir "FlowForge-agy.lnk"),
  (Join-Path $StartMenuDir "FlowForge-agy.lnk")
)) {
  if (Test-Path $oldLnk) {
    Write-Host "  Removing legacy shortcut: $oldLnk"
    Remove-Item -Force $oldLnk -ErrorAction SilentlyContinue
  }
}

if (Test-Path $LegacyInstallDir) {
  Write-Host "  Removing legacy install directory: $LegacyInstallDir"
  Remove-Item -Recurse -Force $LegacyInstallDir -ErrorAction SilentlyContinue
}

$runRegPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
if (Test-Path $runRegPath) {
  $runProps = Get-ItemProperty -Path $runRegPath -ErrorAction SilentlyContinue
  if ($runProps) {
    foreach ($prop in $runProps.PSObject.Properties) {
      if ($prop.MemberType -eq "NoteProperty" -and $prop.Name -notin @("PSPath","PSParentPath","PSChildName","PSDrive","PSProvider")) {
        $val = [string]$prop.Value
        if ($val -like "*Programs\FlowForge-agy*") {
          Write-Host "  Removing legacy Run entry: $($prop.Name)"
          Remove-ItemProperty -Path $runRegPath -Name $prop.Name -ErrorAction SilentlyContinue
        }
      }
    }
  }
}

Write-Host "DONE!"
Write-Host "  Executable : $ExePath"
Write-Host "  Desktop    : $DesktopLnk"
Write-Host "  Start Menu : $StartMenuLnk"

if ($Launch) {
  Start-Process -FilePath $ExePath -WorkingDirectory $InstallDir
}
