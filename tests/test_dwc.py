from dataclasses import replace
from unittest.mock import Mock
import pytest
from config import config, SourceConfig, load_config
from database import Database
from models import Watch
from priority_scheduler import PriorityTracker, PriorityScheduler
from scrapers.dwc import DWCScraper
from tracker import SourceRunResult


def sample(available=True):
    return {'handle':'dwc-havelock','title':'DWC Havelock (8215)', 'variants':[
        {'id':44867702816917,'title':'Blue','available':available,'price':'9999.00','image_id':1},
        {'id':44867702816918,'title':'Black','available':False,'price':'10999.00'}],
        'images':[{'id':1,'src':'https://cdn.shopify.com/blue.jpg'}]}


def scraper(mode='bulk'):
    return DWCScraper(base_url='https://delhiwatchcompany.com',mode=mode)


def test_variant_availability_and_identity():
    s = scraper(); s.get = Mock(); s.get.return_value.json.return_value = {'products':[sample()]}
    a,b = s.scrape()
    assert a.id == 'dwc:44867702816917' and b.id != a.id
    assert a.in_stock and not b.in_stock and a.stock_count is None
    assert a.price == 9999 and a.image_url.endswith('/blue.jpg')
    assert a.product_url.endswith('?variant=44867702816917')
    assert 'Blue' in a.name


def test_paginated_bulk():
    s = scraper(); s.PAGE_SIZE = 1
    s.get = Mock(); second = sample(); second['handle']='other'; second['variants']=[{'id':2,'available':True}]
    s.get.side_effect = [Mock(json=Mock(return_value={'products':v})) for v in ([sample()],[second],[])]
    assert len(s.scrape()) == 3
    assert s.get.call_count == 3


def test_ajax_discovery_and_minor_units():
    s = scraper('ajax'); p=sample(); p['variants'][0]['price']=999900
    s.get=Mock(side_effect=[Mock(text='<a href="/collections/mens-watches/products/dwc-havelock">Watch</a>'),Mock(json=Mock(return_value=p))])
    assert s.scrape()[0].price == 9999


@pytest.mark.parametrize('payload',[{}, {'products':[]}, {'products':[{'handle':'a','title':'X','variants':[]}]}])
def test_bad_feed_rejected(payload):
    s=scraper(); s.get=Mock(); s.get.return_value.json.return_value=payload
    with pytest.raises(ValueError): s.scrape()


def test_unknown_is_not_out_of_stock():
    s=scraper(); p=sample(); del p['variants'][0]['available']; assert s._normalize(p)[0].availability=='unknown'


def test_all_variants_queue_without_rules_and_no_duplicates(tmp_path):
    db=Database(tmp_path/'test.db',whatsapp_target=('s','123@newsletter'))
    t=PriorityTracker(db); t.mode='priority'; s=scraper()
    def observe(available):
        w=s._normalize(sample(available))[0]; r=SourceRunResult(source='dwc')
        t._process_watch(w,is_new=not db.watch_exists(w.id),rules=[],seed_only=False,result=r,alert_callback=None)
        return r.alerts_created
    assert observe(False)==0
    assert observe(True)==1
    assert observe(True)==0
    assert observe(False)==1
    assert observe(True)==1
    rows=db.get_alerts(); assert len(rows)==3
    assert [r['alert_type'] for r in rows].count('back_in_stock')==2
    assert [r['alert_type'] for r in rows].count('out_of_stock')==1
    assert all(r['whatsapp_status']=='skipped' and r['status']=='pending' for r in rows)


def test_first_seen_policy(tmp_path):
    db=Database(tmp_path/'test.db'); t=PriorityTracker(db,tracker_config=replace(config,dwc_alert_on_first_seen=False)); t.mode='priority'
    w=scraper()._normalize(sample())[0]; r=SourceRunResult(source='dwc')
    t._process_watch(w,is_new=True,rules=[],seed_only=True,result=r,alert_callback=None)
    assert db.watch_exists(w.id) and r.alerts_created==0


def test_first_seen_available_alerts(tmp_path):
    db=Database(tmp_path/'test.db'); t=PriorityTracker(db); t.mode='priority'
    w=scraper()._normalize(sample())[0]; r=SourceRunResult(source='dwc')
    t._process_watch(w,is_new=True,rules=[],seed_only=True,result=r,alert_callback=None)
    assert r.alerts_created==1


def test_failure_does_not_rewrite_stock(tmp_path):
    db=Database(tmp_path/'test.db'); t=PriorityTracker(db); t.mode='priority'
    w=scraper()._normalize(sample())[0]; db.save_watch(w)
    t._scrape_source=Mock(side_effect=RuntimeError('HTTP 429'))
    r=t._run_source('dwc',rules=[],seed_only=False,alert_callback=None)
    assert not r.success and db.get_watch(w.id).in_stock and not db.get_alerts()


def test_dwc_source_opt_in(monkeypatch,tmp_path):
    monkeypatch.setenv('DWC_ENABLED','true'); monkeypatch.setenv('DWC_FETCH_MODE','ajax')
    c=load_config(); db=Database(tmp_path/'test.db'); scheduler=PriorityScheduler(PriorityTracker(db,tracker_config=c),database=db,interval_seconds=60)
    assert 'dwc' in scheduler.workers
    assert scheduler.workers['dwc']._get_interval_seconds()>=300
