# -*- mode: python ; coding: utf-8 -*-

# GoLogin model: Playwright browsers are NOT bundled into the exe.
# They are large (~150-170 MB Chromium, ~90 MB Firefox) and versioned
# with Playwright, so they are downloaded on first run from the
# Downloads section instead (always the revision matching the pinned
# Playwright). Bundling them also broke installs: a bundled browser
# lives in PyInstaller's onefile temp dir (_MEIPASS), which is deleted
# on exit — so a browser installed at runtime vanished on restart and
# had to be re-downloaded every launch. The installer is ~200 MB
# smaller without them, and browser installs now persist in the
# per-user app-data folder (see app_runtime.browser_root).
a = Analysis(
    ['humanexbot_v5.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('assets/humanex_bot_v5.svg', 'assets'),
        ('assets/humanex_bot_v5.ico', 'assets'),
        ('version.json', '.'),
        ('requirements.txt', '.'),
    ],
    hiddenimports=[
        'PySide6.QtCore',
        'PySide6.QtGui',
        'PySide6.QtWidgets',
        'playwright',
        'playwright.async_api',
        'playwright.sync_api',
        'playwright._impl',
        'dateutil',
        'aiohttp',
        'activation_dialog',
        'license_client',
        'startup_diagnostics',
        'app_runtime',
        'platform_behavior',
        'dependency_manager',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='HumanexBot',
    debug=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='assets/humanex_bot_v5.ico',
)
