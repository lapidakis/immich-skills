#!/usr/bin/env -S uv run --script
#
# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "requests",
#   "python-dotenv",
# ]
# ///

"""
Immich SD Card Sync Script

Routes files from an SD card based on whether RAW_DEST is configured.

  RAW_DEST set (two-tier mode):
    - JPEGs, HEIFs, PNGs, videos  → Immich (uploaded via API)
    - RAW files                    → NAS share (YYYY/MM/DD folder structure)

  RAW_DEST unset (single-tier mode):
    - All supported files (RAWs + JPEGs + videos) → Immich

Deduplication for Immich uses two layers:
  1. Metadata pre-check: search by filename + datetime window
  2. Checksum upload: Immich's built-in SHA-1 dedup as a fallback

EXIF dates are read via exiftool (brew install exiftool). Required when
RAW_DEST is set (for accurate YYYY/MM/DD folder placement); recommended
otherwise (improves Immich fileCreatedAt accuracy, but mtime fallback works).

Dry-run by default. Pass --execute to actually move/upload files.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

try:
    import requests
except ImportError:
    print("ERROR: 'requests' not installed. Run: pip install requests python-dotenv")
    sys.exit(1)

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # dotenv is optional; fall back to os.environ

RAW_EXTS = {
    ".raf", ".arw", ".dng", ".cr2", ".cr3", ".nef", ".orf", ".rw2", ".pef",
    ".srw", ".x3f", ".hif",
}

IMMICH_EXTS = {
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif", ".webp", ".tiff", ".tif",
    ".mp4", ".mov", ".avi", ".mkv", ".m4v", ".3gp",
}


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@dataclass
class Config:
    base_url: str
    api_key: str
    source: Path
    raw_dest: Optional[Path]  # None = single-tier mode (all files → Immich)
    device_id: str
    album: Optional[str]
    execute: bool
    delete_after: bool
    verbose: bool


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class ImmichAPIError(Exception):
    def __init__(self, method: str, url: str, status: int, body: str):
        self.status = status
        super().__init__(f"{method} {url} → {status}: {body[:200]}")


# ---------------------------------------------------------------------------
# API Client
# ---------------------------------------------------------------------------

class ImmichClient:
    def __init__(self, config: Config):
        self.base_url = config.base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "x-api-key": config.api_key,
            "Accept": "application/json",
        })

    def _get(self, path: str) -> object:
        url = f"{self.base_url}{path}"
        resp = self.session.get(url, timeout=30)
        if not resp.ok:
            raise ImmichAPIError("GET", url, resp.status_code, resp.text)
        return resp.json()

    def _post(self, path: str, body: dict) -> object:
        url = f"{self.base_url}{path}"
        resp = self.session.post(url, json=body, timeout=30)
        if not resp.ok:
            raise ImmichAPIError("POST", url, resp.status_code, resp.text)
        return resp.json()

    def _put(self, path: str, body: dict) -> object:
        url = f"{self.base_url}{path}"
        resp = self.session.put(url, json=body, timeout=30)
        if not resp.ok:
            raise ImmichAPIError("PUT", url, resp.status_code, resp.text)
        return resp.json()

    def search_by_metadata(self, filename: str, file_size: int) -> Optional[str]:
        """Return asset ID if a matching asset already exists in Immich, else None.

        Matches on filename stem + file size. If the existing asset has no
        fileSizeInByte (e.g. mobile app uploads) and there is exactly one
        result, the filename match alone is treated as sufficient.
        """
        stem = Path(filename).stem
        try:
            resp = self._post("/api/search/metadata", {"originalFileName": stem})
            items = resp.get("assets", {}).get("items", [])
            if not items:
                return None
            # Prefer an exact size match
            for item in items:
                exif = item.get("exifInfo") or {}
                item_size = exif.get("fileSizeInByte")
                if item_size is not None and int(item_size) == file_size:
                    return item["id"]
            # No size data available — trust the filename if unambiguous
            if len(items) == 1:
                return items[0]["id"]
            return None
        except ImmichAPIError:
            return None  # search failure is non-fatal — fall through to upload

    def upload_asset(self, file_path: Path, device_id: str, device_asset_id: str,
                     dt: Optional[datetime]) -> dict:
        """Upload a file. Returns {"id": str, "status": "created"|"duplicate"}."""
        if dt:
            dt_iso = dt.replace(tzinfo=timezone.utc).isoformat()
        else:
            mtime = file_path.stat().st_mtime
            dt_iso = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()

        url = f"{self.base_url}/api/assets"
        with open(file_path, "rb") as f:
            resp = self.session.post(
                url,
                data={
                    "deviceId": device_id,
                    "deviceAssetId": device_asset_id,
                    "fileCreatedAt": dt_iso,
                    "fileModifiedAt": dt_iso,
                    "isFavorite": "false",
                },
                files={"assetData": (file_path.name, f, "application/octet-stream")},
                timeout=300,
            )
        if resp.status_code not in (200, 201):
            raise ImmichAPIError("POST", url, resp.status_code, resp.text)
        return resp.json()

    def get_or_create_album(self, name: str) -> str:
        albums = self._get("/api/albums")
        for album in albums:
            if album.get("albumName") == name:
                return album["id"]
        result = self._post("/api/albums", {"albumName": name})
        return result["id"]

    def add_to_album(self, album_id: str, asset_ids: list) -> None:
        self._put(f"/api/albums/{album_id}/assets", {"ids": asset_ids})


# ---------------------------------------------------------------------------
# EXIF
# ---------------------------------------------------------------------------

def get_exif_datetime(file_path: Path) -> Optional[datetime]:
    """Use exiftool to extract DateTimeOriginal or CreateDate. Falls back to None."""
    try:
        result = subprocess.run(
            ["exiftool", "-json", "-DateTimeOriginal", "-CreateDate", str(file_path)],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return None
        data = json.loads(result.stdout)[0]
        raw = data.get("DateTimeOriginal") or data.get("CreateDate")
        if not raw:
            return None
        # "2026:01:17 08:33:00" or "2026:01:17 08:33:00+00:00"
        return datetime.strptime(raw[:19], "%Y:%m:%d %H:%M:%S")
    except (subprocess.TimeoutExpired, json.JSONDecodeError, ValueError, KeyError,
            FileNotFoundError):
        return None


def get_file_datetime(file_path: Path) -> datetime:
    """EXIF date if available, otherwise file mtime."""
    dt = get_exif_datetime(file_path)
    if dt:
        return dt
    return datetime.fromtimestamp(file_path.stat().st_mtime)


# ---------------------------------------------------------------------------
# File discovery
# ---------------------------------------------------------------------------

def discover_files(source: Path, nas_enabled: bool):
    """Yield (file_path, "raw"|"immich"|"unknown") for all files under source.

    When nas_enabled is False, RAW files are routed to Immich rather than NAS.
    """
    for p in sorted(source.rglob("*")):
        if not p.is_file() or p.name.startswith("."):
            continue
        ext = p.suffix.lower()
        if ext in RAW_EXTS:
            yield p, ("raw" if nas_enabled else "immich")
        elif ext in IMMICH_EXTS:
            yield p, "immich"
        else:
            yield p, "unknown"


# ---------------------------------------------------------------------------
# RAW copy
# ---------------------------------------------------------------------------

def raw_dest_path(file_path: Path, raw_dest: Path, dt: datetime) -> Path:
    return raw_dest / f"{dt.year:04d}" / f"{dt.month:02d}" / f"{dt.day:02d}" / file_path.name


def copy_raw(file_path: Path, dest_file: Path) -> bool:
    """Copy file_path to dest_file. Returns True if copy+validation succeeded."""
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(file_path, dest_file)
    # Validate
    return dest_file.exists() and dest_file.stat().st_size == file_path.stat().st_size


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def format_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


# ---------------------------------------------------------------------------
# Startup checks
# ---------------------------------------------------------------------------

def check_exiftool(required: bool) -> None:
    if shutil.which("exiftool") is not None:
        return
    if required:
        print("ERROR: exiftool not found in PATH (required for RAW → NAS folder structure).")
        print("       Install it with: brew install exiftool")
        sys.exit(1)
    print("WARNING: exiftool not found. EXIF dates will fall back to file mtime.")
    print("         Install with: brew install exiftool")
    print()


def check_raw_dest(raw_dest: Optional[Path]) -> None:
    if raw_dest is None:
        return
    if not raw_dest.exists():
        print(f"ERROR: RAW destination does not exist: {raw_dest}")
        print("       Is the NAS mounted? Check Finder → Locations.")
        sys.exit(1)
    if not os.access(raw_dest, os.W_OK):
        print(f"ERROR: RAW destination is not writable: {raw_dest}")
        sys.exit(1)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync SD card: RAWs → NAS (YYYY/MM/DD), JPEGs/videos → Immich.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
exiftool: brew install exiftool (required when RAW_DEST is set; recommended otherwise)

If RAW_DEST is set (env or --raw-dest), RAWs are copied to that NAS path in
YYYY/MM/DD folders and JPEGs/videos go to Immich. If RAW_DEST is unset,
everything (RAWs + JPEGs + videos) goes to Immich.

Examples:
  uv run immich_sd_sync.py /Volumes/X-T5
  uv run immich_sd_sync.py /Volumes/X-T5 --execute
  uv run immich_sd_sync.py /Volumes/X-T5 --execute --album "X-T5 March 2026"
  uv run immich_sd_sync.py /Volumes/X-T5 --execute --delete-after --verbose
        """,
    )
    parser.add_argument("source", help="SD card mount path")
    parser.add_argument("--url", default=None, help="Immich base URL (default: $IMMICH_URL)")
    parser.add_argument("--api-key", default=None, help="API key (default: $IMMICH_API_KEY)")
    parser.add_argument("--raw-dest", default=None, metavar="PATH",
                        help="RAW destination root (default: $RAW_DEST). "
                             "If unset, RAWs are uploaded to Immich instead of copied to NAS.")
    parser.add_argument("--device-id", default=None, metavar="ID",
                        help="deviceId for Immich uploads (default: SD card folder name)")
    parser.add_argument("--album", default=None, metavar="NAME",
                        help="Add uploaded assets to this Immich album (created if needed)")
    parser.add_argument("--execute", action="store_true",
                        help="Actually perform operations (default is dry-run)")
    parser.add_argument("--delete-after", action="store_true",
                        help="Delete from SD after confirmed success (implies --execute)")
    parser.add_argument("--verbose", action="store_true",
                        help="Show per-file detail including skipped files")
    return parser.parse_args()


