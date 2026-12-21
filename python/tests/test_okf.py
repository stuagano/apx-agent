"""Tests for the vendored OKF v0.1 reader/writer (_okf.py)."""
from __future__ import annotations

from apx_agent._okf import OKFDocument, REQUIRED_FRONTMATTER_KEYS


class TestOKFDocument:
    def test_parse_roundtrip(self):
        text = (
            "---\n"
            "type: Unity Catalog Table\n"
            "title: pay_runs\n"
            "description: One row per employee per pay period.\n"
            "timestamp: '2026-06-16T00:00:00+00:00'\n"
            "---\n\n"
            "# Schema\n| Column | Type | Description |\n| --- | --- | --- |\n"
            "| `run_id` | string |  |\n"
        )
        doc = OKFDocument.parse(text)
        assert doc.frontmatter["type"] == "Unity Catalog Table"
        assert doc.frontmatter["title"] == "pay_runs"
        assert doc.body.startswith("# Schema")
        again = OKFDocument.parse(doc.serialize())
        assert again.frontmatter == doc.frontmatter
        assert again.body.strip() == doc.body.strip()

    def test_parse_no_frontmatter_is_tolerant(self):
        doc = OKFDocument.parse("# Just a body\nno frontmatter")
        assert doc.frontmatter == {}
        assert "Just a body" in doc.body

    def test_body_with_horizontal_rule_not_split_as_frontmatter(self):
        text = "---\ntype: X\ntitle: t\ndescription: d\ntimestamp: z\n---\n\n# Schema\n| --- |\n| `a` | int |\n"
        doc = OKFDocument.parse(text)
        assert doc.frontmatter["type"] == "X"
        assert "| `a` | int |" in doc.body

    def test_validate_requires_keys_emit_side(self):
        import pytest
        doc = OKFDocument(frontmatter={"type": "X"}, body="")
        with pytest.raises(ValueError):
            doc.validate()
        OKFDocument(
            frontmatter={"type": "X", "title": "t", "description": "d", "timestamp": "z"},
            body="",
        ).validate()


class TestParseSchemaColumns:
    def test_pipe_table_extracts_col_and_type(self):
        from apx_agent._okf import parse_schema_columns
        body = (
            "# Schema\n"
            "| Column | Type | Description |\n"
            "| --- | --- | --- |\n"
            "| `run_id` | string |  |\n"
            "| `gross_pay` | decimal(6,2) | Gross pay. |\n"
            "| `tags` | array<string> |  |\n"
        )
        assert parse_schema_columns(body) == [
            "run_id(string)",
            "gross_pay(decimal(6,2))",
            "tags(array<string>)",
        ]

    def test_fk_link_in_description_does_not_pollute_name(self):
        from apx_agent._okf import parse_schema_columns
        body = (
            "# Schema\n| Column | Type | Description |\n| --- | --- | --- |\n"
            "| `employee_id` | string | FK -> [`employees`](/tables/employees.md) |\n"
        )
        assert parse_schema_columns(body) == ["employee_id(string)"]

    def test_missing_schema_section_returns_empty(self):
        from apx_agent._okf import parse_schema_columns
        assert parse_schema_columns("# Overview\nno schema here") == []

    def test_stops_at_next_heading(self):
        from apx_agent._okf import parse_schema_columns
        body = (
            "# Schema\n| Column | Type |\n| --- | --- |\n| `a` | int |\n"
            "# Joins\n| `not_a_col` | nope |\n"
        )
        assert parse_schema_columns(body) == ["a(int)"]

    def test_bullet_form_best_effort(self):
        from apx_agent._okf import parse_schema_columns
        body = "# Schema\n- `event_date` (STRING): the date\n"
        assert parse_schema_columns(body) == ["event_date(STRING)"]


