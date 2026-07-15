from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

import auth
import app as app_module
import config
import document_api
from app import app
from auth import current_user
from database import get_db
from models import AuditEvent, User


def _auth_settings(*, admins=("wangheyao",)):
    return SimpleNamespace(
        ldap_admin_users=admins,
        local_auth=False,
        ldap_url="",
        ldap_search_base="",
    )


def test_csv_environment_values_are_stripped_and_lowercased(monkeypatch):
    monkeypatch.setenv("LDAP_ADMIN_USERS", " WangHeYao, SECOND.ADMIN ,,")

    assert config._csv("LDAP_ADMIN_USERS") == ("wangheyao", "second.admin")


def test_ldap_username_is_normalized_and_bootstrap_admin_is_applied(db_session, monkeypatch):
    monkeypatch.setattr(auth, "settings", _auth_settings())

    user = auth._upsert_user(db_session, "  WangHeYao  ", "王鹤尧")

    assert user.username == "wangheyao"
    assert user.is_admin is True


def test_ordinary_employee_is_not_automatically_admin(db_session, monkeypatch):
    monkeypatch.setattr(auth, "settings", _auth_settings())

    user = auth._upsert_user(db_session, "  Employee.One  ", "普通员工")

    assert user.username == "employee.one"
    assert user.is_admin is False


def test_login_does_not_demote_database_granted_admin(db_session, monkeypatch):
    monkeypatch.setattr(auth, "settings", _auth_settings())
    existing = User(username="granted.user", display_name="Granted", is_admin=True)
    db_session.add(existing)
    db_session.flush()

    user = auth._upsert_user(db_session, " GRANTED.USER ", "Granted User")

    assert user.id == existing.id
    assert user.is_admin is True


def test_upsert_reconciles_legacy_mixed_case_user_without_splitting_identity(db_session, monkeypatch):
    monkeypatch.setattr(auth, "settings", _auth_settings())
    legacy = User(username="WangHeYao", display_name="Legacy User", is_admin=False)
    db_session.add(legacy)
    db_session.flush()
    legacy_id = legacy.id

    user = auth._upsert_user(db_session, "  wangheyao  ", "王鹤尧")

    assert user.id == legacy_id
    assert user.username == "wangheyao"
    assert user.is_admin is True
    assert len(db_session.scalars(select(User)).all()) == 1


def test_upsert_rejects_multiple_case_variant_users(db_session, monkeypatch):
    monkeypatch.setattr(auth, "settings", _auth_settings())
    first = User(username="wangheyao", display_name="First")
    second = User(username="WANGHEYAO", display_name="Second")
    db_session.add_all([first, second])
    db_session.flush()

    with pytest.raises(auth.UsernameCollisionError, match="多个大小写变体"):
        auth._upsert_user(db_session, "wangheyao", "王鹤尧")

    assert len(db_session.scalars(select(User)).all()) == 2
    assert {first.username, second.username} == {"wangheyao", "WANGHEYAO"}


def test_find_directory_user_reconciles_legacy_local_user_without_ldap(db_session, monkeypatch):
    monkeypatch.setattr(auth, "settings", _auth_settings())
    legacy = User(username="Employee.One", display_name="Legacy Employee")
    db_session.add(legacy)
    db_session.flush()
    legacy_id = legacy.id

    user = auth.find_directory_user(db_session, "  EMPLOYEE.ONE  ")

    assert user is not None
    assert user.id == legacy_id
    assert user.username == "employee.one"
    assert len(db_session.scalars(select(User)).all()) == 1


def test_find_directory_user_refuses_case_variant_collision(db_session, monkeypatch):
    monkeypatch.setattr(auth, "settings", _auth_settings())
    db_session.add_all([
        User(username="employee.one", display_name="First"),
        User(username="Employee.One", display_name="Second"),
    ])
    db_session.flush()

    with pytest.raises(auth.UsernameCollisionError, match="多个大小写变体"):
        auth.find_directory_user(db_session, "EMPLOYEE.ONE")


def _client_as(db_session, user):
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[current_user] = lambda: user
    return TestClient(app)


def test_bootstrap_admin_cannot_be_revoked(db_session, monkeypatch):
    monkeypatch.setattr(document_api, "settings", _auth_settings())
    admin = User(username="wangheyao", display_name="王鹤尧", is_admin=True)
    db_session.add(admin)
    db_session.flush()
    client = _client_as(db_session, admin)
    try:
        response = client.delete("/api/admin/users/WangHeYao/admin")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 409
    assert admin.is_admin is True


