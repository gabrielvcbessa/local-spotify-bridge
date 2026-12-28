"""Artwork endpoints."""

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query

from . import artwork, runtime
from .art import ArtOptions, color_bar_test_pattern_rgb565
from .spotify import SpotifyClient


router = APIRouter()


@router.get("/v1/art/current.jpg")
async def current_art_jpg(
    size: int = Query(default=180, ge=32, le=640),
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    if not runtime.broker.current_state or not runtime.broker.current_state.album_art_url:
        raise HTTPException(status_code=404, detail="No current album art available.")
    return await artwork.resized_image_response(client, runtime.broker.current_state.album_art_url, size, "JPEG")


@router.get("/v1/art/current.rgb565")
async def current_art_rgb565(
    size: int = Query(default=180, ge=32, le=640),
    swap: str = Query(default="lvgl", pattern="^(lvgl|none)$"),
    variant: str = Query(default="player-bg", pattern="^player-bg$"),
    theme: str = Query(default="dark", pattern="^(dark|none)$"),
    darken: float = Query(default=0.52, ge=0.0, le=0.85),
    saturation: float = Query(default=0.9, ge=0.0, le=3.0),
    contrast: float = Query(default=1.08, ge=0.0, le=3.0),
    blur: float = Query(default=0.0, ge=0.0, le=6.0),
    circle: bool = False,
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    if not runtime.broker.current_state or not runtime.broker.current_state.album_art_url:
        raise HTTPException(status_code=404, detail="No current album art available.")
    image_id = runtime.broker.current_state.album_art_id or runtime.broker.current_state.knob_art_version
    if not image_id:
        raise HTTPException(status_code=404, detail="Current album art has no cacheable image id.")
    options = ArtOptions(
        size=size,
        theme=theme,
        swap=swap,
        variant=variant,
        darken=darken,
        saturation=saturation,
        contrast=contrast,
        blur=blur,
        circle=circle,
    )
    artwork.note_rgb565_asked()
    payload = await artwork.cached_rgb565_art(client, image_id, runtime.broker.current_state.album_art_url, options)
    return artwork.rgb565_response(payload, options, image_id)


@router.get("/v1/knob/art/current.rgb565")
async def knob_current_art_rgb565(
    size: int = Query(default=360, ge=32, le=640),
    format: str = Query(default="rotary-lvgl", pattern="^rotary-lvgl$"),
    swap: str = Query(default="lvgl", pattern="^(lvgl|none)$"),
    variant: str = Query(default="player-bg", pattern="^player-bg$"),
    theme: str = Query(default="dark", pattern="^(dark|none)$"),
    darken: float = Query(default=0.52, ge=0.0, le=0.85),
    saturation: float = Query(default=0.9, ge=0.0, le=3.0),
    contrast: float = Query(default=1.08, ge=0.0, le=3.0),
    blur: float = Query(default=0.0, ge=0.0, le=6.0),
    circle: bool = False,
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    _ = format
    swap = "lvgl"
    if not runtime.broker.current_state or not runtime.broker.current_state.album_art_url:
        raise HTTPException(status_code=404, detail="No current album art available.")
    image_id = runtime.broker.current_state.album_art_id or runtime.broker.current_state.knob_art_version
    if not image_id:
        raise HTTPException(status_code=404, detail="Current album art has no cacheable image id.")
    options = ArtOptions(
        size=size,
        theme=theme,
        swap=swap,
        variant=variant,
        darken=darken,
        saturation=saturation,
        contrast=contrast,
        blur=blur,
        circle=circle,
    )
    artwork.note_rgb565_asked()
    payload = await artwork.cached_rgb565_art(client, image_id, runtime.broker.current_state.album_art_url, options)
    return artwork.rgb565_response(payload, options, image_id)


@router.get("/v1/knob/art/test-pattern.rgb565")
async def knob_test_pattern_rgb565(
    size: int = Query(default=360, ge=32, le=640),
    format: str = Query(default="rotary-lvgl", pattern="^rotary-lvgl$"),
):
    _ = format
    options = ArtOptions(size=size, swap="lvgl", variant="test-pattern", theme="none", darken=0.0, saturation=1.0, contrast=1.0)
    payload = await asyncio.to_thread(color_bar_test_pattern_rgb565, size, swap="lvgl")
    return artwork.rgb565_response(payload, options, "test-pattern")


@router.get("/v1/art/proxy.jpg")
async def proxy_art_jpg(
    url: str,
    size: int = Query(default=180, ge=32, le=640),
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    return await artwork.resized_image_response(client, url, size, "JPEG")


@router.get("/v1/art/{spotify_image_id}.rgb565")
async def spotify_art_rgb565(
    spotify_image_id: str,
    size: int = Query(default=180, ge=32, le=640),
    swap: str = Query(default="lvgl", pattern="^(lvgl|none)$"),
    variant: str = Query(default="player-bg", pattern="^player-bg$"),
    theme: str = Query(default="dark", pattern="^(dark|none)$"),
    darken: float = Query(default=0.52, ge=0.0, le=0.85),
    saturation: float = Query(default=0.9, ge=0.0, le=3.0),
    contrast: float = Query(default=1.08, ge=0.0, le=3.0),
    blur: float = Query(default=0.0, ge=0.0, le=6.0),
    circle: bool = False,
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    url = f"https://i.scdn.co/image/{spotify_image_id}"
    options = ArtOptions(
        size=size,
        theme=theme,
        swap=swap,
        variant=variant,
        darken=darken,
        saturation=saturation,
        contrast=contrast,
        blur=blur,
        circle=circle,
    )
    artwork.note_rgb565_asked()
    image_bytes = await artwork.cached_rgb565_art(client, spotify_image_id, url, options)
    return artwork.rgb565_response(image_bytes, options, spotify_image_id)
