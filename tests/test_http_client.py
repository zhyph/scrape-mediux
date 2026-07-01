"""Regression tests ensuring disabling SSL verification is visibly logged."""

import modules.http_client as http_client_module


def test_configure_global_session_warns_when_ssl_disabled(caplog):
    """Disabling TLS verification is a security-relevant change and must be
    visible at the default (INFO+) log level, not buried at debug."""
    try:
        with caplog.at_level("WARNING"):
            http_client_module.configure_global_session(disable_ssl_verification=True)

        assert any(
            record.levelname == "WARNING" and "SSL" in record.getMessage()
            for record in caplog.records
        )
    finally:
        http_client_module.configure_global_session(disable_ssl_verification=False)
