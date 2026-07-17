from core.text_protection import placeholder_sequence, protect, restore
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


def test_chinese_adjacent_engineering_tags_are_protected_and_validated():
    protected = protect("泵P-101A在12.5 MPa时按GB 150-2011执行")

    assert protected.text == "泵⟦KEEP_0000⟧在⟦KEEP_0001⟧时按⟦KEEP_0002⟧执行"
    assert "tags_changed" not in validate_translation(
        "Feed enters pump P-101A.", "进料进入泵P-101A。"
    )
    assert "tags_changed" in validate_translation(
        "Feed enters pump P-101A.", "进料进入泵P-101B。"
    )


def test_placeholder_sequence_preserves_order_and_duplicates():
    assert placeholder_sequence(
        "中 ⟦KEEP_0001⟧ 后 ⟦KEEP_0000⟧ 再 ⟦KEEP_0001⟧"
    ) == ("⟦KEEP_0001⟧", "⟦KEEP_0000⟧", "⟦KEEP_0001⟧")
