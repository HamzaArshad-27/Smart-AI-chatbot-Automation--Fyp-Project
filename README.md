# Vendora

Vendora is a Django marketplace with buyer, retailer, seller, company, and admin
dashboards. It includes a product catalog, cart, orders, Excel reports, and
email verification. Jinni helps buyers find and compare products and answers
general questions. Sellers can use a product photo to draft a listing.

## Local setup

Use Python 3.12, PostgreSQL, and Git. Install Ollama for AI features. Redis is
optional for one Django process and required for shared AI state and request
coordination across multiple workers.

### 1. Install Python dependencies

Open PowerShell in the project folder. For a fresh checkout:

```powershell
git clone https://github.com/HamzaArshad-27/Smart-AI-chatbot-Automation--Fyp-Project.git
cd Smart-AI-chatbot-Automation--Fyp-Project
```

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

If you already have an environment such as `venv`, activate it instead. On
Linux or macOS, use `python3.12 -m venv .venv` and
`source .venv/bin/activate`.

### 2. Configure PostgreSQL and email

For a new database, connect to PostgreSQL as an administrator in `psql`:

```sql
CREATE ROLE vendora_app LOGIN;
\password vendora_app
CREATE DATABASE vendora OWNER vendora_app;
```

Copy the sample settings if you do not already have a local `.env`:

```powershell
Copy-Item .env.example .env
```

Edit `.env` with your database credentials. Match `DB_PORT` to your PostgreSQL
instance. The example file uses `5433`, while many standard installations use
`5432`.

```dotenv
SECRET_KEY=replace-with-a-unique-local-key
DB_NAME=vendora
DB_USER=vendora_app
DB_PASSWORD=replace-with-your-local-password
DB_HOST=localhost
DB_PORT=5432
```

Registration and password-reset codes use Gmail SMTP on port 465 with SSL in
`vendora/settings.py`. Set `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, and
`DEFAULT_FROM_EMAIL` in `.env`. Use a Gmail App Password for the SMTP password.
New accounts verify their email and wait for admin approval. Keep `.env` out
of version control.

### 3. Run Django

```powershell
python -X utf8 manage.py migrate
python -X utf8 manage.py createsuperuser
python -X utf8 manage.py runserver
```

| Page | Local URL |
| --- | --- |
| Storefront | [127.0.0.1:8000](http://127.0.0.1:8000/) |
| Product catalog | [127.0.0.1:8000/products/](http://127.0.0.1:8000/products/) |
| Login | [127.0.0.1:8000/accounts/login/](http://127.0.0.1:8000/accounts/login/) |
| Dashboard | [127.0.0.1:8000/dashboard/](http://127.0.0.1:8000/dashboard/) |
| Django admin | [127.0.0.1:8000/admin/](http://127.0.0.1:8000/admin/) |

Use the HTTP address for local `runserver`. For a deployment, review
`DEBUG` and `ALLOWED_HOSTS` in `vendora/settings.py` and provide a deployment
secret key. This settings file currently sets `DEBUG` directly in Python.

## Local AI setup

Start Ollama if it is not already running, then pull the local models:

```powershell
ollama pull qwen3:4b
ollama pull qwen3.5:4b
```

This configuration uses the smaller vision model for local development:

```dotenv
OLLAMA_BASE_URL=http://localhost:11434
BUYER_CHAT_MODEL=qwen3:4b
BUYER_GENERAL_MODEL=qwen3.5:4b
SELLER_TEXT_MODEL=qwen3:4b
SELLER_DESCRIPTION_MODEL=qwen3:4b
VLM_MODEL=qwen3.5:4b
AI_IMAGE_BUDGET=90
OCR_ENABLED=False
```

If you keep `VLM_MODEL=qwen3-vl:8b-instruct` from `.env.example`, install that
tag with `ollama pull qwen3-vl:8b-instruct`. Restart Django after changing
`.env`. The local AI pipeline needs a loopback Ollama server and installed
model tags.

```powershell
python -X utf8 manage.py check_local_product_ai
python -X utf8 manage.py check_local_product_ai --smoke-image --smoke-text
```

- **Buyer chat.** Customer and retailer accounts can open Jinni from the
  storefront. Product answers use the live catalog for price, stock, and
  approved reviews. General questions and compliments use conversation replies.
- **Seller autofill.** Upload a photo in the product editor or **Add Product
  with AI**. Vision identifies the item, then the local text model drafts a
  five- or six-line description when the photo provides enough evidence.
  Review the result and enter price and stock before publishing.
- **Generate description.** The product editor can create an editable preview
  from attributes, existing copy, and optional additional notes. A product name
  and at least one useful detail are enough to start. Choose **Use description**
  to copy the preview into the form.

### Optional OCR and legacy embeddings

Vision works with the default `OCR_ENABLED=False`. To enable printed-label
OCR on CPU, install the Paddle packages in the project environment:

```powershell
python -m pip install "paddlepaddle==3.3.1" "paddleocr==3.7.0"
```

Provision the PP-OCRv6-medium detection and recognition model files before
setting `OCR_ENABLED=True`. Point `OCR_DETECTION_MODEL_DIR` and
`OCR_RECOGNITION_MODEL_DIR` to their respective directories, then run
`python -X utf8 manage.py check_local_product_ai --prepare-ocr`.
See [the seller assistant guide](docs/LOCAL_PRODUCT_ASSISTANT.md) for the
model names and configuration details.

Install `sentence-transformers` and `faiss-cpu` separately if
you specifically use the legacy `rebuild_embeddings` management command.
Jinni's live catalog lookup uses Django queries.

## Tests

The test settings use an in-memory SQLite database, a memory email backend,
and temporary media. For a database-independent check and test run:

```powershell
python -X utf8 -B manage.py check --settings=vendora.test_settings
python -X utf8 -B manage.py test apps --settings=vendora.test_settings
```

The opt-in buyer browser test needs Node.js and Edge or Chrome. Set
`VENDORA_TEST_BROWSER` to the browser executable before running
`apps.ai_assistant.tests.test_buyer_widget` with the test settings.

## Project layout

- `apps/` contains the marketplace, account, order, report, and assistant apps.
- `vendora/` contains Django settings and URLs.
- `templates/` and `static/` contain the interface and browser assets.
- `scripts/` contains local smoke tests and support utilities.
- `docs/` contains design notes and detailed assistant setup.
