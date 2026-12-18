from __future__ import annotations

import secrets
from typing import Annotated
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .. import config, models
from ..db import get_db
from ..paths import TEMPLATES_DIR
from ..security import get_current_user, hash_password, is_valid_username
from ..services import backup as backup_service
from ..services import contact, db_restore, public_access
from ..services.settings import get_registration_open, registration_override, set_registration_open
from ..templating import Jinja2Templates

router = APIRouter(prefix="/users", tags=["users"])
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _require_admin(user: models.User) -> None:
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Brak uprawnień")


def _render_user_list(
    request: Request,
    db: Session,
    current_user: models.User,
    *,
    message: str | None = None,
    error: str | None = None,
    error_user_id: int | None = None,
    create_error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    users = (
        db.execute(select(models.User).order_by(models.User.username))
        .scalars()
        .all()
    )
    return templates.TemplateResponse(
        "users_list.html",
        {
            "request": request,
            "user": current_user,
            "users": users,
            "message": message,
            "error": error,
            "error_user_id": error_user_id,
            "create_error": create_error,
            "registration_open": get_registration_open(),
            "registration_locked": registration_override() is not None,
            "player_password_min": public_access.PLAYER_PASSWORD_MIN,
            "admin_password_min": public_access.ADMIN_PASSWORD_MIN,
            "password_max": public_access.PASSWORD_MAX,
            "player_password_requirements": public_access.password_requirements(public_access.PLAYER_PASSWORD_MIN),
        },
        status_code=status_code,
    )


def _release_owned_resources(db: Session, user_id: int) -> None:
    for model in (models.Army, models.Roster, models.Weapon, models.Unit, models.Ability):
        db.execute(
            update(model)
            .where(model.owner_id == user_id)
            .values(owner_id=None)
        )


@router.get("", response_class=HTMLResponse)
def list_users(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    _require_admin(current_user)
    status_key = request.query_params.get("status")
    detail = request.query_params.get("detail")
    message_map = {
        "password-changed": "Hasło użytkownika zostało zaktualizowane.",
        "deleted": "Użytkownik został usunięty.",
        "created": "Konto zostało utworzone.",
        "registration-opened": "Rejestracja publiczna została włączona.",
        "registration-closed": "Rejestracja publiczna została wyłączona.",
        "restore-ok": detail or "Baza danych została przywrócona.",
    }
    message = message_map.get(status_key)

    error_key = request.query_params.get("error")
    error_map = {
        "self-delete": "Nie można usunąć własnego konta.",
        "public-delete-disabled": "Usuwanie kont jest wyłączone w trybie publicznym, aby zachować prywatność danych.",
        "registration-locked": "Stan rejestracji ustawia zmienna REGISTRATION_OPEN.",
        "missing-user": "Użytkownik nie istnieje.",
        "restore-error": detail or "Przywracanie bazy danych nie powiodło się.",
    }
    error = error_map.get(error_key)

    target = request.query_params.get("target")
    error_user_id = int(target) if target and target.isdigit() else None

    return _render_user_list(
        request,
        db,
        current_user,
        message=message,
        error=error,
        error_user_id=error_user_id,
    )


@router.get("/messages", response_class=HTMLResponse)
def inbox(request: Request, current_user: Annotated[models.User, Depends(get_current_user())]):
    _require_admin(current_user)
    token = request.session.setdefault("inbox_token", secrets.token_urlsafe(24))
    return templates.TemplateResponse(
        "inbox.html",
        {"request": request, "user": current_user, "messages": contact.messages(), "inbox_token": token},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/messages/{message_id}/delete")
def delete_message(
    message_id: int,
    request: Request,
    current_user: Annotated[models.User, Depends(get_current_user())],
    inbox_token: Annotated[str, Form()] = "",
):
    _require_admin(current_user)
    expected = request.session.get("inbox_token", "")
    if not inbox_token or not secrets.compare_digest(inbox_token.encode(), expected.encode()):
        raise HTTPException(403, "Brak uprawnień")
    contact.remove(message_id)
    return RedirectResponse("/users/messages", status_code=303)


@router.get("/backup")
def download_backup(current_user: models.User = Depends(get_current_user())) -> FileResponse:
    _require_admin(current_user)
    try:
        backup_path = backup_service.create_backup()
    except db_restore.DBRestoreError as exc:  # pragma: no cover - guarded by config
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except backup_service.BackupError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return FileResponse(
        backup_path,
        filename=backup_path.name,
        media_type="application/octet-stream",
    )


@router.post("/{user_id}/password")
def change_password(
    user_id: int,
    request: Request,
    new_password: str = Form(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    _require_admin(current_user)
    target_user = db.get(models.User, user_id)
    if not target_user:
        raise HTTPException(status_code=404)

    password = new_password.strip()
    public_mode = bool(config.PUBLIC_ORIGIN)
    minimum = public_access.ADMIN_PASSWORD_MIN if target_user.is_admin else public_access.PLAYER_PASSWORD_MIN
    valid_password = public_access.valid_password(password, minimum=minimum) if public_mode else len(password) >= 4
    if not valid_password:
        return _render_user_list(
            request,
            db,
            current_user,
            error=public_access.password_requirements(minimum) if public_mode else "Hasło musi zawierać co najmniej 4 znaki.",
            error_user_id=user_id,
            status_code=400,
        )

    target_user.password_hash = hash_password(password)
    db.commit()
    return RedirectResponse(url="/users?status=password-changed", status_code=303)


@router.post("/{user_id}/delete")
def delete_user(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    _require_admin(current_user)
    target_user = db.get(models.User, user_id)
    if not target_user:
        raise HTTPException(status_code=404)

    if target_user.id == current_user.id:
        return RedirectResponse(
            url=f"/users?error=self-delete&target={user_id}",
            status_code=303,
        )

    if config.PUBLIC_ORIGIN:
        return RedirectResponse(url="/users?error=public-delete-disabled", status_code=303)

    _release_owned_resources(db, target_user.id)
    db.delete(target_user)
    db.commit()
    return RedirectResponse(url="/users?status=deleted", status_code=303)


@router.post("/create")
def create_user(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    _require_admin(current_user)

    username = username.strip()
    password = password.strip()

    if not username:
        return _render_user_list(
            request, db, current_user,
            create_error="Nazwa użytkownika nie może być pusta.",
            status_code=400,
        )
    if not is_valid_username(username):
        return _render_user_list(
            request, db, current_user,
            create_error="Nazwa użytkownika może zawierać tylko litery, cyfry, spację oraz znaki . _ -",
            status_code=400,
        )
    public_mode = bool(config.PUBLIC_ORIGIN)
    minimum = public_access.PLAYER_PASSWORD_MIN
    valid_password = public_access.valid_password(password, minimum=minimum) if public_mode else len(password) >= 4
    if not valid_password:
        return _render_user_list(
            request, db, current_user,
            create_error=public_access.password_requirements(minimum) if public_mode else "Hasło musi mieć co najmniej 4 znaki.",
            status_code=400,
        )

    existing = db.execute(
        select(models.User).where(models.User.username == username)
    ).scalar_one_or_none()
    if existing:
        return _render_user_list(
            request, db, current_user,
            create_error=f'Użytkownik "{username}" już istnieje.',
            status_code=400,
        )

    new_user = models.User(
        username=username,
        password_hash=hash_password(password),
        is_admin=False,
    )
    db.add(new_user)
    db.commit()
    return RedirectResponse(url="/users?status=created", status_code=303)


@router.post("/registration-toggle")
def toggle_registration(
    current_user: models.User = Depends(get_current_user()),
):
    _require_admin(current_user)
    if registration_override() is not None:
        return RedirectResponse(url="/users?error=registration-locked", status_code=303)
    new_state = not get_registration_open()
    set_registration_open(new_state)
    status = "registration-opened" if new_state else "registration-closed"
    return RedirectResponse(url=f"/users?status={status}", status_code=303)


@router.post("/restore")
async def restore_database(
    request: Request,
    file: UploadFile = File(...),
    current_user: models.User = Depends(get_current_user(close_session=True)),
) -> RedirectResponse:
    _require_admin(current_user)

    try:
        await file.seek(0)
        db_restore.restore_sqlite_database(file)
    except db_restore.DBRestoreError as exc:
        detail = quote_plus(str(exc))
        return RedirectResponse(
            url=f"/users?status=restore-error&detail={detail}",
            status_code=303,
        )
    finally:
        await file.close()

    return RedirectResponse(url="/users?status=restore-ok", status_code=303)
