"""Curated genuine user-agent pool for the Traffic Behaviour Platform.

Every entry is a REAL device x REAL OS x REAL current browser version —
desktop Chrome/Edge 156-159, Firefox 157, Android 12/13/14/15/16 phones and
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
    firefox_desktop / firefox_android_phone / firefox_android_tablet
        — Firefox engine only
    windows / android — backwards-compatible aliases for the two
        families the old pool exposed (now genuine).

Per-device Android ranges (M7): a device is only crossed with the
Android versions it actually shipped/updated to (see _ANDROID_RANGE),
so no Pixel 3 on Android 16 or Tab S5e on Android 12 is ever
generated. Devices absent from the table keep the full 12–16 range.
"""

import re
from typing import Dict, Optional, Tuple

# Chrome 159 is real: early stable 159.0.8154.33/.34 since 24 Nov 2026
# (full stable 8 Dec 2026) — verified from Google's release notes.
_CHROME = ("156.0.0.0", "157.0.0.0", "158.0.0.0", "159.0.0.0")
# R18: single version — must match the bundled Firefox exactly
# (Playwright 1.64 bundles Firefox 157.0).
_FIREFOX = ("157.0",)
# Android 12 added in the Round 18 amend — Chrome 156-159 runs on
# Android 8+, so Android 12 x current Chrome is a genuine pairing.
_ANDROID_VERSIONS = ("12", "13", "14", "15", "16")

