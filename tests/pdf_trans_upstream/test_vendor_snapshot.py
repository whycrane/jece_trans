import hashlib
import json
from pathlib import Path

import pdf_trans


EXPECTED_COMMIT = "0257013a096d2a1157160f6bb038d9207784a874"


def _vendored_paths(package: Path) -> list[str]:
    ignored = {"UPSTREAM.md", "UPSTREAM_MANIFEST.json"}
    return sorted(
        path.relative_to(package).as_posix()
        for path in package.rglob("*")
        if path.is_file()
        and path.relative_to(package).as_posix() not in ignored
        and "__pycache__" not in path.parts
        and path.suffix != ".pyc"
    )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_vendor_snapshot_metadata_and_formula_assets() -> None:
    package = Path(pdf_trans.__file__).resolve().parent

    assert pdf_trans.__version__ == "0.1.0"

    upstream = (package / "UPSTREAM.md").read_text(encoding="utf-8")
    assert EXPECTED_COMMIT in upstream
    assert "https://gitee.com/wenju288/pdf_trans" in upstream

    assert (package / "katex_validator.js").is_file()
    assert (package / "web/static/vendor/katex/katex.min.js").is_file()


def test_vendor_snapshot_manifest_matches_upstream() -> None:
    package = Path(pdf_trans.__file__).resolve().parent
    manifest = json.loads(
        (package / "UPSTREAM_MANIFEST.json").read_text(encoding="utf-8")
    )

    assert manifest["commit"] == EXPECTED_COMMIT
    assert _vendored_paths(package) == manifest["paths"]

    locally_patchable = set(manifest["locally_patchable"])
    assert locally_patchable <= set(manifest["paths"])
    assert set(manifest["upstream_sha256"]) == set(manifest["paths"])

    for relative_path in manifest["paths"]:
        path = package / relative_path
        assert path.is_file()
        if relative_path not in locally_patchable:
            assert _sha256(path) == manifest["upstream_sha256"][relative_path]
