import os
from datetime import date, timedelta
from decimal import Decimal
from sqlalchemy.orm import Session
from fastapi.testclient import TestClient

from app.models.user import User
from app.models.wallet import Wallet
from app.services.ledger_service import LedgerService
from app.services.pdf_service import PDFStatementService


def test_pdf_statement_generation_and_xml_escaping(db_session: Session, test_user: User, tmp_path):
    # Include XML-sensitive characters (&, <, >) in user name and transaction description
    test_user.full_name = "Kwame & Sons <Holdings>"
    db_session.commit()

    ghs_wallet = db_session.query(Wallet).filter(
        Wallet.user_id == test_user.id,
        Wallet.currency == "GHS"
    ).first()

    LedgerService.deposit_funds(
        db=db_session,
        user_id=test_user.id,
        currency="GHS",
        amount=Decimal("1250.00"),
        description="R&D <Alpha> Grant & Settlement"
    )

    start_date = date.today() - timedelta(days=30)
    end_date = date.today()

    filepath, filename, file_size = PDFStatementService.generate_statement_pdf(
        db=db_session,
        wallet_id=ghs_wallet.id,
        start_date=start_date,
        end_date=end_date,
        output_dir=str(tmp_path)
    )

    assert os.path.exists(filepath)
    assert filename.endswith(".pdf")
    assert file_size > 1000

    with open(filepath, "rb") as f:
        header = f.read(5)
        assert header == b"%PDF-"


def test_statement_api_endpoint_and_idor_protection(
    client: TestClient,
    auth_headers: dict,
    auth_headers_user2: dict,
    test_user: User,
    db_session: Session
):
    usd_wallet = db_session.query(Wallet).filter(
        Wallet.user_id == test_user.id,
        Wallet.currency == "USD"
    ).first()
    db_session.commit()

    start_date = (date.today() - timedelta(days=15)).isoformat()
    end_date = date.today().isoformat()

    gen_res = client.post("/api/v1/statements/generate", json={
        "wallet_id": usd_wallet.id,
        "start_date": start_date,
        "end_date": end_date
    }, headers=auth_headers)
    assert gen_res.status_code == 200
    task_id = gen_res.json()["task_id"]

    # Owner can check status and download generated PDF
    status_res = client.get(f"/api/v1/statements/{task_id}/status", headers=auth_headers)
    assert status_res.status_code == 200
    status_data = status_res.json()
    assert status_data["status"] == "SUCCESS"
    filename = status_data["filename"]

    dl_owner = client.get(f"/api/v1/statements/download/{filename}", headers=auth_headers)
    assert dl_owner.status_code == 200
    assert dl_owner.content[:5] == b"%PDF-"

    # Another user MUST NOT be able to view status or download the owner's statement (IDOR protection)
    status_other = client.get(f"/api/v1/statements/{task_id}/status", headers=auth_headers_user2)
    assert status_other.status_code == 403

    dl_other = client.get(f"/api/v1/statements/download/{filename}", headers=auth_headers_user2)
    assert dl_other.status_code == 403