class TestOKFManifest:
    def _write_bundle(self, root, *, tables_order):
        okf = root / ".apx" / "okf"
        (okf / "datasets").mkdir(parents=True)
        (okf / "tables").mkdir(parents=True)
        (okf / "datasets" / "payroll_demo.md").write_text(
            "---\ntype: Databricks Schema\ntitle: payroll_demo\n"
            "description: d\ncatalog: cat\nschema: payroll_demo\ntimestamp: z\n---\n\n# Tables\n"
        )
        for t, cols in tables_order:
            rows = "".join(f"| `{c}` | int |  |\n" for c in cols)
            (okf / "tables" / f"{t}.md").write_text(
                f"---\ntype: Unity Catalog Table\ntitle: {t}\ndescription: d\ntimestamp: z\n---\n\n"
                f"# Schema\n| Column | Type | Description |\n| --- | --- | --- |\n{rows}"
            )
        return okf

    def test_parses_catalog_schema_tables(self, tmp_path):
        from apx_agent._okf import okf_manifest
        okf = self._write_bundle(tmp_path, tables_order=[("employees", ["a", "b"]), ("pay_runs", ["c"])])
        out = okf_manifest(okf)
        assert out["catalog"] == "cat"
        assert out["schema"] == "payroll_demo"
        assert out["tables"] == {"employees": ["a(int)", "b(int)"], "pay_runs": ["c(int)"]}

    def test_excludes_reserved_index_md_no_phantom_table(self, tmp_path):
        from apx_agent._okf import okf_manifest
        okf = self._write_bundle(tmp_path, tables_order=[("employees", ["a"])])
        (okf / "tables" / "index.md").write_text("# Tables\n* [employees](employees.md)\n")
        out = okf_manifest(okf)
        assert "index" not in out["tables"]
        assert set(out["tables"]) == {"employees"}

    def test_missing_dataset_returns_none(self, tmp_path):
        from apx_agent._okf import okf_manifest
        okf = tmp_path / ".apx" / "okf" / "tables"
        okf.mkdir(parents=True)
        assert okf_manifest(tmp_path / ".apx" / "okf") is None

    def test_malformed_bundle_returns_none_never_raises(self, tmp_path):
        from apx_agent._okf import okf_manifest
        okf = tmp_path / ".apx" / "okf"
        (okf / "datasets").mkdir(parents=True)
        (okf / "datasets" / "x.md").write_text("---\nnot: : valid: yaml\n: -\n---\n")
        assert okf_manifest(okf) is None


class TestWriteOKFBundle:
    def test_roundtrip_manifest(self, tmp_path):
        from apx_agent._okf import write_okf_bundle, okf_manifest
        manifest = {
            "catalog": "serverless_stable_qh44kx_catalog",
            "schema": "payroll_demo",
            "tables": {
                "employees": ["employee_id(string)", "hire_date(date)"],
                "pay_runs": ["gross_pay(decimal(6,2))", "tags(array<string>)"],
            },
        }
        okf = tmp_path / ".apx" / "okf"
        write_okf_bundle(manifest, okf, timestamp="2026-06-16T00:00:00+00:00")
        assert okf_manifest(okf) == manifest

    def test_emitted_concepts_are_okf_conformant(self, tmp_path):
        from apx_agent._okf import write_okf_bundle, OKFDocument, REQUIRED_FRONTMATTER_KEYS
        write_okf_bundle(
            {"catalog": "c", "schema": "s", "tables": {"t": ["a(int)"]}},
            tmp_path, timestamp="z",
        )
        for md in (tmp_path / "tables").glob("*.md"):
            if md.name in {"index.md", "log.md"}:
                continue
            fm = OKFDocument.parse(md.read_text()).frontmatter
            assert all(fm.get(k) for k in REQUIRED_FRONTMATTER_KEYS)

    def test_pipe_in_comment_is_escaped(self, tmp_path):
        from apx_agent._okf import write_okf_bundle, okf_manifest
        m = {"catalog": "c", "schema": "s", "tables": {"t": ["x(string)"]}}
        write_okf_bundle(m, tmp_path, timestamp="z", descriptions={"t": {"x": "a | b"}})
        assert okf_manifest(tmp_path)["tables"]["t"] == ["x(string)"]


