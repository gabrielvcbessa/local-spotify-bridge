"""The pictures of a song and the clock, for the knob."""

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from . import runtime
from .clock import clock_payload
from .cover_pictures import PicturesUnavailable, SongPictures
from .cover_worker import MAX_BYTES


router = APIRouter()

FOREVER = "public, max-age=31536000, immutable"
ASK_AGAIN = "public, no-cache"


async def song_pictures(image_id: str) -> SongPictures:
    try:
        return await runtime.cover_pictures.get(image_id)
    except PicturesUnavailable as exc:
        headers = {"Cache-Control": "no-store"} | ({"Retry-After": "60"} if exc.status_code >= 500 else {})
        raise HTTPException(status_code=exc.status_code, detail=str(exc), headers=headers) from exc


def is_known(request: Request, etag: str) -> bool:
    known = [tag.strip().removeprefix("W/") for tag in request.headers.get("if-none-match", "").split(",")]
    return etag in known or "*" in known


@router.get("/v1/knob/pictures/{image_id}.json")
async def song_description(image_id: str, request: Request) -> Response:
    song = await song_pictures(image_id)
    versions = "-".join(song.version(name) for name in MAX_BYTES)
    headers = {"ETag": f'"{song.header["recipe"]}-{versions}"', "Cache-Control": ASK_AGAIN}
    if is_known(request, headers["ETag"]):
        return Response(status_code=304, headers=headers)
    return JSONResponse(song.description(), headers=headers)


@router.get("/v1/knob/pictures/{image_id}/{name}.jpg")
async def song_picture(image_id: str, name: str, request: Request, v: str = "") -> Response:
    if name not in MAX_BYTES:
        raise HTTPException(status_code=404, detail="There is no such picture.")
    song = await song_pictures(image_id)
    version = song.version(name)
    # The version is part of the address, so this address can never mean another picture.
    headers = {"ETag": f'"{version}"', "Cache-Control": FOREVER if v == version else ASK_AGAIN}
    if is_known(request, headers["ETag"]):
        return Response(status_code=304, headers=headers)
    return Response(content=song.files[name], media_type="image/jpeg", headers=headers)


@router.get("/v1/knob/clock")
async def clock() -> dict[str, Any]:
    return clock_payload(runtime.settings.time_zone)
