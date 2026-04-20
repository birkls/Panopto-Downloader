#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LTI auth diagnostic — run this to see exactly what happens
at each step of the Canvas -> Panopto authentication chain.

Token and Course ID are loaded automatically from config.json
(written by the main GUI). You can also override them below.
"""
import re
import json
import html as html_module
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
CANVAS_BASE      = "https://cbscanvas.instructure.com"
PANOPTO_BASE     = "https://cbs.cloud.panopto.eu"

if not CANVAS_API_TOKEN:
    print("ERROR: No API token found. Run the main GUI first, or paste your token above.")
    exit(1)

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/124.0.0.0 Safari/537.36")

CANVAS_HEADERS = {"Authorization": f"Bearer {CANVAS_API_TOKEN}"}
print(f"Using token: {CANVAS_API_TOKEN[:12]}…   Course: {COURSE_ID}")

# ── Pick ONE video to test with ────────────────────────────
# This is a known video ID from the Canvas module scan.
# We'll try to get the DeliveryInfo for it via LTI.
TEST_VIDEO_ID = "5194533e-1be0-4932-9b9a-ace10170be66"  # akademisk argumentation

# ── Step 1: Find the Canvas module item for this video ─────
print("\n=== Step 1: Find Canvas module item ===")
r = requests.get(
    f"{CANVAS_BASE}/api/v1/courses/{COURSE_ID}/modules",
    headers=CANVAS_HEADERS,
    params={"include[]": "items", "per_page": 50}
)
modules = r.json()

target_item = None
target_launch_url = None

for mod in modules:
    for item in mod.get("items", []):
        ext_url = item.get("external_url", "")
        if TEST_VIDEO_ID in ext_url:
            target_item = item
            print(f"Found item: {item.get('title')}")
            print(f"  Module: {mod.get('name')}")
            print(f"  Item ID: {item.get('id')}")
            print(f"  external_url: {ext_url}")

            # Get the full item detail to find the sessionless_launch URL
            detail_r = requests.get(
                f"{CANVAS_BASE}/api/v1/courses/{COURSE_ID}/modules/{mod['id']}/items/{item['id']}",
                headers=CANVAS_HEADERS
            )
            detail = detail_r.json()
            target_launch_url = detail.get("url", "")
            print(f"  launch_url (url field): {target_launch_url}")
            break
    if target_item:
        break

if not target_item:
    print(f"Item with video ID {TEST_VIDEO_ID} not found in modules.")
    exit(1)

# ── Step 2: Call sessionless_launch API ───────────────────
print("\n=== Step 2: Canvas sessionless_launch API ===")
r = requests.get(target_launch_url, headers=CANVAS_HEADERS)
print(f"Status: {r.status_code}")
launch_data = r.json()
print(f"Response keys: {list(launch_data.keys())}")
launch_url = launch_data.get("url", "")
print(f"Launch URL: {launch_url[:200]}")

# ── Step 3: GET the Canvas launch page ────────────────────
print("\n=== Step 3: GET Canvas LTI launch page ===")
session = requests.Session()
session.headers.update({"User-Agent": USER_AGENT})

r = session.get(launch_url, timeout=20, allow_redirects=True)
print(f"Status: {r.status_code}")
print(f"Final URL: {r.url}")
print(f"Content-Type: {r.headers.get('Content-Type', '?')}")
print(f"Response length: {len(r.text)} chars")
print(f"Cookies set so far: {dict(session.cookies)}")

# Look for a form
form_m = re.search(r'<form[^>]+action=["\']([^"\']+)["\']', r.text, re.IGNORECASE)
if form_m:
    action = html_module.unescape(form_m.group(1))
    print(f"\nForm found! Action: {action}")

    # Collect input fields
    form_data = {}
    for im in re.finditer(r'<input([^>]+)>', r.text, re.IGNORECASE):
        attrs = im.group(1)
        name_m  = re.search(r'name=["\']([^"\']*)["\']',  attrs, re.IGNORECASE)
        value_m = re.search(r'value=["\']([^"\']*)["\']', attrs, re.IGNORECASE)
        if name_m:
            form_data[name_m.group(1)] = value_m.group(1) if value_m else ""

    print(f"Form fields ({len(form_data)}): {list(form_data.keys())}")

    # Show interesting fields
    for k in ("oauth_consumer_key", "roles", "user_id", "lis_person_contact_email_primary",
              "custom_context_delivery", "context_id", "oauth_signature"):
        if k in form_data:
            v = form_data[k]
            if k == "oauth_signature":
                v = v[:20] + "..."
            print(f"  {k} = {v}")

    # ── Step 4: POST the LTI form to Panopto ──────────────
    print(f"\n=== Step 4: POST LTI form to Panopto ===")
    r2 = session.post(action, data=form_data, timeout=20, allow_redirects=True)
    print(f"Status: {r2.status_code}")
    print(f"Final URL: {r2.url}")
    print(f"Content-Type: {r2.headers.get('Content-Type', '?')}")

    panopto_cookies = {c.name: c.value for c in session.cookies if "panopto" in c.domain.lower()}
    all_cookies = {c.name: c.value[:20] + "..." if len(c.value) > 20 else c.value
                   for c in session.cookies}
    print(f"All cookies after LTI POST: {list(all_cookies.keys())}")
    print(f"Panopto-domain cookies: {list(panopto_cookies.keys())}")

    if r2.status_code != 200:
        print(f"Response body snippet: {r2.text[:500]}")

    # ── Step 5: Call DeliveryInfo.aspx ────────────────────
    print(f"\n=== Step 5: DeliveryInfo.aspx for {TEST_VIDEO_ID} ===")
    delivery_r = session.post(
        f"{PANOPTO_BASE}/Panopto/Pages/Viewer/DeliveryInfo.aspx",
        data=f"deliveryId={TEST_VIDEO_ID}&isEmbed=true&responseType=json",
        headers={
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Origin": PANOPTO_BASE,
            "Referer": f"{PANOPTO_BASE}/Panopto/Pages/Viewer.aspx?id={TEST_VIDEO_ID}",
        }
    )
    print(f"Status: {delivery_r.status_code}")
    try:
        data = delivery_r.json()
        print(f"Response keys: {list(data.keys())}")
        if data.get("ErrorCode"):
            print(f"ErrorCode: {data['ErrorCode']}")
            print(f"ErrorMessage: {data.get('ErrorMessage', '?')}")
        else:
            delivery = data.get("Delivery", {})
            podcast = delivery.get("PodcastStreams", [])
            streams = delivery.get("Streams", [])
            print(f"SUCCESS! PodcastStreams: {len(podcast)}, Streams: {len(streams)}")
            if podcast:
                print(f"Stream URL: {podcast[0].get('StreamUrl', '')[:100]}")
    except Exception as e:
        print(f"Could not parse JSON: {e}")
        print(f"Raw response: {delivery_r.text[:500]}")

else:
    print("\nNo <form> found in the Canvas response!")
    print("First 1000 chars of response:")
    print(r.text[:1000])
    print("\nLast 500 chars:")
    print(r.text[-500:])
