"""The details block setup shows where pairing gets stuck."""

from custom_components.localthings.legacy_http_token import TokenExchangeLog
from custom_components.localthings.probing import CredentialHint
from custom_components.localthings.setup_details import SetupDetails


def test_nothing_learned_renders_nothing() -> None:
    assert SetupDetails(versions="localthings 1.0").render() == ""


def test_sct_bits_are_named() -> None:
    text = SetupDetails(hint=CredentialHint(sct=9)).render()
    assert "doxm sct: 9 (PSK, certificate)" in text
    assert "doxm owner: unowned or not reported" in text
    assert "doxm sct: not reported" in SetupDetails(hint=CredentialHint()).render()


def test_repeated_token_answers_collapse() -> None:
    log = TokenExchangeLog(statuses=["403", "403", "403", "TimeoutError", "200"])
    text = SetupDetails(token_log=log).render()
    assert "token requests answered: 403 x3, TimeoutError, 200" in text
    assert "appliance called back on 8889: no" in text


def test_a_failed_callback_handshake_is_called_out() -> None:
    log = TokenExchangeLog(statuses=["200"], called_back=True, callback_handshake_failed=True)
    assert "on 8889: yes, tls handshake failed" in SetupDetails(token_log=log).render()


def test_rendered_as_a_fenced_block_after_the_text() -> None:
    text = SetupDetails(versions="localthings 1.0", failure="handshake_timeout").render()
    assert text == "\n\n```\nlocalthings 1.0\nfailure: handshake_timeout\n```"
