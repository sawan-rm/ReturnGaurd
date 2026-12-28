from app.config import settings


def create_langfuse_handler(return_id: str, trace_name: str):
    """Returns a Langfuse CallbackHandler when configured, otherwise None."""
    if not settings.langfuse_public_key or not settings.langfuse_secret_key:
        return None

    try:
        from langfuse.callback import CallbackHandler

        return CallbackHandler(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key,
            host=settings.langfuse_host,
            session_id=return_id,
            trace_name=trace_name,
        )
    except Exception as e:
        print(f"⚠️ Langfuse init skipped: {e}")
        return None


def finalize_langfuse(handler) -> str | None:
    """Flushes buffered trace events and returns the trace ID if available."""
    if handler is None:
        return None

    trace_id = None
    try:
        trace_id = handler.get_trace_id()
    except Exception:
        pass

    try:
        handler.flush()
    except Exception as e:
        print(f"⚠️ Langfuse flush failed: {e}")

    return trace_id