"""Mocked functional tests for W7 logging improvements (Orbita Phase 2).

Run with plain Python — no pytest, no Qt, no Playwright, no network:

    python3 tests/test_logging.py

from the repository root. Exit 0 = all checks pass.

Method: the REAL classes/methods are extracted from the repository
sources with ``ast`` (parse-only — the app is never imported) and
executed in a namespace with faked dependencies (fake log manager,
fake Playwright context). Synthetic data only — no real proxies,
credentials, or browsers.

What is covered (W7 logging audit, main 09fd1ac9 — post-#194 — + W7 fixes):
  1. No bare ``except:`` anywhere in the repo.
  2. No silently-swallowed exception (``except ...: pass``) remains in
     the run-critical paths: run_automation / run_normal_mode /
     run_rpa_mode / _shutdown_cleanly / _stop_all / stop /
     _inject_cookies / the proxy-failure block of create_context.
  3. The raw proxy server is never logged (Round 26 G7 policy): the
     proxy-failure block logs only the masked label; no log call in
     the repo formats a raw proxy dict/config or a password.
  4. Top-level run error handlers carry diagnostic context:
     exception type in all four, completed-profile count in the
     pool/normal handlers.
  5. Shutdown/Stop failures are logged (not swallowed): _shutdown_cleanly
     (force-close + Playwright close), run() finally, _stop_all (via
     BrowserProcessManager.close_all, which records failures in its
     result dict and emits WARNINGs — W1, merged as #194), stop()
     (orphan sweep), and close_all's orphan-wait step.
  6. Startup diagnostics reach the user in the frozen build
     (console=False): security-init warning goes to stderr, a failed
     startup-crash-log write is reported in the dialog, a failed
     error dialog leaves a stderr trace.
  7. Functional: the REAL ``ProxyManager.mask_proxy_for_logging`` never
     leaks a password/username/full IP for synthetic proxies of every
     shape (http/https/socks5/socks4, with and without auth, IPv6,
     scheme-less).
  8. Functional: the REAL ``BrowserManager._inject_cookies`` logs the
     batch-failure TYPE at DEBUG (never cookie values) and still
     completes the per-cookie retry.
"""

import asyncio
import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MAIN_SRC = (REPO_ROOT / "humanexbot_v5.py").read_text(encoding="utf-8")
MAIN_TREE = ast.parse(MAIN_SRC)
MAIN_LINES = MAIN_SRC.splitlines()

FAILURES = []


def check(name, condition, detail=""):
    """Record one check; print PASS/FAIL immediately."""
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not condition else ""))
    if not condition:
        FAILURES.append(name)


def find_class(tree, class_name):
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return node
    raise AssertionError(f"class {class_name} not found")


def extract_methods(source, class_name, method_names):
    """Return {name: source} for methods of one class."""
    tree = ast.parse(source)
    found = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if item.name in method_names:
                        found[item.name] = ast.get_source_segment(source, item)
    missing = set(method_names) - set(found)
    if missing:
        raise AssertionError(f"methods not found in {class_name}: {sorted(missing)}")
    return found


def handlers_in(func_node):
    """All ExceptHandler nodes inside a function node."""
    return [n for n in ast.walk(func_node) if isinstance(n, ast.ExceptHandler)]


def is_swallow(handler):
    """True when the handler body is exactly ``pass`` (nothing logged)."""
    return len(handler.body) == 1 and isinstance(handler.body[0], ast.Pass)


def handler_source(handler):
    return ast.get_source_segment(MAIN_SRC, handler) or ""


# ---------------------------------------------------------------------------
# 1. No bare except: anywhere
# ---------------------------------------------------------------------------
bare = []
for py in sorted(REPO_ROOT.rglob("*.py")):
    if "__pycache__" in str(py):
        continue
    src = py.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(src)
    except SyntaxError:
        continue
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            bare.append(f"{py.relative_to(REPO_ROOT)}:{node.lineno}")
check("no bare except: in any repo .py file", not bare, "; ".join(bare[:5]))

