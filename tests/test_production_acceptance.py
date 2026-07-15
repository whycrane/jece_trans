from core.production_acceptance import build_acceptance_corpus


def test_acceptance_corpus_is_repeatable_and_has_machine_truth(tmp_path):
    first = build_acceptance_corpus(tmp_path / "a", seed=20260715)
    second = build_acceptance_corpus(tmp_path / "b", seed=20260715)

    assert first.manifest["corpus_sha256"] == second.manifest["corpus_sha256"]
    assert set(first.manifest["cases"]) >= {
        "native_text", "multi_column", "table", "formula", "scan",
        "pid_labels", "flowchart", "low_contrast", "rotated", "large_drawing",
    }
    protected = first.manifest["truth"]["protected_tokens"]
    assert {"FV-101", "12.5", "MPa", "GB 150-2011"}.issubset(protected)


def test_corpus_contains_rotation_blur_contrast_noise_and_dpi_variants(tmp_path):
    corpus = build_acceptance_corpus(tmp_path, seed=1)

    variants = {item["transform"] for item in corpus.manifest["variants"]}
    assert variants == {"rotation", "blur", "low_contrast", "scan_noise", "dpi"}
    assert all((corpus.root / item["path"]).is_file() for item in corpus.manifest["variants"])


def test_truth_has_reading_order_tables_and_regions(tmp_path):
    corpus = build_acceptance_corpus(tmp_path, seed=7)
    truth = corpus.manifest["truth"]

    assert truth["source_blocks"]
    assert truth["reading_order"]
    assert truth["table_grids"]["table"] == [
        ["Tag", "Description", "Set point"],
        ["FV-101", "Flow control valve", "12.5 MPa"],
    ]
    assert {"pid_labels", "flowchart", "large_drawing"} <= set(truth["regions"])
    assert "semantic_translation_accuracy" not in corpus.manifest["thresholds"]
