import argparse
import base64
import csv
import json
import mimetypes
import os
import re
from html import escape
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests


def _wc_html_description(text: str) -> str:
    """WooCommerce stores descriptions as HTML; plain text with \\n\\n often displays as one block."""
    s = (text or "").strip()
    if not s:
        return ""
    if re.search(r"<\s*p[\s>]", s, re.I):
        return s
    blocks = [b.strip() for b in re.split(r"\n\s*\n+", s) if b.strip()]
    if not blocks:
        return ""
    return "".join(f"<p>{escape(b, quote=False)}</p>" for b in blocks)


@dataclass
class Config:
    site_url: str
    wc_key: str
    wc_secret: str
    wp_username: str
    wp_app_password: str

    products_csv: Path
    images_dir: Path

    status: str
    category_name: str

    addons_enabled: bool
    addons_meta_key: str
    addons_columns: List[str]

    media_retries: int
    media_retry_wait: float
    continue_without_images: bool


def _env(name: str, required: bool = True, default: Optional[str] = None) -> str:
    v = os.environ.get(name, default)
    if required and not v:
        raise RuntimeError(f"Missing required env var: {name}")
    return v or ""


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
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key:
            data[key] = val
    return data


def _get_setting(config: Dict[str, str], key: str, env_key: Optional[str] = None, required: bool = True, default: Optional[str] = None) -> str:
    env_name = env_key or key
    if os.environ.get(env_name):
        return os.environ.get(env_name) or ""
    if key in config and config[key] != "":
        return config[key]
    if default is not None:
        return default
    if required:
        raise RuntimeError(f"Missing required setting: {key} (env {env_name} or config file)")
    return ""


def collect_finish_headings_from_furniture_json(products: List[dict]) -> List[str]:
    """Same order as furniture_scraper export_to_csv."""
    headings: List[str] = []
    seen: set = set()
    for p in products:
        if not isinstance(p, dict):
            continue
        cg = (p.get("customizations") or {}).get("finish_groups")
        if not isinstance(cg, dict):
            continue
        for h in cg.keys():
            if h not in seen:
                seen.add(h)
                headings.append(str(h))
    return headings


def product_dict_to_uploader_row(product: dict, product_num: int, finish_headings: List[str]) -> Dict[str, str]:
    """Build a csv.DictReader-compatible row dict from a scraper JSON product object."""
    custom = product.get("customizations") or {}
    if not isinstance(custom, dict):
        custom = {}
    fg = custom.get("finish_groups") if isinstance(custom.get("finish_groups"), dict) else {}

    downloads_str = ""
    downloads = product.get("downloads") or []
    if isinstance(downloads, list) and downloads:
        parts: List[str] = []
        for d in downloads:
            if isinstance(d, dict):
                lbl = (d.get("label") or "").strip()
                u = (d.get("url") or "").strip()
                if lbl and u:
                    parts.append(f"{lbl}: {u}")
                elif u:
                    parts.append(u)
            else:
                s = str(d).strip()
                if s:
                    parts.append(s)
        downloads_str = " | ".join(parts)

    def _links_str(items) -> str:
        if not isinstance(items, list) or not items:
            return ""
        parts: List[str] = []
        for it in items:
            if isinstance(it, dict):
                title = (it.get("title") or it.get("name") or "").strip()
                code = (it.get("product_code") or "").strip()
                u = (it.get("url") or "").strip()
                left = " ".join([x for x in [title, code] if x]).strip()
                if left and u:
                    parts.append(f"{left}: {u}")
                elif u:
                    parts.append(u)
                elif left:
                    parts.append(left)
            else:
                s = str(it).strip()
                if s:
                    parts.append(s)
        return " | ".join(parts)

    fabrics = custom.get("fabrics") or []
    leathers = custom.get("leathers") or []
    colors = custom.get("colors") or []
    fabrics_s = ""
    leathers_s = ""
    colors_s = ""
    if isinstance(fabrics, list):
        fabrics_s = ", ".join(
            [f"{f.get('name')} ({f.get('code')})" if isinstance(f, dict) and f.get("code") else (f.get("name") if isinstance(f, dict) else str(f)) for f in fabrics]
        )
    if isinstance(leathers, list):
        leathers_s = ", ".join(
            [f"{l.get('name')} ({l.get('code')})" if isinstance(l, dict) and l.get("code") else (l.get("name") if isinstance(l, dict) else str(l)) for l in leathers]
        )
    if isinstance(colors, list):
        colors_s = ", ".join([(c.get("name") if isinstance(c, dict) else str(c)) for c in colors])

    finish_values: List[str] = []
    for h in finish_headings:
        vals = fg.get(h) or []
        if isinstance(vals, list):
            finish_values.append(", ".join([str(x) for x in vals]))
        else:
            finish_values.append(str(vals))

    other_groups: List[str] = []
    for g in custom.get("other_options") or []:
        if isinstance(g, dict) and g.get("group"):
            other_groups.append(str(g.get("group")).strip())
    other_groups = [x for i, x in enumerate(other_groups) if x and x not in other_groups[:i]]

    img_groups: List[str] = []
    oi = custom.get("option_images")
    if isinstance(oi, dict):
        img_groups = [str(k).strip() for k, v in oi.items() if isinstance(v, list) and len(v) > 0]
    img_groups = [x for i, x in enumerate(img_groups) if x and x not in img_groups[:i]]

    images = product.get("images") or []
    if not isinstance(images, list):
        images = []

    dim_imgs = product.get("dimensions_images") or []
    dim_imgs_s = ", ".join([str(x) for x in dim_imgs if x]) if isinstance(dim_imgs, list) else ""

    customize_structure: Dict[str, object] = {}
    oo = custom.get("other_options") if isinstance(custom.get("other_options"), list) else []
    tree = custom.get("customization_tree") if isinstance(custom.get("customization_tree"), dict) else {}
    customize_structure = {"finish_groups": fg, "other_options": oo, "customization_tree": tree}
    try:
        customize_json = json.dumps(customize_structure, ensure_ascii=False)
    except Exception:
        customize_json = ""

    row: Dict[str, str] = {
        "Product #": str(product_num),
        "Title": str(product.get("title") or ""),
        "Product Code": str(product.get("product_code") or ""),
        "Designer": str(product.get("designer") or ""),
        "Designer Bio": str(product.get("designer_bio") or ""),
        "Designer Image URL": str(product.get("designer_image_url") or ""),
        "Short Description": str(product.get("short_description") or ""),
        "Description": str(product.get("description") or ""),
        "Downloads": downloads_str,
        "Versions": _links_str(product.get("versions") or []),
        "Modules": _links_str(product.get("modules") or []),
        "Collection Items": _links_str(product.get("collection_items") or []),
        "Dimensions Image URLs": dim_imgs_s,
        "Fabrics": fabrics_s,
        "Leathers": leathers_s,
        "Colors": colors_s,
    }
    for h, v in zip(finish_headings, finish_values):
        row[str(h)] = v
    sizes_list = custom.get("sizes") or []
    sizes_s = ", ".join([str(x) for x in sizes_list]) if isinstance(sizes_list, list) else str(sizes_list)
    row["Sizes"] = sizes_s
    row["Dimensions"] = str(product.get("dimensions") or "")
    row["Number of Images"] = str(len(images))
    row["Image URLs"] = ", ".join(images[:3])
    row["Customization Groups"] = ", ".join(other_groups)
    row["Customization Images Groups"] = str(len(other_groups))
    row["Other Options Groups"] = ", ".join(img_groups)
    row["Other Options Count"] = str(len(img_groups))
    row["Option Images Groups"] = ", ".join(img_groups)
    row["Option Images Count"] = str(len(img_groups))
    rel = product.get("related_products") or []
    row["Related Products Count"] = str(len(rel)) if isinstance(rel, list) else "0"
    row["URL"] = str(product.get("url") or "")
    row["Customization Structure JSON"] = customize_json
    return row


def load_uploader_rows_from_furniture_json(path: Path) -> List[Dict[str, str]]:
    raw = json.loads(path.read_text(encoding="utf-8") or "[]")
    if not isinstance(raw, list):
        raise ValueError(f"furniture JSON must be an array: {path}")
    products = [p for p in raw if isinstance(p, dict)]
    finish = collect_finish_headings_from_furniture_json(products)
    rows: List[Dict[str, str]] = []
    for i, p in enumerate(products, start=1):
        rows.append(product_dict_to_uploader_row(p, i, finish))
    return rows


