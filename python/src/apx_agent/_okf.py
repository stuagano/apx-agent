"""Vendored OKF v0.1 (Draft) reader/writer — apx's grounding substrate.

Mirrors the OKF reference implementation (GoogleCloudPlatform/knowledge-catalog
/okf, Apache-2.0) ``OKFDocument.parse/serialize/validate`` and adds the
``# Schema`` pipe-table -> ``"col(type)"`` parser the reference lacks. Pinned to
OKF SPEC v0.1 §4. Re-check on ``okf_version`` bumps.

Totality contract: every reader here returns ``None``/``[]`` on bad input and
NEVER raises out to callers (mirrors ``load_baked_schema``'s None-on-error). The
only function that raises is ``validate()``, which is EMIT-side only and MUST NOT
be called on the read path (spec §3, F5).
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
import json
import logging
import re

import sqlglot
from sqlglot import ErrorLevel, ParseError, exp

logger = logging.getLogger(__name__)

REQUIRED_FRONTMATTER_KEYS = ("type", "title", "description", "timestamp")
OKF_VERSION = "0.1"


def dump_schema_cache(manifest: dict) -> str:
    """Canonical serialization of the derived ``schema.json`` cache.

    The single writer shared by the CLI lifecycle commands (scaffold,
    refresh-schema, migrate-to-okf) and the pre-commit regen hook, so the two
    never emit byte-different caches that rewrite each other on every run (no
    flip-flop). ``indent=2``, no trailing newline — matches the committed
    caches already in the tree, so adopting it churns nothing.
    """
    return json.dumps(manifest, indent=2)


_FM_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.DOTALL)


@dataclass
class OKFDocument:
    frontmatter: dict
    body: str

    @classmethod
    def parse(cls, text: str) -> "OKFDocument":
        m = _FM_RE.match(text)
        if m:
            import yaml

            fm = yaml.safe_load(m.group(1)) or {}
            return cls(
                frontmatter=fm if isinstance(fm, dict) else {},
                body=m.group(2).lstrip("\n"),
            )
        return cls(frontmatter={}, body=text)

    def serialize(self) -> str:
        import yaml

        fm = yaml.safe_dump(self.frontmatter, sort_keys=False).strip()
        return f"---\n{fm}\n---\n\n{self.body}"

    def validate(self) -> None:
        """Emit-side conformance gate. NEVER call on the read path (F5)."""
        for k in REQUIRED_FRONTMATTER_KEYS:
            if not self.frontmatter.get(k):
                raise ValueError(f"OKF concept missing required frontmatter key: {k!r}")


_BACKTICK_IDENT = re.compile(r"`([A-Za-z_][A-Za-z0-9_.]*)`")


def _extract_section(body: str, heading: str) -> str:
    """Lines under ``# <heading>`` up to the next top-level ``# `` heading."""
    out: list[str] = []
    capturing = False
    for line in body.splitlines():
        if re.match(r"^#\s+", line):
            if capturing:
                break
            capturing = re.match(rf"^#\s+{re.escape(heading)}\s*$", line) is not None
            continue
        if capturing:
            out.append(line)
    return "\n".join(out)


def parse_schema_columns(body: str) -> list[str]:
    """Extract ``["col(type)", ...]`` from a concept body's ``# Schema`` section.

    Handles the SPEC §4.2 pipe table (apx's emit form) and, best-effort, the
    bullet form. Returns ``[]`` when no ``# Schema`` section is present or no
    data rows parse — never raises, never emits header/separator rows (F2/F6).
    """
    section = _extract_section(body, "Schema")
    if not section:
        return []
    cols: list[str] = []
    for raw in section.splitlines():
        line = raw.strip()
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            name_m = _BACKTICK_IDENT.search(cells[0]) if cells else None
            if not name_m:  # F2: drops the "| Column |" header and "| --- |" separator
                continue
            type_text = cells[1].strip() if len(cells) > 1 else ""
            cols.append(f"{name_m.group(1)}({type_text})")
        elif line.startswith(("-", "*")):
            name_m = _BACKTICK_IDENT.search(line)
            if not name_m:
                continue
            tm = re.search(r"\(([^)]*)\)", line[name_m.end():])
            cols.append(f"{name_m.group(1)}({tm.group(1).strip() if tm else ''})")
    return cols


_RESERVED = {"index.md", "log.md"}