class TestNonAlphabeticalOrder:
    def test_index_md_pins_non_alphabetical_order(self, tmp_path):
        from apx_agent._okf import write_okf_bundle, okf_manifest
        from apx_agent._schema import build_instructions_from_schema

        # pay_runs BEFORE employees — deliberately NOT sorted() order.
        m = {
            "catalog": "c",
            "schema": "s",
            "tables": {
                "pay_runs": ["gross_pay(decimal(6,2))"],
                "employees": ["employee_id(string)"],
            },
        }
        okf = tmp_path / "okf"
        write_okf_bundle(m, okf, timestamp="z")
        out = okf_manifest(okf)
        # tables/index.md (written in manifest order) must pin the non-alpha order,
        # overriding sorted() which would give [employees, pay_runs].
        assert list(out["tables"].keys()) == ["pay_runs", "employees"]
        before = build_instructions_from_schema(m["catalog"], m["schema"], m["tables"])
        after = build_instructions_from_schema(m["catalog"], m["schema"], out["tables"])
        assert after == before  # order-sensitive prompt stays byte-identical


class TestInitOKFBundle:
    def test_indexes_list_tables_in_given_non_alphabetical_order(self, tmp_path):
        from apx_agent._okf import _init_okf_bundle

        # pay_runs BEFORE employees — deliberately NOT sorted() order.
        root = _init_okf_bundle(tmp_path / "okf", ["pay_runs", "employees", "zeta"])
        assert (root / "datasets").is_dir()
        assert (root / "tables").is_dir()
        assert (root / "tables" / "index.md").read_text() == (
            "# Tables\n"
            "* [pay_runs](pay_runs.md)\n"
            "* [employees](employees.md)\n"
            "* [zeta](zeta.md)\n"
        )
        assert (root / "index.md").read_text() == (
            '---\nokf_version: "0.1"\n---\n\n'
            "# Subdirectories\n* [datasets](datasets/)\n* [tables](tables/)\n"
        )

    def test_no_tables_leaves_empty_tables_index(self, tmp_path):
        from apx_agent._okf import _init_okf_bundle

        root = _init_okf_bundle(tmp_path / "okf", [])
        assert (root / "datasets").is_dir()
        assert (root / "tables").is_dir()
        assert (root / "tables" / "index.md").read_text() == "# Tables\n"
        assert (root / "index.md").read_text() == (
            '---\nokf_version: "0.1"\n---\n\n'
            "# Subdirectories\n* [datasets](datasets/)\n* [tables](tables/)\n"
        )


