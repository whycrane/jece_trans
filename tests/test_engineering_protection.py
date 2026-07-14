import time

import pytest

from core.engineering_protection import (
    ProtectedText,
    protect_engineering_text,
    restore_engineering_text,
    validate_placeholders,
)


def test_protects_real_engineering_sentence_and_roundtrips():
    source = "FI-120 max flow is 14 t/h at 2.5 MPaG per ASME B16.5."

    protected = protect_engineering_text(source)

    assert protected.original == source
    assert protected.text == (
        "{{P0001}} max flow is {{P0002}} at {{P0003}} per {{P0004}}."
    )
    assert protected.tokens == (
        ("{{P0001}}", "FI-120"),
        ("{{P0002}}", "14 t/h"),
        ("{{P0003}}", "2.5 MPaG"),
        ("{{P0004}}", "ASME B16.5"),
    )
    assert validate_placeholders(protected, protected.text)
    assert restore_engineering_text(protected.text, protected.tokens) == source


@pytest.mark.parametrize("tag", ["P-416A/B", "HV-931A/B", "FI/FE-332"])
def test_protects_equipment_and_instrument_tag_slash_variants(tag):
    protected = protect_engineering_text(f"Check {tag} before startup")

    assert protected.tokens == (("{{P0001}}", tag),)


def test_protects_chemical_material_standard_and_document_identifiers():
    source = "Use H2SO4 with SS316L pipe to ASTM A312 and see JCEC-PI-2024-017."

    protected = protect_engineering_text(source)

    assert [value for _, value in protected.tokens] == [
        "H2SO4",
        "SS316L",
        "ASTM A312",
        "JCEC-PI-2024-017",
    ]
    assert restore_engineering_text(protected.text, protected.tokens) == source


def test_uppercase_descriptions_are_not_blanket_protected():
    source = "VORTEX FLOW METER DATA SHEET — FAIL CLOSED"

    protected = protect_engineering_text(source)

    assert protected.text == source
    assert protected.tokens == ()


def test_only_explicit_uppercase_codes_are_protected():
    protected = protect_engineering_text("FAIL CLOSED means FC; DCS status is NO")

    assert protected.text == "FAIL CLOSED means {{P0001}}; {{P0002}} status is {{P0003}}"
    assert [value for _, value in protected.tokens] == ["FC", "DCS", "NO"]


def test_codes_must_be_standalone_tokens_not_substrings():
    source = "preDCSpost and xFI-120tail"

    protected = protect_engineering_text(source)

    assert protected.text == source
    assert protected.tokens == ()


def test_roundtrip_preserves_whitespace_and_punctuation_exactly():
    source = "  FI-120\t= 14 t/h,\nASME B16.5  (2024-05-01).  "
    protected = protect_engineering_text(source)

    restored = restore_engineering_text(protected.text, protected.tokens)

    assert restored == source


@pytest.mark.parametrize(
    "translated",
    [
        "{{P0001}} only",
        "{{P0002}} then {{P0001}}",
        "{{P0001}} {{P0001}} {{P0002}}",
        "{{P0001}} {{P9999}} {{P0002}}",
    ],
    ids=["missing", "reordered", "duplicate", "unknown"],
)
def test_invalid_placeholder_sequences_fail_validation_and_restore(translated):
    protected = protect_engineering_text("FI-120 at 14 t/h")

    assert not validate_placeholders(protected, translated)
    with pytest.raises(ValueError, match="placeholder"):
        restore_engineering_text(translated, protected.tokens)


def test_literal_placeholder_shaped_source_cannot_collide():
    source = "Literal {{P0001}} beside FI-120"

    protected = protect_engineering_text(source)

    assert protected.text == "Literal {{P0001}} beside {{P0002}}"
    assert protected.tokens == (
        ("{{P0001}}", "{{P0001}}"),
        ("{{P0002}}", "FI-120"),
    )
    assert restore_engineering_text(protected.text, protected.tokens) == source


def test_literal_future_placeholder_is_restored_without_recursive_replacement():
    source = "Literal {{P0002}} beside FI-120"

    protected = protect_engineering_text(source)

    assert protected.tokens == (
        ("{{P0001}}", "{{P0002}}"),
        ("{{P0002}}", "FI-120"),
    )
    assert restore_engineering_text(protected.text, protected.tokens) == source


def test_urls_units_dates_ranges_and_status_codes_are_token_shaped():
    source = "See https://intranet.local/spec?id=12, use kgf/cm2G at 10–20 degC (TSO)."

    protected = protect_engineering_text(source)

    assert [value for _, value in protected.tokens] == [
        "https://intranet.local/spec?id=12",
        "kgf/cm2G",
        "10–20 degC",
        "TSO",
    ]
    assert restore_engineering_text(protected.text, protected.tokens) == source