def build_config(args: argparse.Namespace) -> Config:
    source = Path(args.source).resolve()
    if not source.exists():
        print(f"ERROR: Source path does not exist: {source}")
        sys.exit(1)
    if not source.is_dir():
        print(f"ERROR: Source path is not a directory: {source}")
        sys.exit(1)

    base_url = args.url or os.environ.get("IMMICH_URL") or ""
    api_key = args.api_key or os.environ.get("IMMICH_API_KEY") or ""
    if not base_url:
        print("ERROR: Immich URL required. Set IMMICH_URL in environment or pass --url.")
        sys.exit(1)
    if not api_key:
        print("ERROR: API key required. Set IMMICH_API_KEY in environment or pass --api-key.")
        sys.exit(1)

    raw_dest_str = args.raw_dest or os.environ.get("RAW_DEST") or ""
    raw_dest = Path(raw_dest_str) if raw_dest_str else None

    execute = args.execute or args.delete_after
    device_id = args.device_id or source.name or "sd-sync"

    return Config(
        base_url=base_url,
        api_key=api_key,
        source=source,
        raw_dest=raw_dest,
        device_id=device_id,
        album=args.album,
        execute=execute,
        delete_after=args.delete_after,
        verbose=args.verbose,
    )


def main() -> None:
    args = parse_args()
    config = build_config(args)

    nas_enabled = config.raw_dest is not None
    check_exiftool(required=nas_enabled)
    check_raw_dest(config.raw_dest)

    mode_label = "[EXECUTE]" if config.execute else "[DRY RUN]"
    routing_label = "two-tier (RAW → NAS, JPEG/video → Immich)" if nas_enabled else "single-tier (all → Immich)"
    print(f"{mode_label} Scanning {config.source} ... [{routing_label}]")

    all_files = list(discover_files(config.source, nas_enabled))
    raw_files = [(p, t) for p, t in all_files if t == "raw"]
    immich_files = [(p, t) for p, t in all_files if t == "immich"]
    unknown_files = [(p, t) for p, t in all_files if t == "unknown"]

    total = len(all_files)
    if nas_enabled:
        routing = f"{len(raw_files)} RAW → NAS, {len(immich_files)} JPEG/video → Immich"
    else:
        routing = f"{len(immich_files)} → Immich (RAWs + JPEGs + videos)"
    print(
        f"{mode_label} Found {total} file(s): {routing}"
        + (f", {len(unknown_files)} skipped (unsupported)" if unknown_files else "")
    )
    if unknown_files and config.verbose:
        for p, _ in unknown_files:
            print(f"  SKIP (unsupported): {p.relative_to(config.source)}")
    print()

    if total == 0:
        print("Nothing to do.")
        return

    client = ImmichClient(config)
    width = len(str(total))

    stats = {
        "raw_copied": 0,
        "raw_skipped": 0,
        "raw_errors": 0,
        "immich_uploaded": 0,
        "immich_preexisting": 0,
        "immich_errors": 0,
        "deleted_local": 0,
    }

    album_asset_ids: List[str] = []

    try:
        # ---- RAW files → NAS ----
        if raw_files:
            print(f"--- RAW → NAS ({len(raw_files)} files) ---")

        for i, (file_path, _) in enumerate(raw_files, 1):
            rel = file_path.relative_to(config.source)
            size = file_path.stat().st_size
            dt = get_file_datetime(file_path)
            dest_file = raw_dest_path(file_path, config.raw_dest, dt)
            dest_rel = dest_file.relative_to(config.raw_dest)

            if not config.execute:
                print(f"  [{i:{width}}/{len(raw_files)}] WOULD COPY: {rel} → RAWs/{dest_rel} ({format_size(size)})")
                stats["raw_copied"] += 1
                continue

            if dest_file.exists():
                stats["raw_skipped"] += 1
                if config.verbose:
                    print(f"  [{i:{width}}/{len(raw_files)}] SKIPPED (NAS): {file_path.name} → already at RAWs/{dest_rel}")
                continue

            try:
                ok = copy_raw(file_path, dest_file)
                if ok:
                    stats["raw_copied"] += 1
                    print(f"  [{i:{width}}/{len(raw_files)}] COPIED: {file_path.name} → RAWs/{dest_rel} ({format_size(size)}) ✓")
                    if config.delete_after:
                        file_path.unlink()
                        stats["deleted_local"] += 1
                else:
                    stats["raw_errors"] += 1
                    print(f"  [{i:{width}}/{len(raw_files)}] ERROR: {file_path.name} → copy validation failed (size mismatch)")
                    if dest_file.exists():
                        dest_file.unlink()  # remove partial copy
            except OSError as e:
                stats["raw_errors"] += 1
                print(f"  [{i:{width}}/{len(raw_files)}] ERROR: {file_path.name}: {e}")

        # ---- → Immich ----
        if immich_files:
            if raw_files:
                print()
            immich_label = "JPEG/video → Immich" if nas_enabled else "→ Immich"
            print(f"--- {immich_label} ({len(immich_files)} files) ---")

        for i, (file_path, _) in enumerate(immich_files, 1):
            rel = file_path.relative_to(config.source)
            size = file_path.stat().st_size
            dt = get_exif_datetime(file_path)  # may be None for videos

            if not config.execute:
                dt_str = dt.strftime("%Y-%m-%d") if dt else "date unknown"
                print(f"  [{i:{width}}/{len(immich_files)}] WOULD UPLOAD: {rel} ({format_size(size)}, {dt_str})")
                stats["immich_uploaded"] += 1
                continue

            # Layer 1: metadata pre-check (filename stem + exact file size)
            try:
                existing_id = client.search_by_metadata(file_path.name, size)
            except Exception:
                existing_id = None

            if existing_id:
                stats["immich_preexisting"] += 1
                if config.verbose:
                    print(f"  [{i:{width}}/{len(immich_files)}] SKIPPED (Immich): {file_path.name} already present (id: {existing_id})")
                continue

            # Layer 2: upload (Immich checksum dedup handles any remaining collisions)
            device_asset_id = str(rel)
            try:
                result = client.upload_asset(file_path, config.device_id, device_asset_id, dt)
                asset_id = result.get("id", "")
                status = result.get("status", "created")

                if status == "duplicate":
                    stats["immich_preexisting"] += 1
                    if config.verbose:
                        print(f"  [{i:{width}}/{len(immich_files)}] DUPLICATE: {file_path.name} (Immich checksum match, id: {asset_id})")
                else:
                    stats["immich_uploaded"] += 1
                    if asset_id:
                        album_asset_ids.append(asset_id)
                    print(f"  [{i:{width}}/{len(immich_files)}] UPLOADED: {file_path.name} ({format_size(size)}, id: {asset_id})")

                    if config.delete_after:
                        file_path.unlink()
                        stats["deleted_local"] += 1

            except (ImmichAPIError, requests.RequestException, OSError) as e:
                stats["immich_errors"] += 1
                print(f"  [{i:{width}}/{len(immich_files)}] ERROR: {file_path.name}: {e}")

    except KeyboardInterrupt:
        print("\n\nInterrupted — partial results:")

    # ---- Album ----
    if config.album and album_asset_ids and config.execute:
        try:
            album_id = client.get_or_create_album(config.album)
            client.add_to_album(album_id, album_asset_ids)
            print(f"\nAdded {len(album_asset_ids)} asset(s) to album \"{config.album}\"")
        except (ImmichAPIError, requests.RequestException) as e:
            print(f"\nWARNING: Failed to add assets to album: {e}")
    elif config.album and not config.execute and stats["immich_uploaded"] > 0:
        print(f"\nWould add {stats['immich_uploaded']} asset(s) to album \"{config.album}\"")

    # ---- Summary ----
    verb = "" if config.execute else "would "
    raw_total = stats["raw_copied"] + stats["raw_skipped"] + stats["raw_errors"]
    immich_total = stats["immich_uploaded"] + stats["immich_preexisting"] + stats["immich_errors"]
    total_errors = stats["raw_errors"] + stats["immich_errors"]

    immich_summary = f"{immich_total} Immich: {stats['immich_uploaded']} {verb}uploaded, {stats['immich_preexisting']} already present"
    if stats["immich_errors"]:
        immich_summary += f", {stats['immich_errors']} errors"

    if nas_enabled:
        raw_summary = f"{raw_total} RAW: {stats['raw_copied']} {verb}copied, {stats['raw_skipped']} skipped"
        if stats["raw_errors"]:
            raw_summary += f", {stats['raw_errors']} errors"
        print(f"\nSummary: {raw_summary} | {immich_summary}")
    else:
        print(f"\nSummary: {immich_summary}")
    if stats["deleted_local"]:
        print(f"         {stats['deleted_local']} file(s) deleted from SD card")

    if not config.execute and (stats["raw_copied"] + stats["immich_uploaded"]) > 0:
        print(f"\nRun with --execute to perform these operations.")
    elif total_errors:
        print(f"\n{total_errors} error(s) — check output above. Files with errors were NOT deleted from SD.")


if __name__ == "__main__":
    main()