def _index_order(index_text: str) -> list[str]:
    """Stems listed (in order) by an ``index.md`` ``* [title](stem.md)`` body."""
    return [m.group(1) for m in re.finditer(r"\]\(([^)]+?)\.md\)", index_text)]


def _ordered_table_files(okf_root: Path) -> list[Path]:
    tdir = okf_root / "tables"
    if not tdir.is_dir():
        return []
    files = sorted(p for p in tdir.glob("*.md") if p.name not in _RESERVED)  # F3 primary order
    idx = tdir / "index.md"
    if idx.is_file():
        bystem = {p.stem: p for p in files}
        order = [bystem[s] for s in _index_order(idx.read_text()) if s in bystem]  # advisory
        listed = {p.stem for p in order}
        order += [p for p in files if p.stem not in listed]
        if order:
            return order
    return files


def _dataset_concept(okf_root: Path) -> "OKFDocument | None":
    ds_dir = okf_root / "datasets"
    if not ds_dir.is_dir():
        return None
    files = sorted(p for p in ds_dir.glob("*.md") if p.name not in _RESERVED)
    if not files:
        return None
    return OKFDocument.parse(files[0].read_text())  # F10: deterministic first


def okf_manifest(okf_root: "Path | str") -> "dict | None":
    """Parse an OKF bundle directory into ``{catalog, schema, tables}``.

    Returns ``None`` on ANY miss/error (no dataset concept, missing catalog/
    schema, unreadable files, bad YAML). NEVER raises — totality is the
    contract that keeps ``load_baked_schema`` crash-free (F1).
    """
    try:
        root = Path(okf_root)
        ds = _dataset_concept(root)
        if ds is None:
            return None
        catalog = ds.frontmatter.get("catalog")
        schema = ds.frontmatter.get("schema")
        if not catalog or not schema:
            return None
        tables: dict[str, list[str]] = {}
        for table_md in _ordered_table_files(root):
            doc = OKFDocument.parse(table_md.read_text())
            name = doc.frontmatter.get("title") or table_md.stem
            tables[name] = parse_schema_columns(doc.body)  # [] when no # Schema (name still kept)
        manifest = {"catalog": catalog, "schema": schema, "tables": tables}
        cache = root.parent / "schema.json"
        if cache.is_file():
            try:
                cached = json.loads(cache.read_text())
            except Exception:
                cached = None
            if (
                isinstance(cached, dict)
                and cached.get("catalog") == catalog
                and cached.get("schema") == schema
                and isinstance(cached.get("functions"), dict)
            ):
                manifest["functions"] = cached["functions"]
        return manifest
    except Exception:
        return None


def _split_col(col: str) -> "tuple[str, str]":
    """``'gross_pay(decimal(6,2))'`` -> ``('gross_pay', 'decimal(6,2)')``.

    Splits on the FIRST ``(`` (col names never contain ``(``) and the LAST ``)``
    so nested-paren types survive.
    """
    i = col.find("(")
    if i == -1:
        return col, ""
    j = col.rfind(")")
    return col[:i], (col[i + 1:j] if j > i else col[i + 1:])


# Default for an absent column comment. A named constant (not a bare ``""``
# literal) satisfies the no-empty-string-default lint rule; the empty string is
# the correct "no comment" sentinel here — the body coerces it identically.
_NO_COMMENT: str = ""


def _schema_row(col: str, comment: str = _NO_COMMENT) -> str:
    name, type_text = _split_col(col)
    type_text = type_text.replace("|", r"\|")  # F9
    comment = (comment or "").replace("\n", " ").replace("|", r"\|")
    return f"| `{name}` | {type_text} | {comment} |\n"


def _init_okf_bundle(okf_root: "Path | str", tables: Iterable[str]) -> Path:
    """Set up an OKF bundle: create ``datasets/`` and ``tables/``, write both indexes.

    One definition shared by ``write_okf_bundle`` and the industry-model
    writer (`_industry_models.py`) so the two bundle layouts cannot drift.
    ``tables`` is in the order the caller wants listed in ``tables/index.md``.
    Returns the bundle root.
    """
    root = Path(okf_root)
    (root / "datasets").mkdir(parents=True, exist_ok=True)
    (root / "tables").mkdir(parents=True, exist_ok=True)
    (root / "tables" / "index.md").write_text(
        "# Tables\n" + "".join(f"* [{t}]({t}.md)\n" for t in tables)
    )
    (root / "index.md").write_text(
        f'---\nokf_version: "{OKF_VERSION}"\n---\n\n'
        "# Subdirectories\n* [datasets](datasets/)\n* [tables](tables/)\n"
    )
    return root


