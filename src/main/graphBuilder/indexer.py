import os
import re
import sys
from pathlib import Path

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
import utils

import ollama
from sqlalchemy import create_engine, text
from rdflib import Graph, Namespace, URIRef
from rdflib.namespace import RDF, RDFS

BASE             = Path(os.getenv("BASE_PATH", "/home"))
RESOURCES_PATH   = BASE / "resources"
CREDENTIALS_FILE = RESOURCES_PATH / "credentials.yaml"
CREDENTIALS      = utils.load_yml(CREDENTIALS_FILE)

OLLAMA_MODEL  = "bge-large"
VECTOR_DIM    = 1024
NODES_TABLE   = "ds_ontologies_nodes"
SAMPLES_TABLE = "ds_ontologies_samples"

LLM4BI = Namespace("http://www.foo.bar/LLM4BI/ontologies/LLM4BI#")

DB_NAME = CREDENTIALS["postgres"]["db"]
DB_USER = CREDENTIALS["postgres"]["user"]
DB_PASS = CREDENTIALS["postgres"]["psw"]
DB_HOST = CREDENTIALS["postgres"]["host"]
DB_PORT = CREDENTIALS["postgres"]["port"]


VALID_TTL_VERSIONS = (0, 1, 2)
SAMPLE_TTL_VERSION = 2

ONTOLOGY_FILES_BY_VERSION = {
    0: "./output/ontologies/LLM4BI_TutorialIndyco_version0.ttl",
    1: "./output/ontologies/LLM4BI_TutorialIndyco_version1.ttl",
    2: "./output/ontologies/LLM4BI_TutorialIndyco_version2.ttl",
}


def clean_uri(uri: str) -> str:
    """Estrae l'ultima parte dell'URI e sostituisce gli underscore con spazi."""
    nome_locale = re.split(r"[#/]", uri)[-1]
    return nome_locale.replace("_", " ")

def _get_first_non_empty(g: Graph, subject: URIRef, predicate: URIRef) -> str | None:
    """Restituisce il primo valore testuale non vuoto per (subject, predicate)."""
    for obj in g.objects(subject, predicate):
        val = str(obj).strip()
        if val:
            return val
    return None

def load_graph(file_path: str) -> Graph | None:
    """Carica e parsa il file .ttl."""
    print(f"\nCaricamento e parsing del file '{file_path}' in corso...")
    g = Graph()
    try:
        g.parse(file_path, format="ttl")
        return g
    except Exception as e:
        print(f"[ERROR] Errore durante il caricamento del file: {e}")
        return None

def node_extractor(g: Graph) -> list[dict]:
    """Estrae i nodi di business con priorità: logicalName -> rdfs:label -> URI pulito."""
    tipi_da_ignorare = {
        "Ontology", "Class", "ObjectProperty",
        "DataTypeProperty", "DatatypeProperty", "Restriction", "Property",
    }

    dati_estratti = []
    soggetti_definiti = set(g.subjects(RDF.type, None))
    conteggi_sorgente = {"logicalName": 0, "label": 0, "uri": 0}

    for soggetto in soggetti_definiti:
        if not isinstance(soggetto, URIRef):
            continue

        uri_nodo = str(soggetto)

        tipi_nodo = [
            clean_uri(str(tipo))
            for tipo in g.objects(soggetto, RDF.type)
            if isinstance(tipo, URIRef)
        ]
        tipo_principale = tipi_nodo[0] if tipi_nodo else "Sconosciuto"

        if tipo_principale in tipi_da_ignorare:
            continue

        logical_name = _get_first_non_empty(g, soggetto, LLM4BI.LogicalName)
        label = _get_first_non_empty(g, soggetto, RDFS.label)
        nome_uri = clean_uri(uri_nodo)

        if logical_name:
            nome_pulito = logical_name
            conteggi_sorgente["logicalName"] += 1
        elif label:
            nome_pulito = label
            conteggi_sorgente["label"] += 1
        else:
            nome_pulito = nome_uri
            conteggi_sorgente["uri"] += 1

        commento = (
            _get_first_non_empty(g, soggetto, LLM4BI.Description)
            or _get_first_non_empty(g, soggetto, RDFS.comment)
        )
        if commento:
            commento_pulito = commento.replace("**", "").strip()
            testo_arricchito = f"{nome_pulito}: {commento_pulito}"
        else:
            testo_arricchito = nome_pulito

        dati_estratti.append({
            "uri": uri_nodo,
            "type": tipo_principale,
            "text": nome_pulito,
            "text_enriched": testo_arricchito,
        })

    con_desc = sum(1 for d in dati_estratti if d["text_enriched"] != d["text"])
    print(
        f"[RESULT] Estratti {len(dati_estratti)} nodi validi ({con_desc} con descrizione) | "
        f"text da -> logicalName: {conteggi_sorgente['logicalName']}, "
        f"label: {conteggi_sorgente['label']}, uri: {conteggi_sorgente['uri']}."
    )
    return dati_estratti

