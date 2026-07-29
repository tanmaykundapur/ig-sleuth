from .connections import ConnectionsAnalysisResult
from .profile import ProfileInfo
from pydantic import BaseModel


class AnalyzeResponse(BaseModel):
    connections: ConnectionsAnalysisResult
    profile: ProfileInfo
    # Non-fatal warnings the frontend should surface to the user (e.g.
    # partial Instagram exports that may have truncated follower counts).
    warnings: list[str] = []
