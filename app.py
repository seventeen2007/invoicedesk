"""InvoiceDesk: a local-first invoice and quote manager for small businesses."""
from __future__ import annotations

import csv
import hmac
import io
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from flask import (
    Flask, abort, current_app, flash, g, make_response, redirect,
    render_template, request, session, url_for,
)

MAX_UNIT = 1_000_000_000
MAX_QTY = 10_000
MAX_LINES = 30
MAX_DOC = 10_000_000_000
STATUSES = {'quote': {'draft', 'sent', 'accepted', 'rejected'}, 'invoice': {'draft', 'sent', 'void'}}


class InputError(ValueError):
    """Safe validation error to display to the user."""


def whole_int(value, label, lo, hi):
    value = str(value).strip()
    if not re.fullmatch(r'[0-9]{1,20}', value):
        raise InputError(f'{label} must be a whole number.')
    number = int(value)
    if not lo <= number <= hi:
        raise InputError(f'{label} must be between {lo:,} and {hi:,}.')
    return number


def text_value(value, label, max_len, required=False):
    text = str(value or '').strip()
    if (required and not text) or len(text) > max_len:
        raise InputError(f'{label} must contain {"1–" if required else "at most "}{max_len} characters.')
    return text


def valid_date(value, label):
    try:
        value = str(value)
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
            raise ValueError
        return date.fromisoformat(value)
    except ValueError:
        raise InputError(f'{label} must be a valid date.') from None


def connect():
    db = sqlite3.connect(current_app.config['DATABASE'], timeout=5)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('PRAGMA busy_timeout=5000')
    return db


def db():
    if 'database' not in g:
        g.database = connect()
    return g.database


@contextmanager
def transaction():
    connection = db()
    try:
        connection.execute('BEGIN IMMEDIATE')
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


SCHEMA = """
CREATE TABLE IF NOT EXISTS business_profile (
 id INTEGER PRIMARY KEY CHECK(id=1), name TEXT NOT NULL, email TEXT NOT NULL DEFAULT '', address TEXT NOT NULL DEFAULT ''
);
INSERT OR IGNORE INTO business_profile(id,name,email,address) VALUES(1,'Your business','','');
CREATE TABLE IF NOT EXISTS clients (
 id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL DEFAULT '',
 phone TEXT NOT NULL DEFAULT '', address TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1))
);
CREATE TABLE IF NOT EXISTS documents (
 id INTEGER PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('quote','invoice')),
 client_id INTEGER NOT NULL REFERENCES clients(id), status TEXT NOT NULL,
 issue_date TEXT NOT NULL, due_date TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
 client_name TEXT NOT NULL, client_email TEXT NOT NULL, client_address TEXT NOT NULL,
 seller_name TEXT NOT NULL, seller_email TEXT NOT NULL, seller_address TEXT NOT NULL,
 source_quote_id INTEGER UNIQUE REFERENCES documents(id),
 CHECK(due_date >= issue_date),
 CHECK((kind='quote' AND status IN ('draft','sent','accepted','rejected') AND source_quote_id IS NULL)
 OR (kind='invoice' AND status IN ('draft','sent','void')))
);
CREATE TABLE IF NOT EXISTS line_items (
 id INTEGER PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES documents(id),
 description TEXT NOT NULL, quantity INTEGER NOT NULL CHECK(quantity BETWEEN 1 AND 10000),
 unit_price INTEGER NOT NULL CHECK(unit_price BETWEEN 0 AND 1000000000)
);
CREATE TABLE IF NOT EXISTS payments (
 id INTEGER PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES documents(id),
 amount INTEGER NOT NULL CHECK(amount BETWEEN 1 AND 10000000000),
 paid_date TEXT NOT NULL, reference TEXT NOT NULL, UNIQUE(document_id, reference)
);
CREATE INDEX IF NOT EXISTS docs_kind_status ON documents(kind,status);
CREATE INDEX IF NOT EXISTS line_doc ON line_items(document_id);
CREATE INDEX IF NOT EXISTS payment_doc ON payments(document_id);
"""


def init_db():
    db().executescript(SCHEMA)


DOCUMENT_QUERY = """
SELECT d.*, COALESCE(l.total,0) AS total, COALESCE(p.paid,0) AS paid
FROM documents d
LEFT JOIN (SELECT document_id,SUM(quantity*unit_price) total FROM line_items GROUP BY document_id) l ON l.document_id=d.id
LEFT JOIN (SELECT document_id,SUM(amount) paid FROM payments GROUP BY document_id) p ON p.document_id=d.id
"""


