# DocMind AI — Complete API Inventory

**Date:** 2026-10-19  
**Source of truth:** Local working tree — direct code inspection  
**Base path:** All routes mounted under `settings.API_V1_STR` = `/api/v1`  
**App entry:** `apps/backend/app/main.py` → `app.include_router(api_router, prefix="/api/v1")`

> Existing `docs/audits/API_INVENTORY.md` preserved. This is a fresh inventory.

---

## Counting Methodology

Routes are counted by inspecting:
1. `@app.get("/")` on `main.py` (root — NOT under /api/v1)
2. `api_router` includes: `health.router`, `auth.router`, `documents.router`, `chat.router`
3. Each sub-router's `prefix` + route decorator path = effective path

**Total unique mounted routes: 18**

---

## Complete Endpoint Inventory

| # | Method | Effective Path | Auth | Handler | Purpose | Status |
|---|---|---|---|---|---|---|
| 1 | GET | `/` | No | `root()` in `main.py:43` | Welcome/discovery | IMPLEMENTED |
| 2 | GET | `/api/v1/health` | No | `health_check()` in `health.py:7` | Service health | IMPLEMENTED |
| 3 | POST | `/api/v1/auth/register` | No | `register()` in `auth.py:79` | User registration | IMPLEMENTED |
| 4 | POST | `/api/v1/auth/login` | No | `login()` in `auth.py:109` | User login | IMPLEMENTED |
| 5 | GET | `/api/v1/auth/me` | Yes | `read_current_user()` in `auth.py:122` | Current user profile | IMPLEMENTED |
| 6 | POST | `/api/v1/auth/forgot-password` | No | `forgot_password()` in `auth.py:127` | Password reset | MOCKED/STUB |
| 7 | POST | `/api/v1/auth/google` | No | `google_login()` in `auth.py:135` | Google OAuth login | BROKEN (no token verify) |
| 8 | POST | `/api/v1/documents/upload` | Yes | `upload_document()` in `documents.py:26` | Upload document | IMPLEMENTED |
| 9 | GET | `/api/v1/documents/status/{document_id}` | Yes | `get_document_status()` in `documents.py:119` | Poll ingestion status | IMPLEMENTED |
| 10 | GET | `/api/v1/documents/auto-summary/{document_id}` | Yes | `get_auto_summary()` in `documents.py:140` | Get auto-generated summary | IMPLEMENTED |
| 11 | GET | `/api/v1/documents` | Yes | `list_documents()` in `documents.py:166` | List user's documents | IMPLEMENTED |
| 12 | DELETE | `/api/v1/documents/{document_id}` | Yes | `delete_document()` in `documents.py:188` | Delete document + vectors | IMPLEMENTED |
| 13 | GET | `/api/v1/chat/models` | No | `list_available_models()` in `chat.py:85` | List LLM models | IMPLEMENTED* |
| 14 | GET | `/api/v1/chat/threads` | Yes | `list_threads()` in `chat.py:95` | List conversation threads | IMPLEMENTED |
| 15 | POST | `/api/v1/chat/threads` | Yes | `create_thread()` in `chat.py:119` | Create thread | IMPLEMENTED |
| 16 | PATCH | `/api/v1/chat/threads/{thread_id}` | Yes | `update_thread_title()` in `chat.py:142` | Rename thread | IMPLEMENTED |
| 17 | DELETE | `/api/v1/chat/threads/{thread_id}` | Yes | `delete_thread()` in `chat.py:162` | Delete thread + messages | IMPLEMENTED |
| 18 | GET | `/api/v1/chat/threads/{thread_id}/messages` | Yes | `get_thread_messages()` in `chat.py:180` | Get thread messages | IMPLEMENTED |
| 19 | POST | `/api/v1/chat/stream` | Yes | `stream_rag_chat()` in `chat.py:216` | SSE streaming RAG | IMPLEMENTED |
| 20 | POST | `/api/v1/chat/query` | Yes | `query_rag_chat()` in `chat.py:299` | Sync RAG query | IMPLEMENTED |
| 21 | DELETE | `/api/v1/chat/messages/{message_id}` | Yes | `delete_chat_message()` in `chat.py:376` | Delete message | IMPLEMENTED |

*`/chat/models` returns fictional model IDs. See note below.

**Confirmed unique mounted routes: 21** (including root `/`)  
**Note on count:** Root `/` is mounted on app directly, not under api_router. All others are under `/api/v1`.

---

## Detailed Endpoint Contracts

### GET /
- **Auth:** None
- **Response 200:** `{"message": "...", "docs": "/docs", "health": "/api/v1/health"}`

---

