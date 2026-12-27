from fastapi.testclient import TestClient


def test_user_registration_auto_provisions_wallets(client: TestClient):
    payload = {
        "email": "kofi.addo@example.com",
        "password": "Password123!",
        "full_name": "Kofi Addo"
    }
    response = client.post("/api/v1/auth/register", json=payload)
    assert response.status_code == 201
    data = response.json()
    assert data["email"] == "kofi.addo@example.com"
    assert data["full_name"] == "Kofi Addo"
    assert response.headers.get("Cache-Control") == "no-store"

    # Login
    login_res = client.post("/api/v1/auth/login", json={
        "email": "kofi.addo@example.com",
        "password": "Password123!"
    })
    assert login_res.status_code == 200
    token = login_res.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # Verify all 3 wallets (USD, GHS, GBP) were automatically provisioned
    wallets_res = client.get("/api/v1/wallets", headers=headers)
    assert wallets_res.status_code == 200
    wallets_data = wallets_res.json()
    currencies = {w["currency"] for w in wallets_data["wallets"]}
    assert currencies == {"USD", "GHS", "GBP"}


def test_duplicate_registration_rejected(client: TestClient):
    payload = {
        "email": "duplicate@example.com",
        "password": "Password123!",
        "full_name": "Duplicate User"
    }
    res1 = client.post("/api/v1/auth/register", json=payload)
    assert res1.status_code == 201

    res2 = client.post("/api/v1/auth/register", json=payload)
    assert res2.status_code == 400
    assert "already exists" in res2.json()["detail"]


def test_invalid_login_and_inactive_user_blocked(client: TestClient, db_session, test_user):
    res = client.post("/api/v1/auth/login", json={
        "email": "nonexistent@example.com",
        "password": "WrongPassword!"
    })
    assert res.status_code == 401

    # Deactivate user and confirm login is rejected with 403
    test_user.is_active = False
    db_session.commit()
    inactive_res = client.post("/api/v1/auth/login", json={
        "email": test_user.email,
        "password": "FintechPass123!"
    })
    assert inactive_res.status_code == 403


def test_oversized_bcrypt_password_rejected(client: TestClient):
    res = client.post("/api/v1/auth/register", json={
        "email": "longpass@example.com",
        "password": "A" * 80,
        "full_name": "Long Password"
    })
    assert res.status_code == 422


def test_dashboard_html_and_security_headers(client: TestClient):
    res = client.get("/")
    assert res.status_code == 200
    assert "<dialog id=\"deposit-modal\"" in res.text
    assert "<dialog id=\"auth-modal\"" in res.text
    assert res.headers.get("X-Content-Type-Options") == "nosniff"
    assert res.headers.get("X-Frame-Options") == "DENY"
    assert "X-XSS-Protection" not in res.headers