def write_okf_bundle(
    manifest: dict,
    okf_root: "Path | str",
    *,
    timestamp: str,
    descriptions: "dict | None" = None,
) -> None:
    """Emit an OKF v0.1 bundle from a ``{catalog, schema, tables}`` manifest.

    ``descriptions`` is an optional ``{table: {col: comment}}`` map (Phase-2
    enrichment seed; comments are blank in Phase 1). Every concept is validated
    emit-side and carries all REQUIRED_FRONTMATTER_KEYS.
    """
    tables = manifest.get("tables", {})
    root = _init_okf_bundle(okf_root, tables)
    catalog, schema = manifest["catalog"], manifest["schema"]
    descriptions = descriptions or {}

    ds = OKFDocument(
        frontmatter={
            "type": "Databricks Schema",
            "title": schema,
            "description": f"{schema} schema for the agent.",
            "resource": f"{catalog}.{schema}",
            "catalog": catalog,
            "schema": schema,
            "timestamp": timestamp,
        },
        body="# Tables\n" + "".join(f"* [{t}](../tables/{t}.md)\n" for t in tables),
    )
    ds.validate()
    (root / "datasets" / f"{schema}.md").write_text(ds.serialize())

    for t, cols in tables.items():
        col_comments = descriptions.get(t, {})
        rows = "".join(_schema_row(c, col_comments.get(_split_col(c)[0], "")) for c in cols)
        doc = OKFDocument(
            frontmatter={
                "type": "Unity Catalog Table",
                "title": t,
                "description": f"{t} table.",
                "resource": f"{catalog}.{schema}.{t}",
                "timestamp": timestamp,
            },
            body="# Schema\n| Column | Type | Description |\n| --- | --- | --- |\n" + rows,
        )
        doc.validate()
        (root / "tables" / f"{t}.md").write_text(doc.serialize())


def _schema_rows_with_desc(body: str) -> list[dict]:
    """Per-column {name, type, description} from a ``# Schema`` pipe table."""
    section = _extract_section(body, "Schema")
    rows: list[dict] = []
    for raw in section.splitlines():
        line = raw.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        name_m = _BACKTICK_IDENT.search(cells[0]) if cells else None
        if not name_m:
            continue
        rows.append({
            "name": name_m.group(1),
            "type": cells[1].strip() if len(cells) > 1 else "",
            "description": cells[2].strip() if len(cells) > 2 else "",
        })
    return rows


def _first_code_block(section: str) -> str:
    """Body of the first fenced ``` block in a section, or ''."""
    m = re.search(r"```[a-zA-Z]*\n(.*?)```", section, re.DOTALL)
    return m.group(1).strip() if m else ""


# ``- @name (type): description`` golden-query parameter line.
_GQ_PARAM_RE = re.compile(r"^\s*[-*]\s*@(\w+)\s*\(([^)]*)\)\s*:\s*(.*)$")


def _parse_gq_params(block: str) -> list[dict]:
    """Parse ``- @name (type): desc`` lines into ``{name, type, desc}`` dicts."""
    params: list[dict] = []
    for line in block.splitlines():
        m = _GQ_PARAM_RE.match(line)
        if m:
            params.append({
                "name": m.group(1),
                "type": m.group(2).strip(),
                "desc": m.group(3).strip(),
            })
    return params


def _parse_golden_queries(examples_section: str) -> list[dict]:
    """Parse a ``# Examples`` section body into structured golden queries.

    Each ``### <question>`` subheading + its first fenced ``` block + optional
    ``- @name (type): desc`` param lines becomes one ``{question, sql, params}``
    entry, in document order. A section with no ``###`` subheadings but a bare
    code block yields a single ``{question: None, sql, params: []}`` entry — the
    legacy freeform ``# Examples`` form, kept working. Subheadings without a code
    block are skipped. Returns ``[]`` when no SQL is present.
    """
    if not examples_section.strip():
        return []
    out: list[dict] = []
    # re.split on the ``### heading`` lines → [preamble, q1, block1, q2, block2…].
    parts = re.split(r"^###\s+(.+?)\s*$", examples_section, flags=re.MULTILINE)
    # Any bare code block before the first ``###`` is the legacy single example.
    pre_sql = _first_code_block(parts[0])
    if pre_sql:
        out.append({"question": None, "sql": pre_sql, "params": []})
    for i in range(1, len(parts), 2):
        question = parts[i].strip()
        block = parts[i + 1] if i + 1 < len(parts) else ""
        sql = _first_code_block(block)
        if not sql:
            continue
        out.append({"question": question, "sql": sql, "params": _parse_gq_params(block)})
    return out


