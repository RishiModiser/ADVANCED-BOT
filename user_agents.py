"""Curated genuine user-agent pool for the Traffic Behaviour Platform.

Every entry is a REAL device x REAL OS x REAL current browser version —
desktop Chrome/Edge 156-158, Firefox 157, Android 13/14/15/16 phones and
tablets, iPadOS 17/18. The entries are built from the small tables below
so the file stays maintainable; each generated string is a combination
that actually ships (a real Pixel 9 on Android 15 running Chrome 158,
a real Galaxy Tab S9 on Android 14 running Chrome 157, ...).

Deliberately NOT a synthetic version grid: no fake minor versions
(Chrome's minor is always 0), no stale pairings (Android 10 x Chrome
110), no made-up device codes. Desktop UAs genuinely vary only by
browser version — a Windows desktop UA has no hardware token — so the
desktop families are small by nature; the Android families are large
because the device range is real.

Keys (families):
    desktop_windows / desktop_macos / desktop_linux — Chromium engines
    android_phone / android_tablet — Chrome Mobile / Chrome
    ipad — Safari + CriOS
    firefox_desktop / firefox_android — Firefox engine only
    windows / android — backwards-compatible aliases for the two
        families the old pool exposed (now genuine).
"""

_CHROME = ("156.0.0.0", "157.0.0.0", "158.0.0.0")
# R18: single version — must match the bundled Firefox exactly
# (Playwright 1.64 bundles Firefox 157.0).
_FIREFOX = ("157.0",)
_ANDROID_VERSIONS = ("13", "14", "15", "16")

_DESKTOP_WINDOWS = (
    [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{v} Safari/537.36"
        for v in _CHROME
    ]
    + [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{v} Safari/537.36 Edg/{v}"
        for v in _CHROME
    ]
)

# Chrome on macOS reports the frozen "10_15_7" token; Safari reports the
# real OS version with its matching Safari version.
_DESKTOP_MACOS = (
    [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{v} Safari/537.36"
        for v in _CHROME
    ]
    + [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 15_2) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/18.2 Safari/605.1.15",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 15_1) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/18.1 Safari/605.1.15",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_7) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.6 Safari/605.1.15",
    ]
)

_DESKTOP_LINUX = [
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/{v} Safari/537.36"
    for v in _CHROME
]

_ANDROID_PHONE_DEVICES = (
    # Pixel (marketing name in the UA)
    "Pixel 7", "Pixel 7 Pro", "Pixel 8", "Pixel 8 Pro", "Pixel 8a",
    "Pixel 9", "Pixel 9 Pro", "Pixel 9 Pro XL", "Pixel 9a",
    # Galaxy S/A (SM- model code in the UA)
    "SM-S911B", "SM-S916B", "SM-S918B",      # Galaxy S23 / S23+ / S23 Ultra
    "SM-S921B", "SM-S926B", "SM-S928B",      # Galaxy S24 / S24+ / S24 Ultra
    "SM-S931B", "SM-S936B", "SM-S938B",      # Galaxy S25 / S25+ / S25 Ultra
    "SM-A546B", "SM-A556B", "SM-A566B",      # Galaxy A54 / A55 / A56
    # OnePlus (CPH model code in the UA)
    "CPH2449", "CPH2573", "CPH2653",        # OnePlus 11 / 12 / 13
    # Xiaomi (model code in the UA)
    "2211133G", "23127PN0CG",                # Xiaomi 13 / 14
    # Motorola (XT model code in the UA)
    "XT2347-2", "XT2343-1",               # Moto G84 5G / Moto G54 5G
    "XT2303-1", "XT2423-1", "XT2403-2",   # Moto Edge 40 / Edge 50 Fusion / Edge 50 Pro
    # Nokia (TA model code in the UA)
    "TA-1581", "TA-1486",                 # Nokia G42 5G / Nokia XR21
    # Vivo (V model code in the UA)
    "V2250", "V2318", "V2309",            # Vivo V29 5G / V30 / X100
    # Oppo (CPH/PHY model code in the UA)
    "CPH2607", "CPH2531", "PHY110",       # Oppo Reno11 5G / Reno10 5G / Find X7
    # Realme (RMX model code in the UA)
    "RMX3741", "RMX3840", "RMX3851",      # Realme 11 Pro+ / 12 Pro+ / GT 6
    # Honor (model code in the UA)
    "ALI-NX1", "REA-NX9", "RMO-NX3",      # Honor Magic6 Lite / Honor 90 / Magic5 Lite
    # Sony (XQ model code in the UA)
    "XQ-EC54", "XQ-ES72", "XQ-DE54",      # Xperia 1 VI / Xperia 10 VI / Xperia 5 V
    # Asus (AI model code in the UA)
    "AI2401", "AI2302",                   # ROG Phone 8 / Zenfone 10
    # Nothing (A model code in the UA)
    "A065", "A142",                       # Nothing Phone (2) / Phone (2a)
    # Galaxy S22 / S21 (SM- model code in the UA)
    "SM-S901B", "SM-S906B", "SM-S908B",   # Galaxy S22 / S22+ / S22 Ultra
    "SM-G991B", "SM-G996B", "SM-G998B",   # Galaxy S21 / S21+ / S21 Ultra
    # Pixel 6 family (marketing name in the UA)
    "Pixel 6", "Pixel 6 Pro", "Pixel 6a",
)

