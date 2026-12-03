"""Mocked functional tests for persistent multi-profile management.

Orbita workstream W2 (profile_manager.py + the BrowserManager/AppGUI
wiring in humanexbot_v5.py). Run with plain Python — no pytest, no Qt,
no Playwright, no network, no real browsers:

    python3 tests/test_profiles.py

from the repository root. Exit 0 = all checks pass.

Method: the REAL profile_manager module is imported (it is stdlib-only
plus app_runtime, which is stdlib-only too), and exercised against
tempfile app-data dirs with synthetic proxies only. The BrowserManager
profile methods are extracted from humanexbot_v5.py with ``ast``
(parse-only — the app is never imported) and executed with fake
dependencies, the same way tests/test_lifecycle.py does it. GUI and
create_context-launch wiring that needs a live browser is verified by
AST structural checks on the real source (see the "wiring" section),
and is listed as NOT live-tested in the PR body.
"""

import ast
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

MAIN_SRC = (REPO_ROOT / "humanexbot_v5.py").read_text(encoding="utf-8")

from profile_manager import (  # noqa: E402  (sys.path set up above)
    ActiveProfileRegistry,
    ProfileInUseError,
    ProfileNotFoundError,
    ProfileStore,
    ProfileValidationError,
    new_profile_record,
    profile_proxy_to_playwright,
)

FAILURES = []


def check(name, condition, detail=""):
    """Record one check; print PASS/FAIL immediately."""
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not condition else ""))
    if not condition:
        FAILURES.append(name)


SYN_PROXY = {
    "server": "http://203.0.113.10:8080",
    "username": "synthetic-user",
    "password": "synthetic-pass",
    "detected_scheme": "http",
}
SYN_PROXY_NO_AUTH = {"server": "socks5://198.51.100.20:1080"}


def make_store():
    """A ProfileStore rooted at a fresh temp dir (a fake app-data dir)."""
    tmp = tempfile.mkdtemp(prefix="hxb-profiles-test-")
    return ProfileStore(data_dir=Path(tmp)), Path(tmp)


# ---------------------------------------------------------------------------
# 1. Store CRUD + persistence across "restarts"
# ---------------------------------------------------------------------------
store, root = make_store()
rec = store.create_profile(
    "Work US",
    proxy=SYN_PROXY,
    browser_settings={"engine": "Chromium", "platform": "desktop"},
    locale="en-US",
    timezone="America/New_York",
    resolution={"width": 1920, "height": 1080},
    user_agent="",
)
check("create returns id + persistent dir under profiles root",
      bool(rec["id"]) and str(Path(rec["user_data_dir"]).parent) == str(root / "profiles")
      and Path(rec["user_data_dir"]).is_dir(), rec.get("user_data_dir", ""))
check("create keeps proxy exactly as parsed (server/user/pass/scheme)",
      rec["proxy"] == SYN_PROXY, str(rec["proxy"]))
check("create stamps metadata created/updated, last_used None",
      rec["metadata"]["created"] and rec["metadata"]["updated"]
      and rec["metadata"]["last_used"] is None)

# A second store instance on the same dir = an app restart: it must see it.
store2 = ProfileStore(data_dir=root)
check("persistence across restarts (new store instance reads the record)",
      store2.get_profile(rec["id"]) is not None
      and store2.get_profile(rec["id"])["name"] == "Work US")
check("store file sits next to bot_settings.json location (app-data root)",
      (root / "browser_profiles.json").is_file())

edited = store2.update_profile(rec["id"], locale="en-GB", timezone="Europe/London")
check("edit updates fields + bumps updated",
      edited["locale"] == "en-GB" and edited["timezone"] == "Europe/London"
      and edited["metadata"]["updated"] >= rec["metadata"]["updated"])
check("edit cannot change id or user_data_dir",
      edited["id"] == rec["id"] and edited["user_data_dir"] == rec["user_data_dir"])
try:
    store2.update_profile(rec["id"], user_data_dir="/tmp/evil")
    check("edit rejects user_data_dir change", False, "no error raised")
except ProfileValidationError:
    check("edit rejects user_data_dir change", True)
try:
    store2.update_profile(rec["id"], browser_settings={"engine": "Safari"})
    check("edit rejects unknown engine", False, "no error raised")
except ProfileValidationError:
    check("edit rejects unknown engine", True)
