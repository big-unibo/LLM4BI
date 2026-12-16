import json
import os
import re
import sys
from functools import lru_cache
from pathlib import Path

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import ollama
from sqlalchemy import create_engine, text
from main import utils

BASE             = Path(os.getenv("BASE_PATH", "/home"))
RESOURCES_PATH   = BASE / "resources"
CREDENTIALS_FILE = RESOURCES_PATH / "credentials.yaml"
CREDENTIALS      = utils.load_yml(CREDENTIALS_FILE)

DB_NAME = CREDENTIALS["postgres"]["db"]
DB_USER = CREDENTIALS["postgres"]["user"]
DB_PASS = CREDENTIALS["postgres"]["psw"]
DB_HOST = CREDENTIALS["postgres"]["host"]
DB_PORT = CREDENTIALS["postgres"]["port"]

engine = create_engine(f"postgresql://{DB_USER}:{DB_PASS}@{DB_HOST}:{DB_PORT}/{DB_NAME}")
client = ollama.Client(host=CREDENTIALS["ollama"]["host"])

PROMPTS_DIR        = RESOURCES_PATH / "input" / "prompts"
MODEL              = os.getenv("LLM_MODEL", "gemma4")
EMBEDDING_MODEL    = os.getenv("EMBEDDING_MODEL", "bge-large")

NODES_TABLE        = os.getenv("NODES_TABLE", "ds_ontologies_nodes")
SAMPLES_TABLE      = os.getenv("SAMPLES_TABLE", "ds_ontologies_samples")
TTL_VERSION        = int(os.getenv("TTL_VERSION", "0"))
SAMPLE_TTL_VERSION = int(os.getenv("SAMPLE_TTL_VERSION", "2"))

MIN_SIMILARITY     = float(os.getenv("MIN_SIMILARITY", "0.65"))

INSTANCE_TYPE      = "Instance"
_TYPE_SEP_REGEX    = r"^.*[/#:]"
_SPACE_REGEX       = r"[\s_]+"

PROMPT_FILES = {
    "v1": "instructions_v1.txt",
    "v2": "instructions_v2.txt",
    "v3": "instructions_v3.txt",
}

# =============================================================================
# JSON SCHEMAS PER VERSIONE (v1, v2, v3)
# =============================================================================
_TYPED_ENTITY_ITEM_V2 = {
    "type": "object",
    "properties": {
        "text": {"type": "string"},
        "type": {"type": "string"},
    },
    "required": ["text", "type"],
}

_TYPED_ENTITY_ITEM_V3 = {
    "type": "object",
    "properties": {
        "text": {"type": "string"},
        "type": {"type": "string"},
        "related_fact": {"type": ["string", "null"]},
    },
    "required": ["text", "type", "related_fact"],
}


def _build_analysis_schema(entity_item_schema: dict) -> dict:
    return {
        "type": "object",
        "properties": {
            "primary_entities": {"type": "array", "items": entity_item_schema},
            "secondary_entities": {"type": "array", "items": entity_item_schema},
            "requested_operation": {"type": "string"},
            "requested_information": {"type": "string"},
            "scope": {"type": "string", "enum": ["specific", "global"]},
        },
        "required": [
            "primary_entities",
            "secondary_entities",
            "requested_operation",
            "requested_information",
            "scope",
        ],
    }


ANALYSIS_SCHEMAS = {
    "v1": _build_analysis_schema({"type": "string"}),
    "v2": _build_analysis_schema(_TYPED_ENTITY_ITEM_V2),
    "v3": _build_analysis_schema(_TYPED_ENTITY_ITEM_V3),
}


# =============================================================================
# HELPERS BASE & EMBEDDING
# =============================================================================
def _resolve_version(version: str | None = None) -> str:
    ver = (version or os.getenv("NER_VERSION", "v1")).strip().lower()
    if ver not in ANALYSIS_SCHEMAS:
        raise ValueError(f"NER_VERSION non valida: '{ver}'. Valori ammessi: v1, v2, v3.")
    return ver


