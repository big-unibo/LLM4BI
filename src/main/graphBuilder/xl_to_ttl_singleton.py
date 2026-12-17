"""
Indyco Builder export (Excel)  ->  Schema Graph (Turtle), version 3.

Rewrite of xl_to_ttl_singleton.py / xl_to_ttl_singleton2.py. Instead of rebuilding node
names by cutting strings ("Hierarchy_Attribute".split("_")), every reference found in the
Excel (From Item ID, To Item ID, Conformed Hierarchy + Conformed Hierarchy Attribute) is
resolved against the rows of the export, in three steps:

  1. INDEX    every attribute row is indexed by (FactSchema Name, Item ID) and by
              (FactSchema Name, Item Name).
  2. RESOLVE  an attribute row that declares a conformed hierarchy is only an *alias*:
              it is followed (recursively: conformed hierarchies can be nested) down to
              the row that really defines the attribute. Exactly one node is created
              for each defining row.
  3. EMIT     nodes, then arcs. Arcs are rewritten on the resolved nodes; the copies of
              a conformed hierarchy's inner arcs that the export repeats in every schema
              using that hierarchy are dropped (after checking that the hierarchy that
              owns them really declares them).

Naming rules
  * fact                  <Fact>
  * measure               <Fact>_<Measure>       one node per cube, even if the name is the same
  * attribute of a cube   <Fact>_<Attribute>
  * conformed attribute   <ConformedHierarchy>_<Attribute>
  * no node is created for a conformed hierarchy itself

Usage
  python xl_to_ttl_singleton3.py                         # FILENAME below / env FILENAME
  python xl_to_ttl_singleton3.py --name TutorialIndyco
  python xl_to_ttl_singleton3.py --excel path/to/export.xlsx --out path/to/file.ttl
  python xl_to_ttl_singleton3.py --metadata none|excel|llm
"""

import argparse
import logging
import os
import re
import sys
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd
from rdflib import Graph, Literal, Namespace, URIRef
from rdflib.namespace import OWL, RDF, RDFS, XSD

# ---------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------
# Repository root: BASE_PATH if set (docker: /home or /llm4bi), otherwise derived from
# the position of this file (<root>/src/main/graphBuilder/this_file.py).
BASE = Path(os.getenv("BASE_PATH", Path(__file__).resolve().parents[3]))
FILENAME = os.getenv("FILENAME", "TutorialIndyco")  # TutorialIndyco / DWateneo / ...
ONTOLOGY_VERSION = 0  # Model Graph merged into the output
KG_VERSION = 2  # suffix of the output file

# Use the name of the role/alias as arc label when the export gives no label but the
# information would otherwise be lost (see _add_role_labels).
INFER_ROLE_LABELS = True
# rdfs:label with the exact Excel name on every node (URIs lose accents/punctuation).
ADD_LABELS = True
# Keep conformed hierarchies / attributes that no fact can reach.
KEEP_DISCONNECTED = False
# Type the entry attribute of each conformed hierarchy as LLM4BI:ConformedHierarchyRoot
# (the class exists in the Model Graph but is not part of the schema in the paper).
MARK_HIERARCHY_ROOTS = False

LLM4BI = Namespace("http://www.foo.bar/LLM4BI/ontologies/LLM4BI#")

