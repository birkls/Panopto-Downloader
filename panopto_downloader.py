#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CBS Panopto Course Downloader  —  GUI
Finds all Panopto videos in a Canvas course, downloads audio as MP3,
and optionally transcribes with local Whisper.

SETUP (one time)
  1. pip install requests openai-whisper
  2. Install ffmpeg:
       Windows: https://ffmpeg.org/download.html  (add to PATH)
       Mac:     brew install ffmpeg
  3. For GPU transcription (GTX 1080 / any CUDA card):
       pip install torch --index-url https://download.pytorch.org/whl/cu118
  4. Run:  python panopto_downloader.py
     Enter your Canvas API token in the Settings panel and click Start.
"""

import re
import sys
import json
import html as html_module
import subprocess
import threading
import queue
import tkinter as tk
from tkinter import ttk, filedialog, scrolledtext
from pathlib import Path
from urllib.parse import unquote, urljoin

try:
    import requests
except ImportError:
    import tkinter.messagebox as mb
    tk.Tk().withdraw()
    mb.showerror("Missing dependency", "requests is not installed.\n\nRun: pip install requests")
    sys.exit(1)


# ─────────────────────────────────────────────────────────────────
#  CONFIG FILE  (saved next to this script)
# ─────────────────────────────────────────────────────────────────

CONFIG_FILE = Path(__file__).parent / "config.json"

_DEFAULTS = {
    "canvas_api_token": "",
    "course_id":        "",
    "output_dir":       str(Path(__file__).parent / "downloads"),
    "transcribe":       True,
    "whisper_model":    "turbo",
    "whisper_language": "auto",
    "whisper_device":   "cpu",
    "debug":            False,
}


def load_config() -> dict:
    cfg = _DEFAULTS.copy()
    if CONFIG_FILE.exists():
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass
    return cfg


def save_config(cfg: dict):
    try:
        CONFIG_FILE.write_text(
            json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    except Exception as e:
        print(f"Warning: could not save config: {e}")


# ─────────────────────────────────────────────────────────────────
#  RUNTIME GLOBALS  (overwritten from GUI before each run)
# ─────────────────────────────────────────────────────────────────

CANVAS_API_TOKEN = _DEFAULTS["canvas_api_token"]
COURSE_ID        = _DEFAULTS["course_id"]
OUTPUT_DIR       = Path(_DEFAULTS["output_dir"])
TRANSCRIBE       = _DEFAULTS["transcribe"]
WHISPER_MODEL    = _DEFAULTS["whisper_model"]
WHISPER_LANGUAGE = None
WHISPER_DEVICE   = _DEFAULTS["whisper_device"]
DEBUG            = _DEFAULTS["debug"]


# ─────────────────────────────────────────────────────────────────
#  CONSTANTS
# ─────────────────────────────────────────────────────────────────

CANVAS_BASE  = "https://cbscanvas.instructure.com"
PANOPTO_BASE = "https://cbs.cloud.panopto.eu"

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/124.0.0.0 Safari/537.36")

PANOPTO_ID_PATTERN = re.compile(
    r"(?:id|tid|custom_context_delivery)="
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE
)
PANOPTO_FOLDER_PATTERN = re.compile(
    r"folderID=([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE
)


def _canvas_headers():
    return {"Authorization": f"Bearer {CANVAS_API_TOKEN}"}


# ─────────────────────────────────────────────────────────────────
#  CANVAS API HELPERS
# ─────────────────────────────────────────────────────────────────

def canvas_get_all(path, params=None):
    results = []
    url = f"{CANVAS_BASE}{path}"
    p = dict(params or {})
    p.setdefault("per_page", 100)
    while url:
        r = requests.get(url, headers=_canvas_headers(), params=p, timeout=20)
        try:
            r.raise_for_status()
        except requests.HTTPError as e:
            if r.status_code != 404:
                print(f"  Warning: Canvas API {path}: {e}")
            break
        data = r.json()
        if isinstance(data, list):
            results.extend(data)
        else:
            return data
        url = r.links.get("next", {}).get("url")
        p = {}
    return results


def canvas_get_one(path):
    r = requests.get(f"{CANVAS_BASE}{path}", headers=_canvas_headers(), timeout=20)
    try:
        r.raise_for_status()
    except requests.HTTPError:
        return {}
    return r.json()


# ─────────────────────────────────────────────────────────────────
#  CANVAS LTI FLOW
# ─────────────────────────────────────────────────────────────────

def parse_lti_form(html):
    m = re.search(r'<form[^>]+action=["\']([^"\']+)["\']', html, re.IGNORECASE)
    if not m:
        if DEBUG:
            print(f"    [DEBUG] No <form> found ({len(html)} chars)")
            print(f"    [DEBUG] HTML snippet: {html[:500]}")
        return None, None

    action = html_module.unescape(m.group(1))
    form_data = {}
    for im in re.finditer(r'<input([^>]+)>', html, re.IGNORECASE):
        attrs = im.group(1)
        name_m  = re.search(r'name=["\']([^"\']*)["\']',  attrs, re.IGNORECASE)
        value_m = re.search(r'value=["\']([^"\']*)["\']', attrs, re.IGNORECASE)
        if name_m:
            form_data[name_m.group(1)] = (
                html_module.unescape(value_m.group(1)) if value_m else ""
            )

    if DEBUG:
        print(f"    [DEBUG] LTI form action: {action}")
        print(f"    [DEBUG] LTI form fields: {list(form_data.keys())}")
    return action, form_data


def lti_launch(sessionless_launch_api_url):
    """
    Full LTI 1.3 / OIDC flow for CBS Panopto.
    Returns (session, final_url, real_video_id) or (None, None, None).
    """
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    try:
        r = requests.get(sessionless_launch_api_url, headers=_canvas_headers(), timeout=20)
        r.raise_for_status()
        launch_url = r.json().get("url", "")
    except Exception as e:
        if DEBUG:
            print(f"    [DEBUG] sessionless_launch API error: {e}")
        return None, None, None

    if not launch_url:
        return None, None, None

    if DEBUG:
        print(f"    [DEBUG] Canvas launch URL: {launch_url[:120]}")

    try:
        r = session.get(launch_url, timeout=20, allow_redirects=True)
    except Exception as e:
        if DEBUG:
            print(f"    [DEBUG] GET launch URL error: {e}")
        return None, None, None

    for step in range(6):
        if "panopto" in r.url.lower() and (
                "Viewer.aspx" in r.url or "Embed.aspx" in r.url):
            if DEBUG:
                print(f"    [DEBUG] Reached Panopto viewer at step {step}: {r.url[:80]}")
            break

        action, form_data = parse_lti_form(r.text)
        if not action:
            if DEBUG:
                print(f"    [DEBUG] No form at step {step}, URL: {r.url[:80]}")
            break

        action = urljoin(r.url, action)  # resolve relative URLs

        if DEBUG:
            print(f"    [DEBUG] Step {step}: POSTing form to {action[:80]}")

        try:
            r = session.post(action, data=form_data, timeout=20, allow_redirects=True)
        except Exception as e:
            if DEBUG:
                print(f"    [DEBUG] POST error at step {step}: {e}")
            return None, None, None

    panopto_cookies = [c.name for c in session.cookies if "panopto" in c.domain.lower()]
    if DEBUG:
        print(f"    [DEBUG] Final URL: {r.url[:100]}")
        print(f"    [DEBUG] Panopto cookies: {panopto_cookies}")
    if not panopto_cookies and DEBUG:
        print(f"    [DEBUG] No Panopto cookies — LTI auth may have failed")

    real_ids = extract_panopto_ids(r.url)
    real_video_id = real_ids[0] if real_ids else None
    if DEBUG:
        print(f"    [DEBUG] Real video ID: {real_video_id}")

    return session, r.url, real_video_id


# ─────────────────────────────────────────────────────────────────
#  PANOPTO API
# ─────────────────────────────────────────────────────────────────

def get_stream_url(panopto_session, video_id):
    url = f"{PANOPTO_BASE}/Panopto/Pages/Viewer/DeliveryInfo.aspx"
    headers = {
        "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Origin": PANOPTO_BASE,
        "Referer": f"{PANOPTO_BASE}/Panopto/Pages/Viewer.aspx?id={video_id}",
    }
    body = f"deliveryId={video_id}&isEmbed=true&responseType=json"
    try:
        r = panopto_session.post(url, data=body, headers=headers, timeout=30)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        return None, str(e)

    if DEBUG:
        print(f"    [DEBUG] DeliveryInfo keys: {list(data.keys())}")

    error = data.get("ErrorCode")
    if error:
        return None, data.get("ErrorMessage", f"ErrorCode {error}")

    delivery = data.get("Delivery", {})
    for key in ("PodcastStreams", "Streams"):
        streams = delivery.get(key, [])
        if streams:
            return streams[0].get("StreamUrl"), None

    return None, "No streams in DeliveryInfo response"


# ─────────────────────────────────────────────────────────────────
#  PANOPTO FOLDER / SESSION DISCOVERY
# ─────────────────────────────────────────────────────────────────

def panopto_api_get(panopto_session, path, params=None):
    try:
        r = panopto_session.get(
            f"{PANOPTO_BASE}/Panopto/api/v1/{path}",
            params=params or {},
            headers={"Accept": "application/json"},
            timeout=30,
        )
        if r.status_code == 200:
            return r.json()
        if DEBUG:
            print(f"    [DEBUG] Panopto API /{path}: HTTP {r.status_code}")
    except Exception as e:
        if DEBUG:
            print(f"    [DEBUG] Panopto API /{path} error: {e}")
    return None


def discover_from_panopto_folder(panopto_session, folder_id):
    found, page = [], 0
    while True:
        data = panopto_api_get(panopto_session, f"folders/{folder_id}/sessions",
            {"pageNumber": page, "pageSize": 100, "sortField": "1", "sortOrder": "0"})
        if data is None:
            break
        results = data.get("Results", [])
        if DEBUG:
            print(f"    [DEBUG] Folder {folder_id[:8]}… page {page}: {len(results)} sessions")
        for item in results:
            vid_id = (item.get("Id") or "").lower()
            name   = item.get("Name") or "Unnamed"
            if vid_id:
                found.append((vid_id, name))
        if len(results) < 100:
            break
        page += 1
    return found


def discover_all_panopto_sessions(panopto_session):
    found, page = [], 0
    while True:
        data = panopto_api_get(panopto_session, "sessions",
            {"searchQuery": "", "pageNumber": page, "pageSize": 100,
             "sortField": "1", "sortOrder": "0"})
        if data is None:
            break
        results = data.get("Results", [])
        if DEBUG:
            print(f"    [DEBUG] Sessions API page {page}: {len(results)} sessions")
        for item in results:
            vid_id = (item.get("Id") or "").lower()
            name   = item.get("Name") or "Unnamed"
            if vid_id:
                found.append((vid_id, name))
        if len(results) < 100:
            break
        page += 1
    return found


# ─────────────────────────────────────────────────────────────────
#  PANOPTO ID EXTRACTION
# ─────────────────────────────────────────────────────────────────

def extract_panopto_ids(text):
    if not text:
        return []
    ids = set()
    for m in PANOPTO_ID_PATTERN.finditer(text):
        ids.add(m.group(1).lower())
    decoded = unquote(text)
    if decoded != text:
        for m in PANOPTO_ID_PATTERN.finditer(decoded):
            ids.add(m.group(1).lower())
    return list(ids)


# ─────────────────────────────────────────────────────────────────
#  VIDEO DISCOVERY
# ─────────────────────────────────────────────────────────────────

def discover_from_canvas():
    videos = {}

    def add(vid_id, title, launch_url=""):
        if vid_id not in videos:
            videos[vid_id] = {"title": title, "launch_url": launch_url}

    print("  Checking modules...")
    modules = canvas_get_all(
        f"/api/v1/courses/{COURSE_ID}/modules",
        {"include[]": "items", "per_page": 50}
    )

    for mod in modules:
        mod_name = mod.get("name", "Unknown Module")
        for item in mod.get("items", []):
            item_title = item.get("title", "Untitled")
            full_title = f"{mod_name} - {item_title}"

            if item.get("type") in ("File", "Page", "Assignment",
                                     "Discussion", "Quiz", "SubHeader"):
                continue

            found_before = len(videos)
            launch_url = item.get("url", "")

            for field in ("external_url", "url", "html_url"):
                for vid in extract_panopto_ids(item.get(field) or ""):
                    add(vid, full_title, launch_url)

            if item.get("type") == "ExternalTool" and len(videos) == found_before:
                detail = canvas_get_one(
                    f"/api/v1/courses/{COURSE_ID}/modules/{mod['id']}/items/{item['id']}"
                )
                launch_url = detail.get("url", launch_url)

                for field in ("external_url", "url", "html_url"):
                    for vid in extract_panopto_ids(detail.get(field) or ""):
                        add(vid, full_title, launch_url)

                if len(videos) == found_before and launch_url and "sessionless_launch" in launch_url:
                    if DEBUG:
                        print(f"    [DEBUG] Resolving via LTI for: {item_title!r}")
                    panopto_session, final_url, lti_real_id = lti_launch(launch_url)
                    if lti_real_id:
                        add(lti_real_id, full_title, launch_url)
                    if final_url:
                        for vid in extract_panopto_ids(final_url):
                            add(vid, full_title, launch_url)

                    if len(videos) == found_before and panopto_session and final_url:
                        folder_m = PANOPTO_FOLDER_PATTERN.search(final_url)
                        if not folder_m:
                            try:
                                page_r = panopto_session.get(final_url, timeout=15)
                                folder_m = PANOPTO_FOLDER_PATTERN.search(page_r.text)
                            except Exception:
                                pass
                        if folder_m:
                            folder_id = folder_m.group(1)
                            print(f"    Found Panopto folder, listing sessions...")
                            for vid_id, vid_title in discover_from_panopto_folder(
                                    panopto_session, folder_id):
                                add(vid_id, f"{mod_name} - {vid_title}", launch_url)
                        elif "panopto" in (final_url or "").lower():
                            if DEBUG:
                                print(f"    [DEBUG] Trying sessions API: {final_url[:80]}")
                            for vid_id, vid_title in discover_all_panopto_sessions(panopto_session):
                                add(vid_id, f"{mod_name} - {vid_title}", launch_url)

    print("  Checking pages...")
    for stub in canvas_get_all(f"/api/v1/courses/{COURSE_ID}/pages"):
        page = canvas_get_one(f"/api/v1/courses/{COURSE_ID}/pages/{stub['url']}")
        for vid in extract_panopto_ids(page.get("body") or ""):
            add(vid, page.get("title", "Page"))

    print("  Checking assignments...")
    for a in canvas_get_all(f"/api/v1/courses/{COURSE_ID}/assignments"):
        for vid in extract_panopto_ids(a.get("description") or ""):
            add(vid, a.get("name", "Assignment"))

    print("  Checking announcements...")
    for ann in canvas_get_all(f"/api/v1/courses/{COURSE_ID}/discussion_topics",
                               {"only_announcements": "true"}):
        for vid in extract_panopto_ids(ann.get("message") or ""):
            add(vid, ann.get("title", "Announcement"))

    result = [(vid_id, info["title"], info["launch_url"]) for vid_id, info in videos.items()]
    print(f"\n  Found {len(result)} Panopto video(s)\n")
    return result


# ─────────────────────────────────────────────────────────────────
#  DOWNLOAD
# ─────────────────────────────────────────────────────────────────

def safe_filename(title):
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title)
    safe = re.sub(r"\s+", " ", safe).strip().strip(".")
    return safe[:100] if safe else "video"


def download_audio(video_id, title, launch_url, output_dir, index=None):
    fname = safe_filename(title)
    if index is not None:
        fname = f"{index:02d}_{fname}"
    mp3_path = output_dir / f"{fname}.mp3"

    if mp3_path.exists():
        print(f"  Already downloaded: {mp3_path.name}")
        return mp3_path

    print(f"  Authenticating via Canvas LTI...")
    if not launch_url or "sessionless_launch" not in launch_url:
        print(f"  No Canvas launch URL available.")
        return None

    panopto_session, final_url, real_video_id = lti_launch(launch_url)
    if panopto_session is None:
        print(f"  LTI launch failed.")
        return None

    effective_id = real_video_id or video_id
    if DEBUG:
        print(f"    [DEBUG] Canvas ID:    {video_id}")
        print(f"    [DEBUG] Real embed ID: {real_video_id}")
        print(f"    [DEBUG] Using ID:      {effective_id}")

    print(f"  Getting stream URL...")
    stream_url, err = get_stream_url(panopto_session, effective_id)
    if not stream_url:
        print(f"  Could not get stream: {err}")
        return None

    print(f"  Stream: {stream_url[:80]}...")
    print(f"  Downloading with ffmpeg...")

    cookie_str = "; ".join(
        f"{c.name}={c.value}"
        for c in panopto_session.cookies
        if "panopto" in c.domain.lower()
    )
    cmd = ["ffmpeg", "-y", "-loglevel", "warning"]
    if cookie_str:
        cmd += ["-headers", f"Cookie: {cookie_str}\r\nReferer: {PANOPTO_BASE}/\r\n"]
    cmd += ["-i", stream_url, "-vn", "-acodec", "libmp3lame", "-ab", "128k", str(mp3_path)]

    result = subprocess.run(cmd)
    if result.returncode != 0 or not mp3_path.exists():
        print(f"  ffmpeg failed.")
        return None

    size_mb = mp3_path.stat().st_size / 1024 / 1024
    print(f"  Saved: {mp3_path.name} ({size_mb:.1f} MB)")
    return mp3_path


# ─────────────────────────────────────────────────────────────────
#  TRANSCRIPTION
# ─────────────────────────────────────────────────────────────────

_whisper_cache = {}


def get_whisper_model():
    key = (WHISPER_MODEL, WHISPER_DEVICE)
    if key not in _whisper_cache:
        try:
            import whisper
        except ImportError:
            print("  Whisper not installed: pip install openai-whisper")
            return None
        print(f"  Loading Whisper '{WHISPER_MODEL}' on {WHISPER_DEVICE} "
              f"(first run downloads ~1.5 GB)...")
        _whisper_cache[key] = whisper.load_model(WHISPER_MODEL, device=WHISPER_DEVICE)
    return _whisper_cache[key]


def format_srt_time(s):
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return f"{int(h):02d}:{int(m):02d}:{int(s):02d},{int((s % 1) * 1000):03d}"


def transcribe_audio(mp3_path):
    txt_path = mp3_path.with_suffix(".txt")
    srt_path = mp3_path.with_suffix(".srt")
    if txt_path.exists():
        print(f"  Already transcribed.")
        return txt_path

    model = get_whisper_model()
    if model is None:
        return None

    print(f"  Transcribing ({WHISPER_MODEL} / {WHISPER_DEVICE})...")
    kwargs = {"verbose": False}
    if WHISPER_LANGUAGE:
        kwargs["language"] = WHISPER_LANGUAGE
    result = model.transcribe(str(mp3_path), **kwargs)

    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(result["text"].strip())
    with open(srt_path, "w", encoding="utf-8") as f:
        for i, seg in enumerate(result["segments"], 1):
            f.write(f"{i}\n{format_srt_time(seg['start'])} --> "
                    f"{format_srt_time(seg['end'])}\n{seg['text'].strip()}\n\n")

    lang = result.get("language", "?").upper()
    print(f"  Transcript saved ({lang}): {txt_path.name}")
    return txt_path


# ─────────────────────────────────────────────────────────────────
#  UTILITIES
# ─────────────────────────────────────────────────────────────────

def check_ffmpeg():
    cmd = ["where", "ffmpeg"] if sys.platform == "win32" else ["which", "ffmpeg"]
    return subprocess.run(cmd, capture_output=True).returncode == 0


def detect_cuda():
    """Returns (available: bool, device_name: str)."""
    try:
        import torch
        if torch.cuda.is_available():
            return True, torch.cuda.get_device_name(0)
    except ImportError:
        pass
    return False, ""


# ─────────────────────────────────────────────────────────────────
#  GUI HELPERS
# ─────────────────────────────────────────────────────────────────

class Tooltip:
    """Simple hover tooltip for any tkinter widget."""
    def __init__(self, widget, text):
        self._widget = widget
        self._text   = text
        self._tip    = None
        widget.bind("<Enter>", self._show)
        widget.bind("<Leave>", self._hide)

    def _show(self, _event=None):
        x = self._widget.winfo_rootx() + self._widget.winfo_width() // 2
        y = self._widget.winfo_rooty() + self._widget.winfo_height() + 4
        self._tip = tk.Toplevel(self._widget)
        self._tip.wm_overrideredirect(True)
        self._tip.wm_geometry(f"+{x}+{y}")
        tk.Label(self._tip, text=self._text, background="#ffffc0",
                 relief="solid", borderwidth=1,
                 font=("Segoe UI", 8), padx=4, pady=2).pack()

    def _hide(self, _event=None):
        if self._tip:
            self._tip.destroy()
            self._tip = None


class _QueueWriter:
    """Redirect stdout writes to a thread-safe queue for GUI logging."""
    def __init__(self, q):
        self._q = q
    def write(self, text):
        if text:
            self._q.put(text)
    def flush(self):
        pass


# ─────────────────────────────────────────────────────────────────
#  MAIN GUI
# ─────────────────────────────────────────────────────────────────

class PanoptoApp:
    def __init__(self, root):
        self.root    = root
        self.root.title("CBS Panopto Downloader")
        self.root.minsize(740, 580)
        self._running    = False
        self._thread     = None
        self._log_queue  = queue.Queue()

        cfg = load_config()
        self._build_ui(cfg)
        self._poll_log()
        self.root.after(300, self._detect_cuda)

    # ── UI construction ──────────────────────────────────────────

    def _build_ui(self, cfg):
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(1, weight=1)

        # ── Settings panel ────────────────────────────────────────
        sf = ttk.LabelFrame(self.root, text=" Settings ", padding=(12, 8))
        sf.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 4))
        sf.columnconfigure(1, weight=1)

        # API Token
        ttk.Label(sf, text="Canvas API token:").grid(
            row=0, column=0, sticky="w", pady=3)
        tok_row = ttk.Frame(sf)
        tok_row.grid(row=0, column=1, columnspan=2, sticky="ew", padx=(6, 0))
        tok_row.columnconfigure(0, weight=1)
        self._token_var = tk.StringVar(value=cfg.get("canvas_api_token", ""))
        self._token_entry = ttk.Entry(tok_row, textvariable=self._token_var, show="•")
        self._token_entry.grid(row=0, column=0, sticky="ew")
        self._show_token = tk.BooleanVar(value=False)
        tok_btn = ttk.Checkbutton(tok_row, text="Show",
                                   variable=self._show_token,
                                   command=self._toggle_token_vis)
        tok_btn.grid(row=0, column=1, padx=(6, 0))
        ttk.Label(sf, text="Get yours: Canvas → Account → Settings → New Access Token",
                  font=("Segoe UI", 8), foreground="gray").grid(
            row=1, column=1, columnspan=2, sticky="w", padx=(6, 0))

        # Course ID
        ttk.Label(sf, text="Course ID:").grid(
            row=2, column=0, sticky="w", pady=3)
        self._course_var = tk.StringVar(value=cfg.get("course_id", ""))
        ttk.Entry(sf, textvariable=self._course_var, width=14).grid(
            row=2, column=1, sticky="w", padx=(6, 0))

        # Output folder
        ttk.Label(sf, text="Output folder:").grid(
            row=3, column=0, sticky="w", pady=3)
        self._output_var = tk.StringVar(value=cfg.get("output_dir", ""))
        out_row = ttk.Frame(sf)
        out_row.grid(row=3, column=1, columnspan=2, sticky="ew", padx=(6, 0))
        out_row.columnconfigure(0, weight=1)
        ttk.Entry(out_row, textvariable=self._output_var).grid(row=0, column=0, sticky="ew")
        ttk.Button(out_row, text="Browse…", command=self._browse, width=9).grid(
            row=0, column=1, padx=(6, 0))

        ttk.Separator(sf, orient="horizontal").grid(
            row=4, column=0, columnspan=3, sticky="ew", pady=(8, 4))

        # Transcribe toggle
        self._transcribe_var = tk.BooleanVar(value=cfg.get("transcribe", True))
        ttk.Checkbutton(sf, text="Transcribe audio with Whisper after each download",
                        variable=self._transcribe_var,
                        command=self._on_transcribe_toggle).grid(
            row=5, column=0, columnspan=3, sticky="w")

        # Whisper sub-options
        self._wf = ttk.Frame(sf)
        self._wf.grid(row=6, column=0, columnspan=3, sticky="w",
                      padx=(22, 0), pady=(4, 0))

        ttk.Label(self._wf, text="Model:").grid(row=0, column=0, sticky="w")
        self._model_var = tk.StringVar(value=cfg.get("whisper_model", "turbo"))
        ttk.Combobox(self._wf, textvariable=self._model_var,
                     values=["tiny", "base", "small", "medium", "large", "turbo"],
                     width=8, state="readonly").grid(row=0, column=1, padx=(4, 16))

        ttk.Label(self._wf, text="Language:").grid(row=0, column=2, sticky="w")
        self._lang_var = tk.StringVar(value=cfg.get("whisper_language", "auto"))
        ttk.Combobox(self._wf, textvariable=self._lang_var,
                     values=["auto", "da", "en", "de", "sv", "no", "fi"],
                     width=6, state="readonly").grid(row=0, column=3, padx=(4, 16))

        ttk.Label(self._wf, text="Device:").grid(row=0, column=4, sticky="w")
        self._device_var = tk.StringVar(value=cfg.get("whisper_device", "cpu"))
        self._gpu_text   = tk.StringVar(value="GPU  (checking…)")
        self._gpu_radio  = ttk.Radiobutton(self._wf, textvariable=self._gpu_text,
                                            variable=self._device_var, value="cuda",
                                            state="disabled")
        self._gpu_radio.grid(row=0, column=5, padx=(4, 6))
        ttk.Radiobutton(self._wf, text="CPU",
                        variable=self._device_var, value="cpu").grid(row=0, column=6)

        ttk.Separator(sf, orient="horizontal").grid(
            row=7, column=0, columnspan=3, sticky="ew", pady=(8, 4))

        # Debug toggle
        self._debug_var = tk.BooleanVar(value=cfg.get("debug", False))
        ttk.Checkbutton(sf, text="Debug mode  (verbose log output)",
                        variable=self._debug_var).grid(
            row=8, column=0, columnspan=3, sticky="w")

        self._on_transcribe_toggle()

        # ── Log panel ─────────────────────────────────────────────
        lf = ttk.LabelFrame(self.root, text=" Log ", padding=(8, 6))
        lf.grid(row=1, column=0, sticky="nsew", padx=12, pady=4)
        lf.columnconfigure(0, weight=1)
        lf.rowconfigure(0, weight=1)

        self._log = scrolledtext.ScrolledText(
            lf, height=14, wrap=tk.WORD, state="disabled",
            font=("Consolas", 9), bg="#1e1e1e", fg="#d4d4d4",
            insertbackground="white", relief="flat")
        self._log.grid(row=0, column=0, sticky="nsew")

        # Copy log button (bottom-right of log frame)
        copy_btn = ttk.Button(lf, text="📋 Copy log", width=11,
                               command=self._copy_log)
        copy_btn.grid(row=1, column=0, sticky="e", pady=(4, 0))
        Tooltip(copy_btn, "Copy the full log to clipboard  (paste it into chat if something goes wrong)")

        # ── Bottom bar ────────────────────────────────────────────
        bf = ttk.Frame(self.root, padding=(12, 0, 12, 10))
        bf.grid(row=2, column=0, sticky="ew")
        bf.columnconfigure(0, weight=1)

        self._progress_var = tk.DoubleVar(value=0)
        ttk.Progressbar(bf, variable=self._progress_var,
                         maximum=100, mode="determinate").grid(
            row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))

        self._status_var = tk.StringVar(value="Ready.")
        ttk.Label(bf, textvariable=self._status_var, anchor="w").grid(
            row=1, column=0, sticky="w")

        self._start_btn = ttk.Button(bf, text="▶  Start Download",
                                      command=self._start, width=18)
        self._start_btn.grid(row=1, column=1)

    # ── Event handlers ───────────────────────────────────────────

    def _toggle_token_vis(self):
        self._token_entry.configure(show="" if self._show_token.get() else "•")

    def _browse(self):
        d = filedialog.askdirectory(initialdir=self._output_var.get())
        if d:
            self._output_var.set(d)

    def _on_transcribe_toggle(self):
        want = self._transcribe_var.get()
        for child in self._wf.winfo_children():
            if child is self._gpu_radio:
                continue
            try:
                child.configure(state="normal" if want else "disabled")
            except tk.TclError:
                pass
        if not want:
            try:
                self._gpu_radio.configure(state="disabled")
            except tk.TclError:
                pass
        else:
            self._detect_cuda()

    def _detect_cuda(self):
        def _check():
            ok, name = detect_cuda()
            self.root.after(0, lambda: self._apply_cuda(ok, name))
        threading.Thread(target=_check, daemon=True).start()

    def _apply_cuda(self, ok, name):
        if ok:
            self._gpu_text.set(f"GPU  ({name})")
            if self._transcribe_var.get():
                self._gpu_radio.configure(state="normal")
            self._device_var.set("cuda")
        else:
            self._gpu_text.set("GPU  (CUDA not available)")
            self._gpu_radio.configure(state="disabled")
            self._device_var.set("cpu")

    # ── Logging ──────────────────────────────────────────────────

    def _append_log(self, text):
        self._log.configure(state="normal")
        self._log.insert(tk.END, text)
        self._log.see(tk.END)
        self._log.configure(state="disabled")

    def _poll_log(self):
        try:
            while True:
                self._append_log(self._log_queue.get_nowait())
        except queue.Empty:
            pass
        self.root.after(80, self._poll_log)

    def _copy_log(self):
        text = self._log.get("1.0", tk.END)
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update()   # keeps clipboard alive after window closes
        # Brief visual feedback
        old = self._status_var.get()
        self._status_var.set("Log copied to clipboard ✓")
        self.root.after(2000, lambda: self._status_var.set(old))

    # ── Start / run ───────────────────────────────────────────────

    def _collect_config(self) -> dict:
        lang = self._lang_var.get()
        return {
            "canvas_api_token": self._token_var.get().strip(),
            "course_id":        self._course_var.get().strip(),
            "output_dir":       self._output_var.get(),
            "transcribe":       self._transcribe_var.get(),
            "whisper_model":    self._model_var.get(),
            "whisper_language": lang,
            "whisper_device":   self._device_var.get(),
            "debug":            self._debug_var.get(),
        }

    def _start(self):
        if self._running:
            return

        cfg = self._collect_config()

        if not cfg["canvas_api_token"]:
            self._append_log("ERROR: Canvas API token is empty. Please enter your token.\n")
            self._status_var.set("Missing API token.")
            return

        if not check_ffmpeg():
            self._append_log(
                "ERROR: ffmpeg not found in PATH.\n"
                "  Windows: https://ffmpeg.org/download.html\n"
                "  Mac:     brew install ffmpeg\n"
            )
            self._status_var.set("ffmpeg not found.")
            return

        # Persist settings
        save_config(cfg)

        # Push into module globals
        global CANVAS_API_TOKEN, COURSE_ID, OUTPUT_DIR, TRANSCRIBE
        global WHISPER_MODEL, WHISPER_LANGUAGE, WHISPER_DEVICE, DEBUG
        CANVAS_API_TOKEN = cfg["canvas_api_token"]
        COURSE_ID        = cfg["course_id"]
        OUTPUT_DIR       = Path(cfg["output_dir"])
        TRANSCRIBE       = cfg["transcribe"]
        WHISPER_MODEL    = cfg["whisper_model"]
        WHISPER_LANGUAGE = None if cfg["whisper_language"] == "auto" else cfg["whisper_language"]
        WHISPER_DEVICE   = cfg["whisper_device"] if cfg["transcribe"] else "cpu"
        DEBUG            = cfg["debug"]

        self._running = True
        self._progress_var.set(0)
        self._start_btn.configure(state="disabled", text="Running…")
        self._status_var.set("Starting…")

        sys.stdout = _QueueWriter(self._log_queue)

        self._thread = threading.Thread(target=self._run_worker, daemon=True)
        self._thread.start()

    def _run_worker(self):
        try:
            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

            self._set_status("Discovering videos…")
            print("Discovering Panopto videos…\n")
            entries = discover_from_canvas()

            if not entries:
                self._set_status("No videos found.")
                print("No Panopto videos found.")
                return

            total   = len(entries)
            success = 0

            for i, (video_id, title, launch_url) in enumerate(entries, 1):
                self.root.after(0, lambda p=(i - 1) / total * 100: self._progress_var.set(p))
                short = title if len(title) <= 65 else title[:62] + "…"
                self._set_status(f"[{i}/{total}]  {short}")

                print(f"\n[{i}/{total}] {title}")
                print(f"  ID: {video_id}")

                mp3 = download_audio(video_id, title, launch_url, OUTPUT_DIR, index=i)
                if mp3 is None:
                    print("  Skipping.")
                    continue

                if TRANSCRIBE:
                    transcribe_audio(mp3)

                success += 1

            self.root.after(0, lambda: self._progress_var.set(100))
            self._set_status(f"Done — {success}/{total} video(s) in {OUTPUT_DIR.name}/")
            print(f"\n{'='*55}")
            print(f"Done!  {success}/{total} video(s) processed.")
            print(f"Files: {OUTPUT_DIR.resolve()}")
            if TRANSCRIBE:
                print("Each video: .mp3  +  .txt (transcript)  +  .srt (timestamps)")
            print("=" * 55)

        except Exception as e:
            import traceback
            print("\n--- Unexpected error ---")
            traceback.print_exc()
            self._set_status(f"Error: {e}")

        finally:
            self._running = False
            sys.stdout = sys.__stdout__
            self.root.after(0, lambda: self._start_btn.configure(
                state="normal", text="▶  Start Download"))

    def _set_status(self, text):
        self.root.after(0, lambda: self._status_var.set(text))


# ─────────────────────────────────────────────────────────────────
#  ENTRY POINT
# ─────────────────────────────────────────────────────────────────

def main():
    root = tk.Tk()
    style = ttk.Style(root)
    for theme in ("vista", "winnative", "aqua", "clam"):
        if theme in style.theme_names():
            style.theme_use(theme)
            break
    PanoptoApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
