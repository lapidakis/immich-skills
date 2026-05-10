---
name: dedupe
description: Find and remove duplicate assets in a self-hosted Immich library. Use when the user mentions cleaning up Immich duplicates, removing +N filename variants (e.g. DSCF5474+1.jpg), de-duping HEIC/JPG pairs, stacking RAW+JPG, or generally tidying an Immich library. Soft-delete only (assets go to Immich trash, recoverable).
allowed-tools: Bash(uv run *)
---

# Immich Dedupe

Removes duplicate asset groups from Immich. Handles five patterns by default:

- `+N` suffix (e.g., `DSCF5474+1.jpg` vs `DSCF5474.jpg`) — deletes the `+N` variant
- `-edited` suffix — deletes the edited copy, keeps the original
- HEIC + JPG pairs — keeps HEIC, deletes JPG
- RAW + JPG pairs — stacks them (JPG as primary), no deletion
- UUID filename vs camera filename — keeps the camera-named file

Also handles 3+ asset groups by applying the same patterns to delete only the clearly-bad assets.

## Rules are configurable

Rules can be tuned via a TOML file. Resolution order (first match wins):

1. `--rules <path>` — explicit CLI flag
2. `$IMMICH_DEDUPE_RULES` — env var
3. `./dedupe.toml` — current working directory
4. `~/.config/immich-skills/dedupe.toml` — user global config
5. Built-in defaults

Each invocation prints which rules source is active (or "built-in defaults"). See `dedupe.toml.example` in the plugin repo for the full schema. Common tunings:

- Disable a rule entirely: `[rules.edited]\nenabled = false`
- Flip HEIC+JPG keep preference: `[rules.heic_jpg]\nkeep = "jpg"`
- Make RAW the stack primary: `[rules.raw_jpg]\nkeep = "raw"`
- Add custom RAW extensions: `[extensions]\nraw_extra = [".3fr"]`

## Prerequisites

Required environment variables (recommended setup is the `env` block in `~/.claude/settings.json` — see the plugin README):

- `IMMICH_URL` — your Immich base URL (e.g. `https://immich.example.com`)
- `IMMICH_API_KEY` — API key with `asset.read`, `asset.delete`, `duplicate.read` permissions

If either is missing, the script will exit with a clear error. Direct the user to the README's "Configure" section.

## Workflow

**Always start with a dry-run.** The script defaults to dry-run; you must pass `--execute` to actually delete. Show the user the dry-run output before running with `--execute`.

1. Dry-run first:

```bash
uv run ${CLAUDE_SKILL_DIR}/scripts/immich_cleanup.py
```

2. Review the output with the user. Look for:
   - Total groups found
   - How many would be deleted vs stacked vs skipped
   - Any "validation fail" entries (size or datetime mismatch beyond tolerance)

3. If anything looks wrong, run with `--verbose` to see why groups were skipped:

```bash
uv run ${CLAUDE_SKILL_DIR}/scripts/immich_cleanup.py --verbose
```

4. When the user is satisfied, execute:

```bash
uv run ${CLAUDE_SKILL_DIR}/scripts/immich_cleanup.py --execute
```

5. After executing, remind the user that deletions are soft (Immich trash). They can review and restore from `https://<immich>/trash` before emptying.

## Tuning tolerances

For a one-off override (won't persist), use the CLI flags:

```bash
uv run ${CLAUDE_SKILL_DIR}/scripts/immich_cleanup.py --size-tolerance 5 --time-tolerance 120 --execute
```

Defaults: 1% size, 60s datetime. The CLI flags only apply to rules where the corresponding check is enabled, and they have no effect on rules that opt out via `respect_cli_overrides = false` (UUID does this by default to preserve its 24-hour tolerance).

For persistent tuning, write a `./dedupe.toml` instead — see the "Rules are configurable" section above.

## Safety

- Dry-run is the default. Never pass `--execute` without showing the user the dry-run first.
- Deletions are soft (trash) unless the user later empties the trash.
- The script validates filename pattern AND size/time correspondence before acting on a group.
