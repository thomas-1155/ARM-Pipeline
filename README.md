# Ripper Pipeline

One page to watch the whole chain: **ARM rip → TV organiser → Tdarr encode → Jellyfin**,
and to fix episodes the matcher couldn't identify.

- **Overview** – live counts per stage, what's running now (rip / matcher / encode with progress), alerts
- **ARM** – recent jobs, **Main Feature on/off** for the current job, **safe restart** (waits for no rip + closed tray)
- **TV organiser** – inbox, each run's matched/unmatched episodes, **Retry now** for subtitle failures
- **Tdarr** – workers with progress, queue, errors, recently finished
- **Unmatched** – play the file in the browser (converted live with the Intel GPU), see TMDb episode
  names, show any episode's subtitles synced to the video (pulled from the cache or OpenSubtitles),
  **"type a line you hear"** search across the whole season, then **Assign as SxxEyy** (renames it and
  hands it to Tdarr) or **Re-run matcher** (puts the folder back in the organiser inbox)
- **Logs** – organiser, matcher output, ARM job logs

Works on phone and computer; on iPhone use Share → *Add to Home Screen* for an app icon.

## Files
```
pipeline-app/
  Dockerfile            python + ffmpeg + Intel VAAPI driver
  compose-snippet.yml   service to add to ~/arm/docker-compose.yml
  app/server.py         the whole backend (Python standard library only)
  app/static/           the web page, login page, icons
```

## Secrets
Kept in `~/arm/.env` (chmod 600), read by docker compose:
```
PIPELINE_PASSWORD=...   # the app login
TDARR_API_KEY=...       # Tdarr → API keys
```
TMDb and OpenSubtitles credentials are read from the episode matcher's own config (mounted read-only).

## Health check
After starting, open `/api/diag` while logged in – it shows which paths, keys, devices and the
Docker socket the container can see.

## Remote access
Add a proxy host in Nginx Proxy Manager pointing at `10.10.1.77:8090` with a Let's Encrypt
certificate and *Force SSL*. The app has its own password login; use a long one, because the app
can move files and restart ARM.

## Version 10 additions

- **Notifications:** the app is the only Telegram sender. Settings → Notifications: Problems / Ready to watch (one per movie or season) / "already have it" / chatty extras / daily summary.
- **History tab:** permanent activity log and 7-day stats (`/mnt/scratch/pipeline-app/history.db`).
- **Queue ETA:** Tdarr tab and Overview; speeds are learned from your own encodes.
- **"Already in your library"** warning on the ARM card while a disc is waiting.
- **Fixer best guess:** suggests the missing episode whose runtime fits best.
- **Cleanup safety:** each item's replacement is checked (exists, opens, video + audio, same length) before it can be trashed; a permanent deletion record is kept in Cleanup.
- **Extras mode:** a button on a waiting ARM job → ARM rips every title into `completed/unidentified` (Tdarr ignores it) → labelled from TheDiscDB (GitHub data) or by length → you approve in the Extras tab → files go to `Movies/<Title (Year)>/<featurettes|trailers|…>/`.
- **Nightly config backup** to `/mnt/media/_backups/ripper/` (14 kept, chmod 600 – contains your .env).
- **Upload-to-update** in Settings → App updates, with roll-back.

One-time compose additions (pipeline service volumes):

    - ./pipeline-app/app:/app
    - /home/thomas_1155:/host/home:ro
    - /etc/systemd/system:/host/systemd:ro

## Updates from GitHub (v11+)

`deploy/pipeline-autoupdate.timer` runs `deploy/pipeline-autoupdate.sh` every 15 minutes: it fetches
`origin/main`, checks the new `server.py` compiles, resets to it, and restarts the `pipeline` container
(or rebuilds it when the Dockerfile changed). Log: `journalctl -t pipeline-update`.
No secrets live in this repo – they stay in `~/arm/.env` and `/mnt/scratch/pipeline-app/settings.json`.

## Versioning

Up to v99 the app used plain numbers. From the 100th version on it is `MAJOR.MINOR.PATCH`, starting at `1.0.0`:

- **PATCH** (`1.0.1`): small fixes and tweaks
- **MINOR** (`1.1.0`): bigger changes - new automation, a reworked check
- **MAJOR** (`2.0.0`): big UI or feature updates

## Home Assistant (read-only)

`custom_components/arm_pipeline` is a Home Assistant integration that **only reads** the pipeline's status:

- Home Assistant polls one endpoint, `GET /api/ha`, every 30 s. The app never contacts Home Assistant and gets no Home Assistant credentials.
- The integration has no buttons, switches or services, so nothing in Home Assistant can change the pipeline.
- The token only opens that one read-only summary (no other page, no POSTs). Ten wrong tokens in ten minutes lock that address out.
- `/api/ha` only answers direct requests from the local network. Anything that came through the reverse proxy gets a 403.
- Everything the app sends is checked and clipped before it reaches an entity. The integration has no extra Python dependencies.

**Install**
1. App: Settings → Home Assistant → **Make a token**. Copy it; it isn't shown again.
2. Home Assistant: HACS → ⋮ → Custom repositories → `https://github.com/thomas-1155/ARM-Pipeline`, type *Integration* → install **ARM Pipeline** → restart Home Assistant.
   (Or copy `custom_components/arm_pipeline` into Home Assistant's `/config/custom_components/` and restart.)
3. Settings → Devices & services → Add integration → **ARM Pipeline**. Address `http://10.10.1.77:8090`, then paste the token.

**Entities:** per drive: state (ripping / disc in / not responding …), rip %, problem. Plus: discs ripping, TV waiting to be matched, unmatched episodes, extras to approve, two-parters, discs to re-rip, encode %, queue, finish time, needs you (with the list), and running/problem on/off sensors. Diagnostics: SSD free, NAS used, CPU temperature, app version.
