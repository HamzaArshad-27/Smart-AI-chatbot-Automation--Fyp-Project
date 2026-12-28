# Vendora

Vendora is a Django-based multi-vendor e-commerce marketplace with buyer, seller, company, retailer, and admin flows. The project includes product management, shopping cart, order workflows, dashboard pages, and an AI shopping assistant powered by Ollama.

## Project overview

- Multi-vendor marketplace platform
- Separate admin, company, seller, retailer, and customer dashboards
- PostgreSQL database configuration
- Bootstrap-based frontend
- AI assistant integration for product discovery and support
- Django authentication, OTP-based verification, and approval flow

## Tech stack

- Python 3.10+
- Django 5.2
- PostgreSQL 15+
- Redis (recommended for async/background tasks)
- Bootstrap 5
- Django Crispy Forms
- Pillow, OpenPyXL, NumPy, Pandas
- LangChain / LangGraph / FAISS / sentence-transformers
- Ollama for local AI model inference

## Project structure

```text
vendora/
├── apps/
│   ├── accounts/
│   ├── ai_assistant/
│   ├── cart/
│   ├── companies/
│   ├── core/
│   ├── dashboard/
│   ├── orders/
│   ├── products/
│   └── reports/
├── ai_embeddings/
├── docs/
├── media/
├── static/
├── templates/
├── vendora/
│   ├── __init__.py
│   ├── asgi.py
│   ├── settings.py
│   ├── urls.py
│   └── wsgi.py
├── .gitignore
├── manage.py
├── requirements.txt
├── test_all.py
├── README.md
└── products.csv
```

## Prerequisites

Before running the project, install:

- Python 3.10 or newer
- PostgreSQL 15 or newer
- Redis server
- Ollama (for AI assistant features)
- Git

## 1) Clone the project

```powershell
git clone https://github.com/yourusername/vendora.git
cd vendora
```

