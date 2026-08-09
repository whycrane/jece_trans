from __future__ import annotations

import pytest

from core.service_urls import normalize_service_url


def test_service_url_normalizes_trailing_slash_and_preserves_path():
    assert normalize_service_url("https://gateway.internal/v1/", "翻译服务地址") == (
        "https://gateway.internal/v1"
    )
    assert normalize_service_url("http://mineru.internal:7100/", "MinerU 服务地址") == (
        "http://mineru.internal:7100"
    )


@pytest.mark.parametrize(
    "value",
    [
        None, 1, "", "ftp://gateway.internal", "http:///v1", "http://gateway:0",
        "http://user:secret@gateway.internal/v1", "http://gateway.internal/v1?key=x",
        "http://gateway.internal/v1#part", " http://gateway.internal/v1",
        "http://gateway.internal/v1\n", "http://[invalid/v1",
    ],
)
def test_service_url_rejects_malformed_or_sensitive_values_without_echoing(value):
    with pytest.raises(ValueError) as error:
        normalize_service_url(value, "服务地址")

    assert "secret" not in str(error.value)
    assert "gateway.internal" not in str(error.value)
