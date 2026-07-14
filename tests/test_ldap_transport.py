from types import SimpleNamespace

import auth


class FakeConnection:
    def __init__(self, *, closed=False, start_tls_result=True, open_error=None):
        self.closed = closed
        self.start_tls_result = start_tls_result
        self.open_error = open_error
        self.start_tls_called = False

    def open(self):
        if self.open_error:
            raise self.open_error
        return None  # ldap3 returns None after a successful synchronous open.

    def start_tls(self):
        self.start_tls_called = True
        return self.start_tls_result


def test_open_ldap_accepts_ldap3_none_return_and_negotiates_starttls(monkeypatch):
    monkeypatch.setattr(auth, "settings", SimpleNamespace(
        ldap_start_tls=True, ldap_url="ldap://10.180.41.1:389"
    ))
    connection = FakeConnection()
    assert auth._open_ldap_connection(connection) is True
    assert connection.start_tls_called is True


def test_open_ldap_does_not_starttls_twice_for_ldaps(monkeypatch):
    monkeypatch.setattr(auth, "settings", SimpleNamespace(
        ldap_start_tls=True, ldap_url="ldaps://ldap.internal:636"
    ))
    connection = FakeConnection()
    assert auth._open_ldap_connection(connection) is True
    assert connection.start_tls_called is False


def test_open_ldap_converts_transport_failure_to_auth_failure(monkeypatch):
    monkeypatch.setattr(auth, "settings", SimpleNamespace(
        ldap_start_tls=True, ldap_url="ldap://ldap.internal:389"
    ))
    assert auth._open_ldap_connection(FakeConnection(open_error=OSError("down"))) is False
