# Local Web Mic for Linux

Use Android Chrome as a system microphone over your phone’s Wi-Fi hotspot. The desktop tray creates a `Phone_WebMic` input for applications such as Chrome, OBS and Audacity.

## Debian, Ubuntu, Kali, Mint or Pop!_OS (x86-64)

Download `local-web-mic_1.0.0_amd64.deb` from **Releases** into **Downloads**, then run:

```bash
sudo apt install ~/Downloads/local-web-mic_1.0.0_amd64.deb
```

For an offline installation with the system dependencies already installed, run:

```bash
sudo dpkg -i ~/Downloads/local-web-mic_1.0.0_amd64.deb
```

Open **Local Web Mic** from the Applications menu. You can delete the downloaded `.deb` after installation. The app includes its own Python runtime. Your credentials live in `${XDG_STATE_HOME:-~/.local/state}/local-web-mic` and are preserved across Debian package upgrades.

## Fedora, Arch, Manjaro or other Linux (x86-64)

Download `local-web-mic-linux-offline-x86_64.zip` from **Releases**, unzip it, then open a terminal in the extracted folder and run:

```bash
./install.sh
```

The ZIP includes Python and installs without internet or sudo. Open **Local Web Mic** from the Applications menu. Both installers start the tray in the **OFF** state when you next sign in.

The x86-64 installers require glibc 2.36 or newer, GTK3 and its GI typelibs, PulseAudio or PipeWire-Pulse command-line tools (`pactl` and `pacat`), OpenSSL 3, `ip` and `flock`. If a machine is missing a system dependency, install it from your distribution’s packages or offline media. Ayatana AppIndicator integrates with compatible panels. The app offers a controls window when a supported panel icon is unavailable. Connect over Wi-Fi with a private IPv4 address.

## 32-bit or ARM Linux

Use the `linux/` source directory with Python 3.10 or newer. On Debian-family systems, run `cd linux` and `./install.sh`. On other distributions, install the system requirements above and your distro’s PyGObject bindings, then run:

```bash
cd linux
python3 -m venv --system-site-packages .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python tray.py
```

Source installation may need packages for your architecture.

## Windows 10 / 11 (64-bit)

1. Download `OfflineVirtualMic-Windows.exe` from **Releases**.
2. Install the free [VB-Cable driver](https://vb-audio.com/Cable/) once. Then double-click the executable and use its system tray menu.
3. Choose **Start Phone Mic**, then **Show Phone URL & QR Code**. Open the QR link on your phone and select **CABLE Output** as the microphone in your Windows app.

After downloading the executable and driver, the mic works offline over local Wi-Fi or a phone hotspot. Windows stores the token and certificate in `%LOCALAPPDATA%\OfflineVirtualMic`. If Windows Firewall asks, allow access for the private network you use for the mic.

To build the executable on GitHub, open **Actions → Build Windows → Run workflow**. Download **OfflineVirtualMic-Windows** from the completed run’s artifacts. A `v*` tag build also attaches the executable and checksum to that tag’s Release.

## Connect your phone

1. Connect Linux to your phone’s mobile hotspot. From the tray, select **Start Phone Mic**, then **Show Phone URL & QR Code**.
2. Scan the QR code and open the link in Android Chrome. Chrome may offer **Advanced → Proceed** for the self-signed certificate. Proceed only on a hotspot you control. The URL contains the secret token, so keep it private.
3. Tap **MIC ON** and allow microphone access. Select `Phone_WebMic` in your desktop app if it does not follow the system input.
4. Tap **STOP / DISCONNECT** on your phone or **Stop Phone Mic** in the tray. To invalidate a previous QR link, choose **Rotate Secret Token**.

## Security highlights

The server binds to one private Wi-Fi IPv4 address and checks the WebSocket Host and Origin. It allows one authenticated phone at a time and temporarily bans an IP after three failed authentication attempts within five minutes. The token and TLS key are private to the desktop user. AudioWorklet sends 48 kHz mono PCM over WSS, and the app streams it to the Linux sound server without creating audio files. Stop closes the listener and removes the virtual mic. After 30 minutes without a connected phone, the tray returns to **OFF** automatically.

A browser exception for a self-signed certificate does not independently authenticate the desktop. Chrome behavior can vary by Android version. If Chrome refuses microphone capture after the warning, press **Stop Phone Mic** in the tray.

## Uninstall

For the Debian package, run `sudo apt remove local-web-mic`. This stops package processes and removes system launchers and files. APT leaves each user’s private state in that user’s home directory. To discard the package token and certificate, delete that user’s `local-web-mic` state directory after uninstalling.

For the offline ZIP, run `./uninstall.sh` from the extracted folder or `~/.local/share/local-web-mic/uninstall.sh`. It stops the installed processes, removes the virtual microphone, and removes the bundle and its credentials. Older shortcuts saved during installation are restored.

## Build and verify

Run `./packaging/build_offline.sh` with Docker, Python 3 with venv support, zip, and build-time internet access. It builds in Debian 12 x86-64 and writes the release ZIP to `dist/`. Use `./packaging/build_deb.sh` for the Debian package. The Debian builder stages its own copy of the compiled bundle.

Upload the ZIP and Debian package from `dist/` as GitHub Release assets. The repository ignores `dist/` and build output. The installer generates the token and TLS key locally per installation.

Run `test_security.py` using the source development environment with Node.js and the tray server stopped. It opens and closes port 8443, tests the live audio server and rotates its test token.
