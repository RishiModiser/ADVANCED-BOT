"""Mocked functional tests for the Orbita W3 advanced proxy manager.

Phase 2 workstream W3 (per-profile proxy assignment, health
monitoring with the six agreed statuses, bulk import/management,
rotation only when configured). Run with plain Python — no pytest,
no Qt, no Playwright, no network:

    python3 tests/test_proxy_manager_orbita.py

from the repository root. Exit 0 = all checks pass.

Method: the REAL ProxyManager class is extracted from
humanexbot_v5.py with ``ast`` (parse-only — the app is never
imported) and executed in a namespace with the real stdlib modules
it uses (threading, logging, ipaddress, time, urllib.parse.unquote).
Synthetic data only — TEST-NET addresses (203.0.113.x) and fake
credentials; no real proxies, credentials, or browsers.

What is NOT tested here (needs the Windows GUI / live Playwright,
see RESULT.md): the AutomationWorker re-check coroutines
(recheck_proxies / recheck_assigned_proxies), the pre-flight health
recording, the QThread health-check button, and the picker widget
rendering. Their pure inputs (classify_proxy_status,
resolve_profile_proxy, import_proxy_text, health store) ARE tested.
"""

import ast
import ipaddress
import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parent.parent
MAIN_SRC = (REPO_ROOT / "humanexbot_v5.py").read_text(encoding="utf-8")

FAILURES = []


def check(name, condition, detail=""):
    """Record one check; print PASS/FAIL immediately."""
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not condition else ""))
    if not condition:
        FAILURES.append(name)


def extract_class(source, class_name):
    """Return the source text of one top-level class definition."""
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return ast.get_source_segment(source, node)
    raise AssertionError(f"class {class_name} not found")


# --- Load the REAL ProxyManager (parse-only extraction) -------------------
_NAMESPACE = {
    "threading": threading,
    "logging": logging,
    "ipaddress": ipaddress,
    "time": time,
    "unquote": unquote,
    "List": List,
    "Dict": Dict,
    "Any": Any,
    "Optional": Optional,
    "Tuple": Tuple,
}
exec(extract_class(MAIN_SRC, "ProxyManager"), _NAMESPACE)  # noqa: S102 — test-only
ProxyManager = _NAMESPACE["ProxyManager"]

# Synthetic proxies only (TEST-NET-3, RFC 5737 — never routable).
P1 = {"server": "http://203.0.113.10:8080", "username": "user1", "password": "s3cret-one"}
P2 = {"server": "socks5://203.0.113.20:1080"}
P3 = {"server": "203.0.113.30:3128", "detected_scheme": "unknown"}


def fresh_manager():
    """A ProxyManager with proxies enabled and a 3-entry pool."""
    pm = ProxyManager()
    pm.proxy_enabled = True
    pm.proxy_list = [dict(P1), dict(P2), dict(P3)]
    pm.initialize_queue()
    return pm


def profile(proxy):
    return {"name": "profile-a", "proxy": proxy}


# --- 1. Assignment resolution ---------------------------------------------
valid, reason = ProxyManager.validate_proxy_config(dict(P1))
check("validate: valid http entry with auth passes", valid and reason == "")

valid, reason = ProxyManager.validate_proxy_config(dict(P3))
check("validate: scheme-less entry is valid (type detected at Start)",
      valid and reason == "")

valid, reason = ProxyManager.validate_proxy_config({"server": "http://203.0.113.10:8080"})
check("validate: entry without auth passes", valid)

for bad, label in [
    ({"server": ""}, "missing server"),
    ({"server": "http://203.0.113.10:0"}, "port 0"),
    ({"server": "http://203.0.113.10:70000"}, "port 70000"),
    ({"server": "http://203.0.113.10:notaport"}, "non-numeric port"),
    ({"server": "http://999.1.1.1:8080"}, "invalid IPv4 host"),
    ({"server": "ftp://203.0.113.10:8080"}, "unsupported scheme"),
    ({"server": "http://203.0.113.10:8080", "username": "u"}, "username without password"),
    ({"server": "http://203.0.113.10:8080", "password": "p"}, "password without username"),
    ({"server": "http://203.0.113.10:8080", "username": "u", "password": ""}, "empty password"),
    ({"username": "u", "password": "p"}, "no server key"),
    ("not-a-dict", "proxy not a dict"),
]:
    valid, reason = ProxyManager.validate_proxy_config(bad)
    check(f"validate: rejects {label}", not valid and bool(reason), reason)

resolved, error = ProxyManager.resolve_profile_proxy(None)
check("resolve: None profile -> (None, None)", resolved is None and error is None)
resolved, error = ProxyManager.resolve_profile_proxy({})
check("resolve: profile without proxy -> (None, None)", resolved is None and error is None)
resolved, error = ProxyManager.resolve_profile_proxy({"name": "x", "proxy": None})
check("resolve: proxy None -> (None, None)", resolved is None and error is None)
resolved, error = ProxyManager.resolve_profile_proxy("not-a-dict")
check("resolve: non-dict profile -> error", resolved is None and error is not None)
resolved, error = ProxyManager.resolve_profile_proxy(profile({"server": "http://999.1.1.1:8080"}))
check("resolve: invalid assignment -> (None, reason)",
      resolved is None and error is not None and "host" in error, str(error))

