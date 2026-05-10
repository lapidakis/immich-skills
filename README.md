# immich-skills

A [Claude Code](https://claude.ai/code) plugin for managing a self-hosted [Immich](https://immich.app) library. Two skills:

- **`immich:dedupe`** — Find and remove duplicate asset groups (`+N` suffix, `-edited`, HEIC+JPG, RAW+JPG stack, UUID vs camera filename). Soft-delete only. Rules are configurable via TOML — drop a `dedupe.toml` in the working directory to tune patterns, ordering, tolerances, or RAW extensions. See `dedupe.toml.example` for the full schema.
- **`immich:sd-sync`** — Sync an SD card to Immich, with optional NAS routing for RAWs. By default everything goes to Immich. If `RAW_DEST` is configured, RAWs are routed to that NAS path in `YYYY/MM/DD` folders (date from EXIF) and JPEGs/videos go to Immich. Either way, avoids the `+N` collisions that happen when copying directly into Immich's watched folder.

Both skills default to dry-run. You must opt in with `--execute` to actually delete or sync.

## Install

```bash
claude /plugin install lapidakis/immich-skills
```

Or clone and load locally for development:

```bash
git clone https://github.com/lapidakis/immich-skills.git
claude --plugin-dir ./immich-skills
```

## Configure

Both skills read from environment variables. Required:

- `IMMICH_URL` — your Immich base URL (e.g. `https://immich.example.com`)
- `IMMICH_API_KEY` — API key (see permissions below)

For `sd-sync`:

- `RAW_DEST` — *optional*. Root folder for RAW files on NAS (e.g. `/Volumes/Photos/RAWs`). If set, RAWs are split off to NAS in `YYYY/MM/DD` folders. If unset, RAWs go to Immich alongside JPEGs/videos.
- System dependency: `brew install exiftool` — required when `RAW_DEST` is set; recommended otherwise (used for accurate Immich `fileCreatedAt`; falls back to file mtime if missing).

### Recommended: `~/.claude/settings.json`

Add an `env` block to your user-level Claude Code settings. This is the cleanest setup — vars are exported into every Claude Code session automatically, regardless of which directory you're in.

```json
{
  "env": {
    "IMMICH_URL": "https://immich.example.com",
    "IMMICH_API_KEY": "your_api_key_here",
    "RAW_DEST": "/Volumes/Photos/RAWs"
  }
}
```

`RAW_DEST` is optional — drop it if you don't have a NAS or just want everything in Immich.

If you already have other settings, merge the `env` block in alongside them. Don't replace the file.

### Alternatives

- **Shell exports** — drop the three `export IMMICH_URL=...` lines in your `~/.zshrc` / `~/.bashrc`. Works for both Claude Code and standalone CLI use.
- **Standalone CLI only** — if you're running the bundled scripts directly via `uv run` (outside Claude Code), the scripts also fall back to a `.env` file in the *current working directory* via `python-dotenv`. See `.env.example` in this repo for the format.

### Don't

- **Don't commit a `.env` into the plugin install directory.** Plugin updates may overwrite or move the install dir, and any committed `.env` would leak the key in version control.
- **Don't put `IMMICH_API_KEY` in a project-level `.claude/settings.json`** that's checked into a shared repo. Use `.claude/settings.local.json` (gitignored) or the user-level file above.

## API key permissions

| Skill | Required scopes |
|---|---|
| `immich:dedupe` | `asset.read`, `asset.delete`, `duplicate.read` |
| `immich:sd-sync` | `asset.upload`, `asset.read` (+ `album.create`, `album.addAsset` if using `--album`) |

## Usage in Claude Code

Just ask:

> "Clean up my Immich duplicates"

> "Sync my X-T5 card and add it to a March 2026 album"

The skill will dry-run first, show you the plan, then execute on confirmation.

## Direct invocation

The bundled scripts also work standalone via `uv` (no virtualenv setup needed):

```bash
uv run skills/dedupe/scripts/immich_cleanup.py
uv run skills/sd-sync/scripts/immich_sd_sync.py /Volumes/X-T5
```

## Safety

- **Dry-run is the default.** Both scripts require `--execute` to actually act.
- **Deletes are soft.** `immich:dedupe` sends to Immich trash; nothing is permanently removed until you empty the trash from Immich.
- **SD deletion is opt-in.** `immich:sd-sync` only removes from the SD card with `--delete-after`, and only after RAW copy size and Immich upload are confirmed.

## License

MIT
