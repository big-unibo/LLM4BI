import json
import os
import sys

import requests

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from main import utils
from .entity_extractor import (
    CREDENTIALS,
    MIN_SIMILARITY,
    MODEL,
    TTL_VERSION,
    client,
    extract_question_context,
)
from .vector_search import search_ontology_nodes

GRAPHDB_ENDPOINT = os.getenv("GRAPHDB_ENDPOINT") or CREDENTIALS["graphdb"]["endpoint"]

RETRIEVAL_MODES = {
    "k1_q":       {"top_k": 1,  "include_1hop": False},
    "k5_q":       {"top_k": 5,  "include_1hop": False},
    "k5_q_1hop":  {"top_k": 5,  "include_1hop": True},
    "k10_q":      {"top_k": 10, "include_1hop": False},
    "k10_q_1hop": {"top_k": 10, "include_1hop": True},
}
VALID_NER_VERSIONS = {"v1", "v2", "v3"}

_GRAPHDB_SESSION = requests.Session()
_GRAPHDB_SESSION.headers.update({"Accept": "application/sparql-results+json"})
_NEIGHBORS_CACHE: dict[tuple[str, str], tuple[str, ...]] = {}

CONSISTENCY_SCHEMA = {
    "type": "object",
    "properties": {
        "isConsistent": {
            "type": "boolean",
            "description": (
                "true if the assigned RDF node semantically matches the extracted entity "
                "in the context of the full question, false otherwise."
            ),
        },
        "reason": {"type": "string"},
    },
    "required": ["isConsistent", "reason"],
}


def _resolve_ablation_config(
    ner_version: str | None = None,
    retrieval_mode: str | None = None,
) -> tuple[str, str, int, bool]:
    ver = (ner_version or os.getenv("NER_VERSION", "v1")).strip().lower()
    if ver not in VALID_NER_VERSIONS:
        raise ValueError(
            f"NER_VERSION non valida: '{ver}'. Valori ammessi: {sorted(VALID_NER_VERSIONS)}"
        )

    mode = (retrieval_mode or os.getenv("RETRIEVAL_MODE", "k5_q_1hop")).strip().lower()
    if mode not in RETRIEVAL_MODES:
        raise ValueError(
            f"RETRIEVAL_MODE non valida: '{mode}'. Valori ammessi: {list(RETRIEVAL_MODES)}"
        )

    cfg = RETRIEVAL_MODES[mode]
    return ver, mode, cfg["top_k"], cfg["include_1hop"]


def _build_rerank_schema(num_candidates: int) -> dict:
    return {
        "type": "object",
        "properties": {
            "selected_index": {
                "type": "integer",
                "enum": list(range(1, num_candidates + 1)),
                "description": (
                    f"1-based index (1 to {num_candidates}) of the single closest candidate."
                ),
            },
            "reason": {"type": "string"},
        },
        "required": ["selected_index", "reason"],
    }


def _call_llm_json(system_prompt: str, user_content: str, schema: dict) -> dict:
    response = client.chat(
        model=MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        format=schema,
        options={"temperature": 0},
    )
    return json.loads(response["message"]["content"])


# =============================================================================
# UTILITY GRAFO RDF (GRAPHDB)
# =============================================================================
def _short_name(uri: str) -> str:
    return str(uri or "").rstrip("/").split("#")[-1].split("/")[-1]


def _has_sample_match(cand: dict) -> bool:
    return bool(cand.get("from_sample_match") and cand.get("matched_sample"))


