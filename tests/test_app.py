import csv
import io
import re
import tempfile
import unittest
from datetime import date
from pathlib import Path

from app import create_app, db, document_row, seed_demo, state, InputError


class InvoiceDeskTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.app=create_app({'TESTING':True,'DATABASE':str(Path(self.temp.name)/'db.sqlite')})
        self.client=self.app.test_client()
        self.client.get('/')
        with self.client.session_transaction() as s:
            self.csrf=s['_csrf']
        self.today=date.today().isoformat()
        self.post('/clients/new',name='Test client',email='demo@example.test',phone='',address='Fictional')

    def tearDown(self):
        self.temp.cleanup()

    def post(self,url,**data):
        return self.client.post(url,data={'_csrf':self.csrf,**data})

    def new_doc(self,kind='invoice',**changes):
        data={'client_id':'1','issue_date':self.today,'due_date':self.today,'note':'Test note','description':['Widget','Service'],'quantity':['2','1'],'unit_price':['150000','100000']}
        data.update(changes)
        response=self.post('/documents/new/'+kind,**data)
        return response

    def id_from(self,response):
        self.assertEqual(response.status_code,302)
        path=response.headers['Location']
        self.assertRegex(path,r'/documents/\d+$')
        return int(path.rsplit('/',1)[1])

    def row(self,doc_id):
        with self.app.app_context():
            return document_row(doc_id)

    def test_routes_and_csrf(self):
        for url in ['/', '/clients','/clients/new','/documents','/documents/new/invoice','/documents/new/quote','/export.csv']:
            response=self.client.get(url)
            self.assertEqual(response.status_code,200,url)
            self.assertEqual(response.headers['X-Frame-Options'],'DENY')
        self.assertEqual(self.client.post('/clients/new',data={'name':'No token'}).status_code,400)
        self.assertEqual(self.client.post('/clients/new',data={'name':'Bad token','_csrf':'é'}).status_code,400)
        self.assertEqual(self.client.get('/documents/999').status_code,404)
        self.assertEqual(self.client.get('/',headers={'Host':'untrusted.example'}).status_code,400)

    def test_client_edit_archive_and_document_snapshot(self):
        doc_id=self.id_from(self.new_doc())
        self.post('/clients/1/edit',name='Changed name',email='new@example.test',phone='123',address='New place')
        self.assertEqual(self.row(doc_id)['client_name'],'Test client')
        self.assertIn(b'Changed name',self.client.get('/clients').data)
        self.post('/clients/1/archive')
        self.assertEqual(self.new_doc().status_code,400)
        self.assertIn(b'Test client',self.client.get(f'/documents/{doc_id}').data)

    def test_validation_rejects_bad_documents(self):
        for changes in [
            {'unit_price':['1.5','100']},{'unit_price':['-10','1']},{'quantity':['0','1']},
            {'quantity':['1']},{'description':[]},{'issue_date':'2026-02-30'},
            {'issue_date':'2026-12-01','due_date':'2026-11-01'},
            {'unit_price':['0','0']},{'client_id':'99'},
            {'quantity':['10000','10000'],'unit_price':['1000000000','1000000000']},
        ]:
            response=self.new_doc(**changes)
            self.assertEqual(response.status_code,400,changes)
        with self.app.app_context():
            self.assertEqual(db().execute('SELECT COUNT(*) FROM documents').fetchone()[0],0)

    def test_create_and_edit_draft_correct_integer_math(self):
        doc_id=self.id_from(self.new_doc())
        self.assertEqual(self.row(doc_id)['total'],400000)
        self.assertEqual(self.client.get(f'/documents/{doc_id}/edit').status_code,200)
        response=self.post(f'/documents/{doc_id}/edit',client_id=1,issue_date=self.today,due_date=self.today,note='Revised',description=['Revised item'],quantity=['3'],unit_price=['123456'])
        self.assertEqual(self.id_from(response),doc_id)
        self.assertEqual(self.row(doc_id)['total'],370368)
        self.post(f'/documents/{doc_id}/status',status='sent')
        self.assertEqual(self.client.get(f'/documents/{doc_id}/edit').status_code,409)

    def test_payment_partial_paid_and_overpay(self):
        doc_id=self.id_from(self.new_doc())
        path=f'/documents/{doc_id}'
        self.post(path+'/payments',amount=100,paid_date=self.today,reference='DRAFT')
        self.assertEqual(self.row(doc_id)['paid'],0)
        self.post(path+'/status',status='sent')
        self.post(path+'/payments',amount=150000,paid_date=self.today,reference='PAY-1')
        self.assertEqual(self.row(doc_id)['paid'],150000)
        self.assertEqual(state(self.row(doc_id)),'partial')
        self.post(path+'/payments',amount=1,paid_date=self.today,reference='PAY-1')
        self.post(path+'/payments',amount=999999,paid_date=self.today,reference='OVER')
        self.assertEqual(self.row(doc_id)['paid'],150000)
        self.post(path+'/status',status='void')
        self.assertEqual(self.row(doc_id)['status'],'sent')
        self.post(path+'/payments',amount=250000,paid_date=self.today,reference='PAY-2')
        self.assertEqual(state(self.row(doc_id)),'paid')
        self.assertEqual(self.row(doc_id)['paid'],400000)
        self.assertIn(b'Paid',self.client.get(path).data)

    def test_void_invoice_not_counted(self):
        doc_id=self.id_from(self.new_doc())
        self.post(f'/documents/{doc_id}/status',status='sent')
        self.post(f'/documents/{doc_id}/status',status='void')
        self.assertEqual(state(self.row(doc_id)),'void')
        self.assertNotIn(b'Rp 400.000</strong>',self.client.get('/').data)

    def test_quote_convert_once(self):
        quote_id=self.id_from(self.new_doc('quote'))
        base=f'/documents/{quote_id}'
        self.post(base+'/convert',due_date=self.today)
        self.post(base+'/status',status='accepted')
        self.assertEqual(state(self.row(quote_id)),'draft')
        self.post(base+'/status',status='sent')
        self.post(base+'/status',status='accepted')
        invoice_id=self.id_from(self.post(base+'/convert',due_date=self.today))
        invoice=self.row(invoice_id)
        self.assertEqual(invoice['source_quote_id'],quote_id)
        self.assertEqual(invoice['total'],400000)
        self.assertEqual(invoice['kind'],'invoice')
        self.post(base+'/convert',due_date=self.today)
        with self.app.app_context():
            self.assertEqual(db().execute('SELECT COUNT(*) FROM documents WHERE source_quote_id=?',(quote_id,)).fetchone()[0],1)

    def test_search_print_export_and_csv_injection(self):
        self.post('/clients/1/edit',name='=1+1',email='demo@example.test',phone='',address='Fictional')
        doc_id=self.id_from(self.new_doc())
        number=f'INV-{doc_id:05d}'
        self.assertIn(number.encode(),self.client.get('/documents?q='+number).data)
        self.assertNotIn(number.encode(),self.client.get('/documents?kind=quote').data)
        response=self.client.get(f'/documents/{doc_id}/print')
        self.assertEqual(response.status_code,200)
        self.assertIn(b'Print or Save PDF',response.data)
        self.assertIn(b'Rp 400.000',response.data)
        data=self.client.get('/export.csv')
        self.assertIn('attachment',data.headers['Content-Disposition'])
        rows=list(csv.reader(io.StringIO(data.data.decode())))
        self.assertEqual(rows[1][2],"'=1+1")
        self.assertEqual(rows[1][6],'400000')

    def test_dashboard_summaries(self):
        a=self.id_from(self.new_doc())
        b=self.id_from(self.new_doc('quote'))
        self.post(f'/documents/{a}/status',status='sent')
        self.post(f'/documents/{a}/payments',amount=100000,paid_date=self.today,reference='summary')
        self.post(f'/documents/{b}/status',status='sent')
        page=self.client.get('/').data
        self.assertIn(b'Rp 300.000</strong>',page)
        self.assertIn(b'Rp 100.000</strong>',page)
        self.assertIn(b'Rp 400.000</strong>',page)

    def test_business_profile_snapshot(self):
        self.assertEqual(self.client.get('/settings').status_code,200)
        self.post('/settings',name='Fictional Vendor',email='vendor@example.test',address='Sample location')
        a=self.id_from(self.new_doc())
        self.post('/settings',name='Replacement Vendor',email='',address='')
        b=self.id_from(self.new_doc())
        self.assertEqual(self.row(a)['seller_name'],'Fictional Vendor')
        self.assertEqual(self.row(b)['seller_name'],'Replacement Vendor')
        self.assertIn(b'Fictional Vendor',self.client.get(f'/documents/{a}/print').data)

    def test_seed_new_database_only(self):
        with self.app.app_context():
            with self.assertRaises(InputError):
                seed_demo()
        with tempfile.TemporaryDirectory() as td:
            other=create_app({'TESTING':True,'DATABASE':str(Path(td)/'empty.db')})
            with other.app_context():
                seed_demo()
                self.assertEqual(db().execute('SELECT COUNT(*) FROM clients').fetchone()[0],3)
                self.assertEqual(db().execute('SELECT COUNT(*) FROM documents').fetchone()[0],3)
                self.assertEqual(db().execute('SELECT SUM(amount) FROM payments').fetchone()[0],550000)
                with self.assertRaises(InputError):seed_demo()


if __name__=='__main__':unittest.main()
