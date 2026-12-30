import os
import re
import uuid
import logging
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
import redis

from app.database import get_db
from app.models.user import User
from app.models.wallet import Wallet
from app.schemas.statement import (
    StatementRequest,
    StatementTaskResponse,
    StatementStatusResponse,
)
from app.tasks.celery_app import (
    generate_pdf_statement_task,
    run_statement_task_sync_or_async,
    record_task_status,
    TASK_STATUS_STORE,
    celery_app
)
from app.api.deps import get_current_user
from app.config import settings
from app.services.pdf_service import PDFStatementService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/statements", tags=["PDF Statements"])

STATEMENT_FILENAME_RE = re.compile(r"^statement_(\d+)_([A-Z]{3})_(\d{8})_(\d{8})\.pdf$")
STATELESS_TASK_ID_RE = re.compile(r"^stmt_(\d+)_([A-Z]{3})_(\d{8})_(\d{8})_[0-9a-f]{8}$")


def is_celery_worker_ready() -> bool:
    """
    Verifies both that the Redis broker is reachable AND at least one Celery worker is online,
    preventing tasks from sitting orphaned in Redis when only Redis cache is running.
    """
    client = None
    try:
        client = redis.Redis.from_url(
            settings.CELERY_BROKER_URL,
            socket_timeout=0.15,
            socket_connect_timeout=0.15
        )
        client.ping()
    except Exception:
        return False
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    try:
        inspector = celery_app.control.inspect(timeout=0.25)
        active_ping = inspector.ping()
        return bool(active_ping)
    except Exception:
        return False


