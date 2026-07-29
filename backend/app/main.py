import os
import fnmatch
import base64
import json, tempfile, zipfile
from pathlib import Path
from .parsers.loader import load_category_files, load_profile_picture, detect_truncation_signals
from .parsers.connections import parse_connections
from .analysis.connections import group_by_username, mutuals, not_following_back, not_following_back_by_you, followed_first, diff_snapshots
from .models.connections import ConnectionsSnapshot, Relationship, RelationshipType, ConnectionsDiff, ConnectionsAnalysisResult
from .models.profile import ProfileInfo
from .models.response import AnalyzeResponse
from .parsers.profile import parse_profile
from fastapi import FastAPI, File, UploadFile, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

limiter = Limiter(key_func=get_remote_address)
app = FastAPI()
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler) # type: ignore[arg-type]

MAX_UPLOAD_SIZE = 500 * 1024 * 1024

allowed_origins = os.environ.get("ALLOWED_ORIGINS", "http://localhost:4321").split(",")

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_methods=["POST"],
    allow_headers=["*"],
)

@app.get("/")
def home():
    return {"Hello": "World"}

def safe_extract(zip_path: Path, extract_to: Path, patterns: list[str]) -> None:
    with zipfile.ZipFile(zip_path) as zf:
        members_to_extract = [
            m for m in zf.namelist()
            if any(fnmatch.fnmatch(m, p) for p in patterns)
        ]

        for member in members_to_extract:
            target_path = (extract_to / member).resolve()
            if not str(target_path).startswith(str(extract_to.resolve())):
                raise HTTPException(status_code=400, detail="Unsafe zip contents")

        zf.extractall(extract_to, members=members_to_extract)

def extract_single_file(zip_path: Path, extract_to: Path, member_path: str) -> Path | None:
    with zipfile.ZipFile(zip_path) as zf:
        if member_path not in zf.namelist():
            return None
        target_path = (extract_to / member_path).resolve()
        if not str(target_path).startswith(str(extract_to.resolve())):
            raise HTTPException(status_code=400, detail="Unsafe zip contents")
        zf.extract(member_path, extract_to)
        return target_path

def encode_profile_picture(path: Path) -> str:
    image_bytes = path.read_bytes()
    encoded = base64.b64encode(image_bytes).decode("utf-8")
    return f"data:image/jpeg;base64,{encoded}"

# =============================================================================================================
@app.post("/analyze")
@limiter.limit("5/minute")
async def analyze(request: Request, file: UploadFile):
    contents = await file.read()
    
    if len(contents) > MAX_UPLOAD_SIZE:
        raise HTTPException(status_code=400, detail="File too large")
    
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        zip_path = tmp_path / "upload.zip"
        zip_path.write_bytes(contents)

        needed_patterns = [
            "*/followers.json",
            "*/followers_*.json",   # numbered chunks: followers_1.json, followers_2.json, ...
            "*/following.json",
            "*/following_*.json",   # defensive — Instagram sometimes chunks this too
            "*/close_friends.json",
            "*/close_friends_*.json",
            "*/blocked_profiles.json",
            "*/personal_information.json",
            # Aggregated files Instagram may emit (especially for partial
            # exports like "Connections + Personal Info only"). Keys inside
            # these dicts tell us which rel_type each entry is.
            "*/connections.json",
            "*/followers_and_following.json",
            "*/relationships.json",
        ]

        try:
            safe_extract(zip_path, tmp_path, needed_patterns)
        except zipfile.BadZipFile:
            raise HTTPException(status_code=400, detail="Not a valid zip file")

        raw_followers = load_category_files(tmp_path, "followers")
        raw_following = load_category_files(tmp_path, "following")
        raw_close_friends = load_category_files(tmp_path, "close_friends")
        raw_blocked = load_category_files(tmp_path, "blocked_profiles")
        raw_connections = load_category_files(tmp_path, "connections")
        raw_followers_and_following = load_category_files(tmp_path, "followers_and_following")
        raw_relationships = load_category_files(tmp_path, "relationships")
        profile_pic = load_profile_picture(tmp_path)
        raw_profile = load_category_files(tmp_path, "personal_information")
        
        profile_analysis_result = parse_profile(raw_profile)

        profile_pic = None
        if profile_analysis_result.profile_picture_relative_path:
            picture_path = extract_single_file(
                zip_path,
                tmp_path,
                profile_analysis_result.profile_picture_relative_path,
            )
            if picture_path:
                profile_pic = encode_profile_picture(picture_path)

        profile_analysis_result.profile_picture_url = profile_pic

    raw_consolidated = raw_connections + raw_followers_and_following + raw_relationships
    snapshot = parse_connections(
        raw_followers=raw_followers,
        raw_following=raw_following,
        raw_close_friends=raw_close_friends,
        raw_consolidated=raw_consolidated or None,
    )
    relationships = group_by_username(snapshot)
    mutuals_list = mutuals(relationships)
    not_following_back_list = not_following_back(relationships)
    not_following_back_by_you_list = not_following_back_by_you(relationships)
    followed_first_list = followed_first(relationships)

    # Connections Analysis
    connections_analysis_result = ConnectionsAnalysisResult(
        snapshot=snapshot,
        mutuals=sorted(mutuals_list),
        not_following_back=sorted(not_following_back_list),
        not_followed_back_by_you=sorted(not_following_back_by_you_list),
        followed_first=followed_first_list,
    )

    # Profile Analysis
    profile_analysis_result = parse_profile(raw_profile)
    profile_analysis_result.profile_picture_url = profile_pic

    # Detect truncated Instagram exports. Two signals are combined:
    #   (1) Structural: zip's top-level folder layout looks partial-category.
    #   (2) Temporal:   parsed snapshot's oldest entry is suspiciously recent,
    #                   suggesting a Date Range filter was applied.
    # Both are needed because neither alone is conclusive.
    warnings = detect_truncation_signals(zip_path, snapshot)

    return AnalyzeResponse(
        connections=connections_analysis_result,
        profile=profile_analysis_result,
        warnings=warnings,
    )