from langchain_google_genai import GoogleGenerativeAIEmbeddings
from qdrant_client import AsyncQdrantClient
from app.config import settings

qdrant = AsyncQdrantClient(url=settings.qdrant_url)
COLLECTION_NAME = "return_policy"

_EMBEDDING_MODELS = ("models/gemini-embedding-001", "models/text-embedding-004")
_active_embeddings: GoogleGenerativeAIEmbeddings | None = None


def _run_with_model(fn):
    global _active_embeddings
    if not settings.gemini_api_key:
        raise RuntimeError("GEMINI_API_KEY is not set")

    if _active_embeddings is not None:
        return fn(_active_embeddings)

    last_err: Exception | None = None
    for model_name in _EMBEDDING_MODELS:
        try:
            client = GoogleGenerativeAIEmbeddings(
                model=model_name,
                google_api_key=settings.gemini_api_key,
            )
            result = fn(client)
            _active_embeddings = client
            return result
        except Exception as e:
            last_err = e

    raise RuntimeError(f"All Gemini embedding models failed: {last_err}")


def embed_documents(texts: list[str]) -> list[list[float]]:
    return _run_with_model(lambda c: c.embed_documents(texts))


def embed_query(text: str) -> list[float]:
    return _run_with_model(lambda c: c.embed_query(text))