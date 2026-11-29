"""N10/N11 production guest routes. Called only by the website server (X-API-Key).

Guest access: a single-use invite from the 6-week pre-arrival email is exchanged for a
20-minute session bound to one booking. No booking can be read without that session.
"""

from __future__ import annotations

from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Request

from rosapenna_backend.api.schemas.pre_arrival_rooming import Identifier, InviteExchange, SecretToken, Submission
from rosapenna_backend.api.security import rate_limit, verify_api_key
from rosapenna_backend.services.pre_arrival_caddy import CaddySubmission
from rosapenna_backend.services.pre_arrival_live import get_live_services

router = APIRouter(prefix="/pre-arrival", tags=["pre-arrival guest forms"],
                   dependencies=[Depends(rate_limit), Depends(verify_api_key)])


def _session(token: Annotated[Optional[SecretToken], Header(alias="X-Pre-Arrival-Session")] = None) -> str:
    if not token:
        raise HTTPException(401, "This rooming link or session is unavailable")
    return token


@router.post("/rooming/session")
def exchange(body: InviteExchange, request: Request):
    rooming, _ = get_live_services(request)
    return rooming.exchange(body.invite_token)


@router.delete("/rooming/session")
def logout(request: Request, session: str = Depends(_session)):
    rooming, _ = get_live_services(request)
    return rooming.logout(session)


@router.get("/rooming")
def form(request: Request, session: str = Depends(_session)):
    rooming, _ = get_live_services(request)
    return rooming.form(session)


@router.put("/rooming")
def submit(body: Submission, request: Request, session: str = Depends(_session)):
    rooming, _ = get_live_services(request)
    return rooming.submit(session, body)


@router.get("/rooming/submissions/{submission_id}")
def result(request: Request, submission_id: Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")],
           session: str = Depends(_session)):
    rooming, _ = get_live_services(request)
    return rooming.result(session, submission_id)


@router.get("/caddy")
def caddy_rounds(request: Request, session: str = Depends(_session)):
    _, caddy = get_live_services(request)
    return caddy.read(session)


@router.put("/caddy/{round_id}")
def request_caddy(round_id: Identifier, body: CaddySubmission, request: Request, session: str = Depends(_session)):
    _, caddy = get_live_services(request)
    return caddy.submit(session, round_id, body)
