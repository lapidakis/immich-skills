#!/usr/bin/env -S uv run --script
#
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "requests",
#   "python-dotenv",
# ]
# ///

"""
Immich Duplicate Cleanup Script

Identifies duplicate asset groups in Immich and applies cleanup rules:
  - +N suffix         → delete the +N variant
  - -edited suffix    → delete the edited copy
  - HEIC + JPG pair   → keep HEIC, delete JPG
  - RAW + JPG pair    → stack (JPG primary)
  - UUID vs named     → keep camera-named, delete UUID

Rules are configurable via TOML. Resolution order (first match wins):
  1. --rules <path>
  2. $IMMICH_DEDUPE_RULES
  3. ./dedupe.toml (cwd)
  4. ~/.config/immich-skills/dedupe.toml
  5. Built-in defaults

See dedupe.toml.example in the plugin repo for the full schema.

Dry-run by default. Pass --execute to actually delete.
"""

import argparse
import os
import re
import sys
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Set, Tuple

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

PLUS_N_PATTERN = re.compile(r'^(.+?)(\+\d+)(\.[^.]+)$', re.IGNORECASE)
EDITED_PATTERN = re.compile(r'-edited(\.[^.]+)?$', re.IGNORECASE)
UUID_PATTERN = re.compile(r'^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}\.[^.]+$', re.IGNORECASE)
DEFAULT_RAW_EXTS = {'.raf', '.arw', '.dng', '.cr2', '.cr3', '.nef', '.orf', '.rw2', '.pef', '.srw', '.x3f', '.hif'}

KNOWN_RULES = ("plus_n", "edited", "heic_jpg", "raw_jpg", "uuid")


# ---------------------------------------------------------------------------
# Rules (configurable via TOML)
# ---------------------------------------------------------------------------

@dataclass
class RuleConfig:
    enabled: bool = True
    check_size: bool = False
    check_time: bool = True
    size_tolerance_pct: float = 1.0
    time_tolerance_sec: int = 60
    keep: Optional[str] = None  # heic_jpg: "heic"|"jpg" — raw_jpg: "jpg"|"raw" (becomes stack primary)
    respect_cli_overrides: bool = True


@dataclass
class Rules:
    plus_n: RuleConfig
    edited: RuleConfig
    heic_jpg: RuleConfig
    raw_jpg: RuleConfig
    uuid: RuleConfig
    order: List[str]
    raw_extensions: Set[str]
    source_label: str = "built-in defaults"

    def get(self, name: str) -> RuleConfig:
        return getattr(self, name)


# Built-in defaults — match the historical hardcoded behavior of the script.
DEFAULT_RULES_DICT = {
    "plus_n":   {"enabled": True, "check_size": True,  "check_time": True,  "size_tolerance_pct": 1.0, "time_tolerance_sec": 60},
    "edited":   {"enabled": True, "check_size": False, "check_time": False},
    "heic_jpg": {"enabled": True, "check_size": False, "check_time": True,  "time_tolerance_sec": 60,    "keep": "heic"},
    "raw_jpg":  {"enabled": True, "check_size": False, "check_time": True,  "time_tolerance_sec": 60,    "keep": "jpg"},
    "uuid":     {"enabled": True, "check_size": False, "check_time": True,  "time_tolerance_sec": 86400, "respect_cli_overrides": False},
}
DEFAULT_ORDER = ["plus_n", "edited", "heic_jpg", "raw_jpg", "uuid"]


def discover_rules_path(cli_path: Optional[str]) -> Optional[Path]:
    """Find the active rules file using the documented resolution order. Returns None if none found."""
    if cli_path:
        p = Path(cli_path).expanduser()
        if not p.exists():
            print(f"ERROR: --rules path does not exist: {p}")
            sys.exit(1)
        return p
    env_path = os.environ.get("IMMICH_DEDUPE_RULES")
    if env_path:
        p = Path(env_path).expanduser()
        if not p.exists():
            print(f"ERROR: $IMMICH_DEDUPE_RULES path does not exist: {p}")
            sys.exit(1)
        return p
    cwd_path = Path.cwd() / "dedupe.toml"
    if cwd_path.exists():
        return cwd_path
    user_path = Path.home() / ".config" / "immich-skills" / "dedupe.toml"
    if user_path.exists():
        return user_path
    return None


