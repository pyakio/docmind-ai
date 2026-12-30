# DocMind AI — Project Structure & Architecture Guide

This document is the definitive architectural map of the DocMind AI repository for core engineers, contributors, and new team members.

---

## 1. Final Project Tree

```
docmind-ai/
├── apps/
│   ├── frontend/                         # React 19 + Vite 8 SPA
│   │   ├── public/                       # Static public assets (favicons, SVGs)
│   │   ├── src/
│   │   │   ├── app/                      # App root component and providers
│   │   │   │   └── App.jsx
│   │   │   ├── api/                      # Central Axios API client with token interceptor
│   │   │   │   └── client.js
│   │   │   ├── components/               # Presentation & layout components (Navbar, Hero, Footer, Features, ChatPreview, ErrorBoundary, ProtectedRoute)
│   │   │   ├── features/                 # Domain-driven feature modules
│   │   │   │   ├── auth/                 # GoogleAccountModal, SocialLoginButtons, AuthContext, useAuth, authService
│   │   │   │   ├── chat/                 # ChatSidebar, Composer, MessageList, chatService
│   │   │   │   └── documents/            # documentService
│   │   │   ├── pages/                    # Route pages (Landing, Login, Register, ForgotPassword, Chat, Upload, NotFound)
│   │   │   ├── routes/                   # AppRoutes route definitions
│   │   │   ├── index.css                 # Tailwind design system
│   │   │   └── main.jsx                  # Application entry point
│   │   ├── package.json                  # Frontend dependencies and build scripts
│   │   ├── vite.config.js                # Vite build configuration
│   │   ├── index.html                    # Single-page application HTML entry
│   │   └── README.md
│   │
│   └── backend/                          # Python FastAPI Modular Production Backend
│       ├── app/
│       │   ├── api/                      # API Delivery Layer
│       │   │   ├── deps.py               # Shared FastAPI dependencies (get_db, get_current_user, rate limiting)
│       │   │   ├── __init__.py           # Re-exports api_router and deps
│       │   │   └── v1/                   # Versioned HTTP API (v1)
│       │   │       ├── router.py         # Aggregator router mounting all v1 endpoint routers
│       │   │       ├── endpoints/        # Modular HTTP Route Handlers
│       │   │       │   ├── __init__.py   # Re-exports endpoint routers
│       │   │       │   ├── auth.py       # Register, Login, Me, Forgot Password, Google OAuth
│       │   │       │   ├── documents.py  # Upload, Status Polling, Auto Summary, Deletion
│       │   │       │   ├── chat.py       # Models, Thread CRUD, SSE Stream, Sync Query
│       │   │       │   └── health.py     # System healthcheck and model status
│       │   │       ├── auth.py           # Backward-compatibility shim
│       │   │       ├── documents.py      # Backward-compatibility shim
│       │   │       ├── chat.py           # Backward-compatibility shim
│       │   │       └── health.py         # Backward-compatibility shim
│       │   ├── core/                     # Cross-cutting infrastructure
│       │   │   ├── config.py             # Pydantic BaseSettings & environment configuration
│       │   │   ├── constants.py          # Application constants (statuses, providers, tokens)
│       │   │   ├── exceptions.py         # Custom domain & application exception hierarchy
│       │   │   ├── logging.py            # Centralized rotating file and stdout logger
│       │   │   ├── security.py           # Bcrypt password hashing, JWT creation, in-memory rate limiter
│       │   │   └── __init__.py           # Re-exports settings, security, logging, constants, exceptions
│       │   ├── db/                       # Relational database persistence layer
│       │   │   ├── base.py               # SQLAlchemy Base declarative base & common DB helpers (utc_now)
│       │   │   ├── session.py            # Engine initialization, SessionLocal, get_db, init_db
│       │   │   ├── models.py             # Declarative ORM models (User, Document, ConversationThread, ChatMessage)
│       │   │   ├── database.py           # Compatibility shim re-exporting base and session
│       │   │   └── __init__.py           # Re-exports base, session, and models
│       │   ├── schemas/                  # Pydantic request/response validation contracts
│       │   │   ├── auth.py               # Auth request/response schemas
│       │   │   ├── chat.py               # Chat & thread request/response schemas
│       │   │   ├── document.py           # Document schemas (DocumentMeta, Upload, Status, ListItem)
│       │   │   ├── documents.py          # Compatibility shim re-exporting document.py
│       │   │   └── __init__.py           # Re-exports all schemas
│       │   ├── services/                 # Domain business logic services
│       │   │   ├── auth_service.py       # User registration, login verification, token generation
│       │   │   ├── chat_service.py       # Thread CRUD, message persistence, context resolution
│       │   │   ├── document_service.py   # Document metadata persistence, file pathing, vectorstore cleanup
│       │   │   └── __init__.py           # Re-exports domain services
│       │   ├── workers/                  # Background worker jobs
│       │   │   ├── ingestion_worker.py   # Asynchronous document parsing, chunking, embedding & indexing
│       │   │   └── __init__.py
│       │   ├── rag/                      # Complete Decomposed RAG Lifecycle
│       │   │   ├── parsing/              # PDF, DOCX, TXT, and OCR Image text extraction
│       │   │   │   └── parser.py
│       │   │   ├── chunking/             # Semantic recursive splitting & metadata enrichment
│       │   │   │   └── chunker.py
│       │   │   ├── embeddings/           # Dense embeddings (OpenAI, Gemini, local ONNX)
│       │   │   │   └── service.py
│       │   │   ├── vectorstore/          # ChromaDB collection lifecycle & raw storage operations
│       │   │   │   └── chroma.py
│       │   │   ├── retrieval/            # Semantic candidate retrieval, score normalization, deduplication
│       │   │   │   └── retriever.py
│       │   │   ├── query/                # Query understanding, intent classification & rewriting
│       │   │   │   ├── analyzer.py
│       │   │   │   └── models.py
│       │   │   ├── prompts/              # System instructions, prompt templates & assembly
│       │   │   │   ├── builder.py
│       │   │   │   ├── system.py
│       │   │   │   ├── qa.py
│       │   │   │   ├── summary.py
│       │   │   │   └── ocr.py
│       │   │   ├── generation/           # Multi-LLM provider router (Claude, OpenAI, Gemini)
│       │   │   │   └── router.py
│       │   │   ├── pipeline/             # RAG Engine orchestrating retrieval, compression, generation
│       │   │   │   └── engine.py
│       │   │   └── __init__.py
│       │   └── main.py                   # FastAPI Application factory & entrypoint
│       ├── tests/                        # Backend test suites
│       │   ├── conftest.py               # Test discovery and path configuration
│       │   ├── smoke/                    # Architecture import smoke test
│       │   │   └── test_smoke.py
│       │   ├── rag/                      # RAG and embedding quality tests
│       │   │   └── test_rag_quality.py
│       │   ├── security/                 # Multi-tenant and security isolation tests
│       │   │   └── test_security_rag_isolation.py
│       │   ├── api/                      # End-to-end and live server verification
│       │   │   ├── verify_all_qa_pass.py
│       │   │   └── test_live_server.py
│       │   └── verify_flow.py            # Complete end-to-end API test suite
│       ├── requirements.txt              # Backend Python dependencies
│       ├── .env.example                  # Backend environment template
│       └── README.md
│
├── data/                                 # Data root (git-ignored runtime storage)
│   ├── uploads/                          # User uploaded documents
│   ├── chromadb/                         # ChromaDB persistent vector database
│   └── docmind.db                        # SQLite relational database
│
├── docs/                                 # Centralized Documentation
│   ├── architecture/
│   │   └── PROJECT_STRUCTURE.md          # Architecture and structural guidelines (this file)
│   ├── api/
│   │   └── API_REFERENCE.md              # REST and SSE API endpoint specifications
│   ├── rag/
│   │   └── RAG_PIPELINE.md               # RAG ingestion and retrieval lifecycle
│   ├── development/
│   │   └── GETTING_STARTED.md            # Local developer onboarding
│   └── engineering-journal.md            # Architectural decisions log
│
├── scripts/                              # Automation scripts
│   ├── run_backend.sh                    # Launch FastAPI development server
│   └── run_frontend.sh                   # Launch Vite frontend dev server
│
├── infra/                                # Infrastructure and deployment
│   └── docker/
│       ├── Dockerfile.backend            # Production backend container with OCR tools
│       ├── Dockerfile.frontend           # Multi-stage frontend container with Nginx
│       └── nginx.conf                    # Nginx reverse proxy configuration
│
├── .github/
│   └── workflows/
│       └── ci.yml                        # GitHub Actions CI workflow
│
├── .gitignore                            # Production-grade gitignore
├── README.md                             # Repository root documentation
└── docker-compose.yml                    # Multi-container local orchestration
```