NODE_FLAGS = {
    "Is Shared": LLM4BI.isShared,
    "Is Descriptive": LLM4BI.isDescriptive,
    "Is Cross Dimensional": LLM4BI.isCrossDimensional,
    "Is Optional": LLM4BI.isOptional,
}

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s][%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("LLM4BI_ExcelParser_v3")


# ---------------------------------------------------------------------
# TEXT HELPERS
# ---------------------------------------------------------------------
def remove_accents(s: str) -> str:
    s = unicodedata.normalize("NFD", str(s))
    return "".join(c for c in s if unicodedata.category(c) != "Mn")


def clean_label(text: str) -> str:
    """Excel name -> safe URI fragment (same convention as utils.clean_label)."""
    text = remove_accents(text or "").strip()
    text = re.sub(r"\s+", "_", text)
    text = re.sub(r"[^0-9A-Za-z_]+", "", text)
    return re.sub(r"_+", "_", text).strip("_")


def pretty(text: str) -> str:
    """Excel name as it should be shown (only whitespace is touched)."""
    return re.sub(r"\s+", " ", str(text or "")).strip()


def loose(text: str) -> str:
    """Tolerant comparison key: accents, case and whitespace are ignored."""
    s = re.sub(r"\s+", " ", remove_accents(text or "")).strip().lower()
    return re.sub(r"\s*_\s*", "_", s)


def is_truthy(value) -> bool:
    return str(value).strip().lower() in {"true", "1", "yes", "y", "t", "x"}


# ---------------------------------------------------------------------
# DATA MODEL
# ---------------------------------------------------------------------
@dataclass(eq=False)
class Item:
    """An 'Attribute' row of the ATTRIBUTES sheet."""

    schema: str  # FactSchema Name (a fact or the definition of a conformed hierarchy)
    item_id: str  # Item ID, unique inside the schema
    hierarchy: str  # local name of the hierarchy (role name, in a fact)
    name: str  # Item Name
    conformed: str  # Conformed Hierarchy ("" if the attribute is defined here)
    conformed_attr: str  # Conformed Hierarchy Attribute
    row: Dict[str, str]
    owner: Optional["Item"] = None  # the item that really defines this attribute
    uri: Optional[URIRef] = None


@dataclass(eq=False)
class Edge:
    src: object  # Item, or the fact name (str) when the arc leaves the fact
    dst: Item
    label: str
    optional: bool
    multiple: bool
    schema: str  # schema whose rows declare the edge
    alias: Item  # the row of `schema` the edge points to (before resolution)
    explicit: bool = True  # False for copies of arcs owned by another schema

    def key(self):
        return (id(self.src) if isinstance(self.src, Item) else self.src,
                id(self.dst), loose(self.label), self.optional, self.multiple)


class LooseIndex:
    """Dictionary looked up with the exact key first and with a tolerant key
    (accents / case / whitespace) as a fallback."""

    def __init__(self):
        self.exact: Dict[tuple, list] = defaultdict(list)
        self.fuzzy: Dict[tuple, list] = defaultdict(list)

    def add(self, key: tuple, value):
        self.exact[key].append(value)
        self.fuzzy[tuple(loose(k) for k in key)].append(value)

    def get(self, key: tuple) -> list:
        return self.exact.get(key) or self.fuzzy.get(tuple(loose(k) for k in key)) or []


# ---------------------------------------------------------------------
# BUILDER
# ---------------------------------------------------------------------
class SchemaGraphBuilder:
    def __init__(self, excel_path: Path, ontology_ttl: Path, name: str,
                 metadata: str = "excel", agent=None):
        self.excel_path = Path(excel_path)
        self.ontology_ttl = Path(ontology_ttl)
        self.metadata = metadata  # none | excel | llm
        self.agent = agent
        self.ns = Namespace(f"http://www.foo.bar/LLM4BI/ontologies/LLM4BI_{name}#")

        self.descriptions: Dict[str, str] = {}  # loose(schema name) -> description
        self.facts: List[str] = []
        self.hierarchies: List[str] = []  # schemas that define a conformed hierarchy
        self.items: List[Item] = []
        self.arc_rows: List[Dict[str, str]] = []
        self.by_id = LooseIndex()  # (schema, Item ID)   -> [Item]
        self.by_name = LooseIndex()  # (schema, Item Name) -> [Item]
        self.roots: Dict[str, List[Item]] = defaultdict(list)  # hierarchy -> entry attributes
        self.edges: List[Edge] = []
        self.minted: Dict[str, object] = {}  # URI fragment -> identity that owns it
        self.warnings: Dict[str, int] = defaultdict(int)

    # -------------------------
    # logging
    # -------------------------
    def warn(self, kind: str, msg: str, limit: int = 10):
        """Log the first `limit` warnings of each kind; the summary reports the totals."""
        self.warnings[kind] += 1
        if self.warnings[kind] <= limit:
            logger.warning(f"[{kind}] {msg}")
        elif self.warnings[kind] == limit + 1:
            logger.warning(f"[{kind}] ... (more of the same, see final summary)")

    # -------------------------
    # 0. read the Excel
    # -------------------------
    @staticmethod
    def _read_table(xl: pd.ExcelFile, sheet: str, marker: str) -> pd.DataFrame:
        """Read a sheet whose header is the first row containing `marker`.
        Values are kept EXACTLY as they are in the Excel (no strip): the Item IDs of the
        export are consistent only if they are not altered."""
        raw = xl.parse(sheet, header=None, dtype=str, keep_default_na=False)
        hits = raw.index[raw.apply(lambda r: (r.str.strip() == marker).any(), axis=1)]
        if len(hits) == 0:
            raise ValueError(f"Sheet {sheet}: header row with '{marker}' not found")
        body = raw.iloc[hits[0] + 1:].copy()
        body.columns = [str(h).strip() for h in raw.iloc[hits[0]]]
        return body.reset_index(drop=True)

    def _read_project(self, xl: pd.ExcelFile):
        """PROJECT sheet: list of facts and of conformed hierarchies (+ descriptions)."""
        raw = xl.parse("PROJECT", header=None, dtype=str, keep_default_na=False)
        section, col_name, col_desc = None, None, None
        for _, r in raw.iterrows():
            cells = [c.strip() for c in r.tolist()]
            if "Facts:" in cells:
                section, col_name = "fact", None
            elif "Conformed Hierarchies:" in cells:
                section, col_name = "hierarchy", None
            elif section and col_name is None and "Name" in cells:
                col_name = cells.index("Name")
                col_desc = cells.index("Description") if "Description" in cells else None
            elif section and col_name is not None and cells[col_name]:
                name = r.iloc[col_name]
                (self.facts if section == "fact" else self.hierarchies).append(name)
                if col_desc is not None and cells[col_desc]:
                    self.descriptions[loose(name)] = cells[col_desc]

    def load(self):
        xl = pd.ExcelFile(self.excel_path)
        self._read_project(xl)
        attributes = self._read_table(xl, "ATTRIBUTES", "FactSchema Name")
        self.measures = self._read_table(xl, "MEASURES", "FactSchema Name")

        for row in attributes.to_dict("records"):
            if not row["FactSchema Name"].strip():
                continue
            kind = row.get("Item Type", "").strip()
            if kind == "Attribute":
                item = Item(
                    schema=row["FactSchema Name"], item_id=row["Item ID"],
                    hierarchy=row["Hierarchy"], name=row["Item Name"],
                    conformed=row.get("Conformed Hierarchy", ""),
                    conformed_attr=row.get("Conformed Hierarchy Attribute", ""), row=row,
                )
                self.items.append(item)
                self.by_id.add((item.schema, item.item_id), item)
                self.by_name.add((item.schema, item.name), item)
            elif kind == "Arc":
                self.arc_rows.append(row)
            else:
                self.warn("unknown-item-type", f"{row['FactSchema Name']}: '{kind}'")

        # A schema is a conformed hierarchy if PROJECT says so or if some attribute refers
        # to it; every other schema is a fact. (The old scripts only used the second test:
        # a conformed hierarchy that nobody uses became a fact.)
        known_h = {loose(h) for h in self.hierarchies}
        known_f = {loose(f) for f in self.facts}
        for it in self.items:
            if it.conformed.strip() and loose(it.conformed) not in known_h:
                known_h.add(loose(it.conformed))
        self.hierarchy_keys = known_h
        for it in self.items:
            if loose(it.schema) not in known_h and loose(it.schema) not in known_f:
                known_f.add(loose(it.schema))
                self.facts.append(it.schema)
        self.fact_keys = known_f - known_h
        self.facts = [f for f in dict.fromkeys(self.facts) if loose(f) in self.fact_keys]

        logger.info(f"{self.excel_path.name}: {len(self.facts)} facts, "
                    f"{len(known_h)} conformed hierarchies, {len(self.items)} attribute "
                    f"rows, {len(self.arc_rows)} arc rows, {len(self.measures)} measure rows")

    def is_hierarchy(self, schema: str) -> bool:
        return loose(schema) in self.hierarchy_keys

    # -------------------------
    # 1-2. resolve references
    # -------------------------
    def find_item(self, schema: str, item_id: str) -> Optional[Item]:
        found = self.by_id.get((schema, item_id))
        if not found:
            self.warn("dangling-item-id", f"{schema}: item '{item_id}' does not exist")
            return None
        if len(found) > 1:
            self.warn("ambiguous-item-id", f"{schema}: {len(found)} items match '{item_id}'")
        return found[0]

    def resolve(self, item: Item, _path: Tuple[Item, ...] = ()) -> Item:
        """Follow 'Conformed Hierarchy' / 'Conformed Hierarchy Attribute' down to the
        item that defines the attribute (conformed hierarchies can be nested)."""
        if item.owner is not None:
            return item.owner
        owner = item
        if item.conformed.strip():
            target = self.by_name.get((item.conformed, item.conformed_attr))
            if not target:
                self.warn("dangling-conformed-ref",
                          f"{item.schema}/{item.item_id}: '{item.conformed_attr}' not found "
                          f"in conformed hierarchy '{item.conformed}'; kept as local attribute")
            elif target[0] is item or target[0] in _path:
                self.warn("conformed-cycle", f"{item.schema}/{item.item_id}")
            else:
                if len(target) > 1:
                    self.warn("ambiguous-conformed-ref",
                              f"{item.schema}/{item.item_id}: {len(target)} attributes named "
                              f"'{item.conformed_attr}' in '{item.conformed}'")
                owner = self.resolve(target[0], _path + (item,))
        item.owner = owner
        return owner

    # -------------------------
    # URIs
    # -------------------------
    def mint(self, identity, *candidates: str) -> URIRef:
        """First candidate fragment not already taken by a different identity."""
        candidates = [c for c in candidates if c] or ["unnamed"]
        n = 1
        while True:
            for cand in candidates if n == 1 else [f"{candidates[-1]}_{n}"]:
                if self.minted.setdefault(cand, identity) == identity:
                    if cand != candidates[0]:
                        self.warn("uri-clash", f"'{candidates[0]}' already used: '{cand}' "
                                               f"used instead")
                    return self.ns[cand]
            n += 1

    def fact_uri(self, fact: str) -> URIRef:
        return self.mint(("schema", loose(fact)), clean_label(fact))

    def item_uri(self, owner: Item) -> URIRef:
        if owner.uri is None:
            prefix = clean_label(owner.schema)  # cube name or conformed hierarchy name
            owner.uri = self.mint(
                owner,
                f"{prefix}_{clean_label(owner.name)}",
                # two attributes with the same name in the same schema
                f"{prefix}_{clean_label(owner.hierarchy)}_{clean_label(owner.name)}",
            )
        return owner.uri

    def measure_uri(self, fact: str, name: str) -> URIRef:
        base = f"{clean_label(fact)}_{clean_label(name)}"
        # "_measure" only if an attribute of the same cube has the same name
        return self.mint(("measure", loose(fact), loose(name)), base, f"{base}_measure")

    # -------------------------
    # 3a. collect arcs
    # -------------------------
    def collect_edges(self):
        raw: List[Edge] = []

        def add(schema: str, src_id: str, alias: Optional[Item], label="", opt=False,
                mul=False):
            if alias is None:
                return
            dst = self.resolve(alias)
            if src_id.strip() == "FACT":
                if self.is_hierarchy(schema):
                    # Entry point of a conformed hierarchy: there is no fact to start
                    # from and no node is created for the hierarchy itself.
                    if dst not in self.roots[loose(schema)]:
                        self.roots[loose(schema)].append(dst)
                    return
                src = schema
            else:
                src_item = self.find_item(schema, src_id)
                if src_item is None:
                    return
                src = self.resolve(src_item)
            # The arc belongs to this schema if it touches the fact or an attribute the
            # schema defines; otherwise it is the copy of an arc of a conformed hierarchy.
            explicit = isinstance(src, str) or loose(src.schema) == loose(schema) \
                or loose(dst.schema) == loose(schema)
            raw.append(Edge(src, dst, pretty(label), opt, mul, schema, alias, explicit))

        # "From Item ID" of the attribute rows: plain roll-up arcs
        for it in self.items:
            if it.row.get("From Item ID", "").strip():
                add(it.schema, it.row["From Item ID"], it)
        # 'Arc' rows: labelled / optional / multiple arcs and additional parents
        for row in self.arc_rows:
            schema = row["FactSchema Name"]
            if not row.get("From Item ID", "").strip() or not row.get("To Item ID", "").strip():
                self.warn("incomplete-arc", f"{schema}: arc without From/To Item ID")
                continue
            add(schema, row["From Item ID"], self.find_item(schema, row["To Item ID"]),
                row.get("Item Name", ""), is_truthy(row.get("Is Optional", "")),
                is_truthy(row.get("Is Multiple", "")))

        owned = [e for e in raw if e.explicit]
        if INFER_ROLE_LABELS:
            self._add_role_labels(owned)

        # Copies must be declared by the hierarchy that owns them; if one is not, the
        # information exists only in the copy and the arc is kept.
        declared = {(id(e.src), id(e.dst)) for e in owned if isinstance(e.src, Item)}
        for e in raw:
            if not e.explicit and (id(e.src), id(e.dst)) not in declared:
                self.warn("arc-only-in-copy",
                          f"{e.schema}: {e.src.schema}/{e.src.name} -> {e.dst.schema}/"
                          f"{e.dst.name} is not declared by the hierarchy that owns it")
                owned.append(e)

        seen = set()
        for e in owned:
            if e.key() not in seen:
                seen.add(e.key())
                self.edges.append(e)

    def _add_role_labels(self, edges: List[Edge]):
        """An attribute that is conformed is replaced by the shared node, so the name it
        had in the cube disappears. When the export gives no label to the arc, that name
        is used as label in the two cases in which it carries information:
          a) the alias is named differently from the conformed attribute
             (e.g. 'Anno Rilevazione' -> Tempo/Anno);
          b) the same source reaches the same conformed attribute through different
             hierarchies, i.e. with different roles (e.g. the hierarchies 'Impegno' and
             'Prenotazione' both end on Tempo/Giorno): the hierarchy name is the role.
        """
        groups = defaultdict(list)
        for e in edges:
            src = id(e.src) if isinstance(e.src, Item) else e.src
            groups[(e.schema, src, id(e.dst))].append(e)
        for group in groups.values():
            roles = {loose(e.alias.hierarchy) for e in group}
            for e in group:
                if e.label or e.alias is e.dst:
                    continue
                if loose(e.alias.name) != loose(e.dst.name):
                    e.label = pretty(e.alias.name)
                elif len(roles) > 1:
                    e.label = pretty(e.alias.hierarchy)

    # -------------------------
    # 3b. write the graph
    # -------------------------
    def _connected_to_facts(self) -> set:
        """ids of the attribute nodes linked (in any direction) to at least one fact."""
        adj = defaultdict(set)
        start = set()
        for e in self.edges:
            if isinstance(e.src, Item):
                adj[id(e.src)].add(id(e.dst))
                adj[id(e.dst)].add(id(e.src))
            else:
                start.add(id(e.dst))
        seen, stack = set(start), list(start)
        while stack:
            for nxt in adj[stack.pop()]:
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return seen

    def _describe(self, graph: Graph, node: URIRef, row: Dict[str, str],
                  columns: Dict[str, URIRef]):
        """Logical name / description / sample values, according to self.metadata."""
        for col, prop in columns.items():
            val = pretty(row.get(col, ""))
            if col in ("Description", "Sample Values"):
                if self.metadata == "none":
                    continue
                if self.metadata == "llm":
                    val = self._enhance(row, col, val)
            if not val:
                continue
            if col == "Sample Values":
                for v in re.split(r"[;,]", val):
                    if v.strip():
                        graph.add((node, prop, Literal(v.strip())))
            else:
                graph.add((node, prop, Literal(val)))

    def _enhance(self, row: Dict[str, str], col: str, val: str) -> str:
        item = {k: v for k, v in row.items() if str(v).strip()}
        answer = self.agent.query(
            f"Item: {item}. {'Enhance' if val else 'Provide'} the {col}.")
        if hasattr(self.agent, "reset"):
            self.agent.reset()  # one independent request per item, no growing history
        return pretty(answer)

    def build_graph(self) -> Graph:
        self.load()
        for it in self.items:
            self.resolve(it)
        self.collect_edges()

        g = Graph()
        g.parse(self.ontology_ttl, format="turtle")
        g.bind("LLM4BI", LLM4BI)
        g.bind("LLM4BI_Indyco", self.ns)
        g.bind("xsd", XSD)

        # ---- facts (URIs minted first: a fact always gets its plain name)
        for fact in self.facts:
            node = self.fact_uri(fact)
            g.add((node, RDF.type, LLM4BI.Fact))
            if ADD_LABELS:
                g.add((node, RDFS.label, Literal(pretty(fact))))
            desc = self.descriptions.get(loose(fact))
            if desc and self.metadata != "none":
                g.add((node, LLM4BI.Description, Literal(desc)))

        # ---- attributes: one node for each item that defines an attribute
        reachable = self._connected_to_facts()
        dropped = defaultdict(int)
        owners = [it for it in self.items if it.owner is it]
        for it in owners:
            if id(it) not in reachable and not KEEP_DISCONNECTED:
                dropped[pretty(it.schema)] += 1
                continue
            node = self.item_uri(it)
            conformed = self.is_hierarchy(it.schema)
            g.add((node, RDF.type,
                   LLM4BI.ConformedAttribute if conformed else LLM4BI.Attribute))
            if MARK_HIERARCHY_ROOTS and it in self.roots.get(loose(it.schema), []):
                g.add((node, RDF.type, LLM4BI.ConformedHierarchyRoot))
            if ADD_LABELS:
                g.add((node, RDFS.label, Literal(pretty(it.name))))
            self._describe(g, node, it.row, {
                "Logical Name": LLM4BI.LogicalName,
                "Description": LLM4BI.Description,
                "Sample Values": LLM4BI.SampleValues,
            })
            for col, prop in NODE_FLAGS.items():
                if is_truthy(it.row.get(col, "")):
                    g.add((node, prop, Literal(True, datatype=XSD.boolean)))
        for schema, n in dropped.items():
            self.warn("not-connected-to-any-fact",
                      f"'{schema}': {n} attributes skipped (no fact reaches them)", limit=50)

        # ---- arcs
        for e in self.edges:
            if id(e.dst) not in reachable and not KEEP_DISCONNECTED:
                continue
            src = self.fact_uri(e.src) if isinstance(e.src, str) else self.item_uri(e.src)
            dst = self.item_uri(e.dst)
            g.add((src, self._arc_property(g, e, src, dst), dst))

        # ---- measures: one node per (fact, measure name)
        for row in self.measures.to_dict("records"):
            fact, name = row.get("FactSchema Name", ""), row.get("Item Name", "")
            if not fact.strip() or not name.strip():
                continue
            if loose(fact) not in self.fact_keys:
                self.warn("measure-of-unknown-fact", f"'{name}' in '{fact}'")
                continue
            node = self.measure_uri(fact, name)
            g.add((node, RDF.type, LLM4BI.Measure))
            g.add((self.fact_uri(fact), LLM4BI.RollUpArc, node))
            if ADD_LABELS:
                g.add((node, RDFS.label, Literal(pretty(name))))
            for op in row.get("Aggregation notes", "").split(","):
                if op.strip():
                    g.add((node, LLM4BI.AggregationOperator, Literal(op.strip())))
            self._describe(g, node, row, {
                "Description": LLM4BI.Description,
                "Sample Values": LLM4BI.SampleValues,
            })

        self._report(g)
        return g

    def _arc_property(self, g: Graph, e: Edge, src: URIRef, dst: URIRef) -> URIRef:
        """Plain arcs use LLM4BI:RollUpArc. Labelled / optional / multiple arcs get ONE
        property of their own, sub-property of the arc types that apply."""
        if not (e.label or e.optional or e.multiple):
            return LLM4BI.RollUpArc
        frag = lambda u: str(u).split("#")[-1]
        name = "_".join(p for p in (frag(src), clean_label(e.label), frag(dst)) if p)
        prop = self.mint(("arc",) + e.key(), name)
        g.add((prop, RDF.type, OWL.ObjectProperty))
        if e.label:
            g.add((prop, RDFS.label, Literal(e.label)))
        if e.optional:
            g.add((prop, RDFS.subPropertyOf, LLM4BI.OptionalArc))
        if e.multiple:
            g.add((prop, RDFS.subPropertyOf, LLM4BI.MultipleArc))
        if not (e.optional or e.multiple):
            g.add((prop, RDFS.subPropertyOf, LLM4BI.RollUpArc))
        return prop

    # -------------------------
    # sanity checks on the result
    # -------------------------
    def _report(self, g: Graph):
        ns = str(self.ns)
        classes = {LLM4BI.Fact, LLM4BI.Measure, LLM4BI.Attribute, LLM4BI.ConformedAttribute}
        typed = {s: o for s, o in g.subject_objects(RDF.type) if o in classes}
        props = set(g.subjects(RDF.type, OWL.ObjectProperty))
        adj = defaultdict(set)
        used = set()
        for s, p, o in g:
            if isinstance(o, URIRef) and str(s).startswith(ns) and str(o).startswith(ns) \
                    and s not in props:
                adj[s].add(o)
                adj[o].add(s)
                used.update((s, o))
        untyped = used - set(typed)
        facts = [s for s, o in typed.items() if o == LLM4BI.Fact]
        seen, stack = set(facts), list(facts)
        while stack:
            for nxt in adj[stack.pop()]:
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        isolated = set(typed) - seen
        count = lambda c: sum(1 for o in typed.values() if o == c)
        logger.info(
            f"Graph: {count(LLM4BI.Fact)} facts, {count(LLM4BI.Measure)} measures, "
            f"{count(LLM4BI.Attribute)} attributes, {count(LLM4BI.ConformedAttribute)} "
            f"conformed attributes, {len(props)} named arcs, {len(g)} triples")
        logger.info(f"Checks: {len(untyped)} untyped nodes, {len(isolated)} nodes not "
                    f"connected to a fact")
        for n in sorted(untyped)[:20]:
            logger.error(f"untyped node: {n}")
        for n in sorted(isolated)[:20]:
            logger.warning(f"not connected to a fact: {n}")
        if self.warnings:
            logger.info("Warnings: " + ", ".join(f"{k}={v}" for k, v in self.warnings.items()))


# ---------------------------------------------------------------------
# Script entrypoint
# ---------------------------------------------------------------------
def find_excel(name: str) -> Path:
    hits = sorted((BASE / "resources" / "input").glob(f"*/{name}.xlsx"))
    if not hits:
        raise FileNotFoundError(f"{name}.xlsx not found under {BASE / 'resources' / 'input'}")
    return hits[0]


def make_agent(kind: str):
    """LLM used only with --metadata llm (imports are lazy: the plain conversion needs
    neither credentials nor the agents package)."""
    sys.path.append(str(Path(__file__).resolve().parents[1]))
    import utils
    prompt = (BASE / "resources" / "input" / "prompts" / "metadata_enhancer_prompt.txt")
    instruction = prompt.read_text(encoding="utf-8")
    if kind == "ollama":
        from agents.OllamaAgent import OllamaAgent
        return OllamaAgent(instruction=instruction)
    from agents.GPTAgent import GPTAgent
    credentials = utils.load_yml(BASE / "resources" / "credentials.yaml")
    return GPTAgent(instruction=instruction, api_key=credentials["gpt"]["api-key"])


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--name", default=FILENAME, help="export name (without .xlsx)")
    ap.add_argument("--excel", type=Path, help="path of the export (default: searched "
                                               "in resources/input/*/<name>.xlsx)")
    ap.add_argument("--out", type=Path, help="output .ttl (default: output/ontologies/"
                                             "LLM4BI_<name>_version<KG_VERSION>.ttl)")
    ap.add_argument("--metadata", choices=["none", "excel", "llm"], default="excel",
                    help="none: structure only; excel: descriptions and sample values "
                         "of the export; llm: enhanced by the agent")
    ap.add_argument("--agent", choices=["gpt", "ollama"], default="gpt")
    args = ap.parse_args()

    excel = args.excel or find_excel(args.name)
    out = args.out or BASE / "output" / "ontologies" / f"LLM4BI_{args.name}_version{KG_VERSION}.ttl"
    onto = BASE / "resources" / "ontologies" / f"LLM4BI_Ontology_version{ONTOLOGY_VERSION}.ttl"

    builder = SchemaGraphBuilder(
        excel, onto, args.name, metadata=args.metadata,
        agent=make_agent(args.agent) if args.metadata == "llm" else None)
    graph = builder.build_graph()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(graph.serialize(format="turtle"), encoding="utf-8")
    logger.info(f"Schema graph written to {out}")


if __name__ == "__main__":
    main()
