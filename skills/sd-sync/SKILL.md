---
name: sd-sync
description: Sync an SD card to a self-hosted Immich library. By default uploads everything (RAWs + JPEGs + videos) to Immich; if RAW_DEST is configured, splits the workload — RAWs go to a NAS organized by EXIF date and JPEGs/videos go to Immich. Use when the user mentions syncing an SD card, importing photos from a camera (X-T5, Sony, Canon, etc.), routing RAWs to NAS, or uploading to Immich without watched-folder collisions.
allowed-tools: Bash(uv run *)
---

# Immich SD Card Sync

Has two modes, picked automatically based on whether `RAW_DEST` is configured:

**Single-tier (RAW_DEST unset):** All supported files (RAWs + JPEGs + HEIFs + videos) → Immich.

**Two-tier (RAW_DEST set):**
- **RAW files** (RAF, ARW, DNG, CR2, CR3, NEF, ORF, RW2, PEF, SRW, X3F, HIF) → NAS share in `YYYY/MM/DD` folders (date from EXIF)
- **JPEGs, HEIFs, PNGs, videos** → Immich (via API upload)

Either way, prevents the `+N` filename collisions that occur when copying directly into the Immich watched folder. Uses a two-layer dedup check before uploading:

1. **Pre-check** — searches Immich by filename stem + file size to catch files previously imported via mobile app or watched folder
2. **Checksum upload** — Immich's built-in SHA-1 dedup as a final fallback

## Prerequisites

Required environment variables (recommended setup is the `env` block in `~/.claude/settings.json` — see the plugin README):

- `IMMICH_URL` — your Immich base URL
- `IMMICH_API_KEY` — API key with `asset.upload`, `asset.read` (and `album.create`, `album.addAsset` if using `--album`)

Optional:

- `RAW_DEST` — root folder for RAW files on NAS (e.g. `/Volumes/Photos/RAWs`). Set this only if you want RAWs split off to a NAS instead of going to Immich.

System dependency:

- `brew install exiftool` — **required** when `RAW_DEST` is set (used for accurate `YYYY/MM/DD` folder placement). **Recommended** otherwise (improves Immich `fileCreatedAt` accuracy; falls back to file mtime if missing).

If `IMMICH_URL` or `IMMICH_API_KEY` is missing, the script exits with a clear error — direct the user to the README's "Configure" section. Also confirm the SD card path is mounted (e.g. `/Volumes/X-T5`), and if `RAW_DEST` is set, that the NAS share is reachable, before running with `--execute`.

## Workflow

**Always dry-run first.** The script defaults to dry-run; pass `--execute` to operate.

1. Dry-run to see what would happen:

```bash
uv run ${CLAUDE_SKILL_DIR}/scripts/immich_sd_sync.py /Volumes/X-T5
```

2. Review with the user:
   - Count of RAW files headed to NAS, organized by date folder
   - Count of JPEGs/videos headed to Immich
   - How many would be skipped as already-present
   - Any errors (missing EXIF, RAW_DEST unreachable, etc.)

3. Execute:

```bash
uv run ${CLAUDE_SKILL_DIR}/scripts/immich_sd_sync.py /Volumes/X-T5 --execute
```

4. Optional flags to suggest:
   - `--album "X-T5 March 2026"` — add Immich uploads to a named album
   - `--delete-after` — remove files from SD card after confirmed success
   - `--verbose` — show per-file detail including already-present files

## Common shapes

**Sync and album in one go:**

```bash
uv run ${CLAUDE_SKILL_DIR}/scripts/immich_sd_sync.py /Volumes/X-T5 --execute --album "X-T5 March 2026"
```

**Sync, album, and clear the card:**

```bash
uv run ${CLAUDE_SKILL_DIR}/scripts/immich_sd_sync.py /Volumes/X-T5 --execute --album "X-T5 March 2026" --delete-after
```

## Safety

- Dry-run by default. Never pass `--execute` without showing the user the dry-run.
- `--delete-after` only removes from SD after RAW size validation and Immich upload confirm success.
- RAW copies validated by size check before any SD-side deletion.
- If `RAW_DEST` is unreachable (NAS not mounted), the script will refuse to proceed for RAW files.
