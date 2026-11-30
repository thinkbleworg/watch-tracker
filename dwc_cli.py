"""Read-only DWC live feed check; does not touch the database or send messages."""
import argparse
import json
from scrapers.dwc import DWCScraper


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--mode',choices=['bulk','ajax'],default='bulk')
    args=p.parse_args()
    s=DWCScraper(base_url='https://delhiwatchcompany.com',mode=args.mode,timeout=20,retries=1)
    try:
        rows=s.scrape()
        print(json.dumps({'variants':len(rows),'available':sum(w.in_stock for w in rows),'unknown':sum(w.availability=='unknown' for w in rows),'watches':[{'id':w.id,'name':w.name,'availability':w.availability,'price':w.price,'url':w.product_url} for w in rows]},indent=2,ensure_ascii=False))
    finally:
        s.session.close()

if __name__=='__main__':
    main()