def _basic_auth_header(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def _normalize_image_key(p: Path) -> str:
    name = (p.name or "").strip().lower()
    if name.endswith(p.suffix.lower()):
        name = name[: -len(p.suffix)].strip(" .")
    name = re.sub(r"\s+", "_", name)
    return name


def _load_option_image_registry(path: Path) -> Dict[str, dict]:
    try:
        if not path.exists() or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_option_image_registry(path: Path, registry: Dict[str, dict]) -> None:
    try:
        path.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _load_product_image_registry(path: Path) -> Dict[str, dict]:
    try:
        if not path.exists() or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_product_image_registry(path: Path, registry: Dict[str, dict]) -> None:
    try:
        path.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _load_downloads_registry(path: Path) -> Dict[str, dict]:
    try:
        if not path.exists() or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_downloads_registry(path: Path, registry: Dict[str, dict]) -> None:
    try:
        path.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _load_designer_image_registry(path: Path) -> Dict[str, dict]:
    try:
        if not path.exists() or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_designer_image_registry(path: Path, registry: Dict[str, dict]) -> None:
    try:
        path.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _normalize_designer_key(name: str) -> str:
    s = (name or "").strip().lower()
    s = re.sub(r"\s+", " ", s)
    return s


def _slugify_filename(name: str) -> str:
    s = (name or "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s or "designer"


def _upload_designer_image_from_url(
    client: "WooClient",
    designer_name: str,
    designer_image_url: str,
    *,
    dry_run: bool,
) -> Tuple[Optional[int], Optional[str]]:
    url = (designer_image_url or "").strip()
    if not url:
        return None, None
    try:
        res = client.session.get(url, timeout=60)
    except Exception:
        return None, None
    if not res.ok or not res.content:
        return None, None
    parsed = urlparse(url)
    ext = Path(parsed.path).suffix.lower() or ".jpg"
    upload_name = f"designer-{_slugify_filename(designer_name)}{ext}"
    found = client.wp_find_media_by_filename(upload_name)
    if found and found.get("id"):
        try:
            mid = int(found.get("id"))
        except Exception:
            mid = None
        src = found.get("source_url")
        return mid, (str(src) if src else None)
    if dry_run:
        return None, None
    tmp_path = None
    try:
        fd, tmp = tempfile.mkstemp(prefix="ca_designer_", suffix=ext)
        os.close(fd)
        tmp_path = Path(tmp)
        tmp_path.write_bytes(res.content)
        mid = client.wp_upload_media(tmp_path, title=f"Designer - {designer_name}", dry_run=dry_run, upload_filename=upload_name)
        if mid:
            return int(mid), _get_media_source_url(client, int(mid))
    except Exception:
        return None, None
    finally:
        try:
            if tmp_path and tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass
    return None, None


def _split_options(value: str) -> List[str]:
    if not value:
        return []
    parts = [p.strip() for p in value.split(",")]
    out: List[str] = []
    seen = set()
    for p in parts:
        if not p:
            continue
        k = p.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(p)
    return out


def _parse_customization_structure_json(value: str) -> Dict[str, object]:
    raw = (value or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _is_product_gallery_image_file(p: Path) -> bool:
    try:
        stem = (p.stem or "").strip()
        return bool(stem) and stem.isdigit()
    except Exception:
        return False


def _extract_product_codes_from_links_field(value: str) -> List[str]:
    raw = (value or "").strip()
    if not raw:
        return []
    codes = re.findall(r"\b([A-Z]{1,2}\d{4,6})\b", raw)
    out: List[str] = []
    seen = set()
    for c in codes:
        c = (c or "").strip().upper()
        if not c or c in seen:
            continue
        seen.add(c)
        out.append(c)
    return out


def _parse_downloads_field(value: str) -> List[Dict[str, str]]:
    raw = (value or "").strip()
    if not raw:
        return []
    out: List[Dict[str, str]] = []
    for part in raw.split("|"):
        item = (part or "").strip()
        if not item:
            continue
        label = ""
        url = ""
        if ":" in item:
            left, right = item.split(":", 1)
            label = left.strip()
            url = right.strip()
        else:
            url = item.strip()
        if not url:
            continue
        try:
            fn = os.path.basename(urlparse(url).path)
        except Exception:
            fn = ""
        out.append({"label": label, "url": url, "filename": fn})
    return out


def _pick_download_registry_filename(downloads_registry: Dict[str, dict], *, sku: str, label: str) -> Optional[str]:
    sku_base = str(sku or "").strip().upper()
    if sku_base.endswith("00") and len(sku_base) > 2:
        sku_base = sku_base[:-2]

    label_norm = (str(label or "").strip().lower())
    preferred: List[str] = []
    if "product sheet" in label_norm or "product-sheet" in label_norm:
        preferred.append(f"{sku_base}-product-sheet.pdf")
    if "assembly" in label_norm:
        preferred.append(f"{sku_base}-assembly-instructions.pdf")
    if "2d" in label_norm:
        preferred.append(f"{sku_base}.dwg")
    if "3d" in label_norm:
        preferred.append(f"{sku_base}.zip")
        preferred.append(f"{sku_base}.dwg")

    for k in preferred:
        if k and k in downloads_registry:
            return k

    if not sku_base:
        return None

    candidates: List[str] = []
    sku_upper = sku_base.upper()
    for k in downloads_registry.keys():
        try:
            if sku_upper in str(k).upper():
                candidates.append(str(k))
        except Exception:
            continue
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    def _rank(fn: str) -> int:
        ext = Path(fn).suffix.lower()
        if "3d" in label_norm:
            if ext == ".zip":
                return 0
            if ext == ".dwg":
                return 1
            if ext == ".pdf":
                return 2
            return 9
        if "2d" in label_norm:
            if ext == ".dwg":
                return 0
            if ext == ".zip":
                return 1
            if ext == ".pdf":
                return 2
            return 9
        if ext == ".pdf":
            return 0
        if ext == ".zip":
            return 1
        if ext == ".dwg":
            return 2
        return 9

    candidates.sort(key=lambda x: (_rank(x), len(x)))
    return candidates[0] if candidates else None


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
    stem = Path(fn).stem.lower()
    ext = Path(fn).suffix.lower()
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


def _infer_download_upload_name(local_path: Optional[Path], source_url: str, filename_hint: str) -> str:
    base_name = (filename_hint or "").strip()
    if local_path is not None:
        base_name = (local_path.name or "").strip() or base_name
    base_name = base_name or "download"
    if Path(base_name).suffix:
        return base_name
    url = (source_url or "").strip()
    ext = ""
    if url:
        try:
            ext = Path(url.split("?", 1)[0]).suffix.lower()
        except Exception:
            ext = ""
    if ext in {".pdf", ".zip", ".jpg", ".jpeg", ".png", ".webp"}:
        return f"{base_name}{ext}"
    return base_name


def _should_skip_download_upload(upload_name: str) -> bool:
    ext = Path(upload_name).suffix.lower()
    if not ext:
        return True
    if ext in {".pdf", ".zip", ".jpg", ".jpeg", ".png", ".webp"}:
        return False
    return True


def iter_dimensions_images(images_dir: Path, sku: str) -> List[Path]:
    p = images_dir / sku / "dimensions"
    if not p.exists() or not p.is_dir():
        return []
    files = [x for x in p.iterdir() if x.is_file() and x.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}]
    return sorted(files)


def get_designer_image(images_dir: Path, sku: str) -> Optional[Path]:
    p = images_dir / sku / "designer"
    if not p.exists() or not p.is_dir():
        return None
    for cand in [p / "designer.jpg", p / "designer.png", p / "designer.jpeg", p / "designer.webp"]:
        if cand.exists() and cand.is_file() and cand.stat().st_size > 0:
            return cand
    imgs = [x for x in p.iterdir() if x.is_file() and x.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}]
    imgs = sorted(imgs)
    return imgs[0] if imgs else None


def build_ca_meta(
    row: Dict[str, str],
    *,
    designer_image_id: Optional[int],
    designer_image_url: Optional[str],
    downloads_json: Optional[List[dict]],
    dimensions_image_ids: Optional[List[int]],
    versions_skus: List[str],
    modules_skus: List[str],
    collection_skus: List[str],
) -> List[dict]:
    meta: List[dict] = []
    designer_name = (row.get("Designer") or "").strip()
    designer_bio = (row.get("Designer Bio") or "").strip()
    if designer_name:
        meta.append({"key": "ca_designer_name", "value": designer_name})
    if designer_bio:
        meta.append({"key": "ca_designer_bio", "value": designer_bio})
    if designer_image_id:
        meta.append({"key": "ca_designer_image_id", "value": int(designer_image_id)})
    if designer_image_url:
        meta.append({"key": "ca_designer_image_url", "value": str(designer_image_url)})
    if downloads_json:
        meta.append({"key": "ca_downloads_json", "value": json.dumps(downloads_json, ensure_ascii=False)})
    # Always set image IDs meta (empty JSON array when none) so stale IDs are cleared and
    # themes can branch: gallery vs ca_dimensions_text.
    dim_ids = [int(x) for x in (dimensions_image_ids or [])]
    meta.append({"key": "ca_dimensions_image_ids", "value": json.dumps(dim_ids)})
    dims_plain = (row.get("Dimensions") or "").strip()
    if dims_plain:
        try:
            from furniture_scraper import sanitize_dimensions_for_store

            dims_plain = sanitize_dimensions_for_store(dims_plain)
        except Exception:
            pass
        if dims_plain:
            # Full measurement copy from the ficha (text accordion). Themes should read this when
            # ca_dimensions_image_ids is [].
            meta.append({"key": "ca_dimensions_text", "value": dims_plain})
    if versions_skus:
        meta.append({"key": "ca_versions_skus", "value": json.dumps(versions_skus)})
    if modules_skus:
        meta.append({"key": "ca_modules_skus", "value": json.dumps(modules_skus)})
    if collection_skus:
        meta.append({"key": "ca_collection_skus", "value": json.dumps(collection_skus)})
    return meta


def _get_media_source_url(client: "WooClient", media_id: int) -> Optional[str]:
    try:
        media = client.session.get(
            f"{client.wp_base}/media/{int(media_id)}",
            headers={"Authorization": _basic_auth_header(client.cfg.wp_username, client.cfg.wp_app_password)},
            timeout=60,
        ).json()
        if isinstance(media, dict):
            src = media.get("source_url")
            return str(src) if src else None
    except Exception:
        return None
    return None


def _wp_media_exists_cached(client: "WooClient", media_id: int, cache: Dict[int, bool]) -> bool:
    mid = int(media_id)
    cached = cache.get(mid)
    if cached is not None:
        return bool(cached)
    try:
        res = client.session.get(
            f"{client.wp_base}/media/{mid}",
            headers={"Authorization": _basic_auth_header(client.cfg.wp_username, client.cfg.wp_app_password)},
            timeout=30,
        )
        ok = bool(res.ok)
    except Exception:
        ok = False
    cache[mid] = ok
    return ok


def _registry_media_ids_for_sku(
    product_image_registry: Dict[str, dict],
    sku: str,
    *,
    client: "WooClient",
    media_exists_cache: Dict[int, bool],
) -> List[int]:
    sku_norm = (sku or "").strip().lower()
    if not sku_norm or not isinstance(product_image_registry, dict):
        return []
    candidates: List[Tuple[str, int]] = []
    prefix = f"{sku_norm}-"
    for k, v in product_image_registry.items():
        if not isinstance(k, str) or not k.startswith(prefix):
            continue
        try:
            rest = k[len(prefix):]
            stem = Path(rest).stem
            if not stem.isdigit():
                continue
        except Exception:
            continue
        if not isinstance(v, dict):
            continue
        mid = v.get("id")
        try:
            mid_int = int(mid)
        except Exception:
            continue
        if mid_int <= 0:
            continue
        if not _wp_media_exists_cached(client, mid_int, media_exists_cache):
            continue
        candidates.append((k, mid_int))
    candidates.sort(key=lambda x: x[0])
    out: List[int] = []
    seen = set()
    for _, mid_int in candidates:
        if mid_int in seen:
            continue
        out.append(mid_int)
        seen.add(mid_int)
    return out


def _fetch_wp_object_by_id(
    session: requests.Session,
    wp_base: str,
    wp_headers: dict,
    object_id: int,
    *,
    verbose: bool = False,
) -> Optional[dict]:
    def _probe(rest_base: str) -> Optional[dict]:
        url = f"{wp_base}/{rest_base}/{int(object_id)}"
        try:
            res = session.get(url, headers=wp_headers, params={"context": "edit"}, timeout=60)
        except Exception as e:
            if verbose:
                print(f"[inspect] GET {url} -> EXC {e}", file=sys.stderr)
            return None
        if verbose:
            print(f"[inspect] GET {url} -> {res.status_code}", file=sys.stderr)
        if not res.ok:
            return None
        try:
            data = res.json()
        except Exception:
            return None
        return data if isinstance(data, dict) else None
    for rest_base in ["posts", "pages", "media", "attachments", "nav_menu_item"]:
        data = _probe(rest_base)
        if data and data.get("id"):
            data["_resolved_rest_base"] = rest_base
            return data
    types_url = f"{wp_base}/types"
    types = None
    try:
        res = session.get(types_url, headers=wp_headers, params={"context": "edit"}, timeout=60)
        if verbose:
            print(f"[inspect] GET {types_url} -> {res.status_code}", file=sys.stderr)
        if res.ok:
            try:
                types = res.json()
            except Exception:
                types = None
    except Exception as e:
        if verbose:
            print(f"[inspect] GET {types_url} -> EXC {e}", file=sys.stderr)
        types = None
    if isinstance(types, dict):
        for _, t in types.items():
            if not isinstance(t, dict):
                continue
            rest_base = t.get("rest_base")
            if not rest_base or not isinstance(rest_base, str):
                continue
            data = _probe(rest_base)
            if data and data.get("id"):
                data["_resolved_rest_base"] = rest_base
                return data
    return None


class WooClient:
    def __init__(self, config: Config, session: Optional[requests.Session] = None):
        self.cfg = config
        self.session = session or requests.Session()
        self.site = self.cfg.site_url.rstrip("/")
        self.wc_base = f"{self.site}/wp-json/wc/v3"
        self.wp_base = f"{self.site}/wp-json/wp/v2"
        self.pewc_base = f"{self.site}/wp-json/wc/pewc"

    def wc_request(self, method: str, path: str, *, params: Optional[dict] = None, json_body: Optional[dict] = None):
        url = f"{self.wc_base}{path}"
        q = dict(params or {})
        q["consumer_key"] = self.cfg.wc_key
        q["consumer_secret"] = self.cfg.wc_secret
        attempt = 0
        last_err: Optional[str] = None
        while True:
            attempt += 1
            res = None
            try:
                res = self.session.request(method, url, params=q, json=json_body, timeout=60)
            except Exception as e:
                last_err = str(e)
            if res is not None and res.ok:
                return res.json()
            status = res.status_code if res is not None else None
            body_preview = (res.text[:500] if res is not None and hasattr(res, "text") else last_err or "")
            transient = status in {429, 500, 502, 503, 504} if status is not None else True
            if transient and attempt <= max(0, int(self.cfg.media_retries)):
                wait_s = float(self.cfg.media_retry_wait) * attempt
                time.sleep(wait_s)
                continue
            if status is None:
                raise RuntimeError(f"WooCommerce API error for {method} {url}: {body_preview}")
            raise RuntimeError(f"WooCommerce API error {status} for {method} {url}: {body_preview}")

    def pewc_request(self, method: str, path: str, *, json_body: Optional[dict] = None) -> object:
        url = f"{self.pewc_base}{path}"
        headers = {
            "Authorization": _basic_auth_header(self.cfg.wc_key, self.cfg.wc_secret),
            "Content-Type": "application/json",
        }
        attempt = 0
        last_err: Optional[str] = None
        while True:
            attempt += 1
            res = None
            try:
                res = self.session.request(method, url, headers=headers, json=json_body, timeout=60)
            except Exception as e:
                last_err = str(e)
            if res is not None and res.ok:
                try:
                    return res.json()
                except Exception:
                    return res.text
            status = res.status_code if res is not None else None
            body_preview = (res.text[:500] if res is not None and hasattr(res, "text") else last_err or "")
            transient = status in {429, 500, 502, 503, 504} if status is not None else True
            if transient and attempt <= max(0, int(self.cfg.media_retries)):
                wait_s = float(self.cfg.media_retry_wait) * attempt
                time.sleep(wait_s)
                continue
            if status is None:
                raise RuntimeError(f"PEWC API error for {method} {url}: {body_preview}")
            raise RuntimeError(f"PEWC API error {status} for {method} {url}: {body_preview}")

    def wp_upload_media(self, file_path: Path, title: str, dry_run: bool, *, upload_filename: Optional[str] = None) -> Optional[int]:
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
                break
            status = res.status_code if res is not None else None
            body_preview = (res.text[:500] if res is not None and hasattr(res, "text") else last_err or "")
            transient = status in {429, 500, 502, 503, 504} if status is not None else True
            if transient and attempt <= max(0, int(self.cfg.media_retries)):
                wait_s = float(self.cfg.media_retry_wait) * attempt
                time.sleep(wait_s)
                continue
            if status is None:
                raise RuntimeError(f"WP media upload failed for {file_path}: {body_preview}")
            raise RuntimeError(f"WP media upload failed {status} for {file_path}: {body_preview}")
        media = res.json()
        media_id = media.get("id")
        if not media_id:
            raise RuntimeError(f"WP media upload response missing id for {file_path}: {str(media)[:500]}")
        try:
            self.session.post(
                f"{self.wp_base}/media/{media_id}",
                headers={"Authorization": _basic_auth_header(self.cfg.wp_username, self.cfg.wp_app_password)},
                json={"title": title},
                timeout=60,
            )
        except Exception:
            pass
        return int(media_id)

    def wp_find_media_by_filename(self, filename: str) -> Optional[dict]:
        fn = (filename or "").strip()
        if not fn:
            return None
        headers = {"Authorization": _basic_auth_header(self.cfg.wp_username, self.cfg.wp_app_password)}
        search = Path(fn).stem
        url = f"{self.wp_base}/media"
        try:
            res = self.session.get(url, headers=headers, params={"search": search, "per_page": 100, "context": "edit"}, timeout=60)
        except Exception:
            return None
        if not res.ok:
            return None
        try:
            items = res.json()
        except Exception:
            return None
        if not isinstance(items, list):
            return None
        fn_l = fn.lower()
        for it in items:
            if not isinstance(it, dict):
                continue
            src = str(it.get("source_url") or "")
            media_details = it.get("media_details") if isinstance(it.get("media_details"), dict) else {}
            file_rel = str(media_details.get("file") or "")
            if (src and src.lower().endswith("/" + fn_l)) or (file_rel and file_rel.lower().endswith("/" + fn_l)):
                return it
        return None

    def ensure_category(self, name: str, dry_run: bool) -> Optional[int]:
        if not name:
            return None
        existing = self.wc_request("GET", "/products/categories", params={"search": name, "per_page": 100})
        for cat in existing or []:
            if (cat.get("name") or "").strip().lower() == name.strip().lower():
                return int(cat.get("id"))
        if dry_run:
            return None
        created = self.wc_request("POST", "/products/categories", json_body={"name": name})
        return int(created.get("id"))

    def find_product_by_sku(self, sku: str, *, context: str = "view") -> Optional[dict]:
        if not sku:
            return None
        params = {"sku": sku, "per_page": 100}
        if context:
            params["context"] = context
        items = self.wc_request("GET", "/products", params=params)
        if items:
            return items[0]
        return None

    def get_product_by_id(self, product_id: int, *, context: str = "view") -> Optional[dict]:
        if not product_id:
            return None
        params: Dict[str, object] = {}
        if context:
            params["context"] = context
        return self.wc_request("GET", f"/products/{int(product_id)}", params=params)

    def delete_all_variations(self, product_id: int) -> None:
        pid = int(product_id)
        page = 1
        while True:
            items = self.wc_request(
                "GET",
                f"/products/{pid}/variations",
                params={"per_page": 100, "page": page},
            )
            if not isinstance(items, list) or not items:
                break
            for v in items:
                if not isinstance(v, dict):
                    continue
                vid = v.get("id")
                if not vid:
                    continue
                try:
                    self.wc_request(
                        "DELETE",
                        f"/products/{pid}/variations/{int(vid)}",
                        params={"force": True},
                    )
                except Exception:
                    pass
            if len(items) < 100:
                break
            page += 1

    def update_product_gallery_images(self, product_id: int, images_payload: List[dict], dry_run: bool) -> None:
        """Replace WooCommerce product gallery (featured = first entry). Does not delete the product."""
        if dry_run:
            return
        pid = int(product_id)
        try:
            self.wc_request("PUT", f"/products/{pid}", json_body={"images": []})
        except Exception:
            pass
        self.wc_request("PUT", f"/products/{pid}", json_body={"images": images_payload})

    def create_or_update_product(
        self,
        payload: dict,
        sku: str,
        update_existing: bool,
        dry_run: bool,
        *,
        force_simple: bool = False,
    ) -> Tuple[str, Optional[int]]:
        existing = self.find_product_by_sku(sku)
        if existing and update_existing:
            pid = existing.get("id")
            if dry_run:
                return "update", int(pid) if pid else None
            update_payload = dict(payload)
            if "sku" in update_payload:
                del update_payload["sku"]

            if force_simple and (existing.get("type") == "variable") and pid:
                try:
                    self.delete_all_variations(int(pid))
                except Exception:
                    pass
                try:
                    self.wc_request("PUT", f"/products/{pid}", json_body={"type": "simple"})
                except Exception:
                    pass

            if "images" in update_payload:
                try:
                    self.wc_request("PUT", f"/products/{pid}", json_body={"images": []})
                except Exception:
                    pass
            res = self.wc_request("PUT", f"/products/{pid}", json_body=update_payload)
            return "update", int(res.get("id")) if res.get("id") else None
        if existing and not update_existing:
            return "skip", int(existing.get("id")) if existing.get("id") else None
        if dry_run:
            return "create", None
        res = self.wc_request("POST", "/products", json_body=payload)
        return "create", int(res.get("id")) if res.get("id") else None


def _extract_template_addons_meta(meta_data: object) -> List[dict]:
    if not isinstance(meta_data, list):
        return []
    out: List[dict] = []
    for m in meta_data:
        if not isinstance(m, dict):
            continue
        k = m.get("key")
        if not isinstance(k, str) or not k:
            continue
        lk = k.lower()
        if lk.startswith("pewc_") or lk.startswith("_pewc_") or "pewc" in lk:
            out.append({"key": k, "value": m.get("value")})
    return out


def _merge_meta_data(existing: Optional[List[dict]], add: Optional[List[dict]]) -> List[dict]:
    base = existing if isinstance(existing, list) else []
    extra = add if isinstance(add, list) else []
    if not extra:
        return list(base)
    merged_by_key: Dict[str, dict] = {}
    merged_order: List[dict] = []
    for m in base:
        if not isinstance(m, dict):
            continue
        k = m.get("key")
        if isinstance(k, str) and k:
            merged_by_key[k] = m
        merged_order.append(m)
    for m in extra:
        if not isinstance(m, dict):
            continue
        k = m.get("key")
        if isinstance(k, str) and k and k in merged_by_key:
            for i, cur in enumerate(merged_order):
                if isinstance(cur, dict) and cur.get("key") == k:
                    merged_order[i] = m
                    break
            merged_by_key[k] = m
        else:
            merged_order.append(m)
            if isinstance(k, str) and k:
                merged_by_key[k] = m
    return merged_order


def _print_product_meta(product: dict, *, key_filter: Optional[str] = None, truncate: int = 300, as_json: bool = False) -> None:
    meta = product.get("meta_data") or []
    if not isinstance(meta, list):
        print("No meta_data list found on product response")
        return
    print(f"Product id={product.get('id')} sku={product.get('sku')} name={product.get('name')}")
    print(f"meta_data entries: {len(meta)}")
    print("")
    key_filter_norm = (key_filter or "").strip().lower()
    if as_json:
        if key_filter_norm:
            filtered = [m for m in meta if isinstance(m, dict) and key_filter_norm in str(m.get("key") or "").lower()]
        else:
            filtered = meta
        print(json.dumps(filtered, ensure_ascii=False, indent=2))
        return
    for m in meta:
        if not isinstance(m, dict):
            continue
        k = m.get("key")
        v = m.get("value")
        if key_filter_norm and key_filter_norm not in str(k or "").lower():
            continue
        try:
            rendered = json.dumps(v, ensure_ascii=False)
        except Exception:
            rendered = str(v)
        rendered_one_line = " ".join(rendered.splitlines())
        if truncate and len(rendered_one_line) > truncate:
            rendered_one_line = rendered_one_line[:truncate] + "..."
        marker = ""
        lk = (str(k or "").lower())
        if any(x in lk for x in ["pewc", "addon", "add-on", "extra", "extras", "product_extras", "product-addons"]):
            marker = "  <== likely add-ons"
        print(f"- {k}: {rendered_one_line}{marker}")


def build_attributes_from_row(row: Dict[str, str]) -> List[dict]:
    attrs: List[dict] = []
    designer = (row.get("Designer") or "").strip()
    if designer:
        attrs.append({"name": "Designer", "options": [designer], "visible": True, "variation": False})
    dims_plain = (row.get("Dimensions") or "").strip()
    if dims_plain:
        try:
            from furniture_scraper import sanitize_dimensions_for_store

            dims_plain = sanitize_dimensions_for_store(dims_plain)
        except Exception:
            pass
    if dims_plain:
        attrs.append({"name": "Dimensions", "options": [dims_plain], "visible": True, "variation": False})
    return attrs


def _parse_shipping_dimensions_cm(dimensions_text: str) -> Dict[str, str]:
    text = (dimensions_text or "").strip()
    if not text:
        return {}
    pattern = re.compile(r"\b(width|height|depth|length)\b\s*:\s*([0-9]+(?:[\.,][0-9]+)?)\s*cm", re.IGNORECASE)
    found = {m.group(1).lower(): m.group(2).replace(",", ".") for m in pattern.finditer(text)}
    out: Dict[str, str] = {}
    if "width" in found:
        out["width"] = found["width"]
    if "height" in found:
        out["height"] = found["height"]
    if "length" in found:
        out["length"] = found["length"]
    elif "depth" in found:
        out["length"] = found["depth"]
    return out


def iter_local_images(images_dir: Path, sku: str) -> List[Path]:
    p = images_dir / sku / "product_images"
    if not p.exists() or not p.is_dir():
        return []
    files = []
    for x in p.iterdir():
        if not (x.is_file() and x.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}):
            continue
        try:
            if x.stat().st_size <= 0:
                continue
        except Exception:
            continue
        files.append(x)
    def sort_key(fp: Path):
        try:
            return (0, int(fp.stem))
        except Exception:
            return (1, fp.stem)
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
        files = []
        for x in group_dir.iterdir():
            if not (x.is_file() and x.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}):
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