try:
    store2.update_profile("no-such-id", locale="fr-FR")
    check("edit of unknown id raises", False, "no error raised")
except ProfileNotFoundError:
    check("edit of unknown id raises", True)

dup = store2.create_profile("Work US")
check("duplicate name is uniquified, not overwritten",
      dup["name"] == "Work US (2)" and dup["id"] != rec["id"])
try:
    store2.create_profile("   ")
    check("empty name rejected", False, "no error raised")
except ProfileValidationError:
    check("empty name rejected", True)
try:
    store2.create_profile("Bad proxy", proxy={"server": "host:notaport"})
    check("malformed proxy rejected", False, "no error raised")
except ProfileValidationError:
    check("malformed proxy rejected", True)

# ---------------------------------------------------------------------------
# 1b. Fingerprint field (Orbita W4, M3) — store round-trip
# ---------------------------------------------------------------------------
_fp = {
    "timezone": "Asia/Tokyo", "locale": "ja-JP", "language": "ja",
    "resolution": "1920x1080", "hardware_concurrency": 16,
    "device_memory": 4, "canvas": "real", "webgl": "off",
    "webrtc": "relay_only", "platform": "MacIntel",
    "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
}
fp_rec = store2.create_profile("Tokyo", fingerprint=_fp)
check("create stores the fingerprint dict",
      fp_rec["fingerprint"] == _fp, str(fp_rec.get("fingerprint")))
_fp["timezone"] = "Mars/Olympus"  # mutating the caller's dict must not leak in
check("stored fingerprint is a deep copy of the caller's dict",
      fp_rec["fingerprint"]["timezone"] == "Asia/Tokyo")
store3 = ProfileStore(data_dir=root)
check("fingerprint persists across restarts",
      store3.get_profile(fp_rec["id"])["fingerprint"] == fp_rec["fingerprint"])
try:
    new_profile_record("Bad fp", fingerprint="1920x1080")
    check("non-dict fingerprint rejected", False, "no error raised")
except ProfileValidationError:
    check("non-dict fingerprint rejected", True)
check("fingerprint defaults to None when unset",
      new_profile_record("Plain")["fingerprint"] is None)
edited_fp = store3.update_profile(fp_rec["id"], fingerprint={"timezone": "Europe/Berlin"})
check("edit replaces the fingerprint dict",
      edited_fp["fingerprint"] == {"timezone": "Europe/Berlin"})
try:
    store3.update_profile(fp_rec["id"], fingerprint="nope")
    check("edit rejects non-dict fingerprint", False, "no error raised")
except ProfileValidationError:
    check("edit rejects non-dict fingerprint", True)
fp_clone = store3.clone_profile(fp_rec["id"])
check("clone copies the fingerprint",
      fp_clone["fingerprint"] == {"timezone": "Europe/Berlin"})
fp_clone["fingerprint"]["timezone"] = "Asia/Tokyo"
check("clone fingerprint is a deep copy",
      store3.get_profile(fp_rec["id"])["fingerprint"] == {"timezone": "Europe/Berlin"})
exported = store3.export_profile(fp_rec["id"])
imported = store3.import_profile(exported)
check("export/import round-trips the fingerprint",
      imported["fingerprint"] == {"timezone": "Europe/Berlin"}
      and imported["id"] != fp_rec["id"])
legacy = {"name": "Legacy", "locale": "en-US"}  # pre-W4 record, no fingerprint key
imported_legacy = store3.import_profile(legacy)
check("record without a fingerprint key imports as None",
      imported_legacy["fingerprint"] is None)

# ---------------------------------------------------------------------------
# 2. Clone / reset / delete
# ---------------------------------------------------------------------------
clone = store2.clone_profile(rec["id"])
check("clone copies settings, gets new id + new empty dir",
      clone["id"] != rec["id"] and clone["name"] == "Work US (copy)"
      and clone["proxy"] == SYN_PROXY
      and clone["browser_settings"] == rec["browser_settings"]
      and Path(clone["user_data_dir"]).is_dir()
      and not any(Path(clone["user_data_dir"]).iterdir()))
(Path(rec["user_data_dir"]) / "Cookies").write_text("fake-cookie-data")
reset = store2.reset_profile(rec["id"])
check("reset wipes browser data but keeps settings",
      Path(rec["user_data_dir"]).is_dir()
      and not (Path(rec["user_data_dir"]) / "Cookies").exists()
      and store2.get_profile(rec["id"])["proxy"] == SYN_PROXY)