@pytest.mark.parametrize(
    "label",
    [
        "P&ID No. JCEC-PI-2024-017",
        "p&id no. JCEC-PI-2024-017",
        "P&ID NO. JCEC-PI-2024-017",
        "Drawing No. JCEC-PI-2024-017",
        "document no. JCEC-PI-2024-017",
    ],
)
def test_protects_whole_case_insensitive_document_number_labels(label):
    protected = protect_engineering_text(f"Refer to {label} for details")

    assert protected.tokens == (("{{P0001}}", label),)
    assert protected.text == "Refer to {{P0001}} for details"


def test_document_label_does_not_swallow_descriptive_text():
    source = "Review the P&ID drawing before startup"

    protected = protect_engineering_text(source)

    assert protected.tokens == (("{{P0001}}", "P&ID"),)
    assert protected.text == "Review the {{P0001}} drawing before startup"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("Density 850 kg/m3", "850 kg/m3"),
        ("Pressure 100 psi", "100 psi"),
        ("Pressure 100 psig", "100 psig"),
        ("Flow 12 Nm3/h", "12 Nm3/h"),
        ("Viscosity 5 mPa.s", "5 mPa.s"),
        ("Viscosity 5 cP", "5 cP"),
        ("Concentration 98 %", "98 %"),
    ],
)
def test_protects_common_compound_process_value_units_as_one_token(source, expected):
    protected = protect_engineering_text(source)

    assert protected.tokens == (("{{P0001}}", expected),)


def test_url_keeps_balanced_closing_parenthesis_but_not_sentence_punctuation():
    source = "URL https://host/path_(rev1), then https://host/plain)."

    protected = protect_engineering_text(source)

    assert [value for _, value in protected.tokens] == [
        "https://host/path_(rev1)",
        "https://host/plain",
    ]
    assert protected.text == "URL {{P0001}}, then {{P0002}})."


def test_longer_high_priority_matches_win_over_embedded_numbers_and_units():
    source = "ASME B16.5 / P-416A/B / 2.5 MPaG / 2024-05-01"

    protected = protect_engineering_text(source)

    assert [value for _, value in protected.tokens] == [
        "ASME B16.5",
        "P-416A/B",
        "2.5 MPaG",
        "2024-05-01",
    ]


def test_standard_does_not_consume_adjacent_uppercase_description():
    source = "ASME B16.5 FLANGE DIMENSIONS"

    protected = protect_engineering_text(source)

    assert protected.tokens == (("{{P0001}}", "ASME B16.5"),)
    assert protected.text == "{{P0001}} FLANGE DIMENSIONS"


@pytest.mark.parametrize(
    "standard",
    [
        "ASTM A106 Gr. B",
        "ASTM A312/A312M-21",
        "API 5L X52",
        "IEC 61511:2016",
        "ASME B16.5-2020",
    ],
)
def test_protects_valid_standard_grade_and_revision_designations(standard):
    protected = protect_engineering_text(f"Use {standard} FLANGE")

    assert protected.tokens == (("{{P0001}}", standard),)
    assert protected.text == "Use {{P0001}} FLANGE"


@pytest.mark.parametrize("standard", ["ASTM A106 Gr.B", "ASTM A106 Gr. B"])
def test_astm_grade_spacing_variants_do_not_consume_following_description(standard):
    protected = protect_engineering_text(f"{standard} FLANGE DIMENSIONS")

    assert protected.tokens == (("{{P0001}}", standard),)
    assert protected.text == "{{P0001}} FLANGE DIMENSIONS"


@pytest.mark.parametrize("tag", ["P-416A/B/C", "FI/FE-332A/B/C"])
def test_protects_multi_train_tags_with_repeated_suffixes(tag):
    protected = protect_engineering_text(f"Check {tag} now")

    assert protected.tokens == (("{{P0001}}", tag),)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("Rate 20 m3/d", "20 m3/d"),
        ("Rate 20 m3/s", "20 m3/s"),
        ("Rate 20 Nm3/d", "20 Nm3/d"),
        ("Rate 20 L/h", "20 L/h"),
        ("Rate 20 l/min", "20 l/min"),
        ("Content 10 ppm", "10 ppm"),
        ("Content 10 PPM", "10 PPM"),
        ("Content 10 ppb", "10 ppb"),
    ],
)
def test_protects_additional_process_value_units_atomically(source, expected):
    protected = protect_engineering_text(source)

    assert protected.tokens == (("{{P0001}}", expected),)


def test_unit_names_do_not_match_inside_words():
    source = "The campaign and clipping remain translatable"

    protected = protect_engineering_text(source)

    assert protected.tokens == ()


def test_selects_thousands_of_non_overlapping_numeric_spans_efficiently():
    source = " ".join(str(value) for value in range(10_000))

    started = time.monotonic()
    protected = protect_engineering_text(source)
    elapsed = time.monotonic() - started

    assert len(protected.tokens) == 10_000
    assert elapsed < 3.0


def test_frozen_value_object():
    protected = protect_engineering_text("FI-120")

    assert isinstance(protected, ProtectedText)
    with pytest.raises(Exception):
        protected.text = "changed"
