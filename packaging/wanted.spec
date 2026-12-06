# PyInstaller build for the Windows app (Wanted.exe, no Python needed).
# Build from the repo root:
#   python packaging/make_icon.py packaging/wanted.ico
#   pyinstaller packaging/wanted.spec --noconfirm
# Output: dist/Wanted/Wanted.exe plus its _internal folder. Zip the whole
# dist/Wanted folder; config.ini and data/ are created next to Wanted.exe.
import os
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))
ICON = os.path.join(SPECPATH, "wanted.ico")

a = Analysis(
    [os.path.join(ROOT, "plex_wanted.py")],
    pathex=[ROOT],
    datas=[
        (os.path.join(ROOT, "templates"), "templates"),
        (os.path.join(ROOT, "config.example.ini"), "."),
        (os.path.join(ROOT, "PRIVACY.md"), "."),
    ] + collect_data_files("tzdata"),
    hiddenimports=collect_submodules("wanted") + collect_submodules("tzdata"),
    excludes=["tkinter", "unittest", "pydoc_data"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Wanted",
    console=True,  # the window shows the address and closing it stops the app
    icon=ICON if os.path.exists(ICON) else None,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="Wanted", upx=False)
