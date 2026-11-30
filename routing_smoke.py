"""Offline release check: temporary DB, mocked transports, no app startup or credentials."""
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import Mock, patch
from config import WhatsAppConfig
from database import Database
from models import Watch
from notifier import TelegramNotifier
from whatsapp_notifier import WhatsAppNotifier
from source_profiles import PROFILES
from scheduler import read_interval
from scrapers.hmt_details import parse_hmt_html
from scrapers.smartbiz_item import item_detail


def main():
    def no_network(*args, **kwargs):
        raise RuntimeError('Unexpected live HTTP call in offline smoke test')
    with TemporaryDirectory() as temp, patch('requests.sessions.Session.request', side_effect=no_network):
        settings = WhatsAppConfig(enabled=True, api_key='fake', channel_id='123@newsletter')
        db = Database(Path(temp)/'defaults.db', whatsapp_target=settings.target)
        expected = {'hmt.in': {'telegram':True,'whatsapp':True}, 'hmt.store': {'telegram':True,'whatsapp':True}, 'dwc': {'telegram':True,'whatsapp':False}}
        assert db.notification_routes() == expected
        for source in PROFILES:
            for tg_on, wa_on in ((True,True),(True,False),(False,True),(False,False)):
                db = Database(Path(temp)/f'{source}-{tg_on}-{wa_on}.db', whatsapp_target=settings.target)
                routes = db.notification_routes(); routes[source] = {'telegram':tg_on,'whatsapp':wa_on}
                db.save_notification_routes(routes)
                requested_wa = wa_on
                wa_on = wa_on and source != "dwc"
                w = Watch.create(id=source+':TEST',source=source,name='OFFLINE TEST',product_url='https://example.invalid/watch',image_url='https://example.invalid/watch.jpg',in_stock=True)
                db.save_watch(w); aid=db.create_alert(watch=w,alert_type='new')
                tg=TelegramNotifier(db,bot_token='fake',chat_id='fake'); wa=WhatsAppNotifier(db,settings)
                tg._session.post=Mock(return_value=Mock(status_code=200,json=Mock(return_value={'ok':True,'result':{'message_id':1}})))
                wa._session.post=Mock(return_value=Mock(status_code=201,json=Mock(return_value={'id':'fake'})))
                assert tg.deliver_due()==int(tg_on) and wa.deliver_due()==int(wa_on)
                assert tg._session.post.call_count==int(tg_on) and wa._session.post.call_count==int(wa_on)
                row=db.get_alerts()[0]; assert row['id']==aid
                assert row['status']==('sent' if tg_on else 'skipped')
                assert row['whatsapp_status']==('sent' if wa_on else 'skipped')
                print(f'PASS {source:9} Telegram={tg_on} WhatsApp={wa_on} (requested {requested_wa})')
        print('PASS safe defaults; 12/12 routing combinations.')
        db.set_setting('scrape_interval_minutes','1')
        assert read_interval(db,'hmt.in',30)==30 and read_interval(db,'dwc',900)==900
        db.set_setting('dwc_interval_seconds','300')
        assert read_interval(db,'hmt.store',30)==30 and read_interval(db,'dwc',900)==300
        assert parse_hmt_html('<li>Case width (3H-9H)</li><p>33.3 mm</p><li>Lug width</li><p>18 mm</p><input prodqty="12">')=={'case_width_mm':33.3,'lug_width_mm':18.0}
        commando = {"sku": "C", "variantAttributes": {"buyingOptions": {"singlePurchase": {
            "availability": {"inStock": False, "isBuyable": False, "isLimitedStock": False}
        }}}}
        assert item_detail({"variantsDetails": [commando]}, "C")[:2] == (False, None)
        w=Watch.create(id='hmt.in:CHECK',source='hmt.in',name='OFFLINE TEST',product_url='https://example.invalid/watch',in_stock=True,stock_count=12,case_width_mm=33.3,lug_width_mm=18)
        tg=TelegramNotifier(db,bot_token='fake',chat_id='fake')
        text=tg._format_watch(w,alert_type='new')
        assert 'Total stock: Not verified' in text and 'Case width: 33.3 mm' in text and 'Lug width: 18 mm' in text
        print('PASS independent intervals, dimension parsing and unverified stock suppression. No real notifications sent.')


if __name__=='__main__':
    main()