# ---------------------------------------------------------------------------
# 2. No swallowed exception in the run-critical paths
# ---------------------------------------------------------------------------
WORKER = find_class(MAIN_TREE, "AutomationWorker")
MANAGER = find_class(MAIN_TREE, "BrowserManager")
worker_methods = {m.name: m for m in WORKER.body
                  if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))}
manager_methods = {m.name: m for m in MANAGER.body
                   if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))}

CRITICAL = {
    "AutomationWorker": ["run_automation", "run_normal_mode", "run_rpa_mode",
                         "_shutdown_cleanly", "_stop_all", "stop", "run"],
    "BrowserManager": ["_inject_cookies"],
}
for cls_name, names in CRITICAL.items():
    methods = worker_methods if cls_name == "AutomationWorker" else manager_methods
    for name in names:
        swallows = [h for h in handlers_in(methods[name]) if is_swallow(h)]
        # run(): the CancelledError handler is a DOCUMENTED clean-stop
        # swallow (STOP pressed) — everything else in run() must log.
        if name == "run":
            kept = []
            for h in handlers_in(methods[name]):
                if not is_swallow(h):
                    continue
                t = ast.unparse(h.type) if h.type else ""
                if "CancelledError" in t:
                    continue  # documented clean-stop swallow
                kept.append(h)
            swallows = kept
        check(f"no swallowed exception in {cls_name}.{name}",
              not swallows,
              f"{len(swallows)} swallow(s) at line(s) "
              + ", ".join(str(h.lineno) for h in swallows))

# The create_context proxy-failure block must re-raise (never swallow).
create_context = manager_methods["create_context"]
cc_src = ast.get_source_segment(MAIN_SRC, create_context) or ""
check("create_context proxy-failure block re-raises (no swallow)",
      "Re-raise (proxy or not)" in cc_src and "raise" in cc_src)

# ---------------------------------------------------------------------------
# 3. No raw proxy server / secret in any log call
# ---------------------------------------------------------------------------
check("raw proxy server no longer logged in proxy-failure block",
      'proxy_config.get("server", "unknown")' not in cc_src
      and "mask_proxy_for_logging(proxy_config)" in cc_src)

LOG_CALL_RE = re.compile(r"\b(log|emit_log|print)\b")
FORBIDDEN_IN_LOG = [
    (r"\{proxy_config\}", "raw proxy_config dict interpolated"),
    (r"\{proxy\}", "raw proxy variable interpolated"),
    (r"\{current_proxy\}", "raw current_proxy interpolated"),
    (r"\{retry_proxy\}", "raw retry_proxy interpolated"),
    (r"\{used_proxy\}", "raw used_proxy interpolated"),
    (r"\[.password.\]", "proxy password value interpolated"),
    (r"\.get\(.password.\)", "proxy password value read into a log call"),
    (r"license[_-]?key", "license key in a log call"),
    (r"api[_-]?key", "api key in a log call"),
]
violations = []
for py in sorted(REPO_ROOT.rglob("*.py")):
    if "__pycache__" in str(py):
        continue
    src = py.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(src)
    except SyntaxError:
        continue
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = ast.unparse(node.func)
        if not LOG_CALL_RE.search(fn):
            continue
        seg = ast.get_source_segment(src, node) or ""
        for pattern, what in FORBIDDEN_IN_LOG:
            if re.search(pattern, seg, re.I):
                violations.append(f"{py.relative_to(REPO_ROOT)}:{node.lineno} {what}")
check("no raw proxy/secret interpolated into any log/print call",
      not violations, "; ".join(violations[:5]))

# ---------------------------------------------------------------------------
# 4. Top-level run error handlers carry diagnostic context
# ---------------------------------------------------------------------------
def method_src(cls_methods, name):
    return ast.get_source_segment(MAIN_SRC, cls_methods[name]) or ""

run_auto_src = method_src(worker_methods, "run_automation")
run_rpa_src = method_src(worker_methods, "run_rpa_mode")
run_normal_src = method_src(worker_methods, "run_normal_mode")

check("run_automation error log includes exception type",
      "Automation error ({type(e).__name__})" in run_auto_src)
check("run_rpa_mode error log includes exception type",
      "RPA mode error ({type(e).__name__})" in run_rpa_src)
