"""
Furniture Product Scraper for Colección Alexandra
Scrapes product details including all customization options
"""

import requests
from bs4 import BeautifulSoup
from bs4.element import Tag
import json
import csv
from datetime import datetime
import time
import re
import os
import sys
import argparse
import hashlib
import shutil
from urllib.parse import urlparse
from urllib.parse import urljoin
from typing import Any, Dict, List, Optional, Tuple

# Colección Alexandra product template: hero <img> (first when uploading as 001.jpg / featured).
MAIN_PRODUCT_IMG_XPATH = "/html/body/main/div[1]/div/div[2]/div/div[1]/div/img"
# Product gallery: swiper uses id swiper-wrapper-* OR class swiper-wrapper; structural fallback matches CA layout.
PRODUCT_GALLERY_SWIPER_WRAPPER_IMG_CSS = '[id^="swiper-wrapper-"] img, [class*="swiper-wrapper"] img'
DIMENSIONS_ACCORDION_ID = "Accordion-ficha-productos"

# Split merged bullets like "- Width: ... - Depth: ..." into separate lines for display / wpautop.
_DIM_SPLIT_NEXT_MEASUREMENT_RE = re.compile(
    r'(?<![\r\n]) -\s+(?=(?:width|depth|height|diameter|length|seat|arm|ø)\s*:)',
    re.IGNORECASE,
)


def _normalize_dimension_line(text: str) -> str:
    """Trim and collapse spaces/tabs only; keep newlines so separate <p> lines stay separate."""
    t = (text or '').strip()
    if not t:
        return ''
    return re.sub(r'[ \t]+', ' ', t)


def _dimension_segment_is_measurement(seg: str) -> bool:
    pl = (seg or "").strip().lower()
    if not pl or len(pl) > 600:
        return False
    if "passion for design" in pl or "multidisciplinary artist" in pl:
        return False
    if pl.startswith("designer") and len(pl) > 15:
        return False
    if re.search(r"\b(width|depth|height|diameter|length|seat|arm height|ø)\s*:", pl):
        return True
    if re.search(r"\d+(?:\.\d+)?\s*(?:cm\.?|mm\.?|\bin\.?\b)", pl, re.I):
        return True
    return False


def sanitize_dimensions_for_store(text: str) -> str:
    """Clean legacy/bad dimension blobs: drop designer prose, de-dupe pipe segments, one measurement per block."""
    s = (text or "").strip()
    if not s:
        return ""
    # Drop trailing "| Designer … / bio" tails from wrong panel boundaries.
    cut = re.split(
        r"(?:\s*[\|\n]+\s*|\n)(?=Designer(?:\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)?(?:'s|\s+))",
        s,
        maxsplit=1,
        flags=re.I,
    )
    if len(cut) == 2 and (
        "passion" in cut[1].lower()
        or "dna" in cut[1].lower()
        or len(cut[1]) > 120
    ):
        s = cut[0].strip()
    s = s.strip(" |")
    # Keep newline boundaries (separate CA <p> lines); only collapse spaces/tabs within a line.
    parts = [re.sub(r"[^\S\n]+", " ", p.strip()) for p in re.split(r"\s*\|\s*", s) if p.strip()]
    dim_like: List[str] = []
    seen_norm: set = set()
    for p in parts:
        if not _dimension_segment_is_measurement(p):
            continue
        split_sub = _DIM_SPLIT_NEXT_MEASUREMENT_RE.sub("\n\n- ", p)
        for chunk in re.split(r"\n\s*\n+", split_sub):
            c = chunk.strip()
            if not c or not _dimension_segment_is_measurement(c):
                continue
            k = c.lower()
            if k in seen_norm:
                continue
            seen_norm.add(k)
            dim_like.append(c)
    if dim_like:
        return "\n\n".join(dim_like)
    s = _DIM_SPLIT_NEXT_MEASUREMENT_RE.sub("\n\n- ", s)
    s = re.sub(r"[^\S\n]+", " ", s).strip()
    return s


def _dedupe_repeated_designer_bio(bio: str) -> str:
    """Fichas sometimes duplicate the same <p> twice (nested invalid <p>)."""
    b = (bio or "").strip()
    if len(b) < 120:
        return b
    half = len(b) // 2
    if b[:half].strip() == b[half:].strip():
        return b[:half].strip()
    return b


# Optional defaults for --require-login (prefer env vars CA_LOGIN_EMAIL / CA_LOGIN_PASSWORD).
DEFAULT_CA_LOGIN_EMAIL = ""
DEFAULT_CA_LOGIN_PASSWORD = ""

# One <p> on fichas often merges two rhetorical paragraphs. Split after sentence end when the
# next sentence clearly starts a second marketing block (collection line, combination line, etc.).
_FICHA_STORY_PARAGRAPH_BREAK_RE = re.compile(
    r'(?<=[.!?])\s+(?='
    r'(?:Part of the \w+|'  # "Part of the Isole collection…"
    r'Can be combined\b|'
    r'It can be customized\b|'
    r'It can also be customized\b|'
    r'It can also be\b'
    r'))',
    re.IGNORECASE,
)