class TestOKFGrounding:
    def _bundle(self, root, pay_runs_body):
        from apx_agent._okf import write_okf_bundle
        m = {"catalog": "c", "schema": "s", "tables": {
            "employees": ["employee_id(string)"],
            "pay_runs": ["gross_pay(decimal(6,2))", "employee_id(string)"],
        }}
        okf = root / "okf"
        write_okf_bundle(m, okf, timestamp="z")
        (okf / "tables" / "pay_runs.md").write_text(pay_runs_body)
        return okf

    def test_returns_none_when_no_enrichment(self, tmp_path):
        from apx_agent._okf import write_okf_bundle, okf_grounding
        m = {"catalog": "c", "schema": "s", "tables": {"t": ["a(int)"]}}
        okf = tmp_path / "okf"
        write_okf_bundle(m, okf, timestamp="z")
        assert okf_grounding(okf) is None

    def test_harvests_overview_joins_examples_and_col_descriptions(self, tmp_path):
        from apx_agent._okf import okf_grounding
        body = (
            "---\ntype: Unity Catalog Table\ntitle: pay_runs\n"
            "description: d\ntimestamp: z\n---\n\n"
            "# Overview\nOne row per employee per pay period.\n\n"
            "# Schema\n| Column | Type | Description |\n| --- | --- | --- |\n"
            "| `gross_pay` | decimal(6,2) | Gross before deductions. |\n"
            "| `employee_id` | string | FK -> [`employees`](/tables/employees.md) |\n\n"
            "# Joins\nJoin to employees on `employee_id`.\n\n"
            "# Examples\n```sql\nSELECT * FROM pay_runs LIMIT 10\n```\n"
        )
        okf = self._bundle(tmp_path, body)
        g = okf_grounding(okf)
        assert g is not None
        assert "employees" not in g
        pr = g["pay_runs"]
        assert pr["description"] == "One row per employee per pay period."
        assert pr["joins"] == "Join to employees on `employee_id`."
        assert pr["examples"].strip() == "SELECT * FROM pay_runs LIMIT 10"
        descmap = {c["name"]: c["description"] for c in pr["columns"]}
        assert descmap["gross_pay"] == "Gross before deductions."

    def test_malformed_returns_none_never_raises(self, tmp_path):
        from apx_agent._okf import okf_grounding
        okf = tmp_path / "okf" / "tables"
        okf.mkdir(parents=True)
        (okf.parent / "datasets").mkdir()
        (okf.parent / "datasets" / "s.md").write_text("---\n: bad: yaml\n---\n")
        assert okf_grounding(okf.parent) is None

    def test_examples_without_fence_yields_empty(self, tmp_path):
        from apx_agent._okf import okf_grounding
        body = (
            "---\ntype: Unity Catalog Table\ntitle: pay_runs\ndescription: d\ntimestamp: z\n---\n\n"
            "# Schema\n| Column | Type | Description |\n| --- | --- | --- |\n"
            "| `gross_pay` | decimal(6,2) | Gross. |\n\n"
            "# Examples\njust prose, no code fence\n"
        )
        okf = self._bundle(tmp_path, body)
        g = okf_grounding(okf)
        # the table is still enriched (col description present) but examples is ''
        assert g["pay_runs"]["examples"] == ""


