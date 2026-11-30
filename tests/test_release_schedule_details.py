from dataclasses import replace
from unittest.mock import Mock
import json
import importlib
import sys

import pytest
import requests
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from config import config, SourceConfig, WhatsAppConfig
from database import Database
from models import Watch, TrackingRule
from notifier import TelegramNotifier
from priority_scheduler import PriorityScheduler
from scrapers.hmt_details import HMTAlertDetails, parse_hmt_html, parse_hmt_store_specs, store_detail_quantity, detail_url
from scrapers.hmt_official import OfficialHMTScraper
from scrapers.hmt_store import HMTStoreScraper
from tracker import Tracker, SourceRunResult
from whatsapp_notifier import WhatsAppNotifier


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('No live network during release tests')
    monkeypatch.setattr(requests.sessions.Session,'request',forbidden)


def watch(source='hmt.in',count=None):
    return Watch.create(id='123',source=source,name='HMT Test',product_url='https://www.hmtwatches.in/product-123-test',
                        image_url='https://example.invalid/watch.jpg',in_stock=True,stock_count=count)


def test_source_intervals_are_independent_and_legacy_minutes_not_reused(tmp_path):
    db=Database(tmp_path/'db'); db.set_setting('scrape_interval_minutes','1')
    cfg=replace(config,scrape_interval_seconds=30,dwc_interval_seconds=900,
                sources=(*config.sources,SourceConfig(name='dwc',base_url='https://delhiwatchcompany.com',enabled=True)))
    sched=PriorityScheduler(Tracker(db,tracker_config=cfg),database=db,interval_seconds=30)
    assert {k:w._get_interval_seconds() for k,w in sched.workers.items()}=={'hmt.in':30,'hmt.store':30,'dwc':900}
    db.set_setting('dwc_interval_seconds','300'); db.set_setting('hmt_interval_seconds','45')
    assert {k:w._get_interval_seconds() for k,w in sched.workers.items()}=={'hmt.in':45,'hmt.store':45,'dwc':300}
    db.set_setting('dwc_interval_seconds','5'); db.set_setting('hmt_interval_seconds','1')
    assert {k:w._get_interval_seconds() for k,w in sched.workers.items()}=={'hmt.in':30,'hmt.store':30,'dwc':300}


def test_runtime_settings_api_auth_validation_and_save(tmp_path,monkeypatch):
    import config as module
    from auth import AuthStore
    monkeypatch.setattr(module,'config',replace(config,database_path=str(tmp_path/'api.db'),scrape_interval_seconds=30,dwc_interval_seconds=900))
    monkeypatch.delitem(sys.modules,'app',raising=False)
    a=importlib.import_module('app')
    try:
        origin='https://34.10.110.32'; c=TestClient(a.app,base_url=origin,follow_redirects=False)
        store=AuthStore(tmp_path/'hmt_auth.db'); pw='test password long enough'; store.set_user('admin',pw)
        payload={'hmt_interval_seconds':30,'dwc_interval_seconds':300,'night_mode_enabled':False,
                 'night_mode_start':'23:30','night_mode_end':'07:30','timezone':'Asia/Kolkata'}
        headers={'Origin':origin}
        assert c.put('/api/settings/runtime',json=payload,headers=headers).status_code==401
        assert c.post('/login',data={'username':'admin','password':pw},headers=headers).status_code==303
        assert c.get('/api/config').json()['dwc_interval_seconds']==900
        assert c.put('/api/settings/runtime',json=payload,headers=headers).status_code==200
        assert c.get('/api/config').json()['dwc_interval_seconds']==300
        for bad in [dict(payload,dwc_interval_seconds=299),dict(payload,hmt_interval_seconds=29),dict(payload,hmt_interval_seconds=True),dict(payload,dwc_interval_seconds=300.5)]:
            assert c.put('/api/settings/runtime',json=bad,headers=headers).status_code==400
        assert a.db.get_setting('hmt_interval_seconds')=='30'
        assert a.db.get_setting('dwc_interval_seconds')=='300'
    finally:
        sys.modules.pop('app',None)


@pytest.mark.parametrize('value',[1,12,27])
def test_official_quick_view_count_not_inventory(value):
    scraper=OfficialHMTScraper(config.sources[0])
    card=BeautifulSoup(f'<div><button prodQty="{value}" onclick="add_cart(1,1)"></button></div>','html.parser').div
    assert scraper._parse_stock(card)==(True,None)


def test_explicit_labels_only_and_conflicting_sizes():
    fixture='<li>Case width (3H-9H)</li><p>33.3 mm</p><li>Strap Width</li><p>18 mm</p><input max="12" prodQty="12"><p>Warranty Period: 12 Months</p>'
    assert parse_hmt_html(fixture)=={'case_width_mm':33.3,'strap_width_mm':18.0}
    assert parse_hmt_html('<tr><td>Lug width</td><td>20 mm</td></tr><p>Total stock: 7</p>')=={'lug_width_mm':20.0,'stock_count':7}
    assert 'case_width_mm' not in parse_hmt_html(fixture+'<p>Case width: 39 mm</p>')
    assert parse_hmt_store_specs({'attributes':{'caseWidth':'40 mm'},'features':[{'label':'Lug width','value':'20 mm'}]})=={'case_width_mm':40.0,'lug_width_mm':20.0}


