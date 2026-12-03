"""W4 fingerprint config — mocked functional tests of the real code.

Static verification only: this file NEVER imports humanexbot_v5.py
(importing it would pull in PySide6 / Playwright / the whole app).
Instead it extracts the pure fingerprint code from the file with `ast`
(normalize_profile_fingerprint, fingerprint_launch_options,
_fingerprint_guard_js, FingerprintManager and the FINGERPRINT_*
classification tables) and execs ONLY that extracted code in a
namespace with stubbed dependencies (typing names, a gpu_for_user_agent
stub). No network, no browser, no GUI.

Run:  python3 tests/test_fingerprint_config.py
Exit 0 = all checks pass.
"""

import ast
import json
import random
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCE_PATH = REPO_ROOT / 'humanexbot_v5.py'
SOURCE = SOURCE_PATH.read_text(encoding='utf-8')


def _extract_fingerprint_code(source: str) -> str:
    """Return source text of the pure fingerprint pieces, nothing else."""
    tree = ast.parse(source, filename=str(SOURCE_PATH))
    wanted_names = {
        'normalize_profile_fingerprint',
        'fingerprint_launch_options',
        '_fingerprint_guard_js',
    }
    nodes = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in wanted_names:
            nodes.append(node)
        elif isinstance(node, ast.ClassDef) and node.name == 'FingerprintManager':
            nodes.append(node)
        elif isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if targets and all(
                t.startswith('FINGERPRINT') or t.startswith('_FINGERPRINT')
                for t in targets
            ):
                nodes.append(node)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if (node.target.id.startswith('FINGERPRINT')
                    or node.target.id.startswith('_FINGERPRINT')):
                nodes.append(node)
    module = ast.Module(body=nodes, type_ignores=[])
    ast.fix_missing_locations(module)
    return compile(module, str(SOURCE_PATH) + ' (extracted fingerprint code)', 'exec')


def _load_extracted():
    namespace: Dict[str, Any] = {
        'json': json,
        're': re,
        'random': random,
        'Optional': Optional,
        'Dict': Dict,
        'Any': Any,
        'List': List,
        'Tuple': Tuple,
        # gpu_for_user_agent stub: the UA names no known device, so the
        # desktop fallback GPU applies (same as the real code's else arm).
        'gpu_for_user_agent': lambda user_agent: None,
    }
    exec(_extract_fingerprint_code(SOURCE), namespace)
    return namespace


NS = _load_extracted()
normalize_profile_fingerprint = NS['normalize_profile_fingerprint']
fingerprint_launch_options = NS['fingerprint_launch_options']
_fingerprint_guard_js = NS['_fingerprint_guard_js']
FingerprintManager = NS['FingerprintManager']
FINGERPRINT_FIELDS = NS['FINGERPRINT_FIELDS']
FINGERPRINT_CLASSIFICATION = NS['FINGERPRINT_CLASSIFICATION']

US_PROXY = {
    'country': 'United States', 'countryCode': 'US',
    'timezone': 'America/New_York', 'city': 'New York',
    'lat': 40.71, 'lon': -74.0,
}

_failures = []


def check(name, condition, detail=''):
    if condition:
        print(f'  PASS {name}')
    else:
        print(f'  FAIL {name} {detail}')
        _failures.append(name)


def test_classification_covers_all_fields():
    print('classification table:')
    check('all 11 fields classified',
          set(FINGERPRINT_CLASSIFICATION) == set(FINGERPRINT_FIELDS),
          f'got {sorted(FINGERPRINT_CLASSIFICATION)}')
    allowed = {'native', 'launch_config', 'js_emulation', 'unsupported'}
    check('mechanisms are valid values',
          all(v.get('mechanism') in allowed for v in FINGERPRINT_CLASSIFICATION.values()))
    check('NO field claims native Chromium-level config',
          all(v.get('mechanism') != 'native' for v in FINGERPRINT_CLASSIFICATION.values()),
          'a custom engine is not built; nothing may claim native')
    expected = {
        'user_agent': 'launch_config', 'resolution': 'launch_config',
        'timezone': 'launch_config', 'locale': 'launch_config',
        'language': 'js_emulation', 'webrtc': 'launch_config',
        'webgl': 'js_emulation', 'canvas': 'js_emulation',
        'hardware_concurrency': 'js_emulation',
        'device_memory': 'js_emulation', 'platform': 'js_emulation',
    }
    for field, mechanism in expected.items():
        check(f'{field} is {mechanism}',
              FINGERPRINT_CLASSIFICATION[field]['mechanism'] == mechanism,
              f"got {FINGERPRINT_CLASSIFICATION[field]['mechanism']}")
    check('every entry names how it is applied',
          all(v.get('applied_via') and v.get('note') for v in FINGERPRINT_CLASSIFICATION.values()))