class TestRefreshOKFSchema:
    def _enriched_bundle(self, root):
        from apx_agent._okf import write_okf_bundle
        m = {"catalog": "c", "schema": "s", "tables": {"pay_runs": ["gross_pay(decimal(6,2))", "old_col(int)"]}}
        write_okf_bundle(m, root, timestamp="z")
        (root / "tables" / "pay_runs.md").write_text(
            "---\ntype: Unity Catalog Table\ntitle: pay_runs\ndescription: d\ntimestamp: z\n---\n\n"
            "# Overview\nPay records.\n\n"
            "# Schema\n| Column | Type | Description |\n| --- | --- | --- |\n"
            "| `gross_pay` | decimal(6,2) | Gross before deductions. |\n"
            "| `old_col` | int | Going away. |\n\n"
            "# Joins\nJoin employees on `employee_id`.\n"
        )
        return root

    def test_refresh_updates_schema_preserves_bodies_and_col_desc(self, tmp_path):
        from apx_agent._okf import refresh_okf_schema, OKFDocument, okf_manifest
        okf = self._enriched_bundle(tmp_path / "okf")
        new = {"catalog": "c", "schema": "s", "tables": {
            "pay_runs": ["gross_pay(decimal(10,2))", "net_pay(decimal(10,2))"],
        }}
        refresh_okf_schema(okf, new, timestamp="z2")
        doc = OKFDocument.parse((okf / "tables" / "pay_runs.md").read_text())
        assert "# Overview" in doc.body and "Pay records." in doc.body
        assert "Join employees on `employee_id`." in doc.body
        assert "decimal(10,2)" in doc.body
        assert "old_col" not in doc.body
        assert "net_pay" in doc.body
        assert "Gross before deductions." in doc.body  # surviving col description carried over
        assert okf_manifest(okf)["tables"]["pay_runs"] == ["gross_pay(decimal(10,2))", "net_pay(decimal(10,2))"]

    def test_refresh_default_preserves_dropped_table(self, tmp_path):
        # Non-destructive default: a table no longer in the live schema is kept,
        # and stays listed in the indexes so it doesn't silently disappear.
        from apx_agent._okf import write_okf_bundle, refresh_okf_schema, okf_manifest
        m = {"catalog": "c", "schema": "s", "tables": {"a": ["x(int)"], "b": ["y(int)"]}}
        okf = tmp_path / "okf"
        write_okf_bundle(m, okf, timestamp="z")
        refresh_okf_schema(okf, {"catalog": "c", "schema": "s", "tables": {"a": ["x(int)"]}}, timestamp="z2")
        assert (okf / "tables" / "a.md").is_file()
        assert (okf / "tables" / "b.md").is_file()  # preserved
        # both still discoverable via the regenerated manifest + index
        assert set(okf_manifest(okf)["tables"]) == {"a", "b"}
        assert "[b](b.md)" in (okf / "tables" / "index.md").read_text()

    def test_refresh_preserves_local_only_hand_authored_table(self, tmp_path):
        # A table the user wrote by hand (never in any introspection) survives a
        # default refresh, body and all.
        from apx_agent._okf import write_okf_bundle, refresh_okf_schema, OKFDocument
        m = {"catalog": "c", "schema": "s", "tables": {"a": ["x(int)"]}}
        okf = tmp_path / "okf"
        write_okf_bundle(m, okf, timestamp="z")
        (okf / "tables" / "local_notes.md").write_text(
            "---\ntype: Unity Catalog Table\ntitle: local_notes\ndescription: hand\ntimestamp: z\n---\n\n"
            "# Overview\nHand-authored, never introspected.\n"
        )
        refresh_okf_schema(okf, m, timestamp="z2")
        assert (okf / "tables" / "local_notes.md").is_file()
        body = OKFDocument.parse((okf / "tables" / "local_notes.md").read_text()).body
        assert "Hand-authored, never introspected." in body

    def test_refresh_prune_removes_dropped_table(self, tmp_path):
        # Explicit opt-in: prune=True deletes the dropped-table concept.
        from apx_agent._okf import write_okf_bundle, refresh_okf_schema
        m = {"catalog": "c", "schema": "s", "tables": {"a": ["x(int)"], "b": ["y(int)"]}}
        okf = tmp_path / "okf"
        write_okf_bundle(m, okf, timestamp="z")
        refresh_okf_schema(
            okf, {"catalog": "c", "schema": "s", "tables": {"a": ["x(int)"]}},
            timestamp="z2", prune=True,
        )
        assert (okf / "tables" / "a.md").is_file()
        assert not (okf / "tables" / "b.md").exists()
        assert "[b](b.md)" not in (okf / "tables" / "index.md").read_text()


