from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
import importlib
import sys

import pytest
import requests
from fastapi.testclient import TestClient

from config import config, WhatsAppConfig
from database import Database
from models import Watch, TrackingRule
from notifier import TelegramNotifier
from tracker import Tracker, SourceRunResult
from whatsapp_notifier import WhatsAppNotifier
from source_profiles import PROFILES


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('Live network forbidden in source-routing tests')
    monkeypatch.setattr(requests.sessions.Session, 'request', forbidden)


@pytest.fixture
def setup(tmp_path):
    settings = WhatsAppConfig(enabled=True, api_key='mock-key', channel_id='123@newsletter')
    db = Database(tmp_path/'routing.db', whatsapp_target=settings.target)
    tg = TelegramNotifier(db, bot_token='mock-token', chat_id='mock-chat')
    tg._session.post = Mock(return_value=Mock(status_code=200, json=Mock(return_value={'ok':True,'result':{'message_id':1}})))
    wa = WhatsAppNotifier(db, settings)
    wa._session.post = Mock(return_value=Mock(status_code=201, json=Mock(return_value={'id':'mock-post'})))
    return db,tg,wa


def watch(source='dwc', state='available', price=1000):
    return Watch.create(id=source+':1', source=source, name='Test Watch', product_url='https://example.com/watch',
                        image_url='https://example.com/watch.jpg', in_stock=state=='available', availability=state,
                        stock_count=None if source=='dwc' else (5 if state=='available' else 0), price=price)


def enqueue(db,source='dwc',kind='new'):
    w=watch(source); db.save_watch(w); return db.create_alert(watch=w,alert_type=kind)


def row(db, aid):
    with db.connection() as c:
        return dict(c.execute('SELECT * FROM alerts WHERE id=?',(aid,)).fetchone())


@pytest.mark.parametrize('source',list(PROFILES))
@pytest.mark.parametrize('tg_on,wa_on',[(True,True),(True,False),(False,True),(False,False)])
def test_matrix_real_workers_mocked_transport(setup,source,tg_on,wa_on):
    db,tg,wa=setup
    routes=db.notification_routes(); routes[source]={'telegram':tg_on,'whatsapp':wa_on}; db.save_notification_routes(routes)
    wa_on = wa_on and source != "dwc"
    routes[source]["whatsapp"] = wa_on
    aid=enqueue(db,source)
    assert tg.deliver_due()==int(tg_on)
    assert wa.deliver_due()==int(wa_on)
    assert tg._session.post.call_count==int(tg_on)
    assert wa._session.post.call_count==int(wa_on)
    r=row(db,aid)
    assert r['status']==('sent' if tg_on else 'skipped')
    assert r['whatsapp_status']==('sent' if wa_on else 'skipped')
    assert db.notification_routes()[source]==routes[source]


def test_defaults_no_dwc_whatsapp_and_no_historical_replay(setup):
    db,tg,wa=setup
    ids=[enqueue(db,s) for s in PROFILES]
    assert [row(db,i)['whatsapp_status'] for i in ids]==['pending','pending','skipped']
    routes=db.notification_routes(); routes['dwc']['whatsapp']=True; db.save_notification_routes(routes)
    assert row(db,ids[2])['whatsapp_status']=='skipped'
    assert row(db,enqueue(db))['whatsapp_status']=='skipped'
    routes['dwc']['whatsapp']=False
    assert Database(db.path).notification_routes()==routes


def test_disabling_cancels_unsent_preserves_history_and_prevents_retry(setup):
    db,tg,wa=setup
    old=enqueue(db,'hmt.in'); tg.deliver_due(); wa.deliver_due()
    pending=enqueue(db,'hmt.in'); uncertain=enqueue(db,'hmt.in')
    with db.connection() as c:
        c.execute("UPDATE alerts SET whatsapp_status='uncertain' WHERE id=?",(uncertain,))
    routes=db.notification_routes(); routes['hmt.in']={'telegram':False,'whatsapp':False}; db.save_notification_routes(routes)
    assert row(db,old)['status']==row(db,old)['whatsapp_status']=='sent'
    assert row(db,pending)['status']==row(db,pending)['whatsapp_status']=='skipped'
    assert row(db,uncertain)['whatsapp_status']=='uncertain'
    assert not wa.retry(uncertain)
    assert tg.retry_pending_alerts()['attempted']==0
    routes['hmt.in']={'telegram':True,'whatsapp':True}; db.save_notification_routes(routes)
    assert row(db,pending)['whatsapp_status']=='skipped'
    assert tg._session.post.call_count==wa._session.post.call_count==1


def test_claim_guard_for_legacy_dwc_pending(setup):
    db,tg,wa=setup; aid=enqueue(db)
    with db.connection() as c:
        c.execute("UPDATE alerts SET whatsapp_status='pending',whatsapp_session=?,whatsapp_channel_id=? WHERE id=?",(*wa.settings.target,aid))
    assert wa.deliver_due()==0
    wa._session.post.assert_not_called()
    assert row(db,aid)['whatsapp_status']=='skipped'


