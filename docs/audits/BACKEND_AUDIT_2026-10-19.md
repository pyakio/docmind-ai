# DocMind AI — Complete Backend Audit

**Date:** 2026-10-19  
**Source of truth:** Local working tree at `/Users/abhaysingh/Pictures/docmind-ai`  
**Git branch:** `main` | **HEAD:** `7557cef`  
**Working-tree status:** Clean (only `docs/audits/` untracked)

> Existing `docs/audits/BACKEND_AUDIT.md` preserved. This is a fresh audit.

---

## 1. Executive Summary

DocMind AI is a FastAPI/Python multi-tenant RAG document assistant backed by SQLite, ChromaDB, and three LLM providers (Anthropic, OpenAI, Gemini).

| Category | Status |
|---|---|
| FastAPI structure | ✅ Well-structured |
| JWT + bcrypt auth | ✅ Correctly implemented |
| Document ingestion pipeline | ✅ Functionally complete |
| Multi-LLM routing | ✅ With fallback |
| ChromaDB vector storage | ✅ Implemented |
| SSE streaming | ✅ Implemented |
| Multi-tenant isolation | ✅ Implemented |
| Google OAuth token verification | 🔴 CRITICAL — Missing |
| Forgot-password | 🔴 STUB — No email/token |
| Missing pip dependencies | 🔴 Pillow, pytesseract absent |
| Fictional model IDs | 🟡 HIGH — User-facing deception |
| In-memory rate limiter | 🟡 Single-process only (documented) |
| Test suite | ⚠️ Live-server only; no pytest unit coverage |

---

## 2. Repository Structure

```
docmind-ai/
├── .github/workflows/ci.yml
├── apps/
│   ├── backend/
│   │   ├── .env.example
│   │   ├── requirements.txt
│   │   ├── app/
│   │   │   ├── main.py              # Entry point
│   │   │   ├── api/v1/              # auth, chat, documents, health, router
│   │   │   ├── core/                # config, logging, security
│   │   │   ├── db/                  # database, models
│   │   │   ├── rag/                 # chunking, embeddings, generation, parsing, pipeline, prompts, query, retrieval, vectorstore
│   │   │   ├── schemas/             # auth, chat, documents
│   │   │   └── workers/             # ingestion_worker
│   │   └── tests/                   # api, rag, security, smoke
│   └── frontend/
│       └── src/
│           ├── api/client.js        # Axios base client
│           └── features/auth|chat|documents/services/
├── data/                            # SQLite DB, ChromaDB, uploads
├── infra/docker/                    # Dockerfile.backend, Dockerfile.frontend, nginx.conf
└── docker-compose.yml
```

### Documentation vs Reality

| Claim | Actual |
|---|---|
| Ollama/Llama 3 support | Config key exists; **no integration code** |
| Google OAuth | Endpoint exists; **no Google token verification** |
| Forgot password with email | Endpoint exists; **returns static string** |
| Model names: GPT-5.6, Gemini 3.6 | **Fictional** — silently mapped to real APIs internally |

---

## 3. Module-by-Module Inventory

### app/main.py (54 lines)
- FastAPI app factory; calls `validate_secret_key_configuration()` and `init_db()` at module import
- Registers CORS middleware; includes `api_router` under `/api/v1`
- Root `GET /` defined directly on app (not under api_router)
- **Issue:** `init_db()` at import time complicates test setup

### app/core/config.py (114 lines)
- Pydantic `BaseSettings`; reads from env/`.env`
- `validate_secret_key_configuration()` blocks production startup with insecure secret
- `OLLAMA_BASE_URL` configured but **no Ollama code anywhere** — dead config

### app/core/security.py (118 lines)
- `CryptContext(schemes=["pbkdf2_sha256", "bcrypt"])` with 72-char truncation
- `InMemoryRateLimiter` — sliding window, per-IP, threading.Lock — **single-process only**
- Global instances: `login_rate_limiter`, `register_rate_limiter` (10 req/min)

### app/core/logging.py (45 lines)
- RotatingFileHandler (10MB, 5 backups) + stdout
- Log dir: `apps/backend/logs/` — may mismatch Docker WORKDIR `/app`

### app/db/database.py (52 lines)
- SQLAlchemy engine; `check_same_thread=False` for SQLite
- `init_db()`: `create_all()` + manual `ALTER TABLE` migrations via `PRAGMA table_info`
- `get_db()`: yield session, always close in finally

### app/db/models.py (71 lines)
Four models: `User`, `ConversationThread`, `Document`, `ChatMessage`
- All cascade `delete-orphan`
- `ChatMessage.thread_id` nullable — orphaned messages possible
- No CHECK constraint on `Document.status`
- No migration tool (Alembic)

