# Orbita Upgrade (Phase 2) — Delivery Notes

- **Repo:** RishiModiser/ADVANCED-BOT
- **Base:** main `09fd1ac9` (Phase 1 fully merged + #194 W1 merged
  3 Dec 2026 ~19:46 PKT; W7 rebased onto it — see §4)
- **Status:** #194 (W1) MERGED; #196, #195, #193, #192 open, none
  merged; this PR (W7) is the last one and **merges last**, after the
  W2→W3→W4→W5 rebases.
- **Full testing report:** [`docs/orbita-testing-report.md`](orbita-testing-report.md)
  — read it before merging. Static verification only; the Windows
  live-test checklist is §6 of that report.

This document extends the README — it does not duplicate it. Install
and build steps live in the README; this file adds only what is
Orbita-specific, the file inventory, the limitations, and the custom
Chromium position.

## 1. What Phase 2 delivered

| PR | Workstream | What it adds | Tests |
|----|-----------|--------------|-------|
| #194 | W1 BrowserProcessManager | ONE manager unifying lifecycle (#190) + slot pool (#191): per-context registry with PIDs, exact browser count, duplicate refusal per slot, no launch unless RUNNING, STOP closes all via `close_all()` | `test_browser_process_manager.py` 130/130, `test_lifecycle.py` passes |
| #196 | W2 Multi-profile | `profile_manager.py`: persistent named profiles (`browser_profiles.json`), in-use lock, `create_context(profile=…)`, Profiles tab + preview Start/Stop | `test_profiles.py` 75/75 |
| #195 | W3 Proxy manager | Per-profile proxy assignment, health monitoring (6 states), bulk import, `ProfileProxyPickerWidget`, rotation only when configured | `test_proxy_manager_orbita.py` 75/75 |
| #193 | W4 Fingerprint config | Per-profile fingerprint (11 fields), NATIVE vs LAUNCH-CONFIG vs JS-EMULATION vs UNSUPPORTED classification (nothing native, no custom engine claimed), GUI group in Traffic Behaviour | `test_fingerprint_config.py` 72/72 |
| #192 | W5 Tasks + GUI | `task_manager.py` (TaskQueue + PauseController), worker pause/resume, Dashboard tab, Task Management group | `test_task_manager.py` 73/73 |
| W7 (this PR) | W7 Logging + delivery | Logging fixes (§4 below), `tests/test_logging.py`, this file + the testing report | `test_logging.py` 44/44, `test_lifecycle.py` + `test_browser_process_manager.py` pass |

All 6 suites pass on the simulated merged tree (W1→W2→W3→W4→W5, with
the §2a + M9 rebase fixes applied): 463 PASS lines + fingerprint 72
checks, 0 failures. Re-run by W7 on 3 Dec 2026 — see the testing
report §1.

## 2. Install instructions (Orbita)

Follow the README's **Installation** section first — it is unchanged
and authoritative (customer installer `HumanexBot_Setup.exe`; developer
source checkout: venv → `pip install -r requirements.txt` →
`python -m playwright install chromium firefox`).

Orbita adds **no new dependency and no new install step**:

- No new package in `requirements.txt` (PySide6 6.7.3, Playwright
  1.64.0, python-dateutil, aiohttp, cryptography — unchanged).