original = dict(P1)
resolved, error = ProxyManager.resolve_profile_proxy(profile(original))
check("resolve: valid assignment returns the entry",
      error is None and resolved == P1 and resolved is not original)
resolved["server"] = "http://203.0.113.99:9999"
check("resolve: returned entry is a copy (profile dict untouched)",
      original == P1)

# --- 2. Status classification: exactly the six agreed states -------------
check("statuses: exactly the six agreed states",
      ProxyManager.PROXY_HEALTH_STATUSES == (
          "Connected", "Authentication Failed", "Invalid Proxy",
          "Connection Timeout", "Unreachable", "Unknown"))
cases = [
    (True, "", "Connected"),
    (True, "anything", "Connected"),
    (False, "407 Proxy Authentication Required", "Authentication Failed"),
    (False, "proxy authentication failed", "Authentication Failed"),
    (False, "HTTP 401 Unauthorized", "Authentication Failed"),
    (False, "unsupported proxy scheme", "Invalid Proxy"),
    (False, "malformed proxy (expected host:port)", "Invalid Proxy"),
    (False, "non-numeric proxy port", "Invalid Proxy"),
    (False, "connection timed out", "Connection Timeout"),
    (False, "ETIMEDOUT after 15s", "Connection Timeout"),
    (False, "TimeoutError: timed out", "Connection Timeout"),
    (False, "connection refused", "Unreachable"),
    (False, "ECONNREFUSED", "Unreachable"),
    (False, "connection reset by peer", "Unreachable"),
    (False, "getaddrinfo ENOTFOUND proxy.example", "Unreachable"),
    (False, "TLS handshake failed", "Unreachable"),
    (False, "SOCKS handshake failed", "Unreachable"),
    (False, "ERR_PROXY_CONNECTION_FAILED", "Unreachable"),
    (False, "", "Unknown"),
    (False, "some unrecognised failure", "Unknown"),
    (False, "connection closed while reading from the driver", "Unknown"),
]
for ok, detail, expected in cases:
    got = ProxyManager.classify_proxy_status(ok, detail)
    check(f"classify: {ok}/{detail!r} -> {expected}", got == expected, got)

# --- 3. Assignment fetch: pinned proxy, fetch budget, no silent fallback --
pm = fresh_manager()
pm.set_proxy_mode("sticky")
got = pm.get_proxy_config(profile=profile(dict(P1)))
check("fetch: assigned proxy returned (sticky)", got is not None and got.get("server") == P1["server"])
check("fetch: remaining is 1 before, 0 after (sticky)",
      pm.get_remaining_proxies(profile=profile(dict(P1))) == 0)
got2 = pm.get_proxy_config(profile=profile(dict(P1)))
check("fetch: sticky serves the assignment once only", got2 is None)

pm = fresh_manager()
pm.set_proxy_mode("rotating")
pm.set_proxy_loop_count(2)
fetched = [pm.get_proxy_config(profile=profile(dict(P2))) for _ in range(3)]
check("fetch: rotating serves the assignment loop_count times",
      fetched[0] is not None and fetched[1] is not None and fetched[2] is None)
check("fetch: rotating assignment returns the SAME proxy every time",
      fetched[0] == fetched[1] == P2)
check("fetch: rotating assignment remaining counts down 2 -> 0",
      pm.get_remaining_proxies(profile=profile(dict(P2))) == 0)

pm = fresh_manager()
bad_profile = profile({"server": "http://203.0.113.10:0"})
got = pm.get_proxy_config(profile=bad_profile)
check("fetch: invalid assignment returns None (no pool fallback)", got is None)
check("fetch: invalid assignment records the error (never silent)",
      pm.last_profile_proxy_error is not None and "port" in pm.last_profile_proxy_error,
      str(pm.last_profile_proxy_error))
check("fetch: invalid assignment has 0 remaining",
      pm.get_remaining_proxies(profile=bad_profile) == 0)
check("fetch: pool still intact after a rejected assignment",
      pm.get_proxy_config() is not None)

pm = fresh_manager()
got = pm.get_proxy_config(profile={"name": "no-proxy-profile", "proxy": None})
check("fetch: profile with proxy None falls back to the pool",
      got is not None and got.get("server") == P1["server"])

pm = fresh_manager()
pm.proxy_enabled = False
got = pm.get_proxy_config(profile=profile(dict(P1)))
check("fetch: proxies disabled -> None even with an assignment", got is None)

# --- 4. Failed assignment + fresh-run reset --------------------------------
pm = fresh_manager()
pm.set_proxy_mode("rotating")
pm.set_proxy_loop_count(3)
first = pm.get_proxy_config(profile=profile(dict(P1)))
pm.mark_proxy_failed(first)
check("failed: marked assigned proxy is not handed out again",
      pm.get_proxy_config(profile=profile(dict(P1))) is None)