### GET /api/v1/health
- **Auth:** None
- **Response 200:**
```json
{
  "status": "online",
  "project": "DocMind AI Backend",
  "embedding_model": "text-embedding-3-large",
  "vector_database": "ChromaDB",
  "supported_llms": [
    {"provider": "anthropic", "models": ["claude-sonnet-5", "claude-opus-5", "claude-haiku-4-5"]},
    {"provider": "openai", "models": ["gpt-5.6-terra", "gpt-5.6-sol", "gpt-5.6-luna", "gpt-4o", "gpt-4o-mini"]},
    {"provider": "gemini", "models": ["gemini-3.6-flash", "gemini-3.1-pro-preview", "gemini-3.5-flash-lite", "gemini-1.5-flash"]}
  ]
}
```
- **Note:** Model names are partly fictional (gpt-5.6-*, gemini-3.*). Internal mapping sends real API calls to gpt-4o, gemini-1.5-flash etc.

---

### POST /api/v1/auth/register
- **Auth:** None (rate-limited: 10/min/IP)
- **Request:**
```json
{"full_name": "str (1-100 chars)", "email": "valid email", "password": "str (8-128 chars)", "phone_number": "optional str"}
```
- **Response 201:**
```json
{"access_token": "JWT", "token_type": "bearer", "user": {"id": int, "full_name": str, "email": str, "phone_number": str|null}}
```
- **Errors:** 400 (email exists), 429 (rate limit)
- **Frontend caller:** `authService.register()` in `features/auth/services/authService.js:4`

---

### POST /api/v1/auth/login
- **Auth:** None (rate-limited: 10/min/IP)
- **Request:**
```json
{"email": "valid email", "password": "str"}
```
- **Response 200:** Same as register (TokenSchema)
- **Errors:** 401 (invalid credentials), 429 (rate limit)
- **Frontend caller:** `authService.login()` in `authService.js:14`

---

### GET /api/v1/auth/me
- **Auth:** Bearer JWT required
- **Response 200:**
```json
{"id": int, "full_name": str, "email": str, "phone_number": str|null}
```
- **Errors:** 401 (invalid/expired token)
- **Frontend caller:** `authService.getCurrentUser()` in `authService.js:22`

---

### POST /api/v1/auth/forgot-password
- **Auth:** None
- **Request:** `{"email": "valid email"}`
- **Response 200:** `{"message": "If an account exists...", "status": "success"}`
- **⚠️ STUB:** No email sent, no reset token created
- **Frontend caller:** `authService.forgotPassword()` in `authService.js:27`

---

### POST /api/v1/auth/google
- **Auth:** None
- **Request:** `{"email": "valid email", "name": "optional str"}`
- **Response 200:** Same as login (TokenSchema)
- **🔴 CRITICAL SECURITY FLAW:** Does NOT verify Google ID token. Any email claim accepted.
- **Frontend caller:** `authService.loginWithGoogle()` in `authService.js:32`

---

### POST /api/v1/documents/upload
- **Auth:** Bearer JWT required
- **Request:** `multipart/form-data` with `file` field
- **Allowed types:** `.pdf .docx .doc .txt .md .png .jpg .jpeg .webp`
- **Max size:** 50 MB (enforced mid-stream)
- **Response 201:**
```json
{
  "message": "Document uploaded and processing started.",
  "document": {"id": int, "filename": str, "file_size": int, "status": "processing", "vector_collection": str, "uploaded_at": datetime}
}
```
- **Errors:** 400 (unsupported type), 413 (too large), 500 (write error)
- **Frontend caller:** `documentService.uploadDocument()` in `documentService.js:4`
- **Note:** Content-Type is overridden to `multipart/form-data` by frontend

---

### GET /api/v1/documents/status/{document_id}
- **Auth:** Bearer JWT required (ownership enforced)
- **Path param:** `document_id: int`
- **Response 200:**
```json
{"id": int, "filename": str, "status": "processing|ready|failed", "chunk_count": int, "summary": str|null, "error_message": str|null, "uploaded_at": datetime}
```
- **Errors:** 401, 404 (not found or wrong owner)
- **Frontend caller:** `documentService.getDocumentStatus()` in `documentService.js:26`

---

### GET /api/v1/documents/auto-summary/{document_id}
- **Auth:** Bearer JWT required (ownership enforced)
- **Path param:** `document_id: int`
- **Response 200:**
```json
{"document_name": str, "summary": str, "status": str}
```
- **Note:** Returns DB-cached summary if present; triggers live LLM summary generation otherwise
- **Frontend caller:** `documentService.getAutoSummary()` in `documentService.js:31`

---