def test_normalize_valid_round_trip():
    print('normalize (valid):')
    raw = {
        'user_agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36',
        'resolution': '1920x1080',
        'timezone': 'Asia/Tokyo',
        'locale': 'ja-JP',
        'language': 'ja',
        'webrtc': 'relay_only',
        'webgl': 'off',
        'canvas': 'real',
        'hardware_concurrency': 16,
        'device_memory': 4,
        'platform': 'MacIntel',
    }
    cleaned, dropped = normalize_profile_fingerprint(raw)
    check('valid dict passes unchanged', not dropped, str(dropped))
    check('resolution parsed to dict',
          cleaned['resolution'] == {'width': 1920, 'height': 1080})
    check('all fields kept', set(cleaned) == set(raw))
    cleaned2, dropped2 = normalize_profile_fingerprint({
        'resolution': {'width': 1366, 'height': 768},
        'webrtc': 'disabled',  # legacy alias -> relay_only
        'platform': 'android',  # device key -> navigator.platform
        'locale': 'de_DE',  # underscore normalised
    })
    check('resolution dict form accepted',
          cleaned2['resolution'] == {'width': 1366, 'height': 768})
    check("webrtc 'disabled' alias normalises to relay_only",
          cleaned2['webrtc'] == 'relay_only')
    check("platform device key 'android' maps to Linux armv8l",
          cleaned2['platform'] == 'Linux armv8l')
    check("locale 'de_DE' normalises to de-DE",
          cleaned2['locale'] == 'de-DE')
    cleaned3, dropped3 = normalize_profile_fingerprint(None)
    check('None input -> empty, no drops', cleaned3 == {} and dropped3 == [])


def test_normalize_drops_invalid():
    print('normalize (invalid dropped, never corrected):')
    raw = {
        'timezone': 'Mars/Olympus',  # not an IANA zone
        'resolution': '99999x10',  # out of range
        'hardware_concurrency': 99,  # > 64
        'device_memory': 0,  # < 1
        'locale': 'e',  # not BCP 47
        'language': 'eng1',  # not a language code
        'webrtc': 'block_everything',
        'webgl': 'spoof_gpu',
        'canvas': 'off',
        'user_agent': '   ',  # blank
        'platform': 'AmigaOS',
        'fonts': 'off',  # unknown field
    }
    cleaned, dropped = normalize_profile_fingerprint(raw)
    check('every invalid value dropped', cleaned == {}, str(cleaned))
    check('every invalid value reported',
          {f for f, _ in dropped} == set(raw), str(dropped))
    check('non-dict input drops the whole config',
          normalize_profile_fingerprint('1920x1080')[0] == {})


def test_generate_proxy_defaults_preserved():
    print('generate_fingerprint (proxy-matched defaults):')
    fm = FingerprintManager(platform='desktop')
    fp = fm.generate_fingerprint(US_PROXY, user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64)')
    check('proxy timezone wins by default', fp['timezone'] == 'America/New_York')
    check('proxy locale wins by default', fp['locale'] == 'en-US')
    check('desktop hardware defaults kept', fp['hardware_concurrency'] == 4 and fp['device_memory'] == 8)
    check('canvas defaults to noise', fp['canvas_mode'] == 'noise')
    check('webgl defaults to noise', fp['webgl_mode'] == 'noise')
    check('webrtc defaults to default', fp['webrtc_mode'] == 'default')
    check('no overrides recorded', fp['applied_overrides'] == [])
    check('no drops recorded', fp['dropped_overrides'] == [])
    check('legacy keys still present',
          all(k in fp for k in ('user_agent', 'canvas_seed', 'webgl_vendor', 'webgl_renderer')))