def build_rules(rules_path: Optional[Path], cli_size_tol: Optional[float], cli_time_tol: Optional[int]) -> Rules:
    """Load TOML overrides (if any), merge with defaults, then apply CLI fallbacks."""
    toml_data: dict = {}
    label = "built-in defaults"
    if rules_path:
        try:
            with open(rules_path, "rb") as f:
                toml_data = tomllib.load(f)
            label = str(rules_path)
        except (OSError, tomllib.TOMLDecodeError) as e:
            print(f"ERROR: Failed to load rules from {rules_path}: {e}")
            sys.exit(1)

    rules_section = toml_data.get("rules", {}) or {}

    # Validate rule names
    for name in rules_section:
        if name not in KNOWN_RULES:
            print(f"WARNING: unknown rule '{name}' in {rules_path} — ignored. Known: {', '.join(KNOWN_RULES)}")

    rule_configs = {}
    for name in KNOWN_RULES:
        merged = dict(DEFAULT_RULES_DICT[name])
        merged.update({k: v for k, v in (rules_section.get(name) or {}).items() if k in RuleConfig.__dataclass_fields__})
        rule_configs[name] = RuleConfig(**merged)

    # CLI fallback: applies last, only to rules with respect_cli_overrides=True
    for name, rc in rule_configs.items():
        if not rc.respect_cli_overrides:
            continue
        if cli_size_tol is not None and rc.check_size:
            rc.size_tolerance_pct = cli_size_tol
        if cli_time_tol is not None and rc.check_time:
            rc.time_tolerance_sec = cli_time_tol

    order_override = (toml_data.get("order") or {}).get("patterns")
    if order_override:
        for n in order_override:
            if n not in KNOWN_RULES:
                print(f"WARNING: unknown rule '{n}' in [order].patterns — ignored.")
        order = [n for n in order_override if n in KNOWN_RULES]
        # Append any known rules omitted from the override at the end (so users can't accidentally drop a rule by reordering)
        for n in DEFAULT_ORDER:
            if n not in order:
                order.append(n)
    else:
        order = list(DEFAULT_ORDER)

    ext_section = toml_data.get("extensions") or {}
    raw_exts = {e.lower() for e in (ext_section.get("raw") or DEFAULT_RAW_EXTS)}
    raw_exts |= {e.lower() for e in (ext_section.get("raw_extra") or [])}

    return Rules(
        plus_n=rule_configs["plus_n"],
        edited=rule_configs["edited"],
        heic_jpg=rule_configs["heic_jpg"],
        raw_jpg=rule_configs["raw_jpg"],
        uuid=rule_configs["uuid"],
        order=order,
        raw_extensions=raw_exts,
        source_label=label,
    )


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@dataclass
class Config:
    base_url: str
    api_key: str
    execute: bool
    rules: Rules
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
            "Content-Type": "application/json",
        })

    def _get(self, path: str) -> dict:
        url = f"{self.base_url}{path}"
        resp = self.session.get(url, timeout=30)
        if not resp.ok:
            raise ImmichAPIError("GET", url, resp.status_code, resp.text)
        return resp.json()

    def _delete(self, path: str, body: dict) -> None:
        url = f"{self.base_url}{path}"
        resp = self.session.delete(url, json=body, timeout=30)
        if not resp.ok:
            raise ImmichAPIError("DELETE", url, resp.status_code, resp.text)

    def get_duplicates(self) -> list:
        return self._get("/api/duplicates")

    def get_asset(self, asset_id: str) -> dict:
        return self._get(f"/api/asset/{asset_id}")

    def delete_assets(self, asset_ids: list, force: bool = False) -> None:
        self._delete("/api/assets", {"ids": asset_ids, "force": force})

    def create_stack(self, primary_id: str, secondary_ids: list) -> dict:
        """Stack assets together. primary_id is shown as the cover image."""
        url = f"{self.base_url}/api/stacks"
        resp = self.session.post(url, json={"assetIds": [primary_id] + secondary_ids}, timeout=30)
        if not resp.ok:
            raise ImmichAPIError("POST", url, resp.status_code, resp.text)
        return resp.json()


# ---------------------------------------------------------------------------
# Analysis (pure functions)
# ---------------------------------------------------------------------------