# Per-device supported Android range (M7): (first, last) Android
# version the device shipped/updated to, as MAJOR versions. The old
# global cross-product paired every device with every version, which
# generated combinations that never shipped (Pixel 3 x Android 13-16,
# Pixel 10 x Android 12-15, Galaxy S20 x Android 14-16, ...). Only
# the entries this table is sure about are listed; any device absent
# here keeps the full 12-16 range. Ranges are bounds, not promises
# that every intermediate update shipped in every region.
_ANDROID_RANGE = {
    # Pixel — launch version is the floor, last update the ceiling.
    "Pixel 3": ("12", "12"), "Pixel 3 XL": ("12", "12"),
    "Pixel 4": ("12", "13"), "Pixel 4 XL": ("12", "13"),
    "Pixel 4a": ("12", "13"),
    "Pixel 5": ("12", "14"), "Pixel 5a": ("12", "14"),
    "Pixel 7": ("13", "16"), "Pixel 7 Pro": ("13", "16"),
    "Pixel 7a": ("13", "16"),
    "Pixel 8": ("14", "16"), "Pixel 8 Pro": ("14", "16"),
    "Pixel 8a": ("14", "16"),
    "Pixel 9": ("14", "16"), "Pixel 9 Pro": ("14", "16"),
    "Pixel 9 Pro XL": ("14", "16"), "Pixel 9a": ("14", "16"),
    "Pixel 10": ("16", "16"), "Pixel 10 Pro": ("16", "16"),
    "Pixel Fold": ("13", "16"),
    # Galaxy S — S20/Note20 stopped at 13, S21 at 15, S23/S24/S25
    # ship with 13/14/15. (B-suffix models are the international
    # variants; the OS range is the same either way.)
    "SM-G980F": ("12", "13"), "SM-G985F": ("12", "13"),
    "SM-G988B": ("12", "13"),  # Galaxy S20 / S20+ / S20 Ultra
    "SM-G991B": ("12", "15"), "SM-G996B": ("12", "15"),
    "SM-G998B": ("12", "15"),  # Galaxy S21 / S21+ / S21 Ultra
    "SM-G990B": ("12", "15"),  # Galaxy S21 FE
    "SM-N986B": ("12", "13"),  # Galaxy Note20 Ultra
    "SM-S911B": ("13", "16"), "SM-S916B": ("13", "16"),
    "SM-S918B": ("13", "16"),  # Galaxy S23 / S23+ / S23 Ultra
    "SM-S921B": ("14", "16"), "SM-S926B": ("14", "16"),
    "SM-S928B": ("14", "16"),  # Galaxy S24 / S24+ / S24 Ultra
    "SM-S931B": ("15", "16"), "SM-S936B": ("15", "16"),
    "SM-S938B": ("15", "16"),  # Galaxy S25 / S25+ / S25 Ultra
    "SM-S711B": ("13", "16"),  # Galaxy S23 FE
    # Galaxy A/M
    "SM-A546B": ("13", "16"),  # Galaxy A54
    "SM-A556B": ("14", "16"),  # Galaxy A55
    "SM-A566B": ("15", "16"),  # Galaxy A56
    "SM-A528B": ("12", "14"),  # Galaxy A52s
    "SM-A346B": ("13", "16"),  # Galaxy A34
    "SM-A715F": ("12", "13"),  # Galaxy A71
    "SM-A515F": ("12", "13"),  # Galaxy A51
    "SM-M346B": ("13", "16"),  # Galaxy M34
    # Galaxy Z — Fold5/Flip5 ship with 13.
    "SM-F946B": ("13", "16"), "SM-F731B": ("13", "16"),
    # OnePlus
    "CPH2449": ("13", "16"),  # OnePlus 11
    "CPH2573": ("14", "16"),  # OnePlus 12
    "CPH2653": ("15", "16"),  # OnePlus 13
    "CPH2493": ("13", "16"),  # OnePlus Nord 3
    # Xiaomi — Redmi Note 10 Pro / POCO F3 stopped at 13,
    # POCO X3 Pro at 12.
    "2211133G": ("13", "16"),  # Xiaomi 13
    "23127PN0CG": ("14", "16"),  # Xiaomi 14
    "M2101K6G": ("12", "13"),  # Redmi Note 10 Pro
    "M2012K11AG": ("12", "13"),  # POCO F3
    "M2102J20SG": ("12", "12"),  # POCO X3 Pro
    # Motorola — G100/G200/G60 stopped at 13, G30 at 12.
    "XT2347-2": ("13", "16"),  # Moto G84 5G
    "XT2343-1": ("13", "16"),  # Moto G54 5G
    "XT2303-1": ("13", "16"),  # Moto Edge 40
    "XT2423-1": ("14", "16"),  # Moto Edge 50 Fusion
    "XT2403-2": ("14", "16"),  # Moto Edge 50 Pro
    "XT2231-1": ("13", "16"),  # Moto G73
    "XT2125-1": ("12", "13"),  # Moto G100
    "XT2175-1": ("12", "13"),  # Moto G200
    "XT2135-1": ("12", "13"),  # Moto G60
    "XT2129-1": ("12", "12"),  # Moto G30
    # Nokia
    "TA-1581": ("13", "16"),  # Nokia G42 5G
    "TA-1486": ("13", "16"),  # Nokia XR21
    # Vivo / Oppo / Realme / Honor
    "V2250": ("13", "16"),  # Vivo V29 5G
    "V2318": ("14", "16"),  # Vivo V30
    "V2309": ("14", "16"),  # Vivo X100
    "CPH2607": ("14", "16"),  # Oppo Reno11 5G
    "CPH2531": ("13", "16"),  # Oppo Reno10 5G
    "PHY110": ("14", "16"),  # Oppo Find X7
    "RMX3741": ("13", "16"),  # Realme 11 Pro+
    "RMX3840": ("14", "16"),  # Realme 12 Pro+
    "RMX3851": ("14", "16"),  # Realme GT 6
    "RMX3686": ("13", "16"),  # Realme 10 Pro+
    "ALI-NX1": ("13", "16"),  # Honor Magic6 Lite
    "REA-NX9": ("13", "16"),  # Honor 90
    "RMO-NX3": ("13", "16"),  # Honor Magic5 Lite
    "PGT-N19": ("13", "16"),  # Honor Magic5 Pro
    "BVL-N49": ("14", "16"),  # Honor Magic6 Pro
    # Sony
    "XQ-EC54": ("14", "16"),  # Xperia 1 VI
    "XQ-ES72": ("14", "16"),  # Xperia 10 VI
    "XQ-DE54": ("13", "16"),  # Xperia 5 V
    "XQ-CT72": ("12", "14"),  # Xperia 1 IV
    "XQ-CQ72": ("12", "14"),  # Xperia 5 IV
    "XQ-CC72": ("12", "14"),  # Xperia 10 IV
    "XQ-DQ72": ("13", "16"),  # Xperia 1 V
    "XQ-DC72": ("13", "16"),  # Xperia 10 V
    # Asus / Nothing
    "AI2401": ("14", "16"),  # ROG Phone 8
    "AI2302": ("13", "16"),  # Zenfone 10
    "AI2205": ("13", "16"),  # ROG Phone 7
    "AI2202": ("12", "14"),  # Zenfone 9
    "A065": ("13", "16"),  # Nothing Phone (2)
    "A142": ("14", "16"),  # Nothing Phone (2a)
    "A063": ("12", "15"),  # Nothing Phone (1)
    # Tablets — Tab S6 stopped at 12, Tab S7/S7+/S6 Lite/S7 FE at 13,
    # Tab A7/A7 Lite at 12/14, Tab P11/P11 Pro at 12.
    "SM-X710": ("13", "16"), "SM-X716B": ("13", "16"),
    "SM-X810": ("13", "16"), "SM-X816B": ("13", "16"),
    "SM-X910": ("13", "16"), "SM-X916B": ("13", "16"),
    "SM-X820": ("14", "16"), "SM-X920": ("14", "16"),
    "SM-X520": ("15", "16"),  # Galaxy Tab S10 FE
    "SM-X110": ("13", "16"), "SM-X210": ("13", "16"),
    "Pixel Tablet": ("13", "16"),
    "TB370FU": ("13", "16"),  # Lenovo Tab P12
    "TB330FU": ("14", "16"),  # Lenovo Tab M11
    "SM-T870": ("12", "13"), "SM-T970": ("12", "13"),
    "SM-T860": ("12", "12"),  # Galaxy Tab S6
    "SM-P610": ("12", "13"),  # Galaxy Tab S6 Lite
    "SM-X200": ("12", "14"),  # Galaxy Tab A8
    "SM-T500": ("12", "12"),  # Galaxy Tab A7
    "SM-T733": ("12", "13"),  # Galaxy Tab S7 FE
    "SM-X510": ("13", "16"), "SM-X610": ("13", "16"),
    "SM-T220": ("12", "14"),  # Galaxy Tab A7 Lite
    "TB-J606F": ("12", "12"),  # Lenovo Tab P11
    "TB-J706F": ("12", "12"),  # Lenovo Tab P11 Pro
    "23043RP34G": ("13", "16"),  # Xiaomi Pad 6
    "21051182G": ("12", "14"),  # Xiaomi Pad 5
    "OPD2203": ("13", "16"),  # OnePlus Pad
}


