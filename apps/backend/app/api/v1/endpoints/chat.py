"""Chat orchestration endpoints: model discovery, conversation threads, SSE streaming, and sync queries."""

import json
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import get_db, get_current_user
from app.db.session import SessionLocal
from app.db.base import utc_now
from app.db.models import ConversationThread, User
from app.services.chat_service import chat_service
from app.rag.pipeline.engine import rag_engine
from app.rag.generation.router import AVAILABLE_MODELS, DEFAULT_MODEL_ID
from app.schemas.chat import CreateThreadRequest, UpdateThreadRequest, ChatQueryRequest
from app.core.exceptions import DocumentNotFoundError
from app.core.logging import get_logger, sanitize_log_value

logger = get_logger(__name__)

router = APIRouter(prefix="/chat", tags=["DocMind AI Chat Orchestrator"])


def _resolve_context(db: Session, user_id: int, document_id: int | None, thread_id: str | None, question_text: str):
    """Wrapper adapting ChatService context resolution to HTTP exceptions."""
    try:
        return chat_service.resolve_chat_context(
            db=db,
            user_id=user_id,
            document_id=document_id,
            thread_id=thread_id,
            question_text=question_text
        )
    except DocumentNotFoundError as err:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=err.message
        )


# --- Model Endpoints ---

@router.get("/models")
def list_available_models():
    """List available LLM models across Claude, OpenAI, and Gemini."""
    return {
        "models": AVAILABLE_MODELS,
        "default_model": DEFAULT_MODEL_ID
    }


# --- Thread Endpoints ---

