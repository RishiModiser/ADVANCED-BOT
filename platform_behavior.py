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

    def context_options(self) -> Dict[str, object]:
        """Natural viewport + device flags for this profile.

        No orientation argument: the profile's viewport is already its
        natural orientation (desktop 1366x768 landscape, android 412x915
        and tablet 820x1180 portrait). The Orientation control was
        removed from the UI — it served no purpose.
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
                (Chrome/Edge/Safari/CriOS); 'orbita' picks the same
                Chromium pools (Orbita is Chromium-based, its UA says
                Chrome/<major>); 'firefox' picks from its Firefox pools
                — a Firefox browser never presents a Chrome UA.
            chrome_major: when given (the launched binary's real major,
                e.g. Orbita 157), prefer UAs of that major so the UA
                agrees with the launched browser; falls back to the
                whole pool when no entry of that major exists (e.g.
                Safari entries carry no Chrome token).

        Returns (user_agent, (navigator.platform, userAgentData.platform)).
        """
        engine = (engine or 'chromium').strip().lower()
        pools = self.firefox_pools if engine == 'firefox' else self.ua_pools
        pool_key = random.choice(pools)
        candidates = list(USER_AGENTS[pool_key])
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
    ),
    "android": DeviceProfile(
        "android",
        "Android Behaviour",
        {"width": 412, "height": 915},
        True,
        True,
        2.625,
        ("android_phone",),
        ("firefox_android",),
    ),
    "tablet": DeviceProfile(
        "tablet",
        "Tablet Behaviour",
        {"width": 820, "height": 1180},
        True,
        True,
        2.0,
        ("android_tablet", "ipad"),
        ("firefox_android",),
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


def profile_choices() -> tuple[tuple[str, str], ...]:
    return tuple((profile.key, profile.label) for profile in DEVICE_PROFILES.values())