def _android_versions_for(device: str) -> Tuple[str, ...]:
    """Android versions this device genuinely runs (M7).

    Defaults to the full pool range for devices with no entry in
    _ANDROID_RANGE. Two-digit versions compare correctly as strings.
    """
    low, high = _ANDROID_RANGE.get(
        device, (_ANDROID_VERSIONS[0], _ANDROID_VERSIONS[-1])
    )
    return tuple(v for v in _ANDROID_VERSIONS if low <= v <= high)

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
    "Pixel 3", "Pixel 3 XL", "Pixel 4", "Pixel 4 XL", "Pixel 4a",
    "Pixel 5", "Pixel 5a", "Pixel 7a", "Pixel 10", "Pixel 10 Pro",
    "Pixel Fold",
    # Galaxy S/A (SM- model code in the UA)
    "SM-S911B", "SM-S916B", "SM-S918B",      # Galaxy S23 / S23+ / S23 Ultra
    "SM-S921B", "SM-S926B", "SM-S928B",      # Galaxy S24 / S24+ / S24 Ultra
    "SM-S931B", "SM-S936B", "SM-S938B",      # Galaxy S25 / S25+ / S25 Ultra
    "SM-A546B", "SM-A556B", "SM-A566B",      # Galaxy A54 / A55 / A56
    "SM-G980F", "SM-G985F", "SM-G988B",      # Galaxy S20 / S20+ / S20 Ultra
    "SM-G990B", "SM-S711B", "SM-N986B",      # Galaxy S21 FE / S23 FE / Note20 Ultra
    "SM-A528B", "SM-A536B", "SM-A346B",      # Galaxy A52s / A53 / A34
    "SM-A715F", "SM-A515F", "SM-A336B",      # Galaxy A71 / A51 / A33
    "SM-M346B",                              # Galaxy M34
    "SM-F946B", "SM-F731B", "SM-F936B", "SM-F721B",  # Galaxy Z Fold5 / Z Flip5 / Z Fold4 / Z Flip4
    # OnePlus (CPH model code in the UA)
    "CPH2449", "CPH2573", "CPH2653",        # OnePlus 11 / 12 / 13
    "CPH2493",                              # OnePlus Nord 3
    # Xiaomi (model code in the UA)
    "2211133G", "23127PN0CG",                # Xiaomi 13 / 14
    "M2101K6G", "M2012K11AG", "M2102J20SG",  # Redmi Note 10 Pro / POCO F3 / POCO X3 Pro
    "2201123G",                              # Xiaomi 12
    # Motorola (XT model code in the UA)
    "XT2347-2", "XT2343-1",               # Moto G84 5G / Moto G54 5G
    "XT2303-1", "XT2423-1", "XT2403-2",   # Moto Edge 40 / Edge 50 Fusion / Edge 50 Pro
    "XT2231-1", "XT2203-1", "XT2125-1",   # Moto G73 / Edge 30 / G100
    "XT2175-1", "XT2135-1", "XT2129-1",   # Moto G200 / G60 / G30
    # Nokia (TA model code in the UA)
    "TA-1581", "TA-1486",                 # Nokia G42 5G / Nokia XR21
    "TA-1490", "TA-1418",                 # Nokia G60 / Nokia G21
    # Vivo (V model code in the UA)
    "V2250", "V2318", "V2309",            # Vivo V29 5G / V30 / X100
    # Oppo (CPH/PHY model code in the UA)
    "CPH2607", "CPH2531", "PHY110",       # Oppo Reno11 5G / Reno10 5G / Find X7
    # Realme (RMX model code in the UA)
    "RMX3741", "RMX3840", "RMX3851",      # Realme 11 Pro+ / 12 Pro+ / GT 6
    "RMX3301", "RMX3393", "RMX3686",      # Realme GT 2 Pro / 9 Pro+ / 10 Pro+
    # Honor (model code in the UA)
    "ALI-NX1", "REA-NX9", "RMO-NX3",      # Honor Magic6 Lite / Honor 90 / Magic5 Lite
    "PGT-N19", "BVL-N49",                 # Honor Magic5 Pro / Magic6 Pro
    # Sony (XQ model code in the UA)
    "XQ-EC54", "XQ-ES72", "XQ-DE54",      # Xperia 1 VI / Xperia 10 VI / Xperia 5 V
    "XQ-CT72", "XQ-CQ72", "XQ-CC72",      # Xperia 1 IV / Xperia 5 IV / Xperia 10 IV
    "XQ-DQ72", "XQ-DC72",                 # Xperia 1 V / Xperia 10 V
    # Asus (AI model code in the UA)
    "AI2401", "AI2302",                   # ROG Phone 8 / Zenfone 10
    "AI2205", "AI2201", "AI2202",         # ROG Phone 7 / ROG Phone 6 / Zenfone 9
    # Nothing (A model code in the UA)
    "A065", "A142",                       # Nothing Phone (2) / Phone (2a)
    "A063",                               # Nothing Phone (1)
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
    for android in _android_versions_for(device)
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
    "SM-T870", "SM-T970", "SM-T860",   # Galaxy Tab S7 / S7+ / S6
    "SM-P610", "SM-X200", "SM-T500",   # Galaxy Tab S6 Lite / Tab A8 / Tab A7
    "SM-T733", "SM-X510", "SM-X610",   # Galaxy Tab S7 FE / Tab S9 FE / Tab S9 FE+
    "SM-T220",               # Galaxy Tab A7 Lite
    # Dropped (M7): SM-T720 (Galaxy Tab S5e, last update Android 11)
    # and TB-X605F (Lenovo Tab M10, last update Android 10) have NO
    # supported version inside this pool's 12-16 floor — every
    # combination for them would be impossible, so they are out
    # instead of being crossed with a version they never ran.
    "TB-J606F", "TB-J706F",  # Lenovo Tab P11 / Tab P11 Pro
    "23043RP34G", "21051182G", "OPD2203",  # Xiaomi Pad 6 / Pad 5 / OnePlus Pad
)

