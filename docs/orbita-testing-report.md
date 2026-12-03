# Phase 2 (Orbita upgrade) — Testing Report

- **Repo:** RishiModiser/ADVANCED-BOT
- **Base:** main `09fd1ac9` (Phase 1 fully merged + #194 W1 merged
  3 Dec 2026 ~19:46 PKT; W7 rebased onto it)
- **Workstream:** W7 (error handling / logging + testing report + delivery)
- **Date:** 3 Dec 2026
- **Author method:** static verification only — see §1. Nothing in this
  report is a live Windows test.

## §1 — Method (read this first)

This Linux VM cannot run the Windows GUI app. Every check below is one
of two kinds, and the report says which kind each result is:

- **Mocked functional tests (static):** the PRs' own test suites
  (`tests/test_*.py`, plain `python3`, no pytest). They extract the REAL
  code from the repo sources with `ast` (parse-only — the app is never
  imported or run) and execute it against faked Qt / Playwright /
  browser objects with synthetic data only. A passing suite proves the
  extracted logic behaves as specified on fakes; it does **not** prove
  the Qt GUI renders or that Playwright launches a real browser.
- **Code-level audit (static):** reading the merged code and tracing
  call chains by hand (W6's merge simulation, W7's logging audit).

**Never done from here:** no real browser launched, no real proxies
used (synthetic `203.0.113.x` / `synthetic-user` only), no live
network tests, no Windows run, no PyInstaller Windows build produced
here. Authorized test sites only, and none were hit — there was no
live network testing at all. Anything that needs a real run is listed
in §6 as a Windows live-test item, not claimed here.

**Suites run for this report (re-run 3 Dec 2026 by W7):**

