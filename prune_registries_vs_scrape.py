"""
Drop stale product image + download registry entries (and matching WP media)
using a canonical scrape JSON (e.g. furniture_products_20260508_022610.json).

- Images: keys like ``a655100-001``. Keep exactly ``len(images)`` slots per SKU.
- Downloads: filenames like ``A6551-product-sheet.pdf`` / ``A5995.dwg``, aligned with
  woocommerce_uploader conventions (SKU base = strip trailing ``00`` when length > 2).

Default download pruning only removes keys that clearly belong to a catalog SKU
(prefix match) but are not listed in the canonical ``downloads`` array (e.g. old
3D zips, extra DWGs). Use ``--downloads-prune all-not-in-expected`` to remove every
registry file whose name is not in the expected set (dangerous if the JSON is partial).

Requires config.txt: SITE_URL, WP_USERNAME, WP_APP_PASSWORD (same as uploader).

Usage:
  python prune_registries_vs_scrape.py --furniture-json furniture_products_20260508_022610.json --dry-run
  python prune_registries_vs_scrape.py --furniture-json furniture_products_20260508_022610.json --backup
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import requests

from delete_recent_media import WPConfig, _read_kv_config, wp_delete_media
from furniture_scraper import FurnitureScraper


def _load_json_array(path: Path) -> List[dict]:
    raw = json.loads(path.read_text(encoding="utf-8") or "[]")
    return raw if isinstance(raw, list) else []


def _load_registry(path: Path) -> Dict[str, dict]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def sku_base_for_downloads(sku: str) -> str:
    """Match woocommerce_uploader._pick_download_registry_filename."""
    s = (sku or "").strip().upper()
    if s.endswith("00") and len(s) > 2:
        s = s[:-2]
    return s


def parse_product_image_key(key: str) -> Optional[Tuple[str, int]]:
    if not isinstance(key, str) or "-" not in key:
        return None
    prefix, suf = key.rsplit("-", 1)
    if not suf.isdigit() or len(suf) != 3:
        return None
    return prefix.lower(), int(suf, 10)


def build_expected_image_keys(products: List[dict]) -> Set[str]:
    out: Set[str] = set()
    for p in products:
        sku = (p.get("product_code") or "").strip()
        if not sku:
            continue
        imgs = p.get("images") or []
        if not isinstance(imgs, list):
            continue
        sl = sku.lower()
        for i in range(1, len(imgs) + 1):
            out.add(f"{sl}-{i:03d}")
    return out


_threed = FurnitureScraper()


def _infer_expected_download_filenames(sku: str, downloads: List[dict]) -> Set[str]:
    sku_u = (sku or "").strip().upper()
    bases = {sku_base_for_downloads(sku_u)}
    if sku_u:
        bases.add(sku_u)
    bases.discard("")

    out: Set[str] = set()
    for d in downloads or []:
        if not isinstance(d, dict):
            continue
        label = (d.get("label") or "").strip()
        url = (d.get("url") or "").strip()
        if _threed._is_three_d_download(url, label):
            continue
        ll = label.lower()
        for sb in bases:
            if "product sheet" in ll or "product-sheet" in ll:
                out.add(f"{sb}-product-sheet.pdf")
            if "assembly" in ll:
                out.add(f"{sb}-assembly-instructions.pdf")
            if "2d" in ll and "3d" not in ll.replace("2d3d", ""):
                out.add(f"{sb}.dwg")
    return {x for x in out if x}


def build_expected_download_keys(products: List[dict]) -> Set[str]:
    out: Set[str] = set()
    for p in products:
        sku = (p.get("product_code") or "").strip()
        if not sku:
            continue
        dls = p.get("downloads") or []
        if not isinstance(dls, list):
            continue
        out |= _infer_expected_download_filenames(sku, dls)
    return out


def _catalog_prefixes(products: List[dict]) -> Set[str]:
    """Upper-case prefixes that identify rows belonging to this catalog."""
    pfx: Set[str] = set()
    for p in products:
        sku = (p.get("product_code") or "").strip().upper()
        if not sku:
            continue
        pfx.add(sku)
        pfx.add(sku_base_for_downloads(sku))
    pfx.discard("")
    return pfx


def _download_key_is_catalog_scoped(filename: str, prefixes: Set[str]) -> bool:
    fu = (filename or "").strip()
    if not fu:
        return False
    ful = fu.lower()
    for c in prefixes:
        cl = c.strip().upper()
        if len(cl) < 2:
            continue
        cll = cl.lower()
        if ful.startswith(cll + "-") or ful.startswith(cll + ".") or ful == cll:
            return True
        if re.search(rf"(^|[\-_]){re.escape(cll)}(\.|$)", ful):
            return True
    return False


def collect_media_ids(registry: Dict[str, dict], keys: List[str]) -> List[int]:
    ids: List[int] = []
    seen: Set[int] = set()
    for k in keys:
        entry = registry.get(k)
        if not isinstance(entry, dict):
            continue
        try:
            mid = int(entry.get("id"))
        except (TypeError, ValueError):
            continue
        if mid <= 0 or mid in seen:
            continue
        seen.add(mid)
        ids.append(mid)
    return ids


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.txt")
    parser.add_argument("--furniture-json", type=Path, required=True)
    parser.add_argument("--product-images", type=Path, default=Path("product_images.json"))
    parser.add_argument("--downloads-registry", type=Path, default=Path("downloads_files.json"))
    parser.add_argument(
        "--prune-unknown-image-skus",
        action="store_true",
        help="Also remove product_images keys whose SKU prefix is not in the JSON catalog.",
    )
    parser.add_argument(
        "--downloads-prune",
        choices=("scoped", "all-not-in-expected", "none"),
        default="scoped",
        help="scoped=only mismatched keys for catalog SKUs; all-not-in-expected=drop any file not in expected set; none=skip downloads",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--backup", action="store_true")
    args = parser.parse_args(argv)

    products = _load_json_array(args.furniture_json)
    if not products:
        print("No products in furniture JSON", file=sys.stderr)
        return 2

    catalog_skus_lower = {(p.get("product_code") or "").strip().lower() for p in products if (p.get("product_code") or "").strip()}
    catalog_skus_lower.discard("")

    expected_img = build_expected_image_keys(products)
    expected_dl = build_expected_download_keys(products)
    expected_dl_lower = {x.lower() for x in expected_dl}
    dl_prefixes = _catalog_prefixes(products)

    img_reg = _load_registry(args.product_images)
    dl_reg = _load_registry(args.downloads_registry)

    img_remove: List[str] = []
    for k in list(img_reg.keys()):
        parsed = parse_product_image_key(k)
        if parsed is None:
            continue
        sku_l, _idx = parsed
        if sku_l not in catalog_skus_lower:
            if args.prune_unknown_image_skus:
                img_remove.append(k)
            continue
        if k not in expected_img:
            img_remove.append(k)

    dl_remove: List[str] = []
    if args.downloads_prune != "none":
        for k in list(dl_reg.keys()):
            kl = k.lower()
            if kl in expected_dl_lower:
                continue
            if args.downloads_prune == "all-not-in-expected":
                dl_remove.append(k)
            else:
                if _download_key_is_catalog_scoped(k, dl_prefixes):
                    dl_remove.append(k)

    print(f"Catalog products: {len(products)}")
    print(f"Expected product image keys: {len(expected_img)}")
    print(f"Expected download filenames: {len(expected_dl)}")
    print(f"product_images.json entries: {len(img_reg)}  -> remove {len(img_remove)}")
    print(f"downloads_files.json entries: {len(dl_reg)}  -> remove {len(dl_remove)}")

    if args.dry_run:
        print("\nDry run (image keys sample):", sorted(img_remove)[:40], "…" if len(img_remove) > 40 else "")
        print("Dry run (download keys sample):", sorted(dl_remove)[:40], "…" if len(dl_remove) > 40 else "")
        mid_img = collect_media_ids(img_reg, img_remove)
        mid_dl = collect_media_ids(dl_reg, dl_remove)
        print(f"Would DELETE {len(mid_img)} unique image media IDs, {len(mid_dl)} unique download media IDs")
        return 0

    raw = _read_kv_config(str(args.config))
    site = (raw.get("SITE_URL") or "").strip().rstrip("/")
    user = (raw.get("WP_USERNAME") or "").strip()
    pwd = (raw.get("WP_APP_PASSWORD") or "").strip()
    if not site or not user or not pwd:
        print("Missing SITE_URL / WP_USERNAME / WP_APP_PASSWORD in config.txt", file=sys.stderr)
        return 2
    cfg = WPConfig(site_url=site, wp_username=user, wp_app_password=pwd)
    session = requests.Session()

    media_ids = collect_media_ids(img_reg, img_remove) + collect_media_ids(dl_reg, dl_remove)
    # de-dupe order-preserving
    seen_m: Set[int] = set()
    media_unique: List[int] = []
    for m in media_ids:
        if m in seen_m:
            continue
        seen_m.add(m)
        media_unique.append(m)

    if args.backup:
        for pth in (args.product_images, args.downloads_registry):
            if pth.is_file():
                bak = pth.with_suffix(pth.suffix + ".bak")
                bak.write_text(pth.read_text(encoding="utf-8"), encoding="utf-8")
                print(f"Backup: {bak}")

    deleted = 0
    failed = 0
    for mid in sorted(media_unique):
        try:
            wp_delete_media(session, cfg, mid, force=True)
            deleted += 1
        except Exception as e:
            failed += 1
            print(f"[WARN] delete media id={mid}: {e}", file=sys.stderr)

    for k in img_remove:
        img_reg.pop(k, None)
    for k in dl_remove:
        dl_reg.pop(k, None)

    args.product_images.write_text(json.dumps(img_reg, ensure_ascii=False, indent=2), encoding="utf-8")
    args.downloads_registry.write_text(json.dumps(dl_reg, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"WP media deleted_ok={deleted} failed={failed}")
    print(f"Wrote {args.product_images} ({len(img_reg)} entries)")
    print(f"Wrote {args.downloads_registry} ({len(dl_reg)} entries)")
    print(
        "Next: run woocommerce_uploader with --update-product-images-only (and --update-downloads if needed) "
        "so products stop referencing deleted attachment IDs."
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
