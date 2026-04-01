# Load .env first so ENVIRONMENT=local can skip AWS Secrets Manager when running locally
from pathlib import Path
_env_root = Path(__file__).resolve().parent.parent.parent  # llm/src -> llm
for _env_path in (_env_root.parent / ".env", _env_root / ".env", Path.cwd() / ".env"):
    if _env_path.exists():
        from dotenv import load_dotenv
        load_dotenv(_env_path)
        break

# Load secrets from AWS Secrets Manager before any other app imports
import applib.env_secrets

from applib.graph.graph_manager import graph_manager
from applib.api.routes import router
from applib.config import config
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

@asynccontextmanager
async def lifespan(app: FastAPI) -> None:
    print("Initializing graph...")
    await graph_manager.initialize_graph()
    print("Graph initialized successfully")
    yield

    # Shutdown cleanup
    await graph_manager.shutdown()
    print("Shutting down")

app = FastAPI(
    title="Patriot Pay Patient Billing Agent",
    version="1.0.0",
    lifespan=lifespan
)

# Add CORS middleware to allow frontend requests
# In production, stage and dev, will be managed by lambda funciton url cors settings
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Public paths excluded from authorization (O(1) lookup with set)
PUBLIC_PATHS = {"/", "/health", "/health/"}

def get_auth_header(request: Request) -> str | None:
    """Extract Authorization header value (case-insensitive key lookup)."""
    headers_lower = {k.lower(): v for k, v in request.headers.items()}
    return headers_lower.get("x-api-key")

def create_unauthorized_response(detail: str) -> JSONResponse:
    """Create a 401 Unauthorized response."""
    return JSONResponse(status_code=401, content={"detail": detail})

def validate_authorization(auth_header: str | None) -> JSONResponse | None:
    """Validate authorization header against API key. Returns error response or None if valid."""
    if not auth_header:
        return create_unauthorized_response("Authorization header missing")
    if auth_header != config.AUTH_API_KEY:
        return create_unauthorized_response("Invalid authorization key")
    return None

@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    """Authorization middleware to validate AUTH_API_KEY for protected routes."""
    if request.url.path in PUBLIC_PATHS:
        return await call_next(request)
    
    error_response = validate_authorization(
        get_auth_header(request),
    )
    return error_response or await call_next(request)

app.include_router(router)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request, exc: RequestValidationError):
    """Return 400 { \"detail\": \"Invalid JSON\" } when body is invalid JSON; else 422."""
    errors = getattr(exc, "errors", ()) or []
    if errors and len(errors) > 0 and list(errors[0].get("loc") or [])[:1] == ["body"]:
        return JSONResponse(status_code=400, content={"detail": "Invalid JSON"})
    return JSONResponse(status_code=422, content={"detail": exc.errors()})


@app.exception_handler(Exception)
async def unhandled_exception_handler(request, exc: Exception):
    """Return 500 { \"detail\": \"<error>\" } per spec."""
    return JSONResponse(status_code=500, content={"detail": str(exc)})


@app.get('/')
async def root() -> dict[str, str]:
    """Health check"""
    return {
        'status': 'healthy',
        'service': 'Patriot Pay Paygent',
        'version': '1.0.0'
    }

@app.get("/health")
@app.get("/health/")
async def health():
    """Shared health response body."""
    return {
        'status': 'healthy',
        'graph_initialized': graph_manager.graph_initialized(),
        'checkpointer_initialized': graph_manager.checkpointer_initialized()
    }
