"""Read-only one-product diagnostic; no database, cart or notification operations."""
import argparse
import json
from models import Watch
from config import config
from scrapers.hmt_details import HMTAlertDetails


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='source', required=True)
    official = sub.add_parser('hmt.in')
    official.add_argument('url', help='Official HTTPS product page URL')
    store = sub.add_parser('hmt.store')
    store.add_argument('product_id', help='SmartBiz product ID, not the whole URL')
    args = p.parse_args()
    w = Watch.create(id=getattr(args,'product_id','probe'),source=args.source,name='Diagnostic',
                     product_url=getattr(args,'url',''),in_stock=True)
    try:
        fields = HMTAlertDetails(config.store_shop_id).fetch(w, diagnostic=True)
    except Exception as exc:
        p.exit(1, f'Read-only product detail request failed: {type(exc).__name__}: {exc}\n')
    print(json.dumps({'source':args.source,'fields':fields,
                      'note':'Missing values were not supplied or could not be verified. No alerts sent.'}, indent=2))

if __name__ == '__main__':
    main()
