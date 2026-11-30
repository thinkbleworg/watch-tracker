"""Read stock for the requested SmartBiz storefront SKU."""
import math
import re
from urllib.parse import quote


def item_url(shop_id, sku):
    if not isinstance(sku, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', sku):
        raise ValueError("Invalid SmartBiz SKU")
    return f"https://api.smartbiz.in/stores/{int(shop_id)}/v1/catalog/items/{quote(sku, safe='')}"


def item_detail(payload, sku):
    variants = payload.get("variantsDetails") if isinstance(payload, dict) else None
    if not isinstance(variants, list):
        raise ValueError("SmartBiz response has no variantsDetails")
    matches = [v for v in variants if isinstance(v, dict) and v.get("sku") == sku]
    if len(matches) != 1:
        raise ValueError("SmartBiz response has no unique match for the requested SKU")
    variant = matches[0]
    attrs = variant.get("variantAttributes")
    if not isinstance(attrs, dict):
        raise ValueError("Missing SmartBiz variant attributes")
    availability = attrs
    for key in ("buyingOptions", "singlePurchase", "availability"):
        availability = availability.get(key)
        if not isinstance(availability, dict):
            raise ValueError("Missing SmartBiz SKU availability")
    in_stock = availability.get("inStock")
    if not isinstance(in_stock, bool) or (in_stock and attrs.get("deactivated") is True):
        raise ValueError("Ambiguous SmartBiz SKU availability")
    quantity = availability.get("currentStock")
    if type(quantity) is float and math.isfinite(quantity) and quantity.is_integer():
        quantity = int(quantity)
    if type(quantity) is not int or quantity < 0 or (quantity > 0) != in_stock:
        quantity = None
    scoped = {**payload, "variantsDetails": [variant]}
    return in_stock, quantity, scoped, availability
