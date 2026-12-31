"""Rebuild the static credits page from the image ledger and shared site markup."""
from html import escape
from pathlib import Path
import re

root = Path(__file__).resolve().parents[1]
images = root / 'assets/img'
ledger = (images / 'CREDITS.md').read_text(encoding='utf-8')
template = (root / 'news.html').read_text(encoding='utf-8')
header = template.split('<main')[0]
header = re.sub('<title>.*?</title>', '<title>Photo Credits | Toll Bridge Investing</title>', header)
_desc = 'Photographers, licenses and sources for the photos used on Toll Bridge Investing, including company banners and investor portraits.'
for _attr in ('name="description"', 'property="og:description"'):
    header = re.sub('<meta ' + _attr + ' content="[^"]*"\s*/?>', '<meta ' + _attr + ' content="' + _desc + '">', header)
header = re.sub('<meta property="og:title" content="[^"]*"\s*/?>', '<meta property="og:title" content="Photo Credits | Toll Bridge Investing">', header)
header = re.sub('^.*news-widget.*\n', '', header, flags=re.M)
header = header.replace(' class="active" aria-current="page"', '')
footer = template[template.index('<footer class="foot-v4">'):]
footer = footer.replace('<script src="assets/js/overview.js"></script>', '')


def link(value):
    match = re.fullmatch(r'\[(.+?)\]\((https://.+)\)', value)
    if not match:
        return escape(value)
    label, url = match.groups()
    return f'<a href="{escape(url)}">{escape(label)}</a>'


rows = {}
for line in ledger.splitlines():
    if not line.startswith('|') or line.startswith(('| File ', '|---')):
        continue
    name, subject, author, license_text, source = map(str.strip, line.strip('|').split('|'))
    if not (images / name).is_file():
        raise ValueError(f'Missing photograph: {name}')
    rows[name] = f"""<li>
<img src="assets/img/{escape(name)}" alt="" width="96" height="72" loading="lazy">
<div><strong>{escape(subject)}</strong><br>{escape(author)}<br>{link(license_text)} · {link(source)}</div>
</li>"""

missing = {p.name for p in images.glob('mgmt-*')} - rows.keys()
if missing:
    raise ValueError(f'Add management credits to CREDITS.md: {missing}')

content = [header, '<main id="main" class="wrap photo-ledger"><h1 class="h1">Photo credits</h1>',
           '<p class="lede">Photographs were resized, cropped where needed and converted to WebP. Adaptations retain the licenses listed below.</p>']
for title, prefixes in [('Home page', ('hero-',)), ('Companies and markets', ()),
                        ('Investor portraits', ('inv-',)), ('Management photographs', ('mgmt-',))]:
    content.append(f'<h2 class="h2">{title}</h2>')
    if 'inv-' in prefixes:
        notice = ledger.split('## Official investor photographs')[1].strip().split('\n')[0]
        content.append(f'<p>{escape(notice)}</p>')
    content.append('<ul>')
    for name in sorted(rows):
        if name.startswith(prefixes) or (not prefixes and not name.startswith(('hero-', 'inv-', 'mgmt-'))):
            content.append(rows[name])
    content.append('</ul>')
content.extend(['</main>', footer])
(root / 'photo-credits.html').write_text('\n'.join(content), encoding='utf-8')
