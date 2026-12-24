"""Read-only hosting of the signed knob firmware."""

import asyncio

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from . import runtime
from .firmware_updates import FirmwareNotAvailable, FirmwarePackage, FirmwareRejected


router = APIRouter()


async def firmware_package() -> FirmwarePackage:
    try:
        return await asyncio.to_thread(runtime.firmware_store.package)
    except FirmwareNotAvailable as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FirmwareRejected as exc:
        runtime.logger.warning("Refused to serve the firmware package: %s", exc)
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/v1/firmware/m5-stopwatch/manifest.json")
async def firmware_manifest() -> Response:
    package = await firmware_package()
    return Response(package.manifest, media_type="application/json", headers={"Cache-Control": "no-store"})


@router.get("/v1/firmware/m5-stopwatch/firmware.bin")
async def firmware_binary() -> Response:
    package = await firmware_package()
    return Response(
        package.firmware,
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store", "ETag": f'"{package.sha256}"'},
    )
