import argparse
import json
import mimetypes
import os
from pathlib import Path
from typing import Dict, Optional, Tuple

import requests


def _read_kv_config(path: Path) -> Dict[str, str]:
    if not path:
        return {}
    if not path.exists() or not path.is_file():
        return {}
    data: Dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k:
            data[k] = v
    return data


def _basic_auth_header(username: str, app_password: str) -> str:
    import base64

    token = base64.b64encode(f"{username}:{app_password}".encode("utf-8")).decode("utf-8")
    return f"Basic {token}"


def _load_registry(path: Path) -> Dict[str, dict]:
    try:
        if not path.exists() or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_registry(path: Path, registry: Dict[str, dict]) -> None:
    path.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")


def _wp_find_media_by_filename(session: requests.Session, wp_base: str, auth_header: str, filename: str) -> Optional[dict]:
    # Best-effort: search by slug (WP strips extension sometimes) and then filter by exact filename.
    fn = (filename or "").strip()
    if not fn:
        return None

    slug = Path(fn).stem
    headers = {"Authorization": auth_header}

    # Search a few pages (avoid huge output).
    for page in range(1, 6):
        params = {"search": slug, "per_page": 100, "page": page}
        try:
            res = session.get(f"{wp_base}/media", headers=headers, params=params, timeout=60)
        except Exception:
            return None
        if not res.ok:
            return None
        try:
            items = res.json()
        except Exception:
            return None
        if not isinstance(items, list) or not items:
            return None
        for it in items:
            if not isinstance(it, dict):
                continue
            md = it.get("media_details") if isinstance(it.get("media_details"), dict) else {}
            file_rel = md.get("file") if isinstance(md, dict) else None
            # media_details.file looks like '2026/04/A3325-product-sheet.pdf'
            cand = os.path.basename(str(file_rel)) if file_rel else ""
            if cand.lower() == fn.lower():
                return it
        # If fewer than per_page, stop.
        if len(items) < 100:
            return None
    return None


def _wp_upload_media(
    session: requests.Session,
    wp_base: str,
    auth_header: str,
    file_path: Path,
    *,
    upload_filename: str,
    retries: int,
) -> Tuple[Optional[int], Optional[str]]:
    url = f"{wp_base}/media"
    headers = {"Authorization": auth_header}

    name_for_type = upload_filename or file_path.name
    content_type, _ = mimetypes.guess_type(str(name_for_type))
    if not content_type:
        content_type = "application/octet-stream"

    res: Optional[requests.Response] = None
    last_exc: Optional[Exception] = None
    for attempt in range(1, max(1, int(retries)) + 1):
        try:
            with file_path.open("rb") as f:
                files = {"file": (upload_filename or file_path.name, f, content_type)}
                # Large ZIP uploads can take a long time; use generous timeouts.
                # requests timeout is (connect, read). Write timeouts surface as exceptions.
                res = session.post(url, headers=headers, files=files, timeout=(30, 900))
        except (requests.exceptions.Timeout, requests.exceptions.SSLError, requests.exceptions.ConnectionError) as e:
            last_exc = e
            wait_s = min(60, 2 * attempt)
            try:
                import time

                time.sleep(wait_s)
            except Exception:
                pass
            continue

        if not res.ok:
            raise RuntimeError(f"WP media upload failed {res.status_code} for {file_path.name}: {res.text[:500]}")
        break

    if res is None or not getattr(res, "ok", False):
        raise RuntimeError(f"WP media upload failed for {file_path.name}: {last_exc}")

    data = res.json()
    mid = data.get("id")
    src = data.get("source_url")
    try:
        mid_int = int(mid) if mid else None
    except Exception:
        mid_int = None
    return mid_int, (str(src) if src else None)


def main() -> int:
    ap = argparse.ArgumentParser(description="Upload all local download files to WP media and build downloads_files.json registry")
    ap.add_argument("--config", default="config.txt")
    ap.add_argument("--downloads-dir", default="downloaded_images/downloads")
    ap.add_argument("--registry", default="downloads_files.json")
    ap.add_argument("--extensions", default="pdf")
    ap.add_argument("--retries", type=int, default=5)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = _read_kv_config(Path(args.config))
    site = (cfg.get("SITE_URL") or cfg.get("site_url") or "").strip().rstrip("/")
    wp_user = (cfg.get("WP_USERNAME") or cfg.get("wp_username") or "").strip()
    wp_pass = (cfg.get("WP_APP_PASSWORD") or cfg.get("wp_app_password") or "").strip()

    if not site or not wp_user or not wp_pass:
        raise RuntimeError("Missing SITE_URL/WP_USERNAME/WP_APP_PASSWORD in config.txt")

    wp_base = f"{site}/wp-json/wp/v2"
    auth_header = _basic_auth_header(wp_user, wp_pass)

    downloads_dir = Path(args.downloads_dir)
    if not downloads_dir.exists() or not downloads_dir.is_dir():
        raise RuntimeError(f"downloads dir not found: {downloads_dir}")

    allowed_exts = {("." + e.strip().lower().lstrip(".")) for e in str(args.extensions).split(",") if e.strip()}

    reg_path = Path(args.registry)
    registry: Dict[str, dict] = _load_registry(reg_path)

    session = requests.Session()

    files = [p for p in downloads_dir.iterdir() if p.is_file()]
    files.sort(key=lambda p: p.name.lower())

    uploaded = 0
    skipped = 0
    failed = 0

    for p in files:
        ext = p.suffix.lower()
        if allowed_exts and ext not in allowed_exts:
            skipped += 1
            continue

        fn = p.name
        existing = registry.get(fn)
        if isinstance(existing, dict) and existing.get("id") and existing.get("url"):
            skipped += 1
            continue

        try:
            found = _wp_find_media_by_filename(session, wp_base, auth_header, fn)
            if found and found.get("id"):
                mid = int(found.get("id"))
                src = found.get("source_url")
                registry[fn] = {"id": mid, "url": str(src) if src else None, "filename": fn}
                uploaded += 1
                print(f"LINKED {fn} -> {mid}")
                continue

            if args.dry_run:
                print(f"DRY-RUN upload {fn}")
                skipped += 1
                continue

            mid, src = _wp_upload_media(session, wp_base, auth_header, p, upload_filename=fn, retries=int(args.retries))
            if mid:
                registry[fn] = {"id": int(mid), "url": str(src) if src else None, "filename": fn}
                uploaded += 1
                print(f"UPLOADED {fn} -> {mid}")
            else:
                failed += 1
                print(f"FAILED {fn}: missing media id")

        except Exception as e:
            failed += 1
            print(f"FAILED {fn}: {e}")

        # Save incrementally
        try:
            _save_registry(reg_path, registry)
        except Exception:
            pass

    _save_registry(reg_path, registry)

    print("\nSummary")
    print(f"  uploaded/linked: {uploaded}")
    print(f"  skipped:         {skipped}")
    print(f"  failed:          {failed}")

    if failed:
        print("\nNote: DWG may fail unless your WP allows DWG MIME type uploads.")

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