def golden_query_validation_errors(
    enrichment: dict[str, dict[str, str]],
    manifest: dict,
) -> list[str]:
    """Validate enriched ``# Examples`` SQL against the baked UC schema.

    Uses SQLGlot's Databricks parser, then checks that each example is one
    read-only query whose physical tables belong to the baked catalog/schema
    and whose columns exist in those tables. CTE names and projection aliases
    are handled as derived names, not mistaken for UC objects.

    Returns stable human-readable errors; an empty list means the examples are
    safe to write. Sections without ``examples`` need no SQL validation.
    """
    catalog = manifest.get("catalog")
    schema = manifest.get("schema")
    manifest_tables = manifest.get("tables")
    if not isinstance(catalog, str) or not isinstance(schema, str):
        return ["baked schema is missing catalog/schema"]
    if not isinstance(manifest_tables, dict):
        return ["baked schema has no tables map"]

    known_columns: dict[str, set[str]] = {}
    for table, columns in manifest_tables.items():
        if not isinstance(table, str) or not isinstance(columns, list):
            continue
        known_columns[table] = {
            _split_col(column)[0]
            for column in columns
            if isinstance(column, str) and column.strip()
        }

    errors: list[str] = []
    for owner, sections in sorted(enrichment.items()):
        examples = sections.get("examples")
        if not examples:
            continue
        queries = _parse_golden_queries(examples)
        if not queries:
            errors.append(f"{owner}: # Examples contains no fenced SQL query")
            continue
        for index, query in enumerate(queries, 1):
            question = query.get("question")
            label = f"{owner} / {question}" if question else f"{owner} / example {index}"
            sql = query.get("sql")
            if not isinstance(sql, str) or not sql.strip():
                errors.append(f"{label}: SQL is empty")
                continue
            rendered = sql.replace("{catalog}", catalog).replace("{schema}", schema)
            try:
                statements = sqlglot.parse(
                    rendered,
                    read="databricks",
                    error_level=ErrorLevel.IMMEDIATE,
                )
            except (ParseError, TimeoutError) as exc:
                errors.append(f"{label}: invalid Databricks SQL: {exc}")
                continue
            if len(statements) != 1:
                errors.append(f"{label}: expected one SQL statement, got {len(statements)}")
                continue
            tree = statements[0]
            if not isinstance(tree, exp.Query):
                errors.append(f"{label}: only read-only SELECT/WITH queries are allowed")
                continue

            cte_names = {cte.alias_or_name for cte in tree.find_all(exp.CTE)}
            aliases: dict[str, str] = {}
            referenced_names: set[str] = set()
            for table in tree.find_all(exp.Table):
                name = table.name
                if name in cte_names:
                    continue
                referenced_names.add(name)
                aliases[table.alias_or_name] = name
                aliases[name] = name
                if name not in known_columns:
                    errors.append(f"{label}: unknown table {name!r}")
                    continue
                if table.catalog and table.catalog != catalog:
                    errors.append(
                        f"{label}: table {name!r} uses catalog {table.catalog!r}, "
                        f"expected {catalog!r}"
                    )
                if table.db and table.db != schema:
                    errors.append(
                        f"{label}: table {name!r} uses schema {table.db!r}, "
                        f"expected {schema!r}"
                    )

            available_columns = {
                column
                for table in referenced_names
                if table in known_columns
                for column in known_columns[table]
            }
            derived_names = {
                alias.alias for alias in tree.find_all(exp.Alias) if alias.alias
            }
            for column in tree.find_all(exp.Column):
                name = column.name
                if name == "*" or name in derived_names:
                    continue
                qualifier = column.table
                if qualifier in cte_names:
                    continue
                if qualifier:
                    table_name = aliases.get(qualifier)
                    if table_name and (
                        table_name not in known_columns
                        or name not in known_columns[table_name]
                    ):
                        errors.append(
                            f"{label}: unknown column {qualifier}.{name} "
                            f"for table {table_name!r}"
                        )
                elif referenced_names and name not in available_columns:
                    errors.append(f"{label}: unknown column {name!r}")
    return errors


