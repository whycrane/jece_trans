from production import production_errors


def valid_env():
    return {
        "PRODUCTION_MODE": "true", "ADMIN_PASSWORD": "a-secure-admin-password",
        "SESSION_SECRET": "s" * 48, "POSTGRES_PASSWORD": "p" * 24,
        "LOCAL_AUTH": "false", "USE_INLINE_TASKS": "false",
        "LDAP_URL": "ldaps://ldap.internal:636", "LDAP_START_TLS": "false",
        "LDAP_VALIDATE_CERT": "true", "LDAP_BIND_DN": "CN=svc,DC=internal",
        "LDAP_BIND_PASSWORD": "rotated-secret", "LDAP_SEARCH_BASE": "OU=users,DC=internal",
        "DATABASE_URL": "postgresql+psycopg://app:pass@postgres/app",
        "REDIS_URL": "redis://redis:6379/0",
    }


def test_valid_production_environment():
    assert production_errors(valid_env()) == []


def test_allows_plain_ldap_on_trusted_internal_network():
    env = valid_env()
    env.update(LDAP_URL="ldap://10.180.41.1:389", LDAP_START_TLS="false")
    assert production_errors(env) == []


def test_rejects_defaults_and_insecure_ldap():
    env = valid_env()
    env.update(ADMIN_PASSWORD="admin", SESSION_SECRET="change-me-please",
               LDAP_URL="http://ldap.internal:389", LDAP_START_TLS="false",
               LDAP_VALIDATE_CERT="false",
               LOCAL_AUTH="true", USE_INLINE_TASKS="true")
    errors = "\n".join(production_errors(env))
    assert "ADMIN_PASSWORD" in errors
    assert "SESSION_SECRET" in errors
    assert "LDAP_URL" in errors
    assert "LDAP_VALIDATE_CERT" in errors
    assert "LOCAL_AUTH=false" in errors
    assert "USE_INLINE_TASKS=false" in errors


def test_non_production_mode_is_not_blocked():
    assert production_errors({"PRODUCTION_MODE": "false"}) == []
