from decimal import Decimal
from fastapi.testclient import TestClient
from app.models.user import User
from app.services.auth_service import AuthService
from app.services.ledger_service import LedgerService


def test_live_rates_ticker_endpoint(client: TestClient):
    res = client.get("/api/v1/transfers/rates")
    assert res.status_code == 200
    rates = res.json()["rates"]
    assert "USD:GHS" in rates
    assert "USD:GBP" in rates
    assert "GBP:GHS" in rates


def test_deposit_and_view_wallets(client: TestClient, auth_headers: dict):
    dep_res = client.post("/api/v1/wallets/deposit", json={
        "currency": "USD",
        "amount": "250.00",
        "description": "API Test Deposit"
    }, headers=auth_headers)
    assert dep_res.status_code == 201

    overview_res = client.get("/api/v1/wallets", headers=auth_headers)
    assert overview_res.status_code == 200
    wallets = overview_res.json()["wallets"]
    usd_w = next(w for w in wallets if w["currency"] == "USD")
    assert Decimal(str(usd_w["balance"])) == Decimal("250.00")


def test_currency_conversion_flow(client: TestClient, auth_headers: dict):
    client.post("/api/v1/wallets/deposit", json={
        "currency": "USD",
        "amount": "500.00"
    }, headers=auth_headers)

    quote_res = client.post("/api/v1/transfers/quote", json={
        "source_currency": "USD",
        "target_currency": "GHS",
        "amount": "100.00"
    }, headers=auth_headers)
    assert quote_res.status_code == 200
    quote = quote_res.json()
    assert Decimal(str(quote["source_amount"])) == Decimal("100.00")
    quote_id = quote["quote_id"]

    conv_res = client.post("/api/v1/transfers/convert", json={
        "source_currency": "USD",
        "target_currency": "GHS",
        "amount": "100.00",
        "quote_id": quote_id
    }, headers=auth_headers)
    assert conv_res.status_code == 200
    conv_data = conv_res.json()
    assert conv_data["source_currency"] == "USD"
    assert conv_data["target_currency"] == "GHS"
    assert conv_data["status"] == "POSTED"

    ghs_res = client.get("/api/v1/wallets/GHS", headers=auth_headers)
    assert ghs_res.status_code == 200
    assert Decimal(str(ghs_res.json()["balance"])) > Decimal("0.00")


def test_p2p_transfer_and_journal_privacy_protection(
    client: TestClient,
    auth_headers: dict,
    auth_headers_user2: dict,
    test_user2,
    db_session
):
    client.post("/api/v1/wallets/deposit", json={
        "currency": "GBP",
        "amount": "300.00"
    }, headers=auth_headers)

    p2p_res = client.post("/api/v1/transfers/p2p", json={
        "recipient_email": test_user2.email,
        "source_currency": "GBP",
        "target_currency": "GHS",
        "amount": "50.00",
        "description": "Ghana remittance gift"
    }, headers=auth_headers)
    assert p2p_res.status_code == 200
    p2p_data = p2p_res.json()
    ref_id = p2p_data["reference_id"]

    # Recipient can inspect the journal entry, WITHOUT seeing sender's remaining GBP balance
    journal_res_recipient = client.get(f"/api/v1/ledger/journal/{ref_id}", headers=auth_headers_user2)
    assert journal_res_recipient.status_code == 200
    postings = journal_res_recipient.json()["postings"]
    gbp_sender_leg = next(p for p in postings if p["currency"] == "GBP" and p["direction"] == "CREDIT")
    assert gbp_sender_leg["balance_after"] is None
    assert gbp_sender_leg["wallet_id"] is None

    # Unrelated 3rd user cannot view the journal entry at all (403 Forbidden)
    outsider = User(
        email="outsider@example.com",
        full_name="Outsider User",
        hashed_password=AuthService.get_password_hash("Outsider123!"),
        is_active=True
    )
    db_session.add(outsider)
    db_session.commit()
    db_session.refresh(outsider)
    LedgerService.initialize_user_wallets(db_session, outsider)
    outsider_token = AuthService.create_access_token(data={"sub": outsider.email, "user_id": outsider.id})

    outsider_res = client.get(
        f"/api/v1/ledger/journal/{ref_id}",
        headers={"Authorization": f"Bearer {outsider_token}"}
    )
    assert outsider_res.status_code == 403


def test_system_audit_endpoint(client: TestClient, auth_headers: dict):
    audit_res = client.get("/api/v1/ledger/audit", headers=auth_headers)
    assert audit_res.status_code == 200
    audit_data = audit_res.json()
    assert audit_data["is_balanced"] is True
    assert audit_data["unbalanced_entries_count"] == 0
    assert audit_data["wallet_discrepancies_count"] == 0
