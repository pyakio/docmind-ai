# 📡 DocMind AI — Complete Backend API Inventory & Contract Audit

**Audit Date:** October 19, 2026  
**Auditor Roles:** Principal Backend Engineer · API Auditor · Application Security Reviewer  
**Repository:** [DocMind AI](https://github.com/pyakio/docmind-ai)  
**Base Application Prefix:** `settings.API_V1_STR = "/api/v1"`  
**Audit Scope:** Every HTTP endpoint defined in the local repository codebase.

---

## 1. Master API Inventory Table

| Method | Effective Endpoint | Purpose | Authentication | Handler Function | Frontend Caller | Implementation Status | Evidence / Source Location |
|---|---|---|---|---|---|---|---|
| `GET` | `/` | Service root and navigation index | Public | `main.py:root` | None | IMPLEMENTED | [main.py:43](../../apps/backend/app/main.py#L43) |
| `GET` | `/api/v1/health` | Health and supported models report | Public | `health.py:health_check` | None | MOCKED / PLACEHOLDER | [health.py:7](../../apps/backend/app/api/v1/health.py#L7) |
| `POST` | `/api/v1/auth/register` | Register new user account with bcrypt | Public (Rate limited) | `auth.py:register` | `authService.register` | TEST-VERIFIED | [auth.py:79](../../apps/backend/app/api/v1/auth.py#L79) |
| `POST` | `/api/v1/auth/login` | Authenticate user & issue JWT | Public (Rate limited) | `auth.py:login` | `authService.login` | TEST-VERIFIED | [auth.py:109](../../apps/backend/app/api/v1/auth.py#L109) |
| `GET` | `/api/v1/auth/me` | Retrieve authenticated user profile | Bearer JWT | `auth.py:read_current_user` | `authService.getCurrentUser` | TEST-VERIFIED | [auth.py:123](../../apps/backend/app/api/v1/auth.py#L123) |
| `POST` | `/api/v1/auth/forgot-password` | Password reset request | Public | `auth.py:forgot_password` | `authService.forgotPassword` | MOCKED / PLACEHOLDER | [auth.py:128](../../apps/backend/app/api/v1/auth.py#L128) |
| `POST` | `/api/v1/auth/google` | Google login / auto-registration | Public | `auth.py:google_login` | `authService.loginWithGoogle` | BROKEN (CRITICAL) | [auth.py:136](../../apps/backend/app/api/v1/auth.py#L136) |
| `POST` | `/api/v1/documents/upload` | Upload file & launch background RAG | Bearer JWT | `documents.py:upload_document` | `documentService.uploadDocument` | TEST-VERIFIED | [documents.py:26](../../apps/backend/app/api/v1/documents.py#L26) |
| `GET` | `/api/v1/documents/status/{document_id}` | Poll ingestion status & chunk count | Bearer JWT | `documents.py:get_document_status` | `documentService.getDocumentStatus` | TEST-VERIFIED | [documents.py:120](../../apps/backend/app/api/v1/documents.py#L120) |
| `GET` | `/api/v1/documents/auto-summary/{document_id}` | Fetch or trigger auto-summary | Bearer JWT | `documents.py:get_auto_summary` | `documentService.getAutoSummary` (Unused in UI) | IMPLEMENTED | [documents.py:141](../../apps/backend/app/api/v1/documents.py#L141) |
| `GET` | `/api/v1/documents` | List current user's documents | Bearer JWT | `documents.py:list_documents` | `documentService.getDocuments` | TEST-VERIFIED | [documents.py:167](../../apps/backend/app/api/v1/documents.py#L167) |
| `DELETE` | `/api/v1/documents/{document_id}` | Delete document, file, and vectors | Bearer JWT | `documents.py:delete_document` | `documentService.deleteDocument` | TEST-VERIFIED | [documents.py:189](../../apps/backend/app/api/v1/documents.py#L189) |
| `GET` | `/api/v1/chat/models` | List available LLM models & default | Public | `chat.py:list_available_models` | None (Frontend hardcodes models) | UNUSED | [chat.py:85](../../apps/backend/app/api/v1/chat.py#L85) |
| `GET` | `/api/v1/chat/threads` | List user conversation threads | Bearer JWT | `chat.py:list_threads` | `chatService.listThreads` | TEST-VERIFIED | [chat.py:96](../../apps/backend/app/api/v1/chat.py#L96) |
| `POST` | `/api/v1/chat/threads` | Create a new conversation thread | Bearer JWT | `chat.py:create_thread` | `chatService.createThread` (Unused in UI) | UNUSED | [chat.py:120](../../apps/backend/app/api/v1/chat.py#L120) |
| `PATCH` | `/api/v1/chat/threads/{thread_id}` | Rename a conversation thread | Bearer JWT | `chat.py:update_thread_title` | `chatService.updateThreadTitle` (Unused in UI) | UNUSED | [chat.py:143](../../apps/backend/app/api/v1/chat.py#L143) |
| `DELETE` | `/api/v1/chat/threads/{thread_id}` | Delete conversation thread & messages | Bearer JWT | `chat.py:delete_thread` | `chatService.deleteThread` | TEST-VERIFIED | [chat.py:163](../../apps/backend/app/api/v1/chat.py#L163) |
| `GET` | `/api/v1/chat/threads/{thread_id}/messages` | Retrieve message history for thread | Bearer JWT | `chat.py:get_thread_messages` | `chatService.getThreadMessages` | TEST-VERIFIED | [chat.py:181](../../apps/backend/app/api/v1/chat.py#L181) |
| `POST` | `/api/v1/chat/stream` | Real-time SSE token stream for RAG | Bearer JWT | `chat.py:stream_rag_chat` | `chatService.streamChat` | TEST-VERIFIED | [chat.py:217](../../apps/backend/app/api/v1/chat.py#L217) |
| `POST` | `/api/v1/chat/query` | Synchronous REST RAG chat endpoint | Bearer JWT | `chat.py:query_rag_chat` | `chatService.queryRag` (Unused in UI) | UNUSED | [chat.py:300](../../apps/backend/app/api/v1/chat.py#L300) |
| `DELETE` | `/api/v1/chat/messages/{message_id}` | Delete single message turn | Bearer JWT | `chat.py:delete_chat_message` | `chatService.deleteMessage` (Unused in UI) | UNUSED | [chat.py:377](../../apps/backend/app/api/v1/chat.py#L377) |

---

## 2. Detailed Endpoint Contracts

### 2.1 Root & Health

#### `GET /`
- **Source:** [main.py:43](../../apps/backend/app/main.py#L43)
- **Purpose:** Root service health and documentation discovery.
- **Headers:** None.
- **Request Body:** None.
- **Response (200 OK):**
  ```json
  {
    "message": "Welcome to DocMind AI Backend API",
    "docs": "/docs",
    "health": "/api/v1/health"
  }
  ```

#### `GET /api/v1/health`
- **Source:** [health.py:7](../../apps/backend/app/api/v1/health.py#L7)
- **Purpose:** Health check confirming API status and model matrix.
- **Headers:** None.
- **Request Body:** None.
- **Response (200 OK):**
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
- **Auditor Note:** Returns hardcoded static JSON without validating DB, ChromaDB, or API keys.

---

### 2.2 Authentication Endpoints

#### `POST /api/v1/auth/register`
- **Source:** [auth.py:79](../../apps/backend/app/api/v1/auth.py#L79)
- **Dependencies:** `check_register_rate_limit`, `get_db`
- **Request Body:** `UserRegisterSchema`
  ```json
  {
    "full_name": "Dr. Sarah Chen",
    "email": "sarah.chen@docmind.ai",
    "password": "SecurePassword2026!",
    "phone_number": "+1234567890" // optional
  }
  ```
- **Success Response (201 Created):** `TokenSchema`
  ```json
  {
    "access_token": "eyJhbGciOi...",
    "token_type": "bearer",
    "user": {
      "id": 1,
      "full_name": "Dr. Sarah Chen",
      "email": "sarah.chen@docmind.ai",
      "phone_number": "+1234567890"
    }
  }
  ```
- **Errors:** 
  - `400 Bad Request`: `"User with this email already exists"`
  - `422 Unprocessable Entity`: Validation error (password < 8 chars, invalid email)
  - `429 Too Many Requests`: Exceeded 10 registrations/min per IP

#### `POST /api/v1/auth/login`
- **Source:** [auth.py:109](../../apps/backend/app/api/v1/auth.py#L109)
- **Dependencies:** `check_login_rate_limit`, `get_db`
- **Request Body:** `UserLoginSchema`
  ```json
  {
    "email": "sarah.chen@docmind.ai",
    "password": "SecurePassword2026!"
  }
  ```
- **Success Response (200 OK):** `TokenSchema` (same format as registration).
- **Errors:**
  - `401 Unauthorized`: `"Incorrect email or password"`
  - `429 Too Many Requests`: Exceeded 10 attempts/min per IP

#### `GET /api/v1/auth/me`
- **Source:** [auth.py:123](../../apps/backend/app/api/v1/auth.py#L123)
- **Dependencies:** `get_current_user` (`Authorization: Bearer <token>`)
- **Success Response (200 OK):** `UserResponseSchema`
  ```json
  {
    "id": 1,
    "full_name": "Dr. Sarah Chen",
    "email": "sarah.chen@docmind.ai",
    "phone_number": "+1234567890"
  }
  ```
- **Errors:** `401 Unauthorized`: `"Could not validate authentication credentials"`

#### `POST /api/v1/auth/forgot-password`
- **Source:** [auth.py:128](../../apps/backend/app/api/v1/auth.py#L128)
- **Request Body:** `ForgotPasswordSchema` (`{"email": "user@example.com"}`)
- **Success Response (200 OK):**
  ```json
  {
    "message": "If an account exists for user@example.com, instructions to reset password have been generated.",
    "status": "success"
  }
  ```
- **Auditor Note:** Mock implementation; no token generated or email sent.

#### `POST /api/v1/auth/google`
- **Source:** [auth.py:136](../../apps/backend/app/api/v1/auth.py#L136)
- **Request Body:** `GoogleLoginSchema` (`{"email": "user@gmail.com", "name": "Google User"}`)
- **Success Response (200 OK):** `TokenSchema` with signed JWT.
- **Security Defect:** **CRITICAL AUTH BYPASS**. Accepts arbitrary email with zero token verification.

---

### 2.3 Document Endpoints

#### `POST /api/v1/documents/upload`
- **Source:** [documents.py:26](../../apps/backend/app/api/v1/documents.py#L26)
- **Headers:** `Authorization: Bearer <token>`, `Content-Type: multipart/form-data`
- **Request Form:** `file`: UploadFile binary
- **Success Response (201 Created):**
  ```json
  {
    "message": "Document uploaded and processing started.",
    "document": {
      "id": 12,
      "filename": "annual_report.pdf",
      "file_size": 245100,
      "status": "processing",
      "vector_collection": "user_1_doc_1792400000_a1b2c3",
      "uploaded_at": "2026-10-19T10:00:00Z"
    }
  }
  ```
- **Errors:**
  - `400 Bad Request`: `"Unsupported file type '.xyz'. Allowed: ..."`
  - `413 Request Entity Too Large`: `"File exceeds maximum allowed upload size of 50 MB."`
  - `500 Internal Server Error`: `"Failed to save uploaded file on server."`

#### `GET /api/v1/documents/status/{document_id}`
- **Source:** [documents.py:120](../../apps/backend/app/api/v1/documents.py#L120)
- **Path Parameters:** `document_id: int`
- **Success Response (200 OK):**
  ```json
  {
    "id": 12,
    "filename": "annual_report.pdf",
    "status": "ready",
    "chunk_count": 14,
    "summary": "This document outlines...",
    "error_message": null,
    "uploaded_at": "2026-10-19T10:00:00Z"
  }
  ```
- **Errors:** `404 Not Found`: `"Document not found."` (Strict tenant isolation).

#### `GET /api/v1/documents/auto-summary/{document_id}`
- **Source:** [documents.py:141](../../apps/backend/app/api/v1/documents.py#L141)
- **Path Parameters:** `document_id: int`
- **Success Response (200 OK):**
  ```json
  {
    "document_name": "annual_report.pdf",
    "summary": "Executive summary content...",
    "status": "ready"
  }
  ```
- **Errors:** `404 Not Found`: `"Document not found."`

#### `GET /api/v1/documents`
- **Source:** [documents.py:167](../../apps/backend/app/api/v1/documents.py#L167)
- **Success Response (200 OK):** Array of document objects ordered by `uploaded_at` descending.

#### `DELETE /api/v1/documents/{document_id}`
- **Source:** [documents.py:189](../../apps/backend/app/api/v1/documents.py#L189)
- **Path Parameters:** `document_id: int`
- **Success Response (200 OK):** `{"message": "Document 'annual_report.pdf' and vectors deleted successfully."}`
- **Errors:** `404 Not Found`: `"Document not found."`

---

### 2.4 Chat & Thread Endpoints

#### `GET /api/v1/chat/models`
- **Source:** [chat.py:85](../../apps/backend/app/api/v1/chat.py#L85)
- **Success Response (200 OK):**
  ```json
  {
    "models": [
      {"id": "claude-sonnet-5", "label": "Claude Sonnet 5", "provider": "anthropic", "badge": "Default · Best all-rounder", "description": "..."},
      {"id": "gpt-5.6-terra", "label": "GPT-5.6 Terra", "provider": "openai", "badge": "Everyday use", "description": "..."},
      {"id": "gemini-3.6-flash", "label": "Gemini 3.6 Flash", "provider": "gemini", "badge": "High speed", "description": "..."}
    ],
    "default_model": "claude-sonnet-5"
  }
  ```

#### `GET /api/v1/chat/threads`
- **Source:** [chat.py:96](../../apps/backend/app/api/v1/chat.py#L96)
- **Success Response (200 OK):** Array of user threads with eager-loaded `message_count`.

#### `POST /api/v1/chat/threads`
- **Source:** [chat.py:120](../../apps/backend/app/api/v1/chat.py#L120)
- **Request Body:** `CreateThreadRequest` (`{"title": "New Conversation"}`)
- **Success Response (201 Created):** `{"id": "thread_171000...", "title": "New Conversation", "created_at": "...", "updated_at": "..."}`

#### `PATCH /api/v1/chat/threads/{thread_id}`
- **Source:** [chat.py:143](../../apps/backend/app/api/v1/chat.py#L143)
- **Request Body:** `UpdateThreadRequest` (`{"title": "Updated Title"}`)
- **Success Response (200 OK):** `{"id": "thread_171000...", "title": "Updated Title"}`
- **Errors:** `404 Not Found`: `"Conversation not found."`

#### `DELETE /api/v1/chat/threads/{thread_id}`
- **Source:** [chat.py:163](../../apps/backend/app/api/v1/chat.py#L163)
- **Success Response (200 OK):** `{"message": "Conversation thread deleted successfully."}`
- **Errors:** `404 Not Found`: `"Conversation not found."`

#### `GET /api/v1/chat/threads/{thread_id}/messages`
- **Source:** [chat.py:181](../../apps/backend/app/api/v1/chat.py#L181)
- **Success Response (200 OK):** Array of message records belonging to the thread.

#### `POST /api/v1/chat/stream`
- **Source:** [chat.py:217](../../apps/backend/app/api/v1/chat.py#L217)
- **Request Body:** `ChatQueryRequest`
  ```json
  {
    "thread_id": "thread_171000...",  // optional
    "document_id": 12,                // optional
    "question": "What is the key takeaway?",
    "model_provider": "anthropic",    // optional
    "model_name": "claude-sonnet-5"   // optional
  }
  ```
- **Response Format:** `text/event-stream` (Server-Sent Events)
  ```
  data: {"type": "start", "thread_id": "thread_171...", "document_id": 12}

  data: {"type": "token", "content": "According to "}

  data: {"type": "token", "content": "the document (page 1)..."}

  data: {"type": "done", "message_id": 45, "thread_id": "thread_171..."}
  ```
- **Error SSE Event:** `data: {"type": "error", "error": "Descriptive error message"}\n\n`
- **HTTP Errors:**
  - `400 Bad Request`: `"Question cannot be empty."`
  - `404 Not Found`: Document not found or belongs to another user.

#### `POST /api/v1/chat/query`
- **Source:** [chat.py:300](../../apps/backend/app/api/v1/chat.py#L300)
- **Purpose:** Synchronous non-streaming equivalent of `/chat/stream`.
- **Request Body:** `ChatQueryRequest`
- **Success Response (200 OK):**
  ```json
  {
    "id": 45,
    "thread_id": "thread_171...",
    "document_id": 12,
    "document_name": "annual_report.pdf",
    "question": "What is the key takeaway?",
    "answer": "The key takeaway is...",
    "found_in_document": true,
    "created_at": "2026-10-19T10:00:00Z"
  }
  ```

#### `DELETE /api/v1/chat/messages/{message_id}`
- **Source:** [chat.py:377](../../apps/backend/app/api/v1/chat.py#L377)
- **Path Parameters:** `message_id: int`
- **Success Response (200 OK):** `{"message": "Message deleted successfully."}`
- **Errors:** `404 Not Found`: `"Message not found."`

---

## 3. Frontend/Backend Integration Mapping & Mismatches

| Feature | Frontend Implementation | Actual Backend Behavior | Mismatch Analysis & Severity | Recommended Remediation |
|---|---|---|---|---|
| **Google Authentication** | `GoogleAccountModal.jsx` displays modal, sends `{email, name}` to `authService.loginWithGoogle()` | [auth.py:136](../../apps/backend/app/api/v1/auth.py#L136) accepts `{email, name}` and generates JWT without verifying with Google | **CRITICAL**: Fake OAuth flow permits complete account takeover for any email | Implement real Google Sign-In button; pass `id_token` to backend for verification via Google SDK |
| **Model Selection** | `chatService.js:5-72` hardcodes `AVAILABLE_MODELS` list | [chat.py:85](../../apps/backend/app/api/v1/chat.py#L85) exposes `GET /chat/models` | **MEDIUM**: Frontend never calls `GET /chat/models`; new models added to backend do not appear in UI | Fetch available models dynamically from `/api/v1/chat/models` |
| **Upload Status Polling** | `Upload.jsx:72` sets status to `"ready"` after 45s timeout | [documents.py:120](../../apps/backend/app/api/v1/documents.py#L120) returns real status (`processing`, `ready`, or `failed`) | **MEDIUM**: Ingestion that fails or runs >45s is falsely displayed as ready | Set status to `"timeout"` or `"processing"` with warning toast |
| **Thread Renaming** | `chatService.js:87` defines `updateThreadTitle` | [chat.py:143](../../apps/backend/app/api/v1/chat.py#L143) implements `PATCH /threads/{id}` | **LOW**: Feature exists in API and service client, but no UI exists in frontend | Add rename action/icon to thread items in `ChatSidebar.jsx` |
| **Message Deletion** | `chatService.js:177` defines `deleteMessage` | [chat.py:377](../../apps/backend/app/api/v1/chat.py#L377) implements `DELETE /messages/{id}` | **LOW**: API implemented, but no trash icon or delete button in `MessageList.jsx` | Add message delete button in UI |
| **Explicit Thread Creation** | `chatService.js:82` defines `createThread` | [chat.py:120](../../apps/backend/app/api/v1/chat.py#L120) implements `POST /threads` | **INFORMATIONAL**: Frontend creates threads implicitly via `/chat/stream` | Harmless architectural redundancy |
| **Synchronous RAG Query** | `chatService.js:102` defines `queryRag` | [chat.py:300](../../apps/backend/app/api/v1/chat.py#L300) implements `POST /query` | **INFORMATIONAL**: Frontend exclusively uses `/chat/stream` SSE | Keep as headless/API-only endpoint |
| **Password Reset** | `authService.js:27` defines `forgotPassword` | [auth.py:128](../../apps/backend/app/api/v1/auth.py#L128) returns static success JSON | **LOW**: No actual password reset flow exists | Implement email delivery with cryptographic token |
| **Source Citation Badges** | `MessageList.jsx:21` expects `(Source: ...)` | `system.py:7` tells LLM to cite naturally (e.g. `the contract (page 4) states...`) | **MEDIUM**: Natural phrasing causes citation regex to miss, hiding citation badge chips | Align system prompt to format citations as `(Source: filename, Page X)` |

---

## 4. API Inventory Statistics & Counting Methodology

### 4.1 Endpoint Totals

- **Total Unique Mounted Endpoints:** **21** (Excluding Swagger `/docs`, ReDoc `/redoc`, and `/openapi.json`)
- **Total Including Framework Documentation Endpoints:** **24**

### 4.2 Grouped by HTTP Method

| HTTP Method | Count | Endpoints |
|---|---|---|
| `GET` | **8** | `/`, `/api/v1/health`, `/api/v1/auth/me`, `/api/v1/documents/status/{id}`, `/api/v1/documents/auto-summary/{id}`, `/api/v1/documents`, `/api/v1/chat/models`, `/api/v1/chat/threads`, `/api/v1/chat/threads/{id}/messages` |
| `POST` | **8** | `/api/v1/auth/register`, `/api/v1/auth/login`, `/api/v1/auth/forgot-password`, `/api/v1/auth/google`, `/api/v1/documents/upload`, `/api/v1/chat/threads`, `/api/v1/chat/stream`, `/api/v1/chat/query` |
| `PATCH` | **1** | `/api/v1/chat/threads/{id}` |
| `DELETE` | **4** | `/api/v1/documents/{id}`, `/api/v1/chat/threads/{id}`, `/api/v1/chat/messages/{id}` |

### 4.3 Public vs. Protected Endpoints

- **Public Endpoints (5):**
  - `GET /`
  - `GET /api/v1/health`
  - `POST /api/v1/auth/register` (Rate limited)
  - `POST /api/v1/auth/login` (Rate limited)
  - `POST /api/v1/auth/forgot-password`
  - `POST /api/v1/auth/google` (Unprotected Google endpoint)
  - `GET /api/v1/chat/models`
- **Protected Endpoints requiring `Authorization: Bearer <token>` (14):**
  - `GET /api/v1/auth/me`
  - `POST /api/v1/documents/upload`
  - `GET /api/v1/documents/status/{document_id}`
  - `GET /api/v1/documents/auto-summary/{document_id}`
  - `GET /api/v1/documents`
  - `DELETE /api/v1/documents/{document_id}`
  - `GET /api/v1/chat/threads`
  - `POST /api/v1/chat/threads`
  - `PATCH /api/v1/chat/threads/{thread_id}`
  - `DELETE /api/v1/chat/threads/{thread_id}`
  - `GET /api/v1/chat/threads/{thread_id}/messages`
  - `POST /api/v1/chat/stream`
  - `POST /api/v1/chat/query`
  - `DELETE /api/v1/chat/messages/{message_id}`

### 4.4 Caller & Usage Summary

- **Endpoints actively called by Frontend UI:** **10**
  - `/auth/register`, `/auth/login`, `/auth/me`, `/auth/google`, `/documents/upload`, `/documents/status/{id}`, `/documents`, `/documents/{id}`, `/chat/threads`, `/chat/threads/{id}/messages`, `/chat/threads/{id}` (DELETE), `/chat/stream`
- **Implemented endpoints with client wrapper but no UI caller:** **6**
  - `/documents/auto-summary/{id}`
  - `/chat/models`
  - `/chat/threads` (POST)
  - `/chat/threads/{id}` (PATCH)
  - `/chat/query` (POST)
  - `/chat/messages/{id}` (DELETE)
- **Frontend API calls with no matching backend route:** **0** (All frontend calls have a matching backend route).
- **Duplicate or conflicting routes:** **0** (No duplicate HTTP paths or methods detected).
