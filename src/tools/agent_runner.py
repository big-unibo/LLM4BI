import json
import os
import sys
from pathlib import Path

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from main import utils
from tools.entity_extractor import RESOURCES_PATH
from tools.agent_tools import (
    MODEL,
    RETRIEVAL_MODES,
    TTL_VERSION,
    _resolve_ablation_config,
    _short_name,
    client,
    tool_get_nodes_for_question as _tool_get_nodes_for_question_impl,
)

AGENT_PROMPT_PATH = RESOURCES_PATH / "input" / "prompts" / "agent_system.txt"
NER_VERSION_ORDER = ("v1", "v2", "v3")

# (retrieval_mode, enable_consistency, enable_retry)
PIPELINE_COMPARE_CONFIGS = (
    ("k5_q_1hop",  False, False),  # 1. no retry, no isConsistency
    ("k5_q_1hop",  True,  False),  # 2. no retry, con isConsistency
    ("k5_q_1hop",  True,  True),   # 3. retry + isConsistency (k=5)
    ("k10_q_1hop", True,  True),   # 4. retry + isConsistency (k=10)
)

CONSISTENCY_NODE_KEYS = {
    "isConsistent",
    "consistency_answer",
    "consistency_reason",
    "selected_rank",
    "from_sample_match",
}
INTERNAL_TOP_LEVEL_KEYS = {
    "consistent_count",
    "ner_version",
    "retrieval_mode",
    "ttl_version",
    "use_enriched",
    "enable_consistency",
    "enable_retry",
    "top_k",
    "include_1hop",
    "entity_types",
    "reference_facts",
    "entity_related_facts",
    "entity_candidates",
}


# =============================================================================
# WRAPPER DEL TOOL ESPOSTO ALL'LLM
# =============================================================================
def tool_get_nodes_for_question(question: str) -> dict:
    """
    Map a natural language Business Intelligence question to the relevant RDF ontology
    nodes of the Data Warehouse.

    Args:
        question: The user's natural language question.
    """
    return _tool_get_nodes_for_question_impl(question=question)


AGENT_TOOLS = [tool_get_nodes_for_question]


# =============================================================================
# UTILITY DI CARICAMENTO, PARSING, NOMI FILE E PULIZIA PAYLOAD
# =============================================================================
def load_prompt(path: Path) -> str:
    if not path.is_file():
        raise FileNotFoundError(f"Prompt non trovato: {path.resolve()}")
    return path.read_text(encoding="utf-8").strip()


def iter_questions(data: dict, parent_category: str = "Root"):
    """Attraversa ricorsivamente lo YAML restituendo (categoria, id_domanda, item)."""
    for key, value in data.items():
        if isinstance(value, dict):
            if "Q" in value:
                yield parent_category, key, value
            else:
                yield from iter_questions(value, parent_category=key)


def build_output_path(
    ner_version: str,
    retrieval_mode: str,
    ttl_version: int,
    use_enriched: bool,
    enable_consistency: bool = True,
    enable_retry: bool = True,
    output_dir: Path | None = None,
) -> Path:
    base_dir = output_dir or Path(os.getenv("OUTPUT_DIR", str(RESOURCES_PATH / "output")))
    enriched_tag = "enriched" if use_enriched else "not_enriched"
    flags = ("" if enable_retry else "_noretry") + ("" if enable_consistency else "_nocons")
    filename = (
        f"agent_extracted_nodes_{ner_version}_{retrieval_mode}"
        f"_ttl{ttl_version}_{enriched_tag}{flags}.json"
    )
    return base_dir / filename


def _strip_consistency_for_llm(tool_result):
    """Nasconde i metadati interni all'LLM così il contratto resta identico tra v1, v2 e v3."""
    if not isinstance(tool_result, dict) or "nodes" not in tool_result:
        return tool_result

    cleaned = {k: v for k, v in tool_result.items() if k not in INTERNAL_TOP_LEVEL_KEYS}
    cleaned["nodes"] = [
        {k: v for k, v in n.items() if k not in CONSISTENCY_NODE_KEYS}
        for n in tool_result["nodes"]
    ]
    return cleaned


def _merge_extracted_node(extracted_nodes: dict[str, dict], node: dict) -> None:
    """Deduplica per URI tra chiamate multiple preservando `isConsistent=True`, entità e 1-hop."""
    uri = node["uri"]
    if uri not in extracted_nodes:
        merged = dict(node)
        merged["matched_entities"] = list(node.get("matched_entities") or [])
        merged["graph_connections"] = list(node.get("graph_connections") or [])
        extracted_nodes[uri] = merged
        return

    existing = extracted_nodes[uri]
    existing["similarity"] = max(float(existing.get("similarity", 0.0)), float(node.get("similarity", 0.0)))
    existing["from_sample_match"] = bool(existing.get("from_sample_match") or node.get("from_sample_match"))
    if not existing.get("matched_sample") and node.get("matched_sample"):
        existing["matched_sample"] = node.get("matched_sample")
    for ent in node.get("matched_entities") or []:
        if ent not in existing["matched_entities"]:
            existing["matched_entities"].append(ent)
    for conn_node in node.get("graph_connections") or []:
        if conn_node not in existing["graph_connections"]:
            existing["graph_connections"].append(conn_node)
    if node.get("isConsistent") and not existing.get("isConsistent"):
        existing.update({
            "isConsistent": True,
            "consistency_answer": node.get("consistency_answer", "Yes"),
            "consistency_reason": node.get("consistency_reason", ""),
            "selected_rank": node.get("selected_rank"),
        })