store2.delete_profile(clone["id"])
check("delete removes record + data dir",
      store2.get_profile(clone["id"]) is None
      and not Path(clone["user_data_dir"]).exists())
try:
    store2.delete_profile("no-such-id")
    check("delete of unknown id raises", False, "no error raised")
except ProfileNotFoundError:
    check("delete of unknown id raises", True)

# ---------------------------------------------------------------------------
# 3. Import / export (incl. hostile import: foreign dir + id + dup name)
# ---------------------------------------------------------------------------
exported = store2.export_profile(rec["id"])
export_path = root / "exported.json"
store2.export_to_file(rec["id"], export_path)
check("export writes a JSON file round-tripping the record",
      json.loads(export_path.read_text())["name"] == "Work US")

store_b, root_b = make_store()
hostile = dict(exported)
hostile["id"] = "attacker-chosen-id"
hostile["user_data_dir"] = "/etc/evil-profile"
imported = store_b.import_profile(hostile)
check("import discards foreign id + user_data_dir (remapped under root)",
      imported["id"] != "attacker-chosen-id"
      and str(Path(imported["user_data_dir"]).parent) == str(root_b / "profiles")
      and Path(imported["user_data_dir"]).is_dir())
check("import uniquifies a clashing name",
      store_b.import_profile(exported)["name"] == "Work US (2)")
reimported = store_b.import_from_file(export_path)
check("import_from_file round-trips an exported file",
      reimported["name"] == "Work US (3)" and reimported["proxy"] == SYN_PROXY)
try:
    store_b.import_profile({"name": "x", "proxy": {"server": "bogus"}})
    check("import rejects malformed proxy", False, "no error raised")
except ProfileValidationError:
    check("import rejects malformed proxy", True)
try:
    store_b.import_from_file(root_b / "does-not-exist.json")
    check("import of missing file raises", False, "no error raised")
except ProfileValidationError:
    check("import of missing file raises", True)

# ---------------------------------------------------------------------------
# 4. Search / filter / status
# ---------------------------------------------------------------------------
store_b.create_profile("Berlin DE", proxy=SYN_PROXY_NO_AUTH,
                       locale="de-DE", timezone="Europe/Berlin")
store_b.create_profile("No Proxy", locale="fr-FR")
check("search finds by name", len(store_b.search_profiles("berlin")) == 1)
check("search finds by timezone", len(store_b.search_profiles("europe/berlin")) == 1)
check("search finds by masked proxy host (no credentials needed)",
      len(store_b.search_profiles("198.51.100.20")) == 1)
check("search is case-insensitive, empty query lists all",
      len(store_b.search_profiles("WORK")) >= 1
      and len(store_b.search_profiles("")) == len(store_b.list_profiles()))
check("filter has_proxy splits correctly",
      len(store_b.filter_profiles(has_proxy=True)) == 4
      and len(store_b.filter_profiles(has_proxy=False)) == 1)
status = store_b.profile_status(reimported["id"])
check("status reports idle + dir exists + masked proxy (no password)",
      status["in_use"] is False and status["data_dir_exists"] is True
      and status["proxy"] == "http://203.0.113.10:8080"
      and "synthetic-pass" not in json.dumps(status))
try:
    store_b.profile_status("no-such-id")
    check("status of unknown id raises", False, "no error raised")
except ProfileNotFoundError:
    check("status of unknown id raises", True)

# ---------------------------------------------------------------------------
# 5. In-use registry: refusal, release, stale-lock reclaim, live-lock hold
# ---------------------------------------------------------------------------
registry = ActiveProfileRegistry(profiles_root=root_b / "profiles")
pid_rec = store_b.get_profile(reimported["id"])
pdir = Path(pid_rec["user_data_dir"])
ok, _why = registry.acquire(pid_rec["id"], pdir, owner="browser")
check("registry acquire succeeds first time", ok)
ok2, why2 = registry.acquire(pid_rec["id"], pdir, owner="browser")
check("registry acquire refuses while in use (never silently shares)",
      ok2 is False and "already in use" in why2, why2)
check("registry is_in_use True while held", registry.is_in_use(pid_rec["id"], pdir))
check("filter in_use sees the held profile",
      any(r["id"] == pid_rec["id"]
          for r in store_b.filter_profiles(status="in_use", registry=registry)))
