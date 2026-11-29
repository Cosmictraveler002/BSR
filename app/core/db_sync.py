import json
import time
import datetime
from typing import Any, Dict, List, Optional
from fastapi import Response, Request
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.database import get_firestore_db
from app.models import Order

# Global thread-safe DB revision state tracking
_DB_STATE: Dict[str, float] = {
    "version": 1,
    "last_updated": time.time()
}

# Recent per-outlet sync telemetry recorded on write operations
_LAST_WRITE_SYNC: Dict[str, Dict[str, Any]] = {}

OUTLET_SYNC_ALIASES: Dict[str, List[str]] = {
    "MM01": ["MM01", "MM-01", "OUTLET-MM01"],
    "KL01": ["KL01", "OUTLET-01"],
    "KL02": ["KL02", "OUTLET-02"],
    "KL03": ["KL03", "OUTLET-03"],
}


def normalize_sync_outlet(outlet_id: Optional[str]) -> str:
    clean = (outlet_id or "MM01").strip().upper()
    mapping = {
        "MM01": "MM01",
        "MM-01": "MM01",
        "OUTLET-MM01": "MM01",
        "KL01": "KL01",
        "OUTLET-01": "KL01",
        "KL02": "KL02",
        "OUTLET-02": "KL02",
        "KL03": "KL03",
        "OUTLET-03": "KL03",
    }
    return mapping.get(clean, clean)


def record_order_sync_event(
    outlet_id: str,
    order_id: str,
    sqlite_ok: Optional[bool],
    firestore_ok: bool,
    error: Optional[str] = None
) -> None:
    """Records latest SQLite/Firestore write sync outcome for an outlet."""
    norm_outlet = normalize_sync_outlet(outlet_id)
    _LAST_WRITE_SYNC[norm_outlet] = {
        "order_id": order_id,
        "sqlite_ok": sqlite_ok,
        "firestore_ok": firestore_ok,
        "error": error,
        "recorded_at": datetime.datetime.utcnow().isoformat()
    }


def _diagnose_firestore_unavailable() -> str:
    """Returns a non-sensitive diagnostic reason why Firestore is unavailable."""
    try:
        import google.cloud.firestore  # noqa: F401
    except ImportError:
        return "Python package 'google-cloud-firestore' is not installed in active environment."

    import os
    has_creds = bool(
        settings.FIREBASE_CREDENTIALS_JSON
        or os.path.exists(settings.FIREBASE_CREDENTIALS_PATH)
        or (os.getenv("GOOGLE_APPLICATION_CREDENTIALS") and os.path.exists(os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "")))
    )
    if not has_creds:
        return "Firestore credentials are not configured."
    return "Firestore client failed to initialize."


