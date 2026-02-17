#!/usr/bin/env python3
"""
Download Teams Virtual Events recordings from DASH manifest with AES-128-CBC encryption.

Usage:
    python3 teams-vod-download.py --manifest-file manifest.xml --playback-token TOKEN -o output.mp4
    python3 teams-vod-download.py --manifest-url URL --playback-token TOKEN -o output.mp4

Run without arguments for a step-by-step guide to get the manifest and token.
"""

import argparse
import concurrent.futures
import html
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from Crypto.Cipher import AES

# ── Namespaces ──────────────────────────────────────────────────────────────
DASH_NS = {
    "dash": "urn:mpeg:DASH:schema:MPD:2011",
    "sea": "urn:mpeg:dash:schema:sea:2012",
}

BASE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
}

# Populated at runtime from the key URL's docId parameter
_sharepoint_origin = None


def get_headers():
    """Return request headers, including Origin/Referer if SharePoint origin is known."""
    h = dict(BASE_HEADERS)
    if _sharepoint_origin:
        h["Origin"] = _sharepoint_origin
        h["Referer"] = _sharepoint_origin + "/"
    return h

# ── Guide ───────────────────────────────────────────────────────────────────
GUIDE = """
╔══════════════════════════════════════════════════════════════════════════════╗
║            Teams Virtual Events — VOD Download Guide                       ║
╚══════════════════════════════════════════════════════════════════════════════╝

This script downloads encrypted recordings from Teams Virtual Events
(webinars, town halls) by parsing the DASH manifest and decrypting AES-128-CBC
segments.

STEP 1 — Open the recording in your browser
  • Go to the Teams Virtual Event recording page
  • The video should start playing in the embedded SharePoint player

STEP 2 — Open DevTools (F12) → Network tab
  • Filter requests by "manifest" or "Manifest"
  • Find the request to a URL containing "videomanifest" (type: xml/mpd)
  • Right-click → "Copy as cURL" or save the response as an XML file
  • This is your --manifest-file (or use the URL as --manifest-url)

STEP 3 — Get the playbackToken
  • In DevTools → Network tab, look for requests to the video player
  • Search for "playbackToken" in request URLs or in the page source
  • It's a JWT starting with "eyJhbGciOi..."
  • OR: In the embed iframe URL, find the "playbackToken=" query parameter
  • Copy the full JWT — this is your --playback-token

STEP 4 — Run the script
  python3 teams-vod-download.py \\
      --manifest-file manifest.xml \\
      --playback-token "eyJhbGciOi..." \\
      -o recording.mp4

NOTE: The playbackToken expires after ~1 hour. If downloads fail with 403,
      get a fresh token.
"""


# ── Helpers ─────────────────────────────────────────────────────────────────
def find_ffmpeg():
    """Find ffmpeg binary: system PATH first, then imageio_ffmpeg fallback."""
    path = shutil.which("ffmpeg")
    if path:
        return path
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, Exception):
        pass
    return None


def fetch(url, retries=3, backoff=2):
    """Download URL content with retry + exponential backoff."""
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=get_headers())
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read()
        except Exception as e:
            if attempt < retries - 1:
                wait = backoff * (2 ** attempt)
                print(f"    Retry {attempt+1}/{retries-1} in {wait}s: {e}")
                time.sleep(wait)
            else:
                raise


def decrypt_segment(data, key, iv):
    """Decrypt an AES-128-CBC encrypted segment with PKCS7 unpadding."""
    if not data:
        return data
    if len(data) % 16 != 0:
        data = data + b'\x00' * (16 - len(data) % 16)
    cipher = AES.new(key, AES.MODE_CBC, iv)
    decrypted = cipher.decrypt(data)
    if decrypted:
        pad_len = decrypted[-1]
        if 1 <= pad_len <= 16 and all(b == pad_len for b in decrypted[-pad_len:]):
            decrypted = decrypted[:-pad_len]
    return decrypted


# ── Progress counter ────────────────────────────────────────────────────────
class ProgressCounter:
    def __init__(self, total, label=""):
        self.total = total
        self.done = 0
        self.label = label
        self.lock = threading.Lock()

    def increment(self):
        with self.lock:
            self.done += 1
            d = self.done
        if d % 50 == 0 or d == self.total or d == 1:
            print(f"  [{self.label}] {d}/{self.total}")


