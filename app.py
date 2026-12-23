"""
Travel Agent Kit — FastAPI application.

Agents log in, upload their logo, set an optional ribbon, paste a Travel
Compositor Holiday Package ID, and get captions + poster images back.
All agents share Momira's TC credentials; each sees only their own account.
"""

from __future__ import annotations

import asyncio
import html as _html
import io
import json
import os
import tempfile
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import time
import threading

import social_kit as sk
import kit_engine as engine
import r2_upload
import flyer_engine
import video_kit as vk
import mailer
import tc_sync
import re as _re


# --------------------------------------------------------------------------
# TC package cache — 10-minute in-process LRU, keyed by (package_id, lang)
# --------------------------------------------------------------------------

_PKG_CACHE: dict[tuple[str, str], tuple[sk.Package, float]] = {}
_PKG_CACHE_TTL = 600          # seconds
_PKG_CACHE_MAX = 200          # entries
_PKG_CACHE_LOCK = threading.Lock()


def _cache_get(key: tuple) -> sk.Package | None:
    with _PKG_CACHE_LOCK:
        entry = _PKG_CACHE.get(key)
        if entry and (time.time() - entry[1]) < _PKG_CACHE_TTL:
            return entry[0]
        if entry:
            del _PKG_CACHE[key]
    return None


def _cache_put(key: tuple, pack: sk.Package) -> None:
    with _PKG_CACHE_LOCK:
        if len(_PKG_CACHE) >= _PKG_CACHE_MAX:
            # evict oldest entry
            oldest = min(_PKG_CACHE, key=lambda k: _PKG_CACHE[k][1])
            del _PKG_CACHE[oldest]
        _PKG_CACHE[key] = (pack, time.time())


async def _tc_call(fn, *args, **kwargs):
    """Run a blocking Travel Compositor call in a worker thread.

    social_kit uses synchronous `requests`; calling it straight from an async
    endpoint parks the event loop for the whole round trip (up to the 45s
    timeout), which stalls every other request in the process.
    """
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: fn(*args, **kwargs))


async def _get_pack(package_id: str, brand: sk.Brand) -> sk.Package:
    """
    Fetch a Package from TC, using a 10-minute in-process cache.
    Raises HTTPException(502) on TC errors so callers stay one-liners.
    """
    lang = brand.tc_lang if brand else "EN"
    key = (str(package_id), lang)
    cached = _cache_get(key)
    if cached:
        return cached
    try:
        pack = await _tc_call(sk.fetch, sk.shared_client(), package_id, brand)
    except sk.TCError as e:
        raise HTTPException(status_code=502, detail=str(e))
    _cache_put(key, pack)
    return pack


def _dl_slug(s: str, fallback: str = "momira-travel") -> str:
    """A filesystem-friendly slug for download filenames."""
    s = _re.sub(r"[^A-Za-z0-9]+", "-", (s or "")).strip("-").lower()
    return s or fallback


def _download_name(pack, agent, ext: str) -> str:
    """Every download is named with the tour and the agency, e.g.
    8-days-zante-cruise-momira-travel.jpg"""
    return f"{_dl_slug(getattr(pack, 'title', ''), 'tour')}-{_dl_slug(agent.agency_name)}.{ext}"


from auth import (
    create_access_token,
    current_admin,
    current_agent,
    hash_password,
    verify_password,
)
from database import get_db, init_db
from models import Agent, AgencyRegistration, Booking, Registration, TravelDocument
from schemas import (
    AgentProfile,
    GenerateRequest,
    LoginRequest,
    RegisterRequest,
    TokenResponse,
    UpdateProfileRequest,
)

# --------------------------------------------------------------------------
# App setup
# --------------------------------------------------------------------------

_sync_task: asyncio.Task | None = None


async def _weekly_tc_sync_loop() -> None:
    """Background task: run TC booking sync every 7 days."""
    INTERVAL = 7 * 24 * 3600  # weekly
    await asyncio.sleep(60)  # short startup delay so DB is ready
    while True:
        try:
            from database import AsyncSessionLocal
            async with AsyncSessionLocal() as db:
                await tc_sync.sync_tc_bookings(db)
        except Exception as e:
            print(f"[tc_sync] Weekly sync error: {e}")
        await asyncio.sleep(INTERVAL)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _sync_task
    await init_db()
    _sync_task = asyncio.create_task(_weekly_tc_sync_loop())
    try:
        yield
    finally:
        if _sync_task:
            _sync_task.cancel()


app = FastAPI(
    title="Travel Agent Kit",
    description="A Holiday Package ID in — three captions and a finished post image out.",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def add_security_headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response


# Serve the static frontend from /static → /
app.mount("/static", StaticFiles(directory="static"), name="static")


# --------------------------------------------------------------------------
# Health
# --------------------------------------------------------------------------

@app.get("/health")
async def health():
    return {"status": "ok"}


# --------------------------------------------------------------------------
# TC debug — diagnose credential / base-URL problems without Render console
# --------------------------------------------------------------------------

@app.get("/debug/tc")
async def debug_tc(agent: Agent = Depends(current_admin)):
    """
    Shows what TC credentials the app sees and whether authentication works.
    Safe to expose: the password is masked and no package data is returned.
    """
    import os as _os
    base = _os.environ.get("TRAVELC_BASE_URL", "NOT SET")
    microsite = _os.environ.get("TRAVELC_MICROSITE_ID", "NOT SET")
    username = _os.environ.get("TRAVELC_USERNAME", "NOT SET")
    password_set = bool(_os.environ.get("TRAVELC_PASSWORD"))

    auth_ok = False
    auth_error = None
    try:
        client = sk.shared_client()
        await _tc_call(client.authenticate, force=True)
        auth_ok = True
    except sk.TCError as e:
        auth_error = str(e)

    return {
        "TRAVELC_BASE_URL": base,
        "TRAVELC_MICROSITE_ID": microsite,
        "TRAVELC_USERNAME": username,
        "TRAVELC_PASSWORD_SET": password_set,
        "auth_ok": auth_ok,
        "auth_error": auth_error,
    }


# --------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def index():
    with open("static/login.html", encoding="utf-8") as f:
        return f.read()


@app.post("/auth/login", response_model=TokenResponse)
async def login(req: LoginRequest, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Agent).where(Agent.email == req.email, Agent.is_active == True))
    agent = result.scalar_one_or_none()

    if not agent or not verify_password(req.password, agent.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    return TokenResponse(access_token=create_access_token(agent.id), role=agent.role)


# Admin-only: create a new Travel Agent account
@app.post("/admin/agents", response_model=TokenResponse, status_code=201)
async def admin_create_agent(
    req: RegisterRequest,
    db: AsyncSession = Depends(get_db),
    _admin: Agent = Depends(current_admin),
):
    existing = await db.execute(select(Agent).where(Agent.email == req.email))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="An account with that email already exists.")

    agent = Agent(
        email=req.email,
        password_hash=hash_password(req.password),
        agency_name=req.agency_name,
        role="agent",
    )
    db.add(agent)
    await db.commit()
    await db.refresh(agent)
    return TokenResponse(access_token=create_access_token(agent.id), role=agent.role)


# --------------------------------------------------------------------------
# Agent profile
# --------------------------------------------------------------------------

@app.get("/me", response_model=AgentProfile)
async def get_profile(agent: Agent = Depends(current_agent)):
    return agent


@app.patch("/me", response_model=AgentProfile)
async def update_profile(
    req: UpdateProfileRequest,
    agent: Agent = Depends(current_agent),
    db: AsyncSession = Depends(get_db),
):
    if req.agency_name is not None:
        agent.agency_name = req.agency_name
    if req.agency_url is not None:
        agent.agency_url = req.agency_url
    if req.agency_site is not None:
        agent.agency_site = req.agency_site
    if req.ribbon_text is not None:
        agent.ribbon_text = req.ribbon_text
    if req.ribbon_preset is not None:
        agent.ribbon_preset = req.ribbon_preset
    if req.tc_lang is not None:
        agent.tc_lang = req.tc_lang
    if req.caption_lang is not None:
        agent.caption_lang = req.caption_lang
    if req.currency is not None:
        agent.currency = req.currency
    if req.agency_phone is not None:
        agent.agency_phone = req.agency_phone
    if req.agency_email is not None:
        agent.agency_email = req.agency_email
    if req.google_review_url is not None:
        agent.google_review_url = req.google_review_url or None
    if req.tripadvisor_url is not None:
        agent.tripadvisor_url = req.tripadvisor_url or None

    db.add(agent)
    await db.commit()
    await db.refresh(agent)
    return agent


@app.post("/me/logo", response_model=AgentProfile)
async def upload_logo(
    file: UploadFile = File(...),
    agent: Agent = Depends(current_agent),
    db: AsyncSession = Depends(get_db),
):
    if file.content_type not in ("image/jpeg", "image/png"):
        raise HTTPException(status_code=400, detail="Logo must be a JPEG or PNG image.")

    data = await file.read()
    if len(data) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Logo must be smaller than 5 MB.")

    # Delete old logo from R2 if there is one
    if agent.logo_r2_key:
        r2_upload.delete_logo(agent.logo_r2_key)

    key, url = r2_upload.upload_logo(data, file.content_type, agent.id)
    agent.logo_r2_key = key
    agent.logo_url = url

    db.add(agent)
    await db.commit()
    await db.refresh(agent)
    return agent


@app.delete("/me/logo", response_model=AgentProfile)
async def delete_logo(
    agent: Agent = Depends(current_agent),
    db: AsyncSession = Depends(get_db),
):
    if agent.logo_r2_key:
        r2_upload.delete_logo(agent.logo_r2_key)
    agent.logo_r2_key = None
    agent.logo_url = None
    db.add(agent)
    await db.commit()
    await db.refresh(agent)
    return agent


# --------------------------------------------------------------------------
# Package lookup (info only, no image generation)
# --------------------------------------------------------------------------

@app.get("/package/{package_id}")
async def get_package(
    package_id: str,
    agent: Agent = Depends(current_agent),
):
    brand = engine.agent_brand(agent)
    pack = await _get_pack(package_id, brand)

    return {
        "id": pack.id,
        "title": pack.title,
        "days": pack.days,
        "nights": pack.nights,
        "price": pack.price,
        "currency": pack.currency,
        "destinations": pack.destinations,
        "themes": pack.themes,
        "gallery_count": len(pack.gallery),
        "gallery": pack.gallery,
        "departures": pack.departures,
        "flights": pack.flights,
        "hotels": pack.hotels,
    }


@app.get("/debug/package/{package_id}")
async def debug_package(
    package_id: str,
    agent: Agent = Depends(current_admin),
):
    """Returns the raw TC API response for a package so image field names can be inspected."""
    brand = engine.agent_brand(agent)
    client = sk.shared_client()
    import re as _re
    pkg_id = _re.sub(r"\D", "", str(package_id))
    try:
        info = await _tc_call(client.info, pkg_id, brand.tc_lang)
    except sk.TCError as e:
        info = {"error": str(e)}
    try:
        detail = await _tc_call(client.detail, pkg_id, brand.tc_lang)
    except sk.TCError as e:
        detail = {"error": str(e)}
    try:
        calendar = await _tc_call(client.calendar, pkg_id, brand.tc_lang)
    except sk.TCError as e:
        calendar = {"error": str(e)}

    # Also show what normalise extracted
    pack = None
    pack_fields = {}
    try:
        pack = sk.normalise(pkg_id, info if not isinstance(info, dict) or "error" not in info else {},
                            detail if not isinstance(detail, dict) or "error" not in detail else {},
                            calendar if not isinstance(calendar, dict) or "error" not in calendar else {})
        pack_fields = {
            "id": pack.id,
            "title": pack.title,
            "description": pack.description,
            "days": pack.days,
            "nights": pack.nights,
            "price": pack.price,
            "currency": pack.currency,
            "destinations": pack.destinations,
            "themes": pack.themes,
            "gallery": pack.gallery,
            "departures": [str(d) for d in (pack.departures or [])],
            "hotel_names": pack.hotel_names,
            "hotel_nights": pack.hotel_nights,
            "hotel_stars": pack.hotel_stars,
            "hotel_boards": pack.hotel_boards,
            "transport_counts": pack.transport_counts,
            "activities": pack.activities,
            "is_round_trip": pack.is_round_trip,
        }
    except Exception as ex:
        pack_fields = {"normalise_error": str(ex)}

    # Extract first transport and first transfer so we can see all field names
    detail_dict = detail if isinstance(detail, dict) else {}
    transports_sample = (detail_dict.get("transports") or [])[:2]
    transfers_sample  = (detail_dict.get("transfers")  or [])[:2]
    hotels_sample     = (detail_dict.get("hotels")     or [])[:1]

    return {
        "package": pack_fields,
        "info_keys":    list(info.keys())    if isinstance(info, dict)    else type(info).__name__,
        "detail_keys":  list(detail.keys())  if isinstance(detail, dict)  else type(detail).__name__,
        "transports_sample": transports_sample,
        "transfers_sample":  transfers_sample,
        "hotels_sample":     hotels_sample,
        "info":     info,
        "detail":   detail,
        "calendar": calendar,
    }


# --------------------------------------------------------------------------
# Caption generation
# --------------------------------------------------------------------------

@app.get("/generate/{package_id}/captions")
async def generate_captions(
    package_id: str,
    link: str | None = None,   # the exact URL the agent pasted, so captions link straight to the package
    agent: Agent = Depends(current_agent),
):
    brand = engine.agent_brand(agent)
    pack = await _get_pack(package_id, brand)

    # If the agent pasted a full package link, the captions should carry that
    # exact link so a reader lands on the package — not the bare homepage.
    caption_url = brand.url
    if link and link.strip().lower().startswith(("http://", "https://")):
        caption_url = link.strip()

    texts = sk.captions(pack, caption_url, brand, pln_rate=None)
    return {
        "package_id": pack.id,
        "title": pack.title,
        "captions": texts,
    }


# --------------------------------------------------------------------------
# Image generation — returns JPEG directly
# --------------------------------------------------------------------------

