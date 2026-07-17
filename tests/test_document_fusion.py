from core.document_fusion import extract_protected_tokens, fuse_primary_sources
from core.document_ir import BlockIR, DocumentIR, PageIR, PageProfile


def test_consensus_block_locks_without_extra_model_call():
    mineru = DocumentIR(
        "mineru",
        "1",
        "hash",
        1,
        [PageIR(0, 1000, 1000)],
        [BlockIR(
            "m1", "paragraph", 0, 0, [10, 10, 500, 80],
            source_content="FV-101 OPEN 12 m3/h",
        )],
    )

    fused = fuse_primary_sources(mineru, [{
        "pages": [0], "text": "FV-101 OPEN 12 m3/h", "raw_ref": "raw/u.json",
    }], [])

    assert fused.blocks[0].locked is True
    assert fused.blocks[0].confidence_level == "high"
    assert fused.blocks[0].final_source == "consensus"
    assert fused.conflicts == []


def test_engineering_token_difference_is_a_hard_conflict():
    mineru = DocumentIR(
        "mineru",
        "1",
        "hash",
        1,
        [PageIR(0, 1000, 1000)],
        [BlockIR(
            "m1", "paragraph", 0, 0, [10, 10, 500, 80],
            source_content="FV-101 12 m3/h",
        )],
    )

    fused = fuse_primary_sources(mineru, [{
        "pages": [0], "text": "FV-107 12 m3/h", "raw_ref": "raw/u.json",
    }], [])

    assert fused.blocks[0].locked is False
    assert fused.conflicts[0].kind == "protected_token"


def test_protected_token_extraction_is_ordered_and_exact():
    assert extract_protected_tokens("FV-101 / 12.5 MPa / GB 150-2011") == [
        "FV-101", "12.5", "MPa", "GB 150-2011",
    ]


def test_protected_token_extraction_allows_chinese_adjacency():
    assert extract_protected_tokens("泵P-101A在12.5 MPa时按GB 150-2011执行") == [
        "P-101A", "12.5", "MPa", "GB 150-2011",
    ]


def test_mineru_only_block_is_low_confidence_omission_conflict():
    mineru = DocumentIR(
        "mineru",
        "1",
        "hash",
        1,
        [PageIR(0, 1000, 1000)],
        [BlockIR("m1", "paragraph", 0, 0, [10, 10, 500, 80], source_content="Pump station")],
    )

    fused = fuse_primary_sources(mineru, [], [])

    assert fused.blocks[0].locked is False
    assert fused.blocks[0].confidence_level == "low"
    assert fused.conflicts[0].kind == "omission"


def test_unlimited_only_source_builds_page_evidence_for_adjudication():
    profiles = [PageProfile(0, "scan", 0, 1.0, ["low_text"])]

    fused = fuse_primary_sources(None, [{
        "pages": [0], "text": "P-101 Feed pump", "raw_ref": "raw/u.json",
    }], profiles)

    assert fused.blocks[0].source == "unlimited"
    assert fused.blocks[0].confidence_level == "low"
    assert fused.blocks[0].locked is False
    assert fused.conflicts[0].kind == "omission"


def test_native_text_is_independent_consensus_evidence():
    mineru = DocumentIR(
        "mineru",
        "1",
        "hash",
        1,
        [PageIR(0, 600, 800)],
        [BlockIR(
            "m1",
            "paragraph",
            0,
            0,
            [90, 100, 900, 180],
            source_content="Flow control valve FV-101",
            coordinate_space="normalized",
        )],
    )
    native = DocumentIR(
        "pymupdf-fallback",
        "1",
        "hash",
        1,
        [PageIR(0, 600, 800)],
        [BlockIR(
            "n1",
            "paragraph",
            0,
            0,
            [54, 80, 540, 144],
            source="native",
            source_content="Flow control valve FV-101",
            coordinate_space="native",
        )],
    )

    fused = fuse_primary_sources(mineru, [], [], native=native)

    assert [candidate.service for candidate in fused.blocks[0].candidates] == [
        "mineru", "pymupdf_native",
    ]
    assert fused.blocks[0].locked is True
    assert fused.blocks[0].final_source == "consensus"


def test_native_table_evidence_does_not_replace_mineru_structure():
    rows = [["Tag", "Description"], ["FV-101", "Flow valve"]]
    mineru = DocumentIR(
        "mineru",
        "1",
        "hash",
        1,
        [PageIR(0, 600, 800)],
        [BlockIR(
            "m1",
            "table",
            0,
            0,
            [90, 100, 900, 300],
            structured_content={
                "rows": rows,
                "html": "<table>trusted</table>",
            },
            coordinate_space="normalized",
        )],
    )
    native = DocumentIR(
        "pymupdf-fallback",
        "1",
        "hash",
        1,
        [PageIR(0, 600, 800)],
        [BlockIR(
            "n1",
            "table",
            0,
            0,
            [54, 80, 540, 240],
            source="native",
            structured_content={"rows": rows},
            coordinate_space="native",
        )],
    )

    fused = fuse_primary_sources(mineru, [], [], native=native)

    block = fused.blocks[0]
    assert block.structured_content == {
        "rows": rows,
        "html": "<table>trusted</table>",
    }
    assert block.bbox == [90.0, 100.0, 900.0, 300.0]
    assert block.coordinate_space == "normalized"


def test_duplicate_unlimited_chunk_is_not_appended_as_extra_block():
    mineru = DocumentIR(
        "mineru",
        "1",
        "hash",
        1,
        [PageIR(0, 1000, 1000)],
        [BlockIR(
            "m1",
            "paragraph",
            0,
            0,
            [10, 10, 500, 80],
            source_content="Feed enters pump P-101A",
        )],
    )

    fused = fuse_primary_sources(mineru, [{
        "pages": [0],
        "text": "Feed enters pump P-101A\nFeed enters pump P-101A",
        "raw_ref": "raw/u.json",
    }], [])

    assert not any("unlimited-extra" in block.id for block in fused.blocks)


def test_novel_unlimited_chunk_is_still_appended():
    mineru = DocumentIR(
        "mineru",
        "1",
        "hash",
        1,
        [PageIR(0, 1000, 1000)],
        [BlockIR(
            "m1",
            "paragraph",
            0,
            0,
            [10, 10, 500, 80],
            source_content="Feed enters pump P-101A",
        )],
    )

    fused = fuse_primary_sources(mineru, [{
        "pages": [0],
        "text": "Feed enters pump P-101A\nEmergency shutdown valve XV-900",
        "raw_ref": "raw/u.json",
    }], [])

    assert any(
        block.source_content == "Emergency shutdown valve XV-900"
        for block in fused.blocks
    )
