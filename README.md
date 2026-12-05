<h1 align="center">
  <img src="https://github.com/user-attachments/assets/a434ff42-d11a-4341-a5c8-351e7ed0831d" width="80" height="80" alt="TrayGauge logo">
  <br>
  TrayGauge
</h1>

<p align="center"><strong><i>AI usage at a glance, right from your Windows tray.</i></strong></p>
<br>
See how much ChatGPT, Claude, and Gemini usage you have left from the Windows notification area.
 
![TrayGauge tray-ring preview for ChatGPT, Claude, and Gemini](assets/tray-preview.png)
<br>
The **outer ring** shows how much usage you have left in the current period. The **inner ring** shows how much you have left for the week. Double-click the tray icon to see the numbers, or open **Settings** to connect a provider. Once a provider is connected, its sign-in option disappears.

**The tray icon follows your usage.** In single-icon mode, TrayGauge switches to the colors of the provider whose quota it most recently saw change. It reads usage from your account, so a quota change can show up whether you used the desktop app, mobile app, or website on any device signed into that account.

| Provider | How usage updates |
| --- | --- |
| ChatGPT | Live quota checks on a 15-second target interval, with session renewal when needed |
| Claude | Live quota checks on a 30-second target interval, retaining rotated session cookies |
| Gemini | Live checks on a 15-second target interval while the private Gemini session is open in the background. If request discovery is temporarily unavailable, TrayGauge keeps retrying and labels the last captured reading. |

Providers refresh independently. TrayGauge marks the last reading as stale when a request fails and retries after 30 seconds, or 60 seconds if the provider rate-limits the request. Use **Refresh** to check again or **Settings → Reconnect** when prompted. ChatGPT readings reflect the Codex quota available to your account.

## Install

1. Open [Releases](../../releases/latest) and download **TrayGauge-Setup-x64.exe** for 64-bit Windows or **TrayGauge-Setup-x86.exe** for 32-bit Windows.
2. Run setup and open **TrayGauge** from Start. Look under the tray overflow arrow if the icon is hidden.
3. Double-click the tray icon and connect the providers you want to track.

The installer targets Windows 10 version 2004 or newer and Windows 11. It bundles Python and installs Microsoft Edge WebView2 when needed. Internet access is required for sign-in and for the WebView2 download if the runtime is missing. Native Arm64 builds are outside this release.

The setup executables are unsigned, so Windows SmartScreen may show a prompt. SHA-256 checksums are available on the release page.

## Where your session lives

Sign-in opens each provider in a private WebView2 window. Windows DPAPI encrypts saved session data for your Windows account. Use **Settings → Sign out all** to clear the saved sessions. TrayGauge uses the original ChargeGPT storage path so existing users can retain their sessions after upgrading.

TrayGauge is an independent utility. Account and plan support depends on the providers’ web interfaces, which can change. Gemini keeps its Google credentials in the private WebView2 window. After restarting TrayGauge, use **Settings → Reconnect Gemini** to resume live updates from the saved snapshot.

## Build or publish

**GitHub:** In **Actions**, run **Windows installers** to build x64 and x86 installer artifacts. To publish a release, push a new version tag or update `installer/release-version.txt` on `main`. The workflow builds both installers, smoke-tests installation, launch, and uninstall, then publishes the binaries and checksums under **Releases** if both jobs pass.

**Windows:** Install Python 3.12 for the target architecture and Inno Setup 6. From PowerShell in the project folder, run:

```powershell
.\installer\build.ps1 -Arch x64 -Version 0.1.1
```

Use `-Arch x86` with 32-bit Python. The installer and checksum go to `release/`. Add `-SmokeInstall` on a test machine to check installation and uninstall. To run from source, install the packages in `requirements-build.txt` and run `python traygauge.py`.

## License

[MIT](LICENSE)
