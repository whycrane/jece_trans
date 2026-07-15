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