def document_row(doc_id):
    row = db().execute(DOCUMENT_QUERY + ' WHERE d.id=?', (doc_id,)).fetchone()
    if row is None:
        abort(404)
    return row


def state(row):
    if row['kind'] == 'quote' or row['status'] != 'sent':
        return row['status']
    if row['paid'] >= row['total']:
        return 'paid'
    if row['paid'] > 0:
        return 'partial'
    return 'sent'


def document_number(row):
    return ('INV' if row['kind'] == 'invoice' else 'QUO') + f'-{row["id"]:05d}'


def money(value):
    return 'Rp ' + f'{value:,}'.replace(',', '.')


def csv_text(value):
    # Protect files opened in spreadsheets from leading formulas and control prefixes.
    value = str(value)
    return "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) or value.startswith(('\t', '\r', '\n')) else value


def require_client(client_id):
    row = db().execute('SELECT * FROM clients WHERE id=? AND active=1', (client_id,)).fetchone()
    if row is None:
        raise InputError('Select an active client.')
    return row


def parse_lines(form):
    descs, quantities, costs = (form.getlist(k) for k in ('description', 'quantity', 'unit_price'))
    if len(descs) != len(quantities) or len(descs) != len(costs) or not 1 <= len(descs) <= MAX_LINES:
        raise InputError('Provide between 1 and 30 complete line items.')
    lines = []
    for i, (desc, qty, cost) in enumerate(zip(descs, quantities, costs), 1):
        if not str(desc).strip() and not str(qty).strip() and not str(cost).strip():
            continue
        desc = text_value(desc, f'Line {i} description', 200, True)
        qty = whole_int(qty, f'Line {i} quantity', 1, MAX_QTY)
        cost = whole_int(cost, f'Line {i} unit price', 0, MAX_UNIT)
        lines.append((desc, qty, cost))
    total = sum(qty * cost for _, qty, cost in lines)
    if not lines or not 1 <= total <= MAX_DOC:
        raise InputError('Document total must be positive and at most Rp 10.000.000.000.')
    return lines