class FurnitureScraper:
    def __init__(self):
        self.base_url = "https://www.coleccionalexandra.com"
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
        })
        self.products = []
        self.attempted = 0
        self.exported = 0
        self.failed = []
        self._last_scrape_error = ''

    def login(self, email: str, password: str, *, login_url: str = 'https://www.coleccionalexandra.com/en/login') -> bool:
        """Best-effort login.

        This site may change its auth flow; we attempt to:
        - GET the login page to collect cookies + hidden fields (CSRF token)
        - POST credentials to the form action
        """
        email = (email or '').strip()
        password = password or ''
        if not email or not password:
            return False

        try:
            r = self.session.get(login_url, timeout=30)
        except Exception:
            return False
        if not r.ok:
            return False

        soup = BeautifulSoup(r.text, 'html.parser')
        form = None
        for f in soup.find_all('form'):
            action = (f.get('action') or '').strip()
            if not action:
                continue
            if 'login' in action.lower():
                form = f
                break
        if form is None:
            form = soup.find('form')
        if form is None:
            return False

        action = (form.get('action') or '').strip() or login_url
        post_url = urljoin(login_url, action)

        payload = {}
        for inp in form.select('input[name]'):
            name = (inp.get('name') or '').strip()
            if not name:
                continue
            payload[name] = (inp.get('value') or '').strip()

        # Map credentials to the most likely field names found in the form.
        email_field = None
        password_field = None
        for inp in form.select('input[name]'):
            n = (inp.get('name') or '').strip()
            if not n:
                continue
            t = (inp.get('type') or '').strip().lower()
            if t == 'password':
                password_field = password_field or n
            if t in {'email', 'text'}:
                ln = n.lower()
                if 'email' in ln or 'user' in ln or 'login' in ln or 'username' in ln:
                    email_field = email_field or n

        # Common fallbacks
        if not email_field:
            for cand in ['email', 'username', 'user', 'login']:
                if cand in payload:
                    email_field = cand
                    break
        if not password_field:
            for cand in ['password', 'pass', 'passwd']:
                if cand in payload:
                    password_field = cand
                    break

        if email_field:
            payload[email_field] = email
        else:
            payload['email'] = email
        if password_field:
            payload[password_field] = password
        else:
            payload['password'] = password

        # Include submit button value if present (some forms require it)
        submit = form.select_one('button[name],input[type="submit"][name]')
        if submit:
            sn = (submit.get('name') or '').strip()
            if sn and sn not in payload:
                payload[sn] = (submit.get('value') or '').strip() or '1'

        try:
            pr = self.session.post(
                post_url,
                data=payload,
                timeout=30,
                allow_redirects=True,
                headers={'Referer': login_url},
            )
        except Exception:
            return False

        # Heuristic: after login, many sites redirect away from /login or include a logout link
        if pr.url and '/login' not in pr.url:
            return True

        txt = pr.text or ''
        if re.search(r'(?i)logout|sign\s*out|my\s*account|profile', txt):
            return True

        # Secondary check: revisit login page; some sites replace it with account info when logged in
        try:
            rr = self.session.get(login_url, timeout=30)
            if rr.ok and re.search(r'(?i)logout|sign\s*out|my\s*account|profile', rr.text or ''):
                return True
        except Exception:
            pass
        return False

    def _is_three_d_download(self, url: str, label: str) -> bool:
        """Exclude 3D/CAD model bundles from scraped downloads and from disk download loop."""
        lab = (label or '').strip().lower()
        if re.search(
            r'\b3d\b|\b3-d\b|three[-\s]?d(?:imensional)?\b|modelo\s+3d|archivo\s+3d|fichero\s+3d|'
            r'librería\s+3d|library\s+3d|\bcad\b\s*[-–]?\s*3d|3d\s*[-–]?\s*cad',
            lab,
        ):
            return True
        u = (url or '').strip().lower()
        path = urlparse(u).path.lower()
        if re.search(r'(?i)/3d\b|/download/3d\b|3d_file|3d-file', path):
            return True
        if path.endswith(
            (
                '.3ds',
                '.obj',
                '.fbx',
                '.dae',
                '.gltf',
                '.glb',
                '.blend',
                '.max',
                '.skp',
                '.rvt',
                '.ifc',
                '.stp',
                '.step',
                '.x3d',
                '.stl',
            )
        ):
            return True
        return False

    def _extract_downloads(self, soup, base_url: str) -> List[Dict[str, str]]:
        downloads: List[Dict[str, str]] = []

        root = soup
        start = None
        for heading in root.find_all(['h1', 'h2', 'h3', 'h4', 'p', 'div', 'span', 'button', 'a']):
            t = heading.get_text(' ', strip=True)
            if t and t.strip().lower() == 'downloads':
                start = heading
                break

        def _looks_like_download(u: str) -> bool:
            if not u:
                return False
            pu = urlparse(u)
            path = (pu.path or '').lower()
            if any(path.endswith(ext) for ext in ['.pdf', '.zip', '.rar', '.dwg', '.dxf', '.3ds', '.obj', '.fbx', '.max', '.skp', '.rvt', '.ifc', '.stp', '.step']):
                return True
            if re.search(r'(?i)/descargas/\d+\b', path):
                return True
            if re.search(r'(?i)download|descarga', u):
                return True
            return False

        if start is not None:
            steps = 0
            for el in start.next_elements:
                steps += 1
                if steps > 500:
                    break
                if getattr(el, 'name', None) in {'h1', 'h2', 'h3', 'h4'}:
                    t = el.get_text(' ', strip=True)
                    if t and t.strip().lower() in {'versions', 'modules', 'dimensions', 'gallery', 'designer'}:
                        break
                if getattr(el, 'name', None) == 'a' and el.get('href'):
                    url = urljoin(base_url, el.get('href'))
                    if not _looks_like_download(url):
                        continue
                    label = el.get_text(' ', strip=True)
                    if not label:
                        label = os.path.basename(urlparse(url).path)
                    downloads.append({'label': label, 'url': url})
                if getattr(el, 'name', None) in {'button', 'a'}:
                    action = (el.get('data-action') or el.get('data-url') or '').strip()
                    if action:
                        url = urljoin(base_url, action)
                        if _looks_like_download(url):
                            label = el.get_text(' ', strip=True)
                            if not label:
                                label = os.path.basename(urlparse(url).path)
                            downloads.append({'label': label, 'url': url})

        if not downloads:
            for a in soup.find_all('a', href=True):
                url = urljoin(base_url, a.get('href'))
                if not _looks_like_download(url):
                    continue
                label = a.get_text(' ', strip=True) or os.path.basename(urlparse(url).path)
                downloads.append({'label': label, 'url': url})

            for btn in soup.find_all(['button', 'a']):
                action = (btn.get('data-action') or btn.get('data-url') or '').strip()
                if not action:
                    continue
                url = urljoin(base_url, action)
                if not _looks_like_download(url):
                    continue
                label = btn.get_text(' ', strip=True) or os.path.basename(urlparse(url).path)
                downloads.append({'label': label, 'url': url})

        # De-dup
        seen = set()
        out: List[Dict[str, str]] = []
        for d in downloads:
            u = d.get('url')
            if not u or u in seen:
                continue
            if self._is_three_d_download(u, (d.get('label') or '') if isinstance(d, dict) else ''):
                continue
            seen.add(u)
            out.append(d)
        return out

    @staticmethod
    def _child_div_tags(tag):
        return [c for c in tag.children if getattr(c, 'name', None) == 'div']

    def _locate_dimensions_panel(self, soup):
        """Narrow to the Dimensions accordion body only (not the whole sidebar or Designer block)."""
        if not soup:
            return None
        for sel in (
            '#collapseDimensiones .accordion-body',
            '#collapseMedidas .accordion-body',
        ):
            hit = soup.select_one(sel)
            if hit is not None and (hit.get_text(strip=True) or hit.find(['p', 'li', 'img'])):
                return hit

        for btn in soup.select('button.accordion-button, .accordion-button.accordion-ficha'):
            label = (btn.get_text() or '').strip().lower()
            if not label:
                continue
            if 'dimension' not in label and 'medida' not in label:
                continue
            tid = (btn.get('data-bs-target') or '').strip()
            if tid.startswith('#'):
                collapse = soup.select_one(tid)
                if collapse is not None:
                    ab = collapse.select_one('.accordion-body')
                    if ab is not None:
                        return ab

        acc = soup.find(id=DIMENSIONS_ACCORDION_ID)
        if acc:
            divs = self._child_div_tags(acc)
            if len(divs) >= 4:
                return divs[3]
        return self._dimensions_panel_structural_manual(soup)

    def _dimensions_panel_structural_manual(self, soup):
        # /html/body/main/div[2]/div[1]/div/div[4]
        try:
            body = soup.find('body')
            main = body.find('main') if body else None
            if not main:
                return None
            divs = self._child_div_tags(main)
            if len(divs) < 2:
                return None
            n = divs[1]
            divs = self._child_div_tags(n)
            if len(divs) < 1:
                return None
            n = divs[0]
            divs = self._child_div_tags(n)
            if len(divs) < 1:
                return None
            n = divs[0]
            divs = self._child_div_tags(n)
            if len(divs) < 4:
                return None
            return divs[3]
        except Exception:
            return None

    def _extract_dimensions_images(self, soup, base_url: str) -> List[str]:
        panel = self._locate_dimensions_panel(soup)
        urls: List[str] = []

        def collect_from_container(container):
            nonlocal urls
            if not container:
                return
            seen = set(urls)
            for img in container.find_all('img'):
                for raw in self._iter_raw_urls_from_img_tag(img):
                    u = self._normalize_image_url(raw, base=base_url)
                    if not u or u in seen or self._should_skip_image_url(u):
                        continue
                    seen.add(u)
                    urls.append(u)

        if panel is not None:
            collect_from_container(panel)

        # Legacy: heading "Dimensions" (older templates)
        if not urls:
            heading = None
            for h in soup.find_all(['h1', 'h2', 'h3', 'h4']):
                t = h.get_text(' ', strip=True)
                if t and t.strip().lower() == 'dimensions':
                    heading = h
                    break
            if heading is not None:
                collect_from_container(heading.parent or soup)

        return urls

    def _extract_dimensions_text(self, soup) -> str:
        panel = self._locate_dimensions_panel(soup)

        def text_from_panel(p) -> str:
            if not p:
                return ''
            lines: List[str] = []
            seen_lower: set = set()

            def add_line(raw: str) -> None:
                t = _normalize_dimension_line(raw)
                if len(t) < 2:
                    return
                tl = t.lower()
                if tl in {'dimensions', 'dimension', 'downloads'}:
                    return
                if any(x in tl for x in ['legal notice', 'privacy policy', 'cookies policy', 'cookie']):
                    return
                if tl in seen_lower:
                    return
                seen_lower.add(tl)
                lines.append(t)

            for child in p.find_all(recursive=False):
                if child.name == 'p':
                    add_line(child.get_text(' ', strip=True))
                elif child.name == 'ul':
                    for li in child.find_all('li', recursive=False):
                        add_line(li.get_text(' ', strip=True))

            if not lines:
                for li in p.find_all('li'):
                    add_line(li.get_text(' ', strip=True))

            if not lines:
                raw_body = p.get_text('\n', strip=True)
                raw_body = re.sub(r'^\s*Dimensions\s*', '', raw_body, flags=re.I).strip()
                for ln in re.split(r'\n+', raw_body):
                    add_line(ln)

            out = '\n\n'.join(lines) if lines else ''
            out = out[:4000] if len(out) > 4000 else out
            return sanitize_dimensions_for_store(out)

        if panel is not None:
            return text_from_panel(panel)

        # No accordion match: legacy "Dimensions" heading walk (older templates)
        heading = None
        for h in soup.find_all(['h1', 'h2', 'h3', 'h4']):
            t = h.get_text(' ', strip=True)
            if t and t.strip().lower() == 'dimensions':
                heading = h
                break
        if heading is None:
            return ''

        parts: List[str] = []
        steps = 0
        for el in heading.next_elements:
            steps += 1
            if steps > 350:
                break
            if getattr(el, 'name', None) in {'h1', 'h2', 'h3', 'h4'}:
                t = el.get_text(' ', strip=True)
                if t and t.strip().lower() in {'downloads', 'versions', 'modules', 'gallery', 'designer'}:
                    break
            if getattr(el, 'name', None) in {'li', 'p', 'div', 'span'}:
                t = el.get_text(' ', strip=True)
                if not t:
                    continue
                t = re.sub(r'\s+', ' ', t).strip()
                if len(t) < 3:
                    continue
                tl = t.lower()
                if any(x in tl for x in ['legal notice', 'privacy policy', 'cookies policy']):
                    continue
                if tl.startswith('designer') or 'passion for design' in tl:
                    break
                if t not in parts:
                    parts.append(t)
            if len(parts) >= 10:
                break

        txt = '\n\n'.join(parts).strip()
        txt = sanitize_dimensions_for_store(txt)
        return txt[:4000] if len(txt) > 4000 else txt

    def _extract_collection_items(self, soup, base_url: str) -> List[Dict[str, str]]:
        """Extract the 'Discover the <X> collection' items."""
        heading = None
        for h in soup.find_all(['h1', 'h2', 'h3', 'h4']):
            t = h.get_text(' ', strip=True)
            if not t:
                continue
            t_norm = t.strip().lower()
            if t_norm.startswith('discover the ') and t_norm.endswith(' collection'):
                heading = h
                break
        if heading is None:
            return []

        container = heading.parent or soup
        items: List[Dict[str, str]] = []
        for a in container.find_all('a', href=True):
            href = a.get('href')
            if not href:
                continue
            url = urljoin(base_url, href)
            if '/product/' not in url:
                continue
            txt = a.get_text(' ', strip=True)
            code = self._extract_product_code(BeautifulSoup(str(a), 'html.parser'), url)
            items.append({'title': txt, 'product_code': code, 'url': url})

        seen = set()
        out: List[Dict[str, str]] = []
        for it in items:
            u = it.get('url')
            if not u or u in seen:
                continue
            seen.add(u)
            out.append(it)
        return out

    def _extract_link_section(self, soup, base_url: str, section_title: str) -> List[Dict[str, str]]:
        items: List[Dict[str, str]] = []
        title_norm = (section_title or '').strip().lower()
        if not title_norm:
            return items

        heading = None
        for h in soup.find_all(['h1', 'h2', 'h3', 'h4']):
            t = h.get_text(' ', strip=True)
            if t and t.strip().lower() == title_norm:
                heading = h
                break
        if heading is None:
            return items

        # Use parent container; collect /product/ links
        container = heading.parent or soup
        for a in container.find_all('a', href=True):
            href = a.get('href')
            if not href:
                continue
            url = urljoin(base_url, href)
            if '/product/' not in url:
                continue
            txt = a.get_text(' ', strip=True)
            code = self._extract_product_code(BeautifulSoup(str(a), 'html.parser'), url)
            items.append({'title': txt, 'product_code': code, 'url': url})

        # de-dup by url
        seen = set()
        out: List[Dict[str, str]] = []
        for it in items:
            u = it.get('url')
            if not u or u in seen:
                continue
            seen.add(u)
            out.append(it)
        return out

    def _pick_designer_section_heading(self, soup):
        """Choose the real 'Designer' block heading; skip Dimensions accordion Gallery/Designer tabs."""
        if not soup:
            return None
        collapse_dim_re = re.compile(r'collapseDimension', re.I)
        collapse_med_re = re.compile(r'collapseMedid', re.I)
        best: Optional[Tuple[int, int, Any]] = None
        for i, h in enumerate(
            soup.find_all(['h1', 'h2', 'h3', 'h4', 'h5', 'button', 'a', 'span', 'div'])
        ):
            t = (h.get_text(' ', strip=True) or '').strip()
            if not t or t.lower() != 'designer':
                continue
            if h.find_parent(id=collapse_dim_re) or h.find_parent(id=collapse_med_re):
                continue
            cls = ' '.join(h.get('class') or []).lower()
            if h.name in {'h3', 'h4', 'h5'} and 'titulo-small' in cls:
                rank = 0
            elif h.name in {'h3', 'h4', 'h5'}:
                rank = 1
            elif h.name == 'div':
                rank = 3
            else:
                rank = 4
            if best is None or (rank, i) < (best[0], best[1]):
                best = (rank, i, h)
        return best[2] if best else None

    def _extract_designer_block(self, soup, base_url: str) -> Dict[str, str]:
        """Extract designer name, bio text, and an image URL (if present)."""
        out = {'name': '', 'bio': '', 'image_url': ''}

        designer_heading = self._pick_designer_section_heading(soup)
        if designer_heading is None:
            return out

        container = designer_heading.parent or soup

        # Name: first reasonable heading after "Designer"
        name = ''
        for h in container.find_all(['h2', 'h3', 'h4', 'h5']):
            t = h.get_text(' ', strip=True)
            if not t:
                continue
            if t.strip().lower() in {'designer', 'gallery'}:
                continue
            name = t.strip()
            break
        out['name'] = name

        # Bio: leaf <p> only (nested <p><p> on fichas duplicates the same bio)
        texts: List[str] = []
        for p in container.find_all('p'):
            if p.find('p') is not None:
                continue
            t = p.get_text(' ', strip=True)
            if not t:
                continue
            if len(t) < 80:
                continue
            if re.search(r'(?i)styles\b|services\b|inspiration\b|legal notice|privacy policy|cookies policy', t):
                continue
            texts.append(t)
            if len(texts) >= 3:
                break
        out['bio'] = _dedupe_repeated_designer_bio(' '.join(texts).strip())

        # If we couldn't extract anything from the immediate parent, scan forward in DOM.
        scan_root = designer_heading
        if not (out['name'] or out['bio']):
            steps = 0
            name2 = ''
            texts2: List[str] = []
            for el in scan_root.next_elements:
                steps += 1
                if steps > 400:
                    break
                if getattr(el, 'name', None) in {'h2', 'h3', 'h4', 'h5'} and not name2:
                    t = el.get_text(' ', strip=True)
                    if t and t.strip().lower() not in {'designer', 'gallery', 'downloads', 'dimensions'}:
                        name2 = t.strip()
                        continue
                if getattr(el, 'name', None) == 'p' and el.find('p') is None:
                    t = el.get_text(' ', strip=True)
                    if t and len(t) >= 60 and not re.search(
                        r'(?i)styles\b|services\b|inspiration\b|legal notice|privacy policy|cookies policy', t
                    ):
                        texts2.append(t)
                        if len(texts2) >= 3:
                            break
            if name2:
                out['name'] = out['name'] or name2
            if texts2:
                out['bio'] = out['bio'] or _dedupe_repeated_designer_bio(' '.join(texts2).strip())

        # Image: sometimes the designer image is not inside the direct parent; scan forward.
        # Also handle CSS background-image.
        def _img_url_from_node(node) -> str:
            if node is None or not isinstance(node, Tag):
                return ''
            if hasattr(node, 'find'):
                img = node.find('img')
            else:
                img = None
            if img:
                src = (img.get('src') or '').strip()
                if not src:
                    src = (img.get('data-src') or '').strip()
                if src:
                    return urljoin(base_url, src)

            style = ''
            if hasattr(node, 'get'):
                style = (node.get('style') or '').strip()
            if style:
                m = re.search(r'background-image\s*:\s*url\(([^)]+)\)', style, flags=re.I)
                if m:
                    raw = (m.group(1) or '').strip().strip('"\'')
                    if raw:
                        return urljoin(base_url, raw)
            return ''

        image_url = _img_url_from_node(container)
        if not image_url:
            steps = 0
            cur = designer_heading
            while cur is not None and steps < 30 and not image_url:
                cur = cur.next_sibling
                steps += 1
                if not getattr(cur, 'name', None):
                    continue
                if cur.name in {'h1', 'h2', 'h3', 'h4'}:
                    t = cur.get_text(' ', strip=True).strip().lower()
                    if t in {'styles', 'services'}:
                        break
                image_url = _img_url_from_node(cur)

        if not image_url:
            steps = 0
            for el in designer_heading.next_elements:
                steps += 1
                if steps > 400:
                    break
                image_url = _img_url_from_node(el)
                if image_url:
                    break

        out['image_url'] = image_url

        return out

    @staticmethod
    def _principal_image_stem(product_code: str) -> str:
        """Map catalogue code to IMG_PRINCIPAL filename stem (e.g. E410500 -> E4105)."""
        c = (product_code or '').strip().upper()
        if not c or not re.match(r'^[A-Z]\d+$', c):
            return ''
        letter, digits = c[0], c[1:]
        if len(digits) >= 4:
            return letter + digits[:4]
        return c

    def _product_gallery_family_keys(self, hero_url: str, product_code: Optional[str]) -> List[str]:
        """Substrings that must appear in real gallery URLs for this SKU (excludes Versions/Modules carousels)."""
        keys: List[str] = []
        stem = self._principal_image_stem(product_code or '')
        if stem:
            keys.append(stem.lower())
        path = urlparse(hero_url or '').path
        base = os.path.splitext(os.path.basename(path))[0]
        base_core = re.sub(r'(?i)-comp-\d+$', '', base)
        if base_core:
            bk = base_core.strip().lower()
            if bk not in keys:
                keys.append(bk)
        pc = (product_code or '').strip()
        if pc:
            pkl = pc.lower()
            if pkl not in keys:
                keys.append(pkl)
        # De-dupe preserving order
        out: List[str] = []
        for k in keys:
            if k and k not in out:
                out.append(k)
        return out

    @staticmethod
    def _url_matches_image_family(url: str, family_keys: List[str]) -> bool:
        if not url or not family_keys:
            return True
        u = url.lower()
        return any(k in u for k in family_keys if k)

    def _reorder_images_principal_first(self, urls, product_code):
        """Put this product's IMG_PRINCIPAL hero first so downloads/001 matches the storefront."""
        if not urls:
            return urls
        stem = self._principal_image_stem(product_code or '')
        if not stem:
            return urls
        key = f'/IMG_PRINCIPAL/{stem}.'.lower()
        preferred = [u for u in urls if key in (u or '').lower()]
        if not preferred:
            return urls
        seen = set()
        out = []
        for u in preferred + [x for x in urls if x not in preferred]:
            if not u or u in seen:
                continue
            seen.add(u)
            out.append(u)
        return out

    @staticmethod
    def _img_url_from_xpath_element(el) -> str:
        if el is None:
            return ''
        for attr in ('data-src', 'data-lazy-src', 'src'):
            v = el.get(attr)
            if v and isinstance(v, str) and v.strip() and not v.strip().lower().startswith('data:'):
                return v.strip()
        return ''

    def _main_product_image_url_xpath_manual(self, soup) -> str:
        """Same layout as MAIN_PRODUCT_IMG_XPATH when lxml/str(soup) fails."""

        def child_divs(tag):
            return [c for c in tag.children if getattr(c, 'name', None) == 'div']

        try:
            body = soup.find('body')
            if not body:
                return ''
            main = body.find('main')
            if not main:
                return ''
            divs = child_divs(main)
            if len(divs) < 1:
                return ''
            n = divs[0]
            divs = child_divs(n)
            if len(divs) < 1:
                return ''
            n = divs[0]
            divs = child_divs(n)
            if len(divs) < 2:
                return ''
            n = divs[1]
            divs = child_divs(n)
            if len(divs) < 1:
                return ''
            n = divs[0]
            divs = child_divs(n)
            if len(divs) < 1:
                return ''
            n = divs[0]
            divs = child_divs(n)
            if len(divs) < 1:
                return ''
            n = divs[0]
            img = n.find('img', recursive=False) or n.find('img')
            if not img:
                return ''
            return (img.get('data-src') or img.get('data-lazy-src') or img.get('src') or '').strip()
        except Exception:
            return ''

    def _main_product_image_url_from_xpath(self, soup) -> str:
        """Primary hero for the product page; matches storefront main image node."""
        if not soup:
            return ''
        try:
            from lxml import html as lxml_html
            doc = lxml_html.fromstring(str(soup))
            nodes = doc.xpath(MAIN_PRODUCT_IMG_XPATH)
            if nodes:
                raw = self._img_url_from_xpath_element(nodes[0])
                if raw:
                    return raw
        except Exception:
            pass
        raw = self._main_product_image_url_xpath_manual(soup)
        if raw:
            return raw
        hero = soup.select_one('.imagen-ficha img')
        if hero:
            return (hero.get('data-src') or hero.get('data-lazy-src') or hero.get('src') or '').strip()
        return ''

    def _finalize_image_urls_order(self, urls, soup, product_code):
        """XPath hero first (upload order / 001.jpg); else IMG_PRINCIPAL stem boost."""
        hero_n = self._normalize_image_url(self._main_product_image_url_from_xpath(soup))
        seen = set()
        out: List[str] = []
        if hero_n:
            out.append(hero_n)
            seen.add(hero_n)
        for u in urls or []:
            if not u or u in seen:
                continue
            seen.add(u)
            out.append(u)
        if not hero_n:
            return self._reorder_images_principal_first(out, product_code)
        return out

    def _should_skip_image_url(self, nu: str) -> bool:
        if not nu:
            return True
        low = nu.lower()
        if any(skip in low for skip in ['facebook.com/tr', 'googletagmanager', 'google-analytics', 'tawk.to']):
            return True
        if any(skip in low for skip in ['/imagenes/template/', '/imagenes/disenadores/']):
            return True
        if any(skip in low for skip in ['placeholder', 'icon', 'logo']):
            return True
        return False

    def _iter_raw_urls_from_img_tag(self, img) -> List[str]:
        out: List[str] = []
        for attr in ('data-src', 'data-lazy-src', 'src'):
            v = img.get(attr)
            if v and isinstance(v, str) and v.strip() and not v.strip().lower().startswith('data:'):
                out.append(v.strip())
        for attr in ('data-srcset', 'srcset'):
            s = img.get(attr)
            if s and isinstance(s, str):
                parts = [p.strip() for p in s.split(',') if p.strip()]
                if parts:
                    out.append(parts[-1].split(' ')[0].strip())
        return out

    def _gallery_img_tags_structural_manual(self, soup) -> List:
        # /html/body/main/div[2]/div[2]/div/div/div/div/div[2]
        try:
            body = soup.find('body')
            main = body.find('main') if body else None
            if not main:
                return []
            divs = self._child_div_tags(main)
            if len(divs) < 2:
                return []
            n = divs[1]
            divs = self._child_div_tags(n)
            if len(divs) < 2:
                return []
            n = divs[1]
            cur = n
            for _ in range(4):
                ch = self._child_div_tags(cur)
                if not ch:
                    return []
                cur = ch[0]
            ch = self._child_div_tags(cur)
            if len(ch) < 2:
                return []
            target = ch[1]
            return target.find_all('img')
        except Exception:
            return []

    def _product_gallery_img_tags_ordered(self, soup) -> List:
        """Product gallery swiper (id swiper-wrapper-* or class swiper-wrapper) + structural fallback."""
        if not soup:
            return []
        imgs = soup.select(PRODUCT_GALLERY_SWIPER_WRAPPER_IMG_CSS)
        uniq = []
        seen = set()
        for im in imgs:
            iid = id(im)
            if iid in seen:
                continue
            seen.add(iid)
            uniq.append(im)
        if uniq:
            return uniq
        struct = self._gallery_img_tags_structural_manual(soup)
        if struct:
            return struct
        for sec in soup.find_all('section'):
            cls = ' '.join(sec.get('class') or []) if sec.get('class') else ''
            if 'gallery' in cls.lower():
                imgs2 = sec.find_all('img')
                if imgs2:
                    return imgs2
        return []

    def _extract_supplementary_image_urls(self, soup, exclude: Optional[set] = None) -> List[str]:
        """JSON-LD, og, imagen-ficha, legacy main scan — only when gallery is thin."""
        exclude = exclude or set()
        urls: List[str] = []

        def has_class_kw(tag, kw_list):
            if not tag or not hasattr(tag, 'get'):
                return False
            cls = tag.get('class') or []
            if isinstance(cls, str):
                cls = [cls]
            joined = ' '.join([str(x) for x in cls]).lower()
            return any(kw in joined for kw in kw_list)

        def in_unwanted_context(img_tag):
            cur = img_tag
            for _ in range(8):
                if not cur or not hasattr(cur, 'parent'):
                    break
                try:
                    cid = (cur.get('id') or '') if hasattr(cur, 'get') else ''
                except Exception:
                    cid = ''
                cid = str(cid).lower()
                if any(kw in cid for kw in ['version', 'module', 'collection', 'discover', 'related', 'recommend', 'upsell', 'cross-sell']):
                    return True
                if has_class_kw(cur, ['related', 'upsell', 'cross-sell', 'recommend', 'suggest', 'products', 'product-grid', 'product-list']):
                    return True
                if has_class_kw(cur, ['version', 'versions', 'module', 'modules', 'collection', 'collections', 'discover']):
                    return True
                if cur.name in {'header', 'footer', 'nav'}:
                    return True
                cur = cur.parent
            return False

        def add(u):
            nu = self._normalize_image_url(u)
            if not nu or nu in exclude or self._should_skip_image_url(nu):
                return
            if nu not in urls:
                urls.append(nu)

        for script in soup.find_all('script', attrs={'type': 'application/ld+json'}):
            raw = script.string
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except Exception:
                continue
            stack = [data]
            while stack:
                cur = stack.pop()
                if isinstance(cur, dict):
                    if 'image' in cur:
                        img = cur.get('image')
                        if isinstance(img, str):
                            add(img)
                        elif isinstance(img, list):
                            for x in img:
                                if isinstance(x, str):
                                    add(x)
                    stack.extend(cur.values())
                elif isinstance(cur, list):
                    stack.extend(cur)

        og = soup.select_one('meta[property="og:image"], meta[name="og:image"]')
        if og:
            add(og.get('content'))

        for img in soup.select('.imagen-ficha img'):
            if in_unwanted_context(img):
                continue
            add(img.get('data-src') or img.get('src'))

        gallery_containers = soup.select(
            '[class*="product"][class*="gallery"], [class*="gallery"], [class*="swiper"], [class*="slider"], '
            '[class*="carousel"], [id*="gallery"], [id*="swiper"], [id*="slider"]'
        ) or []
        seen_c = set()
        for c in gallery_containers:
            if id(c) in seen_c:
                continue
            seen_c.add(id(c))
            for img in c.find_all('img'):
                if in_unwanted_context(img):
                    continue
                add(img.get('data-src') or img.get('src'))

        main_root = soup.find('main')
        for img in (main_root.find_all('img') if main_root else soup.find_all('img')):
            if in_unwanted_context(img):
                continue
            add(img.get('data-src') or img.get('src'))

        return urls

    def _extract_image_urls(self, soup, product_code=None):
        hero = self._normalize_image_url(self._main_product_image_url_from_xpath(soup))

        gallery_urls: List[str] = []
        seen_g: set = set()
        for img in self._product_gallery_img_tags_ordered(soup):
            for raw in self._iter_raw_urls_from_img_tag(img):
                nu = self._normalize_image_url(raw)
                if not nu or self._should_skip_image_url(nu):
                    continue
                if nu in seen_g:
                    continue
                seen_g.add(nu)
                gallery_urls.append(nu)

        if hero:
            gallery_urls = [u for u in gallery_urls if u != hero]

        family_keys = self._product_gallery_family_keys(hero, product_code)
        if family_keys:
            gallery_urls = [u for u in gallery_urls if self._url_matches_image_family(u, family_keys)]

        out: List[str] = []
        if hero and not self._should_skip_image_url(hero):
            out.append(hero)
        out.extend(gallery_urls)

        # Hero first, then gallery only — no JSON-LD / main-scan padding when gallery is empty.
        return self._finalize_image_urls_order(out, soup, product_code)

    @staticmethod
    def _normalize_ws(text: str) -> str:
        return re.sub(r'\s+', ' ', (text or '').strip()).strip()

    def _is_generic_site_meta_description(self, text: str) -> bool:
        """Site-wide SEO meta; not product-specific (no real 'short description' on ficha pages)."""
        t = (text or '').strip().lower()
        if not t:
            return False
        markers = (
            'design and manufacture of luxury furniture',
            'personalised pieces made in spain',
            'personalized pieces made in spain',
            'elevate your unique spaces',
        )
        return any(m in t for m in markers)

    def _split_ficha_story_blob_into_paragraphs(self, text: str) -> List[str]:
        """Turn one long marketing <p> into two paragraphs when the site merges copy."""
        t = (text or '').strip()
        if not t:
            return []
        chunks = _FICHA_STORY_PARAGRAPH_BREAK_RE.split(t, maxsplit=1)
        if len(chunks) == 2:
            first = chunks[0].strip()
            second = chunks[1].strip()
            # First block is always substantial; second is usually another full paragraph (allow slightly shorter).
            if len(first) >= 60 and len(second) >= 40:
                return [first, second]
        return [t]

    def _extract_ficha_product_story_paragraphs(self, soup) -> List[str]:
        """Lead marketing copy after the product title on Colección Alexandra fichas."""
        h2 = soup.select_one('h2.nombre-producto-ficha')
        if not h2:
            return []
        # (text, allow_regex_split): real inner <p> blocks must not be re-split (e.g. Benet’s second block
        # also contains “It can be customized…”, which the merge-split regex would treat as a third paragraph).
        parts: List[Tuple[str, bool]] = []
        seen_keys: set = set()
        cur = h2
        steps = 0
        while cur is not None and steps < 260:
            cur = cur.find_next(['h2', 'p'])
            if cur is None:
                break
            steps += 1
            if cur.name == 'h2':
                cls = ' '.join(cur.get('class') or []).lower() if cur.get('class') else ''
                if 'accordion-header' in cls:
                    break
                continue
            # CA fichas often wrap the story in <p><p>…</p><p>…</p></p>; use inner paragraphs
            # so we keep real breaks (Benet, etc.) instead of one merged blob.
            if cur.name == 'p':
                nested_ps = cur.find_all('p', recursive=False)
                if len(nested_ps) >= 2:
                    for cp in nested_ps:
                        t = self._normalize_ws(cp.get_text(' ', strip=True))
                        if len(t) < 50:
                            continue
                        tl = t.lower()
                        if tl in {'downloads', 'product code', 'customize'}:
                            continue
                        if tl == 'downloads' or (tl.startswith('download') and len(t) < 24):
                            break
                        if re.search(r'^\s*ref:\s*', tl) and len(t) < 100:
                            continue
                        if any(x in tl for x in ('cookie', 'legal notice', 'privacy policy', 'subscribe', 'newsletter')):
                            continue
                        key = t[:100].lower()
                        if key in seen_keys:
                            continue
                        if parts and (t in parts[-1][0] or parts[-1][0] in t):
                            if len(t) > len(parts[-1][0]):
                                parts[-1] = (t, parts[-1][1])
                            continue
                        seen_keys.add(key)
                        parts.append((t, False))
                    continue

            t = self._normalize_ws(cur.get_text(' ', strip=True))
            if len(t) < 50:
                continue
            tl = t.lower()
            if tl in {'downloads', 'product code', 'customize'}:
                continue
            if tl == 'downloads' or (tl.startswith('download') and len(t) < 24):
                break
            if re.search(r'^\s*ref:\s*', tl) and len(t) < 100:
                continue
            if any(x in tl for x in ('cookie', 'legal notice', 'privacy policy', 'subscribe', 'newsletter')):
                continue
            key = t[:100].lower()
            if key in seen_keys:
                continue
            # Skip near-duplicate layout copy (same opening sentence)
            if parts and (t in parts[-1][0] or parts[-1][0] in t):
                if len(t) > len(parts[-1][0]):
                    parts[-1] = (t, parts[-1][1])
                continue
            seen_keys.add(key)
            parts.append((t, True))

        # Unsplit blobs: fichas often use one <p> for the full two-paragraph story.
        expanded: List[str] = []
        for blob, allow_split in parts:
            blob = blob.strip()
            if not blob:
                continue
            if allow_split:
                expanded.extend(self._split_ficha_story_blob_into_paragraphs(blob))
            else:
                expanded.append(blob)
        # De-dupe consecutive identical blocks (after split)
        deduped: List[str] = []
        for para in expanded:
            para = para.strip()
            if not para:
                continue
            if deduped and para == deduped[-1]:
                continue
            deduped.append(para)
        return deduped

    def _ficha_product_story_text(self, soup) -> str:
        """Full marketing copy as on the ficha: paragraphs separated by blank lines."""
        parts = self._extract_ficha_product_story_paragraphs(soup)
        return '\n\n'.join(parts) if parts else ''

    def _extract_short_description(self, soup):
        sd = ''

        elem = soup.select_one('div.woocommerce-product-details__short-description')
        if elem:
            sd = self._normalize_ws(elem.get_text(' ', strip=True))

        if not sd:
            story_txt = self._ficha_product_story_text(soup)
            if story_txt:
                sd = story_txt

        if not sd:
            meta = soup.select_one('meta[name="description"]')
            if meta and meta.get('content'):
                raw = (meta.get('content') or '').strip()
                if raw and not self._is_generic_site_meta_description(raw):
                    sd = self._normalize_ws(raw)

        if not sd:
            candidates = soup.select('[class*="short"][class*="desc"], [class*="product"][class*="summary"], [class*="product"][class*="info"], [class*="description"]')
            for c in candidates or []:
                p = c.find('p')
                if not p:
                    continue
                t = self._normalize_ws(p.get_text(' ', strip=True))
                if t and len(t) > 20:
                    sd = t
                    break

        return sd

    def _normalize_image_url(self, src, base='https://www.coleccionalexandra.com'):
        if not src or not isinstance(src, str):
            return ''
        s = src.strip()
        if not s:
            return ''
        if s.startswith('data:'):
            return ''
        if s.startswith('//'):
            return 'https:' + s
        return urljoin(base, s)

    def _safe_filename(self, value, fallback='file'):
        v = (value or '').strip()
        v = re.sub(r'\s+', '_', v)
        v = re.sub(r'[^A-Za-z0-9_\-\.]', '_', v)
        v = v.strip('._')
        return v or fallback

    def _download_file(self, url, dest_path, timeout=30):
        if not url:
            return False
        if os.path.exists(dest_path) and os.path.getsize(dest_path) > 0:
            return True
        try:
            res = self.session.get(url, stream=True, timeout=timeout)
            res.raise_for_status()
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            with open(dest_path, 'wb') as f:
                for chunk in res.iter_content(chunk_size=1024 * 128):
                    if chunk:
                        f.write(chunk)
            return True
        except Exception:
            return False

    def _guess_ext_from_response(self, res) -> str:
        try:
            ct = (res.headers.get('Content-Type') or '').split(';')[0].strip().lower()
        except Exception:
            ct = ''
        mapping = {
            'application/pdf': '.pdf',
            'application/zip': '.zip',
            'application/x-zip-compressed': '.zip',
            'application/octet-stream': '',
            'image/jpeg': '.jpg',
            'image/png': '.png',
        }
        return mapping.get(ct, '')

    def _filename_from_content_disposition(self, res) -> str:
        try:
            cd = res.headers.get('Content-Disposition') or ''
        except Exception:
            cd = ''
        if not cd:
            return ''
        m = re.search(r'filename\*=UTF-8\x27\x27([^;]+)', cd, flags=re.I)
        if not m:
            m = re.search(r'filename="?([^";]+)"?', cd, flags=re.I)
        if not m:
            return ''
        fn = (m.group(1) or '').strip()
        try:
            from urllib.parse import unquote
            fn = unquote(fn)
        except Exception:
            pass
        return fn

    def _resolve_download_urls(self, url: str, base_url: str, max_depth: int = 2, _visited: set = None) -> List[str]:
        """Resolve a download URL that may point to an intermediate page into actual file URLs."""
        if not url:
            return []
        u = url.strip()
        if not u:
            return []

        if _visited is None:
            _visited = set()
        if u in _visited:
            return []
        _visited.add(u)

        file_exts = ['.pdf', '.zip', '.rar', '.dwg', '.dxf', '.3ds', '.obj', '.fbx', '.max', '.skp', '.rvt', '.ifc', '.stp', '.step']

        pu = urlparse(u)
        path = (pu.path or '').lower()
        # AJAX endpoint used by the site when clicking a product download button
        if re.search(r'(?i)^/descargas/\d+\b', path):
            try:
                resj = self.session.get(
                    u,
                    headers={'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json,*/*'},
                    timeout=30
                )
                resj.raise_for_status()
                data = resj.json()
                if isinstance(data, dict):
                    real = (data.get('url') or '').strip()
                    if real:
                        return [real]
            except Exception:
                pass

        if any(path.endswith(ext) for ext in file_exts):
            return [u]

        try:
            res = self.session.get(u, timeout=30)
            res.raise_for_status()
        except Exception:
            return [u]

        # Some endpoints respond with JSON containing the real URL.
        try:
            ct = (res.headers.get('Content-Type') or '').lower()
        except Exception:
            ct = ''
        if 'application/json' in ct:
            try:
                data = res.json()
                if isinstance(data, dict):
                    real = (data.get('url') or '').strip()
                    if real:
                        return [real]
            except Exception:
                pass

        # If the response is already a file, keep URL as-is
        ext = self._guess_ext_from_response(res)
        if ext or (res.headers.get('Content-Disposition') or ''):
            return [u]

        # Otherwise, parse HTML for real file links
        try:
            html = res.text or ''
            soup = BeautifulSoup(html, 'html.parser')
        except Exception:
            return [u]

        found_files: List[str] = []
        next_pages: List[str] = []

        def _maybe_add_file(fu: str):
            fpath = (urlparse(fu).path or '').lower()
            if any(fpath.endswith(ext) for ext in file_exts):
                if fu not in found_files:
                    found_files.append(fu)

        def _maybe_add_next(fu: str):
            if '/professional-area/download/' in fu.lower() and fu not in next_pages and fu not in _visited:
                next_pages.append(fu)

        for a in soup.find_all('a', href=True):
            href = (a.get('href') or '').strip()
            if not href:
                continue
            fu = urljoin(base_url or u, href)
            _maybe_add_file(fu)
            _maybe_add_next(fu)

        # Also look for raw file URLs inside inline scripts
        text_blobs = [html]
        for sc in soup.find_all('script'):
            t = sc.get_text() if sc else ''
            if t:
                text_blobs.append(t)
        blob = '\n'.join(text_blobs)
        for m in re.findall(r'https?://[^\s\"\']+\.(?:pdf|zip|rar|dwg|dxf|3ds|obj|fbx|max|skp|rvt|ifc|stp|step)', blob, flags=re.I):
            _maybe_add_file(m)
        for m in re.findall(r'/professional-area/download/[^\s\"\']+', blob, flags=re.I):
            fu = urljoin(base_url or u, m)
            _maybe_add_next(fu)
        for m in re.findall(r'/descargas/\d+\b', blob, flags=re.I):
            fu = urljoin(base_url or u, m)
            _maybe_add_next(fu)

        if found_files:
            return found_files

        # Recursively traverse intermediate download pages like /download/2D3D -> /download/3D
        if max_depth > 0 and next_pages:
            out: List[str] = []
            for np in next_pages:
                for x in self._resolve_download_urls(np, base_url=base_url or u, max_depth=max_depth - 1, _visited=_visited):
                    if x not in out:
                        out.append(x)
            if out:
                return out

        return [u]

    def download_images(self, output_dir='downloaded_images'):
        if not self.products:
            print('⚠️ No products loaded. Run scraping first.')
            return

        base_dir = os.path.abspath(output_dir)
        print(f"📥 Downloading images to: {base_dir}")

        for product in self.products:
            code = (product.get('product_code') or '').strip()
            title = (product.get('title') or '').strip()
            folder_name = self._safe_filename(code or title or 'product')
            product_dir = os.path.join(base_dir, folder_name)

            main_dir = os.path.join(product_dir, 'product_images')
            for idx, img_url in enumerate(product.get('images') or [], start=1):
                url = self._normalize_image_url(img_url)
                if not url:
                    continue
                ext = os.path.splitext(urlparse(url).path)[1] or '.jpg'
                dest = os.path.join(main_dir, f"{idx:03d}{ext}")
                self._download_file(url, dest)

            custom = product.get('customizations') or {}
            option_images = custom.get('option_images') if isinstance(custom, dict) else None
            if isinstance(option_images, dict):
                for group, opts in option_images.items():
                    if not opts:
                        continue
                    group_dir = os.path.join(product_dir, 'options', self._safe_filename(group, group))
                    for opt in opts:
                        if not isinstance(opt, dict):
                            continue
                        img = self._normalize_image_url(opt.get('image'))
                        if not img:
                            continue
                        name = opt.get('code') or opt.get('name') or 'option'
                        ext = os.path.splitext(urlparse(img).path)[1] or '.jpg'
                        dest = os.path.join(group_dir, f"{self._safe_filename(str(name))}{ext}")
                        self._download_file(img, dest)

    def download_product_images(self, product, output_dir='downloaded_images', *, download_product_files: bool = False):
        if not isinstance(product, dict):
            return

        base_dir = os.path.abspath(output_dir)
        code = (product.get('product_code') or '').strip()
        title = (product.get('title') or '').strip()
        folder_name = self._safe_filename(code or title or 'product')
        product_dir = os.path.join(base_dir, folder_name)

        main_dir = os.path.join(product_dir, 'product_images')
        for idx, img_url in enumerate(product.get('images') or [], start=1):
            url = self._normalize_image_url(img_url)
            if not url:
                continue
            ext = os.path.splitext(urlparse(url).path)[1] or '.jpg'
            dest = os.path.join(main_dir, f"{idx:03d}{ext}")
            self._download_file(url, dest)

        custom = product.get('customizations') or {}
        option_images = custom.get('option_images') if isinstance(custom, dict) else None
        if isinstance(option_images, dict):
            for group, opts in option_images.items():
                if not opts:
                    continue
                group_dir = os.path.join(product_dir, 'options', self._safe_filename(group, group))
                for opt in opts:
                    if not isinstance(opt, dict):
                        continue
                    img = self._normalize_image_url(opt.get('image'))
                    if not img:
                        continue
                    name = opt.get('code') or opt.get('name') or 'option'
                    ext = os.path.splitext(urlparse(img).path)[1] or '.jpg'
                    dest = os.path.join(group_dir, f"{self._safe_filename(str(name))}{ext}")
                    self._download_file(img, dest)

        # Designer image
        designer_img = (product.get('designer_image_url') or '').strip()
        if designer_img:
            url = self._normalize_image_url(designer_img)
            if url:
                ext = os.path.splitext(urlparse(url).path)[1] or '.jpg'
                dest = os.path.join(product_dir, 'designer', f"designer{ext}")
                self._download_file(url, dest)

        # Dimensions images
        dim_imgs = product.get('dimensions_images') or []
        if isinstance(dim_imgs, list) and dim_imgs:
            for idx, u in enumerate(dim_imgs, start=1):
                url = self._normalize_image_url(str(u))
                if not url:
                    continue
                ext = os.path.splitext(urlparse(url).path)[1] or '.jpg'
                dest = os.path.join(product_dir, 'dimensions', f"{idx:03d}{ext}")
                self._download_file(url, dest)

        if not download_product_files:
            return

        downloads = product.get('downloads') or []
        if isinstance(downloads, list) and downloads:
            global_downloads_dir = os.path.join(base_dir, 'downloads')
            for idx, d in enumerate(downloads, start=1):
                if isinstance(d, dict):
                    url = (d.get('url') or '').strip()
                    label = (d.get('label') or '').strip()
                else:
                    url = str(d).strip()
                    label = ''
                if not url:
                    continue
                if self._is_three_d_download(url, label):
                    continue
                url = self._normalize_image_url(url) or url

                resolved = self._resolve_download_urls(url, base_url=(product.get('url') or url))
                for j, ru in enumerate(resolved, start=1):
                    ru = (ru or '').strip()
                    if not ru:
                        continue

                    # Fast path: if URL already points to a file with a known extension and we've already
                    # stored it, do not re-request it.
                    ru_path = (urlparse(ru).path or '').strip()
                    ru_base = os.path.basename(ru_path)
                    ru_ext = os.path.splitext(ru_base)[1].lower()

                    base_name = self._safe_filename(label) if label else f"file_{idx:02d}"
                    if len(resolved) > 1:
                        base_name = f"{base_name}_{j:02d}"

                    if ru_ext in {'.zip', '.pdf'} and ru_base:
                        # Prefer URL basename for stable filename (avoids header probes)
                        dest_fast = os.path.join(global_downloads_dir, self._safe_filename(os.path.splitext(ru_base)[0]) + ru_ext)
                        if os.path.exists(dest_fast) and os.path.getsize(dest_fast) > 0:
                            continue

                    # Try to get an accurate filename
                    filename = ''
                    try:
                        r0 = self.session.get(ru, stream=True, timeout=30)
                        r0.raise_for_status()
                        # Don't save intermediate HTML pages as files
                        ct0 = (r0.headers.get('Content-Type') or '').lower()
                        if 'text/html' in ct0 and not (r0.headers.get('Content-Disposition') or ''):
                            continue
                        filename = self._filename_from_content_disposition(r0)
                        if not filename:
                            filename = os.path.basename(urlparse(ru).path)
                        ext2 = os.path.splitext(filename)[1]
                        if not ext2:
                            ext2 = self._guess_ext_from_response(r0)
                            if ext2:
                                filename = filename + ext2

                        # ZIPs are often shared across all versions/modules in the collection.
                        # Cache by final URL so we download once and then copy into each product folder.
                        is_zip = (ext2 or '').lower() == '.zip' or 'application/zip' in ct0 or 'x-zip-compressed' in ct0

                        base = self._safe_filename(label) if label else f"file_{idx:02d}"
                        if len(resolved) > 1:
                            base = f"{base}_{j:02d}"
                        # If resolved filename looks better, use it.
                        if filename and filename.lower() not in {'download', 'file'}:
                            base = self._safe_filename(os.path.splitext(filename)[0])
                            if len(resolved) > 1:
                                base = f"{base}_{j:02d}"
                            if ext2:
                                base = base + ext2
                        else:
                            if ext2:
                                base = base + ext2

                        dest = os.path.join(global_downloads_dir, base)
                        if os.path.exists(dest) and os.path.getsize(dest) > 0:
                            continue

                        os.makedirs(os.path.dirname(dest), exist_ok=True)
                        with open(dest, 'wb') as f:
                            for chunk in r0.iter_content(chunk_size=1024 * 128):
                                if chunk:
                                    f.write(chunk)
                    except Exception:
                        # Fallback
                        path_ext = os.path.splitext(urlparse(ru).path)[1]
                        base = self._safe_filename(label) if label else f"file_{idx:02d}"
                        if len(resolved) > 1:
                            base = f"{base}_{j:02d}"
                        if path_ext and not base.lower().endswith(path_ext.lower()):
                            base = base + path_ext
                        dest = os.path.join(global_downloads_dir, base)
                        self._download_file(ru, dest)

    def _append_jsonl(self, product, filename):
        if not filename:
            return
        try:
            os.makedirs(os.path.dirname(os.path.abspath(filename)), exist_ok=True)
            with open(filename, 'a', encoding='utf-8') as f:
                f.write(json.dumps(product, ensure_ascii=False) + "\n")
        except Exception:
            return

    def _append_csv_row(self, product, filename):
        if not filename:
            return
        try:
            os.makedirs(os.path.dirname(os.path.abspath(filename)), exist_ok=True)
            file_exists = os.path.exists(filename) and os.path.getsize(filename) > 0
            with open(filename, 'a', newline='', encoding='utf-8') as f:
                writer = csv.writer(f)
                if not file_exists:
                    writer.writerow([
                        'Product #',
                        'Title',
                        'Product Code',
                        'Designer',
                        'Short Description',
                        'Description',
                        'Fabrics',
                        'Leathers',
                        'Colors',
                        'Wood Finishes',
                        'Metal Finishes',
                        'Other Finishes',
                        'Sizes',
                        'Dimensions',
                        'Number of Images',
                        'Image URLs',
                        'Customization Groups',
                        'Customization Structure JSON',
                        'Customization Images Groups',
                        'Other Options Groups',
                        'Other Options Count',
                        'Option Images Groups',
                        'Option Images Count',
                        'Related Products Count',
                        'URL'
                    ])

                custom = product.get('customizations') or {}
                fabrics = custom.get('fabrics') or []
                leathers = custom.get('leathers') or []
                colors = custom.get('colors') or []
                wood_finishes = custom.get('wood_finishes') or []
                metal_finishes = custom.get('metal_finishes') or []
                finishes = custom.get('finishes') or []
                sizes = custom.get('sizes') or []
                images = product.get('images') or []
                related = product.get('related_products') or []
                other_groups = []
                if isinstance(custom, dict):
                    for g in (custom.get('other_options') or []):
                        if isinstance(g, dict) and g.get('group'):
                            other_groups.append(str(g.get('group')).strip())
                other_groups = [g for i, g in enumerate(other_groups) if g and g not in other_groups[:i]]

                finish_group_names: List[str] = []
                if isinstance(custom, dict) and isinstance(custom.get('finish_groups'), dict):
                    finish_group_names = [str(k).strip() for k in custom.get('finish_groups').keys() if str(k).strip()]
                finish_group_names = [g for i, g in enumerate(finish_group_names) if g and g not in finish_group_names[:i]]

                customization_groups = [*finish_group_names, *other_groups]
                customization_groups = [g for i, g in enumerate(customization_groups) if g and g not in customization_groups[:i]]
                customization_groups_str = ', '.join(customization_groups)

                customize_structure = {}
                if isinstance(custom, dict):
                    fg = custom.get('finish_groups') if isinstance(custom.get('finish_groups'), dict) else {}
                    oo = custom.get('other_options') if isinstance(custom.get('other_options'), list) else []
                    tree = custom.get('customization_tree') if isinstance(custom.get('customization_tree'), dict) else {}
                    customize_structure = {
                        'finish_groups': fg,
                        'other_options': oo,
                        'customization_tree': tree,
                    }
                try:
                    customize_structure_json = json.dumps(customize_structure, ensure_ascii=False)
                except Exception:
                    customize_structure_json = ''

                img_groups = []
                if isinstance(custom, dict):
                    oi = custom.get('option_images')
                    if isinstance(oi, dict):
                        img_groups = [str(k).strip() for k, v in oi.items() if isinstance(v, list) and len(v) > 0]
                img_groups = [g for i, g in enumerate(img_groups) if g and g not in img_groups[:i]]

                downloads = product.get('downloads') or []
                downloads_str = ', '.join([
                    f"{d.get('label')}: {d.get('url')}" if isinstance(d, dict) else str(d)
                    for d in downloads
                    if d
                ])
                versions = product.get('versions') or []
                versions_str = ', '.join([
                    (v.get('url') if isinstance(v, dict) else str(v))
                    for v in versions
                    if v
                ])
                modules = product.get('modules') or []
                modules_str = ', '.join([
                    (m.get('url') if isinstance(m, dict) else str(m))
                    for m in modules
                    if m
                ])
                collection_items = product.get('collection_items') or []
                collection_str = ', '.join([
                    (c.get('url') if isinstance(c, dict) else str(c))
                    for c in collection_items
                    if c
                ])

                writer.writerow([
                    '',
                    product.get('title', ''),
                    product.get('product_code', ''),
                    product.get('designer', ''),
                    product.get('short_description', '') or '',
                    product.get('description', '') or '',
                    ', '.join([f"{f.get('name')} ({f.get('code')})" if isinstance(f, dict) and f.get('code') else (f.get('name') if isinstance(f, dict) else str(f))
                              for f in fabrics]),
                    ', '.join([f"{l.get('name')} ({l.get('code')})" if isinstance(l, dict) and l.get('code') else (l.get('name') if isinstance(l, dict) else str(l))
                              for l in leathers]),
                    ', '.join([c.get('name') if isinstance(c, dict) else str(c) for c in colors]),
                    ', '.join([str(x) for x in wood_finishes]),
                    ', '.join([str(x) for x in metal_finishes]),
                    ', '.join([str(x) for x in finishes]),
                    ', '.join([str(x) for x in sizes]),
                    product.get('dimensions', ''),
                    len(images),
                    ', '.join(images[:50]),
                    customization_groups_str,
                    customize_structure_json,
                    ', '.join(img_groups),
                    ', '.join(other_groups),
                    len(other_groups),
                    ', '.join(img_groups),
                    len(img_groups),
                    len(related),
                    product.get('url', '')
                ])
        except Exception:
            return

    def _extract_product_code(self, soup, url):
        code_candidates = []

        for script in soup.find_all('script', attrs={'type': 'application/ld+json'}):
            raw = script.string
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except Exception:
                continue

            stack = [data]
            while stack:
                cur = stack.pop()
                if isinstance(cur, dict):
                    for k in ['sku', 'mpn', 'productID', 'productId', 'id', 'identifier']:
                        v = cur.get(k)
                        if isinstance(v, str) and v.strip():
                            code_candidates.append(v.strip())
                    stack.extend(cur.values())
                elif isinstance(cur, list):
                    stack.extend(cur)

        page_text = soup.get_text("\n", strip=True)
        m = re.search(r'\bRef\s*[:#]?\s*([A-Za-z]\d{5,8})\b', page_text, flags=re.IGNORECASE)
        if m:
            code_candidates.append(m.group(1))

        m = re.search(r'\b([A-Za-z]\d{5,8})\b', page_text)
        if m:
            code_candidates.append(m.group(1))

        if url:
            try:
                path = urlparse(url).path.rstrip('/')
                slug = path.split('/')[-1]
                if '-' in slug:
                    tail = slug.split('-')[-1]
                    if re.fullmatch(r'[A-Za-z]\d{5,8}', tail):
                        code_candidates.append(tail)
            except Exception:
                pass

        for cand in code_candidates:
            cleaned = re.sub(r'[^A-Za-z0-9]', '', cand).upper()
            if re.fullmatch(r'[A-Z]\d{5,8}', cleaned):
                return cleaned
        return ''

    def _parse_customization_modal(self, modal_html):
        raw = modal_html or ''
        # The endpoint returns HTML that may be double-escaped (e.g. <\\/div>, \\n)
        # Normalize common escape sequences so BeautifulSoup sees real tags.
        if isinstance(raw, str):
            raw = raw.replace('\\r', '')
            raw = raw.replace('\\n', '\n')
            raw = raw.replace('<\\/', '</')
            raw = raw.replace('\\/','/')
        modal_soup = BeautifulSoup(raw, 'html.parser')
        result = {
            'fabrics': [],
            'leathers': [],
            'colors': [],
            'finishes': [],
            'wood_finishes': [],
            'metal_finishes': [],
            'sizes': [],
            'modules': [],
            'other_options': [],
            'finish_groups': {},
            'customization_tree': {},
            'option_images': {
                'fabrics': [],
                'leathers': [],
                'colors': [],
                'finishes': [],
                'wood_finishes': [],
                'metal_finishes': []
            }
        }

        def normalize_option_text(txt):
            t = re.sub(r'\s+', ' ', (txt or '')).strip()
            t = re.sub(r'\s*\(\s*\)\s*$', '', t).strip()
            return t

        def add_bucket(bucket, option):
            if not option:
                return
            if isinstance(option, dict):
                key = (option.get('code') or option.get('name') or '').strip()
                if not key:
                    return
                if not any((x.get('code') or x.get('name')) == key for x in bucket):
                    bucket.append(option)
                return
            if option not in bucket:
                bucket.append(option)

        def bucket_for_heading(heading):
            h = (heading or '').strip().lower()
            if 'fabric' in h:
                return 'fabrics'
            if 'leather' in h:
                return 'leathers'
            if 'eco-leather' in h or 'ecoleather' in h:
                return 'eco_leather'
            if 'colour' in h or 'color' in h:
                return 'colors'
            if 'wood' in h:
                return 'wood_finishes'
            if 'metal' in h or 'legs' in h:
                return 'metal_finishes'
            if 'finish' in h or 'finishes' in h:
                return 'finishes'
            return None

        def collect_options(container):
            options = []
            if not container:
                return options

            def extract_img_url(node):
                if not node:
                    return None
                img = node.find('img') if hasattr(node, 'find') else None
                if img:
                    return img.get('data-src') or img.get('src')
                style = node.get('style') if hasattr(node, 'get') else None
                if style and isinstance(style, str):
                    m = re.search(r'url\(([^\)]+)\)', style)
                    if m:
                        return m.group(1).strip("'\"")
                return None

            # Prefer explicit option labels when present
            for lbl in container.find_all('label'):
                opt_text = normalize_option_text(lbl.get_text(' ', strip=True))
                if not opt_text or len(opt_text) > 200:
                    continue
                m = re.search(r'\b([A-Z]\d{4,6})\b', opt_text)
                code = m.group(1) if m else None
                tile = lbl.find_parent(['li', 'div', 'article', 'section']) or lbl
                img_url = extract_img_url(tile)
                options.append({'name': opt_text, 'code': code, 'image': self._normalize_image_url(img_url) if img_url else None})

            # Many options are rendered as <p> tags (e.g. Q1700) inside the option tile.
            # Capture those too.
            for p in container.find_all('p'):
                txt = normalize_option_text(p.get_text(' ', strip=True))
                if not txt or len(txt) > 80:
                    continue
                if txt.upper() in ['C.O.M.', 'COM']:
                    continue
                m = re.search(r'\b([A-Z]\d{4,6})\b', txt)
                code = m.group(1) if m else None
                # Keep short finish names too (e.g. ANTIQUE NICKEL)
                if code or re.fullmatch(r'[A-Za-z][A-Za-z\s\-]{2,40}', txt):
                    tile = p.find_parent(['li', 'div', 'article', 'section']) or p
                    img_url = extract_img_url(tile)
                    options.append({'name': txt, 'code': code, 'image': self._normalize_image_url(img_url) if img_url else None})

            # Deduplicate by code/name
            dedup = {}
            for opt in options:
                key = (opt.get('code') or opt.get('name') or '').strip().upper()
                if not key:
                    continue
                if key not in dedup:
                    dedup[key] = opt
            options = list(dedup.values())
            return options

        # Sections (accordion or collapse buttons)
        section_buttons = modal_soup.select('button.accordion-button, .accordion-button, button[data-bs-toggle="collapse"], button[data-toggle="collapse"]')
        for btn in section_buttons:
            heading = normalize_option_text(btn.get_text(' ', strip=True))
            target = btn.get('data-bs-target') or btn.get('data-target')
            if not heading or not target or not target.startswith('#'):
                continue

            body = modal_soup.select_one(target)
            if not body:
                continue

            options = collect_options(body)

            bucket = bucket_for_heading(heading)
            if bucket in ['fabrics', 'leathers', 'colors', 'eco_leather']:
                for opt in options:
                    if bucket in ['fabrics', 'leathers', 'colors']:
                        add_bucket(result[bucket], {'name': opt.get('name'), 'code': opt.get('code')})
                    else:
                        result.setdefault(bucket, [])
                        add_bucket(result[bucket], {'name': opt.get('name'), 'code': opt.get('code')})

                    # Preserve hierarchy: Upholstered -> (Fabrics/Leathers/Eco-leather)
                    result['customization_tree'].setdefault('Upholstered', {})
                    result['customization_tree']['Upholstered'].setdefault(heading, [])
                    result['customization_tree']['Upholstered'][heading].append({'name': opt.get('name'), 'code': opt.get('code'), 'image': opt.get('image')})
                    if opt.get('image'):
                        result['option_images'].setdefault(bucket, [])
                        result['option_images'][bucket].append({'name': opt.get('name'), 'code': opt.get('code'), 'image': opt.get('image')})
                        result['option_images'].setdefault(heading, [])
                        result['option_images'][heading].append({'name': opt.get('name'), 'code': opt.get('code'), 'image': opt.get('image')})
            elif bucket in ['wood_finishes', 'metal_finishes', 'finishes']:
                result['finish_groups'].setdefault(heading, [])
                # Preserve hierarchy: Finishes (single main group) -> items directly.
                result['customization_tree'].setdefault('Finishes', {})
                result['customization_tree']['Finishes'].setdefault('_items', [])
                for opt in options:
                    name = opt.get('name')
                    if isinstance(name, str) and name.strip().upper() in ['C.O.M.', 'COM']:
                        result['other_options'].append({'group': heading, 'options': [opt]})
                        continue
                    add_bucket(result[bucket], name)
                    result['customization_tree']['Finishes']['_items'].append({'name': name, 'code': opt.get('code'), 'image': opt.get('image')})
                    if isinstance(name, str) and name.strip() and name not in result['finish_groups'][heading]:
                        result['finish_groups'][heading].append(name)
                    if opt.get('image'):
                        result['option_images'][bucket].append({'name': name, 'image': opt.get('image')})
                        result['option_images'].setdefault(heading, []).append({'name': name, 'image': opt.get('image')})
            else:
                if options:
                    result['other_options'].append({
                        'group': heading,
                        'options': options
                    })
                    for opt in options:
                        if opt.get('image'):
                            result['option_images'].setdefault(heading, []).append({'name': opt.get('name'), 'code': opt.get('code'), 'image': opt.get('image')})

        # If we didn't find collapsible sections, try to find headings like LEGS / UPHOLSTERED / FABRICS,
        # then grab labels inside the closest card/panel.
        if not any(result[k] for k in ['fabrics', 'leathers', 'colors', 'wood_finishes', 'metal_finishes', 'finishes']):
            heading_nodes = []
            for node in modal_soup.find_all(['button', 'div', 'span', 'h1', 'h2', 'h3', 'h4']):
                txt = normalize_option_text(node.get_text(' ', strip=True))
                if not txt or len(txt) > 40:
                    continue
                if any(k in txt.lower() for k in ['legs', 'upholstered', 'fabrics', 'leathers', 'finishes', 'wood', 'metal', 'colors', 'colours']):
                    heading_nodes.append((txt, node))

            for heading, node in heading_nodes:
                bucket = bucket_for_heading(heading)
                if not bucket:
                    continue
                container = node.find_parent(['div', 'section', 'article']) or node.parent
                options = collect_options(container)
                if not options:
                    continue
                if bucket in ['fabrics', 'leathers', 'colors']:
                    for opt in options:
                        add_bucket(result[bucket], {'name': opt.get('name'), 'code': opt.get('code')})
                        if opt.get('image'):
                            result['option_images'][bucket].append({'name': opt.get('name'), 'code': opt.get('code'), 'image': opt.get('image')})
                            result['option_images'].setdefault(heading, []).append({'name': opt.get('name'), 'code': opt.get('code'), 'image': opt.get('image')})
                else:
                    result['finish_groups'].setdefault(heading, [])
                    for opt in options:
                        add_bucket(result[bucket], opt.get('name'))
                        name = opt.get('name')
                        if isinstance(name, str) and name.strip() and name not in result['finish_groups'][heading]:
                            result['finish_groups'][heading].append(name)
                        if opt.get('image'):
                            result['option_images'][bucket].append({'name': opt.get('name'), 'image': opt.get('image')})
                            result['option_images'].setdefault(heading, []).append({'name': opt.get('name'), 'image': opt.get('image')})

        # Fallback: if no accordion buttons were found, still try to capture any label codes
        if not any(result[k] for k in ['fabrics', 'leathers', 'colors', 'wood_finishes', 'metal_finishes', 'finishes', 'other_options']):
            labels = [normalize_option_text(l.get_text(' ', strip=True)) for l in modal_soup.find_all('label')]
            labels = [l for l in labels if l]
            if labels:
                result['other_options'].append({'group': 'Options', 'options': [{'name': l, 'code': None} for l in labels]})

        return result

    def _merge_customizations(self, base, extra):
        if not isinstance(base, dict) or not isinstance(extra, dict):
            return base

        for k in ['fabrics', 'leathers', 'colors', 'finishes', 'wood_finishes', 'metal_finishes', 'sizes', 'modules']:
            if k not in extra:
                continue
            if k not in base:
                base[k] = []
            for v in (extra.get(k) or []):
                if v not in base[k]:
                    base[k].append(v)

        if 'other_options' in extra and isinstance(extra.get('other_options'), list):
            base.setdefault('other_options', [])
            existing = set()
            for g in base.get('other_options') or []:
                if isinstance(g, dict) and g.get('group'):
                    existing.add(str(g.get('group')).strip().lower())
            for g in extra.get('other_options') or []:
                if not isinstance(g, dict):
                    continue
                grp = str(g.get('group') or '').strip()
                if grp and grp.lower() in existing:
                    continue
                base['other_options'].append(g)

        if 'finish_groups' in extra and isinstance(extra.get('finish_groups'), dict):
            base.setdefault('finish_groups', {})
            for h, vals in extra.get('finish_groups').items():
                if h not in base['finish_groups']:
                    base['finish_groups'][h] = []
                if isinstance(vals, list):
                    for x in vals:
                        if x not in base['finish_groups'][h]:
                            base['finish_groups'][h].append(x)

        if 'option_images' in extra and isinstance(extra.get('option_images'), dict):
            base.setdefault('option_images', {})
            for grp, opts in extra.get('option_images').items():
                if not isinstance(opts, list):
                    continue
                base['option_images'].setdefault(grp, [])
                seen = set()
                for o in base['option_images'][grp]:
                    if isinstance(o, dict):
                        seen.add((str(o.get('code') or '').strip().lower(), str(o.get('name') or '').strip().lower(), str(o.get('image') or '').strip().lower()))
                for o in opts:
                    if not isinstance(o, dict):
                        continue
                    key = (str(o.get('code') or '').strip().lower(), str(o.get('name') or '').strip().lower(), str(o.get('image') or '').strip().lower())
                    if key in seen:
                        continue
                    seen.add(key)
                    base['option_images'][grp].append(o)

        return base

    def _discover_customization_endpoints(self, modal_html):
        if not modal_html or not isinstance(modal_html, str):
            return []

        raw = modal_html
        urls = []

        for m in re.finditer(r'(data-action|data-url)\s*=\s*"([^"]+)"', raw, flags=re.IGNORECASE):
            u = (m.group(2) or '').strip()
            if u:
                urls.append(u)

        for m in re.finditer(r'href\s*=\s*"([^"]+)"', raw, flags=re.IGNORECASE):
            u = (m.group(1) or '').strip()
            if u:
                urls.append(u)

        norm = []
        seen = set()
        for u in urls:
            if u.startswith('javascript:'):
                continue
            nu = urljoin('https://www.coleccionalexandra.com', u)
            if nu in seen:
                continue
            seen.add(nu)
            if '/product/' in nu:
                continue
            if any(x in nu.lower() for x in ['personalizar', 'personalise', 'personalize', 'editar', 'modal', 'custom']):
                norm.append(nu)

        return norm

    def _fetch_customizations(self, soup):
        btn = soup.select_one('button.btn-personalizar-item[data-action]')
        if not btn:
            return None
        action_url = btn.get('data-action')
        if not action_url:
            return None
        try:
            full_action_url = urljoin('https://www.coleccionalexandra.com', action_url)
            res = self.session.get(
                full_action_url,
                headers={'Accept': 'application/json', 'X-Requested-With': 'XMLHttpRequest'},
                timeout=30,
            )
            res.raise_for_status()
            payload = res.json()
            modal_html = payload.get('editarProductoModal') if isinstance(payload, dict) else None
            if not modal_html:
                return None
            base = self._parse_customization_modal(modal_html)

            queue = self._discover_customization_endpoints(modal_html)
            seen = set([action_url])
            max_fetch = 12
            fetches = 0

            while queue and fetches < max_fetch:
                u = queue.pop(0)
                if not u or u in seen:
                    continue
                seen.add(u)
                fetches += 1
                try:
                    r2 = self.session.get(u, headers={'Accept': 'application/json', 'X-Requested-With': 'XMLHttpRequest'}, timeout=30)
                    if not r2.ok:
                        continue
                    p2 = r2.json() if 'application/json' in (r2.headers.get('Content-Type') or '') else None
                    if not isinstance(p2, dict):
                        continue
                    html2 = p2.get('editarProductoModal') or p2.get('modal') or p2.get('html')
                    if not html2 or not isinstance(html2, str):
                        continue
                    extra = self._parse_customization_modal(html2)
                    base = self._merge_customizations(base, extra)
                    for nx in self._discover_customization_endpoints(html2):
                        if nx not in seen and nx not in queue:
                            queue.append(nx)
                except Exception:
                    continue

            return base
        except Exception:
            return None

    def probe_customization_network(self, product_url):
        if not product_url:
            print('No product URL provided')
            return 1
        try:
            res = self.session.get(product_url, timeout=30)
            res.raise_for_status()
        except Exception as e:
            print(f"Failed to fetch product page: {e}")
            return 2

        soup = BeautifulSoup(res.content, 'html.parser')
        btn = soup.select_one('button.btn-personalizar-item[data-action]')
        if not btn:
            print('Customize button not found on page')
            return 3

        action_url = btn.get('data-action')
        if not action_url:
            print('Customize button missing data-action')
            return 3

        print(f"Product URL: {product_url}")
        print(f"Customize data-action: {action_url}")

        try:
            full_action_url = urljoin('https://www.coleccionalexandra.com', action_url)
            r2 = self.session.get(
                full_action_url,
                headers={'Accept': 'application/json', 'X-Requested-With': 'XMLHttpRequest', 'Referer': product_url},
                timeout=30,
            )
            r2.raise_for_status()
            payload = r2.json()
        except Exception as e:
            print(f"Failed to call data-action endpoint: {e}")
            return 4

        if not isinstance(payload, dict):
            print('Unexpected JSON payload type')
            return 4

        print("JSON keys:")
        for k in payload.keys():
            print(f"- {k}")

        modal_html = payload.get('editarProductoModal')
        if not modal_html:
            print('JSON missing editarProductoModal')
            return 5

        endpoints = self._discover_customization_endpoints(modal_html)
        print(f"Discovered endpoints in modal HTML: {len(endpoints)}")
        for u in endpoints[:50]:
            print(f"- {u}")

        raw = modal_html
        if isinstance(raw, str):
            raw = raw.replace('\\r', '')
            raw = raw.replace('\\n', '\n')
            raw = raw.replace('<\\/', '</')
            raw = raw.replace('\\/','/')
        ms = BeautifulSoup(raw, 'html.parser')

        hidden = []
        for inp in ms.select('input[type="hidden"][name]'):
            name = (inp.get('name') or '').strip()
            val = (inp.get('value') or '').strip()
            if name:
                hidden.append((name, val))

        if hidden:
            print('Hidden inputs (possible parameters/nonces):')
            for name, val in hidden[:80]:
                shown = val
                if len(shown) > 120:
                    shown = shown[:120] + '...'
                print(f"- {name}={shown}")
        else:
            print('No hidden inputs found in modal HTML')

        print('Sample data-* attributes on clickable elements:')
        samples = 0
        for el in ms.select('[data-action], [data-url], [data-id], [data-option], [data-value], [data-bs-target], [data-target]'):
            attrs = {k: v for k, v in (el.attrs or {}).items() if isinstance(k, str) and k.startswith('data-')}
            if not attrs:
                continue
            key = json.dumps(attrs, ensure_ascii=False)
            if len(key) > 240:
                key = key[:240] + '...'
            txt = el.get_text(' ', strip=True)
            if txt and len(txt) > 60:
                txt = txt[:60] + '...'
            print(f"- {key} | text={txt}")
            samples += 1
            if samples >= 25:
                break

        return 0

    def _extract_designer(self, soup):
        safe_soup = BeautifulSoup(str(soup), 'html.parser')
        for tag in safe_soup(['script', 'style', 'noscript']):
            tag.decompose()
        text = ' '.join(safe_soup.stripped_strings)
        if not text:
            return ''

        def clean_name(value):
            if not value:
                return ''
            v = re.sub(r'\s+', ' ', value).strip()
            v = re.sub(r'\s+(for|from|at|in)\b.*$', '', v, flags=re.IGNORECASE).strip()
            if re.match(r'(?i)^(with|and|the|a|an|for|from|methodical|born)\b', v):
                return ''
            # Collapse exact duplicate halves like "Ramón Esteve Ramón Esteve"
            parts = v.split(' ')
            if len(parts) % 2 == 0:
                mid = len(parts) // 2
                if parts[:mid] == parts[mid:]:
                    v = ' '.join(parts[:mid]).strip()

            # If the match runs into descriptive text, trim after common role words
            v = re.sub(r'\s+(interior|industrial)\s+designer\b.*$', '', v, flags=re.IGNORECASE).strip()
            v = re.sub(r'\s+is\b.*$', '', v, flags=re.IGNORECASE).strip()
            v = re.sub(r'\s+architect\b.*$', '', v, flags=re.IGNORECASE).strip()
            v = re.sub(r'\s+architects\b.*$', '', v, flags=re.IGNORECASE).strip()
            if re.search(r'\bstyle\b', v, flags=re.IGNORECASE):
                return ''
            if len(v) < 3 or len(v) > 60:
                return ''
            return v

        patterns = [
            r'(?i)\bdesigner\b\s*:?\s*([A-ZÁÉÍÓÚÑ][A-Za-zÁÉÍÓÚÑáéíóúñ\s\.\-]{2,60}?)(?=\s{2,}|\s+is\b|\.|,|\||$)',
            r'(?i)\bdesigned\s+by\s+([A-ZÁÉÍÓÚÑ][A-Za-zÁÉÍÓÚÑáéíóúñ\s\.\-]{2,60}?)(?=\s+(for|from|,|\.|\||$))',
            r'(?i)\bby\s+([A-ZÁÉÍÓÚÑ][A-Za-zÁÉÍÓÚÑáéíóúñ\s\.\-]{2,60}?)(?=\s+(for|from|,|\.|\||$))',
        ]

        for pat in patterns:
            m = re.search(pat, text)
            if not m:
                continue
            candidate = clean_name(m.group(1))
            if candidate:
                return candidate

        return ''

    def scrape_product(self, url):
        """Scrape a single product page"""
        print(f"⏳ Scraping: {url}")
        self._last_scrape_error = ''
        
        try:
            response = None
            last_err = None
            for _ in range(3):
                try:
                    response = self.session.get(url, timeout=30)
                    response.raise_for_status()
                    break
                except Exception as e:
                    last_err = e
                    time.sleep(1)
            if response is None:
                raise last_err or Exception('Request failed')
            soup = BeautifulSoup(response.content, 'html.parser')
            
            product = {
                'url': url,
                'title': '',
                'product_code': '',
                'designer': '',
                'designer_bio': '',
                'designer_image_url': '',
                'short_description': '',
                'description': '',
                'downloads': [],
                'versions': [],
                'modules': [],
                'collection_items': [],
                'dimensions_images': [],
                'customizations': {
                    'fabrics': [],
                    'leathers': [],
                    'colors': [],
                    'finishes': [],
                    'wood_finishes': [],
                    'metal_finishes': [],
                    'sizes': [],
                    'modules': [],
                    'other_options': []
                },
                'dimensions': '',
                'images': [],
                'related_products': []
            }
            
            # Extract title
            title_elem = soup.find('h2', class_=lambda x: x and 'product' in x.lower()) or \
                        soup.find('h1', class_=lambda x: x and 'product' in x.lower()) or \
                        soup.find('h2') or soup.find('h1')
            if title_elem:
                product['title'] = title_elem.get_text(strip=True)
            
            # Extract product code
            code_elem = soup.find(string=lambda text: text and 'Product code' in text)
            if code_elem:
                product['product_code'] = code_elem.parent.get_text(strip=True).replace('Product code', '').strip()
            if not product['product_code']:
                product['product_code'] = self._extract_product_code(soup, url)

            # Extract newer sections
            downloads = self._extract_downloads(soup, url)
            if downloads:
                product['downloads'] = downloads

            versions = self._extract_link_section(soup, url, 'Versions')
            if versions:
                product['versions'] = versions

            modules = self._extract_link_section(soup, url, 'Modules')
            if modules:
                product['modules'] = modules

            collection_items = self._extract_link_section(soup, url, 'Discover the CAPRI collection')
            if not collection_items:
                collection_items = self._extract_collection_items(soup, url)
            if collection_items:
                product['collection_items'] = collection_items

            designer_block = self._extract_designer_block(soup, url)
            block_name = (designer_block.get('name') or '').strip()
            regex_name = (self._extract_designer(soup) or '').strip()
            if block_name and block_name.lower() not in {'designer', 'gallery', 'downloads', 'dimensions'}:
                product['designer'] = block_name
            elif regex_name:
                product['designer'] = regex_name
            else:
                product['designer'] = block_name

            bio = (designer_block.get('bio') or '').strip()
            dn = (designer_block.get('name') or product.get('designer') or '').strip()
            if bio and dn:
                # Remove repeated designer name lines like "Name Name" that often appear at the top
                bio = re.sub(rf"^(?:{re.escape(dn)}\\s*){{2,}}", dn + " ", bio, flags=re.I).strip()
                bio = re.sub(rf"^{re.escape(dn)}\\s*", "", bio, flags=re.I).strip()
            product['designer_bio'] = bio
            product['designer_image_url'] = designer_block.get('image_url') or ''

            dim_imgs = self._extract_dimensions_images(soup, url)
            if dim_imgs:
                product['dimensions_images'] = dim_imgs

            dim_txt = self._extract_dimensions_text(soup)
            if dim_txt:
                product['dimensions'] = dim_txt

            # Single source for Alexandra fichas: full multi-paragraph story → short + long description.
            story_text = self._ficha_product_story_text(soup)
            if story_text:
                product['short_description'] = story_text
                product['description'] = story_text
            else:
                product['short_description'] = self._extract_short_description(soup)
                description_parts = []
                designer_bio = (product.get('designer_bio') or '').strip()
                for p in soup.find_all('p'):
                    text = self._normalize_ws(p.get_text(' ', strip=True))
                    if len(text) > 50 and 'cookie' not in text.lower():
                        if designer_bio and (text in designer_bio or designer_bio in text):
                            continue
                        description_parts.append(text)
                product['description'] = '\n\n'.join(description_parts[:5]) if description_parts else (product['short_description'] or '')
            # Extract ALL customization options
            fetched_customizations = self._fetch_customizations(soup)
            if fetched_customizations:
                product['customizations'] = fetched_customizations
            else:
                # Look for fabric options
                fabric_sections = soup.find_all(['div', 'section'], class_=lambda x: x and any(
                    keyword in str(x).lower() for keyword in ['fabric', 'upholstery', 'textile', 'material']
                ))
                for section in fabric_sections:
                    # Find all buttons, options, or data attributes
                    options = section.find_all(['button', 'div', 'span', 'a'], attrs={
                        'data-fabric': True
                    }) or section.find_all(['button', 'div'], class_=lambda x: x and 'option' in str(x).lower())
                    
                    for opt in options:
                        fabric_name = opt.get('data-fabric') or opt.get('title') or opt.get('data-name') or opt.get_text(strip=True)
                        fabric_code = opt.get('data-code') or opt.get('data-id')
                        if fabric_name and fabric_name not in product['customizations']['fabrics']:
                            product['customizations']['fabrics'].append({
                                'name': fabric_name,
                                'code': fabric_code
                            })
            
            # Look for leather options
            leather_sections = soup.find_all(['div', 'section'], class_=lambda x: x and 'leather' in str(x).lower())
            for section in leather_sections:
                options = section.find_all(['button', 'div', 'span'], attrs={'data-leather': True}) or \
                         section.find_all(['button', 'div'], class_=lambda x: x and 'option' in str(x).lower())
                
                for opt in options:
                    leather_name = opt.get('data-leather') or opt.get('title') or opt.get('data-name') or opt.get_text(strip=True)
                    leather_code = opt.get('data-code') or opt.get('data-id')
                    if leather_name and leather_name not in product['customizations']['leathers']:
                        product['customizations']['leathers'].append({
                            'name': leather_name,
                            'code': leather_code
                        })
            
            # Look for color options
            color_sections = soup.find_all(['div', 'section'], class_=lambda x: x and any(
                keyword in str(x).lower() for keyword in ['color', 'colour']
            ))
            for section in color_sections:
                options = section.find_all(['button', 'div', 'span'], attrs={'data-color': True}) or \
                         section.find_all(['button', 'div'], class_=lambda x: x and 'color' in str(x).lower())
                
                for opt in options:
                    color_name = opt.get('data-color') or opt.get('title') or opt.get('data-name') or opt.get_text(strip=True)
                    color_hex = opt.get('data-hex') or opt.get('style', '').split('background-color:')[-1].split(';')[0].strip()
                    if color_name:
                        product['customizations']['colors'].append({
                            'name': color_name,
                            'hex': color_hex if color_hex else None
                        })
            
            # Look for wood/finish options
            finish_sections = soup.find_all(['div', 'section'], class_=lambda x: x and any(
                keyword in str(x).lower() for keyword in ['finish', 'wood', 'timber']
            ))
            for section in finish_sections:
                options = section.find_all(['button', 'div', 'span'], attrs={'data-finish': True}) or \
                         section.find_all(['button', 'div'], class_=lambda x: x and 'finish' in str(x).lower())
                
                for opt in options:
                    finish_name = opt.get('data-finish') or opt.get('title') or opt.get('data-name') or opt.get_text(strip=True)
                    if finish_name:
                        if 'wood' in str(section).lower():
                            product['customizations']['wood_finishes'].append(finish_name)
                        elif 'metal' in str(section).lower():
                            product['customizations']['metal_finishes'].append(finish_name)
                        else:
                            product['customizations']['finishes'].append(finish_name)
            
            # Look for size/dimension options
            size_sections = soup.find_all(['div', 'section'], class_=lambda x: x and any(
                keyword in str(x).lower() for keyword in ['size', 'dimension']
            ))
            for section in size_sections:
                size_text = section.get_text(strip=True)
                if size_text:
                    product['customizations']['sizes'].append(size_text)
            
            # Extra dimensions text from body (only if accordion/section did not capture it)
            if not (product.get('dimensions') or '').strip():
                dim_elem = soup.find(
                    string=lambda text: text
                    and any(k in text.lower() for k in ['cm', 'mm', 'width', 'height', 'depth'])
                )
                if dim_elem:
                    product['dimensions'] = (
                        dim_elem.parent.get_text(strip=True)
                        if hasattr(dim_elem, 'parent')
                        else str(dim_elem)
                    )
            
            # Extract all images
            product['images'] = self._extract_image_urls(soup, product.get('product_code'))
            
            # Extract related products (versions/modules)
            seen_related = set()
            for link in soup.find_all('a', href=lambda x: x and '/product/' in str(x)):
                href = link.get('href')
                if not href:
                    continue
                if href.startswith('/'):
                    href = 'https://www.coleccionalexandra.com' + href

                if href in seen_related:
                    continue
                seen_related.add(href)

                name = link.get_text(" ", strip=True)
                code = self._extract_product_code(BeautifulSoup(str(link), 'html.parser'), href)
                if not code:
                    m = re.search(r'\b([A-Za-z]\d{5,8})\b', name)
                    if m:
                        code = m.group(1).upper()

                if not name:
                    name = code
                product['related_products'].append({
                    'url': href,
                    'name': name,
                    'product_code': code
                })
            
            print(f"✅ Scraped: {product['title']}")
            return product
            
        except Exception as e:
            self._last_scrape_error = str(e)
            print(f"❌ Error scraping {url}: {e}")
            return None

    def scrape_multiple_products(self, start_url, num_products=5):
        """Scrape multiple products starting from a URL"""
        print(f"🚀 Starting scraper for {num_products} products...")
        
        # Scrape the first product
        first_product = self.scrape_product(start_url)
        if first_product:
            self.products.append(first_product)
            
            # Get related product URLs
            related_urls = []
            seen = {start_url}
            for p in first_product['related_products']:
                u = p.get('url')
                if not u or u in seen:
                    continue
                seen.add(u)
                related_urls.append(u)
                if len(related_urls) >= num_products - 1:
                    break
            
            # Scrape related products
            for i, url in enumerate(related_urls, start=2):
                print(f"\n📦 Product {i}/{num_products}")
                product = self.scrape_product(url)
                if product:
                    self.products.append(product)
                
                # Be polite - add delay
                time.sleep(1)
        
        print(f"\n🎉 Scraping complete! Total products: {len(self.products)}")

    def scrape_url_list_with_login(
        self,
        urls,
        *,
        email: str,
        password: str,
        require_login: bool = False,
        download_immediately: bool = True,
        download_product_files: bool = False,
        images_dir: str = 'downloaded_images',
        data_dir: str = 'scraped_data',
        deep_related_depth: int = 0,
    ):
        email = (email or '').strip()
        password = password or ''

        if require_login and (not email or not password):
            email = (DEFAULT_CA_LOGIN_EMAIL or '').strip()
            password = DEFAULT_CA_LOGIN_PASSWORD or ''

        if require_login and (not email or not password):
            print('❌ Login credentials missing. Provide --login-email/--login-password or set CA_LOGIN_EMAIL/CA_LOGIN_PASSWORD.')
            return

        ok = self.login(email, password)
        if require_login and not ok:
            print('❌ Login failed; require_login=True so scraping aborted')
            return
        if ok:
            print('✅ Logged in successfully')
        else:
            print('⚠️ Login skipped/failed; continuing without login')
        return self.scrape_url_list(
            urls,
            download_immediately=download_immediately,
            download_product_files=download_product_files,
            images_dir=images_dir,
            data_dir=data_dir,
            deep_related_depth=int(deep_related_depth or 0),
        )

    def scrape_url_list(self, urls, download_immediately=True, download_product_files: bool = False, images_dir='downloaded_images', data_dir='scraped_data', deep_related_depth: int = 0):
        """Scrape a specific list of product URLs in order."""
        clean_urls = [u.strip() for u in (urls or []) if isinstance(u, str) and u.strip()]
        if not clean_urls:
            print("⚠️ No URLs provided")
            return

        unique_input_urls = list(dict.fromkeys(clean_urls))
        print(f"🚀 Starting scraper for {len(clean_urls)} products ({len(unique_input_urls)} unique)...")
        self.products = []
        self.failed = []
        seen = set()
        skipped_duplicates = 0
        attempted = 0
        succeeded = 0
        failed = 0

        data_dir_abs = os.path.abspath(data_dir) if data_dir else os.path.abspath('scraped_data')
        jsonl_path = os.path.join(data_dir_abs, 'products.jsonl')
        csv_path = os.path.join(data_dir_abs, 'products.csv')
        failed_jsonl_path = os.path.join(data_dir_abs, 'failed_urls.jsonl')

        queue: List[str] = list(unique_input_urls)
        queued = set(queue)
        depth_left: Dict[str, int] = {u: int(deep_related_depth) for u in unique_input_urls}
        idx = 0
        while idx < len(queue):
            url = queue[idx]
            idx += 1
            if url in seen:
                skipped_duplicates += 1
                continue
            seen.add(url)

            attempted += 1

            print(f"\n📦 Attempted: {attempted} | Succeeded: {succeeded} | Failed: {failed} | Queue size: {len(queue)}")
            product = self.scrape_product(url)
            if product:
                self.products.append(product)
                self._append_jsonl(product, jsonl_path)
                succeeded += 1
                if download_immediately:
                    self.download_product_images(
                        product,
                        output_dir=images_dir,
                        download_product_files=download_product_files,
                    )

                discovered: List[str] = []
                for bucket in ('versions', 'modules', 'collection_items'):
                    for it in (product.get(bucket) or []):
                        if isinstance(it, dict):
                            u = (it.get('url') or '').strip()
                        else:
                            u = str(it).strip()
                        if u and u not in seen:
                            discovered.append(u)

                cur_depth = int(depth_left.get(url, 0) or 0)
                if cur_depth > 0:
                    for u in discovered:
                        if u in seen or u in queued:
                            continue
                        queued.add(u)
                        if u not in depth_left:
                            depth_left[u] = cur_depth - 1
                        queue.append(u)
            else:
                failed += 1
                err = (self._last_scrape_error or '').strip()
                self.failed.append({'url': url, 'error': err})
                self._append_jsonl({'url': url, 'error': err}, failed_jsonl_path)

            time.sleep(1)

        print("\n" + "=" * 60)
        print("🎉 Scraping complete!")
        print("=" * 60)
        print(f"Input URLs: {len(clean_urls)}")
        print(f"Unique input URLs: {len(unique_input_urls)}")
        print(f"Queue attempted: {attempted}")
        print(f"Skipped duplicates in queue: {skipped_duplicates}")
        print(f"Succeeded: {succeeded}")
        print(f"Failed: {failed}")
        print(f"Exported products (self.products): {len(self.products)}")
        if self.failed:
            print(f"Failed URLs recorded: {len(self.failed)}")

    def export_to_json(self, filename=None):
        """Export scraped data to JSON"""
        if not filename:
            filename = f"furniture_products_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        
        with open(filename, 'w', encoding='utf-8') as f:
            json.dump(self.products, f, indent=2, ensure_ascii=False)
        
        print(f"💾 JSON saved: {filename}")
        return filename

    def export_to_csv(self, filename=None):
        """Export scraped data to CSV"""
        if not filename:
            filename = f"furniture_products_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        
        if not self.products:
            print("⚠️ No products to export")
            return
        
        # Collect all finish group headings (exact titles from the website)
        finish_headings = []
        seen_headings = set()
        for p in self.products:
            cg = (p.get('customizations') or {}).get('finish_groups')
            if not isinstance(cg, dict):
                continue
            for h in cg.keys():
                if h not in seen_headings:
                    seen_headings.add(h)
                    finish_headings.append(h)

        with open(filename, 'w', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)

            # Write header
            writer.writerow([
                'Product #',
                'Title',
                'Product Code',
                'Designer',
                'Designer Bio',
                'Designer Image URL',
                'Short Description',
                'Description',
                'Downloads',
                'Versions',
                'Modules',
                'Collection Items',
                'Dimensions Image URLs',
                'Fabrics',
                'Leathers',
                'Colors',
                *finish_headings,
                'Sizes',
                'Dimensions',
                'Number of Images',
                'Image URLs',
                'Customization Groups',
                'Customization Images Groups',
                'Other Options Groups',
                'Other Options Count',
                'Option Images Groups',
                'Option Images Count',
                'Related Products Count',
                'URL'
            ])
            
            # Write data
            for i, product in enumerate(self.products, 1):
                custom = product.get('customizations') or {}
                fg = custom.get('finish_groups') if isinstance(custom, dict) else None
                fg = fg if isinstance(fg, dict) else {}

                downloads_str = ''
                downloads = product.get('downloads') or []
                if isinstance(downloads, list) and downloads:
                    parts = []
                    for d in downloads:
                        if isinstance(d, dict):
                            lbl = (d.get('label') or '').strip()
                            u = (d.get('url') or '').strip()
                            if lbl and u:
                                parts.append(f"{lbl}: {u}")
                            elif u:
                                parts.append(u)
                        else:
                            s = str(d).strip()
                            if s:
                                parts.append(s)
                    downloads_str = ' | '.join(parts)

                def _links_str(items) -> str:
                    if not isinstance(items, list) or not items:
                        return ''
                    parts = []
                    for it in items:
                        if isinstance(it, dict):
                            title = (it.get('title') or it.get('name') or '').strip()
                            code = (it.get('product_code') or '').strip()
                            u = (it.get('url') or '').strip()
                            left = ' '.join([x for x in [title, code] if x]).strip()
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
                    return ' | '.join(parts)

                versions_str = _links_str(product.get('versions') or [])
                modules_str = _links_str(product.get('modules') or [])
                collection_str = _links_str(product.get('collection_items') or [])

                finish_values = []
                for h in finish_headings:
                    vals = fg.get(h) or []
                    if isinstance(vals, list):
                        finish_values.append(', '.join([str(x) for x in vals]))
                    else:
                        finish_values.append(str(vals))

                other_groups = []
                if isinstance(custom, dict):
                    for g in (custom.get('other_options') or []):
                        if isinstance(g, dict) and g.get('group'):
                            other_groups.append(str(g.get('group')).strip())
                other_groups = [g for i, g in enumerate(other_groups) if g and g not in other_groups[:i]]

                img_groups = []
                if isinstance(custom, dict):
                    oi = custom.get('option_images')
                    if isinstance(oi, dict):
                        img_groups = [str(k).strip() for k, v in oi.items() if isinstance(v, list) and len(v) > 0]
                img_groups = [g for i, g in enumerate(img_groups) if g and g not in img_groups[:i]]

                writer.writerow([
                    i,
                    product['title'],
                    product['product_code'],
                    product['designer'],
                    product.get('designer_bio', ''),
                    product.get('designer_image_url', ''),
                    product.get('short_description', '') or '',
                    product.get('description', '') or '',
                    downloads_str,
                    versions_str,
                    modules_str,
                    collection_str,
                    ', '.join([str(x) for x in (product.get('dimensions_images') or []) if x]),
                    ', '.join([f"{f['name']} ({f['code']})" if f['code'] else f['name'] 
                               for f in product['customizations']['fabrics']]),
                    ', '.join([f"{l['name']} ({l['code']})" if l['code'] else l['name'] 
                               for l in product['customizations']['leathers']]),
                    ', '.join([f"{c['name']}" for c in product['customizations']['colors']]),
                    *finish_values,
                    ', '.join(product['customizations']['sizes']),
                    product['dimensions'],
                    len(product['images']),
                    ', '.join(product['images'][:3]),  # First 3 images
                    ', '.join(other_groups),
                    len(other_groups),
                    ', '.join(img_groups),
                    len(img_groups),
                    len(product['related_products']),
                    product['url']
                ])
        
        print(f"💾 CSV saved: {filename}")
        return filename

    def print_summary(self):
        """Print a summary of scraped products"""
        print("\n" + "="*60)
        print("📊 SCRAPING SUMMARY")
        print("="*60)
        
        for i, product in enumerate(self.products, 1):
            print(f"\n{i}. {product['title']} ({product['product_code']})")
            print(f"   Designer: {product['designer']}")
            print(f"   Customizations:")
            print(f"     - Fabrics: {len(product['customizations']['fabrics'])}")
            print(f"     - Leathers: {len(product['customizations']['leathers'])}")
            print(f"     - Colors: {len(product['customizations']['colors'])}")
            print(f"     - Wood Finishes: {len(product['customizations']['wood_finishes'])}")
            print(f"     - Metal Finishes: {len(product['customizations']['metal_finishes'])}")
            print(f"   Images: {len(product['images'])}")
            print(f"   Related Products: {len(product['related_products'])}")


