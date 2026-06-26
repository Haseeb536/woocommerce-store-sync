import argparse
import base64
import csv
import hashlib
import json
import mimetypes
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests


def _read_kv_config(path: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if "=" not in s:
                continue
            k, v = s.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _basic_auth_header(username: str, app_password: str) -> str:
    token = base64.b64encode(f"{username}:{app_password}".encode("utf-8")).decode("utf-8")
    return f"Basic {token}"


def _normalize_image_key(filename: str) -> str:
    name = (filename or "").strip().lower()
    base, _ext = os.path.splitext(name)
    base = base.strip(" .")
    return base


def _sha1_file(path: Path) -> str:
    h = hashlib.sha1()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_json_dict(path: Path) -> Dict[str, dict]:
    try:
        if not path.exists() or not path.is_file():
            return {}
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_json_dict(path: Path, data: Dict[str, dict]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


@dataclass
class Config:
    site_url: str
    wp_username: str
    wp_app_password: str
    images_dir: Path
    csv_path: Path
    media_retries: int = 8
    media_retry_wait: float = 2.0


class WPClient:
    def __init__(self, cfg: Config, session: Optional[requests.Session] = None):
        self.cfg = cfg
        self.session = session or requests.Session()
        self.site = self.cfg.site_url.rstrip("/")
        self.wp_base = f"{self.site}/wp-json/wp/v2"

    def wp_find_media_by_filename(self, filename: str) -> Optional[dict]:
        fn = (filename or "").strip()
        if not fn:
            return None

        url = f"{self.wp_base}/media"
        headers = {"Authorization": _basic_auth_header(self.cfg.wp_username, self.cfg.wp_app_password)}
        params = {"search": fn, "per_page": 100, "context": "edit"}
        res = self.session.get(url, headers=headers, params=params, timeout=60)
        if not res.ok:
            raise RuntimeError(f"WP find media failed {res.status_code}: {res.text[:500]}")

        data = res.json()
        if not isinstance(data, list):
            return None

        fn_l = fn.lower()
        for it in data:
            if not isinstance(it, dict):
                continue
            media_details = it.get("media_details")
            if isinstance(media_details, dict):
                file_rel = media_details.get("file")
                if isinstance(file_rel, str) and file_rel.lower().endswith(fn_l):
                    return it

            src = it.get("source_url")
            if isinstance(src, str) and src.lower().endswith("/" + fn_l):
                return it

            slug = it.get("slug")
            if isinstance(slug, str) and slug.lower() == os.path.splitext(fn_l)[0]:
                return it

        return None

    def wp_upload_media(self, file_path: Path, *, upload_filename: Optional[str] = None, dry_run: bool) -> Optional[int]:
        if dry_run:
            return None

        url = f"{self.wp_base}/media"
        headers = {"Authorization": _basic_auth_header(self.cfg.wp_username, self.cfg.wp_app_password)}

        name_for_type = upload_filename or file_path.name
        content_type, _ = mimetypes.guess_type(str(name_for_type))
        if not content_type:
            content_type = "application/octet-stream"

        attempt = 0
        last_err: Optional[str] = None
        while True:
            attempt += 1
            try:
                with file_path.open("rb") as f:
                    files = {"file": (upload_filename or file_path.name, f, content_type)}
                    res = self.session.post(url, headers=headers, files=files, timeout=120)
            except Exception as e:
                last_err = str(e)
                res = None

            if res is not None and res.ok:
                media = res.json()
                mid = media.get("id")
                if not mid:
                    raise RuntimeError(f"WP media upload response missing id for {file_path}: {str(media)[:500]}")
                return int(mid)

            status = res.status_code if res is not None else None
            body_preview = (res.text[:500] if res is not None and hasattr(res, "text") else last_err or "")
            transient = status in {429, 500, 502, 503, 504} if status is not None else True
            if transient and attempt <= max(0, int(self.cfg.media_retries)):
                time.sleep(float(self.cfg.media_retry_wait) * attempt)
                continue

            if status is None:
                raise RuntimeError(f"WP media upload failed for {file_path}: {body_preview}")
            raise RuntimeError(f"WP media upload failed {status} for {file_path}: {body_preview}")

    def wp_get_media(self, media_id: int) -> Optional[dict]:
        url = f"{self.wp_base}/media/{int(media_id)}"
        headers = {"Authorization": _basic_auth_header(self.cfg.wp_username, self.cfg.wp_app_password)}
        res = self.session.get(url, headers=headers, params={"context": "edit"}, timeout=60)
        if res.status_code == 404:
            return None
        if not res.ok:
            raise RuntimeError(f"WP get media {media_id} failed {res.status_code}: {res.text[:500]}")
        data = res.json()
        return data if isinstance(data, dict) else None


def _is_allowed_upload_file(path: Path) -> bool:
    if not path.exists() or not path.is_file():
        return False
    ext = path.suffix.lower()
    if ext in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".pdf", ".zip"}:
        return True
    return False


def _parse_downloads_field(value: str) -> List[Dict[str, str]]:
    """Parse Downloads CSV field into [{'label':..,'url':..,'filename':..}].

    Expected format: label|url|filename ; label|url|filename
    (Uploader is defensive and will accept missing pieces.)
    """
    raw = (value or "").strip()
    if not raw:
        return []

    out: List[Dict[str, str]] = []
    for part in raw.split(";"):
        part = part.strip()
        if not part:
            continue
        seg = [x.strip() for x in part.split("|")]
        label = seg[0] if len(seg) >= 1 else ""
        url = seg[1] if len(seg) >= 2 else ""
        filename = seg[2] if len(seg) >= 3 else ""
        out.append({"label": label, "url": url, "filename": filename})
    return out


def _find_local_download_file(downloads_dir: Path, filename: str) -> Optional[Path]:
    fn = (filename or "").strip()
    if not fn:
        return None

    p = downloads_dir / fn
    try:
        if p.exists() and p.is_file() and p.stat().st_size > 0:
            return p
    except Exception:
        return None

    stem, ext = os.path.splitext(fn)
    if not stem:
        return None

    try:
        for cand in downloads_dir.glob(f"{stem}*{ext}"):
            try:
                if cand.is_file() and cand.stat().st_size > 0:
                    return cand
            except Exception:
                continue
    except Exception:
        return None

    return None


def iter_local_product_images(images_dir: Path, sku: str) -> List[Path]:
    p = images_dir / sku / "product_images"
    if not p.exists() or not p.is_dir():
        return []

    files: List[Path] = []
    for x in p.iterdir():
        if not x.is_file():
            continue
        if x.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
            continue
        try:
            if x.stat().st_size <= 0:
                continue
        except Exception:
            continue
        files.append(x)

    def sort_key(fp: Path):
        stem = fp.stem
        try:
            return (0, int(stem))
        except Exception:
            return (1, stem)

    return sorted(files, key=sort_key)


def iter_option_images(images_dir: Path, sku: str) -> Dict[str, List[Path]]:
    base = images_dir / sku / "options"
    if not base.exists() or not base.is_dir():
        return {}

    result: Dict[str, List[Path]] = {}
    for group_dir in base.iterdir():
        if not group_dir.is_dir():
            continue
        group_name = group_dir.name
        files: List[Path] = []
        for x in group_dir.iterdir():
            if not x.is_file():
                continue
            if x.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
                continue
            try:
                if x.stat().st_size <= 0:
                    continue
            except Exception:
                continue
            files.append(x)
        if files:
            result[group_name] = sorted(files, key=lambda f: f.name)
    return result


def _upload_dedup(
    client: WPClient,
    file_path: Path,
    *,
    suggested_filename: str,
    dry_run: bool,
) -> Tuple[Optional[int], Optional[str], str]:
    sha1 = _sha1_file(file_path)

    # Fallback: see if WP already has it by filename (helps if registry wiped).
    try:
        found = client.wp_find_media_by_filename(suggested_filename)
    except Exception:
        found = None
    if found and found.get("id"):
        mid = int(found.get("id"))
        return mid, found.get("source_url"), sha1

    if not _is_allowed_upload_file(file_path):
        raise RuntimeError(f"Unsupported file type for upload: {file_path}")

    mid = client.wp_upload_media(file_path, upload_filename=suggested_filename, dry_run=dry_run)
    url = None
    if mid:
        try:
            media = client.wp_get_media(int(mid))
            url = media.get("source_url") if isinstance(media, dict) else None
        except Exception:
            url = None

    return (int(mid) if mid else None), url, sha1


def _read_csv_rows(path: Path) -> List[Dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        rows: List[Dict[str, str]] = []
        for r in reader:
            if not isinstance(r, dict):
                continue
            # Normalize header keys (some exports include trailing spaces or BOMs)
            norm: Dict[str, str] = {}
            for k, v in r.items():
                kk = str(k).strip() if k is not None else ""
                norm[kk] = v if v is not None else ""
            rows.append(norm)
        return rows


def _get_row_value_ci(row: Dict[str, str], keys: List[str]) -> str:
    # Case-insensitive lookup helper for CSV columns
    if not row:
        return ""
    lower_map = {str(k).strip().lower(): k for k in row.keys()}
    for want in keys:
        k = lower_map.get(str(want).strip().lower())
        if k is None:
            continue
        val = row.get(k)
        return str(val or "")
    return ""


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Upload media only (no products). Writes registries and dedupes shared files across products.")
    parser.add_argument("--config", default="config.txt")
    parser.add_argument("--csv", dest="csv_path", default="", help="Products CSV (default: newest furniture_products_*.csv in current folder)")
    parser.add_argument("--images-dir", dest="images_dir", default="downloaded_images")
    parser.add_argument("--only-sku", dest="only_sku", default="", help="Upload media only for this SKU")
    parser.add_argument("--skip-product-images", action="store_true")
    parser.add_argument("--skip-option-images", action="store_true")
    parser.add_argument("--skip-download-files", action="store_true", help="Skip uploading downloadable files (PDF/ZIP/etc.)")
    parser.add_argument("--media-retries", type=int, default=8)
    parser.add_argument("--media-retry-wait", type=float, default=2.0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--yes", action="store_true", help="Actually upload. Without this, runs in dry-run mode.")

    args = parser.parse_args(argv)

    print(f"Running: {Path(__file__).resolve()}", flush=True)

    cfg_raw = _read_kv_config(args.config)
    site_url = (cfg_raw.get("SITE_URL") or "").strip()
    wp_username = (cfg_raw.get("WP_USERNAME") or "").strip()
    wp_app_password = (cfg_raw.get("WP_APP_PASSWORD") or "").strip()
    if not site_url or not wp_username or not wp_app_password:
        print("Missing SITE_URL / WP_USERNAME / WP_APP_PASSWORD in config.txt", file=sys.stderr)
        return 2

    images_dir = Path(str(args.images_dir))

    csv_path_s = (str(args.csv_path) or "").strip()
    if csv_path_s:
        csv_path = Path(csv_path_s)
    else:
        candidates = sorted(Path(".").glob("furniture_products_*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not candidates:
            print("Could not find furniture_products_*.csv. Pass --csv", file=sys.stderr)
            return 2
        csv_path = candidates[0]

    dry_run = bool(args.dry_run) or (not bool(args.yes))

    cfg = Config(
        site_url=site_url,
        wp_username=wp_username,
        wp_app_password=wp_app_password,
        images_dir=images_dir,
        csv_path=csv_path,
        media_retries=int(args.media_retries),
        media_retry_wait=float(args.media_retry_wait),
    )

    client = WPClient(cfg)

    product_registry_path = Path("product_images.json")
    option_registry_path = Path("options_images.json")
    downloads_registry_path = Path("downloads_files.json")
    product_image_registry: Dict[str, dict] = _load_json_dict(product_registry_path)
    option_image_registry: Dict[str, dict] = _load_json_dict(option_registry_path)
    downloads_registry: Dict[str, dict] = _load_json_dict(downloads_registry_path)

    product_dirty = False
    option_dirty = False
    downloads_dirty = False

    print(f"Using products CSV: {cfg.csv_path}", flush=True)
    rows = _read_csv_rows(cfg.csv_path)
    sample_keys: List[str] = []
    if rows:
        sample_keys = list(rows[0].keys())
        print(f"CSV columns (sample): {sample_keys[:30]}", flush=True)
    else:
        print("[WARN] CSV has 0 data rows (no products to process)", file=sys.stderr, flush=True)
    only_sku = (str(args.only_sku) or "").strip()

    processed = 0
    uploaded = 0
    reused = 0
    skipped = 0
    failed = 0

    for idx, row in enumerate(rows, start=1):
        sku = _get_row_value_ci(row, ["SKU", "Product Code", "Code", "product_code", "sku"]).strip()
        title = _get_row_value_ci(row, ["Title", "Name", "Product Name", "title"]).strip()
        if not sku:
            continue
        if only_sku and sku.lower() != only_sku.lower():
            continue

        processed += 1
        print(f"[{idx}/{len(rows)}] Uploading media for {sku} - {title}")

        try:
            if not args.skip_product_images:
                local_images = iter_local_product_images(cfg.images_dir, sku)
                if local_images:
                    print(f"  Product images: {len(local_images)}")
                for img in local_images:
                    # Note: we keep the original name for dedupe; if two SKUs share the same file bytes,
                    # media_hash_registry.json ensures it uploads once.
                    preferred_filename = f"{sku}-{img.name}"
                    reg_key = _normalize_image_key(f"{sku}-{img.name}")
                    cached = product_image_registry.get(reg_key) if isinstance(product_image_registry, dict) else None
                    cached_id = cached.get("id") if isinstance(cached, dict) else None

                    if cached_id:
                        reused += 1
                        continue

                    mid, url, sha1 = _upload_dedup(
                        client,
                        img,
                        suggested_filename=preferred_filename,
                        dry_run=dry_run,
                    )
                    if mid:
                        product_image_registry[reg_key] = {"id": int(mid), "url": url, "filename": preferred_filename}
                        product_dirty = True
                        uploaded += 1

            if not args.skip_option_images:
                option_images_by_group = iter_option_images(cfg.images_dir, sku)
                total_option = sum(len(v) for v in option_images_by_group.values())
                if total_option:
                    print(f"  Option images: {total_option} ({len(option_images_by_group)} groups)")
                for _group_name, image_paths in option_images_by_group.items():
                    for img_path in image_paths:
                        reg_key = _normalize_image_key(img_path.name)
                        cached = option_image_registry.get(reg_key) if isinstance(option_image_registry, dict) else None
                        cached_id = cached.get("id") if isinstance(cached, dict) else None
                        if cached_id:
                            reused += 1
                            continue

                        mid, url, sha1 = _upload_dedup(
                            client,
                            img_path,
                            suggested_filename=img_path.name,
                            dry_run=dry_run,
                        )
                        if mid:
                            option_image_registry[reg_key] = {"id": int(mid), "url": url, "filename": img_path.name}
                            option_dirty = True
                            uploaded += 1

            if not args.skip_download_files:
                downloads_dir = cfg.images_dir / "downloads"
                downloads_items = _parse_downloads_field(row.get("Downloads") or "")
                local_files: List[Tuple[str, str, Path]] = []
                for it in downloads_items:
                    filename = (it.get("filename") or "").strip()
                    if not filename:
                        continue
                    lp = _find_local_download_file(downloads_dir, filename)
                    if lp:
                        local_files.append((it.get("label") or "", it.get("url") or "", lp))

                if local_files:
                    print(f"  Download files: {len(local_files)}")

                for label, url, local_path in local_files:
                    reg_key = _normalize_image_key(local_path.name)
                    cached = downloads_registry.get(reg_key) if isinstance(downloads_registry, dict) else None
                    cached_id = cached.get("id") if isinstance(cached, dict) else None
                    if cached_id:
                        reused += 1
                        continue

                    mid, murl, sha1 = _upload_dedup(
                        client,
                        local_path,
                        suggested_filename=local_path.name,
                        dry_run=dry_run,
                    )
                    if mid:
                        downloads_registry[reg_key] = {"id": int(mid), "url": murl, "filename": local_path.name, "label": label, "source_url": url}
                        downloads_dirty = True
                        uploaded += 1

        except Exception as e:
            failed += 1
            print(f"[WARN] {sku}: {e}", file=sys.stderr)

    if product_dirty:
        _save_json_dict(product_registry_path, product_image_registry)
    if option_dirty:
        _save_json_dict(option_registry_path, option_image_registry)
    if downloads_dirty:
        _save_json_dict(downloads_registry_path, downloads_registry)

    print("\nSummary")
    print(f"  csv_path:       {cfg.csv_path}")
    print(f"  csv_rows:       {len(rows)}")
    if sample_keys:
        print(f"  csv_columns_0:  {sample_keys[0]}")
    print(f"  processed_skus: {processed}")
    print(f"  uploaded:       {uploaded}")
    print(f"  reused:         {reused}")
    print(f"  skipped:        {skipped}")
    print(f"  failed:         {failed}")
    print(f"  mode:           {'DRY RUN' if dry_run else 'UPLOAD'}")

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
