# Download Teams Virtual Events Recordings

Download encrypted recordings from **Microsoft Teams Virtual Events** (webinars, town halls) by parsing the DASH manifest and decrypting AES-128-CBC segments.

## How it works

Teams Virtual Events recordings are served as encrypted DASH streams via SharePoint. This script:

1. Parses the DASH manifest XML to find segment URLs and encryption parameters
2. Fetches the AES-128 decryption key using the `VideoProtectionKey` endpoint + your `playbackToken`
3. Downloads all audio & video segments in parallel
4. Decrypts each segment (AES-128-CBC with PKCS7 padding)
5. Concatenates segments into fragmented MP4 streams
6. Muxes audio + video with ffmpeg

## Requirements

- Python 3.8+
- `pycryptodome` — AES decryption
- `ffmpeg` — system install or `imageio-ffmpeg` pip package

```bash
pip install pycryptodome
# Optional fallback if ffmpeg is not installed system-wide:
pip install imageio-ffmpeg
```

## Usage

### Quick start with .env

```bash
cp .env.example .env
# Edit .env with your manifest path and playbackToken
source .env
python3 teams-vod-download.py --manifest-file "$MANIFEST_FILE" --playback-token "$PLAYBACK_TOKEN" -o "$OUTPUT"
```

### Direct usage

```bash
# From a local manifest file
python3 teams-vod-download.py \
    --manifest-file manifest.xml \
    --playback-token "eyJhbGciOi..." \
    -o recording.mp4

# From a manifest URL
python3 teams-vod-download.py \
    --manifest-url "https://..." \
    --playback-token "eyJhbGciOi..." \
    -o recording.mp4
```

### All options

| Option | Default | Description |
|---|---|---|
| `--manifest-file` | — | Path to local DASH manifest XML |
| `--manifest-url` | — | URL of the DASH manifest |
| `--playback-token` | — | SharePoint playbackToken JWT **(required)** |
| `-o` / `--output` | `output.mp4` | Output file path |
| `--temp-dir` | `/tmp/teams_vod_segments` | Temporary directory for segments |
| `--keep-temp` | `false` | Keep temp files after completion |
| `--workers` | `8` | Number of parallel download threads |

### Show help / guide

```bash
# Run without arguments to see a step-by-step guide
python3 teams-vod-download.py
```

## How to get the manifest and playbackToken

1. Open the Teams Virtual Event recording page in your browser
2. Open **DevTools** (F12) → **Network** tab
3. Play the video and look for:
   - **Manifest**: a request containing `videomanifest` (XML/MPD file) — save the response as XML, or copy the URL
   - **playbackToken**: a JWT (`eyJhbGciOi...`) found in the `embed.aspx` URL as a query parameter, or in network requests to the player

> The playbackToken expires after ~1 hour. If you get 403 errors, get a fresh one.

## Features

- **Parallel downloads** with configurable worker count
- **Resume support** — skips already-downloaded segments (re-run the same command)
- **Retry with backoff** on network errors
- **Progress display** with segment counter
- **Auto-cleanup** of temp files (disable with `--keep-temp`)
- **ffmpeg auto-detection** — system `ffmpeg` first, then `imageio-ffmpeg` fallback

## License

MIT