check("failed: assigned failure leaves 0 remaining",
      pm.get_remaining_proxies(profile=profile(dict(P1))) == 0)
pm.initialize_queue()
check("failed: initialize_queue clears the assigned failure",
      pm.get_proxy_config(profile=profile(dict(P1))) is not None)

# --- 5. Pool behaviour unchanged; duplicates stay independent --------------
pm = ProxyManager()
pm.proxy_enabled = True
dup = {"server": "http://203.0.113.10:8080", "username": "u", "password": "p"}
pm.proxy_list = [dict(dup), dict(dup), dict(P2)]
pm.initialize_queue()
pm.set_proxy_mode("sticky")
pm.mark_proxy_failed(pm.proxy_list[0])
fetched = pm.get_proxy_config()
check("pool: failing one duplicate does NOT fail its twin",
      fetched is not None and fetched == dup,
      f"got {fetched!r}")
fetched2 = pm.get_proxy_config()
check("pool: sticky still walks each entry once",
      fetched2 is not None and fetched2 == P2)

pm = fresh_manager()
pm.set_proxy_mode("sticky")
order = [pm.get_proxy_config() for _ in range(4)]
check("pool: sticky serves each entry once, no wrap",
      order[:3] == [P1, P2, P3] and order[3] is None, f"{order!r}")
pm = fresh_manager()
pm.set_proxy_mode("rotating")
pm.set_proxy_loop_count(2)
order = [pm.get_proxy_config() for _ in range(7)]
check("pool: rotating loop_count=2 serves each entry twice",
      order[:6] == [P1, P2, P3, P1, P2, P3] and order[6] is None, f"{order!r}")

# --- 6. Health store --------------------------------------------------------
pm = fresh_manager()
health = pm.get_proxy_health(dict(P1))
check("health: never-checked proxy is Unknown",
      health.get("status") == "Unknown")
pm.record_proxy_health(dict(P1), "Connected")
health = pm.get_proxy_health(dict(P1))
check("health: recorded status is returned",
      health.get("status") == "Connected" and health.get("checked_at", 0) > 0)
pm.record_proxy_health(dict(P1), "Not a real status")
check("health: unknown status string is stored as Unknown",
      pm.get_proxy_health(dict(P1)).get("status") == "Unknown")
pm.record_proxy_health(dict(P2), "Authentication Failed", "proxy authentication failed — check username/password")
health = pm.get_proxy_health(dict(P2))
check("health: reason is stored alongside the status",
      health.get("reason", "").startswith("proxy authentication failed"))
masked = pm.mask_proxy_for_logging(dict(P1))
check("health: masked label never contains the password",
      "s3cret-one" not in masked and "user1" not in masked, masked)
check("health: per-credential identities are distinct",
      pm.get_proxy_health({"server": P1["server"], "username": "user1", "password": "other"}).get("status") == "Unknown")

# --- 7. Bulk import ----------------------------------------------------------
pm = fresh_manager()
existing = "203.0.113.10:8080\n203.0.113.20:1080"
new_text = "\n# a comment\n\n203.0.113.30:3128\nnot a proxy line\n203.0.113.10:8080\n"
merged, stats = pm.import_proxy_text(existing, new_text)
check("import: blanks/comments skipped, lines appended",
      merged.splitlines() == [
          "203.0.113.10:8080", "203.0.113.20:1080",
          "203.0.113.30:3128", "not a proxy line", "203.0.113.10:8080"],
      merged)
check("import: stats agree with the merged text (total/valid/invalid)",
      stats["total"] == 5 and stats["valid"] == 4 and len(stats["invalid"]) == 1,
      f"{stats!r}")
check("import: duplicates are KEPT, counted as duplicates",
      stats["duplicates"] == 1 and stats["unique"] == 3, f"{stats!r}")
check("import: invalid entry names the line, never the raw line",
      stats["invalid"][0][0] == 4 and "not a proxy" not in stats["invalid"][0][1],
      f"{stats['invalid']!r}")
merged2, stats2 = pm.import_proxy_text(existing, "")
check("import: empty import leaves the text unchanged",
      merged2 == existing and stats2["total"] == 2)
merged3, stats3 = pm.import_proxy_text("", "203.0.113.10:8080")
check("import: empty existing text needs no leading blank line",
      merged3 == "203.0.113.10:8080" and stats3["valid"] == 1)

# --- 8. Analyzer counts still agree (#189 behaviour) ------------------------
pm = fresh_manager()
stats = pm.analyze_proxy_text(
    "203.0.113.10:8080\n203.0.113.10:8080\n203.0.113.20:1080\nbad line\n")
check("analyze: total/valid/unique/duplicates/invalid unchanged",
      stats["total"] == 4 and stats["valid"] == 3 and stats["unique"] == 2
      and stats["duplicates"] == 1 and len(stats["invalid"]) == 1,
      f"{stats!r}")

print()
if FAILURES:
    print(f"FAILED: {len(FAILURES)} check(s): {', '.join(FAILURES)}")
    sys.exit(1)
print("All Orbita W3 proxy-manager checks passed.")
