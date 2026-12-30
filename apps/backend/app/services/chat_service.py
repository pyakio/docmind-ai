"""Chat orchestration and conversation thread domain service."""

import time
import uuid
from typing import Optional, List, Dict
from sqlalchemy.orm import Session, selectinload

from app.db.base import utc_now
from app.db.models import User, Document, ConversationThread, ChatMessage
from app.core.exceptions import DocumentNotFoundError, ThreadNotFoundError


class ChatService:
    """Manages conversation threads, multi-turn chat history assembly, and chat messages."""

    @staticmethod
    def resolve_chat_context(
        db: Session,
        user_id: int,
        document_id: Optional[int],
        thread_id: Optional[str],
        question_text: str
    ) -> tuple[Optional[Document], ConversationThread, List[Dict[str, str]]]:
        """Resolve document strictly isolated to user, guarantee thread existence, and construct history."""
        # 1. Document verification (exclude documents pending deletion)
        doc = None
        if document_id:
            doc = db.query(Document).filter(
                Document.id == document_id,
                Document.user_id == user_id,
                Document.status != "deleting",
            ).first()
            if not doc:
                raise DocumentNotFoundError(
                    document_id=document_id,
                    message="Selected document was not found or does not belong to your account."
                )

        # 2. Thread resolution or creation
        thread = None
        if thread_id:
            thread = db.query(ConversationThread).filter(
                ConversationThread.id == thread_id,
                ConversationThread.user_id == user_id
            ).first()

        if not thread:
            thread_title = question_text[:30] + ("..." if len(question_text) > 30 else "")
            thread = ConversationThread(
                id=f"thread_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}",
                user_id=user_id,
                title=thread_title
            )
            db.add(thread)
            db.commit()
            db.refresh(thread)

        # 3. Retrieve the newest 10 messages, then reverse into chronological order for the LLM
        past_messages = (
            db.query(ChatMessage)
            .filter(ChatMessage.thread_id == thread.id, ChatMessage.user_id == user_id)
            .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
            .limit(10)
            .all()
        )
        past_messages.reverse()
        formatted_history: List[Dict[str, str]] = []
        for m in past_messages:
            if m.question:
                formatted_history.append({"role": "user", "content": m.question})
            if m.answer:
                formatted_history.append({"role": "assistant", "content": m.answer})

        return doc, thread, formatted_history

    @staticmethod
    def list_threads(db: Session, user_id: int) -> List[dict]:
        """List all conversation threads with SQL-aggregated message counts (no content loading)."""
        from sqlalchemy import func

        rows = (
            db.query(
                ConversationThread,
                func.count(ChatMessage.id).label("message_count"),
            )
            .outerjoin(
                ChatMessage,
                (ChatMessage.thread_id == ConversationThread.id)
                & (ChatMessage.user_id == user_id),
            )
            .filter(ConversationThread.user_id == user_id)
            .group_by(ConversationThread.id)
            .order_by(ConversationThread.updated_at.desc())
            .all()
        )
        return [
            {
                "id": t.id,
                "title": t.title,
                "created_at": t.created_at,
                "updated_at": t.updated_at,
                "message_count": int(message_count or 0),
            }
            for t, message_count in rows
        ]

    @staticmethod
    def create_thread(db: Session, user_id: int, title: Optional[str] = None) -> ConversationThread:
        """Create a new conversation thread."""
        thread_id = f"thread_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}"
        thread = ConversationThread(
            id=thread_id,
            user_id=user_id,
            title=title or "New Conversation"
        )
        db.add(thread)
        db.commit()
        db.refresh(thread)
        return thread

    @staticmethod
    def update_thread_title(db: Session, thread_id: str, user_id: int, title: str) -> Optional[ConversationThread]:
        """Rename an existing conversation thread."""
        thread = db.query(ConversationThread).filter(
            ConversationThread.id == thread_id,
            ConversationThread.user_id == user_id
        ).first()
        if not thread:
            return None

        thread.title = title.strip()
        thread.updated_at = utc_now()
        db.commit()
        db.refresh(thread)
        return thread

    @staticmethod
    def delete_thread(db: Session, thread_id: str, user_id: int) -> bool:
        """Delete a conversation thread and its cascaded messages."""
        thread = db.query(ConversationThread).filter(
            ConversationThread.id == thread_id,
            ConversationThread.user_id == user_id
        ).first()
        if not thread:
            return False

        db.delete(thread)
        db.commit()
        return True

    @staticmethod
    def get_thread_messages(db: Session, thread_id: str, user_id: int) -> Optional[List[ChatMessage]]:
        """Retrieve all messages for a thread after verifying ownership."""
        thread = db.query(ConversationThread).filter(
            ConversationThread.id == thread_id,
            ConversationThread.user_id == user_id
        ).first()
        if not thread:
            return None

        return (
            db.query(ChatMessage)
            .options(selectinload(ChatMessage.document))
            .filter(ChatMessage.thread_id == thread_id, ChatMessage.user_id == user_id)
            .order_by(ChatMessage.created_at.asc())
            .all()
        )

    @staticmethod
    def save_chat_message(
        db: Session,
        thread: ConversationThread,
        user_id: int,
        document_id: Optional[int],
        question_text: str,
        answer_text: str,
        model_used: str,
        expected_collection_name: Optional[str] = None,
    ) -> ChatMessage:
        """Persist a completed chat message record, revalidating document ownership."""
        resolved_document_id: Optional[int] = None
        if document_id is not None:
            doc_query = db.query(Document).filter(
                Document.id == document_id,
                Document.user_id == user_id,
                Document.status != "deleting",
            )
            if expected_collection_name is not None:
                doc_query = doc_query.filter(
                    Document.vector_collection_name == expected_collection_name
                )
            owned_doc = doc_query.first()
            if owned_doc:
                resolved_document_id = owned_doc.id

        chat_record = ChatMessage(
            thread_id=thread.id,
            user_id=user_id,
            document_id=resolved_document_id,
            question=question_text,
            answer=answer_text,
            model_used=model_used,
        )
        db.add(chat_record)
        thread.updated_at = utc_now()
        if thread.title == "New Conversation":
            thread.title = question_text[:30] + ("..." if len(question_text) > 30 else "")

        db.commit()
        db.refresh(chat_record)
        return chat_record

    @staticmethod
    def delete_message(db: Session, message_id: int, user_id: int) -> bool:
        """Delete a single chat message verifying ownership."""
        msg = db.query(ChatMessage).filter(
            ChatMessage.id == message_id,
            ChatMessage.user_id == user_id
        ).first()
        if not msg:
            return False

        db.delete(msg)
        db.commit()
        return True


chat_service = ChatService()
