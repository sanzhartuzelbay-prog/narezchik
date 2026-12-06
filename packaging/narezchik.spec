# Сборка Нарезчик.exe (PyInstaller). Запускается из build.bat.
from pathlib import Path

ROOT = Path(SPECPATH).parent

# Свойства файла Narezchik.exe («Свойства → Подробно») — номер версии берётся из VERSION
VER = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
nums = tuple((list(map(int, VER.split(".")[:3])) + [0, 0, 0, 0])[:4])
VERSION_INFO = ROOT / "build" / "version_info.txt"
VERSION_INFO.parent.mkdir(parents=True, exist_ok=True)
VERSION_INFO.write_text(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={nums}, prodvers={nums}, mask=0x3f, flags=0x0,
                    OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('041904B0', [
      StringStruct('FileDescription', 'Lumon'),
      StringStruct('ProductName', 'Lumon'),
      StringStruct('FileVersion', '{VER}'),
      StringStruct('ProductVersion', '{VER}'),
      StringStruct('OriginalFilename', 'Narezchik.exe')])]),
    VarFileInfo([VarStruct('Translation', [0x0419, 1200])])
  ]
)
""", encoding="utf-8")

a = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT)],
    datas=[
        (str(ROOT / "bin" / "ffmpeg.exe"), "bin"),
        (str(ROOT / "bin" / "ffprobe.exe"), "bin"),
        (str(ROOT / "bin" / "libmpv-2.dll"), "bin"),
        (str(ROOT / "VERSION"), "."),
        (str(ROOT / "packaging" / "icon.ico"), "."),
        (str(ROOT / "app" / "trt_worker"), "trt_worker"),   # движок TensorRT для «Плавности»
    ],
    hiddenimports=["mpv"],
    excludes=["tkinter", "py7zr", "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets",
              "PySide6.Qt3DCore", "PySide6.QtQuick", "PySide6.QtQml", "PySide6.QtPdf"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="Narezchik",
    icon=str(ROOT / "packaging" / "icon.ico"),
    console=False,          # без чёрного окна
    upx=False,
    version=str(VERSION_INFO),
)
coll = COLLECT(exe, a.binaries, a.datas, name="Narezchik", upx=False)