---

## 2. Architecture Principles & Layer Separation

1. **API Layer (`app/api/` & `app/api/v1/endpoints/`):**
   Strictly handles HTTP delivery logic: request parsing, status codes, query/path parameters, and response serialization. Uses `app/api/deps.py` for standard FastAPI dependency injection (`get_db`, `get_current_user`, rate-limit enforcement). Contains zero direct persistence or vector manipulation logic; delegates directly to domain services.

2. **Services Layer (`app/services/`):**
   Coordinates business operations, transactional database queries, and external engine calls.
   - `auth_service.py`: User registration check, password hashing/verification, Google account handling, token payload formatting.
   - `document_service.py`: Document ownership queries, upload file metadata persistence, sanitized disk pathing, and vector collection cleanup.
   - `chat_service.py`: Multi-turn context resolution, thread CRUD, message persistence, and conversation history windowing.

3. **Schemas Layer (`app/schemas/`):**
   Houses all Pydantic contracts for incoming request payloads and outgoing response models. Keeps validation logic strictly separated from SQLAlchemy ORM entities.

4. **Core Layer (`app/core/`):**
   Contains cross-cutting application configuration (`config.py`), application constants (`constants.py`), domain exception hierarchy (`exceptions.py`), centralized rotating logging (`logging.py`), and cryptographic password/token utilities (`security.py`).