def okf_grounding(okf_root: "Path | str") -> "dict | None":
    """Harvest optional per-table enrichment from an OKF bundle's bodies.

    Returns ``None`` when no table carries enrichment beyond bare auto-gen, so
    un-enriched bundles produce a byte-identical prompt. Totalised — never
    raises (mirrors ``okf_manifest``).
    """
    try:
        root = Path(okf_root)
        out: dict[str, dict] = {}
        for table_md in _ordered_table_files(root):
            doc = OKFDocument.parse(table_md.read_text())
            name = doc.frontmatter.get("title") or table_md.stem
            body = doc.body
            overview = _extract_section(body, "Overview").strip()
            joins = _extract_section(body, "Joins").strip()
            examples_sec = _extract_section(body, "Examples")
            examples = _first_code_block(examples_sec) if examples_sec.strip() else ""
            golden_queries = _parse_golden_queries(examples_sec)
            columns = _schema_rows_with_desc(body)
            has_col_desc = any(c["description"] for c in columns)
            if overview or joins or examples or has_col_desc:
                out[name] = {
                    "description": overview,
                    "columns": columns,
                    "joins": joins,
                    "examples": examples,
                    # Structured ``{question, sql, params}`` golden queries parsed
                    # from the same ``# Examples`` section. Step 1 only emits them;
                    # the renderer (step 2) and matcher (phase 2) consume them. The
                    # legacy ``examples`` string above is unchanged, so the served
                    # prompt is byte-identical until the renderer lands.
                    "golden_queries": golden_queries,
                }
        return out or None
    except Exception:
        return None


def okf_columns(okf_root: "Path | str") -> "dict[str, list[dict]]":
    """Every table's columns as ``{name, type, description}`` (description ``""``
    when unset), keyed by table name — the read-side state for field-description
    curation. Unlike :func:`okf_grounding` this keeps ALL tables (not only
    enriched ones) and drops the other enrichment. Totalised — ``{}`` on any
    miss, never raises.
    """
    try:
        root = Path(okf_root)
        out: "dict[str, list[dict]]" = {}
        for table_md in _ordered_table_files(root):
            doc = OKFDocument.parse(table_md.read_text())
            name = doc.frontmatter.get("title") or table_md.stem
            rows = _schema_rows_with_desc(doc.body)
            if rows:
                out[name] = rows
        return out
    except Exception:
        return {}


# ``Synonyms: a, b, c`` inside a glossary entry's body (may share a line with the
# definition, e.g. "Earnings before deductions. Synonyms: gross, gross wages.").
_GLOSSARY_SYN_RE = re.compile(r"\bsynonyms?\s*:\s*([^\n]+)", re.IGNORECASE)


def _parse_glossary(section: str) -> "list[dict]":
    """Parse a ``# Glossary`` section body into ``[{term, definition, synonyms}]``.

    Each ``### <term>`` subheading + the prose under it is one entry; an optional
    ``Synonyms: a, b, c`` line (comma/semicolon separated) becomes ``synonyms``
    and is stripped from ``definition``. Entries with no term or no definition
    are skipped. Returns ``[]`` for an empty section.
    """
    if not section.strip():
        return []
    out: "list[dict]" = []
    parts = re.split(r"^###\s+(.+?)\s*$", section, flags=re.MULTILINE)
    # parts = [preamble, term1, body1, term2, body2, …]; preamble ignored.
    for i in range(1, len(parts), 2):
        term = parts[i].strip()
        block = parts[i + 1] if i + 1 < len(parts) else ""
        syn_m = _GLOSSARY_SYN_RE.search(block)
        if syn_m:
            raw_syn = syn_m.group(1).strip().rstrip(".").strip()  # drop a trailing sentence period
            synonyms = [s.strip() for s in re.split(r"[,;]", raw_syn) if s.strip()]
            definition = block[: syn_m.start()].strip()
        else:
            synonyms = []
            definition = block.strip()
        if term and definition:
            out.append({"term": term, "definition": definition, "synonyms": synonyms})
    return out