| Tree | Suite | Result |
|------|-------|--------|
| Merged tree (W6 simulation: W1→W2→W3→W4→W5 merged, §2a + M9 rebase fixes applied) | `test_lifecycle.py` | ALL CHECKS PASSED (110 PASS lines) |
| Merged tree | `test_browser_process_manager.py` | ALL CHECKS PASSED (130 PASS lines) |
| Merged tree | `test_profiles.py` | All profile checks passed (75 PASS lines) |
| Merged tree | `test_proxy_manager_orbita.py` | All checks passed (75 PASS lines) |
| Merged tree | `test_fingerprint_config.py` | ALL FINGERPRINT CONFIG TESTS PASSED (0 failures; 72 checks per W4) |
| Merged tree | `test_task_manager.py` | All W5 checks passed (73 PASS lines) |
| W7 branch (`orbita/logging-testing-delivery`, rebased onto main `09fd1ac9` post-#194) | `test_lifecycle.py` | ALL CHECKS PASSED (109 PASS lines — main's suite; the merged tree's copy has one extra W1/W5 check) |
| W7 branch | `test_browser_process_manager.py` | ALL CHECKS PASSED (130 PASS lines) |
| W7 branch | `test_logging.py` (new, W7) | ALL LOGGING CHECKS PASSED (44 PASS lines) |

Gates on the W7 branch: `python3 -m py_compile` on all 12 repo `.py`
files — exit 0; undefined-name scanner
(`~/workspace/advanced-bot-round16-audit/undef_scan.py`) over all repo
`.py` files — exit 0.

The merged-tree suites are the PRs' own suites run against W6's
simulated merge (`ws-compatibility/merge-sim/`, local scratch clone,
never pushed). W6's run and this re-run agree. The W7 logging suite
does **not** pass on the merged tree yet — it tests W7's fixes, which
exist only on the W7 branch until W7 merges last.

## §2 — Spec §15 areas: what was verified vs what needs Windows

### 2.1 Browsers 1 / 3 / 5 / 10

**Verified statically:**
- Exact-count logic: `BrowserProcessManager.set_requested(n)` /
  `live_count()` is the single source of "how many browsers are open";
  the slot pool counts from it, not from a second list
  (`test_browser_process_manager.py`, 130 checks: registry, per-slot
  duplicate refusal, launch-allowed gate, `close_all`).
- No launch at init / no launch unless the lifecycle phase is RUNNING
  (lifecycle suite, 110 checks).
- Shutdown paths: `close_all(force_close_all, sweep, wait)` + orphan
  sweep + profile-lock release; every per-profile cleanup site calls
  `remove_context`, so the registry mirrors `active_contexts`
  (W6 §1.2, §4).
- W7 added logging so a failed shutdown/Stop close is visible instead
  of silent (see §4): `_shutdown_cleanly`, `run()` finally,
  `_stop_all`, `stop()` — all covered by `test_logging.py`.

**NOT verified — needs the user's Windows live test:** actually
launching 1, 3, 5 and 10 browsers and confirming exactly that many
windows open (no duplicates, no missing slot), that Task Manager shows
no orphan Chrome after Stop, and that the count survives a mid-run
browser crash (replacement cap 100, shutdown-gated replacement).
Count the windows by eye; check Task Manager after Stop.

### 2.2 Proxy formats, auth, invalid, unreachable

**Verified statically:**
- All formats the parser accepts: `http`, `https`, `socks5`,
  `socks4`, and scheme-less `host:port:user:pass` (auto-detect is the
  default; detection tries http/https/socks5/socks4 and returns the
  per-scheme error reasons — #175/#178, merged in Phase 1 follow-up).
  `test_proxy_manager_orbita.py` (75 checks) covers assignment,
  validation, and the 6 health states (Connected / Authentication
  Failed / Invalid Proxy / Connection Timeout / Unreachable / Unknown).
- Auth: the pre-flight probe sends username/password in every scheme
  trial (verified by reading `_probe_proxy` / `_detect_proxy_scheme`;
  the earlier "probe tests without auth" hypothesis was wrong —
  see MEMORY 3 Dec 16:14 correction).
- Invalid/unreachable: pre-flight rejects dead proxies before any
  browser opens (`_validate_proxies`); a proxy failure mid-run aborts
  the profile with no silent direct-connection fallback (H1 rule).
- Secrets: `mask_proxy_for_logging` is the only way a proxy reaches a
  log line; W7's suite runs the REAL masker over 8 synthetic shapes
  (all 4 schemes, with/without auth, IPv6, scheme-less, hostname,
  empty) and asserts no password, username, or full IP appears, and
  that `[AUTH]` is shown instead. W7 also removed the one raw-server
  log line that violated the policy (see §4, F1).
- Proxy-format handling in the GUI (format selector, counts,
  duplicates kept by default) is Phase 1 (#186/#189), untouched by
  Phase 2.

**NOT verified — needs Windows live test:** a real provider proxy of
each type actually launching a browser and loading a page; a
wrong-password proxy reporting "Authentication Failed" (not a generic
error); an unreachable proxy failing pre-flight with its reason in
the log. Use synthetic/test proxies first; never paste a real proxy
list into a file, chat log, or issue.

### 2.3 Full workflow end-to-end

Traced at code level on the merged tree (W6 §1.4, §6) — every link
verified present:

`AppGUI.start_automation` (lifecycle slot → config → worker) →
`run_automation` (orphan sweep → `initialize()` → `_validate_proxies`
pool-only → `_run_slot_pool`) → per slot `run_browser_instance`
(proxy from `get_proxy_config(profile=None)` → `execute_single_profile`
→ `_create_context_for_slot` → `create_context` → proxy geo →
fingerprint → `launch_persistent_context` → consent / search /
navigation / automation via the untouched modules →
`_emit_progress` + task-record progress → slot loops or exits → pool
respawns within caps → `stop()` → `process_manager.close_all` +
orphan sweep → `automation_finished` → task record closed.

**20-step verdict (W6 §6): 15/20 fully preserved, 4 partial, 0 lost.**
The 4 partial steps are NEW Orbita capabilities that are incomplete,
not old behaviour that broke:

| Step | Status | Needs |
|------|--------|-------|
| 6 — Profiles in runs | Partial | M6: `set_slot_profile` is never called; run-profile selection UI does not exist yet. Runs are pool-only until that UI decision lands. |
| 11 — Per-profile config | Partial | M3: `profile['fingerprint']` does not exist yet; runs get run-wide fingerprint only. |
| 12 — Per-profile proxy | Partial / broken until M1 | M1: scheme-less assigned proxies are never scheme-detected in runs; M6 wiring missing. |
| 19 — Pause / resume / stop | Partial | M5: pause gates pool respawns only, not in-slot relaunches. Stop verified. |

**NOT verified — needs Windows live test:** the whole chain with a
real browser: site opens, search runs, navigation/automation executes,
results and logs flow, Pause actually stops new windows opening
(after M5), Resume continues, Stop closes every window. See the
checklist in §6.

### 2.4 GUI

**Verified statically:** sidebar indices (Profiles 7 / Dashboard 8
after the §2a fix — the merged suite caught the collision before the
fix and passes after it); Dashboard counters and task table exist as
read-only views over the task queue; Profiles tab buttons map to real
actions; no decorative buttons added. **Not verified:** that the Qt
GUI renders correctly on Windows (layout, clipping, the Downloads
"Retry browser setup" placement from #174) — that is a visual check
only the user can do.

### 2.5 Startup / init / launch / shutdown / crashes

**Verified statically:** lifecycle phases (IDLE → STARTING → RUNNING
→ STOPPING → IDLE, SHUTDOWN terminal); single-instance guard;
orphan sweep before launch; driver-dead detection first in every
failure branch (#183, byte-identical through Phase 2); startup crash
handler saves `startup-crash.log` and shows a dialog. W7 fixed three
startup-diagnostic gaps (see §4, F5): the security-init warning went
to stdout, which the frozen build discards — now stderr; a failed
crash-log write is now reported inside the dialog instead of silently
dropping the note; a failed error dialog now leaves a stderr trace.
**Not verified:** a real cold start on Windows, a real startup crash,
or the frozen (`console=False`) build's behaviour — Windows only.

## §3 — Logging audit (W7): method and findings

Audit of main `4095555c`: AST scan of all repo `.py` files for bare
`except:`, `except …: pass`, log calls without exception context, and
log calls interpolating secrets; every hit then read in context and
classified. Results:

- **Bare `except:`: 0 in the whole repo.**
- **`except …: pass`: 88 hits, 10 fixed, 78 accepted as deliberate.**
  The 78 accepted are best-effort fallbacks where swallowing is the
  documented behaviour: settings load/save falling back to defaults,
  Qt teardown of already-deleted objects, security salt/key fallback
  chains, hardware-ID fallbacks, mouse/consent best-effort during
  browsing, file-cleanup `ignore_errors` paths, and the `run()`
  `CancelledError` handler (STOP pressed = clean stop, documented).
  Each was read, not assumed. The full list is in the audit notes in
  `ws-delivery/RESULT.md`.
- **Secrets in logs: none found leaking.** No log/print call formats a
  raw proxy dict/config, a password, a token, a license key, or cookie
  values. The 24 keyword hits from the scan were all false positives
  (the words "cookie"/"session" inside message text, counts of
  cookies, never values). One real violation was found and fixed (§4
  F1). The regression test (§5) re-scans every log/print call on every
  run.

## §4 — What W7 fixed (branch `orbita/logging-testing-delivery`)

All in `humanexbot_v5.py` (+124/−52 after the rebase onto `09fd1ac9`,
which also adds the `app_runtime.py` (+5/−2) `close_all` wait fix)
plus new `tests/test_logging.py`
(44 checks). No W2–W5 code touched; W7's hunks were rebased onto
main `09fd1ac9` (post-#194) during this workstream — see F4 and the
rebase paragraph below.

| # | Fix | Why it matters |
|---|-----|----------------|
| F1 | Removed the raw proxy-server log line in the `create_context` proxy-failure block | It violated the codebase's own Round 26 G7 policy ("never log raw proxy strings"); the masked label on the line above already identifies the proxy |
| F2 | `_inject_cookies`: batch failure now logs the exception TYPE at DEBUG (never cookie values), then the per-cookie retry runs as before | A systematically-rejected batch used to vanish silently |
| F3 | Run error handlers now carry the exception type; pool/normal handlers also carry the completed-profile count | `Automation error: <message>` alone cannot tell a driver crash from a config error; the count says how far the run got |
| F4 | Shutdown/Stop failures are now logged: `_shutdown_cleanly` (force-close + Playwright close), `run()` finally (stderr), `stop()` (orphan sweep), and `BrowserProcessManager.close_all`'s orphan-wait step (`app_runtime.py`). The `_stop_all` part of F4 was **superseded during the rebase onto #194**: W1's `close_all` never raises, records every failure in `stop_result["error"]`, and emits its own WARNINGs, and `_stop_all` logs the recorded error — the same diagnostic intent, through the one manager instead of W7's old local try/excepts. | A browser that does not close on Stop used to be invisible — the exact failure this upgrade's "no orphans" promise is about |
| F5 | Startup diagnostics reach the user in the frozen build: security-init warning → stderr; failed crash-log write reported in the dialog; failed error dialog → stderr trace | The frozen build is `console=False`; stdout prints go nowhere |
| F6 | Duplicate-proxy removal failure now logs at DEBUG instead of vanishing | The proxies stay as entered, but the reason is now visible |
| F7 | 10× "remove if present" sites converted from `try/except ValueError: pass` to an explicit `if x in list:` guard | Same behaviour (list.remove finds by `__eq__`, exactly what `in` uses); the swallow idiom is gone from the run-critical cleanup paths (`remove_context`, slot pool, profile/page cleanup) |

Deliberately NOT changed: the 78 accepted swallows (§3), the two
pre-flight timeout logs (already informative), and the per-slot
best-effort DEBUG logs (zoom/re-tile/consent notes) — they already
carry their context.

**Rebase items for the W1–W5 PRs (not duplicated here):** W7 found no
logging fix that must integrate with W1–W5 code — every fix above is
in main-only code. Two overlaps were resolved during W7's own rebase
onto main `09fd1ac9` (post-#194 merge): `BrowserManager.remove_context`
(W1's `process_manager.unregister` kept alongside W7's membership
guard — the M8 pattern) and `_stop_all` (W1's `close_all` supersedes
W7's old local try/excepts; diagnostic intent preserved — see F4).
The remaining rebase work for #196/#195/#193/#192 is W6's §5 list
(M1–M17), not W7's.

## §5 — Regression protection

`tests/test_logging.py` (44 checks, plain `python3`, AST-extracted
real code, fakes only) locks in §4:

- 0 bare `except:` anywhere; 0 swallowed exceptions in the 8
  run-critical functions; `create_context` proxy failure re-raises.
- No raw proxy/secret interpolated into any log/print call (re-scans
  the whole repo on every run).
- Exception type present in all four run error handlers; completed
  count present in pool/normal handlers.
- Shutdown/Stop failure log lines present in all five sites
  (`_shutdown_cleanly` ×2, `run()` finally, `stop()` orphan sweep,
  `close_all` orphan-wait), plus the `_stop_all` → `close_all`
  integration (result dict logged).
  (`_shutdown_cleanly` ×2, `run()` finally, `stop()` orphan sweep,
  `close_all` orphan-wait), plus the `_stop_all` → `close_all`
  integration (result dict logged).
- Startup diagnostics: stderr routing + crash-note + dialog trace.
- Functional: REAL `mask_proxy_for_logging` over 8 synthetic proxy
  shapes — no password/username/full IP leaks; `[AUTH]` shown.
- Functional: REAL `_inject_cookies` — batch failure logs the type
  at DEBUG, per-cookie retry still returns (2, 1) with one bad cookie,
  fast path returns (3, 0) with no failure log, no cookie value ever
  logged.

## §6 — Windows live-test checklist (NOT done here — user runs this)

Run after #194 → #196 → #195 → #193 → #192 merge in order with the
§5 rebase fixes from W6/RESULT.md applied, then W7 last:

1. **Startup:** app opens, no new errors on terminal; sidebar shows
   all 9 entries (… Downloads 6, 👤 Browser Profiles 7, 📊 Dashboard
   8); both tabs open.
2. **Profiles:** create a profile with a **scheme-less** proxy
   (`host:port:user:pass`, synthetic first) — save must succeed;
   preview Start must launch it on the detected type (log shows the
   resolved scheme); Stop releases it; starting the same profile
   twice is refused, never shared.
3. **Run with pool (regression):** Start with the existing proxy list
   — browsers open to exactly the configured count (try 1, 3, 5, 10),
   visits/search/navigation run, results and logs flow, Stop closes
   every window (check Task Manager: no orphan Chrome).
4. **Pause:** press Pause mid-run — no new browser window opens while
   paused (check after M5: in-slot relaunches must also wait); Resume
   continues; Stop during pause exits promptly.
5. **Fingerprint:** set a fingerprint timezone with a proxy from
   another country — after M4 the proxy geo timezone must win (check
   whoer.net / log); without a proxy the profile timezone applies.
6. **Dashboard:** counters move live; browser list shows slot →
   device → state; task table + per-task log update; "Close orphaned
   browsers" works.
7. **Proxy health:** "Check proxy health" reports the 6 states;
   pre-flight still rejects dead proxies before any browser opens.
8. **Per-profile proxy in a run (after M6 UI exists):** assign a
   profile proxy, start a run, confirm the slot uses the assigned
   proxy (log line) and never silently falls back to the pool on
   assignment failure.
9. **W7 logging (new):** stop a run and confirm the Logs tab shows
   the shutdown lines; export the logs and confirm no proxy password,
   full proxy IP, or cookie value appears anywhere in the file; kill
   a browser mid-run (close its window by hand) and confirm the run
   log names the slot and the failure type instead of a bare message.

## §7 — Honesty notes

- Static verification only. No Windows GUI run, no real browser
  launched, no real proxies used, no live network tests, no Windows
  PyInstaller build produced here. The merged-tree tests are the PRs'
  own mocked suites run against W6's simulated merge — they extract
  real code via AST and execute it on fakes; they do not prove the Qt
  GUI renders or Playwright launches.
- The merge simulation lives at `ws-compatibility/merge-sim/` (local
  scratch clone, not pushed, not a branch of the repo).
- Nothing in this workstream touched Round 22, wordlesolver, or HBM.
- Synthetic proxies only (`203.0.113.x`, `synthetic-user`,
  `synthetic-pass-123`). No real proxy list was used, copied, or
  stored anywhere.
