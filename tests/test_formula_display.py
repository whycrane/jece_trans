from core.formula_display import normalize_formula_payload, normalize_formula_text


def test_normalize_formula_text_turns_ocr_latex_into_readable_chemistry():
    value = (
        "占总量$2 \\div 3 \\%$，"
        "$\\mathsf { C O } _ { 2 }$，"
        "$\\complement 4 = +$。"
    )

    assert normalize_formula_text(value) == "占总量2÷3%，CO₂，C4=+。"


def test_normalize_formula_payload_keeps_json_shape():
    payload = {"blocks": [{"translation": "排放$\\mathtt { C O } _ { 2 }$"}]}

    assert normalize_formula_payload(payload) == {
        "blocks": [{"translation": "排放CO₂"}]
    }