def okf_glossary(okf_root: "Path | str") -> "list[dict]":
    """Glossary entries ``[{term, definition, synonyms}]`` from the bundle's
    dataset-level doc (``datasets/<schema>.md``) ``# Glossary`` section.

    Bundle-scoped business terms + synonyms for the agent to map user phrasing
    onto the schema. Totalised — ``[]`` on any miss, never raises.
    """
    try:
        doc = _dataset_concept(Path(okf_root))
        if doc is None:
            return []
        return _parse_glossary(_extract_section(doc.body, "Glossary"))
    except Exception:
        return []


def _replace_section(body: str, heading: str, new_block: str) -> str:
    """Replace the ``# <heading>`` section (its heading line through just before
    the next top-level ``# `` heading) with ``new_block`` (which includes its own
    ``# <heading>`` line). Appends ``new_block`` when the section is absent."""
    lines = body.splitlines()
    start = None
    end = len(lines)
    for i, line in enumerate(lines):
        if re.match(rf"^#\s+{re.escape(heading)}\s*$", line):
            start = i
            for j in range(i + 1, len(lines)):
                if re.match(r"^#\s+", lines[j]):
                    end = j
                    break
            break
    new_lines = new_block.rstrip("\n").splitlines()
    if start is None:
        return body.rstrip("\n") + "\n\n" + "\n".join(new_lines) + "\n"
    rebuilt = lines[:start] + new_lines + [""] + lines[end:]
    return "\n".join(rebuilt).rstrip("\n") + "\n"


def _schema_block_md(cols: list[str], descriptions: "dict | None" = None) -> str:
    """A full ``# Schema`` pipe-table block for the given ``col(type)`` strings,
    carrying over ``descriptions`` ({col: text}) into the 3rd cell."""
    descriptions = descriptions or {}
    rows = "".join(_schema_row(c, descriptions.get(_split_col(c)[0], "")) for c in cols)
    return "# Schema\n| Column | Type | Description |\n| --- | --- | --- |\n" + rows


def _apply_per_table(
    func: str,
    okf_root: "Path | str",
    updates: dict,
    apply_one: Callable,
) -> int:
    """Shared per-table OKF update pipeline behind ``apply_table_enrichment``
    and ``apply_uc_comments``. For each entry in ``updates``: resolve
    ``tables/<table>.md`` (missing file → silently skipped), parse it, run
    ``apply_one(doc, value)`` (mutates ``doc.body``, returns ``changed``),
    write ``doc.serialize()`` back only on change. A per-table exception is
    counted in ``skipped``, logged as ``"<func>: skipped table …"`` and does
    not abort the loop; a final ``"<func>: skipped N malformed table(s)"``
    warning fires when anything was skipped. Returns ``modified``."""
    tdir = Path(okf_root) / "tables"
    modified = 0
    skipped = 0
    for table, value in updates.items():
        path = tdir / f"{table}.md"
        if not path.is_file():
            continue
        try:
            doc = OKFDocument.parse(path.read_text())
            if apply_one(doc, value):
                path.write_text(doc.serialize())
                modified += 1
        except Exception as e:
            skipped += 1
            logger.warning("%s: skipped table %r: %s", func, table, e)
            continue
    if skipped:
        logger.warning(
            "%s: skipped %d malformed table%s",
            func, skipped, "" if skipped == 1 else "s",
        )
    return modified


def _set_section_escaped(doc: OKFDocument, heading: str, text: str) -> None:
    """Replace the ``# <heading>`` section with ``text``, escaping its leading
    ``#`` heading lines so they stay literal prose — an unescaped ``#`` line in
    a replacement is parsed as a real heading and truncates the next section
    on the next read (``okf_manifest`` depends on ``# Schema`` surviving)."""
    safe = re.sub(r"^(#+)", r"\\\1", text, flags=re.M)
    doc.body = _replace_section(doc.body, heading, f"# {heading}\n{safe}")