if __name__ == "__main__":
    import argparse
    import os

    parser = argparse.ArgumentParser(description='Furniture Product Scraper')
    parser.add_argument('--probe-url', dest='probe_url', default='', help='Probe customization AJAX endpoints for a single product URL')
    parser.add_argument('--urls-file', dest='urls_file', default='', help='Path to a text file containing product URLs (one per line)')
    parser.add_argument('--login-email', dest='login_email', default=os.environ.get('CA_LOGIN_EMAIL', '').strip(), help='Login email for coleccionalexandra.com (optional; can also set CA_LOGIN_EMAIL)')
    parser.add_argument('--login-password', dest='login_password', default=os.environ.get('CA_LOGIN_PASSWORD', '').strip(), help='Login password for coleccionalexandra.com (optional; can also set CA_LOGIN_PASSWORD)')
    parser.add_argument('--require-login', dest='require_login', action='store_true', help='Fail if login is not successful')
    parser.add_argument('--deep-related-depth', dest='deep_related_depth', type=int, default=1, help='Also scrape Versions/Modules/Collection product pages up to this depth (0 = off)')
    parser.add_argument(
        '--download-product-files',
        dest='download_product_files',
        action='store_true',
        help='Also download site "Downloads" (PDF/ZIP/etc.) into downloaded_images/downloads/ (off by default)',
    )
    args, _ = parser.parse_known_args()

    scraper = FurnitureScraper()

    if args.probe_url:
        raise SystemExit(scraper.probe_customization_network(args.probe_url.strip()))

    urls_from_file = []
    urls_file_path = (args.urls_file or '').strip().strip('"').strip("'")
    if not urls_file_path:
        urls_file_path = 'all_urls.txt'

    try:
        with open(urls_file_path, 'r', encoding='utf-8') as f:
            for raw in f.read().splitlines():
                u = (raw or '').strip()
                if not u:
                    continue
                if u.startswith('#') or u.startswith(';'):
                    continue
                urls_from_file.append(u)
    except Exception as e:
        print(f"Failed to read urls file: {urls_file_path}: {e}")
        print("Provide a file path via --urls-file, or ensure all_urls.txt exists in this folder.")
        raise SystemExit(2)

    if not urls_from_file:
        print(f"⚠️ No URLs found in {urls_file_path}")
        raise SystemExit(2)

    if args.login_email or args.login_password or args.require_login:
        scraper.scrape_url_list_with_login(
            urls_from_file,
            email=args.login_email,
            password=args.login_password,
            require_login=bool(args.require_login),
            deep_related_depth=int(args.deep_related_depth or 0),
            download_product_files=bool(args.download_product_files),
        )
    else:
        scraper.scrape_url_list(
            urls_from_file,
            deep_related_depth=int(args.deep_related_depth or 0),
            download_product_files=bool(args.download_product_files),
        )
    scraper.print_summary()
    scraper.export_to_json()
    scraper.export_to_csv()
    print("\n✅ All done!")