def _parse_addon_column(value: str) -> List[Dict]:
    if not value or not value.strip():
        return []
    addons = []
    for part in value.split(";"):
        part = part.strip()
        if not part:
            continue
        segments = part.split("|")
        if len(segments) < 3:
            addons.append({"name": "Addon", "option": part, "price": "0.00"})
        else:
            name = segments[0].strip()
            option = segments[1].strip()
            price = segments[2].strip()
            addons.append({"name": name, "option": option, "price": price})
    return addons


def build_addons_meta(row: Dict[str, str], addons_columns: List[str], meta_key: str) -> Optional[List[dict]]:
    if not addons_columns:
        return None
    all_addons = []
    for col in addons_columns:
        if col not in row:
            continue
        parsed = _parse_addon_column(row[col])
        all_addons.extend(parsed)
    if not all_addons:
        return None
    groups = {}
    for addon in all_addons:
        name = addon["name"]
        if name not in groups:
            groups[name] = []
        groups[name].append({"option": addon["option"], "price": addon["price"]})
    addons_data = []
    for name, options in groups.items():
        addons_data.append({
            "name": name,
            "options": [{"label": opt["option"], "price": opt["price"]} for opt in options]
        })
    return [{"key": meta_key, "value": addons_data}]


def build_product_addons_ultimate_meta(row: Dict[str, str], option_image_urls: Dict[str, str]) -> Optional[List[dict]]:
    addons_groups = []
    def _field_id(name: str) -> str:
        s = (name or "").strip().lower()
        s = re.sub(r"[^a-z0-9]+", "_", s)
        return s.strip("_") or "field"
    def build_group(group_name, values):
        options = []
        for item in values:
            item = item.strip()
            if not item:
                continue
            code = item.split("(")[-1].rstrip(")").strip() if "(" in item else item
            label = item.split("(")[0].strip() if "(" in item else item
            options.append({"label": label, "price": "", "image": option_image_urls.get(code, "")})
        if not options:
            return None
        return {
            "name": group_name,
            "fields": [{
                "id": _field_id(group_name),
                "type": "select-box",
                "name": group_name,
                "display": "images",
                "required": False,
                "options": options
            }]
        }
    fabrics = (row.get("Fabrics") or "").split(",")
    leathers = (row.get("Leathers") or "").split(",")
    colors = (row.get("Colors") or "").split(",")
    for name, values in [("Fabrics", fabrics), ("Leathers", leathers), ("Colors", colors)]:
        group = build_group(name, values)
        if group:
            addons_groups.append(group)
    if not addons_groups:
        return None
    return [{"key": "_product_addons", "value": addons_groups}]


