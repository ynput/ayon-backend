from fastapi import Request

from ayon_server.api.dependencies import (
    CurrentUser,
    NoDelegatedAccess,
)
from ayon_server.auth.session import Session, SessionModel
from ayon_server.entities import UserEntity
from ayon_server.exceptions import ForbiddenException
from ayon_server.types import Field, OPModel

from .router import router


@router.get("/sessions", dependencies=[NoDelegatedAccess])
async def list_active_sessions(user: CurrentUser) -> list[SessionModel]:
    if not user.is_admin:
        raise ForbiddenException()

    # token replaced by its hash: the real one would let the admin act as the user
    return [
        row.model_copy(update={"token": row.id, "user": row.user_entity.as_user(user)})
        async for row in Session.list()
    ]


class CreateSessionRequest(OPModel):
    user_name: str | None = Field(None, description="User name to create session for")
    message: str | None = Field(None, description="Message to log in event stream")


@router.post("/sessions", dependencies=[NoDelegatedAccess])
async def create_session(
    user: CurrentUser,
    request: Request,
    payload: CreateSessionRequest,
) -> SessionModel:
    """Create user session

    - services can use this endpoint to create a session for a user
    - users can use this endpoint to create additional sessions for themselves
      (e.g. to authenticate Ayon Launcher)
    """

    if payload.user_name and payload.user_name != user.name:
        if not user.is_service:
            raise ForbiddenException(
                "Only services can create sessions for other users"
            )
        target_user = await UserEntity.load(payload.user_name)
    else:
        target_user = user

    message = payload.message or f"Session created for {target_user.name}"
    if payload.user_name:
        message = f"{message} by {user.name}"

    session = await Session.create(
        user=target_user,
        request=request,
        message=message,
    )
    return session.model_copy(update={"user": target_user.as_user(user)})
