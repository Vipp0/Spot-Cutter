# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.win32.versioninfo import (
    VSVersionInfo, FixedFileInfo, StringFileInfo, StringTable, StringStruct,
    VarFileInfo, VarStruct)

# La "carta d'identità" dell'exe (Proprietà → Dettagli): versione presa da versione.py
VERSIONE = {}
exec(open('versione.py', encoding='utf-8').read(), VERSIONE)
VERSIONE = VERSIONE['VERSIONE']
_numeri = tuple(int(n) for n in VERSIONE.split('.')) + (0,) * (4 - len(VERSIONE.split('.')))
version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=_numeri, prodvers=_numeri),
    kids=[
        StringFileInfo([StringTable('041004B0', [
            StringStruct('CompanyName', 'Vipp0'),
            StringStruct('FileDescription', 'Spot Cutter'),
            StringStruct('FileVersion', VERSIONE),
            StringStruct('InternalName', 'SpotCutter'),
            StringStruct('LegalCopyright', 'Copyright (c) 2026 Vipp0 - MIT License'),
            StringStruct('OriginalFilename', 'SpotCutter.exe'),
            StringStruct('ProductName', 'Spot Cutter'),
            StringStruct('ProductVersion', VERSIONE),
            StringStruct('Comments', 'Taglia le sequenze di spot TV nei singoli clip'),
        ])]),
        VarFileInfo([VarStruct('Translation', [0x0410, 1200])]),
    ],
)


a = Analysis(
    ['avvio.py'],
    pathex=[],
    binaries=[],
    datas=[('style.qss', '.'), ('Spot_Cutter.ico', '.'), ('Spot_cutter_logo.png', '.'), ('Spot_cutter_text.png', '.'), ('spunta.png', '.'), ('spunta@2x.png', '.'), ('meno.png', '.'), ('meno@2x.png', '.'), ('novita.json', '.'), ('lingua_en.json', '.')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='SpotCutter',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    icon='Spot_Cutter.ico',
    version=version_info,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='SpotCutter',
)