def get_node_neighbors_from_graphdb(
    node_uri: str,
    endpoint: str = GRAPHDB_ENDPOINT,
) -> tuple[str, ...]:
    """Recupera i nodi adiacenti (1-hop) da GraphDB senza mettere in cache eventuali errori."""
    cache_key = (node_uri, endpoint)
    if cache_key in _NEIGHBORS_CACHE:
        return _NEIGHBORS_CACHE[cache_key]

    query = f"""
    SELECT DISTINCT ?neighbor
    WHERE {{
      VALUES ?node {{ <{node_uri}> }}
      {{ ?node ?p ?neighbor . }}
      UNION
      {{ ?neighbor ?p ?node . }}
      FILTER(isIRI(?neighbor))
      FILTER(?neighbor != ?node)
      FILTER(?p != <http://www.w3.org/1999/02/22-rdf-syntax-ns#type>)
    }}
    ORDER BY ?neighbor
    """
    try:
        resp = _GRAPHDB_SESSION.post(endpoint, data={"query": query}, timeout=15)
        resp.raise_for_status()
        bindings = resp.json().get("results", {}).get("bindings", [])
    except Exception as exc:
        print(f"  [WARN] Errore GraphDB per {node_uri}: {exc}")
        return ()

    neighbors = tuple(_short_name(row["neighbor"]["value"]) for row in bindings)
    _NEIGHBORS_CACHE[cache_key] = neighbors
    return neighbors


# =============================================================================
# HELPER CONDIVISI PER PROMPT (RERANKER + GIUDICE DI CONSISTENZA)
# =============================================================================
def _format_fact_context_block(fact_context: dict | None) -> str:
    facts = (fact_context or {}).get("facts") or []
    if not facts:
        return ""

    header = (
        "Reference Fact context (multi-fact / shared dimension):"
        if (fact_context or {}).get("binding_source") == "shared_multi_fact"
        else "Reference Fact context for this entity:"
    )
    lines = [header]
    for f in facts:
        f_text = (f.get("text") or "").strip()
        suffix_line = f"  - Fact `{f['suffix']}` ({f['uri']})"
        lines.append(f"{suffix_line}: {f_text}" if f_text else suffix_line)
    return "\n".join(lines)


def _format_entity_context(
    question: str,
    entity: str,
    entity_type: str | None = None,
    fact_context: dict | None = None,
) -> str:
    lines = [
        f"Full question: {question}",
        f"Extracted entity: {entity}",
    ]
    if entity_type and entity_type.lower() != "unknown":
        lines.append(f"Extracted entity BI type: {entity_type}")

    fact_block = _format_fact_context_block(fact_context)
    if fact_block:
        lines.append(fact_block)
    return "\n".join(lines)


def _format_candidate_info(
    cand: dict,
    include_1hop: bool,
    idx: int | None = None,
) -> str:
    head, pad = (f"[{idx}] - ", "    - ") if idx is not None else ("- ", "- ")
    lines = [
        f"{head}Node name: {_short_name(cand.get('uri', ''))}",
        f"{pad}Node text: {cand.get('text', '')}",
        f"{pad}RDF Type: {cand.get('type') or 'Unknown'}",
    ]
    if _has_sample_match(cand):
        lines.append(
            f"{pad}Sample DB match: value \"{cand['matched_sample']}\" belongs to this attribute"
        )
    if include_1hop:
        neighbors = cand.get("graph_connections") or ()
        lines.append(
            f"{pad}Connected graph nodes (1-hop neighbors): {', '.join(neighbors) if neighbors else 'None'}"
        )
    return "\n".join(lines)


def _build_context_rules(
    include_1hop: bool,
    has_sample_match: bool,
    entity_type: str | None,
    fact_context: dict | None,
    is_judge: bool,
) -> list[str]:
    rules: list[str] = []

    if include_1hop:
        rules.append(
            "- Use `Connected graph nodes (1-hop neighbors)` to verify that the structural neighborhood fits the context of the question."
        )

    if has_sample_match:
        rules.append(
            "- `Sample DB match` indicates retrieval via a sample value belonging to that attribute. "
            "Verify against the full question whether the entity is genuinely a concrete filter value for that attribute "
            "or a schema concept (Attribute, Measure, or Fact)."
        )

    if entity_type and entity_type.lower() != "unknown":
        if entity_type.lower() == "instance":
            rules.append(
                "- Expected BI type is `Instance` (a concrete data/filter value): check that the attribute is the right schema element to hold that value."
            )
        else:
            verb = "Verify that the node's" if is_judge else "Prefer candidates whose"
            rules.append(
                f"- Expected BI type is `{entity_type}`. {verb} `RDF Type` is compatible with this role."
            )

    facts = (fact_context or {}).get("facts") or []
    binding_source = (fact_context or {}).get("binding_source", "none")
    if facts:
        if binding_source == "self_fact":
            rules.append(
                "- The extracted entity is itself a `Fact` in the Reference Fact context below; it must match the corresponding `Fact` node."
            )
        elif binding_source == "shared_multi_fact":
            rules.append(
                "- Multiple Reference Facts are active in the question: align with those Facts or shared conformed dimensions, rejecting unrelated cubes."
            )
        else:
            rules.append(
                "- Use the `Reference Fact context` below to verify cross-cube alignment: nodes belonging exclusively to a conflicting Fact are invalid."
            )

    rules.append("- Provide a concise 1-sentence justification in the `reason` field.")
    return rules