### app/api/v1/auth.py (155 lines)
- `POST /auth/register` — rate-limited, bcrypt hash, JWT
- `POST /auth/login` — rate-limited, password verify, JWT
- `GET /auth/me` — returns current user
- `POST /auth/forgot-password` — **STUB: static string, no email, no token**
- `POST /auth/google` — **CRITICAL: no Google token verification**

### app/api/v1/documents.py (211 lines)
- `POST /documents/upload` — ext validation, streaming 50MB cap, background ingestion
- `GET /documents/status/{id}` — ownership-checked polling
- `GET /documents/auto-summary/{id}` — ownership-checked
- `GET /documents` — user's documents list
- `DELETE /documents/{id}` — deletes ChromaDB collection + file + DB record

### app/api/v1/chat.py (394 lines)
- `GET /chat/models` — **No auth** — lists models
- `GET /chat/threads` — auth required
- `POST /chat/threads` — create thread
- `PATCH /chat/threads/{id}` — rename thread
- `DELETE /chat/threads/{id}` — delete thread + messages
- `GET /chat/threads/{id}/messages` — full thread messages
- `POST /chat/stream` — SSE streaming RAG
- `POST /chat/query` — sync RAG
- `DELETE /chat/messages/{id}` — delete message

### app/api/v1/health.py (20 lines)
- `GET /health` — static status + model list
- Lists **fictional model names** (gpt-5.6-terra, gemini-3.6-flash)

### app/workers/ingestion_worker.py (82 lines)
- FastAPI BackgroundTask: extract → chunk → embed → index → summary → status update
- Error path: status="failed", error_message stored
- **Issue:** Uploaded file NOT deleted on ingestion failure → storage leak

### app/rag/parsing/parser.py (111 lines)
- PDF (pypdf, 1000 page max), DOCX (python-docx), TXT, Images (PIL + pytesseract)
- DOCX: all content flattened to Page 1 (no page tracking)
- **Missing from requirements.txt:** `Pillow`, `pytesseract`

### app/rag/chunking/chunker.py (131 lines)
- `RecursiveCharacterTextSplitter` (1200 chars, 200 overlap) from `langchain_text_splitters`
- Content-type classifier: heading, table, code, list, paragraph
- Junk filter: < 15 chars or pure punctuation
- **langchain-text-splitters not pinned in requirements.txt**

### app/rag/embeddings/service.py (168 lines)
- Priority: OpenAI `text-embedding-3-large` → Gemini `text-embedding-004` → local ONNX all-MiniLM-L6-v2
- SHA256 hash in-memory cache (2048 entries, FIFO eviction)
- **Cache not shared across workers**

### app/rag/vectorstore/chroma.py (156 lines)
- `PersistentClient`, cosine space
- Metadata stored: `document_id`, `chunk_index`, `page_number`, `source`
- `delete_collection` called on document delete

### app/rag/retrieval/retriever.py (129 lines)
- Retrieves `top_k * 3` (max 25) candidates, deduplicates to `top_k`
- Similarity: `1.0 - cosine_distance`
- In-memory search cache (500 entries)
- **Cache not invalidated on document deletion**

### app/rag/pipeline/engine.py (327 lines)
- `query_document()` and `query_document_stream()` — full RAG pipeline
- `_detect_intent_and_rewrite()` — 2-word expansion; does NOT use `QueryUnderstandingEngine`
- `_compress_context()` — tiktoken-bounded context assembly

### app/rag/generation/router.py (490 lines)
- `MultiLLMRouter` — Anthropic, OpenAI, Gemini with native SDK streaming
- Model mapping: fictional IDs → real API names (e.g., `gpt-5.6-terra` → `gpt-4o`)
- Anthropic: fallback to `claude-3-5-sonnet-20241022` on `not_found` error
- **No request timeouts configured on any provider**

### app/rag/query/analyzer.py (126 lines)
- `QueryUnderstandingEngine` with intent detection + query rewriting
- **DEAD CODE: Never called from engine.py or anywhere in execution path**

### app/rag/prompts/
- `system.py`: DOCMIND_SYSTEM_INSTRUCTION with prompt injection defense (XML context fencing)
- `summary.py`: Auto-summary instruction + prompt builder
- `builder.py`: Stateless PromptBuilder (QA + summary prompts)
- `ocr.py`: OCR/image header formatters

---

## 4. Architecture & Dependency Map