_ANDROID_TABLET = [
    "Mozilla/5.0 (Linux; Android "
    f"{android}; {device}) AppleWebKit/537.36 (KHTML, like Gecko) "
    f"Chrome/{chrome} Safari/537.36"
    for device in _ANDROID_TABLET_DEVICES
    for android in _android_versions_for(device)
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
# and the Mobile/Tablet token. The two tokens live in SEPARATE pools
# (M4): a phone run must never present a Tablet Firefox UA on a
# 412x915 phone viewport, nor a tablet run a Mobile UA on a tablet
# viewport — the old single firefox_android pool mixed them.
_FIREFOX_ANDROID_PHONE = [
    "Mozilla/5.0 (Android "
    f"{android}; Mobile; rv:{v}) Gecko/{v} Firefox/{v}"
    for android in _ANDROID_VERSIONS
    for v in _FIREFOX
]

_FIREFOX_ANDROID_TABLET = [
    "Mozilla/5.0 (Android "
    f"{android}; Tablet; rv:{v}) Gecko/{v} Firefox/{v}"
    for android in _ANDROID_VERSIONS
    for v in _FIREFOX
]


def _adreno(model: str) -> Tuple[str, str]:
    """(vendor, renderer) for a Qualcomm Adreno GPU."""
    return (
        "Google Inc. (Qualcomm)",
        f"ANGLE (Qualcomm, Adreno (TM) {model}, OpenGL ES 3.2)",
    )


def _mali(model: str) -> Tuple[str, str]:
    """(vendor, renderer) for an ARM Mali / Immortalis GPU."""
    return ("Google Inc. (ARM)", f"ANGLE (ARM, {model}, OpenGL ES 3.2)")


def _xclipse(model: str) -> Tuple[str, str]:
    """(vendor, renderer) for a Samsung Xclipse GPU."""
    return (
        "Google Inc. (Samsung)",
        f"ANGLE (Samsung, {model}, OpenGL ES 3.2)",
    )


# Device -> (WebGL vendor, renderer) for the device named in a UA (M5).
# The old fingerprint claimed one fixed GPU per platform (Pixel 7
# Mali-G710 for EVERY android run, Adreno 730 for every tablet) while
# the picked UA named a different device — UA says Snapdragon 8 Elite,
# WebGL says Mali-G710. Only entries this table is sure about are
# listed (SoC per model, incl. the Exynos international variants:
# B-suffix Galaxy S20/S21/S22/S24 are Exynos, S23/S25 are Snapdragon
# worldwide, S24 Ultra is Snapdragon). Devices absent here — and UAs
# with no device token at all (desktop, Firefox, iPad) — get NO
# specific GPU from gpu_for_user_agent(); the caller must use a
# generic/omitted override instead of a wrong specific one.
_DEVICE_GPU: Dict[str, Tuple[str, str]] = {
    # Pixel (Tensor G1/G2/G3/G4/G5; Pixel 3/4/5 are Snapdragon).
    "Pixel 3": _adreno("630"), "Pixel 3 XL": _adreno("630"),
    "Pixel 4": _adreno("640"), "Pixel 4 XL": _adreno("640"),
    "Pixel 4a": _adreno("640"),
    "Pixel 5": _adreno("620"), "Pixel 5a": _adreno("620"),
    "Pixel 6": _mali("Mali-G78 MP20"),
    "Pixel 6 Pro": _mali("Mali-G78 MP20"),
    "Pixel 6a": _mali("Mali-G78 MP20"),
    "Pixel 7": _mali("Mali-G710 MP10"),
    "Pixel 7 Pro": _mali("Mali-G710 MP10"),
    "Pixel 7a": _mali("Mali-G710 MP10"),
    "Pixel 8": _mali("Mali-G715 MC10"),
    "Pixel 8 Pro": _mali("Mali-G715 MC10"),
    "Pixel 8a": _mali("Mali-G715 MC10"),
    "Pixel 9": _mali("Mali-G715 MC10"),
    "Pixel 9 Pro": _mali("Mali-G715 MC10"),
    "Pixel 9 Pro XL": _mali("Mali-G715 MC10"),
    "Pixel 9a": _mali("Mali-G715 MC10"),
    "Pixel 10": (
        "Google Inc. (Imagination Technologies)",
        "ANGLE (Imagination Technologies, PowerVR DXT-48-1536, OpenGL ES 3.2)",
    ),
    "Pixel 10 Pro": (
        "Google Inc. (Imagination Technologies)",
        "ANGLE (Imagination Technologies, PowerVR DXT-48-1536, OpenGL ES 3.2)",
    ),
    "Pixel Fold": _mali("Mali-G710 MP10"),
    "Pixel Tablet": _mali("Mali-G710 MP10"),
    # Galaxy S — Exynos 990 (S20/Note20), 2100 (S21), 2200 (S22/S23 FE),
    # 2400 (S24/S24+); Snapdragon 8 Gen 2 (S23), 8 Gen 3 (S24 Ultra),
    # 8 Elite (S25).
    "SM-G980F": _mali("Mali-G77 MP11"),
    "SM-G985F": _mali("Mali-G77 MP11"),
    "SM-G988B": _mali("Mali-G77 MP11"),
    "SM-G991B": _mali("Mali-G78 MP14"),
    "SM-G996B": _mali("Mali-G78 MP14"),
    "SM-G998B": _mali("Mali-G78 MP14"),
    "SM-G990B": _mali("Mali-G78 MP14"),
    "SM-N986B": _mali("Mali-G77 MP11"),
    "SM-S901B": _xclipse("Xclipse 920"),
    "SM-S906B": _xclipse("Xclipse 920"),
    "SM-S908B": _xclipse("Xclipse 920"),
    "SM-S911B": _adreno("740"), "SM-S916B": _adreno("740"),
    "SM-S918B": _adreno("740"),
    "SM-S711B": _xclipse("Xclipse 920"),
    "SM-S921B": _xclipse("Xclipse 940"),
    "SM-S926B": _xclipse("Xclipse 940"),
    "SM-S928B": _adreno("750"),
    "SM-S931B": _adreno("830"), "SM-S936B": _adreno("830"),
    "SM-S938B": _adreno("830"),
    # Galaxy A/M — Exynos 1380/1480/1580 (A54/A55/A56, S9 FE),
    # Exynos 1280 (A53/A33/M34), Dimensity (A34), Snapdragon (A52s/A71).
    "SM-A546B": _mali("Mali-G68 MP5"),
    "SM-A556B": _xclipse("Xclipse 530"),
    "SM-A566B": _xclipse("Xclipse 540"),
    "SM-A528B": _adreno("642L"),
    "SM-A536B": _mali("Mali-G68 MP4"),
    "SM-A346B": _mali("Mali-G68 MC4"),
    "SM-A715F": _adreno("618"),
    "SM-A515F": _mali("Mali-G72 MP3"),
    "SM-A336B": _mali("Mali-G68 MP4"),
    "SM-M346B": _mali("Mali-G68 MP4"),
    # Galaxy Z
    "SM-F946B": _adreno("740"), "SM-F731B": _adreno("740"),
    "SM-F936B": _adreno("730"), "SM-F721B": _adreno("730"),
    # OnePlus
    "CPH2449": _adreno("740"), "CPH2573": _adreno("750"),
    "CPH2653": _adreno("830"),
    "CPH2493": _mali("Mali-G710 MC10"),
    # Xiaomi
    "2211133G": _adreno("740"), "23127PN0CG": _adreno("750"),
    "M2101K6G": _adreno("618"), "M2012K11AG": _adreno("650"),
    "M2102J20SG": _adreno("640"), "2201123G": _adreno("730"),
    # Motorola
    "XT2347-2": _adreno("619"), "XT2303-1": _mali("Mali-G77 MC9"),
    "XT2423-1": _adreno("710"), "XT2403-2": _adreno("720"),
    "XT2203-1": _adreno("642L"), "XT2125-1": _adreno("650"),
    "XT2175-1": _adreno("660"), "XT2135-1": _adreno("618"),
    "XT2129-1": _adreno("610"),
    # Nokia
    "TA-1581": _adreno("619"), "TA-1486": _adreno("619"),
    "TA-1490": _adreno("619"), "TA-1418": _mali("Mali-G57 MP1"),
    # Vivo / Oppo / Realme / Honor
    "V2250": _adreno("642L"), "V2318": _adreno("720"),
    "V2309": _mali("Immortalis-G720 MC12"),
    "CPH2607": _mali("Mali-G68 MC4"), "CPH2531": _adreno("642L"),
    "PHY110": _mali("Immortalis-G720 MC12"),
    "RMX3741": _mali("Mali-G68 MC4"), "RMX3840": _adreno("710"),
    "RMX3851": _adreno("735"), "RMX3301": _adreno("730"),
    "RMX3393": _mali("Mali-G68 MC4"), "RMX3686": _mali("Mali-G68 MC4"),
    "ALI-NX1": _adreno("710"), "REA-NX9": _adreno("644"),
    "RMO-NX3": _adreno("619"), "PGT-N19": _adreno("740"),
    "BVL-N49": _adreno("750"),
    # Sony
    "XQ-EC54": _adreno("750"), "XQ-ES72": _adreno("710"),
    "XQ-DE54": _adreno("740"), "XQ-CT72": _adreno("730"),
    "XQ-CQ72": _adreno("730"), "XQ-CC72": _adreno("619"),
    "XQ-DQ72": _adreno("740"), "XQ-DC72": _adreno("619"),
    # Asus / Nothing
    "AI2401": _adreno("750"), "AI2302": _adreno("740"),
    "AI2205": _adreno("740"), "AI2201": _adreno("730"),
    "AI2202": _adreno("730"),
    "A065": _adreno("730"), "A142": _mali("Mali-G610 MC4"),
    "A063": _adreno("642L"),
    # Tablets — Tab S9/S8 (Snapdragon 8 Gen 2 / Gen 1), S10+/Ultra
    # (Dimensity 9300+), S10 FE / S9 FE (Exynos 1580/1380),
    # S7/S6 (Snapdragon 865+/855), A-series (Helio/Unisoc/Exynos).
    "SM-X710": _adreno("740"), "SM-X716B": _adreno("740"),
    "SM-X810": _adreno("740"), "SM-X816B": _adreno("740"),
    "SM-X910": _adreno("740"), "SM-X916B": _adreno("740"),
    "SM-X820": _mali("Immortalis-G720 MC12"),
    "SM-X920": _mali("Immortalis-G720 MC12"),
    "SM-X520": _xclipse("Xclipse 540"),
    "SM-X110": _mali("Mali-G57 MC2"), "SM-X210": _adreno("619"),
    "SM-X700": _adreno("730"), "SM-X800": _adreno("730"),
    "SM-X900": _adreno("730"),
    "TB370FU": _mali("Mali-G68 MC4"), "TB330FU": _mali("Mali-G52 MC2"),
    "SM-T870": _adreno("650"), "SM-T970": _adreno("650"),
    "SM-T860": _adreno("640"),
    "SM-P610": _mali("Mali-G72 MP3"),
    "SM-X200": _mali("Mali-G52 MP2"),
    "SM-T500": _adreno("610"),
    "SM-T733": _adreno("642L"),
    "SM-X510": _mali("Mali-G68 MP5"), "SM-X610": _mali("Mali-G68 MP5"),
    # SM-T220 (Galaxy Tab A7 Lite, Helio P22T / PowerVR GE8320) is
    # deliberately absent: no confident ANGLE string for that GPU,
    # so it gets the generic/omitted override instead of a wrong one.
    "TB-J606F": _adreno("610"), "TB-J706F": _adreno("618"),
    "23043RP34G": _adreno("650"), "21051182G": _adreno("640"),
    "OPD2203": _mali("Mali-G710 MC10"),
}


def gpu_for_user_agent(user_agent: str) -> Optional[Tuple[str, str]]:
    """(WebGL vendor, renderer) for the device named in a UA (M5).

    The Android device token sits after the OS version
    ('...; Android 15; Pixel 9) ...'). Returns None when the UA names
    no device (desktop / Firefox / iPad UAs carry none) or the device
    is not in _DEVICE_GPU — the caller must then use a generic or
    omitted GPU override, never a specific GPU from another device.
    """
    match = re.search(r"Android \d+; ([^;)]+)", user_agent or "")
    if not match:
        return None
    return _DEVICE_GPU.get(match.group(1).strip())


USER_AGENTS = {
    "desktop_windows": _DESKTOP_WINDOWS,
    "desktop_macos": _DESKTOP_MACOS,
    "desktop_linux": _DESKTOP_LINUX,
    "android_phone": _ANDROID_PHONE,
    "android_tablet": _ANDROID_TABLET,
    "ipad": _IPAD,
    "firefox_desktop": _FIREFOX_DESKTOP,
    "firefox_android_phone": _FIREFOX_ANDROID_PHONE,
    "firefox_android_tablet": _FIREFOX_ANDROID_TABLET,
    # Backwards-compatible aliases for the two keys the old pool had.
    "windows": _DESKTOP_WINDOWS,
    "android": _ANDROID_PHONE,
}