def find_plus_n_pair(assets: list) -> Optional[Tuple[dict, dict]]:
    """
    Given exactly 2 assets, find the one with a +N suffix and confirm the
    base name matches the other asset's filename.

    Uses the basename of originalPath — Immich strips +N from originalFileName
    but preserves it in the path.

    Returns (keep, delete_candidate) or None if no clear pair found.
    """
    if len(assets) != 2:
        return None

    a, b = assets
    name_a = os.path.basename((a.get("originalPath") or "").strip())
    name_b = os.path.basename((b.get("originalPath") or "").strip())

    match_a = PLUS_N_PATTERN.match(name_a)
    match_b = PLUS_N_PATTERN.match(name_b)

    # Exactly one should have the +N pattern
    if match_a and match_b:
        return None  # both have +N — ambiguous
    if not match_a and not match_b:
        return None  # neither has +N

    if match_a:
        plus_n_asset, clean_asset = a, b
        base_name = match_a.group(1) + match_a.group(3)  # strip the +N
        clean_name = name_b
    else:
        plus_n_asset, clean_asset = b, a
        base_name = match_b.group(1) + match_b.group(3)
        clean_name = name_a

    # Confirm the stripped name matches the clean asset's filename
    if base_name.lower() != clean_name.lower():
        return None  # names don't correspond

    return clean_asset, plus_n_asset  # (keep, delete)


def _asset_names(asset: dict) -> tuple:
    """Return (path_basename, originalFileName) both lowercased for matching."""
    path_name = os.path.basename((asset.get("originalPath") or "")).lower()
    file_name = (asset.get("originalFileName") or "").lower()
    return path_name, file_name


def find_edited_pair(assets: list) -> Optional[Tuple[dict, dict]]:
    """
    Given exactly 2 assets, find the one with '-edited' in its filename or path
    and return (keep, delete_candidate). The other asset must not have '-edited'.

    Checks both originalPath basename and originalFileName.
    Returns None if the pattern is ambiguous or absent.
    """
    if len(assets) != 2:
        return None

    a, b = assets

    def has_edited(asset: dict) -> bool:
        path_name, file_name = _asset_names(asset)
        return bool(EDITED_PATTERN.search(path_name) or EDITED_PATTERN.search(file_name))

    a_edited = has_edited(a)
    b_edited = has_edited(b)

    if a_edited and b_edited:
        return None  # both edited — ambiguous
    if not a_edited and not b_edited:
        return None  # neither edited

    if a_edited:
        return b, a  # (keep, delete)
    return a, b


def find_heic_jpg_pair(assets: list, keep: str = "heic") -> Optional[Tuple[dict, dict]]:
    """
    Given exactly 2 assets with the same base filename where one is HEIC and
    the other is JPG, return (keeper, delete_candidate) based on `keep`
    preference ("heic" or "jpg").
    """
    if len(assets) != 2:
        return None

    a, b = assets
    name_a = os.path.basename((a.get("originalPath") or "").strip())
    name_b = os.path.basename((b.get("originalPath") or "").strip())

    base_a, ext_a = os.path.splitext(name_a)
    base_b, ext_b = os.path.splitext(name_b)

    if base_a.lower() != base_b.lower():
        return None  # different base names

    ext_a = ext_a.lower()
    ext_b = ext_b.lower()

    if {ext_a, ext_b} == {".heic", ".jpg"} or {ext_a, ext_b} == {".heic", ".jpeg"}:
        heic = a if ext_a == ".heic" else b
        jpg = b if ext_a == ".heic" else a
        if keep == "jpg":
            return jpg, heic  # (keep, delete)
        return heic, jpg

    return None


def find_raw_jpg_pair(assets: list, raw_exts: Set[str], keep: str = "jpg") -> Optional[Tuple[dict, dict]]:
    """
    Given exactly 2 assets with the same base filename where one is a RAW format
    and the other is JPG, return (primary, secondary) based on `keep`
    preference ("jpg" or "raw"). The keeper becomes the stack cover.
    """
    if len(assets) != 2:
        return None

    a, b = assets
    name_a = os.path.basename((a.get("originalPath") or "").strip())
    name_b = os.path.basename((b.get("originalPath") or "").strip())

    base_a, ext_a = os.path.splitext(name_a)
    base_b, ext_b = os.path.splitext(name_b)

    if base_a.lower() != base_b.lower():
        return None

    ext_a, ext_b = ext_a.lower(), ext_b.lower()
    a_is_raw = ext_a in raw_exts
    b_is_raw = ext_b in raw_exts

    if a_is_raw == b_is_raw:
        return None  # both RAW or neither RAW

    jpg_asset = b if a_is_raw else a
    raw_asset = a if a_is_raw else b
    if keep == "raw":
        return raw_asset, jpg_asset  # (primary/raw, secondary/jpg)
    return jpg_asset, raw_asset  # (primary/jpg, secondary/raw)


