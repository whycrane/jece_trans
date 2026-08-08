from pathlib import Path

import pdf_trans


EXPECTED_COMMIT = "0257013a096d2a1157160f6bb038d9207784a874"


def test_vendor_snapshot_metadata_and_formula_assets() -> None:
    package = Path(pdf_trans.__file__).resolve().parent

    assert pdf_trans.__version__ == "0.1.0"

    upstream = (package / "UPSTREAM.md").read_text(encoding="utf-8")
    assert EXPECTED_COMMIT in upstream
    assert "https://gitee.com/wenju288/pdf_trans" in upstream

    assert (package / "katex_validator.js").is_file()
    assert (package / "web/static/vendor/katex/katex.min.js").is_file()