@app.get("/generate/{package_id}/image")
async def generate_image(
    package_id: str,
    photo_index: int = 0,
    format: str = "square",
    style: str = "photo",
    focus: str = "center",
    zoom: float = 1.0,
    ribbon: str | None = None,   # per-request ribbon override (empty string = clear ribbon)
    photo_url: str | None = None,  # external photo URL (e.g. Unsplash) — bypasses TC gallery
    agent: Agent = Depends(current_agent),
):
    """
    Returns a JPEG binary.  The frontend fetches this once per format/style
    combination and either shows it inline or triggers a download.
    """
    if format not in sk.FORMATS:
        raise HTTPException(status_code=400, detail=f"format must be one of {list(sk.FORMATS)}")
    if style not in sk.STYLES:
        raise HTTPException(status_code=400, detail=f"style must be one of {list(sk.STYLES)}")

    brand = engine.agent_brand(agent)

    pack = await _get_pack(package_id, brand)

    if photo_url:
        # External photo (e.g. Unsplash) — hotlink: load directly from their CDN
        try:
            photo = await _tc_call(sk.load_photo, photo_url)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Could not load photograph: {e}")
    else:
        if not pack.gallery:
            raise HTTPException(
                status_code=422,
                detail=(
                    "No photographs found for this package. "
                    "Check the package ID and try again, or open a raw response via the "
                    "/package/{id} endpoint to locate the image field."
                ),
            )

        idx = max(0, min(photo_index, len(pack.gallery) - 1))

        try:
            photo = await _tc_call(sk.load_photo, pack.gallery[idx])
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Could not load photograph: {e}")

    # Apply per-request ribbon override without mutating the DB row
    render_agent = agent
    if ribbon is not None:
        from copy import copy as _copy
        render_agent = _copy(agent)
        render_agent.ribbon_text = ribbon or None
        render_agent.ribbon_preset = None  # per-request text wins over stored preset

    # Run Pillow work in a thread pool so it doesn't block the event loop
    loop = asyncio.get_running_loop()
    image = await loop.run_in_executor(
        None,
        lambda: engine.render_for_agent(pack, render_agent, format, style, photo, focus, zoom),
    )

    jpeg_bytes = sk.to_jpeg(image)
    filename = _download_name(pack, agent, "jpg")

    return Response(
        content=jpeg_bytes,
        media_type="image/jpeg",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --------------------------------------------------------------------------
# Flyer generation — returns full HTML page
# --------------------------------------------------------------------------

@app.get("/generate/{package_id}/flyer", response_class=HTMLResponse)
async def generate_flyer(
    package_id: str,
    style: str = "a",   # "a" = dark-navy editorial | "b" = white magazine
    qr: bool = False,   # optional QR code linking to the agency website
    agent: Agent = Depends(current_agent),
):
    """Returns a print-ready A4 HTML page."""
    if style not in ("a", "b", "c"):
        style = "a"
    brand = engine.agent_brand(agent)
    pack = await _get_pack(package_id, brand)

    # render_flyer now embeds images (several blocking fetches), so run it off
    # the event loop.
    loop = asyncio.get_running_loop()
    html = await loop.run_in_executor(
        None, lambda: flyer_engine.render_flyer(pack, agent, style=style, show_qr=qr)
    )
    return html


# --------------------------------------------------------------------------
# Unsplash photo search — free stock photos as an alternative to TC gallery
# --------------------------------------------------------------------------

@app.get("/generate/{package_id}/photos/search")
async def unsplash_photo_search(
    package_id: str,
    query: str | None = None,
    format: str = "square",
    agent: Agent = Depends(current_agent),
):
    """Search Unsplash for free stock photos matching this package's destination."""
    brand = engine.agent_brand(agent)
    pack = await _get_pack(package_id, brand)

    q = (query or "").strip()
    if not q:
        dests = [d.get("name", "") for d in (pack.destinations or [])]
        q = " ".join(d for d in dests if d)[:100] or pack.title or "travel"

    w, h, _ = sk.FORMATS.get(format, sk.FORMATS["square"])
    orientation = "portrait" if h > w else "landscape"
    photos = await _tc_call(sk.unsplash_search, q, 9, orientation)

    return {"query": q, "photos": photos}


@app.post("/generate/unsplash/download")
async def unsplash_trigger_download(
    download_location: str = Form(...),
    _agent: Agent = Depends(current_agent),
):
    """Trigger the Unsplash download endpoint when a user picks a photo.

    Required by Unsplash API guidelines — gives the photographer credit."""
    await _tc_call(sk.unsplash_trigger_download, download_location)
    return {"ok": True}


# --------------------------------------------------------------------------
# Video generation — optional branded short clip (Pexels + FFmpeg)
# --------------------------------------------------------------------------

def _video_portrait(fmt: str) -> bool:
    w, h, _ = sk.FORMATS[fmt]
    return h > w


@app.get("/generate/{package_id}/video/search")
async def video_search(
    package_id: str,
    format: str = "story",
    query: str | None = None,       # optional agent-edited search term
    agent: Agent = Depends(current_agent),
):
    """
    Find free stock clips for this package's destination.

    Returns the search query used (so the UI can show / let the agent refine it)
    and up to a handful of clip previews to choose from. No rendering happens
    here — this is the cheap, free-tier-safe step.
    """
    if format not in sk.FORMATS:
        raise HTTPException(status_code=400, detail=f"format must be one of {list(sk.FORMATS)}")

    brand = engine.agent_brand(agent)
    pack = await _get_pack(package_id, brand)

    q = (query or "").strip() or vk.search_query(pack)
    want_portrait = _video_portrait(format)
    try:
        clips = vk.search_clips(q, want_portrait)
    except vk.VideoError as e:
        raise HTTPException(status_code=502, detail=str(e))

    return {
        "package_id": pack.id,
        "query": q,
        "format": format,
        "clips": [c.as_dict() for c in clips],
    }


# --------------------------------------------------------------------------
# Multi-clip stock video (up to 3 Pexels/Pixabay clips → 15s branded MP4)
# --------------------------------------------------------------------------

# Music tracks — config loaded from static/music_config.json (edit there to add tracks)
_MUSIC_DIR    = os.path.join(os.path.dirname(__file__), "static", "music")
_MUSIC_CONFIG = os.path.join(os.path.dirname(__file__), "static", "music_config.json")

_music_config_cache: list | None = None

def _load_music_config() -> list:
    global _music_config_cache
    if _music_config_cache is not None:
        return _music_config_cache
    try:
        import json as _j
        with open(_MUSIC_CONFIG, "r", encoding="utf-8") as f:
            _music_config_cache = _j.load(f)
            return _music_config_cache
    except Exception:
        return []

def _save_music_config(tracks: list) -> None:
    global _music_config_cache
    import json as _j
    with open(_MUSIC_CONFIG, "w", encoding="utf-8") as f:
        _j.dump(tracks, f, indent=2, ensure_ascii=False)
    _music_config_cache = tracks  # keep cache in sync after a write

def _resolve_music_path(music_id: str) -> str | None:
    """Return the absolute path to a music file by its track ID, or None."""
    if not music_id or music_id == "none":
        return None
    cfg_entry = next((t for t in _load_music_config() if t["id"] == music_id), None)
    fname = cfg_entry["file"] if cfg_entry else music_id + ".mp3"
    candidate = os.path.join(_MUSIC_DIR, fname)
    return candidate if os.path.isfile(candidate) else None


@app.get("/generate/music/tracks")
async def list_music_tracks(_agent: Agent = Depends(current_agent)):
    """Return available background music tracks with preview URLs."""
    out = [{"id": "none", "label": "No music", "description": ""}]
    for t in _load_music_config():
        fpath = os.path.join(_MUSIC_DIR, t.get("file", t["id"] + ".mp3"))
        if os.path.isfile(fpath):
            out.append({
                "id":          t["id"],
                "label":       t["name"],
                "description": t.get("description", ""),
                "preview_url": f"/static/music/{t.get('file', t['id'] + '.mp3')}",
                "suno_url":    t.get("suno_url", ""),
            })
    return {"tracks": out}


@app.post("/generate/music/upload")
async def upload_music_track(
    file: UploadFile = File(...),
    name: str = Form(""),
    description: str = Form(""),
    suno_url: str = Form(""),
    agent: Agent = Depends(current_agent),
):
    """Upload an MP3 track to the music library (admin only)."""
    if not name.strip():
        raise HTTPException(status_code=400, detail="Track name is required")
    import re as _re, json as _j
    # Build a safe filename from the name
    track_id = _re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    filename  = track_id + ".mp3"
    dest = os.path.join(_MUSIC_DIR, filename)
    os.makedirs(_MUSIC_DIR, exist_ok=True)
    with open(dest, "wb") as f:
        while chunk := await file.read(1024 * 256):
            f.write(chunk)
    # Update config
    tracks = _load_music_config()
    # Replace if same id already exists
    tracks = [t for t in tracks if t["id"] != track_id]
    tracks.append({"id": track_id, "name": name.strip(),
                   "file": filename, "suno_url": suno_url,
                   "description": description})
    _save_music_config(tracks)
    return {"ok": True, "id": track_id, "file": filename}


@app.get("/generate/{package_id}/video/multi")
async def generate_video_multi(
    package_id: str,
    clip_ids: str,          # comma-separated clip IDs in playback order
    format: str = "story",
    music: str = "none",    # track id from music_config.json, or "none"
    agent: Agent = Depends(current_agent),
):
    """Render up to 3 stock clips as a single branded MP4 (up to 15 seconds)."""
    if format not in sk.FORMATS:
        raise HTTPException(status_code=400, detail=f"format must be one of {list(sk.FORMATS)}")
    if not vk.ffmpeg_available():
        raise HTTPException(status_code=503, detail="Video rendering is unavailable (FFmpeg not installed).")

    ids_raw = [s.strip() for s in clip_ids.split(",") if s.strip()]
    if not ids_raw or len(ids_raw) > 3:
        raise HTTPException(status_code=400, detail="Provide 1–3 comma-separated clip IDs.")
    try:
        id_list = [int(x) for x in ids_raw]
    except ValueError:
        raise HTTPException(status_code=400, detail="clip_ids must be integers.")

    brand = engine.agent_brand(agent)
    pack = await _get_pack(package_id, brand)

    want_portrait = _video_portrait(format)

    # Fetch each requested clip directly by ID (avoids re-search pagination limits)
    all_clips = vk.fetch_clips_by_ids(id_list, want_portrait)

    clips = []
    for cid in id_list:
        clip = all_clips.get(cid)
        if clip is None:
            raise HTTPException(status_code=404, detail=f"Clip {cid} not found — search again.")
        clips.append(clip)

    music_path = _resolve_music_path(music)
    loop = asyncio.get_running_loop()

    def _work() -> bytes:
        overlay = engine.render_video_overlay_for_agent(pack, agent, format)
        overlay_png = sk.overlay_to_png_bytes(overlay)
        return vk.render_video_multi(clips, overlay_png, format, music_path=music_path)

    try:
        mp4_bytes = await loop.run_in_executor(None, _work)
    except vk.VideoError as e:
        raise HTTPException(status_code=502, detail=str(e))

    filename = _download_name(pack, agent, "mp4")
    return Response(
        content=mp4_bytes,
        media_type="video/mp4",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --------------------------------------------------------------------------
# Offer video: auto-pick clips, personalised overlay with title/dates/price
# --------------------------------------------------------------------------

@app.get("/generate/{package_id}/video/offer")
async def generate_offer_video(
    package_id: str,
    format: str = "story",
    music: str = "none",
    clip1: str | None = None,   # optional pre-selected clip download URLs
    clip2: str | None = None,
    clip3: str | None = None,
    agent: Agent = Depends(current_agent),
):
    """
    One-click offer video: auto-searches Pexels for the package destinations,
    picks the 3 best clips, burns the personalised offer overlay (title, dates,
    price, destinations) and returns the MP4.

    If clip1/clip2/clip3 are provided (Pexels download URLs from /video/search),
    those are used directly instead of auto-searching.
    """
    if format not in sk.FORMATS:
        raise HTTPException(status_code=400, detail=f"format must be one of {list(sk.FORMATS)}")
    if not vk.ffmpeg_available():
        raise HTTPException(status_code=503, detail="Video rendering is unavailable (FFmpeg not installed).")

    brand = engine.agent_brand(agent)
    pack = await _get_pack(package_id, brand)

    want_portrait = _video_portrait(format)

    # Use pre-selected clips if provided, otherwise auto-search
    pre_selected = [u for u in [clip1, clip2, clip3] if u]
    if pre_selected:
        clips = [{"download_url": u, "source": "pexels"} for u in pre_selected]
        while len(clips) < 3:
            clips.append(clips[-1])  # repeat last clip if fewer than 3
    else:
        q = vk.search_query(pack)
        try:
            candidates = vk.search_clips(q, want_portrait, per_page=15)
        except vk.VideoError as e:
            raise HTTPException(status_code=502, detail=str(e))

        if not candidates:
            raise HTTPException(status_code=404, detail=f"No stock clips found for query '{q}'.")

        # Pick up to 3 distinct clips (spread across results for variety)
        if len(candidates) >= 3:
            step = len(candidates) // 3
            clips = [candidates[0], candidates[step], candidates[step * 2]]
        else:
            clips = candidates[:3]
            while len(clips) < 3:
                clips.append(clips[-1])   # repeat last if fewer than 3

    music_path = _resolve_music_path(music)

    loop = asyncio.get_running_loop()

    def _work() -> bytes:
        overlay = engine.render_offer_overlay_for_agent(pack, agent, format)
        overlay_png = sk.overlay_to_png_bytes(overlay)
        return vk.render_video_multi(clips, overlay_png, format, music_path=music_path)

    try:
        mp4_bytes = await loop.run_in_executor(None, _work)
    except vk.VideoError as e:
        raise HTTPException(status_code=502, detail=str(e))

    filename = _download_name(pack, agent, "mp4")
    return Response(
        content=mp4_bytes,
        media_type="video/mp4",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --------------------------------------------------------------------------
# Upload-your-own-clips video combining
# --------------------------------------------------------------------------

@app.post("/generate/video/combine")
async def combine_uploaded_clips(
    clip1: UploadFile = File(...),
    clip2: UploadFile | None = File(None),
    clip3: UploadFile | None = File(None),
    agent: Agent = Depends(current_agent),
):
    """Accept 1–3 user-uploaded video files, trim each to 5 seconds,
    concatenate them and return a 5–15 second MP4."""
    import tempfile, os, subprocess as _sp

    ffmpeg = vk.ffmpeg_bin()
    if not ffmpeg:
        raise HTTPException(status_code=503, detail="FFmpeg is not installed on this server.")

    clips = [c for c in [clip1, clip2, clip3] if c is not None]
    loop = asyncio.get_running_loop()
    _MAX = 200 * 1024 * 1024  # 200 MB per clip

    # Stream uploads to temp files — avoid loading large videos into RAM
    tmp_dir = tempfile.mkdtemp()
    src_paths: list[str] = []
    try:
        for i, c in enumerate(clips):
            src = os.path.join(tmp_dir, f"in{i}.mp4")
            size = 0
            with open(src, "wb") as fout:
                while True:
                    chunk = await c.read(1024 * 1024)  # 1 MB chunks
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > _MAX:
                        raise HTTPException(status_code=413, detail=f"Clip {i+1} exceeds 200 MB limit.")
                    fout.write(chunk)
            if size == 0:
                raise HTTPException(status_code=400, detail=f"Clip {i+1} is empty.")
            src_paths.append(src)
    except HTTPException:
        import shutil; shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    def _work() -> bytes:
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            trimmed = []
            for i, src in enumerate(src_paths):
                out = os.path.join(tmp, f"trim{i}.mp4")
                # Trim to first 5 seconds, normalize to 1080x1920 portrait at 30fps
                r = _sp.run(
                    [ffmpeg, "-y", "-i", src, "-t", "5",
                     "-vf", "scale=1080:1920:force_original_aspect_ratio=decrease,"
                            "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black",
                     "-r", "30", "-c:v", "libx264", "-preset", "fast",
                     "-crf", "23", "-an", out],
                    capture_output=True, timeout=120,
                )
                if r.returncode != 0:
                    raise vk.VideoError(f"Trim failed for clip {i+1}: {r.stderr.decode()[-400:]}")
                trimmed.append(out)

            # Write concat list
            list_file = os.path.join(tmp, "list.txt")
            with open(list_file, "w") as f:
                for p in trimmed:
                    f.write(f"file '{p}'\n")

            combined = os.path.join(tmp, "combined.mp4")
            r = _sp.run(
                [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", list_file,
                 "-c", "copy", combined],
                capture_output=True, timeout=120,
            )
            if r.returncode != 0:
                raise vk.VideoError(f"Concat failed: {r.stderr.decode()[-400:]}")

            with open(combined, "rb") as f:
                return f.read()

    try:
        mp4_bytes = await loop.run_in_executor(None, _work)
    except vk.VideoError as e:
        raise HTTPException(status_code=502, detail=str(e))
    finally:
        import shutil as _shutil
        _shutil.rmtree(tmp_dir, ignore_errors=True)

    return Response(
        content=mp4_bytes,
        media_type="video/mp4",
        headers={"Content-Disposition": 'attachment; filename="combined-clips.mp4"'},
    )


# --------------------------------------------------------------------------
# Admin area
# --------------------------------------------------------------------------

@app.get("/admin", response_class=HTMLResponse)
async def admin_page():
    html_path = os.path.join(os.path.dirname(__file__), "static", "admin.html")
    with open(html_path, encoding="utf-8") as f:
        return f.read()


@app.get("/admin/agents", response_model=list)
async def admin_list_agents(
    db: AsyncSession = Depends(get_db),
    _admin: Agent = Depends(current_admin),
):
    result = await db.execute(select(Agent).order_by(Agent.created_at.desc()))
    agents = result.scalars().all()
    return [
        {
            "id": a.id,
            "email": a.email,
            "agency_name": a.agency_name,
            "role": a.role,
            "is_active": a.is_active,
            "created_at": a.created_at.isoformat() if a.created_at else None,
        }
        for a in agents
    ]


@app.patch("/admin/agents/{agent_id}")
async def admin_update_agent(
    agent_id: str,
    body: dict,
    db: AsyncSession = Depends(get_db),
    _admin: Agent = Depends(current_admin),
):
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found.")
    # Protect admin accounts from being deactivated or having their role changed.
    if agent.role == "admin" and ("is_active" in body or "role" in body):
        raise HTTPException(status_code=403, detail="Admin accounts cannot be deactivated or demoted.")
    if "password" in body and body["password"]:
        agent.password_hash = hash_password(body["password"])
    allowed = {"is_active", "agency_name", "role"}
    for key, value in body.items():
        if key in allowed:
            setattr(agent, key, value)
    db.add(agent)
    await db.commit()
    return {"ok": True}


@app.delete("/admin/agents/{agent_id}")
async def admin_delete_agent(
    agent_id: str,
    db: AsyncSession = Depends(get_db),
    _admin: Agent = Depends(current_admin),
):
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found.")
    if agent.role == "admin":
        raise HTTPException(status_code=403, detail="Cannot delete admin accounts.")
    await db.delete(agent)
    await db.commit()
    return {"ok": True}


# --------------------------------------------------------------------------
# Dashboard / settings / tool HTML pages
# --------------------------------------------------------------------------

@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard():
    html_path = os.path.join(os.path.dirname(__file__), "static", "dashboard.html")
    with open(html_path, encoding="utf-8") as f:
        return f.read()


@app.get("/settings", response_class=HTMLResponse)
async def settings_page():
    with open("static/settings.html", encoding="utf-8") as f:
        return f.read()


@app.get("/tool/social-post", response_class=HTMLResponse)
async def tool_social_post():
    with open("static/tool-social-post.html", encoding="utf-8") as f:
        return f.read()


@app.get("/tool/flyer", response_class=HTMLResponse)
async def tool_flyer():
    with open("static/tool-flyer.html", encoding="utf-8") as f:
        return f.read()


@app.get("/tool/registration", response_class=HTMLResponse)
async def tool_registration():
    with open("static/tool-registration.html", encoding="utf-8") as f:
        return f.read()


# --------------------------------------------------------------------------
# Registration: public consumer form  (no auth required)
# --------------------------------------------------------------------------

@app.get("/register/{agent_id}/{package_id}", response_class=HTMLResponse)
async def registration_form(agent_id: str, package_id: str, db: AsyncSession = Depends(get_db)):
    """Public page shown to end consumers — fetches package info and renders the form."""
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if not agent or not agent.is_active:
        raise HTTPException(status_code=404, detail="Link not found")

    # Fetch full package data from TC (best-effort)
    pack = None
    pkg_title = f"Holiday Package {package_id}"
    pkg_dest = ""
    price_str = ""
    num_adults = 2
    num_children = 0
    itinerary_json = "null"

    try:
        # Let the client read TRAVELC_USERNAME/PASSWORD from env via
        # TCConfig.from_env() — passing empty strings as explicit args breaks auth
        pack = await _tc_call(sk.fetch, sk.shared_client(), package_id, lang="EN")
        pkg_title = pack.title or pkg_title
        # Destination: first destination name
        if pack.destinations:
            pkg_dest = pack.destinations[0].get("name", "")
        from_price = pack.price if pack.price else None
        if from_price:
            price_str = f"from €{int(from_price):,}".replace(",", ".")

        # --- Extract passenger counts from raw TC data ---
        raw_info = pack.raw.get("info", {}) or {}
        raw_detail = pack.raw.get("detail", {}) or {}

        def _pick_raw(src, keys, default=None):
            for k in keys:
                for kk in (k, k.lower(), k.upper()):
                    if kk in src:
                        return src[kk]
            return default

        # TC may have pax info at top level or inside occupancy/rooms
        pax_fields = ["pax", "passengers", "personsCount", "numberOfPersons",
                      "numberOfPassengers", "totalPax"]
        adults_fields = ["adults", "adultsCount", "numAdults", "numberAdults"]
        children_fields = ["children", "childrenCount", "numChildren", "numberChildren", "kids"]

        # TC HolidayPackageVO has a top-level "travelers" int field
        tc_travelers = raw_info.get("travelers") or raw_info.get("travellers") or raw_detail.get("travelers") or 0
        try:
            tc_travelers = int(tc_travelers)
        except Exception:
            tc_travelers = 0

        raw_adults = _pick_raw(raw_info, adults_fields) or _pick_raw(raw_detail, adults_fields)
        raw_children = _pick_raw(raw_info, children_fields) or _pick_raw(raw_detail, children_fields)

        if raw_adults is not None:
            try:
                num_adults = max(1, int(raw_adults))
            except (ValueError, TypeError):
                pass

        if raw_children is not None:
            try:
                num_children = max(0, int(raw_children))
            except (ValueError, TypeError):
                pass

        # If TC gives a total traveler count but no adult/child split, use it as adults
        if tc_travelers > 0 and raw_adults is None and raw_children is None:
            num_adults = tc_travelers
            num_children = 0

        # Fallback: look inside occupancy / rooms arrays
        if num_adults == 2 and num_children == 0:
            for src in (raw_info, raw_detail):
                for occ_key in ("occupancy", "room", "rooms", "roomOccupancy", "paxDetails"):
                    occ = src.get(occ_key)
                    if isinstance(occ, list) and occ:
                        occ = occ[0]
                    if isinstance(occ, dict):
                        a = occ.get("adults") or occ.get("adultsCount") or 0
                        c = occ.get("children") or occ.get("childrenCount") or 0
                        try:
                            a = int(a); c = int(c)
                        except (ValueError, TypeError):
                            a = 0; c = 0
                        if a > 0:
                            num_adults = a
                            num_children = c
                            break

        # --- Build full chronological itinerary for the registration form ---
        import json as _json
        from datetime import datetime as _dt

        def _fmt_date(raw) -> str:
            """Return 'Mon DD' label from any date string, or '' if unparseable."""
            s = str(raw or "").strip()
            for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d", "%d/%m/%Y", "%d.%m.%Y"):
                try:
                    return _dt.strptime(s[:len(fmt.replace("%Y","0000").replace("%m","00").replace("%d","00").replace("%H","00").replace("%M","00").replace("%S","00"))], fmt).strftime("%d %b")
                except Exception:
                    pass
            # Try just stripping time part
            if "T" in s:
                try:
                    return _dt.strptime(s.split("T")[0], "%Y-%m-%d").strftime("%d %b")
                except Exception:
                    pass
            return ""

        def _fmt_date_iso(raw) -> str:
            """Return sortable YYYY-MM-DD or '' for chronological sorting."""
            s = str(raw or "").strip()
            if len(s) >= 10 and s[4] == "-":
                return s[:10]
            return ""

        def _duration_str(minutes) -> str:
            try:
                m = int(minutes)
                h, mn = divmod(m, 60)
                return f"{h}h {mn:02d}m" if h else f"{mn}m"
            except Exception:
                return ""

        def _baggage_str(t) -> str:
            # TC can return baggage as: bool, int (kg), string, list of {type,weight} dicts
            b = (t.get("baggage") or t.get("luggageIncluded") or t.get("baggageIncluded") or
                 t.get("includedBaggage") or t.get("checkedBaggage") or t.get("luggage") or "")
            if isinstance(b, bool):
                return "Luggage incl." if b else ""
            if isinstance(b, (int, float)):
                return f"{int(b)} kg" if b else ""
            if isinstance(b, list) and b:
                parts = []
                for item in b:
                    if isinstance(item, dict):
                        w = item.get("weight") or item.get("kg") or ""
                        pc = item.get("pieces") or item.get("quantity") or item.get("pcs") or ""
                        label = item.get("type") or item.get("name") or ""
                        if pc:
                            parts.append(f"{pc}PC" + (f" {int(w)}kg" if w else ""))
                        elif w:
                            parts.append(f"{int(w)}kg")
                        elif label:
                            parts.append(str(label))
                    else:
                        parts.append(str(item))
                return " + ".join(p for p in parts if p) or ""
            s = str(b).strip()
            # If it looks like a raw number treat as kg
            try:
                return f"{int(float(s))} kg" if s and float(s) > 0 else ""
            except Exception:
                return s if s and s not in ("0", "false", "False", "null") else ""

        def _board_label(board: str) -> str:
            return sk._board_label(board)

        TRANSPORT_LABELS = {
            "FLIGHT": ("Flight", "flight"),
            "BUS": ("Bus", "bus"),
            "FERRY": ("Ferry", "ferry"),
            "TRAIN": ("Train", "train"),
            "CAR": ("Car rental", "car"),
            "TRANSFER": ("Transfer", "transfer"),
            "CRUISE": ("Cruise", "cruise"),
        }

        import html as _html_mod, re as _re_mod
        def _clean_html(s):
            return " ".join(_html_mod.unescape(_re_mod.sub(r"<[^>]+>", " ", str(s or ""))).split())

        def _room_name(h_raw):
            """Extract room type string from a raw TC hotel object."""
            if not isinstance(h_raw, dict):
                return ""
            for rk in ("rooms", "room", "roomList", "roomOptions"):
                rooms = h_raw.get(rk)
                if isinstance(rooms, list) and rooms:
                    r = rooms[0]
                    if isinstance(r, dict):
                        n = r.get("name") or r.get("roomType") or r.get("type") or r.get("description") or ""
                        n = _clean_html(n)
                        if n:
                            return n
                elif isinstance(rooms, dict):
                    n = rooms.get("name") or rooms.get("roomType") or rooms.get("type") or ""
                    n = _clean_html(n)
                    if n:
                        return n
            n = h_raw.get("roomName") or h_raw.get("roomType") or h_raw.get("roomDescription") or ""
            return _clean_html(n)

        def _stops_str(t):
            # IMPORTANT: only show "Direct" when TC explicitly returns 0.
            # If the field is missing/None we return "" — never assume direct.
            for field in ("stops", "numberOfStops", "numStops", "stopCount",
                          "layovers", "stopovers", "numberOfLayovers", "connectionsCount"):
                v = t.get(field)
                if v is not None:
                    try:
                        n = int(v)
                        return "Direct" if n == 0 else f"{n} stop{'s' if n > 1 else ''}"
                    except Exception:
                        s = str(v).strip()
                        return s if s else ""
            # Fall back: count segments/legs — N segments means N-1 stops
            for seg_field in ("segments", "flightSegments", "legs", "itinerary"):
                segs = t.get(seg_field)
                if isinstance(segs, list) and len(segs) > 1:
                    n = len(segs) - 1
                    return f"{n} stop{'s' if n > 1 else ''}"
            return ""

        def _provider_str(t):
            return str(t.get("airline") or t.get("carrier") or t.get("company") or
                       t.get("operator") or t.get("provider") or "").strip()

        IATA_NAMES = {
            "FRA": "Frankfurt Main", "MUC": "Munich", "BER": "Berlin Brandenburg",
            "DUS": "Düsseldorf", "HAM": "Hamburg", "STR": "Stuttgart", "CGN": "Cologne/Bonn",
            "VIE": "Vienna", "ZRH": "Zurich", "GVA": "Geneva",
            "LHR": "London Heathrow", "LGW": "London Gatwick", "STN": "London Stansted",
            "CDG": "Paris Charles de Gaulle", "ORY": "Paris Orly",
            "AMS": "Amsterdam Schiphol", "BCN": "Barcelona", "MAD": "Madrid",
            "FCO": "Rome Fiumicino", "MXP": "Milan Malpensa", "LIS": "Lisbon",
            "ATH": "Athens", "IST": "Istanbul",
            "SIN": "Singapore Changi", "BKK": "Bangkok Suvarnabhumi", "DMK": "Bangkok Don Mueang",
            "HKT": "Phuket Intl", "KBV": "Krabi Intl", "CNX": "Chiang Mai",
            "USM": "Koh Samui", "HKG": "Hong Kong", "KUL": "Kuala Lumpur",
            "DXB": "Dubai", "DOH": "Doha Hamad", "AUH": "Abu Dhabi",
            "JFK": "New York JFK", "LAX": "Los Angeles", "MIA": "Miami",
            "ORD": "Chicago O'Hare", "SFO": "San Francisco",
            "NRT": "Tokyo Narita", "HND": "Tokyo Haneda", "ICN": "Seoul Incheon",
            "DEL": "Delhi Indira Gandhi", "BOM": "Mumbai", "CMB": "Colombo",
            "MLE": "Malé", "CUN": "Cancún", "PMI": "Palma de Mallorca",
            "TFS": "Tenerife South", "LPA": "Gran Canaria", "SSH": "Sharm el-Sheikh",
            "HRG": "Hurghada", "MBA": "Mombasa", "NBO": "Nairobi",
            "CPT": "Cape Town", "JNB": "Johannesburg",
            "SYD": "Sydney", "MEL": "Melbourne", "AKL": "Auckland",
            "MRU": "Mauritius", "SEZ": "Seychelles Mahé",
            "HAV": "Havana", "SJO": "San José Costa Rica", "LIM": "Lima",
            "BOG": "Bogotá", "GRU": "São Paulo",
            "AGP": "Málaga", "FAO": "Faro", "OPO": "Porto",
            "SKG": "Thessaloniki", "HER": "Heraklion", "SPU": "Split",
            "DBV": "Dubrovnik", "PRG": "Prague", "BUD": "Budapest",
            "WAW": "Warsaw", "OTP": "Bucharest",
            "TLV": "Tel Aviv", "CAI": "Cairo", "CMN": "Casablanca",
            "RAK": "Marrakech", "TUN": "Tunis",
            "PUJ": "Punta Cana", "MBJ": "Montego Bay", "BGI": "Barbados",
            "PHX": "Phoenix", "DEN": "Denver", "SEA": "Seattle",
            "YYZ": "Toronto Pearson", "YVR": "Vancouver",
        }

        def _loc_name(val) -> str:
            """TC location fields can be a plain string, an airport code, or a
            dict like {'latitude':1.35,'longitude':103.99,'name':'Changi Intl'}.
            Always return a human-readable name with IATA code if available."""
            if not val:
                return ""
            if isinstance(val, dict):
                name = str(val.get("name") or val.get("city") or "").strip()
                code = str(val.get("code") or val.get("iata") or "").strip().upper()
                if name and code:
                    return f"{name} ({code})"
                if code and code in IATA_NAMES:
                    return f"{IATA_NAMES[code]} ({code})"
                return name or code or ""
            s = str(val).strip()
            upper = s.upper()
            if len(upper) == 3 and upper.isalpha() and upper in IATA_NAMES:
                return f"{IATA_NAMES[upper]} ({upper})"
            return s

        def _dt_sort(date_iso: str, time_str: str, kind_default: str) -> str:
            """Return a sortable ISO-like string: YYYY-MM-DDThh:mm<kind>.
            kind_default is used as tiebreaker when times are equal and as
            fallback time when time_str is empty:
              flights   → T06:00 (early — depart early day)
              transfers → T08:00 (usually morning or afternoon, but explicit time wins)
              hotels    → T18:00 (check-in after arrival; sorts after transfers/flights)
              activities→ T10:00
              cruises   → T08:00
            """
            if not date_iso:
                return "ZZZZ" + kind_default
            t = time_str.strip()[:5] if time_str and len(time_str.strip()) >= 5 else ""
            if t and ":" in t:
                return date_iso + "T" + t + kind_default
            defaults = {
                "A": "T06:00",  # flight
                "B": "T18:00",  # hotel
                "C": "T08:00",  # transfer
                "D": "T10:00",  # ticket
                "E": "T08:00",  # cruise
                "F": "T09:00",  # tour
            }
            return date_iso + defaults.get(kind_default, "T12:00") + kind_default

        items = []  # each: {sort_key, date_label, kind, chip, title, detail, ...}

        # 1. Transports (flights, ferries, buses, trains — detail.transports)
        transports_raw = _pick_raw(raw_detail, ["transports", "transport"], []) or []
        for t in (transports_raw or []):
            if not isinstance(t, dict):
                continue
            ttype = str(t.get("transportType") or t.get("type") or "OTHER").upper()
            if ttype in TRANSPORT_LABELS:
                chip_label, chip_kind = TRANSPORT_LABELS[ttype]
            else:
                ttype_l = ttype.lower()
                if any(kw in ttype_l for kw in ("driver", "private", "shuttle", "transfer", "minibus", "van", "pickup", "taxi")):
                    chip_label, chip_kind = "Transfer", "transfer"
                elif any(kw in ttype_l for kw in ("bus", "coach")):
                    chip_label, chip_kind = "Bus", "bus"
                elif any(kw in ttype_l for kw in ("ferry", "boat", "ship", "catamaran")):
                    chip_label, chip_kind = "Ferry", "ferry"
                elif any(kw in ttype_l for kw in ("train", "rail")):
                    chip_label, chip_kind = "Train", "train"
                else:
                    chip_label, chip_kind = "Transport", "flight"

            dep_raw = (t.get("departureDate") or t.get("departureDateTime") or
                       t.get("date") or t.get("startDate") or "")
            dep_time = str(t.get("departureTime") or t.get("departureHour") or "")
            if not dep_time and dep_raw and "T" in str(dep_raw):
                dep_time = str(dep_raw).split("T")[1][:5]
            arr_time = str(t.get("arrivalTime") or t.get("arrivalHour") or "")
            arr_raw  = (t.get("arrivalDate") or t.get("arrivalDateTime") or "")
            # detect next-day arrival
            arr_suffix = ""
            if arr_raw and dep_raw:
                arr_day = _fmt_date_iso(arr_raw)
                dep_day = _fmt_date_iso(dep_raw)
                if arr_day and dep_day and arr_day > dep_day:
                    try:
                        from datetime import date as _date_cls
                        diff = (_date_cls.fromisoformat(arr_day) - _date_cls.fromisoformat(dep_day)).days
                        arr_suffix = f" +{diff}" if diff > 0 else ""
                    except Exception:
                        pass

            origin  = (_loc_name(t.get("originCode") or t.get("originAirport") or t.get("originCity") or t.get("origin") or t.get("from")) or "")
            dest_c  = (_loc_name(t.get("targetCode") or t.get("destinationCode") or t.get("destinationAirport") or t.get("destinationCity") or t.get("destination") or t.get("target") or t.get("to")) or "")
            # TC internal meeting-point codes start with "meet_" or "pnt_" — use name field instead
            def _is_tc_internal(s: str) -> bool:
                sl = s.lower()
                return sl.startswith("meet_") or sl.startswith("pnt_") or sl.startswith("mtg_")
            if _is_tc_internal(origin) or _is_tc_internal(dest_c):
                name_title = _clean_html(t.get("name") or t.get("description") or "")
                title = name_title or (f"{origin} → {dest_c}" if (origin and dest_c) else chip_label)
            else:
                title = f"{origin} → {dest_c}" if (origin and dest_c) else _clean_html(t.get("name") or t.get("description") or "") or chip_label

            time_str = ""
            if dep_time and dep_time[:5]:
                time_str = dep_time[:5]
                if arr_time and arr_time[:5]:
                    time_str += f" → {arr_time[:5]}{arr_suffix}"

            dur     = _duration_str(t.get("duration") or t.get("flightDuration") or 0)
            stops   = _stops_str(t)
            bag     = _baggage_str(t)
            provider = _provider_str(t)
            flight_no = str(t.get("flightNumber") or t.get("flightNo") or t.get("serviceNumber") or "")

            # overnight: departure and arrival on different dates
            overnight_f = bool(arr_raw and dep_raw and _fmt_date_iso(arr_raw) and _fmt_date_iso(dep_raw) and _fmt_date_iso(arr_raw) > _fmt_date_iso(dep_raw))
            items.append({
                "sort_key":   _dt_sort(_fmt_date_iso(dep_raw), dep_time, "A"),
                "date_label": _fmt_date(dep_raw),
                "kind":       chip_kind,
                "chip":       chip_label,
                "title":      title,
                "time":       time_str,
                "duration":   dur,
                "stops":      stops,
                "baggage":    bag,
                "provider":   (provider + (f" {flight_no}" if flight_no else "")).strip(),
                "overnight":  overnight_f,
            })

        # 2. Hotels (detail.hotels) — name, stars, room, board, nights, check-in
        raw_hotels = _pick_raw(raw_detail, ["hotels", "accommodations", "hotel"], []) or []
        for idx, h_name in enumerate(pack.hotel_names):
            nights   = pack.hotel_nights[idx] if idx < len(pack.hotel_nights) else 0
            stars    = pack.hotel_stars[idx]   if idx < len(pack.hotel_stars)  else 0
            board    = pack.hotel_boards[idx]  if idx < len(pack.hotel_boards) else ""
            h_raw    = raw_hotels[idx] if isinstance(raw_hotels, list) and idx < len(raw_hotels) else {}
            checkin_raw = ""
            if isinstance(h_raw, dict):
                checkin_raw = (h_raw.get("checkIn") or h_raw.get("checkInDate") or
                               h_raw.get("startDate") or h_raw.get("arrivalDate") or "")
            room_name = _room_name(h_raw) if isinstance(h_raw, dict) else ""
            board_label = _board_label(board)
            # checkout date: checkin + nights
            checkout_raw = ""
            if isinstance(h_raw, dict):
                checkout_raw = (h_raw.get("checkOut") or h_raw.get("checkOutDate") or
                                h_raw.get("endDate") or h_raw.get("departureDate") or "")
            if not checkout_raw and checkin_raw and nights:
                try:
                    from datetime import date as _dc, timedelta as _td
                    checkout_raw = (_dc.fromisoformat(_fmt_date_iso(checkin_raw)) + _td(days=nights)).isoformat()
                except Exception:
                    pass
            date_range = ""
            ci = _fmt_date(checkin_raw)
            co = _fmt_date(checkout_raw)
            if ci and co:
                date_range = f"{ci} – {co}"
            elif ci:
                date_range = ci
            # Extract hotel photo URL
            photo_url = ""
            if isinstance(h_raw, dict):
                for _img_f in ("image", "imageUrl", "photo", "photoUrl", "thumbnail",
                               "thumbnailUrl", "mainPhoto", "mainImage", "picture", "img"):
                    _v = h_raw.get(_img_f)
                    if isinstance(_v, str) and _v.startswith("http"):
                        photo_url = _v; break
                if not photo_url:
                    for _imgs_f in ("images", "photos", "pictures"):
                        _imgs = h_raw.get(_imgs_f)
                        if isinstance(_imgs, list) and _imgs:
                            _fi = _imgs[0]
                            if isinstance(_fi, str) and _fi.startswith("http"):
                                photo_url = _fi; break
                            elif isinstance(_fi, dict):
                                photo_url = str(_fi.get("url") or _fi.get("src") or _fi.get("href") or ""); break
            items.append({
                "sort_key":   _dt_sort(_fmt_date_iso(checkin_raw), "", "B"),
                "date_label": _fmt_date(checkin_raw),
                "kind":       "hotel",
                "chip":       "Stay",
                "title":      h_name,
                "stars":      stars,
                "nights":     nights,
                "board":      board_label,
                "room":       room_name,
                "date_range": date_range,
                "photo":      photo_url,
                "checkin_iso": _fmt_date_iso(checkin_raw),
                "checkout_iso": _fmt_date_iso(checkout_raw),
            })

        # Build hotel date lookup for transfer date inference (name → checkin/checkout iso)
        _hotel_date_map = {}
        for _hi_item in items:
            if _hi_item.get("kind") == "hotel" and _hi_item.get("title"):
                _hn = _hi_item["title"].lower()
                _hotel_date_map[_hn] = (_hi_item.get("checkin_iso", ""), _hi_item.get("checkout_iso", ""))

        # 3. Transfers (detail.transfers) — airport ↔ hotel
        for t in (_pick_raw(raw_detail, ["transfers", "transfer"], []) or []):
            if not isinstance(t, dict):
                continue
            # TC location fields can be dicts {latitude, longitude, name}
            origin_t = _loc_name(t.get("origin") or t.get("originCode") or t.get("from") or t.get("pickup"))
            dest_t   = _loc_name(t.get("destination") or t.get("target") or t.get("targetCode") or t.get("to") or t.get("dropoff"))
            if origin_t and dest_t:
                title_t = f"{origin_t} → {dest_t}"
            else:
                title_t = _clean_html(t.get("name") or t.get("title") or t.get("description") or "Airport Transfer")
            dep_raw    = (t.get("date") or t.get("startDate") or t.get("departureDate") or
                          t.get("pickupDate") or t.get("transferDate") or
                          t.get("startDateTime") or t.get("pickupDateTime") or "")
            # If dep_raw contains a datetime, split out the time part
            dep_time_t = str(t.get("departureTime") or t.get("pickupTime") or
                             t.get("startTime") or t.get("pickupHour") or "")
            if not dep_time_t and dep_raw and "T" in str(dep_raw):
                dep_time_t = str(dep_raw).split("T")[1][:5]
            arr_time_t = str(t.get("arrivalTime") or t.get("dropoffTime") or "")
            time_t = ""
            if dep_time_t and dep_time_t[:5]:
                time_t = dep_time_t[:5]
                if arr_time_t and arr_time_t[:5]:
                    time_t += f" → {arr_time_t[:5]}"
            # transfer luggage / overnight indicators
            tr_luggage = _baggage_str(t)
            tr_overnight = bool(t.get("overnight") or t.get("overnightTransfer") or t.get("isOvernight"))
            # Infer date from hotel name when transfer has no explicit date
            dep_iso = _fmt_date_iso(dep_raw)
            if not dep_iso and _hotel_date_map:
                _dest_l = (dest_t or "").lower()
                _orig_l = (origin_t or "").lower()
                for _hn2, (_hci2, _hco2) in _hotel_date_map.items():
                    if _hn2 and (_hn2 in _dest_l or _dest_l in _hn2):
                        dep_iso = _hci2; break  # arrival transfer → hotel check-in
                    if _hn2 and (_hn2 in _orig_l or _orig_l in _hn2):
                        dep_iso = _hco2; break  # departure transfer → hotel check-out
            # Sort by actual pickup time; default T08:00 keeps transfer before hotel (T18:00)
            items.append({
                "sort_key":   _dt_sort(dep_iso, dep_time_t, "C"),
                "date_label": _fmt_date(dep_iso or dep_raw),
                "kind":       "transfer",
                "chip":       "Transfer",
                "title":      title_t,
                "time":       time_t,
                "provider":   _provider_str(t),
                "baggage":    tr_luggage,
                "overnight":  tr_overnight,
            })

        # 4. Tickets / excursions (detail.tickets)
        for ticket in (_pick_raw(raw_detail, ["tickets"], []) or []):
            if not isinstance(ticket, dict):
                continue
            name = _clean_html(ticket.get("name") or ticket.get("title") or ticket.get("description") or "")
            if not name:
                continue
            date_raw = ticket.get("date") or ticket.get("startDate") or ticket.get("ticketDate") or ""
            # If no date but has a hotel/location reference, infer from hotel check-in
            ticket_date_iso = _fmt_date_iso(date_raw)
            if not ticket_date_iso and _hotel_date_map:
                _tloc = _clean_html(ticket.get("location") or ticket.get("city") or ticket.get("destination") or "").lower()
                for _hn2, (_hci2, _) in _hotel_date_map.items():
                    if _tloc and (_tloc in _hn2 or _hn2 in _tloc):
                        ticket_date_iso = _hci2; break
            pax_c = (ticket.get("pax") or ticket.get("quantity") or ticket.get("numberOfPersons") or
                     ticket.get("personsCount") or ticket.get("numPax") or ticket.get("participants") or 0)
            try: pax_c = int(pax_c)
            except Exception: pax_c = 0
            items.append({
                "sort_key":   _dt_sort(ticket_date_iso, "", "D"),
                "date_label": _fmt_date(ticket_date_iso or date_raw),
                "kind":       "activity",
                "chip":       "Excursion",
                "title":      name,
                "pax":        pax_c,
            })

        # 5. Cruises (detail.cruises)
        for cruise in (_pick_raw(raw_detail, ["cruises"], []) or []):
            if not isinstance(cruise, dict):
                continue
            name    = _clean_html(cruise.get("name") or cruise.get("title") or cruise.get("shipName") or "Cruise")
            date_raw = cruise.get("departureDate") or cruise.get("date") or cruise.get("startDate") or ""
            nights_c = cruise.get("nights") or cruise.get("duration") or 0
            items.append({
                "sort_key":   _dt_sort(_fmt_date_iso(date_raw), "", "E"),
                "date_label": _fmt_date(date_raw),
                "kind":       "cruise",
                "chip":       "Cruise",
                "title":      name,
                "nights":     int(nights_c) if nights_c else 0,
                "provider":   _provider_str(cruise),
            })

        # 6. Closed tours / tripSpots (detail.closedTours / detail.tripSpots)
        for spot in (_pick_raw(raw_detail, ["closedTours", "tripSpots"], []) or []):
            if not isinstance(spot, dict):
                continue
            name = _clean_html(spot.get("name") or spot.get("title") or spot.get("description") or "")
            if not name:
                continue
            date_raw = spot.get("date") or spot.get("startDate") or ""
            date_end_raw = spot.get("endDate") or spot.get("returnDate") or ""
            modality = _clean_html(spot.get("modality") or spot.get("modalityName") or
                                   spot.get("selectedModality") or spot.get("option") or "")
            tour_range = ""
            ts = _fmt_date(date_raw); te = _fmt_date(date_end_raw)
            if ts and te and ts != te:
                tour_range = f"{ts} – {te}"
            elif ts:
                tour_range = ts
            items.append({
                "sort_key":   _dt_sort(_fmt_date_iso(date_raw), "", "F"),
                "date_label": _fmt_date(date_raw),
                "kind":       "tour",
                "chip":       "Tour",
                "title":      name,
                "date_range": tour_range,
                "modality":   modality,
            })

        # 7. Supplements / extras
        for sup in (_pick_raw(raw_detail, ["supplements", "extras", "addons", "optionals"], []) or []):
            if not isinstance(sup, dict):
                continue
            name = _clean_html(sup.get("name") or sup.get("title") or sup.get("description") or "")
            if not name:
                continue
            date_raw = sup.get("date") or sup.get("startDate") or ""
            pax_s = (sup.get("pax") or sup.get("quantity") or sup.get("numberOfPersons") or
                     sup.get("personsCount") or 0)
            try: pax_s = int(pax_s)
            except Exception: pax_s = 0
            items.append({
                "sort_key":   _dt_sort(_fmt_date_iso(date_raw), "", "G"),
                "date_label": _fmt_date(date_raw),
                "kind":       "supplement",
                "chip":       "Supplement",
                "title":      name,
                "pax":        pax_s,
            })

        # 8. Guaranteed fallback from pack.* fields when raw detail yielded nothing
        if not items:
            flight_n = pack.transport_counts.get("flights", 0) if pack.transport_counts else 0
            if flight_n:
                items.append({
                    "sort_key": "AAA", "date_label": "",
                    "kind": "flight", "chip": "Flight",
                    "title": f"Flights included ({flight_n})",
                    "time": "", "duration": "", "stops": "",
                    "baggage": "", "provider": "",
                })
            for idx2, h_name in enumerate(pack.hotel_names or []):
                nights2 = pack.hotel_nights[idx2] if idx2 < len(pack.hotel_nights or []) else 0
                stars2  = pack.hotel_stars[idx2]   if idx2 < len(pack.hotel_stars or [])  else 0
                board2  = pack.hotel_boards[idx2]  if idx2 < len(pack.hotel_boards or []) else ""
                items.append({
                    "sort_key": f"BBB{idx2:03d}", "date_label": "",
                    "kind": "hotel", "chip": "Stay",
                    "title": h_name, "stars": stars2,
                    "nights": nights2, "board": _board_label(board2), "room": "",
                })
            t_count = pack.transport_counts.get("transfers", 0) if pack.transport_counts else 0
            if t_count:
                items.append({
                    "sort_key": "CCC", "date_label": "",
                    "kind": "transfer", "chip": "Transfer",
                    "title": f"Transfers included ({t_count})",
                    "time": "", "provider": "",
                })
            for a in (pack.activities or []):
                items.append({
                    "sort_key": "DDD", "date_label": "",
                    "kind": "activity", "chip": "Included",
                    "title": str(a),
                })

        # Sort chronologically; items without a date float to their natural position
        items.sort(key=lambda x: (x.get("sort_key") or "ZZZZ"))

        itinerary = {
            "items": items,
            "days": pack.days,
            "nights": pack.nights,
        }
        # Use ensure_ascii=False so names render correctly; HTML-escape < > & for safe embedding
        itinerary_json = _json.dumps(itinerary, ensure_ascii=False).replace("</", "<\\/")

    except Exception as exc:
        print(f"[registration_form] TC fetch failed: {exc}")

    agency_name = agent.agency_name or "Your Travel Agent"
    logo_html = (
        f'<img src="{agent.logo_url}" alt="{agency_name}" class="topbar-logo">'
        if agent.logo_url else ""
    )

    # Package description
    pkg_desc = (pack.description or "") if pack else ""

    # Gallery JSON for hero slideshow (up to 6 images)
    gallery_json = "[]"
    if pack and pack.gallery:
        import json as _json3
        gallery_json = _json3.dumps(pack.gallery[:6], ensure_ascii=False)

    # Route chips
    route_html = ""
    if pack and pack.destinations:
        chips = []
        for i, d in enumerate(pack.destinations):
            name = d.get("name", "")
            if name:
                arrow = " <span class='route-arrow'>→</span> " if i > 0 else ""
                chips.append(f"{arrow}<span class='route-chip'>{_html.escape(name)}</span>")
        if chips:
            route_html = "".join(chips)

    # Single departure date (first upcoming, or first available)
    departure_date = ""
    if pack and pack.departures:
        from datetime import date as _today_cls2
        today_str2 = _today_cls2.today().isoformat()
        upcoming2 = sorted([d for d in pack.departures if str(d) >= today_str2])
        if upcoming2:
            departure_date = str(upcoming2[0])
        elif pack.departures:
            departure_date = str(pack.departures[0])
    # Format departure date nicely
    dep_display = ""
    if departure_date:
        try:
            from datetime import datetime as _dt2
            dep_display = _dt2.strptime(departure_date[:10], "%Y-%m-%d").strftime("%A, %d %B %Y")
        except Exception:
            dep_display = departure_date

    # Highlights chips
    highlights_html = ""
    if pack:
        hl_parts = []
        if pack.days:
            hl_parts.append(f'<div class="hl-card"><span class="hl-val">{pack.days} Days / {pack.nights} Nights</span></div>')
        fc = pack.transport_counts.get("flights", 0) if pack.transport_counts else 0
        if fc:
            hl_parts.append(f'<div class="hl-card"><span class="hl-val">{fc} Flight{"s" if fc != 1 else ""}</span></div>')
        if pack.hotel_names:
            hn = len(pack.hotel_names)
            total_n = sum(pack.hotel_nights) if pack.hotel_nights else 0
            hl_parts.append(f'<div class="hl-card"><span class="hl-val">{hn} Hotel{"s" if hn != 1 else ""}, {total_n} Nights</span></div>')
        tc2 = pack.transport_counts.get("transfers", 0) if pack.transport_counts else 0
        if tc2:
            hl_parts.append(f'<div class="hl-card"><span class="hl-val">{tc2} Transfer{"s" if tc2 != 1 else ""}</span></div>')
        if pack.activities:
            ac = len(pack.activities)
            hl_parts.append(f'<div class="hl-card"><span class="hl-val">{ac} Excursion{"s" if ac != 1 else ""}</span></div>')
        highlights_html = "".join(hl_parts)

    # Hotel cards with per-hotel images
    hotel_cards_html = ""
    if pack and pack.hotel_names:
        raw_hotels_list = []
        if pack.raw:
            rd = pack.raw.get("detail", {}) or {}
            raw_hotels_list = rd.get("hotels") or rd.get("accommodations") or rd.get("hotel") or []
            if not isinstance(raw_hotels_list, list):
                raw_hotels_list = []

        h_cards = []
        for idx_h, h_name in enumerate(pack.hotel_names):
            nights_h = pack.hotel_nights[idx_h] if idx_h < len(pack.hotel_nights) else 0
            stars_h = pack.hotel_stars[idx_h] if idx_h < len(pack.hotel_stars) else 0
            board_h = pack.hotel_boards[idx_h] if idx_h < len(pack.hotel_boards) else ""
            board_label_h = sk._board_label(board_h) if board_h else ""

            # Try to find per-hotel image
            hotel_img_url = ""
            if idx_h < len(raw_hotels_list) and isinstance(raw_hotels_list[idx_h], dict):
                h_raw_obj = raw_hotels_list[idx_h]
                h_imgs = h_raw_obj.get("images") or h_raw_obj.get("imageUrls") or h_raw_obj.get("photos") or []
                if isinstance(h_imgs, list) and h_imgs:
                    first_img = h_imgs[0]
                    if isinstance(first_img, dict):
                        hotel_img_url = str(first_img.get("url") or first_img.get("imageUrl") or first_img.get("src") or "")
                    else:
                        hotel_img_url = str(first_img)
                if not hotel_img_url:
                    hotel_img_url = str(h_raw_obj.get("imageUrl") or h_raw_obj.get("image") or "")

            # Fallback: use gallery images assigned round-robin
            if not hotel_img_url and pack.gallery:
                hotel_img_url = pack.gallery[idx_h % len(pack.gallery)]

            img_html = f'<img src="{_html.escape(hotel_img_url)}" alt="{_html.escape(h_name)}" class="hc-img" loading="lazy">' if hotel_img_url else '<div class="hc-img-ph"></div>'
            stars_html_h = f'<div class="hc-stars">{"★" * min(stars_h, 5)}</div>' if stars_h else ""
            nights_html_h = f'<span class="hc-chip">{nights_h} Night{"s" if nights_h != 1 else ""}</span>' if nights_h else ""
            board_html_h = f'<span class="hc-chip">{_html.escape(board_label_h)}</span>' if board_label_h else ""

            # Extract room name
            room_name_h = ""
            if idx_h < len(raw_hotels_list) and isinstance(raw_hotels_list[idx_h], dict):
                room_name_h = _room_name(raw_hotels_list[idx_h])
            room_html_h = f'<span class="hc-chip">{_html.escape(room_name_h)}</span>' if room_name_h else ""

            h_cards.append(f'''<div class="hotel-card">
              {img_html}
              <div class="hc-body">
                <div class="hc-name">{_html.escape(h_name)}</div>
                {stars_html_h}
                <div class="hc-chips">{nights_html_h}{board_html_h}{room_html_h}</div>
              </div>
            </div>''')
        hotel_cards_html = "\n".join(h_cards)

    import registration_form_template as _rft
    tmpl = _rft.TEMPLATE

    _e = _html.escape
    html = (tmpl
            .replace("{{AGENT_ID}}", agent_id)
            .replace("{{PACKAGE_ID}}", package_id)
            .replace("{{PKG_TITLE}}", _e(pkg_title))
            .replace("{{PRICE_STR}}", _e(price_str))
            .replace("{{PKG_DESC}}", _e(pkg_desc))
            .replace("{{ROUTE_HTML}}", route_html)
            .replace("{{DEPARTURE_DATE}}", _e(dep_display))
            .replace("{{GALLERY_JSON}}", gallery_json)
            .replace("{{HIGHLIGHTS_HTML}}", highlights_html)
            .replace("{{HOTEL_CARDS_HTML}}", hotel_cards_html)
            .replace("{{AGENCY_NAME}}", _e(agency_name))
            .replace("{{LOGO_HTML}}", logo_html)
            .replace("{{NUM_ADULTS}}", str(num_adults))
            .replace("{{NUM_CHILDREN}}", str(num_children))
            .replace("{{ITINERARY_JSON}}", itinerary_json))
    return html


@app.post("/register/{agent_id}/{package_id}")
async def submit_registration(
    agent_id: str,
    package_id: str,
    # Shared contact fields
    email: str = Form(...),
    phone: str = Form(""),
    street: str = Form(""),
    house_number: str = Form(""),
    postal_code: str = Form(""),
    city: str = Form(""),
    country_of_residence: str = Form(""),
    nationality: str = Form(""),
    # Per-passenger data (JSON blob built on the client side)
    passengers_json: str = Form("[]"),
    # Math CAPTCHA — expected answer and user's answer are both submitted
    captcha_expected: str = Form(""),
    captcha_answer: str = Form(""),
    db: AsyncSession = Depends(get_db),
):
    import json as _json
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if not agent or not agent.is_active:
        raise HTTPException(status_code=404, detail="Link not found")

    # Math CAPTCHA check — answer must match expected (both are plain integers)
    try:
        if int(captcha_answer.strip()) != int(captcha_expected.strip()):
            raise HTTPException(status_code=400, detail="Captcha answer is incorrect. Please go back and try again.")
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Captcha answer is missing or invalid.")

    # Fetch package info (uses shared cache — no repeated TC round-trips)
    try:
        _reg_brand = engine.agent_brand(agent)
        _reg_pack = await _get_pack(package_id, _reg_brand)
        pkg_title = _reg_pack.title
    except Exception:
        pkg_title = f"Holiday Package {package_id}"

    # Parse passengers — [{type:"adult"|"child", full_name:"…", dob:"YYYY-MM-DD"}]
    try:
        passengers = _json.loads(passengers_json) if passengers_json else []
    except Exception:
        passengers = []

    # Primary passenger (first adult) for backward-compat fields
    primary = next((p for p in passengers if p.get("type") == "adult"), passengers[0] if passengers else {})
    first_name = primary.get("full_name", "").split()[0] if primary.get("full_name") else ""
    last_name = " ".join(primary.get("full_name", "").split()[1:]) if primary.get("full_name") else ""

    reg = Registration(
        agent_id=agent_id,
        package_id=package_id,
        package_title=pkg_title,
        first_name=first_name.strip(),
        last_name=last_name.strip(),
        email=email.strip(),
        phone=phone.strip() or None,
        nationality=nationality.strip() or None,
        street=f"{street.strip()} {house_number.strip()}".strip() or None,
        postal_code=postal_code.strip() or None,
        city=city.strip() or None,
        country_of_residence=country_of_residence.strip() or None,
        passengers_json=_json.dumps(passengers, ensure_ascii=False) if passengers else None,
    )
    db.add(reg)
    await db.commit()

    # Send emails in thread pool — smtplib is blocking, must not run on the event loop
    agency_email = agent.agency_email or agent.email
    _loop = asyncio.get_running_loop()
    try:
        await _loop.run_in_executor(None, lambda: mailer.send_registration_email(
            to_email=agency_email,
            agency_name=agent.agency_name or "",
            package_id=package_id,
            package_title=pkg_title,
            first_name=first_name,
            last_name=last_name,
            consumer_email=email,
            phone=phone,
            nationality=nationality,
            passengers=passengers,
            address=f"{street} {house_number}, {postal_code} {city}, {country_of_residence}".strip(", "),
        ))
    except Exception as exc:
        print(f"[mailer] agency send failed: {exc}")

    consumer_first = primary.get("full_name", "").split()[0] if primary.get("full_name") else "there"
    try:
        await _loop.run_in_executor(None, lambda: mailer.send_registration_confirmation(
            to_email=email.strip(),
            first_name=consumer_first,
            package_title=pkg_title,
            agency_name=agent.agency_name or "",
            agency_email=agency_email,
        ))
    except Exception as exc:
        print(f"[mailer] confirmation send failed: {exc}")

    return HTMLResponse(content=_thank_you_html(pkg_title, agent.agency_name or ""), status_code=200)


def _thank_you_html(pkg_title: str, agency_name: str) -> str:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Registration received</title>
<style>
  body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
    background:#f9fafb;display:flex;align-items:center;justify-content:center;
    min-height:100vh;margin:0;padding:1rem}}
  .card{{background:#fff;border-radius:16px;padding:2.5rem 2rem;max-width:420px;
    width:100%;text-align:center;box-shadow:0 4px 24px rgba(0,0,0,.07)}}
  .check{{font-size:3rem;margin-bottom:1rem}}
  h1{{font-size:1.4rem;font-weight:700;margin-bottom:.5rem;color:#111827}}
  p{{color:#6b7280;font-size:.95rem;line-height:1.6;margin:0}}
</style></head><body>
<div class="card">
  <div class="check">✅</div>
  <h1>Registration received!</h1>
  <p>Thank you for registering your interest in<br>
  <strong>{pkg_title}</strong>.<br><br>
  {agency_name} will be in touch with you soon.</p>
</div>
</body></html>"""


# --------------------------------------------------------------------------
# Bookings — manual trip list + feedback approval
# --------------------------------------------------------------------------

@app.get("/tool/trips", response_class=HTMLResponse)
async def tool_trips():
    with open("static/tool-trips.html", encoding="utf-8") as f:
        return f.read()


@app.get("/api/bookings/lookup")
async def lookup_booking(
    ref: str,
    agent: Agent = Depends(current_agent),
):
    """Look up a TC booking by reference number and return customer details."""
    try:
        client = sk.shared_client()
        microsite = client.config.microsite
        data = await _tc_call(client.get, f"/booking/getBookings/{microsite}/{ref.strip()}")
    except sk.TCError as e:
        msg = str(e)
        if "404" in msg:
            raise HTTPException(status_code=404, detail="Booking not found")
        raise HTTPException(status_code=502, detail=msg)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TC lookup failed: {e}")

    # TC returns a list or a single object depending on version
    if isinstance(data, list):
        data = data[0] if data else None
    if not data:
        raise HTTPException(status_code=404, detail="Booking not found")

    cp = data.get("contactPerson") or {}
    pkg_title = tc_sync.booking_title(data)

    # Check sales channel — marketplace bookings cannot receive review reminders
    # (the booking is not owned by the agent; they did not make the sale).
    sales_channel = (
        data.get("salesChannel")
        or data.get("saleChannel")
        or data.get("channelType")
        or data.get("channel")
        or ""
    ).strip().upper()
    is_marketplace = sales_channel == "MARKETPLACE"

    return {
        "first_name": cp.get("name") or "",
        "last_name": cp.get("lastName") or "",
        "email": cp.get("email") or "",
        "return_date": data.get("endDate") or "",  # YYYY-MM-DD
        "package_title": pkg_title,
        "booking_ref": ref.strip(),
        "sales_channel": sales_channel,
        "blocked": is_marketplace,
        "blocked_reason": (
            "This booking was made via the Marketplace. You are not permitted to "
            "send review reminders for Marketplace bookings — the customer relationship "
            "belongs to the platform, not to your agency."
        ) if is_marketplace else None,
    }


@app.post("/api/bookings")
async def add_booking(
    first_name: str = Form(...),
    last_name: str = Form(...),
    email: str = Form(...),
    package_id: str = Form(""),
    package_title: str = Form(""),   # pre-filled from BNR lookup; skips TC fetch when provided
    return_date: str = Form(""),     # YYYY-MM-DD
    tc_booking_ref: str = Form(""),
    agent: Agent = Depends(current_agent),
    db: AsyncSession = Depends(get_db),
):
    from datetime import date as _date
    pkg_title = package_title.strip() or None
    if not pkg_title and package_id.strip():
        try:
            pack = await _tc_call(sk.fetch, sk.shared_client(), package_id.strip(), lang="EN")
            pkg_title = pack.title
        except Exception as _e:
            logger.warning("TC lookup failed for package %s: %s", package_id.strip(), _e)
            pkg_title = None

    ret_dt = None
    if return_date.strip():
        try:
            from datetime import datetime as _dt
            ret_dt = _dt.fromisoformat(return_date.strip()).replace(tzinfo=__import__("datetime").timezone.utc)
        except ValueError:
            pass

    from models import Booking
    b = Booking(
        agent_id=agent.id,
        first_name=first_name.strip(),
        last_name=last_name.strip(),
        email=email.strip(),
        package_id=package_id.strip() or None,
        package_title=pkg_title,
        return_date=ret_dt,
        tc_booking_ref=tc_booking_ref.strip() or None,
    )
    db.add(b)
    await db.commit()
    await db.refresh(b)
    return {"id": b.id, "package_title": b.package_title}


@app.get("/api/bookings")
async def list_bookings(
    agent: Agent = Depends(current_agent),
    db: AsyncSession = Depends(get_db),
):
    from models import Booking
    result = await db.execute(
        select(Booking)
        .where(Booking.agent_id == agent.id)
        .order_by(Booking.return_date.asc().nulls_last(), Booking.created_at.desc())
    )
    rows = result.scalars().all()
    return [
        {
            "id": r.id,
            "first_name": r.first_name,
            "last_name": r.last_name,
            "email": r.email,
            "package_id": r.package_id,
            "package_title": r.package_title,
            "return_date": r.return_date.date().isoformat() if r.return_date else None,
            "feedback_status": r.feedback_status,
            "feedback_sent_at": r.feedback_sent_at.isoformat() if r.feedback_sent_at else None,
            "feedback_platforms": r.feedback_platforms,
            "tc_booking_ref": r.tc_booking_ref,
        }
        for r in rows
    ]


@app.get("/api/bookings/{booking_id}/preview-email")
async def preview_feedback_email(
    booking_id: str,
    platforms: str = "google",   # comma-separated: "google,tripadvisor"
    lang: str = "en",            # "en" or "de"
    agent: Agent = Depends(current_agent),
    db: AsyncSession = Depends(get_db),
):
    """Return the feedback email subject + HTML body without sending it."""
    from models import Booking
    result = await db.execute(
        select(Booking).where(Booking.id == booking_id, Booking.agent_id == agent.id)
    )
    booking = result.scalar_one_or_none()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")

    platform_list = [p.strip() for p in platforms.split(",") if p.strip()]
    MOMIRA_GOOGLE = mailer.MOMIRA_GOOGLE
    btn_style = (
        "display:inline-block;margin:6px 0;padding:12px 24px;"
        "background:#17a39b;color:#ffffff;text-decoration:none;"
        "border-radius:8px;font-size:15px;font-weight:600;"
    )
    agency = agent.agency_name or "Momira Travel"
    first = booking.first_name
    pkg = booking.package_title or booking.package_id or ""

    if lang == "de":
        pkg_phrase = f"deiner {pkg}-" if pkg else "deiner "
        subject = f"Wie war deine Reise, {first}? Wir freuen uns über dein Feedback!"
        review_buttons_html = ""
        if "google" in platform_list and agent.google_review_url:
            review_buttons_html += f'<a href="{agent.google_review_url}" style="{btn_style}">★ {agency} auf Google bewerten</a><br>'
        if "tripadvisor" in platform_list and agent.tripadvisor_url:
            review_buttons_html += f'<a href="{agent.tripadvisor_url}" style="{btn_style}">★ {agency} auf TripAdvisor bewerten</a><br>'
        review_buttons_html += f'<a href="{MOMIRA_GOOGLE}" style="{btn_style}">★ Momira Travel auf Google bewerten</a><br>'
        html_body = f"""\
<!DOCTYPE html><html><body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:#111827;max-width:560px;margin:0 auto;padding:24px;">
<p>Liebe/r {first},</p>
<p>wir hoffen, du hattest eine tolle {pkg_phrase}Reise! Falls du kurz eine Bewertung hinterlassen magst, würden wir uns sehr freuen — das hilft anderen Reisenden und unterstützt unser Team.</p>
<div style="margin:20px 0;">{review_buttons_html}</div>
<p>Danke fürs Vertrauen — wir freuen uns auf dein nächstes Abenteuer!<br>Bei Fragen erreichst du uns unter <a href="mailto:info@momira.de" style="color:#17a39b;">info@momira.de</a>.</p>
<p>Herzliche Grüße,<br><strong>Dein Momira Travel Team</strong></p>
</body></html>"""
    else:
        pkg_phrase = f"your {pkg} " if pkg else ""
        subject = f"How was your trip, {first}? We'd love your feedback!"
        review_buttons_html = ""
        if "google" in platform_list and agent.google_review_url:
            review_buttons_html += f'<a href="{agent.google_review_url}" style="{btn_style}">★ Review {agency} on Google</a><br>'
        if "tripadvisor" in platform_list and agent.tripadvisor_url:
            review_buttons_html += f'<a href="{agent.tripadvisor_url}" style="{btn_style}">★ Review {agency} on TripAdvisor</a><br>'
        review_buttons_html += f'<a href="{MOMIRA_GOOGLE}" style="{btn_style}">★ Review Momira Travel on Google</a><br>'
        thanks_line = f"Thank you for choosing <strong>{agency}</strong>." if agency == "Momira Travel" else f"Thank you for choosing <strong>{agency}</strong> and Momira Travel."
        html_body = f"""\
<!DOCTYPE html><html><body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:#111827;max-width:560px;margin:0 auto;padding:24px;">
<p>Dear {first},</p>
<p>We hope you had a wonderful time on {pkg_phrase}your holiday! If you have a moment, we'd love to hear your feedback — it helps other travellers and supports our team.</p>
<div style="margin:20px 0;">{review_buttons_html}</div>
<p>{thanks_line} For any future requests, feel free to contact us at <a href="mailto:info@momira.de" style="color:#17a39b;">info@momira.de</a>.</p>
<p>Warm regards,<br><strong>Your Momira Travel Team</strong></p>
</body></html>"""

    return {"subject": subject, "html_body": html_body, "to_email": booking.email}


@app.post("/api/bookings/{booking_id}/send-feedback")
async def send_feedback(
    booking_id: str,
    platforms: str = Form("google"),       # comma-separated: "google,tripadvisor"
    lang: str = Form("en"),                # "en" or "de"
    override_email: str = Form(""),        # non-empty = test send, do not mark as sent
    agent: Agent = Depends(current_agent),
    db: AsyncSession = Depends(get_db),
):
    from models import Booking
    from datetime import datetime, timezone
    result = await db.execute(
        select(Booking).where(Booking.id == booking_id, Booking.agent_id == agent.id)
    )
    booking = result.scalar_one_or_none()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")

    is_test = bool(override_email.strip())
    if not is_test and booking.feedback_status == "sent":
        raise HTTPException(status_code=409, detail="Feedback email already sent")

    platform_list = [p.strip() for p in platforms.split(",") if p.strip()]
    to_email = override_email.strip() if is_test else booking.email

    try:
        cc = None if is_test else (agent.agency_email or agent.email or "info@momira.de")
        _loop = asyncio.get_running_loop()
        await _loop.run_in_executor(None, lambda: mailer.send_feedback_email(
            to_email=to_email,
            first_name=booking.first_name,
            package_title=booking.package_title or booking.package_id or "",
            agency_name=agent.agency_name or "Momira Travel",
            agency_google_url=agent.google_review_url,
            agency_tripadvisor_url=agent.tripadvisor_url,
            platforms=platform_list,
            lang=lang,
            agent_email=cc,
        ))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Email send failed: {exc}")

    if not is_test:
        booking.feedback_status = "sent"
        booking.feedback_sent_at = datetime.now(timezone.utc)
        booking.feedback_platforms = ",".join(platform_list)
        await db.commit()
    return {"ok": True, "test": is_test}


@app.delete("/api/bookings/{booking_id}")
async def delete_booking(
    booking_id: str,
    agent: Agent = Depends(current_agent),
    db: AsyncSession = Depends(get_db),
):
    from models import Booking
    result = await db.execute(
        select(Booking).where(Booking.id == booking_id, Booking.agent_id == agent.id)
    )
    booking = result.scalar_one_or_none()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    await db.delete(booking)
    await db.commit()
    return {"ok": True}


# --------------------------------------------------------------------------
# TC booking sync
# --------------------------------------------------------------------------

@app.post("/api/sync/tc-bookings")
async def trigger_tc_sync(
    agent: Agent = Depends(current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Admin-only: manually trigger a TC booking sync across all agents."""
    stats = await tc_sync.sync_tc_bookings(db)
    return {"ok": True, **stats}


@app.post("/api/sync/tc-bookings/me")
async def trigger_tc_sync_me(
    agent: Agent = Depends(current_agent),
    db: AsyncSession = Depends(get_db),
):
    """Agent: sync TC bookings that belong to this agent's agency."""
    if not agent.agency_name:
        raise HTTPException(status_code=400, detail="No agency_name set in your profile — set it first so TC bookings can be matched.")
    stats = await tc_sync.sync_tc_bookings_for_agent(db, agent)
    return {"ok": True, **stats}


# --------------------------------------------------------------------------
# Registration: agent tool — generate + list links
# --------------------------------------------------------------------------

@app.get("/api/registrations")
async def list_registrations(
    agent: Agent = Depends(current_agent),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Registration)
        .where(Registration.agent_id == agent.id)
        .order_by(Registration.submitted_at.desc())
    )
    rows = result.scalars().all()
    return [
        {
            "id": r.id,
            "package_id": r.package_id,
            "package_title": r.package_title,
            "first_name": r.first_name,
            "last_name": r.last_name,
            "email": r.email,
            "phone": r.phone,
            "nationality": r.nationality,
            "submitted_at": r.submitted_at.isoformat(),
        }
        for r in rows
    ]


# --------------------------------------------------------------------------
# Package info API — used by the Create Client Offer tool for the preview
# --------------------------------------------------------------------------

@app.get("/api/package/{package_id}")
async def get_package_info(
    package_id: str,
    agent: Agent = Depends(current_agent),
):
    """Return lightweight package metadata for the offer tool preview."""
    brand = engine.agent_brand(agent)
    pack = await _get_pack(package_id, brand)
    dep_dates = pack.departures or []
    return {
        "id": pack.id,
        "title": pack.title,
        "destinations": pack.destinations or [],
        "departures": [{"date": d} for d in dep_dates],
        "price": pack.price or None,
        "currency": brand.currency,
    }


# --------------------------------------------------------------------------
# Airline Information (booking lookup + airline directory)
# --------------------------------------------------------------------------

@app.get("/airline-info", response_class=HTMLResponse)
async def airline_info_page():
    html_path = os.path.join(os.path.dirname(__file__), "static", "airline-info.html")
    with open(html_path, encoding="utf-8") as f:
        return f.read()


@app.get("/api/airlines")
async def list_airlines(_agent: Agent = Depends(current_agent)):
    json_path = os.path.join(os.path.dirname(__file__), "static", "airlines.json")
    with open(json_path, encoding="utf-8") as f:
        return json.loads(f.read())


@app.get("/api/booking-lookup/{reference}")
async def booking_lookup(
    reference: str,
    agent: Agent = Depends(current_agent),
):
    reference = reference.strip()
    if not reference:
        raise HTTPException(status_code=400, detail="Booking reference is required.")

    client = sk.shared_client()
    try:
        data = await _tc_call(client.get_booking, reference)
    except sk.TCError as exc:
        error_msg = str(exc)
        if "404" in error_msg or "not found" in error_msg.lower():
            raise HTTPException(status_code=404, detail="BOOKING_NOT_FOUND")
        raise HTTPException(status_code=502, detail=f"TC API error: {error_msg}")

    # The response may be a single BookedTripVO or wrapped in a list
    trip = data
    if isinstance(data, list):
        trip = data[0] if data else None
    if isinstance(data, dict) and "bookedTrip" in data:
        trips = data["bookedTrip"]
        trip = trips[0] if trips else None
    if not trip:
        raise HTTPException(status_code=404, detail="BOOKING_NOT_FOUND")

    # Access control: agents can only see their own agency's bookings
    if agent.role != "admin":
        booking_agency = trip.get("originalBookingAgency") or ""
        agent_tc_id = agent.tc_agency_id or ""
        if not agent_tc_id or booking_agency != agent_tc_id:
            raise HTTPException(status_code=403, detail="ACCESS_DENIED")

    # Extract flight segments from transportservice
    flights = []
    for ts in trip.get("transportservice") or []:
        airline_name = ts.get("airlineName") or ""
        pnr = ts.get("providerBookingReference") or ""
        for seg in ts.get("segment") or []:
            flights.append({
                "flightNumber": seg.get("flightNumber") or "",
                "airlineCode": seg.get("marketingAirlineCode") or seg.get("operatingAirlineCode") or "",
                "airlineName": airline_name,
                "airlineReference": seg.get("airlineReference") or pnr,
                "departureAirport": seg.get("departureAirport") or "",
                "departureAirportName": seg.get("departureAirportName") or "",
                "arrivalAirport": seg.get("arrivalAirport") or "",
                "arrivalAirportName": seg.get("arrivalAirportName") or "",
                "departureDate": seg.get("departureDate") or "",
                "arrivalDate": seg.get("arrivalDate") or "",
                "cabinClass": seg.get("cabinClass") or "",
                "fareType": seg.get("fareType") or "",
            })

    # Also extract from manualServices.transport if present
    manual = trip.get("manualServices") or {}
    for mt in manual.get("transport") or []:
        flights.append({
            "flightNumber": mt.get("flightNumber") or "",
            "airlineCode": (mt.get("company") or "")[:2],
            "airlineName": mt.get("company") or "",
            "airlineReference": mt.get("pnr") or "",
            "departureAirport": mt.get("origin") or "",
            "departureAirportName": "",
            "arrivalAirport": mt.get("destination") or "",
            "arrivalAirportName": "",
            "departureDate": mt.get("departureHour") or "",
            "arrivalDate": mt.get("arrivalHour") or "",
            "cabinClass": "",
            "fareType": "",
        })

    # Extract passenger info (contact person + last name for airline login)
    contact = trip.get("contactPerson") or {}
    passengers = []
    for dist in trip.get("distribution") or []:
        for person in dist.get("person") or []:
            passengers.append({
                "name": person.get("name") or "",
                "lastName": person.get("lastName") or "",
            })
    if not passengers and contact:
        passengers.append({
            "name": contact.get("name") or "",
            "lastName": contact.get("lastName") or "",
        })

    # Baggage info from transport services
    baggage_info = []
    for ts in trip.get("transportservice") or []:
        for bag in ts.get("baggage") or []:
            baggage_info.append(bag)
        if ts.get("includedBaggage"):
            baggage_info.append({"description": ts["includedBaggage"]})

    return {
        "bookingReference": trip.get("bookingReference") or reference,
        "status": trip.get("status") or "",
        "contactEmail": contact.get("email") or "",
        "contactLastName": contact.get("lastName") or "",
        "flights": flights,
        "passengers": passengers,
        "baggageInfo": baggage_info,
    }


# --------------------------------------------------------------------------
# Agency Registration (public form + admin approval workflow)
# --------------------------------------------------------------------------

@app.get("/agency/register", response_class=HTMLResponse)
async def agency_register_page():
    with open("static/register-agency.html", encoding="utf-8") as f:
        return f.read()


@app.post("/agency/register")
async def submit_agency_registration(
    agency_name: str = Form(...),
    street: str = Form(...),
    postal_code: str = Form(...),
    city: str = Form(...),
    country: str = Form(...),
    contact_person: str = Form(...),
    email: str = Form(...),
    whatsapp_number: str = Form(...),
    tax_number: str = Form(...),
    vat_id: str = Form(...),
    commercial_register: UploadFile | None = File(None),
    agency_logo: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
):
    existing = await db.execute(
        select(AgencyRegistration).where(AgencyRegistration.email == email.strip())
    )
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="A registration with this email already exists.")

    doc_data = None
    if commercial_register and commercial_register.filename:
        raw = await commercial_register.read()
        if len(raw) > 1 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="File must be smaller than 1 MB.")
        import base64
        ct = commercial_register.content_type or "application/octet-stream"
        doc_data = f"data:{ct};base64,{base64.b64encode(raw).decode()}"

    logo_data_str = None
    if agency_logo and agency_logo.filename:
        logo_raw = await agency_logo.read()
        if len(logo_raw) > 500 * 1024:
            raise HTTPException(status_code=400, detail="Logo must be smaller than 500 KB.")
        import base64
        logo_ct = agency_logo.content_type or "image/png"
        logo_data_str = f"data:{logo_ct};base64,{base64.b64encode(logo_raw).decode()}"

    reg = AgencyRegistration(
        agency_name=agency_name.strip(),
        street=street.strip(),
        postal_code=postal_code.strip(),
        city=city.strip(),
        country=country.strip(),
        contact_person=contact_person.strip(),
        email=email.strip(),
        whatsapp_number=whatsapp_number.strip() or None,
        tax_number=tax_number.strip() or None,
        vat_id=vat_id.strip() or None,
        billing_email=email.strip(),
        commercial_register_data=doc_data,
        logo_data=logo_data_str,
    )
    db.add(reg)
    await db.commit()
    await db.refresh(reg)

    # Send notification email in the background — don't block the response
    async def _send_notification():
        _loop = asyncio.get_running_loop()
        try:
            await _loop.run_in_executor(None, lambda: mailer.send_agency_registration_notification(
                agency_name=reg.agency_name,
                contact_person=reg.contact_person,
                email=reg.email,
                street=reg.street,
                city=reg.city,
                country=reg.country,
                whatsapp_number=reg.whatsapp_number or "",
                tax_number=reg.tax_number or "",
                vat_id=reg.vat_id or "",
                billing_email=reg.billing_email or reg.email,
                has_document=bool(doc_data),
                registration_id=reg.id,
            ))
        except Exception as exc:
            print(f"[mailer] agency registration notification failed: {exc}")

    asyncio.create_task(_send_notification())

    return HTMLResponse(content=_agency_thank_you_html(reg.agency_name, reg.contact_person, "de" if "Herr" in reg.contact_person or "Frau" in reg.contact_person else "en"), status_code=200)


def _agency_thank_you_html(agency_name: str, contact_person: str, lang: str = "en") -> str:
    _e = _html.escape
    if lang == "de":
        return f"""<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Registrierung eingereicht</title>
<style>
  body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
    background:#f9fafb;display:flex;align-items:center;justify-content:center;
    min-height:100vh;margin:0;padding:1rem}}
  .card{{background:#fff;border-radius:16px;padding:2.5rem 2rem;max-width:460px;
    width:100%;text-align:center;box-shadow:0 4px 24px rgba(0,0,0,.07)}}
  .check{{font-size:3rem;margin-bottom:1rem}}
  h1{{font-size:1.4rem;font-weight:700;margin-bottom:.5rem;color:#111827}}
  p{{color:#6b7280;font-size:.95rem;line-height:1.6;margin:.5rem 0}}
  .highlight{{color:#17a39b;font-weight:600}}
</style></head><body>
<div class="card">
  <div class="check">&#9989;</div>
  <h1>Registrierung eingereicht!</h1>
  <p>Vielen Dank, <strong>{_e(contact_person)}</strong>.</p>
  <p>Ihre Registrierung f&uuml;r <strong>{_e(agency_name)}</strong> wurde empfangen
  und wird nun gepr&uuml;ft.</p>
  <p>Wir senden Ihnen Ihre Zugangsdaten per E-Mail, sobald Ihre Agentur freigegeben wurde.</p>
  <p class="highlight">Dies dauert in der Regel 1&ndash;2 Werktage.</p>
</div>
</body></html>"""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Registration submitted</title>
<style>
  body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
    background:#f9fafb;display:flex;align-items:center;justify-content:center;
    min-height:100vh;margin:0;padding:1rem}}
  .card{{background:#fff;border-radius:16px;padding:2.5rem 2rem;max-width:460px;
    width:100%;text-align:center;box-shadow:0 4px 24px rgba(0,0,0,.07)}}
  .check{{font-size:3rem;margin-bottom:1rem}}
  h1{{font-size:1.4rem;font-weight:700;margin-bottom:.5rem;color:#111827}}
  p{{color:#6b7280;font-size:.95rem;line-height:1.6;margin:.5rem 0}}
  .highlight{{color:#17a39b;font-weight:600}}
</style></head><body>
<div class="card">
  <div class="check">&#9989;</div>
  <h1>Registration submitted!</h1>
  <p>Thank you, <strong>{_e(contact_person)}</strong>.</p>
  <p>Your registration for <strong>{_e(agency_name)}</strong> has been received
  and is now under review.</p>
  <p>We will send your login credentials to your email once your agency is approved.</p>
  <p class="highlight">This usually takes 1&ndash;2 business days.</p>
</div>
</body></html>"""


@app.get("/admin/agency-registrations")
async def admin_list_agency_registrations(
    db: AsyncSession = Depends(get_db),
    _admin: Agent = Depends(current_admin),
):
    result = await db.execute(
        select(AgencyRegistration)
        .where(AgencyRegistration.status.notin_(["ACTIVE"]))
        .order_by(AgencyRegistration.created_at.desc())
    )
    rows = result.scalars().all()
    return [
        {
            "id": r.id,
            "agency_name": r.agency_name,
            "contact_person": r.contact_person,
            "email": r.email,
            "street": r.street,
            "postal_code": r.postal_code,
            "city": r.city,
            "country": r.country,
            "whatsapp_number": r.whatsapp_number,
            "tax_number": r.tax_number,
            "vat_id": r.vat_id,
            "billing_email": r.billing_email,
            "has_document": bool(r.commercial_register_data),
            "has_logo": bool(r.logo_data),
            "status": r.status,
            "reject_reason": r.reject_reason,
            "tc_agency_id": r.tc_agency_id,
            "agent_id": r.agent_id,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "reviewed_at": r.reviewed_at.isoformat() if r.reviewed_at else None,
        }
        for r in rows
    ]


@app.get("/admin/agency-registrations/pending-count")
async def admin_pending_registration_count(
    db: AsyncSession = Depends(get_db),
    _admin: Agent = Depends(current_admin),
):
    from sqlalchemy import func
    result = await db.execute(
        select(func.count()).where(AgencyRegistration.status == "PENDING_REVIEW")
    )
    return {"count": result.scalar() or 0}


@app.get("/admin/agency-registrations/{reg_id}/document")
async def admin_get_registration_document(
    reg_id: str,
    db: AsyncSession = Depends(get_db),
    _admin: Agent = Depends(current_admin),
):
    result = await db.execute(select(AgencyRegistration).where(AgencyRegistration.id == reg_id))
    reg = result.scalar_one_or_none()
    if not reg or not reg.commercial_register_data:
        raise HTTPException(status_code=404, detail="Document not found.")
    import base64
    parts = reg.commercial_register_data.split(",", 1)
    if len(parts) != 2:
        raise HTTPException(status_code=500, detail="Invalid document data.")
    meta, b64 = parts
    ct = meta.split(":")[1].split(";")[0] if ":" in meta else "application/pdf"
    raw = base64.b64decode(b64)
    ext = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png"}.get(ct, "bin")
    return Response(
        content=raw,
        media_type=ct,
        headers={"Content-Disposition": f'attachment; filename="commercial-register-{reg.agency_name[:30]}.{ext}"'},
    )


@app.get("/admin/agency-registrations/{reg_id}/logo")
async def admin_get_registration_logo(
    reg_id: str,
    db: AsyncSession = Depends(get_db),
    _admin: Agent = Depends(current_admin),
):
    result = await db.execute(select(AgencyRegistration).where(AgencyRegistration.id == reg_id))
    reg = result.scalar_one_or_none()
    if not reg or not reg.logo_data:
        raise HTTPException(status_code=404, detail="Logo not found.")
    import base64
    parts = reg.logo_data.split(",", 1)
    if len(parts) != 2:
        raise HTTPException(status_code=500, detail="Invalid logo data.")
    meta, b64 = parts
    ct = meta.split(":")[1].split(";")[0] if ":" in meta else "image/png"
    raw = base64.b64decode(b64)
    return Response(content=raw, media_type=ct)


_COUNTRY_CODE = {
    "Austria": "AT", "Belgium": "BE", "Bulgaria": "BG", "Croatia": "HR",
    "Cyprus": "CY", "Czech Republic": "CZ", "Denmark": "DK", "Estonia": "EE",
    "Finland": "FI", "France": "FR", "Germany": "DE", "Greece": "GR",
    "Hungary": "HU", "Iceland": "IS", "Ireland": "IE", "Italy": "IT",
    "Latvia": "LV", "Lithuania": "LT", "Luxembourg": "LU", "Malta": "MT",
    "Netherlands": "NL", "Norway": "NO", "Poland": "PL", "Portugal": "PT",
    "Romania": "RO", "Slovakia": "SK", "Slovenia": "SI", "Spain": "ES",
    "Sweden": "SE", "Switzerland": "CH", "United Kingdom": "GB",
}


@app.post("/admin/agency-registrations/{reg_id}/approve")
async def admin_approve_agency(
    reg_id: str,
    db: AsyncSession = Depends(get_db),
    _admin: Agent = Depends(current_admin),
):
    from datetime import datetime as _dt, timezone as _tz
    result = await db.execute(select(AgencyRegistration).where(AgencyRegistration.id == reg_id))
    reg = result.scalar_one_or_none()
    if not reg:
        raise HTTPException(status_code=404, detail="Registration not found.")
    if reg.status not in ("PENDING_REVIEW", "PROVISIONING_FAILED"):
        raise HTTPException(status_code=400, detail=f"Cannot approve a registration with status '{reg.status}'.")

    reg.status = "APPROVED_PROVISIONING"
    reg.reviewed_at = _dt.now(_tz.utc)
    await db.commit()

    # Step 1: Create the agency in Travel Compositor
    tc_agency_id = None
    tc_error = None
    try:
        client = sk.shared_client()
        # Build AgencyVO payload from registration data
        # Strip salutation prefix (Mr./Mrs./Herr/Frau) from contact_person
        contact = reg.contact_person.strip()
        for prefix in ("Mr. ", "Mrs. ", "Herr ", "Frau "):
            if contact.startswith(prefix):
                contact = contact[len(prefix):]
                break
        name_parts = contact.strip().split(None, 1)
        first_name = name_parts[0] if name_parts else contact
        last_name = name_parts[1] if len(name_parts) > 1 else ""

        agency_payload = {
            "id": _re.sub(r"[^a-z0-9]", "", reg.agency_name.lower())[:30],
            "name": reg.agency_name,
            "businessName": reg.agency_name,
            "email": reg.email,
            "contactPersonName": first_name,
            "contactPersonLastName": last_name,
            "phoneNumber": reg.whatsapp_number or "",
            "whatsappNumber": reg.whatsapp_number or "",
            "addressText": reg.street,
            "postalCode": reg.postal_code or "",
            "city": reg.city,
            "country": _COUNTRY_CODE.get(reg.country, reg.country),
            "documentNumber": reg.tax_number or reg.vat_id or "",
            "billingEmail": reg.billing_email or reg.email,
            "invoiceType": "NET",
            "deferredPaymentAllowed": True,
            "agencyManagementFeeAllowed": True,
            "active": True,
        }
        tc_result = await _tc_call(client.create_agency, agency_payload)
        tc_agency_id = tc_result.get("id") or agency_payload["id"]
        reg.tc_agency_id = tc_agency_id
        await db.commit()
    except sk.TCError as exc:
        tc_error = str(exc)
        print(f"[tc] agency creation failed: {exc}")
        reg.status = "PROVISIONING_FAILED"
        reg.reject_reason = f"TC provisioning failed: {tc_error}"
        await db.commit()
        return {"ok": False, "error": f"TC agency creation failed: {tc_error}", "status": "PROVISIONING_FAILED"}

    # Step 2: Create the agent account locally
    import secrets
    password = tc_agency_id if tc_agency_id else secrets.token_urlsafe(12)

    existing = await db.execute(select(Agent).where(Agent.email == reg.email))
    if existing.scalar_one_or_none():
        reg.status = "ACTIVE"
        await db.commit()
        return {"ok": True, "message": "Agent account already exists for this email.", "status": "ACTIVE",
                "tc_agency_id": tc_agency_id}

    agent = Agent(
        email=reg.email,
        password_hash=hash_password(password),
        agency_name=reg.agency_name,
        tc_agency_id=tc_agency_id,
        role="agent",
    )
    db.add(agent)
    await db.commit()
    await db.refresh(agent)

    reg.agent_id = agent.id
    reg.status = "ACTIVE"
    await db.commit()

    # Notify Momira team (no credentials sent to agency yet)
    _loop = asyncio.get_running_loop()
    try:
        await _loop.run_in_executor(None, lambda: mailer.send_plain_email(
            to_email="info@momira.de",
            subject=f"Agency approved: {reg.agency_name}",
            body=(
                f"Agency '{reg.agency_name}' has been approved and created.\n\n"
                f"Contact: {reg.contact_person} ({reg.email})\n"
                f"TC Agency ID: {tc_agency_id}\n"
                f"Agent login: {reg.email}\n"
                f"Password: {password}\n\n"
                "Credentials have NOT been sent to the agency yet."
            ),
        ))
    except Exception as exc:
        print(f"[mailer] admin notification email failed: {exc}")

    return {"ok": True, "agent_id": agent.id, "status": "ACTIVE",
            "tc_agency_id": tc_agency_id, "password_sent": False}


@app.post("/admin/agency-registrations/{reg_id}/reject")
async def admin_reject_agency(
    reg_id: str,
    reason: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _admin: Agent = Depends(current_admin),
):
    from datetime import datetime as _dt, timezone as _tz
    result = await db.execute(select(AgencyRegistration).where(AgencyRegistration.id == reg_id))
    reg = result.scalar_one_or_none()
    if not reg:
        raise HTTPException(status_code=404, detail="Registration not found.")
    if reg.status not in ("PENDING_REVIEW",):
        raise HTTPException(status_code=400, detail=f"Cannot reject a registration with status '{reg.status}'.")

    reg.status = "REJECTED"
    reg.reject_reason = reason.strip() or None
    reg.reviewed_at = _dt.now(_tz.utc)
    await db.commit()
    return {"ok": True, "status": "REJECTED"}


@app.delete("/admin/agency-registrations/{reg_id}")
async def admin_delete_agency_registration(
    reg_id: str,
    db: AsyncSession = Depends(get_db),
    _admin: Agent = Depends(current_admin),
):
    result = await db.execute(select(AgencyRegistration).where(AgencyRegistration.id == reg_id))
    reg = result.scalar_one_or_none()
    if not reg:
        raise HTTPException(status_code=404, detail="Registration not found.")
    await db.delete(reg)
    await db.commit()
    return {"ok": True}


@app.post("/admin/agency-registrations/{reg_id}/set-tc-id")
async def admin_set_tc_agency_id(
    reg_id: str,
    tc_agency_id: str = Form(...),
    db: AsyncSession = Depends(get_db),
    _admin: Agent = Depends(current_admin),
):
    result = await db.execute(select(AgencyRegistration).where(AgencyRegistration.id == reg_id))
    reg = result.scalar_one_or_none()
    if not reg:
        raise HTTPException(status_code=404, detail="Registration not found.")
    reg.tc_agency_id = tc_agency_id.strip()
    await db.commit()
    return {"ok": True, "tc_agency_id": reg.tc_agency_id}


# --------------------------------------------------------------------------
# Travel Documents — internal push API + agent-facing list/download
# --------------------------------------------------------------------------

_INTERNAL_API_KEY = os.getenv("INTERNAL_API_KEY", "")


def _verify_internal_key(request: Request):
    key = request.headers.get("X-Internal-Key", "")
    if not _INTERNAL_API_KEY or key != _INTERNAL_API_KEY:
        raise HTTPException(status_code=403, detail="Invalid internal API key.")


@app.post("/internal/travel-documents")
async def push_travel_document(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Called by the TC tool to register a travel document for an agency's booking.

    Accepts JSON:
      {
        "tc_booking_ref": "BNR-1021",
        "filename": "voucher-BNR-1021.pdf",
        "doc_type": "voucher",          # voucher | itinerary | confirmation | other
        "r2_url": "https://...",        # R2 public URL (preferred)
        "file_base64": "...",           # OR base64-encoded file content (fallback)
        "package_title": "...",         # optional
        "customer_name": "...",         # optional
        "departure_date": "2026-03-15", # optional ISO date
        "return_date": "2026-03-22",    # optional ISO date
      }
    """
    _verify_internal_key(request)
    body = await request.json()

    ref = (body.get("tc_booking_ref") or "").strip()
    if not ref:
        raise HTTPException(status_code=400, detail="tc_booking_ref is required.")
    filename = (body.get("filename") or "document.pdf").strip()

    # Find the agent who owns this booking
    result = await db.execute(
        select(Booking).where(Booking.tc_booking_ref == ref)
    )
    booking = result.scalar_one_or_none()

    if not booking:
        # Try matching by agency name in TC bookings (the agent might not have
        # the booking in their local DB yet — look up by tc_agency_id)
        # For now, require the booking to exist
        raise HTTPException(
            status_code=404,
            detail=f"No booking found with ref '{ref}'. The booking must exist in the agent tool first.",
        )

    agent_id = booking.agent_id

    # Parse dates
    dep_date = None
    ret_date = None
    for field, raw in [("departure_date", body.get("departure_date")),
                       ("return_date", body.get("return_date"))]:
        if raw:
            from datetime import datetime as _dt, timezone as _tz
            for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ"):
                try:
                    parsed = _dt.strptime(str(raw)[:19], fmt)
                    if field == "departure_date":
                        dep_date = parsed.replace(tzinfo=_tz.utc)
                    else:
                        ret_date = parsed.replace(tzinfo=_tz.utc)
                    break
                except ValueError:
                    continue

    # Build file_data from base64 if no R2 URL
    r2_url = (body.get("r2_url") or "").strip() or None
    file_data = None
    if not r2_url and body.get("file_base64"):
        mime = "application/pdf" if filename.lower().endswith(".pdf") else "application/octet-stream"
        file_data = f"data:{mime};base64,{body['file_base64']}"

    if not r2_url and not file_data:
        raise HTTPException(status_code=400, detail="Either r2_url or file_base64 is required.")

    doc = TravelDocument(
        agent_id=agent_id,
        tc_booking_ref=ref,
        package_title=(body.get("package_title") or booking.package_title or "").strip() or None,
        doc_type=(body.get("doc_type") or "voucher").strip(),
        filename=filename,
        file_size=body.get("file_size"),
        r2_url=r2_url,
        file_data=file_data,
        customer_name=(body.get("customer_name") or "").strip() or None,
        departure_date=dep_date,
        return_date=ret_date,
    )
    db.add(doc)
    await db.commit()
    return {"ok": True, "document_id": doc.id, "agent_id": agent_id}


@app.get("/tool/travel-docs", response_class=HTMLResponse)
async def travel_docs_page():
    return FileResponse("static/tool-travel-docs.html", media_type="text/html")


@app.get("/api/travel-documents")
async def list_travel_documents(
    agent: Agent = Depends(current_agent),
    db: AsyncSession = Depends(get_db),
):
    """List all travel documents for the logged-in agent, newest first."""
    result = await db.execute(
        select(TravelDocument)
        .where(TravelDocument.agent_id == agent.id)
        .order_by(TravelDocument.created_at.desc())
    )
    docs = result.scalars().all()
    return [
        {
            "id": d.id,
            "tc_booking_ref": d.tc_booking_ref,
            "package_title": d.package_title,
            "doc_type": d.doc_type,
            "filename": d.filename,
            "file_size": d.file_size,
            "customer_name": d.customer_name,
            "departure_date": d.departure_date.isoformat() if d.departure_date else None,
            "return_date": d.return_date.isoformat() if d.return_date else None,
            "created_at": d.created_at.isoformat(),
            "has_file": bool(d.r2_url or d.file_data),
        }
        for d in docs
    ]


@app.get("/api/travel-documents/{doc_id}/download")
async def download_travel_document(
    doc_id: str,
    agent: Agent = Depends(current_agent),
    db: AsyncSession = Depends(get_db),
):
    """Download a travel document (PDF). Streams from R2 URL or returns base64 data."""
    result = await db.execute(
        select(TravelDocument).where(
            TravelDocument.id == doc_id,
            TravelDocument.agent_id == agent.id,
        )
    )
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")

    if doc.r2_url:
        import requests as _requests
        try:
            resp = _requests.get(doc.r2_url, timeout=30)
            resp.raise_for_status()
            return Response(
                content=resp.content,
                media_type="application/pdf",
                headers={"Content-Disposition": f'attachment; filename="{doc.filename}"'},
            )
        except _requests.RequestException as e:
            raise HTTPException(status_code=502, detail=f"Could not fetch document from storage: {e}")

    if doc.file_data:
        import base64
        # Strip data URI prefix: "data:application/pdf;base64,..."
        raw = doc.file_data
        if ";base64," in raw:
            raw = raw.split(";base64,", 1)[1]
        pdf_bytes = base64.b64decode(raw)
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{doc.filename}"'},
        )

    raise HTTPException(status_code=404, detail="Document file not available.")


@app.delete("/api/travel-documents/{doc_id}")
async def delete_travel_document(
    doc_id: str,
    agent: Agent = Depends(current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Admin-only: delete a travel document."""
    result = await db.execute(select(TravelDocument).where(TravelDocument.id == doc_id))
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
    await db.delete(doc)
    await db.commit()
    return {"ok": True}


# --------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=int(os.getenv("PORT", 8000)), reload=False)