# =============================================================================
# MERGE DEI NODI SELEZIONATI
# =============================================================================
def _build_node_record(
    chosen: dict,
    term: str,
    is_consistent: bool,
    sel_idx: int,
    reason: str,
) -> dict:
    return {
        "uri": chosen["uri"],
        "type": chosen.get("type"),
        "text": chosen.get("text", ""),
        "similarity": float(chosen.get("similarity") or 0.0),
        "matched_entities": [term],
        "graph_connections": list(chosen.get("graph_connections") or ()),
        "from_sample_match": bool(chosen.get("from_sample_match", False)),
        "matched_sample": chosen.get("matched_sample"),
        "isConsistent": is_consistent,
        "consistency_answer": "Yes" if is_consistent else "No",
        "consistency_reason": reason,
        "selected_rank": sel_idx,
    }


def _merge_node_selection(
    unique_nodes: dict[str, dict],
    chosen: dict,
    term: str,
    is_consistent: bool,
    sel_idx: int,
    reason: str,
) -> None:
    """
    Aggiorna `unique_nodes` evitando che un fallback rifiutato (`is_consistent=False`)
    contamini un nodo già confermato (`isConsistent=True`).
    """
    uri = chosen["uri"]
    existing = unique_nodes.get(uri)
    if existing is None or (not existing["isConsistent"] and is_consistent):
        unique_nodes[uri] = _build_node_record(chosen, term, is_consistent, sel_idx, reason)
        return
    if existing["isConsistent"] and not is_consistent:
        return

    if term not in existing["matched_entities"]:
        existing["matched_entities"].append(term)

    new_sim = float(chosen.get("similarity") or 0.0)
    sample = chosen.get("matched_sample")
    if new_sim > existing["similarity"]:
        existing["similarity"] = new_sim
        if sample:
            existing["matched_sample"] = sample
    elif sample and not existing.get("matched_sample"):
        existing["matched_sample"] = sample

    existing["from_sample_match"] |= bool(chosen.get("from_sample_match", False))
    for conn_node in chosen.get("graph_connections") or ():
        if conn_node not in existing["graph_connections"]:
            existing["graph_connections"].append(conn_node)


