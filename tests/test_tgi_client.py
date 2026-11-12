import logging

from app.clients.tgi_client import TGIClient


def test_tgi_client_does_not_log_backend_payload_or_url_secret(
    monkeypatch,
    caplog,
):
    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "unexpected": "SENSITIVE_BACKEND_PAYLOAD",
            }

    monkeypatch.setattr(
        "app.clients.tgi_client.requests.post",
        lambda url, json, timeout: FakeResponse(),
    )

    client = TGIClient(
        "https://user:URL_SECRET@enterprise-tgi:8000",
    )

    with caplog.at_level(logging.INFO, logger="app.clients.tgi_client"):
        try:
            client.generate("SENSITIVE_USER_PROMPT")
        except ValueError as exc:
            assert "generated_text" in str(exc)
        else:
            raise AssertionError(
                "Expected ValueError for invalid TGI response"
            )

    assert "Unexpected TGI response structure" in caplog.text
    assert "SENSITIVE_BACKEND_PAYLOAD" not in caplog.text
    assert "URL_SECRET" not in caplog.text
    assert "SENSITIVE_USER_PROMPT" not in caplog.text
