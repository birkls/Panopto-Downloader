#!/usr/bin/env python3
"""
Quick diagnostic — dumps all Canvas module items so we can see
exactly what fields the API returns for your Panopto video links.

Token and Course ID are loaded automatically from config.json
(written by the main GUI). You can also override them below.

Run:  python debug_canvas.py
"""
import json
import requests
from pathlib import Path

# ── Load from config.json (created by the main GUI) ──────────────
_cfg = {}
_cfg_file = Path(__file__).parent / "config.json"
if _cfg_file.exists():
    try:
        _cfg = json.loads(_cfg_file.read_text(encoding="utf-8"))
    except Exception:
        pass

CANVAS_API_TOKEN = _cfg.get("canvas_api_token") or ""   # override here if needed
COURSE_ID        = _cfg.get("course_id")        or ""   # override here if needed

if not CANVAS_API_TOKEN:
    print("ERROR: No API token found. Run the main GUI first, or paste your token above.")
    exit(1)

print(f"Using token: {CANVAS_API_TOKEN[:12]}…   Course: {COURSE_ID}")

CANVAS_BASE = "https://cbscanvas.instructure.com"
HEADERS = {"Authorization": f"Bearer {CANVAS_API_TOKEN}"}

def get(path, params=None):
    p = dict(params or {})
    p.setdefault("per_page", 100)
    r = requests.get(f"{CANVAS_BASE}{path}", headers=HEADERS, params=p)
    r.raise_for_status()
    return r.json()

print(f"\n=== Modules in course {COURSE_ID} ===\n")

modules = get(f"/api/v1/courses/{COURSE_ID}/modules", {"include[]": "items"})

for mod in modules:
    print(f"\n{'─'*60}")
    print(f"MODULE: {mod['name']}")
    print(f"{'─'*60}")
    for item in mod.get("items", []):
        print(f"\n  Item: {item.get('title')!r}")
        print(f"  Type: {item.get('type')}")
        print(f"  ID:   {item.get('id')}")
        # Print every non-null field
        for k, v in item.items():
            if v and k not in ("title", "type", "id"):
                val = str(v)[:120]
                print(f"  {k}: {val}")

        # Also fetch the full item detail
        mod_id = mod["id"]
        item_id = item["id"]
        try:
            detail = get(f"/api/v1/courses/{COURSE_ID}/modules/{mod_id}/items/{item_id}")
            print(f"\n  --- Full item detail ---")
            for k, v in detail.items():
                if v and k not in ("title", "type", "id"):
                    val = str(v)[:200]
                    print(f"  {k}: {val}")
        except Exception as e:
            print(f"  [detail fetch failed: {e}]")
