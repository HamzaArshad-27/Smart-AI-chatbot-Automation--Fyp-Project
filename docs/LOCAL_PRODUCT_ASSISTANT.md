# Local seller product assistant

## Repository analysis and implementation design

Vendora is an existing Django marketplace with accounts, companies, products,
cart, orders, dashboard, reports, core, and ai_assistant apps. The buyer chatbot
uses graph.py, chatbot.py, tools.py and services/ollama_client.py. The seller
workflow is already separate in seller_product_graph.py and seller_views.py;
it persists SellerProductDraft records and private normalized images, with
revision checks, operation leases and transactional, idempotent confirmation.

Manual product creation validates ProductForm and calls
products/services/product_service.py. That service checks the company/seller,
active categories, numbers and compare price; converts company-currency amounts
to USD once using Decimal; generates slug/SKU through existing model behavior;
and saves ProductImage with the first image main. It removes copied files on
failure. Product management includes inactive products; marketplace list/detail
views filter is_active=True. Thus a saved product draft can use is_active=False
without introducing a second product model. Seller belongs to Company and User;
all seller AI access must match these relations and current active status.

The existing image route uses Gemini and has no independent OCR or fusion.
The extension replaces this routing with local PaddleOCR plus Qwen3-VL through
loopback Ollama, and uses Qwen3 text only for ambiguous text or rewriting.
Commercial information remains seller-supplied. No image request falls back to
a cloud provider. Exact printed text comes from OCR; a conflicting VLM reading
reduces confidence and requires review. Unknowns stay null.

SellerProductDraftImage will retain per-image OCR, VLM and fused results in
private storage. Initial upload UI supports one image per analysis; the relation
allows future multi-view uploads. Existing uploaded_image remains for backward
compatibility with stored drafts. Chat uses persisted results rather than
repeating inference. Save as Draft and Publish are explicit, separate actions
that use the same final validation and transaction boundary. Publishing a saved
draft activates the same product rather than duplicating it.

Image validation -> local OCR + local VLM -> deterministic fusion -> category
resolution -> dedicated seller LangGraph -> missing-field questions -> preview
-> explicit save/publish -> shared product service -> Product + ProductImage.

OCR/VLM dependencies load lazily. OCR instances are cached and inference is
serialized per process because native predictors may not be thread safe. OCR
and VLM operate concurrently on independent image copies. Private upload data
never enters buyer chat. Backend validation, ownership and seller approval stay
authoritative over all model output.

## Implementation and file inventory

New services:

| File under `apps/ai_assistant/services/` | Responsibility |
| --- | --- |
| `extraction_schema.py` | Provider-independent strict Pydantic schema, provenance and safe errors |
| `local_runtime.py` | Loopback-only Ollama requests; rejects cloud aliases, redirects and proxies |
| `ocr_service.py` | Lazy, cached PP-OCRv6-medium predictor; bounded image input and serialized native inference |
| `vlm_client.py` | Local Qwen3-VL image requests with an explicit JSON schema |
| `product_analysis.py` | Concurrent OCR/VLM on independent image streams; partial-failure recovery |
| `product_fusion.py` | Deterministic fusion, source labels and confidence policy |
| `category_matcher.py` | Existing active category resolution without category creation |

New supporting files are the two migrations below,
`management/commands/check_local_product_ai.py`,
`tests/test_local_product_analysis.py`, `tests/test_seller_javascript.py`, and this
document. `scripts/smoke_local_seller_listing.py` is an opt-in live end-to-end
check that forces isolated in-memory settings before any database work.
The cloud implementation `services/gemini_vision.py` was removed;
`google-genai` is no longer required.

Existing files extended:

- AI: `models.py`, `seller_product_graph.py`, `seller_views.py`, `urls.py`,
  `services/llm_router.py`, `services/seller_drafts.py`,
  `services/seller_draft_data.py`, `services/product_form_extraction.py`, and
  `management/commands/cleanup_seller_product_drafts.py`.
- Products: `models.py`, `forms.py`, `views.py`, `ai_views.py`, and
  `services/product_service.py`.
- Frontend: `templates/ai_assistant/seller_product_assistant.html`,
  `templates/products/form.html`, `templates/products/manage.html`,
  `templates/products/detail.html`, `static/js/ai_assistant/seller_product.js`,
  and `static/js/products/autofill.js`.
