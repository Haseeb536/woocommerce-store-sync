import argparse
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import requests


def _read_kv_config(path: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                if "=" not in s:
                    continue
                k, v = s.split("=", 1)
                out[k.strip()] = v.strip()
    except FileNotFoundError:
        raise RuntimeError(f"Config not found: {path}")
    return out


def _basic_auth_header(username: str, app_password: str) -> str:
    import base64

    token = base64.b64encode(f"{username}:{app_password}".encode("utf-8")).decode("utf-8")
    return f"Basic {token}"


@dataclass
class WPConfig:
    site_url: str
    wp_username: str
    wp_app_password: str
    wc_consumer_key: Optional[str] = None
    wc_consumer_secret: Optional[str] = None

    @property
    def wp_base(self) -> str:
        return self.site_url.rstrip("/") + "/wp-json/wp/v2"

    @property
    def wc_base(self) -> str:
        return self.site_url.rstrip("/") + "/wp-json/wc/v3"


def _parse_site_timezone_offset_minutes(s: str) -> int:
    # Accept formats: "+05:00", "-04:30", "+0500", "-0430", "+5", "-4"
    raw = (s or "").strip()
    if not raw:
        return 0

    sign = 1
    if raw.startswith("+"):
        raw = raw[1:]
    elif raw.startswith("-"):
        sign = -1
        raw = raw[1:]

    raw = raw.strip()
    if ":" in raw:
        hh, mm = raw.split(":", 1)
        h = int(hh)
        m = int(mm)
        return sign * (h * 60 + m)

    if len(raw) in {3, 4} and raw.isdigit():
        # 530 or 0530 -> 05:30
        if len(raw) == 3:
            h = int(raw[0])
            m = int(raw[1:])
        else:
            h = int(raw[:2])
            m = int(raw[2:])
        return sign * (h * 60 + m)

    return sign * (int(raw) * 60)


def _iso(dt: datetime) -> str:
    # WP expects ISO 8601
    return dt.isoformat().replace("+00:00", "Z")


def _parse_after_date_utc(date_s: str, *, site_tz: timezone) -> datetime:
    # Interpret YYYY-MM-DD as site-local midnight, then convert to UTC.
    raw = (date_s or "").strip()
    try:
        d = datetime.strptime(raw, "%Y-%m-%d")
    except Exception:
        raise RuntimeError(f"Invalid --after-date '{date_s}'. Expected YYYY-MM-DD")

    site_midnight = d.replace(tzinfo=site_tz, hour=0, minute=0, second=0, microsecond=0)
    return site_midnight.astimezone(timezone.utc)


def wp_list_media(
    session: requests.Session,
    cfg: WPConfig,
    after: datetime,
    before: Optional[datetime] = None,
    per_page: int = 100,
    page: int = 1,
) -> Tuple[List[dict], int]:
    headers = {"Authorization": _basic_auth_header(cfg.wp_username, cfg.wp_app_password)}

    params: Dict[str, object] = {
        "after": _iso(after),
        "per_page": int(per_page),
        "page": int(page),
        "context": "edit",
        "orderby": "date",
        "order": "asc",
    }
    if before is not None:
        params["before"] = _iso(before)

    url = f"{cfg.wp_base}/media"
    res = session.get(url, headers=headers, params=params, timeout=60)
    if not res.ok:
        raise RuntimeError(f"WP list media failed {res.status_code}: {res.text[:500]}")

    total_pages_raw = res.headers.get("X-WP-TotalPages") or "1"
    try:
        total_pages = int(total_pages_raw)
    except Exception:
        total_pages = 1

    data = res.json()
    if not isinstance(data, list):
        raise RuntimeError(f"WP list media returned unexpected payload: {str(data)[:300]}")

    return data, total_pages


def wp_delete_media(session: requests.Session, cfg: WPConfig, media_id: int, *, force: bool = True) -> None:
    headers = {"Authorization": _basic_auth_header(cfg.wp_username, cfg.wp_app_password)}
    url = f"{cfg.wp_base}/media/{int(media_id)}"
    res = session.delete(url, headers=headers, params={"force": "true" if force else "false"}, timeout=60)
    if not res.ok:
        raise RuntimeError(f"WP delete media {media_id} failed {res.status_code}: {res.text[:500]}")


def wc_list_products(
    session: requests.Session,
    cfg: WPConfig,
    after: datetime,
    before: Optional[datetime] = None,
    per_page: int = 100,
    page: int = 1,
) -> Tuple[List[dict], int]:
    if not cfg.wc_consumer_key or not cfg.wc_consumer_secret:
        raise RuntimeError("Missing WC_CONSUMER_KEY / WC_CONSUMER_SECRET in config.txt")

    params: Dict[str, object] = {
        "after": _iso(after),
        "per_page": int(per_page),
        "page": int(page),
        "orderby": "date",
        "order": "asc",
        "consumer_key": cfg.wc_consumer_key,
        "consumer_secret": cfg.wc_consumer_secret,
    }
    if before is not None:
        params["before"] = _iso(before)

    url = f"{cfg.wc_base}/products"
    res = session.get(url, params=params, timeout=60)
    if not res.ok:
        raise RuntimeError(f"WC list products failed {res.status_code}: {res.text[:500]}")

    total_pages_raw = res.headers.get("X-WP-TotalPages") or "1"
    try:
        total_pages = int(total_pages_raw)
    except Exception:
        total_pages = 1

    data = res.json()
    if not isinstance(data, list):
        raise RuntimeError(f"WC list products returned unexpected payload: {str(data)[:300]}")

    return data, total_pages


def wc_delete_product(session: requests.Session, cfg: WPConfig, product_id: int, *, force: bool = True) -> None:
    if not cfg.wc_consumer_key or not cfg.wc_consumer_secret:
        raise RuntimeError("Missing WC_CONSUMER_KEY / WC_CONSUMER_SECRET in config.txt")

    url = f"{cfg.wc_base}/products/{int(product_id)}"
    params = {
        "force": "true" if force else "false",
        "consumer_key": cfg.wc_consumer_key,
        "consumer_secret": cfg.wc_consumer_secret,
    }
    res = session.delete(url, params=params, timeout=60)
    if not res.ok:
        raise RuntimeError(f"WC delete product {product_id} failed {res.status_code}: {res.text[:500]}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Delete WooCommerce products and WordPress media created after a cutoff date.")
    parser.add_argument("--config", default="config.txt", help="Path to config.txt containing SITE_URL, WP_USERNAME, WP_APP_PASSWORD")
    parser.add_argument("--days", type=int, default=0, help="Legacy mode: delete items created in the last N days (0 = disabled)")
    parser.add_argument("--after-date", default="2026-04-01", help="Delete items created on/after this date (site local time), format YYYY-MM-DD")
    parser.add_argument(
        "--site-tz",
        default="+00:00",
        help="Site timezone offset used to interpret 'today/yesterday' boundaries, e.g. +05:00. Default +00:00 (UTC).",
    )
    parser.add_argument("--delete-products", action="store_true", help="Delete WooCommerce products in range")
    parser.add_argument("--delete-media", action="store_true", help="Delete WordPress media attachments in range")
    parser.add_argument("--limit", type=int, default=0, help="Optional max number of items to delete (0 = no limit)")
    parser.add_argument("--dry-run", action="store_true", help="Only list what would be deleted (default behavior)")
    parser.add_argument("--yes", action="store_true", help="Actually delete. Without this flag, nothing is deleted.")

    args = parser.parse_args(argv)

    cfg_raw = _read_kv_config(args.config)
    site_url = (cfg_raw.get("SITE_URL") or "").strip()
    wp_username = (cfg_raw.get("WP_USERNAME") or "").strip()
    wp_app_password = (cfg_raw.get("WP_APP_PASSWORD") or "").strip()
    wc_consumer_key = (cfg_raw.get("WC_CONSUMER_KEY") or "").strip() or None
    wc_consumer_secret = (cfg_raw.get("WC_CONSUMER_SECRET") or "").strip() or None
    if not site_url or not wp_username or not wp_app_password:
        print("Missing SITE_URL / WP_USERNAME / WP_APP_PASSWORD in config.txt", file=sys.stderr)
        return 2

    cfg = WPConfig(
        site_url=site_url,
        wp_username=wp_username,
        wp_app_password=wp_app_password,
        wc_consumer_key=wc_consumer_key,
        wc_consumer_secret=wc_consumer_secret,
    )
    session = requests.Session()

    # Compute boundary in UTC, but aligned to the site's local midnight.
    offset_min = _parse_site_timezone_offset_minutes(str(args.site_tz))
    site_tz = timezone(timedelta(minutes=offset_min))

    now_site = datetime.now(tz=site_tz)
    if args.days and int(args.days) > 0:
        start_site = (now_site - timedelta(days=int(args.days))).replace(hour=0, minute=0, second=0, microsecond=0)
        after_utc = start_site.astimezone(timezone.utc)
        range_label = f"last {int(args.days)} days"
    else:
        after_utc = _parse_after_date_utc(str(args.after_date), site_tz=site_tz)
        start_site = after_utc.astimezone(site_tz)
        range_label = f"after-date {str(args.after_date)}"

    dry_run = bool(args.dry_run) or (not bool(args.yes))

    delete_products = bool(args.delete_products)
    delete_media = bool(args.delete_media)
    if not delete_products and not delete_media:
        delete_products = True
        delete_media = True

    print(f"Site: {cfg.site_url}")
    print(f"Range: {range_label}")
    print(f"Site TZ: {args.site_tz} -> after (site midnight): {start_site.isoformat()}")
    print(f"After (UTC): {after_utc.isoformat()}")
    print(f"Delete: products={delete_products} media={delete_media}")
    print(f"Mode: {'DRY RUN (no deletes)' if dry_run else 'DELETE'}")

    products_to_delete: List[dict] = []
    media_to_delete: List[dict] = []

    if delete_products:
        page = 1
        while True:
            items, total_pages = wc_list_products(session, cfg, after=after_utc, page=page)
            if not items:
                break
            products_to_delete.extend(items)
            if page >= total_pages:
                break
            page += 1

    if delete_media:
        page = 1
        while True:
            items, total_pages = wp_list_media(session, cfg, after=after_utc, page=page)
            if not items:
                break
            media_to_delete.extend(items)
            if page >= total_pages:
                break
            page += 1

    if args.limit and int(args.limit) > 0:
        lim = int(args.limit)
        if products_to_delete:
            products_to_delete = products_to_delete[:lim]
        if media_to_delete:
            media_to_delete = media_to_delete[:lim]

    if delete_products:
        print(f"Found {len(products_to_delete)} products created since boundary")
        for it in products_to_delete:
            pid = it.get("id")
            sku = it.get("sku")
            name = it.get("name")
            date = it.get("date_created") or it.get("date_created_gmt")
            permalink = it.get("permalink")
            print(f"- product_id={pid} date={date} sku={sku} name={name} url={permalink}")

    if delete_media:
        print(f"Found {len(media_to_delete)} media items uploaded since boundary")
        for it in media_to_delete:
            mid = it.get("id")
            title = None
            if isinstance(it.get("title"), dict):
                title = it.get("title", {}).get("rendered")
            url = it.get("source_url")
            date = it.get("date")
            print(f"- media_id={mid} date={date} title={title} url={url}")

    if dry_run:
        print("\nNothing deleted. Re-run with --yes to delete.")
        return 0

    if not products_to_delete and not media_to_delete:
        print("Nothing to delete.")
        return 0

    deleted_products = 0
    deleted_media = 0
    failed = 0

    # Delete products first so Woo doesn't keep references to soon-to-be-deleted attachments.
    for it in products_to_delete:
        pid = it.get("id")
        if not pid:
            continue
        try:
            wc_delete_product(session, cfg, int(pid), force=True)
            deleted_products += 1
            print(f"Deleted product id={pid}")
        except Exception as e:
            failed += 1
            print(f"[WARN] Failed to delete product id={pid}: {e}", file=sys.stderr)

    for it in media_to_delete:
        mid = it.get("id")
        if not mid:
            continue
        try:
            wp_delete_media(session, cfg, int(mid), force=True)
            deleted_media += 1
            print(f"Deleted media id={mid}")
        except Exception as e:
            failed += 1
            print(f"[WARN] Failed to delete media id={mid}: {e}", file=sys.stderr)

    print("\nSummary")
    print(f"  deleted_products: {deleted_products}")
    print(f"  deleted_media:    {deleted_media}")
    print(f"  failed:           {failed}")

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