5. **Database Layer (`app/db/`):**
   Manages the relational database lifecycle:
   - `base.py`: Defines SQLAlchemy `Base` declarative base and common DB helpers (`utc_now`).
   - `session.py`: Handles engine configuration, `SessionLocal` factory, startup table creation, schema column migrations (`init_db`), and request session dependency (`get_db`).
   - `models.py`: Declarative ORM models (`User`, `Document`, `ConversationThread`, `ChatMessage`).

6. **Workers Layer (`app/workers/`):**
   Houses background tasks dispatched via FastAPI `BackgroundTasks` (e.g. `ingest_document_task`). Decouples compute-heavy extraction, chunking, embedding, vectorstore insertion, and auto-summarization from the upload HTTP request.

7. **RAG Layer (`app/rag/`):**
   Logically separates every step of the RAG lifecycle:
   - `parsing/`: OCR and document extraction (PDF, DOCX, TXT, images).
   - `chunking/`: Semantic text splitting and chunk metadata creation.
   - `embeddings/`: Multi-provider vectorization (OpenAI, Gemini, local ONNX).
   - `vectorstore/`: ChromaDB collection management and raw storage operations.
   - `retrieval/`: Semantic candidate retrieval, score normalization, deduplication.
   - `query/`: Intent classification and rewriting.
   - `prompts/`: Template management and prompt assembly.
   - `generation/`: Multi-LLM routing (Claude, OpenAI, Gemini) and SSE streaming.
   - `pipeline/`: End-to-end orchestration and context compression.

---

## 3. Data Flow Diagrams

### API Request Flow
```
HTTP Client
    │
    ▼
FastAPI Router (app/api/v1/router.py)
    │
    ▼
Endpoint Handler (app/api/v1/endpoints/*.py)
    ├── 1. Dependencies (app/api/deps.py: get_db, get_current_user, rate limiter)
    ├── 2. Domain Service (app/services/*_service.py)
    │       ├── Database Layer (app/db/session.py, models.py)
    │       └── RAG Engine / Worker (app/rag/pipeline/engine.py, app/workers/)
    └── 3. Serialized Response (app/schemas/*.py)
```