- Browsers are **not** bundled: Playwright Chromium 156 / Firefox 157
  are downloaded on first run from the Downloads section into the
  per-user app-data folder (GoLogin model, #177). A source checkout
  can still provision them manually with
  `python -m playwright install chromium firefox`.
- Profiles are stored in the app-data folder next to
  `bot_settings.json` (`browser_profiles.json`); profile browser data
  lives under app-data `profiles/`. Deleting the app-data folder
  resets profiles, as it already resets settings — nothing else to
  clean.
- First run after the upgrade: existing `bot_settings.json` and proxy
  lists load unchanged (config compatibility preserved); the new
  Profiles tab and Dashboard tab appear in the sidebar (indices 7, 8).

## 3. Build instructions (PyInstaller)

Follow the README's **Build an Executable** / **Create a Desktop
Installer** sections — unchanged and authoritative:

```bat
build.bat            :: venv + pinned deps + PyInstaller --clean --noconfirm humanexbot_v5.spec
                       :: produces dist\HumanexBot.exe
build_installer.bat  :: build.bat + VC++ redist check (Authenticode-verified)
                       :: + Inno Setup 6 -> dist\HumanexBot_Setup.exe
```

Notes specific to this upgrade:

- The spec (`humanexbot_v5.spec`) is unchanged: entry point
  `humanexbot_v5.py`, same hidden imports, same datas
  (`assets/`, `version.json`, `requirements.txt`). The new modules
  (`profile_manager.py`, `task_manager.py`) are imported from
  `humanexbot_v5.py`, so PyInstaller's dependency walk picks them up
  with no spec change. If a future module is imported lazily or only
  by string name, add it to `hiddenimports` — do not bundle browsers
  (see the spec's own comment: a bundled browser lives in the onefile
  temp dir and vanishes on restart).
- Python 3.8–3.13 only (`build.bat` enforces it; 3.14+ is rejected).
- **No Windows build was produced by the workstreams.** All Phase 2
  verification is static (this Linux VM cannot run the Windows GUI
  app or produce a Windows installer). Before release, run
  `build_installer.bat` on Windows and smoke-test the installer
  end-to-end (install → launch → Downloads → Start → Stop).
- `build.sh` (Linux/macOS) is unchanged and was not exercised here.

## 4. What W7 changed (this PR)

`humanexbot_v5.py` (+124/−52) and `app_runtime.py` (+5/−2) and new
`tests/test_logging.py` (44 checks). Full detail in the testing report
§4; summary:

- **F1** Removed the one raw proxy-server log line (violated the
  Round 26 G7 "never log raw proxy strings" policy; masked label
  already present).
- **F2** `_inject_cookies` batch failure now logs the exception TYPE
  at DEBUG (never cookie values).
- **F3** Run error handlers carry the exception type; pool/normal
  handlers also carry the completed-profile count.
- **F4** Shutdown/Stop failures are now logged (`_shutdown_cleanly`,
  `run()` finally, `stop()` orphan sweep, `close_all` orphan-wait).
  The `_stop_all` part was superseded during the rebase onto #194:
  W1's `close_all` never raises and records failures in its result
  dict, which `_stop_all` logs — same diagnostic intent, one manager.
- **F5** Startup diagnostics reach the user in the frozen build
  (`console=False`): security-init warning → stderr; failed
  crash-log write reported in the dialog; failed error dialog →
  stderr trace.
- **F6** Duplicate-proxy removal failure logs at DEBUG.
- **F7** 10× "remove if present" sites converted from
  `try/except ValueError: pass` to an explicit membership guard
  (behaviour-identical).
- **F8 (rebase onto main `b595d95b`, post-#201)** Three
  `except Exception: pass` swallows that W5 (#192) added after W7
  was written — `AutomationWorker.stop` (pause release),
  `AutomationWorker.run_automation` finally (task-record close),
  `AppGUI.automation_finished` (pause release) — now log the
  exception type at WARNING instead of vanishing. W7's own
  `tests/test_logging.py` §2 caught the first two; the third is
  the same pattern in a non-critical method, fixed for consistency.

No W2–W5 code touched except the three F8 swallow sites above. **Merge order note:** W7 merges last. The
branch was rebased onto main `09fd1ac9` after #194 merged (during
this workstream): the two rebase conflicts (`remove_context` —
W7 guard + W1 `unregister` kept; `_stop_all` — W1 `close_all`
supersedes W7's old local try/excepts) were resolved keep-both /
supersede-with-intent-preserved, and the `close_all` orphan-wait
swallow found on the new main was fixed in the same commit. When the
remaining PRs (#196/#195/#193/#192) rebase, W7's `remove_context`
guard must be kept alongside W2's profile-lock release.

## 5. Modified files across all of Phase 2

Files changed per PR (from the fetched PR diffs; 8,549 diff lines
total across the five batch-1 PRs):

| PR | Files |
|----|-------|
| #194 W1 | `app_runtime.py`, `humanexbot_v5.py`, `tests/test_browser_process_manager.py` (new), `tests/test_lifecycle.py` |
| #196 W2 | `humanexbot_v5.py`, `profile_manager.py` (new), `tests/test_profiles.py` (new) |
| #195 W3 | `humanexbot_v5.py`, `tests/test_proxy_manager_orbita.py` (new) |
| #193 W4 | `humanexbot_v5.py`, `tests/test_fingerprint_config.py` (new) |
| #192 W5 | `humanexbot_v5.py`, `task_manager.py` (new), `tests/test_task_manager.py` (new), `tests/test_lifecycle.py` |
| W7 (this PR) | `humanexbot_v5.py`, `app_runtime.py`, `tests/test_logging.py` (new), `docs/orbita-delivery.md` (new, this file), `docs/orbita-testing-report.md` (new) |

Files **not** touched by any Phase 2 PR: the six workflow modules
(`ConsentManager`, `ScriptExecutor`, `RandomAdClickEngine`,
`HumanBehavior`, `ProxyGeolocation`, `WorkflowListWidget`) and
`dependency_manager.py`, `license_client.py`, `security_manager.py`,
`startup_diagnostics.py`, `user_agents.py`, `script_utils.py`,
`platform_behavior.py`, `activation_dialog.py`, `requirements.txt`,
`humanexbot_v5.spec`, `build.bat`, `build_installer.bat`,
`installer/HumanexBot.iss`, `README.md`, `version.json`.

## 6. Remaining limitations

### 6.1 Workflow steps still partial (W6 §6 — new capabilities incomplete, nothing old broken)

| Step | Gap | Fix (owner) |
|------|-----|-------------|
| 6 — Profiles in runs | `set_slot_profile` is never called; no run-profile selection UI exists | #192's rebase: call `clear_slot_profiles()` at run start; register mappings once a selection UI exists. Do NOT invent silent assignment. Until then runs are pool-only — document, don't fake it. |
| 11 — Per-profile config | `profile['fingerprint']` does not exist; runs get run-wide fingerprint only | #193's rebase (M3): add the field to the record + dialog, thread it through `run_browser_instance` → `execute_single_profile` → `_create_context_for_slot` → `create_context`. Precedence: per-profile > run-wide > proxy/device defaults. |
| 12 — Per-profile proxy | Scheme-less assigned proxies reach Playwright unresolved; plumbing unwired (M6) | #195's rebase (M1): resolve scheme-less assigned proxies in pre-flight with `_detect_proxy_scheme`, rewrite the registered copies in place, record failures with identity. #196's rebase (§2b): accept scheme-less entries in the dialog + `profile_proxy_to_playwright`. |
| 19 — Pause | Pause gates pool respawns only, not in-slot relaunches | #192's rebase (M5): add `await self._wait_if_paused()` at the top of `run_browser_instance`'s and `run_rpa_concurrent`'s launch loops. |

### 6.2 Merge conflicts to resolve in the rebases (W6 §4–§5, all mechanical keep-both)

Six conflicts in the W1→W2→W3→W4→W5 simulation, all resolved in the
simulation and documented per-PR in W6/RESULT.md §5 (M1–M17):
sidebar index 7 (Dashboard → 8, Profiles keeps 7), `remove_context`
(keep W1 unregister + W2 lock release), `create_context` signature
(keep both `profile=` and `profile_fingerprint=`), imports (keep both
blocks), `_format_license_expiry` anchor (keep `ProfileEditDialog`
+ W3 picker section), and the `test_profiles.py` fake lacking W1's
process manager (M9 stub). Plus the W2 scheme-less rejection (§2b)
and the W4 timezone precedence fix (M4: proxy geo wins over profile
timezone when a proxy is in play — otherwise a whoer.net geo-mismatch
leak).

### 6.3 Other known limitations

- **No live verification yet.** Everything in §1/§6 of the testing
  report is static. The Windows live-test checklist (testing report
  §6, 9 items) has not been run by anyone. Do not release without it.
- **W4 fingerprint classification is launch-config / JS-emulation
  only.** Nothing is native; there is no custom Chromium engine and
  no such claim is made anywhere (see §7).
- **Dashboard `total_profiles` counts profile directories**, which
  mixes persistent profile dirs with leftover per-run temp dirs until
  the M11 polish (count `ProfileStore` records instead) lands in
  #192's rebase.
- **Two validators / two maskers remain** (W2 `_validate_proxy_entry`
  vs W3 `validate_proxy_config`; W2 `_mask_proxy_server` vs
  `ProxyManager.mask_proxy_for_logging`) — rules agree; unification is
  optional polish, not a blocker.
- **W7 accepted swallows:** 78 `except …: pass` sites deliberately
  left alone (settings fallbacks, Qt teardown, security fallbacks,
  best-effort browsing) — see testing report §3. They are documented,
  not overlooked.
- **Preview sessions vs runs:** a profile preview claims the single
  lifecycle slot, so it can never overlap a run — by design.
- **Proxy health states are probe-derived**, not live-traffic
  measurements; "Connected" means the probe succeeded, not that a
  full visit will.

## 7. Custom Chromium build — requirements and integration status

**Status: NO custom Chromium build exists, and none is integrated.
State this plainly: the app runs stock Playwright Chromium (156) /
Firefox (157), downloaded on first run. Nothing in Phase 2 claims a
custom engine, and no code path references one.**

If a custom Chromium build were ever required (it is not required by
this upgrade — the Orbita spec §3 explicitly forbids claiming a
custom engine without actual source modifications + tests), the
requirements would be:

1. **Source + toolchain:** a Chromium source checkout (~40 GB source,
   ~100 GB build output), depot_tools, a Windows build machine with
   Visual Studio + the Windows SDK, and a multi-hour build per
   revision. The build must be repeated for every Chromium revision
   the pinned Playwright expects, or Playwright must be pointed at
   the custom binary explicitly.
2. **Integration point:** Playwright's `executable_path` launch
   option (per context, in `BrowserManager.create_context`) — the
   only supported seam. The app's `browser_root()` /
   `orbita_browser_root` machinery in `app_runtime.py` manages
   *downloaded stock* browsers; a custom binary would need its own
   install/verify/update path in the Downloads section, plus
   signature verification before first launch (the same bar the
   VC++ redist check in `build_installer.bat` sets).
3. **Proof required before any claim:** the modified source, the
   build logs, and tests demonstrating the modification's effect
   (e.g. a whoer.net / fingerprint surface difference vs stock).
   A renamed stock binary is not a custom build.
4. **Maintenance cost:** every Playwright/Chromium upgrade re-opens
   the build; fingerprint behaviour must be re-verified per release.

None of the above has been done, started, or budgeted. Do not
represent otherwise.