check("status in_use sees the held profile",
      store_b.profile_status(pid_rec["id"], registry=registry)["in_use"] is True)
try:
    store_b.delete_profile(pid_rec["id"], registry=registry)
    check("delete while in use refused", False, "no error raised")
except ProfileInUseError:
    check("delete while in use refused", True)
try:
    store_b.reset_profile(pid_rec["id"], registry=registry)
    check("reset while in use refused", False, "no error raised")
except ProfileInUseError:
    check("reset while in use refused", True)
registry.release(pid_rec["id"], pdir)
check("registry release frees the profile",
      registry.is_in_use(pid_rec["id"], pdir) is False)
ok3, _ = registry.acquire(pid_rec["id"], pdir, owner="browser")
check("registry acquire succeeds after release", ok3)
registry.release(pid_rec["id"], pdir)

# Stale lock file (dead pid) is reclaimed; live lock file (own pid) holds.
stale_dir = root_b / "profiles" / "stale-test"
stale_dir.mkdir(parents=True, exist_ok=True)
(stale_dir / ".active.lock").write_text(json.dumps(
    {"profile_id": "stale-id", "owner": "browser", "pid": 999999,
     "started_at": "2000-01-01T00:00:00+00:00"}))
registry2 = ActiveProfileRegistry(profiles_root=root_b / "profiles")
ok_stale, _ = registry2.acquire("stale-id", stale_dir, owner="browser")
check("stale lock file (dead pid) is reclaimed", ok_stale)
registry2.release("stale-id", stale_dir)
(stale_dir / ".active.lock").write_text(json.dumps(
    {"profile_id": "live-id", "owner": "browser", "pid": os.getpid(),
     "started_at": "2000-01-01T00:00:00+00:00"}))
registry3 = ActiveProfileRegistry(profiles_root=root_b / "profiles")
ok_live, why_live = registry3.acquire("live-id", stale_dir, owner="browser")
check("live lock file (own pid) is honoured across registry instances",
      ok_live is False and "already in use" in why_live, why_live)
# A foreign marker is never deleted by release() for another profile.
registry3.release("someone-else", stale_dir)
check("release never removes another holder's lock file",
      (stale_dir / ".active.lock").exists())

# ---------------------------------------------------------------------------
# 5b. Windows-safe liveness (master-repair BUG-2): _pid_alive must never
#     call os.kill — on Windows CPython implements os.kill(pid, 0) with
#     OpenProcess + TerminateProcess, so a liveness check on a LIVE pid
#     would TERMINATE that process (the B1 bug already fixed in
#     app_runtime._process_is_running). Liveness must delegate to
#     app_runtime._process_is_running instead.
#
#     Method: AST checks on the REAL profile_manager.py source plus the
#     REAL _pid_alive extracted with ast and executed against a fake
#     _process_is_running — app code is never imported in this section.
# ---------------------------------------------------------------------------
_PM_SRC = (REPO_ROOT / "profile_manager.py").read_text(encoding="utf-8")
_PM_TREE = ast.parse(_PM_SRC)


def _os_kill_call_lines(tree):
    """Line numbers of real os.kill(...) calls (AST: comments and
    docstrings may mention os.kill freely — only calls count)."""
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "kill" \
                and isinstance(node.func.value, ast.Name) \
                and node.func.value.id == "os":
            hits.append(node.lineno)
    return hits


check("profile_manager.py contains no os.kill( call (Windows B1 bug class)",
      _os_kill_call_lines(_PM_TREE) == [], str(_os_kill_call_lines(_PM_TREE)))
check("profile_manager.py contains no os.kill( even as text",
      "os.kill(" not in _PM_SRC)
check("_pid_alive delegates liveness to app_runtime._process_is_running",
      "_process_is_running(pid_num)" in _PM_SRC
      and "from app_runtime import _process_is_running" in _PM_SRC)


def _extract_staticmethod(source, class_name, method_name):
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == method_name:
                    return ast.get_source_segment(source, item)
    raise AssertionError(f"{class_name}.{method_name} not found")


_pid_alive_src = _extract_staticmethod(
    _PM_SRC, "ActiveProfileRegistry", "_pid_alive")
_pid_alive_calls = []


def _fake_process_is_running(pid):
    """Fake liveness oracle: only pid 4242 is 'live'."""
    _pid_alive_calls.append(pid)
    return pid == 4242