## 2) Create a virtual environment

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
```

If you are using Git Bash or Linux/macOS:

```bash
python -m venv .venv
source .venv/bin/activate
```

## 3) Install dependencies

```powershell
pip install --upgrade pip
pip install -r requirements.txt
```

## 4) Set up PostgreSQL

Create a PostgreSQL database and user:

```sql
CREATE DATABASE vendora;
CREATE USER postgres WITH PASSWORD '123451';
ALTER USER postgres WITH SUPERUSER;
```

If you prefer a different database name/user/password, update the values in your environment file.

## 5) Configure environment variables

Create a `.env` file in the project root.

```powershell
copy .env.example .env
notepad .env
```

Example content:

```env
SECRET_KEY=django-insecure-your-secret-key-here
DEBUG=True
DEV_MODE=True
SITE_URL=http://127.0.0.1:8000
DB_NAME=vendora
DB_USER=postgres
DB_PASSWORD=change-me
DB_HOST=localhost
DB_PORT=5432
EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
EMAIL_HOST=smtp.gmail.com
EMAIL_PORT=587
EMAIL_USE_TLS=True
EMAIL_USE_SSL=False
EMAIL_HOST_USER=your-email@gmail.com
EMAIL_HOST_PASSWORD=your-app-password
DEFAULT_FROM_EMAIL=your-email@gmail.com
REDIS_URL=redis://localhost:6379
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=qwen2.5:3b
BUYER_CHAT_MODEL=qwen3.5:9b
OLLAMA_TIMEOUT=60
```

> The settings file already reads these variables using `python-decouple`, so they must exist before running the app.

## 6) Run database migrations

```powershell
python manage.py migrate
```

If Django reports missing migrations for a local app, run:

```powershell
python manage.py makemigrations
python manage.py migrate
```

## 7) Create an admin user

```powershell
python manage.py createsuperuser
```

Then follow the prompts to create your superuser account.

## 8) Start the development server

```powershell
python manage.py runserver
```

Open the project in your browser:

- Home: http://127.0.0.1:8000/
- Admin: http://127.0.0.1:8000/admin/
- Login: http://127.0.0.1:8000/accounts/login/
- Dashboard: http://127.0.0.1:8000/dashboard/
- AI shopping assistant: the homepage chat widget (customer/retailer accounts)

## 9) AI assistant setup

Buyer chat uses a local Ollama model, bounded session context, and read-only live
Django catalog retrieval. It does not use the static JSON export or a vector database.
Seller images stay in the existing local OCR/VLM pipeline; a second local text
pass composes longer descriptions when sufficient verified evidence exists.

Start Ollama:

```powershell
ollama serve
```

Pull the default model used in the settings:

```powershell
ollama pull qwen3.5:9b
```

Set `BUYER_CHAT_MODEL` to a tag you have explicitly installed. `qwen3.5:4b` is a
smaller deployment candidate. At task start neither Qwen3.5 tag was installed;
`qwen3.5:4b` was then downloaded with approval and selected in the local `.env`
after validation. The 9B tag remains an unbenchmarked recommendation for this host.
There is no silent model download or automatic buyer fallback.
Set `SELLER_DESCRIPTION_MODEL` separately; it defaults to `SELLER_TEXT_MODEL`.
See `docs/LOCAL_PRODUCT_ASSISTANT.md` and `docs/AI_IMPROVEMENT_REPORT.txt` for
configuration, measured results, limitations, and safe smoke commands.

## 10) Run tests

Run Django test suite:

```powershell
python manage.py test --settings=vendora.test_settings
```

Use isolated Django regression tests. The legacy `test_all.py` selects a real
user and must not be run against the normal project database:

```powershell
python manage.py test apps.ai_assistant --settings=vendora.test_settings
```

## Useful commands

```powershell
python manage.py check
python manage.py shell
python manage.py makemigrations
python manage.py migrate
python manage.py collectstatic
python manage.py createsuperuser
python manage.py runserver 0.0.0.0:8000
```

## Common production notes

- Keep `DEBUG=False` in production.
- Set a safe `SECRET_KEY` in your `.env` file.
- Use a real SMTP provider for email delivery.
- Set `DEV_MODE=False` if you want stricter approval-based user registration.
- Redis is recommended if you enable background tasks or Celery workers later.

## Local Seller AI Product Listing Assistant

The seller dashboard and product management page include **Add Product with AI**.
Photos stay on the Django server: PP-OCRv6-medium reads printed text, Qwen3-VL
understands visible properties through local Ollama, and deterministic fusion
checks printed identities against OCR. Qwen3 handles ambiguous text, rewrites,
and SEO; simple price/stock replies are parsed without a model call.

Sellers review and edit the persistent draft, supply price and stock, then choose
**Save as Draft** (inactive, hidden from buyers) or **Publish Product** (active).
A saved draft can be published without duplicating the product or converting
its price again. Nothing publishes on image upload. Images and cached evidence
remain attached to the authoritative database draft until a final action.

Setup from the project root with the virtual environment activated:

```powershell
python -m pip install -r requirements.txt
ollama pull qwen3-vl:8b-instruct
ollama pull qwen3:4b
python -X utf8 manage.py migrate
python -X utf8 manage.py check_local_product_ai --prepare-ocr
python -X utf8 manage.py check_local_product_ai --smoke-image --smoke-text
python -X utf8 manage.py runserver
```

Ollama must be running. The first OCR preparation downloads model weights;
subsequent inference is local. See `.env.example` for configuration. Configure
`VLM_MODEL` to the local tag you actually downloaded. No cloud API key is used
by the image pipeline. Existing credentials may remain in `.env` but are ignored.
For memory-limited machines, pull `qwen3-vl:4b-instruct` and set
`VLM_MODEL=qwen3-vl:4b-instruct`. Select an Instruct variant for listing extraction
to avoid spending the response budget on reasoning.
Use only a loopback Ollama address and locally installed models; cloud tags,
remote model aliases, proxies and HTTP redirects are rejected.

The application uses PostgreSQL as before. Automated tests explicitly use
in-memory SQLite and temporary image storage:

```powershell
python -X utf8 -B manage.py test apps --settings=vendora.test_settings
python -X utf8 -B manage.py makemigrations --check --dry-run
```

[Implementation, API routes, migrations, local setup, security, test results,
and limitations](docs/LOCAL_PRODUCT_ASSISTANT.md).