### GET /api/v1/documents
- **Auth:** Bearer JWT required
- **Response 200:** Array of document objects:
```json
[{"id": int, "filename": str, "file_type": str, "file_size": int, "chunk_count": int, "status": str, "summary": str|null, "vector_collection_name": str, "uploaded_at": datetime}]
```
- **Frontend caller:** `documentService.getDocuments()` / `listDocuments()` in `documentService.js:17,22`

---

### DELETE /api/v1/documents/{document_id}
- **Auth:** Bearer JWT required (ownership enforced)
- **Path param:** `document_id: int`
- **Response 200:** `{"message": "Document '...' and vectors deleted successfully."}`
- **Errors:** 401, 404
- **Side effects:** Deletes ChromaDB collection + disk file + DB record
- **Frontend caller:** `documentService.deleteDocument()` in `documentService.js:36`

---

### GET /api/v1/chat/models
- **Auth:** None ⚠️
- **Response 200:**
```json
{
  "models": [{"id": str, "label": str, "provider": str, "badge": str, "description": str}, ...],
  "default_model": "claude-sonnet-5"
}
```
- **Note:** Model IDs include fictional names. Frontend has its own hardcoded list in `chatService.js:5-72`
- **Frontend caller:** Not called by frontend (frontend uses hardcoded list)

---

### GET /api/v1/chat/threads
- **Auth:** Bearer JWT required
- **Response 200:**
```json
[{"id": str, "title": str, "created_at": datetime, "updated_at": datetime, "message_count": int}]
```
- **Frontend caller:** `chatService.listThreads()` in `chatService.js:77`

---

### POST /api/v1/chat/threads
- **Auth:** Bearer JWT required
- **Request:** `{"title": "optional str"}`
- **Response 201:**
```json
{"id": "thread_<timestamp>_<hex6>", "title": str, "created_at": datetime, "updated_at": datetime}
```
- **Frontend caller:** `chatService.createThread()` in `chatService.js:82`

---

### PATCH /api/v1/chat/threads/{thread_id}
- **Auth:** Bearer JWT required (ownership enforced)
- **Path param:** `thread_id: str`
- **Request:** `{"title": "str"}`
- **Response 200:** `{"id": str, "title": str}`
- **Errors:** 401, 404
- **Frontend caller:** `chatService.updateThreadTitle()` in `chatService.js:87`

---

### DELETE /api/v1/chat/threads/{thread_id}
- **Auth:** Bearer JWT required (ownership enforced)
- **Path param:** `thread_id: str`
- **Response 200:** `{"message": "Conversation thread deleted successfully."}`
- **Side effect:** All messages deleted via cascade
- **Frontend caller:** `chatService.deleteThread()` in `chatService.js:92`

---

### GET /api/v1/chat/threads/{thread_id}/messages
- **Auth:** Bearer JWT required (ownership enforced)
- **Path param:** `thread_id: str`
- **Response 200:**
```json
[{"id": int, "thread_id": str, "document_id": int|null, "document_name": str|null, "question": str, "answer": str, "model_used": str, "created_at": datetime}]
```
- **Frontend caller:** `chatService.getThreadMessages()` in `chatService.js:97`

---

### POST /api/v1/chat/stream
- **Auth:** Bearer JWT required
- **Request (JSON):**
```json
{
  "thread_id": "optional str",
  "document_id": "optional int",
  "question": "str (1-4000 chars)",
  "model_provider": "optional: anthropic|openai|gemini",
  "model_name": "optional: model ID"
}
```
- **Response:** `text/event-stream` (SSE)
- **SSE Events:**
  - `data: {"type": "start", "thread_id": str, "document_id": int|null}`
  - `data: {"type": "token", "content": str}` (multiple)
  - `data: {"type": "done", "message_id": int|null, "thread_id": str}`
  - `data: {"type": "error", "error": str}`
- **Errors:** 400 (empty question), 404 (document not found/wrong owner), 401
- **Frontend caller:** `chatService.streamChat()` in `chatService.js:113`
- **Note:** Message saved to DB only after stream completes and if answer is non-empty

---

### POST /api/v1/chat/query
- **Auth:** Bearer JWT required
- **Request:** Same as `/chat/stream`
- **Response 200:**
```json
{
  "id": int, "thread_id": str, "document_id": int|null,
  "document_name": str|null, "question": str, "answer": str,
  "found_in_document": bool, "created_at": datetime
}
```
- **Errors:** 400, 401, 404, 500
- **Frontend caller:** `chatService.queryRag()` in `chatService.js:102`

---