class TestApplyUCComments:
    def _bundle(self, root):
        from apx_agent._okf import write_okf_bundle
        m = {"catalog": "c", "schema": "s", "tables": {"pay_runs": ["gross_pay(decimal(6,2))", "net_pay(decimal(6,2))"]}}
        write_okf_bundle(m, root, timestamp="z")
        # pre-curate one column so we can prove non-destructiveness
        (root / "tables" / "pay_runs.md").write_text(
            "---\ntype: Unity Catalog Table\ntitle: pay_runs\ndescription: d\ntimestamp: z\n---\n\n"
            "# Schema\n| Column | Type | Description |\n| --- | --- | --- |\n"
            "| `gross_pay` | decimal(6,2) | Curated already. |\n"
            "| `net_pay` | decimal(6,2) |  |\n"
        )
        return root

    def test_fills_empty_cells_and_overview_non_destructive(self, tmp_path):
        from apx_agent._okf import apply_uc_comments, OKFDocument, okf_manifest
        okf = self._bundle(tmp_path / "okf")
        comments = {"pay_runs": {"_table": "Core payroll fact table.", "gross_pay": "UC gross.", "net_pay": "UC net."}}
        apply_uc_comments(okf, comments)
        doc = OKFDocument.parse((okf / "tables" / "pay_runs.md").read_text())
        assert "Curated already." in doc.body          # curated cell NOT overwritten
        assert "UC gross." not in doc.body              # ... so UC value did not replace it
        assert "UC net." in doc.body                    # empty cell filled from UC
        assert "Core payroll fact table." in doc.body   # # Overview added from table comment
        assert "# Overview" in doc.body
        # column names/types unchanged -> manifest stable
        assert okf_manifest(okf)["tables"]["pay_runs"] == ["gross_pay(decimal(6,2))", "net_pay(decimal(6,2))"]

    def test_overwrite_replaces_curated(self, tmp_path):
        from apx_agent._okf import apply_uc_comments, OKFDocument
        okf = self._bundle(tmp_path / "okf")
        apply_uc_comments(okf, {"pay_runs": {"gross_pay": "UC gross."}}, overwrite=True)
        doc = OKFDocument.parse((okf / "tables" / "pay_runs.md").read_text())
        assert "UC gross." in doc.body
        assert "Curated already." not in doc.body

    def test_no_comments_no_change(self, tmp_path):
        from apx_agent._okf import apply_uc_comments
        okf = self._bundle(tmp_path / "okf")
        before = (okf / "tables" / "pay_runs.md").read_text()
        apply_uc_comments(okf, {"pay_runs": {"_table": "", "gross_pay": "", "net_pay": ""}})
        assert (okf / "tables" / "pay_runs.md").read_text() == before  # all-empty UC comments -> no-op

    def test_unknown_table_ignored(self, tmp_path):
        from apx_agent._okf import apply_uc_comments
        okf = self._bundle(tmp_path / "okf")
        apply_uc_comments(okf, {"nonexistent": {"_table": "x"}})  # must not raise

    def test_table_comment_with_heading_line_does_not_corrupt_schema(self, tmp_path):
        from apx_agent._okf import apply_uc_comments, okf_manifest
        okf = self._bundle(tmp_path / "okf")
        # Pre-seed a real # Overview so overwrite=True replaces it in-place
        # (Overview before Schema), which is the layout where an unescaped
        # "# Schema" line in the replacement would clobber the real section.
        p = okf / "tables" / "pay_runs.md"
        p.write_text(
            "---\ntype: Unity Catalog Table\ntitle: pay_runs\ndescription: d\ntimestamp: z\n---\n\n"
            "# Overview\nold\n\n"
            "# Schema\n| Column | Type | Description |\n| --- | --- | --- |\n"
            "| `gross_pay` | decimal(6,2) | Curated already. |\n"
            "| `net_pay` | decimal(6,2) |  |\n"
        )
        # Table comment contains a "# Schema" heading line — without sanitization
        # this would be written raw into Overview, parsed as a real heading, and
        # truncate the real # Schema section on the next okf_manifest() read.
        apply_uc_comments(okf, {"pay_runs": {"_table": "Intro line.\n# Schema\nbogus"}}, overwrite=True)
        # The real schema (column names/types) must survive intact
        assert okf_manifest(okf)["tables"]["pay_runs"] == ["gross_pay(decimal(6,2))", "net_pay(decimal(6,2))"]

    def test_heading_escape_preserves_literal_overview_text(self, tmp_path):
        # A table comment whose FIRST line is a markdown heading must round-trip
        # into the Overview as LITERAL prose: the escape (\#) keeps the leading
        # "# " text present instead of having it parsed as a heading and lost.
        from apx_agent._okf import apply_uc_comments, OKFDocument, _extract_section, okf_manifest
        okf = self._bundle(tmp_path / "okf")
        apply_uc_comments(okf, {"pay_runs": {"_table": "# Quarterly payroll facts."}})
        doc = OKFDocument.parse((okf / "tables" / "pay_runs.md").read_text())
        overview = _extract_section(doc.body, "Overview")
        assert r"\# Quarterly payroll facts." in overview   # leading "#" preserved (escaped)
        assert "Quarterly payroll facts." in overview        # literal text round-trips into Overview
        # and the escape did not clobber the schema
        assert okf_manifest(okf)["tables"]["pay_runs"] == ["gross_pay(decimal(6,2))", "net_pay(decimal(6,2))"]

    def test_corrupt_table_skipped_and_logged(self, tmp_path, caplog):
        # One good + one corrupt table: the good one is still enriched, the
        # corrupt one is skipped (per-table except), and the skip is surfaced
        # via a logged warning naming the table.
        import logging
        from apx_agent._okf import apply_uc_comments
        okf = self._bundle(tmp_path / "okf")
        # Malformed YAML frontmatter -> OKFDocument.parse raises for this table.
        (okf / "tables" / "broken.md").write_text("---\nbad: [unclosed\n---\n\n# Schema\n")
        comments = {
            "pay_runs": {"_table": "", "net_pay": "UC net."},   # good -> enriched
            "broken": {"_table": "should be skipped"},           # corrupt -> skipped
        }
        with caplog.at_level(logging.WARNING):
            modified = apply_uc_comments(okf, comments)
        assert modified == 1                                      # only the good table enriched
        assert "UC net." in (okf / "tables" / "pay_runs.md").read_text()
        assert "skipped" in caplog.text and "broken" in caplog.text   # corrupt table named in a warning