@router.get("/threads")
def list_threads(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """List all conversation threads with eager-loaded message counts (no N+1 queries)."""
    return chat_service.list_threads(db, current_user.id)


@router.post("/threads", status_code=status.HTTP_201_CREATED)
def create_thread(
    req: CreateThreadRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Create a new conversation thread."""
    thread = chat_service.create_thread(db, current_user.id, req.title)
    return {
        "id": thread.id,
        "title": thread.title,
        "created_at": thread.created_at,
        "updated_at": thread.updated_at
    }


@router.patch("/threads/{thread_id}")
def update_thread_title(
    thread_id: str,
    req: UpdateThreadRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Rename a conversation thread."""
    thread = chat_service.update_thread_title(db, thread_id, current_user.id, req.title)
    if not thread:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return {"id": thread.id, "title": thread.title}


@router.delete("/threads/{thread_id}")
def delete_thread(
    thread_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete a conversation thread and all its messages."""
    deleted = chat_service.delete_thread(db, thread_id, current_user.id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return {"message": "Conversation thread deleted successfully."}


@router.get("/threads/{thread_id}/messages")
def get_thread_messages(
    thread_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Retrieve full conversation messages for a thread."""
    messages = chat_service.get_thread_messages(db, thread_id, current_user.id)
    if messages is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    return [
        {
            "id": m.id,
            "thread_id": m.thread_id,
            "document_id": (
                m.document_id
                if m.document is None
                or (m.document.user_id == current_user.id and m.document.status != "deleting")
                else None
            ),
            "document_name": (
                m.document.filename
                if m.document
                and m.document.user_id == current_user.id
                and m.document.status != "deleting"
                else None
            ),
            "question": m.question,
            "answer": m.answer,
            "model_used": m.model_used,
            "created_at": m.created_at
        }
        for m in messages
    ]


# --- Chat & Streaming Endpoints ---

@router.post("/stream")
def stream_rag_chat(
    req: ChatQueryRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Server-Sent Events (SSE) streaming chat endpoint with multi-turn memory and robust error events."""
    question_text = req.question.strip()
    if not question_text:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Question cannot be empty.")

    doc, thread, formatted_history = _resolve_context(
        db=db,
        user_id=current_user.id,
        document_id=req.document_id,
        thread_id=req.thread_id,
        question_text=question_text
    )

    collection_name = doc.vector_collection_name if doc else None
    filename_to_pass = doc.filename if doc else "document.pdf"
    user_id = current_user.id
    thread_id = thread.id
    doc_id = doc.id if doc else None
    model_provider = req.model_provider
    model_name = req.model_name

    # Release the request-scoped DB connection before SSE streaming begins so the
    # generator's save session cannot starve the connection pool under concurrent streams.
    db.close()

    def sse_event_generator():
        collected_tokens = []
        try:
            # Yield initial metadata
            yield f"data: {json.dumps({'type': 'start', 'thread_id': thread_id, 'document_id': doc_id})}\n\n"

            # Stream tokens
            for token in rag_engine.query_document_stream(
                collection_name=collection_name,
                query=question_text,
                filename=filename_to_pass,
                model_provider=model_provider,
                model_name=model_name,
                messages=formatted_history
            ):
                collected_tokens.append(token)
                yield f"data: {json.dumps({'type': 'token', 'content': token})}\n\n"

            full_answer = "".join(collected_tokens)

            # Save ChatMessage in DB only if we got a response
            if full_answer:
                worker_db: Session = SessionLocal()
                try:
                    # Re-query thread in worker_db scoped to owner
                    from app.db.models import ConversationThread as WorkerThread
                    worker_thread = (
                        worker_db.query(WorkerThread)
                        .filter(
                            WorkerThread.id == thread_id,
                            WorkerThread.user_id == user_id,
                        )
                        .first()
                    )
                    if worker_thread:
                        msg = chat_service.save_chat_message(
                            db=worker_db,
                            thread=worker_thread,
                            user_id=user_id,
                            document_id=doc_id,
                            question_text=question_text,
                            answer_text=full_answer,
                            model_used=model_name or (model_provider or "DocMind Engine"),
                            expected_collection_name=collection_name,
                        )
                        msg_id = msg.id
                    else:
                        msg_id = None
                finally:
                    worker_db.close()
            else:
                msg_id = None

            yield f"data: {json.dumps({'type': 'done', 'message_id': msg_id, 'thread_id': thread_id})}\n\n"

        except ValueError as e:
            logger.warning(f"[ChatStream] Invalid request: {sanitize_log_value(e)}")
            yield f"data: {json.dumps({'type': 'error', 'error': 'Invalid chat request parameters.'})}\n\n"
        except Exception as e:
            logger.error(f"[ChatStream] Streaming failed: {sanitize_log_value(e)}", exc_info=True)
            yield f"data: {json.dumps({'type': 'error', 'error': 'Failed to stream chat response.'})}\n\n"

    return StreamingResponse(sse_event_generator(), media_type="text/event-stream")


@router.post("/query")
def query_rag_chat(
    req: ChatQueryRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Synchronous chat endpoint with multi-turn memory and strict error handling."""
    question_text = req.question.strip()
    if not question_text:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Question cannot be empty.")

    doc, thread, formatted_history = _resolve_context(
        db=db,
        user_id=current_user.id,
        document_id=req.document_id,
        thread_id=req.thread_id,
        question_text=question_text
    )

    collection_name = doc.vector_collection_name if doc else None
    filename_to_pass = doc.filename if doc else "document.pdf"
    doc_id = doc.id if doc else None
    user_id = current_user.id
    thread_id = thread.id
    model_provider = req.model_provider
    model_name = req.model_name

    # Release the request-scoped DB connection before synchronous model execution so
    # concurrent queries cannot exhaust the connection pool during slow LLM calls.
    db.close()

    try:
        if collection_name:
            result = rag_engine.query_document(
                collection_name=collection_name,
                query=question_text,
                filename=filename_to_pass,
                model_provider=model_provider,
                model_name=model_name,
                messages=formatted_history
            )
            answer_text = result["answer"]
            found = result.get("found_in_document", True)
        else:
            # General chat
            answer_text = rag_engine.llm_router_service.generate_response(
                prompt=question_text,
                model_provider=model_provider,
                model_name=model_name,
                messages=formatted_history
            )
            found = True

        worker_db: Session = SessionLocal()
        try:
            worker_thread = (
                worker_db.query(ConversationThread)
                .filter(
                    ConversationThread.id == thread_id,
                    ConversationThread.user_id == user_id,
                )
                .first()
            )
            if not worker_thread:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found.")

            chat_record = chat_service.save_chat_message(
                db=worker_db,
                thread=worker_thread,
                user_id=user_id,
                document_id=doc_id,
                question_text=question_text,
                answer_text=answer_text,
                model_used=model_name or (model_provider or "DocMind Engine"),
                expected_collection_name=collection_name,
            )
            msg_id = chat_record.id
            saved_doc_id = chat_record.document_id
            saved_created_at = chat_record.created_at
        finally:
            worker_db.close()

        return {
            "id": msg_id,
            "thread_id": thread_id,
            "document_id": saved_doc_id,
            "document_name": filename_to_pass if saved_doc_id is not None else None,
            "question": question_text,
            "answer": answer_text,
            "found_in_document": found,
            "created_at": saved_created_at
        }

    except HTTPException:
        raise
    except ValueError as e:
        logger.warning(f"[ChatQuery] Invalid request: {sanitize_log_value(e)}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid chat request parameters."
        )
    except Exception as e:
        logger.error(f"[ChatQuery] Query failed: {sanitize_log_value(e)}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to process chat query."
        )


@router.delete("/messages/{message_id}")
def delete_chat_message(
    message_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete a single message permanently."""
    deleted = chat_service.delete_message(db, message_id, current_user.id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Message not found.")

    return {"message": "Message deleted successfully."}