def find_uuid_named_pair(assets: list) -> Optional[Tuple[dict, dict]]:
    """
    Given exactly 2 assets where one has a UUID filename and the other has a
    human/camera filename, keep the named one and delete the UUID one.

    Size is not checked — the UUID copy may be a different compression of the
    same image. The camera filename is always considered the original.

    Returns (keep, delete_candidate) or None.
    """
    if len(assets) != 2:
        return None

    a, b = assets
    name_a = os.path.basename((a.get("originalPath") or "").strip())
    name_b = os.path.basename((b.get("originalPath") or "").strip())

    a_uuid = bool(UUID_PATTERN.match(name_a))
    b_uuid = bool(UUID_PATTERN.match(name_b))

    if a_uuid == b_uuid:
        return None  # both or neither are UUIDs

    uuid_asset = a if a_uuid else b
    named_asset = b if a_uuid else a
    return named_asset, uuid_asset  # (keep, delete)


def _try_plus_n(assets: list, names: list, n: int) -> Optional[Tuple[list, list, str, str, str]]:
    if n == 2:
        pair = find_plus_n_pair(assets)
        if pair:
            return [pair[0]], [pair[1]], "+N suffix", "delete", "plus_n"
    else:
        plus_n_idx = [i for i, nm in enumerate(names) if PLUS_N_PATTERN.match(nm)]
        if 1 <= len(plus_n_idx) < n:
            keepers = [assets[i] for i in range(n) if i not in plus_n_idx]
            deletions = [assets[i] for i in plus_n_idx]
            return keepers, deletions, "+N suffix", "delete", "plus_n"
    return None


def _try_edited(assets: list, names: list, n: int) -> Optional[Tuple[list, list, str, str, str]]:
    def has_edited(asset: dict) -> bool:
        path_name, file_name = _asset_names(asset)
        return bool(EDITED_PATTERN.search(path_name) or EDITED_PATTERN.search(file_name))

    if n == 2:
        pair = find_edited_pair(assets)
        if pair:
            return [pair[0]], [pair[1]], "-edited suffix", "delete", "edited"
    else:
        edited_idx = [i for i, a in enumerate(assets) if has_edited(a)]
        if 1 <= len(edited_idx) < n:
            keepers = [assets[i] for i in range(n) if i not in edited_idx]
            deletions = [assets[i] for i in edited_idx]
            return keepers, deletions, "-edited suffix", "delete", "edited"
    return None


def _try_heic_jpg(assets: list, n: int, keep: str) -> Optional[Tuple[list, list, str, str, str]]:
    # 2-asset only — requires same base name
    if n != 2:
        return None
    pair = find_heic_jpg_pair(assets, keep=keep)
    if pair:
        return [pair[0]], [pair[1]], f"HEIC+JPG (keep {keep.upper()})", "delete", "heic_jpg"
    return None


def _try_raw_jpg(assets: list, n: int, raw_exts: Set[str], keep: str) -> Optional[Tuple[list, list, str, str, str]]:
    # 2-asset only — requires same base name
    if n != 2:
        return None
    pair = find_raw_jpg_pair(assets, raw_exts=raw_exts, keep=keep)
    if pair:
        return [pair[0]], [pair[1]], f"RAW+JPG (stack, primary={keep.upper()})", "stack", "raw_jpg"
    return None


def _try_uuid(assets: list, names: list, n: int) -> Optional[Tuple[list, list, str, str, str]]:
    if n == 2:
        pair = find_uuid_named_pair(assets)
        if pair:
            return [pair[0]], [pair[1]], "UUID (keep named)", "delete", "uuid"
    else:
        uuid_idx = [i for i, nm in enumerate(names) if UUID_PATTERN.match(nm)]
        if 1 <= len(uuid_idx) < n:
            keepers = [assets[i] for i in range(n) if i not in uuid_idx]
            deletions = [assets[i] for i in uuid_idx]
            return keepers, deletions, "UUID (keep named)", "delete", "uuid"
    return None


