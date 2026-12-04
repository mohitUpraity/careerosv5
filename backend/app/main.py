import asyncio
import os
import httpx
from contextlib import asynccontextmanager
import logging
from typing import Dict, Any
from fastapi import FastAPI, WebSocket, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import RedirectResponse
from app.core.config import settings
from app.core.database import neo4j_client
from app.api.v1 import health, ingest, profile, matches, resume, benchmark, opportunities, brain, interview

logging.basicConfig(level=settings.LOG_LEVEL)
logger = logging.getLogger("careeros")

async def keep_alive_worker():
    """
    Background worker that pings the /health endpoint every 10 minutes.
    Prevents Render and free-tier cloud containers from entering sleep/cold-start state.
    """
    target_url = settings.KEEP_ALIVE_URL or settings.RENDER_EXTERNAL_URL
    if not target_url:
        render_service_name = os.environ.get("RENDER_SERVICE_NAME")
        if render_service_name:
            target_url = f"https://{render_service_name}.onrender.com"
        elif settings.ENVIRONMENT == "production":
            target_url = "http://localhost:8000"

    if not target_url:
        logger.info("Self-pinger dormant (no KEEP_ALIVE_URL set).")
        return

    health_endpoint = f"{target_url.rstrip('/')}/api/v1/health"
    logger.info(f"Self-ping keep-alive loop active for {health_endpoint} (every {settings.KEEP_ALIVE_INTERVAL_SECONDS}s)")
    
    # Wait 60s for server port to bind
    await asyncio.sleep(60)

    while True:
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                res = await client.get(health_endpoint)
                logger.info(f"Keep-alive self-ping delivered to {health_endpoint} [status: {res.status_code}]")
        except Exception as e:
            logger.debug(f"Keep-alive ping notice: {e}")
        
        await asyncio.sleep(settings.KEEP_ALIVE_INTERVAL_SECONDS)


async def neo4j_connection_worker():
    """Recover from transient Aura DNS/network failures without a service restart."""
    while True:
        if neo4j_client.is_connected:
            await neo4j_client.check_connectivity()
        if not neo4j_client.is_connected:
            await neo4j_client.connect()
        await asyncio.sleep(30)

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Initializing CareerOS-v5 backend engine...")
    await neo4j_client.connect()
    
    # Spawn background self-ping task
    keep_alive_task = asyncio.create_task(keep_alive_worker())
    neo4j_task = asyncio.create_task(neo4j_connection_worker())
    
    yield
    
    logger.info("Shutting down CareerOS-v5 backend engine...")
    keep_alive_task.cancel()
    neo4j_task.cancel()
    await neo4j_client.close()


app = FastAPI(
    title="CareerOS-v5 Core API",
    description="GraphRAG Career Navigation, Hidden Referral Discovery & Dynamic Resume Tailoring",
    version="5.0.0",
    lifespan=lifespan
)

# CORS Configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://careerosv5.vercel.app",
        "https://careeros-v5.vercel.app",
        "https://careerosv5.onrender.com",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ] + settings.cors_origin_list,
    allow_origin_regex=r"https://.*\.vercel\.app|https://.*\.onrender\.com|https://.*\.railway\.app|https://.*\.pages\.dev|http://localhost:\d+|http://127\.0\.0\.1:\d+",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

from fastapi import Request
from fastapi.responses import JSONResponse

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Global unhandled error on {request.method} {request.url.path}: {exc}", exc_info=True)
    origin = request.headers.get("origin", "*")
    response = JSONResponse(
        status_code=500,
        content={"detail": str(exc), "status": "error"}
    )
    response.headers["Access-Control-Allow-Origin"] = origin if origin else "*"
    response.headers["Access-Control-Allow-Credentials"] = "true"
    return response

# Register API Routers
app.include_router(health.router, prefix="/api/v1")
app.include_router(ingest.router, prefix="/api/v1")
app.include_router(profile.router, prefix="/api/v1")
app.include_router(matches.router, prefix="/api/v1")
app.include_router(resume.router, prefix="/api/v1")
app.include_router(benchmark.router, prefix="/api/v1")
app.include_router(opportunities.router, prefix="/api/v1")
app.include_router(brain.router, prefix="/api/v1")
app.include_router(interview.router, prefix="/api/v1")
from app.gemini_live import live_router
app.include_router(live_router, prefix="/api/v1")

@app.websocket("/api/live")
async def live_websocket_alias(
    websocket: WebSocket,
    user_id: str = "",
    company: str = "",
    role: str = "",
    candidate_name: str = "",
    voice: str = "Kore",
    job_description: str = "",
    round_type: str = "mixed",
    difficulty: str = "medium",
    interview_mode: str = "strict",
):
    from app.gemini_live.router import gemini_live_websocket
    await gemini_live_websocket(
        websocket=websocket,
        user_id=user_id,
        company=company,
        role=role,
        candidate_name=candidate_name,
        voice=voice,
        job_description=job_description,
        round_type=round_type,
        difficulty=difficulty,
        interview_mode=interview_mode,
    )

@app.post("/api/evaluate-interview")
@app.post("/api/v1/evaluate-interview")
async def evaluate_interview_alias(req: Dict[str, Any]):
    from app.api.v1.interview import evaluate_interview_full
    return await evaluate_interview_full(req)

# Mount Static Frontend
frontend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "frontend"))
if os.path.exists(frontend_dir):
    app.mount("/dashboard", StaticFiles(directory=frontend_dir, html=True), name="dashboard")

@app.get("/healthz")
@app.get("/health")
async def root_health_check():
    return {"status": "healthy", "service": "CareerOS-v5"}

from fastapi.responses import RedirectResponse, FileResponse

@app.get("/live-test")
async def live_test_page():
    test_html = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "frontend", "public", "live_voice_test.html"))
    if os.path.exists(test_html):
        return FileResponse(test_html)
    return {"status": "error", "message": "live_voice_test.html not found"}

@app.get("/")
async def root():
    # If browser visits /, redirect to dashboard
    return RedirectResponse(url="/dashboard/")