class TestOKFCommentsForUC:
    def test_okf_comments_for_uc_reads_overview_and_columns(self, tmp_path):
        from apx_agent._okf import okf_comments_for_uc

        tdir = tmp_path / "tables"
        tdir.mkdir(parents=True)
        (tdir / "orders.md").write_text(
            "# Overview\nOne row per customer order.\n\n"
            "# Schema\n| Column | Type | Description |\n| --- | --- | --- |\n"
            "| `id` | bigint | Surrogate key. |\n"
            "| `total_usd` | double |  |\n"  # empty description — must be omitted
        )

        out = okf_comments_for_uc(tmp_path)

        assert out["orders"]["_table"] == "One row per customer order."
        assert out["orders"]["id"] == "Surrogate key."
        assert "total_usd" not in out["orders"]  # empty cell not emitted

    def test_okf_comments_for_uc_skips_malformed_table(self, tmp_path):
        from apx_agent._okf import okf_comments_for_uc

        tdir = tmp_path / "tables"
        tdir.mkdir(parents=True)
        (tdir / "good.md").write_text(
            "# Schema\n| Column | Type | Description |\n| --- | --- | --- |\n"
            "| `x` | int | the x. |\n"
        )
        (tdir / "broken.md").write_text("---\nbad: [unclosed\n---\n")

        out = okf_comments_for_uc(tmp_path)

        assert out["good"]["x"] == "the x."
        assert "broken" not in out  # skipped, not raised

    def test_okf_comments_for_uc_ignores_reserved_files(self, tmp_path):
        from apx_agent._okf import okf_comments_for_uc

        tdir = tmp_path / "tables"
        tdir.mkdir(parents=True)
        (tdir / "orders.md").write_text(
            "# Schema\n| Column | Type | Description |\n| --- | --- | --- |\n"
            "| `id` | bigint | Key. |\n"
        )
        (tdir / "index.md").write_text("# Overview\nThis is the index, not a table.\n")

        out = okf_comments_for_uc(tmp_path)

        assert "orders" in out
        assert "index" not in out