def find_cleanup_candidates(assets: list, rules: Rules) -> Optional[Tuple[list, list, str, str, str]]:
    """
    Try cleanup patterns in `rules.order`, skipping disabled rules.

    Returns (keepers, to_action, reason, action, rule_name) or None.
    action is "delete" or "stack".
    """
    n = len(assets)
    if n < 2:
        return None

    names = [os.path.basename(a.get("originalPath") or "") for a in assets]

    for rule_name in rules.order:
        rc = rules.get(rule_name)
        if not rc.enabled:
            continue

        if rule_name == "plus_n":
            result = _try_plus_n(assets, names, n)
        elif rule_name == "edited":
            result = _try_edited(assets, names, n)
        elif rule_name == "heic_jpg":
            result = _try_heic_jpg(assets, n, rc.keep or "heic")
        elif rule_name == "raw_jpg":
            result = _try_raw_jpg(assets, n, rules.raw_extensions, rc.keep or "jpg")
        elif rule_name == "uuid":
            result = _try_uuid(assets, names, n)
        else:
            continue

        if result is not None:
            return result

    return None


def get_file_size(asset: dict) -> Optional[int]:
    exif = asset.get("exifInfo") or {}
    size = exif.get("fileSizeInByte")
    if size is not None:
        return int(size)
    return None


def parse_datetime(iso_str: str) -> Optional[datetime]:
    if not iso_str:
        return None
    try:
        # Handle both 'Z' suffix and '+00:00'
        s = iso_str.replace("Z", "+00:00")
        return datetime.fromisoformat(s)
    except (ValueError, AttributeError):
        return None


def get_asset_datetime(asset: dict) -> Optional[datetime]:
    exif = asset.get("exifInfo") or {}
    raw = exif.get("dateTimeOriginal") or asset.get("fileCreatedAt")
    return parse_datetime(raw)


def validate_pair(
    keep: dict,
    delete_candidate: dict,
    size_tolerance_pct: float,
    time_tolerance_sec: int,
    check_size: bool = True,
    check_time: bool = True,
) -> Tuple[bool, str]:
    """Returns (is_valid, reason)."""
    if check_size:
        size_keep = get_file_size(keep)
        size_del = get_file_size(delete_candidate)

        if size_keep is None or size_del is None:
            return False, "File size unavailable"

        if size_keep > 0 and size_del > 0:
            larger = max(size_keep, size_del)
            diff_pct = abs(size_keep - size_del) / larger * 100
            if diff_pct > size_tolerance_pct:
                return False, (
                    f"Size differs by {diff_pct:.1f}% "
                    f"(limit {size_tolerance_pct}%): "
                    f"{size_keep:,} vs {size_del:,} bytes"
                )

    if check_time:
        dt_keep = get_asset_datetime(keep)
        dt_del = get_asset_datetime(delete_candidate)

        if dt_keep is None or dt_del is None:
            return False, "Creation datetime unavailable"

        diff_sec = abs((dt_keep - dt_del).total_seconds())
        if diff_sec > time_tolerance_sec:
            return False, (
                f"Datetime differs by {diff_sec:.0f}s "
                f"(limit {time_tolerance_sec}s)"
            )

    return True, "ok"


def format_size(n: Optional[int]) -> str:
    if n is None:
        return "unknown"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Identify and clean up duplicate assets in Immich. Rules are configurable via TOML.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Rule resolution order (first match wins):
  1. --rules <path>
  2. $IMMICH_DEDUPE_RULES
  3. ./dedupe.toml (cwd)
  4. ~/.config/immich-skills/dedupe.toml
  5. Built-in defaults

See dedupe.toml.example in the plugin repo for the full schema.