def test_generate_profile_overrides_win():
    print('generate_fingerprint (profile overrides win per field):')
    fm = FingerprintManager(platform='desktop')
    fp = fm.generate_fingerprint(
        US_PROXY,
        user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
        profile_fingerprint={
            # M4: the profile timezone does NOT beat the proxy — with
            # a proxy in play the proxy geo timezone wins and the
            # profile value is ignored (recorded in ignored_overrides).
            'timezone': 'Asia/Tokyo',
            'locale': 'de-DE',  # beats proxy en-US (weaker signal)
            'language': 'fr',
            'resolution': '1920x1080',
            'hardware_concurrency': 16,
            'device_memory': 4,
            'canvas': 'real',
            'webgl': 'real',
            'webrtc': 'relay_only',
            'platform': 'MacIntel',
            'timezone_bad': 'x',  # unknown field, dropped (not in FINGERPRINT_FIELDS)
        },
    )
    check('proxy geo timezone wins over profile override',
          fp['timezone'] == 'America/New_York',
          f"got {fp['timezone']}")
    check('ignored profile timezone is recorded',
          any(i.startswith('timezone:') for i in fp['ignored_overrides']),
          str(fp['ignored_overrides']))
    check('override locale beats proxy', fp['locale'] == 'de-DE')
    check('language override kept', fp['language'] == 'fr')
    check('resolution override kept',
          fp['resolution'] == {'width': 1920, 'height': 1080})
    check('hardware override kept',
          fp['hardware_concurrency'] == 16 and fp['device_memory'] == 4)
    check('canvas/webgl/webrtc modes kept',
          fp['canvas_mode'] == 'real' and fp['webgl_mode'] == 'real'
          and fp['webrtc_mode'] == 'relay_only')
    check('platform override kept', fp['platform_override'] == 'MacIntel')
    check('real webgl clears the mask values',
          fp['webgl_vendor'] == '' and fp['webgl_renderer'] == '')
    check('applied overrides recorded (timezone excluded — ignored)',
          set(fp['applied_overrides']) == {
              'locale', 'language', 'resolution',
              'hardware_concurrency', 'device_memory', 'canvas',
              'webgl', 'webrtc', 'platform',
          }, str(fp['applied_overrides']))
    check('dropped override recorded', len(fp['dropped_overrides']) == 1,
          str(fp['dropped_overrides']))
    # A field the profile does NOT override keeps the proxy default.
    fm2 = FingerprintManager(platform='desktop')
    fp2 = fm2.generate_fingerprint(
        US_PROXY, user_agent='x',
        profile_fingerprint={'hardware_concurrency': 2},
    )
    check('un-overridden fields keep proxy defaults',
          fp2['timezone'] == 'America/New_York' and fp2['locale'] == 'en-US')
    check('only the set field is recorded as applied',
          fp2['applied_overrides'] == ['hardware_concurrency'])
    check('nothing ignored without a profile timezone',
          fp2['ignored_overrides'] == [])
    # M4, no-proxy case: with no proxy in play the profile timezone
    # DOES apply (there is no proxy geo to leak against).
    fm3 = FingerprintManager(platform='desktop')
    fp3 = fm3.generate_fingerprint(
        None, user_agent='x',
        profile_fingerprint={'timezone': 'Asia/Tokyo'},
    )
    check('profile timezone applies with no proxy',
          fp3['timezone'] == 'Asia/Tokyo', f"got {fp3['timezone']}")
    check('no-proxy timezone is recorded as applied',
          fp3['applied_overrides'] == ['timezone'])
    check('no-proxy timezone is not ignored',
          fp3['ignored_overrides'] == [])


def test_guard_js_modes():
    print('_fingerprint_guard_js (modes):')
    base = {
        'canvas_seed': 42, 'webgl_vendor': 'Google Inc. (NVIDIA)',
        'webgl_renderer': 'ANGLE (NVIDIA, NVIDIA GeForce RTX 4070)',
        'device_memory': 8, 'locale': 'en-US',
        'canvas_mode': 'noise', 'webgl_mode': 'noise',
    }
    js_noise = _fingerprint_guard_js(base)
    check('noise: canvas toDataURL noise present',
          'HTMLCanvasElement.prototype.toDataURL' in js_noise)
    check('noise: WebGL vendor mask present (37445)', '37445' in js_noise)
    check('noise: audio noise present', 'getChannelData' in js_noise)
    check('noise: deviceMemory value applied', 'return 8' in js_noise)
    js_canvas_real = _fingerprint_guard_js({**base, 'canvas_mode': 'real'})
    check('canvas real: canvas noise omitted',
          'HTMLCanvasElement.prototype.toDataURL' not in js_canvas_real
          and 'HTMLCanvasElement.prototype.toBlob' not in js_canvas_real
          and 'prototype.getImageData' not in js_canvas_real)
    check('canvas real: audio noise still present', 'getChannelData' in js_canvas_real)
    check('canvas real: WebGL mask still present', '37445' in js_canvas_real)
    js_webgl_real = _fingerprint_guard_js({**base, 'webgl_mode': 'real'})
    check('webgl real: vendor mask omitted', '37445' not in js_webgl_real)
    check('webgl real: canvas noise still present',
          'HTMLCanvasElement.prototype.toDataURL' in js_webgl_real)
    js_webgl_off = _fingerprint_guard_js({**base, 'webgl_mode': 'off'})
    check('webgl off: vendor mask omitted', '37445' not in js_webgl_off)
    js_lang = _fingerprint_guard_js({**base, 'locale': 'de-DE', 'language': 'fr'})
    check('language override leads navigator.languages',
          '["fr", "de-DE", "en"]' in js_lang, js_lang[-400:])
    js_mem = _fingerprint_guard_js({**base, 'device_memory': 4})
    check('deviceMemory override applied', 'return 4' in js_mem)