check("run_normal_mode pool error log includes type + completed count",
      "Browser pool error ({type(e).__name__})" in run_normal_src
      and 'completed {shared_state["completed_count"][0]}' in run_normal_src)
check("run_normal_mode error log includes type + completed count",
      "Normal mode error ({type(e).__name__})" in run_normal_src
      and "completed {_completed} profile(s)" in run_normal_src)

# ---------------------------------------------------------------------------
# 5. Shutdown / Stop failures are logged, not swallowed
# ---------------------------------------------------------------------------
shutdown_src = method_src(worker_methods, "_shutdown_cleanly")
check("_shutdown_cleanly logs force-close failure",
      "Shutdown force-close failed" in shutdown_src)
check("_shutdown_cleanly logs Playwright close failure",
      "Shutdown Playwright close failed" in shutdown_src)
run_src = method_src(worker_methods, "run")
check("run() finally logs a _shutdown_cleanly failure to stderr",
      "Shutdown cleanup failed" in run_src and "file=sys.stderr" in run_src)
stop_all_src = method_src(worker_methods, "_stop_all")
# W7 rebased onto #194 (W1 merged): _stop_all now closes through the
# ONE process manager — close_all never raises, records every failure
# in stop_result["error"] and emits its own WARNINGs, and _stop_all
# logs the recorded error. That supersedes W7's original
# force-close/sweep try/excepts on the old main; the diagnostic
# intent (a failed Stop close is visible, not silent) is preserved.
check("_stop_all closes via process_manager.close_all",
      "process_manager.close_all" in stop_all_src)
check("_stop_all logs the recorded close error",
      "Stop close reported" in stop_all_src
      and 'stop_result["error"]' in stop_all_src)
check("_stop_all reports orphans killed / still exiting",
      'stop_result["orphaned_killed"]' in stop_all_src
      and 'stop_result["orphans_remaining"]' in stop_all_src)
# close_all itself (app_runtime.py, W1): the orphan-wait step used to
# swallow its failure — W7 logs it now.
APP_RUNTIME_SRC = (REPO_ROOT / "app_runtime.py").read_text(encoding="utf-8")
check("close_all logs an orphan-wait failure",
      "orphan wait failed" in APP_RUNTIME_SRC)
stop_src = method_src(worker_methods, "stop")
check("stop() logs orphan-sweep failure",
      "Stop orphan sweep failed" in stop_src)

# ---------------------------------------------------------------------------
# 6. Startup diagnostics reach the user in the frozen build
# ---------------------------------------------------------------------------
check("security-init warning goes to stderr (not discarded stdout)",
      'print(f"Security initialization warning: {e}", file=sys.stderr)' in MAIN_SRC)
check("failed startup-crash-log write is reported in the dialog",
      "Could not save the full details to a file" in MAIN_SRC)
check("failed startup-error dialog leaves a stderr trace",
      "Startup-error dialog failed" in MAIN_SRC)

# ---------------------------------------------------------------------------
# 7. Functional: mask_proxy_for_logging never leaks secrets
# ---------------------------------------------------------------------------
class FakeLogManager:
    def __init__(self):
        self.entries = []

    def log(self, message, level="INFO"):
        self.entries.append((level, message))


class FakeProxyManager:
    pass


_mask_src = extract_methods(MAIN_SRC, "ProxyManager",
                            ["mask_proxy_for_logging", "_mask_ipv6_host"])
_mask_ns = {"Dict": dict, "Optional": object}
_cls_src = "class _PM:\n"
for _name in ("_mask_ipv6_host", "mask_proxy_for_logging"):
    for _line in _mask_src[_name].splitlines():
        _cls_src += "    " + _line + "\n"
exec(_cls_src, _mask_ns)
# AST extraction drops decorators (get_source_segment starts at `def`),
# so re-apply the @staticmethod the real _mask_ipv6_host carries.
_mask_ns["_PM"]._mask_ipv6_host = staticmethod(
    _mask_ns["_PM"].__dict__["_mask_ipv6_host"])
_pm = _mask_ns["_PM"]()