```
HTTP Request → FastAPI (CORS Middleware)
    → /api/v1/
        ├── health (no auth)
        ├── auth/* (rate-limited register/login)
        ├── documents/* (get_current_user dependency)
        │   └── BackgroundTask: ingest_document_task
        │       → parser.extract_text → chunker.create_chunks
        │       → vector_store.add_document_chunks(embedding_service)
        │       → rag_engine.generate_auto_summary
        └── chat/* (get_current_user dependency)
            → rag_engine.query_document[_stream]
                → retriever.retrieve(embedding_service, vector_store)
                → prompt_builder.build_qa_prompt
                → llm_router_service.generate_response[_stream]
                    → Anthropic / OpenAI / Gemini SDK

Storage: SQLite (SQLAlchemy) + ChromaDB (persistent) + data/uploads/
```

---

## 5. RAG Pipeline Walkthrough

### A. Document Ingestion Flow
1. Upload → ext check → streaming write (50MB cap) → DB record (status=processing)
2. Background: extract text (PDF/DOCX/TXT/image) → chunk (1200/200) → embed → ChromaDB insert
3. Auto-summary via LLM → DB update (status=ready, chunk_count, summary)
4. On error: status=failed, error_message stored; **file NOT deleted**

### B. RAG Query Flow  
1. Auth → ownership check → thread resolution → last 10 messages as history
2. Query rewrite (short query expansion) → embed query → ChromaDB query (top_k×3)
3. Deduplicate → token-bounded context (`[Page N]` blocks, tiktoken)
4. Build prompt (filename + context + history + question) → LLM generate
5. SSE: yield tokens; save ChatMessage after stream completes

### C. Citations
- **Prompt-instructed only** — no structural extraction
- Page numbers appear in `[Page N]` context blocks; LLM can reference them
- LLM can hallucinate page numbers not in context
- `found_in_document` is a boolean set if any chunks were retrieved

---

## 6. Database & Persistence

```sql
users: id, full_name, email(UNIQUE), phone_number, hashed_password, is_active, created_at
conversation_threads: id(TEXT PK), user_id(FK), title, created_at, updated_at
documents: id, user_id(FK), filename, file_type, file_size, file_path, chunk_count,
           vector_collection_name, status, summary, error_message, uploaded_at
chat_messages: id, thread_id(FK nullable), user_id(FK), document_id(FK nullable),
               question, answer, model_used, created_at
```

**Migration:** Manual ALTER TABLE via PRAGMA checks in init_db() — not tracked, not portable to PostgreSQL

**Key Data Integrity Issues:**
- Failed ingestion: file stays on disk (storage leak)
- Document deletion: if delete_collection() throws, DB and file may not be cleaned
- `file_path` stored as absolute path → breaks on volume remount
- No CHECK constraint on Document.status

---

## 7. Authentication & Security Findings

| Severity | ID | Finding | Evidence |
|---|---|---|---|
| 🔴 CRITICAL | SEC-001 | Google OAuth accepts any email without verifying Google ID token → account takeover | `auth.py:135-154` |
| 🔴 HIGH | SEC-002 | Forgot-password is a stub: no email sent, no reset token | `auth.py:127-133` |
| 🟡 MEDIUM | SEC-003 | File upload validates extension only, not MIME type | `documents.py:34-40` |
| 🟡 MEDIUM | SEC-004 | In-memory rate limiter bypassed with multiple workers; also bypassed in Docker (TRUST_PROXY_HEADERS=false + nginx X-Forwarded-For) | `security.py:46-52`, `nginx.conf` |
| 🟡 MEDIUM | SEC-005 | `detail=str(e)` in HTTP 500 exposes internal exception messages | `chat.py:374` |
| 🟡 LOW | SEC-006 | `GET /chat/models` unauthenticated — minor info disclosure | `chat.py:85` |
| ✅ PASS | SEC-007 | JWT HS256 + 24h expiry, correct decode/verify | `auth.py:59-66` |
| ✅ PASS | SEC-008 | bcrypt + 72-char truncation | `security.py:13-21` |
| ✅ PASS | SEC-009 | Multi-tenant ownership enforcement on all document/thread/message ops | `documents.py`, `chat.py` |
| ✅ PASS | SEC-010 | Prompt injection defense via XML context fencing + system directive | `prompts/system.py` |
| ✅ PASS | SEC-011 | Filename sanitization + Path().name() prevents path traversal | `documents.py:33-49` |
| ✅ PASS | SEC-012 | All DB queries use ORM parameterization — no SQL injection | All query sites |

**SEC-001 Attack Scenario:**
```
POST /api/v1/auth/google
{"email": "victim@gmail.com", "name": "Attacker"}
→ Receives valid JWT for victim's account
```
No Google ID token is required. Any email claim is accepted unconditionally.