def test_launch_options():
    print('fingerprint_launch_options:')
    opts = fingerprint_launch_options({'webrtc_mode': 'default', 'webgl_mode': 'noise'})
    check('defaults: no flags, no prefs, no viewport',
          opts == {'chromium_args': [], 'firefox_user_prefs': {}, 'viewport': None})
    opts = fingerprint_launch_options({
        'webrtc_mode': 'relay_only', 'webgl_mode': 'off',
        'resolution': {'width': 1920, 'height': 1080},
    })
    check('relay_only adds the WebRTC flag',
          '--force-webrtc-ip-handling-policy=disable_non_proxied_udp' in opts['chromium_args'])
    check('webgl off adds disable flags',
          '--disable-webgl' in opts['chromium_args']
          and '--disable-webgl2' in opts['chromium_args'])
    check('webgl off adds the Firefox pref',
          opts['firefox_user_prefs'].get('webgl.disabled') is True)
    check('resolution becomes the viewport',
          opts['viewport'] == {'width': 1920, 'height': 1080})
    check('empty fingerprint is safe',
          fingerprint_launch_options({})['chromium_args'] == [])


def test_wiring_static():
    print('wiring (static checks on the full file):')
    check('create_context takes profile_fingerprint',
          'profile_fingerprint: Optional[Dict[str, Any]] = None' in SOURCE)
    check('create_context takes profile (M15: both params kept)',
          'profile: Optional[Dict[str, Any]] = None' in SOURCE)
    # M3 threading: the slot profile's fingerprint flows
    # run_browser_instance -> execute_single_profile ->
    # execute_high_cpc_mode -> _create_context_for_slot ->
    # create_context; only the RPA site still passes the run-wide
    # config directly (no profiles are registered for RPA).
    check('RPA site still passes the run-wide config (only one)',
          SOURCE.count("profile_fingerprint=self.config.get('fingerprint')") == 1,
          f"found {SOURCE.count(chr(39) + 'fingerprint' + chr(39))}")
    check('run_browser_instance reads the slot profile fingerprint',
          "profile.get('fingerprint')" in SOURCE)
    check('run_browser_instance passes it to execute_single_profile',
          'profile_fingerprint=_slot_fp' in SOURCE)
    check('profile_fingerprint param on all four threaded functions',
          SOURCE.count('profile_fingerprint: Optional[Dict[str, Any]] = None') == 4,
          f"found {SOURCE.count('profile_fingerprint: Optional[Dict[str, Any]] = None')} (generate_fingerprint, create_context, execute_high_cpc_mode, execute_single_profile)")
    check('execute_single_profile passes it to execute_high_cpc_mode',
          'profile_fingerprint=profile_fingerprint' in SOURCE)
    check('create_context defaults the fingerprint from the profile record',
          "profile_record.get('fingerprint')" in SOURCE)
    check('create_context logs ignored fingerprint overrides',
          "fingerprint.get('ignored_overrides')" in SOURCE)
    check('dialog carries the 7 fingerprint controls (M3)',
          all(name in SOURCE for name in (
              'self.fp_language_input', 'self.fp_hw_concurrency_spin',
              'self.fp_device_memory_spin', 'self.fp_webrtc_combo',
              'self.fp_webgl_combo', 'self.fp_canvas_combo',
              'self.fp_platform_combo',
          )))
    check('worker reads the fingerprint from config (no hardcoded values)',
          "self.config.get('fingerprint')" in SOURCE)
    check('GUI persists fingerprint under bot_settings key',
          "_load_bot_setting('fingerprint'" in SOURCE
          and "_save_bot_setting('fingerprint'" in SOURCE)
    check('GUI wires the config into start_automation',
          "'fingerprint': self._current_fingerprint_config()" in SOURCE)
    check('no custom-engine claim in the fingerprint code',
          'custom Chromium engine' in SOURCE
          and 'there is NO custom Chromium engine' in SOURCE
          and 'NOT a custom engine' in SOURCE)
    check('resolved fingerprint is kept on the context for W5',
          'context._profile_fingerprint = fingerprint' in SOURCE)


def main():
    tests = [
        test_classification_covers_all_fields,
        test_normalize_valid_round_trip,
        test_normalize_drops_invalid,
        test_generate_proxy_defaults_preserved,
        test_generate_profile_overrides_win,
        test_guard_js_modes,
        test_launch_options,
        test_wiring_static,
    ]
    for test in tests:
        test()
    print(f'\n{len(_failures)} failure(s)')
    if _failures:
        for name in _failures:
            print(f'  FAILED: {name}')
        return 1
    print('ALL FINGERPRINT CONFIG TESTS PASSED')
    return 0


if __name__ == '__main__':
    sys.exit(main())
