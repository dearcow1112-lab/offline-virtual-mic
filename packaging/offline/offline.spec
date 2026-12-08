from pathlib import Path
from PyInstaller.utils.hooks import collect_submodules

source = Path("/source/linux")
analysis = Analysis(
    ["/source/packaging/offline/entry.py"],
    pathex=[str(source)],
    datas=[(str(source / name), ".") for name in
           ("index.html", "worklet.js", "mic_ctl.sh", "stop_installation.py")],
    hiddenimports=collect_submodules("gi.overrides"),
)
# Use the desktop GTK, GLib and typelibs. The bundled PyGObject binding
# also needs the legacy GIRepository ABI, which new desktops may omit.
# Debian libpython links Expat even for the headless uninstall helper.
analysis.binaries = [
    item for item in analysis.binaries
    if item[2] == "EXTENSION" or item[0].startswith(("libpython", "libgirepository-1.0", "libexpat.so"))
]
analysis.datas = [item for item in analysis.datas if not item[0].endswith(".typelib")]
pyz = PYZ(analysis.pure)
executables = [
    EXE(pyz, analysis.scripts, [], exclude_binaries=True, name=name, console=True)
    for name in ("tray", "server", "stop-installation")
]
release = COLLECT(*executables, analysis.binaries, analysis.datas, name="bundle")
