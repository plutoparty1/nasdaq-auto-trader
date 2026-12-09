from __future__ import annotations
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock
from nasdaq_auto_trader.pocket_live import LiveWebService
from nasdaq_auto_trader.web import PocketHTTPServer


class CashflowHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.web=LiveWebService(Path(self.temp.name))
        self.web.import_cashflows=Mock(return_value={'imported':1})
        self.server=PocketHTTPServer(('127.0.0.1',0),self.web)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.addCleanup(self.close)
    def close(self):
        self.server.shutdown();self.server.server_close();self.thread.join(2)
    def call(self,path,payload,token=True,origin=None):
        con=http.client.HTTPConnection('127.0.0.1',self.server.server_address[1],timeout=3)
        headers={'Content-Type':'application/json'}
        if token:headers['X-Pocket-Token']=self.server.token
        if origin:headers['Origin']=origin
        try:
            con.request('POST',path,json.dumps(payload),headers)
            response=con.getresponse();return response.status,json.loads(response.read())
        finally:con.close()
    def test_reviewed_csv_beyond_general_post_limit_reaches_cashflow_service(self):
        payload={'csv':'a'*20000,'reviewed':True,'source_label':'broker'}
        self.assertEqual(self.call('/api/cashflows',payload)[0],200)
        self.web.import_cashflows.assert_called_once_with(payload)
        self.assertEqual(self.call('/api/settings',payload)[0],400)
    def test_missing_csrf_and_foreign_origin_cannot_import(self):
        self.assertEqual(self.call('/api/cashflows',{},token=False)[0],403)
        self.assertEqual(self.call('/api/cashflows',{},origin='https://evil.example')[0],403)
        self.web.import_cashflows.assert_not_called()
    def test_body_limit_and_nonfinite_json_rejected(self):
        self.assertEqual(self.call('/api/cashflows',{'csv':'x'*512001})[0],400)
        self.assertEqual(self.call('/api/cashflows',{'number':float('nan')})[0],400)
        self.web.import_cashflows.assert_not_called()


if __name__=='__main__':unittest.main()
