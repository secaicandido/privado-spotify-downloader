# Architecture

Two cooperating pieces: a **Spicetify extension** that lives inside Spotify's
UI, and a **companion service** that does the actual downloading on the machine.

```
spicetify-downloader/
├── src/app.tsx              # Spicetify extension (TypeScript + React)
├── src/settings.json        # Spicetify extension manifest
├── companion-service.py     # Local HTTP service (Python stdlib server)
├── install.sh               # Extension install helper
├── start-service.sh         # Starts the companion service
├── COMPANION.md             # Companion setup (systemd, launchd, Task Scheduler)
└── dist/                    # Build output (not versioned)
```

## Extension (`src/app.tsx`)

- Registers context-menu items ("Download song", "Download playlist",
  "Download album") through the Spicetify API.
- Reads track metadata (title, artists, album, cover art) from the Spotify
  client state.
- Sends a download request to the companion service at
  `http://127.0.0.1:8937` and shows progress notifications.
- Fallback mode: when the service is not running, it copies an equivalent
  `yt-dlp` command to the clipboard instead.

## Companion service (`companion-service.py`)

- A small `ThreadingHTTPServer` (Python standard library only) on port
  **8937**.
- Downloads audio with **yt-dlp** from a matching source and embeds Spotify
  metadata (title, artist, album, cover) with **mutagen**.
- Handles single tracks, playlists and albums (worker pool with configurable
  concurrency and delay between playlist downloads).
- CLI flags configure the port, download directory (`~/Music` by default),
  preferred format and throttling.

## Flow

```
Spotify UI ──(context menu)──▶ app.tsx
app.tsx ──HTTP POST /download──▶ companion-service.py (127.0.0.1:8937)
companion-service.py ──▶ yt-dlp (audio) ──▶ mutagen (Spotify metadata)
app.tsx ◀──progress/notifications── companion-service.py
```