def _extract_suffix(uri_or_val: str) -> str:
    val = str(uri_or_val or "").strip()
    if "#" in val:
        return val.split("#")[-1].strip()
    if "/" in val:
        return val.rstrip("/").split("/")[-1].strip()
    if ":" in val:
        return val.split(":")[-1].strip()
    return val


def _normalize_label(label: str) -> str:
    return re.sub(_SPACE_REGEX, " ", str(label or "")).strip().lower()


def _is_fact_type(type_val: str | None) -> bool:
    return _extract_suffix(type_val or "").lower() == "fact"


def _is_instance_type(type_val: str | None) -> bool:
    return _extract_suffix(type_val or "").lower() == "instance"


def _normalize_llm_type(llm_type: str | None) -> str:
    if not llm_type or not str(llm_type).strip():
        return "Unknown"
    if _is_instance_type(llm_type):
        return INSTANCE_TYPE
    return _extract_suffix(llm_type)


def _clean_optional_fact_name(val) -> str | None:
    if not isinstance(val, str):
        return None
    cleaned = re.sub(_SPACE_REGEX, " ", val).strip()
    if not cleaned or cleaned.lower() in {"null", "none", "n/a", "na"}:
        return None
    return cleaned


@lru_cache(maxsize=256)
def _get_embedding(input_text: str) -> tuple[float, ...]:
    if hasattr(client, "embed"):
        resp = client.embed(model=EMBEDDING_MODEL, input=input_text)
        vec = resp["embeddings"][0]
    else:
        resp = client.embeddings(model=EMBEDDING_MODEL, prompt=input_text)
        vec = resp["embedding"]
    return tuple(float(x) for x in vec)


def _vec_to_pg_literal(vec: tuple[float, ...]) -> str:
    return "[" + ",".join(f"{x:.8f}" for x in vec) + "]"


# =============================================================================
# CARICAMENTO ISTRUZIONI PER VERSIONE (v1, v2, v3)
# =============================================================================
@lru_cache(maxsize=4)
def load_system_instruction(version: str = "v1") -> str:
    ver = _resolve_version(version)
    path = PROMPTS_DIR / PROMPT_FILES[ver]
    if not path.is_file():
        raise FileNotFoundError(f"File istruzioni non trovato per '{ver}': {path.resolve()}")
    return path.read_text(encoding="utf-8").strip()


# =============================================================================
# RISOLUZIONE FATTI IN v3 (SOLO SE ESTRATTI)
# =============================================================================
def _lookup_fact_in_db(
    fact_term: str,
    use_enriched: bool = False,
    ttl_version: int = TTL_VERSION,
    min_similarity: float = MIN_SIMILARITY,
) -> dict | None:
    """Lookup vettoriale sui soli nodi Fact in ds_ontologies_nodes (similarità >= min_similarity)."""
    if not _normalize_label(fact_term):
        return None

    text_col = "text_enriched" if use_enriched else "text"
    emb_col  = "embedding_text_enriched" if use_enriched else "embedding"

    vec_fact_sql = text(f"""
        SELECT
            uri,
            type,
            COALESCE({text_col}, text, '') AS node_text,
            1 - ({emb_col} <=> CAST(:vec AS vector)) AS similarity
        FROM {NODES_TABLE}
        WHERE ttl_version = :ttl_version
          AND LOWER(regexp_replace(COALESCE(type, ''), :type_regex, '')) = 'fact'
          AND {emb_col} IS NOT NULL
        ORDER BY {emb_col} <=> CAST(:vec AS vector)
        LIMIT 1
    """)

    vec_lit = _vec_to_pg_literal(_get_embedding(fact_term))

    with engine.connect() as conn:
        row = conn.execute(
            vec_fact_sql,
            {
                "ttl_version": ttl_version,
                "type_regex": _TYPE_SEP_REGEX,
                "vec": vec_lit,
            },
        ).fetchone()

    if row and float(row[3] or 0.0) >= min_similarity:
        uri, node_type, node_text, _ = row
        return {
            "uri": uri,
            "suffix": _extract_suffix(uri),
            "type": _extract_suffix(node_type),
            "text": (node_text or "").strip(),
        }

    return None


