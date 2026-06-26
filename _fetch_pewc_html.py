import re
import sys

import requests

url = "https://pluginrepublic.dev/product-extras/product/groups/"
r = requests.get(url, timeout=25)
sys.stdout.buffer.write(f"status {r.status_code} len {len(r.text)}\n".encode())
for pat in ["ui-accordion", "pewc-group", "accordion", "pewc-product"]:
    if pat in r.text:
        print("found", pat)
text = r.text
# sample pewc classes
classes = set(re.findall(r'class="([^"]*pewc[^"]*)"', text))
for c in sorted(classes)[:60]:
    print(c)