@pytest.mark.parametrize('kind',['coming_soon','price_changed','repeat','tracked'])
def test_unsupported_dwc_event_never_queued(setup,kind):
    db,tg,wa=setup; routes=db.notification_routes(); routes['dwc']['whatsapp']=True; db.save_notification_routes(routes)
    aid=enqueue(db,kind=kind)
    assert row(db,aid)['status']==row(db,aid)['whatsapp_status']=='skipped'
    assert tg.deliver_due()==wa.deliver_due()==0


def test_dwc_event_settings_and_hmt_rules_are_separate(setup):
    db,tg,wa=setup; tracker=Tracker(db)
    rule=TrackingRule(id='all-hmt',name='All HMT',minimum_stock=0)
    db.save_tracking_rule(rule)
    def observe(state,price=1000):
        w=watch(state=state,price=price); r=SourceRunResult(source='dwc')
        tracker._process_watch(w,is_new=not db.watch_exists(w.id),rules=[rule],seed_only=False,result=r,alert_callback=None)
        return r.alerts_created
    db.set_setting('alert_back_in_stock','false'); db.set_setting('alert_out_of_stock','false'); db.set_setting('alert_price_changes','true')
    assert observe('available')==1
    assert observe('available',2000)==0
    assert observe('unknown')==0
    assert db.get_watch('dwc:1').in_stock
    assert observe('out_of_stock')==1
    assert observe('available')==1
    db.set_setting('dwc_alert_out_of_stock','false')
    assert observe('out_of_stock')==0
    assert not rule.matches(watch())
    assert not tracker.preview_matches(watch())
    assert tracker.activate_tracking_rule(rule)==0
    assert all(r['whatsapp_status']=='skipped' for r in db.get_alerts())


def test_wa_only_hmt_repeat_uses_confirmed_wa_delivery(setup):
    db,tg,wa=setup; routes=db.notification_routes(); routes['hmt.in']['telegram']=False; db.save_notification_routes(routes)
    tracker=Tracker(db,tracker_config=replace(config,alert_repeat_enabled=True,alert_repeat_interval_minutes=1))
    aid=enqueue(db,'hmt.in'); w=watch('hmt.in')
    assert not tracker._repeat_alert_due(w)
    assert wa.deliver_due()==1
    with db.connection() as c:
        c.execute('UPDATE alerts SET whatsapp_sent_at=? WHERE id=?',((datetime.now(timezone.utc)-timedelta(minutes=5)).isoformat(),aid))
    assert tracker._repeat_alert_due(w)
    enqueue(db,'hmt.in','repeat')
    assert not tracker._repeat_alert_due(w)


@pytest.mark.parametrize('bad',[{}, {'dwc':{'telegram':True,'whatsapp':False}},None])
def test_invalid_routes_no_partial_save(setup,bad):
    db,*_=setup; before=db.notification_routes()
    with pytest.raises(ValueError): db.save_notification_routes(bad)
    assert db.notification_routes()==before


def test_real_app_auth_routes_brand_filter_and_hmt_rule_rejection(tmp_path,monkeypatch):
    import config as module
    from auth import AuthStore
    monkeypatch.setattr(module,'config',replace(config,database_path=str(tmp_path/'api.db')))
    monkeypatch.delitem(sys.modules,'app',raising=False)
    a=importlib.import_module('app')
    try:
        for s in PROFILES: a.db.save_watch(watch(s))
        store=AuthStore(tmp_path/'hmt_auth.db'); password='test password long enough'; store.set_user('admin',password); store.set_user('viewer',password,'viewer')
        origin='https://34.10.110.32'; c=TestClient(a.app,base_url=origin,follow_redirects=False)
        routes=a.db.notification_routes()
        assert c.put('/api/settings/notification-routes',json=routes,headers={'Origin':origin}).status_code==401
        assert c.post('/login',data={'username':'viewer','password':password},headers={'Origin':origin}).status_code==303
        assert c.put('/api/settings/notification-routes',json=routes,headers={'Origin':origin}).status_code==403
        assert c.post('/logout',headers={'Origin':origin}).status_code==303
        assert c.post('/login',data={'username':'admin','password':password},headers={'Origin':origin}).status_code==303
        assert c.put('/api/settings/notification-routes',json=routes).status_code==403
        assert c.put('/api/settings/notification-routes',json=routes,headers={'Origin':origin}).status_code==200
        assert c.get('/api/config').json()['notification_routes']==routes
        assert c.put('/api/settings/dwc-alerts',json={'new':False,'back_in_stock':True,'out_of_stock':True},headers={'Origin':origin}).status_code==200
        assert c.get('/api/config').json()['dwc_alerts']['new'] is False
        assert c.get('/api/watches?brand=HMT').json()['total']==2
        assert c.get('/api/watches?brand=DWC').json()['watches'][0]['source']=='dwc'
        assert c.get('/api/watches?brand=DWC&source=hmt.in').json()['total']==0
        assert c.post('/api/tracking',json={'name':'DWC','source':'dwc'},headers={'Origin':origin}).status_code==422
        assert c.post('/api/tracking',json={'name':'DWC','product_ids':['dwc:1']},headers={'Origin':origin}).status_code==422
        assert 'Watch Tracker' in c.get('/').text
        assert 'Notification routing by source' in c.get('/settings').text
    finally:
        sys.modules.pop('app',None)