# get_source_segment drops the @staticmethod decorator (same as section 7),
# so the extracted def execs as a plain function — call it directly.
_pid_alive_ns = {
    "_process_is_running": _fake_process_is_running,
    "os": os,
    # The extracted def carries the `pid: Any` annotation.
    "Any": __import__("typing").Any,
}
exec(compile(_pid_alive_src, "<pid-alive>", "exec"), _pid_alive_ns)
_pid_alive = _pid_alive_ns["_pid_alive"]

check("_pid_alive (real code, fake oracle) returns False for a non-numeric pid",
      _pid_alive("not-a-pid") is False and _pid_alive(None) is False)
check("_pid_alive (real code, fake oracle) returns False for pid <= 0",
      _pid_alive(0) is False and _pid_alive(-7) is False)
check("_pid_alive (real code, fake oracle) returns True for a live pid",
      _pid_alive(4242) is True)
check("_pid_alive (real code, fake oracle) returns False for a dead pid",
      _pid_alive(999999) is False)
check("_pid_alive delegates every numeric pid to _process_is_running",
      4242 in _pid_alive_calls and 999999 in _pid_alive_calls
      and 0 in _pid_alive_calls and -7 in _pid_alive_calls)

# ---------------------------------------------------------------------------
# 6. Proxy conversion + corrupt-store quarantine
# ---------------------------------------------------------------------------
check("proxy conversion strips detected_scheme, keeps auth",
      profile_proxy_to_playwright(SYN_PROXY)
      == {"server": "http://203.0.113.10:8080",
          "username": "synthetic-user", "password": "synthetic-pass"})
check("proxy conversion passes a no-auth entry through",
      profile_proxy_to_playwright(SYN_PROXY_NO_AUTH)
      == {"server": "socks5://198.51.100.20:1080"})
check("proxy conversion returns None for None", profile_proxy_to_playwright(None) is None)
try:
    profile_proxy_to_playwright({"server": "203.0.113.10:8080", "detected_scheme": "unknown"})
    check("scheme-less profile proxy converts through (scheme resolved at launch)", True)
except ProfileValidationError as exc:
    check("scheme-less profile proxy converts through (scheme resolved at launch)", False, str(exc))
check("scheme-less profile proxy converts through, server kept as stored",
      profile_proxy_to_playwright({"server": "203.0.113.10:8080", "detected_scheme": "unknown"})
      == {"server": "203.0.113.10:8080"})

corrupt_dir = Path(tempfile.mkdtemp(prefix="hxb-profiles-corrupt-"))
(corrupt_dir / "browser_profiles.json").write_text("{not json!!!")
corrupt_store = ProfileStore(data_dir=corrupt_dir)
check("corrupt store starts empty instead of crashing",
      corrupt_store.list_profiles() == [])
check("corrupt store file is quarantined, not deleted",
      len(list(corrupt_dir.glob("browser_profiles.json.corrupt-*"))) == 1)

# ---------------------------------------------------------------------------
# 7. BrowserManager profile methods — real extracted code, fake deps
# ---------------------------------------------------------------------------
def extract_class_methods(source, class_name, method_names):
    """Return {name: source} for methods of one class (AST, parse-only)."""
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
        raise AssertionError(f"methods not found in {class_name}: {missing}")
    return found


class _FakeLog:
    def __init__(self):
        self.lines = []

    def log(self, message, level="INFO"):
        self.lines.append((level, message))


class _FakeContext:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


_METHODS = extract_class_methods(
    MAIN_SRC, "BrowserManager",
    ["remove_context", "_release_profile_for_context",
     "_resolve_profile_record", "_profile_proxy_config",
     "start_profile", "stop_profile"],
)
_NS = {
    "Optional": __import__("typing").Optional,
    "Dict": __import__("typing").Dict,
    "Any": __import__("typing").Any,
    "BrowserContext": type("BrowserContext", (), {}),
    "Path": Path,
    "profile_proxy_to_playwright": profile_proxy_to_playwright,
    "ProfileValidationError": ProfileValidationError,
}
for _src in _METHODS.values():
    exec(compile(_src, "<browsermanager-profile-methods>", "exec"), _NS)


class _FakeProcessManager:
    """W1 stub (M9): the real remove_context calls
    self.process_manager.unregister(context) — without this the
    stop_profile / remove_context checks crash with AttributeError
    on the rebased tree."""

    def __init__(self):
        self.unregistered = []

    def unregister(self, context):
        self.unregistered.append(context)


