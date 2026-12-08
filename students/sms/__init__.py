"""
SMS & Parent Communications service layer.

Pure, HTTP-free services shared by the views, Celery workers and webhooks:

    phone.py      E.164 normalizer (Kenyan local formats -> +254…)
    encoding.py   GSM-7 vs Unicode SMS-unit calculator
    gateway.py    SMS provider adapters (Console ⇄ Africa's Talking)
    payments.py   payment adapters (Mock ⇄ M-Pesa Daraja STK)
    audience.py   audience builder + STOP filtering + pre-flight preview
    engine.py     ACID wallet debit/credit/refund + batch dispatch

Nothing in this package reads ``request`` — tenant scoping is always an
explicit ``school=`` argument so the same code runs safely inside a web
request, a Celery worker and an unauthenticated webhook.
"""