# =============================================================================
# LOOP PRINCIPALE DELL'AGENTE
# =============================================================================
def run_agent(
    question: str,
    system_prompt: str | None = None,
    max_steps: int = 5,
    ner_version: str | None = None,
    retrieval_mode: str | None = None,
    use_enriched: bool | None = None,
    ttl_version: int | None = None,
    enable_consistency: bool | None = None,
    enable_retry: bool | None = None,
) -> dict:
    prompt = system_prompt or load_prompt(AGENT_PROMPT_PATH)
    messages = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": question},
    ]

    extracted_nodes: dict[str, dict] = {}
    extracted_entities: list[str] = []
    entity_types: dict[str, str] = {}
    reference_facts: list[str] = []
    entity_related_facts: dict[str, list[str]] = {}
    entity_candidates: dict[str, dict] = {}

    answer = "Limite massimo di iterazioni raggiunto."
    steps_used = max_steps

    for step in range(max_steps):
        response = client.chat(
            model=MODEL,
            messages=messages,
            tools=AGENT_TOOLS,
            options={"temperature": 0},
        )
        msg = response["message"]
        messages.append(msg)

        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            answer = msg.get("content", "").strip()
            steps_used = step + 1
            break

        for call in tool_calls:
            fn_name = call["function"]["name"]
            fn_args = call["function"]["arguments"]

            if isinstance(fn_args, str):
                try:
                    fn_args = json.loads(fn_args)
                except json.JSONDecodeError:
                    fn_args = {}
            if not isinstance(fn_args, dict):
                fn_args = {}

            print(f"[STEP {step + 1}] Modello invoca: {fn_name}({fn_args})")

            if fn_name == "tool_get_nodes_for_question":
                q_arg = str(fn_args.get("question") or "").strip() or question
                tool_result = _tool_get_nodes_for_question_impl(
                    question=q_arg,
                    ner_version=ner_version,
                    retrieval_mode=retrieval_mode,
                    use_enriched=use_enriched,
                    ttl_version=ttl_version,
                    enable_consistency=enable_consistency,
                    enable_retry=enable_retry,
                )
            else:
                tool_result = {"error": f"Tool sconosciuto: {fn_name}"}

            if isinstance(tool_result, dict):
                for ent in tool_result.get("extracted_entities") or []:
                    if ent not in extracted_entities:
                        extracted_entities.append(ent)

                entity_types.update(tool_result.get("entity_types") or {})
                entity_related_facts.update(tool_result.get("entity_related_facts") or {})
                entity_candidates.update(tool_result.get("entity_candidates") or {})
                for rf in tool_result.get("reference_facts") or []:
                    if rf not in reference_facts:
                        reference_facts.append(rf)

                for n in tool_result.get("nodes") or []:
                    _merge_extracted_node(extracted_nodes, n)

            messages.append({
                "role": "tool",
                "tool_name": fn_name,
                "content": json.dumps(_strip_consistency_for_llm(tool_result), ensure_ascii=False),
            })

    return {
        "answer": answer,
        "nodes": list(extracted_nodes.values()),
        "steps": steps_used,
        "extracted_entities": extracted_entities,
        "entity_types": entity_types,
        "reference_facts": reference_facts,
        "entity_related_facts": entity_related_facts,
        "entity_candidates": entity_candidates,
    }


