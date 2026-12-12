"""External service clients.

Stage 1.5 exposes the Bailian DashScope client. MinerU stays a later stage.
"""

from polymer_kb.clients.dashscope import (
    DEFAULT_BASE_URL,
    DEFAULT_EMBEDDING_DIMENSIONS,
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_RERANK_MODEL,
    DEFAULT_RERANK_URL,
    CacheMissInOfflineModeError,
    DashScopeClient,
    DashScopeConfigError,
    DashScopeError,
    DashScopeHTTPError,
    EmbeddingDimensionError,
    EmbeddingResponse,
    ExtractionResponse,
    NonZeroTemperatureError,
    RerankItem,
    RerankResponse,
    compute_embedding_cache_key,
    compute_extraction_cache_key,
    compute_rerank_cache_key,
)

__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_EMBEDDING_DIMENSIONS",
    "DEFAULT_EMBEDDING_MODEL",
    "DEFAULT_RERANK_MODEL",
    "DEFAULT_RERANK_URL",
    "CacheMissInOfflineModeError",
    "DashScopeClient",
    "DashScopeConfigError",
    "DashScopeError",
    "DashScopeHTTPError",
    "EmbeddingDimensionError",
    "EmbeddingResponse",
    "ExtractionResponse",
    "NonZeroTemperatureError",
    "RerankItem",
    "RerankResponse",
    "compute_embedding_cache_key",
    "compute_extraction_cache_key",
    "compute_rerank_cache_key",
]
