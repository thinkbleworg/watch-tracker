"""Bounded, read-only HMT alert enrichment. No cart calls or guessed inventory."""
from __future__ import annotations

import logging
import math
import re
import threading
import time
from collections import defaultdict, deque
from urllib.parse import quote, urlsplit

import requests
from bs4 import BeautifulSoup

from scrapers.http_policy import request as paced_request

logger = logging.getLogger(__name__)

_LABELS = {
    'casewidth': 'case_width_mm', 'casewidth3h9h': 'case_width_mm',
    'casediameter': 'case_width_mm', 'casewidthmm': 'case_width_mm', 'lugwidth': 'lug_width_mm', 'lugwidthmm': 'lug_width_mm',
    'strapwidth': 'strap_width_mm', 'strapwidthmm': 'strap_width_mm', 'bandwidth': 'strap_width_mm',
    'totalstock': 'stock_count', 'availablestock': 'stock_count',
    'stockquantity': 'stock_count',
}


def _label(value):
    return _LABELS.get(re.sub(r'[^a-z0-9]', '', str(value).lower()))


def _value(field, value):
    if isinstance(value, bool):
        return None
    text = str(value).strip()
    if field == 'stock_count':
        if isinstance(value, (int,float)):
            return int(value) if math.isfinite(value) and value >= 0 and int(value) == value else None
        match = re.fullmatch(r'(\d+)\s*(?:units?|pieces?|pcs)?', text, re.I)
        return int(match.group(1)) if match else None
    match = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(?:mm|millimet(?:re|er)s?)?', text, re.I)
    if not match:
        return None
    number = float(match.group(1))
    return number if math.isfinite(number) and 5 <= number <= 100 else None


def _collect(pairs):
    candidates = defaultdict(set)
    for label, value in pairs:
        field = _label(label)
        if field:
            parsed = _value(field, value)
            if parsed is not None:
                candidates[field].add(parsed)
    # Contradictory repeated fields are not resolved by picking one arbitrarily.
    return {key: next(iter(vals)) for key, vals in candidates.items() if len(vals) == 1}


def parse_hmt_html(html):
    """Exact labels and adjacent values only, not numeric input max/prodQty."""
    soup = BeautifulSoup(html, 'html.parser')
    strings = list(soup.stripped_strings)
    # Exclude related products and quick-view templates from product specs.
    for i,text in enumerate(strings):
        if text.strip().lower() in {"related products", "product compare", "product quick view"}:
            strings = strings[:i]
            break
    pairs = []
    for i, text in enumerate(strings):
        if ':' in text:
            key, val = text.split(':', 1)
            if _label(key) and val.strip():
                pairs.append((key, val))
                continue
        if _label(text.rstrip(':')) and i + 1 < len(strings):
            pairs.append((text.rstrip(':'), strings[i+1]))
    return _collect(pairs)


def parse_hmt_store_specs(payload):
    """Read explicit JSON spec keys and label/value objects, including descriptions."""
    pairs = []
    def visit(node, depth=0):
        if depth > 12:
            return
        if isinstance(node, dict):
            label = node.get('name') or node.get('label') or node.get('key')
            if isinstance(label, str) and 'value' in node:
                pairs.append((label, node['value']))
            for k, v in node.items():
                if _label(k) and not isinstance(v, (dict, list)):
                    pairs.append((k, v))
                if isinstance(v, (dict, list)):
                    visit(v, depth+1)
                elif isinstance(v, str) and k in ('additionalAttributes', 'description', 'productDescription'):
                    # Some SmartPOS attributes are JSON-encoded strings.
                    if v.startswith(('{','[')):
                        import json
                        try:
                            visit(json.loads(v), depth+1)
                        except ValueError:
                            pass
                    elif '<' in v:
                        for field, val in parse_hmt_html(v).items():
                            pairs.append((field, val))
        elif isinstance(node, list):
            for child in node:
                visit(child, depth+1)
    visit(payload)
    # The store stock count comes from its stock API, not from spec descriptions.
    return {k:v for k,v in _collect(pairs).items() if k != 'stock_count'}


def store_detail_quantity(payload):
    """Only sum complete, explicit quantities for active variants.

    A missing, fractional, or contradictory quantity cannot establish a total.
    No assumption about purchase caps or availability from the number 12 alone.
    """
    variants = payload.get('variantsInfo') if isinstance(payload, dict) else None
    if not isinstance(variants, list) or not variants:
        return None
    total = 0
    seen = 0
    for variant in variants:
        attrs = variant.get('attributes') if isinstance(variant, dict) else None
        if not isinstance(attrs, dict):
            return None
        if attrs.get('deactivated') is True:
            continue
        seen += 1
        quantity = _value('stock_count', attrs.get('quantity'))
        buying = attrs.get('buyingOptions') or {}
        if not isinstance(buying, dict):
            return None
        purchase = buying.get('singlePurchase') or {}
        if not isinstance(purchase, dict):
            return None
        available = purchase.get('availability') or {}
        if not isinstance(available, dict):
            return None
        if quantity is None or (quantity == 0 and available.get('inStock') is True):
            return None
        if quantity > 0 and (attrs.get('oos') is True or available.get('inStock') is False):
            return None
        total += quantity
    return total if seen else None