- Configuration and validation: `vendora/settings.py`, `vendora/test_settings.py`,
  `.env.example`, local `.env` inference settings, `requirements.txt`, `README.md`,
  `tests/test_seller_products.py`, and `tests/test_product_autofill.py`.

The buyer graph, buyer provider client and buyer chat authorization were not
refactored. Legacy cloud credentials in a local `.env` are ignored by this
pipeline; they are neither printed nor changed.

## Database migrations

`ai_assistant.0004_alter_sellerproductdraft_status_and_more` adds the
`saved_as_product_draft` state and `SellerProductDraftImage`, with private image
storage, position, primary flag, OCR/VLM/fused JSON, timestamp, and constraints
allowing one primary image and one row per position per draft.

`products.0006_product_attributes` adds a JSON field for reviewed brand, model,
product type, color and material. These attributes can be edited conversationally
and later through the existing product form. Product detail displays them with
Django's normal escaping.

Both migrations were applied to the existing PostgreSQL database. They add
fields/tables without replacing existing products. Older drafts with only
`uploaded_image` remain readable and can still be saved. New uploads create a
related image record, retaining the legacy field for compatibility.

## Setup: local models and OCR

Use the project virtual environment. The CPU installation used here is
PaddleOCR 3.7.0 with PaddlePaddle 3.3.1. The requirements permit their compatible
3.x updates. CUDA deployments should use Paddle's matching GPU runtime instead
of installing both CPU/GPU packages together.

```powershell
python -m pip install -r requirements.txt
ollama pull qwen3-vl:8b-instruct
ollama pull qwen3:4b
python -X utf8 manage.py migrate
python -X utf8 manage.py check_local_product_ai --prepare-ocr
python -X utf8 manage.py check_local_product_ai --smoke-image --smoke-text
python -X utf8 manage.py runserver
```

Start Ollama first if it is not already running. Model pulls and initial OCR
preparation download weights, not product photos. Inference subsequently runs
on this machine. For completely disconnected deployment, download the weights
in advance, configure `OCR_DETECTION_MODEL_DIR` and
`OCR_RECOGNITION_MODEL_DIR`, and optionally set
`PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True` before starting Django.