def test_admin_can_grant_an_ldap_user(db_session, monkeypatch):
    admin = User(username="wangheyao", display_name="王鹤尧", is_admin=True)
    target = User(username="employee.one", display_name="Employee One")
    db_session.add_all([admin, target])
    db_session.flush()
    monkeypatch.setattr(document_api, "find_directory_user", lambda db, username: target)
    client = _client_as(db_session, admin)
    try:
        response = client.post("/api/admin/users/Employee.One/admin")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert target.is_admin is True
    event = db_session.scalar(select(AuditEvent).where(AuditEvent.action == "admin_grant"))
    assert event.actor_id == admin.id
    assert event.target_user_id == target.id


def test_admin_can_revoke_a_database_granted_admin(db_session, monkeypatch):
    monkeypatch.setattr(document_api, "settings", _auth_settings())
    admin = User(username="wangheyao", display_name="王鹤尧", is_admin=True)
    target = User(username="employee.one", display_name="Employee One", is_admin=True)
    db_session.add_all([admin, target])
    db_session.flush()
    resolved = []
    monkeypatch.setattr(
        document_api,
        "find_directory_user",
        lambda db, username: resolved.append(username) or target,
    )
    client = _client_as(db_session, admin)
    try:
        response = client.delete("/api/admin/users/Employee.One/admin")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert resolved == ["employee.one"]
    assert target.is_admin is False
    event = db_session.scalar(select(AuditEvent).where(AuditEvent.action == "admin_revoke"))
    assert event.actor_id == admin.id
    assert event.target_user_id == target.id


def test_ordinary_user_cannot_grant_admin(db_session, monkeypatch):
    ordinary = User(username="employee.one", display_name="Employee One", is_admin=False)
    target = User(username="employee.two", display_name="Employee Two")
    db_session.add_all([ordinary, target])
    db_session.flush()
    monkeypatch.setattr(document_api, "find_directory_user", lambda db, username: target)
    client = _client_as(db_session, ordinary)
    try:
        response = client.post("/api/admin/users/employee.two/admin")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 403
    assert target.is_admin is False


def test_admin_user_search_marks_bootstrap_and_hides_sensitive_fields(db_session, monkeypatch):
    monkeypatch.setattr(document_api, "settings", _auth_settings())
    admin = User(username="wangheyao", display_name="王鹤尧", email="private@example.test", is_admin=True)
    target = User(username="employee.one", display_name="Employee One", email="employee@example.test")
    db_session.add_all([admin, target])
    db_session.flush()
    client = _client_as(db_session, admin)
    try:
        response = client.get("/api/admin/users?search=wangheyao")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    user = response.json()["users"][0]
    assert user == {"username": "wangheyao", "display_name": "王鹤尧", "is_admin": True,
                    "bootstrap_admin": True}
    assert "private@example.test" not in response.text


def test_ordinary_user_cannot_search_admin_users(db_session):
    ordinary = User(username="employee.one", display_name="Employee One", is_admin=False)
    db_session.add(ordinary)
    db_session.flush()
    client = _client_as(db_session, ordinary)
    try:
        response = client.get("/api/admin/users?search=employee")
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 403


def test_app_admin_api_uses_live_database_admin_permission(db_session):
    ordinary = User(username="employee.one", display_name="Employee One", is_admin=False)
    db_session.add(ordinary)
    db_session.flush()
    client = _client_as(db_session, ordinary)
    try:
        response = client.get("/api/admin/config")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 403


def test_authenticated_admin_can_open_admin_page(db_session, monkeypatch):
    admin = User(username="wangheyao", display_name="王鹤尧", is_admin=True)
    db_session.add(admin)
    db_session.flush()
    app.dependency_overrides[get_db] = lambda: db_session
    monkeypatch.setattr(document_api, "authenticate", lambda db, username, password: admin)
    client = TestClient(app)
    try:
        login = client.post(
            "/api/auth/login",
            data={"username": admin.username, "password": "valid-password"},
            follow_redirects=False,
        )
        response = client.get("/admin")
    finally:
        app.dependency_overrides.clear()

    assert login.status_code == 303
    assert response.status_code == 200
    assert "管理员配置" in response.text


def test_authenticated_non_admin_cannot_open_admin_page(db_session, monkeypatch):
    ordinary = User(username="employee.one", display_name="Employee One", is_admin=False)
    db_session.add(ordinary)
    db_session.flush()
    app.dependency_overrides[get_db] = lambda: db_session
    monkeypatch.setattr(document_api, "authenticate", lambda db, username, password: ordinary)
    client = TestClient(app)
    try:
        client.post(
            "/api/auth/login",
            data={"username": ordinary.username, "password": "valid-password"},
            follow_redirects=False,
        )
        response = client.get("/admin")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 403