# =============================================================================
# RERANKER LLM (1..N), GIUDICE DI CONSISTENZA E TOOL PRINCIPALE DELL'AGENTE
# =============================================================================
def tool_rerank_node_candidates(
    question: str,
    entity: str,
    candidates: list[dict],
    include_1hop: bool = True,
    entity_type: str | None = None,
    fact_context: dict | None = None,
) -> dict:
    """Seleziona il singolo miglior candidato (1..N)."""
    if not candidates:
        return {"selected_index": 0, "reason": "Nessun candidato disponibile."}
    if len(candidates) == 1:
        return {"selected_index": 1, "reason": "Unico candidato disponibile."}

    has_samples = any(_has_sample_match(c) for c in candidates)
    rules = [
        f"- Return the 1-based index (`1` to `{len(candidates)}`) of the single closest candidate in `selected_index`."
    ] + _build_context_rules(include_1hop, has_samples, entity_type, fact_context, is_judge=False)

    system_prompt = (
        "You are a Data Warehouse and Business Intelligence assistant.\n"
        f"Given a user's question, an extracted entity, and {len(candidates)} candidate RDF ontology nodes, "
        "select the SINGLE candidate node that best matches the entity in the context of the full question.\n\n"
        "Rules:\n" + "\n".join(rules)
    )
    candidate_blocks = [
        _format_candidate_info(cand, include_1hop=include_1hop, idx=idx)
        for idx, cand in enumerate(candidates, start=1)
    ]
    user_content = (
        _format_entity_context(question, entity, entity_type, fact_context)
        + "\n\nCandidate RDF nodes:\n"
        + "\n\n".join(candidate_blocks)
        + f"\n\nSelect the single best candidate index (1 to {len(candidates)})."
    )

    try:
        parsed = _call_llm_json(system_prompt, user_content, _build_rerank_schema(len(candidates)))
        selected_idx = int(parsed.get("selected_index", 1))
        reason = str(parsed.get("reason", "")).strip()
        if not (1 <= selected_idx <= len(candidates)):
            selected_idx = 1
    except Exception as exc:
        selected_idx = 1
        reason = f"Errore durante il reranking LLM (fallback top-1): {exc}"

    return {"selected_index": selected_idx, "reason": reason}


def tool_evaluate_node_consistency(
    question: str,
    entity: str,
    candidate: dict,
    include_1hop: bool = True,
    entity_type: str | None = None,
    fact_context: dict | None = None,
) -> dict:
    """Giudice LLM dedicato: valuta in isolamento la consistenza del singolo nodo scelto."""
    rules = [
        "- Set `isConsistent` to `true` ONLY if the assigned RDF node semantically matches the extracted entity in the context of the full question.",
        "- Set `isConsistent` to `false` if the node is off-topic, does not match the entity/question, has the wrong granularity, or belongs to a conflicting cube/fact.",
    ] + _build_context_rules(
        include_1hop, _has_sample_match(candidate), entity_type, fact_context, is_judge=True
    )

    system_prompt = (
        "You are a strict Data Warehouse and Business Intelligence evaluator.\n"
        "Given a user's full question, an extracted entity, and a single assigned RDF ontology node, "
        "decide whether the assigned node is genuinely consistent with the entity and the full question.\n\n"
        "Rules:\n" + "\n".join(rules)
    )
    user_content = (
        _format_entity_context(question, entity, entity_type, fact_context)
        + "\n\nAssigned RDF node:\n"
        + _format_candidate_info(candidate, include_1hop=include_1hop)
    )

    try:
        parsed = _call_llm_json(system_prompt, user_content, CONSISTENCY_SCHEMA)
        is_consistent = bool(parsed.get("isConsistent", False))
        reason = str(parsed.get("reason", "")).strip()
    except Exception as exc:
        is_consistent = False
        reason = f"Errore durante la valutazione di consistenza LLM: {exc}"

    return {"isConsistent": is_consistent, "reason": reason}


def _select_and_verify(
    question: str,
    term: str,
    candidates: list[dict],
    include_1hop: bool,
    entity_type: str | None,
    fact_context: dict | None,
    enable_consistency: bool = True,
) -> tuple[dict, int, bool, str]:
    """Arricchisce con 1-hop, esegue reranking (1..N) e (se attivo) verifica isolata tramite giudice LLM."""
    if include_1hop:
        for cand in candidates:
            cand["graph_connections"] = get_node_neighbors_from_graphdb(cand["uri"])

    rerank = tool_rerank_node_candidates(
        question=question,
        entity=term,
        candidates=candidates,
        include_1hop=include_1hop,
        entity_type=entity_type,
        fact_context=fact_context,
    )
    sel_idx = rerank["selected_index"]
    chosen = candidates[sel_idx - 1]

    if not enable_consistency:
        return chosen, sel_idx, True, f"[NO_JUDGE] {rerank['reason']}"

    verdict = tool_evaluate_node_consistency(
        question=question,
        entity=term,
        candidate=chosen,
        include_1hop=include_1hop,
        entity_type=entity_type,
        fact_context=fact_context,
    )
    return chosen, sel_idx, verdict["isConsistent"], verdict["reason"]


