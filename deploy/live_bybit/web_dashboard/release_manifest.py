"""Release identity for the Alpha Fleet Command Center (read-only, no state writes).

Fingerprint = sha256 over (relative path, file sha256) of every dashboard
source/config file, sorted by path. Reproducible from the files alone; no Git
repository is required (the dashboard is intentionally unversioned).
"""
import hashlib
import json
import os
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
MANIFEST = os.path.join(ROOT, "RELEASE.json")

INCLUDE_ROOT = ("backend.py", "panels.py", "frontend.py", "live_account.py",
                "release_manifest.py", "start_dashboard.ps1")
INCLUDE_PAGES = ".py"
EXCLUDE_DIRS = ("__pycache__", ".streamlit")
EXCLUDE_EXT = (".log", ".json", ".csv", ".png", ".ico", ".pyc")


def _sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def source_files():
    """Deterministic, ordered list of (relpath, abspath) included in fingerprint."""
    out = []
    for name in INCLUDE_ROOT:
        p = os.path.join(ROOT, name)
        if os.path.exists(p):
            out.append((name, p))
    pages = os.path.join(ROOT, "pages")
    if os.path.isdir(pages):
        for name in sorted(os.listdir(pages)):
            if (name.endswith(INCLUDE_PAGES)
                    and not name.endswith(EXCLUDE_EXT)
                    and not any(d in name for d in EXCLUDE_DIRS)):
                out.append((os.path.join("pages", name), os.path.join(pages, name)))
    return sorted(out, key=lambda t: t[0].replace("\\", "/"))


def fingerprint():
    parts = []
    for rel, abspath in source_files():
        parts.append(rel + ":" + _sha(abspath))
    joined = "\n".join(parts).encode("utf-8")
    return hashlib.sha256(joined).hexdigest(), parts


def route_inventory():
    """API contract baseline, parsed from backend.py source (no import needed)."""
    import ast
    src = open(os.path.join(ROOT, "backend.py"), encoding="utf-8").read()
    tree = ast.parse(src)
    routes = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                        and dec.func.attr in ("get", "post", "put", "delete", "patch")
                        and dec.args and isinstance(dec.args[0], ast.Constant)):
                    routes.append({"method": dec.func.attr.upper(), "path": dec.args[0].value,
                                   "handler": node.name})
    return sorted(routes, key=lambda r: (r["path"], r["method"]))


def build(release_id, alpha_commit, alpha_branch, test_baseline, limitations, notes=""):
    fp, files = fingerprint()
    routes = route_inventory()
    registry = os.path.join(ROOT, "METRIC_REGISTRY.md")
    return {
        "COMMAND_CENTER_RELEASE_ID": release_id,
        "validation_timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "alpha_system_commit": alpha_commit,
        "alpha_system_branch": alpha_branch,
        "dashboard_source_fingerprint_sha256": fp,
        "dashboard_source_state": "unversioned (not a git repository)",
        "api_contract_baseline": {
            "total_operations": len(routes),
            "get_operations": sum(1 for r in routes if r["method"] == "GET"),
            "post_operations": sum(1 for r in routes if r["method"] == "POST"),
            "routes": routes,
        },
        "metric_registry": {
            "file": "METRIC_REGISTRY.md",
            "exists": os.path.exists(registry),
            "bytes": os.path.getsize(registry) if os.path.exists(registry) else None,
            "sha256": _sha(registry) if os.path.exists(registry) else None,
        },
        "test_baseline": test_baseline,
        "known_limitations": limitations,
        "notes": notes,
        "fingerprint_inputs": files,
    }


def load():
    if not os.path.exists(MANIFEST):
        return None
    try:
        with open(MANIFEST, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def live_identity():
    """Runtime identity: recomputed fingerprint + stored manifest, with drift flag."""
    m = load()
    fp, files = fingerprint()
    out = {
        "status": "OK" if m else "UNKNOWN",
        "reason": None if m else "RELEASE.json manifest not found (identity UNKNOWN, not fabricated)",
        "COMMAND_CENTER_RELEASE_ID": (m or {}).get("COMMAND_CENTER_RELEASE_ID"),
        "manifest_validation_timestamp_utc": (m or {}).get("validation_timestamp_utc"),
        "alpha_system_commit": (m or {}).get("alpha_system_commit"),
        "alpha_system_branch": (m or {}).get("alpha_system_branch"),
        "live_source_fingerprint_sha256": fp,
        "manifest_source_fingerprint_sha256": (m or {}).get("dashboard_source_fingerprint_sha256"),
        "fingerprint_match": bool(m) and fp == m.get("dashboard_source_fingerprint_sha256"),
        "api_contract_baseline": (m or {}).get("api_contract_baseline"),
        "metric_registry": (m or {}).get("metric_registry"),
        "test_baseline": (m or {}).get("test_baseline"),
        "known_limitations": (m or {}).get("known_limitations"),
        "checked_utc": datetime.now(timezone.utc).isoformat(),
    }
    if m and not out["fingerprint_match"]:
        out["status"] = "DRIFT"
        out["reason"] = "live source fingerprint differs from manifest (source edited after release)"
    return out
