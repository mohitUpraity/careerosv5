from fastapi import APIRouter, Depends
from typing import Dict, Any
from app.core.database import neo4j_client
from app.core.config import settings
from app.core.security import get_current_user
from app.services.profile_service import profile_service

router = APIRouter(tags=["System"])

@router.get("/health")
async def health_check():
    connected = await neo4j_client.ensure_connected()
    neo4j_status = "connected" if connected and neo4j_client.driver and neo4j_client.is_connected else "disconnected"
    uri_scheme = settings.NEO4J_URI.split("://", 1)[0] if "://" in (settings.NEO4J_URI or "") else ""
    db_info: Dict[str, Any] = {
        "neo4j": neo4j_status,
        "supabase_configured": bool(settings.SUPABASE_URL),
        "neo4j_config": {
            "uri_scheme": uri_scheme,
            "has_password": bool(settings.NEO4J_PASSWORD),
            "database": settings.NEO4J_DATABASE or None,
        },
    }
    if neo4j_status == "disconnected" and neo4j_client.last_error:
        db_info["neo4j_error"] = neo4j_client.last_error
    return {
        "status": "online",
        "service": "CareerOS-v5 API Engine",
        "environment": settings.ENVIRONMENT,
        "database": db_info,
    }

@router.post("/health/wipe-database")
async def wipe_database(
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """
    Safely purges ONLY the authenticated user's sub-graph and projects.
    Guarantees zero data loss or interference with other users.
    """
    user_id = current_user["id"]
    return await profile_service.reset_user_profile_data(user_id=user_id)