def test_unauthenticated_admin_page_redirects_to_login():
    client = TestClient(app, follow_redirects=False)

    response = client.get("/admin", headers={"accept": "text/html"})

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_unauthenticated_html_page_redirects_to_login():
    client = TestClient(app, follow_redirects=False)

    page = client.get("/documents", headers={"accept": "text/html"})

    assert page.status_code == 303
    assert page.headers["location"] == "/login"


@pytest.mark.parametrize(
    ("accept", "expected_status"),
    [
        ("text/html;q=0", 401),
        ("text/html;q=0,text/*;q=0.9,application/json;q=0.7", 401),
        ("application/json,text/html;q=0.9", 401),
        ("application/json,text/html", 401),
        ("application/json;q=0.8,text/html;q=0.8", 401),
        ("text/html;q=0.8,*/*;q=0.9,application/json;q=0.9", 401),
        ("*/*", 401),
        ("text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8", 303),
        ("text/html;q=0.9,application/json;q=0.8", 303),
        ("text/html,application/json", 303),
        ("text/html;q=0.8,application/json;q=0.8", 303),
        ("text/html;q=0.8,text/*;q=0.9,application/json;q=0.7", 303),
        ("text/html;q=0.8,*/*;q=0.9,application/json;q=0.7", 303),
    ],
)
def test_page_redirect_requires_html_to_be_acceptable_and_preferred(accept, expected_status):
    response = TestClient(app, follow_redirects=False).get(
        "/documents", headers={"accept": accept}
    )

    assert response.status_code == expected_status
    if expected_status == 303:
        assert response.headers["location"] == "/login"
    else:
        assert "location" not in response.headers


@pytest.mark.parametrize("path", ["/api/documents", "/api/jobs/missing", "/api/admin/config"])
@pytest.mark.parametrize(
    "accept",
    [
        "text/html",
        "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,*/*;q=0.8",
    ],
)
def test_unauthenticated_api_never_redirects_for_browser_accept(path, accept):
    response = TestClient(app, follow_redirects=False).get(path, headers={"accept": accept})

    assert response.status_code == 401
    assert "location" not in response.headers
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["www-authenticate"] == "Session"
    assert response.json() == {"detail": "请先登录"}


def test_api_path_boundary_does_not_match_apiary():
    assert app_module._is_api_path("/api") is True
    assert app_module._is_api_path("/api/documents") is True
    assert app_module._is_api_path("/apiary") is False


def test_unauthenticated_post_page_is_not_redirected():
    response = TestClient(app, follow_redirects=False).post(
        "/documents", headers={"accept": "text/html"}
    )

    assert response.status_code == 405
    assert "location" not in response.headers


def test_unauthenticated_post_api_stays_unauthorized():
    response = TestClient(app, follow_redirects=False).post(
        "/api/tasks/missing/cancel", headers={"accept": "text/html"}
    )

    assert response.status_code == 401
    assert "location" not in response.headers


@pytest.mark.parametrize("path", ["/documents", "/api/documents"])
def test_head_requests_never_redirect(path):
    response = TestClient(app, follow_redirects=False).head(
        path, headers={"accept": "text/html"}
    )

    assert response.status_code == 405
    assert "location" not in response.headers


def test_static_asset_and_login_page_do_not_enter_login_redirect_loop():
    client = TestClient(app, follow_redirects=False)

    static = client.get("/static/app.css", headers={"accept": "text/css,*/*;q=0.1"})
    login = client.get("/login", headers={"accept": "text/html"})

    assert static.status_code == 200
    assert login.status_code == 200
    assert "location" not in login.headers


def test_unauthenticated_download_api_returns_json_401():
    response = TestClient(app, follow_redirects=False).get(
        "/api/download/missing/result", headers={"accept": "text/html"}
    )

    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["www-authenticate"] == "Session"
    assert response.json() == {"detail": "请先登录"}
    assert "location" not in response.headers


def test_ordinary_business_401_is_not_rewritten_as_login_redirect():
    isolated = FastAPI()
    isolated.add_exception_handler(
        auth.AuthenticationRequired, app_module.authentication_required_response
    )

    @isolated.get("/business-rule")
    async def business_rule():
        raise HTTPException(401, "业务条件不满足", headers={"X-Business-Rule": "preserved"})

    response = TestClient(isolated, follow_redirects=False).get(
        "/business-rule", headers={"accept": "text/html"}
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "业务条件不满足"}
    assert response.headers["x-business-rule"] == "preserved"
    assert "location" not in response.headers


def test_separate_admin_password_routes_are_removed():
    client = TestClient(app)

    assert client.post("/admin/login", data={"password": "anything"}).status_code == 404
    assert client.post("/admin/logout").status_code == 404
