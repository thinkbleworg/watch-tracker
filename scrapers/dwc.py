"""Read public DWC collection data, with one record per Shopify variant."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re
from urllib.parse import urlsplit, parse_qs, urljoin

from models import Watch
from scrapers.base import BaseScraper


class DWCScraper(BaseScraper):
    SOURCE = 'dwc'
    COLLECTION = '/collections/mens-watches'
    PAGE_SIZE = 250
    MAX_PAGES = 20

    def __init__(self, *, mode='bulk', **kwargs):
        super().__init__(**kwargs)
        if mode not in {'bulk', 'ajax'}:
            raise ValueError('DWC_FETCH_MODE must be bulk or ajax')
        self.mode = mode
        self.session.headers['User-Agent'] = 'WatchTracker/1.0 (public stock monitoring)'

    @staticmethod
    def _money(value, *, cents=False):
        if value is None or value == '':
            return None
        try:
            amount = Decimal(str(value)) / (100 if cents else 1)
            if not amount.is_finite() or amount < 0:
                return None
            return float(amount)
        except (InvalidOperation, ValueError, OverflowError):
            return None

    def _image(self, image):
        if isinstance(image, dict):
            image = image.get('src') or image.get('url')
        if not isinstance(image, str) or not image:
            return None
        url = urljoin(self.base_url + '/', image)
        return url if urlsplit(url).scheme == 'https' else None

    def _normalize(self, product, *, cents=False):
        if not isinstance(product, dict):
            raise ValueError('Invalid DWC product')
        handle, title = product.get('handle'), product.get('title')
        if not isinstance(handle, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', handle) or not isinstance(title, str) or not title.strip():
            raise ValueError('Invalid DWC product identity')
        variants = product.get('variants')
        if not isinstance(variants, list) or not variants:
            raise ValueError('Missing DWC variants')
        images = product.get('images') or []
        image_by_id = {str(i.get('id')): i for i in images if isinstance(i, dict) and i.get('id') is not None}
        default_image = self._image(product.get('featured_image')) or (self._image(images[0]) if images else None)
        result = []
        for variant in variants:
            variant_id = str(variant.get('id', ''))
            if not re.fullmatch(r'[0-9]+', variant_id):
                raise ValueError('Invalid DWC variant ID')
            available = variant.get('available')
            # Never infer inventory from the product-level flag or missing data.
            state = 'available' if available is True else 'out_of_stock' if available is False else 'unknown'
            variant_title = str(variant.get('title') or '').strip()
            name = title if variant_title in {'', 'Default Title'} else f'{title} — {variant_title}'
            image = (self._image(variant.get('featured_image'))
                     or self._image(image_by_id.get(str(variant.get('image_id'))))
                     or next((self._image(i) for i in images if isinstance(i, dict) and variant_id in {str(x) for x in (i.get('variant_ids') or [])}), None)
                     or default_image)
            result.append(Watch.create(
                id='dwc:' + variant_id, source=self.SOURCE, name=name,
                model_number=variant_id, sku=str(variant.get('sku') or '') or None,
                product_url=f'{self.base_url}{self.COLLECTION}/products/{handle}?variant={variant_id}',
                image_url=image, price=self._money(variant.get('price'), cents=cents),
                mrp=self._money(variant.get('compare_at_price'), cents=cents),
                in_stock=available is True, availability=state, stock_count=None,
                collection=title, gender='Men', category='Watch'))
        return result

    def _bulk(self):
        seen_products = set()
        for page in range(1, self.MAX_PAGES + 1):
            payload = self.get(self.COLLECTION + '/products.json', params={'limit': self.PAGE_SIZE, 'page': page}).json()
            products = payload.get('products') if isinstance(payload, dict) else None
            if not isinstance(products, list):
                raise ValueError('Unexpected DWC collection JSON')
            if not products and page == 1:
                raise ValueError('DWC collection returned no products')
            for product in products:
                handle = product.get('handle')
                if handle in seen_products:
                    raise ValueError('DWC pagination repeated a product')
                seen_products.add(handle)
                yield from self._normalize(product)
            if len(products) < self.PAGE_SIZE:
                return
        raise ValueError('DWC collection exceeded pagination safety limit')

    def _ajax(self):
        # Explicit fallback for stores that don't expose the bulk collection feed.
        # Never switch automatically after an HTTP block or rate limit.
        handles = set()
        seen_pages = set()
        page = 1
        while page <= self.MAX_PAGES:
            if page in seen_pages:
                raise ValueError('DWC collection pagination loop')
            seen_pages.add(page)
            soup = self.soup(self.get(self.COLLECTION, params={'page': page}).text)
            next_pages = set()
            previous_count = len(handles)
            for link in soup.select('a[href]'):
                url = urlsplit(urljoin(self.base_url + '/', link['href']))
                if url.netloc != urlsplit(self.base_url).netloc:
                    continue
                match = re.fullmatch(r'(?:/collections/mens-watches)?/products/([a-zA-Z0-9_-]+)/?', url.path)
                if match:
                    handles.add(match.group(1))
                if url.path.rstrip('/') == self.COLLECTION:
                    value = parse_qs(url.query).get('page', [''])[0]
                    if value.isdigit() and int(value) > page:
                        next_pages.add(int(value))
            if len(handles) == previous_count:
                raise ValueError('DWC collection page contained no new product links')
            if not next_pages:
                break
            page = min(next_pages)
        else:
            raise ValueError('DWC collection exceeded pagination safety limit')
        for handle in sorted(handles):
            yield from self._normalize(self.get(f'/products/{handle}.js').json(), cents=True)

    def scrape(self):
        # Validate the entire snapshot before any database updates.
        watches = list(self._bulk() if self.mode == 'bulk' else self._ajax())
        if not watches or len({w.id for w in watches}) != len(watches):
            raise ValueError('Empty or duplicate DWC variant snapshot')
        if all(w.availability == 'unknown' for w in watches):
            raise ValueError('DWC feed has no explicit variant availability')
        return watches