class _FakeBrowserManager:
    """Minimal BrowserManager shell: only the extracted profile methods."""

    def __init__(self, store, registry):
        self.log_manager = _FakeLog()
        self.profile_store = store
        self._profile_registry = registry
        self._profile_contexts = {}
        self.active_contexts = []
        self._last_context_error = None
        self.process_manager = _FakeProcessManager()

    remove_context = _NS["remove_context"]
    _release_profile_for_context = _NS["_release_profile_for_context"]
    _resolve_profile_record = _NS["_resolve_profile_record"]
    # get_source_segment drops the @staticmethod decorator, so re-apply
    # it here — otherwise the fake instance would pass self as arg 1.
    _profile_proxy_config = staticmethod(_NS["_profile_proxy_config"])
    start_profile = _NS["start_profile"]
    stop_profile = _NS["stop_profile"]

    async def create_context(self, **kwargs):
        """Fake launch: records the call, pretends to take the lock."""
        self.last_create_kwargs = kwargs
        record = kwargs.get("profile")
        if record is not None:
            ok, why = self._profile_registry.acquire(
                record["id"], Path(record["user_data_dir"]), owner="browser")
            assert ok, f"fake launch lock failed: {why}"
            self._profile_contexts[record["id"]] = _FakeContext()
            self._profile_contexts[record["id"]]._profile_id = record["id"]
            self._profile_contexts[record["id"]]._persistent_profile_dir = Path(
                record["user_data_dir"])
        return self._profile_contexts.get(record["id"]) if record else _FakeContext()


fstore, froot = make_store()
frecord = fstore.create_profile("Launch Test", proxy=SYN_PROXY)
fregistry = ActiveProfileRegistry(profiles_root=froot / "profiles")
fbm = _FakeBrowserManager(fstore, fregistry)

check("resolve returns the stored record for a valid profile dict",
      fbm._resolve_profile_record({"id": frecord["id"]})["name"] == "Launch Test")
check("resolve refuses an unknown id",
      fbm._resolve_profile_record({"id": "no-such-id"}) is None)
check("resolve refuses a record without an id",
      fbm._resolve_profile_record({"name": "x"}) is None)
check("profile proxy config converts the stored entry",
      fbm._profile_proxy_config(frecord)
      == {"server": "http://203.0.113.10:8080",
          "username": "synthetic-user", "password": "synthetic-pass"})
check("profile proxy config is None for a proxy-less profile",
      fbm._profile_proxy_config({"proxy": None}) is None)


async def _run_browser_manager_checks():
    ctx = await fbm.start_profile(frecord["id"])
    check("start_profile launches via create_context(profile=record)",
          ctx is not None
          and fbm.last_create_kwargs.get("profile", {}).get("id") == frecord["id"])
    check("start_profile holds the in-use lock",
          fregistry.is_in_use(frecord["id"], Path(frecord["user_data_dir"])))
    second = _FakeBrowserManager(fstore, fregistry)
    ok_lock, why_lock = second._profile_registry.acquire(
        frecord["id"], Path(frecord["user_data_dir"]), owner="browser")
    check("second start while running is refused by the lock",
          ok_lock is False, why_lock)
    stopped = await fbm.stop_profile(frecord["id"])
    check("stop_profile closes the context and returns True", stopped is True)
    check("stop_profile releases the in-use lock",
          fregistry.is_in_use(frecord["id"], Path(frecord["user_data_dir"])) is False)
    check("stop_profile on an idle profile returns False",
          await fbm.stop_profile(frecord["id"]) is False)
    # remove_context() is the slot-shutdown hook: closing a context
    # outside stop_profile must free the lock too.
    ctx2 = await fbm.start_profile(frecord["id"])
    ctx2._profile_id = frecord["id"]
    ctx2._persistent_profile_dir = Path(frecord["user_data_dir"])
    fbm.active_contexts.append(ctx2)
    fbm.remove_context(ctx2)
    check("remove_context releases the profile lock (slot shutdown path)",
          fregistry.is_in_use(frecord["id"], Path(frecord["user_data_dir"])) is False
          and ctx2 not in fbm.active_contexts)
    check("remove_context unregisters the context from the process manager (W1)",
          ctx2 in fbm.process_manager.unregistered)


asyncio.run(_run_browser_manager_checks())