def _get_fallback_search_mode(entity_type: str | None) -> str | None:
    """Restituisce la tabella alternativa per il retry in v2/v3 (samples <-> nodes)."""
    norm = str(entity_type or "").strip().lower()
    if not norm or norm == "unknown":
        return None
    return "nodes" if norm == "instance" else "samples"


def _format_candidates_for_log(candidates: list[dict]) -> list[dict]:
    """Formatta i top-k candidati per il salvataggio nel JSON di debug."""
    return [
        {
            "rank": idx,
            "node": _short_name(cand["uri"]),
            "uri": cand["uri"],
            "type": cand.get("type", "Unknown"),
            "similarity": cand.get("similarity"),
            "from_sample_match": cand.get("from_sample_match", False),
            "matched_sample": cand.get("matched_sample"),
        }
        for idx, cand in enumerate(candidates, start=1)
    ]


def _run_attempt(
    question: str,
    term: str,
    candidates: list[dict],
    include_1hop: bool,
    entity_type: str | None,
    fact_context: dict | None,
    log_label: str,
    fallback_mode: str | None = None,
    enable_consistency: bool = True,
) -> tuple[dict | None, int, bool | None, str, dict]:
    """Esegue un tentativo (primario o retry) e restituisce risultato + log strutturato."""
    attempt_log: dict = {
        "selected_index": 0,
        "isConsistent": None,
        "candidates": _format_candidates_for_log(candidates),
    }
    if fallback_mode is not None:
        attempt_log = {"fallback_mode": fallback_mode, **attempt_log}

    if not candidates:
        return None, 0, None, "", attempt_log

    chosen, sel_idx, is_consistent, reason = _select_and_verify(
        question=question,
        term=term,
        candidates=candidates,
        include_1hop=include_1hop,
        entity_type=entity_type,
        fact_context=fact_context,
        enable_consistency=enable_consistency,
    )
    attempt_log["selected_index"] = sel_idx
    attempt_log["isConsistent"] = is_consistent

    if fallback_mode is not None:
        reason = f"[RETRY:{fallback_mode}] {reason}"

    print(f"  {log_label} -> idx={sel_idx}, isConsistent={is_consistent}")
    return chosen, sel_idx, is_consistent, reason, attempt_log