def _resolve_entity_fact_contexts(
    entities: list[str],
    entity_types: dict[str, str],
    llm_related_facts: dict[str, str | None],
    use_enriched: bool = False,
    ttl_version: int = TTL_VERSION,
    min_similarity: float = MIN_SIMILARITY,
) -> tuple[list[str], list[dict], dict[str, list[str]], dict[str, dict]]:
    """v3: associa a ogni entità i Fact estratti e confermati dal DB (senza inferirne di nuovi)."""
    confirmed_by_key: dict[str, dict] = {}
    confirmed_by_uri: dict[str, dict] = {}
    self_confirmed_facts: dict[str, dict] = {}
    lookup_cache: dict[str, dict | None] = {}

    for ent in entities:
        ent_key = ent.lower()
        if _is_fact_type(entity_types.get(ent_key)):
            ent_norm = _normalize_label(ent)
            if ent_norm not in lookup_cache:
                lookup_cache[ent_norm] = _lookup_fact_in_db(
                    ent,
                    use_enriched=use_enriched,
                    ttl_version=ttl_version,
                    min_similarity=min_similarity,
                )
            found = lookup_cache[ent_norm]
            if found:
                confirmed_by_uri[found["uri"]] = found
                confirmed_by_key[ent_key] = found
                confirmed_by_key[ent_norm] = found
                confirmed_by_key[_normalize_label(found["suffix"])] = found
                self_confirmed_facts[ent_key] = found

    provisional_bindings: dict[str, tuple[list[dict], str]] = {}

    for ent in entities:
        ent_key = ent.lower()
        raw_rel = llm_related_facts.get(ent_key)

        if ent_key in self_confirmed_facts:
            provisional_bindings[ent_key] = ([self_confirmed_facts[ent_key]], "self_fact")
            continue

        if raw_rel:
            rel_norm = _normalize_label(raw_rel)
            if rel_norm in confirmed_by_key:
                provisional_bindings[ent_key] = ([confirmed_by_key[rel_norm]], "llm_related_fact_cached")
                continue

            if rel_norm not in lookup_cache:
                lookup_cache[rel_norm] = _lookup_fact_in_db(
                    raw_rel,
                    use_enriched=use_enriched,
                    ttl_version=ttl_version,
                    min_similarity=min_similarity,
                )
            found = lookup_cache[rel_norm]
            if found:
                confirmed_by_uri[found["uri"]] = found
                confirmed_by_key[rel_norm] = found
                confirmed_by_key[_normalize_label(found["suffix"])] = found
                provisional_bindings[ent_key] = ([found], "llm_related_fact_db")
                continue

        provisional_bindings[ent_key] = ([], "pending")

    all_active_facts = list(confirmed_by_uri.values())
    entity_related_facts: dict[str, list[str]] = {}
    entity_fact_contexts: dict[str, dict] = {}

    for ent in entities:
        ent_key = ent.lower()
        bound_facts, source = provisional_bindings[ent_key]

        if source == "pending":
            if len(all_active_facts) == 1:
                bound_facts, source = [all_active_facts[0]], "single_fact_fallback"
            elif len(all_active_facts) > 1:
                bound_facts, source = list(all_active_facts), "shared_multi_fact"
            else:
                bound_facts, source = [], "none"

        entity_related_facts[ent_key] = [f["suffix"] for f in bound_facts]
        entity_fact_contexts[ent_key] = {
            "facts": bound_facts,
            "binding_source": source,
            "llm_related_fact": llm_related_facts.get(ent_key),
        }

    reference_facts = [f["suffix"] for f in all_active_facts]
    return reference_facts, all_active_facts, entity_related_facts, entity_fact_contexts


# =============================================================================
# CHIAMATA LLM & PIPELINE UNIFICATA (v1 / v2 / v3)
# =============================================================================
def analyze_question(question: str, version: str | None = None) -> dict:
    ver = _resolve_version(version)
    response = client.chat(
        model=MODEL,
        messages=[
            {"role": "system", "content": load_system_instruction(ver)},
            {"role": "user", "content": f"Question: {question}"},
        ],
        format=ANALYSIS_SCHEMAS[ver],
        options={"temperature": 0},
    )

    raw_content = response["message"]["content"].strip()
    try:
        data = json.loads(raw_content)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError as e:
        print(f"[ERROR] JSON non valido ({ver}): {e}\nRaw: {raw_content}")
        return {}