### Document Ingestion Flow
```
User Document Upload
       │
       ▼
HTTP Endpoint (app/api/v1/endpoints/documents.py)
       │
       ▼ (spawns BackgroundTask)
Ingestion Worker (app/workers/ingestion_worker.py)
       ├── 1. Parser (app/rag/parsing/parser.py) ➔ Extract text with [Page N] tags
       ├── 2. Chunker (app/rag/chunking/chunker.py) ➔ Semantic LangChain chunks
       ├── 3. Embedder (app/rag/embeddings/service.py) ➔ Dense float vectors
       ├── 4. VectorStore (app/rag/vectorstore/chroma.py) ➔ ChromaDB insertion
       └── 5. Pipeline (app/rag/pipeline/engine.py) ➔ Auto-summary generation & DB update
```

### Chat Query Flow
```
User Chat Query
       │
       ▼
HTTP Endpoint (app/api/v1/endpoints/chat.py: /stream or /query)
       │
       ├── Chat Service (app/services/chat_service.py: resolve doc & thread, load history)
       │
       ▼
RAG Engine (app/rag/pipeline/engine.py)
       ├── 1. Query Analyzer (app/rag/query/analyzer.py) ➔ Intent & query rewrite
       ├── 2. VectorStore (app/rag/vectorstore/chroma.py) ➔ Top-K candidate search
       ├── 3. Deduplication & Filtering ➔ Remove near-duplicates
       ├── 4. Context Compressor ➔ Pack sentences up to token budget
       ├── 5. Prompt Builder (app/rag/prompts/builder.py) ➔ Context + History + Query
       └── 6. LLM Router (app/rag/generation/router.py) ➔ Stream tokens via SSE
```

---

## 4. Developer Extension Guide

### How to add a new API endpoint?
1. Define request and response schemas in `apps/backend/app/schemas/`.
2. Implement business operations in the appropriate service in `apps/backend/app/services/`.
3. Add router endpoint in `apps/backend/app/api/v1/endpoints/<domain>.py`.
4. If creating a new domain endpoint file, register it in `apps/backend/app/api/v1/endpoints/__init__.py` and include the router in `apps/backend/app/api/v1/router.py`.

### How to add a new Pydantic Schema?
1. Open or create the appropriate domain schema file under `apps/backend/app/schemas/`.
2. Inherit from `pydantic.BaseModel` and declare typed fields.
3. Export the schema in `apps/backend/app/schemas/__init__.py`.

### How to add a new Database Model?
1. In `apps/backend/app/db/models.py`, define a class inheriting from `Base` (from `app.db.base`).
2. Define `__tablename__`, primary key, columns, and foreign keys.
3. If SQLite requires new runtime columns, add an idempotent migration check in `init_db()` in `apps/backend/app/db/session.py`.
4. Export the model in `apps/backend/app/db/__init__.py`.

### How to add a new Domain Service?
1. Create `apps/backend/app/services/<domain>_service.py`.
2. Define a service class encapsulating queries and state transitions.
3. Instantiate and export a module-level singleton instance (e.g. `user_service = UserService()`).
4. Re-export in `apps/backend/app/services/__init__.py`.

### How to add a new RAG Retriever or Search Strategy?
1. Add retrieval logic to `apps/backend/app/rag/vectorstore/chroma.py` or create a new retriever under `apps/backend/app/rag/retrieval/`.
2. Integrate the search strategy in `apps/backend/app/rag/pipeline/engine.py:query_document()`.

### How to add a new Embedding Provider?
1. Open `apps/backend/app/rag/embeddings/service.py`.
2. Add provider configuration check in `__init__()`.
3. Add provider call method in `_generate_batch_embeddings()`.
4. Add new model settings to `apps/backend/app/core/config.py`.

### How to add a new LLM Provider?
1. Open `apps/backend/app/rag/generation/router.py`.
2. Add the models to `AVAILABLE_MODELS` list.
3. Implement `_call_<provider>()` and `_stream_<provider>()` methods in `MultiLLMRouter`.
4. Add provider routing check in `_resolve_provider_and_model()`.

### How to add a new Test?
- RAG / Embedding tests: Add to `apps/backend/tests/rag/`.
- Security / Multi-tenant tests: Add to `apps/backend/tests/security/`.
- API / Flow tests: Add to `apps/backend/tests/api/`.
- Smoke / Import tests: Add to `apps/backend/tests/smoke/`.

### How to add a new Background Worker?
1. Define the worker function in `apps/backend/app/workers/`.
2. Dispatch via FastAPI `BackgroundTasks.add_task(...)` from your API endpoint handler.
