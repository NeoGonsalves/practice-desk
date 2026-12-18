# Retrieval, Citations & Caching Notes

## Chunking & Context
- Chunk at the **line or clause level**, attaching `parent_section_heading`, `document_id`, `page_number` (1-based), and neighboring lines for context.
- Never send an entire document as context.

## Retrieval & Answer Rules
- Query only `READY` documents in `(firm_id, client_workspace_id)` (supports single-document filter or all `READY` documents).
- Separate party roles (`bill_to`, `seller_supplier`, `manufacturer`, `gst_registrant`); never merge or infer missing relationships/GSTINs.
- Surface conflicting or amending passages (e.g., notice vs. agreement) with both citations and an explanation.
- Return `"Not found in the indexed documents."` when evidence is insufficient.

## Scoped Query Cache
- **Cache key**: `SHA-256(firm_id | client_workspace_id | normalized_query | doc_filter | index_snapshot_hash | model_version | prompt_version)` where `index_snapshot_hash` is the SHA-256 of the sorted `[(document_id, active_index_version)]` pairs for the query's `READY` scope.
- **Limits**: `TTL = 900s` (15 min), `MAX_ENTRIES = 200` per workspace (LRU/oldest eviction).
- **Invalidation**: Any document becoming `READY` (or deleted) changes the sorted `(document_id, active_index_version)` set and therefore `index_snapshot_hash`, automatically bypassing/invalidating stale cache entries.
- **Observability**: Every search/chat response includes `cache_hit: bool` and `index_snapshot_hash: str`.