def detail_url(watch, shop_id):
    if watch.source == 'hmt.in':
        url = urlsplit(watch.product_url)
        if (url.scheme != 'https' or url.netloc not in {'www.hmtwatches.in','hmtwatches.in'}
                or not re.fullmatch(r'/(?:product[-_][a-zA-Z0-9_-]+|product_overview|product_details)', url.path)):
            raise ValueError('Not an allowed HMT product URL')
        return watch.product_url
    if watch.source == 'hmt.store' and re.fullmatch(r'[A-Za-z0-9_-]{1,100}', watch.id):
        return f'https://api.smartbiz.in/stores/{int(shop_id)}/v2/catalog/{quote(watch.id, safe="")}'
    raise ValueError('Not an allowed HMT product identity')


class HMTAlertDetails:
    """Enrich new alert snapshots only. Bound extra I/O on the small production VM.

    Cache dimensions (never stock), at most four detail requests/source/minute.
    Failures are nonfatal and never change stock state or prevent an alert.
    """
    def __init__(self, shop_id=48236):
        self.shop_id = shop_id
        self.lock = threading.Lock()
        self.cache = {}
        self.calls = defaultdict(deque)

    def fetch(self, watch, *, diagnostic=False):
        url = detail_url(watch, self.shop_id)
        with requests.Session() as session:
            response = paced_request(session, 'GET', url, timeout=(3, 5), retries=1,
                                      allow_redirects=False,
                                      headers=({'Accept':'application/json','Referer':'https://www.hmtwatches.store/'} if watch.source == 'hmt.store' else {'Accept':'text/html'}))
            if response.status_code != 200:
                raise ValueError(f'Unexpected detail status {response.status_code}')
            if watch.source == 'hmt.store':
                payload = response.json()
                specs = parse_hmt_store_specs(payload)
                quantity = store_detail_quantity(payload)
                if quantity is not None:
                    specs['stock_count'] = quantity
                if diagnostic:
                    variants = payload.get('variantsInfo') or []
                    specs['_stock_fields'] = [{'quantity': a.get('quantity'), 'oos': a.get('oos'), 'deactivated': a.get('deactivated'),
                         'availability': ((a.get('buyingOptions') or {}).get('singlePurchase') or {}).get('availability')}
                        for v in variants if isinstance(v,dict) and isinstance(a := v.get('attributes'),dict)]
                return specs
            specs = parse_hmt_html(response.text)
            if diagnostic:
                soup = BeautifulSoup(response.text, 'html.parser')
                specs['_purchase_control_attributes'] = [{k: e.get(k) for k in ('prodqty','max','min','name') if e.has_attr(k)}
                    for e in soup.select('[prodqty], input[max]')][:30]
            return specs

    def __call__(self, watch):
        if watch.source not in ('hmt.in','hmt.store'):
            return
        now = time.monotonic()
        key = (watch.source, watch.id)
        needs_stock = watch.in_stock and (watch.stock_count is None or
                      (watch.stock_count == 12 and watch.stock_count_source is None))
        if not needs_stock and watch.case_width_mm and watch.lug_width_mm:
            return
        with self.lock:
            cached = self.cache.get(key)
            if cached and cached[0] > now:
                for field,val in cached[1].items():
                    setattr(watch, field, val)
                if not needs_stock or cached[2] > now:
                    return
            recent = self.calls[watch.source]
            while recent and recent[0] <= now - 60:
                recent.popleft()
            if len(recent) >= 4:
                return
            recent.append(now)
        try:
            fields = self.fetch(watch)
        except Exception as exc:
            logger.warning('HMT details unavailable for %s: %s', watch.id, type(exc).__name__)
            fields = {}
        stock = fields.pop('stock_count', None)
        specs = {k:v for k,v in fields.items() if k in ('case_width_mm','lug_width_mm','strap_width_mm')}
        for k,v in specs.items():
            setattr(watch,k,v)
        if watch.in_stock and stock is not None and stock > 0:
            watch.stock_count = stock
            watch.stock_count_source = 'detail'
        # An explicit zero conflicts with the recorded available event; don't
        # replace its state or invent a quantity. Never re-use prior stock counts.
        elif watch.in_stock and (stock == 0 or watch.stock_count == 12 and watch.stock_count_source is None):
            watch.stock_count = None
            watch.stock_count_source = None
        with self.lock:
            if len(self.cache) >= 2048:
                self.cache.pop(next(iter(self.cache)))
            if cached and cached[0] > now:
                specs = {**cached[1], **specs}
            self.cache[key] = (now + (86400 * 7 if specs else 600), specs, now + 60)