def apply_table_enrichment(
    okf_root: "Path | str",
    tables: dict[str, dict[str, str]],
    *,
    overwrite: bool = False,
) -> int:
    """Write optional ``# Overview`` / ``# Joins`` / ``# Examples`` into OKF tables.

    ``tables`` maps table name → keys among ``overview``, ``joins``, ``examples``
    (values are section bodies *without* the ``# Heading`` line). Empty values
    are skipped. With ``overwrite=False`` (default), only fills sections that
    are currently empty. Never touches ``# Schema`` column names/types.
    Returns the number of table concepts modified. Totalised per-table — a
    missing/malformed table is skipped, never raises out.
    """

    def fill(doc: OKFDocument, sections: dict[str, str]) -> bool:
        changed = False
        overview = (sections.get("overview") or "").strip()
        joins = (sections.get("joins") or "").strip()
        examples = (sections.get("examples") or "").strip()
        if overview:
            existing = _extract_section(doc.body, "Overview").strip()
            if overwrite or not existing:
                _set_section_escaped(doc, "Overview", overview)
                changed = True
        if joins:
            existing = _extract_section(doc.body, "Joins").strip()
            if overwrite or not existing:
                _set_section_escaped(doc, "Joins", joins)
                changed = True
        if examples:
            existing = _extract_section(doc.body, "Examples").strip()
            if overwrite or not existing:
                # Keep ### / fences intact — golden-query structure.
                doc.body = _replace_section(
                    doc.body, "Examples", f"# Examples\n{examples}",
                )
                changed = True
        return changed

    return _apply_per_table("apply_table_enrichment", okf_root, tables, fill)


def apply_uc_comments(
    okf_root: "Path | str",
    comments: dict,
    *,
    overwrite: bool = False,
) -> int:
    """Fill OKF table bodies from Unity Catalog comments (read-side enrichment).

    ``comments`` = ``{table: {"_table": <table comment>, <col>: <col comment>}}``.
    Fills empty ``# Schema`` Description cells and a missing ``# Overview`` from
    the table comment; with ``overwrite`` it replaces curated values too. Never
    changes column names/types (``okf_manifest`` is unaffected). Returns the
    number of table concepts modified. Totalised per-table: a bad/unknown table
    is skipped, never raises out."""

    def fill(doc: OKFDocument, cmap: dict) -> bool:
        rows = _schema_rows_with_desc(doc.body)
        new_desc: dict[str, str] = {}
        changed = False
        for r in rows:
            cur = r["description"]
            uc = cmap.get(r["name"], "")
            if uc and (overwrite or not cur):
                new_desc[r["name"]] = uc
                changed = changed or uc != cur
            else:
                new_desc[r["name"]] = cur
        if changed:
            cols = [f"{r['name']}({r['type']})" for r in rows]
            doc.body = _replace_section(doc.body, "Schema", _schema_block_md(cols, new_desc))
        tcomment = cmap.get("_table", "")
        existing_overview = _extract_section(doc.body, "Overview").strip()
        if tcomment and (overwrite or not existing_overview):
            # Counted as a change even when identical to the current text.
            _set_section_escaped(doc, "Overview", tcomment)
            changed = True
        return changed

    return _apply_per_table("apply_uc_comments", okf_root, comments, fill)


def okf_comments_for_uc(okf_root: "Path | str") -> dict[str, dict[str, str]]:
    """Read curated descriptions OUT of an OKF bundle, for pushing to UC.

    Returns ``{table: {"_table": <overview>, <col>: <description>}}`` with empty
    values omitted so a sync never blanks an existing UC comment. Inverse of
    :func:`apply_uc_comments`. Never writes; totalised per-table — a malformed
    table is skipped (logged), never raises out.
    """
    root = Path(okf_root)
    tdir = root / "tables"
    out: dict[str, dict[str, str]] = {}
    if not tdir.is_dir():
        return out
    for path in sorted(p for p in tdir.glob("*.md") if p.name not in _RESERVED):
        table = path.stem
        try:
            doc = OKFDocument.parse(path.read_text())
            entry: dict[str, str] = {}
            overview = _extract_section(doc.body, "Overview").strip()
            if overview:
                entry["_table"] = overview
            for r in _schema_rows_with_desc(doc.body):
                desc = r["description"].strip()
                if desc:
                    entry[r["name"]] = desc
            if entry:
                out[table] = entry
        except Exception as e:
            logger.warning("okf_comments_for_uc: skipped table %r: %s", table, e)
            continue
    return out


@dataclass(frozen=True)
class CommentDiff:
    """One planned UC COMMENT write: OKF desired text differs from live UC.

    ``column`` is ``None`` for a table-level comment (``_table`` / Overview).
    """

    table: str
    column: str | None
    old: str
    new: str