# =============================================================================
# ESECUZIONE BATCH SUL DATASET DI VALUTAZIONE
# =============================================================================
def run_agent_on_dataset(
    yaml_path: str | Path,
    output_json_path: str | Path | None = None,
    ner_version: str = "v1",
    retrieval_mode: str = "k5_q_1hop",
    use_enriched: bool = False,
    ttl_version: int = TTL_VERSION,
    enable_consistency: bool = True,
    enable_retry: bool = True,
) -> list[dict]:
    dataset = utils.load_yml(Path(yaml_path))

    included = utils.parse_list("INCLUDED_QUESTIONS")
    excluded = utils.parse_list("EXCLUDED_QUESTIONS")
    if "Categories" in dataset and (included or excluded):
        dataset = utils.filter_questions(dataset, included, excluded)

    system_prompt = load_prompt(AGENT_PROMPT_PATH)
    out_path = Path(output_json_path) if output_json_path else None
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)

    results: list[dict] = []

    print(
        f"\n{'=' * 75}\n"
        f"RUN CONFIG: NER={ner_version} | MODE={retrieval_mode} | TTL={ttl_version} | "
        f"ENRICHED={use_enriched} | CONS={enable_consistency} | RETRY={enable_retry}\n"
        f"OUTPUT    : {out_path}\n"
        f"{'=' * 75}"
    )

    for category, q_id, item in iter_questions(dataset):
        question = item["Q"]
        print(f"\n[{category} | {q_id}] {question}")

        try:
            out = run_agent(
                question,
                system_prompt=system_prompt,
                ner_version=ner_version,
                retrieval_mode=retrieval_mode,
                use_enriched=use_enriched,
                ttl_version=ttl_version,
                enable_consistency=enable_consistency,
                enable_retry=enable_retry,
            )
        except Exception as exc:
            print(f"  [ERROR] {exc}")
            out = {"error": str(exc)}

        raw_nodes = out.get("nodes", [])
        node_suffixes = [_short_name(n["uri"]) for n in raw_nodes]
        consistent_count = sum(1 for n in raw_nodes if n.get("isConsistent") is True)
        print(
            f"  -> Nodi estratti ({len(node_suffixes)}, isConsistent=True: {consistent_count}): "
            f"{node_suffixes}"
        )

        record = {
            "category": category,
            "question_id": q_id,
            "question": question,
            "ner_version": ner_version,
            "retrieval_mode": retrieval_mode,
            "ttl_version": ttl_version,
            "use_enriched": use_enriched,
            "enable_consistency": enable_consistency,
            "enable_retry": enable_retry,
            "extracted_entities": out.get("extracted_entities", []),
            "entity_types": out.get("entity_types", {}),
            "reference_facts": out.get("reference_facts", []),
            "entity_related_facts": out.get("entity_related_facts", {}),
            "entity_candidates": out.get("entity_candidates", {}),
            "nodes": node_suffixes,
            "nodes_detail": [
                {
                    "uri": n["uri"],
                    "suffix": _short_name(n["uri"]),
                    "type": n.get("type"),
                    "similarity": round(float(n.get("similarity") or 0.0), 4),
                    "matched_entity": n.get("matched_entities", []),
                    "graph_connections": n.get("graph_connections", []),
                    "from_sample_match": bool(n.get("from_sample_match", False)),
                    "matched_sample": n.get("matched_sample"),
                    "selected_rank": n.get("selected_rank"),
                    "isConsistent": n.get("isConsistent"),
                    "consistency_answer": n.get("consistency_answer"),
                    "consistency_reason": n.get("consistency_reason"),
                }
                for n in raw_nodes
            ],
        }
        if out.get("error"):
            record["error"] = out["error"]
        results.append(record)

        if out_path:
            with open(out_path, "w", encoding="utf-8") as out_f:
                json.dump(results, out_f, indent=2, ensure_ascii=False)

    return results


if __name__ == "__main__":
    QUESTION_FILE = Path(
        os.getenv("QUESTION_FILE", str(RESOURCES_PATH / "questions" / "questions.yaml"))
    )
    USE_ENRICHED       = utils.is_truthy(os.getenv("USE_ENRICHED", "false"))
    ENABLE_CONSISTENCY = utils.is_truthy(os.getenv("ENABLE_CONSISTENCY", "true"))
    ENABLE_RETRY       = utils.is_truthy(os.getenv("ENABLE_RETRY", "true"))
    RUN_ALL            = utils.is_truthy(os.getenv("RUN_ALL_ABLATIONS", "false"))
    RUN_PIPELINE_MODES = utils.is_truthy(os.getenv("RUN_PIPELINE_MODES", "false"))

    if RUN_PIPELINE_MODES:
        ner_ver = os.getenv("NER_VERSION", "v2").strip().lower()
        combinations = [
            (ner_ver, mode, en_cons, en_retry)
            for mode, en_cons, en_retry in PIPELINE_COMPARE_CONFIGS
        ]
    elif RUN_ALL:
        combinations = [
            (ver, mode, ENABLE_CONSISTENCY, ENABLE_RETRY)
            for ver in NER_VERSION_ORDER
            for mode in RETRIEVAL_MODES
        ]
    else:
        ner_ver, ret_mode, _, _ = _resolve_ablation_config()
        combinations = [(ner_ver, ret_mode, ENABLE_CONSISTENCY, ENABLE_RETRY)]

    for ner_ver, ret_mode, en_cons, en_retry in combinations:
        output_file = build_output_path(
            ner_version=ner_ver,
            retrieval_mode=ret_mode,
            ttl_version=TTL_VERSION,
            use_enriched=USE_ENRICHED,
            enable_consistency=en_cons,
            enable_retry=en_retry,
        )
        all_results = run_agent_on_dataset(
            yaml_path=QUESTION_FILE,
            output_json_path=output_file,
            ner_version=ner_ver,
            retrieval_mode=ret_mode,
            use_enriched=USE_ENRICHED,
            ttl_version=TTL_VERSION,
            enable_consistency=en_cons,
            enable_retry=en_retry,
        )
        print(
            f"\nCompletato [{ner_ver} / {ret_mode} | cons={en_cons} | retry={en_retry}]: "
            f"{len(all_results)} domande -> {output_file}"
        )