# ---------------------------------------------------------------------------
# 8. Wiring checks on the real create_context / close / GUI source
# ---------------------------------------------------------------------------
_TREE = ast.parse(MAIN_SRC)


def _find_method(class_name, method_name):
    for node in _TREE.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                        and item.name == method_name:
                    return item
    raise AssertionError(f"{class_name}.{method_name} not found")


_create_src = ast.get_source_segment(MAIN_SRC, _find_method("BrowserManager", "create_context"))
check("create_context accepts an optional profile argument",
      "profile: Optional[Dict[str, Any]] = None" in _create_src)
check("create_context resolves the profile via the store",
      "_resolve_profile_record(profile)" in _create_src)
check("create_context takes the in-use lock at the dir step",
      "_profile_registry.acquire(" in _create_src)
check("create_context uses the profile proxy instead of the queue",
      "_profile_proxy_config(profile_record)" in _create_src)
check("create_context applies the profile UA / locale / timezone / resolution via the M4 fold",
      "profile_record.get('fingerprint')" in _create_src
      and "_folded['locale'] = profile_record['locale'].strip()" in _create_src
      and "_folded['timezone'] = _fold_tz.strip()" in _create_src
      and "_folded['resolution'] = profile_record['resolution']" in _create_src
      and "_folded['user_agent'] = profile_record['user_agent'].strip()" in _create_src)
check("create_context tags a persistent context (never a temp dir)",
      "context._profile_id = profile_record['id']" in _create_src
      and "context._persistent_profile_dir = user_data_dir" in _create_src)
check("create_context failure path releases the lock, never deletes the dir",
      "_profile_registry.release(" in _create_src
      and "shutil.rmtree(persistent" not in _create_src
      and "shutil.rmtree(user_data_dir" not in _create_src)
check("create_context stamps last_used on a successful profile launch",
      "touch_last_used(profile_record['id'])" in _create_src)
check("create_context keeps the temp-profile default (mkdtemp) intact",
      'tempfile.mkdtemp(prefix="profile_"' in _create_src)
check("create_context resolves a scheme-less profile proxy by probing (W6 §2b)",
      "_detect_profile_proxy_scheme(proxy_config)" in _create_src
      and "async def _detect_profile_proxy_scheme" in MAIN_SRC
      and "'://' not in proxy_config.get('server', '')" in _create_src)
check("create_context aborts the profile when no scheme answers",
      "no proxy type answered" in _create_src)
check("scheme-less profile proxy is never refused at save/convert time",
      "profile proxy has no scheme" not in MAIN_SRC
      and "Give the proxy an explicit scheme" not in MAIN_SRC
      and "scheme-less profile proxy is refused" not in MAIN_SRC)

_close_src = ast.get_source_segment(MAIN_SRC, _find_method("BrowserManager", "close"))
check("close() releases profile locks when contexts close",
      "_release_profile_for_context(context)" in _close_src)
_remove_src = ast.get_source_segment(MAIN_SRC, _find_method("BrowserManager", "remove_context"))
check("remove_context() releases profile locks",
      "_release_profile_for_context(context)" in _remove_src)
check("remove_context() keeps the W1 process-manager unregister (M8)",
      "self.process_manager.unregister(context)" in _remove_src)

_GUI = ast.get_source_segment(MAIN_SRC, _find_method("AppGUI", "create_profiles_tab"))
_GUI_SRC = MAIN_SRC[MAIN_SRC.index("def create_profiles_tab"):]
check("GUI profiles tab connects all nine operation buttons",
      all(
          f"self.profile_{name}_btn.clicked.connect(self._profile_{name})" in _GUI_SRC
          for name in ("new", "edit", "clone", "delete", "import",
                       "export", "reset", "start", "stop")
      ))
check("GUI sidebar has the Browser Profiles entry",
      "('👤 Browser Profiles', 7)" in MAIN_SRC)
check("GUI profile session worker exists (lifecycle-claimed preview)",
      "class _ProfileSessionWorker(QObject)" in MAIN_SRC
      and "confirm_started()" in MAIN_SRC)
check("GUI profile edit dialog exists",
      "class ProfileEditDialog(QDialog)" in MAIN_SRC)

print()
if FAILURES:
    print(f"FAILED: {len(FAILURES)} check(s): {', '.join(FAILURES)}")
    sys.exit(1)
print("All profile checks passed.")