SYNTHETIC = [
    {"server": "http://203.0.113.10:8080", "username": "synthetic-user",
     "password": "synthetic-pass-123"},
    {"server": "https://203.0.113.20:3128", "username": "synthetic-user",
     "password": "synthetic-pass-123"},
    {"server": "socks5://203.0.113.30:1080", "username": "synthetic-user",
     "password": "synthetic-pass-123"},
    {"server": "socks4://203.0.113.40:1080"},
    {"server": "203.0.113.50:8080", "username": "synthetic-user",
     "password": "synthetic-pass-123"},  # scheme-less (auto-detect)
    {"server": "http://[2001:db8::1]:8080", "username": "synthetic-user",
     "password": "synthetic-pass-123"},
    {"server": "http://proxy.example.invalid:8080"},
    {},
]
for _entry in SYNTHETIC:
    _masked = _pm.mask_proxy_for_logging(_entry)
    check(f"masked proxy leaks nothing ({_entry.get('server', 'empty') or 'empty'})",
          "synthetic-pass-123" not in _masked
          and "synthetic-user" not in _masked
          and "203.0.113.10" not in _masked
          and "203.0.113.20" not in _masked
          and "203.0.113.30" not in _masked
          and "203.0.113.40" not in _masked
          and "203.0.113.50" not in _masked
          and "2001:db8::1" not in _masked,
          f"masked={_masked!r}")
    if _entry.get("username"):
        check(f"masked proxy marks auth without credentials ({_entry.get('server')})",
              "[AUTH]" in _masked, f"masked={_masked!r}")

# ---------------------------------------------------------------------------
# 8. Functional: _inject_cookies logs the batch failure, then retries
# ---------------------------------------------------------------------------
class _FakeContext:
    def __init__(self, fail_batch):
        self.fail_batch = fail_batch
        self.added = []

    async def add_cookies(self, cookies):
        if self.fail_batch and len(cookies) > 1:
            raise ValueError("batch rejected (synthetic)")
        if len(cookies) == 1 and cookies[0].get("name") == "bad-one":
            raise ValueError("single cookie rejected (synthetic)")
        self.added.extend(cookies)


class _FakeManager:
    def __init__(self):
        self.log_manager = FakeLogManager()


_inject_src = extract_methods(MAIN_SRC, "BrowserManager", ["_inject_cookies"])
_inject_ns = {}
_cls = "class _BM:\n"
for _line in _inject_src["_inject_cookies"].splitlines():
    _cls += "    " + _line + "\n"
exec(_cls, _inject_ns)
_bm = _inject_ns["_BM"]()
_bm.log_manager = FakeLogManager()

_cookies = [
    {"name": "c1", "value": "SECRET-VALUE-1", "domain": "example.invalid"},
    {"name": "bad-one", "value": "SECRET-VALUE-2", "domain": "example.invalid"},
    {"name": "c3", "value": "SECRET-VALUE-3", "domain": "example.invalid"},
]
_injected, _failed = asyncio.run(
    _bm._inject_cookies(_FakeContext(fail_batch=True), _cookies))
check("_inject_cookies batch failure still completes per-cookie retry",
      (_injected, _failed) == (2, 1), f"got ({_injected}, {_failed})")
_debug = [m for lvl, m in _bm.log_manager.entries if lvl == "DEBUG"]
check("_inject_cookies logs batch failure at DEBUG with the type",
      any("Cookie batch inject failed (ValueError)" in m for m in _debug),
      f"debug entries={_debug!r}")
check("_inject_cookies log never contains a cookie value",
      all("SECRET-VALUE" not in m for _, m in _bm.log_manager.entries))

# Batch success path: no failure log, full count returned.
_bm2 = _inject_ns["_BM"]()
_bm2.log_manager = FakeLogManager()
_injected2, _failed2 = asyncio.run(
    _bm2._inject_cookies(_FakeContext(fail_batch=False), _cookies))
check("_inject_cookies fast path returns full count with no failure log",
      (_injected2, _failed2) == (3, 0)
      and not any("batch inject failed" in m for _, m in _bm2.log_manager.entries),
      f"got ({_injected2}, {_failed2})")

# ---------------------------------------------------------------------------
print()
if FAILURES:
    print(f"FAILED: {len(FAILURES)} check(s): {FAILURES}")
    sys.exit(1)
print("ALL LOGGING CHECKS PASSED")