@router.post("/generate", response_model=StatementTaskResponse)
def generate_statement(
    payload: StatementRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Enqueues an asynchronous background job (via Celery or FastAPI BackgroundTasks)
    to compile monthly transactions into a clean, downloadable PDF statement using ReportLab.
    """
    wallet = db.query(Wallet).filter(
        Wallet.id == payload.wallet_id,
        Wallet.user_id == current_user.id
    ).first()

    if not wallet:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Wallet #{payload.wallet_id} not found or does not belong to current user."
        )

    if payload.start_date > payload.end_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Start date cannot be after end date."
        )

    is_serverless = bool(os.environ.get("VERCEL"))
    if is_serverless:
        task_id = (
            f"stmt_{current_user.id}_{wallet.currency.upper()}_"
            f"{payload.start_date.strftime('%Y%m%d')}_{payload.end_date.strftime('%Y%m%d')}_"
            f"{uuid.uuid4().hex[:8]}"
        )
    else:
        task_id = f"stmt_{uuid.uuid4().hex[:16]}"

    record_task_status(task_id, {
        "status": "QUEUED",
        "task_id": task_id,
        "wallet_id": payload.wallet_id,
        "user_id": current_user.id,
        "created_at": datetime.now(timezone.utc).isoformat()
    })

    if is_serverless:
        run_statement_task_sync_or_async(
            payload.wallet_id,
            payload.start_date,
            payload.end_date,
            task_id,
            current_user.id,
        )
        status_msg = "Compiled PDF statement synchronously"
    elif is_celery_worker_ready():
        try:
            celery_task = generate_pdf_statement_task.apply_async(
                args=[
                    payload.wallet_id,
                    payload.start_date.isoformat(),
                    payload.end_date.isoformat(),
                    current_user.id,
                ],
                task_id=task_id
            )
            task_id = celery_task.id
            status_msg = "Enqueued with Celery worker"
        except Exception as exc:
            logger.warning(f"Celery apply_async failed ({exc}). Using BackgroundTasks.")
            background_tasks.add_task(
                run_statement_task_sync_or_async,
                payload.wallet_id,
                payload.start_date,
                payload.end_date,
                task_id,
                current_user.id,
            )
            status_msg = "Enqueued with async background worker"
    else:
        background_tasks.add_task(
            run_statement_task_sync_or_async,
            payload.wallet_id,
            payload.start_date,
            payload.end_date,
            task_id,
            current_user.id,
        )
        status_msg = "Enqueued with async background worker"

    return {
        "task_id": task_id,
        "wallet_id": payload.wallet_id,
        "status": "QUEUED",
        "message": f"PDF statement generation started. {status_msg}",
        "download_url": f"/api/v1/statements/{task_id}/status"
    }


@router.get("/{task_id}/status", response_model=StatementStatusResponse)
def check_statement_status(
    task_id: str,
    current_user: User = Depends(get_current_user)
):
    """
    Checks the status of an asynchronous PDF statement generation job.
    Enforces ownership so users cannot inspect another user's statement task.
    """
    if task_id in TASK_STATUS_STORE:
        info = TASK_STATUS_STORE[task_id]
        owner_id = info.get("user_id")
        if owner_id is not None and owner_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to access this statement task."
            )
        return {
            "task_id": task_id,
            "status": info.get("status", "PROCESSING"),
            "filename": info.get("filename"),
            "file_size_bytes": info.get("file_size_bytes"),
            "generated_at": datetime.fromisoformat(info["generated_at"]) if "generated_at" in info else None,
            "download_url": info.get("download_url"),
            "error": info.get("error")
        }

    # Check Celery Result Backend if broker is reachable
    client = None
    broker_up = False
    try:
        client = redis.Redis.from_url(settings.CELERY_BROKER_URL, socket_timeout=0.15, socket_connect_timeout=0.15)
        client.ping()
        broker_up = True
    except Exception:
        broker_up = False
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    if broker_up:
        try:
            res = celery_app.AsyncResult(task_id)
            if res.ready():
                if res.successful():
                    data = res.result or {}
                    owner_id = data.get("user_id")
                    if owner_id is not None and owner_id != current_user.id:
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="Not authorized to access this statement task."
                        )
                    return {
                        "task_id": task_id,
                        "status": "SUCCESS",
                        "filename": data.get("filename"),
                        "file_size_bytes": data.get("file_size_bytes"),
                        "download_url": data.get("download_url")
                    }
                return {
                    "task_id": task_id,
                    "status": "FAILED",
                    "error": str(res.result)
                }
        except HTTPException:
            raise
        except Exception:
            pass

    # Stateless serverless fallback: reconstruct statement metadata from deterministic task_id
    stateless_match = STATELESS_TASK_ID_RE.match(task_id)
    if stateless_match:
        owner_id = int(stateless_match.group(1))
        if owner_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to access this statement task."
            )
        currency, start_str, end_str = stateless_match.group(2), stateless_match.group(3), stateless_match.group(4)
        filename = f"statement_{owner_id}_{currency}_{start_str}_{end_str}.pdf"
        return {
            "task_id": task_id,
            "status": "SUCCESS",
            "filename": filename,
            "file_size_bytes": None,
            "generated_at": datetime.now(timezone.utc),
            "download_url": f"/api/v1/statements/download/{filename}",
            "error": None
        }

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Statement task '{task_id}' not found."
    )


@router.get("/download/{filename}")
def download_statement_pdf(
    filename: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Downloads a compiled PDF statement after strictly verifying filename format and account ownership.
    On stateless serverless runtimes, regenerates the PDF on demand if /tmp was recycled.
    """
    safe_filename = os.path.basename(filename)
    match = STATEMENT_FILENAME_RE.match(safe_filename)
    if not match:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid statement filename."
        )

    file_owner_id = int(match.group(1))
    if file_owner_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to download another user's statement."
        )

    storage_root = os.path.abspath(settings.STORAGE_DIR)
    filepath = os.path.abspath(os.path.join(storage_root, safe_filename))
    if not filepath.startswith(storage_root + os.sep):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid statement filename."
        )

    if not os.path.exists(filepath):
        if os.environ.get("VERCEL"):
            currency, start_str, end_str = match.group(2), match.group(3), match.group(4)
            wallet = db.query(Wallet).filter(
                Wallet.user_id == current_user.id,
                Wallet.currency == currency
            ).first()
            if not wallet:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Wallet for statement not found."
                )
            start_dt = datetime.strptime(start_str, "%Y%m%d").date()
            end_dt = datetime.strptime(end_str, "%Y%m%d").date()
            filepath, _, _ = PDFStatementService.generate_statement_pdf(
                db=db,
                wallet_id=wallet.id,
                start_date=start_dt,
                end_date=end_dt,
                output_dir=settings.STORAGE_DIR
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Statement PDF file not found or expired."
            )

    return FileResponse(
        path=filepath,
        filename=safe_filename,
        media_type="application/pdf"
    )
