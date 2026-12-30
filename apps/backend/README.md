# DocMind AI - Python FastAPI Backend

FastAPI backend for **DocMind AI**, providing secure authentication with password hashing, document chunking, vector storage via **ChromaDB**, OpenAI `text-embedding-3-large` embeddings, and a multi-model RAG engine supporting **ChatGPT (OpenAI)**, **Google Gemini**, and **Llama 3 (Meta)**.

---

## Features Overview

1. **Password Hashing & Authentication**:
   - Secure user registration and login endpoints.
   - Password hashing powered by `passlib` with `bcrypt`.
   - JWT (JSON Web Token) bearer authorization.

2. **Document Ingestion & Chunking**:
   - Supports `.pdf`, `.docx`, `.doc`, `.txt`, and `.md` file formats.
   - Text extraction and LangChain `RecursiveCharacterTextSplitter`.

3. **Vector Database (ChromaDB)**:
   - Persistent vector storage powered by `chromadb`.
   - Cosine similarity search for top-k document context retrieval.

4. **Embeddings Engine**:
   - OpenAI `text-embedding-3-large` (3072 dimensions) for semantic embeddings.

5. **Multi-LLM RAG Engine**:
   - Dynamically switch model providers on query:
     - **ChatGPT**: OpenAI `gpt-4o` / `gpt-4o-mini`
     - **Google Gemini**: `gemini-1.5-flash` / `gemini-1.5-pro`
     - **Llama**: Local Ollama `llama3` / `llama3.1`

---

## Directory Structure

```
apps/backend/
├── app/
│   ├── api/
│   │   ├── deps.py               # Central FastAPI dependencies (get_db, get_current_user, rate limiting)
│   │   └── v1/
│   │       ├── router.py         # Aggregator router mounting all v1 endpoint routers
│   │       └── endpoints/
│   │           ├── auth.py       # Authentication endpoints (register, login, me, google)
│   │           ├── chat.py       # Models, Thread CRUD, SSE streaming, sync queries
│   │           ├── documents.py  # Document upload, polling, summary, delete
│   │           └── health.py     # System health and model status
│   ├── core/
│   │   ├── config.py             # Pydantic Settings & environment variables
│   │   ├── constants.py          # Application-level constants
│   │   ├── exceptions.py         # Domain exception hierarchy
│   │   ├── logging.py            # Central rotating file and stdout logger
│   │   └── security.py           # Bcrypt password hashing, JWT utils, rate limiter
│   ├── db/
│   │   ├── base.py               # Declarative Base & common helpers
│   │   ├── session.py            # SQLAlchemy engine, SessionLocal, init_db, get_db
│   │   ├── models.py             # User, Document, ConversationThread, ChatMessage models
│   │   └── database.py           # Backward compatibility shim
│   ├── schemas/
│   │   ├── auth.py               # Auth Pydantic request/response schemas
│   │   ├── chat.py               # Chat & thread request/response schemas
│   │   ├── document.py           # Document schemas
│   │   └── documents.py          # Compatibility shim
│   ├── services/
│   │   ├── auth_service.py       # Authentication and user account domain service
│   │   ├── chat_service.py       # Thread lifecycle and chat history domain service
│   │   └── document_service.py   # Document metadata, storage, and cleanup service
│   ├── workers/
│   │   └── ingestion_worker.py   # Background document extraction, chunking, and embedding
│   ├── rag/
│   │   ├── parsing/              # PDF, DOCX, TXT, OCR text extraction
│   │   ├── chunking/             # Semantic recursive text splitter
│   │   ├── embeddings/           # OpenAI, Gemini, local ONNX embeddings
│   │   ├── vectorstore/          # ChromaDB collection lifecycle manager
│   │   ├── retrieval/            # Semantic candidate retrieval & deduplication
│   │   ├── query/                # Query analyzer and understanding models
│   │   ├── prompts/              # Prompt templates & PromptBuilder
│   │   ├── generation/           # Multi-LLM provider router (Claude, OpenAI, Gemini)
│   │   └── pipeline/             # RAG Engine orchestrating full query & summary lifecycle
│   └── main.py                   # FastAPI Application entrypoint
├── tests/
│   ├── smoke/                    # Import and architecture smoke tests
│   ├── rag/                      # RAG quality and embedding tests
│   ├── security/                 # Security, multi-tenant isolation, rate-limiting tests
│   └── api/                      # Full flow and live server verification tests
├── requirements.txt              # Python dependencies
├── .env.example                  # Environment variables template
└── README.md
```

---

## Quick Start & Setup

### 1. Create Python Virtual Environment

```bash
cd backend
python3 -m venv venv
source venv/bin/activate  # On macOS/Linux
# venv\Scripts\activate   # On Windows
```

### 2. Install Dependencies

```bash
pip install -r requirements.txt
```

### 3. Environment Configuration

Copy `.env.example` to `.env` and set your API keys:

```bash
cp .env.example .env
```

Edit `.env`:
```env
OPENAI_API_KEY="sk-..."
GEMINI_API_KEY="AIza..."
OLLAMA_BASE_URL="http://localhost:11434"
```

### 4. Run the Development Server

```bash
uvicorn app.main:app --reload --port 8000
```

The API will be available at:
- **API Root**: `http://localhost:8000/`
- **Interactive Swagger Docs**: `http://localhost:8000/docs`
- **ReDoc Documentation**: `http://localhost:8000/redoc`

---

## API Endpoint Reference

### Authentication (`/api/v1/auth`)
- `POST /api/v1/auth/register` - Create user account (returns JWT token & hashes password with bcrypt)
- `POST /api/v1/auth/login` - Authenticate user credentials
- `GET /api/v1/auth/me` - Get current user profile

### Documents & Vectors (`/api/v1/documents`)
- `POST /api/v1/documents/upload` - Upload PDF/DOCX/TXT document, chunk with LangChain, and store vectors in ChromaDB
- `GET /api/v1/documents` - List all uploaded user documents
- `DELETE /api/v1/documents/{id}` - Delete document and purge its ChromaDB vectors

### Multi-LLM RAG Chat (`/api/v1/chat`)
- `POST /api/v1/chat/query` - Perform RAG query against ChromaDB vectors. Body params:
  ```json
  {
    "document_id": 1,
    "question": "What are the main findings in this document?",
    "model_provider": "chatgpt", // Options: 'chatgpt', 'gemini', 'llama'
    "model_name": "gpt-4o"      // Options: 'gpt-4o', 'gemini-1.5-flash', 'llama3'
  }
  ```
- `GET /api/v1/chat/history` - Retrieve query history