def test_store_bulk_twelve_is_not_exact_but_other_quantities_preserved():
    scraper=HMTStoreScraper(base_url='https://www.hmtwatches.store')
    p={'primaryProductId':'123','name':'Test','currentStock':12,'additionalAttributes':{'isOOS':False}}
    w=scraper._parse_product(p)
    assert w.in_stock and w.stock_count is None
    p['currentStock']=7
    w=scraper._parse_product(p)
    assert w.in_stock and w.stock_count==7


@pytest.mark.parametrize('quantities,expected', [([3,4],7),([12],12),([3,None],None),([2.5],None),([3,0],3)])
def test_store_detail_requires_complete_variant_quantities(quantities,expected):
    data={'variantsInfo':[{'attributes':{'quantity':q}} for q in quantities]}
    assert store_detail_quantity(data)==expected


def test_enrichment_snapshot_shared_by_both_notifiers(tmp_path):
    settings=WhatsAppConfig(enabled=True,api_key='fake',channel_id='123@newsletter')
    db=Database(tmp_path/'test.db',whatsapp_target=settings.target)
    details=HMTAlertDetails(); details.fetch=Mock(return_value={'case_width_mm':33.3,'lug_width_mm':18.0,'stock_count':7})
    tracker=Tracker(db); tracker.alert_enricher=details
    w=watch(); r=SourceRunResult(source='hmt.in')
    tracker._process_watch(w,is_new=True,rules=[TrackingRule(id='r',name='all')],seed_only=False,result=r,alert_callback=None)
    alert=db.get_alerts()[0]
    snap=Watch.from_dict(json.loads(alert['snapshot']))
    assert snap.stock_count==7 and snap.stock_count_source=='detail'
    tg=TelegramNotifier(db,bot_token='fake',chat_id='fake'); wa=WhatsAppNotifier(db,settings)
    tg._session.post=Mock(return_value=Mock(status_code=200,json=Mock(return_value={'ok':True,'result':{'message_id':1}})))
    wa._session.post=Mock(return_value=Mock(status_code=201,json=Mock(return_value={'id':'fake'})))
    assert tg.deliver_due()==wa.deliver_due()==1
    for message in [tg._session.post.call_args.kwargs['data']['caption'],wa._session.post.call_args.kwargs['json']['caption']]:
        assert 'Case width: 33.3 mm' in message and 'Lug width: 18 mm' in message and 'Total stock: 7' in message
    assert details.fetch.call_count==1


def test_failed_enrichment_does_not_block_alert_and_old_12_not_reported(tmp_path):
    db=Database(tmp_path/'db'); details=HMTAlertDetails(); details.fetch=Mock(side_effect=requests.Timeout())
    w=watch(count=12); details(w)
    assert w.in_stock and w.stock_count is None
    tg=TelegramNotifier(db,bot_token='fake',chat_id='fake')
    assert 'Total stock: Not supplied' in tg._format_watch(w,alert_type='new')
    w=watch(count=12); w.strap_width_mm=18
    msg=tg._format_watch(w,alert_type='new')
    assert 'Total stock: Not verified' in msg and 'Lug width: Not supplied (strap width: 18 mm)' in msg
    w.stock_count_source='detail'
    assert 'Total stock: 12' in tg._format_watch(w,alert_type='new')


def test_detail_fetch_budget_and_no_cached_stock():
    details=HMTAlertDetails(); details.fetch=Mock(return_value={'case_width_mm':36,'stock_count':9})
    for i in range(6):
        w=watch(); w.id=str(i); details(w)
        if i>=4: assert w.stock_count is None
    assert details.fetch.call_count==4
    w=watch(); w.id='0'; details(w)
    assert w.case_width_mm==36 and w.stock_count is None


def test_detail_urls_are_allowlisted():
    w=watch(); w.product_url='https://www.hmtwatches.in.evil.invalid/product-123-test'
    with pytest.raises(ValueError): detail_url(w,48236)
    w=watch('hmt.store'); assert detail_url(w,48236)=='https://api.smartbiz.in/stores/48236/v2/catalog/123'


def test_dwc_without_image_still_telegram_only(tmp_path):
    db=Database(tmp_path/'db',whatsapp_target=('default','123@newsletter'))
    w=watch('dwc'); w.image_url=None; w.id='dwc:123'; db.save_watch(w); db.create_alert(watch=w,alert_type='new')
    tg=TelegramNotifier(db,bot_token='fake',chat_id='fake')
    tg._session.post=Mock(return_value=Mock(status_code=200,json=Mock(return_value={'ok':True,'result':{'message_id':1}})))
    assert tg.deliver_due()==1 and tg._session.post.call_args.args[0].endswith('/sendMessage')
    assert db.get_alerts()[0]['whatsapp_status']=='skipped'