def sample_extractor(g: Graph) -> list[dict]:
    """Estrae tutte le coppie univoche (sample_name, attribute_uri) da LLM4BI:SampleValues."""
    seen: set[tuple[str, str]] = set()
    samples: list[dict] = []

    for soggetto, _, valore in g.triples((None, LLM4BI.SampleValues, None)):
        if not isinstance(soggetto, URIRef):
            continue

        sample_name = str(valore).strip()
        if not sample_name:
            continue

        attr_uri = str(soggetto)
        key = (attr_uri, sample_name)
        if key not in seen:
            seen.add(key)
            samples.append({
                "sample_name": sample_name,
                "attribute_uri": attr_uri,
            })

    attr_count = len({s["attribute_uri"] for s in samples})
    print(f"[RESULT] Estratti {len(samples)} sample da {attr_count} attributi.")
    return samples

def create_tables(
    conn,
    recreate_nodes: bool = True,
    recreate_samples: bool = True,
    include_nodes: bool = True,
    include_samples: bool = True,
):
    """Crea/Ricrea in modo indipendente la tabella dei nodi e quella dei sample."""
    versions_sql = ", ".join(map(str, VALID_TTL_VERSIONS))

    if include_nodes:
        if recreate_nodes:
            conn.execute(text(f"DROP TABLE IF EXISTS {NODES_TABLE};"))
        conn.execute(text(f"""
            CREATE TABLE IF NOT EXISTS {NODES_TABLE} (
                uri VARCHAR NOT NULL,
                ttl_version SMALLINT NOT NULL CHECK (ttl_version IN ({versions_sql})),
                type VARCHAR(50),
                text TEXT,
                embedding vector({VECTOR_DIM}),
                text_enriched TEXT,
                embedding_text_enriched vector({VECTOR_DIM}),
                PRIMARY KEY (uri, ttl_version)
            );
        """))

    if include_samples:
        if recreate_samples:
            conn.execute(text(f"DROP TABLE IF EXISTS {SAMPLES_TABLE};"))
        conn.execute(text(f"""
            CREATE TABLE IF NOT EXISTS {SAMPLES_TABLE} (
                sample_name TEXT NOT NULL,
                attribute_uri VARCHAR NOT NULL,
                ttl_version SMALLINT NOT NULL CHECK (ttl_version = {SAMPLE_TTL_VERSION}),
                embedding vector({VECTOR_DIM}),
                PRIMARY KEY (attribute_uri, sample_name, ttl_version)
            );
        """))

    conn.commit()

def embed_nodes(nodi: list[dict], conn, client: ollama.Client, ttl_version: int):
    """Genera embedding base + enriched per i nodi e salva su PostgreSQL per la ttl_version data."""
    if ttl_version not in VALID_TTL_VERSIONS:
        raise ValueError(f"ttl_version non valida: {ttl_version}")
    if not nodi:
        return

    print(f"\nGenerazione vettori per {len(nodi)} nodi (ttl_version={ttl_version})...")

    stmt = text(f"""
        INSERT INTO {NODES_TABLE} (
            uri, ttl_version, type, text, embedding, text_enriched, embedding_text_enriched
        )
        VALUES (
            :uri, :ttl_version, :type, :text, CAST(:embedding AS vector),
            :text_enriched, CAST(:embedding_text_enriched AS vector)
        )
        ON CONFLICT (uri, ttl_version) DO UPDATE
        SET type = EXCLUDED.type,
            text = EXCLUDED.text,
            embedding = EXCLUDED.embedding,
            text_enriched = EXCLUDED.text_enriched,
            embedding_text_enriched = EXCLUDED.embedding_text_enriched;
    """)

    for i, nodo in enumerate(nodi):
        try:
            if nodo["text_enriched"] == nodo["text"]:
                vettore_base = client.embed(
                    model=OLLAMA_MODEL,
                    input=nodo["text"],
                )["embeddings"][0]
                vettore_enriched = vettore_base
            else:
                vettori = client.embed(
                    model=OLLAMA_MODEL,
                    input=[nodo["text"], nodo["text_enriched"]],
                )["embeddings"]
                vettore_base, vettore_enriched = vettori[0], vettori[1]
        except Exception as e:
            print(f"[ERROR] Errore Ollama per nodo {nodo['uri']}: {e}")
            continue

        try:
            conn.execute(stmt, {
                "uri": nodo["uri"],
                "ttl_version": ttl_version,
                "type": nodo["type"],
                "text": nodo["text"],
                "embedding": str(vettore_base),
                "text_enriched": nodo["text_enriched"],
                "embedding_text_enriched": str(vettore_enriched),
            })
            conn.commit()
        except Exception as e:
            print(f"[ERROR] Errore DB per nodo {nodo['uri']}: {e}")
            conn.rollback()
            continue

        if (i + 1) % 50 == 0:
            print(f" -> Nodi processati: {i + 1}/{len(nodi)}")

