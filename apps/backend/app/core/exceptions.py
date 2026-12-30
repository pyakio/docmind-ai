"""Domain and application exceptions for DocMind AI."""

class DocMindException(Exception):
    """Base exception for DocMind AI backend errors."""
    def __init__(self, message: str = "An error occurred in DocMind AI."):
        super().__init__(message)
        self.message = message


class EntityNotFoundError(DocMindException):
    """Raised when a requested domain entity is not found."""
    pass


class DocumentNotFoundError(EntityNotFoundError):
    """Raised when a document is not found or does not belong to the user."""
    def __init__(self, document_id: int | None = None, message: str | None = None):
        msg = message or f"Document {document_id} was not found or access is denied."
        super().__init__(msg)
        self.document_id = document_id


class ThreadNotFoundError(EntityNotFoundError):
    """Raised when a conversation thread is not found."""
    def __init__(self, thread_id: str | None = None, message: str | None = None):
        msg = message or f"Thread '{thread_id}' was not found or access is denied."
        super().__init__(msg)
        self.thread_id = thread_id


class AuthenticationError(DocMindException):
    """Raised when authentication credentials cannot be validated."""
    pass


class RateLimitExceededError(DocMindException):
    """Raised when rate limit is exceeded."""
    def __init__(self, retry_after: int = 60, message: str = "Rate limit exceeded."):
        super().__init__(message)
        self.retry_after = retry_after


class IngestionError(DocMindException):
    """Raised when document ingestion or parsing fails."""
    pass


class ProviderError(DocMindException):
    """Raised when an external LLM or embedding provider fails."""
    pass
