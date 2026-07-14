from core.text_protection import protect, restore
from core.translation_quality import validate_translation


def test_engineering_tokens_are_protected_and_restored():
    source = "Pump P-101 operates at 2.5 MPa according to API 610."
    protected = protect(source)
    assert "P-101" not in protected.text
    restored, missing = restore("泵 " + protected.text, protected.tokens)
    assert "P-101" in restored and "2.5 MPa" in restored and "API 610" in restored
    assert missing == []


def test_quality_detects_changed_numbers_and_required_terms():
    issues = validate_translation("Control Valve P-101 at 10 bar", "控制阀 P-102，压力为 11 bar", {"Control Valve": "调节阀"})
    assert "numbers_changed" in issues
    assert "tags_changed" in issues
    assert "term:Control Valve" in issues