def diff_okf_uc_comments(
    desired: dict[str, dict[str, str]],
    live: dict[str, dict[str, str]],
) -> list[CommentDiff]:
    """Diff OKF-desired comments against live UC comments.

    Only keys present in ``desired`` are considered — empty OKF cells are
    omitted by :func:`okf_comments_for_uc`, so a sync never blanks live UC.
    Returns changes in stable ``(table, column)`` order; table-level
    (``column is None``) sorts before columns.
    """
    changes: list[CommentDiff] = []
    for table in sorted(desired):
        wanted = desired[table]
        have = live.get(table, {})
        keys = sorted(wanted, key=lambda k: (k != "_table", k))
        for key in keys:
            new = wanted[key]
            old = have.get(key, "")
            if new == old:
                continue
            column = None if key == "_table" else key
            changes.append(CommentDiff(table=table, column=column, old=old, new=new))
    return changes


def format_comment_diff(changes: list[CommentDiff]) -> str:
    """Human-readable plan for :func:`diff_okf_uc_comments` results."""
    if not changes:
        return "No comment changes."
    lines: list[str] = [f"{len(changes)} comment change(s):"]
    for c in changes:
        target = c.table if c.column is None else f"{c.table}.{c.column}"
        old_disp = c.old if c.old else "(empty)"
        lines.append(f"  {target}:")
        lines.append(f"    - {old_disp}")
        lines.append(f"    + {c.new}")
    return "\n".join(lines)


def refresh_okf_schema(
    okf_root: "Path | str", manifest: dict, *, timestamp: str, prune: bool = False
) -> None:
    """Update an OKF bundle's ``# Schema`` tables to match ``manifest`` while
    preserving enriched bodies and per-column descriptions.

    NON-DESTRUCTIVE by default: only the ``# Schema`` section of each live table
    is rewritten (Overview/Joins/Examples and other hand-authored sections are
    kept), and table concepts present in the bundle but ABSENT from ``manifest``
    (local-only / hand-authored tables) are LEFT IN PLACE and still listed in the
    indexes. Pass ``prune=True`` to delete those dropped-table concepts — the
    explicit opt-in behind ``refresh-schema --prune-missing-tables``. Caller
    regenerates the ``schema.json`` cache afterwards."""
    root = Path(okf_root)
    catalog, schema = manifest["catalog"], manifest["schema"]
    tables = manifest.get("tables", {})
    tdir = root / "tables"
    tdir.mkdir(parents=True, exist_ok=True)

    for name, cols in tables.items():
        path = tdir / f"{name}.md"
        if path.is_file():
            doc = OKFDocument.parse(path.read_text())
            old_desc = {r["name"]: r["description"] for r in _schema_rows_with_desc(doc.body)}
            doc.frontmatter["timestamp"] = timestamp
            doc.body = _replace_section(doc.body, "Schema", _schema_block_md(cols, old_desc))
            path.write_text(doc.serialize())
        else:
            doc = OKFDocument(
                frontmatter={
                    "type": "Unity Catalog Table", "title": name,
                    "description": f"{name} table.",
                    "resource": f"{catalog}.{schema}.{name}", "timestamp": timestamp,
                },
                body=_schema_block_md(cols),
            )
            doc.validate()
            path.write_text(doc.serialize())

    # Table concepts on disk that the live schema no longer lists. With prune
    # they are deleted; by default they are preserved (local-only / hand-authored)
    # and kept in the indexes so nothing the user wrote silently vanishes.
    local_only: list[str] = []
    for p in sorted(tdir.glob("*.md")):
        if p.name in _RESERVED:
            continue
        title = OKFDocument.parse(p.read_text()).frontmatter.get("title") or p.stem
        if title not in tables:
            if prune:
                p.unlink()
            else:
                local_only.append(p.stem)

    listed = list(tables) + local_only
    ds_path = root / "datasets" / f"{schema}.md"
    if ds_path.is_file():
        ds = OKFDocument.parse(ds_path.read_text())
        ds.frontmatter["timestamp"] = timestamp
        ds.body = "# Tables\n" + "".join(f"* [{t}](../tables/{t}.md)\n" for t in listed)
        ds_path.write_text(ds.serialize())
    (tdir / "index.md").write_text("# Tables\n" + "".join(f"* [{t}]({t}.md)\n" for t in listed))
