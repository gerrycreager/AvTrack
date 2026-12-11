import hashlib
import hmac
import secrets
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from geoalchemy2.shape import to_shape
from sqlalchemy import select

from app.config import settings
from app.db import SessionLocal
from app.ingestion.ws_manager import manager
from app.models import Aircraft, Position

router = APIRouter()

# Bridges Apache's Basic Auth (fine for normal HTTP, impossible to attach to a
# browser WebSocket upgrade -- see /ws/positions below and settings.ws_token_secret's
# comment) across the one request type it can't cover. Secret generated here, not
# in config.py, so a blank setting doesn't need a separate startup hook -- this
# runs once at import time, which is early enough for every route below.
_WS_TOKEN_SECRET = (settings.ws_token_secret or secrets.token_hex(32)).encode()


def _sign(payload: str) -> str:
    return hmac.new(_WS_TOKEN_SECRET, payload.encode(), hashlib.sha256).hexdigest()


def _valid_ws_token(token: str | None) -> bool:
    if not token or "." not in token:
        return False
    payload, _, sig = token.rpartition(".")
    if not hmac.compare_digest(sig, _sign(payload)):
        return False
    try:
        return int(payload) >= int(time.time())
    except ValueError:
        return False


@router.get("/api/ws-token")
async def issue_ws_token() -> dict:
    """Mint a short-lived token for the /ws/positions handshake below. Anyone who
    can reach this endpoint has already passed Apache's Basic Auth (it's a normal
    HTTP GET under <Location />, unaffected by the WebSocket-can't-send-
    Authorization-header problem), so this isn't a new access boundary -- just a
    bridge across the one request type Basic Auth can't reach. Deliberately not
    behind app/api/auth.py's get_current_user: that login is a separate, not-yet-
    required rollout; this only preserves today's anonymous-but-Basic-Auth-gated
    access level."""
    expires_at = int(time.time()) + settings.ws_token_ttl_seconds
    payload = str(expires_at)
    return {"token": f"{payload}.{_sign(payload)}"}

# Real bug found live 2026-09-13: a client that (re)connects -- e.g. any page
# refresh -- only ever receives broadcasts of *new* position updates, never the
# positions already known for aircraft that were tracked before it connected. With a
# multi-minute full poll cycle (see REQUIREMENTS.md 3.5), that meant a refresh could
# leave the "Aircraft Aloft" panel showing nothing for nearly the whole cycle time,
# purely due to unlucky timing, even though the backend was working correctly the
# whole time. SNAPSHOT_MAX_AGE bounds how stale a "last known position" is still
# worth backfilling -- reuses the same reasoning as MAX_POSITION_AGE in
# app/adsb/flightaware.py (don't resurrect a genuinely old, no-longer-current
# position just because it's the most recent row on file for that tail).
SNAPSHOT_MAX_AGE = timedelta(minutes=15)


async def _latest_known_positions() -> list[dict]:
    async with SessionLocal() as session:
        # Latest position per active aircraft, in one query (standard Postgres
        # "latest row per group" pattern via DISTINCT ON) rather than one query per
        # tail.
        result = await session.execute(
            select(Position, Aircraft.tail_number, Aircraft.callsign)
            .join(Aircraft, Aircraft.id == Position.aircraft_id)
            .where(Aircraft.active.is_(True))
            .where(Position.ts_utc > datetime.now(timezone.utc) - SNAPSHOT_MAX_AGE)
            .distinct(Position.aircraft_id)
            .order_by(Position.aircraft_id, Position.ts_utc.desc())
        )
        messages = []
        for position, tail_number, callsign in result.all():
            point = to_shape(position.location)
            messages.append(
                {
                    "type": "position",
                    "tail_number": tail_number,
                    "callsign": callsign,
                    "ts_utc": position.ts_utc.isoformat(),
                    "latitude": point.y,
                    "longitude": point.x,
                    "altitude_ft": position.altitude_ft,
                    "ground_speed_kt": position.ground_speed_kt,
                    "heading_deg": position.heading_deg,
                }
            )
        return messages


@router.websocket("/ws/positions")
async def positions_ws(websocket: WebSocket, token: str | None = None) -> None:
    """Broadcasts every position update to every connected client for now (Phase 1).
    Per-client filtering to a tracked list / operations-area geofence (REQUIREMENTS.md
    "typical client wants <10 aircraft, up to 50+ for big events") happens client-side
    for the scaffold; move it server-side (or onto the Phase 2 broker's topics) once
    that matters for bandwidth at scale.

    `token` replaces Apache Basic Auth for this one path -- see issue_ws_token()
    above and settings.ws_token_secret's comment for why. Accept-then-close (rather
    than closing pre-accept) is the documented-portable way to reject a WS handshake
    across ASGI servers.
    """
    if not _valid_ws_token(token):
        await websocket.accept()
        await websocket.close(code=1008)
        return
    await manager.connect(websocket)
    for msg in await _latest_known_positions():
        await websocket.send_json(msg)
    try:
        while True:
            # No inbound messages expected yet; just keep the connection open.
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)
