# InvoiceDesk

A local-first invoice and quotation workspace for small businesses. Turn accepted quotes into invoices, record payments accurately, and keep client and business details together. Built with Python, Flask, SQLite, server-rendered Jinja templates, and a lightweight responsive interface.

This is an independent portfolio application. All example records and screenshots use fictional data; they do not represent a client engagement.

![InvoiceDesk overview](docs/dashboard.png)

## Features

- **Business and client profiles:** create, edit and archive contacts, configure sender details and preserve document snapshots.
- **Quotes:** draft and edit line items, mark as sent, accept/reject, convert an accepted quote into an invoice once.
- **Invoices:** draft, edit, mark sent, record partial or full payments, void unpaid invoices, and retain a payment ledger.
- **Money handling:** integer IDR amounts, bounded whole-unit quantities, validated dates, no floating-point arithmetic, duplicate-payment checks and overpayment rejection. A SQLite immediate transaction protects each workflow change.
- **Reports:** outstanding and overdue balances, collected payments, open quotes, document search/status filters and CSV download with spreadsheet formula-injection protection.
- **Print:** a dedicated A4-friendly invoice and quote layout with browser Print / Save PDF.
- **Local safety:** parameterized SQL, Jinja escaping, CSRF-protected writes, content limits, security headers, no external account, and localhost-only default server.

[Screenshots: invoices](docs/invoice.png) · [quote editor](docs/draft.png) · [document list](docs/documents.png) · [print layout](docs/print.png) · [mobile](docs/mobile.png)

## Run locally

Python 3.12 was used for verification. No paid tools or database service are needed. Use a private local workspace, not a public server.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
# Optional: load fictional demo data into an empty database only.
python -m flask --app app:create_app seed-demo
python app.py
```

On Windows, activate with `.venv\Scripts\activate` instead of `source`.

Open **http://127.0.0.1:5000**. To start with your own blank workspace, skip seeding and create a business profile under Settings, then add a client. The SQLite file is generated under `instance/invoicedesk.sqlite3`; it is excluded from Git. Optionally set `INVOICEDESK_DATABASE` to a dedicated database file path, and `PORT` to select a local port. Back up the database file while the app is stopped. Do not run the demo seeder against an existing workspace: it refuses to seed once clients exist.

### Example workflow

1. Set your business name and contact details under **Settings**.
2. Create a **Client**, then a quote with products/services, quantity, IDR unit price and expiry date.
3. Save and edit the draft. Mark it sent when you have manually sent it. Accept once the client agrees.
4. Convert the accepted quote into a new invoice draft. Set the due date.
5. Open the invoice, mark sent, and record actual incoming payments with their date and unique reference.
6. Use the dashboard, CSV or print page. Select “Save as PDF” in your browser print dialog if desired.

## Verification

```bash
python -m unittest discover -s tests -v
```

Verified on Linux, Python 3.12.16 and Flask 3.1.3: **11 automated feature tests passed**. They cover CSRF rejection, profile and client snapshots, archival, draft editing, integer totals, invalid amounts/dates, payment and status transitions, overpayments and duplicate payment references, quote conversion, search/export/print, dashboard summaries and demo seeding isolation.

A real Chromium browser smoke test used the running Flask entrypoint: business settings, client creation, add-line quote, send/accept/convert, partial and final invoice payment, export download and print-to-PDF. The rendered PDF was one A4 page. Responsive checks passed at 360, 390, and 768 pixels, with tables scrollable in their own containers.

## Architecture

```
app.py                Flask routes, validation, transactions and schema
templates/            Jinja-rendered dashboard, forms, print, lists
static/               CSS, client-side line-item preview, print action
tests/test_app.py     HTTP route and persistence regression tests
docs/                 Real screenshots of the fictional example
```

The document number is generated from the SQLite document ID with a quote or invoice prefix. Sent/partial/paid state is derived from the sum of recorded payments. Client and sender snapshots at document creation preserve historical identity; changes to settings do not rewrite existing documents. Quotes are converted once via a unique source reference, using the original client snapshot and the current business profile.

## Scope and limitations

InvoiceDesk is a single-user **local prototype**, not a hosted accounting or invoicing service. There is no sign-in, multi-tenant isolation, payment gateway, bank integration, automatic email, tax/VAT calculation, credit-note/reversal support, recurring billing, legal compliance assessment or automated backups. Marking a document as sent changes state only. Payments must be recorded manually; they are not verified by a bank. Do not expose the Flask development server to the internet or LAN. Public deployment would require a production WSGI server, authentication/authorization, persistent secret management, HTTPS, rate limits, backups, an audit/reversal policy and security testing.

The application uses whole IDR quantities and prices (no cents or fractional units). It is not a tax invoice generator or a substitute for professional accounting. Real transactions should be managed according to your local legal and financial rules.

Multi-process concurrency under production load, non-Linux OS installation, physical Android/Termux, and external security review were not verified. Browser viewport emulation is not physical-device testing.

License: MIT.