# ── Manifest parsing ───────────────────────────────────────────────────────
def parse_manifest(xml_content):
    """Parse a DASH manifest and return tracks with segment info + crypto params."""
    root = ET.fromstring(xml_content)

    base_url_el = root.find("dash:BaseURL", DASH_NS)
    base_url = base_url_el.text if base_url_el is not None else ""

    # Extract crypto info from first CryptoPeriod found
    crypto = root.find(".//sea:CryptoPeriod", DASH_NS)
    key_uri_template = None
    iv_hex = None
    if crypto is not None:
        key_uri_template = html.unescape(crypto.get("keyUriTemplate", ""))
        iv_raw = crypto.get("IV", "")
        iv_hex = iv_raw[2:] if iv_raw.startswith("0x") else iv_raw

    tracks = []
    for adapt_set in root.findall(".//dash:AdaptationSet", DASH_NS):
        content_type = adapt_set.get("contentType")
        label_el = adapt_set.find("dash:Label", DASH_NS)
        label = label_el.text if label_el is not None else ""

        # Skip OriginalAudio — use EnhancedAudio instead
        if content_type == "audio" and label == "OriginalAudio":
            continue

        seg_tpl = adapt_set.find("dash:SegmentTemplate", DASH_NS)
        if seg_tpl is None:
            continue

        init_tpl = html.unescape(seg_tpl.get("initialization", ""))
        media_tpl = html.unescape(seg_tpl.get("media", ""))

        for rep in adapt_set.findall("dash:Representation", DASH_NS):
            rep_id = rep.get("id")

            timeline = seg_tpl.find("dash:SegmentTimeline", DASH_NS)
            segments = []
            t = 0
            if timeline is not None:
                for s_el in timeline.findall("dash:S", DASH_NS):
                    d = int(s_el.get("d"))
                    r = int(s_el.get("r", "0"))
                    for _ in range(r + 1):
                        segments.append({"time": t, "duration": d})
                        t += d

            init_url = base_url + init_tpl.replace("$RepresentationID$", rep_id)
            media_url_tpl = base_url + media_tpl.replace("$RepresentationID$", rep_id)

            tracks.append({
                "type": content_type,
                "label": label,
                "rep_id": rep_id,
                "init_url": init_url,
                "media_url_tpl": media_url_tpl,
                "segments": segments,
            })

    return tracks, key_uri_template, iv_hex


# ── Key fetching ────────────────────────────────────────────────────────────
def extract_sharepoint_origin(key_uri_template):
    """Extract the SharePoint origin (e.g. https://tenant.sharepoint.com) from the docId param."""
    parsed = urllib.parse.urlparse(key_uri_template)
    params = urllib.parse.parse_qs(parsed.query)
    doc_id = params.get("docId", [None])[0]
    if doc_id:
        doc_parsed = urllib.parse.urlparse(doc_id)
        return f"{doc_parsed.scheme}://{doc_parsed.netloc}"
    return None


def fetch_aes_key(key_uri_template, playback_token):
    """Fetch the 16-byte AES key from VideoProtectionKey endpoint."""
    global _sharepoint_origin
    origin = extract_sharepoint_origin(key_uri_template)
    if origin:
        _sharepoint_origin = origin
        print(f"SharePoint origin: {origin}")

    url = key_uri_template + "&playbackToken=" + urllib.parse.quote(playback_token, safe="")
    print(f"Fetching AES key...")
    data = fetch(url)
    if len(data) != 16:
        print(f"  WARNING: expected 16 bytes, got {len(data)}")
    print(f"  Key obtained ({len(data)} bytes)")
    return data


# ── Segment download ───────────────────────────────────────────────────────
def download_one_segment(url, path):
    """Download a single segment if not already cached."""
    if os.path.exists(path):
        return
    data = fetch(url)
    with open(path, "wb") as f:
        f.write(data)


def download_track_segments(track, enc_dir, workers=8):
    """Download init + media segments for a track with parallel workers."""
    os.makedirs(enc_dir, exist_ok=True)

    # Init segment
    init_path = os.path.join(enc_dir, "init.mp4")
    if not os.path.exists(init_path):
        print(f"  Downloading init segment...")
        data = fetch(track["init_url"])
        with open(init_path, "wb") as f:
            f.write(data)

    # Media segments in parallel
    total = len(track["segments"])
    progress = ProgressCounter(total, track["type"])

    def _dl(i, seg):
        seg_path = os.path.join(enc_dir, f"seg_{i:05d}.mp4")
        url = track["media_url_tpl"].replace("$Time$", str(seg["time"]))
        download_one_segment(url, seg_path)
        progress.increment()

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_dl, i, seg) for i, seg in enumerate(track["segments"])]
        concurrent.futures.wait(futures)
        # Raise any exceptions
        for f in futures:
            f.result()

    return init_path, total