def _parse_named_code_items(csv_value: str) -> List[Dict[str, str]]:
    raw = csv_value or ""
    out: List[Dict[str, str]] = []
    for part in raw.split(","):
        item = (part or "").strip()
        if not item:
            continue
        if "(" in item and ")" in item:
            label = item.split("(")[0].strip()
            code = item.split("(")[-1].split(")")[0].strip()
        else:
            label = item
            code = item
        out.append({"label": label, "code": code})
    return out


def _build_pewc_image_swatch_field_payload(
    field_label: str,
    items: List[Dict[str, str]],
    option_image_urls: Dict[str, str],
    option_image_ids: Optional[Dict[str, int]] = None,
    *,
    field_type: str = "select-box",
) -> Optional[dict]:
    opts: List[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        label = (it.get("label") or "").strip()
        code = (it.get("code") or "").strip()
        if not label:
            continue
        value = code or label
        opt: Dict[str, object] = {"label": label, "value": value, "price": ""}
        img_url = None
        try:
            img_url = option_image_urls.get(code) or option_image_urls.get(value) or None
        except Exception:
            img_url = None
        img_id = None
        if option_image_ids:
            try:
                img_id = option_image_ids.get(code) or option_image_ids.get(value) or None
            except Exception:
                img_id = None
        if img_id:
            try:
                opt["image"] = int(img_id)
            except Exception:
                pass
        if img_url:
            opt["image_url"] = str(img_url)
        opts.append(opt)
    if not opts:
        return None
    return {
        "field_type": str(field_type or "select-box"),
        "field_label": field_label,
        "field_price": "",
        "field_options": opts,
        "field_required": "no",
        "display_type": "images",
        "field_show": "swatches",
        "condition_action": "hide",
        "condition_match": "all",
        "field_visibility": "visible",
        "price_visibility": "visible",
        "option_price_visibility": "visible",
    }


def sync_pewc_addons_for_product(
    client: "WooClient",
    product_id: int,
    row: Dict[str, str],
    option_image_urls: Dict[str, str],
    option_image_ids: Optional[Dict[str, int]] = None,
    option_images_by_group: Optional[Dict[str, List[Path]]] = None,
    *,
    clear_existing: bool,
    force_resync: bool,
) -> None:
    existing_group_ids: List[int] = []
    try:
        root = client.pewc_request("GET", f"/{int(product_id)}/")
        group_order = root.get("group_order") if isinstance(root, dict) else ""
        if isinstance(group_order, str) and group_order.strip():
            for part in group_order.split(","):
                part = part.strip()
                if part.isdigit():
                    existing_group_ids.append(int(part))
        elif isinstance(group_order, list):
            for part in group_order:
                try:
                    existing_group_ids.append(int(part))
                except Exception:
                    pass
    except Exception:
        existing_group_ids = []

    if (not clear_existing) and (not force_resync):
        try:
            group_order = ",".join(str(x) for x in existing_group_ids) if existing_group_ids else ""
            if isinstance(group_order, str) and group_order.strip():
                return
        except Exception:
            pass

    if clear_existing:
        try:
            root = client.pewc_request("GET", f"/{int(product_id)}/")
            group_order = root.get("group_order") if isinstance(root, dict) else ""
            ids: List[int] = []
            if isinstance(group_order, str) and group_order.strip():
                for part in group_order.split(","):
                    part = part.strip()
                    if part.isdigit():
                        ids.append(int(part))
            for gid in ids:
                try:
                    client.pewc_request("DELETE", f"/{int(product_id)}/{int(gid)}/")
                except Exception:
                    pass
        except Exception:
            pass

    # Build a main-group -> list(fields) structure.
    # Each field is (field_label, items).
    groups_to_fields: List[Tuple[str, List[Tuple[str, List[Dict[str, str]]]]]] = []

    struct = _parse_customization_structure_json(row.get("Customization Structure JSON") or "")
    tree = struct.get("customization_tree") if isinstance(struct.get("customization_tree"), dict) else {}
    if isinstance(tree, dict) and tree:
        for main_group, sub in tree.items():
            if not isinstance(main_group, str) or not main_group.strip() or not isinstance(sub, dict):
                continue
            fields: List[Tuple[str, List[Dict[str, str]]]] = []
            if "_items" in sub and isinstance(sub.get("_items"), list):
                items: List[Dict[str, str]] = []
                for it in sub.get("_items"):
                    if not isinstance(it, dict):
                        continue
                    nm = (it.get("name") or "").strip()
                    cd = (it.get("code") or "").strip() or nm
                    if not nm:
                        continue
                    items.append({"label": nm, "code": cd})
                if items:
                    fields.append((str(main_group).strip(), items))
            else:
                for sub_name, sub_items in sub.items():
                    if not isinstance(sub_name, str) or not sub_name.strip() or not isinstance(sub_items, list):
                        continue
                    items: List[Dict[str, str]] = []
                    for it in sub_items:
                        if not isinstance(it, dict):
                            continue
                        nm = (it.get("name") or "").strip()
                        cd = (it.get("code") or "").strip() or nm
                        if not nm:
                            continue
                        items.append({"label": nm, "code": cd})
                    if items:
                        fields.append((str(sub_name).strip(), items))
            if fields:
                groups_to_fields.append((str(main_group).strip(), fields))

    if not groups_to_fields:
        field_specs: List[Tuple[str, List[Dict[str, str]]]] = []
        if option_images_by_group:
            for group_name, image_paths in option_images_by_group.items():
                items: List[Dict[str, str]] = []
                for img_path in image_paths:
                    stem = (img_path.stem or "").strip()
                    if not stem:
                        continue
                    label = re.sub(r"[_\-]+", " ", stem).strip() or stem
                    code = f"{group_name}/{stem}"
                    items.append({"label": label, "code": code})
                field_label = re.sub(r"[_\-]+", " ", str(group_name)).strip() or str(group_name)
                if items:
                    field_specs.append((field_label, items))
        else:
            field_specs = [
                ("Fabric", _parse_named_code_items(row.get("Fabrics") or "")),
                ("Leather", _parse_named_code_items(row.get("Leathers") or "")),
                ("Colors", _parse_named_code_items(row.get("Colors") or "")),
            ]
        if field_specs:
            groups_to_fields = [(label, [(label, items)]) for (label, items) in field_specs if items]

    # ✅ Correct field type: "select-box" (dropdown with images)
    preferred_types = ["select-box"]

    created_group_ids: List[int] = []
    for group_title, fields in groups_to_fields:
        group = client.pewc_request(
            "POST",
            f"/{int(product_id)}/",
            json_body={"group_title": str(group_title), "group_description": "", "group_layout": "table"},
        )
        if not isinstance(group, dict) or not group.get("group_id"):
            raise RuntimeError(f"PEWC create group returned unexpected response: {str(group)[:300]}")
        group_id = int(group.get("group_id"))
        created_group_ids.append(group_id)

        for field_label, items in fields:
            desired_type = preferred_types[0]
            update_payload = _build_pewc_image_swatch_field_payload(
                field_label, items, option_image_urls, option_image_ids, field_type=desired_type
            )
            if not update_payload:
                continue

            created = None
            created_type = None
            last_err: Optional[Exception] = None
            for t in preferred_types:
                try:
                    created = client.pewc_request(
                        "POST",
                        f"/{int(product_id)}/{int(group_id)}/",
                        json_body={"field_type": t, "field_label": field_label},
                    )
                    created_type = t
                    break
                except Exception as e:
                    last_err = e
                    continue
            if not isinstance(created, dict) or not created.get("field_id"):
                raise RuntimeError(f"PEWC create field failed for '{field_label}': {last_err}")
            field_id = int(created.get("field_id"))
            if created_type:
                update_payload["field_type"] = created_type

            client.pewc_request(
                "PUT",
                f"/{int(product_id)}/{int(group_id)}/{int(field_id)}",
                json_body=update_payload,
            )

    if created_group_ids:
        try:
            order = ",".join(str(x) for x in created_group_ids)
            client.pewc_request("PUT", f"/{int(product_id)}/", json_body={"group_order": order})
        except Exception:
            pass


def ensure_pewc_product_meta(client: "WooClient", product_id: int) -> None:
    meta = [
        {"key": "pewc_display_groups", "value": "accordion"},
        {"key": "pewc_force_minimum", "value": "no"},
        {"key": "pewc_price_display", "value": "before"},
    ]
    client.wc_request("PUT", f"/products/{int(product_id)}", json_body={"meta_data": meta})


def main(argv=None):
    def _pick_latest_products_csv() -> Optional[Path]:
        try:
            root_candidates = sorted(Path(".").glob("furniture_products_*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
            if root_candidates:
                return root_candidates[0]
        except Exception:
            pass
        try:
            sd = Path("scraped_data")
            if sd.exists() and sd.is_dir():
                sd_candidates = sorted(sd.glob("furniture_products_*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
                if sd_candidates:
                    return sd_candidates[0]
        except Exception:
            pass
        return None

    parser = argparse.ArgumentParser(description="Upload scraped products to WooCommerce + WordPress Media")
    parser.add_argument("--config", dest="config_path", default="config.txt")
    parser.add_argument("--csv", dest="csv_path", default="")
    parser.add_argument("--images-dir", dest="images_dir", default="downloaded_images")
    parser.add_argument("--status", dest="status", default="publish")
    parser.add_argument("--category", dest="category", default="Alexandra")
    parser.add_argument("--dry-run", dest="dry_run", action="store_true")
    parser.add_argument("--update-existing", dest="update_existing", action="store_true")
    parser.add_argument(
        "--update-product-images-only",
        dest="update_product_images_only",
        action="store_true",
        help="For existing products only: replace gallery images from local product_images/ (001 = featured). "
        "Does not recreate the product. By default re-uploads files so corrected 001.jpg is used.",
    )
    parser.add_argument(
        "--reuse-product-gallery-media",
        dest="reuse_product_gallery_media",
        action="store_true",
        help="With --update-product-images-only, use product_images.json / existing media filenames instead of re-uploading.",
    )
    parser.add_argument("--update-downloads", dest="update_downloads", action="store_true")
    parser.add_argument("--limit", dest="limit", type=int, default=0)
    parser.add_argument("--start", dest="start", type=int, default=0)
    parser.add_argument("--only-sku", dest="only_sku", default="")
    parser.add_argument("--inspect-sku", dest="inspect_sku", default="")
    parser.add_argument("--inspect-product-images", dest="inspect_product_images", action="store_true")
    parser.add_argument("--inspect-post", dest="inspect_post", type=int, default=0)
    parser.add_argument("--inspect-post-verbose", dest="inspect_post_verbose", action="store_true")
    parser.add_argument("--inspect-wp-types", dest="inspect_wp_types", action="store_true")
    parser.add_argument("--inspect-pewc", dest="inspect_pewc", action="store_true")
    parser.add_argument("--inspect-pewc-groups", dest="inspect_pewc_groups", action="store_true")
    parser.add_argument("--inspect-filter", dest="inspect_filter", default="")
    parser.add_argument("--inspect-truncate", dest="inspect_truncate", type=int, default=300)
    parser.add_argument("--inspect-json", dest="inspect_json", action="store_true")
    parser.add_argument("--inspect-group-order", dest="inspect_group_order", action="store_true")
    parser.add_argument("--addons-enabled", dest="addons_enabled", action="store_true")
    parser.add_argument("--addons-cols", dest="addons_columns", default="")
    parser.add_argument("--addons-meta-key", dest="addons_meta_key", default="_product_addons")
    parser.add_argument("--addons-template-sku", dest="addons_template_sku", default="")
    parser.add_argument("--media-retries", dest="media_retries", type=int, default=8)
    parser.add_argument("--media-retry-wait", dest="media_retry_wait", type=float, default=2.0)
    parser.add_argument("--continue-without-images", dest="continue_without_images", action="store_true")
    parser.add_argument("--skip-option-images", dest="skip_option_images", action="store_true")
    parser.add_argument("--skip-download-files", dest="skip_download_files", action="store_true")
    parser.add_argument("--registry-only", dest="registry_only", action="store_true")
    parser.add_argument("--registry-upload-missing", dest="registry_upload_missing", action="store_true")
    parser.add_argument("--upload-designer-images", dest="upload_designer_images", action="store_true")
    parser.add_argument(
        "--full-refresh",
        dest="full_refresh",
        action="store_true",
        help="Shorthand for a full catalog refresh on existing SKUs: "
        "implies --update-existing and --upload-designer-images (descriptions, gallery, designer, CA meta).",
    )
    parser.add_argument(
        "--products-json",
        dest="products_json",
        default="",
        help="Path to furniture_products_*.json (array from the scraper). When set, CSV is not required.",
    )
    parser.add_argument("--downloads-registry", dest="downloads_registry", default="downloads_files.json")
    parser.add_argument("--index-images-only", dest="index_images_only", action="store_true")
    parser.add_argument("--pewc-sync", dest="pewc_sync", action="store_true")
    parser.add_argument("--no-pewc-sync", dest="pewc_sync", action="store_false")
    parser.add_argument("--pewc-clear-existing", dest="pewc_clear_existing", action="store_true")
    parser.add_argument("--pewc-force-resync", dest="pewc_force_resync", action="store_true")
    parser.add_argument("--debug-flags", dest="debug_flags", action="store_true")
    parser.add_argument("--force-simple", dest="force_simple", action="store_true")
    parser.set_defaults(pewc_sync=True)
    parser.set_defaults(force_simple=False)

    args = parser.parse_args()

    if bool(getattr(args, "full_refresh", False)):
        args.update_existing = True
        args.upload_designer_images = True

    products_json_path: Optional[Path] = None
    pj_arg = (getattr(args, "products_json", None) or "").strip()
    if pj_arg:
        products_json_path = Path(pj_arg)
        if not products_json_path.is_file():
            print(f"--products-json not found: {products_json_path}", file=sys.stderr)
            return 2
        args.csv_path = str(products_json_path.resolve())

    csv_arg = str(args.csv_path or "").strip()
    if not products_json_path:
        if not csv_arg or not Path(csv_arg).exists():
            picked = _pick_latest_products_csv()
            if picked:
                args.csv_path = str(picked)
                print(f"[INFO] Using products CSV: {picked}")

    config_path = Path(args.config_path)
    config_data = _read_kv_config(config_path)

    try:
        cfg = Config(
            site_url=_get_setting(config_data, "SITE_URL", required=True),
            wc_key=_get_setting(config_data, "WC_CONSUMER_KEY", required=True),
            wc_secret=_get_setting(config_data, "WC_CONSUMER_SECRET", required=True),
            wp_username=_get_setting(config_data, "WP_USERNAME", required=True),
            wp_app_password=_get_setting(config_data, "WP_APP_PASSWORD", required=True),
            products_csv=Path(args.csv_path),
            images_dir=Path(args.images_dir),
            status=args.status,
            category_name=args.category,
            addons_enabled=args.addons_enabled,
            addons_meta_key=args.addons_meta_key,
            addons_columns=[c.strip() for c in args.addons_columns.split(",") if c.strip()] if args.addons_columns else [],
            media_retries=int(args.media_retries) if args.media_retries is not None else 8,
            media_retry_wait=float(args.media_retry_wait) if args.media_retry_wait is not None else 2.0,
            continue_without_images=bool(args.continue_without_images),
        )
    except Exception as e:
        print(str(e), file=sys.stderr)
        return 2

    client = WooClient(cfg)

    # --- Inspection modes (abbreviated but fully functional) ---
    if args.inspect_sku:
        sku = str(args.inspect_sku).strip()
        product = client.find_product_by_sku(sku, context="edit")
        if not product:
            print(f"No product found for SKU: {sku}", file=sys.stderr)
            return 1
        if args.inspect_product_images:
            images = product.get("images") if isinstance(product, dict) else None
            print(json.dumps(images if isinstance(images, list) else [], ensure_ascii=False, indent=2))
        else:
            _print_product_meta(product, key_filter=args.inspect_filter, truncate=int(args.inspect_truncate or 0), as_json=bool(args.inspect_json))
        if args.inspect_pewc:
            pid = product.get("id")
            if pid:
                try:
                    pewc_root = client.pewc_request("GET", f"/{int(pid)}/")
                    print("\nPEWC /wc/pewc product")
                    print(json.dumps(pewc_root, ensure_ascii=False, indent=2) if isinstance(pewc_root, (dict, list)) else str(pewc_root))
                    if args.inspect_pewc_groups and isinstance(pewc_root, dict):
                        group_order = pewc_root.get("group_order")
                        group_ids: List[int] = []
                        if isinstance(group_order, str) and group_order.strip():
                            for part in group_order.split(","):
                                part = part.strip()
                                if part.isdigit():
                                    group_ids.append(int(part))
                        elif isinstance(group_order, list):
                            for x in group_order:
                                try:
                                    group_ids.append(int(x))
                                except Exception:
                                    pass
                        for gid in group_ids:
                            grp = client.pewc_request("GET", f"/{int(pid)}/{int(gid)}/")
                            print("\nPEWC group")
                            print(json.dumps(grp, ensure_ascii=False, indent=2) if isinstance(grp, (dict, list)) else str(grp))
                            if isinstance(grp, dict):
                                fids = grp.get("field_ids")
                                if isinstance(fids, list):
                                    for fid in fids:
                                        try:
                                            fid_int = int(fid)
                                            fld = client.pewc_request("GET", f"/{int(pid)}/{int(gid)}/{int(fid_int)}")
                                            print("\nPEWC field")
                                            print(json.dumps(fld, ensure_ascii=False, indent=2) if isinstance(fld, (dict, list)) else str(fld))
                                        except Exception:
                                            continue
                except Exception as e:
                    print(f"\n[WARN] PEWC inspection failed: {e}", file=sys.stderr)
        return 0

    if args.inspect_wp_types:
        wp_headers = {"Authorization": _basic_auth_header(cfg.wp_username, cfg.wp_app_password)}
        url = f"{client.wp_base}/types"
        try:
            res = client.session.get(url, headers=wp_headers, params={"context": "edit"}, timeout=60)
            if res.ok:
                types = res.json()
                simplified = {}
                for k, v in types.items():
                    if isinstance(v, dict):
                        simplified[k] = {"rest_base": v.get("rest_base"), "name": v.get("name"), "slug": v.get("slug")}
                print(json.dumps(simplified, ensure_ascii=False, indent=2))
            else:
                print(f"[WARN] WP types request failed: {res.status_code}", file=sys.stderr)
        except Exception as e:
            print(f"[WARN] Failed to fetch WP types: {e}", file=sys.stderr)
        return 0

    if args.inspect_post:
        wp_headers = {"Authorization": _basic_auth_header(cfg.wp_username, cfg.wp_app_password)}
        obj = _fetch_wp_object_by_id(client.session, client.wp_base, wp_headers, int(args.inspect_post), verbose=bool(args.inspect_post_verbose))
        if obj:
            print(json.dumps(obj, ensure_ascii=False, indent=2))
        else:
            print(f"[WARN] Could not resolve WP object for ID: {int(args.inspect_post)}", file=sys.stderr)
        return 0

    if not products_json_path and not cfg.products_csv.exists():
        print(f"CSV not found: {cfg.products_csv}", file=sys.stderr)
        return 2

    dry_run = bool(args.dry_run)
    update_existing = bool(args.update_existing)
    update_product_images_only = bool(getattr(args, "update_product_images_only", False))
    if update_product_images_only:
        print(
            "[INFO] --update-product-images-only: replace gallery on existing products only; "
            "gallery files are re-uploaded unless you pass --reuse-product-gallery-media."
        )

    category_id = client.ensure_category(cfg.category_name, dry_run=dry_run)

    option_registry_path = Path("options_images.json")
    option_image_registry = _load_option_image_registry(option_registry_path)
    option_registry_dirty = False

    product_registry_path = Path("product_images.json")
    product_image_registry = _load_product_image_registry(product_registry_path)
    product_registry_dirty = False

    designer_registry_path = Path("designer_images.json")
    designer_image_registry = _load_designer_image_registry(designer_registry_path)
    designer_registry_dirty = False

    downloads_registry_path = Path(str(args.downloads_registry or "downloads_files.json"))
    downloads_registry = _load_downloads_registry(downloads_registry_path)
    downloads_registry_dirty = False

    media_exists_cache: Dict[int, bool] = {}
    allow_registry_upload_missing = bool(args.registry_only and args.registry_upload_missing)
    upload_designer_images = bool(getattr(args, "upload_designer_images", False))

    processed = created = updated = skipped = failed = 0
    sku_to_product_id: Dict[str, int] = {}

    if products_json_path:
        print(f"[INFO] Using products JSON: {products_json_path}")
        rows = load_uploader_rows_from_furniture_json(products_json_path)
    else:
        with cfg.products_csv.open("r", encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))

    if args.start:
        rows = rows[args.start:]
    if args.limit and args.limit > 0:
        rows = rows[:args.limit]

    only_sku = (args.only_sku or "").strip()
    for idx, row in enumerate(rows, start=1):
        sku = (row.get("Product Code") or "").strip().upper()
        title = (row.get("Title") or "").strip()
        if not sku or not title:
            skipped += 1
            continue
        if only_sku and sku.lower() != only_sku.lower():
            continue

        existing = None
        existing_pid: Optional[int] = None
        if not update_existing and not update_product_images_only:
            existing = client.find_product_by_sku(sku)
            if existing and existing.get("id"):
                try:
                    existing_pid = int(existing.get("id"))
                except Exception:
                    existing_pid = None
            if existing and (not args.update_downloads) and (not args.pewc_sync):
                processed += 1
                skipped += 1
                print(f"  • SKIP (exists): {sku}")
                continue

        try:
            local_images = iter_local_images(cfg.images_dir, sku)
            media_ids: List[int] = []
            print(f"[{idx}/{len(rows)}] Processing {sku} - {title}")

            reupload_product_gallery = update_product_images_only and not bool(
                getattr(args, "reuse_product_gallery_media", False)
            )

            # Product images upload/resolve
            for img in local_images:
                if not _is_product_gallery_image_file(img):
                    continue
                upload_name = f"{sku}-{img.name}"
                reg_key = _normalize_image_key(Path(upload_name))
                media_id = None

                if reupload_product_gallery:
                    if not (args.registry_only and not allow_registry_upload_missing):
                        media_id = client.wp_upload_media(
                            img, title=f"{sku} - {title}", dry_run=dry_run, upload_filename=upload_name
                        )
                        if media_id:
                            img_url = _get_media_source_url(client, media_id)
                            product_image_registry[reg_key] = {
                                "id": media_id,
                                "url": img_url,
                                "filename": upload_name,
                            }
                            product_registry_dirty = True
                else:
                    cached = product_image_registry.get(reg_key, {})
                    cached_id = cached.get("id")
                    if cached_id:
                        try:
                            media_id = int(cached_id)
                            if not _wp_media_exists_cached(client, media_id, media_exists_cache):
                                media_id = None
                        except Exception:
                            media_id = None
                    if media_id is None:
                        found = client.wp_find_media_by_filename(upload_name)
                        if found and found.get("id"):
                            media_id = int(found.get("id"))
                            src = found.get("source_url")
                            product_image_registry[reg_key] = {
                                "id": media_id,
                                "url": str(src) if src else None,
                                "filename": upload_name,
                            }
                            product_registry_dirty = True
                        elif args.registry_only and not allow_registry_upload_missing:
                            media_id = None
                        else:
                            media_id = client.wp_upload_media(
                                img, title=f"{sku} - {title}", dry_run=dry_run, upload_filename=upload_name
                            )
                            if media_id:
                                img_url = _get_media_source_url(client, media_id)
                                product_image_registry[reg_key] = {
                                    "id": media_id,
                                    "url": img_url,
                                    "filename": upload_name,
                                }
                                product_registry_dirty = True
                if media_id:
                    media_ids.append(media_id)

            if not media_ids:
                reg_ids = _registry_media_ids_for_sku(
                    product_image_registry, sku, client=client, media_exists_cache=media_exists_cache
                )
                if reg_ids:
                    media_ids = reg_ids

            images_payload = []
            if media_ids:
                images_payload.append({"id": media_ids[0], "position": 0})
                for pos, mid in enumerate(media_ids[1:], start=1):
                    images_payload.append({"id": mid, "position": pos})

            if update_product_images_only:
                existing_for_images = client.find_product_by_sku(sku)
                if not existing_for_images or not existing_for_images.get("id"):
                    processed += 1
                    skipped += 1
                    print(f"  • SKIP (no product): {sku}")
                else:
                    pid_img = int(existing_for_images.get("id"))
                    local_gallery_count = sum(1 for p in local_images if _is_product_gallery_image_file(p))
                    if dry_run:
                        processed += 1
                        updated += 1
                        sku_to_product_id[sku] = pid_img
                        print(
                            f"  [dry-run] UPDATE-IMAGES: {sku} (id={pid_img}) — {local_gallery_count} local file(s)"
                        )
                    elif not images_payload:
                        processed += 1
                        failed += 1
                        print(
                            f"  ✗ UPDATE-IMAGES: {sku} — no gallery media IDs "
                            f"(need files under {cfg.images_dir / sku / 'product_images'} or registry keys like {sku.lower()}-001)",
                            file=sys.stderr,
                        )
                    else:
                        client.update_product_gallery_images(pid_img, images_payload, dry_run=False)
                        processed += 1
                        updated += 1
                        sku_to_product_id[sku] = pid_img
                        print(f"  ✓ UPDATE-IMAGES: {sku} (id={pid_img})")
                if product_registry_dirty:
                    _save_product_image_registry(product_registry_path, product_image_registry)
                    product_registry_dirty = False
                continue

            # Option images
            option_image_urls: Dict[str, str] = {}
            option_image_ids: Dict[str, int] = {}
            option_images_by_group: Dict[str, List[Path]] = {}
            if not args.skip_option_images:
                option_images_by_group = iter_option_images(cfg.images_dir, sku)
                for group_name, image_paths in option_images_by_group.items():
                    for img_path in image_paths:
                        stem_key = img_path.stem
                        ns_key = f"{group_name}/{img_path.stem}"
                        reg_key = _normalize_image_key(img_path)
                        cached = option_image_registry.get(reg_key, {})
                        cached_id = cached.get("id")
                        media_id = None
                        if cached_id:
                            try:
                                media_id = int(cached_id)
                                if not _wp_media_exists_cached(client, media_id, media_exists_cache):
                                    media_id = None
                            except Exception:
                                media_id = None
                        if media_id is None:
                            found = client.wp_find_media_by_filename(img_path.name)
                            if found and found.get("id"):
                                media_id = int(found.get("id"))
                                src = found.get("source_url")
                                option_image_registry[reg_key] = {"id": media_id, "url": str(src) if src else None, "filename": img_path.name}
                                option_registry_dirty = True
                            elif args.registry_only and not allow_registry_upload_missing:
                                continue
                            else:
                                media_id = client.wp_upload_media(img_path, title=f"{sku} - {group_name} - {img_path.stem}", dry_run=dry_run)
                                if media_id:
                                    img_url = _get_media_source_url(client, media_id)
                                    option_image_registry[reg_key] = {"id": media_id, "url": img_url, "filename": img_path.name}
                                    option_registry_dirty = True
                        if media_id:
                            option_image_ids[ns_key] = media_id
                            option_image_ids[stem_key] = media_id
                            img_url = option_image_registry.get(reg_key, {}).get("url")
                            if img_url:
                                option_image_urls[ns_key] = img_url
                                option_image_urls[stem_key] = img_url

            # Designer image
            designer_image_id = None
            designer_image_url = (row.get("Designer Image URL") or "").strip() or None
            designer = (row.get("Designer") or "").strip()
            if upload_designer_images and designer and designer_image_url:
                dkey = _normalize_designer_key(designer)
                cached = designer_image_registry.get(dkey, {})
                mid = cached.get("id")
                if mid and not _wp_media_exists_cached(client, mid, media_exists_cache):
                    mid = None
                if not mid:
                    mid2, src2 = _upload_designer_image_from_url(client, designer, designer_image_url, dry_run=dry_run)
                    if mid2:
                        designer_image_registry[dkey] = {"id": mid2, "url": src2, "name": designer}
                        designer_registry_dirty = True
                        mid = mid2
                if mid:
                    designer_image_id = mid
                if cached.get("url"):
                    designer_image_url = cached["url"]

            # Dimensions
            dimensions_image_ids = []
            for pos, dim_path in enumerate(iter_dimensions_images(cfg.images_dir, sku), 1):
                upload_name = f"{sku}-dimension-{pos:02d}{dim_path.suffix.lower()}"
                found = client.wp_find_media_by_filename(upload_name)
                mid = None
                if found and found.get("id"):
                    mid = int(found.get("id"))
                elif not args.registry_only or allow_registry_upload_missing:
                    mid = client.wp_upload_media(dim_path, title=f"{sku} - {title} - Dimensions {pos}", dry_run=dry_run, upload_filename=upload_name)
                if mid:
                    dimensions_image_ids.append(mid)

            # Downloads
            downloads_json = []
            for it in _parse_downloads_field(row.get("Downloads") or ""):
                url = it["url"]
                label = it["label"]
                filename = it["filename"]
                # Only keep the Product sheet PDF as a download.
                # The source site uses URLs like /descargas/5726 without a .pdf extension, so we
                # map product sheets to our uploaded filename convention: <SKU>-product-sheet.pdf
                label_norm = (str(label or "").strip().lower())
                is_product_sheet = "product sheet" in label_norm or "product-sheet" in label_norm

                registry_key = _pick_download_registry_filename(downloads_registry, sku=sku, label=label)
                if registry_key:
                    filename = registry_key
                elif is_product_sheet:
                    sku_base = str(sku or "").strip().upper()
                    if sku_base.endswith("00") and len(sku_base) > 2:
                        sku_base = sku_base[:-2]
                    expected_pdf_filename = f"{sku_base}-product-sheet.pdf"
                    if not filename or not Path(filename).suffix:
                        filename = expected_pdf_filename

                entry = {"label": label, "url": url, "filename": filename}
                fn_key = (filename or "").strip()
                if fn_key:
                    reg = downloads_registry.get(fn_key)
                    if isinstance(reg, dict) and reg.get("id"):
                        try:
                            entry["media_id"] = int(reg.get("id"))
                        except Exception:
                            pass
                        reg_url = reg.get("url")
                        if reg_url:
                            entry["media_url"] = str(reg_url)

                        # Prefer the WP attachment URL for product sheet links.
                        entry["url"] = str(reg_url)

                local_path = _find_local_download_file(cfg.images_dir / "downloads", filename) if filename else None
                upload_name = _infer_download_upload_name(local_path, url, filename)
                found = client.wp_find_media_by_filename(upload_name)
                if found and found.get("id"):
                    entry["media_id"] = int(found.get("id"))
                    if found.get("source_url"):
                        entry["media_url"] = found["source_url"]
                        entry["url"] = found["source_url"]
                    if fn_key:
                        downloads_registry[fn_key] = {
                            "id": int(found.get("id")),
                            "url": str(found.get("source_url")) if found.get("source_url") else None,
                            "filename": fn_key,
                        }
                        downloads_registry_dirty = True
                if local_path and not args.skip_download_files and "media_id" not in entry:
                    if not _should_skip_download_upload(upload_name):
                        mid = None
                        if not args.registry_only or allow_registry_upload_missing:
                            mid = client.wp_upload_media(local_path, title=f"{sku} - {title} - {label or local_path.stem}", dry_run=dry_run, upload_filename=upload_name)
                        if mid:
                            entry["media_id"] = mid
                            src = _get_media_source_url(client, mid)
                            if src:
                                entry["media_url"] = src
                            if fn_key:
                                downloads_registry[fn_key] = {"id": int(mid), "url": str(src) if src else None, "filename": fn_key}
                                downloads_registry_dirty = True
                downloads_json.append(entry)

            if existing_pid and args.update_downloads and not update_existing:
                try:
                    client.wc_request(
                        "PUT",
                        f"/products/{int(existing_pid)}",
                        json_body={"meta_data": [{"key": "ca_downloads_json", "value": json.dumps(downloads_json, ensure_ascii=False)}]},
                    )
                    processed += 1
                    updated += 1
                    sku_to_product_id[sku] = int(existing_pid)
                    print(f"  ✓ UPDATE-DOWNLOADS: {sku} (id={existing_pid})")
                except Exception as e:
                    processed += 1
                    failed += 1
                    print(f"  ✗ UPDATE-DOWNLOADS FAILED: {sku} (id={existing_pid}): {e}", file=sys.stderr)
                continue

            if existing_pid and args.pewc_sync and not update_existing:
                try:
                    ensure_pewc_product_meta(client, int(existing_pid))
                    sync_pewc_addons_for_product(
                        client,
                        int(existing_pid),
                        row,
                        option_image_urls,
                        option_image_ids,
                        option_images_by_group,
                        clear_existing=bool(args.pewc_clear_existing),
                        force_resync=bool(args.pewc_force_resync),
                    )
                    processed += 1
                    updated += 1
                    sku_to_product_id[sku] = int(existing_pid)
                    print(f"  ✓ PEWC-SYNC: {sku} (id={existing_pid})")
                except Exception as e:
                    processed += 1
                    failed += 1
                    print(f"  ✗ PEWC-SYNC FAILED: {sku} (id={existing_pid}): {e}", file=sys.stderr)
                continue

            versions_skus = _extract_product_codes_from_links_field(row.get("Versions") or "")
            modules_skus = _extract_product_codes_from_links_field(row.get("Modules") or "")
            collection_skus = _extract_product_codes_from_links_field(row.get("Collection Items") or "")

            payload = {
                "name": title,
                "type": "simple",
                "status": cfg.status,
                "sku": sku,
                "description": _wc_html_description((row.get("Description") or "").strip()),
                "short_description": _wc_html_description((row.get("Short Description") or "").strip()),
                "regular_price": "10",
                "categories": [{"id": category_id}] if category_id else ([{"name": cfg.category_name}] if cfg.category_name else []),
                "images": images_payload,
                "attributes": build_attributes_from_row(row),
            }
            dims = _parse_shipping_dimensions_cm(row.get("Dimensions") or "")
            if dims:
                payload["dimensions"] = dims

            if update_existing and not images_payload:
                payload.pop("images", None)

            meta_list = []
            if cfg.addons_enabled and cfg.addons_columns:
                addons_meta = build_addons_meta(row, cfg.addons_columns, cfg.addons_meta_key)
                if addons_meta:
                    meta_list = _merge_meta_data(meta_list, addons_meta)
            product_addons_meta = build_product_addons_ultimate_meta(row, option_image_urls)
            if product_addons_meta:
                meta_list = _merge_meta_data(meta_list, product_addons_meta)
            ca_meta = build_ca_meta(row, designer_image_id=designer_image_id, designer_image_url=designer_image_url,
                                    downloads_json=downloads_json, dimensions_image_ids=dimensions_image_ids,
                                    versions_skus=versions_skus, modules_skus=modules_skus, collection_skus=collection_skus)
            if ca_meta:
                meta_list = _merge_meta_data(meta_list, ca_meta)
            if meta_list:
                payload["meta_data"] = meta_list

            action, pid = client.create_or_update_product(payload, sku, update_existing, dry_run, force_simple=bool(args.force_simple))
            processed += 1
            if pid:
                sku_to_product_id[sku] = pid

            if args.pewc_sync and not dry_run and action in {"create", "update"} and pid:
                try:
                    ensure_pewc_product_meta(client, pid)
                    sync_pewc_addons_for_product(client, pid, row, option_image_urls, option_image_ids,
                                                 option_images_by_group, clear_existing=bool(args.pewc_clear_existing),
                                                 force_resync=bool(args.pewc_force_resync))
                    print(f"[DEBUG] {sku}: PEWC add-ons synced via REST")
                except Exception as e:
                    if cfg.continue_without_images:
                        print(f"[WARN] {sku}: PEWC sync failed: {e}", file=sys.stderr)
                    else:
                        raise

            if action == "create":
                created += 1
            elif action == "update":
                updated += 1
            else:
                skipped += 1
            print(f"  ✓ {action.upper()}: {sku} (id={pid})")

            if option_registry_dirty:
                _save_option_image_registry(option_registry_path, option_image_registry)
                option_registry_dirty = False
            if product_registry_dirty:
                _save_product_image_registry(product_registry_path, product_image_registry)
                product_registry_dirty = False
            if designer_registry_dirty:
                _save_designer_image_registry(designer_registry_path, designer_image_registry)
                designer_registry_dirty = False
            if downloads_registry_dirty:
                _save_downloads_registry(downloads_registry_path, downloads_registry)
                downloads_registry_dirty = False

        except Exception as e:
            failed += 1
            print(f"[{idx}/{len(rows)}] FAILED: {sku} - {title}: {e}", file=sys.stderr)

    if not dry_run and sku_to_product_id:
        def _resolve_ids(skus: List[str]) -> List[int]:
            out: List[int] = []
            for s in skus:
                s = (s or "").strip().upper()
                if not s:
                    continue
                rid = sku_to_product_id.get(s)
                if not rid:
                    try:
                        prod = client.find_product_by_sku(s)
                    except Exception:
                        prod = None
                    if prod and prod.get("id"):
                        try:
                            rid = int(prod.get("id"))
                            sku_to_product_id[s] = int(rid)
                        except Exception:
                            rid = None
                if rid and int(rid) not in out:
                    out.append(int(rid))
            return out

        for row in rows:
            sku = (row.get("Product Code") or "").strip().upper()
            if not sku:
                continue
            pid = sku_to_product_id.get(sku)
            if not pid:
                continue
            versions_skus = _extract_product_codes_from_links_field(row.get("Versions") or "")
            modules_skus = _extract_product_codes_from_links_field(row.get("Modules") or "")
            collection_skus = _extract_product_codes_from_links_field(row.get("Collection Items") or "")

            meta_updates: List[dict] = []
            v_ids = _resolve_ids(versions_skus)
            m_ids = _resolve_ids(modules_skus)
            c_ids = _resolve_ids(collection_skus)
            if v_ids:
                meta_updates.append({"key": "ca_versions_product_ids", "value": json.dumps(v_ids)})
            if m_ids:
                meta_updates.append({"key": "ca_modules_product_ids", "value": json.dumps(m_ids)})
            if c_ids:
                meta_updates.append({"key": "ca_collection_product_ids", "value": json.dumps(c_ids)})

            if meta_updates:
                try:
                    client.wc_request("PUT", f"/products/{int(pid)}", json_body={"meta_data": meta_updates})
                except Exception as e:
                    print(f"[WARN] {sku}: failed to update relationship meta: {e}", file=sys.stderr)

    print(f"\nSummary\n  processed: {processed}\n  created:   {created}\n  updated:   {updated}\n  skipped:   {skipped}\n  failed:    {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())