Examples:
  uv run immich_cleanup.py                    # dry-run with default rules
  uv run immich_cleanup.py --verbose          # dry-run with skip details
  uv run immich_cleanup.py --execute          # apply default rules
  uv run immich_cleanup.py --rules my.toml --execute
  uv run immich_cleanup.py --size-tolerance 5 --time-tolerance 120 --execute  # one-off override
        """,
    )
    parser.add_argument("--url", default=None, help="Immich base URL (default: $IMMICH_URL)")
    parser.add_argument("--api-key", default=None, help="API key (default: $IMMICH_API_KEY)")
    parser.add_argument("--rules", default=None, metavar="PATH",
                        help="Path to a TOML rules file. Overrides built-in defaults and any auto-discovered config.")
    parser.add_argument("--size-tolerance", type=float, default=None, metavar="PCT",
                        help="File size tolerance in %% (one-off override). Per-rule values in TOML are preferred for persistent tuning.")
    parser.add_argument("--time-tolerance", type=int, default=None, metavar="SEC",
                        help="Datetime tolerance in seconds (one-off override). Does not affect rules with respect_cli_overrides=false (e.g. uuid).")
    parser.add_argument("--execute", action="store_true",
                        help="Actually delete/stack assets (default is dry-run)")
    parser.add_argument("--verbose", action="store_true",
                        help="Show details for skipped groups")
    return parser.parse_args()


def build_config(args: argparse.Namespace) -> Config:
    base_url = args.url or os.environ.get("IMMICH_URL") or ""
    api_key = args.api_key or os.environ.get("IMMICH_API_KEY") or ""

    if not base_url:
        print("ERROR: Immich URL required. Set IMMICH_URL in environment or pass --url.")
        sys.exit(1)
    if not api_key:
        print("ERROR: API key required. Set IMMICH_API_KEY in environment or pass --api-key.")
        sys.exit(1)

    rules_path = discover_rules_path(args.rules)
    rules = build_rules(rules_path, args.size_tolerance, args.time_tolerance)

    return Config(
        base_url=base_url,
        api_key=api_key,
        execute=args.execute,
        rules=rules,
        verbose=args.verbose,
    )


def main() -> None:
    args = parse_args()
    config = build_config(args)
    client = ImmichClient(config)

    mode_label = "[EXECUTE]" if config.execute else "[DRY RUN]"
    print(f"{mode_label} Fetching duplicate groups from {config.base_url}...")
    print(f"{mode_label} Rules source: {config.rules.source_label}")
    enabled_rules = [n for n in config.rules.order if config.rules.get(n).enabled]
    disabled_rules = [n for n in KNOWN_RULES if not config.rules.get(n).enabled]
    print(f"{mode_label} Active rules (in order): {', '.join(enabled_rules) or '(none)'}"
          + (f" — disabled: {', '.join(disabled_rules)}" if disabled_rules else ""))

    try:
        groups = client.get_duplicates()
    except ImmichAPIError as e:
        print(f"ERROR: Failed to fetch duplicates: {e}")
        sys.exit(1)
    except requests.RequestException as e:
        print(f"ERROR: Network error: {e}")
        sys.exit(1)

    print(f"{mode_label} Found {len(groups)} duplicate group(s)\n")

    stats = {
        "total": len(groups),
        "deleted": 0,
        "stacked": 0,
        "no_pattern": 0,
        "validation_fail": 0,
        "ambiguous": 0,
        "error": 0,
    }

    try:
        for group in groups:
            assets = group.get("assets") or []
            group_id = group.get("duplicateId", "unknown")

            # Gate 1: need at least 2 assets
            if len(assets) < 2:
                continue

            # Gate 2: pattern match
            result = find_cleanup_candidates(assets, config.rules)
            if result is None:
                if len(assets) > 3:
                    stats["ambiguous"] += 1
                    if config.verbose:
                        names = [os.path.basename(a.get("originalPath", "?")) for a in assets]
                        print(f"  SKIP [{group_id}]: {len(assets)} assets, no clear pattern — {', '.join(names)}")
                else:
                    stats["no_pattern"] += 1
                    if config.verbose:
                        names = [os.path.basename(a.get("originalPath", "?")) for a in assets]
                        print(f"  SKIP [{group_id}]: no pattern — {' / '.join(names)}")
                continue

            keepers, to_action, match_reason, action, rule_name = result
            rc = config.rules.get(rule_name)

            # Gate 3: ensure file sizes are available for validation
            if rc.check_size:
                try:
                    keepers = [
                        client.get_asset(a["id"]) if get_file_size(a) is None else a
                        for a in keepers
                    ]
                    to_action = [
                        client.get_asset(a["id"]) if get_file_size(a) is None else a
                        for a in to_action
                    ]
                except (ImmichAPIError, requests.RequestException) as e:
                    stats["error"] += 1
                    print(f"  ERROR [{group_id}]: failed to fetch asset details: {e}")
                    continue

            # Gate 4: validate each candidate against at least one keeper
            failed = False
            for candidate in to_action:
                dt_cand = get_asset_datetime(candidate)
                best_keeper = keepers[0]
                if dt_cand:
                    best_keeper = min(
                        keepers,
                        key=lambda k: abs((get_asset_datetime(k) - dt_cand).total_seconds())
                        if get_asset_datetime(k) else float("inf"),
                    )
                valid, reason = validate_pair(
                    best_keeper, candidate,
                    rc.size_tolerance_pct,
                    rc.time_tolerance_sec,
                    check_size=rc.check_size,
                    check_time=rc.check_time,
                )
                if not valid:
                    stats["validation_fail"] += 1
                    if config.verbose:
                        cand_name = os.path.basename(candidate.get("originalPath", "?"))
                        print(f"  SKIP [{group_id}]: validation failed for {cand_name} — {reason}")
                    failed = True
                    break
            if failed:
                continue

            # Report
            keeper_names = ", ".join(os.path.basename(k.get("originalPath", "?")) for k in keepers)

            if action == "stack":
                primary = keepers[0]
                secondary = to_action[0]
                pri_name = os.path.basename(primary.get("originalPath", "?"))
                sec_name = os.path.basename(secondary.get("originalPath", "?"))
                dt_pri = get_asset_datetime(primary)
                dt_sec = get_asset_datetime(secondary)
                dt_diff = (
                    f"{abs((dt_pri - dt_sec).total_seconds()):.0f}s apart"
                    if dt_pri and dt_sec else "date unknown"
                )
                action_word = "STACKED" if config.execute else "WOULD STACK"
                print(
                    f"  {action_word} [{match_reason}]: {pri_name} + {sec_name}\n"
                    f"    Primary: {format_size(get_file_size(primary))}, "
                    f"Secondary: {format_size(get_file_size(secondary))}, Date: {dt_diff}"
                )
                if config.execute:
                    try:
                        client.create_stack(primary["id"], [secondary["id"]])
                        stats["stacked"] += 1
                    except (ImmichAPIError, requests.RequestException) as e:
                        stats["error"] += 1
                        print(f"  ERROR [{group_id}]: stack failed: {e}")
                else:
                    stats["stacked"] += 1

            else:
                # delete action
                del_ids = [d["id"] for d in to_action]
                action_word = "DELETED" if config.execute else "WOULD DELETE"
                for deletion in to_action:
                    del_name = os.path.basename(deletion.get("originalPath", "?"))
                    dt_del = get_asset_datetime(deletion)
                    dt_keep = get_asset_datetime(keepers[0])
                    dt_diff = (
                        f"{abs((dt_keep - dt_del).total_seconds()):.0f}s apart"
                        if dt_keep and dt_del else "date unknown"
                    )
                    print(
                        f"  {action_word} [{match_reason}]: {del_name}  (id: {deletion['id']})\n"
                        f"    Keep:  {keeper_names}\n"
                        f"    Size:  {format_size(get_file_size(deletion))}, Date: {dt_diff}"
                    )
                if config.execute:
                    try:
                        client.delete_assets(del_ids, force=False)
                        stats["deleted"] += len(del_ids)
                    except (ImmichAPIError, requests.RequestException) as e:
                        stats["error"] += 1
                        print(f"  ERROR [{group_id}]: delete failed: {e}")
                else:
                    stats["deleted"] += len(del_ids)

    except KeyboardInterrupt:
        print("\n\nInterrupted — partial results:")

    verb = "" if config.execute else "would "
    print(
        f"\nSummary: {stats['total']} groups | "
        f"{stats['deleted']} {verb}deleted | "
        f"{stats['stacked']} {verb}stacked | "
        f"{stats['no_pattern']} no pattern | "
        f"{stats['validation_fail']} validation fail | "
        f"{stats['ambiguous']} ambiguous | "
        f"{stats['error']} errors"
    )

    total_actions = stats["deleted"] + stats["stacked"]
    if not config.execute and total_actions > 0:
        print(f"\nRun with --execute to perform {total_actions} action(s).")


if __name__ == "__main__":
    main()