The public setting `PP-OCRv6-medium` maps to Paddle's exact model names
`PP-OCRv6_medium_det` and `PP-OCRv6_medium_rec`. OCR runs on CPU by default,
disables document orientation/unwarping models, and caps the input's longest
side to reduce native memory use. The predictor is cached per process and
protected by an inference lock. `OCR_ENABLE_MKLDNN=False` avoids the observed
PaddlePaddle 3.3.1 oneDNN/PIR Windows CPU failure; see the
[upstream issue](https://github.com/PaddlePaddle/PaddleOCR/issues/18162).

Use a quantized Qwen3-VL tag suited to available memory. The
[official model catalog](https://ollama.com/library/qwen3-vl/tags) lists 8B and
smaller local variants. A 4B or 2B variant can be selected through `VLM_MODEL` on
machines where 8B does not fit or is too slow; extraction accuracy must then be
evaluated separately. The
[Qwen3 catalog](https://ollama.com/library/qwen3) provides the independent text
model. No API key is needed for these local models.

## Configuration

| Variable | Default / example | Purpose |
| --- | --- | --- |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Loopback Ollama server only |
| `OLLAMA_MODEL` | Existing buyer model | Preserved buyer chat configuration |
| `SELLER_TEXT_MODEL` | `qwen3:4b` | Seller text, rewriting and SEO |
| `SELLER_TEXT_KEEP_ALIVE` | `0` | Release text model memory after generation; configurable on larger hosts |
| `OLLAMA_FALLBACK_MODEL` | Existing fallback | Used for text model-not-installed errors only |
| `OLLAMA_TIMEOUT` | `60` | Text request deadline in seconds |
| `VLM_PROVIDER` | `ollama` | Only supported image provider |
| `VLM_MODEL` | `qwen3-vl:8b-instruct` | Locally installed vision model |
| `VLM_TIMEOUT` | `180` | Vision request deadline in seconds |
| `VLM_MAX_SIDE` | `768` | Maximum inference-copy image side; original image and OCR resolution are retained |
| `VLM_MAX_TOKENS` | `768` | Compact vision response budget; duplicate copy and commercial null fields are prepared in code |
| `VLM_CONTEXT` | `4096` | Local model context budget; increase only when memory permits |
| `VLM_KEEP_ALIVE` | `5m` | Reuse warm vision weights between images; use 0 only when memory requires unloading |
| `OCR_MODEL` | `PP-OCRv6-medium` | OCR model family |
| `OCR_DEVICE` | `cpu` | Native Paddle device |
| `OCR_ENABLE_MKLDNN` | `False` | Optional oneDNN acceleration; disabled for compatibility |
| `OCR_MAX_SIDE` | `1600` | Maximum OCR image side length |
| `OCR_DETECTION_MODEL_DIR` | Empty | Optional pre-downloaded detector directory |
| `OCR_RECOGNITION_MODEL_DIR` | Empty | Optional pre-downloaded recognizer directory |
| `AI_HIGH_CONFIDENCE_THRESHOLD` | `0.85` | Automatic suggestion acceptance |
| `AI_LOW_CONFIDENCE_THRESHOLD` | `0.60` | Lower visual suggestion boundary |
| `AI_PRODUCT_MAX_IMAGE_MB` | `10` | Upload limit |
| `AI_PRODUCT_MAX_IMAGE_PIXELS` | `20000000` | Decoding dimension limit |
| `AI_PRODUCT_RATE_LIMIT` | `30` | Per-user requests per minute |
| `AI_PRODUCT_DRAFT_DAYS` | `7` | Private draft retention window |
| `AI_PRODUCT_DRAFT_ROOT` | `private_uploads` under project root | Must be outside public media/static |

Image-form performance: inference uses a compact evidence schema with a 768-pixel
image copy. Short descriptions and SEO reuse the generated product copy, avoiding
duplicate model output. Successful form analyses are cached per user and image for
five minutes; duplicate requests for an image already being processed receive a
clear busy response. Partial OCR-only responses show the vision failure in the form
and can fill reliable printed brand/model labels. They are never cached as successes.

To verify the real form endpoint without modifying the project database:

```powershell
python -X utf8 -B scripts/smoke_local_seller_listing.py --form-autofill
python -X utf8 -B scripts/smoke_local_seller_listing.py --form-autofill --image media/products/20w-usb-c-fast-charger.jpg --category Electronics
```

Upload criteria: JPEG (including JPG/JFIF), PNG or WEBP; the configured default
limit is 10 MB and 20 million decoded pixels. Use one main recognizable product,
in focus and well lit, preferably at least 600 pixels on the longest side. This
resolution is a recommendation, not a validation minimum. The first selected
photo is analyzed. A pair/set can count as one product, and a hand holding an
item does not make it multiple products. Brand/model text is optional: unknown
exact identities must not block a recognizable general name, description or SEO.

Fusion now preserves a generic product type when an unreliable name is removed.
Names at or above the lower confidence threshold (default 0.60) can populate the
editable form as suggestions; names below 0.85 or generated as fallbacks ask for
review. Printed brand/model and automatic category selection retain the higher
threshold. Genuine unclear/multiple-product decisions remain blocked. Console
diagnostics distinguish the original vision decision from the fused result and
include name/type confidence without logging the product text.

Regression verification (2026-10-23): the reported stock TV photo
`istockphoto-2215898746-612x612.jpg` is actually 612 x 336 pixels. Local inference
identified it as a single product named "Smart TV with Remote" with 0.95 name/type
confidence. The form endpoint returned name, descriptions, SEO, type and category
in 94.1 seconds; a repeat returned in 0.02 seconds. Brand/model were correctly left
unknown. A real charger photo and a pair-of-shoes photo also populated the form.
All 120 automated tests passed, including generic-name fallback, genuinely unclear
images, multiple products, and editable suggestions at moderate confidence.

On the development machine, the optimized 4B Instruct form test identified the
sample product and filled name, description, SEO, brand, model, type and category
in 85.6 seconds; the repeated upload returned in 0.03 seconds. Vision itself took
83.3 seconds (17.3 seconds prompt processing, 63.5 seconds generation, 286 output
tokens). This is a test-fixture measurement, not a guarantee for other photos.
Ollama was using both CPU and GPU; the first analysis remains slow on this hardware.
The console now reports inference timings and whether fusion had usable vision.

Restart Django after changing `.env`. `VLM_MODEL` must match the downloaded tag.
These setup commands select the 8B Instruct tag. On a memory-limited host, pull
`qwen3-vl:4b-instruct` and set `VLM_MODEL` to that exact tag instead. Use Instruct
variants for listing extraction: the tested default thinking variant spent its
token budget on reasoning without returning JSON even when `think: false` was
requested. Ollama documents that
[thinking controls depend on the model](https://docs.ollama.com/capabilities/thinking).

## Graph, conversation and fusion

The dedicated seller graph validates seller ownership and routes either an
image or text turn. Image turns pass validation, `extract_local_evidence`
(parallel OCR/VLM), normalization, existing-category resolution, missing-field
detection, preview and await-confirmation nodes. Text turns parse common field
commands deterministically, use the text model only when necessary, validate
updates, and re-evaluate missing fields. Final actions pass final validation,
product persistence, image attachment verification and success-response nodes.
The buyer graph is separate.

The database draft holds confirmed/extracted data, messages, current step,
missing fields, category proposal, revision and operation lease. HTTP calls do
not hold a long database transaction during inference. Subsequent chat messages
reuse persisted image evidence and never repeat OCR/VLM inference. Re-uploading
deliberately starts a fresh extraction and clears previous commercial values.

Fusion does not ask an LLM to merge outputs. Explicit OCR labels or an OCR span
matching the VLM's brand/model candidate preserve exact printed spelling.
Punctuation-normalized model numbers can agree without losing OCR punctuation.
Conflicting identities lower confidence, are marked uncertain, and rejected
identity strings are removed from listing copy. Unverified printed identities
remain null. OCR text replaces VLM-reconstructed visible text. Visual observations
come from the VLM; suggestions below the low threshold are not populated, and
only high-confidence fields automatically enter confirmed draft fields.
Medium-confidence required fields are requested from the seller. Confidence is a
review aid, not a statistically calibrated guarantee.
Medium-confidence optional attributes also receive a conversational confirm/skip
question before final review. `skip uncertain fields` leaves them unknown and
continues; an explicit correction always uses the seller's value.

OCR-only success retains text and explicit labels and asks for missing product
information. VLM-only success continues with a visible OCR warning. Both failing
leave the private draft recoverable for fully manual conversational creation.
Unknown brand/model/material and all commercial extraction fields stay null.
Seller-supplied price, stock, SKU, barcode, weight and dimensions use deterministic
backend parsing and ProductForm validation. Existing model defaults for optional
fields apply only when creating the actual Product.

Examples: `price: 89.99`, `stock: 25`, `brand: ACME`, `change category to
Accessories`, `remove price`, `make the description shorter`, `show draft`,
`save it`, `publish product`, `cancel draft`, and `start over`. Bare numeric replies
answer the currently requested price/stock field. Text model updates must name
the field, request an edit, and include the literal commercial value. Model
output cannot authorize saving or publishing.

## API and frontend

Routes are under `/ai/seller/product/`:

| Route suffix | Method | Behavior |
| --- | --- | --- |
| Empty | GET | Seller assistant page |
| `start/` | POST | Create durable AI draft |
| `draft/` | GET | Latest open draft or owned `?draft_id=...` |
| `upload/` | POST multipart | Validate image, extract locally, cache evidence |
| `chat/` | POST JSON | Conversational field updates and preview |
| `save/` | POST JSON | Create inactive Product draft |
| `publish/` | POST JSON | Create active Product or activate saved Product |
| `confirm/` | POST JSON | Compatibility alias for explicit publishing |
| `cancel/` | POST JSON | Cancel unsaved AI draft and clean private images |
| `image/<draft_id>/` | GET | Owner-only private preview |

Turn requests include `draft_id` and `revision`; chat adds `message`, upload adds
`image`. Responses return the serialized draft, missing fields, preview data,
category choices, SKU/product ID and management/public URLs when applicable.
Public URL is absent for inactive saved products. A saved product's preview
reads current database values so manual edits are reflected before publishing.

The assistant supports click/drop upload, selected-image preview/removal,
conversation, per-field evidence/confidence, category selection, Edit, Save as
Draft, Publish Product, Cancel and My Products navigation. Saved/published
conversations are read-only; saved products can still be published from the
assistant or edited in existing management. The initial UI handles one image
per extraction; the related image model and persistence path support multiple
images without changing the Product/Image relationship.

The existing `/products/ai/autofill/` endpoint now uses the same local pipeline
for company/seller product forms. `/products/ai/seo/` uses local Qwen text.
Autofill preserves manually edited fields. Attributes now have named, validated
form inputs and persist rather than being preview-only. Both forms display the
local processing notice.

## Save and publish behavior

Before either final action, the seller supplies the required ProductForm fields
and reviews the preview. AI drafts persist even before they are complete, but
creating a Product draft requires a valid listing. Save as Draft sets
`is_active=False` regardless of any prior chat activation flag, saves Product and
images, and makes it available in My Products and the existing edit form. Public
listing/detail and buyer database tools already exclude inactive products.

Publish Product sets `is_active=True` after validation, with seller/company
assignment, unique slug/SKU and image ordering performed in the shared service.
Publishing a saved Product locks and validates the existing row, excluding its
own SKU from uniqueness errors, and activates it without creating another row or
converting the USD price again. Repeated final requests are idempotent.

The shared service uses Decimal and the draft/company currency contract.
Explicit foreign-currency amounts in chat are rejected for clarification rather
than silently interpreted as the draft currency. Product
data is never directly mass-assigned from model output. Image copies are included
in the transaction, the first image is main, and failed creation or draft-save
writes remove newly copied files. Private image files are removed only after
the successful final transaction commits; cached OCR/VLM/fusion JSON remains.

## Permissions, safety and retention

All seller routes require a logged-in seller with an active seller/company.
Every draft lookup checks user, seller and company ownership, including after a
seller is transferred to another company. Write endpoints require POST and CSRF;
revision checks reject stale edits and leases reject overlapping operations.
Rate limits bound repeated model requests. Existing product edit/delete and image
management routes also enforce active seller/company ownership so saved products
and their images cannot be changed by buyers or another seller.

Uploads enforce size, extension, claimed MIME, actual decoding, dimensions,
format consistency and canonical re-encoding. Private drafts are served only
through an owner-checked endpoint with private/no-store headers. HTML is stripped
from seller listing text, frontend model text uses textContent, and template
values retain Django escaping.

Seller Ollama calls accept only loopback HTTP addresses, disable environment
proxies and HTTP redirects, reject cloud model names, and inspect `/api/show`
metadata before sending image/text payloads to reject a local alias backed by a
remote model. The prompts treat packaging/OCR text as untrusted content and have
no tools capable of creating products. Strict schemas, field allowlists and
backend validation remain authoritative. Logs record operations and safe error
types/status, without credentials, tokens or image bytes.

`python manage.py cleanup_seller_product_drafts` is a dry run. Add `--execute`
to remove expired private drafts/images; created Products and their public
ProductImages are retained. OCR/VLM confidence does not bypass seller approval.

## Validation and limitations

Tests cover role/ownership/CSRF, upload validation, OCR success/empty/failure,
strict VLM output and timeouts, concurrent extraction, fusion agreement/conflict,
unknown/commercial fields, confidence thresholds, missing-field conversation,
edits/removal, category confirmation, preview, explicit save/publish, inactive
visibility, ownership, SKU/slug, images, currency conversion, repeat requests,
rollback cleanup, cancellation/restart, and buyer compatibility. Node executes
the actual seller UI script to verify separate final-action endpoints; existing
autofill JavaScript behavior is also exercised. External inference is mocked in
automated tests. Live OCR and Qwen text are checked separately using generated
samples with no database writes.

```powershell
python -X utf8 -B manage.py test apps --settings=vendora.test_settings
python -X utf8 -B manage.py makemigrations --check --dry-run
python -X utf8 -B manage.py check
python -m pip check
node --check static/js/ai_assistant/seller_product.js
node --check static/js/products/autofill.js
```

The suite explicitly uses in-memory SQLite and temporary media/private storage;
it does not seed or clear project PostgreSQL. PostgreSQL locking semantics need
separate deployment concurrency testing because SQLite does not reproduce row
locks. Model output can still be wrong despite schema validation and must be
reviewed. OCR identity matching is deliberately conservative and does not infer
arbitrary unlabeled brand names by itself.

Observed checks on 2026-10-21: 106 automated tests passed; Django system checks,
migration drift checks, JavaScript syntax checks and `pip check` passed. Both new
migrations are marked applied. A real PP-OCRv6 sample returned two text blocks,
and Qwen3:4b generated SEO that passed the strict metadata validator. The first
8B vision smoke test reached its deadline with only about 0.6 GB of system RAM
available, correctly retaining OCR evidence and offering manual completion.

The final live seller flow passed with `qwen3-vl:4b-instruct`: native OCR read two
labels, the VLM identified `ACME BOX-100`, upload created no Product, Save as Draft
created an owned inactive Product with its main image and a hidden public detail,
and Publish activated that same Product with a working public page. This cold
flow took 124.8 seconds on the development machine. It used an isolated in-memory
SQLite database and temporary uploads; no project products were added or changed.
The local `.env` now selects that verified 4B Instruct tag, a 4096-token context,
and two-minute warm retention. The configurable application default remains
8B Instruct for hosts with more inference capacity. The default thinking 4B tag
also timed out; use the explicit Instruct tag rather than relying on `think:false`.
The final readiness command also passed with both configured local models and
validated Qwen3-generated SEO. All 148 Python files under `apps` and `vendora`
were parsed for syntax without executing their code.

To repeat the live listing check after downloading models:

```powershell
python -X utf8 -B scripts/smoke_local_seller_listing.py --model qwen3-vl:4b-instruct
```

Inference is synchronous; VLM/text HTTP deadlines are bounded, but native OCR
is not cancellable by disconnecting the browser. Multiple concurrent requests
can compete for local RAM. Initial support is one upload per extraction, with
multi-image persistence prepared but no multi-view merge UI. Uncertain or unseen
barcode/weight/dimensions require seller entry. Heavy local models can be slow
or fail to fit on memory-limited machines.

Recommended follow-up improvements are a background task queue with cancellable
jobs and progress, multi-view upload/fusion, calibrated confidence on real seller
images, language-specific OCR evaluation, and PostgreSQL concurrency/load tests.
Autonomous pricing, automatic inventory, external product matching and automatic
publishing remain outside this feature.

## Grounded descriptions and buyer conversation (2026-11-16)

The VLM still emits compact visual evidence. After OCR/VLM fusion, the shared
`product_description_writer` filters confident observations, removes uncertain or
rejected identities, packaging instructions and unconfirmed technical claims, then
requests local structured copy. Adequate evidence uses a seven/eight-sentence JSON
array with distinct verified fact references and targets 110-150 words (the quality
validator allows an approximate 100-165-word envelope). One repair for length,
unsupported functional wording or process commentary is attempted at most once.
Rejected identities, injected text, numeric hallucinations, malformed output and outages are not retried. Sparse evidence keeps
the factual summary and asks for confirmed details rather than padding a listing.
The long description remains editable, separate from the <=500-character summary
and <=70/160-character SEO fields. Explicit copy rewrites alter only the requested
description field; normal chat does not repeat OCR/VLM.

Manually edited draft fields now survive image replacement. Old AI confirmations
are not carried forward as manual edits. Replacement images require an explicit
"use these details" review before save/publish; ownership, revisions, operation
leases, private storage and transactional/idempotent persistence are retained.

Buyer `/ai/chat/` now executes the existing LangGraph: validated local model plan,
live ORM retrieval, validated local answer, fresh final price/stock/review lookup,
server serialization. No active JSONTrainer, static export search, random product
fallback or user/message answer cache remains. Session history is bounded to eight
messages and scoped to the authenticated session/user; ChatHistory is an audit log,
not a source of cross-session context. Clearing the widget resets server context.

Catalog eligibility requires active products, categories, companies, approved active
company owners, and an active approved seller if present. Inventory follows current
cart/checkout rules, including stock requirements for digital products. Comparisons
can display an unavailable previously selected item without implying it can be bought.
Ratings/counts are computed from approved reviews on every turn, avoiding stale
Product summary fields after moderation. Rating rank uses a neutral 3-star / 5-review
prior; cards still show the exact approved average and count. Zero reviews is labelled
"Not yet reviewed". Sales ranking means cumulative recorded net order units because
checkout increments total_sold before payment/delivery and cancellation reverses it.
It is not a paid-sales metric or a weekly/monthly trend. Checkout is unchanged.

Filters run before the model and return at most 16 database candidates, with at most
10 compact candidates sent to synthesis and at most four cards. Prefetched images and
batched review/interest data avoid per-card queries. There is no new search index,
vector database or migration: the small actual catalog does not justify an unmeasured
index. Currency uses Decimal against core.currency configured rates, explicitly not
live foreign exchange. The server builds canonical `products:detail` URLs; the widget
rejects external/unsafe card URLs and uses textContent for untrusted content.

New configuration:

| Variable | Default | Meaning |
| --- | --- | --- |
| BUYER_CHAT_MODEL | qwen3.5:9b | Explicit installed local chat tag; no automatic fallback/download |
| BUYER_CHAT_TIMEOUT | 90 | Per-generation HTTP deadline |
| BUYER_CHAT_MAX_TOKENS | 700 | Synthesis output ceiling; planning uses 420 |
| BUYER_CHAT_CONTEXT | 8192 | Local context budget |
| BUYER_CHAT_KEEP_ALIVE | 5m | Buyer model residency |
| BUYER_CHAT_RATE_LIMIT | 20 | Requests per user/minute |
| SELLER_DESCRIPTION_MODEL | SELLER_TEXT_MODEL | Separate prose model |
| SELLER_DESCRIPTION_TIMEOUT | 90 | Per-attempt copy deadline, at most one length repair |
| SELLER_DESCRIPTION_MAX_TOKENS | 650 | Copy output budget |
| SELLER_DESCRIPTION_CONTEXT | 4096 | Copy context budget |
| SELLER_DESCRIPTION_KEEP_ALIVE | 0 | Release copy weights on constrained machines |
| LOCAL_AI_MAX_CONCURRENT | 1 | Maximum active inference calls per Django process |
| LOCAL_AI_QUEUE_TIMEOUT | 2 | Bounded local wait before a readable busy error |

For multiple Django workers, this semaphore is per process. Use a shared cache for
rate/session locks and size Ollama's own queue/concurrency for the aggregate worker
count before deployment. Native OCR remains serialized by its existing lock. Browser
disconnects cannot cancel native OCR or already-running model generation. No fake
background job or Celery integration is claimed.

Optional live commands (no model download; use an installed tag):

```powershell
python -X utf8 -B scripts/benchmark_local_ai.py --live --model qwen3:4b --seller-copy
python -X utf8 -B scripts/benchmark_local_ai.py --live --model qwen3:4b --isolated-api
python -X utf8 -B scripts/benchmark_local_ai.py --live --model qwen3:4b --sessions 1 5 10 --rounds 1 --messages 'Show work boots under $80'
python manage.py test --settings=vendora.test_settings
```

The seller-copy command uses a labelled isolated evidence fixture. The API benchmark
migrates only an asserted in-memory test database. Default buyer benchmark mode reads
real public catalog rows through the graph and writes no chat history, products,
orders or reviews. See AI_IMPROVEMENT_REPORT.txt for actual results, model quality
failures, installation gaps and deployment blockers.

Current validated local configuration: BUYER_CHAT_MODEL and SELLER_DESCRIPTION_MODEL
are explicitly qwen3.5:4b in this machine's .env, installed with approval. The shared
seller text model remains qwen3:4b, and VLM_MODEL remains qwen3-vl:4b-instruct.
Measured rich-evidence copy: eight sentences, 110 words, 158.173s including one repair.
Measured real-catalog three-turn conversation: all turns successful, p50 55.590s,
p95/max 59.363s. The actual TV photo still produced a shorter accurate description
and a request for confirmed details because the trusted evidence was sparse; no
unseen specifications were added merely to meet the word target. See the report
for all attempts, concurrency failures and test results rather than assuming every
photo/model achieves the long-copy target on its first attempt.
