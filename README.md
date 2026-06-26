# WooCommerce Store Sync

**Scrape furniture product data from a source catalog and sync it to your own WooCommerce store — images, downloads, custom fields, and product add-ons included.**

---

## What is this?

If you run a WooCommerce store (especially with the **XStore** theme and **Product Add-Ons Ultimate / PEWC**), keeping hundreds of products up to date by hand is painful. This project automates the heavy lifting:

1. **Scrape** product pages from a furniture catalog (titles, descriptions, dimensions, designer info, customization options, images, PDFs, and more).
2. **Upload** media and files to your WordPress site.
3. **Create or update** WooCommerce products via the REST API.
4. **Sync** PEWC customization groups so customers can configure products on your site.

There is also a **WordPress child-theme snippet** (`wordpress/child-theme-functions.php`) that displays the extra product blocks on the front end — Designer, Downloads, Dimensions, Versions, Modules, and related collections.

---

## Who is it for?

- Store owners migrating or mirroring a furniture catalog to WooCommerce.
- Developers building a sync pipeline between a supplier site and a custom WooCommerce shop.
- Anyone who wants repeatable, scriptable product updates instead of manual data entry.

---

## How it works (big picture)

```
Source product URLs          Your WooCommerce store
        │                              ▲
        ▼                              │
  furniture_scraper.py  ──►  CSV/JSON  │
        │                              │
        ▼                              │
  upload_downloads.py   ──►  WP Media  │
        │                              │
        ▼                              │
  woocommerce_uploader.py ─────────────┘
        │
        └──► PEWC add-ons, custom meta, galleries
```

**Typical flow:**

| Step | Script | Output |
|------|--------|--------|
| 1 | `furniture_scraper.py` | `furniture_products_*.csv` + `.json` |
| 2 | `upload_downloads.py` | `downloads_files.json` registry |
| 3 | `woocommerce_uploader.py` | Products live in WooCommerce |

---

## What's in the box?

| File | Purpose |
|------|---------|
| `furniture_scraper.py` | Scrapes product data from URLs in `all_urls.txt` |
| `woocommerce_uploader.py` | Creates/updates WooCommerce products and PEWC fields |
| `upload_downloads.py` | Uploads PDF/DWG/ZIP files to WordPress Media |
| `image_uploader.py` | Registry-based image upload utility |
| `delete_recent_media.py` | Cleanup tool (use with care) |
| `prune_registries_vs_scrape.py` | Prunes stale registry entries vs latest scrape |
| `clear_product_images_registry.py` | Clears product image registry |
| `wordpress/child-theme-functions.php` | Front-end blocks + XStore/PEWC tweaks for your child theme |

---

## Requirements

- **Python 3.10+** (Windows or macOS/Linux)
- A **WordPress + WooCommerce** site with REST API access
- **WooCommerce REST API keys** (Consumer key + secret)
- **WordPress Application Password** for media uploads
- **PEWC / Product Add-Ons Ultimate** (if you use customization sync)

Install Python dependencies:

```powershell
pip install -r requirements.txt
```

---

## Quick start

### 1. Configure credentials

Copy the example config and add your own values (never commit `config.txt`):

```powershell
copy config.example.txt config.txt
```

Edit `config.txt`:

```text
SITE_URL=https://your-store.com
WC_CONSUMER_KEY=ck_...
WC_CONSUMER_SECRET=cs_...
WP_USERNAME=your_username
WP_APP_PASSWORD=xxxx xxxx xxxx xxxx
```

### 2. Add product URLs to scrape

```powershell
copy urls.example.txt all_urls.txt
```

Add one product URL per line in `all_urls.txt`.

### 3. Scrape products

```powershell
python furniture_scraper.py
```

This creates timestamped `furniture_products_YYYYMMDD_HHMMSS.csv` and `.json` files.

### 4. Upload downloads (optional but recommended)

```powershell
python upload_downloads.py --extensions pdf,dwg,zip
```

### 5. Upload products to WooCommerce

Create new products only (skips existing SKUs):

```powershell
python woocommerce_uploader.py
```

Update everything for existing products:

```powershell
python woocommerce_uploader.py --update-existing
```

---

## WordPress theme setup

Copy the contents of `wordpress/child-theme-functions.php` into your **XStore child theme** `functions.php`, or require it:

```php
require get_stylesheet_directory() . '/ca-store-customizations.php';
```

This enables:

- `[ca_designer]` — designer name, bio, and photo
- `[ca_downloads]` — downloadable files list
- `[ca_dimensions]` — dimension images or text
- `[ca_versions]`, `[ca_modules]`, `[ca_collection]` — related product grids
- PEWC accordions closed by default on product pages
- “By {designer}” line under the product title

Place those shortcodes in your Elementor / XStore product template where you want each block to appear.

---

## Product custom fields (for manual edits)

The uploader stores extra data in WooCommerce product meta:

| Meta key | Content |
|----------|---------|
| `ca_designer_name` | Designer name |
| `ca_designer_bio` | Designer description |
| `ca_designer_image_id` | Designer photo (media ID) |
| `ca_downloads_json` | Downloads list (JSON) |
| `ca_dimensions_text` | Dimensions text fallback |
| `ca_dimensions_image_ids` | Dimension image IDs (JSON) |

In WP Admin: **Products → Edit → Screen options → Custom Fields** to edit these manually.

---

## More commands

See [COMMANDS.md](COMMANDS.md) for the full copy-paste command reference (dry runs, single-SKU updates, PEWC resync, debug tools, etc.).

---

## Safety notes

- **`config.txt` is gitignored** — keep API keys and passwords local only.
- Run with `--dry-run` first when trying new flags.
- `delete_recent_media.py` can remove products and media — read `--help` before using it.
- Scraping third-party sites: respect their terms of service and robots rules; use this responsibly on catalogs you are authorized to sync.

---

## Publishing to GitHub

This folder is a **clean copy** of the project, separate from your local working directory with scraped data and secrets.

To push to your GitHub account ([@Haseeb536](https://github.com/Haseeb536)):

1. Create a new repository on GitHub (e.g. `woocommerce-store-sync`).
2. From this folder:

```powershell
cd github\woocommerce-store-sync
git init
git add .
git commit -m "Initial commit: WooCommerce store sync toolkit"
git branch -M main
git remote add origin https://github.com/Haseeb536/woocommerce-store-sync.git
git push -u origin main
```

Replace the repo name in the URL if you choose a different one.

---

## License

Use and adapt for your own projects. If you fork or share it, keep credentials out of the repo.

---

**Questions or improvements?** Open an issue on GitHub or extend the scripts for your store’s workflow.
