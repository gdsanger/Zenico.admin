# Zenico.Admin

Zentrale für Zenico: Kunden, Abos, Instanzen, Lizenzen, KI-Proxy, CRM und Newsletter. Django, PostgreSQL, Redis und Celery.

## Dokumentation

Die Dokumentation liegt in Outline, Sammlung Zenico:
[Zenico.Admin](https://out.angerlabs.de/doc/6db32924-2b20-4fd3-b2da-5601e00fc786)
(Architektur, Konzept, Datenmodell, Core Services, Setup und Betrieb, Entscheidungen, Changelog).

Regeln für die Arbeit im Repository stehen in [CLAUDE.md](CLAUDE.md).

## Lokal starten

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

## Tests

```bash
python manage.py test
```