def _clean_structured_terms(
    raw_terms: list,
) -> tuple[list[str], dict[str, str], dict[str, str | None]]:
    seen: set[str] = set()
    cleaned: list[str] = []
    llm_types: dict[str, str] = {}
    llm_related_facts: dict[str, str | None] = {}

    for item in (raw_terms or []):
        if isinstance(item, dict):
            term = item.get("text")
            e_type = item.get("type")
            rel_fact = _clean_optional_fact_name(item.get("related_fact"))
        else:
            term, e_type, rel_fact = item, None, None

        if not isinstance(term, str):
            continue
        t = re.sub(_SPACE_REGEX, " ", term).strip()
        t_low = t.lower()
        if t and t_low not in seen:
            seen.add(t_low)
            cleaned.append(t)
            if isinstance(e_type, str) and e_type.strip():
                llm_types[t_low] = e_type.strip()
            llm_related_facts[t_low] = rel_fact

    return cleaned, llm_types, llm_related_facts


def extract_question_context(
    question: str,
    version: str | None = None,
    include_secondary: bool = False,
    use_enriched: bool | None = None,
    ttl_version: int = TTL_VERSION,
    min_similarity: float = MIN_SIMILARITY,
) -> dict:
    """
    Interfaccia per agent_runner / agent_tools (v1, v2, v3):
    - v1: solo entities
    - v2: entities + entity_types (solo dal modello LLM)
    - v3: come v2 + binding sui Fact estratti e confermati dal DB
    """
    ver = _resolve_version(version)
    if use_enriched is None:
        use_enriched = utils.is_truthy(os.getenv("USE_ENRICHED", "false"))

    analysis = analyze_question(question, version=ver)
    scope = str(analysis.get("scope", "specific")).strip().lower()
    primary = analysis.get("primary_entities") or []

    entities: list[str] = []
    entity_types: dict[str, str] = {}
    fact_entities: list[str] = []
    instance_entities: list[str] = []
    reference_facts: list[str] = []
    fact_contexts: list[dict] = []
    entity_related_facts: dict[str, list[str]] = {}
    entity_fact_contexts: dict[str, dict] = {}

    if not (scope == "global" and not primary):
        raw_terms = list(primary)
        if include_secondary:
            raw_terms.extend(analysis.get("secondary_entities") or [])
        entities, llm_entity_types, llm_related_facts = _clean_structured_terms(raw_terms)

        if ver in {"v2", "v3"}:
            for ent in entities:
                ent_key = ent.lower()
                final_type = _normalize_llm_type(llm_entity_types.get(ent_key))

                entity_types[ent_key] = final_type
                if _is_instance_type(final_type):
                    instance_entities.append(ent)
                elif _is_fact_type(final_type):
                    fact_entities.append(ent)

        if ver == "v3" and entities:
            (
                reference_facts,
                fact_contexts,
                entity_related_facts,
                entity_fact_contexts,
            ) = _resolve_entity_fact_contexts(
                entities=entities,
                entity_types=entity_types,
                llm_related_facts=llm_related_facts,
                use_enriched=use_enriched,
                ttl_version=ttl_version,
                min_similarity=min_similarity,
            )

    return {
        "ner_version": ver,
        "scope": scope,
        "entities": entities,
        "entity_types": entity_types,
        "fact_entities": fact_entities,
        "instance_entities": instance_entities,
        "reference_facts": reference_facts,
        "fact_contexts": fact_contexts,
        "entity_related_facts": entity_related_facts,
        "entity_fact_contexts": entity_fact_contexts,
        "requested_operation": analysis.get("requested_operation", ""),
        "requested_information": analysis.get("requested_information", ""),
    }


def extract_entities_from_question(
    question: str,
    include_secondary: bool = False,
    version: str | None = None,
    use_enriched: bool | None = None,
    ttl_version: int = TTL_VERSION,
) -> list[str]:
    return extract_question_context(
        question=question,
        version=version,
        include_secondary=include_secondary,
        use_enriched=use_enriched,
        ttl_version=ttl_version,
    )["entities"]