def tool_get_nodes_for_question(
    question: str,
    ner_version: str | None = None,
    retrieval_mode: str | None = None,
    use_enriched: bool | None = None,
    ttl_version: int | None = None,
    enable_consistency: bool | None = None,
    enable_retry: bool | None = None,
) -> dict:
    """Tool principale invocato dall'agente BI per mappare una domanda sui nodi ontologici."""
    ner_ver, ret_mode, top_k, include_1hop = _resolve_ablation_config(
        ner_version=ner_version,
        retrieval_mode=retrieval_mode,
    )
    if use_enriched is None:
        use_enriched = utils.is_truthy(os.getenv("USE_ENRICHED", "false"))
    if enable_consistency is None:
        enable_consistency = utils.is_truthy(os.getenv("ENABLE_CONSISTENCY", "true"))
    if enable_retry is None:
        enable_retry = utils.is_truthy(os.getenv("ENABLE_RETRY", "true"))
    resolved_ttl = TTL_VERSION if ttl_version is None else int(ttl_version)

    # FASE 1: NER (+ tipi LLM in v2/v3, + conferma Fact su DB in v3)
    ctx = extract_question_context(
        question,
        version=ner_ver,
        use_enriched=use_enriched,
        ttl_version=resolved_ttl,
        min_similarity=MIN_SIMILARITY,
    )
    raw_entities         = ctx["entities"]
    entity_types         = ctx.get("entity_types", {})
    entity_fact_contexts = ctx.get("entity_fact_contexts", {})
    reference_facts      = ctx.get("reference_facts", [])
    entity_related_facts = ctx.get("entity_related_facts", {})

    unique_nodes: dict[str, dict] = {}
    entity_candidates: dict[str, dict] = {}

    if raw_entities:
        # FASE 2: Retrieval vettoriale (routed per tipo in v2/v3, unificato in v1)
        raw_results = search_ontology_nodes(
            raw_entities,
            top_k=top_k,
            min_similarity=MIN_SIMILARITY,
            use_enriched=use_enriched,
            ttl_version=resolved_ttl,
            entity_types=entity_types,
        )

        # FASI 3-6: 1-hop GraphDB + Reranker (1..N) + Giudice LLM (opz.) + Retry (opz.)
        judge_tag = "RERANK+JUDGE" if enable_consistency else "RERANK_ONLY"
        for term in raw_entities:
            term_key = term.lower()
            ent_type = entity_types.get(term_key) if ner_ver in {"v2", "v3"} else None
            ent_fact_ctx = entity_fact_contexts.get(term_key) if ner_ver == "v3" else None

            # --- TENTATIVO 1 (tabella primaria) ---
            chosen, sel_idx, is_consistent, reason, attempt_1 = _run_attempt(
                question=question,
                term=term,
                candidates=raw_results.get(term, []),
                include_1hop=include_1hop,
                entity_type=ent_type,
                fact_context=ent_fact_ctx,
                log_label=f"[{judge_tag} {ner_ver}/{ret_mode}] '{term}' (type={ent_type})",
                enable_consistency=enable_consistency,
            )
            attempt_2 = None

            # --- TENTATIVO 2 (retry su tabella alternativa se attivo e fallisce tentativo 1) ---
            # aggiungere enable_consistency and enable_retry per non effettuare il retry quando eseguo la modalità senza isConsistent
            if enable_retry and not is_consistent and ner_ver in {"v2", "v3"}:
                fallback_mode = _get_fallback_search_mode(ent_type)
                if fallback_mode:
                    retry_candidates = search_ontology_nodes(
                        [term],
                        top_k=top_k,
                        min_similarity=MIN_SIMILARITY,
                        use_enriched=use_enriched,
                        ttl_version=resolved_ttl,
                        forced_search_mode=fallback_mode,
                    ).get(term, [])
                    retry_chosen, retry_sel_idx, retry_consistent, retry_reason, attempt_2 = _run_attempt(
                        question=question,
                        term=term,
                        candidates=retry_candidates,
                        include_1hop=include_1hop,
                        entity_type=None,  # tipo rimosso: stiamo invertendo il routing
                        fact_context=ent_fact_ctx,
                        log_label=f"[RETRY+{judge_tag} {ner_ver}/{ret_mode} -> {fallback_mode}] '{term}'",
                        fallback_mode=fallback_mode,
                        enable_consistency=enable_consistency,
                    )
                    if retry_chosen is not None and (retry_consistent or chosen is None):
                        chosen, sel_idx, is_consistent, reason = (
                            retry_chosen, retry_sel_idx, retry_consistent, retry_reason
                        )

            entity_candidates[term] = {
                "entity_type": ent_type,
                "attempt_1": attempt_1,
                "attempt_2": attempt_2,
            }

            if chosen is not None:
                _merge_node_selection(
                    unique_nodes=unique_nodes,
                    chosen=chosen,
                    term=term,
                    is_consistent=bool(is_consistent),
                    sel_idx=sel_idx,
                    reason=reason,
                )

    ordered_nodes = sorted(unique_nodes.values(), key=lambda x: x["similarity"], reverse=True)

    return {
        "count": len(ordered_nodes),
        "consistent_count": sum(1 for n in ordered_nodes if n["isConsistent"]),
        "scope": "specific" if ordered_nodes else "global",
        "ner_version": ner_ver,
        "retrieval_mode": ret_mode,
        "ttl_version": resolved_ttl,
        "use_enriched": use_enriched,
        "enable_consistency": enable_consistency,
        "enable_retry": enable_retry,
        "top_k": top_k,
        "include_1hop": include_1hop,
        "extracted_entities": raw_entities,
        "entity_types": entity_types,
        "reference_facts": reference_facts,
        "entity_related_facts": entity_related_facts,
        "nodes": ordered_nodes,
        "entity_candidates": entity_candidates,
    }