def embed_samples(
    samples: list[dict],
    conn,
    client: ollama.Client,
    ttl_version: int = SAMPLE_TTL_VERSION,
    batch_size: int = 64,
):
    """Calcola gli embedding per i sample univoci in batch e li salva in ds_ontologies_sample (solo v2)."""
    if ttl_version != SAMPLE_TTL_VERSION:
        print(f"[SKIP] Sample ignorati per ttl_version={ttl_version} (attivi solo per v{SAMPLE_TTL_VERSION}).")
        return
    if not samples:
        print(f"[WARN] Nessun sample trovato con predicato LLM4BI:SampleValues (ttl_version={ttl_version}).")
        return

    unique_values = sorted({s["sample_name"] for s in samples})
    print(
        f"\nGenerazione vettori per {len(unique_values)} sample univoci "
        f"({len(samples)} righe totali, ttl_version={ttl_version})..."
    )

    vector_cache: dict[str, str] = {}
    for start in range(0, len(unique_values), batch_size):
        chunk = unique_values[start : start + batch_size]
        try:
            embeddings = client.embed(model=OLLAMA_MODEL, input=chunk)["embeddings"]
            for val, vec in zip(chunk, embeddings):
                vector_cache[val] = str(vec)
        except Exception as e:
            print(f"[ERROR] Errore Ollama sul batch sample {start}-{start + len(chunk)}: {e}")
            continue

    stmt = text(f"""
        INSERT INTO {SAMPLES_TABLE} (sample_name, attribute_uri, ttl_version, embedding)
        VALUES (:sample_name, :attribute_uri, :ttl_version, CAST(:embedding AS vector))
        ON CONFLICT (attribute_uri, sample_name, ttl_version) DO UPDATE
        SET embedding = EXCLUDED.embedding;
    """)

    inserted = 0
    for item in samples:
        vec_str = vector_cache.get(item["sample_name"])
        if not vec_str:
            continue
        try:
            with conn.begin_nested():  # savepoint: un errore su 1 riga non annulla le altre
                conn.execute(stmt, {
                    "sample_name": item["sample_name"],
                    "attribute_uri": item["attribute_uri"],
                    "ttl_version": ttl_version,
                    "embedding": vec_str,
                })
            inserted += 1
        except Exception as e:
            print(f"[ERROR] Errore DB per sample '{item['sample_name']}' ({item['attribute_uri']}): {e}")
            continue

    conn.commit()
    print(f"[RESULT] Salvati {inserted}/{len(samples)} sample in '{SAMPLES_TABLE}' (ttl_version={ttl_version}).")

def run_pipeline(
    versions: list[int] | None = None,
    only_samples: bool | None = None,
    recreate_nodes: bool = False,
    recreate_samples: bool = False,
):
    if only_samples is None:
        only_samples = os.getenv("ONLY_SAMPLES", "false").strip().lower() == "true"

    if only_samples:
        versions = [SAMPLE_TTL_VERSION]
    elif versions is None:
        env_ver = os.getenv("TTL_VERSION")
        if env_ver is not None and env_ver.strip() != "":
            ver = int(env_ver)
            if ver not in VALID_TTL_VERSIONS:
                raise ValueError(f"TTL_VERSION deve essere in {VALID_TTL_VERSIONS}, ricevuto: {ver}")
            versions = [ver]
        else:
            versions = list(VALID_TTL_VERSIONS)

    client = ollama.Client(host=CREDENTIALS["ollama"]["host"])
    vettore_test = client.embed(model=OLLAMA_MODEL, input="test")["embeddings"][0]
    print(f"Dimensione di {OLLAMA_MODEL}: {len(vettore_test)}")

    connessione = f"postgresql://{DB_USER}:{DB_PASS}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    engine = create_engine(connessione)

    try:
        with engine.connect() as conn:
            create_tables(
                conn,
                recreate_nodes=recreate_nodes and not only_samples,
                recreate_samples=recreate_samples,
                include_nodes=not only_samples,
                include_samples=SAMPLE_TTL_VERSION in versions,
            )

            for version in versions:
                ttl_path = ONTOLOGY_FILES_BY_VERSION[version]
                print(f"\n================ TTL VERSION {version} ================")
                g = load_graph(ttl_path)
                if g is None:
                    print(f"[SKIP] Impossibile caricare versione {version}: {ttl_path}")
                    continue

                if not only_samples:
                    nodi = node_extractor(g)
                    embed_nodes(nodi, conn, client, ttl_version=version)

                if version == SAMPLE_TTL_VERSION:
                    samples = sample_extractor(g)
                    embed_samples(samples, conn, client, ttl_version=version)
                else:
                    print(f"[INFO] Saltata estrazione sample per versione {version} (attiva solo su v{SAMPLE_TTL_VERSION}).")

        print("\n[SUCCESS] Pipeline Offline completata!")
    except Exception as e:
        print(f"\n[ERROR] Errore critico database: {e}")


if __name__ == "__main__":
    run_pipeline(recreate_nodes=True, recreate_samples=True)
