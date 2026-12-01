# TrayGauge

**AI usage at a glance, right from your Windows tray.**

See how much ChatGPT, Claude, and Gemini usage you have left from the Windows notification area.

![TrayGauge tray-ring preview for ChatGPT, Claude, and Gemini](assets/tray-preview.png)

The **outer ring** shows your current-period balance. The **inner ring** shows your weekly balance. Double-click the tray icon to see the numbers or select **Settings** to connect a provider. Once a provider is connected, its sign-in option disappears.

| Provider | How usage updates |
| --- | --- |
| ChatGPT | Live quota checks on a two-second target interval |
| Claude | Live quota checks on a two-second target interval |
| Gemini | Snapshot captured from the Usage limits page during sign-in |

TrayGauge runs one refresh worker and redraws the tray only when the displayed values change. After a failed request, it pauses requests to that provider for 30 seconds.

## Install

1. Open [Releases](../../releases/latest) and download **TrayGauge-Setup-x64.exe** for 64-bit Windows or **TrayGauge-Setup-x86.exe** for 32-bit Windows.
2. Run setup and open **TrayGauge** from Start. Look under the tray overflow arrow if its icon is hidden.
3. Double-click the icon and connect the providers you want to track.

The installer targets Windows 10 version 2004 or newer and Windows 11. It bundles Python and installs Microsoft Edge WebView2 when needed. An internet connection is required for sign-in and for the WebView2 download if the runtime is missing. Native Arm64 builds are outside this release. The setup executables are unsigned, so Windows SmartScreen may prompt before launch. SHA-256 checksums are included on the release page.

## Where your session lives

Sign-in opens each provider in a private WebView2 window. Saved session data is encrypted with Windows DPAPI for your Windows account. Use **Settings → Sign out all** to clear the saved sessions. TrayGauge keeps the original ChargeGPT session storage path so existing Windows users can retain their sessions after upgrading.

TrayGauge is an independent utility. Account and plan support depends on the providers' web interfaces, which can change. Gemini usage remains a snapshot after its sign-in window closes.

## Build or publish

**GitHub:** Upload the contents of this folder, including `.github`. In **Actions**, run **Windows installers** to produce x64 and x86 build artifacts. To publish the installers, push a version tag in the form `v0.1.0`. The workflow builds both installers, smoke-tests silent installation, launch, and uninstall, then publishes the binaries and checksums under **Releases** if both jobs pass.

**Windows:** Install Python 3.12 for the target architecture and Inno Setup 6. Run the build from PowerShell in this folder.

```powershell
./installer/build.ps1 -Arch x64 -Version 0.1.0
```

Use `-Arch x86` with 32-bit Python. The installer and checksum go to `release/`. Add `-SmokeInstall` on a test machine to check the installation and uninstall. To run from source, install the packages in `requirements-build.txt` and run `python traygauge.py`.

Keep local `usage_config.json` and `*.dpapi` files out of public releases. They may contain account session data.