class TestDiffOkfUcComments:
    def test_diff_reports_changed_and_new_skips_equal(self):
        from apx_agent._okf import CommentDiff, diff_okf_uc_comments, format_comment_diff

        desired = {
            "orders": {
                "_table": "One row per order.",
                "id": "Surrogate key.",
                "total": "USD total.",
            },
            "customers": {"name": "Display name."},
        }
        live = {
            "orders": {
                "_table": "One row per order.",  # equal — omit
                "id": "old id",  # changed
                # total missing in live — new
            },
            # customers missing entirely — new
        }

        changes = diff_okf_uc_comments(desired, live)

        assert changes == [
            CommentDiff(table="customers", column="name", old="", new="Display name."),
            CommentDiff(table="orders", column="id", old="old id", new="Surrogate key."),
            CommentDiff(table="orders", column="total", old="", new="USD total."),
        ]
        text = format_comment_diff(changes)
        assert "3 comment change(s):" in text
        assert "orders.id:" in text
        assert "- old id" in text
        assert "+ Surrogate key." in text

    def test_diff_empty_when_in_sync(self):
        from apx_agent._okf import diff_okf_uc_comments, format_comment_diff

        desired = {"orders": {"_table": "Orders.", "id": "Key."}}
        live = {"orders": {"_table": "Orders.", "id": "Key.", "extra": "ignored"}}
        assert diff_okf_uc_comments(desired, live) == []
        assert format_comment_diff([]) == "No comment changes."

    def test_diff_never_emits_blanking_for_keys_absent_from_desired(self):
        from apx_agent._okf import diff_okf_uc_comments

        # Live has a comment OKF does not curate — must not appear as a clear.
        desired = {"orders": {"id": "Key."}}
        live = {"orders": {"_table": "Live overview.", "id": "Key.", "secret": "PII."}}
        assert diff_okf_uc_comments(desired, live) == []


class TestApplyTableEnrichment:
    def _bundle(self, okf):
        from apx_agent._okf import write_okf_bundle

        write_okf_bundle(
            {"catalog": "c", "schema": "s",
             "tables": {"pay_runs": ["gross_pay(decimal(6,2))"]}},
            okf,
            timestamp="z",
        )
        return okf

    def test_writes_joins_and_examples(self, tmp_path):
        from apx_agent._okf import (
            apply_table_enrichment, OKFDocument, _extract_section, okf_grounding,
        )

        okf = self._bundle(tmp_path / "okf")
        n = apply_table_enrichment(okf, {
            "pay_runs": {
                "overview": "Payroll facts per run.",
                "joins": "pay_runs.employee_id = employees.id",
                "examples": (
                    "### Who was paid?\n"
                    "```sql\nSELECT * FROM pay_runs LIMIT 5\n```"
                ),
            },
        })
        assert n == 1
        doc = OKFDocument.parse((okf / "tables" / "pay_runs.md").read_text())
        assert "Payroll facts" in _extract_section(doc.body, "Overview")
        assert "employee_id" in _extract_section(doc.body, "Joins")
        assert "SELECT * FROM pay_runs" in _extract_section(doc.body, "Examples")
        g = okf_grounding(okf)
        assert g is not None
        assert "employee_id" in g["pay_runs"]["joins"]

    def test_no_overwrite_keeps_existing_joins(self, tmp_path):
        from apx_agent._okf import apply_table_enrichment, OKFDocument, _extract_section

        okf = self._bundle(tmp_path / "okf")
        apply_table_enrichment(okf, {
            "pay_runs": {"joins": "first join key"},
        })
        apply_table_enrichment(okf, {
            "pay_runs": {"joins": "second join key"},
        }, overwrite=False)
        doc = OKFDocument.parse((okf / "tables" / "pay_runs.md").read_text())
        assert "first join key" in _extract_section(doc.body, "Joins")
        assert "second join key" not in _extract_section(doc.body, "Joins")

    def test_unknown_table_skipped(self, tmp_path):
        from apx_agent._okf import apply_table_enrichment

        okf = self._bundle(tmp_path / "okf")
        n = apply_table_enrichment(okf, {"nope": {"joins": "x"}})
        assert n == 0