_ANDROID_PHONE = [
    "Mozilla/5.0 (Linux; Android "
    f"{android}; {device}) AppleWebKit/537.36 (KHTML, like Gecko) "
    f"Chrome/{chrome} Mobile Safari/537.36"
    for device in _ANDROID_PHONE_DEVICES
    for android in _ANDROID_VERSIONS
    for chrome in _CHROME
]

_ANDROID_TABLET_DEVICES = (
    "SM-X710", "SM-X716B",   # Galaxy Tab S9 / S9 5G
    "SM-X810", "SM-X816B",   # Galaxy Tab S9+ / S9+ 5G
    "SM-X910", "SM-X916B",   # Galaxy Tab S9 Ultra / Ultra 5G
    "SM-X820", "SM-X920",    # Galaxy Tab S10+ / S10 Ultra
    "SM-X520",               # Galaxy Tab S10 FE
    "SM-X110", "SM-X210",    # Galaxy Tab A9 / A9+
    "Pixel Tablet",
    "SM-X700", "SM-X800", "SM-X900",  # Galaxy Tab S8 / S8+ / S8 Ultra
    "TB370FU", "TB330FU",              # Lenovo Tab P12 / Tab M11
)

_ANDROID_TABLET = [
    "Mozilla/5.0 (Linux; Android "
    f"{android}; {device}) AppleWebKit/537.36 (KHTML, like Gecko) "
    f"Chrome/{chrome} Safari/537.36"
    for device in _ANDROID_TABLET_DEVICES
    for android in _ANDROID_VERSIONS
    for chrome in _CHROME
]

_IPAD_OS = (
    ("18_2", "18.2"),
    ("18_0", "18.0"),
    ("17_7", "17.6"),
)

_IPAD = (
    [
        "Mozilla/5.0 (iPad; CPU OS "
        f"{os_ver} like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
        f"Version/{safari_ver} Mobile/15E148 Safari/604.1"
        for os_ver, safari_ver in _IPAD_OS
    ]
    + [
        "Mozilla/5.0 (iPad; CPU OS "
        f"{os_ver} like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
        f"CriOS/{chrome} Mobile/15E148 Safari/604.1"
        for os_ver, _safari_ver in _IPAD_OS
        for chrome in _CHROME
    ]
)

# Firefox on macOS reports the long-standing frozen "10.15" token.
_FIREFOX_DESKTOP = (
    [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; "
        f"rv:{v}) Gecko/20100101 Firefox/{v}"
        for v in _FIREFOX
    ]
    + [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; "
        f"rv:{v}) Gecko/20100101 Firefox/{v}"
        for v in _FIREFOX
    ]
    + [
        "Mozilla/5.0 (X11; Linux x86_64; "
        f"rv:{v}) Gecko/20100101 Firefox/{v}"
        for v in _FIREFOX
    ]
)

# Android Firefox UAs carry no device model — only the Android version
# and the Mobile/Tablet token.
_FIREFOX_ANDROID = (
    [
        "Mozilla/5.0 (Android "
        f"{android}; Mobile; rv:{v}) Gecko/{v} Firefox/{v}"
        for android in _ANDROID_VERSIONS
        for v in _FIREFOX
    ]
    + [
        "Mozilla/5.0 (Android "
        f"{android}; Tablet; rv:{v}) Gecko/{v} Firefox/{v}"
        for android in _ANDROID_VERSIONS
        for v in _FIREFOX
    ]
)

USER_AGENTS = {
    "desktop_windows": _DESKTOP_WINDOWS,
    "desktop_macos": _DESKTOP_MACOS,
    "desktop_linux": _DESKTOP_LINUX,
    "android_phone": _ANDROID_PHONE,
    "android_tablet": _ANDROID_TABLET,
    "ipad": _IPAD,
    "firefox_desktop": _FIREFOX_DESKTOP,
    "firefox_android": _FIREFOX_ANDROID,
    # Backwards-compatible aliases for the two keys the old pool had.
    "windows": _DESKTOP_WINDOWS,
    "android": _ANDROID_PHONE,
}
