import os
import re
import datetime
from fastapi import FastAPI, Request, Response
from fastapi.responses import RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware

from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from app.core.limiter import limiter
from app.core.config import settings
from app.core.security import get_password_hash, log_audit
from app.core.db_sync import attach_db_revision_headers
from app.database import engine, Base, SessionLocal
from app.models import AdminUser
from app.routers import public, admin, reservations_view

# Database tables initialization (SQLite — only locally, skipped on Vercel)
if not settings.IS_VERCEL:
    Base.metadata.create_all(bind=engine)

is_prod = settings.ENVIRONMENT.lower() == "production"

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    docs_url="/docs" if not is_prod else None,
    redoc_url="/redoc" if not is_prod else None
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


# Request Payload Size Limit Middleware (DoS / Memory Bloat Protection)
class PayloadSizeLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.method in ("POST", "PUT", "PATCH"):
            content_length = request.headers.get("content-length")
            if content_length:
                try:
                    if int(content_length) > settings.MAX_PAYLOAD_SIZE_BYTES:
                        return JSONResponse(
                            status_code=413,
                            content={
                                "detail": f"Payload too large. Maximum allowed request size is {settings.MAX_PAYLOAD_SIZE_BYTES // 1024} KB."
                            }
                        )
                except ValueError:
                    pass
        return await call_next(request)

app.add_middleware(PayloadSizeLimitMiddleware)


# Custom Security & DB Revision Headers Middleware
class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response: Response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self' https: data: 'unsafe-inline' 'unsafe-eval'; "
            "frame-ancestors 'none';"
        )
        attach_db_revision_headers(response)
        return response

app.add_middleware(SecurityHeadersMiddleware)

# Enable CORS for frontend applications
configured_origins = [o.strip() for o in settings.ALLOWED_ORIGINS.split(",") if o.strip()]
allowed_origins = configured_origins if is_prod else ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins if is_prod else [],
    allow_origin_regex=r"https://.*" if is_prod else r".*",
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS", "HEAD"],
    allow_headers=["*"],
    expose_headers=["X-DB-Revision", "X-DB-Last-Updated", "X-CSRF-Token"],
)

from urllib.parse import parse_qs, urlencode, urlparse

_SAFE_REWRITE_PATH_RE = re.compile(r"^[A-Za-z0-9_./+%-]{1,200}$")


# ASGI Middleware to adjust scope['path'] to match the original requested URL on Vercel
class VercelPathMiddleware:
    """
    ASGI Middleware to adjust scope['path'] to match the original requested URL on Vercel.
    Vercel serverless functions often rewrite /api/* to /api?path=* or pass the original URL
    in headers like x-vercel-forwarded-path or x-forwarded-uri.
    Without this middleware, requests to /api/orders or /api/reservations land on /api
    with method POST, resulting in 405 Method Not Allowed.
    """
    def __init__(self, app):
        self.app = app

    @staticmethod
    def _is_safe_rewrite_target(val: str) -> bool:
        if not val or ".." in val or "\\" in val or "//" in val:
            return False
        if re.search(r'[<>"\'\x00]', val):
            return False
        return bool(_SAFE_REWRITE_PATH_RE.fullmatch(val.split("?")[0]))

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope.get("headers", []))
            original_path = None

            # 1. First priority: Check query parameter mapped by Vercel rewrites (?path=...)
            query_string = scope.get("query_string", b"").decode("utf-8")
            if "path=" in query_string:
                params = parse_qs(query_string)
                if "path" in params and params["path"]:
                    val = params["path"][0]
                    if val:
                        if not self._is_safe_rewrite_target(val):
                            res = JSONResponse(
                                status_code=400,
                                content={"detail": "Invalid path query parameter."}
                            )
                            await res(scope, receive, send)
                            return
                        if val == "reserve" or val.startswith("reserve/"):
                            original_path = f"/{val.lstrip('/')}"
                        elif val == "api" or val.startswith("api/"):
                            original_path = f"/{val.lstrip('/')}"
                        else:
                            original_path = f"/api/{val.lstrip('/')}"
                    # Strip internal routing 'path' parameter from query string so endpoints stay clean
                    remaining_params = {k: v for k, v in params.items() if k != "path"}
                    scope["query_string"] = urlencode(remaining_params, doseq=True).encode("utf-8")

            # 2. Second priority: Check Vercel forwarded headers (ignore generic '/api')
            if not original_path:
                for h in [b"x-vercel-forwarded-path", b"x-forwarded-path", b"x-forwarded-uri", b"x-original-uri"]:
                    if h in headers:
                        v = headers[h].decode("utf-8", errors="ignore")
                        if v and v != "/api" and v != "/api/" and self._is_safe_rewrite_target(v):
                            original_path = v
                            break

            # 3. Third priority: Check full forwarded URLs
            if not original_path:
                for h in [b"x-forwarded-url", b"x-original-url"]:
                    if h in headers:
                        url_str = headers[h].decode("utf-8", errors="ignore")
                        v = urlparse(url_str).path
                        if v and v != "/api" and v != "/api/" and self._is_safe_rewrite_target(v):
                            original_path = v
                            break

            if original_path:
                clean_path = original_path.split("?")[0]
                clean_path = "/" + clean_path.lstrip("/")
                scope["path"] = clean_path
                scope["raw_path"] = clean_path.encode("utf-8")

        await self.app(scope, receive, send)

app.add_middleware(VercelPathMiddleware)


from fastapi.responses import RedirectResponse, FileResponse