### DELETE /api/v1/chat/messages/{message_id}
- **Auth:** Bearer JWT required (ownership enforced)
- **Path param:** `message_id: int`
- **Response 200:** `{"message": "Message deleted successfully."}`
- **Errors:** 401, 404
- **Frontend caller:** `chatService.deleteMessage()` in `chatService.js:177`

---

## Endpoint Summary

| Metric | Count |
|---|---|
| Total unique mounted routes | 21 |
| Under `/api/v1` | 20 |
| Root `/` only | 1 |
| GET routes | 10 |
| POST routes | 7 |
| PATCH routes | 1 |
| DELETE routes | 3 |
| **Public (no auth)** | 7 |
| **Protected (auth required)** | 14 |
| Frontend-integrated endpoints | 19 |
| Backend endpoints with no frontend caller | 2 (GET `/`, GET `/chat/models`) |
| Frontend calls matching backend exactly | 19/19 ✅ |
| Duplicate routes / conflicting paths | None |
| STUB/MOCKED endpoints | 1 (`/auth/forgot-password`) |
| BROKEN endpoints | 1 (`/auth/google` — no token verify) |

---

## Frontend/Backend Contract Audit

| Feature | Frontend Expectation | Backend Behavior | Evidence | Severity |
|---|---|---|---|---|
| Auth — Register | POST `/auth/register` JSON | ✅ Matches | `authService.js:5`, `auth.py:73` | None |
| Auth — Login | POST `/auth/login` JSON | ✅ Matches | `authService.js:15`, `auth.py:104` | None |
| Auth — Current User | GET `/auth/me` Bearer | ✅ Matches | `authService.js:23`, `auth.py:122` | None |
| Auth — Forgot Password | POST `/auth/forgot-password` | ✅ HTTP match, but STUB | `authService.js:28`, `auth.py:127` | HIGH |
| Auth — Google Login | POST `/auth/google` `{email, name}` | ✅ HTTP match, but BROKEN | `authService.js:33`, `auth.py:135` | CRITICAL |
| Document Upload | POST `/documents/upload` multipart | ✅ Matches | `documentService.js:8`, `documents.py:25` | None |
| Document Status | GET `/documents/status/{id}` | ✅ Matches | `documentService.js:27`, `documents.py:119` | None |
| Auto Summary | GET `/documents/auto-summary/{id}` | ✅ Matches | `documentService.js:31`, `documents.py:140` | None |
| List Documents | GET `/documents` | ✅ Matches | `documentService.js:18`, `documents.py:166` | None |
| Delete Document | DELETE `/documents/{id}` | ✅ Matches | `documentService.js:37`, `documents.py:188` | None |
| Chat Threads List | GET `/chat/threads` | ✅ Matches | `chatService.js:78`, `chat.py:95` | None |
| Create Thread | POST `/chat/threads` | ✅ Matches | `chatService.js:83`, `chat.py:119` | None |
| Rename Thread | PATCH `/chat/threads/{id}` | ✅ Matches | `chatService.js:88`, `chat.py:142` | None |
| Delete Thread | DELETE `/chat/threads/{id}` | ✅ Matches | `chatService.js:93`, `chat.py:162` | None |
| Thread Messages | GET `/chat/threads/{id}/messages` | ✅ Matches | `chatService.js:98`, `chat.py:180` | None |
| SSE Stream | POST `/chat/stream` fetch+SSE | ✅ Matches protocol | `chatService.js:116`, `chat.py:216` | None |
| Sync Query | POST `/chat/query` | ✅ Matches | `chatService.js:103`, `chat.py:299` | None |
| Delete Message | DELETE `/chat/messages/{id}` | ✅ Matches | `chatService.js:178`, `chat.py:376` | None |
| Model List | GET `/chat/models` | Frontend uses hardcoded list; does NOT call backend | `chatService.js:5-72` | LOW |

### Notable Observations

1. **AVAILABLE_MODELS** is duplicated: hardcoded in both `chatService.js` and `generation/router.py`. If the backend model list changes, the frontend won't reflect it automatically.
2. **SSE protocol:** Frontend uses native `fetch` + `ReadableStream` (not `EventSource`). Backend sends `text/event-stream`. The protocol is compatible and correctly handles abort signals.
3. **JWT storage:** Frontend stores token in `localStorage` as `docmind_token`. Interceptor automatically attaches `Authorization: Bearer <token>` on all requests and clears on 401.
4. **Content-Type on upload:** Frontend sets `multipart/form-data` explicitly. FastAPI correctly handles this.
5. **No mismatched HTTP methods** found between frontend and backend.
6. **No mismatched base URLs:** Both use `http://localhost:8000/api/v1` by default; `VITE_API_BASE_URL` env var available for override.

---

*API Inventory generated 2026-10-19. No source files were modified.*