def store_document(connection, kind, client, issue, due, note, lines, source=None):
    seller=connection.execute("SELECT * FROM business_profile WHERE id=1").fetchone()
    doc_id = connection.execute('''INSERT INTO documents
        (kind,client_id,status,issue_date,due_date,note,client_name,client_email,client_address,seller_name,seller_email,seller_address,source_quote_id)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (kind, client['id'], 'draft', str(issue), str(due), note,
         client['name'], client['email'], client['address'], seller['name'],seller['email'],seller['address'],source)).lastrowid
    connection.executemany('INSERT INTO line_items(document_id,description,quantity,unit_price) VALUES(?,?,?,?)',
                           ((doc_id, *line) for line in lines))
    return doc_id


def seed_demo():
    """Only add sample data to a newly empty app; never modify user data."""
    with transaction() as c:
        if c.execute('SELECT EXISTS(SELECT 1 FROM clients)').fetchone()[0]:
            raise InputError('Demo seed requires an empty database.')
        clients = [
            ('Kopi Contoh', 'orders@kopi.example', '—', 'Fictional café, Bandung'),
            ('Studio Kertas', 'hello@kertas.example', '—', 'Fictional studio, Jakarta'),
            ('Toko Fiktif', 'team@toko.example', '—', 'Fictional retailer, Surabaya'),
        ]
        c.execute("UPDATE business_profile SET name='Contoh Digital Studio',email='contact@studio.example',address='Fictional service business, Indonesia' WHERE id=1")
        c.executemany('INSERT INTO clients(name,email,phone,address) VALUES(?,?,?,?)', clients)
        sample = c.execute('SELECT * FROM clients ORDER BY id').fetchall()
        a = store_document(c, 'invoice', sample[0], date(2026,1,5),date(2026,1,19),'Synthetic opening example.', [('Product catalog design',1,450000),('Product data formatting',1,150000)])
        b = store_document(c, 'invoice', sample[1], date(2026,1,10),date(2026,1,24),'Synthetic record.', [('Monthly recap worksheet',2,175000)])
        c.execute("UPDATE documents SET status='sent' WHERE id IN (?,?)",(a,b))
        c.execute('INSERT INTO payments(document_id,amount,paid_date,reference) VALUES(?,?,?,?)',(a,200000,'2026-01-12','DEMO-PARTIAL'))
        c.execute('INSERT INTO payments(document_id,amount,paid_date,reference) VALUES(?,?,?,?)',(b,350000,'2026-01-15','DEMO-PAID'))
        q = store_document(c,'quote',sample[2],date(2026,1,8),date(2026,1,22),'Fictional proposal.', [('Inventory report setup',1,500000),('Data cleanup',2,100000)])
        c.execute("UPDATE documents SET status='sent' WHERE id=?",(q,))


def create_app(config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.config.update(
        SECRET_KEY=secrets.token_hex(32),
        DATABASE=os.environ.get('INVOICEDESK_DATABASE',str(Path(app.instance_path)/'invoicedesk.sqlite3')),
        MAX_CONTENT_LENGTH=256*1024,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE='Lax',
        TRUSTED_HOSTS=['localhost','127.0.0.1','[::1]'],
    )
    if config:
        app.config.update(config)
    Path(app.config['DATABASE']).parent.mkdir(parents=True,exist_ok=True)
    with app.app_context():
        init_db()

    @app.teardown_appcontext
    def close_db(error=None):
        connection = g.pop('database',None)
        if connection:
            connection.close()

    @app.context_processor
    def inject():
        token = session.setdefault('_csrf', secrets.token_urlsafe(32))
        return {'csrf_token':token,'money':money,'number':document_number,'state':state,'today':date.today().isoformat()}

    @app.before_request
    def csrf():
        if request.method in {'POST','PUT','PATCH','DELETE'}:
            expected=session.get('_csrf','')
            supplied=request.form.get('_csrf','')
            if not expected or not hmac.compare_digest(expected.encode(),supplied.encode()):
                abort(400,'Invalid form token. Refresh the page and try again.')

    @app.after_request
    def headers(response):
        response.headers['X-Content-Type-Options']='nosniff'
        response.headers['X-Frame-Options']='DENY'
        response.headers['Referrer-Policy']='no-referrer'
        response.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none'; form-action 'self'; base-uri 'self'"
        response.headers['Cache-Control']='no-store'
        return response

    @app.get('/')
    def dashboard():
        rows=db().execute(DOCUMENT_QUERY+' ORDER BY d.id DESC').fetchall()
        invoices=[r for r in rows if r['kind']=='invoice' and r['status']=='sent']
        stats={
            'outstanding':sum(r['total']-r['paid'] for r in invoices),
            'collected':sum(r['paid'] for r in invoices),
            'overdue':sum(r['total']-r['paid'] for r in invoices if r['due_date']<date.today().isoformat() and r['paid']<r['total']),
            'quotes':sum(r['total'] for r in rows if r['kind']=='quote' and r['status']=='sent'),
        }
        return render_template('dashboard.html',stats=stats,documents=rows[:8],active='dashboard')

    @app.route('/settings',methods=['GET','POST'])
    def settings():
        profile=db().execute('SELECT * FROM business_profile WHERE id=1').fetchone()
        if request.method=='POST':
            try:
                name=text_value(request.form.get('name'),'Business name',120,True)
                email=text_value(request.form.get('email'),'Email',254)
                address=text_value(request.form.get('address'),'Address',500)
                if email and not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email):
                    raise InputError('Email format is invalid.')
                with transaction() as c:
                    c.execute('UPDATE business_profile SET name=?,email=?,address=? WHERE id=1',(name,email,address))
                flash('Business profile saved. Existing documents retain their original sender.','success')
                return redirect(url_for('settings'))
            except InputError as e:
                flash(str(e),'error')
        return render_template('settings.html',profile=profile,active='settings'), 400 if request.method=='POST' else 200

    @app.get('/clients')
    def clients():
        q=request.args.get('q','')[:100].strip()
        rows=db().execute('SELECT * FROM clients WHERE name LIKE ? OR email LIKE ? ORDER BY active DESC,name',('%'+q+'%','%'+q+'%')).fetchall()
        return render_template('clients.html',clients=rows,q=q,active='clients')

    @app.route('/clients/new',methods=['GET','POST'])
    @app.route('/clients/<int:client_id>/edit',methods=['GET','POST'])
    def client_form(client_id=None):
        client=db().execute('SELECT * FROM clients WHERE id=?',(client_id,)).fetchone() if client_id else None
        if client_id and not client:
            abort(404)
        if request.method=='POST':
            try:
                values=(
                    text_value(request.form.get('name'),'Name',120,True),
                    text_value(request.form.get('email'),'Email',254),
                    text_value(request.form.get('phone'),'Phone',40),
                    text_value(request.form.get('address'),'Address',500),
                )
                if values[1] and not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',values[1]):
                    raise InputError('Email format is invalid.')
                with transaction() as c:
                    if client_id:
                        c.execute('UPDATE clients SET name=?,email=?,phone=?,address=? WHERE id=?',(*values,client_id))
                    else:
                        c.execute('INSERT INTO clients(name,email,phone,address) VALUES(?,?,?,?)',values)
                flash('Client saved.','success')
                return redirect(url_for('clients'))
            except InputError as e:
                flash(str(e),'error')
        return render_template('client_form.html',client=client,active='clients'), 400 if request.method=='POST' else 200

    @app.post('/clients/<int:client_id>/archive')
    def archive_client(client_id):
        with transaction() as c:
            if not c.execute('UPDATE clients SET active=0 WHERE id=? AND active=1',(client_id,)).rowcount:
                abort(404)
        flash('Client archived. Existing document snapshots are unchanged.','success')
        return redirect(url_for('clients'))

    @app.get('/documents')
    def documents():
        kind=request.args.get('kind','all')
        q=request.args.get('q','')[:100].strip()
        selected=request.args.get('status','all')
        rows=db().execute(DOCUMENT_QUERY+' ORDER BY d.id DESC').fetchall()
        rows=[r for r in rows if (kind=='all' or r['kind']==kind) and (selected=='all' or state(r)==selected)
              and (not q or q.lower() in (document_number(r)+' '+r['client_name']+' '+r['note']).lower())]
        return render_template('documents.html',documents=rows,kind=kind,q=q,selected=selected,active='documents')

    @app.route('/documents/new/<kind>',methods=['GET','POST'])
    @app.route('/documents/<int:doc_id>/edit',methods=['GET','POST'])
    def create_document(kind=None,doc_id=None):
        existing=document_row(doc_id) if doc_id else None
        if existing:
            if existing['status']!='draft':
                abort(409,'Only drafts can be edited.')
            kind=existing['kind']
        if kind not in STATUSES:
            abort(404)
        if request.method=='POST':
            try:
                client_id=whole_int(request.form.get('client_id',''),'Client',1,2**63-1)
                issue=valid_date(request.form.get('issue_date'),'Issue date')
                due=valid_date(request.form.get('due_date'),'Due/expiry date')
                if due<issue:
                    raise InputError('Due/expiry date cannot precede issue date.')
                note=text_value(request.form.get('note'),'Note',500)
                lines=parse_lines(request.form)
                with transaction() as c:
                    client=require_client(client_id)
                    if existing:
                        fresh=document_row(doc_id)
                        if fresh['status']!='draft':
                            raise InputError('Only drafts can be edited.')
                        c.execute('UPDATE documents SET client_id=?,issue_date=?,due_date=?,note=?,client_name=?,client_email=?,client_address=? WHERE id=?',
                                  (client_id,str(issue),str(due),note,client['name'],client['email'],client['address'],doc_id))
                        c.execute('DELETE FROM line_items WHERE document_id=?',(doc_id,))
                        c.executemany('INSERT INTO line_items(document_id,description,quantity,unit_price) VALUES(?,?,?,?)',((doc_id,*line) for line in lines))
                    else:
                        doc_id=store_document(c,kind,client,issue,due,note,lines)
                flash('Draft saved.','success')
                return redirect(url_for('detail',doc_id=doc_id))
            except InputError as e:
                flash(str(e),'error')
        client_rows=db().execute('SELECT * FROM clients WHERE active=1 ORDER BY name').fetchall()
        previous=db().execute('SELECT * FROM line_items WHERE document_id=? ORDER BY id',(doc_id,)).fetchall() if existing else []
        fields=list(zip(request.form.getlist('description'),request.form.getlist('quantity'),request.form.getlist('unit_price'))) if request.method=='POST' else [(r['description'],r['quantity'],r['unit_price']) for r in previous]
        return render_template('document_form.html',kind=kind,clients=client_rows,existing=existing,fields=fields[:MAX_LINES],active='documents'), 400 if request.method=='POST' else 200

    @app.get('/documents/<int:doc_id>/print',endpoint='print_document')
    @app.get('/documents/<int:doc_id>')
    def detail(doc_id):
        doc=document_row(doc_id)
        lines=db().execute('SELECT * FROM line_items WHERE document_id=? ORDER BY id',(doc_id,)).fetchall()
        payments=db().execute('SELECT * FROM payments WHERE document_id=? ORDER BY paid_date,id',(doc_id,)).fetchall()
        converted=db().execute('SELECT id FROM documents WHERE source_quote_id=?',(doc_id,)).fetchone()
        printing=request.path.endswith('/print')
        return render_template('print.html' if printing else 'detail.html',doc=doc,lines=lines,payments=payments,converted=converted,active='documents')

    @app.post('/documents/<int:doc_id>/status')
    def update_status(doc_id):
        try:
            target=request.form.get('status','')
            with transaction() as c:
                row=document_row(doc_id)
                allowed = {'draft':{'sent'}, 'sent':{'accepted','rejected'}} if row['kind']=='quote' else {'draft':{'sent','void'},'sent':{'void'} if row['paid']==0 else set()}
                if target not in allowed.get(row['status'],set()):
                    raise InputError('That status transition is not permitted.')
                c.execute('UPDATE documents SET status=? WHERE id=?',(target,doc_id))
            flash('Status updated.','success')
        except InputError as e:
            flash(str(e),'error')
        return redirect(url_for('detail',doc_id=doc_id))

    @app.post('/documents/<int:doc_id>/convert')
    def convert_quote(doc_id):
        try:
            with transaction() as c:
                quote=document_row(doc_id)
                if quote['kind']!='quote' or quote['status']!='accepted':
                    raise InputError('Accept the quote before converting it.')
                if c.execute('SELECT 1 FROM documents WHERE source_quote_id=?',(doc_id,)).fetchone():
                    raise InputError('Quote has already been converted.')
                if db().execute('SELECT active FROM clients WHERE id=?',(quote['client_id'],)).fetchone()['active']!=1:
                    raise InputError('The client is archived.')
                issue=date.today()
                due=valid_date(request.form.get('due_date'),'Invoice due date')
                if due<issue:
                    raise InputError('Invoice due date cannot precede today.')
                snapshot={'id':quote['client_id'],'name':quote['client_name'],'email':quote['client_email'],'address':quote['client_address']}
                lines=c.execute('SELECT description,quantity,unit_price FROM line_items WHERE document_id=? ORDER BY id',(doc_id,)).fetchall()
                invoice_id=store_document(c,'invoice',snapshot,issue,due,quote['note'],lines,doc_id)
            flash('Invoice draft created from the accepted quote.','success')
            return redirect(url_for('detail',doc_id=invoice_id))
        except InputError as e:
            flash(str(e),'error')
            return redirect(url_for('detail',doc_id=doc_id))

    @app.post('/documents/<int:doc_id>/payments')
    def add_payment(doc_id):
        try:
            amount=whole_int(request.form.get('amount',''),'Amount',1,MAX_DOC)
            paid_date=valid_date(request.form.get('paid_date'),'Payment date')
            ref=text_value(request.form.get('reference'),'Reference',100,True)
            with transaction() as c:
                invoice=document_row(doc_id)
                if invoice['kind']!='invoice' or invoice['status']!='sent':
                    raise InputError('Payments are only recorded against sent invoices.')
                if paid_date<date.fromisoformat(invoice['issue_date']) or paid_date>date.today():
                    raise InputError('Payment date must be between invoice issue date and today.')
                if amount>invoice['total']-invoice['paid']:
                    raise InputError('Payment exceeds the outstanding balance.')
                if c.execute('SELECT 1 FROM payments WHERE document_id=? AND reference=?',(doc_id,ref)).fetchone():
                    raise InputError('This payment reference already exists.')
                c.execute('INSERT INTO payments(document_id,amount,paid_date,reference) VALUES(?,?,?,?)',(doc_id,amount,str(paid_date),ref))
            flash('Payment recorded.','success')
        except InputError as e:
            flash(str(e),'error')
        return redirect(url_for('detail',doc_id=doc_id))

    @app.get('/export.csv')
    def export():
        output=io.StringIO(newline='')
        writer=csv.writer(output)
        writer.writerow(['Number','Type','Client','Status','Issue date','Due date','Total IDR','Paid IDR','Balance IDR'])
        for row in db().execute(DOCUMENT_QUERY+' ORDER BY d.id'):
            writer.writerow([document_number(row),row['kind'],csv_text(row['client_name']),state(row),row['issue_date'],row['due_date'],row['total'],row['paid'],row['total']-row['paid'] if row['kind']=='invoice' and row['status']=='sent' else ''])
        response=make_response(output.getvalue())
        response.headers['Content-Type']='text/csv; charset=utf-8'
        response.headers['Content-Disposition']='attachment; filename=invoicedesk-export.csv'
        return response

    @app.cli.command('seed-demo')
    def demo_command():
        try:
            seed_demo()
            print('Synthetic demo data installed.')
        except InputError as e:
            raise SystemExit(str(e))

    return app


if __name__=='__main__':
    create_app().run(host='127.0.0.1',port=int(os.environ.get('PORT','5000')),debug=False)