# ── Track processing ───────────────────────────────────────────────────────
def process_track(track, track_name, key, iv, temp_dir, workers=8):
    """Download, decrypt, and concatenate a single track."""
    enc_dir = os.path.join(temp_dir, track_name, "encrypted")
    dec_dir = os.path.join(temp_dir, track_name, "decrypted")
    output_path = os.path.join(temp_dir, f"{track_name}.mp4")

    if os.path.exists(output_path):
        size = os.path.getsize(output_path)
        print(f"\n{track_name} already processed ({size / 1024 / 1024:.1f} MB)")
        return output_path

    total = len(track["segments"])
    print(f"\n{'='*60}")
    print(f"Track: {track_name} ({track['type']}, {track['rep_id']}, {total} segments)")
    print(f"{'='*60}")

    # Download
    print(f"Downloading {total} segments ({workers} workers)...")
    init_path, seg_count = download_track_segments(track, enc_dir, workers)

    # Decrypt
    os.makedirs(dec_dir, exist_ok=True)
    print(f"Decrypting...")

    dec_init = os.path.join(dec_dir, "init.mp4")
    if not os.path.exists(dec_init):
        with open(init_path, "rb") as f:
            dec_data = decrypt_segment(f.read(), key, iv)
        with open(dec_init, "wb") as f:
            f.write(dec_data)

    progress = ProgressCounter(seg_count, f"decrypt-{track_name}")
    for i in range(seg_count):
        dec_seg = os.path.join(dec_dir, f"seg_{i:05d}.mp4")
        if not os.path.exists(dec_seg):
            enc_seg = os.path.join(enc_dir, f"seg_{i:05d}.mp4")
            with open(enc_seg, "rb") as f:
                dec_data = decrypt_segment(f.read(), key, iv)
            with open(dec_seg, "wb") as f:
                f.write(dec_data)
        progress.increment()

    # Concatenate
    print(f"Concatenating segments...")
    with open(output_path, "wb") as out:
        with open(dec_init, "rb") as f:
            out.write(f.read())
        for i in range(seg_count):
            with open(os.path.join(dec_dir, f"seg_{i:05d}.mp4"), "rb") as f:
                out.write(f.read())

    size = os.path.getsize(output_path)
    print(f"  -> {output_path} ({size / 1024 / 1024:.1f} MB)")
    return output_path


# ── Mux ─────────────────────────────────────────────────────────────────────
def mux_tracks(video_path, audio_path, output_path, ffmpeg_bin):
    """Mux video + audio into final MP4 with ffmpeg."""
    print(f"\n{'='*60}")
    print(f"Muxing with ffmpeg...")
    print(f"{'='*60}")
    cmd = [ffmpeg_bin, "-y", "-i", video_path, "-i", audio_path,
           "-c", "copy", "-movflags", "+faststart", output_path]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode == 0:
        size = os.path.getsize(output_path)
        print(f"\nDone! {output_path} ({size / 1024 / 1024:.1f} MB)")
    else:
        print(f"\nffmpeg failed (code {result.returncode}):")
        print(result.stderr[-500:] if result.stderr else "(no output)")
        sys.exit(1)


# ── Main ────────────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(
        description="Download Teams Virtual Events recordings (DASH + AES-128-CBC)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--manifest-file", help="Path to local DASH manifest XML file")
    source.add_argument("--manifest-url", help="URL of the DASH manifest")
    parser.add_argument("--playback-token", help="SharePoint playbackToken JWT (required)")
    parser.add_argument("-o", "--output", default="output.mp4", help="Output MP4 file (default: output.mp4)")
    parser.add_argument("--temp-dir", default="/tmp/teams_vod_segments", help="Temp directory for segments")
    parser.add_argument("--keep-temp", action="store_true", help="Keep temporary files after muxing")
    parser.add_argument("--workers", type=int, default=8, help="Parallel download workers (default: 8)")
    args = parser.parse_args()

    # No arguments → show guide
    if not args.manifest_file and not args.manifest_url:
        print(GUIDE)
        parser.print_help()
        sys.exit(0)

    if not args.playback_token:
        print("ERROR: --playback-token is required.\n")
        parser.print_help()
        sys.exit(1)

    # Check ffmpeg
    ffmpeg_bin = find_ffmpeg()
    if not ffmpeg_bin:
        print("ERROR: ffmpeg not found. Install it or pip install imageio-ffmpeg.")
        sys.exit(1)
    print(f"ffmpeg: {ffmpeg_bin}")

    # Load manifest
    if args.manifest_file:
        with open(args.manifest_file, "rb") as f:
            manifest_xml = f.read()
    else:
        print(f"Downloading manifest...")
        manifest_xml = fetch(args.manifest_url)

    # Parse
    tracks, key_uri_template, iv_hex = parse_manifest(manifest_xml)
    print(f"\nFound {len(tracks)} track(s):")
    for t in tracks:
        print(f"  {t['type']:6s} | {t['label']:20s} | {t['rep_id']} | {len(t['segments'])} segments")

    if not key_uri_template or not iv_hex:
        print("ERROR: No CryptoPeriod / encryption info found in manifest.")
        sys.exit(1)

    # Fetch AES key
    key = fetch_aes_key(key_uri_template, args.playback_token)
    iv = bytes.fromhex(iv_hex)

    # Find best tracks
    video_track = next((t for t in tracks if t["type"] == "video"), None)
    audio_track = next((t for t in tracks if t["type"] == "audio"), None)
    if not video_track or not audio_track:
        print("ERROR: Could not find both a video and an audio track.")
        sys.exit(1)

    # Process
    os.makedirs(args.temp_dir, exist_ok=True)
    video_path = process_track(video_track, "video", key, iv, args.temp_dir, args.workers)
    audio_path = process_track(audio_track, "audio", key, iv, args.temp_dir, args.workers)

    # Mux
    mux_tracks(video_path, audio_path, args.output, ffmpeg_bin)

    # Cleanup
    if not args.keep_temp:
        print(f"Cleaning up {args.temp_dir}...")
        shutil.rmtree(args.temp_dir, ignore_errors=True)

    print("\nAll done!")


if __name__ == "__main__":
    main()
