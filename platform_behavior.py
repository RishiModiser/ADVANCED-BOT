"""Playwright device profiles for the Traffic Behaviour Platform.

The bot UI selects one profile for a task; this module owns the device details so
the desktop application does not grow device-specific dashboard layouts.

Each profile owns a pool of GENUINE user agents (see user_agents.py) and picks
one at random per browser instance via pick_user_agent() — so every launched
browser gets a different, real UA for its device family and engine, and the
navigator.platform that goes with that UA always agrees with it.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

from user_agents import USER_AGENTS


def platform_for_user_agent(user_agent: str) -> Optional[Tuple[str, str]]:
    """Return (navigator.platform, navigator.userAgentData.platform) for a UA.

    Derived FROM the UA string actually used — never from the profile key:
    a Windows UA on an android profile used to report 'Linux armv8l'
    under a Windows UA, exactly the whoer.net 'Win10.0 / Linux Why?'
    mismatch. Returns None when the UA carries no recognisable OS token.
    """
    ua = user_agent or ''
    if 'Windows NT' in ua:
        return 'Win32', 'Windows'
    if 'Macintosh' in ua:
        return 'MacIntel', 'macOS'
    if 'iPad' in ua:
        return 'MacIntel', 'macOS'
    if 'iPhone' in ua:
        return 'iPhone', 'iOS'
    if 'Android' in ua:
        return 'Linux armv8l', 'Android'
    if 'Linux' in ua:
        return 'Linux x86_64', 'Linux'
    return None


@dataclass(frozen=True)
class DeviceProfile:
    key: str
    label: str
    viewport: Dict[str, int]
    is_mobile: bool
    has_touch: bool
    device_scale_factor: float
    # UA pool keys in user_agents.USER_AGENTS: one is chosen at random
    # per browser instance, then one UA at random from that pool.
    ua_pools: Tuple[str, ...]
    firefox_pools: Tuple[str, ...]
    # Genuine OS-window size for this device (Round 13): the launched
    # browser window is sized to this, so a phone opens tall, a tablet
    # opens wide and a desktop opens 16:9 — never the same square for
    # all three. Equals the viewport for every device.
    window_size: Optional[Dict[str, int]] = None

    def context_options(self) -> Dict[str, object]:
        """Natural viewport + device flags for this profile.

        No orientation argument: the profile's viewport is already its
        natural orientation (desktop 1366x768 landscape, android 412x915
        portrait and tablet 1180x820 landscape). The Orientation control
        was removed from the UI — it served no purpose.
        """
        return {
            "viewport": dict(self.viewport),
            "is_mobile": self.is_mobile,
            "has_touch": self.has_touch,
            "device_scale_factor": self.device_scale_factor,
        }

    def pick_user_agent(
        self,
        engine: str = 'chromium',
        chrome_major: Optional[int] = None,
    ) -> Tuple[str, Tuple[str, str]]:
        """Pick one genuine UA for a new browser instance + its platform pair.

        Args:
            engine: 'chromium' picks from the profile's Chromium pools
                (Chrome/CriOS only — see below); 'orbita' picks the same
                Chromium pools (Orbita is Chromium-based, its UA says
                Chrome/<major>); 'firefox' picks from its Firefox pools
                — a Firefox browser never presents a Chrome UA.
            chrome_major: when given (the launched binary's real major,
                e.g. Orbita 157), prefer UAs of that major so the UA
                agrees with the launched browser; falls back to the
                filtered pool when no entry of that major exists.

        Chromium/Orbita runs only ever pick a UA whose browser token
        matches the binary: Chrome/ or CriOS/. Edge UAs (Edg/) are
        excluded even though they carry a Chrome token — the context
        overrides userAgentData.brands to Chromium/Google Chrome, so
        an Edge UA under a Chrome brands override is a browser-family
        mismatch (M2). Bare Safari UAs are excluded the same way, and
        NOT only as a side effect of the chrome_major filter: when
        the --version probe fails and chrome_major is None, the old
        code drew from the whole pool and could serve a macOS Safari
        (or iPad Safari) UA to a Chromium binary (M3).
        """
        engine = (engine or 'chromium').strip().lower()
        pools = self.firefox_pools if engine == 'firefox' else self.ua_pools
        pool_key = random.choice(pools)
        candidates = list(USER_AGENTS[pool_key])
        if engine != 'firefox':
            # M2/M3: Chromium/Orbita binary => Chrome or CriOS UA only,
            # never Edge (Edg/) and never bare Safari (no Chrome token).
            filtered = [
                ua for ua in candidates
                if ("Chrome/" in ua or "CriOS/" in ua)
                and "Edg/" not in ua
            ]
            if filtered:
                candidates = filtered
        if chrome_major is not None and engine != 'firefox':
            chrome_token = f'Chrome/{chrome_major}.'
            crios_token = f'CriOS/{chrome_major}.'
            matched = [
                ua for ua in candidates
                if chrome_token in ua or crios_token in ua
            ]
            if matched:
                candidates = matched
        user_agent = random.choice(candidates)
        pair = platform_for_user_agent(user_agent) or ('Win32', 'Windows')
        return user_agent, pair


DEVICE_PROFILES = {
    "desktop": DeviceProfile(
        "desktop",
        "Desktop Behaviour",
        {"width": 1366, "height": 768},
        False,
        False,
        1.0,
        ("desktop_windows", "desktop_macos", "desktop_linux"),
        ("firefox_desktop",),
        {"width": 1366, "height": 768},
    ),
    "android": DeviceProfile(
        "android",
        "Android Behaviour",
        {"width": 412, "height": 915},
        True,
        True,
        2.625,
        ("android_phone",),
        ("firefox_android_phone",),
        {"width": 412, "height": 915},
    ),
    "tablet": DeviceProfile(
        "tablet",
        "Tablet Behaviour",
        {"width": 1180, "height": 820},
        True,
        True,
        2.0,
        ("android_tablet", "ipad"),
        ("firefox_android_tablet",),
        {"width": 1180, "height": 820},
    ),
}


def get_device_profile(mode: Optional[str]) -> DeviceProfile:
    """Return a validated profile, accepting legacy Windows/Desktop names."""
    key = (mode or "desktop").strip().lower()
    aliases = {"windows": "desktop", "desktop behaviour": "desktop",
               "android behaviour": "android", "tablet behaviour": "tablet"}
    key = aliases.get(key, key)
    try:
        return DEVICE_PROFILES[key]
    except KeyError as exc:
        raise ValueError(f"Unknown device behaviour mode: {mode}") from exc


def device_window_size(key: str) -> Tuple[int, int]:
    """Genuine OS-window (width, height) for a device profile key.

    Falls back to the profile viewport when no explicit window size
    is set. Always a real device shape — portrait phone, landscape
    tablet, 16:9 desktop — never a square. Legacy aliases ('windows'
    -> 'desktop') are resolved the same way as get_device_profile.
    """
    profile = get_device_profile(key)
    size = profile.window_size or profile.viewport
    return int(size["width"]), int(size["height"])


def profile_choices() -> tuple[tuple[str, str], ...]:
    return tuple((profile.key, profile.label) for profile in DEVICE_PROFILES.values())
