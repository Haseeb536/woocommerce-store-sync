"""
Delete every media attachment listed in product_images.json from the WordPress site,
then replace the registry with an empty object {}.

Requires the same credentials as the uploader: SITE_URL, WP_USERNAME, WP_APP_PASSWORD
in config.txt (see woocommerce_uploader.py).

WooCommerce products may still reference old attachment IDs until you re-upload images
or update products (--update-product-images-only on the uploader).

Usage:
  python clear_product_images_registry.py --dry-run
  python clear_product_images_registry.py --backup
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, Set

import requests

from delete_recent_media import WPConfig, _read_kv_config, wp_delete_media


def _load_registry(path: Path) -> Dict[str, dict]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _collect_media_ids(registry: Dict[str, dict]) -> Set[int]:
    ids: Set[int] = set()
    for entry in registry.values():
        if not isinstance(entry, dict):
            continue
        mid = entry.get("id")
        if mid is None:
            continue
        try:
            ids.add(int(mid))
        except (TypeError, ValueError):
            continue
    return ids


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.txt", help="Path to config.txt")
    parser.add_argument(
        "--registry",
        type=Path,
        default=Path("product_images.json"),
        help="Product image registry JSON to read and then clear",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print counts and sample IDs only; do not delete or clear the file",
    )
    parser.add_argument(
        "--backup",
        action="store_true",
        help="Write <registry>.bak before clearing (recommended)",
    )
    parser.add_argument(
        "--no-clear-registry",
        action="store_true",
        help="Delete media only; leave product_images.json unchanged",
    )
    args = parser.parse_args(argv)

    cfg_path = str(args.config)
    raw = _read_kv_config(cfg_path)
    site = (raw.get("SITE_URL") or "").strip().rstrip("/")
    user = (raw.get("WP_USERNAME") or "").strip()
    pwd = (raw.get("WP_APP_PASSWORD") or "").strip()
    if not site or not user or not pwd:
        print(
            "Missing SITE_URL, WP_USERNAME, or WP_APP_PASSWORD in config (see config.txt)",
            file=sys.stderr,
        )
        return 2

    cfg = WPConfig(site_url=site, wp_username=user, wp_app_password=pwd)
    registry = _load_registry(args.registry)
    media_ids = _collect_media_ids(registry)

    print(f"Registry file: {args.registry.resolve()}")
    print(f"  entries: {len(registry)}")
    print(f"  unique WordPress media IDs: {len(media_ids)}")

    if args.dry_run:
        sample = sorted(media_ids)[:30]
        print("Dry run: would DELETE media IDs:", sample, ("…" if len(media_ids) > len(sample) else ""))
        if not args.no_clear_registry:
            print("Dry run: would replace registry with {}")
        return 0

    if args.backup and args.registry.is_file():
        bak = args.registry.with_suffix(args.registry.suffix + ".bak")
        bak.write_text(args.registry.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"Backup written: {bak}")

    session = requests.Session()
    deleted = 0
    failed = 0
    for mid in sorted(media_ids):
        try:
            wp_delete_media(session, cfg, mid, force=True)
            deleted += 1
            if deleted % 40 == 0:
                print(f"  … deleted {deleted} / {len(media_ids)}")
        except Exception as e:
            failed += 1
            print(f"[WARN] media id={mid}: {e}", file=sys.stderr)

    if not args.no_clear_registry:
        args.registry.write_text("{}", encoding="utf-8")
        print(f"Registry cleared: {args.registry}")
    else:
        print("Registry left unchanged (--no-clear-registry)")

    print(f"Summary: deleted_ok={deleted} delete_failed={failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