**Fix:** Use `google-auth` library: `id_token.verify_oauth2_token(credential, requests.Request(), CLIENT_ID)` and use only the verified `email` field.

---

## 8. Testing & Deployment

### Test Coverage

| Area | Covered | Method |
|---|---|---|
| Auth register/login/JWT | ✅ | TestClient (verify_flow.py, security test) |
| Rate limiting | ✅ | TestClient (security test) |
| Multi-tenant isolation | ✅ | TestClient (security test) |
| Google OAuth flaw | ❌ | Not tested |
| Forgot password stub | ❌ | Not tested |
| OCR image upload | ❌ | Not tested |
| QueryUnderstandingEngine | ❌ | Dead code, untested |
| LLM provider errors/timeouts | Partial | Mock (rag_quality.py) |
| ChromaDB delete sync | ❌ | Not tested |

### CI/CD Issues
- Tests run as plain Python scripts, not via `pytest` — no fixtures, no coverage
- Security test (`test_security_rag_isolation.py`) NOT in CI pipeline
- No coverage threshold gate

### Docker/Deployment Issues
- Single uvicorn worker in CMD (no `--workers`)
- No `HEALTHCHECK` in Dockerfile
- API keys not set in docker-compose — must be injected externally
- Log directory path may mismatch Docker WORKDIR
- `TRUST_PROXY_HEADERS=false` with nginx X-Forwarded-For → rate limiter sees Docker bridge IP

---

## 9. Gap Analysis (Prioritized)

### P0 — Critical

| ID | Finding | Location |
|---|---|---|
| P0-001 | Google OAuth account takeover | `auth.py:135` |
| P0-002 | Pillow + pytesseract missing from requirements.txt → image upload crashes | `requirements.txt` |

### P1 — Core Functionality Broken

| ID | Finding | Location |
|---|---|---|
| P1-001 | Forgot-password stub (no email, no reset flow) | `auth.py:127` |
| P1-002 | Ollama advertised; no code exists | config, README |
| P1-003 | langchain-text-splitters not pinned | `requirements.txt` |
| P1-004 | Ingestion failure leaves file on disk | `ingestion_worker.py:69` |

### P2 — Important

| ID | Finding | Location |
|---|---|---|
| P2-001 | QueryUnderstandingEngine dead code | `rag/query/analyzer.py` |
| P2-002 | /chat/models unauthenticated | `chat.py:85` |
| P2-003 | Citations not structurally guaranteed | `engine.py`, `system.py` |
| P2-004 | Retrieval cache not invalidated on delete | `retriever.py:119` |
| P2-005 | Rate limiter bypassed in Docker (proxy header mismatch) | `nginx.conf`, `config.py` |
| P2-006 | Security test not in CI | `.github/workflows/ci.yml` |
| P2-007 | DOCX loses page structure | `parser.py:67` |
| P2-008 | str(e) in 500 response exposes internals | `chat.py:374` |

### P3 — Technical Debt

| ID | Finding | Location |
|---|---|---|
| P3-001 | No Alembic/migration tracking | `database.py` |
| P3-002 | Fictional model IDs user-facing | `health.py`, `chatService.js` |
| P3-003 | No HTTP timeouts on LLM clients | `generation/router.py` |
| P3-004 | file_path stored as absolute path | `models.py:45` |
| P3-005 | No Dockerfile HEALTHCHECK | `Dockerfile.backend` |
| P3-006 | init_db() at import time | `main.py:20` |

---

## 10. Remediation Roadmap (Top 10)

| # | Fix | Priority | Effort |
|---|---|---|---|
| 1 | Fix Google OAuth: verify Google ID token with `google-auth` | P0 | Medium |
| 2 | Add `Pillow>=10.0.0`, `pytesseract>=0.3.10` to requirements.txt | P0 | Trivial |
| 3 | Implement forgot-password: reset token + email via SMTP/SendGrid | P1 | High |
| 4 | Delete uploaded file on ingestion failure in ingestion_worker.py | P1 | Trivial |
| 5 | Pin `langchain-text-splitters` in requirements.txt | P1 | Trivial |
| 6 | Set `TRUST_PROXY_HEADERS=true` in docker-compose or adjust nginx | P2 | Low |
| 7 | Purge retrieval cache in delete_document endpoint | P2 | Trivial |
| 8 | Add security test to CI; switch from script execution to pytest | P2 | Medium |
| 9 | Wire QueryUnderstandingEngine into engine.py (or remove it) | P2 | Medium |
| 10 | Add HTTP timeout to all LLM provider clients | P3 | Low |

---

*Audit generated 2026-10-19. No source files were modified.*
