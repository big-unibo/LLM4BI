from functools import lru_cache
from sqlalchemy import text

from .entity_extractor import (
    MIN_SIMILARITY,
    NODES_TABLE,
    SAMPLE_TTL_VERSION,
    SAMPLES_TABLE,
    TTL_VERSION,
    _extract_suffix,
    _get_embedding,
    _vec_to_pg_literal,
    engine,
)


@lru_cache(maxsize=4)
def _build_search_sql(use_enriched: bool = False, search_mode: str = "both"):
    """Compila e mette in cache la query SQL (unificata o schema-only)."""
    text_col = "text_enriched" if use_enriched else "text"
    emb_col  = "embedding_text_enriched" if use_enriched else "embedding"

    if search_mode == "nodes":
        return text(f"""
            SELECT
                uri,
                type,
                COALESCE({text_col}, text, '') AS node_text,
                1 - ({emb_col} <=> CAST(:vec AS vector)) AS similarity,
                FALSE AS from_sample_match,
                NULL::text AS matched_sample
            FROM {NODES_TABLE}
            WHERE ttl_version = :ttl_version
              AND {emb_col} IS NOT NULL
              AND (1 - ({emb_col} <=> CAST(:vec AS vector))) >= :min_similarity
            ORDER BY {emb_col} <=> CAST(:vec AS vector) ASC
            LIMIT :top_k
        """)

    if search_mode == "samples":
        return text(f"""
            WITH sample_hits AS (
                SELECT
                    n.uri,
                    n.type,
                    COALESCE(n.{text_col}, n.text, '') AS node_text,
                    1 - (s.embedding <=> CAST(:vec AS vector)) AS similarity,
                    TRUE AS from_sample_match,
                    s.sample_name AS matched_sample,
                    ROW_NUMBER() OVER (
                        PARTITION BY n.uri
                        ORDER BY s.embedding <=> CAST(:vec AS vector) ASC
                    ) AS rn
                FROM {SAMPLES_TABLE} s
                JOIN {NODES_TABLE} n
                  ON n.uri = s.attribute_uri
                 AND n.ttl_version = :ttl_version
                WHERE s.ttl_version = :sample_ttl_version
                  AND s.embedding IS NOT NULL
                  AND (1 - (s.embedding <=> CAST(:vec AS vector))) >= :min_similarity
            )
            SELECT uri, type, node_text, similarity, from_sample_match, matched_sample
            FROM sample_hits
            WHERE rn = 1
            ORDER BY similarity DESC
            LIMIT :top_k
        """)

    # search_mode == "both" (fallback per v1 / Unknown)
    return text(f"""
        WITH combined AS (
            SELECT
                uri,
                type,
                COALESCE({text_col}, text, '') AS node_text,
                1 - ({emb_col} <=> CAST(:vec AS vector)) AS similarity,
                FALSE AS from_sample_match,
                NULL::text AS matched_sample
            FROM {NODES_TABLE}
            WHERE ttl_version = :ttl_version
              AND {emb_col} IS NOT NULL
              AND (1 - ({emb_col} <=> CAST(:vec AS vector))) >= :min_similarity

            UNION ALL

            SELECT
                n.uri,
                n.type,
                COALESCE(n.{text_col}, n.text, '') AS node_text,
                1 - (s.embedding <=> CAST(:vec AS vector)) AS similarity,
                TRUE AS from_sample_match,
                s.sample_name AS matched_sample
            FROM {SAMPLES_TABLE} s
            JOIN {NODES_TABLE} n
              ON n.uri = s.attribute_uri
             AND n.ttl_version = :ttl_version
            WHERE s.ttl_version = :sample_ttl_version
              AND s.embedding IS NOT NULL
              AND (1 - (s.embedding <=> CAST(:vec AS vector))) >= :min_similarity
        ),
        dedup AS (
            SELECT
                uri,
                type,
                node_text,
                similarity,
                from_sample_match,
                matched_sample,
                ROW_NUMBER() OVER (
                    PARTITION BY uri
                    ORDER BY similarity DESC, from_sample_match ASC
                ) AS rn
            FROM combined
        )
        SELECT uri, type, node_text, similarity, from_sample_match, matched_sample
        FROM dedup
        WHERE rn = 1
        ORDER BY similarity DESC, from_sample_match ASC
        LIMIT :top_k
    """)

def _resolve_search_mode(entity_type: str | None, include_samples: bool = True) -> str:
    """
    Decide su quale tabella cercare i candidati di un'entità:
    - Instance          -> solo ds_ontologies_samples
    - altro tipo noto   -> solo ds_ontologies_nodes
    - None / Unknown    -> entrambe (UNION ALL, per non rompere v1)
    """
    if not include_samples:
        return "nodes"
    norm = str(entity_type or "").strip().lower()
    if not norm or norm == "unknown":
        return "both"
    if norm == "instance":
        return "samples"
    return "nodes"

def search_ontology_nodes(
    entities: list[str],
    top_k: int = 5,
    min_similarity: float = MIN_SIMILARITY,
    use_enriched: bool = False,
    ttl_version: int = TTL_VERSION,
    sample_ttl_version: int = SAMPLE_TTL_VERSION,
    include_samples: bool = True,
    entity_types: dict[str, str] | None = None,
    forced_search_mode: str | None = None,
) -> dict[str, list[dict]]:
    if not entities:
        return {}

    types_map = {k.lower(): v for k, v in (entity_types or {}).items()}
    sql_cache: dict[str, object] = {}
    results: dict[str, list[dict]] = {}

    with engine.connect() as conn:
        for ent in entities:
            if forced_search_mode in {"nodes", "samples", "both"}:
                mode = forced_search_mode
            else:
                mode = _resolve_search_mode(
                    types_map.get(ent.lower()),
                    include_samples=include_samples,
                )
            if mode not in sql_cache:
                sql_cache[mode] = _build_search_sql(
                    use_enriched=use_enriched,
                    search_mode=mode,
                )

            vec_lit = _vec_to_pg_literal(_get_embedding(ent))
            params = {
                "vec": vec_lit,
                "ttl_version": ttl_version,
                "min_similarity": min_similarity,
                "top_k": top_k,
            }
            if mode in {"samples", "both"}:
                params["sample_ttl_version"] = sample_ttl_version

            rows = conn.execute(sql_cache[mode], params).fetchall()
            results[ent] = [
                {
                    "uri": uri,
                    "type": _extract_suffix(node_type) if node_type else "Unknown",
                    "text": (node_text or "").strip(),
                    "similarity": round(float(sim), 4),
                    "from_sample_match": bool(from_sample),
                    "matched_sample": matched_sample,
                }
                for uri, node_type, node_text, sim, from_sample, matched_sample in rows
            ]

    return results