# Redirect /admin and /admin/ to admin.html
@app.get("/admin", include_in_schema=False)
@app.get("/admin/", include_in_schema=False)
def admin_redirect():
    return RedirectResponse(url="/admin.html", status_code=303)

@app.get("/admin.html", include_in_schema=False)
def serve_admin_page():
    if os.path.exists("admin.html"):
        return FileResponse("admin.html")
    return RedirectResponse(url="/")

@app.get("/menu", include_in_schema=False)
@app.get("/menu/", include_in_schema=False)
def menu_redirect():
    return RedirectResponse(url="/menu.html", status_code=303)

@app.get("/menu.html", include_in_schema=False)
def serve_menu_page():
    if os.path.exists("menu.html"):
        return FileResponse("menu.html")
    return RedirectResponse(url="/")

# Mount Routers
app.include_router(public.router)
app.include_router(admin.router)
app.include_router(reservations_view.router)

from sqlalchemy import func, text

def init_db_and_seed_admin():
    """Initializes Database tables and seeds default admin accounts if not present."""
    if settings.IS_VERCEL:
        # On Vercel: seed admin accounts directly into Firestore
        _seed_admin_firestore()
        return

    # Local development: seed via SQLite + sync to Firestore
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        # Schema migration check: ensure role, outlet_id, and brand columns exist
        for table_name in ["admin_users", "orders", "reservations", "private_events", "employees"]:
            try:
                db.execute(text(f"ALTER TABLE {table_name} ADD COLUMN role VARCHAR(50) DEFAULT 'Super Admin'"))
                db.commit()
            except Exception:
                db.rollback()
            try:
                db.execute(text(f"ALTER TABLE {table_name} ADD COLUMN outlet_id VARCHAR(50) DEFAULT 'OUTLET-01'"))
                db.commit()
            except Exception:
                db.rollback()
        for table_name in ["orders", "reservations", "private_events"]:
            try:
                db.execute(text(f"ALTER TABLE {table_name} ADD COLUMN brand VARCHAR(20) DEFAULT 'restaurant'"))
                db.commit()
            except Exception:
                db.rollback()

        # Seed/ensure 'admin' account exists
        admin_acc = db.query(AdminUser).filter(func.lower(AdminUser.username) == "admin").first()
        if not admin_acc:
            hashed_admin = get_password_hash("bsr@admin2026")
            admin_acc = AdminUser(
                username="admin",
                hashed_password=hashed_admin,
                role="Super Admin",
                is_active=True,
                created_at=datetime.datetime.utcnow()
            )
            db.add(admin_acc)
            db.commit()
            db.refresh(admin_acc)
            print("[+] [BSR Security] Initialized default admin account 'admin'.")

        from app.core.firestore_db import save_document
        if admin_acc:
            save_document("admin_users", str(admin_acc.id or "admin"), admin_acc.to_dict())

        # Seed/ensure 'SuperAdmin' account exists
        super_acc = db.query(AdminUser).filter(func.lower(AdminUser.username) == "superadmin").first()
        if not super_acc:
            hashed_super = get_password_hash("bSr@admin2869")
            super_acc = AdminUser(
                username="SuperAdmin",
                hashed_password=hashed_super,
                role="Super Admin",
                is_active=True,
                created_at=datetime.datetime.utcnow()
            )
            db.add(super_acc)
            db.commit()
            db.refresh(super_acc)
            print("[+] [BSR Security] Initialized SuperAdmin account 'SuperAdmin'.")

        if super_acc:
            save_document("admin_users", str(super_acc.id or "SuperAdmin"), super_acc.to_dict())

    except Exception as e:
        print(f"Error seeding admin user: {e}")
    finally:
        db.close()


def _seed_admin_firestore():
    """Seeds default admin accounts directly into Firestore (Vercel production)."""
    try:
        from app.core.firestore_db import get_document, save_document
        admin_doc = get_document("admin_users", "admin")
        if not admin_doc:
            hashed_admin = get_password_hash("bsr@admin2026")
            admin_data = {
                "id": "admin",
                "username": "admin",
                "username_lower": "admin",
                "hashed_password": hashed_admin,
                "role": "Super Admin",
                "outlet_id": "OUTLET-01",
                "is_active": True,
                "created_at": datetime.datetime.utcnow().isoformat(),
                "last_login": None,
            }
            save_document("admin_users", "admin", admin_data)
            print("[+] [BSR Vercel] Seeded default admin account to Firestore.")

        super_doc = get_document("admin_users", "SuperAdmin")
        if not super_doc:
            hashed_super = get_password_hash("bSr@admin2869")
            super_data = {
                "id": "SuperAdmin",
                "username": "SuperAdmin",
                "username_lower": "superadmin",
                "hashed_password": hashed_super,
                "role": "Super Admin",
                "outlet_id": "OUTLET-01",
                "is_active": True,
                "created_at": datetime.datetime.utcnow().isoformat(),
                "last_login": None,
            }
            save_document("admin_users", "SuperAdmin", super_data)
            print("[+] [BSR Vercel] Seeded SuperAdmin account to Firestore.")
    except Exception as e:
        print(f"[!] [BSR Vercel] Firestore seeding skipped: {e}")


# Execute DB initialization safely on import
try:
    init_db_and_seed_admin()
except Exception as e:
    print(f"[!] Top-level init_db_and_seed_admin skipped/deferred: {e}")

@app.on_event("startup")
def startup_event():
    init_db_and_seed_admin()

# Serve static web frontend files as a fallback
app.mount("/", StaticFiles(directory=".", html=True), name="static")