def check_outlet_order_sync(db: Optional[Session], outlet_id: str = "MM01") -> Dict[str, Any]:
    """
    Verifies whether order database storage and SQLite <-> Cloud Firestore sync
    are working for the given outlet (defaults to MM01 / mm-01 Meet Me Cafe).
    """
    norm_outlet = normalize_sync_outlet(outlet_id)
    variants = OUTLET_SYNC_ALIASES.get(norm_outlet, [norm_outlet])
    is_cafe_outlet = norm_outlet == "MM01"

    sqlite_connected = False
    sqlite_error: Optional[str] = None
    sqlite_orders: Dict[str, Dict[str, Any]] = {}

    if not settings.IS_VERCEL:
        if db is None:
            sqlite_error = "SQLite session not provided."
        else:
            try:
                db.execute(text("SELECT 1"))
                sqlite_connected = True
                if is_cafe_outlet:
                    rows = db.query(Order).filter(
                        (Order.outlet_id.in_(variants)) |
                        (Order.brand == "cafe") |
                        (Order.id.like("MM-%"))
                    ).all()
                else:
                    rows = db.query(Order).filter(Order.outlet_id.in_(variants)).all()

                for row in rows:
                    sqlite_orders[row.id] = {
                        "id": row.id,
                        "outlet_id": row.outlet_id,
                        "brand": getattr(row, "brand", None),
                        "status": row.status,
                        "total": float(row.total or 0.0),
                        "created_at": row.created_at.isoformat() if isinstance(row.created_at, datetime.datetime) else str(row.created_at or ""),
                    }
            except Exception as exc:
                sqlite_error = f"SQLite query failed: {type(exc).__name__}"

    firestore_connected = False
    firestore_error: Optional[str] = None
    firestore_orders: Dict[str, Dict[str, Any]] = {}

    fs_client = get_firestore_db()
    if fs_client is None:
        firestore_error = _diagnose_firestore_unavailable()
    else:
        try:
            seen_ids = set()
            queries = [fs_client.collection("orders").where("outlet_id", "in", variants).stream()]
            if is_cafe_outlet:
                queries.append(fs_client.collection("orders").where("brand", "==", "cafe").stream())

            for stream in queries:
                for doc in stream:
                    if doc.id in seen_ids:
                        continue
                    seen_ids.add(doc.id)
                    data = doc.to_dict() or {}
                    firestore_orders[doc.id] = {
                        "id": doc.id,
                        "outlet_id": data.get("outlet_id"),
                        "brand": data.get("brand"),
                        "status": data.get("status"),
                        "total": float(data.get("total") or 0.0),
                        "created_at": str(data.get("created_at") or ""),
                    }
            firestore_connected = True
        except Exception as exc:
            firestore_error = f"Firestore read failed: {type(exc).__name__}"

    missing_in_firestore: List[str] = []
    missing_in_sqlite: List[str] = []
    mismatched_records: List[Dict[str, Any]] = []
    brand_mismatches: List[str] = []

    if is_cafe_outlet:
        for oid, rec in sqlite_orders.items():
            if rec.get("brand") != "cafe" or not str(oid).startswith("MM-"):
                brand_mismatches.append(oid)
        for oid, rec in firestore_orders.items():
            if oid not in sqlite_orders and (rec.get("brand") != "cafe" or not str(oid).startswith("MM-")):
                brand_mismatches.append(oid)

    if not settings.IS_VERCEL and sqlite_connected and firestore_connected:
        missing_in_firestore = sorted(oid for oid in sqlite_orders if oid not in firestore_orders)
        missing_in_sqlite = sorted(oid for oid in firestore_orders if oid not in sqlite_orders)
        for oid in sorted(set(sqlite_orders.keys()) & set(firestore_orders.keys())):
            s_rec = sqlite_orders[oid]
            f_rec = firestore_orders[oid]
            if s_rec.get("status") != f_rec.get("status") or round(s_rec.get("total", 0.0), 2) != round(f_rec.get("total", 0.0), 2):
                mismatched_records.append({
                    "id": oid,
                    "sqlite_status": s_rec.get("status"),
                    "firestore_status": f_rec.get("status"),
                    "sqlite_total": s_rec.get("total"),
                    "firestore_total": f_rec.get("total"),
                })

    if settings.IS_VERCEL:
        mode = "vercel-firestore"
        sync_working = firestore_connected
        overall_status = "ok" if sync_working else "error"
    elif settings.USE_FIRESTORE:
        mode = "local-dual-sync"
        no_drift = not (missing_in_firestore or missing_in_sqlite or mismatched_records)
        sync_working = sqlite_connected and firestore_connected and no_drift
        if not sqlite_connected:
            overall_status = "error"
        elif sync_working:
            overall_status = "ok"
        else:
            overall_status = "degraded"
    else:
        mode = "local-sqlite-only"
        sync_working = sqlite_connected
        overall_status = "ok" if sync_working else "error"

    return {
        "outlet_id": norm_outlet,
        "mode": mode,
        "use_firestore": bool(settings.USE_FIRESTORE),
        "status": overall_status,
        "sync_working": sync_working,
        "sqlite": {
            "enabled": not settings.IS_VERCEL,
            "connected": sqlite_connected,
            "order_count": len(sqlite_orders),
            "sample_order_ids": sorted(sqlite_orders.keys(), reverse=True)[:10],
            "error": sqlite_error,
        },
        "firestore": {
            "connected": firestore_connected,
            "order_count": len(firestore_orders),
            "sample_order_ids": sorted(firestore_orders.keys(), reverse=True)[:10],
            "error": firestore_error,
        },
        "diff": {
            "missing_in_firestore": missing_in_firestore,
            "missing_in_sqlite": missing_in_sqlite,
            "mismatched_records": mismatched_records,
            "brand_mismatches": brand_mismatches,
        },
        "last_write_sync": _LAST_WRITE_SYNC.get(norm_outlet),
        "checked_at": datetime.datetime.utcnow().isoformat(),
    }


def bump_db_revision() -> int:
    """
    Increments the database revision version counter and timestamp
    whenever any entry (order, reservation, event, employee, user) is created, modified, or deleted.
    """
    global _DB_STATE
    _DB_STATE["version"] += 1
    _DB_STATE["last_updated"] = time.time()
    return int(_DB_STATE["version"])

def get_db_revision() -> Dict[str, float]:
    """Returns the current database revision state."""
    return _DB_STATE

def attach_db_revision_headers(response: Response):
    """
    Attaches X-DB-Revision and X-DB-Last-Updated HTTP response headers
    and exposes them for cross-origin or remote database hosting.
    """
    state = get_db_revision()
    response.headers["X-DB-Revision"] = str(int(state["version"]))
    response.headers["X-DB-Last-Updated"] = str(int(state["last_updated"]))
    
    # Expose custom response headers so client JS can read them in CORS/remote deployments
    existing_expose = response.headers.get("Access-Control-Expose-Headers", "")
    headers_to_expose = ["X-DB-Revision", "X-DB-Last-Updated", "X-CSRF-Token"]
    if existing_expose:
        for h in headers_to_expose:
            if h not in existing_expose:
                existing_expose += f", {h}"
        response.headers["Access-Control-Expose-Headers"] = existing_expose
    else:
        response.headers["Access-Control-Expose-Headers"] = ", ".join(headers_to_expose)
