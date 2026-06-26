# Commands

Copy/paste commands for the scraper and WooCommerce uploader workflows.

## 1) Scrape products

Creates `furniture_products_YYYYMMDD_HHMMSS.csv` and `.json`.

### Scrape using `all_urls.txt` (default)

```powershell
python furniture_scraper.py
```

### Scrape using a custom URLs file

```powershell
python furniture_scraper.py --urls-file all_urls.txt
```

### Scrape and follow related products (Versions / Modules / Collection)

```powershell
python furniture_scraper.py --deep-related-depth 1
```

### Scrape with login (if some data requires login)

```powershell
$env:CA_LOGIN_EMAIL="your_email@example.com"
$env:CA_LOGIN_PASSWORD="your_password"
python furniture_scraper.py --require-login
```

### Probe customization network for one product (debug)

```powershell
python furniture_scraper.py --probe-url "https://www.example.com/en/product/..."
```

## 2) Upload download files to WordPress Media

Builds/updates `downloads_files.json` so the uploader can map downloads to WP media URLs.

### Upload PDFs + DWG + ZIP

```powershell
python upload_downloads.py --extensions pdf,dwg,zip
```

### Dry run

```powershell
python upload_downloads.py --extensions pdf,dwg,zip --dry-run
```

## 3) Upload / sync products to WooCommerce

### Upload new products (default)

Creates products that do not exist; skips existing SKUs.

```powershell
python woocommerce_uploader.py
```

### Update full product data for existing products

```powershell
python woocommerce_uploader.py --update-existing
```

### Update only downloads meta

```powershell
python woocommerce_uploader.py --update-downloads
```

### Sync PEWC product add-ons only

```powershell
python woocommerce_uploader.py --pewc-sync --pewc-clear-existing --pewc-force-resync
```

### Run on one SKU only

```powershell
python woocommerce_uploader.py --only-sku YOUR_SKU --pewc-sync --pewc-clear-existing --pewc-force-resync
```

### Limit / offset

```powershell
python woocommerce_uploader.py --start 0 --limit 50
```

### Dry run

```powershell
python woocommerce_uploader.py --dry-run
```

## 4) Inspect / debug

### Inspect a product by SKU

```powershell
python woocommerce_uploader.py --inspect-sku YOUR_SKU
```

### Inspect PEWC groups/fields

```powershell
python woocommerce_uploader.py --inspect-sku YOUR_SKU --inspect-pewc --inspect-pewc-groups
```

## 5) Cleanup utilities

```powershell
python delete_recent_media.py --help
```
